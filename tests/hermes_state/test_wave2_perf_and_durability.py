"""Wave 2 Python Core、SQLite 持久化、连接池隔离与接口提速综合防回归守卫单测。

覆盖清单（全部使用真实 temp HERMES_HOME 与真实 SQLite）：
1. 红线 1/3：state.db（writer/WAL reader/read-only）与 plugins/jubao-drama/data.db 强制
   PRAGMA synchronous=FULL(2)；profiles.py 模板与 config_defaults.py 纯读参数完整；
   本次修改模块不新增任何非敏感 HERMES_* 环境变量读取。
2. sessions.trigram_fts：CLI 默认 True，设为 False 且 CJK FTS 可用时跳过 trigram 写触发器。
3. 单条 INSERT 直写 display_order：普通写入 0 次触发 messages_display_order_insert 补写。
4. SessionDB 后台维护线程：仅执行 PASSIVE checkpoint（绝不执行 TRUNCATE），close() 优雅停机。
5. 双 HERMES_HOME (A->B->A) 连接池强隔离：
   - hermes_state_registry 只读 LRU 池按 (path, dev, ino) 复用、跨写 data_version 感知、
     换 inode 失效、兼容 offline_file_access、超容 LRU 淘汰无 FD 泄漏；
   - plugins/plugin_storage.py 连接池复用、closing() 自动回滚与复位 row_factory、同线程嵌套重入、
     换 inode 失效与 close_plugin_db_pool() 清理。
6. Schema v32 物化列与索引：list_sessions_rich 走 idx_sessions_list_order（无 temp B-tree 排序），
   is_model_only 走 idx_messages_display_page，批量压缩链/搜索水合结果一致且消除 N+1。
7. 跨层契约 GET /api/sessions/{id}/messages：since_row_id + latest_row_id + data_version + ETag/304
   （全量 ETag 可复用命中 304；游标落后即使带最新 ETag 也绝不返 304；有新消息返回增量与新 ETag）。
8. 热只读路由短缓存（coalesced_read + data_version/write_epoch 即时失效）、status.py 索引 COUNT(*)
   TTL 与 async def 路由事件循环不阻塞、tui_gateway/methods_session.py 精确窗口不再硬拉 200。
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
import re
import shutil
import sqlite3
import time

from fastapi.testclient import TestClient
import pytest

from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_cli.sqlite_safe_read import offline_file_access
import hermes_cli.web_server as web_server_mod
from hermes_cli.web_server_sessions import (
    _db_read_cache_clear,
    _open_session_db_at_path,
)
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from hermes_state import SessionDB
import hermes_state_fts
import hermes_state_registry
import hermes_state_wal
from plugins.plugin_storage import (
    close_plugin_db_pool,
    is_plugin_schema_initialized,
    mark_plugin_schema_initialized,
    plugin_data_dir,
    plugin_db,
)


@pytest.fixture(autouse=True)
def _cleanup_pools():
    _db_read_cache_clear()
    yield
    _db_read_cache_clear()
    hermes_state_registry.evict_idle_readonly()
    close_plugin_db_pool()


def _force_wal_capable(monkeypatch):
    monkeypatch.setattr(
        hermes_state_wal,
        "is_sqlite_wal_reset_vulnerable",
        lambda version_info=None: False,
    )


def _make_home(tmp_path: Path, name: str, config_yaml: str = "") -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    if config_yaml:
        (home / "config.yaml").write_text(config_yaml, encoding="utf-8")
    return home


# ---------------------------------------------------------------------------
# 1. 红线 1 & 红线 3：synchronous=FULL、profiles 模板参数、无新非敏感环境变量
# ---------------------------------------------------------------------------
def test_synchronous_full_and_profile_database_defaults(tmp_path, monkeypatch):
    """state.db 与 plugin_storage 均必须强制 synchronous=FULL(2)，且配置模板参数齐全。"""
    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "home-sync")
    monkeypatch.setenv("HERMES_HOME", str(home))

    # 校验 config_defaults 默认纯读参数与 CLI 默认保留 trigram_fts=True
    db_defaults = DEFAULT_CONFIG["database"]
    assert db_defaults["cache_size"] == -65536
    assert db_defaults["mmap_size"] == 268435456
    assert db_defaults["temp_store"] == 2
    assert db_defaults["journal_size_limit"] == 67108864
    assert DEFAULT_CONFIG["sessions"]["trigram_fts"] is True

    # 校验 Drama Studio profiles.py 模板（worker/operator 均锁死 synchronous=FULL，创作账号关闭 trigram_fts）
    import importlib.util

    profiles_path = Path(__file__).resolve().parents[2] / "apps" / "drama-studio" / "server" / "profiles.py"
    spec = importlib.util.spec_from_file_location("_wave2_studio_profiles", profiles_path)
    assert spec is not None and spec.loader is not None
    profiles_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(profiles_mod)
    assert profiles_mod._WORKER_DATABASE["synchronous"] == "FULL"
    assert profiles_mod._WORKER_DATABASE["cache_size"] == -32768
    assert profiles_mod._WORKER_DATABASE["mmap_size"] == 268435456
    assert profiles_mod._WORKER_DATABASE["temp_store"] == 2
    assert profiles_mod._OPERATOR_DATABASE["synchronous"] == "FULL"
    assert profiles_mod._OPERATOR_DATABASE["cache_size"] == -65536
    assert profiles_mod._STUDIO_SESSIONS["trigram_fts"] is False

    # 真实 state.db（writer + WAL reader + read-only）均应为 synchronous=FULL(2)
    db_path = home / "state.db"
    db = SessionDB(db_path=db_path)
    try:
        assert str(db._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert db._conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        rconn = db._get_read_conn()
        assert rconn is not None
        assert rconn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        db.close()

    # 真实 plugins/jubao-drama/data.db 也必须为 WAL + synchronous=FULL(2)
    with closing(plugin_db("jubao-drama")) as pconn:
        assert str(pconn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert pconn.execute("PRAGMA synchronous").fetchone()[0] == 2


def test_no_new_non_secret_hermes_env_vars_in_wave2_modules():
    """红线 3 守卫：Wave 2 改动核心模块不得新增 SQLite/池化/trigram 类非敏感 HERMES_* 环境变量。"""
    repo_root = Path(__file__).resolve().parents[2]
    forbidden_patterns = (
        r"HERMES_SQLITE_",
        r"HERMES_DB_CACHE",
        r"HERMES_DB_MMAP",
        r"HERMES_DB_TEMP_STORE",
        r"HERMES_TRIGRAM_FTS",
        r"HERMES_RO_POOL",
        r"HERMES_PLUGIN_DB_POOL",
        r"HERMES_WS_SEND_QUEUE",
    )
    checked_files = (
        "hermes_cli/config_defaults.py",
        "hermes_cli/sqlite_util.py",
        "hermes_cli/web_server_sessions.py",
        "hermes_state_wal.py",
        "hermes_state_fts.py",
        "hermes_state_registry.py",
        "plugins/plugin_storage.py",
        "tui_gateway/ws.py",
        "apps/drama-studio/server/profiles.py",
    )
    for rel in checked_files:
        text = (repo_root / rel).read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert re.search(pat, text) is None, f"{rel} 违规引入了非敏感环境变量模式 {pat}"


# ---------------------------------------------------------------------------
# 2. sessions.trigram_fts 开关守卫
# ---------------------------------------------------------------------------
def test_trigram_fts_toggle_skips_writes_when_cjk_available(tmp_path, monkeypatch):
    """sessions.trigram_fts=false 且 CJK FTS 可用时跳过 trigram 写入；默认 true 正常写入。"""
    _force_wal_capable(monkeypatch)

    home_off = _make_home(tmp_path, "trigram-off", "sessions:\n  cjk_fts: true\n  trigram_fts: false\n")
    monkeypatch.setenv("HERMES_HOME", str(home_off))
    assert hermes_state_fts._trigram_fts_config_enabled() is False
    db_off = SessionDB(db_path=home_off / "state.db")
    try:
        has_cjk = db_off._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts_cjk'"
        ).fetchone() is not None
        db_off.create_session("s-off", source="web")
        db_off.append_message("s-off", "user", "林岚在雨夜档案室发现了被调换的旧照片。")
        if has_cjk:
            # CJK FTS 可用且 trigram_fts=false 时，不应再维护 messages_fts_trigram 写触发器
            tri_triggers = [
                r[0]
                for r in db_off._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE '%trigram%'"
                ).fetchall()
            ]
            assert tri_triggers == []
            assert db_off._conn.execute("SELECT COUNT(*) FROM messages_fts_cjk").fetchone()[0] >= 1
    finally:
        db_off.close()

    home_on = _make_home(tmp_path, "trigram-on", "sessions:\n  trigram_fts: true\n")
    monkeypatch.setenv("HERMES_HOME", str(home_on))
    assert hermes_state_fts._trigram_fts_config_enabled() is True
    db_on = SessionDB(db_path=home_on / "state.db")
    try:
        db_on.create_session("s-on", source="cli")
        db_on.append_message("s-on", "user", "arbitrary_substring_token_xyz")
        tri_exists = db_on._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts_trigram'"
        ).fetchone() is not None
        if tri_exists:
            assert db_on._conn.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0] >= 1
    finally:
        db_on.close()


# ---------------------------------------------------------------------------
# 3. 单条 INSERT 直写 display_order 守卫（零触发二次 UPDATE）
# ---------------------------------------------------------------------------
def test_append_message_writes_display_order_directly_without_trigger_update(tmp_path, monkeypatch):
    """常规 append_message / append_messages_batch 直写 display_order，不触发二次 UPDATE。"""
    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "direct-display-order")
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(db_path=home / "state.db")
    try:
        db.create_session("s-ord", source="web")
        # 预热首条用户消息使 preview_text 非空，再用计数器验证插入不再引发额外 display_order UPDATE
        db.append_message("s-ord", "user", "首条对话")
        # 临时改写触发器为探测版本：若任何正常写入触发 display_order=0 回填，立刻记入探针表
        db._conn.execute("CREATE TABLE _trigger_probe (hit INTEGER)")
        db._conn.execute("DROP TRIGGER IF EXISTS messages_display_order_insert")
        db._conn.execute(
            """
            CREATE TRIGGER messages_display_order_insert
            AFTER INSERT ON messages
            WHEN new.display_order = 0
            BEGIN
                INSERT INTO _trigger_probe(hit) VALUES (new.id);
                UPDATE messages SET display_order = new.id WHERE id = new.id;
            END
            """
        )
        db._conn.commit()

        db.append_message("s-ord", "assistant", "单条回复")
        db.append_messages_batch(
            "s-ord",
            [
                {"role": "user", "content": "批量用户消息"},
                {"role": "assistant", "content": "批量助手回复"},
            ],
        )
        probe_hits = db._conn.execute("SELECT hit FROM _trigger_probe").fetchall()
        assert probe_hits == [], f"正常消息写入触发了 display_order 二次 UPDATE: {probe_hits}"

        rows = db._conn.execute(
            "SELECT id, display_order FROM messages WHERE session_id='s-ord' ORDER BY id ASC"
        ).fetchall()
        orders = [r[1] for r in rows]
        assert len(orders) == 4
        assert all(o > 0 for o in orders)
        assert orders == sorted(orders) and len(set(orders)) == 4
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. 后台维护线程仅执行 PASSIVE checkpoint（严禁 TRUNCATE）
# ---------------------------------------------------------------------------
def test_background_maintenance_thread_uses_passive_checkpoint_only(tmp_path, monkeypatch, caplog):
    """后台维护线程必须真实执行 PRAGMA wal_checkpoint(PASSIVE)、严禁 TRUNCATE、无异常且 close() 优雅退出。"""
    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "bg-maint")
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(db_path=home / "state.db")
    traced_sql: list[str] = []

    try:
        # 制造一笔真实 WAL 写入，再通过 SQLite C 层 trace 回调捕获后台维护线程实际执行的 SQL。
        db.create_session("bg-s1", source="web")
        db.append_message("bg-s1", "user", "测试 WAL checkpoint 后台执行")
        db._conn.set_trace_callback(traced_sql.append)
        with caplog.at_level("WARNING"):
            db._schedule_maintenance(checkpoint=True, fts_merge=False)
            deadline = time.monotonic() + 3.0
            while (
                not any("wal_checkpoint" in sql.lower() for sql in list(traced_sql))
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
        db._conn.set_trace_callback(None)
        cp_sqls = [sql for sql in traced_sql if "wal_checkpoint" in sql.lower()]
        assert cp_sqls, f"后台维护线程未真实执行 wal_checkpoint，捕获 SQL={traced_sql}"
        assert all("passive" in sql.lower() for sql in cp_sqls), cp_sqls
        assert all("truncate" not in sql.lower() for sql in cp_sqls), cp_sqls
        assert "WAL checkpoint (PASSIVE) failed" not in caplog.text
        assert "maintenance worker" not in caplog.text.lower()
        worker = db._maint_thread
    finally:
        db.close()

    if worker is not None:
        worker.join(timeout=2.0)
        assert not worker.is_alive(), "SessionDB.close() 未能优雅停止后台维护线程"


# ---------------------------------------------------------------------------
# 5. 双 HERMES_HOME (A->B->A) 只读连接池与 plugin_storage 连接池强隔离守卫
# ---------------------------------------------------------------------------
def test_readonly_pool_a_b_a_isolation_inode_invalidation_and_offline_access(tmp_path, monkeypatch):
    """双库 A->B->A 池化复用、隔离、跨写 data_version 可见、换 inode 失效、兼容 offline_file_access。"""
    _force_wal_capable(monkeypatch)
    home_a = _make_home(tmp_path, "pool-a")
    home_b = _make_home(tmp_path, "pool-b")
    db_a = home_a / "state.db"
    db_b = home_b / "state.db"

    for path, sid in ((db_a, "sess-a1"), (db_b, "sess-b1")):
        w = SessionDB(db_path=path)
        w.create_session(sid, source="web")
        w.append_message(sid, "user", f"hello {sid}")
        w.close()

    # A -> B -> A 交替打开只读池连接，验证严格隔离且二次回到 A 复用同一底层 sqlite3.Connection
    ro_a1 = _open_session_db_at_path(db_a, read_only=True)
    conn_a1 = ro_a1._conn
    assert [r["id"] for r in ro_a1.list_sessions_rich(limit=10, compact_rows=True)] == ["sess-a1"]
    ro_a1.close()

    ro_b1 = _open_session_db_at_path(db_b, read_only=True)
    conn_b1 = ro_b1._conn
    assert conn_b1 is not conn_a1
    assert [r["id"] for r in ro_b1.list_sessions_rich(limit=10, compact_rows=True)] == ["sess-b1"]
    ro_b1.close()

    ro_a2 = _open_session_db_at_path(db_a, read_only=True)
    assert ro_a2._conn is conn_a1, "同库只读池未复用底层连接"
    ro_a2.close()

    # 外部写入后，池化读连接通过 data_version 立即看到新数据
    w_a = SessionDB(db_path=db_a)
    w_a.create_session("sess-a2", source="web")
    w_a.close()

    ro_a3 = _open_session_db_at_path(db_a, read_only=True)
    ids_after_write = {r["id"] for r in ro_a3.list_sessions_rich(limit=10, compact_rows=True)}
    assert ids_after_write == {"sess-a1", "sess-a2"}
    ro_a3.close()

    # offline_file_access 必须安全回收空闲只读连接而不触发 LiveConnectionError
    with offline_file_access(db_a, what="wave2-forensic-check"):
        pass

    # 替换文件（换 inode）后，绝不继续服务旧句柄数据
    rebuilt_path = tmp_path / "rebuilt-a.db"
    rebuilt = SessionDB(db_path=rebuilt_path)
    rebuilt.create_session("sess-a-rebuilt", source="web")
    rebuilt.close()
    for suffix in ("-wal", "-shm"):
        sidecar = db_a.with_name(db_a.name + suffix)
        if sidecar.exists():
            sidecar.unlink()
    db_a.unlink()
    shutil.copy2(rebuilt_path, db_a)

    ro_a4 = _open_session_db_at_path(db_a, read_only=True)
    try:
        assert ro_a4._conn is not conn_a1
        assert [r["id"] for r in ro_a4.list_sessions_rich(limit=10, compact_rows=True)] == ["sess-a-rebuilt"]
    finally:
        ro_a4.close()


def test_plugin_storage_pool_a_b_a_isolation_reentrancy_and_cleanup(tmp_path):
    """plugin_storage 连接池必须保证 A->B->A 隔离、closing 回滚复位、同线程重入、换 inode 失效。"""
    home_a = _make_home(tmp_path, "plug-a")
    home_b = _make_home(tmp_path, "plug-b")

    # A 写入并标记 schema 初始化
    tok_a = set_hermes_home_override(str(home_a))
    try:
        with closing(plugin_db("jubao-drama")) as conn_a1:
            raw_a1 = conn_a1._raw()
            assert conn_a1.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert is_plugin_schema_initialized(conn_a1) is False
            conn_a1.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            conn_a1.execute("INSERT INTO kv VALUES ('who', 'A')")
            conn_a1.commit()
            mark_plugin_schema_initialized(conn_a1)
            assert is_plugin_schema_initialized(conn_a1) is True
            # 故意留下未提交脏写入与自定义 row_factory，验证 closing() 归还池时自动回滚并复位
            conn_a1.row_factory = sqlite3.Row
            conn_a1.execute("INSERT INTO kv VALUES ('dirty', 'uncommitted')")
    finally:
        reset_hermes_home_override(tok_a)

    # 切到 B 写入不同数据
    tok_b = set_hermes_home_override(str(home_b))
    try:
        with closing(plugin_db("jubao-drama")) as conn_b:
            assert conn_b._raw() is not raw_a1
            assert is_plugin_schema_initialized(conn_b) is False
            conn_b.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            conn_b.execute("INSERT INTO kv VALUES ('who', 'B')")
            conn_b.commit()
            mark_plugin_schema_initialized(conn_b)
    finally:
        reset_hermes_home_override(tok_b)

    # 切回 A：必须复用同一连接、读到 A 数据、无 dirty 行、row_factory 已复位、同线程嵌套重入安全
    tok_a2 = set_hermes_home_override(str(home_a))
    try:
        with closing(plugin_db("jubao-drama")) as outer:
            assert outer._raw() is raw_a1
            assert outer.row_factory is None
            assert is_plugin_schema_initialized(outer) is True
            rows = dict(outer.execute("SELECT k, v FROM kv").fetchall())
            assert rows == {"who": "A"}

            # 同线程重入必须获得独立连接，互不踩踏事务
            outer.execute("INSERT INTO kv VALUES ('outer', 'pending')")
            with closing(plugin_db("jubao-drama")) as inner:
                assert inner._raw() is not outer._raw()
                assert dict(inner.execute("SELECT k, v FROM kv").fetchall()) == {"who": "A"}
            outer.rollback()

        # 删除重建 data.db（换 inode）后，池化连接与 schema 标记自动失效重开
        db_file = plugin_data_dir("jubao-drama") / "data.db"
        assert db_file.exists()
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{db_file}{suffix}")
            if p.exists():
                p.unlink()
        with closing(plugin_db("jubao-drama")) as fresh:
            assert fresh._raw() is not raw_a1
            assert is_plugin_schema_initialized(fresh) is False
    finally:
        reset_hermes_home_override(tok_a2)

    assert close_plugin_db_pool() >= 1


# ---------------------------------------------------------------------------
# 6. Schema v32 物化列、索引计划、is_model_only 与批量压缩链/搜索水合
# ---------------------------------------------------------------------------
def test_v32_materialized_index_plan_and_batch_hydration(tmp_path, monkeypatch):
    """list_sessions_rich 走 idx_sessions_list_order 无 temp B-tree；压缩链批量查询与搜索去重一致。"""
    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "v32-index")
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(db_path=home / "state.db")
    try:
        for idx in range(15):
            sid = f"sess-{idx:02d}"
            db.create_session(sid, source="web", model="test-model")
            db.append_message(sid, "user", f"测试剧集大纲第{idx}集关键词星河", timestamp=1000.0 + idx)
            db.append_message(sid, "assistant", f"收到第{idx}集", timestamp=1000.5 + idx)

        # 验证 list_sessions_rich 主查询使用 idx_sessions_list_order 且无 temp B-tree 排序
        plan_sql = (
            "EXPLAIN QUERY PLAN "
            "SELECT id FROM sessions "
            "WHERE archived = 0 AND hidden = 0 AND is_listable = 1 "
            "ORDER BY last_active_at DESC, started_at DESC, id DESC LIMIT 10"
        )
        plan_lines = [r[3] for r in db._conn.execute(plan_sql).fetchall()]
        plan_text = "\n".join(plan_lines)
        assert "idx_sessions_list_order" in plan_text, plan_text
        assert "USE TEMP B-TREE" not in plan_text.upper(), plan_text

        # 验证 messages.is_model_only 物化列与索引分页
        db.append_message(
            "sess-01",
            "user",
            "隐藏系统指令",
            timestamp=2000.0,
            display_metadata={"model_only": True},
        )
        is_mo = db._conn.execute(
            "SELECT is_model_only FROM messages WHERE session_id='sess-01' AND content='隐藏系统指令'"
        ).fetchone()[0]
        assert is_mo == 1
        # 显示历史视图（include_compacted=True）通过 idx_messages_display_page 索引过滤 model_only 行
        visible_msgs = db.get_messages("sess-01", include_compacted=True)
        assert all(m["content"] != "隐藏系统指令" for m in visible_msgs)
        page_plan = "\n".join(
            r[3]
            for r in db._conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT display_order FROM messages "
                "WHERE session_id = 'sess-01' AND (active = 1 OR compacted = 1) AND is_model_only = 0 "
                "GROUP BY display_order ORDER BY display_order DESC LIMIT 10"
            ).fetchall()
        )
        assert "idx_messages_display_page" in page_plan, page_plan

        # 验证压缩链批量查询与单条查询 100% 一致
        db.create_session("chain-root", source="web")
        db.append_message("chain-root", "user", "压缩链独有密语琥珀", timestamp=3000.0)
        db.publish_compression_child(
            parent_session_id="chain-root",
            child_session_id="chain-tip",
            source="web",
            messages=[{"role": "assistant", "content": "压缩摘要"}],
            require_compression_lease=False,
        )
        db.append_message("chain-tip", "user", "后续续写", timestamp=3100.0)

        batch_chains = db.get_compression_chains_batch(["chain-root", "chain-tip"])
        assert batch_chains["chain-root"] == db.get_compression_chain("chain-root")
        assert batch_chains["chain-tip"] == db.get_compression_chain("chain-tip")
        assert batch_chains["chain-root"][-1] == "chain-tip"

        # 列表投影应将压缩链收口到末端 chain-tip
        listed_ids = [r["id"] for r in db.list_sessions_rich(limit=50, compact_rows=True)]
        assert "chain-tip" in listed_ids
        assert "chain-root" not in listed_ids
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7 & 8. 跨层 since_row_id + ETag/304、热读缓存即时失效、status TTL/非阻塞、methods_session 精确窗口
# ---------------------------------------------------------------------------
def test_messages_since_row_id_etag_304_and_hot_read_cache_invalidation(tmp_path, monkeypatch):
    """验证 /api/sessions/{id}/messages 增量+304 契约，以及 /api/sessions 短缓存写入即时失效。"""
    import hermes_state

    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "web-etag")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", home / "state.db")

    db = SessionDB(db_path=home / "state.db")
    try:
        db.create_session("s-incr", source="web", model="test-model")
        m1 = db.append_message("s-incr", "user", "第一句", timestamp=100.0)
        m2 = db.append_message("s-incr", "assistant", "第二句", timestamp=101.0)
    finally:
        db.close()

    with TestClient(web_server_mod.app) as client:
        client.headers[web_server_mod._SESSION_HEADER_NAME] = web_server_mod._SESSION_TOKEN
        # 1) 首次全量拉取：返回 200、latest_row_id、data_version、ETag、pagination.has_more
        r_full = client.get("/api/sessions/s-incr/messages?limit=500&order=latest&inline_images=false")
        assert r_full.status_code == 200
        full_body = r_full.json()
        etag1 = r_full.headers.get("etag")
        assert etag1
        assert full_body["latest_row_id"] == m2
        assert full_body["data_version"] is not None
        assert [m["id"] for m in full_body["messages"]] == [m1, m2]
        assert full_body["pagination"]["has_more"] is False

        # 2) 携带 since_row_id=m2 与首次全量 ETag：无新消息必须直接返回 304
        r_304 = client.get(
            f"/api/sessions/s-incr/messages?limit=500&order=latest&inline_images=false&since_row_id={m2}",
            headers={"If-None-Match": etag1},
        )
        assert r_304.status_code == 304

        # 3) 客户端游标落后（since_row_id=m1 < m2），即使携带最新 ETag 也绝不可返 304
        r_lagging = client.get(
            f"/api/sessions/s-incr/messages?limit=500&order=latest&inline_images=false&since_row_id={m1}",
            headers={"If-None-Match": etag1},
        )
        assert r_lagging.status_code == 200
        assert [m["id"] for m in r_lagging.json()["messages"]] == [m2]

        # 4) 写入新消息后，携带旧 ETag + since_row_id=m2 返回 200 纯增量与新 ETag
        db2 = SessionDB(db_path=home / "state.db")
        try:
            m3 = db2.append_message("s-incr", "user", "第三句增量", timestamp=102.0)
        finally:
            db2.close()

        r_delta = client.get(
            f"/api/sessions/s-incr/messages?limit=500&order=latest&inline_images=false&since_row_id={m2}",
            headers={"If-None-Match": etag1},
        )
        assert r_delta.status_code == 200
        delta_body = r_delta.json()
        etag2 = r_delta.headers.get("etag")
        assert etag2 and etag2 != etag1
        assert delta_body["latest_row_id"] == m3
        assert [m["id"] for m in delta_body["messages"]] == [m3]

        # 5) 携带新 ETag + since_row_id=m3 再次命中 304
        r_304_again = client.get(
            f"/api/sessions/s-incr/messages?limit=500&order=latest&inline_images=false&since_row_id={m3}",
            headers={"If-None-Match": etag2},
        )
        assert r_304_again.status_code == 304

        # 6) /api/sessions 短缓存：首次查询缓存后，写入新会话立即可见（零陈旧结果）
        s_before = client.get("/api/sessions?limit=20&offset=0").json()
        assert [s["id"] for s in s_before["sessions"]] == ["s-incr"]

        db3 = SessionDB(db_path=home / "state.db")
        try:
            db3.create_session("s-brand-new", source="web", model="test-model")
            db3.append_message("s-brand-new", "user", "刚创建", timestamp=200.0)
        finally:
            db3.close()

        s_after = client.get("/api/sessions?limit=20&offset=0").json()
        assert "s-brand-new" in {s["id"] for s in s_after["sessions"]}


def test_status_count_ttl_and_async_offload_nonblocking(tmp_path, monkeypatch):
    """status.py 活跃计数走索引 COUNT(*) + TTL 复用，且异步路由卸载后不阻塞事件循环心跳。"""
    import hermes_state
    import hermes_cli.web_routers.status as status_router

    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "status-ttl")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", home / "state.db")
    db = SessionDB(db_path=home / "state.db")
    try:
        db.create_session("open-1", source="web")
        db.create_session("closed-1", source="web")
        db.end_session("closed-1", end_reason="normal")
    finally:
        db.close()

    # 清理 status 活跃数缓存后，通过观测只读连接池获取次数验证 3s TTL 命中（保留默认打开器以激活缓存）
    status_router._status_active_count_cache.clear()
    acquire_calls = []
    real_acquire_ro = hermes_state_registry.acquire_readonly

    def _spy_acquire_ro(*args, **kwargs):
        acquire_calls.append(1)
        return real_acquire_ro(*args, **kwargs)

    monkeypatch.setattr(hermes_state_registry, "acquire_readonly", _spy_acquire_ro)
    assert status_router._count_status_active_sessions() == 1
    assert status_router._count_status_active_sessions() == 1
    assert len(acquire_calls) == 1, "3s TTL 内重复查询活跃会话数不应重复查库"

    # 验证 status 活跃计数 SQL 完整命中 idx_sessions_active_open 覆盖索引
    check_ro = SessionDB(db_path=home / "state.db", read_only=True)
    try:
        plan_text = "\n".join(
            r[3]
            for r in check_ro._conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT COUNT(*) FROM sessions "
                "WHERE ended_at IS NULL AND archived = 0 AND hidden = 0 AND last_active_at > ?",
                (0.0,),
            ).fetchall()
        )
        assert "idx_sessions_active_open" in plan_text, plan_text
    finally:
        check_ro.close()

    # 事件循环心跳测试：模拟慢同步收集函数，验证 get_system_stats 在线程池运行期间事件循环仍持续 tick
    def _slow_stats():
        time.sleep(0.15)
        return {"ok": True}

    monkeypatch.setattr(status_router, "_collect_system_stats_sync", _slow_stats)

    async def _check_loop_not_blocked():
        ticks = 0
        done = asyncio.Event()

        async def _ticker():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(_ticker())
        try:
            res = await status_router.get_system_stats()
            assert res == {"ok": True}
        finally:
            done.set()
            await ticker_task
        assert ticks >= 5, f"异步端点阻塞了事件循环，心跳仅跳动 {ticks} 次"

    asyncio.run(_check_loop_not_blocked())


def test_tui_gateway_session_list_uses_exact_window_instead_of_200(monkeypatch):
    """tui_gateway/methods_session.py 的 session.list / session.most_recent 走精确窗口，不再硬拉 200。"""
    from contextlib import nullcontext
    import tui_gateway.methods_session as ms_mod
    import tui_gateway.server as srv_mod

    observed_limits: list[int] = []

    class FakeDB:
        def list_sessions_rich(
            self,
            *,
            source=None,
            limit=20,
            order_by_last_active=True,
            compact_rows=False,
            include_hidden=False,
            include_subagents=False,
        ):
            observed_limits.append(limit)
            return [
                {
                    "id": f"s-{i}",
                    "source": "tui",
                    "started_at": 100.0 - i,
                    "last_active": 100.0 - i,
                    "message_count": 2,
                    "title": f"title-{i}",
                }
                for i in range(min(limit, 10))
            ]

    rows, raw_count = ms_mod._listing_rows_with_raw_count(FakeDB(), 5, source="tui")
    assert len(rows) == 5 and raw_count == 5

    observed_limits.clear()
    fake_db = FakeDB()
    list_handler = srv_mod._methods["session.list"]
    most_recent_handler = srv_mod._methods["session.most_recent"]
    monkeypatch.setattr(srv_mod, "_profile_db", lambda _params=None, **_kw: nullcontext(fake_db))

    resp_list = list_handler(1, {"limit": 3, "offset": 2})
    assert "result" in resp_list
    assert len(resp_list["result"]["sessions"]) == 3
    assert observed_limits and max(observed_limits) < 200, f"session.list 仍硬拉大窗口: {observed_limits}"

    observed_limits.clear()
    resp_recent = most_recent_handler(2, {})
    assert "result" in resp_recent
    assert resp_recent["result"]["session_id"] == "s-0"
    assert observed_limits and max(observed_limits) < 200, f"session.most_recent 仍硬拉大窗口: {observed_limits}"


def test_readonly_pool_lru_eviction_and_search_analytics_batch_and_cache(tmp_path, monkeypatch):
    """验证只读 LRU 池超容物理关闭无 FD 泄漏、搜索批量水合消 N+1 及 analytics/profiles 短缓存即时失效。"""
    import hermes_state
    from hermes_cli.sqlite_safe_read import has_live_connection

    _force_wal_capable(monkeypatch)
    # 1) 只读 LRU 池容量上限设 2，依次打开 4 个独立库，验证池长 <= 2 且被淘汰库不再持有活跃追踪连接
    monkeypatch.setattr(hermes_state_registry, "_RO_POOL_MAX", 2)
    db_paths = []
    for idx in range(4):
        h = _make_home(tmp_path, f"lru-{idx}")
        p = h / "state.db"
        w = SessionDB(db_path=p)
        w.create_session(f"lru-sess-{idx}", source="web")
        w.close()
        db_paths.append(p)

    for p in db_paths:
        ro = _open_session_db_at_path(p, read_only=True)
        ro.list_sessions_rich(limit=5, compact_rows=True)
        ro.close()

    assert hermes_state_registry.stats()["idle_readonly_handles"] <= 2
    # 最早进入的 2 个库应已被 LRU 物理关闭，不再被 sqlite_safe_read 追踪为活跃连接
    assert has_live_connection(db_paths[0]) is False
    assert has_live_connection(db_paths[1]) is False

    # 2) 搜索批量水合 + 压缩链收口 + analytics/profiles 短缓存写入即时失效
    home = _make_home(tmp_path, "search-analytics")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", home / "state.db")

    db = SessionDB(db_path=home / "state.db")
    try:
        for idx in range(3):
            sid = f"search-s-{idx}"
            db.create_session(sid, source="web", model="model-a")
            db.append_message(sid, "user", f"星河剧集测试样本{idx}", timestamp=100.0 + idx)
        db.create_session("search-parent", source="web", model="model-a")
        db.append_message("search-parent", "user", "独家密语青瓷碗", timestamp=150.0)
        db.publish_compression_child(
            parent_session_id="search-parent",
            child_session_id="search-tip",
            source="web",
            messages=[{"role": "assistant", "content": "摘要"}],
            require_compression_lease=False,
        )
        db.append_message("search-tip", "user", "继续写青瓷线索", timestamp=160.0)
    finally:
        db.close()

    # 若退化回逐条 get_session_rich_row，此处直接断言失败
    single_rich_calls = []
    real_single_rich = SessionDB.get_session_rich_row

    def _spy_single_rich(self, *args, **kwargs):
        single_rich_calls.append(args)
        return real_single_rich(self, *args, **kwargs)

    monkeypatch.setattr(SessionDB, "get_session_rich_row", _spy_single_rich)

    with TestClient(web_server_mod.app) as client:
        client.headers[web_server_mod._SESSION_HEADER_NAME] = web_server_mod._SESSION_TOKEN

        sr = client.get("/api/sessions/search?q=青瓷碗&limit=10")
        assert sr.status_code == 200
        hits = sr.json()["results"]
        assert any(h["session_id"] == "search-tip" for h in hits)
        assert single_rich_calls == [], f"搜索命中水合退化为 N+1 单条查询: {single_rich_calls}"

        # /api/analytics/usage、/api/analytics/models、/api/profiles/sessions 短缓存并在新写入后即时失效
        u1 = client.get("/api/analytics/usage?days=30")
        m1 = client.get("/api/analytics/models?days=30")
        p1 = client.get("/api/profiles/sessions?limit=20")
        assert u1.status_code == 200 and m1.status_code == 200 and p1.status_code == 200
        before_usage_models = {row.get("model") for row in u1.json().get("by_model", [])}
        assert "model-b" not in before_usage_models

        db_add = SessionDB(db_path=home / "state.db")
        try:
            db_add.create_session("search-new-after-cache", source="web", model="model-b")
            db_add.append_message("search-new-after-cache", "user", "新写入", timestamp=500.0)
        finally:
            db_add.close()

        u2 = client.get("/api/analytics/usage?days=30")
        m2 = client.get("/api/analytics/models?days=30")
        p2 = client.get("/api/profiles/sessions?limit=20")
        assert u2.status_code == 200 and m2.status_code == 200 and p2.status_code == 200
        assert "model-b" in {row.get("model") for row in u2.json().get("by_model", [])}
        assert "model-b" in {row.get("model") for row in m2.json().get("models", [])}
        assert "search-new-after-cache" in {row.get("id") for row in p2.json().get("sessions", [])}


def test_monotonic_data_version_consistent_across_connections_and_in_place_edit(tmp_path, monkeypatch):
    """阻断 1 守卫：静止库上不同年龄只读连接 data_version/ETag 一致且稳定 304；
    原地改稿（latest_row_id 不变）后驱逐只读池强开新连接必推进版本并返 200 最新正文（严禁误返 304）。"""
    import hermes_state

    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "monotonic-dv")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", home / "state.db")

    db_path = home / "state.db"
    writer = SessionDB(db_path=db_path)
    try:
        writer.create_session("s-inplace", source="web", model="test-model")
        m1 = writer.append_message("s-inplace", "user", "第一版台词原文", timestamp=100.0)
        m2 = writer.append_message("s-inplace", "assistant", "第一版回复", timestamp=101.0)
    finally:
        writer.close()

    # 1) 构造一条旧只读连接 r1，在其打开后写入一条新消息使其连接局部 PRAGMA data_version > 2
    r1 = _open_session_db_at_path(db_path, read_only=True)
    dv_before = r1._conn.execute("PRAGMA data_version").fetchone()[0]
    w2 = SessionDB(db_path=db_path)
    try:
        m3 = w2.append_message("s-inplace", "user", "第二轮待原地修改的用户消息", timestamp=102.0)
    finally:
        w2.close()
    dv_r1 = r1._conn.execute("PRAGMA data_version").fetchone()[0]
    assert dv_r1 > dv_before, f"旧只读连接应推进局部 data_version: {dv_before} -> {dv_r1}"
    # 将 r1 归还池中（作为后续 HTTP 请求复用的旧连接），并新开一条独立只读连接 r2（局部 data_version == 2）
    r2 = SessionDB(db_path=db_path, read_only=True)
    try:
        dv_r2 = r2._conn.execute("PRAGMA data_version").fetchone()[0]
        assert dv_r2 != dv_r1, "新旧只读连接局部 PRAGMA data_version 应互不相同以验证跨连接一致性"
        # 在静止库上直接校验 resolve_db_monotonic_version：不同年龄连接必须返回完全一致的指纹与缓存键
        ident_r1, ver_r1 = hermes_state_registry.resolve_db_monotonic_version(db_path, conn=r1._conn, db=r1)
        ident_r2, ver_r2 = hermes_state_registry.resolve_db_monotonic_version(db_path, conn=r2._conn, db=r2)
        assert ver_r1 == ver_r2
        assert ident_r1 == ident_r2
        assert isinstance(ver_r1, str) and ver_r1.startswith("v") and len(ver_r1) <= 128
    finally:
        r2.close()
        r1.close()

    with TestClient(web_server_mod.app) as client:
        client.headers[web_server_mod._SESSION_HEADER_NAME] = web_server_mod._SESSION_TOKEN

        # 2) 旧池连接 r1 服务首次全量请求
        resp_old_conn = client.get("/api/sessions/s-inplace/messages?limit=500&order=latest&inline_images=false")
        assert resp_old_conn.status_code == 200
        body_old = resp_old_conn.json()
        etag_old = resp_old_conn.headers.get("etag")
        dv_old = body_old["data_version"]
        assert isinstance(dv_old, str) and dv_old.startswith("v")
        assert body_old["latest_row_id"] == m3
        assert etag_old

        # 驱逐只读池强制开全新连接（局部 data_version 归 2）：静止库上必须返回完全一致的 data_version/ETag 且稳定 304
        hermes_state_registry.evict_idle_readonly()
        resp_fresh_conn = client.get("/api/sessions/s-inplace/messages?limit=500&order=latest&inline_images=false")
        assert resp_fresh_conn.status_code == 200
        assert resp_fresh_conn.json()["data_version"] == dv_old
        assert resp_fresh_conn.headers.get("etag") == etag_old

        hermes_state_registry.evict_idle_readonly()
        resp_304 = client.get(
            f"/api/sessions/s-inplace/messages?limit=500&order=latest&inline_images=false&since_row_id={m3}",
            headers={"If-None-Match": etag_old},
        )
        assert resp_304.status_code == 304

        # 3) 同进程原地改稿（latest_row_id 保持为 m3 不变）后立即驱逐只读池强开新连接（dv == 2）
        w_edit = SessionDB(db_path=db_path)
        try:
            updated = w_edit.set_user_message_content("s-inplace", m3, "原地改稿后的全新台词内容")
            assert updated == 1
        finally:
            w_edit.close()
        hermes_state_registry.evict_idle_readonly()

        resp_after_edit = client.get(
            "/api/sessions/s-inplace/messages?limit=500&order=latest&inline_images=false",
            headers={"If-None-Match": etag_old},
        )
        assert resp_after_edit.status_code == 200, "原地改稿后带旧 If-None-Match 严禁误返 304"
        body_after = resp_after_edit.json()
        etag_after = resp_after_edit.headers.get("etag")
        assert body_after["latest_row_id"] == m3
        assert body_after["data_version"] != dv_old
        assert etag_after and etag_after != etag_old
        assert body_after["messages"][-1]["content"] == "原地改稿后的全新台词内容"

        # 4) 模拟跨进程/外部原生 sqlite3 原地改写（绕过 bump_db_write_epoch）后驱逐只读池强开新连接
        ext = sqlite3.connect(str(db_path))
        try:
            ext.execute("UPDATE messages SET content = ? WHERE id = ?", ("外部进程原地修订台词", m3))
            ext.commit()
        finally:
            ext.close()
        hermes_state_registry.evict_idle_readonly()

        resp_after_ext = client.get(
            "/api/sessions/s-inplace/messages?limit=500&order=latest&inline_images=false",
            headers={"If-None-Match": etag_after},
        )
        assert resp_after_ext.status_code == 200, "跨进程原地改稿后带旧 If-None-Match 严禁误返 304"
        assert resp_after_ext.json()["data_version"] != body_after["data_version"]
        assert resp_after_ext.headers.get("etag") != etag_after
        assert resp_after_ext.json()["messages"][-1]["content"] == "外部进程原地修订台词"
        assert m1 < m2 < m3


def test_preview_text_null_invalidation_backfills_earliest_user_message(tmp_path, monkeypatch):
    """阻断 2 守卫：sessions.preview_text 失效置 NULL 后再追加新用户消息，必须回填最早一条有效用户消息而非最新消息。"""
    _force_wal_capable(monkeypatch)
    home = _make_home(tmp_path, "preview-null-backfill")
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(db_path=home / "state.db")
    try:
        db.create_session("s-prev", source="web")
        db.append_message("s-prev", "user", "最早的开场核心设定", timestamp=100.0)
        db.append_message("s-prev", "assistant", "好的已收到", timestamp=101.0)
        db.append_message("s-prev", "user", "第二轮补充要求", timestamp=200.0)

        # 模拟原始 SQL 路径将 preview_text 置 NULL 触发失效
        db._conn.execute("UPDATE sessions SET preview_text = NULL WHERE id = 's-prev'")
        db._conn.commit()

        # 追加一条新的用户消息：物化维护不得用最新消息覆盖最早的用户消息预览
        db.append_message("s-prev", "user", "第三轮最新追加消息", timestamp=300.0)

        preview_text = db._conn.execute(
            "SELECT preview_text FROM sessions WHERE id = 's-prev'"
        ).fetchone()[0]
        assert preview_text == "最早的开场核心设定"

        # 核对 list_sessions_rich 输出同样为最早一条用户消息
        row = next(r for r in db.list_sessions_rich(limit=10, compact_rows=True) if r["id"] == "s-prev")
        assert row["preview"] == "最早的开场核心设定"
    finally:
        db.close()
