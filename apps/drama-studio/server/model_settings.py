"""工作区完整模型列表的原子保存适配，复用 Hermes 的密钥与配置写入机制。"""

import atexit
from collections import OrderedDict
import ctypes
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading

from fastapi import APIRouter, HTTPException
from hermes_cli.web_models import CustomEndpointUpdate
from hermes_cli.web_routers import config_env
from hermes_constants import get_hermes_home
from pydantic import BaseModel, ConfigDict, Field


router = APIRouter()


class StudioEndpointUpdate(CustomEndpointUpdate):
    image_model: str | None = None
    image_models: list[str] | None = None


class StudioEndpointState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    enabled: bool


def compression_operators():
    """压缩策略依赖的全部接入标识集合（兼容 v3 多路由列表与旧版 operator_provider）。"""
    path = Path(get_hermes_home()).parent.parent / "studio" / "compression-policy.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    if not isinstance(value, dict):
        return set()
    if value.get("version") == 3 and isinstance(value.get("routes"), list):
        return {
            row["provider"]
            for row in value["routes"]
            if isinstance(row, dict) and isinstance(row.get("provider"), str) and row["provider"]
        }
    operator = value.get("operator_provider")
    return {operator} if isinstance(operator, str) and operator else set()


def compression_operator():
    """返回压缩策略的首条主接入标识，保持兼容既有单接入查询接口。"""
    path = Path(get_hermes_home()).parent.parent / "studio" / "compression-policy.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        return None
    if value.get("version") == 3 and isinstance(value.get("routes"), list) and value["routes"]:
        first = value["routes"][0]
        provider = first.get("provider") if isinstance(first, dict) else None
        return provider if isinstance(provider, str) and provider else None
    return value.get("operator_provider")


def _validate_compression_change(before_config: dict, candidate_config: dict, *, disabling: bool = False) -> None:
    """在保存或停用运营模型接入前，用同一压缩策略解析器校验主模型与备用链完整性。"""
    import profiles as studio_profiles

    home = Path(get_hermes_home()).resolve()
    try:
        policy = studio_profiles._summary_policy(home)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if policy is not None:
        try:
            studio_profiles._summary_route(candidate_config, preferred_provider=policy, strict_all_routes=True)
        except ValueError as exc:
            detail = (
                "上下文压缩正在使用这个接入，停用后压缩主备路由不完整，不能停用。"
                if disabling
                else "上下文压缩策略正在使用被移除的模型或接入，请先调整压缩策略后再修改允许列表。"
            )
            raise HTTPException(status_code=400, detail=detail) from exc
        return
    before_route = studio_profiles._summary_route(before_config)
    if before_route is not None:
        after_route = studio_profiles._summary_route(candidate_config)
        if after_route is None:
            detail = (
                "上下文压缩正在使用这个接入，停用后服务无法找到摘要模型，不能停用。"
                if disabling
                else f"上下文压缩正在使用模型 {studio_profiles._SUMMARY_MODEL}，不能从最后一个启用接入中移除。"
            )
            raise HTTPException(status_code=400, detail=detail)
        before_chain = [(row.get("provider"), row.get("model")) for row in before_route.get("fallback_chain") or []]
        after_models = {row.get("model") for row in after_route.get("fallback_chain") or []}
        if any(model not in after_models for _, model in before_chain):
            detail = (
                "上下文压缩备用链正在使用这个接入，停用后会丢失备用压缩保护，不能停用。"
                if disabling
                else "上下文压缩备用链依赖的模型不能从当前唯一启用接入中移除。"
            )
            raise HTTPException(status_code=400, detail=detail)


def response(config):
    result = config_env._custom_endpoint_response(config)
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    for row in result.get("endpoints", []):
        entry = (config.get("image_gen") or {}).get("studio_endpoints", {}).get(row["id"], {})
        provider = providers.get(row["id"])
        # 员工配置跳过 enabled: false 的接入；后台必须看到同一状态，否则品牌入口会绑到前台不显示的模型上。
        disabled = isinstance(provider, dict) and provider.get("enabled") is False
        row.update(image_model=entry.get("model", ""), image_models=entry.get("models", []), enabled=not disabled)
    return result


@router.get("/api/studio/model-endpoints")
def get_model_endpoints(profile: str):
    if profile != "jubao-drama":
        raise HTTPException(status_code=403, detail="不能读取其他工作区的模型接入。")
    with config_env._config_profile_scope(profile):
        return response(config_env.load_config())


