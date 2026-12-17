"""Process-wide shared SessionDB registry.

Each bare ``SessionDB()`` mints its own writer connection, lock, close-time WAL checkpoint
and token writer thread, and one connection's close-time checkpoint can race another's
growth (lost/reordered-page-write corruption). This module owns that boundary: one shared
``SessionDB`` per resolved path per process, refcounted, with generation-aware retirement
when the file is replaced (snapshot restore, recovery swap).

Lifecycle rules:
- ``acquire(path)`` returns the current generation for *path* and bumps its refcount.
- ``close()`` on a shared instance RELEASES one refcount instead of tearing the
  connection down: the registry owns the physical lifecycle and only closes on the
  final release, so legacy call sites return their reference instead of leaking it.
- ``release(db)`` decrements the generation *db was acquired from* (object-keyed, so an
  inode replacement cannot strand a still-owned generation); the final release of a
  retired generation tears it down.
- On inode change the old generation is RETIRED (never lent again) but stays alive until
  its holders release. If the replacement open fails the registry keeps NO path entry.
- All teardown happens OUTSIDE the registry lock: a final release's WAL checkpoint must
  never stall acquisition for every state.db.
- A final close/checkpoint is serialized with the next open for the same path; no new
  generation is published while the previous generation is still tearing down.
- A path can have SEVERAL closes admitted at once (the current generation's final release
  plus a retired generation's drain). The path barrier COUNTS them and is lifted only by
  the last one to settle, so neither ``acquire`` nor ``close_all`` / ``close_all_under``
  can escape while any handle for that path is still inside checkpoint/WAL-unlink.
- Maintenance callers borrow handles with a temporary registry reference instead of
  iterating an unpinned snapshot.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, Iterator, List, Optional, Tuple

from hermes_state_common import stat_db_file_identity as _stat_db_file_identity

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, typed only
    from hermes_state import SessionDB

logger = logging.getLogger(__name__)


class _TeardownBarrier:
    """Accounting for every admitted-but-unfinished physical close of one path.

    A path can own more than one close at a time: the current generation's final
    release and a retired generation's drain are admitted independently under
    ``_lock`` and only meet at the lifecycle mutex. One event per path is honest
    only if the LAST admitted teardown settles it. Signalling on the first lets
    ``close_all()`` return and ``acquire()`` publish a replacement while an older
    handle is still inside ``PRAGMA wal_checkpoint``/sidecar unlink -- the exact
    overlap (#102827) this registry exists to forbid.
    """

    __slots__ = ("event", "pending")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.pending = 0


class _Generation:
    """One shared SessionDB generation: instance, refcount, file identity."""

    __slots__ = ("path", "db", "refcount", "identity", "retired")

    def __init__(self, path: Path, db: "SessionDB", identity: Optional[Tuple[int, int]]) -> None:
        self.path = path
        self.db = db
        self.refcount = 1
        self.identity = identity
        self.retired = False


_lock = threading.Lock()
# path → live generation; retired generations move to _retired (keyed by id(db)) until
# their last holder releases.
_generations: Dict[Path, _Generation] = {}
_retired: Dict[int, _Generation] = {}
# Paths whose next generation is being constructed. Construction runs outside _lock
# (schema reconciliation can take seconds), but peers for the SAME file must wait or
# every cold caller opens its own writer before a winner is chosen.
_opening: Dict[Path, threading.Event] = {}
# A final close/checkpoint must finish before a replacement writer is opened
# for the same path. The barrier is admitted while holding _lock and lifted
# only after the LAST admitted physical teardown, so acquire cannot slip
# through the generation-removal/open gap and close_all cannot report a
# finished sweep over a close that is still running.
_tearing_down: Dict[Path, _TeardownBarrier] = {}
# Open and close are both performed outside _lock. This per-path mutex closes
# the race between checking _tearing_down and entering sqlite3.connect(),
# including retired-generation drains after an inode replacement.
_path_lifecycle_locks: Dict[Path, threading.Lock] = {}

# 进程内按文件路径记录单调递增的写代数与按 (resolved_path, st_dev, st_ino) 键控的跨连接一致版本状态，
# 避免把 SQLite 单连接局部计数器 PRAGMA data_version 直接当作全局版本导致多连接缓存抖动或 304 误判。
_write_epoch_lock = threading.Lock()
_write_epochs: Dict[Path, int] = {}
_DB_CHANGE_STATE_MAX = 256


class _DbChangeState:
    __slots__ = ("seq", "phys_sig")

    def __init__(
        self,
        seq: int,
        phys_sig: Tuple[int, int, Optional[Tuple[int, int]]],
    ) -> None:
        self.seq = seq
        self.phys_sig = phys_sig


_db_change_states: "OrderedDict[Tuple[Path, int, int], _DbChangeState]" = OrderedDict()


def _read_db_file_stats(
    path: Path,
) -> Optional[Tuple[int, int, int, int, Optional[Tuple[int, int]]]]:
    """无锁读取主库及 -wal 文件的 (st_dev, st_ino, st_mtime_ns, st_size, wal_sig)。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    wal_sig: Optional[Tuple[int, int]] = None
    try:
        wst = os.stat(f"{path}-wal")
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, wal_sig)


