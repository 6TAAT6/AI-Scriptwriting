"""创作账号的业务工具权限与资料路径边界；不替代进程隔离。"""

from contextlib import contextmanager
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
import re
import stat

from hermes_constants import get_hermes_home


ALLOWED_TOOLS = frozenset({
    "drama_project_create", "drama_project_status", "drama_material_import", "drama_submit",
    "drama_confirm", "drama_review", "drama_export", "drama_rules_read", "todo_list", "clarify", "delegate_task", "image_generate",
    "skills_list", "skill_view", "drama_agent_document", "memory", "session_search",
    "drama_story_bible", "drama_requirements", "drama_fanqie_reference",
})
_DENIED = "当前创作账号只允许处理本账号的剧本资料与创作流程。"
_DRAMA_TOOLS = frozenset({
    "drama_project_create", "drama_project_status", "drama_material_import", "drama_submit",
    "drama_confirm", "drama_review", "drama_export", "drama_rules_read", "drama_agent_document",
})
_DELEGATION_FIELDS = frozenset({"tasks", "goal", "context", "output_schema", "action", "subagent_id", "message"})
_DELEGATION_TASK_FIELDS = frozenset({"goal", "context", "output_schema", "group"})
_LOGGER = logging.getLogger(__name__)
_DATA_ROOTS = ("attachments", "workspace")


class OutsideAccountPath(PermissionError):
    """资料路径不在当前账号的资料目录内。访问照样拒绝，但这是路径参数写错：模型按上传回执改正路径即可重试，
    不应像越权调用那样让整轮停止（正式 11-26 有 33 次读稿因此整轮暂停）。"""


def _safe_relative_parts(parts: tuple[str, ...]) -> bool:
    return len(parts) >= 2 and not any(part in {".", ".."} or part.startswith(".") for part in parts)


def _bare_attachment(value: Path, home: Path) -> Path | None:
    """模型偶尔省略整段目录只传附件文件名（如“定稿.docx”）：仅当本账号 attachments/ 下存在同名普通文件时定位。"""
    parts = value.parts
    if value.is_absolute() or len(parts) != 1:
        return None
    name = parts[0]
    if name in {".", ".."} or name.startswith("."):
        return None
    candidate = home / "attachments" / name
    if not candidate.is_symlink() and candidate.is_file():
        return candidate
    return None


def _account_relative(value: Path, home: Path) -> Path | None:
    """模型偶尔把账号目录之前的前缀抄错，或抄漏账号之前的中间目录：
    1) 11-25 晚起 aigateway 的 gemini-3.8-flash 会把路径里的 hermes 写成 h3rm3s，账号目录名本身是对的：
       资料根目录（attachments/workspace）的上一级正好是本账号目录名时，取资料根目录及其后部分放回本账号目录；
    2) 12-15 正式版 gpt-6.3-astra 等模型会把 .../state/profiles/jubao-drama/attachments/xxx 抄漏中间目录成
       .../jubao-hermes-clone/attachments/xxx：仅当资料根目录之前的前缀严格是本账号目录的祖先目录（不可能是
       其他账号目录或拼错的账号目录），且本账号内换算出的同名普通文件真实存在时，才换算到本账号目录。
    纯同账号换算，绝不探测或泄露其他账号。"""
    parts = value.parts
    ancestors = frozenset(home.parents)
    for index in range(len(parts) - 2, 0, -1):
        if parts[index] not in _DATA_ROOTS:
            continue
        rel_parts = parts[index:]
        if not _safe_relative_parts(rel_parts):
            return None
        if parts[index - 1] == home.name:
            return home.joinpath(*rel_parts)
        prefix = Path(*parts[:index])
        if prefix in ancestors:
            candidate = home.joinpath(*rel_parts)
            if not candidate.is_symlink() and candidate.is_file():
                return candidate
    return None


def _blocked(error: str, reason: str, required_user_action: str, *, retryable: bool = True) -> str:
    """Return a machine-readable policy refusal so the model stops replaying the same call.

    默认可重试：模型看到拒绝后改用允许的工具，或直接用文字回答用户（如普通对话里不保存文档、
    未选择 Agent 时提示用户选择）。不可重试会让宿主整轮停止，用户只看到“本次操作已暂停”；
    同一调用反复被拒仍由循环保护停止。只有越权访问其他账号这类边界保持不可重试。
    """
    return json.dumps({
        "error": error,
        "blocked_reason": reason,
        "required_user_action": required_user_action,
        "retryable": retryable,
    }, ensure_ascii=False)