@router.post("/api/studio/model-endpoints")
def save_model_endpoint(body: StudioEndpointUpdate, profile: str):
    # 此路由仅挂到运营后端，外层 ServiceBoundary 验证边缘服务的私有令牌。
    if profile != "jubao-drama":
        raise HTTPException(status_code=403, detail="不能修改其他工作区的模型接入。")
    if (not body.models or len(body.models) > 100 or body.model not in body.models or body.model_details
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,255}", model) for model in body.models)):
        raise HTTPException(status_code=400, detail="需要包含默认模型的完整模型列表。")
    if body.image_models is not None or body.image_model is not None:
        models = body.image_models or []
        model = body.image_model or ""
        if len(models) > 30 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,255}", item) for item in models) or model and model not in models:
            raise HTTPException(status_code=400, detail="图片模型需要包含在图片模型列表中。")
    with config_env._config_profile_scope(profile), config_env._CONFIG_MUTATION_LOCK:
        import copy as _copy

        before_config = config_env.load_config()
        # 先在内存中构造候选配置并完成全部校验（绝不提前改写 .env 凭据文件，确保校验失败时双文件零副作用）。
        candidate_config = _copy.deepcopy(before_config)
        for _pentry in (candidate_config.get("providers") or {}).values():
            if isinstance(_pentry, dict) and _pentry.get("api_key"):
                _pentry["key_env"] = _pentry.get("key_env") or "CANDIDATE_MIGRATED_KEY"
                _pentry.pop("api_key", None)
        submitted_key = body.api_key.strip() if body.api_key is not None else None
        if submitted_key and (
            config_env._ENV_REF_RE.fullmatch(submitted_key)
            or config_env.is_redacted_credential_preview(submitted_key)
        ):
            raise HTTPException(status_code=400, detail=config_env.REDACTED_CREDENTIAL_WRITE_DETAIL)
        dry_body = body.model_copy(update={"api_key": None})
        cand_id, cand_entry = config_env._write_custom_endpoint(candidate_config, dry_body)
        if submitted_key:
            cand_entry["key_env"] = config_env.custom_endpoint_key_env(cand_id)
            cand_entry.pop("api_key", None)
        elif submitted_key is not None:
            cand_entry.pop("key_env", None)
            cand_entry.pop("api_key", None)
        cand_entry["models"] = {m: cand_entry["models"][m] for m in dict.fromkeys(body.models)}
        cand_entry["discover_models"] = False
        _validate_compression_change(before_config, candidate_config, disabling=False)

        config = _copy.deepcopy(before_config)
        endpoint_id, entry = config_env._write_custom_endpoint(config, body)
        if body.image_models is not None or body.image_model is not None:
            models = body.image_models or []
            model = body.image_model or ""
            image_config = config.setdefault("image_gen", {})
            image_config.setdefault("studio_endpoints", {})[endpoint_id] = {"models": list(dict.fromkeys(models)), "model": model}
            if model:
                image_config.update(provider="openai", openai={"provider": endpoint_id, "model": model})
                for platform in ("web", "desktop", "tui"):
                    toolsets = config.setdefault("platform_toolsets", {}).setdefault(platform, ["all"])
                    if "image_gen" not in toolsets:
                        toolsets.append("image_gen")
            elif config.get("image_gen", {}).get("openai", {}).get("provider") == endpoint_id:
                image_config.update(provider="", openai={})
        # 原生表单是追加语义；本工作区编辑的是完整允许列表，保留所选模型的全部元数据。
        entry["models"] = {model: entry["models"][model] for model in dict.fromkeys(body.models)}
        entry["discover_models"] = False
        config_env.save_config(config)
        return {**response(config), "ok": True, "id": endpoint_id}


@router.post("/api/studio/model-endpoints/enabled")
def set_model_endpoint_enabled(body: StudioEndpointState, profile: str):
    # 只切换启用状态：普通保存在原条目上合并字段，会保留这里写入的 enabled。
    if profile != "jubao-drama":
        raise HTTPException(status_code=403, detail="不能修改其他工作区的模型接入。")
    with config_env._config_profile_scope(profile), config_env._CONFIG_MUTATION_LOCK:
        before_config = config_env.load_config()
        config = config_env.load_config()
        providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
        entry = providers.get(body.id)
        row = next((item for item in response(config).get("endpoints", []) if item.get("id") == body.id), None)
        if not isinstance(entry, dict) or row is None:
            raise HTTPException(status_code=404, detail="模型接入不存在，请刷新后重试。")
        if body.enabled:
            entry.pop("enabled", None)
        else:
            if row.get("is_current"):
                raise HTTPException(status_code=400, detail="这是默认接入，员工对话和上下文压缩都依赖它，不能停用。")
            if body.id in compression_operators():
                raise HTTPException(status_code=400, detail="上下文压缩正在使用这个接入，停用后服务无法启动，不能停用。")
            entry["enabled"] = False
            _validate_compression_change(before_config, config, disabling=True)
        config_env.save_config(config)
        return {**response(config), "ok": True, "id": body.id}


_WORKER_PROFILE_RE = re.compile(r"^studio-[a-f0-9]{20}$")
_OFFLINE_MAX_DB_BYTES = 4 * 1024 * 1024 * 1024
_OFFLINE_MAX_WAL_BYTES = 256 * 1024 * 1024
_OFFLINE_SNAP_MAX_ENTRIES = 6
_OFFLINE_SNAP_MAX_TOTAL_BYTES = 6 * 1024 * 1024 * 1024
_OFFLINE_SPILLOVER_FILE_RE = re.compile(r"^call_[A-Za-z0-9_-]{1,128}\.txt$")
_OFFLINE_SPILLOVER_MAX_FILE_BYTES = 4 * 1024 * 1024
_OFFLINE_SPILLOVER_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_OFFLINE_SPILLOVER_MAX_FILES = 16


_NON_JSON_FAILURE_RE = re.compile(
    r"\[TOOL_ERROR\]|(?:APIConnectionError|PermissionError|ValueError|Traceback)|\b(?:Error|Failed):",
    re.IGNORECASE,
)


class _OfflineSnapshotEntry:
    __slots__ = ("key", "stage_dir", "db_path", "size_bytes", "refcount", "evicted", "deleted")

    def __init__(self, key: tuple, stage_dir: Path, db_path: Path, size_bytes: int):
        self.key = key
        self.stage_dir = stage_dir
        self.db_path = db_path
        self.size_bytes = size_bytes
        self.refcount = 1
        self.evicted = False
        self.deleted = False