def _touch_change_state_locked(
    key: Tuple[Path, int, int],
    phys_sig: Tuple[int, int, Optional[Tuple[int, int]]],
    *,
    min_seq: int,
    force_bump: bool,
) -> int:
    """在持有 _write_epoch_lock 时维护并推进单调变更序号。"""
    state = _db_change_states.get(key)
    if state is None:
        seq = max(1, min_seq)
        _db_change_states[key] = _DbChangeState(seq=seq, phys_sig=phys_sig)
    else:
        _db_change_states.move_to_end(key)
        if force_bump or state.phys_sig != phys_sig or state.seq < min_seq:
            state.seq = max(state.seq + 1, min_seq)
            state.phys_sig = phys_sig
        seq = state.seq
    while len(_db_change_states) > _DB_CHANGE_STATE_MAX:
        _db_change_states.popitem(last=False)
    return seq


def bump_db_write_epoch(db_path: Optional[str | Path]) -> int:
    """在写事务成功提交后递增该 state.db 的进程内写代数及跨连接单调变更序号。"""
    if db_path is None:
        return 0
    path = _resolve_main_db_path(db_path)
    stats_tuple = _read_db_file_stats(path)
    with _write_epoch_lock:
        nxt = _write_epochs.get(path, 0) + 1
        _write_epochs[path] = nxt
        if stats_tuple is not None:
            st_dev, st_ino, st_mtime_ns, st_size, wal_sig = stats_tuple
            _touch_change_state_locked(
                (path, st_dev, st_ino),
                (st_mtime_ns, st_size, wal_sig),
                min_seq=nxt + 1,
                force_bump=True,
            )
        return nxt


def get_db_write_epoch(db_path: Optional[str | Path]) -> int:
    """读取指定 state.db 的进程内写代数（无记录返回 0）。"""
    if db_path is None:
        return 0
    path = _resolve_main_db_path(db_path)
    with _write_epoch_lock:
        return _write_epochs.get(path, 0)


def observe_db_version_change(
    db_path: Optional[str | Path],
    *,
    identity: Optional[Tuple[int, int]] = None,
) -> None:
    """当既有连接观测到自身 PRAGMA data_version 变化时，同步推进进程级单调变更序号。"""
    if db_path is None:
        return
    path = _resolve_main_db_path(db_path)
    stats_tuple = _read_db_file_stats(path)
    if stats_tuple is None:
        return
    st_dev, st_ino, st_mtime_ns, st_size, wal_sig = stats_tuple
    if identity is not None and (st_dev, st_ino) != identity:
        return
    with _write_epoch_lock:
        min_seq = _write_epochs.get(path, 0) + 1
        _touch_change_state_locked(
            (path, st_dev, st_ino),
            (st_mtime_ns, st_size, wal_sig),
            min_seq=min_seq,
            force_bump=True,
        )