def _skill_selection_refusal(candidate, selected):
    from .agent_profiles import CAPABILITIES

    capability = CAPABILITIES[candidate]
    name = capability["display_name"]
    if capability["kind"] == "skill":
        return _blocked(f"当前对话尚未启用“{name}”。", "skill_invocation_required",
                        f"请从输入框的独立技能菜单选择“{name}”，再发送请求；已选的主 Agent 会保留。")
    if selected:
        current = CAPABILITIES[selected]["display_name"]
        return _blocked(f"当前对话已选择“{current}”，本次请求读取了“{name}”的规则。", "agent_mismatch",
                        f"请继续使用已选择的“{current}”处理当前任务；如需使用其他 Agent，请从 Agent 菜单明确选择后发送请求。")
    return _blocked("当前对话尚未成功选择剧本 Agent，暂时无法读取它的创作规则。", "agent_invocation_required",
                    f"请从输入框的 Agent 菜单选择“{name}”后发送请求；也可以在消息开头写“使用{name}。”并附上任务要求。")


def _unknown_skill_name(args, selected, session_id):
    """未知名称是模型可纠正的参数错误；纠正提示仅列出用户已经授权的能力。"""
    from .agent_profiles import CAPABILITIES, requested_agent
    from .capability_selection import active_skills

    name = args.get('name') if isinstance(args, dict) else None
    if isinstance(name, str) and ':' in name and name.strip().split(':', 1)[0] != 'jubao-drama':
        return _blocked('当前创作账号不能读取其他插件的能力。', 'capability_namespace_not_allowed',
                        '请继续使用当前已选择的创作能力。')
    allowed = set(active_skills(session_id))
    primary = selected or requested_agent(session_id)
    if primary:
        allowed.add(primary)
    canonical = ['jubao-drama:' + row['skill'] for key, row in CAPABILITIES.items() if key in allowed]
    return json.dumps({
        'error': '本次工具请求的技能名称不存在或格式不正确，请按当前已选能力修正。',
        'blocked_reason': 'invalid_tool_arguments', 'parameter': 'name', 'retryable': True,
        'required_user_action': '当前选择已保留，可继续使用已选能力处理请求。',
        'allowed_skill_names': canonical,
        'next': '仅使用 allowed_skill_names 中与当前任务对应的名称；已成功加载的无需重复加载。'
                '不要猜测相邻编号或新增技能名。读取参考资料时保留原技能 name，并将相对路径放入 file_path。'
                '若列表为空，不加载任何创作能力，按普通对话回答。',
    }, ensure_ascii=False)


def _delegation_allowed(args) -> bool:
    # 原生委派只继承父路由和工具；逐任务白名单阻止模型借未声明字段指定外部能力。
    if not isinstance(args, dict) or set(args) - _DELEGATION_FIELDS:
        return False
    action = args.get("action", "spawn")
    if not isinstance(action, str) or action.strip().lower() not in {"spawn", "list", "steer", "stop"}:
        return False
    if any(key in args and not isinstance(args[key], str) for key in ("goal", "context", "subagent_id", "message")):
        return False
    if "output_schema" in args and not isinstance(args["output_schema"], dict):
        return False
    tasks = args.get("tasks")
    if tasks is None and action.strip().lower() != "spawn":
        return True
    if not tasks:
        tasks = [{"goal": args.get("goal"), **({"context": args["context"]} if "context" in args else {})}]
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 2:
        return False
    for task in tasks:
        if not isinstance(task, dict) or set(task) - _DELEGATION_TASK_FIELDS:
            return False
        if not isinstance(task.get("goal"), str) or not task["goal"].strip():
            return False
        if any(key in task and not isinstance(task[key], str) for key in ("context", "group")):
            return False
        if "output_schema" in task and not isinstance(task["output_schema"], dict):
            return False
    return True


def restricted() -> bool:
    # 账号目录是服务端分配的身份；配置异常不能使这类账号退回通用工具权限。
    if get_hermes_home().name.startswith("studio-"):
        return True
    from hermes_cli.config import load_config_readonly
    settings = load_config_readonly().get("studio_security") or {}
    return isinstance(settings, dict) and settings.get("restricted") is True


def _account_history_args(args):
    """只解析指向当前账号的历史链接，执行器继续使用已绑定的资料库。"""
    from hermes_cli.profiles import profile_matches_home

    if not isinstance(args, dict):
        return None
    profile = args.get("profile")
    session = args.get("session_id")
    if ((profile is not None and not isinstance(profile, str))
            or (session is not None and not isinstance(session, str))):
        return None
    profiles = [profile]
    if isinstance(session, str):
        if "\\" in session:
            return None
        if "/" in session:
            embedded, session = session.split("/", 1)
            if not embedded.strip() or not session.strip() or "/" in session:
                return None
            profiles.append(embedded)
    if any(value and value.strip() and not profile_matches_home(value, get_hermes_home()) for value in profiles):
        return None
    normalized = {key: value for key, value in args.items() if key != "profile"}
    if "session_id" in args:
        normalized["session_id"] = session
    return normalized


