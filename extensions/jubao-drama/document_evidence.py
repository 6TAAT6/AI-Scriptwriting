"""从实际稿件计算有明确范围的字数，不采用正文中的统计或验收声明。"""

import hashlib
import re
import threading

from hermes_constants import hermes_home_key

from .manuscript_text import visible_manuscript

# 同一会话同轮连续单集细纲字数不达标计数，防止模型小幅微调反复卡边界空转。
_OUTLINE_STREAK_LOCK = threading.Lock()
_OUTLINE_LENGTH_STREAK: dict[tuple[str, str, str], int] = {}
_OUTLINE_MIN_HAN = 450
_OUTLINE_MAX_HAN = 600
_OUTLINE_TARGET_HAN = 520


_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f\U00030000-\U000323af]+")
_EPISODE_HEADING = re.compile(
    r"^[\t ]*(?:(?:[-+*]|\d+[.)、])\s+)?[\t #*]*(?:《[^》\n]+》[\t ]*)?第[\t ]*([0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})[\t ]*集"
    r"(?:[\t ]*[*#]+)?(?=[\t :：·—\-（(《【]|$)[^\n]*(?:\n|$)", re.MULTILINE,
)
_EPISODE_LIMIT = 20
_MARKER_TAIL = re.compile(r"[\t ]*集(?:[\t ]*[*#]+)?")
_INLINE_LEAD = re.compile(r"[\t ：:·—\-*#]*")
_SECTION_LINE = re.compile(r"^[\t ]*(?:#{1,6}[\t ]+\S|\**[一二三四五六七八九十]{1,3}[、．])", re.MULTILINE)


def episode_span(visible, headings, index):
    """一集正文在可见文本中的 [起, 止)。

    分集大纲与分析稿常把内容写在标题同一行（“- **第1集**：三年前……。”）。整行当标题跳过时，每集都算成
    0 字，最后一集还会吞下后面所有小节（2026-11-19 测试版卡片：第1—6集 0 字、第7集 1,760 字）。
    同一行写着句子或超过 40 字时，从冒号后算正文，并在下一个章节标题处截止；“第10集”独占一行的剧本照旧。
    """
    heading = headings[index]
    end = headings[index + 1].start() if index + 1 < len(headings) else len(visible)
    lead = _INLINE_LEAD.match(visible, _MARKER_TAIL.match(visible, heading.end(1)).end())
    rest = visible[lead.end():heading.end()].strip()
    if not rest or not (re.search(r"[。！？!?；]", rest) or len(rest) > 40):
        return heading.end(), end
    section = _SECTION_LINE.search(visible, heading.end(), end)
    return lead.end(), section.start() if section else end


