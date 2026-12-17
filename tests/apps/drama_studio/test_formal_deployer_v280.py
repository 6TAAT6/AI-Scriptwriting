"""正式版 V2.8.0 发布与安全回退器的故障注入与契约测试。

覆盖第 1 轮审查的全部阻断场景：
1. 维护门禁期间公司登录 start 返回 503 时，切换器在维护阶段只做静态/健康核验，解除门禁后再执行公司登录事务探针；若解除后探针失败则立即重新封口并按原生退役流程回退。
2. 原生退役提交严格按「员工 worker 优先、core 最后」执行；worker 提交失败时 core 未冻结，未确认取消（ok=false）会被准确检出并拦截恢复。
3. 在途任务在自然空闲等待期间写入新稿件与 SQLite 记录后，权威快照在封口空闲后采集，不会误触发回退且备份包含最新写入。
4. 新代次核心未监听（部分启动）时自动回退不会卡死在 stable_idle；中断且 switch-state.json 丢失后手动 --rollback --apply 仍能持锁接手并恢复旧代次与运营插件。
5. 静态扫描拒绝 capabilities.json 的 environment_badge 字段、单引号 HTML 缺失引用、暂存目录符号链接逃逸与并发 release.lock 竞争。
"""
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_SCRIPTS_DIR = REPO_ROOT / "tasks/v2.8.0-formal-release-20261206"


def _load_fresh_modules():
    for name in ("formal_guard_test", "guard", "guard_formal_v280", "formal_deploy_test", "formal_prepare_test"):
        sys.modules.pop(name, None)
    g_spec = importlib.util.spec_from_file_location("guard", DEPLOY_SCRIPTS_DIR / "guard_formal_v280.py")
    assert g_spec and g_spec.loader
    g_mod = importlib.util.module_from_spec(g_spec)
    sys.modules["guard"] = g_mod
    g_spec.loader.exec_module(g_mod)

    d_spec = importlib.util.spec_from_file_location("formal_deploy_test", DEPLOY_SCRIPTS_DIR / "deploy_formal_v280.py")
    assert d_spec and d_spec.loader
    d_mod = importlib.util.module_from_spec(d_spec)
    d_spec.loader.exec_module(d_mod)

    p_spec = importlib.util.spec_from_file_location("formal_prepare_test", DEPLOY_SCRIPTS_DIR / "prepare_formal_v280.py")
    assert p_spec and p_spec.loader
    p_mod = importlib.util.module_from_spec(p_spec)
    p_spec.loader.exec_module(p_mod)
    return g_mod, d_mod, p_mod