_OFFLINE_CACHE_LOCK = threading.Lock()
_OFFLINE_BUILD_SEMAPHORE = threading.BoundedSemaphore(4)
_OFFLINE_KEY_LOCKS: dict[tuple, threading.Lock] = {}
_OFFLINE_WAL_CACHE: OrderedDict[tuple, _OfflineSnapshotEntry] = OrderedDict()
_OFFLINE_RETAINED_ENTRIES: set[_OfflineSnapshotEntry] = set()
_OFFLINE_INFLIGHT_BYTES = 0
_OFFLINE_CACHE_ROOT: Path | None = None
_OFFLINE_SNAPSHOT_STATS = {"builds": 0, "hits": 0, "clones": 0}


def _copy_fd_fast(src_handle, dst_handle, expected_size: int, chunk_size: int) -> None:
    """Linux 优先走内核态 copy_file_range 零拷贝，其余平台或跨文件系统安全回退分块复制，严格校验总字节数。"""
    import errno
    import os

    src_handle.seek(0)
    copy_range = getattr(os, "copy_file_range", None)
    if sys.platform.startswith("linux") and callable(copy_range) and expected_size > 0:
        src_fd = src_handle.fileno()
        dst_fd = dst_handle.fileno()
        src_offset = 0
        dst_offset = 0
        try:
            while src_offset < expected_size:
                copied = copy_range(
                    src_fd,
                    dst_fd,
                    min(chunk_size, expected_size - src_offset),
                    offset_src=src_offset,
                    offset_dst=dst_offset,
                )
                if copied <= 0:
                    break
                src_offset += copied
                dst_offset += copied
            if dst_offset == expected_size:
                dst_handle.seek(dst_offset)
                return
            # 长度不符直接回退或抛 503，绝不采纳截断副本。
            raise HTTPException(status_code=503, detail="员工历史数据库正在更新，请稍后重试。")
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise
            dst_handle.seek(0)
            dst_handle.truncate(0)
            src_handle.seek(0)
    shutil.copyfileobj(src_handle, dst_handle, length=chunk_size)
    if dst_handle.tell() != expected_size:
        raise HTTPException(status_code=503, detail="员工历史数据库正在更新，请稍后重试。")


def _get_offline_cache_root() -> Path:
    """在共享锁内单次初始化离线 WAL 快照缓存根目录；chmod 失败时立刻清理未发布的临时目录。"""
    global _OFFLINE_CACHE_ROOT
    with _OFFLINE_CACHE_LOCK:
        if _OFFLINE_CACHE_ROOT is not None and _OFFLINE_CACHE_ROOT.is_dir():
            return _OFFLINE_CACHE_ROOT
        root = Path(tempfile.mkdtemp(prefix="hermes-offline-wal-cache-"))
        try:
            root.chmod(0o700)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
        _OFFLINE_CACHE_ROOT = root
        return root


def _resident_snapshot_bytes_locked() -> int:
    return _OFFLINE_INFLIGHT_BYTES + sum(item.size_bytes for item in _OFFLINE_RETAINED_ENTRIES if not item.deleted)


def _cleanup_offline_wal_cache() -> None:
    global _OFFLINE_CACHE_ROOT, _OFFLINE_INFLIGHT_BYTES
    with _OFFLINE_CACHE_LOCK:
        entries = list(_OFFLINE_RETAINED_ENTRIES | set(_OFFLINE_WAL_CACHE.values()))
        for item in entries:
            item.evicted = True
            item.deleted = True
        _OFFLINE_RETAINED_ENTRIES.clear()
        _OFFLINE_WAL_CACHE.clear()
        _OFFLINE_KEY_LOCKS.clear()
        _OFFLINE_INFLIGHT_BYTES = 0
        root = _OFFLINE_CACHE_ROOT
        _OFFLINE_CACHE_ROOT = None
    for entry in entries:
        shutil.rmtree(entry.stage_dir, ignore_errors=True)
    if root is not None:
        shutil.rmtree(root, ignore_errors=True)


atexit.register(_cleanup_offline_wal_cache)