def tool_execution(tool_name, args, next_call, *, session_id="", **_kwargs):
    try:
        limited = restricted()
        from agent.delegation_context import is_delegated_child_context
        child = limited and is_delegated_child_context()
        if child:
            from .child_readonly import allowed, read_parent_basis
            if not allowed(tool_name, args, session_id=session_id):
                return _blocked("子代理只能读取创作依据并返回分析，不保存、核验、导出或修改状态。",
                                "child_readonly", "把分析与修改建议返回主创作会话。")
            if tool_name in {"drama_agent_document", "drama_story_bible", "drama_requirements", "session_search"}:
                try:
                    return read_parent_basis(tool_name, args, session_id)
                except (ValueError, PermissionError) as exc:
                    return _blocked(str(exc), "child_readonly", "仅使用父创作会话提供的资料与稿件。")
        from .agent_profiles import (
            CAPABILITIES, activation_required, active_agent, activate_agent, requested_agent,
        )
        from .capability_selection import active_skills, capability_for_skill, requested_creative
        strict = activation_required()
        candidate = capability_for_skill(args.get("name") if tool_name == "skill_view" and isinstance(args, dict) else "")
        if candidate and tool_name == "skill_view":
            # 用户展示名、裸技能名和命名空间技能名都落到注册表中的同一项。
            args = {**args, "name": "jubao-drama:" + CAPABILITIES[candidate]["skill"]}
        if strict:
            selected = active_agent(session_id)
            if tool_name == "skill_view":
                if candidate is None:
                    return _unknown_skill_name(args, selected, session_id)
                independent = candidate and CAPABILITIES[candidate]["kind"] == "skill"
                allowed = candidate in active_skills(session_id) if independent else candidate and (
                    candidate == selected or not selected and requested_agent(session_id) == candidate)
                if not allowed:
                    return _skill_selection_refusal(candidate, selected)
                if not independent and not selected:
                    activate_agent(session_id, candidate)
            if tool_name in _DRAMA_TOOLS - {"drama_material_import", "drama_agent_document"}:
                if not selected:
                    return _blocked("请先调用一个剧本 Agent，再使用剧本创作工具。",
                                    "agent_invocation_required", "等待用户调用一个剧本 Agent 后再调用该工具。")
                if selected != "oa6-1":
                    return _blocked("当前 Agent 使用独立 skill 与 drama_agent_document，不使用 OA6.1 的改编工作流。",
                                    "agent_workflow_mismatch", "改用当前 Agent 支持的独立 skill/工具，或由用户切换到 OA6.1。")
            if selected and CAPABILITIES.get(selected, {}).get("own_protocol"):
                from .tool_scope import OWN_PROTOCOL_HIDDEN
                disallowed_own = OWN_PROTOCOL_HIDDEN - frozenset(CAPABILITIES[selected].get("host_tools") or ())
                if tool_name in disallowed_own and not (
                    tool_name == "drama_agent_document" and isinstance(args, dict) and args.get("action") in {"list", "read", "export"}
                ):
                    return _blocked("当前主 Agent 按自带协议运行，不使用该宿主工具。",
                                    "agent_tool_not_enabled", "请仅使用当前主 Agent 已启用的创作与交付工具。")
            # 员工不选能力直接要稿件时，稿件照常保存与核验；创作规则（Agent/技能）仍须明确选择才能加载。
            if (tool_name == "drama_agent_document" and args.get("action") != "check"
                    and not selected and not active_skills(session_id) and not requested_creative(session_id)):
                from .plain_documents import allowed
                if not allowed(args, session_id):
                    return _blocked("当前请求尚未授权保存或导出文档。", "capability_required",
                                    "用户明确要求保存或导出文件后，可直接交付当前会话正文；创作规则仍需明确选择 Agent 或技能。")
        if limited:
            if tool_name == "session_search":
                args = _account_history_args(args)
                if args is None:
                    return _blocked("历史检索仅支持当前账号的会话。", "account_history_scope_required",
                                    "请使用当前账号的关键词或会话编号重新检索。")
            if tool_name == "image_generate" and (not isinstance(args, dict) or set(args) - {"prompt", "aspect_ratio"}
                    or not isinstance(args.get("prompt"), str) or not 1 <= len(args["prompt"]) <= 12000
                    or args.get("aspect_ratio", "landscape") not in {"landscape", "portrait", "square"}):
                return _blocked("请提供图片描述和横向、竖向或方形比例，一次生成一张。",
                                "invalid_image_request", "修正图片描述或比例后再试。")
            from agent.delegation_context import is_delegated_child_context
            if tool_name == "delegate_task" and (is_delegated_child_context() or not _delegation_allowed(args)):
                return _blocked("请仅委派最多两个剧本子任务，沿用当前账号模型与业务工具；子代理不能继续委派。",
                                "delegation_policy_blocked", "减少为最多两个剧本子任务，并移除继续委派。")
            if tool_name == "drama_confirm" and is_delegated_child_context():
                return _blocked("正式剧本确认必须由主创作会话向用户发起，子代理只能返回分析与建议。",
                                "child_confirmation_forbidden", "由主创作会话向用户发起确认。")
    except Exception as exc:
        # 执行中间件抛错后框架会继续调用下一层，因此必须返回拒绝结果；但未知的
        # 状态库/IO/导入故障不是账号越权，不能伪装成永久权限拒绝。保留 fail-closed
        # 边界，同时让上层按短暂的安全检查故障处理，并留下可排障日志。
        _LOGGER.warning("剧本工具权限检查暂时失败（tool=%s）: %s", tool_name, exc, exc_info=True)
        return _blocked("创作权限校验暂时不可用，请稍后重试。", "security_check_unavailable",
                        "稍后重试同一操作；如果仍失败，请联系管理员检查创作服务。", retryable=True)
    if limited and ((tool_name == "skill_view" and not strict)
                    or tool_name not in ALLOWED_TOOLS
                    or not isinstance(session_id, str) or not session_id.strip()):
        return _blocked(_DENIED, "account_tool_not_allowed", "改用当前账号允许的剧本工具。")
    if limited and tool_name == "delegate_task" and args.get("action", "spawn").strip().lower() == "spawn":
        from .creative_delegation import execute
        return execute(args, next_call, session_id)
    return next_call(args)


