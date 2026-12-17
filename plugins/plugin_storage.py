"""Per-plugin persistent storage: ``<hermes home>/plugin-data/<name>/``.

Plugins must NOT park state in ``<hermes home>/plugins/<name>/`` (the install dir, deleted by
``remove`` and git-pulled by ``update``). Secrets are deliberately NOT part of this convention —
credential reads go through ``agent.secret_scope`` / ``.env``.
Usage: ``plugin_data_dir("my-plugin") / "state.json"``; ``plugin_db("my-plugin")`` → ``data.db``.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from hermes_state_common import stat_db_file_identity as _stat_db_file_identity

__all__ = [
    "plugin_data_dir",
    "plugin_db",
    "close_plugin_db_pool",
    "is_plugin_schema_initialized",
    "mark_plugin_schema_initialized",
]

# Mirrors the plugin-name shape `hermes plugins install` accepts (no separators/traversal).
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

# 进程内插件 SQLite 连接池上限与空闲回收时长：
# 按 (plugin_name, filename, resolved_hermes_home, thread_id) 隔离，并校验 (st_dev, st_ino)，
# 彻底消除 jubao-drama 等高频插件重复建连、重复 PRAGMA journal_mode=WAL 的开销，
# 同时强制保留 PRAGMA synchronous=FULL 断电防丢稿红线。
_PLUGIN_DB_POOL_MAX = 64
_PLUGIN_DB_IDLE_TTL_S = 300.0


class _PluginPoolEntry:
    __slots__ = ("key", "db_path", "identity", "conn", "last_used", "epoch")

    def __init__(
        self,
        key: Tuple[str, str, str, int],
        db_path: Path,
        identity: Optional[Tuple[int, int]],
        conn: sqlite3.Connection,
        last_used: float,
        epoch: int,
    ) -> None:
        self.key = key
        self.db_path = db_path
        self.identity = identity
        self.conn = conn
        self.last_used = last_used
        self.epoch = epoch


_pool_lock = threading.Lock()
_pool: "OrderedDict[Tuple[str, str, str, int], _PluginPoolEntry]" = OrderedDict()
_pool_epoch = 0
# 按 (resolved_db_path, st_dev, st_ino, schema_version) 缓存插件表结构是否已完成初始化。
_schema_initialized: "OrderedDict[Tuple[str, int, int, int], bool]" = OrderedDict()
_SCHEMA_INIT_CACHE_MAX = 256


def _validate_name(name: str) -> str:
    if not _NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid plugin name for storage: {name!r}")
    return name


def _resolved_home_str(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _path_is_under(path: Path, root: Path) -> bool:
    try:
        path_key = os.path.normcase(str(path.resolve()))
        root_key = os.path.normcase(str(root.resolve()))
    except OSError:
        path_key = os.path.normcase(str(path))
        root_key = os.path.normcase(str(root))
    return path_key == root_key or path_key.startswith(root_key + os.sep)


def _close_raw_conn(conn: Optional[sqlite3.Connection]) -> None:
    if conn is None:
        return
    with contextlib.suppress(Exception):
        if conn.in_transaction:
            conn.rollback()
    with contextlib.suppress(Exception):
        conn.close()


def _schema_version_of(conn: sqlite3.Connection) -> Optional[int]:
    try:
        row = conn.execute("PRAGMA schema_version").fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None
    except Exception:
        return None


def _reap_pool_locked(now: float) -> list[sqlite3.Connection]:
    """清理超时空闲或所属线程已退出的池化连接（调用方持有 _pool_lock）。"""
    alive_tids = {t.ident for t in threading.enumerate() if t.ident is not None}
    evicted: list[sqlite3.Connection] = []
    for key, entry in list(_pool.items()):
        if (now - entry.last_used > _PLUGIN_DB_IDLE_TTL_S) or (key[3] not in alive_tids):
            _pool.pop(key, None)
            evicted.append(entry.conn)
    return evicted


class _PooledPluginConnection:
    """兼容 ``with closing(plugin_db(...)) as conn:`` 的池化连接代理。

    关闭时先回滚未提交事务并恢复默认 ``row_factory=None``，再将底层连接归还进程内池；
    归还后继续操作代理会抛出 ``sqlite3.ProgrammingError``，保持与原生连接一致语义。
    """

    __slots__ = ("_key", "_db_path", "_identity", "_conn", "_epoch", "_closed")

    def __init__(
        self,
        key: Tuple[str, str, str, int],
        db_path: Path,
        identity: Optional[Tuple[int, int]],
        conn: sqlite3.Connection,
        epoch: int,
    ) -> None:
        self._key = key
        self._db_path = db_path
        self._identity = identity
        self._conn: Optional[sqlite3.Connection] = conn
        self._epoch = epoch
        self._closed = False

    def _raw(self) -> sqlite3.Connection:
        if self._closed or self._conn is None:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        return self._conn

    @property
    def row_factory(self) -> Any:
        return self._raw().row_factory

    @row_factory.setter
    def row_factory(self, value: Any) -> None:
        self._raw().row_factory = value

    @property
    def isolation_level(self) -> Any:
        return self._raw().isolation_level

    @isolation_level.setter
    def isolation_level(self, value: Any) -> None:
        self._raw().isolation_level = value

    @property
    def in_transaction(self) -> bool:
        return self._raw().in_transaction

    @property
    def total_changes(self) -> int:
        return self._raw().total_changes

    def execute(self, *args, **kwargs):
        return self._raw().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self._raw().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self._raw().executescript(*args, **kwargs)

    def cursor(self, *args, **kwargs):
        return self._raw().cursor(*args, **kwargs)

    def commit(self) -> None:
        self._raw().commit()

    def rollback(self) -> None:
        self._raw().rollback()

    def create_function(self, *args, **kwargs):
        return self._raw().create_function(*args, **kwargs)

    def __enter__(self) -> "_PooledPluginConnection":
        self._raw().__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._raw().__exit__(exc_type, exc_val, exc_tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw(), name)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn, self._conn = self._conn, None
        if conn is None:
            return

        # 清理未提交事务与调用方自定义的 row_factory，防止跨调用状态污染。
        reusable = True
        try:
            if conn.in_transaction:
                conn.rollback()
            conn.row_factory = None
        except Exception:
            reusable = False

        current_identity = _stat_db_file_identity(self._db_path) if reusable else None
        if current_identity is None or (self._identity is not None and current_identity != self._identity):
            reusable = False

        evicted: list[sqlite3.Connection] = []
        parked = False
        if reusable:
            now = time.monotonic()
            with _pool_lock:
                evicted.extend(_reap_pool_locked(now))
                # 同一线程嵌套打开或池已被整体重置时，物理关闭多余连接而非覆盖现有池槽位。
                if self._epoch == _pool_epoch and self._key not in _pool:
                    while len(_pool) >= _PLUGIN_DB_POOL_MAX:
                        _k, oldest = _pool.popitem(last=False)
                        evicted.append(oldest.conn)
                    _pool[self._key] = _PluginPoolEntry(
                        key=self._key,
                        db_path=self._db_path,
                        identity=current_identity,
                        conn=conn,
                        last_used=now,
                        epoch=self._epoch,
                    )
                    parked = True

        for stale in evicted:
            _close_raw_conn(stale)
        if not parked:
            _close_raw_conn(conn)

    def __del__(self) -> None:
        if not getattr(self, "_closed", True):
            with contextlib.suppress(Exception):
                self.close()


def plugin_data_dir(name: str) -> Path:
    """Return (and create) ``<hermes home>/plugin-data/<name>/``; resolves ``get_hermes_home()`` on
    every call so it follows the active profile — don't cache across profile switches."""
    from hermes_constants import get_hermes_home
    root = get_hermes_home() / "plugin-data" / _validate_name(name)
    if not os.path.isdir(root):
        root.mkdir(parents=True, exist_ok=True)
    return root


