#!/usr/bin/env python3
"""Session Search Tool - long-term conversation recall over the SQLite session DB.

Single-shape tool; the mode is inferred from the args: DISCOVERY (``query``;
FTS5 deduped by lineage, adaptive detail hydrates only the top result),
SCROLL (``session_id`` + ``around_message_id``; ±window around the anchor),
READ (``session_id`` alone; whole session or head/tail), BROWSE (no args).
No LLM calls — every shape returns actual DB messages.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

from hermes_state_common import _BOUNDARY_END_REASONS
from hermes_time import safe_strftime

# Hidden from browsing/searching — integrations (HERMES_SESSION_SOURCE=tool), delegate
# subagent runs, kanban workers are not the user's history.
_HIDDEN_SESSION_SOURCES = ("kanban", "subagent", "tool")
# Searchable but DEMOTED below interactive sessions: cron vocabulary dominates bare
# BM25 and starves out the user's own sessions ("recall blindness").
# Automation sources that are kept searchable but DEMOTED below interactive sessions in discover ranking.
# Cron jobs run on a schedule and accumulate large volumes of repetitive vocabulary (recurring project
# names, dates, "session", summaries); under bare BM25 they dominate the top-N FTS rows and starve out the
# user's own interactive sessions, producing "recall blindness" where only cron sessions surface (#19434).
# Demoting — not excluding — keeps cron content reachable when it's the only match, while interactive
# sessions always win when both match.
_DEMOTED_SESSION_SOURCES = ("cron",)

# Read-shape per-message content cap. #69334 capped discovery bookends (1200) and
# scroll windows (4000) but left ``_read_session`` returning whole messages, so a
# single archived tool result stored as a message could come back verbatim - one
# read returned 74K chars and took a request from ~50K to ~89K tokens in a step.
# Bounding message COUNT (head/tail) is not enough when content per message is
# unbounded; the agent can scroll around a message for detail (#114344).
_READ_MAX_CONTENT = 2000
# FTS rows scanned before dedup-by-lineage — well above the distinct sessions a query
# returns, so interactive matches buried under cron hits survive the demotion pass.
_DISCOVER_SCAN_LIMIT = 300
# exclude_session_ids: ids already inspected this task; capped so a runaway list can't fan out lineage walks.
_EXCLUDE_SESSION_IDS_CAP = 20
# Relative time bounds: "7d" / "24h" / "2w" = now minus N hours/days/weeks.
_RELATIVE_BOUND_RE = re.compile(r"^(\d+)\s*(h|d|w)$", re.IGNORECASE)
_RELATIVE_UNIT_SECONDS = {"h": 3600, "d": 86400, "w": 604800}
# Raw FTS rows are only a plan input; the response hydrates its own window/bookends.
_DISCOVER_SEARCH_FIELDS = ("id", "session_id", "role", "snippet", "source", "model", "session_started")
_SCOPED_DISCOVER_SEARCH_FIELDS = (*_DISCOVER_SEARCH_FIELDS, "active", "compacted")
# Compaction handoff summaries (agent/context_compressor.py); excluded from bookends.
_COMPACTION_PREFIXES = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY]:")
# /new, /reset, idle/daily expiry and CLI /new ("new_session") end the predecessor WITHOUT
# carrying its transcript forward — unlike compression continuations and live delegation
# children. The store's boundary set, so the two cannot drift.
_FRESH_RESET_END_REASONS = _BOUNDARY_END_REASONS


def _quiet(fn, default, msg, *log_args, with_exc: bool = False):
    """``fn()``, or *default* after debug-logging *msg* (+ the exception when *with_exc*)."""
    try:
        return fn()
    except Exception as e:
        logging.debug(msg, *(log_args + (e,) if with_exc else log_args), exc_info=True)
        return default


def _loud(fn, log_msg, error_prefix, *log_args):
    """``(fn(), None)``, or ``(None, tool_error_json)`` after an error-level log — for DB
    calls whose failure the model must see."""
    try:
        return fn(), None
    except Exception as e:
        logging.error(log_msg, *log_args, e, exc_info=True)
        return None, tool_error(f"{error_prefix}: {e}", success=False)


def _format_timestamp(ts: Union[int, float, str, None]) -> str:
    """Unix timestamp -> readable date; ISO strings pass through; "unknown" for None."""
    if ts is None:
        return "unknown"
    if isinstance(ts, str) and not ts.replace(".", "").replace("-", "").isdigit():
        return ts
    return _quiet(lambda: safe_strftime(datetime.fromtimestamp(float(ts)), "%B %d, %Y at %I:%M %p"), str(ts),
                  "Failed to format timestamp %s: %s", ts, with_exc=True)


def _get_session_meta(db, session_id: str) -> dict:
    """``db.get_session`` that degrades to ``{}`` on error."""
    return _quiet(lambda: db.get_session(session_id), None,
                  "get_session failed for %s: %s", session_id, with_exc=True) or {}


def _session_meta_block(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {"when": _format_timestamp(meta.get("started_at")), "source": meta.get("source"),
            "model": meta.get("model"), "title": meta.get("title")}


def _ok(**payload) -> str:
    return json.dumps({"success": True, **payload}, ensure_ascii=False)


def _is_compaction_summary(content: Any) -> bool:
    if isinstance(content, str):
        return content.lstrip().startswith(_COMPACTION_PREFIXES)
    if isinstance(content, list):
        parts = [
            p.get("text", "") if isinstance(p, dict) else (p if isinstance(p, str) else "")
            for p in content
        ]
        joined = " ".join(t for t in parts if isinstance(t, str) and t).lstrip()
        return bool(joined) and joined.startswith(_COMPACTION_PREFIXES)
    return False


def _non_summary_sql(alias: str = "") -> str:
    return (
        f"NOT (COALESCE({alias}_compressed_summary, 0) = 1 "
        f"OR LTRIM(COALESCE({alias}content, '')) LIKE '[CONTEXT COMPACTION%' "
        f"OR LTRIM(COALESCE({alias}content, '')) LIKE '[CONTEXT SUMMARY]:%' "
        f"OR (substr(CAST({alias}content AS BLOB), 1, 6) = CAST(char(0) || 'json:' AS BLOB) AND ("
        f"CAST(substr(CAST({alias}content AS BLOB), 7) AS TEXT) LIKE '%[CONTEXT COMPACTION%' "
        f"OR CAST(substr(CAST({alias}content AS BLOB), 7) AS TEXT) LIKE '%[CONTEXT SUMMARY]:%')))"
    )


def _resolve_to_parent(db, session_id: str) -> tuple[str, bool]:
    """Walk parent_session_id to the root -> ``(root_id, has_compression_hop)``; the flag
    separates a compression-split lineage (parent summarised away) from a delegation
    lineage (child still visible to the parent)."""
    visited: set[str] = set()
    cur, has_compression = session_id, False
    while cur and cur not in visited:
        visited.add(cur)
        s = _get_session_meta(db, cur)
        has_compression = has_compression or s.get("end_reason") == "compression"
        if not s.get("parent_session_id"):
            break
        cur = s["parent_session_id"]
    return cur, has_compression


def _resolve_lineage(db, session_id: str) -> str:
    return _resolve_to_parent(db, session_id)[0]


def _parse_iso_bound(value: Optional[str]) -> Optional[int]:
    """Parse an ISO date/datetime OR a relative duration into a UTC unix timestamp.

    ISO: a date-only value (``YYYY-MM-DD``) is midnight UTC on that day (the SQL
    ``before`` predicate is exclusive, so ``before=2026-07-01`` keeps June and drops
    July 1 00:00). Relative: ``"7d"``, ``"24h"``, ``"2w"`` = now minus N
    hours/days/weeks, so ``after="7d"`` is the last week and ``before="7d"`` is
    everything older than a week.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if rel := _RELATIVE_BOUND_RE.match(text):
        return int(time.time()) - int(rel.group(1)) * _RELATIVE_UNIT_SECONDS[rel.group(2).lower()]
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"invalid time bound: {value!r} (expected ISO date/datetime like "
                         "2026-07-01, or a relative duration like 7d, 24h, 2w)") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _coerce_started_ts(value: Any) -> Optional[int]:
    """``sessions.started_at`` as an int unix timestamp (numeric or ISO text); None if unusable."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    try:
        return int(float(text))
    except (TypeError, ValueError):
        pass
    try:
        return _parse_iso_bound(text)
    except ValueError:
        return None


def _in_time_window(started_ts: Optional[int], after_ts: Optional[int], before_ts: Optional[int]) -> bool:
    """``after_ts <= started_ts < before_ts``; an unknown start fails any bound."""
    if after_ts is None and before_ts is None:
        return True
    if started_ts is None:
        return False
    return (after_ts is None or started_ts >= after_ts) and (before_ts is None or started_ts < before_ts)


def _normalize_exclude_session_ids(raw: Any) -> List[str]:
    """Deduped, stripped session ids from a str or list, capped at ``_EXCLUDE_SESSION_IDS_CAP``."""
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, (list, tuple)) else []
    out: List[str] = []
    for item in items:
        sid = item.strip() if isinstance(item, str) else ""
        if sid and sid not in out:
            out.append(sid)
        if len(out) >= _EXCLUDE_SESSION_IDS_CAP:
            break
    return out


def _excluded_lineage_roots(db, exclude_session_ids: List[str]) -> set[str]:
    """The excluded ids plus their lineage roots, so a child id also hides its parent chain."""
    roots: set[str] = set()
    for sid in exclude_session_ids:
        roots.add(sid)
        roots.add(_resolve_lineage(db, sid) or sid)
    return roots


def _same_lineage(db, a: str, b: str) -> bool:
    a_root = _resolve_lineage(db, a)
    return bool(a_root and a_root == _resolve_lineage(db, b))


def _session_left_live_context(db, session_id: str) -> bool:
    """True when the transcript left everyone's live context: ``compression``
    (summarised into the child) or a fresh reset (child starts empty). Live delegation
    children (``end_reason is None``) and ``branched`` parents (copied verbatim into
    the branch) ARE the current context, so they stay excluded from recall."""
    end_reason = (session_id and _get_session_meta(db, session_id).get("end_reason")) or None
    return end_reason == "compression" or end_reason in _FRESH_RESET_END_REASONS


def _is_active_current_session(db, session_id: Optional[str], current_session_id: Optional[str]) -> bool:
    """判断目标会话是否仍处于调用方当前的活跃上下文谱系中（未经过压缩轮转或重置切分）。"""
    if not session_id or not current_session_id:
        return False
    return _same_lineage(db, session_id, current_session_id) and not _session_left_live_context(db, session_id)


def _is_explicit_fork_meta(meta: Dict[str, Any]) -> bool:
    if meta.get("source") == "tool":
        return True
    cfg = meta.get("model_config")
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            cfg = None
    if not isinstance(cfg, dict):
        return False
    markers = (cfg.get("_branched_from"), cfg.get("_delegate_from"), cfg.get("_reset_from"))
    parent_id = meta.get("parent_session_id")
    return parent_id in markers if parent_id else any(m is not None for m in markers)


def _allowed_target_sessions(db, target_session_id: str) -> List[str]:
    """返回目标会话及其合法压缩续接链（排除显式分支、子代理派生与重置分叉）。"""
    meta = _get_session_meta(db, target_session_id)
    if not meta:
        return []
    if hasattr(db, "_is_compression_child_row") and hasattr(db, "get_compression_chain"):
        root = meta
        seen = {target_session_id}
        while _quiet(lambda: db._is_compression_child_row(root), False, "compression child check failed"):
            parent_id = root.get("parent_session_id") or ""
            parent = _get_session_meta(db, parent_id)
            if not parent or parent.get("id") in seen:
                break
            root = parent
            seen.add(root["id"])
        chain = _quiet(lambda: db.get_compression_chain(root["id"]), [target_session_id], "get_compression_chain failed")
        return chain if target_session_id in chain else [target_session_id]
    # 轻量桩对象回退：仅沿 end_reason == 'compression' 且非显式分支的父链上溯。
    cur = meta
    chain_up = [target_session_id]
    seen_up = {target_session_id}
    while not _is_explicit_fork_meta(cur) and cur.get("parent_session_id"):
        parent = _get_session_meta(db, cur["parent_session_id"])
        if not parent or parent.get("id") in seen_up or parent.get("end_reason") != "compression":
            break
        seen_up.add(parent["id"])
        chain_up.append(parent["id"])
        cur = parent
    return list(reversed(chain_up))


def _live_context_session_ids(db, current_session_id: Optional[str]) -> List[str]:
    """返回当前活跃上下文谱系中所有尚未脱离上下文的会话 ID（用于在 SQL LIMIT 前过滤活跃行）。"""
    if not current_session_id:
        return []
    root = _resolve_lineage(db, current_session_id) or current_session_id
    candidates: List[str] = []
    if hasattr(db, "_read_ctx"):
        def _tree():
            with db._read_ctx() as conn:
                rows = conn.execute(
                    """WITH RECURSIVE tree(id) AS (
                           SELECT ?
                           UNION
                           SELECT s.id FROM sessions s JOIN tree t ON s.parent_session_id = t.id
                       )
                       SELECT id FROM tree LIMIT 100""",
                    (root,),
                ).fetchall()
                return [str(r["id"]) for r in rows if r["id"]]
        candidates = _quiet(_tree, [], "live context lineage tree lookup failed")
    if current_session_id not in candidates:
        candidates.append(current_session_id)
    if root not in candidates:
        candidates.append(root)
    return [
        sid for sid in dict.fromkeys(candidates)
        if _same_lineage(db, sid, current_session_id) and not _session_left_live_context(db, sid)
    ]


def _get_message_storage_state(db, message_id) -> Optional[Dict[str, Any]]:
    """Owning session and lightweight visibility flags for *message_id* (never loads content)."""
    def _lookup():
        with db._lock:
            return db._conn.execute(
                "SELECT session_id, active, compacted, _compressed_summary FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
    row = message_id and _quiet(_lookup, None, "message storage-state lookup failed for %s", message_id)
    return dict(row) if row else None


def _is_anchor_compaction_summary(db, anchor_state: Optional[Dict[str, Any]], message_id: int) -> bool:
    """仅在处理翻页锚点时按需判定该行是否为压缩交接摘要，避免常规查询加载大正文。"""
    if not anchor_state:
        return False
    if anchor_state.get("_compressed_summary"):
        return True
    def _probe():
        with db._lock:
            row = db._conn.execute(
                "SELECT substr(LTRIM(COALESCE(content, '')), 1, 96) AS head, "
                "substr(CAST(content AS BLOB), 1, 6) = CAST(char(0) || 'json:' AS BLOB) AS is_json "
                "FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            if not row:
                return False
            head = row["head"] or ""
            if _is_compaction_summary(head):
                return True
            if row["is_json"] and hasattr(db, "_decode_content"):
                full = db._conn.execute("SELECT content FROM messages WHERE id = ?", (message_id,)).fetchone()
                return bool(full and _is_compaction_summary(db._decode_content(full["content"])))
            return False
    return bool(_quiet(_probe, False, "anchor summary check failed for %s", message_id))


def _rebind_superseded_compaction_duplicate(db, session_id: str, message_id: int) -> Optional[int]:
    """仅当旧行（active=0, compacted=0）存在唯一一条同持久消息身份（message_uid 或精确时间戳+显示身份）
    的已压缩归档克隆（active=0, compacted=1）时透明重绑；真正 /rewind 撤销后重发同文的消息因时间戳与
    message_uid 均不同，或匹配不唯一时一律返回 None 保持隐藏。"""
    def _find():
        with db._lock:
            rows = db._conn.execute(
                """SELECT DISTINCT c.id
                   FROM messages orig
                   JOIN messages c
                     ON c.session_id = orig.session_id
                    AND c.id > orig.id
                    AND c.role = orig.role
                    AND c.content IS orig.content
                    AND c.active = 0
                    AND c.compacted = 1
                    AND (
                        (orig.message_uid IS NOT NULL AND orig.message_uid != '' AND c.message_uid = orig.message_uid)
                        OR (
                            orig.timestamp IS NOT NULL
                            AND c.timestamp = orig.timestamp
                            AND orig.display_identity IS NOT NULL
                            AND c.display_identity = orig.display_identity
                        )
                    )
                   WHERE orig.id = ? AND orig.session_id = ? AND orig.active = 0 AND orig.compacted = 0
                   ORDER BY c.id ASC
                   LIMIT 2""",
                (message_id, session_id),
            ).fetchall()
            return int(rows[0]["id"]) if len(rows) == 1 else None
    return _quiet(_find, None, "superseded compaction duplicate lookup failed for %s", message_id)


def _rebind_compaction_summary_seam(db, session_id: str, summary_message_id: int,
                                    *, compacted_only: bool = True) -> Optional[int]:
    """将压缩摘要转接锚点重绑到最近一条可翻阅的非摘要归档正文（优先向上紧邻，若位于会话首部则向下紧邻）。"""
    vis_clause = "active = 0 AND compacted = 1" if compacted_only else "(active = 1 OR compacted = 1)"
    non_summary = _non_summary_sql()
    def _find():
        with db._lock:
            prev_row = db._conn.execute(
                f"SELECT id FROM messages WHERE session_id = ? AND id < ? AND {vis_clause} AND {non_summary} "
                "ORDER BY id DESC LIMIT 1",
                (session_id, summary_message_id),
            ).fetchone()
            if prev_row:
                return int(prev_row["id"])
            next_row = db._conn.execute(
                f"SELECT id FROM messages WHERE session_id = ? AND id > ? AND {vis_clause} AND {non_summary} "
                "ORDER BY id ASC LIMIT 1",
                (session_id, summary_message_id),
            ).fetchone()
            return int(next_row["id"]) if next_row else None
    return _quiet(_find, None, "compaction summary seam lookup failed for %s", summary_message_id)


def _visible_messages_around(db, session_id: str, around_message_id: int, window: int = 5,
                             *, compacted_only: bool = False) -> Dict[str, Any]:
    """围绕锚点读取可见消息窗口：在截窗与计数前统一排除撤销/旧克隆行及压缩交接摘要行；
    在当前活跃会话内检索归档历史时仅限 compacted=1 行，避免窗口跨越分界线或卡在历史摘要处。"""
    if not hasattr(db, "_read_ctx") or not hasattr(db, "_row_to_message_dict"):
        return db.get_messages_around(session_id, around_message_id, window=window)
    window = max(window, 0)
    base_vis = "active = 0 AND compacted = 1" if compacted_only else "(active = 1 OR compacted = 1)"
    vis_clause = f"{base_vis} AND {_non_summary_sql()}"
    with db._read_ctx() as conn:
        if not conn.execute(
            f"SELECT 1 FROM messages WHERE id = ? AND session_id = ? AND {vis_clause} LIMIT 1",
            (around_message_id, session_id),
        ).fetchone():
            return {"window": [], "messages_before": 0, "messages_after": 0}
        before_rows = conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND id <= ? AND {vis_clause} ORDER BY id DESC LIMIT ?",
            (session_id, around_message_id, window + 1),
        ).fetchall()
        after_rows = conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND id > ? AND {vis_clause} ORDER BY id ASC LIMIT ?",
            (session_id, around_message_id, window),
        ).fetchall()
    window_msgs = [
        msg
        for r in (*reversed(before_rows), *after_rows)
        if not _is_compaction_summary((msg := db._row_to_message_dict(r, warn_context="get_messages_around", summary_flag=False)).get("content"))
    ]
    anchor_idx = next((idx for idx, m in enumerate(window_msgs) if m.get("id") == around_message_id), -1)
    if anchor_idx < 0:
        return {"window": [], "messages_before": 0, "messages_after": 0}
    return {
        "window": window_msgs,
        "messages_before": anchor_idx,
        "messages_after": max(0, len(window_msgs) - anchor_idx - 1),
    }


def _visible_anchored_view(db, session_id: str, around_message_id: int, window: int = 5, bookend: int = 3,
                           *, compacted_only: bool = False) -> Dict[str, Any]:
    """带首尾摘录的可见消息窗口：在 SQL 截窗前排除撤销/旧克隆行与压缩摘要行。"""
    if not hasattr(db, "_read_ctx") or not hasattr(db, "_row_to_message_dict"):
        return db.get_anchored_view(session_id, around_message_id, window=window, bookend=bookend)
    bookend = max(bookend, 0)
    primitive = _visible_messages_around(db, session_id, around_message_id, window=window, compacted_only=compacted_only)
    window_rows = primitive["window"]
    if not window_rows:
        return {"window": [], "messages_before": 0, "messages_after": 0, "bookend_start": [], "bookend_end": []}
    keep_roles = ("user", "assistant")
    filtered_window = [m for m in window_rows if m.get("id") == around_message_id or m.get("role") in keep_roles]
    base_vis = "active = 0 AND compacted = 1" if compacted_only else "(active = 1 OR compacted = 1)"
    vis_clause = f"{base_vis} AND {_non_summary_sql()}"
    bookend_start_rows: List[Any] = []
    bookend_end_rows: List[Any] = []
    if bookend > 0:
        with db._read_ctx() as conn:
            def _fetch_bookend(op: str, boundary_id: int, order: str):
                return conn.execute(
                    f"SELECT * FROM messages WHERE session_id = ? AND id {op} ? "
                    f"AND role IN ('user', 'assistant') AND {vis_clause} AND octet_length(content) > 0 "
                    f"ORDER BY id {order} LIMIT ?",
                    (session_id, boundary_id, bookend),
                ).fetchall()
            bookend_start_rows = _fetch_bookend("<", window_rows[0]["id"], "ASC")
            bookend_end_rows = list(reversed(_fetch_bookend(">", window_rows[-1]["id"], "DESC")))
    hydrate = lambda row: db._row_to_message_dict(row, warn_context="get_anchored_view", summary_flag=False)
    return {
        "window": filtered_window,
        "messages_before": primitive["messages_before"],
        "messages_after": primitive["messages_after"],
        "bookend_start": [hydrate(r) for r in bookend_start_rows],
        "bookend_end": [hydrate(r) for r in bookend_end_rows],
    }


def _is_compacted_state(state: Optional[Dict[str, Any]]) -> bool:
    """Compaction archives are ``active=0, compacted=1``; rewind/undo rows are
    ``active=0, compacted=0`` and must stay hidden."""
    return state is not None and state["active"] == 0 and state["compacted"] == 1


def _is_compacted_message(db, message_id) -> bool:
    """True for a compaction-archived row: no longer in live context, so discoverable
    even on the current session. False on any error."""
    return _is_compacted_state(_get_message_storage_state(db, message_id))


def _shape_message(m: Dict[str, Any], anchor_id: Optional[int] = None,
                   max_content_len: Optional[int] = None) -> Dict[str, Any]:
    """Slim a message row; keeps ``content`` even when empty or structured (multimodal list)."""
    content = m.get("content")
    if isinstance(content, str) and "\x1b" in content:  # archived terminal output carries ANSI
        from tools.ansi_strip import strip_ansi
        content = strip_ansi(content)
    entry = {"id": m.get("id"), "role": m.get("role"), "content": content, "timestamp": m.get("timestamp")}
    entry.update({k: m.get(k) for k in ("tool_name", "tool_calls", "tool_call_id") if m.get(k)})
    if anchor_id is not None and m.get("id") == anchor_id:
        entry["anchor"] = True
    if max_content_len:
        if isinstance(content, str) and len(content) > max_content_len:
            entry.update(content=content[:max_content_len] + "…", content_truncated=True,
                         original_content_chars=len(content))
        elif isinstance(content, list):
            truncated_any = False
            orig_chars = 0
            shaped_parts: List[Any] = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text_val = part["text"]
                    orig_chars += len(text_val)
                    if len(text_val) > max_content_len:
                        shaped_parts.append({**part, "text": text_val[:max_content_len] + "…"})
                        truncated_any = True
                    else:
                        shaped_parts.append(part)
                else:
                    shaped_parts.append(part)
            if truncated_any:
                entry.update(content=shaped_parts, content_truncated=True, original_content_chars=orig_chars)
    return {k: v for k, v in entry.items() if v is not None or k == "content"}


def _session_link(session_id: str, profile: str = None) -> str:
    """The reference the agent writes for a session — same value the desktop composer
    emits, so it renders as a titled link. The profile segment is omitted when it
    can't be named confidently (a bare id still resolves, just not across profiles)."""
    def _active():
        from hermes_cli.profiles import get_active_profile_name
        resolved = get_active_profile_name()
        return "" if resolved == "custom" else resolved
    name = (profile or "").strip() or _quiet(_active, "", "get_active_profile_name failed for session link")
    return f"@session:{name}/{session_id}" if name else f"@session:{session_id}"


