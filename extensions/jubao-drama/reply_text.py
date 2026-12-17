"""稿件写在回复里流式显示，保存时由宿主取用刚写出的正文，模型不在工具参数里再写一遍。

实测模型把整集正文写进 drama_agent_document 的 content 参数时，工具参数不会流式显示，用户要等
一到五分钟才看到第一个字，且模型常在保存后把全文再复述一遍。现在模型先在回复中写出稿件，
随后调用 save/check 并传 from_reply=true；Hermes 的 post_api_request 钩子在工具执行前提供本次回复
原文，这里记下这一次响应的正文，工具执行中间件把它填进 content，后续保存、导出与核验流程不变。

正文只取发出这次保存调用的同一次响应。codex_responses 模型（GPT 系列）常把正文写成工具调用前的
commentary 消息：用户能实时看到，但 assistant content 为空。2026-11-16 起只读 content、空响应又不清
旧值，保存会静默取到上一次回复（上一集或一段进度说明），新文件名下存的是旧稿，正式版约 430 次。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import NamedTuple

from hermes_constants import hermes_home_key

_TOOL = "drama_agent_document"
_LOCK = threading.Lock()
_SEQ = 0


def _next_seq() -> int:
    """在 _LOCK 内生成单调递增版本序号，严格区分同轮先后展示的稿件版本与旧核验稿。"""
    global _SEQ
    _SEQ += 1
    return _SEQ


def _text_digest(text: str) -> str:
    """保留内部换行与段落缩进的精确版本摘要，使仅调整分段/排版的展示新版不会被旧核验稿覆盖。"""
    if not isinstance(text, str):
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


class _Reply(NamedTuple):
    api_request_id: str
    turn_id: str
    text: str
    seq: int = 0
    digest: str = ""


_LATEST: dict[tuple[str, str], _Reply] = {}
# 同会话最近一条已流式展示给用户但尚未成功保存的稿件正文（仅在有效正文时写入，真实入库后立刻清空）。
_UNSAVED_REPLY: dict[tuple[str, str], _Reply] = {}
# 记录每次响应是否输出了非空文本以及是否正常完成（绝不把截断/异常空响应误判成正常空响应）。
_RESPONSE_HAS_TEXT: dict[tuple[str, str], tuple[str, str, bool, bool]] = {}
# 同轮历史原稿复用的原子占用与已消费集合：防止并发双写、同轮二次重存或 content/from_reply 双路径重复生成稿件。
_HISTORICAL_INFLIGHT: set[tuple[str, str, str, str, str]] = set()
_HISTORICAL_CONSUMED: dict[tuple[str, str, str, str, str], bool] = {}
# 正在执行工具调用的活动会话引用计数，避免其文本证据被其他会话逐出。
_ACTIVE_EVIDENCE: dict[tuple[str, str], int] = {}
# 记录本轮曾因“尚未先在回复写出正文”被拦截的保存请求（仅用于同轮后续写完正文后的续跳存稿提醒）。
_NOT_STREAMED_TURNS: dict[tuple[str, str], str] = {}
# fail-closed 请求生命周期令牌：仅在一次非截断的 post_api_request 正常落位时授予，下一次 pre_api_request 消费；
# 若中间发生工具截断重试/长度重试跳过 post_api_request（即便被大量并发会话冲刷），令牌缺失即立即作废旧待承接稿与核验稿。
_CLEAN_AFTER_REQUEST: dict[tuple[str, str], str] = {}
# 记录当前尚未结束的 pre_api_request 标识，保证同一 api_request_id 的瞬时网络重试幂等，不会二次消费令牌并误删待保存稿。
_ACTIVE_PRE_API_REQ: dict[tuple[str, str], str] = {}
_USED: dict[tuple[str, str], str] = {}  # 工具执行后钩子拿到的是原始参数，用这里取实际保存的正文
_USED_TURN: dict[tuple[str, str], str] = {}  # _USED 所属轮次：OA6.1 提交只沿用本轮刚保存的正文
_NAMES: dict[tuple[str, str], str] = {}  # 本会话上一次从回复保存的稿件名称，局部返修合并后沿用
# 本轮 check 过、还没保存的正文：check 不产生稿件，随后的保存或收尾补存用它，卡片才显示最新版。
_CHECKED: dict[tuple[str, str], dict] = {}
# 只去掉明显的开场白（如“好的，以下是第1集正文：”）；稿件可能用 HTML、Markdown 或自定义格式开头，拿不准就整段保留。
_PREAMBLE = re.compile(r"^\s*(?:好的|好|以下是|以下为|下面是|下面为|这是|现在|正在|根据|按照|已为你|已为您|我将|接下来)[^\n<△▲【]{0,80}[：:。]?\s*$")
# 严格限定的纯保存过渡语（仅单行极短、明确表示正在保存当前展示稿件，支持把字句与动宾句，绝不把有剧情实义的短句或改写指令误判为过渡语）。
_SAVE_TRANSITION_OBJ = (
    r"(?:(?:刚(?:才|刚)?(?:写(?:完|出|好)的)?|这(?:份|版|集|章|一集|一章)|本(?:集|章|份|轮|次)|上述|以上|当前|最新)?"
    r"(?:《[^》\n]{1,40}》)?"
    r"(?:第\s*[0-9〇零一二三四五六七八九十百千两]{1,6}(?:\s*[—–\-~至到]\s*第?\s*[0-9〇零一二三四五六七八九十百千两]{1,6})?\s*[集章回])?"
    r"(?:单集细纲|分集细纲|改编大纲|全书大纲|分集大纲|分章大纲|逐章摘要|分章摘要|小说正文|章节正文|设定档案|人物小传|审查报告|细纲|大纲|章纲|卷纲|总纲|梗概|剧本|正文|摘要|稿件(?:卡)?|文档|文件|Word(?:\s*文档|\s*文件)?|docx)?"
    r"(?:\s*V\d+(?:\.\d+)?)?)"
)
_SAVE_TRANSITION_NOTE = re.compile(
    rf"^\s*(?:(?:好的|好|明白|收到|了解|行|嗯|字数(?:核验|校验)(?:已)?通过(?:[（(][^）)\n]{{1,24}}[）)])?)[，,、。；; ]*)?"
    rf"(?:(?:我)?(?:现在|马上|这就|立即|接下来|随后|下面|将|会|正在|先)\s*){{0,3}}"
    rf"(?:为您|为你|帮您|帮你|给您|给你)?(?:(?:将|把)\s*{_SAVE_TRANSITION_OBJ}\s*)?"
    rf"(?:保存|存稿|入库|另存|导出|生成)(?:为|成|并导出|并生成|并保存|一下)?"
    rf"(?:\s*{_SAVE_TRANSITION_OBJ}){{0,2}}[。！!…\s]*$",
    re.I,
)
_BOOK_TITLE_RE = re.compile(r"《([^》\n]{1,80})》")
# error 只给模型看；required_user_action 会作为这一步的原因显示给员工（presentation.mjs），不能出现工具写法。
_NOT_IN_REPLY = ("本次回复里没有写出稿件正文（只有说明、进度或提问不算正文）。from_reply=true 只保存发出这次保存调用的同一条回复或本轮刚完整写出的对应正文，"
                 "不会沿用更早的回复。请先在回复正文区从标题开始完整写出要保存的稿件（不要把正文写进工具参数），"
                 "写出后再调用 drama_agent_document(action=\"save\", kind=…, name=…, from_reply=true) 保存；"
                 "按核验结果返修时，只需从集标题开始写出要改的那几集完整新正文，保存时会替换进原稿；"
                 "要交付之前已保存的稿件，用 list/read 找到对应 document_id 后 export。")
_NOT_IN_REPLY_ACTION = "这次回复里没有新写出的稿件正文，所以没有保存，以免把说明文字或之前的内容存成稿件。"
_NOT_AUTHORIZED_ACTION = "本轮你明确要求不保存或仅作阅读/记录，所以未写入新稿件或导出 Word。"
# 只写了一段说明、提问或进度播报就调用保存（11-19 GPT 把 70 字的修订说明存成了第2版剧本）：
# 稿件有标题、集场标号、动作行、台词或表格；没有这些结构的短文本再带工作口吻，就是说明不是稿件。
_NOTE_LIMIT = 400
# 集标题后面紧跟分隔符或换行（“第79集：……”“- **第37集【……】**”）；“第8集正文已……”是说明句，不是标题。
_TITLE_LINE = re.compile(r"(?m)^[\t >*+\-]*(?:#{1,6}[ \t]*\S|(?:第[ \t]*[0-9一二三四五六七八九十百零两]+[ \t]*[集章场幕节]"
                         r"|(?:EP|Ep|ep)[ \t]*\d+)(?:[ \t:：【\[（(·\-—|*#]|$))")
_TABLE_ROW = re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*$")
# 先去掉引号里的台词再看口吻；只认对用户或流程说话的用语，“启动、保存、确认”在故事里也常见，不单独算。
_QUOTED = re.compile(r"“[^”\n]*”|「[^」\n]*」|\"[^\"\n]*\"|《[^》\n]*》")
_WORK_VOICE = re.compile(r"[我你您]|请(?:确认|选择|回复|告知|审阅|查看|直接|指示)|[？?]|已(?:启动|派发|开始)|待.{0,20}(?:返回|完成|回传)"
                         r"|稍后|接下来|以上|本次|本轮|回执|核验|稿件|正文|保存接口|已保存|重新保存|修订|返修|定稿")
# 分析稿本身可以没有结构，只拦“已启动、正在分析、待结果返回后”这类进度播报。
_PROGRESS = re.compile(r"已(?:启动|派发|开始)|正在(?:并行|核对|分析|梳理|整理|处理|读取|撰写|生成|写)"
                       r"|待.{0,20}(?:返回|完成|回传)后|(?:结果|分析)(?:返回|完成|回传)后|稍后")
# 截断、被内容过滤或异常中止的响应绝不能作为可承接的完整稿件写入待保存缓存。
_INCOMPLETE_FINISH_REASONS = frozenset({
    "length", "max_tokens", "cancelled", "interrupted", "abort",
    "error", "agent_error", "failed", "content_filter", "incomplete",
})
_NAMED_UNIT_RANGE = re.compile(
    r"第\s*([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})\s*"
    r"(?:([集章回])(?:\s*[—–\-~至到]\s*第?\s*([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})\s*\2)?|"
    r"[—–\-~至到]\s*第?\s*([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})\s*([集章回]))"
)
_NAMED_EP_CODE = re.compile(r"(?i)\bEP\s*(\d{1,4})(?:\s*[—–\-~]\s*(?:EP\s*)?(\d{1,4}))?\b")
_CANDIDATE_HEADING_UNIT = re.compile(
    r"(?m)^[\t ]*(?:(?:[-+*]|\d+[.)、])\s+)?[\t >*+\-#【]*(?:《[^》\n]+》[ \t]*)?(?:"
    r"第[ \t]*([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})[ \t]*([集章回])"
    r"(?:(?:分集大纲|分章大纲|大纲|章纲|细纲|卷纲|总纲|提纲|集纲|正文|剧本|梗概)(?=[ \t*#：:·—\-（(《【】]|$)|(?=[ \t*#：:·—\-（(《【】]|$))"
    r"|(?:EP|Ep|ep)[ \t]*(\d{1,4})(?=[ \t*#：:·—\-（(《【】]|$))"
    r"([^\n]*)$"
)
_INLINE_HEADING_SEP = re.compile(r"^[\t *#】]*(?:[^\n：:—\-]{0,24})?(?:[：:]|—{1,2}|-{1,2})[\t ]*(.+)$")
# 仅在整段正文完全由状态/进度占位句构成时拦截（fullmatch），绝不对真实叙事正文中的任意子串（如“我正在整理亡父留下的旧信”）误判。
_SECTION_STATUS_PLACEHOLDER = re.compile(
    r"^(?:(?:本集|该集|本章|该章|第[0-9〇零一二三四五六七八九十百千两]+[集章回])?"
    r"(?:正文|大纲|细纲|剧本|稿件|初稿|内容|部分)?"
    r"(?:已经?|暂未|尚未|正在|待|稍后|接下来|随后|待会|先)"
    r"(?:核对|核验|完成|保存|提交|启动|派发|跳过|略过|整理|生成|撰写|补齐|补充|完善|修改|继续|发送|写出|给出|写|等待|回传|返回)"
    r"(?:完整(?:内容|正文|稿件)|正文|内容|稿件|完成|完毕|通过|中|保存|提交|补齐|补充|继续)?)"
    r"(?:[，,、；; ]*(?:并|且|再|先|稍后|接下来|随后|待会|暂未|尚未|正在|待|已经?)?"
    r"(?:核对|核验|完成|保存|提交|补齐|补充|完善|继续|发送|写出|给出|生成|撰写|修改|处理|等待|回传|返回)"
    r"(?:完整(?:内容|正文|稿件)|正文|内容|稿件|完成|完毕|通过|保存|提交)?)*"
    r"[。！!….\s]*$"
)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _commentary(message) -> list[str]:
    """codex_responses 在工具调用前写给用户的 commentary 正文（宿主作为中途消息实时显示）。"""
    items = message.get("codex_message_items") if isinstance(message, dict) else getattr(message, "codex_message_items", None)
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            return []
    parts = []
    for item in items if isinstance(items, list) else ():
        if (not isinstance(item, dict) or item.get("type") != "message"
                or not isinstance(item.get("phase"), str) or item["phase"].strip().lower() != "commentary"):
            continue
        text = "".join(part["text"] for part in item.get("content") or ()
                       if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str))
        if text.strip():
            parts.append(text)
    return parts


def _is_incomplete_finish(finish_reason, assistant_message, response) -> bool:
    """判断本次模型响应是否因截断、过滤或错误而未正常结束。"""
    candidates = [finish_reason]
    if isinstance(assistant_message, dict):
        candidates.append(assistant_message.get("finish_reason"))
    elif assistant_message is not None:
        candidates.append(getattr(assistant_message, "finish_reason", None))
    if isinstance(response, dict):
        candidates.append(response.get("finish_reason"))
        if str(response.get("status") or "").strip().lower() == "incomplete":
            return True
    for value in candidates:
        if isinstance(value, str) and value.strip().lower() in _INCOMPLETE_FINISH_REASONS:
            return True
    return False


_NAMED_UNIT_LIST = re.compile(
    r"第\s*([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})"
    r"(?:\s*[、，,和及与]\s*第?\s*(?:[0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8}))+\s*([集章回])"
)
_ENUM_NUM_TOKEN = re.compile(r"([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})")


def _named_unit_numbers(name: str | None) -> set[tuple[str, int]]:
    """提取目标稿件名称或用户指令中明确指定的集/章/回编号集合（含范围与顿号枚举，如“第2、3集”）。"""
    if not isinstance(name, str) or not name.strip():
        return set()
    from .requirement_checks import _number
    units: set[tuple[str, int]] = set()
    for match in _NAMED_UNIT_RANGE.finditer(name):
        start_num = _number(match[1])
        unit = match[2] or match[5]
        end_raw = match[3] or match[4]
        end_num = _number(end_raw) if end_raw else start_num
        if start_num is None or end_num is None or not unit:
            continue
        low, high = (start_num, end_num) if start_num <= end_num else (end_num, start_num)
        if high - low <= 200:
            for n in range(low, high + 1):
                units.add((unit, n))
        else:
            units.add((unit, low))
            units.add((unit, high))
    for match in _NAMED_UNIT_LIST.finditer(name):
        unit = match[2]
        if not unit:
            continue
        body = match[0][:-len(unit)]
        for tok in _ENUM_NUM_TOKEN.findall(body):
            n = _number(tok)
            if n is not None:
                units.add((unit, n))
    for match in _NAMED_EP_CODE.finditer(name):
        start_num = int(match[1])
        end_num = int(match[2]) if match[2] else start_num
        low, high = (start_num, end_num) if start_num <= end_num else (end_num, start_num)
        if high - low <= 200:
            for n in range(low, high + 1):
                units.add(("集", n))
    return units


_CLAUSE_SPLIT = re.compile(r"[。！？!?；;\n]+")
_EPISODE_MARKER_LINE = re.compile(
    r"^[\t ]*(?:(?:[-+*]|\d+[.)、])\s+)?[\t >*+\-#【]*(?:《[^》\n]+》[ \t]*)?"
    r"第[ \t]*(?:[0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})[ \t]*集"
    r"(?:[\t ]*[*#】]+)?"
)


def _is_section_status_placeholder(text: str) -> bool:
    """逐句判定：仅当整段正文（含句号/分号/换行分隔的每一非空分句）完全由状态/进度占位句构成时返回 True。"""
    compact = _compact(text)
    if len(compact) >= 80:
        return False
    clauses = [_compact(part) for part in _CLAUSE_SPLIT.split(text) if _compact(part)]
    return bool(clauses) and all(_SECTION_STATUS_PLACEHOLDER.fullmatch(clause) for clause in clauses)


def _episode_row_inline_tail(row_text: str) -> str:
    """提取 _episodes 命中标题行在“第X集”之后的同行尾段，供无句末标点且不超过 40 字的单行大纲走冒号/破折号正文判定。"""
    from .manuscript_text import visible_manuscript

    visible, _ = visible_manuscript(str(row_text or "").replace("\r\n", "\n").replace("\r", "\n"))
    first_line = visible.lstrip().splitlines()[0] if visible.strip() else ""
    matched = _EPISODE_MARKER_LINE.match(first_line)
    return first_line[matched.end():] if matched else ""


def _has_real_section_body(body: str, tail: str = "") -> bool:
    """判断某个集/章标题下是否确有实际正文（排除空壳与纯进度占位句，不误伤真实叙事正文）。"""
    cleaned_body = body.strip()
    if cleaned_body:
        return len(_compact(cleaned_body)) >= 20 and not _is_section_status_placeholder(cleaned_body)
    # 兼容单行分集大纲（如“- **第1集**：三年前林晚被陷害入狱，出狱后拿到账本追查真相。”）
    if tail:
        sep = _INLINE_HEADING_SEP.match(tail)
        if sep:
            inline = sep[1].strip()
            return len(_compact(inline)) >= 20 and not _is_section_status_placeholder(inline)
    return False


def _candidate_heading_units(text: str, *, first_line_only: bool = False) -> set[tuple[str, int]] | None:
    """与保存侧 agent_documents._name_for_episodes 复用同一套 _episodes 解析口径；若任一标题缺少真实正文返回 None 以整份拒接。"""
    if not isinstance(text, str) or not text.strip():
        return set()
    from .manuscript_text import visible_manuscript
    from .requirement_checks import _episodes, _number

    visible, _ = visible_manuscript(text.replace("\r\n", "\n").replace("\r", "\n"))
    source = visible.lstrip()
    units: set[tuple[str, int]] = set()
    if not first_line_only:
        # 先按保存侧同一套 _episodes 核验全部“集”标题（涵盖有序列表“2. 第2集”、HTML 包装等），消除任何口径分歧。
        for row in _episodes(text):
            ep_num = row.get("episode_number")
            if not isinstance(ep_num, int):
                continue
            if not _has_real_section_body(row.get("body") or "", _episode_row_inline_tail(row.get("text") or "")):
                return None
            units.add(("集", ep_num))
    matches = list(_CANDIDATE_HEADING_UNIT.finditer(source))
    if first_line_only:
        if not matches or matches[0].start() != 0:
            return set()
        matches = [matches[0]]
    for idx, match in enumerate(matches):
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(source)
        section_body = source[match.end():next_start]
        if match[3]:
            unit_key = ("集", int(match[3]))
        else:
            num = _number(match[1])
            if num is None or not match[2]:
                continue
            unit_key = (match[2], num)
        if not first_line_only and unit_key in units:
            continue
        if not _has_real_section_body(section_body, match[4] or ""):
            return None
        units.add(unit_key)
    return units


def _extract_book_titles(text: str | None, *, head_only: bool = False) -> set[str]:
    if not isinstance(text, str) or not text.strip():
        return set()
    sample = text[:240] if head_only else text
    return {m.group(1).strip() for m in _BOOK_TITLE_RE.finditer(sample) if m.group(1).strip()}


def _heading_book_titles(text: str | None) -> set[str]:
    """仅从正文首行纯标题中提取作品名，绝不将故事首句中提及的其他《书名》误判为作品名。"""
    if not isinstance(text, str) or not text.strip():
        return set()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not first:
        return set()
    is_heading = (
        first.startswith("#")
        or (len(_compact(first)) <= 48 and not re.search(r"[。！？!?]", first))
    )
    if not is_heading:
        return set()
    return _extract_book_titles(first)


def _books_compatible(name: str | None, candidate: str, *, expected_books: set[str] | None = None,
                      raw_candidate: str = "") -> bool:
    """核对目标稿件名与正文标题区/本轮用户指定作品名是否一致，避免把甲书存成乙书，也不误伤剧情内引用书名。"""
    target_books = _extract_book_titles(name)
    if not target_books:
        return True
    expected = {b.strip() for b in (expected_books or ()) if isinstance(b, str) and b.strip()}
    if expected and not (target_books & expected):
        return False
    cand_books = _heading_book_titles(candidate) or _heading_book_titles(raw_candidate)
    if not cand_books:
        return True
    return bool(target_books & cand_books)


def _is_save_transition_note(raw_reply: str, *, target_name: str | None = None) -> bool:
    """严格判定当跳文本是否为纯保存过渡语（如“好的，现在为您保存第1集细纲。”），绝不放行改写剧情或跨书名语句。"""
    stripped = (raw_reply or "").strip()
    if not stripped or "\n" in stripped or len(_compact(stripped)) > 56:
        return False
    if re.search(r"改为|改成|换成|另换|重命名为", stripped):
        return False
    if not _SAVE_TRANSITION_NOTE.fullmatch(stripped):
        return False
    note_books = _extract_book_titles(stripped)
    target_books = _extract_book_titles(target_name)
    if note_books and target_books and not (note_books & target_books):
        return False
    return True


def _target_matches(name: str | None, candidate: str, *, episode_outline: bool = False,
                    expected_books: set[str] | None = None, raw_candidate: str = "") -> bool:
    """校验待承接正文是否与本次目标稿件名（含书名与集/章号范围）严格一致，避免错集、缺章或甲书存成乙书。"""
    if not _books_compatible(name, candidate, expected_books=expected_books, raw_candidate=raw_candidate):
        return False
    if episode_outline:
        if not isinstance(name, str) or not name.strip():
            return False
        cand_units = _candidate_heading_units(candidate, first_line_only=True)
        if not cand_units:
            return False
        target_units = _named_unit_numbers(name)
        return (cand_units == target_units) if target_units else True
    cand_units = _candidate_heading_units(candidate)
    if cand_units is None:
        return False
    target_units = _named_unit_numbers(name)
    if not target_units:
        return True
    if not cand_units:
        return False
    return cand_units == target_units


def _was_persisted(data) -> bool:
    """仅确认本次提交的正文真实写入库时返回 True；保留旧稿回执（retained=True / saved=False）不算本次入库。"""
    if not isinstance(data, dict):
        return False
    if data.get("retained") is True or data.get("saved") is False:
        return False
    if not (isinstance(data.get("document"), dict) and data["document"].get("id")):
        return False
    return data.get("saved") is True or data.get("ok") is True


def _history_shows_truncation_recovery(conversation_history) -> bool:
    """检查当前轮次最近一次回复是否处于截断续写恢复态；一旦其后已有正常完成的 assistant 回复即止步。"""
    if not isinstance(conversation_history, list):
        return False
    for msg in reversed(conversation_history):
        if not isinstance(msg, dict):
            continue
        if msg.get("_length_continuation_nudge") or msg.get("_length_continuation_fragment"):
            return True
        role = msg.get("role")
        if role == "assistant":
            reason = str(msg.get("finish_reason") or "").strip().lower()
            if reason in _INCOMPLETE_FINISH_REASONS:
                return True
            # 截断恢复之后已经产生了一条完整结束的 assistant 回复，不再被更早的续写提示误伤。
            break
        elif role == "user":
            # 遇到非系统续写提示的真实用户输入即止步，只检查当前轮次尾部。
            break
    return False


def _bounded_put(store: dict, key, value, limit: int = 512, *, protected: dict | set | None = None) -> None:
    store.pop(key, None)
    store[key] = value
    if len(store) <= limit:
        return
    for candidate in list(store):
        if candidate == key or (protected and candidate in protected):
            continue
        store.pop(candidate, None)
        if len(store) <= limit:
            break


def _protected_cache_keys() -> set[tuple[str, str]]:
    """保护仍在工具执行或持有未保存/已核验稿件的会话键不被 LRU 逐出。"""
    return set(_ACTIVE_EVIDENCE) | set(_UNSAVED_REPLY) | set(_CHECKED)


def _lineage_keys(session_id: str) -> list[tuple[str, str]]:
    """按当前会话到祖先的顺序生成缓存键，使上下文压缩轮换 session_id 后不丢失待承接正文与核验稿。"""
    home = hermes_home_key()
    direct = (home, session_id)
    if not session_id:
        return [direct]
    try:
        from .creative_scope import lineage
        chain = lineage(session_id)
    except Exception:
        return [direct]
    if len(chain) <= 1:
        return [direct]
    keys = [direct]
    for ancestor in reversed(chain[:-1]):
        if ancestor and ancestor != session_id:
            keys.append((home, ancestor))
    return keys


def _get_in_lineage(store: dict, session_id: str, *, pop: bool = False):
    """在 _LOCK 保护下先查当前 session_id，未命中时再沿压缩祖先链查找。"""
    home = hermes_home_key()
    direct = (home, session_id)
    if direct in store:
        return store.pop(direct) if pop else store[direct]
    for k in _lineage_keys(session_id)[1:]:
        if k in store:
            return store.pop(k) if pop else store[k]
    return None


def pre_api_request(
    *, session_id="", api_request_id="", turn_id="", conversation_history=None,
    truncated_tool_call_retries=0, **_kwargs,
):
    """消费上一跳正常完成令牌；区分纯传输重试与工具参数截断重试，截断重试或令牌缺失时立即作废旧待承接正文与核验稿。"""
    if not session_id:
        return
    key = (hermes_home_key(), session_id)
    req_str = str(api_request_id or "")
    try:
        trunc_retry = int(truncated_tool_call_retries or 0)
    except (TypeError, ValueError):
        trunc_retry = 0
    truncated_tail = _history_shows_truncation_recovery(conversation_history)
    lkeys = _lineage_keys(session_id)
    with _LOCK:
        prev = _ACTIVE_PRE_API_REQ.get(key)
        # 仅在同一 api_request_id 且工具截断重试计数未增加时视为纯传输重试（幂等）；
        # 若同请求因工具参数截断进入重试（trunc_retry 增加），绝不能早退，须立即作废旧稿与核验凭据。
        truncation_reentry = bool(
            req_str and isinstance(prev, tuple) and prev[0] == req_str and trunc_retry > prev[1]
        )
        if req_str and not truncation_reentry and prev == (req_str, trunc_retry) and not truncated_tail:
            return
        if req_str:
            _bounded_put(
                _ACTIVE_PRE_API_REQ, key, (req_str, trunc_retry),
                limit=2048, protected=_protected_cache_keys(),
            )
        # fail-closed：仅当上一跳确实走完非截断 post_api_request 并授予了完成令牌时，才允许保留待承接正文/核验稿。
        clean_prev = False
        for lk in lkeys:
            if _CLEAN_AFTER_REQUEST.pop(lk, None) is not None:
                clean_prev = True
                break
        if truncation_reentry or (not clean_prev) or truncated_tail:
            for lk in lkeys:
                _UNSAVED_REPLY.pop(lk, None)
                _CHECKED.pop(lk, None)
                _LATEST.pop(lk, None)
                _RESPONSE_HAS_TEXT.pop(lk, None)


def on_session_end(*, session_id="", **_kwargs):
    """轮次结束时核对上一跳是否正常落位 post_api_request；未正常收尾则作废待承接正文与核验稿，正常收尾保留完成令牌供下轮显式授权保存。"""
    if not session_id:
        return
    key = (hermes_home_key(), session_id)
    with _LOCK:
        _ACTIVE_PRE_API_REQ.pop(key, None)
        if key not in _CLEAN_AFTER_REQUEST:
            _UNSAVED_REPLY.pop(key, None)
            _CHECKED.pop(key, None)
            _LATEST.pop(key, None)
            _RESPONSE_HAS_TEXT.pop(key, None)
        _NOT_STREAMED_TURNS.pop(key, None)


def _response_evidence(session_id: str, api_request_id: str = "", turn_id: str = "") -> tuple[bool, bool] | None:
    """查询当跳响应证据：(has_text, is_clean)；标识缺失或不匹配返回 None（fail-closed）。"""
    if not api_request_id and not turn_id:
        return None
    key = (hermes_home_key(), session_id)
    with _LOCK:
        entry = _RESPONSE_HAS_TEXT.get(key)
    if not entry:
        return None
    rec_req, rec_turn, has_text, is_clean = entry
    if api_request_id:
        if not rec_req or rec_req != api_request_id:
            return None
        if turn_id and rec_turn and rec_turn != turn_id:
            return None
    else:
        if not rec_turn or rec_turn != turn_id:
            return None
    return has_text, is_clean


def _response_is_confirmed_empty(session_id: str, api_request_id: str = "", turn_id: str = "") -> bool:
    """仅当至少提供一个非空标识（api_request_id 或 turn_id）且明确命中该响应“正常结束且无文本输出”记录时才返回 True；其余一律 fail-closed 返回 False。"""
    ev = _response_evidence(session_id, api_request_id, turn_id)
    return bool(ev is not None and (not ev[0]) and ev[1])


def _response_is_confirmed_clean(session_id: str, api_request_id: str = "", turn_id: str = "") -> bool:
    """核验当跳响应是否正常完成（非截断/异常结束）；若存在本跳异常证据则返回 False。"""
    ev = _response_evidence(session_id, api_request_id, turn_id)
    return ev is not None and ev[1]


def post_api_request(*, session_id="", assistant_message=None, api_request_id="", turn_id="",
                     finish_reason="", response=None, **_kwargs):
    """每次响应都覆盖记录，没写正文就记空，旧回复不会留到下一次保存；截断响应沿压缩谱系作废同轮待保存与核验缓存。"""
    if not session_id:
        return
    content = _text(assistant_message.get("content") if isinstance(assistant_message, dict)
                    else getattr(assistant_message, "content", None))
    parts = _commentary(assistant_message)
    if content.strip() and content.strip() not in {part.strip() for part in parts}:
        parts.append(content)
    combined = "\n\n".join(parts)
    key = (hermes_home_key(), session_id)
    req_str = str(api_request_id or "")
    turn_str = str(turn_id or "")
    incomplete = _is_incomplete_finish(finish_reason, assistant_message, response)
    cleaned = _manuscript_text(combined)
    is_manuscript = (not incomplete) and len(cleaned) >= 40 and not work_note(None, cleaned)
    digest = _text_digest(cleaned) if is_manuscript else ""
    lkeys = _lineage_keys(session_id)
    with _LOCK:
        seq = _next_seq()
        reply = _Reply(req_str, turn_str, combined, seq, digest)
        _ACTIVE_PRE_API_REQ.pop(key, None)
        _LATEST[key] = reply
        _bounded_put(_RESPONSE_HAS_TEXT, key, (req_str, turn_str, bool(combined.strip()), not incomplete),
                     limit=2048, protected=_protected_cache_keys())
        if incomplete:
            # 截断/异常结束必须沿已验证压缩谱系清空同轮旧证据，防止子会话读取父会话旧完整稿误催存。
            for lk in lkeys:
                _CLEAN_AFTER_REQUEST.pop(lk, None)
                prev_unsaved = _UNSAVED_REPLY.get(lk)
                if prev_unsaved is not None and (not turn_str or prev_unsaved.turn_id == turn_str):
                    _UNSAVED_REPLY.pop(lk, None)
                prev_checked = _CHECKED.get(lk)
                if prev_checked is not None and (not turn_str or prev_checked.get("turn_id") == turn_str):
                    _CHECKED.pop(lk, None)
                if lk != key:
                    prev_latest = _LATEST.get(lk)
                    if prev_latest is not None and (not turn_str or prev_latest.turn_id == turn_str):
                        _LATEST.pop(lk, None)
        else:
            if is_manuscript:
                _bounded_put(_UNSAVED_REPLY, key, reply, protected=_ACTIVE_EVIDENCE)
                # 同轮展示新版本正文后，旧版本核验稿自动作废，杜绝“旧核验稿覆盖刚展示新版”写入 Word。
                for lk in lkeys:
                    prev_checked = _CHECKED.get(lk)
                    if (prev_checked is not None
                            and (not turn_str or prev_checked.get("turn_id") == turn_str)
                            and prev_checked.get("digest") != digest):
                        _CHECKED.pop(lk, None)
            _bounded_put(_CLEAN_AFTER_REQUEST, key, req_str or turn_str or "ok",
                         limit=2048, protected=_protected_cache_keys())


def _claim_historical(session_id: str, verified_turn_key: str, match: dict) -> tuple[str, str, str, str, str] | None:
    """使用已验证的本轮标识原子占位历史原稿；无有效轮次键、已在保存中或已真实入库时均返回 None 拒绝重复写入。"""
    if not verified_turn_key:
        return None
    claim_key = (
        hermes_home_key(),
        session_id,
        str(verified_turn_key),
        str(match.get("source_msg_id") or ""),
        str(match.get("digest") or ""),
    )
    with _LOCK:
        if claim_key in _HISTORICAL_INFLIGHT or claim_key in _HISTORICAL_CONSUMED:
            return None
        _HISTORICAL_INFLIGHT.add(claim_key)
    return claim_key


def _finish_historical(claim_key: tuple[str, str, str, str, str] | None, persisted: bool) -> None:
    if claim_key is None:
        return
    with _LOCK:
        _HISTORICAL_INFLIGHT.discard(claim_key)
        if persisted:
            _bounded_put(_HISTORICAL_CONSUMED, claim_key, True, limit=1024)


def _unsaved_reply_text(session_id: str, turn_id: str, *, novel: bool = False, kind: str | None = None,
                        target_name: str | None = None, allow_historical: bool = False,
                        provided_content: str | None = None, expected_books: set[str] | None = None) -> tuple[str, dict | None, str, str]:
    """取出同轮刚完整展示给用户且匹配目标稿件的待保存正文；跨轮统一经由 resolve_historical_save 校验，返回 (text, match, mode, turn_key)。"""
    unsaved = pending_unsaved_reply_info(session_id, turn_id) if turn_id else None
    if unsaved and unsaved.text:
        candidate = _extract_manuscript(unsaved.text, novel=novel)
        if (len(candidate) >= 40 and not work_note(kind, candidate)
                and _target_matches(target_name, candidate, expected_books=expected_books, raw_candidate=unsaved.text)):
            return candidate, None, "same_turn", ""
    if allow_historical:
        from .delivery_authorization import resolve_historical_save
        resolved = resolve_historical_save(
            session_id,
            target_name=target_name,
            target_kind=kind,
            novel=novel,
            provided_content=provided_content,
            call_turn_id=turn_id,
        )
        match = resolved["match"]
        if match:
            return match["content"], match, resolved["mode"], resolved["turn_key"]
        return "", None, resolved["mode"], resolved["turn_key"]
    return "", None, "unknown", ""


def _extract_manuscript(text: str, *, novel: bool = False) -> str:
    if novel:
        from .agent_delivery import novel_chapter_body
        return novel_chapter_body(re.sub(r"(?s)<think>.*?</think>", "", text))
    return _manuscript_text(text)


def _same_response(reply: _Reply, api_request_id: str, turn_id: str) -> bool:
    # 双方均带 turn_id 且冲突时绝不凭 api_request_id 相等跳过轮次校验。
    if reply.turn_id and turn_id and reply.turn_id != turn_id:
        return False
    if reply.api_request_id and api_request_id:
        return reply.api_request_id == api_request_id
    if reply.turn_id and turn_id:
        return reply.turn_id == turn_id
    return True


def _reply_info(session_id: str, api_request_id: str = "", turn_id: str = "", *, consume: bool) -> _Reply | None:
    with _LOCK:
        key = (hermes_home_key(), session_id)
        existing = _LATEST.get(key)
        if existing is None or not _same_response(existing, api_request_id, turn_id):
            return None
        return _LATEST.pop(key, None) if consume else existing


def _reply_text(session_id: str, api_request_id: str = "", turn_id: str = "", *, consume: bool) -> str:
    reply = _reply_info(session_id, api_request_id, turn_id, consume=consume)
    return reply.text if reply is not None else ""


def manuscript(session_id: str, api_request_id: str = "", turn_id: str = "", *, novel=False) -> str:
    """取出发出本次工具调用的那次响应中的稿件正文并清空；不是同一次响应就不用。"""
    text = _reply_text(session_id, api_request_id, turn_id, consume=True)
    if novel:
        from .agent_delivery import novel_chapter_body
        return novel_chapter_body(re.sub(r"(?s)<think>.*?</think>", "", text))
    return _manuscript_text(text)


def _manuscript_text(text):
    from .agent_delivery import _clean
    text = _clean(re.sub(r"(?s)<think>.*?</think>", "", text))  # _clean 先把粘在进度说明后的标题拆到新行
    lines = text.splitlines()
    while lines and (not lines[0].strip() or _PREAMBLE.match(lines[0])):
        lines = lines[1:]
    return "\n".join(lines).strip()


_USER_KINDS = {"script", "outline", "novel", "analysis"}
# 按 agent_documents._save 默认值归一化，所有非 internal 的用户稿件（含 document 与省略 kind）均纳入统一写库授权。
_AUTH_USER_KINDS = _USER_KINDS | {"document"}
_NOT_STREAMED = ("用户稿件要先在回复正文区从标题开始完整写出，让用户实时看到生成过程（不要把正文写进工具参数）；"
                 "写出完整正文后再调用 drama_agent_document(action=\"save\", kind=…, name=…, from_reply=true) 保存。")
_DUPLICATE_NOTE = "正文已在回复中写出，下次保存直接传 from_reply=true，不要在 content 里再写一遍（重复生成会让用户多等）。"


def _record_not_streamed_block(session_id: str, turn_id: str) -> None:
    if not session_id or not turn_id:
        return
    with _LOCK:
        _bounded_put(_NOT_STREAMED_TURNS, (hermes_home_key(), session_id), str(turn_id), limit=512)


def had_not_streamed_block(session_id: str, turn_id: str) -> bool:
    """判断本轮是否曾因“先调存稿再写正文”被拦截（仅作辅助重试线索，不授予保存权限）。"""
    if not session_id or not turn_id:
        return False
    with _LOCK:
        recorded = _get_in_lineage(_NOT_STREAMED_TURNS, session_id)
    return bool(recorded and recorded == str(turn_id))


def pending_unsaved_reply_info(session_id: str, turn_id: str) -> _Reply | None:
    """返回本轮刚正常输出给用户且最新响应确认洁净的待承接正文记录；跨轮、截断或已保存后返回 None。"""
    if not session_id or not turn_id:
        return None
    turn_str = str(turn_id)
    key = (hermes_home_key(), session_id)
    with _LOCK:
        latest_ev = _RESPONSE_HAS_TEXT.get(key)
        # 若当前会话最新响应明确标记为截断/异常结束，立即 fail-closed 拒绝回查祖先旧证据。
        if latest_ev is not None:
            _rec_req, rec_turn, _has_text, is_clean = latest_ev
            if not is_clean:
                return None
            if rec_turn and rec_turn != turn_str:
                return None
        unsaved = _get_in_lineage(_UNSAVED_REPLY, session_id)
    if unsaved and unsaved.text and unsaved.turn_id == turn_str:
        return unsaved
    return None


def pending_unsaved_reply(session_id: str, turn_id: str) -> str:
    """返回本轮刚正常输出给用户、尚未保存的待承接正文原文；跨轮、截断或已保存后返回空串。"""
    info = pending_unsaved_reply_info(session_id, turn_id)
    return info.text if info is not None else ""


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def work_note(kind, text) -> bool:
    """这段回复是说明、提问或进度播报，而不是要保存的稿件。剧本必须有结构；分析稿只拦进度播报。"""
    from .requirement_checks import script_like
    if (len(_compact(text)) >= _NOTE_LIMIT or _TITLE_LINE.search(text) or _TABLE_ROW.search(text)
            or script_like(text)):
        return False
    if kind == "script":
        return True
    # “本次压缩为百字梗概。”后面跟着梗概正文时，第一段是开场说明，看其余段落。
    paragraphs = [part for part in re.split(r"\n\s*\n", _QUOTED.sub("", text)) if part.strip()]
    body = "\n".join(paragraphs[1:] if len(paragraphs) > 1 else paragraphs)
    return bool((_PROGRESS if kind == "analysis" else _WORK_VOICE).search(body))


def _creative(session_id) -> bool:
    from agent.delegation_context import is_delegated_child_context
    from .capability_selection import creative_session
    return not is_delegated_child_context() and creative_session(session_id)


def _is_novel_v12(kind, session_id):
    from .agent_profiles import active_agent
    return kind == "novel" and active_agent(session_id) == "novel-1-2"


def _novel12_write_guard(session_id: str, auth: dict | None, args: dict, content: str) -> str | None:
    """小说 V1.2 写入端兜底守卫：禁止把单集细纲降级为普通大纲绕过校验、禁止保存越界集号，并校验用户指定的逐章摘要范围。"""
    if not session_id or not isinstance(auth, dict) or not auth.get("trusted"):
        return None
    from .agent_profiles import active_agent
    if active_agent(session_id) != "novel-1-2":
        return None
    from . import requirement_control
    from .document_evidence import EPISODE_OUTLINE_LENGTH, episode_outline_from_reply
    intent = requirement_control._resolve_novel12_delivery_intent(auth)
    if not intent:
        return None
    delivery_type = intent["delivery_type"]
    kind = args.get("kind") if isinstance(args.get("kind"), str) and args.get("kind").strip() else "document"

    if delivery_type == "episode_outline" and not intent.get("author_hand_edited"):
        if kind == "outline" and args.get(EPISODE_OUTLINE_LENGTH) is not True:
            return json.dumps({
                "ok": False, "saved": False,
                "blocked_reason": "episode_outline_scope",
                "block_detail": "episode_outline_downgrade",
                "error": "本轮要求交付单集细纲，不能省略 episode_outline_length=true 按普通大纲保存，也不能混写多集或绕过 450–600 汉字校验。",
                "required_user_action": "单集细纲必须逐集独立核验字数后再单集保存，不能合并或跳过字数校验。",
                "retryable": True, "tool": _TOOL,
            }, ensure_ascii=False)
        req_eps = intent.get("requested_episodes")
        min_ep = intent.get("min_episode")
        if (req_eps or min_ep is not None) and args.get(EPISODE_OUTLINE_LENGTH) is True:
            ep_body = episode_outline_from_reply(content) or content
            ep_units = _candidate_heading_units(ep_body, first_line_only=True) or set()
            ep_num = next((n for u, n in ep_units if u == "集"), None)
            out_of_range = (
                (req_eps and (ep_num is None or ep_num not in req_eps))
                or (min_ep is not None and (ep_num is None or ep_num < min_ep))
            )
            if out_of_range:
                wanted = "、".join(f"第{n}集" for n in sorted(req_eps)) if req_eps else f"第{min_ep}集起"
                return json.dumps({
                    "ok": False, "saved": False,
                    "blocked_reason": "episode_outline_scope",
                    "block_detail": "target_mismatch",
                    "error": f"本轮用户要求交付的是 {wanted} 的单集细纲，当前待存内容不在请求集号范围内，未执行保存。",
                    "required_user_action": f"当前内容集号与本轮要求的 {wanted} 不符，未执行保存。",
                    "retryable": True, "tool": _TOOL,
                }, ensure_ascii=False)

    if delivery_type == "analysis" and intent.get("requested_chapters"):
        req_chs = intent["requested_chapters"]
        units = _candidate_heading_units(content)
        actual_chs = {n for u, n in (units or set()) if u == "章"}
        if units is None or not req_chs.issubset(actual_chs):
            missing = sorted(req_chs - actual_chs)
            miss_text = "、".join(f"第{n}章" for n in missing) if missing else "部分章节正文为空壳"
            return json.dumps({
                "ok": False, "saved": False,
                "blocked_reason": "manuscript_not_streamed",
                "block_detail": "incomplete_chapter_range",
                "error": f"本轮要求的逐章摘要范围未写全（缺少：{miss_text}），即使稿名未标范围也不能保存残缺摘要，请补齐全部章节后再保存。",
                "required_user_action": f"这份逐章摘要缺少 {miss_text}，暂未保存，补齐后再导出。",
                "retryable": True, "tool": _TOOL,
            }, ensure_ascii=False)
    return None


def _content_save(args, next_call, session_id, api_request_id="", turn_id="", *,
                  cross_hop_allowed: bool = True, auth: dict | None = None):
    """创作对话中直接用 content 保存用户稿件：正文已在本次或同轮未保存回复里流式写出则照常保存，否则仅在历史原稿校验通过后以权威历史正文落库。"""
    latest_info = _reply_info(session_id, api_request_id, turn_id, consume=False)
    latest = latest_info.text if latest_info is not None else ""
    probe = _compact(args["content"])
    same_turn_unsaved = ""
    unsaved_seq = None
    if turn_id and cross_hop_allowed:
        unsaved = pending_unsaved_reply_info(session_id, turn_id)
        if unsaved and unsaved.text:
            same_turn_unsaved = unsaved.text
            unsaved_seq = unsaved.seq
    streamed_latest = bool(probe and probe in _compact(latest))
    streamed_unsaved = bool(probe and same_turn_unsaved and probe in _compact(same_turn_unsaved))
    streamed = streamed_latest or streamed_unsaved
    hop_ev = _response_evidence(session_id, api_request_id, turn_id)
    hop_clean = (hop_ev is None) or hop_ev[1]
    expected_books = set((auth.get("directive") or {}).get("books") or ()) if isinstance(auth, dict) else set()
    historical_match = None
    claim_key = None
    if probe and not streamed and hop_clean and cross_hop_allowed:
        from .delivery_authorization import resolve_historical_save
        resolved = resolve_historical_save(
            session_id,
            target_name=args.get("name"),
            target_kind=args.get("kind"),
            novel=_is_novel_v12(args.get("kind"), session_id),
            provided_content=args["content"],
            call_turn_id=turn_id,
        )
        historical_match = resolved["match"]
        if historical_match is not None:
            claim_key = _claim_historical(session_id, resolved["turn_key"], historical_match)
            if claim_key is None:
                historical_match = None
    if not streamed and historical_match is None:
        _record_not_streamed_block(session_id, turn_id)
        err_json = json.dumps({"ok": False, "error": _NOT_STREAMED, "blocked_reason": "manuscript_not_streamed",
                               "block_detail": "not_streamed",
                               "required_user_action": "在回复中写出完整稿件后，用 from_reply=true 保存。", "retryable": True,
                               "tool": _TOOL}, ensure_ascii=False)
        _notify_save_failed(session_id, turn_id, err_json, reply_seq=latest_info.seq if latest_info else None)
        return err_json
    # 历史复用必须以已验证的历史权威正文入库，绝不把模型工具参数原文直接送进保存。
    save_content = historical_match["content"] if historical_match is not None else args["content"]
    if streamed_unsaved and not streamed_latest:
        if not _books_compatible(args.get("name"), save_content, expected_books=expected_books, raw_candidate=same_turn_unsaved):
            _finish_historical(claim_key, False)
            err_json = json.dumps({
                "ok": False, "saved": False, "blocked_reason": "manuscript_not_streamed",
                "block_detail": "target_mismatch",
                "error": "目标稿件名中的书名与本轮展示正文或用户指定作品不符，未执行保存。",
                "required_user_action": "目标稿件名与刚才展示的作品不符，未执行保存。",
                "retryable": True, "tool": _TOOL,
            }, ensure_ascii=False)
            _notify_save_failed(session_id, turn_id, err_json, reply_seq=unsaved_seq)
            return err_json
    guard_err = _novel12_write_guard(session_id, auth, args, save_content)
    if guard_err:
        _finish_historical(claim_key, False)
        _notify_save_failed(session_id, turn_id, guard_err, reply_seq=unsaved_seq if streamed_unsaved and not streamed_latest else (latest_info.seq if latest_info else None))
        return guard_err
    save_digest = _text_digest(_manuscript_text(save_content)) or _text_digest(save_content)
    is_novel = _is_novel_v12(args.get("kind"), session_id)
    # 若本跳仅输出纯保存过渡语并逐字传入同轮紧邻待存正文且目标一致，真实落库后同样打标保留前跳正文（阻断8）。
    preserve_transition_content = (
        streamed_unsaved and not streamed_latest and historical_match is None
        and hop_clean and bool(latest.strip())
        and _is_save_transition_note(latest, target_name=args.get("name"))
        and _text_digest(_extract_manuscript(args["content"], novel=is_novel))
            == _text_digest(_extract_manuscript(same_turn_unsaved, novel=is_novel))
        and _target_matches(args.get("name"), save_content, expected_books=expected_books, raw_candidate=same_turn_unsaved)
    )
    effective_seq = unsaved_seq if (streamed_unsaved and not streamed_latest) else (latest_info.seq if latest_info is not None else None)
    persisted = False
    try:
        result = next_call(_reply_arguments(args, session_id, save_content, turn_id))
        try:
            data = json.loads(result) if isinstance(result, str) else None
        except ValueError:
            data = None
        persisted = _was_persisted(data)
        if persisted:
            if preserve_transition_content and api_request_id:
                _mark_followup_preserved(session_id, api_request_id)
            _forget_checked(
                session_id, data, turn_id=turn_id,
                reply_seq=effective_seq,
                content_sha256=save_digest,
            )
            data["note"] = "已复用本对话中展示过的原稿保存，无需再次输出全文。" if historical_match is not None else _DUPLICATE_NOTE
            return json.dumps(data, ensure_ascii=False, indent=2)
        _notify_save_failed(session_id, turn_id, result, reply_seq=effective_seq)
        return result
    finally:
        _finish_historical(claim_key, persisted)


_SUBMIT_KINDS = {"core", "outline_batch", "script_batch"}
# 阶段提交按对应稿件类型判断说明文字；核心资料可以是无结构的短文本，只拦进度播报。
_SUBMIT_NOTE_KINDS = {"core": "analysis", "outline_batch": "outline", "script_batch": "script"}


def _submit_from_reply(args, next_call, session_id, api_request_id="", turn_id=""):
    """OA6.1 的阶段产物同样先在回复中写出，提交时把正文填入 data.content，其余字段保持模型给出的值。"""
    rest = {key: value for key, value in args.items() if key != "from_reply"}
    content = manuscript(session_id, api_request_id, turn_id) if args.get("kind") in _SUBMIT_KINDS else ""
    note_kind = _SUBMIT_NOTE_KINDS.get(args.get("kind"))
    if (len(content) < 20 or work_note(note_kind, content)) and args.get("kind") in _SUBMIT_KINDS:
        # 模型常先用稿件工具保存、再把同一份正文提交到 OA6.1 项目：沿已验证祖先链查找，正文与轮次须取自同一命中键；
        # 跨压缩祖先编号复用时必须两边 turn_id 均有效且严格相等，绝不跨轮或借空轮次串用旧稿。
        direct_key = (hermes_home_key(), session_id)
        lkeys = _lineage_keys(session_id)
        with _LOCK:
            content = ""
            for lk in lkeys:
                if lk in _USED:
                    used_turn = _USED_TURN.get(lk)
                    if lk == direct_key:
                        same_turn = not turn_id or not used_turn or used_turn == turn_id
                    else:
                        same_turn = bool(turn_id and used_turn and used_turn == turn_id)
                    if same_turn:
                        content = _USED.get(lk, "")
                    break
    if len(content) < 20 or work_note(note_kind, content):
        return next_call(rest)
    with _LOCK:
        _USED[(hermes_home_key(), session_id)] = content
        _USED_TURN[(hermes_home_key(), session_id)] = turn_id
    data = rest.get("data") if isinstance(rest.get("data"), dict) else {}
    return next_call({**rest, "data": {**data, "content": content}})


def _merge_continuation(session_id: str, content: str) -> tuple[str, str | None]:
    from .requirement_control import _current
    from .continuation_context import merge_unfinished_reply
    try:
        return merge_unfinished_reply((_current(session_id) or {}).get("contract", {}), content), None
    except ValueError as exc:
        return "", json.dumps({"ok": False, "error": str(exc), "blocked_reason": "continuation_scope",
            "required_user_action": "只续写当前集未完位置之后的正文，保留已经展示的前段。",
            "retryable": True, "tool": _TOOL}, ensure_ascii=False)


def tool_execution(tool_name, args, next_call, *, session_id="", api_request_id="", turn_id="", **_kwargs):
    if tool_name == "drama_submit" and isinstance(args, dict) and args.get("from_reply") is True:
        return _submit_from_reply(args, next_call, session_id, api_request_id, turn_id)
    if tool_name != _TOOL or not isinstance(args, dict):
        return next_call(args)
    active_key = (hermes_home_key(), session_id) if session_id else None
    if active_key is not None:
        with _LOCK:
            _ACTIVE_EVIDENCE[active_key] = _ACTIVE_EVIDENCE.get(active_key, 0) + 1
    try:
        return _tool_execution_document(args, next_call, session_id=session_id,
                                        api_request_id=api_request_id, turn_id=turn_id)
    finally:
        if active_key is not None:
            with _LOCK:
                remaining = _ACTIVE_EVIDENCE.get(active_key, 1) - 1
                if remaining > 0:
                    _ACTIVE_EVIDENCE[active_key] = remaining
                else:
                    _ACTIVE_EVIDENCE.pop(active_key, None)


def _mark_followup_preserved(session_id: str, api_request_id: str) -> None:
    if not session_id or not api_request_id:
        return
    try:
        from agent.message_metadata import mark_verify_followup_preserved
        mark_verify_followup_preserved(session_id, api_request_id)
    except Exception:
        pass


def _notify_save_failed(session_id: str, turn_id: str, result, *, reply_seq: int | None = None) -> None:
    if not session_id or not turn_id:
        return
    reason = ""
    try:
        data = json.loads(result) if isinstance(result, str) else (result if isinstance(result, dict) else None)
        if isinstance(data, dict):
            reason = str(data.get("blocked_reason") or data.get("error") or "")
    except Exception:
        reason = ""
    try:
        from . import requirement_control
        requirement_control.on_document_save_failed(session_id, turn_id=turn_id, reply_seq=reply_seq, reason=reason)
    except Exception:
        pass


def _episode_scope_payload(message: str, *, detail: str, user_action: str) -> str:
    from .document_evidence import episode_outline_scope_error
    payload = episode_outline_scope_error(message)
    payload["block_detail"] = detail
    payload["required_user_action"] = user_action
    return json.dumps(payload, ensure_ascii=False)


def _tool_execution_document(args, next_call, *, session_id="", api_request_id="", turn_id=""):
    from .document_evidence import EPISODE_OUTLINE_LENGTH, episode_outline_from_reply

    # 按 agent_documents._save 默认值归一化（省略 kind 时默认为 document），所有非 internal 用户稿件共用可信本轮授权，
    # 且严格早于读取/消费缓存、取核验稿与历史兜底。
    raw_kind = args.get("kind")
    normalized_kind = raw_kind.strip() if isinstance(raw_kind, str) and raw_kind.strip() else "document"
    is_user_save = (
        args.get("action") == "save"
        and (args.get(EPISODE_OUTLINE_LENGTH) is True or normalized_kind in _AUTH_USER_KINDS)
    )
    auth = None
    cross_hop_allowed = True
    expected_books: set[str] = set()
    if is_user_save and session_id and _creative(session_id):
        from .delivery_authorization import turn_write_authorization
        auth = turn_write_authorization(session_id, turn_id)
        if auth["has_state"]:
            if not auth["write_allowed"]:
                err_json = json.dumps({
                    "ok": False, "saved": False,
                    "blocked_reason": "episode_outline_scope" if args.get(EPISODE_OUTLINE_LENGTH) is True else "manuscript_not_streamed",
                    "block_detail": "turn_mismatch" if auth["reason"] == "turn_mismatch" else "save_not_authorized",
                    "error": f"本轮不允许写入或导出用户稿件（{auth['reason']}），请勿保存，直接按用户要求回复。",
                    "required_user_action": "当前保存请求与本轮会话状态不匹配，未执行保存。" if auth["reason"] == "turn_mismatch" else _NOT_AUTHORIZED_ACTION,
                    "retryable": False, "tool": _TOOL,
                }, ensure_ascii=False)
                _notify_save_failed(session_id, turn_id, err_json)
                return err_json
            if not auth["cross_hop_allowed"]:
                cross_hop_allowed = False
            expected_books = set((auth.get("directive") or {}).get("books") or ())

    if args.get(EPISODE_OUTLINE_LENGTH) is True:
        if args.get("action") != "save" and args.get("from_reply") is not True:
            return next_call(args)
        if args.get("action") != "save" or args.get("from_reply") is not True or "content" in args:
            err_json = _episode_scope_payload(
                "校验用完整 content，保存用本次回复的 from_reply=true。",
                detail="invalid_arguments",
                user_action="单集细纲保存参数格式不正确，请重试。",
            )
            _notify_save_failed(session_id, turn_id, err_json)
            return err_json
        # 显式单集保存只看当前流式回复（或明确无文本证据/纯保存过渡语时同轮完整展示且集号与书名严格匹配的待保存回复），绝不拿未展示的 check 草稿或他集顶替。
        rest = {key: value for key, value in args.items() if key != "from_reply"}
        outline_reply_info = _reply_info(session_id, api_request_id, turn_id, consume=True)
        raw_outline_reply = outline_reply_info.text if outline_reply_info is not None else ""
        outline_confirmed_empty = _response_is_confirmed_empty(session_id, api_request_id, turn_id)
        outline_confirmed_clean = _response_is_confirmed_clean(session_id, api_request_id, turn_id)
        content = episode_outline_from_reply(raw_outline_reply)
        raw_source_for_books = raw_outline_reply
        hop_transition_only = (
            bool(raw_outline_reply.strip()) and outline_confirmed_clean
            and _is_save_transition_note(raw_outline_reply, target_name=rest.get("name"))
        )
        hop_empty_outline = (not raw_outline_reply.strip()) and outline_confirmed_empty
        hop_has_no_manuscript = hop_empty_outline or hop_transition_only
        used_cross_hop = False
        used_reply_seq = outline_reply_info.seq if (content and outline_reply_info is not None) else None
        target_mismatch = False
        if not content and hop_has_no_manuscript and turn_id and cross_hop_allowed:
            unsaved = pending_unsaved_reply_info(session_id, turn_id)
            if unsaved and unsaved.text:
                cand = episode_outline_from_reply(unsaved.text)
                if cand:
                    if _target_matches(rest.get("name"), cand, episode_outline=True,
                                       expected_books=expected_books, raw_candidate=unsaved.text):
                        content = cand
                        raw_source_for_books = unsaved.text
                        used_cross_hop = True
                        used_reply_seq = unsaved.seq
                    else:
                        target_mismatch = True
        if not content and hop_has_no_manuscript:
            if target_mismatch:
                err_json = _episode_scope_payload(
                    "刚展示的单集细纲与目标稿件名（集号或书名）不符，未执行保存。请先完整写出对应目标集的单集细纲，再用匹配的稿件名保存。",
                    detail="target_mismatch",
                    user_action="刚才展示的单集细纲集号或书名与目标稿件名不一致，未执行保存。",
                )
            else:
                _record_not_streamed_block(session_id, turn_id)
                err_json = _episode_scope_payload(
                    "当前回复还没有写出这集单集细纲正文，无法保存。请先在回复正文区从“第X集 集名”开始完整写出这集细纲，再传 episode_outline_length=true 与 from_reply=true 保存。",
                    detail="not_streamed",
                    user_action="这次回复里还没有写出单集细纲正文，所以未执行保存。",
                )
            _notify_save_failed(session_id, turn_id, err_json, reply_seq=outline_reply_info.seq if outline_reply_info else None)
            return err_json
        if content and not _target_matches(rest.get("name"), content, episode_outline=True,
                                           expected_books=expected_books, raw_candidate=raw_source_for_books):
            err_json = _episode_scope_payload(
                "当前回复中的单集细纲集号或书名与目标稿件名不符，未执行保存，请核对稿件名后重试。",
                detail="target_mismatch",
                user_action="当前单集细纲的集号或书名与目标稿件名不一致，未执行保存。",
            )
            _notify_save_failed(session_id, turn_id, err_json, reply_seq=used_reply_seq)
            return err_json
        guard_err = _novel12_write_guard(session_id, auth, args, content)
        if guard_err:
            _notify_save_failed(session_id, turn_id, guard_err, reply_seq=used_reply_seq)
            return guard_err
        save_digest = _text_digest(_manuscript_text(content)) or _text_digest(content)
        result = _saved(
            session_id, next_call(_reply_arguments(rest, session_id, content, turn_id, merge=False)),
            turn_id=turn_id, reply_seq=used_reply_seq, content_sha256=save_digest,
            preserve_followup=(used_cross_hop and hop_transition_only), api_request_id=api_request_id,
        )
        return result

    if (args.get("from_reply") is not True and args.get("action") == "save" and normalized_kind in _USER_KINDS
            and isinstance(args.get("content"), str) and session_id and _creative(session_id)):
        return _content_save(args, next_call, session_id, api_request_id, turn_id,
                             cross_hop_allowed=cross_hop_allowed, auth=auth)
    if args.get("from_reply") is not True:
        return next_call(args)
    rest = {key: value for key, value in args.items() if key != "from_reply"}
    novel = _is_novel_v12(rest.get("kind"), session_id)
    reply_info = _reply_info(session_id, api_request_id, turn_id, consume=True) if args.get("action") in {"save", "check"} else None
    raw_reply = reply_info.text if reply_info is not None else ""
    confirmed_empty_response = (
        _response_is_confirmed_empty(session_id, api_request_id, turn_id)
        if args.get("action") in {"save", "check"} else False
    )
    content = _extract_manuscript(raw_reply, novel=novel) if raw_reply else ""
    inline_fallback_used = False
    continuation_checked = False
    historical_claim_key = None
    used_cross_hop = False
    used_transition_note = False
    used_reply_seq = reply_info.seq if (content and reply_info is not None) else None
    # 本跳写出的非工作说明文本（含短尾续写或跨集内容）先过续写守卫，避免短尾续写未拼接就被误判过短，也避免跨集内容被绕过。
    if content and not work_note(None, content):
        content, err = _merge_continuation(session_id, content)
        if err:
            _notify_save_failed(session_id, turn_id, err, reply_seq=used_reply_seq)
            return err
        continuation_checked = True
    if len(content) < 40 or work_note(rest.get("kind"), content):
        if args.get("action") == "save":
            # 必须拥有明确的无文本且正常结束证据（fail-closed）才视作空回复；过渡语仅认严格纯保存过渡句且无跨书名改写。
            hop_clean = _response_is_confirmed_clean(session_id, api_request_id, turn_id)
            hop_empty_response = (not raw_reply.strip()) and confirmed_empty_response
            hop_transition_only = (
                bool(raw_reply.strip()) and hop_clean
                and _is_save_transition_note(raw_reply, target_name=rest.get("name"))
            )
            can_reuse_prior = cross_hop_allowed and (hop_empty_response or hop_transition_only)
            # 先读取同轮待存展示稿与核验稿：严格按单调序号取最新展示版本，绝不用旧 _CHECKED 覆盖刚展示的新版正文！
            unsaved_info = pending_unsaved_reply_info(session_id, turn_id) if (can_reuse_prior and turn_id) else None
            checked = (
                take_checked(session_id, turn_id, rest.get("name"), consume=False,
                             latest_unsaved=unsaved_info, expected_books=expected_books)
                if can_reuse_prior else None
            )
            if checked:
                guard_err = _novel12_write_guard(session_id, auth, args, checked["content"])
                if guard_err:
                    _notify_save_failed(session_id, turn_id, guard_err, reply_seq=checked.get("seq"))
                    return guard_err
                arguments = _reply_arguments(
                    {**rest, "kind": rest.get("kind") or checked["kind"], "name": checked["name"]},
                    session_id, checked["content"], turn_id, merge=False,
                )
                return _saved(
                    session_id, next_call(arguments),
                    turn_id=turn_id, reply_seq=checked.get("seq"),
                    content_sha256=_text_digest(_manuscript_text(checked["content"])) or _text_digest(checked["content"]),
                    preserve_followup=hop_transition_only, api_request_id=api_request_id,
                )
            provided_inline = rest["content"] if isinstance(rest.get("content"), str) and rest["content"].strip() else None
            reused, historical_match, turn_mode, verified_turn_key = (
                _unsaved_reply_text(
                    session_id, turn_id, novel=novel, kind=rest.get("kind"),
                    target_name=rest.get("name"), allow_historical=True,
                    provided_content=provided_inline, expected_books=expected_books,
                )
                if can_reuse_prior else ("", None, "unknown", "")
            )
            reused_seq = unsaved_info.seq if (reused and historical_match is None and unsaved_info is not None) else None
            if reused and historical_match is not None:
                historical_claim_key = _claim_historical(session_id, verified_turn_key, historical_match)
                if historical_claim_key is None:
                    reused = ""
                    historical_match = None
            if reused:
                content, err = _merge_continuation(session_id, reused)
                if err:
                    _finish_historical(historical_claim_key, False)
                    _notify_save_failed(session_id, turn_id, err, reply_seq=reused_seq)
                    return err
                continuation_checked = True
                used_cross_hop = (historical_match is None)
                used_transition_note = hop_transition_only
                used_reply_seq = reused_seq
            elif hop_empty_response and cross_hop_allowed and provided_inline and turn_mode == "new_creative":
                # 仅在明确允许写入的新创作回合保留空响应参数承接；历史保存失败、只读、否定或未确认回合一律拒绝。
                extracted_inline = _extract_manuscript(rest["content"], novel=novel)
                if len(extracted_inline) >= 40 and not work_note(rest.get("kind"), extracted_inline):
                    content, err = _merge_continuation(session_id, extracted_inline)
                    if err:
                        _notify_save_failed(session_id, turn_id, err, reply_seq=reply_info.seq if reply_info else None)
                        return err
                    continuation_checked = True
                    inline_fallback_used = True
            if len(content) < 40 or work_note(rest.get("kind"), content):
                _finish_historical(historical_claim_key, False)
                mismatch_msg = ""
                if can_reuse_prior and unsaved_info and unsaved_info.text:
                    cand_preview = _extract_manuscript(unsaved_info.text, novel=novel)
                    if (len(cand_preview) >= 40 and not work_note(rest.get("kind"), cand_preview)
                            and not _target_matches(rest.get("name"), cand_preview,
                                                    expected_books=expected_books, raw_candidate=unsaved_info.text)):
                        mismatch_msg = "刚展示的正文与目标稿件名（书名或集/章范围）不符，未执行保存；请确认目标稿件名或写出对应完整正文后再保存。"
                if not mismatch_msg:
                    _record_not_streamed_block(session_id, turn_id)
                from .agent_delivery import NOVEL_CHAPTER_REQUIRED
                err_json = json.dumps({
                    "ok": False,
                    "error": mismatch_msg or (NOVEL_CHAPTER_REQUIRED if novel else _NOT_IN_REPLY),
                    "blocked_reason": "manuscript_not_streamed",
                    "block_detail": "target_mismatch" if mismatch_msg else "not_streamed",
                    "required_user_action": "目标稿件名与刚才展示的内容不符，未执行保存。" if mismatch_msg else _NOT_IN_REPLY_ACTION,
                    "retryable": True, "tool": _TOOL,
                }, ensure_ascii=False)
                _notify_save_failed(session_id, turn_id, err_json, reply_seq=reply_info.seq if reply_info else None)
                return err_json
        else:
            # check 可改用 document_id 核验已保存稿件；中间件自身抛错会被跳过，交给业务处理器说明。
            return next_call(rest)
    if not continuation_checked:
        content, err = _merge_continuation(session_id, content)
        if err:
            _finish_historical(historical_claim_key, False)
            _notify_save_failed(session_id, turn_id, err, reply_seq=used_reply_seq)
            return err
    if args.get("action") == "save":
        guard_err = _novel12_write_guard(session_id, auth, args, content)
        if guard_err:
            _finish_historical(historical_claim_key, False)
            _notify_save_failed(session_id, turn_id, guard_err, reply_seq=used_reply_seq)
            return guard_err
    arguments = _reply_arguments(rest, session_id, content, turn_id)
    if args.get("action") == "check":
        with _LOCK:
            _CHECKED[(hermes_home_key(), session_id)] = {
                "turn_id": turn_id, "content": arguments["content"],
                "kind": arguments.get("kind") or "script", "name": arguments.get("name") or "",
                "seq": _next_seq(),
                "digest": _text_digest(_manuscript_text(arguments["content"])) or _text_digest(arguments["content"]),
            }
        return next_call(arguments)
    save_digest = _text_digest(_manuscript_text(arguments["content"])) or _text_digest(arguments["content"])
    persisted = False
    try:
        saved_result = _saved(
            session_id, next_call(arguments),
            turn_id=turn_id, reply_seq=used_reply_seq, content_sha256=save_digest,
            preserve_followup=(used_cross_hop and used_transition_note), api_request_id=api_request_id,
        )
        try:
            payload = json.loads(saved_result) if isinstance(saved_result, str) else None
        except ValueError:
            payload = None
        persisted = _was_persisted(payload)
        if inline_fallback_used and persisted:
            payload.setdefault("note", "已承接工具参数中的正文完成保存；下次请先在回复中流式写出正文再传 from_reply=true，让用户实时看到生成过程。")
            return json.dumps(payload, ensure_ascii=False, indent=2)
        return saved_result
    finally:
        _finish_historical(historical_claim_key, persisted)


def take_checked(session_id, turn_id, name=None, *, consume: bool = True,
                 latest_unsaved: _Reply | None = None, expected_books: set[str] | None = None):
    """取出本轮核验过、未被更新展示稿取代且与目标稿名书名/集号一致的正文；不跨轮，没有稿件名就无法另存。"""
    lkeys = _lineage_keys(session_id)
    with _LOCK:
        checked = None
        hit_key = None
        for lk in lkeys:
            if lk in _CHECKED:
                checked = _CHECKED[lk]
                hit_key = lk
                break
        if not checked or not turn_id or checked["turn_id"] != turn_id:
            return None
        # 若核验之后同轮又向用户展示了更新且内容（含分段）不同的正文，绝不用旧核验稿覆盖新展示稿。
        unsaved = latest_unsaved if latest_unsaved is not None else _get_in_lineage(_UNSAVED_REPLY, session_id)
        checked_digest = checked.get("digest") or _text_digest(_manuscript_text(checked.get("content") or ""))
        if (unsaved is not None and unsaved.turn_id == turn_id and unsaved.seq > int(checked.get("seq") or 0)
                and unsaved.digest and unsaved.digest != checked_digest):
            return None
        fallback_name = _get_in_lineage(_NAMES, session_id)
        resolved_name = (name if isinstance(name, str) and name.strip() else "") or checked["name"] or fallback_name
        if not resolved_name:
            return None
        if not _target_matches(resolved_name, checked["content"], expected_books=expected_books):
            return None
        if consume and hit_key is not None:
            del _CHECKED[hit_key]
    return {**checked, "name": resolved_name}


def _saved(session_id, result, *, turn_id: str = "", reply_seq: int | None = None,
           content_sha256: str = "", preserve_followup: bool = False, api_request_id: str = ""):
    try:
        data = json.loads(result) if isinstance(result, str) else None
    except ValueError:
        data = None
    if _was_persisted(data):
        if preserve_followup and api_request_id:
            _mark_followup_preserved(session_id, api_request_id)
        _forget_checked(session_id, data, turn_id=turn_id, reply_seq=reply_seq, content_sha256=content_sha256)
    else:
        _notify_save_failed(session_id, turn_id, result, reply_seq=reply_seq)
    return result


def _forget_checked(session_id, data, *, turn_id: str = "", reply_seq: int | None = None, content_sha256: str = ""):
    """仅确认本次稿件真实入库后，按轮次与版本序精准核销对应的待承接缓存，防止同轮或跨轮晚到回执清除更新展示稿。"""
    if _was_persisted(data):
        lkeys = _lineage_keys(session_id)
        turn_str = str(turn_id or "")
        with _LOCK:
            for lk in lkeys:
                chk = _CHECKED.get(lk)
                if chk is not None:
                    same_turn = (not turn_str) or (not chk.get("turn_id")) or (chk.get("turn_id") == turn_str)
                    if reply_seq is not None:
                        ver_match = int(chk.get("seq") or 0) <= reply_seq or (bool(content_sha256) and chk.get("digest") == content_sha256)
                    else:
                        ver_match = (not content_sha256) or (chk.get("digest") == content_sha256)
                    if same_turn and ver_match:
                        _CHECKED.pop(lk, None)
                uns = _UNSAVED_REPLY.get(lk)
                if uns is not None:
                    same_turn = (not turn_str) or (not uns.turn_id) or (uns.turn_id == turn_str)
                    if reply_seq is not None:
                        ver_match = uns.seq <= reply_seq or (bool(content_sha256) and uns.digest == content_sha256)
                    elif turn_str or content_sha256:
                        # 真实保存路径缺失版本序时绝不无条件清掉同轮更新的待存稿，须精确匹配摘要。
                        ver_match = bool(content_sha256) and uns.digest == content_sha256
                    else:
                        ver_match = True
                    if same_turn and ver_match:
                        _UNSAVED_REPLY.pop(lk, None)
                ns = _NOT_STREAMED_TURNS.get(lk)
                if ns is not None and ((not turn_str) or ns == turn_str):
                    _NOT_STREAMED_TURNS.pop(lk, None)
        try:
            from . import requirement_control
            requirement_control.on_document_saved(
                session_id, turn_id=turn_str, reply_seq=reply_seq, content_sha256=content_sha256,
                document=data.get("document") if isinstance(data, dict) else None,
            )
        except Exception:
            pass


def _reply_arguments(args, session_id, content, turn_id="", *, merge=True):
    """两种流式保存入口共用稿件与名称处理，只有明确失败稿才进入既有返修合并。"""
    from . import requirement_control
    rest = dict(args)
    key = (hermes_home_key(), session_id)
    last = (requirement_control._current(session_id) or {}).get("last") or {}
    if merge and (last.get("report") or {}).get("status") == "fail":
        merged = _merge_partial(session_id, rest.get("kind", "script"), content)
        if merged:
            content = merged
        if merged or _revises_last_draft(session_id, rest.get("kind", "script"), content):
            # 同一轮失败稿的返修沿用原名；仅待核验的独立稿不因此被合并。
            with _LOCK:
                prev_name = _get_in_lineage(_NAMES, session_id)
                if prev_name:
                    rest["name"] = prev_name
    with _LOCK:
        _USED[key] = content
        _USED_TURN[key] = turn_id
        if rest.get("action") == "save" and isinstance(rest.get("name"), str):
            _NAMES[key] = rest["name"]
    return {**rest, "content": content}


def _revises_last_draft(session_id, kind, content):
    """本轮上一稿未通过、这次稿件写的是同一批集：属于返修。"""
    from . import requirement_control
    from .requirement_checks import _episodes
    base = requirement_control.revision_base(session_id, kind)
    if not base:
        return False
    old = {row["episode_number"] for row in _episodes(base)}
    new = {row["episode_number"] for row in _episodes(content)}
    return bool(old and new and old & new)


def _merge_partial(session_id, kind, content):
    """本轮上一稿未通过核验、这次只重写了其中几集时，把重写的集替换进上一稿，按整批保存与核验。

    批量稿件（如第8—17集）常只有一两集字数不达标；整批重写会让用户再看一遍全部正文、等待翻倍，
    且返修次数有限时其他集也可能被改坏。
    """
    from . import requirement_control
    from .requirement_checks import merge_revised_episodes
    base = requirement_control.revision_base(session_id, kind)
    merged = merge_revised_episodes(base, content) if base else None
    return merged


def content_of(args, session_id) -> str | None:
    """工具参数中的正文；from_reply 调用返回宿主实际填入的正文。"""
    if isinstance(args, dict) and isinstance(args.get("content"), str):
        if _is_novel_v12(args.get("kind"), session_id):
            from .agent_delivery import novel_chapter_body
            return novel_chapter_body(args["content"])
        return args["content"]
    if isinstance(args, dict) and args.get("from_reply") is True:
        with _LOCK:
            return _get_in_lineage(_USED, session_id)
    return None
