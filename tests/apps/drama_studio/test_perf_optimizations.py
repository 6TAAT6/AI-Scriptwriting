"""页面加载、模型切换与创作对话性能优化的回归、并发与隔离守卫测试。"""

from __future__ import annotations

from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]


def test_i18n_locale_cache_hit_invalidation_and_trust_bounds(tmp_path, monkeypatch):
    """语言包按内容摘要命中缓存，文件变更立即失效，且目录/文件权限或链接异常时拒绝信任磁盘缓存。"""
    import agent.i18n_layers as i18n_layers

    locale_file = tmp_path / "zh.yaml"
    locale_file.write_text('greeting:\n  hello: "你好，世界"\n', encoding="utf-8")

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(mode=0o700)
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    monkeypatch.setattr(i18n_layers, "_locale_disk_cache_dir", lambda: cache_dir)

    first = i18n_layers.parse_locale_file(locale_file)
    assert first == {"greeting.hello": "你好，世界"}

    # 修改返回值不应污染缓存。
    first["greeting.hello"] = "已篡改"
    second = i18n_layers.parse_locale_file(locale_file)
    assert second == {"greeting.hello": "你好，世界"}

    # 清空进程内缓存后，受信任 0700/0600 磁盘缓存应直接命中，无需再次调用 YAML 解析器。
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    import hermes_yaml
    monkeypatch.setattr(hermes_yaml, "YAML", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应重新解析 YAML")))
    from_disk = i18n_layers.parse_locale_file(locale_file)
    assert from_disk == {"greeting.hello": "你好，世界"}
    monkeypatch.undo()

    # 若磁盘缓存条目被篡改且权限变为 0644 或变为软链，或者目录权限放宽为 0755，均必须拒绝磁盘缓存并回退源解析。
    cache_dir = tmp_path / "untrusted-cache"
    cache_dir.mkdir(mode=0o700)
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    monkeypatch.setattr(i18n_layers, "_locale_disk_cache_dir", lambda: cache_dir)
    i18n_layers.parse_locale_file(locale_file)
    json_files = list(cache_dir.glob("*.json"))
    assert len(json_files) == 1
    entry_file = json_files[0]
    entry_file.write_text('{"v":1,"sha256":"' + entry_file.stem + '","entries":{"greeting.hello":"被注入"}}', encoding="utf-8")
    os.chmod(entry_file, 0o644)
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    assert i18n_layers.parse_locale_file(locale_file) == {"greeting.hello": "你好，世界"}

    # 恢复文件 0600 但将目录改为 0755，同样必须拒绝读取被篡改的缓存。
    os.chmod(entry_file, 0o600)
    os.chmod(cache_dir, 0o755)
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    assert i18n_layers.parse_locale_file(locale_file) == {"greeting.hello": "你好，世界"}

    # 软链条目同样拒绝。
    os.chmod(cache_dir, 0o700)
    target_json = tmp_path / "external.json"
    target_json.write_text('{"v":1,"sha256":"x","entries":{"greeting.hello":"被注入"}}', encoding="utf-8")
    os.chmod(target_json, 0o600)
    entry_file.unlink()
    entry_file.symlink_to(target_json)
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    assert i18n_layers.parse_locale_file(locale_file) == {"greeting.hello": "你好，世界"}

    # 命名管道（无写端 FIFO）等非普通文件绝不阻塞打开，立即回退源 YAML 解析。
    entry_file.unlink()
    os.mkfifo(entry_file, mode=0o600)
    monkeypatch.setattr(i18n_layers, "_parsed_locale_cache", {})
    fifo_result: list[dict[str, str]] = []
    fifo_thread = threading.Thread(target=lambda: fifo_result.append(i18n_layers.parse_locale_file(locale_file)), daemon=True)
    fifo_thread.start()
    fifo_thread.join(timeout=1.5)
    assert not fifo_thread.is_alive(), "语言包缓存读取遇到命名管道时不得阻塞"
    assert fifo_result == [{"greeting.hello": "你好，世界"}]


def test_concurrent_config_writes_preserve_all_keys_and_isolate_profiles(tmp_path, monkeypatch):
    """并发写配置按各 profile 串行读-改-写，不丢失键值且 A→B→A 互不污染。"""
    import hermes_yaml as yaml
    from hermes_cli.web_routers.config_env import _config_profile_scope
    from tui_gateway import server

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "root"))
    for name in ("a", "b"):
        pdir = tmp_path / "root" / "profiles" / name
        pdir.mkdir(parents=True)
        (pdir / "config.yaml").write_text("{}\n", encoding="utf-8")

    barrier = threading.Barrier(2)

    def write_theme():
        with _config_profile_scope("a"):
            barrier.wait(timeout=5)
            server._write_config_key("display.tui_theme", "dark")

    def write_sections():
        with _config_profile_scope("a"):
            barrier.wait(timeout=5)
            server._write_display_sections(sections={"thinking": "expanded"}, show_reasoning=True)

    t1 = threading.Thread(target=write_theme)
    t2 = threading.Thread(target=write_sections)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    cfg_a = yaml.safe_load((tmp_path / "root" / "profiles" / "a" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg_a["display"]["tui_theme"] == "dark"
    assert cfg_a["display"]["show_reasoning"] is True
    assert cfg_a["display"]["sections"]["thinking"] == "expanded"

    with _config_profile_scope("b"):
        server._write_config_key("display.tui_theme", "light")
    with _config_profile_scope("a"):
        assert server._load_cfg_raw()["display"]["tui_theme"] == "dark"
    with _config_profile_scope("b"):
        assert server._load_cfg_raw()["display"]["tui_theme"] == "light"

    # 验证超过 512 个临时配置路径创建并释放后，仍在持有中的原路径写锁绝不会一分为二。
    target_cfg = tmp_path / "root" / "profiles" / "a" / "config.yaml"
    contender_entered = threading.Event()
    release_holder = threading.Event()
    holder_acquired = threading.Event()

    def hold_first():
        with server._profile_cfg_write_lock(target_cfg):
            holder_acquired.set()
            release_holder.wait(timeout=5)

    holder = threading.Thread(target=hold_first)
    holder.start()
    assert holder_acquired.wait(timeout=5)
    for idx in range(600):
        with server._profile_cfg_write_lock(tmp_path / "ephemeral" / f"p-{idx}" / "config.yaml"):
            pass

    def contend_second():
        with server._profile_cfg_write_lock(target_cfg):
            contender_entered.set()

    contender = threading.Thread(target=contend_second)
    contender.start()
    assert not contender_entered.wait(timeout=0.15), "大量其他路径创建后，同一配置文件写锁不得分裂为第二把锁"
    release_holder.set()
    holder.join(timeout=5)
    contender.join(timeout=5)
    assert contender_entered.is_set()


def test_model_switch_coordinates_with_running_turn_and_stale_prewarm_timer(tmp_path, monkeypatch):
    """空闲会话（真实 Lock）切换不自锁，运行中排队切换在下一轮可正常消费，已关闭会话拒绝切换，且旧预热定时器不误触发。"""
    from tui_gateway import server

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True)
    (tmp_path / "home" / "config.yaml").write_text("{}\n", encoding="utf-8")

    class _FakeAgent:
        def __init__(self, model="old-model", provider="custom"):
            self.model = model
            self.provider = provider
            self.api_key = "old-k"
            self.base_url = "http://127.0.0.1:9/v1"
            self.api_mode = "chat_completions"
            self.reasoning_config = None
            self._session_db = None

        def switch_model(self, *, new_model, new_provider, api_key, base_url, api_mode, capabilities=None):
            self.model = new_model
            self.provider = new_provider
            self.api_key = api_key
            self.base_url = base_url
            self.api_mode = api_mode

    # 1. 空闲已构建会话（真实非可重入 threading.Lock）执行模型切换不自锁且立即写入标记。
    idle_session = {
        "agent": _FakeAgent(),
        "agent_ready": threading.Event(),
        "running": False,
        "session_key": "idle-live-session",
        "history": [],
        "history_lock": threading.Lock(),
        "agent_build_lock": threading.Lock(),
    }
    idle_session["agent_ready"].set()
    monkeypatch.setitem(server._sessions, "idle-live-session", idle_session)

    import hermes_cli.model_switch as ms_mod
    monkeypatch.setattr(
        ms_mod,
        "switch_model",
        lambda **kw: SimpleNamespace(
            success=True,
            new_model="idle-switched-model",
            target_provider="custom",
            base_url="http://127.0.0.1:9/v1",
            api_key="k",
            api_mode="chat_completions",
            warning_message="",
        ),
    )
    idle_res = []
    idle_worker = threading.Thread(
        target=lambda: idle_res.append(
            server.handle_request({
                "id": "sw-idle",
                "method": "config.set",
                "params": {"session_id": "idle-live-session", "key": "model", "value": "idle-switched-model --provider custom --session"},
            })
        ),
        daemon=True,
    )
    idle_worker.start()
    idle_worker.join(timeout=3)
    assert not idle_worker.is_alive(), "空闲会话真实 threading.Lock 下切换模型不得自锁"
    assert idle_res and idle_res[0]["result"]["value"] == "idle-switched-model"
    assert idle_session["agent"].model == "idle-switched-model"
    assert any(h.get("display_kind") == "model_switch" for h in idle_session["history"])

    # 2. 尚未构建 Agent 的延迟会话（真实 threading.Lock）执行模型切换同样不自锁。
    deferred_idle = {
        "agent": None,
        "agent_ready": threading.Event(),
        "running": False,
        "session_key": "idle-deferred-session",
        "history": [],
        "history_lock": threading.Lock(),
        "agent_build_lock": threading.Lock(),
    }
    monkeypatch.setitem(server._sessions, "idle-deferred-session", deferred_idle)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda *a, **kw: None)
    def_res = server.handle_request({
        "id": "sw-def",
        "method": "config.set",
        "params": {"session_id": "idle-deferred-session", "key": "model", "value": "idle-switched-model --provider custom --session"},
    })
    assert def_res["result"]["value"] == "idle-switched-model"
    assert deferred_idle["model_override"]["model"] == "idle-switched-model"
    monkeypatch.undo()

    # 重新安装局部环境供后续并发与预热检查使用。
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    # 3. 解析期间会话进入 running 自动转为 pending_model_switch；下一轮 running=True 时调用 _apply_pending_model_switch 必须真实切换成功。
    session = {
        "agent": _FakeAgent(),
        "agent_ready": threading.Event(),
        "running": False,
        "session_key": "race-session",
        "history": [],
        "history_lock": threading.Lock(),
        "agent_build_lock": threading.Lock(),
    }
    session["agent_ready"].set()
    monkeypatch.setitem(server._sessions, "race-session", session)

    entered_switch = threading.Event()
    allow_switch_finish = threading.Event()

    def slow_switch_model(**kwargs):
        entered_switch.set()
        allow_switch_finish.wait(timeout=5)
        return SimpleNamespace(
            success=True,
            new_model="new-model",
            target_provider="custom",
            base_url="http://127.0.0.1:9/v1",
            api_key="k",
            api_mode="chat_completions",
            warning_message="",
        )

    monkeypatch.setattr(ms_mod, "switch_model", slow_switch_model)

    responses = []
    worker = threading.Thread(
        target=lambda: responses.append(
            server.handle_request({
                "id": "sw-1",
                "method": "config.set",
                "params": {"session_id": "race-session", "key": "model", "value": "new-model --provider custom --session"},
            })
        )
    )
    worker.start()
    assert entered_switch.wait(timeout=5)

    with session["history_lock"]:
        session["running"] = True
    allow_switch_finish.set()
    worker.join(timeout=5)

    assert responses and responses[0]["result"]["deferred"] is True
    assert session["agent"].model == "old-model"
    assert session["pending_model_switch"]["display_model"] == "new-model"

    # 模拟下一轮原生准入（running 已为 True）消费 pending_model_switch，模型必须真正切到 new-model。
    server._apply_pending_model_switch("race-session", session)
    assert "pending_model_switch" not in session
    assert session["agent"].model == "new-model"

    # 4. 已从 _sessions 移除或标记 _closing 的会话必须返回 4001，不能写入孤儿记录。
    closed_session = {
        "agent": _FakeAgent(),
        "agent_ready": threading.Event(),
        "running": False,
        "_closing": True,
        "session_key": "closed-session",
        "history": [],
        "history_lock": threading.Lock(),
        "agent_build_lock": threading.Lock(),
    }
    closed_session["agent_ready"].set()
    monkeypatch.setitem(server._sessions, "closed-session", closed_session)
    closed_res = server.handle_request({
        "id": "sw-closed",
        "method": "config.set",
        "params": {"session_id": "closed-session", "key": "model", "value": "new-model --provider custom --session"},
    })
    assert closed_res["error"]["code"] == 4001
    assert closed_session["agent"].model == "old-model"

    # 5. 验证旧预热定时器回调在同一 agent_build_lock 同步边界内被拦截，不会清除新定时器或启动构建。
    deferred = {
        "agent": None,
        "agent_ready": threading.Event(),
        "running": False,
        "session_key": "timer-session",
        "history_lock": threading.Lock(),
        "agent_build_lock": threading.Lock(),
    }
    made_agents = []
    monkeypatch.setattr(server, "_make_agent", lambda *a, **kw: made_agents.append((a, kw)))
    monkeypatch.setitem(server._sessions, "timer-session", deferred)
    server._schedule_agent_build("timer-session", delay=10.0)
    first_timer = deferred["_prewarm_timer"]
    first_cb = first_timer.function
    first_timer.cancel()
    server._schedule_agent_build("timer-session", delay=10.0)
    second_timer = deferred["_prewarm_timer"]
    try:
        first_cb()
        assert deferred.get("_prewarm_timer") is second_timer
        assert not deferred.get("agent_build_started")
        assert made_agents == []
    finally:
        second_timer.cancel()