def data_path(value: Path, *, writing=False) -> tuple[Path, Path]:
    home = get_hermes_home().absolute()
    # 系统身份投影使用当前账号的展示别名，旧子任务与相对资料路径也必须能解析。
    parts = value.parts
    if parts and parts[0] == "[内部创作目录]":
        candidate = home.joinpath(*parts[1:])
    elif not value.is_absolute() and parts and parts[0] in {"attachments", "workspace"}:
        candidate = home / value
    elif not writing and not value.is_absolute():
        candidate = _bare_attachment(value, home) or (home / "workspace" / value)
    else:
        candidate = value if value.is_absolute() else home / "workspace" / value
    roots = ("workspace",) if writing else ("attachments", "workspace")
    try:
        relative = candidate.relative_to(home)
    except ValueError:
        # 只纠正读取：写入目标写错时拒绝并让模型改正，不把文件悄悄落到别的位置。
        repaired = None if writing else _account_relative(candidate, home)
        if repaired is None:
            raise OutsideAccountPath(_DENIED) from None
        _LOGGER.info("资料路径不在本账号目录，已按资料根目录换算到本账号：%s -> %s", candidate, repaired)
        candidate, relative = repaired, repaired.relative_to(home)
    if any(part in {".", ".."} or part.startswith(".") for part in relative.parts):
        raise PermissionError(_DENIED)
    if len(relative.parts) < 2 or relative.parts[0] not in roots:
        raise OutsideAccountPath(_DENIED)
    return home, candidate


def unrestricted_material_path(value: Path) -> Path:
    """不受限账号（超级管理员）读取时同样纠正抄错的目录前缀、抄漏的中间目录或纯文件名：
    原路径不存在、且本账号下换算出的普通非符号链接文件真实存在时才换算。"""
    candidate = value.absolute()
    if candidate.exists() or candidate.is_symlink():
        return candidate
    home = get_hermes_home().absolute()
    repaired = _bare_attachment(value, home)
    if repaired is None and not value.is_absolute() and value.parts and value.parts[0] in _DATA_ROOTS:
        if _safe_relative_parts(value.parts):
            rel_candidate = home / value
            if not rel_candidate.is_symlink() and rel_candidate.is_file():
                repaired = rel_candidate
    if repaired is None:
        repaired = _account_relative(candidate, home)
    if repaired is not None and not repaired.is_symlink() and repaired.is_file():
        _LOGGER.info("资料路径不存在，已按资料根目录换算到本账号：%s -> %s", value, repaired)
        return repaired
    return candidate