def _discovery_entry(lineage_root: Optional[str], **fields) -> Dict[str, Any]:
    """Canonical key order; ``parent_session_id`` set when the hit lives in a child."""
    entry = {k: fields[k] for k in (
        "session_id", "when", "source", "model", "title", "matched_role", "match_message_id", "snippet",
        "bookend_start", "messages", "bookend_end", "messages_before", "messages_after", "detail")}
    if lineage_root and lineage_root != entry["session_id"]:
        entry["parent_session_id"] = lineage_root
    return entry


def _title_match_result(db, query: str, current_lineage_root: Optional[str]) -> Optional[Dict[str, Any]]:
    """Discovery-shaped result when the query matches a session title, else None."""
    title_query = query.strip().strip("`'\"")  # models often quote a remembered title
    session_id = title_query and _quiet(lambda: db.resolve_session_by_title(title_query), None,
                                        "resolve_session_by_title failed for %r", title_query)
    if not session_id:
        return None
    lineage_root = _resolve_lineage(db, session_id)
    # Same-lineage title hits are in-context only while the session is live;
    # /new-reset and compression-ended parents are not.
    if current_lineage_root and lineage_root == current_lineage_root and not _session_left_live_context(db, session_id):
        return None
    session_meta = _quiet(lambda: db.get_session(lineage_root) or db.get_session(session_id), None,
                          "get_session failed for title match %s", session_id) or {}
    if session_meta.get("source") in _HIDDEN_SESSION_SOURCES:
        return None
    messages = _quiet(lambda: db.get_messages(session_id), [], "get_messages failed for title match %s", session_id)
    anchor_id = messages[0].get("id") if messages else None
    view = {} if anchor_id is None else _quiet(
        lambda: db.get_anchored_view(session_id, anchor_id, window=5, bookend=3), {},
        "get_anchored_view failed for title match %s/%s", session_id, anchor_id)
    title = session_meta.get("title") or title_query
    # Same caps as FTS hits (_bookend / _hydrate_hit): a title match is a discovery entry too.
    def shape(key, fallback, anchor=None, max_content_len=1200):
        return [_shape_message(m, anchor_id=anchor, max_content_len=max_content_len)
                for m in (view.get(key) or fallback)]
    return {**_discovery_entry(
        lineage_root, session_id=session_id, when=_format_timestamp(session_meta.get("started_at")),
        source=session_meta.get("source", "unknown"), model=session_meta.get("model") or "unknown",
        title=title, matched_role="session_title", match_message_id=anchor_id,
        snippet=f"Session title matched: {title}",
        bookend_start=shape("bookend_start", messages[:3]),
        messages=shape("window", messages[:5], anchor_id, max_content_len=4000),
        bookend_end=shape("bookend_end", messages[-3:]), messages_before=view.get("messages_before", 0),
        messages_after=view.get("messages_after", max(len(messages) - 5, 0)), detail="full"),
        "_lineage_root": lineage_root}