def _try_darwin_fclonefileat(src_fd: int, dst_path: Path) -> bool:
    """在 macOS APFS 同卷上通过四参数 fclonefileat(src_fd, dst_dirfd, dst, 0) 写时复制已核验主库描述符。"""
    if sys.platform != "darwin":
        return False
    import os

    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        fn = libc.fclonefileat
        fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        fn.restype = ctypes.c_int
        dst_dir_fd = os.open(dst_path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            rc = fn(src_fd, dst_dir_fd, dst_path.name.encode("utf-8"), 0)
            return rc == 0
        finally:
            os.close(dst_dir_fd)
    except Exception:
        return False


def _release_offline_snapshot(entry: _OfflineSnapshotEntry) -> None:
    remove_dir: Path | None = None
    with _OFFLINE_CACHE_LOCK:
        entry.refcount = max(0, entry.refcount - 1)
        if entry.refcount == 0 and entry.evicted and not entry.deleted:
            entry.deleted = True
            _OFFLINE_RETAINED_ENTRIES.discard(entry)
            remove_dir = entry.stage_dir
    if remove_dir is not None:
        shutil.rmtree(remove_dir, ignore_errors=True)


def _evict_idle_snapshots_locked(needed_bytes: int, *, reserve_slot: bool) -> list[Path]:
    """仅回收 refcount == 0 的空闲缓存项；在用淘汰项继续计入驻留字节，直至最后一个读者释放后才扣除。"""
    evict_dirs: list[Path] = []
    for key in list(_OFFLINE_WAL_CACHE.keys()):
        over_count = reserve_slot and len(_OFFLINE_WAL_CACHE) >= _OFFLINE_SNAP_MAX_ENTRIES
        over_bytes = _resident_snapshot_bytes_locked() + needed_bytes > _OFFLINE_SNAP_MAX_TOTAL_BYTES
        if not over_count and not over_bytes:
            break
        candidate = _OFFLINE_WAL_CACHE[key]
        if candidate.refcount > 0:
            # 仍有并发读者持有时仅从命名索引摘除以腾出槽位，但其磁盘空间继续计入驻留总量直至释放。
            if over_count:
                _OFFLINE_WAL_CACHE.pop(key, None)
                _OFFLINE_KEY_LOCKS.pop(key, None)
                candidate.evicted = True
            continue
        _OFFLINE_WAL_CACHE.pop(key, None)
        _OFFLINE_KEY_LOCKS.pop(key, None)
        candidate.evicted = True
        if not candidate.deleted:
            candidate.deleted = True
            _OFFLINE_RETAINED_ENTRIES.discard(candidate)
            evict_dirs.append(candidate.stage_dir)
    return evict_dirs


def _acquire_offline_wal_snapshot(
    cache_key: tuple,
    *,
    dir_fd: int,
    db_handle,
    db_size: int,
    wal_handle,
    wal_size: int,
    verify_source_unchanged,
) -> _OfflineSnapshotEntry:
    """获取或构建经一致性校验的私有只读快照：复制前预留容量并统计构建中/缓存中/在用淘汰副本，杜绝超额驻留。"""
    global _OFFLINE_INFLIGHT_BYTES
    import os
    import sqlite3

    with _OFFLINE_CACHE_LOCK:
        existing = _OFFLINE_WAL_CACHE.get(cache_key)
        if existing is not None and not existing.evicted and not existing.deleted and existing.db_path.is_file():
            existing.refcount += 1
            _OFFLINE_WAL_CACHE.move_to_end(cache_key)
            _OFFLINE_SNAPSHOT_STATS["hits"] += 1
            return existing
        key_lock = _OFFLINE_KEY_LOCKS.setdefault(cache_key, threading.Lock())

    with key_lock:
        reserved_bytes = max(1, db_size + wal_size)
        pre_evict_dirs: list[Path] = []
        with _OFFLINE_CACHE_LOCK:
            existing = _OFFLINE_WAL_CACHE.get(cache_key)
            if existing is not None and not existing.evicted and not existing.deleted and existing.db_path.is_file():
                existing.refcount += 1
                _OFFLINE_WAL_CACHE.move_to_end(cache_key)
                _OFFLINE_SNAPSHOT_STATS["hits"] += 1
                return existing
            pre_evict_dirs = _evict_idle_snapshots_locked(reserved_bytes, reserve_slot=True)
            over_budget = (
                len(_OFFLINE_WAL_CACHE) >= _OFFLINE_SNAP_MAX_ENTRIES
                or _resident_snapshot_bytes_locked() + reserved_bytes > _OFFLINE_SNAP_MAX_TOTAL_BYTES
            )
            if over_budget:
                if _OFFLINE_KEY_LOCKS.get(cache_key) is key_lock:
                    _OFFLINE_KEY_LOCKS.pop(cache_key, None)
            else:
                _OFFLINE_INFLIGHT_BYTES += reserved_bytes

        for old_dir in pre_evict_dirs:
            shutil.rmtree(old_dir, ignore_errors=True)
        if over_budget:
            raise HTTPException(status_code=503, detail="员工历史数据库快照缓存繁忙，请稍后重试。")

        # 预留容量后立即进入统一清理区，确保缓存根目录/临时目录/权限任一步骤失败都能归还字节与键锁。
        stage_dir: Path | None = None
        reservation_released = False
        build_slot_acquired = False
        try:
            cache_root = _get_offline_cache_root()
            stage_dir = Path(tempfile.mkdtemp(prefix="snap-", dir=cache_root))
            os.chmod(stage_dir, 0o700)
            # 限制冷快照复制并发度为 4，避免多管理员并发打开离线大库时同时打满宿主机磁盘 I/O。
            if not _OFFLINE_BUILD_SEMAPHORE.acquire(timeout=15.0):
                raise HTTPException(status_code=503, detail="员工历史数据库快照构建繁忙，请稍后重试。")
            build_slot_acquired = True
            stage_db = stage_dir / "state.db"
            stage_wal = stage_dir / "state.db-wal"
            if _try_darwin_fclonefileat(db_handle.fileno(), stage_db):
                _OFFLINE_SNAPSHOT_STATS["clones"] += 1
            else:
                with open(stage_db, "wb") as dst_db:
                    _copy_fd_fast(db_handle, dst_db, db_size, 8 * 1024 * 1024)
            os.chmod(stage_db, 0o600)
            with open(stage_wal, "wb") as dst_wal:
                _copy_fd_fast(wal_handle, dst_wal, wal_size, 4 * 1024 * 1024)
            os.chmod(stage_wal, 0o600)

            # 在打开私有快照重放日志前再次核对源目录及主库/-wal/-shm 代次签名，确保读取横截面完全一致。
            verify_source_unchanged()

            ckpt_conn = sqlite3.connect(str(stage_db), timeout=5.0, isolation_level=None)
            try:
                busy, _log_frames, _ckpt_frames = ckpt_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if busy:
                    raise HTTPException(status_code=503, detail="员工历史数据库暂不可读。")
            finally:
                ckpt_conn.close()
            for aux_name in ("state.db-wal", "state.db-shm"):
                aux_path = stage_dir / aux_name
                if aux_path.exists():
                    aux_path.unlink()
            os.chmod(stage_db, 0o400)
            final_size = stage_db.stat().st_size

            post_evict_dirs: list[Path] = []
            post_over_budget = False
            with _OFFLINE_CACHE_LOCK:
                _OFFLINE_INFLIGHT_BYTES = max(0, _OFFLINE_INFLIGHT_BYTES - reserved_bytes)
                reservation_released = True
                post_evict_dirs = _evict_idle_snapshots_locked(final_size, reserve_slot=True)
                if _resident_snapshot_bytes_locked() + final_size > _OFFLINE_SNAP_MAX_TOTAL_BYTES:
                    post_over_budget = True
                    if _OFFLINE_KEY_LOCKS.get(cache_key) is key_lock:
                        _OFFLINE_KEY_LOCKS.pop(cache_key, None)
                else:
                    # 若同键已有残留快照，先标记淘汰并在锁外回收，杜绝覆写泄漏临时目录与驻留计数。
                    replaced = _OFFLINE_WAL_CACHE.pop(cache_key, None)
                    if replaced is not None:
                        replaced.evicted = True
                        if replaced.refcount == 0 and not replaced.deleted:
                            replaced.deleted = True
                            _OFFLINE_RETAINED_ENTRIES.discard(replaced)
                            post_evict_dirs.append(replaced.stage_dir)
                    entry = _OfflineSnapshotEntry(cache_key, stage_dir, stage_db, final_size)
                    _OFFLINE_RETAINED_ENTRIES.add(entry)
                    _OFFLINE_WAL_CACHE[cache_key] = entry
                    _OFFLINE_KEY_LOCKS.pop(cache_key, None)
                    _OFFLINE_SNAPSHOT_STATS["builds"] += 1
            for old_dir in post_evict_dirs:
                shutil.rmtree(old_dir, ignore_errors=True)
            if post_over_budget:
                raise HTTPException(status_code=503, detail="员工历史数据库快照缓存繁忙，请稍后重试。")
            return entry
        except BaseException:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            with _OFFLINE_CACHE_LOCK:
                if not reservation_released:
                    _OFFLINE_INFLIGHT_BYTES = max(0, _OFFLINE_INFLIGHT_BYTES - reserved_bytes)
                if _OFFLINE_KEY_LOCKS.get(cache_key) is key_lock:
                    _OFFLINE_KEY_LOCKS.pop(cache_key, None)
            raise
        finally:
            if build_slot_acquired:
                _OFFLINE_BUILD_SEMAPHORE.release()


def _compact_offline_spillover_payload(raw_text: str):
    """将离线员工落盘的超长工具回执压缩为公开回执投影所需的有界摘要字段，与在线路径保持一致状态判定。"""
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            compact: dict = {}
            for key in (
                "ok",
                "success",
                "error",
                "exit_code",
                "retryable",
                "blocked_reason",
                "required_user_action",
                "summary",
                "saved",
                "export_status",
                "export_error",
                "image",
                "document_id",
                "receipt",
                "quality_check",
                "document",
            ):
                if key in parsed and parsed[key] is not None:
                    compact[key] = parsed[key]
            project = parsed.get("project")
            if isinstance(project, dict):
                if project.get("id") == "agent-documents":
                    quality = parsed.get("quality_check") if isinstance(parsed.get("quality_check"), dict) else {}
                    doc = parsed.get("document") if isinstance(parsed.get("document"), dict) else {}
                    receipt = parsed.get("receipt") if isinstance(parsed.get("receipt"), dict) else {}
                    doc_id = next(
                        (
                            val
                            for val in (
                                parsed.get("document_id"),
                                quality.get("document_id"),
                                doc.get("id"),
                                receipt.get("artifact_id"),
                                receipt.get("document_id"),
                            )
                            if isinstance(val, str) and val
                        ),
                        None,
                    )
                    artifacts = project.get("artifacts") if isinstance(project.get("artifacts"), list) else []
                    exports = project.get("exports") if isinstance(project.get("exports"), list) else []
                    compact["project"] = {
                        **project,
                        "artifacts": [row for row in artifacts if isinstance(row, dict) and row.get("id") == doc_id]
                        if doc_id
                        else [],
                        "exports": [
                            row for row in exports if isinstance(row, dict) and row.get("artifact_id") == doc_id
                        ]
                        if doc_id
                        else [],
                    }
                else:
                    compact["project"] = project
            return json.dumps(compact, ensure_ascii=False)
    if len(raw_text) > 4096:
        head = raw_text[:2048]
        tail = raw_text[-1024:]
        fail_match = _NON_JSON_FAILURE_RE.search(raw_text)
        if fail_match and not _NON_JSON_FAILURE_RE.search(head) and not _NON_JSON_FAILURE_RE.search(tail):
            mid = raw_text[max(0, fail_match.start() - 120):min(len(raw_text), fail_match.end() + 280)]
            return f"{head}\n...\n{mid}\n...\n{tail}"
        return f"{head}\n...\n{tail}"
    return raw_text


def _resolve_offline_spillover_messages(messages: list[dict], worker_home: Path, dir_fd: int) -> None:
    """在 dir_fd + O_NOFOLLOW 严格隔离边界内按预算读取离线员工 cache/spillover 回执，消除离线只读误判成功且零泄漏描述符。"""
    import os
    import stat

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    allowed_prefixes = {
        f"{worker_home}/cache/spillover/",
        f"{worker_home.resolve()}/cache/spillover/",
    }
    cache_fd: int | None = None
    spill_fd: int | None = None
    spill_checked = False
    files_read = 0
    bytes_read = 0
    try:
        for row in messages:
            if not isinstance(row, dict) or row.get("role") != "tool":
                continue
            content = row.get("content")
            if not isinstance(content, str) or not content.startswith("<persisted-output>"):
                continue
            if files_read >= _OFFLINE_SPILLOVER_MAX_FILES:
                break
            match = re.search(r"^Full output saved to: (.+)$", content, flags=re.MULTILINE)
            if not match:
                continue
            saved_path = match.group(1).strip()
            filename = next(
                (saved_path[len(prefix):] for prefix in allowed_prefixes if saved_path.startswith(prefix)),
                "",
            )
            if not _OFFLINE_SPILLOVER_FILE_RE.fullmatch(filename):
                continue
            if not spill_checked:
                spill_checked = True
                try:
                    cache_fd = os.open("cache", dir_flags, dir_fd=dir_fd)
                    if not stat.S_ISDIR(os.fstat(cache_fd).st_mode):
                        os.close(cache_fd)
                        cache_fd = None
                        break
                    spill_fd = os.open("spillover", dir_flags, dir_fd=cache_fd)
                    if not stat.S_ISDIR(os.fstat(spill_fd).st_mode):
                        os.close(spill_fd)
                        spill_fd = None
                        os.close(cache_fd)
                        cache_fd = None
                        break
                except OSError:
                    if spill_fd is not None:
                        os.close(spill_fd)
                        spill_fd = None
                    if cache_fd is not None:
                        os.close(cache_fd)
                        cache_fd = None
                    break
            if spill_fd is None:
                break
            try:
                st = os.stat(filename, dir_fd=spill_fd, follow_symlinks=False)
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_nlink != 1
                    or st.st_size <= 0
                    or st.st_size > _OFFLINE_SPILLOVER_MAX_FILE_BYTES
                    or bytes_read + st.st_size > _OFFLINE_SPILLOVER_MAX_TOTAL_BYTES
                ):
                    continue
                fd = os.open(filename, file_flags, dir_fd=spill_fd)
                with os.fdopen(fd, "rb") as handle:
                    fst = os.fstat(handle.fileno())
                    if (
                        not stat.S_ISREG(fst.st_mode)
                        or fst.st_nlink != 1
                        or (fst.st_dev, fst.st_ino, fst.st_size) != (st.st_dev, st.st_ino, st.st_size)
                    ):
                        continue
                    raw_bytes = handle.read(_OFFLINE_SPILLOVER_MAX_FILE_BYTES + 1)
                if len(raw_bytes) > _OFFLINE_SPILLOVER_MAX_FILE_BYTES:
                    continue
                files_read += 1
                bytes_read += len(raw_bytes)
                row["content"] = _compact_offline_spillover_payload(raw_bytes.decode("utf-8", errors="replace"))
            except OSError:
                continue
    finally:
        if spill_fd is not None:
            os.close(spill_fd)
        if cache_fd is not None:
            os.close(cache_fd)