def _schema_cache_key(db_path: Path, conn: sqlite3.Connection) -> Optional[Tuple[str, int, int, int]]:
    identity = _stat_db_file_identity(db_path)
    schema_ver = _schema_version_of(conn)
    if identity is None or schema_ver is None:
        return None
    return (_resolved_home_str(db_path), identity[0], identity[1], schema_ver)


def is_plugin_schema_initialized(conn: Any) -> bool:
    """判断当前插件库在当前 inode 与 schema_version 下是否已完成建表初始化。"""
    db_path = getattr(conn, "_db_path", None)
    raw = getattr(conn, "_conn", conn)
    if db_path is None or not isinstance(raw, sqlite3.Connection):
        return False
    key = _schema_cache_key(db_path, raw)
    if key is None:
        return False
    with _pool_lock:
        if key in _schema_initialized:
            _schema_initialized.move_to_end(key)
            return True
    return False


def mark_plugin_schema_initialized(conn: Any) -> None:
    """标记当前插件库已完成建表初始化，后续复用同一句柄时可跳过重复 DDL。"""
    db_path = getattr(conn, "_db_path", None)
    raw = getattr(conn, "_conn", conn)
    if db_path is None or not isinstance(raw, sqlite3.Connection):
        return
    key = _schema_cache_key(db_path, raw)
    if key is None:
        return
    with _pool_lock:
        _schema_initialized[key] = True
        _schema_initialized.move_to_end(key)
        while len(_schema_initialized) > _SCHEMA_INIT_CACHE_MAX:
            _schema_initialized.popitem(last=False)


