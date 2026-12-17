"""读稿路径与要求提取调度的行为约定（正式版 2026-11-26 报错日志）。

- 读稿：aigateway 的 gemini-3.8-flash 会把附件路径里的 ``jubao-hermes-clone`` 写成 ``jubao-h3rm3s-clone``，账号目录名
  本身没错。受限账号原来按越权拒绝且不可重试，整轮停在“本次操作已暂停”（正式当天 33 次、13 人）。
- 提取：调度线程先登记后启动，收尾核验恰好在两步之间等待它会抛 “cannot join thread before it is started”。
"""
import json
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace

import pytest

from tests.plugins.test_jubao_drama_security import SOURCE, scope


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    """两个受限员工账号和一个不受限的超级管理员账号，各自加载真实插件。"""
    from agent.secret_scope import is_multiplex_active, set_multiplex_active
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager

    homes = {"a": tmp_path / "workers" / ("studio-" + "a" * 20), "b": tmp_path / "workers" / ("studio-" + "b" * 20),
             "admin": tmp_path / "profiles" / "jubao-drama"}
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(homes["a"]))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    before = is_multiplex_active()
    _reset_plugin_managers_for_tests()
    set_multiplex_active(True)
    modules = {}
    try:
        for key, home in homes.items():
            shutil.copytree(SOURCE, home / "plugins" / "jubao-drama", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (home / "workspace").mkdir()
            (home / "attachments").mkdir()
            (home / "attachments" / "定稿.txt").write_text("原稿属于 " + key, encoding="utf-8")
            (home / "config.yaml").write_text(
                "plugins:\n  enabled: [jubao-drama]\nstudio_security:\n  restricted: "
                + ("false" if key == "admin" else "true") + "\n", encoding="utf-8")
            with scope(home):
                manager = get_plugin_manager()
                manager.discover_and_load()
                loaded = manager._plugins["jubao-drama"]
                assert loaded.error is None
                modules[key] = loaded.module
        yield homes, modules
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(before)


def _mangled(home: Path) -> Path:
    """服务器上的真实布局，只把前缀里的 hermes 改写成 h3rm3s；账号目录名与文件名保持原样。"""
    return Path("/home/admin1/services/jubao-h3rm3s-clone/state") / home.parent.name / home.name / "attachments" / "定稿.txt"


def _read(path, session="path-repair"):
    from model_tools import handle_function_call
    return json.loads(handle_function_call("drama_material_import", {"path": str(path)}, session_id=session))


def test_mangled_prefix_reads_own_file_and_wrong_paths_stay_refused_but_retryable(accounts):
    homes, _ = accounts
    for key, other in (("a", "b"), ("b", "a"), ("admin", "a"), ("a", "b")):
        home = homes[key]
        with scope(home):
            repaired = _read(_mangled(home))
            assert repaired["material"]["text"] == "原稿属于 " + key, repaired
            assert repaired["material"]["path"] == str(home / "attachments" / "定稿.txt")
            if key == "admin":
                continue
            # 账号目录名不是本账号（别人的账号或抄错一位）：不换算、不泄露对方内容，但不再让整轮停止。
            spill = home / "cache" / "spillover" / "toolu_1.txt"
            spill.parent.mkdir(parents=True, exist_ok=True)
            spill.write_text("工具缓存", encoding="utf-8")
            for wrong in (homes[other] / "attachments" / "定稿.txt", _mangled(homes[other]),
                          home.parent / (home.name[:-1]) / "attachments" / "定稿.txt", spill):
                refused = _read(wrong)
                assert refused.get("ok") is False and "material" not in refused, (wrong, refused)
                assert refused["blocked_reason"] == "invalid_tool_arguments" and refused["retryable"] is True, refused
                assert "原稿属于 " + other not in json.dumps(refused, ensure_ascii=False)


def test_omitted_middle_dirs_and_bare_filename_read_own_attachment_safely(accounts, tmp_path):
    """覆盖 2026-12-15 正式版问题：模型抄漏中间目录（如把 .../profiles/jubao-drama/attachments/x 写成
    .../attachments/x）或只传纯文件名时，自动定位到当前账号 attachments/ 下的同名普通文件；同时修正
    非受限账号找不到文件时的报错文案，并严格保持跨账号、符号链接与隐藏文件拒绝。"""
    homes, _ = accounts
    secret_outside = tmp_path / "external-secret.txt"
    secret_outside.write_text("外部机密", encoding="utf-8")

    for key, other in (("admin", "a"), ("a", "b"), ("b", "a"), ("admin", "b")):
        home = homes[key]
        (home / "attachments" / "软链.txt").unlink(missing_ok=True)
        (home / "attachments" / "软链.txt").symlink_to(secret_outside)
        (home / "attachments" / ".hidden.txt").write_text("隐藏文件", encoding="utf-8")
        (home / "workspace" / "工作区稿件.txt").write_text("工作区属于 " + key, encoding="utf-8")
        with scope(home):
            # 1. 漏掉中间目录（直接拼在祖先目录或根 / 下）与纯文件名/相对路径均精准命中本账号文件
            for shortcut in (
                tmp_path / "attachments" / "定稿.txt",
                home.parent / "attachments" / "定稿.txt",
                Path("/attachments/定稿.txt"),
                "定稿.txt",
                "attachments/定稿.txt",
            ):
                res = _read(shortcut)
                assert res.get("ok") is True, (key, shortcut, res)
                assert res["material"]["text"] == "原稿属于 " + key, (key, shortcut, res)
                assert res["material"]["path"] == str(home / "attachments" / "定稿.txt")

            # 2. 不存在的原稿不再误报“先读取当前项目状态”
            missing = _read(tmp_path / "attachments" / "根本不存在.txt")
            assert missing.get("ok") is False and missing["retryable"] is True, (key, missing)
            assert "先读取当前项目状态" not in json.dumps(missing, ensure_ascii=False), (key, missing)
            if key == "admin":
                assert missing["blocked_reason"] == "file_not_found", missing
                assert "资料文件不存在" in missing["error"], missing

            # 3. 同名符号链接与隐藏文件必须拒绝，不能借兜底绕过
            for bad in (
                tmp_path / "attachments" / "软链.txt",
                "软链.txt",
                tmp_path / "attachments" / ".hidden.txt",
                ".hidden.txt",
            ):
                denied = _read(bad)
                assert denied.get("ok") is False and "material" not in denied, (key, bad, denied)
                assert "外部机密" not in json.dumps(denied, ensure_ascii=False)

            if key != "admin":
                # 4. 受限账号下 workspace 里的相对纯文件名仍可正常读取
                ws_res = _read("工作区稿件.txt")
                assert ws_res.get("ok") is True and ws_res["material"]["text"] == "工作区属于 " + key, ws_res
                # 5. 跨账号路径绝对不能被兜底成自己或泄露对方
                cross = _read(homes[other] / "attachments" / "定稿.txt")
                assert cross.get("ok") is False and "material" not in cross, (key, cross)
                assert "原稿属于 " + other not in json.dumps(cross, ensure_ascii=False)


def test_scheduled_extraction_is_started_before_any_waiter_can_join_it(accounts, monkeypatch):
    homes, modules = accounts
    ledger = __import__(modules["a"].__name__ + ".ledger", fromlist=["schedule_extraction"])
    scope_id = "chat:join-race"
    registered, waiter_ready = threading.Event(), threading.Event()
    errors = []
    real_thread = ledger.threading.Thread

    class SlowStart(real_thread):
        def start(self):
            # 线程已登记进 _PENDING、尚未启动：留出窗口让另一个线程去等它。
            registered.set()
            waiter_ready.wait(5)
            threading.Event().wait(1.0)
            super().start()

    def waiter():
        registered.wait(5)
        waiter_ready.set()
        try:
            with scope(homes["a"]):
                ledger.wait_pending(scope_id)
        except RuntimeError as exc:
            errors.append(str(exc))

    class Model:
        def complete_structured(self, **_):
            return SimpleNamespace(parsed={"operations": []})

    # 只替换插件 ledger 里引用的 threading，其他代码照常建线程。
    monkeypatch.setattr(ledger, "threading", SimpleNamespace(Thread=SlowStart))
    with scope(homes["a"]):
        probe = real_thread(target=waiter, daemon=True)
        probe.start()
        assert ledger.schedule_extraction(Model(), scope_id, "join-race", "t1", "这一轮用第三人称。")
        probe.join(15)
        ledger.wait_pending(scope_id)
    assert not probe.is_alive() and errors == [], errors