def resolve_db_monotonic_version(
    db_path: Optional[str | Path],
    *,
    conn: Any = None,
    db: Any = None,
) -> Optional[Tuple[Tuple[Any, ...], str]]:
    """计算跨连接一致、单调不回退的数据库变更缓存键与对外版本指纹。

    返回 ``(cache_identity, version_str)``：
    - ``version_str`` 形如 ``v<seq>:<st_ino>:<st_size>:<wal_size>``（不含单连接局部 data_version）；
    - 静止库上不同年龄的只读连接产出完全一致的版本指纹与缓存键；
    - 本进程写、跨进程写（连接局部 data_version 变化或主库/WAL 物理指纹变化）以及换 inode 均立即推进版本号。
    """
    if db_path is None:
        return None
    path = _resolve_main_db_path(db_path)
    stats_tuple = _read_db_file_stats(path)
    if stats_tuple is None:
        return None
    st_dev, st_ino, st_mtime_ns, st_size, wal_sig = stats_tuple

    dv_changed = False
    if conn is not None:
        cur_dv = _pragma_int(conn, "data_version")
        if cur_dv is not None and db is not None:
            prev_dv = getattr(db, "_ro_last_data_version", None)
            if prev_dv is not None and cur_dv != prev_dv:
                dv_changed = True
            db._ro_last_data_version = cur_dv

    phys_sig = (st_mtime_ns, st_size, wal_sig)
    with _write_epoch_lock:
        min_seq = _write_epochs.get(path, 0) + 1
        seq = _touch_change_state_locked(
            (path, st_dev, st_ino),
            phys_sig,
            min_seq=min_seq,
            force_bump=dv_changed,
        )
    wal_size = wal_sig[1] if wal_sig is not None else 0
    version_str = f"v{seq}:{st_ino}:{st_size}:{wal_size}"
    cache_identity = (str(path.parent), st_dev, st_ino, seq, st_mtime_ns, st_size, wal_sig)
    return (cache_identity, version_str)


def _open_session_db(path: Path) -> "SessionDB":
    """Construct the SessionDB for *path* (call-time import avoids cycles; tests patch this)."""
    from hermes_state import SessionDB

    return SessionDB(db_path=path)


def _teardown(db: "SessionDB") -> None:
    """Close a shared instance, clearing its registry-owned flag first."""
    with contextlib.suppress(Exception):
        db._shared_registry_owned = False
    _close_quietly(db, "Error closing shared SessionDB")


def _close_quietly(db: "SessionDB", debug_message: str) -> None:
    """close() that never propagates. A lost WAL generation whose capture failed is data at risk,
    not teardown noise: the handle stays open and the operator has to act, so that one surfaces."""
    try:
        db.close()
    except Exception as exc:
        from hermes_state_dbfile import RetiredGenerationCaptureError
        if isinstance(exc, RetiredGenerationCaptureError):
            logger.error("SessionDB for %s did not settle at close: %s", _db_path_of(db), exc)
        else:
            logger.debug(debug_message, exc_info=True)


def _path_lifecycle_lock_locked(path: Path) -> threading.Lock:
    """Return the lifecycle mutex for *path* (caller holds ``_lock``)."""
    lock = _path_lifecycle_locks.get(path)
    if lock is None:
        lock = threading.Lock()
        _path_lifecycle_locks[path] = lock
    return lock


def _admit_teardown_locked(path: Path) -> _TeardownBarrier:
    """Register one pending physical close for *path* (caller holds ``_lock``).

    Admission shares the lock section that removes the generation, so a peer
    release, ``acquire`` or ``close_all`` taking the lock next always sees this
    teardown accounted for.
    """
    barrier = _tearing_down.get(path)
    if barrier is None:
        barrier = _tearing_down[path] = _TeardownBarrier()
    barrier.pending += 1
    return barrier


def _finish_teardown(path: Path, barrier: _TeardownBarrier) -> None:
    """Settle one admitted teardown; only the last one lifts the path barrier."""
    with _lock:
        barrier.pending -= 1
        if barrier.pending > 0:
            return
        if _tearing_down.get(path) is barrier:
            _tearing_down.pop(path, None)
        barrier.event.set()


