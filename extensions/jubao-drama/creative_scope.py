"""会话到创作范围的绑定：同一侧栏项目共享要求清单与设定库，未归项目的聊天以会话链根为范围。

范围只在当前账号的 plugin 数据库内解析，项目标识来自本账号前端随消息发送的创作设置，
不能指向其他账号的数据；压缩续接的子会话沿父链继承同一范围。
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from hermes_constants import get_hermes_home
from plugins.plugin_storage import plugin_db

_PROJECT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SETTINGS = re.compile(r"\n【本轮创作设置】\n([^\n]+)")
_META_LOCK = threading.Lock()
_SCHEMA_READY: set[tuple] = set()
# 按 (state.db 路径, db/wal 文件指纹, session_id) 有界缓存只读谱系与父会话查询，
# 避免单轮内数十次重复构造 SessionDB（加载 FTS5 分词库与执行 PRAGMA），写入后指纹变化即时失效。
_LINEAGE_CACHE_MAX = 512
_LINEAGE_CACHE: OrderedDict[tuple, tuple[str, ...]] = OrderedDict()
_PARENT_CACHE: OrderedDict[tuple, str] = OrderedDict()


def _state_db_signature(state: Path) -> tuple | None:
    try:
        st = os.stat(state)
    except OSError:
        return None
    wal_sig = None
    try:
        wst = os.stat(str(state) + "-wal")
        wal_sig = (wst.st_size, wst.st_mtime_ns)
    except OSError:
        pass
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, wal_sig)


def _conn_schema_version(conn) -> int | None:
    try:
        row = conn.execute("PRAGMA schema_version").fetchone()
        return int(row[0]) if row is not None else None
    except Exception:
        return None


def ensure_plugin_schema(conn, tag: str, init_fn) -> None:
    """按当前账号插件数据库文件节点与 schema_version 缓存建表状态，原地 DDL 变动时自动失效重检。"""
    db_file = get_hermes_home() / "plugin-data" / "jubao-drama" / "data.db"
    key = None
    try:
        st = db_file.stat()
        schema_ver = _conn_schema_version(conn) if st.st_size > 0 else None
        if st.st_size > 0 and schema_ver is not None:
            key = (str(db_file), st.st_dev, st.st_ino, schema_ver, tag)
    except OSError:
        key = None
    if key is not None:
        with _META_LOCK:
            if key in _SCHEMA_READY:
                return
    init_fn(conn)
    try:
        st = db_file.stat()
        schema_ver = _conn_schema_version(conn) if st.st_size > 0 else None
        if st.st_size > 0 and schema_ver is not None:
            key = (str(db_file), st.st_dev, st.st_ino, schema_ver, tag)
        else:
            key = None
    except OSError:
        key = None
    if key is not None:
        with _META_LOCK:
            if len(_SCHEMA_READY) > 2048:
                _SCHEMA_READY.clear()
            _SCHEMA_READY.add(key)


def lookup_parent_session_id(session_id: str) -> str:
    """按需只读查询当前父会话 ID：以 state.db+wal 指纹短缓存，避免同轮重复建连且删改即刻感知。"""
    if not session_id:
        return ""
    state = get_hermes_home() / "state.db"
    sig = _state_db_signature(state)
    if sig is None:
        return ""
    cache_key = (str(state), sig, session_id)
    with _META_LOCK:
        hit = _PARENT_CACHE.get(cache_key)
        if hit is not None:
            _PARENT_CACHE.move_to_end(cache_key)
            return hit
    try:
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as parents:
            row = parents.execute("SELECT parent_session_id FROM sessions WHERE id=?", (session_id,)).fetchone()
        parent = str(row[0] or "") if row is not None else ""
    except Exception:
        return ""
    with _META_LOCK:
        _PARENT_CACHE[cache_key] = parent
        _PARENT_CACHE.move_to_end(cache_key)
        while len(_PARENT_CACHE) > _LINEAGE_CACHE_MAX:
            _PARENT_CACHE.popitem(last=False)
    return parent


def _table(conn):
    ensure_plugin_schema(
        conn,
        "creative_scopes",
        lambda c: c.execute(
            "CREATE TABLE IF NOT EXISTS creative_scopes (session_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, updated_at REAL NOT NULL)"
        ),
    )


def lineage(session_id: str) -> list[str]:
    """由 SessionDB 实时验证的压缩祖先链，按祖先到当前排列；按 state.db+wal 指纹复用同版本只读结果。"""
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 256:
        raise ValueError("创作范围必须绑定有效会话")
    state = get_hermes_home() / "state.db"
    sig = _state_db_signature(state)
    if sig is None:
        return [session_id]
    cache_key = (str(state), sig, session_id)
    with _META_LOCK:
        hit = _LINEAGE_CACHE.get(cache_key)
        if hit is not None:
            _LINEAGE_CACHE.move_to_end(cache_key)
            return list(hit)
    from hermes_state import SessionDB
    with closing(SessionDB(state, read_only=True)) as database:
        chain = tuple(database._resume_lineage_ids(session_id) or [session_id])
    with _META_LOCK:
        _LINEAGE_CACHE[cache_key] = chain
        _LINEAGE_CACHE.move_to_end(cache_key)
        while len(_LINEAGE_CACHE) > _LINEAGE_CACHE_MAX:
            _LINEAGE_CACHE.popitem(last=False)
    return list(chain)


def project_from_message(user_message) -> str | None:
    """只读取前端控制区里的项目标识；正文中出现的同名文字不会被当成设置。"""
    if not isinstance(user_message, str) or "\n\n【用户本轮消息】\n" not in user_message:
        return None
    control = user_message.split("\n\n【用户本轮消息】\n", 1)[0]
    match = _SETTINGS.search(control)
    if not match:
        return None
    try:
        settings = json.loads(match[1])
    except ValueError:
        return None
    value = settings.get("project_id") if isinstance(settings, dict) else None
    if value is None:
        return ""
    return value if isinstance(value, str) and _PROJECT_ID.match(value) else None


def bind(session_id: str, project_id: str | None) -> None:
    """记录本轮的项目归属；``None`` 表示消息未声明，保留已有绑定。"""
    if project_id is None:
        return
    scope = "project:" + project_id if project_id else "chat:" + lineage(session_id)[0]
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        conn.execute("INSERT INTO creative_scopes VALUES (?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                     "scope_id=excluded.scope_id, updated_at=excluded.updated_at", (session_id, scope, time.time()))
        conn.commit()


def scope_for(session_id: str) -> str:
    chain = lineage(session_id)
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        for identifier in reversed(chain):
            row = conn.execute("SELECT scope_id FROM creative_scopes WHERE session_id=?", (identifier,)).fetchone()
            if row:
                return row[0]
    return "chat:" + chain[0]