def receipt_scopes(receipt):
    """补充既有 Word 字段的含义，不推断新检查、不改写旧回执或文件。"""
    if receipt.get("format") != "docx":
        return {}
    scopes = {
        "source_sha256": "source_text_lf_normalized",
        "content_sha256": "exported_text_lf_joined_without_layout_spacers",
        "sha256": "file_bytes",
    }
    result = {"hash_scopes": {key: value for key, value in scopes.items()
                              if isinstance(receipt.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", receipt[key])}}
    if type(receipt.get("paragraphs")) is int and receipt["paragraphs"] >= 0:
        result["paragraphs_scope"] = "nonempty_top_level_content_paragraphs_excluding_table_cells"
    return result


def _counts(content):
    return {
        "han_characters": sum(len(match[0]) for match in _HAN.finditer(content)),
        "non_whitespace_characters": sum(not char.isspace() for char in content),
    }


EPISODE_OUTLINE_LENGTH = "episode_outline_length"
_EPISODE_OUTLINE_TITLE = re.compile(
    r"^第[ \t]*(?:[0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})[ \t]*集[ \t]+\S[^\n]{0,79}\n"
)
_OTHER_OUTLINE_HEADING = re.compile(
    r"^[\t >*+\-#]*(?:《[^》\n]+》[ \t\u3000]*)?第[ \t\u3000]*[0-9〇零一二三四五六七八九十百千两]+[ \t\u3000]*[集章回](?=[ \t\u3000*#：:·—\-（(《【]|$)",
    re.MULTILINE,
)
# 仅放行正文最末尾、具备明确标签边界与说明内容的单行过渡引用（如“第2集 预告：……”或“第2集衔接：……”），
# 绝不影响首行主标题（例如“第1集 伏笔成真”），也不放行其后仍有正文的多集提交。
_TRAILING_TRANSITION_NOTE = re.compile(
    r"^第[ \t\u3000]*[0-9〇零一二三四五六七八九十百千两]+[ \t\u3000]*集(?:"
    r"[ \t\u3000·—\-（(【]*(?:衔接|预告|伏笔|呼应|对应|铺垫|过渡|钩子|承接)[）)】]*[ \t\u3000]*[：:][ \t\u3000]*\S.*"
    r"|[ \t\u3000]*[：:][ \t\u3000]*(?:衔接|预告|伏笔|呼应|对应|铺垫|过渡|钩子|承接)[^\n]*\S.*"
    r")$"
)


def _is_trailing_transition_note(plain_line: str) -> bool:
    return bool(_TRAILING_TRANSITION_NOTE.fullmatch(plain_line.strip()))


def _secondary_headings_allowed(body_lines: list[str]) -> bool:
    """核对首行主标题之后的正文行：全角分隔与紧连集号的过渡标签均纳入拦截，仅允许正文最末一条非空行是带说明的过渡引用。"""
    from .agent_delivery import _plain_line

    non_empty = [(idx, _plain_line(line)) for idx, line in enumerate(body_lines) if line.strip()]
    if not non_empty:
        return True
    last_idx = non_empty[-1][0]
    for idx, plain in non_empty:
        is_heading = bool(_OTHER_OUTLINE_HEADING.match(plain))
        is_transition = _is_trailing_transition_note(plain)
        if not is_heading and not is_transition:
            continue
        if idx == last_idx and is_transition:
            continue
        return False
    return True


_EPISODE_OUTLINE_SAVE_NOTE = re.compile(
    r"^字数(?:核验|校验)(?:已)?通过(?:[（(][^）)\n]{1,32}[）)])?[，,。；; ]*"
    r"(?:现在|接下来|随后|下面)(?:将|会)?(?:保存|另存)[^。！？\n]{0,24}[。:：!！]?$"
)


def episode_outline_from_reply(text):
    """提取当前已展示的一份细纲，保留正文，用独立集标题排除前后说明，与长度校验共享过渡引用判定。"""
    from .agent_delivery import _clean, _plain_line, split_glued_heading

    lines = split_glued_heading(re.sub(r"(?s)<think>.*?</think>", "", text)).splitlines()
    # 先定位首个满足单集主标题规则的行（不因标题含“伏笔”等词被排除）。
    primary = None
    for idx, line in enumerate(lines):
        plain = _plain_line(line)
        if _OTHER_OUTLINE_HEADING.match(plain):
            primary = (idx, plain)
            break
    if primary is None:
        return ""
    start, title = primary
    if not _EPISODE_OUTLINE_TITLE.fullmatch(title + "\n"):
        return ""
    body = _clean("\n".join(lines[start + 1:]))
    head, boundary, tail = body.rpartition("\n\n")
    if boundary and _EPISODE_OUTLINE_SAVE_NOTE.fullmatch(_plain_line(tail)):
        body = head.rstrip()
    if not body or not _secondary_headings_allowed(body.splitlines()):
        return ""
    return title + "\n\n" + body


def episode_outline_scope_error(message):
    return {"ok": False, "saved": False, "blocked_reason": "episode_outline_scope", "retryable": True,
            "error": message, "required_user_action": "只提交一集，首行写“第3集 章名”，下一行起写完整细纲正文。"}


def check_episode_outline_length(content, *, session_id: str = "", turn_id: str = ""):
    """单集标题按独立首行约定排除，正文复用稿件的 Unicode 汉字计数（450–600 汉字，目标 520 字）。"""
    if not isinstance(content, str):
        return episode_outline_scope_error("没有收到完整的 AI 单集细纲。")
    source, _ = visible_manuscript(content.replace("\r\n", "\n").replace("\r", "\n"))
    source = source.lstrip()
    heading = _EPISODE_OUTLINE_TITLE.match(source)
    if not heading or not _secondary_headings_allowed(source[heading.end():].splitlines()):
        return episode_outline_scope_error("需要一份使用独立集标题的单集细纲，不能同时提交多个集或章。")
    actual = _counts(source[heading.end():])["han_characters"]
    minimum, maximum, target = _OUTLINE_MIN_HAN, _OUTLINE_MAX_HAN, _OUTLINE_TARGET_HAN
    valid = minimum <= actual <= maximum
    sid = str(session_id or "").strip()
    tid = str(turn_id or "").strip()
    streak_key = (hermes_home_key(), sid, tid) if sid and tid else None
    streak = 0
    if streak_key is not None:
        with _OUTLINE_STREAK_LOCK:
            if valid:
                _OUTLINE_LENGTH_STREAK.pop(streak_key, None)
            else:
                streak = _OUTLINE_LENGTH_STREAK.get(streak_key, 0) + 1
                _OUTLINE_LENGTH_STREAK[streak_key] = streak
                if len(_OUTLINE_LENGTH_STREAK) > 512:
                    _OUTLINE_LENGTH_STREAK.pop(next(iter(_OUTLINE_LENGTH_STREAK)))
    result = {"ok": valid, "saved": False, "han_characters": actual, "min_han_characters": minimum,
              "max_han_characters": maximum, "target_han_characters": target}
    if not valid:
        diff = (target - actual) if actual < minimum else (actual - target)
        if actual < minimum:
            adjustment = f"补写约{diff}个汉字，从人物选择或因果推进补足细节。"
        else:
            adjustment = f"删减约{diff}个汉字，压缩重复交代与次要铺垫。"
        if streak >= 3:
            step = max(80, diff)
            adjustment = (
                f"已连续{streak}次未达标（本次{actual}字），请一次性{'大幅补充完整情节段落（至少增加' + str(step) + '个汉字）' if actual < minimum else '大幅精简冗余叙述（至少删减' + str(step) + '个汉字）'}，"
                f"直接落在{minimum}–{maximum}汉字区间正中，避免只微调十几个字反复卡边界。"
            )
            result["consecutive_length_failures"] = streak
        result.update(blocked_reason=EPISODE_OUTLINE_LENGTH, retryable=True,
                      error=f"细纲正文实测{actual}个汉字，需达到{minimum}–{maximum}个汉字。",
                      required_user_action=adjustment + "提交改完的完整单集细纲，再核验和保存。")
    return result


def text_statistics(content):
    """总计覆盖全文；分集只排除独立集标题，保留场头、人物、动作和对白。"""
    source = content.replace("\r\n", "\n").replace("\r", "\n")
    visible, _ = visible_manuscript(source)
    headings = list(_EPISODE_HEADING.finditer(visible))
    episodes = []
    body_totals = {"han_characters": 0, "non_whitespace_characters": 0}
    for index, heading in enumerate(headings):
        start, end = episode_span(visible, headings, index)
        counts = _counts(visible[start:end])
        for key, value in counts.items():
            body_totals[key] += value
        if index < _EPISODE_LIMIT:
            number = str(int(heading[1])) if heading[1].isascii() else heading[1]
            episodes.append({"episode": f"第{number}集", **counts})
    return {
        "method": "unicode_han_and_non_whitespace_v1",
        "scope": "source_text_lf_normalized",
        "total_scope": "whole_source_including_headings",
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "text_scope": "HTML按可见正文统计，原始稿件摘要不去标签",
        **_counts(visible),
        "episode_scope": "body_excluding_episode_heading",
        "episodes": episodes,
        "episode_count": len(headings),
        "episodes_truncated": len(headings) > len(episodes),
        "episode_body_totals": {"scope": "recognized_episode_bodies_excluding_headings", **body_totals,
                                "episode_count": len(headings), "coverage_complete": bool(headings)},
    }