def plugin_db(name: str, filename: str = "data.db") -> Any:
    """Open or borrow a pooled connection for ``<data dir>/<filename>``.

    按 ``(plugin_name, filename, resolved_hermes_home, thread_id)`` + ``(st_dev, st_ino)`` 严格隔离，
    并强制启用 ``PRAGMA synchronous=FULL``（断电防丢稿红线）。"""
    if Path(filename).name != filename or not filename:
        raise ValueError(f"invalid plugin db filename: {filename!r}")
    from hermes_cli.sqlite_util import open_db

    data_dir = plugin_data_dir(name)
    db_path = data_dir / filename
    resolved_home = _resolved_home_str(data_dir.parent.parent)
    key = (name, filename, resolved_home, threading.get_ident())
    now = time.monotonic()

    evicted: list[sqlite3.Connection] = []
    entry: Optional[_PluginPoolEntry] = None
    with _pool_lock:
        evicted.extend(_reap_pool_locked(now))
        entry = _pool.pop(key, None)
        epoch = _pool_epoch

    for stale in evicted:
        _close_raw_conn(stale)

    if entry is not None:
        current_identity = _stat_db_file_identity(db_path)
        if current_identity is not None and entry.identity == current_identity:
            try:
                # 验证连接健康且触发 SQLite 感知跨进程写变更
                entry.conn.execute("PRAGMA data_version").fetchone()
                entry.conn.row_factory = None
                return _PooledPluginConnection(key, db_path, current_identity, entry.conn, epoch)
            except Exception:
                _close_raw_conn(entry.conn)
        else:
            _close_raw_conn(entry.conn)

    # WAL via the shared fallback helper: network filesystems degrade to DELETE and WAL-reset-bug
    # builds never enable it; synchronous_full=True 强制保留 PRAGMA synchronous=FULL。
    raw_conn = open_db(
        db_path,
        db_label=f"plugin-data/{name}/{filename}",
        foreign_keys=True,
        synchronous_full=True,
        row_factory=None,
        check_same_thread=False,
    )
    identity = _stat_db_file_identity(db_path)
    return _PooledPluginConnection(key, db_path, identity, raw_conn, epoch)


def close_plugin_db_pool(directory: Optional[str | Path] = None) -> int:
    """物理关闭进程内插件连接池中的全部（或指定目录子树下的）空闲连接，返回关闭数量。"""
    global _pool_epoch
    root: Optional[Path] = None
    if directory is not None:
        try:
            root = Path(directory).expanduser().resolve()
        except OSError:
            root = Path(directory).expanduser()

    popped: list[sqlite3.Connection] = []
    with _pool_lock:
        _pool_epoch += 1
        if root is None:
            popped = [entry.conn for entry in _pool.values()]
            _pool.clear()
            _schema_initialized.clear()
        else:
            for key, entry in list(_pool.items()):
                if _path_is_under(entry.db_path, root):
                    _pool.pop(key, None)
                    popped.append(entry.conn)
            for s_key in list(_schema_initialized.keys()):
                if _path_is_under(Path(s_key[0]), root):
                    _schema_initialized.pop(s_key, None)

    for conn in popped:
        _close_raw_conn(conn)
    return len(popped)


atexit.register(close_plugin_db_pool)