def _teardown_generation(
    path: Path,
    db: "SessionDB",
    *,
    barrier: Optional[_TeardownBarrier] = None,
) -> None:
    """Close *db* under its path lifecycle mutex, then settle its barrier slot."""
    with _lock:
        lifecycle_lock = _path_lifecycle_lock_locked(path)
    try:
        with lifecycle_lock:
            _teardown(db)
    finally:
        if barrier is not None:
            _finish_teardown(path, barrier)


def _db_path_of(db: "SessionDB") -> Optional[Path]:
    """``Path(db.db_path)`` or None when absent/unconvertible."""
    path = getattr(db, "db_path", None)
    try:
        return None if path is None else Path(path)
    except (TypeError, ValueError):
        return None


def _finish_opening(path: Path, opening: threading.Event) -> None:
    """Drop the per-path construction marker and wake waiters (caller holds _lock)."""
    if _opening.get(path) is opening:
        _opening.pop(path, None)
    opening.set()


def acquire(db_path: Optional[Path] = None) -> "SessionDB":
    """Return the shared SessionDB for *db_path*, incrementing its refcount. If the file was
    replaced (different inode) since the generation opened, that generation is RETIRED
    but stays alive for its holders, and a fresh one is opened in its place. Raises
    whatever ``SessionDB.__init__`` raises; on a replacement-open failure the registry
    holds NO entry for the path."""
    from hermes_state import _default_db_path

    raw_path = Path(db_path) if db_path is not None else Path(_default_db_path())
    try:
        path = raw_path.resolve()
    except OSError:
        path = raw_path

    while True:
        wait_for: Optional[threading.Event] = None
        with _lock:
            generation = _generations.get(path)
            if generation is not None:
                current = _stat_db_file_identity(path)
                if current is not None and generation.identity is not None and current != generation.identity:
                    # File replaced: retire this generation so it is never lent again, then elect one
                    # caller to open the replacement. It stays alive for its holders, tracked in
                    # ``_retired`` by ``id(db)`` so their releases find it after the path remaps.
                    generation.retired = True
                    del _generations[path]
                    _retired[id(generation.db)] = generation
                else:
                    generation.refcount += 1
                    return generation.db
            teardown = _tearing_down.get(path)
            if teardown is not None:
                wait_for = teardown.event
            else:
                opening = _opening.get(path)
                if opening is None:
                    opening = _opening[path] = threading.Event()
                    lifecycle_lock = _path_lifecycle_lock_locked(path)
                else:
                    wait_for = opening
        if wait_for is not None:
            # Another caller is constructing or closing this path; wait without holding the
            # global lock. A failed opener signals too, so a waiter can retry.
            wait_for.wait()
            continue

        # Open OUTSIDE the registry lock; the per-path marker prevents redundant writers without
        # serialising other files, the lifecycle mutex keeps the open off a same-path close.
        try:
            with lifecycle_lock:
                db = _open_session_db(path)
                db._shared_registry_owned = True
                identity = _stat_db_file_identity(path)
        except BaseException:
            with _lock:
                _finish_opening(path, opening)
            raise

        with _lock:
            teardown = _tearing_down.get(path)
            if teardown is None:
                existing = _generations.get(path)
                if existing is not None:  # Defensive: installed by explicit registry manipulation mid-open.
                    existing.refcount += 1
                    winner = existing.db
                else:
                    _generations[path] = _Generation(path, db, identity)
                    winner = db
            _finish_opening(path, opening)
        if teardown is not None:
            # A shutdown or retired-generation final release was admitted while this opener was
            # constructing: never publish into that window — discard the speculative handle and
            # go round again once the barrier lifts.
            _teardown_generation(path, db)
            teardown.event.wait()
            continue
        if winner is not db:
            _teardown_generation(path, db)
        return winner