def _discover_payload(db, query: str, detail: str, results: list, *, current_session_excluded: bool = False,
                      **extra) -> str:
    """Discovery response; notes FTS backfill progress so the agent can explain thin
    results instead of treating them as ground truth."""
    status = _quiet(db.fts_rebuild_status, None, "fts_rebuild_status failed")
    rebuild = {} if status is None else {"index_rebuild": {"percent": status["percent"], "note": (
        f"The search index is rebuilding in the background ({status['percent']}% done, "
        f"{status['indexed']:,} of {status['total']:,} messages). Results from older messages "
        f"may be incomplete until it finishes.")}}
    # A memory write and a conversation search are separate surfaces.  Make the
    # index state explicit so an empty result during a deferred backfill is not
    # treated as proof that the write failed.  ``index_pending`` is intentionally
    # present for every discovery response (including a definitive miss).
    payload = dict(mode="discover", query=query, detail=detail, results=results, count=len(results),
                   index_pending=status is not None, **extra, **rebuild)
    if status is not None and not current_session_excluded and not results:
        payload["message"] = (payload.get("message", "") + " The search index is rebuilding; "
                              "this empty result may be incomplete until the rebuild finishes.").strip()
    if current_session_excluded and not results:
        # Inline callers pass their live session id.  Its rows are deliberately
        # omitted from recall because they are already in the model context; this
        # is distinct from an index miss and should be visible to the model.
        payload.update(
            current_session_excluded=True,
            not_found_reason="current_session_excluded",
            message=("No matching sessions found outside the current session. "
                     "The matching messages are already in the active context; "
                     "session_search only returns prior conversation history."),
        )
    return _ok(**payload)