def _setup_formal_tree(tmp_path: Path, g_mod):
    root = tmp_path / "jubao-hermes-clone"
    old_rel = root / "releases/20261201-novel-agent-v11-formal"
    new_rel = root / "releases/20261206-v2.8.0-r2-formal"
    here = root / "deploy/v2.8.0-r2-formal-20261206"
    deps = root / "runtime/deps/node_modules"
    (deps / "ws").mkdir(parents=True)
    (deps / "ws/package.json").write_text(json.dumps({"version": "8.21.1"}), encoding="utf-8")

    for rel_dir, title, ver in (
        (old_rel, "巨豹智能体", "2.7.1"),
        (new_rel, "巨豹智能体", "2.8.0"),
    ):
        (rel_dir / "apps/drama-studio/dist/assets").mkdir(parents=True)
        (rel_dir / "apps/drama-studio/package.json").write_text(
            json.dumps({"version": ver, "dependencies": {"ws": "8.21.1"}}), encoding="utf-8"
        )
        (rel_dir / "apps/drama-studio/dist/index.html").write_text(
            f"<!doctype html><title>{title}</title><script src='/assets/index-test.js'></script>", encoding="utf-8"
        )
        (rel_dir / "apps/drama-studio/dist/assets/index-test.js").write_text(
            f"console.log('{ver}', 'drama-studio:release-notice:20261206-v2.8.0')", encoding="utf-8"
        )
        (rel_dir / "extensions/jubao-drama").mkdir(parents=True)
        (rel_dir / "extensions/jubao-drama/capabilities.json").write_text(
            json.dumps([{"id": f"cap-{ver}"}]), encoding="utf-8"
        )
        (rel_dir / "node_modules").symlink_to(deps)
        (rel_dir / "apps/drama-studio/node_modules").symlink_to(deps)

    (root / "current").symlink_to(old_rel)
    (root / "deploy").mkdir(parents=True, exist_ok=True)
    here.mkdir(parents=True, exist_ok=True)
    (root / "state/studio").mkdir(parents=True, exist_ok=True)
    (root / "state/profiles/jubao-drama/plugins/jubao-drama").mkdir(parents=True, exist_ok=True)
    (root / "state/profiles/jubao-drama/plugins/jubao-drama/capabilities.json").write_text(
        json.dumps([{"id": "cap-2.7.1"}]), encoding="utf-8"
    )
    (root / "state/profiles/jubao-drama/config.yaml").write_text("compression:\n  threshold_tokens: 160000\n", encoding="utf-8")
    (root / "state/config.yaml").write_text("model: test\n", encoding="utf-8")
    (root / "state/studio/runtime-token").write_text("t" * 40, encoding="utf-8")

    for name, payload in (
        ("accounts.json", {"users": []}),
        ("studio-sessions.json", {"sessions": [{"token": "s1"}]}),
        ("maintenance.json", g_mod.INACTIVE_MAINTENANCE),
        ("sidebar.json", {}),
        ("session-brand-bindings.json", {}),
        ("employee-conversation-access.json", {}),
        ("model-display-names.json", {}),
        ("model-service-origins.json", {}),
        ("compression-policy.json", {}),
    ):
        g_mod.write_json(root / "state/studio" / name, payload)

    worker_home = root / "state/studio-workers" / ("studio-" + "a" * 20)
    (worker_home / "workspace").mkdir(parents=True)
    (worker_home / "attachments").mkdir(parents=True)
    (worker_home / "workspace/ep01.md").write_text("第1集正文", encoding="utf-8")
    with sqlite3.connect(worker_home / "state.db") as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, text TEXT)")
        conn.execute("INSERT INTO items (text) VALUES ('initial')")

    server_cfg = {
        "host": "0.0.0.0",
        "port": 10659,
        "publicOrigin": "https://ai.jbhyai.com",
        "allowedOrigins": ["http://192.168.10.36:10659"],
        "backend": "http://127.0.0.1:10660",
        "hermesHome": str(root / "state"),
        "cookieName": "drama_studio_clone_session",
        "ipcRoot": str(root / "runtime/ipc"),
        "nativeRuntime": {"pythonPath": str(old_rel)},
        "identity": {
            "enabled": True,
            "company": {"callbackUrl": "https://ai.jbhyai.com/auth/company/callback"},
        },
    }
    g_mod.write_json(root / "deploy/server.json", server_cfg)

    manifest = {
        "old_release": old_rel.name,
        "new_release": new_rel.name,
        "candidate_sha256": "c" * 64,
        "source_files": g_mod.source_file_map(new_rel),
        "source_files_before": g_mod.source_file_map(old_rel),
        "dist_before": g_mod.file_map(old_rel / "apps/drama-studio/dist"),
        "dist_after": g_mod.file_map(new_rel / "apps/drama-studio/dist"),
    }
    g_mod.write_json(here / "manifest.json", manifest)
    return root, old_rel, new_rel, here, deps, worker_home, manifest