def release(db: "SessionDB") -> bool:
    """Decrement the refcount of a shared SessionDB. ``True`` if *db* was shared; ``False``
    if it is not registry-managed (caller owns close()). The final release tears the
    generation down OUTSIDE the registry lock. Lookup is object-keyed, so holders of an
    old generation release into its retired record, not into whatever the path names."""
    if db is None:
        return False
    key = id(db)
    teardown_barrier: Optional[_TeardownBarrier] = None
    with _lock:
        generation = _retired.get(key)
        if generation is None:
            path = _db_path_of(db)
            if path is None:
                return False
            generation = _generations.get(path)
            if generation is None or generation.db is not db:
                # Not shared (bare SessionDB()); the caller owns close().
                return False
        generation.refcount -= 1
        needs_teardown = generation.refcount <= 0
        if needs_teardown:
            if generation.retired:
                _retired.pop(key, None)
            elif _generations.get(generation.path) is generation:
                _generations.pop(generation.path, None)
            # A retired generation's drain is admitted too: it checkpoints and unlinks the same
            # sidecars as the current one, so a replacement writer must not open on top of it.
            teardown_barrier = _admit_teardown_locked(generation.path)
    # Teardown OUTSIDE the lock: stopping the token writer, WAL checkpoint and read-pool
    # drain must not block acquisition for every other state.db.
    if needs_teardown:
        _teardown_generation(generation.path, db, barrier=teardown_barrier)
    return True


def _path_is_under(path: Path, root: Path) -> bool:
    """True when *path* is *root* or a file inside it (normcase, resolved)."""
    try:
        path_key = os.path.normcase(str(path.resolve()))
        root_key = os.path.normcase(str(root.resolve()))
    except OSError:
        path_key = os.path.normcase(str(path))
        root_key = os.path.normcase(str(root))
    return path_key == root_key or path_key.startswith(root_key + os.sep)


def _teardown_swept_generations(
    generations: List[_Generation],
    teardown_barriers: Dict[Path, _TeardownBarrier],
    active_teardowns: List[_TeardownBarrier],
) -> int:
    """Close *generations* outside the registry lock; wait for already-admitted teardowns."""
    by_path: Dict[Path, List[_Generation]] = {}
    for generation in generations:
        by_path.setdefault(generation.path, []).append(generation)
    for path, path_generations in by_path.items():
        with _lock:
            lifecycle_lock = _path_lifecycle_lock_locked(path)
        try:
            with lifecycle_lock:
                for generation in path_generations:
                    _teardown(generation.db)
        finally:
            _finish_teardown(path, teardown_barriers[path])
    for barrier in active_teardowns:
        barrier.event.wait()
    return len(generations)


def close_all() -> int:
    """Close every shared SessionDB regardless of refcount; returns the count. For gateway
    shutdown, after all agents and cron jobs finished. Idempotent."""
    evict_idle_readonly()
    with contextlib.suppress(Exception):
        from plugins.plugin_storage import close_plugin_db_pool
        close_plugin_db_pool()
    teardown_barriers: Dict[Path, _TeardownBarrier] = {}
    with _lock:
        active_teardowns = list(_tearing_down.values())
        generations = list(_generations.values()) + list(_retired.values())
        for path in {generation.path for generation in generations}:
            teardown_barriers[path] = _admit_teardown_locked(path)
        _generations.clear()
        _retired.clear()
        for generation in generations:
            generation.retired = True
    return _teardown_swept_generations(generations, teardown_barriers, active_teardowns)


def close_all_under(directory: str | Path) -> int:
    """Force-close every shared SessionDB whose file lives under *directory*; returns the count.

    Profile delete rmtree (and a same-name recreate) fails while this process still holds
    ``state.db``. Same contract as ``MemoryStore.release_all_under``: a live holder is
    expected to fail afterward; a process that holds none is a no-op returning 0.

    A final ``release()`` can drop the generation and admit teardown before the physical
    close finishes. Wait for those directory-matching barriers even when no generation
    remains, otherwise rmtree still sees the open handle.
    """
    try:
        root = Path(directory).expanduser().resolve()
    except OSError:
        root = Path(directory).expanduser()
    evict_idle_readonly(under=root)
    with contextlib.suppress(Exception):
        from plugins.plugin_storage import close_plugin_db_pool
        close_plugin_db_pool(directory=root)
    teardown_barriers: Dict[Path, _TeardownBarrier] = {}
    with _lock:
        generations = [
            generation
            for generation in list(_generations.values()) + list(_retired.values())
            if _path_is_under(generation.path, root)
        ]
        # Collect by directory, not by remaining generations: a last release already
        # popped the generation and left only ``_tearing_down``.
        active_teardowns = [
            barrier for path, barrier in _tearing_down.items()
            if _path_is_under(path, root)
        ]
        selected_paths = {generation.path for generation in generations}
        for path in selected_paths:
            teardown_barriers[path] = _admit_teardown_locked(path)
        for generation in generations:
            generation.retired = True
            if _generations.get(generation.path) is generation:
                _generations.pop(generation.path, None)
            _retired.pop(id(generation.db), None)
    return _teardown_swept_generations(generations, teardown_barriers, active_teardowns)


