"""按能力目录加载剧本 Agent，并保存各自的会话绑定。"""

from __future__ import annotations

from pathlib import Path
from contextlib import closing
import sqlite3
import time
import json

from plugins.plugin_storage import plugin_db


_ROOT = Path(__file__).resolve().parent / "skills"
CAPABILITIES = {row["id"]: row for row in json.loads((_ROOT.parent / "capabilities.json").read_text(encoding="utf-8"))}
AGENT_PROFILES = {key: row for key, row in CAPABILITIES.items() if row["kind"] == "agent"}

_BY_SKILL = {
    alias: agent_id
    for agent_id, row in AGENT_PROFILES.items()
    for alias in (row["skill"], row["display_name"], *row.get("legacy_names", []))
}


def agent_for_skill(name: str) -> str | None:
    """把注册技能名和界面展示名映射到同一个剧本 Agent。"""
    if not isinstance(name, str):
        return None
    value = name.strip()
    if ":" in value:
        namespace, value = value.split(":", 1)
        if namespace != "jubao-drama":
            return None
    return _BY_SKILL.get(value)


def display_name(agent_id: str) -> str:
    try:
        return AGENT_PROFILES[agent_id]["display_name"]
    except KeyError:
        raise ValueError("未知剧本 Agent") from None


def own_protocol(session_id) -> bool:
    """所选主 Agent 自带完整流程、格式与收尾规则时，宿主不再叠加通用创作工作流。"""
    agent_id = active_agent(session_id)
    return bool(agent_id and AGENT_PROFILES.get(agent_id, {}).get("own_protocol"))


def active_profile(session_id) -> dict:
    """当前会话所选主 Agent 的能力条目；未选择时为空，调用方按产品默认处理。"""
    return AGENT_PROFILES.get(active_agent(session_id) or "", {})


def _init_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS drama_agent_sessions (
            session_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute("CREATE TABLE IF NOT EXISTS drama_agent_requests (session_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, updated_at REAL NOT NULL)")


def _creative_scope():
    """兼容插件包加载与单文件独立加载两种方式的 creative_scope 获取器。"""
    if __package__:
        from . import creative_scope
        return creative_scope
    import sys
    from importlib.util import module_from_spec, spec_from_file_location
    key = "_jubao_drama_standalone_creative_scope"
    mod = sys.modules.get(key)
    if mod is None:
        spec = spec_from_file_location(key, Path(__file__).resolve().parent / "creative_scope.py")
        assert spec is not None and spec.loader is not None
        mod = module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    return mod


def _table(conn) -> None:
    _creative_scope().ensure_plugin_schema(conn, "drama_agent_sessions", _init_table)


def active_agent(session_id: str) -> str | None:
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    lookup_parent_session_id = _creative_scope().lookup_parent_session_id
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        seen = set()
        while session_id and session_id not in seen and len(seen) < 100:
            seen.add(session_id)
            row = conn.execute("SELECT agent_id FROM drama_agent_sessions WHERE session_id=?", (session_id,)).fetchone()
            if row:
                return row[0] or None
            session_id = lookup_parent_session_id(session_id)
    return None


def activate_agent(session_id: str, agent_id: str, *, replace=False) -> str:
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 256:
        raise ValueError("剧本 Agent 必须绑定到有效会话")
    if agent_id not in AGENT_PROFILES:
        raise ValueError("未知剧本 Agent")
    inherited = active_agent(session_id)
    if inherited and inherited != agent_id and not replace:
        raise ValueError("不能在同一会话混用多个剧本 Agent，请先在用户消息中选择新的 Agent")
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT agent_id FROM drama_agent_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row and row[0] != agent_id and not replace:
            raise ValueError("不能在同一会话混用多个剧本 Agent，请先在用户消息中选择新的 Agent")
        conn.execute(
            "INSERT INTO drama_agent_sessions(session_id, agent_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET agent_id=excluded.agent_id, updated_at=excluded.updated_at",
            (session_id, agent_id, time.time()),
        )
        conn.commit()
    return agent_id


def request_agent(session_id: str, agent_id: str) -> None:
    if agent_id not in AGENT_PROFILES or not isinstance(session_id, str) or not session_id.strip():
        return
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        conn.execute("INSERT INTO drama_agent_requests VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET agent_id=excluded.agent_id, updated_at=excluded.updated_at", (session_id, agent_id, time.time()))
        conn.commit()


def deactivate_agent(session_id: str, agent_id: str) -> None:
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 256:
        raise ValueError("停用 Agent 必须来自有效会话")
    if active_agent(session_id) != agent_id:
        return
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        # 空绑定阻断父会话继承，避免压缩或恢复后又自动启用。
        conn.execute("INSERT INTO drama_agent_sessions VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET agent_id=excluded.agent_id, updated_at=excluded.updated_at",
                     (session_id, "", time.time()))
        conn.execute("DELETE FROM drama_agent_requests WHERE session_id=?", (session_id,))
        conn.commit()


def requested_agent(session_id: str) -> str | None:
    with closing(plugin_db("jubao-drama")) as conn:
        _table(conn)
        row = conn.execute("SELECT agent_id FROM drama_agent_requests WHERE session_id=?", (session_id,)).fetchone()
        return row[0] if row else None


def require_agent(session_id: str) -> str:
    agent_id = active_agent(session_id)
    if not agent_id:
        raise PermissionError("请先调用一个剧本 Agent，再使用剧本创作工具")
    return agent_id


def activation_required() -> bool:
    from hermes_cli.config import load_config_readonly
    config = load_config_readonly()
    return (config.get("studio_security") or {}).get("require_agent_invocation") is True


def register_skills(ctx) -> None:
    for row in CAPABILITIES.values():
        skill_dir = _ROOT / row["skill"]
        skill_md = skill_dir / "SKILL.md"
        if (
            _ROOT.parent.is_symlink()
            or _ROOT.is_symlink()
            or skill_dir.is_symlink()
            or not skill_dir.is_dir()
            or skill_md.is_symlink()
            or not skill_md.is_file()
        ):
            raise FileNotFoundError(f"剧本 Agent 规则缺失或包含不安全符号链接：{skill_md}")
        ctx.register_skill(
            row["skill"], skill_md,
            description=f"{row['display_name']}：{row['description']} 调用后仅在当前会话生效。",
        )