def _bookend(view: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
    return [_shape_message(m, max_content_len=1200) for m in (view.get(key) or [])
            if not _is_compaction_summary(m.get("content"))]


def _hydrate_hit(db, lineage_root: str, match_info: Dict[str, Any], result_detail: str,
                 current_session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Discovery result from a surviving FTS row; None (dropped) if the view can't load."""
    hit_sid, msg_id = match_info.get("session_id") or lineage_root, match_info.get("id")
    compacted_only = _is_active_current_session(db, hit_sid, current_session_id)
    try:
        view = _visible_anchored_view(db, hit_sid, msg_id, window=5, bookend=3, compacted_only=compacted_only)
    except Exception as e:
        logging.warning("get_anchored_view failed for %s/%s: %s", hit_sid, msg_id, e, exc_info=True)
        return None
    if not view.get("window"):
        return None
    session_meta, full = _get_session_meta(db, lineage_root), result_detail == "full"
    return _discovery_entry(
        lineage_root, session_id=hit_sid,
        when=_format_timestamp(session_meta.get("started_at") or match_info.get("session_started")),
        source=session_meta.get("source") or match_info.get("source", "unknown"),
        model=session_meta.get("model") or match_info.get("model") or "unknown",
        title=session_meta.get("title") or None, matched_role=match_info.get("role"),
        match_message_id=msg_id, snippet=match_info.get("snippet") or "",
        bookend_start=_bookend(view, "bookend_start") if full else [],
        messages=[_shape_message(m, anchor_id=msg_id, max_content_len=4000)
                  for m in (view.get("window") or []) if full or m.get("id") == msg_id],
        bookend_end=_bookend(view, "bookend_end") if full else [],
        messages_before=view.get("messages_before", 0), messages_after=view.get("messages_after", 0),
        detail=result_detail)


def _discover(db, query: str, role_filter: Optional[List[str]], limit: int, sort: Optional[str],
              detail: str, current_session_id: str = None, link_profile: str = None,
              after_ts: Optional[int] = None, before_ts: Optional[int] = None,
              exclude_session_ids: Optional[List[str]] = None,
              target_session_id: Optional[str] = None) -> str:
    """Discovery shape: FTS5 plus adaptive or full result hydration."""
    if target_session_id and not _get_session_meta(db, target_session_id):
        return tool_error(f"session_id not found: {target_session_id}", success=False)
    allowed_target_sids = _allowed_target_sessions(db, target_session_id) if target_session_id else None
    allowed_target_set = set(allowed_target_sids) if allowed_target_sids is not None else None
    current_lineage_root = _resolve_lineage(db, current_session_id) if current_session_id else None
    live_context_sids = _live_context_session_ids(db, current_session_id)
    excluded_roots = _excluded_lineage_roots(db, exclude_session_ids or [])
    title_result = None if target_session_id else _title_match_result(db, query, current_lineage_root)
    # FTS rows are time-bounded in SQL (_search_filter_clauses); the title match bypasses that
    # query, so it is the one place the window is re-checked in Python.
    if title_result:
        title_sid, title_root = title_result["session_id"], title_result.get("_lineage_root") or title_result["session_id"]
        title_started = _coerce_started_ts((_get_session_meta(db, title_root) or _get_session_meta(db, title_sid)).get("started_at"))
        if {title_sid, title_root} & excluded_roots or not _in_time_window(title_started, after_ts, before_ts):
            title_result = None
    supports_scoped = bool(getattr(db, "_SUPPORTS_SCOPED_DISCOVER_FILTERS", False))
    effective_roles = role_filter or ["user", "assistant"]
    search_kwargs: Dict[str, Any] = dict(
        query=query, role_filter=effective_roles, exclude_sources=list(_HIDDEN_SESSION_SOURCES),
        limit=_DISCOVER_SCAN_LIMIT, offset=0, sort=sort,
        fields=_SCOPED_DISCOVER_SEARCH_FIELDS if supports_scoped else _DISCOVER_SEARCH_FIELDS,
        after_ts=after_ts, before_ts=before_ts,
    )
    if supports_scoped:
        search_kwargs.update(
            session_ids=allowed_target_sids,
            exclude_active_session_ids=live_context_sids or None,
            exclude_compaction_summaries=True,
        )
    raw_results, err = _loud(
        lambda: db.search_messages(**search_kwargs),
        "FTS5 search failed: %s",
        "Search failed",
    )
    if err:
        return err
    # Demote cron rows below interactive ones BEFORE dedup so a high-volume cron corpus
    # can't starve the user's own sessions out of the top `limit`; stable sort keeps BM25
    # order within each class.
    raw_results = sorted(raw_results, key=lambda r: (r.get("source") or "") in _DEMOTED_SESSION_SOURCES)
    if allowed_target_set is not None and not supports_scoped:
        raw_results = [r for r in raw_results if r.get("session_id") in allowed_target_set]

    def _probe_live_context_hit() -> bool:
        if not supports_scoped or not live_context_sids:
            return False
        probe_sids = [
            sid for sid in live_context_sids
            if sid not in excluded_roots and (allowed_target_set is None or sid in allowed_target_set)
        ]
        if not probe_sids:
            return False
        probe_hits = _quiet(
            lambda: db.search_messages(
                query=query, role_filter=effective_roles, exclude_sources=list(_HIDDEN_SESSION_SOURCES),
                limit=1, offset=0, sort=sort, fields=_SCOPED_DISCOVER_SEARCH_FIELDS,
                after_ts=after_ts, before_ts=before_ts, session_ids=probe_sids,
                exclude_compaction_summaries=True,
            ),
            [],
            "live-context exclusion probe failed",
        )
        return any(r.get("active") == 1 for r in probe_hits)

    # See #19434.
    if not raw_results and not title_result:
        if _probe_live_context_hit():
            return _discover_payload(db, query, detail, [], current_session_excluded=True, sessions_searched=0)
        return _discover_payload(db, query, detail, [], message=(
            "No matching sessions found. FTS5 ANDs all terms by default — "
            "broaden with OR (`alpha OR beta`), exact-match with quoted "
            "phrases, exclude with NOT, or prefix-match with `deploy*`."))
    seen_sessions: Dict[str, Dict[str, Any]] = {}
    current_session_excluded = False
    results = [title_result] if title_result else []
    if title_result and (title_lineage := title_result.pop("_lineage_root", None)):
        seen_sessions[title_lineage] = {"_title_only": True}
    # Dedupe by lineage (lineage_root -> first surviving FTS row) up to `limit`, unless the caller
    # explicitly targeted a single session_id + query (in which case return up to `limit` hits inside it).
    for r in raw_results:
        if len(seen_sessions) >= limit:
            break
        raw_sid, resolved_sid = r["session_id"], _resolve_lineage(db, r["session_id"])
        if raw_sid in excluded_roots or resolved_sid in excluded_roots:
            continue
        if "compacted" in r and "active" in r:
            is_compacted_hit = r.get("active") == 0 and r.get("compacted") == 1
        else:
            is_compacted_hit = _is_compacted_message(db, r.get("id"))
        if current_lineage_root and resolved_sid == current_lineage_root and not (
                _session_left_live_context(db, raw_sid) or is_compacted_hit):
            current_session_excluded = True
            continue
        if current_session_id and raw_sid == current_session_id and not is_compacted_hit:
            current_session_excluded = True
            continue
        dedup_key = f"{raw_sid}:{r.get('id')}" if target_session_id else resolved_sid
        seen_sessions.setdefault(dedup_key, {**r, "_lineage_root": resolved_sid})
    for _key, match_info in seen_sessions.items():
        if match_info.get("_title_only"):
            continue
        lineage_root = match_info.get("_lineage_root") or match_info.get("session_id")
        # Adaptive: only the top-ranked result is fully hydrated.
        entry = _hydrate_hit(
            db, lineage_root, match_info,
            "full" if detail == "full" or not results else "compact",
            current_session_id=current_session_id,
        )
        if entry is not None:
            results.append(entry)
    if not results and not current_session_excluded and _probe_live_context_hit():
        current_session_excluded = True
    for entry in results:
        entry["link"] = _session_link(entry["session_id"], link_profile)
    return _discover_payload(db, query, detail, results, current_session_excluded=current_session_excluded,
                             sessions_searched=len(seen_sessions), link_hint=(
        "When referring the user to a session, write its `link` value "
        "verbatim inline mid-sentence (it renders as a titled link) — never "
        "as markdown, in backticks, on its own line, or next to the "
        "title/id/date. To read more around a compact result, scroll: "
        "session_search(session_id=..., around_message_id=match_message_id)."))


def _resolve_profile_db(profile: str):
    """Another profile's ``state.db`` opened read-only (safe on a live DB); None = current."""
    if profile is None or not str(profile).strip():
        return None
    from hermes_cli import profiles as profiles_mod
    from hermes_state import SessionDB
    canon = profiles_mod.normalize_profile_name(profile)
    profiles_mod.validate_profile_name(canon)
    if not profiles_mod.profile_exists(canon):
        raise ValueError(f"profile '{canon}' does not exist")
    return SessionDB(db_path=profiles_mod.get_profile_dir(canon) / "state.db", read_only=True)


def _compacted_session_messages(db, session_id: str) -> List[Dict[str, Any]]:
    """读取同一会话中已脱离活跃上下文的原地压缩归档行（active=0 且 compacted=1），过滤机器生成的压缩交接摘要并保留结构化正文。"""
    if not hasattr(db, "_read_ctx") or not hasattr(db, "_row_to_message_dict"):
        return []
    non_summary = _non_summary_sql()
    with db._read_ctx() as conn:
        rows = conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND active = 0 AND compacted = 1 AND {non_summary} ORDER BY id ASC",
            (session_id,),
        ).fetchall()
    return [
        msg for row in rows
        if not _is_compaction_summary((msg := db._row_to_message_dict(row, warn_context="get_messages", summary_flag=False)).get("content"))
    ]


def _read_session(db, session_id: str, head: int = 20, tail: int = 10, link_profile: str = None,
                  current_session_id: Optional[str] = None) -> str:
    """Read shape: whole session, or ``head`` + ``tail`` messages with a scroll pointer."""
    meta = _get_session_meta(db, session_id)
    if not meta:
        return tool_error(f"session_id not found: {session_id}", success=False)
    if _is_active_current_session(db, session_id, current_session_id):
        compacted_rows, err = _loud(
            lambda: _compacted_session_messages(db, session_id),
            "compacted get_messages failed for %s: %s",
            "failed to load session",
            session_id,
        )
        if err:
            return err
        if not compacted_rows:
            return _ok(
                mode="read",
                session_id=session_id,
                link=_session_link(session_id, link_profile),
                session_meta=_session_meta_block(meta),
                message_count=0,
                truncated=False,
                current_session_excluded=True,
                messages=[],
                message="All messages of this session are already in your active context (no compacted prior history to load).",
            )
        shaped = [_shape_message(m, max_content_len=_READ_MAX_CONTENT) for m in compacted_rows]
        total, truncated = len(shaped), len(shaped) > head + tail
        return _ok(
            mode="read",
            session_id=session_id,
            link=_session_link(session_id, link_profile),
            session_meta=_session_meta_block(meta),
            message_count=total,
            truncated=truncated,
            compacted_history_only=True,
            messages=shaped[:head] + shaped[-tail:] if truncated else shaped,
            message=(
                f"Session has {total} compacted prior messages (active turns are already in your context)"
                + (f"; showing first {head} + last {tail}. Pass around_message_id (any id above) to scroll compacted history."
                   if truncated else ".")
            ),
        )
    rows, err = _loud(lambda: db.get_messages(session_id), "get_messages failed for %s: %s", "failed to load session",
                      session_id)
    if err:
        return err
    shaped = [_shape_message(m, max_content_len=_READ_MAX_CONTENT) for m in rows]
    total, truncated = len(shaped), len(shaped) > head + tail
    return _ok(mode="read", session_id=session_id, link=_session_link(session_id, link_profile),
               session_meta=_session_meta_block(meta), message_count=total, truncated=truncated,
               messages=shaped[:head] + shaped[-tail:] if truncated else shaped,
               **({"message": (f"Session has {total} messages; showing first {head} + last {tail}. "
                               "Pass around_message_id (any id above) to scroll the middle.")} if truncated else {}))


def _read_scoped(db, sid: str, profile: Optional[str], current_session_id: Optional[str] = None) -> str:
    """Read shape scoped to ONE store: the caller's profile, or the profile it named.

    A miss is a miss. Profiles are isolated islands, so a bare id never falls through to
    a scan of every other profile's ``state.db`` — that returned another profile's full
    transcript to any caller holding the id (#106761). The hint tells the model how to
    ask properly: ``@session:<profile>/<id>`` or ``profile=``.
    """
    result = _read_session(db, sid, link_profile=profile, current_session_id=current_session_id)
    parsed = json.loads(result)
    if parsed.get("success") is not False or profile:
        return result
    if parsed.get("error") == f"session_id not found: {sid}":
        return tool_error(
            f"session_id not found in this profile: {sid}. If it belongs to another "
            "profile, pass profile=<name> (or the @session:<profile>/<id> link).",
            success=False,
        )
    return result


def _list_recent_sessions(db, limit: int, current_session_id: str = None, link_profile: str = None) -> str:
    """Browse shape: metadata for the most recent sessions (no LLM, no FTS5)."""
    def _browse():
        # Never use list_sessions_rich(order_by_last_active=True) here: it walks every
        # compression chain and derives activity/previews before LIMIT, which can
        # monopolise a gateway callback for minutes on a multi-GB state.db. The
        # bounded browse query preselects an indexed candidate set and carries a
        # cooperative SQLite VM cancellation deadline. Fail closed rather than
        # silently falling back to the whole-database query shape.
        bounded_list = getattr(db, "list_recent_sessions_bounded", None)
        if bounded_list is None:
            raise RuntimeError("session database does not support bounded recent-session browse")
        sessions = bounded_list(
            limit=limit + 15,  # extra so we can skip current / compression roots
            exclude_sources=list(_HIDDEN_SESSION_SOURCES), timeout_seconds=3.0)
        current_root, has_compression_hop = (
            _resolve_to_parent(db, current_session_id) if current_session_id else (None, False))
        # Compression continuation: the root was summarised into the live child, so hide
        # it. /new-reset children carry no transcript — keep that root browsable.
        hidden = {current_session_id, current_root if has_compression_hop and current_root else None}
        results = [{
            "session_id": s.get("id", ""), "link": _session_link(s.get("id", ""), link_profile),
            "title": s.get("title") or None, **{k: s.get(k, "") for k in ("source", "started_at", "last_active")},
            "message_count": s.get("message_count", 0), "preview": s.get("preview", "")}
            for s in [x for x in sessions if x.get("id", "") not in hidden][:limit]]
        return _ok(mode="browse", results=results, count=len(results), message=(
            f"Showing {len(results)} most recent sessions. Pass a query= to search, "
            "or session_id+around_message_id to scroll."))

    out, err = _loud(_browse, "Error listing recent sessions: %s", "Failed to list recent sessions")
    return err or out


def _clamp_int(value, default: int, lo: int, hi: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(value, hi))


def _anchor_in_live_context(db, anchor_state, anchor_sid: str, current_session_id: str) -> bool:
    """True when the scroll anchor is still in the caller's active context (reject).
    Same-lineage history that LEFT live context (compacted rows, compression-ended
    parents, /new-reset predecessors) passes, so scroll never rejects a discovery result.
    Rewind/undo rows (active=0, compacted!=1) never count as out-of-context history."""
    if not _same_lineage(db, anchor_sid, current_session_id) or _is_compacted_state(anchor_state):
        return False
    return (anchor_state is not None and anchor_state["active"] == 0) or not _session_left_live_context(db, anchor_sid)


def _scroll_visibility_where(
    db,
    session_id: str,
    allowed_sids: set[str],
    current_session_id: Optional[str] = None,
) -> tuple[Optional[str], tuple[Any, ...]]:
    """构造仅覆盖目标会话（及其合法压缩链）可滚动非摘要消息的 WHERE 子句。"""
    target_sids = sorted(sid for sid in (allowed_sids or {session_id}) if sid)
    if not target_sids:
        return None, ()
    non_summary = _non_summary_sql()
    compacted_only_sids = [
        sid for sid in target_sids if _is_active_current_session(db, sid, current_session_id)
    ]
    full_sids = [sid for sid in target_sids if sid not in compacted_only_sids]
    clauses: List[str] = []
    params: List[Any] = []
    if compacted_only_sids:
        ph = ",".join("?" for _ in compacted_only_sids)
        clauses.append(f"(session_id IN ({ph}) AND active = 0 AND compacted = 1)")
        params.extend(compacted_only_sids)
    if full_sids:
        ph = ",".join("?" for _ in full_sids)
        clauses.append(f"(session_id IN ({ph}) AND (active = 1 OR compacted = 1))")
        params.extend(full_sids)
    if not clauses:
        return None, ()
    return f"({' OR '.join(clauses)}) AND {non_summary}", tuple(params)


def _valid_scroll_id_stats(
    db,
    session_id: str,
    allowed_sids: set[str],
    current_session_id: Optional[str] = None,
) -> tuple[Optional[List[int]], int]:
    """仅统计目标会话（及其合法压缩链）自身可滚动的消息 ID 范围，严禁触碰任何其他会话。"""
    if not hasattr(db, "_read_ctx"):
        return None, 0
    where_sql, params = _scroll_visibility_where(db, session_id, allowed_sids, current_session_id)
    if not where_sql:
        return None, 0

    def _query_bounds() -> tuple[Optional[List[int]], int]:
        sql = f"SELECT MIN(id), MAX(id), COUNT(*) FROM messages WHERE {where_sql}"
        with db._read_ctx() as conn:
            row = conn.execute(sql, params).fetchone()
        if not row or not row[2]:
            return None, 0
        return [int(row[0]), int(row[1])], int(row[2])

    return _quiet(_query_bounds, (None, 0), "valid scroll id range lookup failed for %s", session_id)


def _nearest_visible_scroll_id(
    db,
    session_id: str,
    around_message_id: int,
    allowed_sids: set[str],
    current_session_id: Optional[str] = None,
) -> Optional[tuple[int, str]]:
    """仅在目标会话自身可滚动范围内定位最近真实消息 ID，绝不查询或暴露其他会话。"""
    if not hasattr(db, "_read_ctx"):
        return None
    where_sql, params = _scroll_visibility_where(db, session_id, allowed_sids, current_session_id)
    if not where_sql:
        return None

    def _query_nearest() -> Optional[tuple[int, str]]:
        sql = (
            f"SELECT id, session_id FROM messages WHERE {where_sql} "
            "ORDER BY ABS(id - ?) ASC, id DESC LIMIT 1"
        )
        with db._read_ctx() as conn:
            row = conn.execute(sql, (*params, around_message_id)).fetchone()
        if not row:
            return None
        return int(row[0]), str(row[1])

    return _quiet(_query_nearest, None, "nearest scroll id lookup failed for %s", session_id)


def _out_of_scope_anchor_error(
    db,
    session_id: str,
    around_message_id: int,
    allowed_sids: set[str],
    current_session_id: Optional[str] = None,
) -> str:
    """构造跨会话隔离/无效锚点的零泄露中文错误提示，不暴露目标 ID 在其他会话的任何存在性。"""
    valid_range, msg_count = _valid_scroll_id_stats(db, session_id, allowed_sids, current_session_id)
    if valid_range is not None and msg_count > 0:
        min_id, max_id = valid_range
        return tool_error(
            f"消息 ID {around_message_id} 不属于会话 {session_id}（not in session_id {session_id}）。"
            f"注意：around_message_id 是全局递增的数据库消息 ID，不是当前会话内从 1 开始的序号，且单会话内编号并不连续，请勿做加减猜测。"
            f"当前会话可滚动的真实消息 ID 范围为 [{min_id}, {max_id}]（共 {msg_count} 条，端点 {min_id} 和 {max_id} 均为有效真实 ID），"
            f"请改用 query 关键词检索，或直接传入端点/返回结果中的真实消息 ID。",
            success=False,
            valid_message_id_range=valid_range,
            message_count=msg_count,
            hint=f"请改用 query 按关键词搜索，或直接传入区间端点 {min_id} / {max_id}（区间内 ID 不连续，也可仅传 session_id 获取真实 ID）。",
        )
    if _is_active_current_session(db, session_id, current_session_id):
        return tool_error(
            f"消息 ID {around_message_id} 不属于会话 {session_id} 的可滚动历史（not in session_id {session_id}）。"
            "当前会话暂无已压缩归档历史，活跃对话已在当前上下文中，可直接查看；"
            "如需查找历史对话请改用 query 关键词搜索，切勿猜测 1/2 等序号。",
            success=False,
            valid_message_id_range=None,
            message_count=0,
            hint="活跃内容已在当前上下文中；查找历史会话请改用 query 关键词检索。",
        )
    return tool_error(
        f"消息 ID {around_message_id} 不属于会话 {session_id}（not in session_id {session_id}），"
        "且该会话当前没有可滚动的消息记录。around_message_id 为全局数据库 ID，请改用 query 关键词搜索。",
        success=False,
        valid_message_id_range=None,
        message_count=0,
        hint="请改用 query 关键词搜索历史会话，勿猜测 1/2 等序号。",
    )


def _scroll(db, session_id: str, around_message_id: int, window: int = 5,
            current_session_id: str = None, *, fallback_discover=None) -> str:
    """Scroll shape: a window centered on an anchor (no FTS5, no bookends)."""
    try:
        around_message_id = int(around_message_id)
    except (TypeError, ValueError):
        return tool_error("scroll requires integer around_message_id", success=False)
    window = _clamp_int(window, 5, 1, 20)
    session_meta = _get_session_meta(db, session_id)
    allowed_rebind_sids = set(_allowed_target_sessions(db, session_id)) if session_meta else {session_id}
    anchor_state = _get_message_storage_state(db, around_message_id) if around_message_id > 0 else None
    owning = (anchor_state or {}).get("session_id")
    extra = {}
    # 锚点不存在或不属于目标会话及其合法压缩续接链（例如误猜 around_message_id=0/1 或传入其他会话/兄弟分支 ID）：
    # 1. 若附带搜索词则降级为在目标会话链内按关键词检索；
    # 2. 若落在本会话自身可滚动 ID 区间 (min_id, max_id) 的稀疏间隔内，仅查询本会话自身消息并吸附到最近真实 ID（零跨会话泄露）；
    # 3. 区间外或无历史可滚时严格拒绝并返回零泄露提示。
    if anchor_state is None or (owning and owning != session_id and owning not in allowed_rebind_sids):
        if fallback_discover is not None and session_meta:
            return fallback_discover()
        if not session_meta:
            return tool_error(f"session_id not found: {session_id}", success=False)
        valid_range, msg_count = _valid_scroll_id_stats(
            db, session_id, allowed_rebind_sids, current_session_id
        )
        if valid_range is not None and msg_count > 0 and valid_range[0] < around_message_id < valid_range[1]:
            snapped = _nearest_visible_scroll_id(
                db, session_id, around_message_id, allowed_rebind_sids, current_session_id
            )
            if snapped is not None:
                original_id = around_message_id
                around_message_id, owning = snapped
                anchor_state = _get_message_storage_state(db, around_message_id)
                extra["snapped_from_message_id"] = original_id
                extra["note"] = (
                    f"消息 ID {original_id} 落在全局 ID 间隔中（单会话内编号不连续），"
                    f"已自动定位到当前会话内最近的真实消息 ID {around_message_id}；"
                    "后续翻页请直接使用返回消息里的真实 id。"
                )
        if anchor_state is None or (owning and owning != session_id and owning not in allowed_rebind_sids):
            return _out_of_scope_anchor_error(
                db, session_id, around_message_id, allowed_rebind_sids, current_session_id
            )

    target_sid = owning or session_id
    if anchor_state["active"] == 0 and anchor_state["compacted"] == 0:
        rebound = _rebind_superseded_compaction_duplicate(db, target_sid, around_message_id)
        if rebound is not None:
            around_message_id = rebound
            anchor_state = _get_message_storage_state(db, around_message_id)
            owning = (anchor_state or {}).get("session_id")
            target_sid = owning or session_id

    is_summary_anchor = _is_anchor_compaction_summary(db, anchor_state, around_message_id)
    if current_session_id and _anchor_in_live_context(db, anchor_state, target_sid, current_session_id):
        if fallback_discover is not None and session_meta:
            return fallback_discover()
        if is_summary_anchor:
            seam_id = _rebind_compaction_summary_seam(db, target_sid, around_message_id, compacted_only=True)
            if seam_id is not None:
                around_message_id = seam_id
                anchor_state = _get_message_storage_state(db, around_message_id)
                is_summary_anchor = False
                extra["rebound_from_compaction_summary"] = True
        if current_session_id and _anchor_in_live_context(db, anchor_state, target_sid, current_session_id):
            return tool_error(
                "scroll rejected: anchor lives in the current session lineage "
                "(already in your active context — read it directly from this conversation, "
                "or pass query=... without around_message_id to search earlier compacted turns)",
                success=False,
            )
    elif is_summary_anchor:
        seam_id = _rebind_compaction_summary_seam(
            db, target_sid, around_message_id,
            compacted_only=_is_active_current_session(db, target_sid, current_session_id),
        )
        if seam_id is not None:
            around_message_id = seam_id
            anchor_state = _get_message_storage_state(db, around_message_id)
            extra["rebound_from_compaction_summary"] = True

    if not session_meta:
        return tool_error(f"session_id not found: {session_id}", success=False)
    compacted_only = _is_active_current_session(db, session_id, current_session_id)
    view, err = _loud(
        lambda: _visible_messages_around(db, session_id, around_message_id, window=window, compacted_only=compacted_only),
        "get_messages_around failed: %s",
        "failed to load messages",
    )
    if err:
        return err
    messages = view.get("window") or []
    if not messages and owning and owning != session_id and owning in allowed_rebind_sids:
        # Lineage rebind: the caller paired a parent/child session_id with a message id
        # living in the same compression continuation chain — serve the owner's window transparently.
        owning_compacted_only = _is_active_current_session(db, owning, current_session_id)
        rebind_view = _quiet(
            lambda: _visible_messages_around(db, owning, around_message_id, window=window, compacted_only=owning_compacted_only),
            None, "rebind get_messages_around failed: %s", with_exc=True)
        if rebind_view and rebind_view.get("window"):
            extra["warning"] = (f"around_message_id {around_message_id} lives in {owning} "
                                f"(child of {session_id}); rebound transparently")
            view, messages, session_id = rebind_view, rebind_view["window"], owning
            session_meta = _get_session_meta(db, owning) or session_meta
    if not messages:
        return _out_of_scope_anchor_error(
            db, session_id, around_message_id, allowed_rebind_sids, current_session_id
        )
    return _ok(
        mode="scroll", session_id=session_id, around_message_id=around_message_id,
        session_meta=_session_meta_block(session_meta), window=window,
        messages=[_shape_message(m, anchor_id=around_message_id) for m in messages],
        messages_before=view.get("messages_before", 0), messages_after=view.get("messages_after", 0),
        hint=("Scroll forward: re-call with around_message_id = the LAST message's "
              "id; backward: the FIRST message's id (the boundary message repeats "
              "as an orientation marker). messages_before/messages_after < window "
              "means you've hit that end of the session."), **extra)


def _dispatch(query, role_filter, limit, db, current_session_id, session_id,
              around_message_id, window, sort, profile, detail, owned_dbs,
              after=None, before=None, exclude_session_ids=None) -> str:
    """Mode dispatch (see module docstring); scroll wins when an anchor is set.
    Profile DBs opened here are appended to *owned_dbs* for the caller to close."""
    # A raw `@session:<profile>/<id>` link as session_id: ids never contain "/", so
    # split on it and adopt the embedded profile only when none was passed.
    if isinstance(session_id, str) and "/" in session_id:
        emb_profile, _, emb_id = session_id.partition("/")
        if emb_id:
            session_id = emb_id
            if emb_profile and (profile is None or not str(profile).strip()):
                profile = emb_profile
    # Cross-profile: swap in the named profile's DB (read-only) for every shape;
    # current-lineage guards key off ids that won't collide, so they stay inert.
    try:
        profile_db = _resolve_profile_db(profile)
    except Exception as e:
        return tool_error(f"profile '{profile}': {e}", success=False)
    if profile_db is not None:
        db, current_session_id = profile_db, None
        owned_dbs.append(profile_db)

    clean_query = query.strip() if isinstance(query, str) else ""

    def _run_discover(target_sid: Optional[str] = None) -> str:
        capped_limit = _clamp_int(limit, 3, 1, 10)
        sort_norm = sort.strip().lower() if isinstance(sort, str) else None
        try:
            after_ts, before_ts = _parse_iso_bound(after), _parse_iso_bound(before)
        except ValueError as e:
            return tool_error(str(e), success=False)
        return _discover(
            db=db, query=clean_query, limit=capped_limit,
            sort=sort_norm if sort_norm in ("newest", "oldest") else None,
            role_filter=([r.strip() for r in role_filter.split(",") if r.strip()] or None) if isinstance(role_filter, str) else None,
            detail="full" if isinstance(detail, str) and detail.strip().lower() == "full" else "adaptive",
            current_session_id=current_session_id, link_profile=profile, after_ts=after_ts, before_ts=before_ts,
            exclude_session_ids=_normalize_exclude_session_ids(exclude_session_ids),
            target_session_id=target_sid,
        )

    if isinstance(session_id, str) and session_id.strip():
        sid = session_id.strip()
        if around_message_id is not None:
            return _scroll(
                db, sid, around_message_id, window, current_session_id,
                fallback_discover=(lambda: _run_discover(sid)) if clean_query else None,
            )
        if clean_query:
            return _run_discover(sid)
        return _read_scoped(db, sid, profile, current_session_id=current_session_id)
    if not clean_query:
        return _list_recent_sessions(db, _clamp_int(limit, 3, 1, 10), current_session_id, link_profile=profile)
    return _run_discover(None)


def session_search(query: str = "", role_filter: str = None, limit: int = 3, db=None,
                   current_session_id: str = None, session_id: str = None, around_message_id: int = None,
                   window: int = 5, sort: str = None, profile: str = None, detail: str = "adaptive",
                   after: str = None, before: str = None, exclude_session_ids: Optional[List[str]] = None) -> str:
    """Run session search, closing DBs opened here. Positional order is frozen for old callers;
    new parameters are appended after ``detail``."""
    from hermes_state import format_session_db_unavailable
    from hermes_state_registry import acquire, release_or_close
    owned_dbs: List[Any] = []
    if db is None:
        db = _quiet(acquire, None, "SessionDB unavailable for session_search")
        if db is None:
            return tool_error(format_session_db_unavailable(), success=False)
        owned_dbs.append(db)
    try:
        return _dispatch(query, role_filter, limit, db, current_session_id, session_id,
                         around_message_id, window, sort, profile, detail, owned_dbs,
                         after=after, before=before, exclude_session_ids=exclude_session_ids)
    finally:
        for owned_db in reversed(owned_dbs):
            _quiet(lambda: release_or_close(owned_db), None, "Failed to close session_search SessionDB")


def check_session_search_requirements() -> bool:
    """Requires the SQLite state database."""
    try:
        from hermes_state import _default_db_path
        return _default_db_path().parent.exists()
    except ImportError:
        return False


SESSION_SEARCH_SCHEMA = {
    "name": "session_search",
    "description": (
        "Recall past conversations: search or read old Hermes sessions (FTS5), or "
        "scroll inside one. Four shapes, picked by args: `query` = discovery "
        "(top-N matching sessions, top result fully hydrated); `session_id` + "
        "`around_message_id` = scroll (window of messages around an anchor); "
        "`session_id` alone = read a whole session — how you resolve an "
        "`@session:<profile>/<id>` link (split on '/' into profile + id); no "
        "args = browse recent sessions. Results are actual DB messages, no LLM. "
        "Searches conversation history ONLY — when the user gave a direct "
        "source (URL, file, contact, live system), inspect that first; never "
        "conclude 'not found' from history alone. Use for questions about past "
        "conversations: 'what did we do about X', 'where did we leave Y'. When "
        "a discovery response has `index_pending: true`, the FTS index is still "
        "rebuilding and an empty result may be incomplete. A zero-result response "
        "with `not_found_reason: current_session_excluded` refers only to the "
        "active conversation, which is intentionally omitted from recall. When "
        "referring the user to a session, write its `link` value verbatim "
        "inline (it renders as a titled link)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Search query (discovery shape). Keywords, phrases, or boolean "
                    "expressions to find in past sessions. Omit to browse recent "
                    "sessions. Ignored when session_id + around_message_id are set "
                    "(scroll shape)."
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Discovery shape only. Max sessions to return (default 3, max 10). "
                    "Bump to 5–10 when the topic likely spans several sessions and you "
                    "want to pick the right one to scroll into."
                ),
                "default": 3,
            },
            "sort": {
                "type": "string",
                "enum": ["newest", "oldest"],
                "description": (
                    "Discovery shape only. Temporal bias on top of FTS5 ranking: omit "
                    "for relevance-only (exploratory recall), 'newest' for "
                    "\"where did we leave X\", 'oldest' for \"how did X start\"."
                ),
            },
            "detail": {
                "type": "string",
                "enum": ["adaptive", "full"],
                "description": (
                    "Discovery shape only. 'adaptive' (default) fully hydrates the "
                    "top-ranked result and returns only the exact anchor message for "
                    "lower-ranked results. 'full' returns bookends and the complete "
                    "anchored window for every result."
                ),
                "default": "adaptive",
            },
            "after": {
                "type": "string",
                "description": (
                    "Discovery shape only. Inclusive lower bound on session start "
                    "time. ISO date/datetime (e.g. 2026-06-01) or relative duration "
                    "(7d, 24h, 2w = within the last N). Use only when the user names "
                    "a time frame. sort is a ranking bias, not a bound."
                ),
            },
            "before": {
                "type": "string",
                "description": (
                    "Discovery shape only. Exclusive upper bound on session start "
                    "time. ISO date/datetime (a date-only value is midnight UTC that "
                    "day) or relative duration (7d = older than a week). Use only "
                    "when the user names a time frame."
                ),
            },
            "exclude_session_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Discovery shape only. Session ids already inspected this task. "
                    "Those sessions and their lineage are omitted so a later query "
                    "explores instead of repeating the same hit. Cap 20."
                ),
            },
            "session_id": {
                "type": "string",
                "description": (
                    "Target session ID from a prior discovery/browse result. Pair with "
                    "around_message_id to scroll, with query to search inside this "
                    "session, or pass alone to read the session and its real message IDs."
                ),
            },
            "around_message_id": {
                "type": "integer",
                "description": (
                    "Scroll shape. Global SQLite message ID (NOT a 1-based ordinal in "
                    "the session, and IDs within a single session are non-contiguous — "
                    "never guess 1, 2, or do arithmetic offsets). Must be a match_message_id "
                    "from discovery or an id returned by a prior read/scroll call."
                ),
            },
            "window": {
                "type": "integer",
                "description": (
                    "Scroll shape only. Messages to return on each side of the anchor "
                    "(anchor itself always included). Clamped to [1, 20]. Default 5."
                ),
                "default": 5,
            },
            "role_filter": {
                "type": "string",
                "description": (
                    "Optional. Comma-separated roles to include. Discovery defaults to "
                    "'user,assistant' (tool output is usually noise). Pass "
                    "'user,assistant,tool' to include tool output (debugging tool "
                    "behaviour) or 'tool' to search tool output only."
                ),
            },
            "profile": {
                "type": "string",
                "description": (
                    "Optional. Read sessions from another Hermes profile's database "
                    "(read-only). Use when resolving an `@session:<profile>/<id>` link: "
                    "pass the profile segment here with session_id as the id segment. "
                    "Omit to use the current profile."
                ),
            },
        },
        "required": [],
    },
}


from tools.registry import registry, tool_error  # noqa: E402  (registration at import time)

registry.register(
    name="session_search",
    toolset="session_search",
    schema=SESSION_SEARCH_SCHEMA,
    handler=lambda args, **kw: session_search(
        query=args.get("query") or "", limit=args.get("limit", 3), window=args.get("window", 5),
        detail=args.get("detail", "adaptive"), db=kw.get("db"), current_session_id=kw.get("current_session_id"),
        **{k: args.get(k) for k in ("role_filter", "session_id", "around_message_id", "sort", "profile",
                                    "after", "before", "exclude_session_ids")}),
    check_fn=check_session_search_requirements,
    emoji="🔍")