def other_generations_for_path(
    db_path: Path, *, exclude: Optional["SessionDB"] = None
) -> List[str]:
    """Describe every other LIVE SessionDB generation THIS process holds for *db_path*.

    The registry is path-keyed, so it can answer the in-process half of "is this store quiet?"
    that a ``/proc`` descriptor scan structurally cannot: that scan skips our own pid, so it only
    ever proves other PROCESSES are away.

    RETIRED generations are deliberately not holders here. A generation is retired only after its
    file was replaced, which is exactly when ``SessionDB`` fences it: every write raises
    ``StateDbReplacedError`` and the close-time checkpoint is disabled, so it is not the live writer
    this gate protects. It also leaves ``_retired`` only when its last holder releases, and a
    gateway handle does not release before shutdown — counting it made ONE inode replacement
    (recovery swap, backup restore, snapshot) skip auto-VACUUM for that path for the rest of the
    process lifetime, turning the unbounded growth this maintenance exists to bound into a
    permanent condition.
    """
    try:
        path = Path(db_path).resolve()
    except OSError:
        path = Path(db_path)
    with _lock:
        return [
            f"in-process live SessionDB generation (refcount {generation.refcount})"
            for generation in _generations.values()
            if generation.db is not exclude
            and generation.path == path
            and not generation.retired
        ]


def live_shared_session_dbs() -> List["SessionDB"]:
    """Snapshot of every live (non-retired) shared SessionDB (refcounts untouched), for
    in-process maintenance. A concurrent final release may close an instance, in which
    case the callee sees ``_conn is None``."""
    with _lock:
        return [g.db for g in _generations.values() if not g.retired]


@contextlib.contextmanager
def borrow_live_shared_session_dbs() -> Iterator[List["SessionDB"]]:
    """Borrow live handles with registry references pinned for the whole block.

    Maintenance must not operate on the unowned snapshot returned by
    :func:`live_shared_session_dbs`: the last real owner could otherwise
    release and physically close the connection between the snapshot and the
    maintenance call. Each borrowed generation gets one temporary reference;
    the ``finally`` block releases it even when maintenance raises.
    """
    with _lock:
        borrowed_generations = [
            generation for generation in _generations.values() if not generation.retired
        ]
        borrowed = [generation.db for generation in borrowed_generations]
        for generation in borrowed_generations:
            generation.refcount += 1
    try:
        yield borrowed
    finally:
        for db in reversed(borrowed):
            release(db)


def stats() -> Dict[str, int]:
    """Registry census for tests and diagnostics (no locks held long)."""
    with _lock:
        writer_stats = {
            "live_generations": len(_generations), "retired_generations": len(_retired),
            "total_refcounts": sum(g.refcount for g in _generations.values()),
        }
    with _ro_pool_lock:
        writer_stats["idle_readonly_handles"] = len(_ro_pool)
    return writer_stats


# ── 按 (resolved_db_path, st_dev, st_ino) 隔离的有界 LRU 只读句柄池 ─────────────
# 每个借出的只读 SessionDB 由调用线程独占使用，close() 时归还空闲池而非物理关闭；
# 检出与归还均校验文件节点 (st_dev, st_ino) 与 PRAGMA schema_version/data_version，
# 既保持多 profile 严格隔离（A→B→A），又避免高频轮询反复打开连接与冷启页面缓存。
_RO_POOL_MAX = 16
_RO_POOL_PER_KEY_MAX = 4
_RO_POOL_IDLE_TTL_S = 120.0