def test_worker_first_core_last_commit_and_unconfirmed_cancel_detection(tmp_path, monkeypatch):
    g_mod, _, _ = _load_fresh_modules()
    root, old_rel, new_rel, here, deps, _, manifest = _setup_formal_tree(tmp_path, g_mod)
    monkeypatch.setattr(g_mod, "ROOTS", {"formal": root})
    monkeypatch.setattr(g_mod.time, "sleep", lambda _: None)

    committed_order: list[str] = []
    alive_workers = {"w1", "w2"}

    monkeypatch.setattr(
        g_mod,
        "worker_targets",
        lambda _r: [{"id": wid, "socket": f"/tmp/{wid}.sock", "credential": "tok"} for wid in sorted(alive_workers)],
    )
    monkeypatch.setattr(
        g_mod,
        "service_snapshot",
        lambda units: {u: {"MainPID": "100", "ActiveState": "active", "SubState": "running"} for u in units},
    )
    monkeypatch.setattr(g_mod, "import_check", lambda *_a, **_kw: {"ws": "8.21.1", "server_imported": True})

    def fake_api(target, route, body=None):
        tid = target["id"]
        if route == "/api/health/idle":
            return {"ok": True, "idle": True}
        if route == "/api/health/retirement":
            action = body["action"]
            if action == "prepare":
                return {"ok": True, "idle": True, "token": f"lease-{tid}"}
            if action == "commit":
                committed_order.append(tid)
                if tid == "w2":
                    return {"ok": False}
                return {"ok": True}
            if action == "cancel":
                return {"ok": True}
        raise AssertionError(f"unexpected route {route}")

    def fake_run(*args, **_kwargs):
        if args[:3] == ("docker", "stop", "--time"):
            alive_workers.discard(args[4])
            return ""
        return ""

    def fake_wait_maint(phase, ident, timeout=30):
        val = json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))
        assert val["phase"] == phase
        if phase != "inactive":
            g_mod.write_json(root / "state/studio/studio-sessions.json", {"sessions": []})
        return val

    monkeypatch.setattr(g_mod, "api", fake_api)
    monkeypatch.setattr(g_mod, "run", fake_run)
    monkeypatch.setattr(g_mod, "wait_maintenance", fake_wait_maint)
    monkeypatch.setattr(g_mod, "wait_release_ready", lambda *_a, **_kw: None)
    monkeypatch.setattr(g_mod, "validate_payload", lambda *_a: manifest)
    monkeypatch.setattr(
        g_mod,
        "parser_args",
        lambda: argparse.Namespace(input=here, dependencies=deps, rollback=False, apply=True, environment="formal"),
    )

    with pytest.raises(RuntimeError):
        g_mod.main()

    # 严格验证：w1、w2 排在前面提交，w2 失败时 core 从未被提交冻结！
    assert committed_order == ["w1", "w2", "w1"]  # 第 3 个 w1 为 recover_attempted_retirements 幂等重确认
    assert "core" not in committed_order
    assert "w1" not in alive_workers and "w2" in alive_workers
    # 维护门禁已自动恢复为 inactive，current 仍指向旧代次
    assert json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"] == "inactive"
    assert (root / "current").resolve() == old_rel

    # 验证 cancel_leases 对已冻结无法取消的租约（cancel 返回 ok=false 且 prepare 仍返回原冻结 token）准确计入未确认数
    def frozen_api(_t, _r, body=None):
        if body["action"] == "cancel":
            return {"ok": False}
        if body["action"] == "prepare":
            return {"ok": True, "idle": True, "token": "lease-core"}
        raise AssertionError(body)

    monkeypatch.setattr(g_mod, "api", frozen_api)
    unconfirmed = g_mod.cancel_leases([({"id": "core"}, "lease-core")], skip_ids=set())
    assert unconfirmed == 1