def _read_offline_worker_db(worker_profile: str, reader, *, empty_default):
    """在主控后端严格只读访问离线员工数据库：绝不创建或改写员工目录及 -shm/-wal 任何文件。"""
    from contextlib import closing
    import os
    import sqlite3
    import stat
    import hermes_yaml as yaml
    from hermes_constants import get_default_hermes_root
    from hermes_state import SessionDB, _connect_tracked_db
    from hermes_state_holders import read_only_db_uri
    from utils import is_truthy_value

    class _ImmutableOfflineSessionDB(SessionDB):
        """面向已封存主库或私有合并快照：以 immutable=1 打开，绝不触碰或新建 -shm/-wal。"""

        def _connect_read_only(self, timeout: float) -> sqlite3.Connection:
            conn = _connect_tracked_db(
                read_only_db_uri(self.db_path) + "&immutable=1",
                tracking_path=self.db_path,
                uri=True,
                check_same_thread=False,
                timeout=timeout,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            return conn

    def _sig(st) -> tuple[int, int, int, int, int]:
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def _aux_stat(fd: int, filename: str, label: str):
        try:
            st = os.stat(filename, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise HTTPException(status_code=403, detail=f"员工历史数据库{label}不可信。")
        return st

    if os.environ.get("STUDIO_RESTRICTED_WORKER") == "1":
        raise HTTPException(status_code=403, detail="员工环境不支持此管理接口。")
    if not _WORKER_PROFILE_RE.fullmatch(worker_profile or ""):
        raise HTTPException(status_code=400, detail="员工工作区标识不正确。")
    workers_root = get_default_hermes_root() / "studio-workers"
    worker_home = workers_root / worker_profile
    try:
        if workers_root.exists():
            root_stat = workers_root.lstat()
            if not stat.S_ISDIR(root_stat.st_mode):
                raise HTTPException(status_code=403, detail="员工工作区根目录不可信。")
        if not worker_home.exists() and not worker_home.is_symlink():
            return empty_default()
        home_stat = worker_home.lstat()
        if not stat.S_ISDIR(home_stat.st_mode):
            raise HTTPException(status_code=403, detail="员工工作区路径不可信。")
    except HTTPException:
        raise
    except OSError:
        raise HTTPException(status_code=503, detail="员工工作区暂不可读。") from None

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        dir_fd = os.open(worker_home, dir_flags)
    except FileNotFoundError:
        return empty_default()
    except OSError:
        raise HTTPException(status_code=503, detail="员工工作区暂不可读。") from None

    try:
        dir_info = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_info.st_mode) or (dir_info.st_dev, dir_info.st_ino) != (home_stat.st_dev, home_stat.st_ino):
            raise HTTPException(status_code=403, detail="员工工作区目录身份已变化。")

        try:
            db_lstat = os.stat("state.db", dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return empty_default()
        if not stat.S_ISREG(db_lstat.st_mode) or db_lstat.st_nlink != 1:
            raise HTTPException(status_code=403, detail="员工历史数据库文件不可信。")
        if db_lstat.st_size < 100:
            raise HTTPException(status_code=503, detail="员工历史数据库尚未初始化完成。")
        if db_lstat.st_size > _OFFLINE_MAX_DB_BYTES:
            raise HTTPException(status_code=503, detail="员工历史数据库体积超出离线读取上限，请稍后重试。")

        db_fd = os.open("state.db", file_flags, dir_fd=dir_fd)
        with os.fdopen(db_fd, "rb") as db_handle:
            db_finfo = os.fstat(db_handle.fileno())
            if not stat.S_ISREG(db_finfo.st_mode) or db_finfo.st_nlink != 1 or _sig(db_finfo) != _sig(db_lstat):
                raise HTTPException(status_code=403, detail="员工历史数据库身份已变化。")
            if db_handle.read(16) != b"SQLite format 3\x00":
                raise HTTPException(status_code=503, detail="员工历史数据库格式不可读。")

            wal_stat = _aux_stat(dir_fd, "state.db-wal", "日志文件")
            shm_stat = _aux_stat(dir_fd, "state.db-shm", "索引文件")
            pre_db_sig = _sig(db_finfo)
            pre_wal_sig = _sig(wal_stat) if wal_stat is not None else None
            pre_shm_sig = _sig(shm_stat) if shm_stat is not None else None

            include_subagents = False
            try:
                cfg_stat = os.stat("config.yaml", dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISREG(cfg_stat.st_mode) and cfg_stat.st_nlink == 1 and 0 < cfg_stat.st_size <= 1024 * 1024:
                    cfg_fd = os.open("config.yaml", file_flags, dir_fd=dir_fd)
                    with os.fdopen(cfg_fd, "rb") as cfg_handle:
                        cfg_data = yaml.safe_load(cfg_handle.read(1024 * 1024).decode("utf-8"))
                    if isinstance(cfg_data, dict) and isinstance(cfg_data.get("sessions"), dict):
                        include_subagents = bool(is_truthy_value(cfg_data["sessions"].get("show_subagents")))
            except Exception:
                include_subagents = False
            database = worker_home / "state.db"

            def _verify_all_unchanged() -> None:
                post_home = worker_home.lstat()
                post_db = _aux_stat(dir_fd, "state.db", "文件")
                post_wal = _aux_stat(dir_fd, "state.db-wal", "日志文件")
                post_shm = _aux_stat(dir_fd, "state.db-shm", "索引文件")
                if (
                    not stat.S_ISDIR(post_home.st_mode)
                    or (post_home.st_dev, post_home.st_ino) != (dir_info.st_dev, dir_info.st_ino)
                    or post_db is None
                    or _sig(post_db) != pre_db_sig
                    or (_sig(post_wal) if post_wal is not None else None) != pre_wal_sig
                    or (_sig(post_shm) if post_shm is not None else None) != pre_shm_sig
                ):
                    raise HTTPException(status_code=503, detail="员工历史数据库正在更新，请稍后重试。")

            state_token = hashlib.blake2b(
                repr((pre_db_sig, pre_wal_sig)).encode("utf-8"), digest_size=12
            ).hexdigest()

            if wal_stat is None or wal_stat.st_size == 0:
                with closing(_ImmutableOfflineSessionDB(db_path=database, read_only=True)) as db:
                    conn = getattr(db, "_conn", None)
                    if conn is None or not conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
                    ).fetchone():
                        raise HTTPException(status_code=503, detail="员工历史数据库结构尚未就绪。")
                    result = reader(db, worker_home, dir_fd, include_subagents, state_token)
                _verify_all_unchanged()
                return result

            if wal_stat.st_size > _OFFLINE_MAX_WAL_BYTES:
                raise HTTPException(status_code=503, detail="员工历史数据库存在较大未合并日志，请稍后重试。")

            wal_fd = os.open("state.db-wal", file_flags, dir_fd=dir_fd)
            with os.fdopen(wal_fd, "rb") as wal_handle:
                wal_finfo = os.fstat(wal_handle.fileno())
                if not stat.S_ISREG(wal_finfo.st_mode) or wal_finfo.st_nlink != 1 or _sig(wal_finfo) != pre_wal_sig:
                    raise HTTPException(status_code=503, detail="员工历史数据库正在更新，请稍后重试。")
                cache_key = (str(worker_home), pre_db_sig, pre_wal_sig)
                snap_entry = _acquire_offline_wal_snapshot(
                    cache_key,
                    dir_fd=dir_fd,
                    db_handle=db_handle,
                    db_size=db_finfo.st_size,
                    wal_handle=wal_handle,
                    wal_size=wal_finfo.st_size,
                    verify_source_unchanged=_verify_all_unchanged,
                )
                try:
                    with closing(_ImmutableOfflineSessionDB(db_path=snap_entry.db_path, read_only=True)) as db:
                        conn = getattr(db, "_conn", None)
                        if conn is None or not conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
                        ).fetchone():
                            raise HTTPException(status_code=503, detail="员工历史数据库结构尚未就绪。")
                        result = reader(db, worker_home, dir_fd, include_subagents, state_token)
                    _verify_all_unchanged()
                    return result
                finally:
                    _release_offline_snapshot(snap_entry)
    except HTTPException:
        raise
    except (sqlite3.Error, UnicodeDecodeError, OSError, ValueError):
        raise HTTPException(status_code=503, detail="员工历史数据库暂不可读。") from None
    finally:
        os.close(dir_fd)


@router.get("/api/studio/worker-sessions")
def worker_sessions(
    worker_profile: str,
    limit: int = 100,
    offset: int = 0,
    include_hidden: bool = False,
    include_archived: bool = True,
):
    """在主控后端严格只读读取离线员工历史会话列表：绝不创建、修复、隔离或改写任何员工数据库文件。"""
    from hermes_state_sessions import INTERNAL_LISTING_SOURCES

    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    deny_sources = frozenset(INTERNAL_LISTING_SOURCES)

    def _read_list(db, _worker_home: Path, _dir_fd: int, include_subagents: bool, _state_token: str):
        # 首屏本人快速预读（include_hidden=True）与 session.list 保持同一过滤口径，避免容器就绪后侧栏闪跳；
        # 管理员只读查看沿用原有分页口径不变。
        if include_hidden:
            needed = max(offset + limit, 1)
            fetch_limit = needed + min(max(limit, 8), 32)
            raw_rows = db.list_sessions_rich(
                limit=fetch_limit,
                offset=0,
                order_by_last_active=True,
                compact_rows=True,
                include_pinned=False,
                include_archived=include_archived,
                include_hidden=True,
                exclude_sources=None,
                include_subagents=include_subagents,
            )
            filtered = [r for r in raw_rows if (r.get("source") or "").strip().lower() not in deny_sources]
            if len(filtered) < offset + limit and len(raw_rows) >= fetch_limit:
                expanded = min(max(needed * 2, fetch_limit * 2), 1000)
                raw_rows = db.list_sessions_rich(
                    limit=expanded,
                    offset=0,
                    order_by_last_active=True,
                    compact_rows=True,
                    include_pinned=False,
                    include_archived=include_archived,
                    include_hidden=True,
                    exclude_sources=None,
                    include_subagents=include_subagents,
                )
                filtered = [r for r in raw_rows if (r.get("source") or "").strip().lower() not in deny_sources]
            rows = filtered[offset:offset + limit]
        else:
            rows = db.list_sessions_rich(
                limit=limit,
                offset=offset,
                order_by_last_active=True,
                compact_rows=True,
                include_pinned=False,
                include_archived=include_archived,
                exclude_sources=None,
                include_subagents=include_subagents,
            )
        return {
            "sessions": [
                {
                    "id": row["id"],
                    **({"resolved_id": row["resolved_id"]} if row.get("resolved_id") else {}),
                    "title": row.get("title"),
                    "preview": row.get("preview"),
                    "started_at": row.get("started_at"),
                    "message_count": row.get("message_count"),
                    **({"source": row.get("source") or ""} if include_hidden else {}),
                    "archived": bool(row.get("archived")),
                }
                for row in rows
            ]
        }

    return _read_offline_worker_db(worker_profile, _read_list, empty_default=lambda: {"sessions": []})


@router.get("/api/studio/worker-session-messages")
def worker_session_messages(
    worker_profile: str,
    session_id: str,
    limit: int = 500,
    since_revision: str | None = None,
):
    """在主控后端严格只读读取离线员工单条对话最新一页消息，免去只读查看时冷启动员工容器。"""
    from hermes_cli.web_routers.sessions import _project_for_display

    clean_id = (session_id or "").strip()
    if not clean_id or len(clean_id) > 256 or any(ch in clean_id for ch in "/?#\\\x00"):
        raise HTTPException(status_code=400, detail="员工对话标识格式不正确。")
    page_limit = max(1, min(int(limit or 500), 500))

    def _missing():
        raise HTTPException(status_code=404, detail="对话不存在。")

    def _read_messages(db, worker_home: Path, dir_fd: int, _include_subagents: bool, state_token: str):
        found = db.get_session(clean_id)
        if not found:
            raise HTTPException(status_code=404, detail="对话不存在。")
        tip_id = db.resolve_resume_session_id(clean_id) or clean_id
        revision = f"{state_token}:{tip_id}:{page_limit}"
        if since_revision and since_revision == revision:
            return {
                "session_id": tip_id,
                "unchanged": True,
                "revision": revision,
            }
        rows_plus = db.get_messages(
            tip_id,
            limit=page_limit + 1,
            offset=0,
            latest=True,
            include_compacted=False,
            include_ancestors=True,
        )
        truncated = len(rows_plus) > page_limit
        rows = rows_plus[-page_limit:] if truncated else rows_plus
        projected = _project_for_display(rows, home=worker_home, inline_images=False)
        _resolve_offline_spillover_messages(projected, worker_home, dir_fd)
        return {
            "session_id": tip_id,
            "messages": projected,
            "truncated": truncated,
            "revision": revision,
        }

    return _read_offline_worker_db(worker_profile, _read_messages, empty_default=_missing)