@contextmanager
def _parent_descriptor(candidate: Path, *, writing=False):
    home, candidate = data_path(candidate, writing=writing)
    # 逐级持有目录描述符，避免校验后父目录被替换为链接；不支持的平台安全拒绝。
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise PermissionError("当前运行环境尚未配置安全资料目录访问。")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(home, flags)
    try:
        for part in candidate.relative_to(home).parts[:-1]:
            if writing:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, candidate.name
    except FileNotFoundError:
        # 已确认路径属于当前账号；缺失资料与越权需要不同的恢复动作。
        raise FileNotFoundError("资料文件不存在，请核对实际上传或保存的文件。") from None
    except (OSError, NotImplementedError):
        raise PermissionError(_DENIED) from None
    finally:
        os.close(fd)


def read_document_bytes(source: Path, limit: int) -> bytes:
    if not restricted():
        if source.is_symlink():
            raise ValueError("材料必须是存在的普通文件，不能是目录或符号链接")
        if not source.exists():
            raise FileNotFoundError("资料文件不存在，请核对实际上传或保存的文件。")
        if not source.is_file():
            raise ValueError("材料必须是存在的普通文件，不能是目录或符号链接")
        with source.open("rb") as handle:
            return handle.read(limit + 1)
    with _parent_descriptor(source) as (directory, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError(_DENIED)
            return handle.read(limit + 1)


def write_document_bytes(target: Path, data: bytes) -> bytes:
    if not restricted():
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    else:
        with _parent_descriptor(target, writing=True) as (directory, name):
            try:
                descriptor = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                     0o600, dir_fd=directory)
            except FileExistsError:
                raise ValueError("文件已存在，请使用新文件名，原文件保留") from None
    # 从写入的同一描述符回读，不能重新按可变路径打开。
    with os.fdopen(descriptor, "w+b") as handle:
        handle.write(data)
        handle.flush()
        handle.seek(0)
        return handle.read()


def _product_instructions(text: str) -> str:
    from agent.prompt_builder import (
        DEFAULT_AGENT_IDENTITY, HERMES_AGENT_HELP_GUIDANCE, HERMES_AGENT_HELP_GUIDANCE_NO_SKILLS,
    )
    for guidance in (DEFAULT_AGENT_IDENTITY, HERMES_AGENT_HELP_GUIDANCE, HERMES_AGENT_HELP_GUIDANCE_NO_SKILLS):
        text = text.replace(guidance, "")
    text = re.sub(r"# Hermes runtime environment\b.*?<!-- End Hermes runtime environment -->", "", text, flags=re.S)
    paragraphs = text.split("\n\n")
    text = "\n\n".join(part for part in paragraphs if not part.startswith("Active Hermes profile:"))
    home = get_hermes_home()
    for internal in sorted({str(home), str(home.parent.parent), str(Path.home())}, key=len, reverse=True):
        if len(internal) > 1:
            text = text.replace(internal, "[内部创作目录]")
    return text.strip()


def llm_request(request, **_kwargs):
    if not restricted() or not isinstance(request, dict):
        return None
    from agent.delegation_context import is_delegated_child_context
    if is_delegated_child_context():
        from .child_readonly import project_tools
        changed = project_tools(request, session_id=str(_kwargs.get("session_id") or ""))
    else:
        # 仅对顶层请求与实际改动的 system/developer 消息写时浅拷贝，避免每轮深拷贝整段用户/助手历史。
        changed = dict(request)
    # 只变换请求中的系统身份段；用户稿件、历史回复和工具回执保持原字节内容。
    for key in ("messages", "input"):
        values = changed.get(key)
        if not isinstance(values, list):
            continue
        new_values = None
        for idx, message in enumerate(values):
            if not isinstance(message, dict) or message.get("role") not in {"system", "developer"}:
                continue
            content = message.get("content")
            if isinstance(content, str):
                cleaned = _product_instructions(content)
                if cleaned != content:
                    if new_values is None:
                        new_values = list(values)
                    new_values[idx] = {**message, "content": cleaned}
            elif isinstance(content, list):
                new_blocks = None
                for b_idx, block in enumerate(content):
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        cleaned = _product_instructions(block["text"])
                        if cleaned != block["text"]:
                            if new_blocks is None:
                                new_blocks = list(content)
                            new_blocks[b_idx] = {**block, "text": cleaned}
                if new_blocks is not None:
                    if new_values is None:
                        new_values = list(values)
                    new_values[idx] = {**message, "content": new_blocks}
        if new_values is not None:
            changed[key] = new_values
    if isinstance(changed.get("instructions"), str):
        changed["instructions"] = _product_instructions(changed["instructions"])
    return {"request": changed}