def test_inflight_writes_captured_after_gate_and_post_gate_login_probe_order(tmp_path, monkeypatch):
    g_mod, _, _ = _load_fresh_modules()
    root, old_rel, new_rel, here, deps, worker_home, manifest = _setup_formal_tree(tmp_path, g_mod)
    monkeypatch.setattr(g_mod, "ROOTS", {"formal": root})
    monkeypatch.setattr(g_mod.time, "sleep", lambda _: None)

    alive_workers = {"w1"}
    idle_polls = {"count": 0}
    events: list[str] = []

    monkeypatch.setattr(
        g_mod,
        "worker_targets",
        lambda _r: [{"id": wid, "socket": f"/tmp/{wid}.sock", "credential": "tok"} for wid in sorted(alive_workers)],
    )
    monkeypatch.setattr(
        g_mod,
        "service_snapshot",
        lambda units: {u: {"MainPID": "200", "ActiveState": "active", "SubState": "running"} for u in units},
    )
    monkeypatch.setattr(g_mod, "import_check", lambda *_a, **_kw: {"ws": "8.21.1", "server_imported": True})

    def fake_api(target, route, body=None):
        if route == "/api/health/idle":
            if target["id"] == "w1":
                idle_polls["count"] += 1
                # 第 3 次轮询模拟维护开启后在途任务刚写完新稿件与数据库，随后进入空闲
                if idle_polls["count"] == 3:
                    (worker_home / "workspace/ep02_inflight.md").write_text("维护门禁等待期间完成的第2集", encoding="utf-8")
                    with sqlite3.connect(worker_home / "state.db") as conn:
                        conn.execute("INSERT INTO items (text) VALUES ('inflight-done')")
                    return {"ok": True, "idle": False}
            return {"ok": True, "idle": True}
        if route == "/api/health/retirement":
            return {"ok": True, "idle": True, "token": f"tok-{target['id']}"}
        raise AssertionError(route)

    def fake_run(*args, **_kwargs):
        if args[:3] == ("docker", "stop", "--time"):
            alive_workers.discard(args[4])
        elif args[:3] == ("systemctl", "--user", "start"):
            cur = (root / "current").resolve()
            # 模拟 run-backend.py 启动时同步运营 profile 插件
            shutil.copy2(
                cur / "extensions/jubao-drama/capabilities.json",
                root / "state/profiles/jubao-drama/plugins/jubao-drama/capabilities.json",
            )
        return ""

    import shutil

    def fake_wait_maint(phase, ident, timeout=30):
        val = json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))
        assert val["phase"] == phase
        events.append(f"maint:{phase}")
        if phase != "inactive":
            g_mod.write_json(root / "state/studio/studio-sessions.json", {"sessions": []})
        return val

    def fake_served_check(_root, _env, _manifest, _cfg, release):
        # 维护阶段必须仍处于 announced，且此时不发登录请求
        cur_phase = json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"]
        assert cur_phase == "announced"
        events.append(f"served_check:{release.name}:phase={cur_phase}")
        return {"ok": True}

    def fake_post_gate_check(_root, _env, _manifest, _cfg, release):
        # 登录探针必须在维护恢复为 inactive 之后执行！
        cur_phase = json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"]
        assert cur_phase == "inactive", f"post_gate_check 执行时维护仍未解除: {cur_phase}"
        events.append(f"post_gate_check:{release.name}:phase={cur_phase}")
        return {"company_start_200": True}

    monkeypatch.setattr(g_mod, "api", fake_api)
    monkeypatch.setattr(g_mod, "run", fake_run)
    monkeypatch.setattr(g_mod, "wait_maintenance", fake_wait_maint)
    monkeypatch.setattr(g_mod, "served_check", fake_served_check)
    monkeypatch.setattr(g_mod, "post_gate_check", fake_post_gate_check)
    monkeypatch.setattr(g_mod, "validate_payload", lambda *_a: manifest)
    monkeypatch.setattr(
        g_mod,
        "parser_args",
        lambda: argparse.Namespace(input=here, dependencies=deps, rollback=False, apply=True, environment="formal"),
    )

    g_mod.main()

    assert (root / "current").resolve() == new_rel
    assert events[-3:] == [
        f"served_check:{new_rel.name}:phase=announced",
        "maint:inactive",
        f"post_gate_check:{new_rel.name}:phase=inactive",
    ]
    # 核对备份内已包含在途完成写入的新稿件与 SQLite 行
    backups = list((root / "backups").iterdir())
    assert len(backups) == 1
    assert (backups[0] / worker_home.relative_to(root) / "workspace/ep02_inflight.md").is_file()
    with sqlite3.connect(backups[0] / worker_home.relative_to(root) / "state.db") as bconn:
        texts = [r[0] for r in bconn.execute("SELECT text FROM items ORDER BY id").fetchall()]
    assert texts == ["initial", "inflight-done"]