def test_worker_sessions_readonly_route_never_mutates_zero_or_corrupt_db_and_absent_on_worker(tmp_path, monkeypatch):
    """离线员工列表按 A→B→A 严格隔离，遇到 0 字节或损坏库绝不创建备份或重建文件，且员工运行时无此接口。"""
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("STUDIO_RESTRICTED_WORKER", raising=False)

    profile_a = "studio-" + "a" * 20
    profile_b = "studio-" + "b" * 20
    profile_empty = "studio-" + "c" * 20
    profile_zero = "studio-" + "d" * 20
    profile_corrupt = "studio-" + "e" * 20

    for profile, sid, title in ((profile_a, "sess-a", "员工甲剧本"), (profile_b, "sess-b", "员工乙漫剧")):
        worker_home = tmp_path / "studio-workers" / profile
        worker_home.mkdir(parents=True)
        with closing(SessionDB(worker_home / "state.db")) as db:
            db.create_session(sid, source="web")
            db.set_session_title(sid, title)
            db.append_message(sid, "user", f"{title}第一句话")

    zero_dir = tmp_path / "studio-workers" / profile_zero
    zero_dir.mkdir(parents=True)
    zero_db = zero_dir / "state.db"
    zero_db.write_bytes(b"")

    corrupt_dir = tmp_path / "studio-workers" / profile_corrupt
    corrupt_dir.mkdir(parents=True)
    corrupt_db = corrupt_dir / "state.db"
    corrupt_bytes = b"not-a-valid-sqlite-database-header-at-all" * 4
    corrupt_db.write_bytes(corrupt_bytes)

    spec = importlib.util.spec_from_file_location("studio_model_settings_perf", ROOT / "apps/drama-studio/server/model_settings.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    client = TestClient(app)

    for profile, expected_id, expected_title in (
        (profile_a, "sess-a", "员工甲剧本"),
        (profile_b, "sess-b", "员工乙漫剧"),
        (profile_a, "sess-a", "员工甲剧本"),
    ):
        worker_home = tmp_path / "studio-workers" / profile
        before_entries = sorted(p.name for p in worker_home.iterdir())
        res = client.get(f"/api/studio/worker-sessions?worker_profile={profile}")
        assert res.status_code == 200
        assert [(row["id"], row["title"]) for row in res.json()["sessions"]] == [(expected_id, expected_title)]
        assert sorted(p.name for p in worker_home.iterdir()) == before_entries, "健康关闭库读取后不得新增 -shm/-wal 文件"

    # 带未合并 WAL 的员工库：既能读出 WAL 中新提交的对话，又不在员工目录产生额外 -shm 文件。
    profile_wal = "studio-" + "f" * 20
    wal_home = tmp_path / "studio-workers" / profile_wal
    wal_home.mkdir(parents=True)
    with closing(SessionDB(wal_home / "state.db")) as db:
        db.create_session("sess-base", source="web")
        db.set_session_title("sess-base", "基线对话")
    wal_writer = sqlite3.connect(wal_home / "state.db")
    try:
        wal_writer.execute("PRAGMA journal_mode=WAL")
        wal_writer.execute(
            "INSERT INTO sessions (id, source, title, started_at, message_count) VALUES (?, 'web', ?, ?, 1)",
            ("sess-wal", "未合并WAL对话", time.time() + 10),
        )
        wal_writer.commit()
        # 删除本地 -shm 模拟仅存主库与未合并 -wal 的目录状态，验证接口不会在员工目录新建 -shm。
        (wal_home / "state.db-shm").unlink(missing_ok=True)
        wal_entries_before = sorted(p.name for p in wal_home.iterdir())
        assert "state.db-wal" in wal_entries_before and "state.db-shm" not in wal_entries_before
        wal_res = client.get(f"/api/studio/worker-sessions?worker_profile={profile_wal}")
        assert wal_res.status_code == 200
        assert {row["id"] for row in wal_res.json()["sessions"]} == {"sess-base", "sess-wal"}
        assert sorted(p.name for p in wal_home.iterdir()) == wal_entries_before
    finally:
        wal_writer.close()

    # 缺失 state.db 返回空列表且不建库。
    assert client.get(f"/api/studio/worker-sessions?worker_profile={profile_empty}").json() == {"sessions": []}
    assert not (tmp_path / "studio-workers" / profile_empty).exists()

    # 0 字节与损坏 state.db 返回 503，原文件字节、数量完全不变（无重命名备份、无新建数据库）。
    zero_res = client.get(f"/api/studio/worker-sessions?worker_profile={profile_zero}")
    assert zero_res.status_code == 503
    assert zero_db.read_bytes() == b""
    assert [p.name for p in zero_dir.iterdir()] == ["state.db"]

    corrupt_res = client.get(f"/api/studio/worker-sessions?worker_profile={profile_corrupt}")
    assert corrupt_res.status_code == 503
    assert corrupt_db.read_bytes() == corrupt_bytes
    assert [p.name for p in corrupt_dir.iterdir()] == ["state.db"]

    # 员工受限环境变量开启时拒绝访问。
    monkeypatch.setenv("STUDIO_RESTRICTED_WORKER", "1")
    assert client.get(f"/api/studio/worker-sessions?worker_profile={profile_a}").status_code == 403


def test_readonly_probe_caches_detect_inplace_ddl_via_schema_version(tmp_path):
    """同一 inode 上的原地 DDL 变更推进 schema_version 后，只读探针缓存自动失效重检。"""
    from hermes_state import SessionDB

    db_path = tmp_path / "state.db"
    with closing(SessionDB(db_path)) as writable:
        writable.create_session("s1", source="web")

    with closing(SessionDB(db_path, read_only=True)) as ro1:
        had_fts = ro1._fts_enabled
    assert had_fts is True

    # 在同一文件节点上删除 messages_fts 表，验证只读连接不会沿用过期的 FTS 可用缓存。
    with closing(sqlite3.connect(db_path)) as raw_conn:
        raw_conn.execute("DROP TABLE messages_fts")
        raw_conn.commit()

    with closing(SessionDB(db_path, read_only=True)) as ro2:
        assert ro2._fts_enabled is False


def test_resume_conversations_with_prefix_matches_legacy_projection(tmp_path):
    """单次压缩链遍历产出与独立查询完全一致的模型上下文、完整展示历史及祖先前缀。"""
    from hermes_state import SessionDB

    with closing(SessionDB(tmp_path / "state.db")) as db:
        db.create_session("root-s", source="web")
        db.set_session_title("root-s", "长篇连载")
        db.append_message("root-s", "user", "请写第1集")
        db.append_message("root-s", "assistant", "第1集正文完成", finish_reason="stop")
        db.end_session("root-s", "compression")

        db.create_session("child-s", source="web", parent_session_id="root-s")
        db.set_session_title("child-s", "长篇连载")
        db.append_message("child-s", "user", "[CONTEXT COMPACTION SUMMARY]\n前情提要：已完成第1集。")
        db.append_message("child-s", "user", "继续写第2集")
        db.append_message("child-s", "assistant", "第2集正文完成", finish_reason="stop")

        indep_model = db.get_messages_as_conversation(
            "child-s", include_ancestors=False, repair_alternation=True, include_row_ids=True
        )
        indep_prefix = db.get_ancestor_display_prefix("child-s")
        actual_model, actual_display, actual_prefix = db.get_resume_conversations_with_prefix("child-s")

        assert actual_model == indep_model
        assert actual_prefix == indep_prefix
        assert len(actual_prefix) == 2
        assert len(actual_display) >= 4


def test_reconcile_watermark_handles_mid_reconcile_append_and_inplace_edit_plus_lineage_unlink(tmp_path, monkeypatch):
    """对账期间并发追加新消息不会污染水位，原地修改消息或解除父会话关系均能实时生效，材料读取校验单链接与内容哈希。"""
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager
    from hermes_cli.web_routers.config_env import _config_profile_scope
    from hermes_state import SessionDB

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "state"))
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    home = tmp_path / "state/profiles/a"
    _reset_plugin_managers_for_tests()
    try:
        shutil.copytree(
            ROOT / "extensions/jubao-drama",
            home / "plugins/jubao-drama",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (home / "workspace").mkdir(parents=True)
        (home / "attachments").mkdir(parents=True)
        (home / "config.yaml").write_text(
            "plugins:\n  enabled: [jubao-drama]\nstudio_security:\n  restricted: true\n  require_agent_invocation: true\n",
            encoding="utf-8",
        )
        ep1 = "第01集\n\n1-1场 书房 夜 内\n\n人物：林岚、沈舟\n\n△林岚推开暗格，取出一封泛黄信件，窗外骤然响起急促雷声。\n\n林岚：这封信果然还留在这里，我们必须在天亮之前把证据送出去。"
        ep2 = "第02集\n\n2-1场 走廊 夜 内\n\n人物：林岚、沈舟\n\n△走廊尽头传来急促脚步声，沈舟迅速合上暗格并熄灭台灯。\n\n沈舟：有人上楼了，我们先从侧门撤出去，别惊动前院守卫。"
        ep3 = "第03集\n\n3-1场 庭院 夜 外\n\n人物：林岚、沈舟\n\n△暴雨倾盆而下，林岚将信封收进怀中翻出侧墙汇合接应人。\n\n林岚：天亮之前一定要把真相完整交到调查组手里。"
        with _config_profile_scope("a"):
            manager = get_plugin_manager()
            manager.discover_and_load()
            loaded = manager._plugins["jubao-drama"]
            assert loaded.error is None
            delivery = importlib.import_module(loaded.module.__name__ + ".agent_delivery")
            scope_mod = importlib.import_module(loaded.module.__name__ + ".creative_scope")
            selection_mod = importlib.import_module(loaded.module.__name__ + ".capability_selection")
            docs_mod = importlib.import_module(loaded.module.__name__ + ".documents")

            with closing(SessionDB(home / "state.db")) as db:
                # 1. 验证对账读取 _history 后并发追加第 2 集：第 1 次返回 1 集但不写脏水位，第 2 次必须自动扫出第 2 集。
                loaded.module.activate_agent("wm-session", "gm3-1")
                db.create_session("wm-session", source="cli")
                db.append_message("wm-session", role="user", content="请生成第01集剧本正文。")
                db.append_message("wm-session", role="assistant", content=ep1, finish_reason="stop")

                orig_history = delivery._history
                injected = False

                def history_with_concurrent_append(sid):
                    nonlocal injected
                    rows = orig_history(sid)
                    if not injected:
                        injected = True
                        db.append_message("wm-session", role="user", content="请继续生成第02集剧本正文。")
                        db.append_message("wm-session", role="assistant", content=ep2, finish_reason="stop")
                    return rows

                monkeypatch.setattr(delivery, "_history", history_with_concurrent_append)
                first = delivery.reconcile_session_documents("wm-session")
                assert len(first["documents"]) == 1

                history_calls = 0

                def counted_history(sid):
                    nonlocal history_calls
                    history_calls += 1
                    return orig_history(sid)

                monkeypatch.setattr(delivery, "_history", counted_history)
                second = delivery.reconcile_session_documents("wm-session")
                assert history_calls == 1
                assert len(second["documents"]) == 2

                # 稳定状态下第 3 次调用应直接命中签名水位，跳过 _history。
                third = delivery.reconcile_session_documents("wm-session")
                assert history_calls == 1
                assert len(third["documents"]) == 2

                # 原地更新已有消息正文后，签名变化立即重新对账。
                db.append_message("wm-session", role="user", content="请继续生成第03集剧本正文。")
                msg_id = db.append_message("wm-session", role="assistant", content="暂未写完", finish_reason="length")
                delivery.reconcile_session_documents("wm-session")
                with closing(sqlite3.connect(home / "state.db")) as raw_conn:
                    raw_conn.execute(
                        "UPDATE messages SET content=?, finish_reason='stop' WHERE id=?",
                        (ep3, msg_id),
                    )
                    raw_conn.commit()
                after_edit = delivery.reconcile_session_documents("wm-session")
                assert len(after_edit["documents"]) == 3

                # 相同正文与主键仅修改 display_metadata（由 model_only 变为可展示）时，签名水位必须失效并补存第 4 集。
                ep4 = "第04集\n\n4-1场 码头 黎明 外\n\n人物：林岚、沈舟\n\n△晨雾弥漫江面，林岚将信封交给接应快艇上的联络员。\n\n林岚：证据已经全部送出，立刻返航。"
                db.append_message("wm-session", role="user", content="请继续生成第04集剧本正文。")
                ep4_id = db.append_message(
                    "wm-session",
                    role="assistant",
                    content=ep4,
                    finish_reason="stop",
                    display_metadata={"model_only": True},
                )
                assert len(delivery.reconcile_session_documents("wm-session")["documents"]) == 3
                with closing(sqlite3.connect(home / "state.db")) as raw_conn:
                    raw_conn.execute("UPDATE messages SET display_metadata=NULL WHERE id=?", (ep4_id,))
                    raw_conn.commit()
                assert len(delivery.reconcile_session_documents("wm-session")["documents"]) == 4

                # 2. 验证删除父会话后，插件谱系与父会话查询立即更新，不残留旧祖先。
                db.create_session("p-root", source="web")
                db.end_session("p-root", "compression")
                db.create_session("p-child", source="web", parent_session_id="p-root")
                assert scope_mod.lineage("p-child") == ["p-root", "p-child"]
                assert scope_mod.lookup_parent_session_id("p-child") == "p-root"
                db.delete_session("p-root")
                assert scope_mod.lineage("p-child") == ["p-child"]
                assert scope_mod.lookup_parent_session_id("p-child") == ""

                # 3. 验证用户行原地补写 Agent 选择指令后，pre_llm_selection 立即识别。
                db.create_session("sel-edit", source="web")
                uid_row = db.append_message("sel-edit", "user", "先随便聊聊")
                selection_mod.pre_llm_selection(user_message="继续聊聊", session_id="sel-edit")
                assert loaded.module.active_agent("sel-edit") is None
                with closing(sqlite3.connect(home / "state.db")) as raw_conn:
                    raw_conn.execute(
                        "UPDATE messages SET content=? WHERE id=?",
                        ("调用巨豹 Agent1 · 适配满血版 V1.1\n请开始创作。", uid_row),
                    )
                    raw_conn.commit()
                selection_mod.pre_llm_selection(user_message="继续", session_id="sel-edit")
                assert loaded.module.active_agent("sel-edit") is not None

            # 4. 验证材料读取即使等长且恢复相同时间戳也会按 SHA-256 返回新内容，且硬链接文件被安全拒绝。
            mat = home / "attachments" / "大纲.txt"
            mat.write_text("第一版等长文本内容", encoding="utf-8")
            st_before = mat.stat()
            assert docs_mod.read_material(str(mat))["text"] == "第一版等长文本内容"
            mat.write_text("第二版等长文本内容", encoding="utf-8")
            os.utime(mat, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            assert docs_mod.read_material(str(mat))["text"] == "第二版等长文本内容"

            hardlink = home / "attachments" / "硬链副本.txt"
            os.link(mat, hardlink)
            try:
                try:
                    docs_mod.read_material(str(mat))
                except Exception:
                    pass
                else:
                    raise AssertionError("多硬链接材料文件应当被安全边界拒绝")
            finally:
                hardlink.unlink(missing_ok=True)
    finally:
        _reset_plugin_managers_for_tests()


def _dir_hashes(directory: Path) -> dict[str, str]:
    return {
        entry.name: hashlib.sha256(entry.read_bytes()).hexdigest()
        for entry in sorted(directory.iterdir(), key=lambda p: p.name)
        if entry.is_file() and not entry.is_symlink()
    }


def test_offline_worker_preserves_shm_hash_recovers_large_missing_shm_and_caches_snapshot(tmp_path, monkeypatch):
    """离线读取绝不改写源目录或既有 -shm/-wal 字节哈希；缺 -shm 的 >256MiB 大库可恢复且重复读取命中缓存不重复复制。"""
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("STUDIO_RESTRICTED_WORKER", raising=False)

    seed_home = tmp_path / "studio-workers" / ("studio-" + "9" * 20)
    seed_home.mkdir(parents=True)
    with closing(SessionDB(seed_home / "state.db")) as db:
        db.create_session("sess-long", source="web")
        db.set_session_title("sess-long", "离线员工长创作")
        for idx in range(5):
            db.append_message("sess-long", "user", f"第{idx + 1}轮要求")
            db.append_message("sess-long", "assistant", f"第{idx + 1}轮正文")

    # 样本 A：同时存在 state.db、非空未合并 state.db-wal 与 state.db-shm；读取前后三文件 SHA-256 必须完全一致。
    snap_with_shm = tmp_path / "studio-workers" / ("studio-" + "8" * 20)
    snap_with_shm.mkdir(parents=True)
    # 样本 B：存在非空未合并 state.db-wal、缺少 state.db-shm，且主库体积超过旧版 256MiB 阈值。
    snap_large_no_shm = tmp_path / "studio-workers" / ("studio-" + "7" * 20)
    snap_large_no_shm.mkdir(parents=True)

    wal_writer = sqlite3.connect(seed_home / "state.db")
    try:
        wal_writer.execute("PRAGMA journal_mode=WAL")
        wal_writer.execute("PRAGMA wal_autocheckpoint=0")
        wal_writer.execute(
            "INSERT INTO sessions (id, source, title, started_at, message_count) VALUES ('sess-wal-live', 'web', 'WAL未合并标题', ?, 2)",
            (time.time() + 30,),
        )
        wal_writer.commit()
        assert (seed_home / "state.db-wal").stat().st_size > 0
        assert (seed_home / "state.db-shm").is_file()
        for fname in ("state.db", "state.db-wal", "state.db-shm"):
            shutil.copy2(seed_home / fname, snap_with_shm / fname)
        for fname in ("state.db", "state.db-wal"):
            shutil.copy2(seed_home / fname, snap_large_no_shm / fname)
    finally:
        wal_writer.close()

    # 将样本 B 主库扩展为 >260MiB 的合法 SQLite 稀疏文件（保留头部与有效页，验证突破旧 256MiB 限制且不改源哈希）。
    with open(snap_large_no_shm / "state.db", "r+b") as sparse_db:
        sparse_db.truncate(268 * 1024 * 1024)

    spec = importlib.util.spec_from_file_location("studio_model_settings_msg_perf", ROOT / "apps/drama-studio/server/model_settings.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    client = TestClient(app)

    try:
        hashes_a_before = _dir_hashes(snap_with_shm)
        assert set(hashes_a_before) == {"state.db", "state.db-wal", "state.db-shm"}
        list_res = client.get(f"/api/studio/worker-sessions?worker_profile={snap_with_shm.name}")
        assert list_res.status_code == 200
        assert {row["id"] for row in list_res.json()["sessions"]} == {"sess-long", "sess-wal-live"}
        page_res = client.get(f"/api/studio/worker-session-messages?worker_profile={snap_with_shm.name}&session_id=sess-long&limit=4")
        assert page_res.status_code == 200
        payload = page_res.json()
        assert payload["session_id"] == "sess-long"
        assert payload["truncated"] is True
        assert len(payload["messages"]) == 4
        assert payload["messages"][-1]["content"] == "第5轮正文"
        rev = payload["revision"]
        unchanged_res = client.get(
            f"/api/studio/worker-session-messages?worker_profile={snap_with_shm.name}&session_id=sess-long&limit=4&since_revision={rev}"
        )
        assert unchanged_res.status_code == 200
        assert unchanged_res.json()["unchanged"] is True
        assert _dir_hashes(snap_with_shm) == hashes_a_before, "离线读取不得改写既有 state.db-shm 或新增/删除任何文件"

        # 样本 B：缺 -shm 且主库 >260MiB 时依然返回 200 并保留 WAL 提交，重复读取命中私有快照缓存。
        hashes_b_before = _dir_hashes(snap_large_no_shm)
        assert set(hashes_b_before) == {"state.db", "state.db-wal"}
        builds_before = module._OFFLINE_SNAPSHOT_STATS["builds"]
        hits_before = module._OFFLINE_SNAPSHOT_STATS["hits"]
        for _ in range(3):
            res_b = client.get(f"/api/studio/worker-sessions?worker_profile={snap_large_no_shm.name}")
            assert res_b.status_code == 200
            assert {row["id"] for row in res_b.json()["sessions"]} == {"sess-long", "sess-wal-live"}
        assert module._OFFLINE_SNAPSHOT_STATS["builds"] == builds_before + 1, "同一静止 WAL 快照只应构建一次"
        assert module._OFFLINE_SNAPSHOT_STATS["hits"] >= hits_before + 2, "重复离线读取必须命中私有缓存，避免反复复制大主库"
        assert _dir_hashes(snap_large_no_shm) == hashes_b_before, "缺 -shm 的离线读取不得在源目录新建 state.db-shm"

        full_res = client.get(f"/api/studio/worker-session-messages?worker_profile={snap_with_shm.name}&session_id=sess-long&limit=20")
        assert full_res.status_code == 200
        assert full_res.json()["truncated"] is False
        assert len(full_res.json()["messages"]) == 10

        missing_res = client.get(f"/api/studio/worker-session-messages?worker_profile={snap_with_shm.name}&session_id=no-such-session")
        assert missing_res.status_code == 404

        # 软链接 -shm 必须被 403 拒绝。
        bad_shm_home = tmp_path / "studio-workers" / ("studio-" + "6" * 20)
        bad_shm_home.mkdir(parents=True)
        shutil.copy2(seed_home / "state.db", bad_shm_home / "state.db")
        outside_shm = tmp_path / "outside.shm"
        outside_shm.write_bytes(b"x" * 128)
        (bad_shm_home / "state.db-shm").symlink_to(outside_shm)
        bad_res = client.get(f"/api/studio/worker-sessions?worker_profile={bad_shm_home.name}")
        assert bad_res.status_code == 403
    finally:
        module._cleanup_offline_wal_cache()


def test_offline_worker_resolves_spillover_receipts_within_sandbox(tmp_path, monkeypatch):
    """离线员工消息接口安全读取 cache/spillover 落盘回执，保留失败/阻断/稿件证据并拒绝越界软链。"""
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("STUDIO_RESTRICTED_WORKER", raising=False)

    worker_home = tmp_path / "studio-workers" / ("studio-" + "5" * 20)
    spill_dir = worker_home / "cache" / "spillover"
    spill_dir.mkdir(parents=True)

    failed_file = spill_dir / "call_fail.txt"
    failed_file.write_text(json.dumps({"ok": False, "error": "审稿未通过"}), encoding="utf-8")
    blocked_file = spill_dir / "call_block.txt"
    blocked_file.write_text(
        json.dumps({"ok": False, "blocked_reason": "need_confirm", "required_user_action": "请先确认大纲。"}),
        encoding="utf-8",
    )
    doc_file = spill_dir / "call_doc.txt"
    doc_file.write_text(
        json.dumps({
            "ok": True,
            "saved": True,
            "document_id": "ep-2",
            "project": {
                "id": "agent-documents",
                "title": "茶馆风云",
                "agent_id": "novel-1-2",
                "stage": "skill",
                "artifacts": [
                    {"id": "ep-1", "name": "第1章", "content": "旧章" * 500},
                    {"id": "ep-2", "name": "第2章", "content": "新章正文"},
                ],
                "exports": [],
            },
        }),
        encoding="utf-8",
    )

    with closing(SessionDB(worker_home / "state.db")) as db:
        db.create_session("sess-spill", source="web")
        db.append_message("sess-spill", "user", "继续创作")
        for cid, fpath in (("call_fail", failed_file), ("call_block", blocked_file), ("call_doc", doc_file)):
            db.append_message(
                "sess-spill",
                "assistant",
                "",
                tool_calls=[{"id": cid, "function": {"name": "drama_agent_document", "arguments": "{}"}}],
            )
            db.append_message(
                "sess-spill",
                "tool",
                f"<persisted-output>\nFull output saved to: {fpath}\nPreview:\n{{...\n</persisted-output>",
                tool_call_id=cid,
                tool_name="drama_agent_document",
            )
        db.append_message(
            "sess-spill",
            "assistant",
            "",
            tool_calls=[{"id": "call_missing", "function": {"name": "drama_submit", "arguments": "{}"}}],
        )
        db.append_message(
            "sess-spill",
            "tool",
            f"<persisted-output>\nFull output saved to: {spill_dir / 'call_missing.txt'}\nPreview:\ntruncated\n</persisted-output>",
            tool_call_id="call_missing",
            tool_name="drama_submit",
        )

    spec = importlib.util.spec_from_file_location("studio_model_settings_spill", ROOT / "apps/drama-studio/server/model_settings.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    client = TestClient(app)

    try:
        res = client.get(f"/api/studio/worker-session-messages?worker_profile={worker_home.name}&session_id=sess-spill")
        assert res.status_code == 200
        tools = {row["tool_call_id"]: row["content"] for row in res.json()["messages"] if row["role"] == "tool"}
        assert json.loads(tools["call_fail"])["ok"] is False
        assert json.loads(tools["call_block"])["blocked_reason"] == "need_confirm"
        doc_parsed = json.loads(tools["call_doc"])
        assert doc_parsed["saved"] is True
        assert [a["id"] for a in doc_parsed["project"]["artifacts"]] == ["ep-2"]
        assert tools["call_missing"].startswith("<persisted-output>"), "缺失落盘文件须保持未确认占位，不得伪造成功"
    finally:
        module._cleanup_offline_wal_cache()


def test_history_to_messages_include_tool_results_budget_and_lineage_parity(tmp_path, monkeypatch):
    """网关恢复消息裁剪巨型工具正文并遵守整帧 UTF-8 预算；压缩会话与多 profile 下默认紧凑投影和模型历史不变。"""
    from hermes_state import SessionDB
    from tui_gateway import server

    # 1) 160 条 7 万中文字符的 read_file 存量记录（原约 33.61MB > 32MB 上限）：裁剪后整帧远低于上限且完整度为 True。
    giant_read_history = [{"role": "user", "content": "读取长篇素材"}]
    long_cn = "春茶采摘与烘焙工艺纪实" * 7000  # 77,000 中文字符 (~231 KB UTF-8)
    for idx in range(160):
        cid = f"read_{idx}"
        giant_read_history.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": cid, "function": {"name": "read_file", "arguments": '{"path":"novel.txt"}'}}],
        })
        giant_read_history.append({"role": "tool", "tool_call_id": cid, "tool_name": "read_file", "content": long_cn})
    giant_read_history.append({"role": "assistant", "content": "已完成素材梳理。"})

    compact = server._history_to_messages(giant_read_history, image_urls=False, include_tool_results=False)
    assert all("content" not in row for row in compact if row["role"] == "tool")

    bounded_msgs, complete_flag, budget_omitted = server._history_to_messages_with_meta(
        giant_read_history, image_urls=False, include_tool_results=True
    )
    frame_bytes = len(json.dumps(bounded_msgs, ensure_ascii=False).encode("utf-8"))
    assert frame_bytes < 4 * 1024 * 1024, f"160 条长文本工具回执裁剪后单帧体积异常：{frame_bytes}"
    assert complete_flag is True
    assert budget_omitted is False

    # 2) 超出工具总预算的结构化 JSON 回执：优先保留最新回执，旧回执标记 content_omitted=True 且 tool_results_complete=False。
    over_budget_history = [{"role": "user", "content": "批量阶段回执"}]
    medium_json = json.dumps({"ok": True, "project": {"id": "oa-proj", "stage": "M2A", "core": {"content": "纲要" * 18000}}}, ensure_ascii=False)
    for idx in range(90):
        cid = f"oa_{idx}"
        over_budget_history.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": cid, "function": {"name": "drama_submit", "arguments": '{"kind":"core"}'}}],
        })
        over_budget_history.append({"role": "tool", "tool_call_id": cid, "tool_name": "drama_submit", "content": medium_json})
    over_msgs, over_complete, _ = server._history_to_messages_with_meta(
        over_budget_history, image_urls=False, include_tool_results=True
    )
    over_bytes = len(json.dumps(over_msgs, ensure_ascii=False).encode("utf-8"))
    assert over_bytes < 20 * 1024 * 1024, f"超预算会话恢复帧不得逼近 32MB 上限：{over_bytes}"
    assert over_complete is False
    tool_rows = [row for row in over_msgs if row["role"] == "tool"]
    assert tool_rows[0].get("content_omitted") is True and "content" not in tool_rows[0]
    assert "content" in tool_rows[-1] and not tool_rows[-1].get("content_omitted")

    # 2b) 单条超出 256KiB 上限的巨型 JSON 回执单独省略并标记 content_omitted=True。
    single_huge_json = json.dumps({"ok": True, "project": {"id": "oa-huge", "stage": "M2A", "core": {"content": "纲要" * 50000}}}, ensure_ascii=False)
    single_msgs, single_complete, _ = server._history_to_messages_with_meta(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "h1", "function": {"name": "drama_submit", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "h1", "tool_name": "drama_submit", "content": single_huge_json},
        ],
        image_urls=False,
        include_tool_results=True,
    )
    assert single_complete is False
    assert single_msgs[0].get("content_omitted") is True and "content" not in single_msgs[0]

    # 3) Profile A -> B -> A 隔离与压缩谱系冷恢复/延迟恢复模型历史一致性。
    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"
    home_a.mkdir()
    home_b.mkdir()
    with closing(SessionDB(home_a / "state.db")) as db_a, closing(SessionDB(home_b / "state.db")) as db_b:
        db_a.create_session("root-a", source="web")
        db_a.append_message("root-a", "user", "A首轮")
        db_a.append_message(
            "root-a",
            "assistant",
            "",
            tool_calls=[{"id": "ca1", "function": {"name": "drama_agent_document", "arguments": "{}"}}],
        )
        db_a.append_message("root-a", "tool", '{"ok":true,"saved":true}', tool_call_id="ca1", tool_name="drama_agent_document")
        db_a.append_message("root-a", "assistant", "A首轮答复")
        db_a.end_session("root-a", "compression")
        db_a.create_session("tip-a", source="web", parent_session_id="root-a")
        db_a.append_message("tip-a", "user", "[CONTEXT COMPACTION SUMMARY]\n前情摘要")
        db_a.append_message("tip-a", "assistant", "A续写答复")

        db_b.create_session("only-b", source="web")
        db_b.append_message("only-b", "user", "B独立会话")
        db_b.append_message("only-b", "assistant", "B独立答复")

        raw_cold, disp_cold, pref_cold = server._read_resume_lineage_with_prefix(db_a, "tip-a")
        raw_defer, disp_defer, pref_defer = server._load_resume_transcript(db_a, "tip-a")
        assert raw_cold == raw_defer
        assert disp_cold == disp_defer
        assert pref_cold == pref_defer

        msgs_a1 = server._history_to_messages(disp_cold, profile_home=home_a, image_urls=False, include_tool_results=True)
        msgs_b = server._history_to_messages(
            db_b.get_messages_as_conversation("only-b", include_row_ids=True),
            profile_home=home_b,
            image_urls=False,
            include_tool_results=False,
        )
        msgs_a2_default = server._history_to_messages(disp_cold, profile_home=home_a, image_urls=False, include_tool_results=False)
        assert any(r["role"] == "tool" and json.loads(r.get("content") or "{}") == {"ok": True, "saved": True} for r in msgs_a1)
        assert all("A首轮" not in str(r) for r in msgs_b)
        assert all("content" not in r for r in msgs_a2_default if r["role"] == "tool")

    # 4) 最新工具行携带超大 args（模拟 >32MB write_file 参数）及附属 inflight：生产 json.dumps 整包严格 < 28MB；
    #    19.2MB 的四条普通可见历史保持完整不丢失。
    huge_args_str = json.dumps({"path": "out.md", "content": "巨幅稿件" * 2_500_000})  # json.dumps 转义后超 60MB
    huge_write_history = [
        {"role": "user", "content": "保存草稿"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "wf1", "function": {"name": "write_file", "arguments": huge_args_str}}]},
        {"role": "tool", "tool_call_id": "wf1", "tool_name": "write_file", "content": '{"ok":true}'},
    ]
    wf_msgs, _, _ = server._history_to_messages_with_meta(huge_write_history, image_urls=False, include_tool_results=True)
    capped_payload = server._cap_resume_payload_wire_bytes(
        {
            "session_id": "rt-wf",
            "message_count": len(wf_msgs),
            "messages": wf_msgs,
            "info": {"model": "m1"},
            "inflight": {"assistant": "生成中" * 400_000, "user": "请继续"},
        },
        include_tool_results=True,
    )
    wire_envelope_bytes = len(json.dumps({"jsonrpc": "2.0", "id": "req-1", "result": capped_payload}).encode("utf-8"))
    assert wire_envelope_bytes < 28_000_000, f"超大工具参数恢复整包不得突破上游 32MB 限制：{wire_envelope_bytes}"

    visible_19mb = [
        {"role": "user", "content": "A" * 4_800_000},
        {"role": "assistant", "content": "B" * 4_800_000},
        {"role": "user", "content": "C" * 4_800_000},
        {"role": "assistant", "content": "D" * 4_800_000},
    ]
    v_msgs, v_complete, v_omitted = server._history_to_messages_with_meta(
        visible_19mb, image_urls=False, include_tool_results=True
    )
    assert len(v_msgs) == 4 and v_complete is True and v_omitted is False