class _ROEntry:
    __slots__ = ("key", "path", "identity", "db", "schema_version", "last_used", "epoch")

    def __init__(
        self,
        key: Tuple[Path, int, int],
        db: "SessionDB",
        schema_version: Optional[int],
        last_used: float,
        epoch: int,
    ) -> None:
        self.key = key
        self.path = key[0]
        self.identity = (key[1], key[2])
        self.db = db
        self.schema_version = schema_version
        self.last_used = last_used
        self.epoch = epoch


_ro_pool_lock = threading.Lock()
_ro_pool: "OrderedDict[int, _ROEntry]" = OrderedDict()
_ro_pool_epoch = 0


def _resolve_main_db_path(raw: str | Path) -> Path:
    text = str(raw)
    for suffix in ("-wal", "-shm"):
        if text.endswith(suffix):
            text = text[:-len(suffix)]
            break
    candidate = Path(text)
    try:
        return candidate.resolve()
    except OSError:
        return candidate


def _pragma_int(conn, pragma: str) -> Optional[int]:
    try:
        row = conn.execute(f"PRAGMA {pragma}").fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None
    except Exception:
        return None


def _physical_close_ro(db: "SessionDB") -> None:
    """真正物理关闭一条只读句柄，确保其底层连接与描述符完全释放。"""
    with contextlib.suppress(Exception):
        db._ro_pool_owned = False
        db._ro_pool_key = None
    _close_quietly(db, "Error closing pooled read-only SessionDB")


def _pop_expired_ro_locked(now: float) -> List["SessionDB"]:
    expired: List["SessionDB"] = []
    for entry_id, entry in list(_ro_pool.items()):
        if now - entry.last_used > _RO_POOL_IDLE_TTL_S:
            _ro_pool.pop(entry_id, None)
            expired.append(entry.db)
    return expired


def acquire_readonly(
    db_path: Path,
    *,
    open_fn: Optional[Callable[[Path], "SessionDB"]] = None,
) -> "SessionDB":
    """按 ``(resolved_db_path, st_dev, st_ino)`` 从有界 LRU 只读池借出只读 ``SessionDB``。"""
    from hermes_state import SessionDB

    raw_path = Path(db_path)
    try:
        path = raw_path.resolve()
    except OSError:
        path = raw_path

    identity = _stat_db_file_identity(path)
    now = time.monotonic()
    key = (path, identity[0], identity[1]) if identity is not None else None

    to_close: List["SessionDB"] = []
    candidate: Optional[_ROEntry] = None
    with _ro_pool_lock:
        to_close.extend(_pop_expired_ro_locked(now))
        if key is not None:
            # 优先复用最近使用过的句柄（页缓存最热）
            for entry_id in reversed(list(_ro_pool.keys())):
                entry = _ro_pool[entry_id]
                if entry.key == key:
                    candidate = _ro_pool.pop(entry_id)
                    break
        epoch = _ro_pool_epoch

    for stale_db in to_close:
        _physical_close_ro(stale_db)

    if candidate is not None:
        db = candidate.db
        conn = getattr(db, "_conn", None)
        valid = False
        if (
            conn is not None
            and db._quarantine_reason() is None
            and _stat_db_file_identity(path) == candidate.identity
        ):
            cur_schema = _pragma_int(conn, "schema_version")
            cur_data = _pragma_int(conn, "data_version")
            if cur_schema is not None and cur_schema == candidate.schema_version and cur_data is not None:
                prev_data = getattr(db, "_ro_last_data_version", None)
                if prev_data is not None and cur_data != prev_data:
                    observe_db_version_change(path, identity=candidate.identity)
                db._ro_last_data_version = cur_data
                valid = True
        if valid:
            return db
        _physical_close_ro(db)

    opener = open_fn if open_fn is not None else (lambda p: SessionDB(db_path=p, read_only=True))
    db = opener(path)
    conn = getattr(db, "_conn", None)
    if (
        type(db) is SessionDB
        and getattr(db, "read_only", False)
        and conn is not None
        and identity is not None
        and _stat_db_file_identity(path) == identity
    ):
        schema_ver = _pragma_int(conn, "schema_version")
        data_ver = _pragma_int(conn, "data_version")
        if schema_ver is not None:
            db._ro_pool_owned = True
            db._ro_pool_key = (path, identity[0], identity[1])
            db._ro_pool_schema_version = schema_ver
            db._ro_pool_epoch = epoch
            db._ro_last_data_version = data_ver
    return db


