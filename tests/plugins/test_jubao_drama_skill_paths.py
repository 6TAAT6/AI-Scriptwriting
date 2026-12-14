"""全量创作技能文件路径布局、原件保真与 ``skill_view`` 安全解析防回归测试。

覆盖三层保障：
1. 目录与原件保真守卫：全部已注册技能禁止使用 ``library/`` 等未被 ``skill_view`` 索引的自造支持目录，
   《西瓜出品(1).md》及分篇保持逐字节原件摘要不变，且自有导航/规则文档内的路径引用全部可解析；
2. 全量文件端到端读取：逐篇遍历《西瓜出品》全部 79 个正文分片 + 18 个专题索引 + 总目录与话题表，校验返回文件身份与正文一致；
3. 安全红线与工作区升级：对 ``scripts/``、越界路径、文件符号链接及中间目录符号链接（含北美市场别名绕过）直接终止拒绝，
   并通过真实 ``provision`` / ``sync_worker_capabilities`` 验证员工工作区升级清理旧目录与残留链接。
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil

import pytest


SOURCE = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"
XIGUA_ARCHIVE_SHA256 = "47a50ad55408f1eff8ccb67151d8c6b01c8ee61f4c68755b53d4466094ce632d"
XIGUA_ARCHIVE_SIZE = 883_280
XIGUA_03_01_SHA256 = "11c6d149765e433f97a56bb99f35d897c42e2e271858f0ee6aa6c26085ba59aa"

ALLOWED_SKILL_TOP_ENTRIES = {
    "SKILL.md",
    "SPEC.md",
    "NOTICE.md",
    "README.md",
    "LICENSE",
    "LICENSE.md",
    "LICENSE.txt",
    "source-LICENSE",
    "source-README.md",
    "source-package.txt",
    "references",
    "templates",
    "forms",
    "assets",
    "agents",
    "platforms",
    "vendor",
    "scripts",
}
_BACKTICK_MD_PATH_RE = re.compile(
    r"`((?:references|library|xigua|templates|forms|assets|agents|platforms|vendor|upstream|modules)/"
    r"[A-Za-z0-9_\u4e00-\u9fff().+-]+(?:/[A-Za-z0-9_\u4e00-\u9fff().+-]+)*\.md)`"
)
_MD_LINK_PATH_RE = re.compile(
    r"\]\(((?!(?:https?|mailto|file):)[A-Za-z0-9_\u4e00-\u9fff().+-]+(?:/[A-Za-z0-9_\u4e00-\u9fff().+-]+)*\.md)(?:#[^)\s]*)?\)"
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def profile_scope(home: Path):
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.terminal_scope import reset_terminal_scope, set_terminal_scope

    home_token = set_hermes_home_override(home)
    secret_token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
    terminal_token = set_terminal_scope({})
    try:
        yield
    finally:
        reset_terminal_scope(terminal_token)
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from agent.secret_scope import is_multiplex_active, set_multiplex_active
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager

    home = tmp_path / "studio-skill-paths"
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    previous = is_multiplex_active()
    _reset_plugin_managers_for_tests()
    set_multiplex_active(True)
    try:
        shutil.copytree(
            SOURCE,
            home / "plugins" / "jubao-drama",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (home / "workspace").mkdir()
        (home / "attachments").mkdir()
        (home / "config.yaml").write_text(
            "plugins:\n  enabled: [jubao-drama]\nstudio_security:\n"
            "  restricted: true\n  require_agent_invocation: true\n",
            encoding="utf-8",
        )
        with profile_scope(home):
            manager = get_plugin_manager()
            manager.discover_and_load()
            loaded = manager._plugins["jubao-drama"]
            assert loaded.error is None
            yield home, loaded.module
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(previous)


def _select_capability(
    session_id: str,
    *,
    agent: str | None = None,
    skills: list[str] | None = None,
    region: str = "中国",
):
    from hermes_cli.lifecycle import invoke_hook

    chosen_skills = skills or []
    ops = []
    if agent:
        ops.append({"id": agent, "action": "enable"})
    for skill in chosen_skills:
        ops.append({"id": skill, "action": "enable"})
    lang_header = "简体中文（北美市场）" if region == "北美" else "简体中文"
    prompt = (
        f"【本轮语言偏好】\n{lang_header}\n"
        f"【本轮创作设置】\n{json.dumps({'region': region, 'language': '仅中文'}, ensure_ascii=False)}\n"
        f"【本轮创作能力】\n{json.dumps({'agent': agent, 'skills': chosen_skills}, ensure_ascii=False)}\n"
        f"【本轮能力操作】\n{json.dumps(ops, ensure_ascii=False)}\n\n"
        "【用户本轮消息】\n开始创作第 8—10 集与后续章节。"
    )
    invoke_hook(
        "pre_llm_call",
        session_id=session_id,
        user_message=prompt,
        conversation_history=[{"role": "user", "content": prompt}],
    )


def test_all_registered_skills_layout_xigua_fidelity_and_curated_doc_paths():
    """守卫测试：校验全量技能标准目录布局、《西瓜出品》逐字节保真与自有规则/索引文档引用可解析。"""
    skill_paths = _load_module("jubao_drama_skill_paths", SOURCE / "skill_paths.py")
    catalog = json.loads((SOURCE / "capabilities.json").read_text(encoding="utf-8"))

    xigua_root = SOURCE / "skills" / "jubao-agent-novel-1-2" / "references" / "xigua"
    archive_file = xigua_root / "西瓜出品(1).md"
    assert archive_file.stat().st_size == XIGUA_ARCHIVE_SIZE
    assert _sha256(archive_file) == XIGUA_ARCHIVE_SHA256
    assert _sha256(xigua_root / "03" / "01.md") == XIGUA_03_01_SHA256

    for entry in catalog:
        skill_name = entry["skill"]
        skill_dir = SOURCE / "skills" / skill_name
        assert skill_dir.is_dir(), f"已登记技能目录不存在：{skill_dir}"

        unexpected = sorted(
            child.name
            for child in skill_dir.iterdir()
            if not child.name.startswith(".") and child.name not in ALLOWED_SKILL_TOP_ENTRIES
        )
        assert not unexpected, (
            f"技能 {skill_name} 含非标准顶层条目 {unexpected}；"
            "skill_view 仅自动索引 references/、templates/、forms/、assets/，请将分节参考资料统一放入 references/。"
        )

        for md_file in sorted(skill_dir.rglob("*.md")):
            rel_posix = md_file.relative_to(skill_dir).as_posix()
            rel_parts = md_file.relative_to(skill_dir).parts
            # 上游原样归档（含逐字节锁定的《西瓜出品》原件及分篇原文）保持原文不动；平台自有入口与导航索引必须全部可解析。
            if any(part in {"upstream", "modules", "vendor", "shuorenhua", "scripts"} for part in rel_parts):
                continue
            if md_file.name.startswith("source-") or (md_file.name == "README.md" and len(rel_parts) > 1):
                continue
            if skill_name == "jubao-agent-novel-1-2" and (
                rel_posix == "references/xigua/西瓜出品(1).md"
                or re.fullmatch(r"references/xigua/\d{2}/\d{2}\.md", rel_posix)
            ):
                continue
            content = md_file.read_text(encoding="utf-8")
            referenced_paths = [m.group(1) for m in _BACKTICK_MD_PATH_RE.finditer(content)] + [
                m.group(1) for m in _MD_LINK_PATH_RE.finditer(content)
            ]
            for ref_path in referenced_paths:
                if "/NN.md" in ref_path:
                    continue
                resolved = skill_paths.resolve_skill_file_path(skill_dir, skill_name, ref_path)
                assert resolved is not None, (
                    f"技能 {skill_name} 的文档 {rel_posix} 引用了无法解析的路径 `{ref_path}`；"
                    "请改为相对于该技能根目录的真实路径（如 references/...）。"
                )


def test_novel_v12_xigua_every_single_published_slice_and_index_loads_via_skill_view(runtime):
    """全量验收：遍历发布的全部 79 个正文分篇、18 个专题索引及总目录，逐一核对返回文件身份与正文一致。"""
    from model_tools import handle_function_call

    home, _ = runtime
    skill_dir = home / "plugins" / "jubao-drama" / "skills" / "jubao-agent-novel-1-2"
    session = "novel-v12-xigua-full-scan"
    _select_capability(session, agent="novel-1-2")

    overview = json.loads(handle_function_call("skill_view", {"name": "jubao-drama:jubao-agent-novel-1-2"}, session_id=session))
    assert overview.get("success") is True, overview
    linked_refs = set(overview.get("linked_files", {}).get("references", []))
    assert not (skill_dir / "library").exists()

    section_files = sorted(
        p.relative_to(skill_dir).as_posix()
        for p in (skill_dir / "references" / "xigua").glob("[0-9][0-9]/[0-9][0-9].md")
    )
    topic_indexes = sorted(
        p.relative_to(skill_dir).as_posix()
        for p in (skill_dir / "references" / "xigua").glob("[0-9][0-9]/index.md")
    )
    assert len(section_files) == 79
    assert len(topic_indexes) == 18

    for canonical_rel in ("references/xigua/index.md", "references/xigua/topics.md", *topic_indexes, *section_files):
        assert canonical_rel in linked_refs, f"{canonical_rel} 必须进入 skill_view 的 linked_files.references"
        result = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-novel-1-2", "file_path": canonical_rel},
                session_id=session,
            )
        )
        assert result.get("success") is True and result.get("file") == canonical_rel, (canonical_rel, result)
        expected_text = (skill_dir / canonical_rel).read_text(encoding="utf-8-sig")
        assert result.get("content") == expected_text, canonical_rel

    # 旧路径兼容与英文专题名映射必须返回精确的目标标准路径身份
    alias_expectations = {
        "library/xigua/08/05.md": "references/xigua/08/05.md",
        "library/xigua/09/02.md": "references/xigua/09/02.md",
        "xigua/10/03.md": "references/xigua/10/03.md",
        "08/05.md": "references/xigua/08/05.md",
        "references/xigua/08/05.md:1-40": "references/xigua/08/05.md",
        "references/genre-frameworks-unified.md": "references/xigua/08/index.md",
        "references/quality-checklist.md": "references/xigua/14/01.md",
    }
    for raw_alias, expected_file in alias_expectations.items():
        res = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-novel-1-2", "file_path": raw_alias},
                session_id=session,
            )
        )
        assert res.get("success") is True and res.get("file") == expected_file, (raw_alias, res)

    # 未随包收录的外部词表路径及不存在的分篇不得伪装映射为其他文件；带 .. 跳转的外部路径直接按不安全拦截
    unbundled = json.loads(
        handle_function_call(
            "skill_view",
            {"name": "jubao-drama:jubao-agent-novel-1-2", "file_path": "story-deslop/references/banned-words.md"},
            session_id=session,
        )
    )
    assert unbundled.get("success") is False and unbundled.get("blocked_reason") is None, unbundled

    traversal_unbundled = json.loads(
        handle_function_call(
            "skill_view",
            {"name": "jubao-drama:jubao-agent-novel-1-2", "file_path": "../../story-deslop/references/banned-words.md"},
            session_id=session,
        )
    )
    assert traversal_unbundled.get("success") is False and traversal_unbundled.get("blocked_reason") == "unsafe_skill_file_path"

    missing = json.loads(
        handle_function_call(
            "skill_view",
            {"name": "jubao-drama:jubao-agent-novel-1-2", "file_path": "references/xigua/08/99.md"},
            session_id=session,
        )
    )
    assert missing.get("success") is False and missing.get("blocked_reason") is None, missing


def test_cross_skill_identities_symlink_and_scripts_rejection_and_worker_upgrade(runtime, tmp_path):
    """验证跨技能返回身份、北美市场边界、多层符号链接与脚本强拦截，以及真实 provision + sync_worker_capabilities 升级清理。"""
    from model_tools import handle_function_call

    home, _ = runtime
    # 1. 北美漫剧独立技能与 GM3.1 市场守卫（含返回路径精确身份断言）
    na_session = "na-comic-paths"
    _select_capability(na_session, agent="gm3-1", skills=["north-america-comic"], region="北美")
    na_expectations = {
        "references/upstream/drama-skills/docs/comic-drama-workflow.md": "references/upstream/drama-skills/docs/comic-drama-workflow.md",
        "upstream/drama-skills/docs/comic-drama-workflow.md": "references/upstream/drama-skills/docs/comic-drama-workflow.md",
        "references/episode-writing-protocol.md": "references/upstream/tiktok-short-drama/references/episode-writing-protocol.md",
        "episode-writing-protocol.md": "references/upstream/tiktok-short-drama/references/episode-writing-protocol.md",
        "references/upstream/autopunk-media-skills/skills/translation-localization/cultural-adaptation-brief/SKILL.md": (
            "references/upstream/autopunk-media-skills/skills/translation-localization/cultural-adaptation-brief/source-SKILL.md"
        ),
        "references/upstream/autopunk-media-skills/skills/translation/localization/regional-variant-adapter/SKILL.md": (
            "references/upstream/autopunk-media-skills/skills/translation/localization/regional-variant-adapter/source-SKILL.md"
        ),
    }
    for na_path, expected_target in na_expectations.items():
        res = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-skill-north-america-comic", "file_path": na_path},
                session_id=na_session,
            )
        )
        assert res.get("success") is True and res.get("file") == expected_target, (na_path, res)

    for pattern_variant in ("references/pattern-library/02.md", "pattern-library/02.md:1-30"):
        redirected = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-gm3-1", "file_path": pattern_variant},
                session_id=na_session,
            )
        )
        assert redirected.get("success") is True and redirected.get("file") == "references/pattern-library/north-america.md"

    for wuxia_variant in ("references/martial-arts-library/02.md", "martial-arts-library/02.md:1-20"):
        blocked_wuxia = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-gm3-1", "file_path": wuxia_variant},
                session_id=na_session,
            )
        )
        assert blocked_wuxia.get("success") is False and "不适用于北美项目" in blocked_wuxia.get("error", "")

    # 即使技能目录内存在指向受限武侠库的目录符号链接或文件符号链接，也必须在路径守卫层直接拦截，绝不绕过北美市场限制
    gm3_refs = home / "plugins" / "jubao-drama" / "skills" / "jubao-agent-gm3-1" / "references"
    os.symlink(gm3_refs / "martial-arts-library", gm3_refs / "alias-dir")
    os.symlink(gm3_refs / "martial-arts-library" / "02.md", gm3_refs / "alias-wuxia.md")
    for symlink_bypass in ("references/alias-dir/02.md", "alias-dir/02.md", "references/alias-wuxia.md"):
        denied_link = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-gm3-1", "file_path": symlink_bypass},
                session_id=na_session,
            )
        )
        assert denied_link.get("success") is False and denied_link.get("blocked_reason") == "unsafe_skill_file_path", (
            symlink_bypass,
            denied_link,
        )

    # 2. 小说 V1.1：即使工作区磁盘仍留有 scripts/ 或外部符号链接，skill_view 读取也必须直接拦截（不依赖分发裁剪）
    v11_session = "novel-v11-paths"
    _select_capability(v11_session, agent="novel-1-1")
    v11_skill_dir = home / "plugins" / "jubao-drama" / "skills" / "jubao-agent-novel-1-1"
    assert (v11_skill_dir / "scripts" / "novel.py").is_file()
    os.symlink("/etc/hosts", v11_skill_dir / "references" / "external-hosts.md")

    v11_expectations = {
        "references/fiction.md": "vendor/human-writing/references/fiction.md",
        "references/platforms/fanqie.md": "platforms/fanqie.md",
        "fanqie.md": "platforms/fanqie.md",
        "references/agents/writer.md": "agents/writer.md",
        "writer.md": "agents/writer.md",
    }
    for v11_path, expected_v11 in v11_expectations.items():
        res = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-novel-1-1", "file_path": v11_path},
                session_id=v11_session,
            )
        )
        assert res.get("success") is True and res.get("file") == expected_v11, (v11_path, res)

    for hard_blocked in (
        "../jubao-agent-gm3-1/SKILL.md",
        "../../security.py",
        "/etc/passwd",
        "scripts/novel.py",
        "vendor/human-writing/scripts/analyze.py",
        "references/external-hosts.md",
    ):
        denied = json.loads(
            handle_function_call(
                "skill_view",
                {"name": "jubao-drama:jubao-agent-novel-1-1", "file_path": hard_blocked},
                session_id=v11_session,
            )
        )
        assert denied.get("success") is False and denied.get("blocked_reason") == "unsafe_skill_file_path", (
            hard_blocked,
            denied,
        )

    # 未找到文件的 available_files 列表也必须过滤掉 scripts/ 与符号链接
    miss_res = json.loads(
        handle_function_call(
            "skill_view",
            {"name": "jubao-drama:jubao-agent-novel-1-1", "file_path": "references/nonexistent-doc.md"},
            session_id=v11_session,
        )
    )
    assert miss_res.get("success") is False
    available_blob = json.dumps(miss_res.get("available_files", {}), ensure_ascii=False)
    assert "scripts/" not in available_blob and "external-hosts.md" not in available_blob

    # 读取主规则文件（不传 file_path）时，linked_files 同样不得暴露 scripts/ 或符号链接；
    # 若主文件 SKILL.md 本身被替换为符号链接，无论是否传 file_path 都必须直接返回 unsafe_skill_file_path 拒绝，注册阶段也须拒绝。
    main_ok = json.loads(
        handle_function_call(
            "skill_view",
            {"name": "jubao-drama:jubao-agent-novel-1-1"},
            session_id=v11_session,
        )
    )
    assert main_ok.get("success") is True
    linked_blob = json.dumps(main_ok.get("linked_files") or {}, ensure_ascii=False)
    assert "scripts/" not in linked_blob and "external-hosts.md" not in linked_blob

    v11_main_md = v11_skill_dir / "SKILL.md"
    v11_backup_md = v11_skill_dir / "SKILL.md.real"
    v11_main_md.rename(v11_backup_md)
    os.symlink("/etc/hosts", v11_main_md)
    try:
        for call_args in (
            {"name": "jubao-drama:jubao-agent-novel-1-1"},
            {"name": "jubao-drama:jubao-agent-novel-1-1", "file_path": "platforms/fanqie.md"},
        ):
            blocked_main = json.loads(handle_function_call("skill_view", call_args, session_id=v11_session))
            assert blocked_main.get("success") is False and blocked_main.get("blocked_reason") == "unsafe_skill_file_path", (
                call_args,
                blocked_main,
            )
        agent_profiles_mod = _load_module(
            "jubao_agent_profiles_symlink_check",
            home / "plugins" / "jubao-drama" / "agent_profiles.py",
        )
        with pytest.raises(FileNotFoundError):
            agent_profiles_mod.register_skills(type("DummyCtx", (), {"register_skill": lambda *a, **k: None})())
    finally:
        v11_main_md.unlink()
        v11_backup_md.rename(v11_main_md)

    # 3. 真实员工目录 provision + sync_worker_capabilities 升级入口：分发新文件并清理旧 library/xigua 与残留符号链接
    server_profiles = _load_module(
        "studio_server_profiles_upgrade",
        SOURCE.parents[1] / "apps" / "drama-studio" / "server" / "profiles.py",
    )
    workers_root = tmp_path / "studio-workers"
    worker_name = "studio-" + "b" * 20
    inference = {
        "base_url": "http://127.0.0.1:19999/v1",
        "token": "t" * 32,
        "model": "gpt-6.2-sol",
        "models": ["gpt-6.2-sol"],
        "api_mode": "chat_completions",
    }
    created = server_profiles.provision(worker_name, inference=inference, workers_root=workers_root)
    worker_home = Path(created["home"])
    worker_plugin = worker_home / "plugins" / "jubao-drama"
    assert (worker_plugin / "skill_paths.py").is_file()
    assert (worker_plugin / "skills" / "jubao-agent-novel-1-2" / "references" / "xigua" / "08" / "05.md").is_file()

    # 模拟旧代次残留的 library/xigua 文件、残留符号链接以及待升级的旧版 skill_paths.py
    stale_lib = worker_plugin / "skills" / "jubao-agent-novel-1-2" / "library" / "xigua" / "08" / "05.md"
    stale_lib.parent.mkdir(parents=True, exist_ok=True)
    stale_lib.write_text("旧目录分片", encoding="utf-8")
    stale_link = worker_plugin / "skills" / "jubao-agent-novel-1-2" / "references" / "stale-link.md"
    os.symlink("/etc/hosts", stale_link)
    (worker_plugin / "skill_paths.py").unlink()

    server_profiles.sync_worker_capabilities(worker_home)
    assert (worker_plugin / "skill_paths.py").is_file()
    assert not stale_lib.exists()
    assert not (worker_plugin / "skills" / "jubao-agent-novel-1-2" / "library").exists()
    assert not stale_link.exists() and not stale_link.is_symlink()