def test_offline_snapshot_darwin_clone_concurrent_quota_middle_error_and_zero_fd_leak(tmp_path, monkeypatch):
    """核验四参数 fclonefileat 同卷克隆、在用淘汰副本计入并发容量上限、中段错误标记保留及缺 spillover 子目录零 FD 泄漏。"""
    import sys
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("STUDIO_RESTRICTED_WORKER", raising=False)

    spec = importlib.util.spec_from_file_location("studio_model_settings_r2", ROOT / "apps/drama-studio/server/model_settings.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    client = TestClient(app)

    def _make_wal_worker(suffix: str) -> Path:
        seed = tmp_path / f"wal-seed-{suffix}"
        seed.mkdir(parents=True)
        wh = tmp_path / "studio-workers" / ("studio-" + suffix * 20)
        wh.mkdir(parents=True)
        with closing(SessionDB(seed / "state.db")) as db:
            db.create_session(f"s-{suffix}", source="web")
            db.append_message(f"s-{suffix}", "user", "测试")
        conn = sqlite3.connect(seed / "state.db")
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute(
                "INSERT INTO sessions (id, source, title, started_at, message_count) VALUES (?, 'web', '未合并', ?, 1)",
                (f"wal-{suffix}", time.time() + 10),
            )
            conn.commit()
            assert (seed / "state.db-wal").stat().st_size > 0
            for fname in ("state.db", "state.db-wal", "state.db-shm"):
                shutil.copy2(seed / fname, wh / fname)
        finally:
            conn.close()
        return wh

    def _open_fd_count() -> int:
        for fd_dir in ("/dev/fd", "/proc/self/fd"):
            if os.path.isdir(fd_dir):
                try:
                    return len(os.listdir(fd_dir))
                except OSError:
                    pass
        count = 0
        for fd in range(3, 512):
            try:
                os.fstat(fd)
                count += 1
            except OSError:
                pass
        return count

    try:
        w1 = _make_wal_worker("1")
        w2 = _make_wal_worker("2")
        w3 = _make_wal_worker("3")

        res1 = client.get(f"/api/studio/worker-sessions?worker_profile={w1.name}")
        assert res1.status_code == 200
        if sys.platform == "darwin":
            # 若 tmp_path 与系统临时目录在同一 APFS 卷，四参数 fclonefileat 必须成功返回 True。
            cache_root = module._get_offline_cache_root()
            if cache_root.stat().st_dev == w1.stat().st_dev:
                assert module._OFFLINE_SNAPSHOT_STATS["clones"] >= 1, "同卷 macOS APFS 应命中四参数 fclonefileat 克隆"

        # 并发读者引用与严格容量预算：将容量设为仅够驻留 2 份快照，人为持有前两份引用时第 3 份须返回 503 且磁盘不超限。
        snap1_size = next(iter(module._OFFLINE_WAL_CACHE.values())).size_bytes
        res2 = client.get(f"/api/studio/worker-sessions?worker_profile={w2.name}")
        assert res2.status_code == 200
        entries_held = list(module._OFFLINE_WAL_CACHE.values())
        assert len(entries_held) == 2
        with module._OFFLINE_CACHE_LOCK:
            for ent in entries_held:
                ent.refcount += 1  # 模拟两个并发读者仍在读取
        tight_cap = sum(ent.size_bytes for ent in entries_held) + 512
        monkeypatch.setattr(module, "_OFFLINE_SNAP_MAX_TOTAL_BYTES", tight_cap)
        monkeypatch.setattr(module, "_OFFLINE_SNAP_MAX_ENTRIES", 1)

        busy_res = client.get(f"/api/studio/worker-sessions?worker_profile={w3.name}")
        assert busy_res.status_code == 503, "在用淘汰副本未释放前不得突破承诺磁盘容量上限"
        cache_root = module._get_offline_cache_root()
        disk_bytes = sum(p.stat().st_size for p in cache_root.rglob("*") if p.is_file())
        assert disk_bytes <= tight_cap, f"磁盘驻留字节 {disk_bytes} 超出容量上限 {tight_cap}"

        # 释放前两个读者后，已淘汰项立即清理，第 3 份读取恢复成功。
        for ent in entries_held:
            module._release_offline_snapshot(ent)
        monkeypatch.setattr(module, "_OFFLINE_SNAP_MAX_ENTRIES", 6)
        ok_res = client.get(f"/api/studio/worker-sessions?worker_profile={w3.name}")
        assert ok_res.status_code == 200

        # 中段错误标记保留：唯一错误标记位于长纯文本第 5000 字符处，离线压缩后仍须保留该失败特征。
        mid_err_text = ("正常输出日志段落\n" * 350) + "\nValueError: 中段关键校验失败\n" + ("后续收尾输出段落\n" * 350)
        compacted_mid = module._compact_offline_spillover_payload(mid_err_text)
        assert "ValueError: 中段关键校验失败" in compacted_mid

        # cache 存在但缺少 spillover 子目录时，解析 40 条落盘占位不得泄漏任何文件描述符。
        no_spill_home = tmp_path / "studio-workers" / ("studio-" + "4" * 20)
        (no_spill_home / "cache").mkdir(parents=True)
        with closing(SessionDB(no_spill_home / "state.db")) as db:
            db.create_session("sess-fd", source="web")
            db.append_message("sess-fd", "user", "检查描述符")
            for idx in range(40):
                cid = f"fd_{idx}"
                db.append_message(
                    "sess-fd",
                    "assistant",
                    "",
                    tool_calls=[{"id": cid, "function": {"name": "drama_submit", "arguments": "{}"}}],
                )
                db.append_message(
                    "sess-fd",
                    "tool",
                    f"<persisted-output>\nFull output saved to: {no_spill_home}/cache/spillover/call_{idx}.txt\nPreview:\nx\n</persisted-output>",
                    tool_call_id=cid,
                    tool_name="drama_submit",
                )
        fd_before = _open_fd_count()
        fd_res = client.get(f"/api/studio/worker-session-messages?worker_profile={no_spill_home.name}&session_id=sess-fd")
        assert fd_res.status_code == 200
        fd_after = _open_fd_count()
        assert fd_after <= fd_before, f"缺少 spillover 子目录时泄漏了文件描述符：before={fd_before}, after={fd_after}"

        # REST 消息分页包含隐藏 [System: ...] 行时，存储层 probe_limit=_limit+1 精确返回 pagination.has_more=True。
        from hermes_cli.web_routers.sessions import manage_router

        monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", tmp_path / "state.db")
        with closing(SessionDB(tmp_path / "state.db")) as main_db:
            main_db.create_session("sess-page-hidden", source="web")
            main_db.append_message("sess-page-hidden", "user", "第1条")
            main_db.append_message("sess-page-hidden", "assistant", "第2条")
            main_db.append_message("sess-page-hidden", "user", "[System: stream timeout recovery]")
            main_db.append_message("sess-page-hidden", "assistant", "第4条")
            main_db.append_message("sess-page-hidden", "user", "第5条尾页")
        sessions_app = FastAPI()
        sessions_app.include_router(manage_router)
        sessions_client = TestClient(sessions_app)
        page1 = sessions_client.get("/api/sessions/sess-page-hidden/messages?limit=4&offset=0&order=oldest")
        assert page1.status_code == 200
        p1_json = page1.json()
        visible_p1 = [m for m in p1_json["messages"] if m.get("display_kind") != "hidden"]
        assert len(visible_p1) == 3, "首页含 1 条隐藏恢复提示后可见行少于 limit"
        assert p1_json["pagination"]["has_more"] is True
        assert p1_json["pagination"]["next_offset"] == 4
        page2 = sessions_client.get("/api/sessions/sess-page-hidden/messages?limit=4&offset=4&order=oldest")
        assert page2.status_code == 200
        assert page2.json()["pagination"]["has_more"] is False
        assert page2.json()["messages"][0]["content"] == "第5条尾页"
    finally:
        module._cleanup_offline_wal_cache()