def release_readonly(db: "SessionDB") -> bool:
    """将借出的只读 ``SessionDB`` 归还至有界 LRU 池；若文件已替换/损坏/正在清理则物理关闭。"""
    if db is None or not getattr(db, "_ro_pool_owned", False):
        return False
    key = getattr(db, "_ro_pool_key", None)
    conn = getattr(db, "_conn", None)
    can_reuse = (
        key is not None
        and conn is not None
        and not getattr(conn, "in_transaction", False)
        and db._quarantine_reason() is None
        and _stat_db_file_identity(key[0]) == (key[1], key[2])
    )
    if can_reuse:
        cur_schema = _pragma_int(conn, "schema_version")
        if cur_schema is None or cur_schema != getattr(db, "_ro_pool_schema_version", None):
            can_reuse = False

    with _lock:
        tearing_down = key is not None and key[0] in _tearing_down
    if tearing_down:
        can_reuse = False

    evicted: List["SessionDB"] = []
    parked = False
    if can_reuse:
        now = time.monotonic()
        with _ro_pool_lock:
            evicted.extend(_pop_expired_ro_locked(now))
            if getattr(db, "_ro_pool_epoch", -1) == _ro_pool_epoch:
                same_key_ids = [eid for eid, e in _ro_pool.items() if e.key == key]
                while len(same_key_ids) >= _RO_POOL_PER_KEY_MAX:
                    oldest_same = same_key_ids.pop(0)
                    removed = _ro_pool.pop(oldest_same, None)
                    if removed is not None:
                        evicted.append(removed.db)
                while len(_ro_pool) >= _RO_POOL_MAX:
                    _eid, oldest = _ro_pool.popitem(last=False)
                    evicted.append(oldest.db)
                _ro_pool[id(db)] = _ROEntry(
                    key=key,
                    db=db,
                    schema_version=getattr(db, "_ro_pool_schema_version", None),
                    last_used=now,
                    epoch=_ro_pool_epoch,
                )
                parked = True

    for old_db in evicted:
        _physical_close_ro(old_db)
    if not parked:
        _physical_close_ro(db)
    return True


def evict_idle_readonly(
    db_path: Optional[str | Path] = None,
    *,
    under: Optional[str | Path] = None,
) -> int:
    """回收空闲只读池中的句柄（支持按单路径、目录子树或全量回收），绝不影响正在借用中的连接。"""
    global _ro_pool_epoch
    target_path = _resolve_main_db_path(db_path) if db_path is not None else None
    under_root: Optional[Path] = None
    if under is not None:
        try:
            under_root = Path(under).expanduser().resolve()
        except OSError:
            under_root = Path(under).expanduser()

    popped: List["SessionDB"] = []
    with _ro_pool_lock:
        if target_path is None and under_root is None:
            _ro_pool_epoch += 1
            popped = [entry.db for entry in _ro_pool.values()]
            _ro_pool.clear()
        elif under_root is not None:
            _ro_pool_epoch += 1
            for entry_id, entry in list(_ro_pool.items()):
                if _path_is_under(entry.path, under_root):
                    _ro_pool.pop(entry_id, None)
                    popped.append(entry.db)
        else:
            _ro_pool_epoch += 1
            for entry_id, entry in list(_ro_pool.items()):
                if entry.path == target_path:
                    _ro_pool.pop(entry_id, None)
                    popped.append(entry.db)

    for db in popped:
        _physical_close_ro(db)
    return len(popped)


atexit.register(evict_idle_readonly)


def release_or_close(db: "SessionDB") -> None:
    """Release a shared instance, or close it when it is not registry-managed. Drop-in for a
    plain ``db.close()``: read-only opens, CLI one-shots and test fakes fall back."""
    if not release(db):
        _close_quietly(db, "release_or_close fallback close failed")