def test_unlistening_candidate_auto_rollback_and_stateless_manual_rollback(tmp_path, monkeypatch):
    g_mod, d_mod, _ = _load_fresh_modules()
    root, old_rel, new_rel, here, deps, _, manifest = _setup_formal_tree(tmp_path, g_mod)
    monkeypatch.setattr(g_mod, "ROOTS", {"formal": root})
    monkeypatch.setattr(d_mod, "ROOT", root)
    monkeypatch.setattr(d_mod, "HERE", here)
    monkeypatch.setattr(d_mod, "OLD", old_rel)
    monkeypatch.setattr(d_mod, "NEW", new_rel)
    monkeypatch.setattr(g_mod.time, "sleep", lambda _: None)

    alive_workers: set[str] = set()
    action_trace: list[str] = []
    w_profile = root / "state/studio-workers" / ("studio-" + "a" * 20)

    def fake_docker_inventory():
        return [
            {
                "Id": wid,
                "State": {"Running": True, "Status": "running"},
                "Config": {"Env": [f"HERMES_HOME={w_profile}", "HERMES_DASHBOARD_SESSION_TOKEN=tok"]},
                "Mounts": [{"Destination": "/run/studio-ipc", "Source": f"/tmp/{wid}"}],
            }
            for wid in sorted(alive_workers)
        ]

    def fake_service_snapshot(units):
        cur = (root / "current").resolve()
        out = {}
        for u in units:
            # 模拟新代次 core 进程已退出（ActiveState=failed, MainPID=0），而 studio 仍在运行
            if cur == new_rel and u.endswith("core.service"):
                out[u] = {"MainPID": "0", "ActiveState": "failed", "SubState": "failed"}
            else:
                out[u] = {"MainPID": "300", "ActiveState": "active", "SubState": "running"}
        return out

    monkeypatch.setattr(g_mod, "docker_inventory", fake_docker_inventory)
    monkeypatch.setattr(g_mod, "service_snapshot", fake_service_snapshot)
    monkeypatch.setattr(g_mod, "import_check", lambda *_a, **_kw: {"ws": "8.21.1", "server_imported": True})

    def fake_api(target, route, body=None):
        if route == "/api/health/idle":
            return {"ok": True, "idle": True}
        if route == "/api/health/retirement":
            if body["action"] == "commit":
                action_trace.append(f"commit:{target['id']}")
            return {"ok": True, "idle": True, "token": f"tok-{target['id']}"}
        raise AssertionError(route)

    def fake_run(*args, **_kwargs):
        if args[:3] == ("docker", "stop", "--time"):
            action_trace.append(f"docker_stop:{args[4]}")
            alive_workers.discard(args[4])
        elif args[:3] == ("systemctl", "--user", "stop"):
            action_trace.append(f"systemctl_stop:{','.join(args[3:])}")
        elif args[:3] == ("systemctl", "--user", "start"):
            cur = (root / "current").resolve()
            action_trace.append(f"systemctl_start:{cur.name}")
            if cur == new_rel:
                alive_workers.add("w_new_surviving")
                (root / "state/profiles/jubao-drama/plugins/jubao-drama/new_only.py").write_text("# new", encoding="utf-8")
        return ""

    def fake_wait_maint(phase, ident, timeout=30):
        val = json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))
        if phase != "inactive":
            g_mod.write_json(root / "state/studio/studio-sessions.json", {"sessions": []})
        return val

    def fake_served_check(_root, _env, _manifest, _cfg, release):
        if release == new_rel:
            raise RuntimeError("新代次 core 已退出，served_check 失败")
        return {"ok": True}

    monkeypatch.setattr(g_mod, "api", fake_api)
    monkeypatch.setattr(g_mod, "run", fake_run)
    monkeypatch.setattr(g_mod, "wait_maintenance", fake_wait_maint)
    monkeypatch.setattr(g_mod, "wait_release_ready", lambda *_a, **_kw: None)
    monkeypatch.setattr(g_mod, "served_check", fake_served_check)
    monkeypatch.setattr(g_mod, "post_gate_check", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(g_mod, "backup_state", d_mod.backup_state)
    monkeypatch.setattr(g_mod, "restore_operator_profile", d_mod.restore_operator_profile)
    monkeypatch.setattr(g_mod, "validate_payload", lambda *_a: manifest)
    monkeypatch.setattr(
        g_mod,
        "parser_args",
        lambda: argparse.Namespace(input=here, dependencies=deps, rollback=False, apply=True, environment="formal"),
    )

    action_trace.clear()
    with pytest.raises(RuntimeError, match="served_check 失败"):
        g_mod.main()

    # 严格验证：新代次启动后进入回退时，绝不能先 stop studio，必须先 commit:w_new_surviving 取得退役许可，之后才执行 systemctl_stop！
    start_new_idx = action_trace.index(f"systemctl_start:{new_rel.name}")
    commit_idx = action_trace.index("commit:w_new_surviving")
    stop_after_new = [i for i, item in enumerate(action_trace) if item.startswith("systemctl_stop:") and i > start_new_idx]
    assert start_new_idx < commit_idx < stop_after_new[0], f"回退停止顺序错误: {action_trace}"
    assert (root / "current").resolve() == old_rel
    assert not alive_workers
    assert not (root / "state/profiles/jubao-drama/plugins/jubao-drama/new_only.py").exists()
    assert json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"] == "inactive"

    # 再模拟极端损坏故障态：current 指向 new_rel，new_rel 的 dist 与 node_modules 均损坏缺失，且 switch-state.json 丢失
    g_mod.link_current(root, new_rel)
    cfg = g_mod.read_json(root / "deploy/server.json")
    cfg["nativeRuntime"]["pythonPath"] = str(new_rel)
    g_mod.write_json(root / "deploy/server.json", cfg)
    g_mod.write_maintenance(root, g_mod.ANNOUNCEMENT)
    (here / "switch-state.json").unlink(missing_ok=True)
    (new_rel / "node_modules").unlink()
    (new_rel / "apps/drama-studio/dist/assets/index-test.js").unlink()
    manifest["target"] = "formal-10659"
    manifest["guard_sha256"] = g_mod.sha(DEPLOY_SCRIPTS_DIR / "guard_formal_v280.py")
    (here / "guard.py").write_bytes((DEPLOY_SCRIPTS_DIR / "guard_formal_v280.py").read_bytes())
    g_mod.write_json(here / "manifest.json", manifest)
    alive_workers.add("w_interrupted")

    rb_val = d_mod.make_validator(True)
    rb_deps = d_mod.make_dependencies_validator(True)
    monkeypatch.setattr(g_mod, "validate_payload", rb_val)
    monkeypatch.setattr(g_mod, "validate_dependencies", rb_deps)
    monkeypatch.setattr(
        g_mod,
        "parser_args",
        lambda: argparse.Namespace(input=here, dependencies=deps, rollback=True, apply=True, environment="formal"),
    )

    g_mod.main()
    assert (root / "current").resolve() == old_rel
    assert not alive_workers
    assert json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"] == "inactive"


def test_static_capability_badge_html_quotes_staging_symlink_and_lock_guards(tmp_path):
    _, _, p_mod = _load_fresh_modules()

    # 1. HTMLParser 支持单引号、双引号与带查询参数引用提取
    refs = p_mod.extract_html_asset_refs(
        "<!doctype html><link rel=icon href='/jubao-mark.png?v=1'><script type=module src=\"/assets/index-abc.js\"></script>"
    )
    assert refs == ["/jubao-mark.png", "/assets/index-abc.js"]

    # 2. capabilities.json 若含 environment_badge 立即拒绝
    fake_rel = tmp_path / "rel"
    (fake_rel / "extensions/jubao-drama").mkdir(parents=True)
    bad_caps = [{"id": cid} for cid in p_mod.APPROVED_CAPABILITY_IDS]
    bad_caps[0]["environment_badge"] = "测试版"
    (fake_rel / "extensions/jubao-drama/capabilities.json").write_text(json.dumps(bad_caps), encoding="utf-8")
    with pytest.raises(RuntimeError, match="测试徽标字段"):
        p_mod.verify_capabilities_contract(fake_rel)

    # 3. 暂存目录中间路径含符号链接逃逸时立即拒绝
    staging = tmp_path / "staging"
    outside = tmp_path / "outside"
    staging.mkdir()
    outside.mkdir()
    (staging / "apps").symlink_to(outside)
    with pytest.raises(RuntimeError, match="符号链接"):
        p_mod.ensure_safe_staging_target(staging, "apps/drama-studio/index.html")

    # 4. 发布锁被占用时 acquire_locks 立即非阻塞失败并释放已打开句柄
    g_mod, _, _ = _load_fresh_modules()
    lock_root = tmp_path / "lock-root"
    (lock_root / "deploy").mkdir(parents=True)
    (lock_root / "state").mkdir(parents=True)
    held_fd = os.open(lock_root / "deploy/release.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(OSError):
            g_mod.acquire_locks(lock_root)
    finally:
        fcntl.flock(held_fd, fcntl.LOCK_UN)
        os.close(held_fd)


def test_post_gate_probe_failure_and_formal_smoke_failure_both_trigger_safe_rollback(tmp_path, monkeypatch):
    g_mod, d_mod, _ = _load_fresh_modules()
    root, old_rel, new_rel, here, deps, _, manifest = _setup_formal_tree(tmp_path, g_mod)
    monkeypatch.setattr(g_mod, "ROOTS", {"formal": root})
    monkeypatch.setattr(d_mod, "ROOT", root)
    monkeypatch.setattr(d_mod, "HERE", here)
    monkeypatch.setattr(d_mod, "OLD", old_rel)
    monkeypatch.setattr(d_mod, "NEW", new_rel)
    monkeypatch.setattr(g_mod.time, "sleep", lambda _: None)

    monkeypatch.setattr(g_mod, "docker_inventory", lambda: [])
    monkeypatch.setattr(
        g_mod,
        "service_snapshot",
        lambda units: {u: {"MainPID": "400", "ActiveState": "active", "SubState": "running"} for u in units},
    )
    monkeypatch.setattr(g_mod, "import_check", lambda *_a, **_kw: {"ws": "8.21.1", "server_imported": True})
    monkeypatch.setattr(
        g_mod,
        "api",
        lambda target, route, body=None: {"ok": True, "idle": True, "token": f"tok-{target['id']}"},
    )
    monkeypatch.setattr(g_mod, "run", lambda *_a, **_kw: "")
    monkeypatch.setattr(g_mod, "wait_release_ready", lambda *_a, **_kw: None)

    gate_reclosed_on_rollback = {"count": 0}
    timeout_on_first_inactive_wait = {"active": True}

    def fake_wait_maint(phase, ident, timeout=30):
        val = json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))
        if phase == "inactive" and timeout_on_first_inactive_wait["active"] and (root / "current").resolve() == new_rel:
            timeout_on_first_inactive_wait["active"] = False
            raise RuntimeError("模拟写入 inactive 后 HTTP 确认超时")
        if phase == "announced" and (root / "current").resolve() == new_rel:
            gate_reclosed_on_rollback["count"] += 1
        if phase != "inactive":
            g_mod.write_json(root / "state/studio/studio-sessions.json", {"sessions": []})
        return val

    monkeypatch.setattr(g_mod, "wait_maintenance", fake_wait_maint)
    monkeypatch.setattr(g_mod, "served_check", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(g_mod, "validate_payload", lambda *_a: manifest)

    # 场景 A0：写入 inactive 后 HTTP 确认超时 -> 回退必须重新写入 announced 关闭入口再回退到 old_rel
    monkeypatch.setattr(g_mod, "post_gate_check", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(
        g_mod,
        "parser_args",
        lambda: argparse.Namespace(input=here, dependencies=deps, rollback=False, apply=True, environment="formal"),
    )
    with pytest.raises(RuntimeError, match="HTTP 确认超时"):
        g_mod.main()
    assert gate_reclosed_on_rollback["count"] == 1
    assert (root / "current").resolve() == old_rel
    assert json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"] == "inactive"

    # 场景 A：解除维护后的 post_gate_check 在新代次上失败 -> 立即重开维护门禁并安全回退到 old_rel，恢复 inactive
    fail_new_post_gate = {"active": True}

    def fake_post_gate(_root, _env, _manifest, _cfg, release):
        if fail_new_post_gate["active"] and release == new_rel:
            raise RuntimeError("公网公司登录事务探针失败")
        return {"ok": True}

    monkeypatch.setattr(g_mod, "post_gate_check", fake_post_gate)
    with pytest.raises(RuntimeError, match="公网公司登录事务探针失败"):
        g_mod.main()
    assert (root / "current").resolve() == old_rel
    assert json.loads((root / "state/studio/maintenance.json").read_text(encoding="utf-8"))["phase"] == "inactive"

    # 场景 B：切换成功进入 awaiting_formal_workspace_smoke，损坏非 JSON 回执触发持锁自动回退；已回退态拒绝被误标为 deployed
    fail_new_post_gate["active"] = False
    g_mod.main()
    assert (root / "current").resolve() == new_rel
    sw_state = json.loads((here / "switch-state.json").read_text(encoding="utf-8"))
    assert sw_state["phase"] == "awaiting_formal_workspace_smoke"
    assert sw_state.get("switch_id")

    corrupt_smoke = tmp_path / "corrupt-smoke.json"
    corrupt_smoke.write_text("{not-valid-json", encoding="utf-8")

    rollback_manifest = {
        **manifest,
        "old_release": new_rel.name,
        "new_release": old_rel.name,
        "source_files": manifest["source_files_before"],
        "dist_before": manifest["dist_after"],
        "dist_after": manifest["dist_before"],
    }
    monkeypatch.setattr(d_mod, "make_validator", lambda _rb: (lambda *_a: rollback_manifest))
    monkeypatch.setattr(d_mod, "make_dependencies_validator", lambda _rb: (lambda *_a, **_kw: {"ws": "8.21.1"}))
    monkeypatch.setattr(d_mod, "served_check", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(d_mod, "post_gate_check", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(d_mod, "verify_operator_profile", lambda *_a, **_kw: {"ok": True})

    with pytest.raises(SystemExit) as exc_info:
        d_mod.finalize_formal_smoke(corrupt_smoke, None, argparse.Namespace(dependencies=deps))
    assert exc_info.value.code == 1
    assert (root / "current").resolve() == old_rel
    assert json.loads((here / "switch-state.json").read_text(encoding="utf-8"))["phase"] == "rolled-back"

    # 已处于 rolled-back 状态时，再次调用 finalize_formal_smoke 必须直接拒绝，绝不可改写为 deployed
    valid_smoke = tmp_path / "late-smoke.json"
    g_mod.write_json(
        valid_smoke,
        {
            "switch_id": sw_state["switch_id"],
            "environment": "formal",
            "release": new_rel.name,
            "version": "2.8.0",
            "origin": "https://ai.jbhyai.com",
            "authenticated": True,
            "workspace_loaded": True,
            "history_loaded": True,
            "refresh_restored": True,
            "company_sso_verified": True,
            "errors": [],
        },
    )
    with pytest.raises(RuntimeError, match="awaiting_formal_workspace_smoke"):
        d_mod.finalize_formal_smoke(valid_smoke, None, argparse.Namespace(dependencies=deps))
    assert json.loads((here / "switch-state.json").read_text(encoding="utf-8"))["phase"] == "rolled-back"


def test_restore_operator_profile_fail_safe_and_cookie_redaction(tmp_path, monkeypatch):
    g_mod, d_mod, _ = _load_fresh_modules()
    root = tmp_path / "root"
    target_plugin = root / "state/profiles/jubao-drama/plugins/jubao-drama"
    target_cfg = root / "state/profiles/jubao-drama/config.yaml"
    backup = tmp_path / "backup"
    saved_plugin = backup / "operator-profile-before/plugins/jubao-drama"
    saved_cfg = backup / "operator-profile-before/config.yaml"

    target_plugin.mkdir(parents=True)
    (target_plugin / "live.py").write_text("live-v280", encoding="utf-8")
    target_cfg.write_text("version: live\n", encoding="utf-8")
    saved_plugin.mkdir(parents=True)
    (saved_plugin / "old.py").write_text("old-v271", encoding="utf-8")
    saved_cfg.write_text("version: old\n", encoding="utf-8")

    # 注入故障 1：第二次 os.replace 抛错 -> 现用 target_plugin 必须自动回移原位，绝不消失！
    real_replace = os.replace
    call_count = {"n": 0}

    def fail_second_replace(src, dst):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise OSError("模拟第二次目录重命名失败")
        return real_replace(src, dst)

    monkeypatch.setattr(d_mod.os, "replace", fail_second_replace)
    with pytest.raises(OSError, match="第二次目录重命名失败"):
        d_mod.restore_operator_profile(root, backup)
    assert target_plugin.is_dir() and (target_plugin / "live.py").read_text(encoding="utf-8") == "live-v280"

    # 注入故障 2：插件目录替换成功但随后 config.yaml 写入失败 -> 插件目录回滚回 live-v280，随后重跑可完整恢复到 old-v271
    monkeypatch.setattr(d_mod.os, "replace", real_replace)
    monkeypatch.setattr(g_mod, "atomic", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("模拟配置写入失败")))
    with pytest.raises(OSError, match="配置写入失败"):
        d_mod.restore_operator_profile(root, backup)
    assert target_plugin.is_dir() and (target_plugin / "live.py").read_text(encoding="utf-8") == "live-v280"

    # 解除故障后重跑恢复：完整恢复到 old-v271 与旧配置
    _load_fresh_modules()
    _, d_clean, _ = _load_fresh_modules()
    d_clean.restore_operator_profile(root, backup)
    assert (target_plugin / "old.py").read_text(encoding="utf-8") == "old-v271"
    assert not (target_plugin / "live.py").exists()
    assert target_cfg.read_text(encoding="utf-8") == "version: old\n"

    # 验证 Set-Cookie 解析完全脱敏：不含秘密 token 明文与 raw 头
    class FakeHeaders:
        def get_all(self, _name):
            return ["drama_studio_clone_session_company=SUPER_SECRET_TX_999; Path=/studio/auth/company/; HttpOnly; SameSite=Lax; Secure"]

    parsed = d_clean.parse_set_cookie_headers(FakeHeaders())
    serialized = json.dumps(parsed)
    assert "SUPER_SECRET_TX_999" not in serialized
    assert parsed[0]["has_value"] is True and parsed[0]["attrs"]["secure"] is True

    # 验证 load_release_plugin_files 自动剔除 profiles.py 中 _RETIRED_FILES 已下架文件，与 sync_operator_capabilities 一致
    active_files = d_clean.load_release_plugin_files(REPO_ROOT)
    assert "skills/jubao-agent-gm3-1/references/doctor.md" not in active_files
    assert "capabilities.json" in active_files


