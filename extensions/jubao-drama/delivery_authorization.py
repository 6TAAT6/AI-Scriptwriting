"""从本账号原生历史恢复真实交付授权，不把模型选项或引用当成用户决定。"""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import re

from hermes_constants import get_hermes_home, hermes_home_key
from hermes_state import SessionDB
from plugins.plugin_storage import plugin_db

from .task_requirement_extract import extract, source_for_turn, starts_new_task

# 统一完整性判定常量：仅 FINAL_TEXT_FINISH_REASONS 允许充当最终成稿；
# TOOL_STEP_FINISH_REASONS 属正常工具步骤（不视作截断屏障，也绝不当作成稿正文）；其余一律 fail-closed 视为异常截断。
FINAL_TEXT_FINISH_REASONS = frozenset({'stop', 'end_turn', 'verify_hook_continue', None})
TOOL_STEP_FINISH_REASONS = frozenset({'tool_calls', 'tool_use', 'function_call'})


def _object(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _answered(row, calls):
    if row.get('tool_name') != 'clarify' or row.get('display_kind') or row.get('_compressed_summary'):
        return []
    questions = calls.pop(row.get('tool_call_id'), None)
    payload = _object(row.get('content'))
    if not questions or not isinstance(payload, dict) or payload.get('outcome') != 'submitted':
        return []
    answers = []
    for response in payload.get('responses', []):
        if not isinstance(response, dict) or response.get('status') != 'answered':
            continue
        question = next((item for item in questions if isinstance(item, dict)
                         and item.get('question') == response.get('question')), None)
        answer = response.get('user_response')
        if (question is None or not isinstance(answer, str) or not answer.strip() or len(answer) > 8000
                or response.get('choices_offered', []) != question.get('choices', [])):
            continue
        answers.append(answer.strip())
    return answers


def history_turns(session_id, rows=None):
    """只读已验证的压缩链；每个答案必须对应同轮真实 clarify 调用与完成回执。"""
    path = get_hermes_home() / 'state.db'
    if not path.is_file():
        return []
    from .agent_delivery import _owner
    owner = _owner(session_id)
    if not owner:
        return []
    with closing(SessionDB(path, read_only=True)) as database:
        chain = database._resume_lineage_ids(session_id) or [session_id]
        getter = database.get_session_light if hasattr(database, 'get_session_light') else database.get_session
        sources = {sid: (getter(sid) or {}).get('source') for sid in chain if _owner(sid) == owner}
        if rows is None:
            rows = database.get_messages(session_id, include_compacted=True, include_ancestors=True)
    from .capability_selection import replay_agent_selection
    from .agent_delivery import _activation_time
    turns, current, calls, previous = [], None, {}, {}
    selected, explicit_selection = None, False
    for row in rows:
        if row.get('session_id', session_id) not in sources or row.get('display_kind') or row.get('_compressed_summary'):
            continue
        if row.get('role') == 'user':
            if current:
                current['task'] = extract({**current['source'], 'original_text': current['request']}, previous)[1]
                if current['task'].get('creative') or current['task'].get('read_only'):
                    previous = current['task']
            origin = row.get('session_id', session_id)
            row_content = row.get('content') or ''
            selected, explicit_selection, selection_changed = replay_agent_selection(
                row_content,
                selected,
                explicit_selection,
                owner=owner,
                timestamp=row.get('timestamp'),
                bound_at=_activation_time(origin, owner),
                trusted_web=(sources.get(origin) == 'web'),
            )
            if selection_changed:
                previous = {}
            stored = {**row, '_row_id': row.get('id'), '_session_source': sources[origin]}
            source = source_for_turn(row_content, [stored], str(row.get('message_uid') or row.get('id')), allow_legacy=True)
            current = {'source': source, 'request': source['original_text'], 'answers': [], 'assistant_ids': [], 'origin': origin} if source and selected == owner else None
            if source is None or starts_new_task(source['original_text']):
                previous = {}
            calls = {}
            if current:
                turns.append(current)
            continue
        if current is None:
            continue
        if row.get('role') == 'assistant':
            for call in _object(row.get('tool_calls')) or []:
                if not isinstance(call, dict):
                    continue
                function = call.get('function') or {}
                args = _object(function.get('arguments'))
                if function.get('name') == 'clarify' and isinstance(args, dict) and isinstance(args.get('questions'), list):
                    calls[call.get('id')] = args['questions']
            if (not row.get('tool_calls') and isinstance(row.get('content'), str)
                    and row.get('finish_reason') in FINAL_TEXT_FINISH_REASONS):
                current['assistant_ids'].append(str(row['id']))
        elif row.get('role') == 'tool':
            answers = _answered(row, calls)
            current['answers'].extend(answers)
            current['request'] = '\n'.join([current['source']['original_text'], *current['answers']]).strip()
    if current:
        current['task'] = extract({**current['source'], 'original_text': current['request']}, previous)[1]
    return turns


def current_turn(session_id, state, *, turns=None):
    row = (state.get('delivery_input') or {}).get('row') or {}
    source = state.get('contract', {}).get('source') or {}
    uid, row_id = row.get('message_uid') or source.get('message_uid'), row.get('_row_id') or source.get('message_row_id')
    turns = history_turns(session_id) if turns is None else turns
    if not turns:
        return None
    current = turns[-1]
    recorded = current['source']
    if not (uid and recorded.get('message_uid') == uid or not uid and row_id and recorded.get('message_row_id') == row_id):
        return None
    hashes = (state.get('delivery_input') or {}).get('input_hashes', set())
    if hashes and recorded['input_sha256'] not in hashes:
        return None
    return current


def apply_clarification(state, session_id):
    current = current_turn(session_id, state)
    if current is None or not current['answers']:
        return
    source = {**current['source'], 'turn_id': state['turn_id'], 'original_text': current['request'],
              'text_sha256': hashlib.sha256(current['request'].encode()).hexdigest(), 'origin': 'native_clarify_answer'}
    operations, task, _pending = extract(source, {})
    requirements = []
    for index, operation in enumerate(operations):
        if operation['action'] != 'set':
            continue
        requirements.append({'id': 'clarified-' + hashlib.sha256((state['turn_id'] + str(index)).encode()).hexdigest()[:24],
            **{key: operation[key] for key in ('kind', 'value', 'scope', 'quote', 'subject')},
            'status': 'active', 'origin': 'native_clarify_answer', 'source_turn_id': state['turn_id']})
    state['clarified_delivery'] = {'source': source, 'current_task': task, 'requirements': requirements}
    apply_contract(state)


def apply_contract(state):
    clarified = state.get('clarified_delivery')
    if not clarified:
        return
    contract = deepcopy(state['contract'])
    kinds = {row['kind'] for row in clarified['requirements']}
    rows = [row for row in contract['active_requirements'] if row.get('origin') != 'native_clarify_answer'
            and not (row.get('kind') in kinds and (row.get('scope') or {}).get('lifetime') == 'turn')]
    rows.extend(clarified['requirements'])
    contract.update(source=clarified['source'], current_task=clarified['current_task'], active_requirements=rows,
                    semantic_requirements=[row for row in rows if row['kind'] in {'semantic', 'forbidden_mechanism'}],
                    capture_status='captured', home_key=hermes_home_key())
    state['contract'] = contract


def recoverable_turns(session_id, turns=None):
    """仅恢复从未进入稿件修订周期的漏交付回合，已检查或已拒绝稿件仍由原链管理。"""
    from .agent_delivery import _auto_capture_allowed
    from .creative_scope import lineage
    root = lineage(session_id)[0]
    result = {}
    with closing(plugin_db('jubao-drama')) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='requirement_revision_cycles'").fetchone()
        cycles = (
            {key: json.loads(value) for key, value in conn.execute(
                "SELECT source_key,payload FROM requirement_revision_cycles WHERE source_key >= ? AND source_key < ?",
                (root + '|', root + '}'),
            )}
            if exists else {}
        )
    for turn in history_turns(session_id) if turns is None else turns:
        source = turn['source']
        identity = 'uid:' + source['message_uid'] if source.get('message_uid') else 'row:' + str(source.get('message_row_id'))
        task = turn['task']
        if (not task.get('creative') or task.get('read_only') or task.get('correction_only')
                or not _auto_capture_allowed(turn['request']) or cycles.get(root + '|' + identity, {}).get('targets')):
            continue
        for identifier in turn['assistant_ids']:
            result[identifier] = turn['request']
    return result


_QUOTED_TEXT = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|`[^`]*`', re.S)
_BOOK_TITLE = re.compile(r'《([^》\n]{1,80})》')
_SAVE_LEAD = r'(?:(?:本|这(?:一)?)(?:轮|次)|当前|最后|现在|请|先|再|并且|并|也|且|但是|但|改为|需要|可以|允许|然后|随后|直接|务必|帮我|给我|立即|顺便|重新)'
_SAVE_ACTION_TAIL = r'(?:保存|另存|存稿|归档|导出|建文件|(?:生成|输出|转(?:化|换)?|写(?:入|进|成)?)(?:成|为|进|入)?(?:新|独立|本地)?(?:稿件|文档|文件|word(?:\s*文档|\s*文件)?|docx))'
_SAVE_DENY_MID = r'(?:(?:再|另行|自动|重新|先|分别|特别|单独|逐集|逐章|帮我|给我|替我|为我|帮|给|为)\s*){0,4}'
_SAVE_DENY = re.compile(
    rf'(?:不要|不再|不用|无需|不需要|不必|不需|禁止|不得|(?<!能)不能|请勿|勿|先别|先不要|别|取消|撤回|撤销|停止|暂停|暂不|不)\s*{_SAVE_DENY_MID}{_SAVE_ACTION_TAIL}'
    rf'|(?:不要|不再|不用|无需|不需要|不必|不需|禁止|不得|(?<!能)不能|请勿|勿|先别|先不要|别|取消|撤回|撤销|不)\s*{_SAVE_DENY_MID}(?:把|将)[^:：。！？!?\n]{{1,60}}?{_SAVE_ACTION_TAIL}'
    rf'|(?:取消|撤回|撤销)(?:刚才|刚刚|之前|先前|关于|这(?:次|轮)?)?(?:的)?[^:：。！？!?\n]{{0,18}}?{_SAVE_ACTION_TAIL}(?:的)?(?:要求|指令|安排|操作)?'
    r'|^(?:算了|不用了|不要了|取消保存|撤回保存|别保存了?|不用保存了?|不要保存了?|先不保存了?|先别保存了?)[。！!.\s]*$',
    re.I,
)
_STRONG_DENY_PREFIX = ('不要', '不再', '不用', '无需', '不需要', '不必', '不需', '禁止', '不得', '不能', '请勿', '勿', '先别', '先不要', '别', '取消', '撤回', '撤销', '停止', '暂停', '暂不', '算了')
# 仅在“别”确实构成修饰副词“分别/特别”且前字不组成“部分/身份/积分”等名词时，跳过该单字“别”匹配；外层否定与撤回仍优先命中。
_BIE_ADVERB_PREFIX = re.compile(
    r'(?:(?<![部水身成积得满年月时天充过十百千万几多少一二三四五六七八九两区划细拆平瓜等总本原自])分|(?<![独奇模特因])特)$'
)
# 仅在同一分句存在明确责问“未履行保存”的副词或责怪词时排除单字“不”否定；绝不凭“还是 / 能不能 / 问号”放过拒绝或撤回。
_SAVE_COMPLAINT_PREFIX = re.compile(
    r'(?:一直|老是|总是|(?:怎么|为啥|为什么|为何)还?|根本|居然|竟然|迟迟|死活)\s*$'
)
_SAVE_COMPLAINT_TAIL = re.compile(r'(?:什么意思|几个意思|怎么回事|干什么|搞什么)')
_SAVE_READONLY = re.compile(r'^(?:只读|仅(?:做)?(?:读取|阅读|核查|核对|检查|分析|查看)|只(?:做)?(?:读取|阅读|核查|核对|检查|分析|查看))')
_SAVE_EXPLAIN_ONLY = re.compile(
    r'(?:解释一下|说明一下|介绍一下|怎么保存|如何保存|保存(?:方式|方法|原理|机制|规则|逻辑|流程))'
)
# 剥离指代历史已产出内容的定语（如“之前输出过的”“前面生成的”“修订后的”），避免历史描述被误判为新创作或改写。
_HISTORICAL_MODIFIER = re.compile(
    r'(?:之前|前面|刚才|刚刚|上面|上文|已有|已经|此前|先前)?(?:生成|输出|写|创作|撰写|修改|修订|润色|调整|整理)(?:过|好|完)的'
    r'|(?:之前|前面|刚才|刚刚|上面|上文|此前|先前)(?:生成|输出|写|创作|撰写|修改|修订|润色|调整)的'
    r'|(?:修改|修订|润色|调整|改写|重写|精修|优化|补全)后的',
    re.I,
)
# 区分“要求先改再存（edit）”与“独立新写/续写（new_write）”，避免混传绕过与续写误捞旧稿。
_SAVE_EDIT = re.compile(
    r'(?:润色|修改|修订|修正|改写|重写|重修|扩写|扩充|精简|精修|优化|调整|补充|重做|删改|改动|改成|改为)(?!好?的|完?的|后的|过)'
    r'|(?:改一下|改一改|改改|改好|改完|修一下|修一修|修完|调一下|调一调|润一下|优化一下|补一下|删一下)',
    re.I,
)
_SAVE_NEW_WRITE = re.compile(
    r'(?:继续|接着|重新)(?:写|创作|撰写|生成|输出)(?!成|为|进|入|独立|本地|文件|文档|稿件|word|docx)(?!好?的|完?的|后的|过)'
    r'|(?:继续|接着)(?:下一[章集回节批]|第\s*[零〇一二三四五六七八九十百千两\d]+\s*[章集回])'
    r'|(?:^|请|帮我|给我|先|再)(?:写|创作|撰写|续写)(?!(?:入|进|成)(?:独立|本地)?(?:文件|文档|稿件|word|docx))(?!好?的|完?的|后的|过)'
    r'|(?:生成|输出)(?!成|为|进|入|独立|本地|文件|文档|稿件|word|docx)(?!好?的|完?的|后的|过)',
    re.I,
)
# 语义级交付线索：不写死固定句式模板，只要直接正文提及交付载体或交付动作即视为有交付诉求；纯闲聊/致谢/评价问答不具备该线索。
_DELIVERY_CUE = re.compile(
    r'(?:文件|文档|word|docx|下载|稿件栏|资料栏|创作资料|保存|另存|存稿|导出|归档|存(?:成|为|下|下来|一份|起来|进))',
    re.I,
)
# 纯评价/讨论问句（如“你觉得这份文件怎么样”“看看这个文档如何”）虽含“文件/文档”，但不是交付或催存请求。
_EVALUATION_ONLY = re.compile(
    r'(?:你觉得|觉得|你看|评价|评估|点评|怎么样|好不好|合适吗|行不行|如何|哪里有问题|有什么问题)'
)
_DELIVERY_ACTION_OR_MISSING = re.compile(
    r'(?:保存|另存|存稿|导出|归档|下载|输出|生成|转(?:化|换)?|写(?:入|进|成)?|存(?:成|为|下|下来|一份|起来|进)|没看到|没有看到|找不到|看不到|文件呢|文档呢|给我|发我|发给我)',
    re.I,
)
# 确认性疑问句（如“把章纲保存成文件吗？”）不含请求动词与缺失责问时，不当作直接授权；礼貌请求（“你能…吗？”）与催存责问照常放行。
_POLITE_REQUEST_OR_MISSING = re.compile(
    r'(?:你能|你可以|能不能|可不可以|可以帮|能帮|帮我|给我|请帮|请给|没看到|没有看到|找不到|看不到|文件呢|文档呢|怎么不|为什么不|为啥不|为何不|一直不|老是不|什么意思|几个意思)'
)
_DELIVERY_RETRY_SHORT = re.compile(
    r'^(?:请\s*)?(?:再试一次|重试(?:一下)?|重新试(?:一下|一次)?|再存一次|再发一次|再导一次|继续存|再保存一次)[。！!.\s]*$'
)
_DELIVERY_FAILURE_NOTE = re.compile(
    r'(?:保存失败|未能(?:同步)?(?:完成)?(?:文件)?保存|未生成(?:可下载)?文件|无法(?:直接)?(?:写入|保存|导出)|暂时找不到|暂未(?:保存|导出|生成文件)|抱歉.{0,30}(?:保存|导出|文件|未能))'
)
_LATEST_VERSION_HINT = re.compile(r'最新|刚写|刚才|刚刚|上一轮|最后一版|最新版|最新稿')
_REQ_KIND_PATTERNS = (
    ('outline', r'分集大纲|分章大纲|章纲|细纲|卷纲|总纲|提纲|集纲|故事梗概|大纲|梗概'),
    ('script', r'(?<!原)剧本(?:正文)?|短剧正文'),
    ('novel', r'小说正文|章节正文'),
    ('analysis', r'(?:剧情|原剧|故事|人物|情节|结构)分析|分析报告|核心期待|创作依据|(?:改编|平替)(?:修订)?方案'),
    ('document', r'人物小传|角色档案|人物设定|世界观(?:设定|规则)?|设定档案|项目档案|项目介绍|审稿报告'),
)


def _is_save_denial(clause):
    """逐项核对分句内所有否定命中：先识别整句否定/撤回，再区分修饰副词“分别/特别”，最后仅对明确责问未履行排除单字“不”。"""
    for match in _SAVE_DENY.finditer(clause):
        matched_text = match.group(0)
        prefix = clause[:match.start()]
        tail = clause[match.end():]
        # 仅当单字“别”确实构成修饰副词“分别/特别”（而非“这个别/这部分别”）时跳过本次子匹配；
        # 若外层存在“不要分别保存/取消分别保存/撤回刚才分别保存的要求”，外层命中已以强禁止词开头并返回 True。
        if matched_text.startswith('别') and _BIE_ADVERB_PREFIX.search(prefix):
            continue
        # 强禁止词或以“了”收尾的撤回（如“还是不保存了”）一律判为禁止。
        if matched_text.startswith(_STRONG_DENY_PREFIX) or re.match(r'^了(?:[。！!？?\s]*)$', tail.strip()):
            return True
        # 仅当紧邻前文是明确责问未履行的副词，或同分句带明确责怪反问词时，才将单字“不+保存”视为催促。
        if _SAVE_COMPLAINT_PREFIX.search(prefix) or _SAVE_COMPLAINT_TAIL.search(clause):
            continue
        return True
    return False


def parse_save_directive(user_message):
    """解析本轮是否禁止保存、纯询问机制、要求改写/新写或包含交付诉求；不依赖写死的正面保存句式白名单。"""
    from .capability_selection import strip_model_switch_prefix
    if not isinstance(user_message, str):
        return {
            'auto_allowed': True, 'explicit_save': False, 'explain_only': False,
            'has_edit': False, 'has_new_write': False, 'has_edit_or_write': False,
            'has_delivery_cue': False, 'is_retry_prompt': False,
            'books': [], 'direct_text': '', 'wants_latest': False,
        }
    normalized = strip_model_switch_prefix(user_message)
    marker = '\n\n【用户本轮消息】\n'
    body = normalized.split(marker, 1)[1] if normalized.startswith('【本轮语言偏好】\n') and marker in normalized else normalized
    body = re.split(r'\n\n--- (?:Attached Context|Context Warnings) ---', body, maxsplit=1)[0]
    body = re.sub(r'(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*$|\Z)', '', body)
    body = re.sub(r'(?:撤回|取消|撤销)(?:刚才|刚刚|之前|先前)?\s*[“「"](?:不保存|不另存|只读|不导出)[”」"](?:的)?(?:要求|限制|指令)', '撤回不保存要求', body)
    # 仅在明确撤回/取消指令内展开带引号的保存动作（如“撤回刚才‘分别保存’的要求”），继续排除普通对白引号。
    body = re.sub(
        r'(撤回|取消|撤销)((?:刚才|刚刚|之前|先前|关于)?)\s*[“「"]([^”」"\n]{1,24}(?:保存|另存|存稿|归档|导出|文件|文档|word|docx)[^”」"\n]{0,12})[”」"]((?:的)?(?:要求|限制|指令|安排|操作)?)',
        lambda m: f'{m[1]}{m[2]}{m[3]}{m[4]}',
        body,
        flags=re.I,
    )
    # 在切句之前移除完整配对引文，防止多句引号对白被句号劈开后混入指令。
    no_quotes = _QUOTED_TEXT.sub('', body)
    books = []
    directives = []
    direct_lines = []
    for raw_line in no_quotes.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(('>', '@file:', '△')):
            continue
        if re.match(r'^(?:例如|示例|举例|原文|引用|附件内容|角色|人物)[^:：]{0,12}[:：]', line):
            continue
        if re.match(r'^[^\s:：。！？!?；;，,、]{1,16}[:：]', line) and not re.match(rf'^(?:{_SAVE_LEAD}|要求|任务|注意|修改|补充)', line):
            continue
        for m in _BOOK_TITLE.finditer(line):
            title = m.group(1).strip()
            if title and title not in books:
                books.append(title)
        folded_line = _BOOK_TITLE.sub('《书名》', line)
        direct_lines.append(line)
        for sentence in re.split(r'(?<=[。！？!?；;])\s*|\n', folded_line):
            sentence = sentence.strip()
            if not sentence:
                continue
            if re.search(r'[:：]', sentence):
                heading, quoted = re.split(r'[:：]', sentence, maxsplit=1)
                label = re.sub(rf'^(?:{_SAVE_LEAD}\s*)*', '', heading.strip())
                sentence = quoted if label in {'', '要求', '任务', '注意', '修改', '补充'} else heading
            sentence_is_confirm_q = bool(
                re.search(r'(?:吗|么)\s*[？?。！!\s]*$', sentence)
                and not _POLITE_REQUEST_OR_MISSING.search(sentence)
            )
            sentence_is_eval_only = bool(
                _EVALUATION_ONLY.search(sentence)
                and not _DELIVERY_ACTION_OR_MISSING.search(sentence)
            )
            # 保护集号/章号枚举中的顿号（如“不要把第1、2集分别保存”），避免切句将外层否定与动作劈开。
            protected_sentence = re.sub(
                r'(?<=[0-9〇零一二三四五六七八九十百千两第集章回])、(?=[0-9〇零一二三四五六七八九十百千两第])',
                '和',
                sentence,
            )
            for part in re.split(r'[，,、]', protected_sentence):
                part = re.sub(r'^\s*(?:[-*+]\s+|\d+[.、]\s*)', '', part).strip()
                if part:
                    directives.append((part, sentence_is_confirm_q, sentence_is_eval_only))

    auto_allowed = True
    explain_only = False
    has_edit = False
    has_new_write = False
    has_delivery_cue = False
    for clause, sentence_is_confirm_q, sentence_is_eval_only in directives:
        clean_clause = clause.rstrip('。！!；; ')
        direct = re.sub(rf'^(?:{_SAVE_LEAD}\s*)*', '', clean_clause)
        if re.match(r'(?:撤回|取消|撤销).{0,12}(?:不保存|不另存|只读|不导出)(?:的)?(?:要求|限制|指令)?', direct):
            auto_allowed = True
            continue
        direct_no_keep = re.sub(r'^(?:不改稿|不重写|不要改稿|不要重写)(?:也|且|并)?', '', direct)
        if _is_save_denial(clean_clause) or _is_save_denial(direct_no_keep):
            auto_allowed = False
            continue
        if _SAVE_READONLY.match(direct_no_keep):
            auto_allowed = False
            continue
        if _SAVE_EXPLAIN_ONLY.search(clean_clause):
            explain_only = True
            continue
        probe_action = _HISTORICAL_MODIFIER.sub('', direct_no_keep)
        if _SAVE_EDIT.search(probe_action):
            has_edit = True
        if _SAVE_NEW_WRITE.search(probe_action):
            has_new_write = True
        if not sentence_is_confirm_q and not sentence_is_eval_only and _DELIVERY_CUE.search(clean_clause):
            has_delivery_cue = True

    direct_text = '\n'.join(direct_lines).strip()
    if not direct_text:
        has_delivery_cue = False
    has_edit_or_write = has_edit or has_new_write
    is_retry_prompt = bool(direct_text and _DELIVERY_RETRY_SHORT.fullmatch(direct_text))
    can_save_displayed = auto_allowed and not explain_only and not has_edit_or_write and has_delivery_cue
    return {
        'auto_allowed': auto_allowed,
        'explicit_save': can_save_displayed,
        'explain_only': explain_only,
        'has_edit': has_edit,
        'has_new_write': has_new_write,
        'has_edit_or_write': has_edit_or_write,
        'has_delivery_cue': has_delivery_cue,
        'is_retry_prompt': is_retry_prompt,
        'books': books,
        'direct_text': direct_text,
        'wants_latest': bool(_LATEST_VERSION_HINT.search(direct_text)),
    }


def turn_write_authorization(session_id: str, turn_id: str = '') -> dict:
    """基于可信本轮用户原话计算确定性的写库/续跳/跨跳承接授权，供提醒钩子与保存工具共同强制执行。"""
    from . import requirement_control
    from .agent_profiles import active_agent
    from .task_requirement_extract import extract as extract_task

    state = requirement_control._current(session_id) if session_id else None
    if state is None:
        return {
            'has_state': False, 'trusted': False, 'turn_match': False,
            'write_allowed': True, 'cross_hop_allowed': True, 'allow_nudge': False,
            'denied_save': False, 'read_only': False, 'correction_only': False, 'explain_only': False,
            'has_deliverable_creation': False,
            'reason': '', 'directive': parse_save_directive(''), 'task': {}, 'raw_text': '',
            'turn_id': str(turn_id or ''),
        }

    state_turn_id = str(state.get('turn_id') or '').strip()
    call_turn_id = str(turn_id or '').strip()
    turn_match = (not call_turn_id) or (not state_turn_id) or (call_turn_id == state_turn_id)
    contract = state.get('contract') or {}
    capture_status = str(contract.get('capture_status') or '')
    source = contract.get('source')
    raw_text = source.get('original_text') if isinstance(source, dict) and isinstance(source.get('original_text'), str) else ''

    if not turn_match:
        return {
            'has_state': True, 'trusted': False, 'turn_match': False,
            'write_allowed': False, 'cross_hop_allowed': False, 'allow_nudge': False,
            'denied_save': False, 'read_only': False, 'correction_only': False, 'explain_only': False,
            'has_deliverable_creation': False,
            'reason': 'turn_mismatch',
            'directive': parse_save_directive(''), 'task': dict(contract.get('current_task') or {}),
            'raw_text': '', 'turn_id': state_turn_id,
        }

    if (capture_status in {'untrusted_source', 'missing_turn_id', 'delegated_read_only'}
            or not isinstance(source, dict) or not raw_text.strip()):
        blocked_write = capture_status == 'delegated_read_only'
        return {
            'has_state': True, 'trusted': False, 'turn_match': True,
            'write_allowed': not blocked_write, 'cross_hop_allowed': False, 'allow_nudge': False,
            'denied_save': False, 'read_only': blocked_write, 'correction_only': False, 'explain_only': False,
            'has_deliverable_creation': False,
            'reason': capture_status or 'untrusted_source',
            'directive': parse_save_directive(''), 'task': dict(contract.get('current_task') or {}),
            'raw_text': '', 'turn_id': state_turn_id,
        }

    cache_key = (state_turn_id, str(source.get('text_sha256') or ''), active_agent(session_id) or '')
    cached = state.get('_turn_write_auth_cache')
    if isinstance(cached, tuple) and cached[0] == cache_key:
        directive, det_task = cached[1], cached[2]
    else:
        directive = parse_save_directive(raw_text)
        _, det_task, _ = extract_task(source, {}, selected_agent=active_agent(session_id) or '')
        state['_turn_write_auth_cache'] = (cache_key, directive, det_task)

    contract_task = contract.get('current_task') or {}
    merged_task = {**det_task, **{k: v for k, v in contract_task.items() if v not in (None, '', False)}}
    # 明确合并双方布尔风控标志（任一确定性提取判为只读/仅纠正即生效，弥补自带协议跳过胶囊提取的空洞）。
    read_only = bool(contract_task.get('read_only') or det_task.get('read_only'))
    correction_only = bool(contract_task.get('correction_only') or det_task.get('correction_only'))
    merged_task['read_only'] = read_only
    merged_task['correction_only'] = correction_only

    denied_save = not directive.get('auto_allowed', True)
    explain_only = bool(directive.get('explain_only') and not directive.get('has_edit_or_write'))
    explicit_save = bool(directive.get('explicit_save'))
    direct_body = directive.get('direct_text') or ''
    # 明确区分“先读取原书再交付/写出逐章摘要或稿件”与纯只读核查，避免误杀“请完整读取原书，交付/写出逐章摘要”。
    has_deliverable_creation = bool(
        merged_task.get('creative')
        or (
            not explain_only
            and re.search(
                r'(?:交付|写出|编写|撰写|创作|生成|输出|整理|拆解|拆出|续写|改写|修改|修订|继续|接着)'
                r'[^。！？\n]{0,32}?'
                r'(?:逐章摘要|分章摘要|拆书摘要|分集细纲|单集细纲|改编大纲|全书大纲|大纲|细纲|章纲|卷纲|总纲|梗概|'
                r'小说正文|章节正文|剧本|正文|设定档案|人物小传|冷读|批次审查|审查报告|分析报告|上架资料|第[零〇一二三四五六七八九十百千两\d]+[集章回])',
                direct_body,
            )
        )
    )
    if has_deliverable_creation and not denied_save and not correction_only:
        read_only = False
        merged_task['read_only'] = False

    reason = ''
    if denied_save:
        reason = 'save_denied_by_user'
    elif correction_only:
        reason = 'correction_only_turn'
    elif read_only and not explicit_save:
        reason = 'read_only_turn'
    elif explain_only and not explicit_save:
        reason = 'explain_only_turn'

    write_allowed = not bool(reason)
    return {
        'has_state': True, 'trusted': True, 'turn_match': True,
        'write_allowed': write_allowed, 'cross_hop_allowed': write_allowed, 'allow_nudge': write_allowed,
        'denied_save': denied_save, 'read_only': read_only,
        'correction_only': correction_only, 'explain_only': explain_only,
        'has_deliverable_creation': has_deliverable_creation,
        'reason': reason, 'directive': directive, 'task': merged_task,
        'raw_text': raw_text, 'turn_id': state_turn_id,
    }


def _extract_books(text):
    if not isinstance(text, str):
        return set()
    return {m.group(1).strip() for m in _BOOK_TITLE.finditer(text) if m.group(1).strip()}


def _item_title_books(item):
    """仅从稿件标题与正文首行标题的书名号提取作品名，绝不用子串或正文对比引用充当书名证据。"""
    name = str(item.get('name') or '')
    content = str(item.get('content') or '')
    first_line = next((line.strip() for line in content.splitlines() if line.strip()), '')
    return _extract_books(name) | _extract_books(first_line)


def _extract_requested_kind(text):
    if not isinstance(text, str) or not text.strip():
        return None
    hits = [kind for kind, pattern in _REQ_KIND_PATTERNS if re.search(pattern, text)]
    unique = list(dict.fromkeys(hits))
    return unique[0] if len(unique) == 1 else None


def _format_only_normalize(text):
    """仅归一化换行、行尾空白、独立水平分隔线与连续空行；严禁截断任何标题或语义段落。"""
    if not isinstance(text, str):
        return ''
    lines = []
    for raw in text.replace('\r\n', '\n').replace('\r', '\n').splitlines():
        line = raw.rstrip()
        if line.strip() in {'---', '***', '___'}:
            continue
        if not line.strip():
            if lines and lines[-1] != '':
                lines.append('')
            continue
        lines.append(line)
    while lines and lines[-1] == '':
        lines.pop()
    return '\n'.join(lines).strip()


def _verified_turn_key(turn):
    source = (turn or {}).get('source') or {}
    uid = source.get('message_uid')
    if isinstance(uid, str) and uid.strip():
        return f'uid:{uid.strip()}'
    row_id = source.get('message_row_id')
    if isinstance(row_id, int) and row_id > 0:
        return f'row:{row_id}'
    return ''


def _pending_delivery_continuation(turns):
    """上一轮确有明确交付诉求（且未禁存、未改写、未新写）时，返回该轮解析结果，供本轮简短重试继承目标书名、章号与类型。"""
    if len(turns) < 2:
        return None
    prev_directive = parse_save_directive(turns[-2].get('request') or '')
    if (
        prev_directive['auto_allowed']
        and not prev_directive['explain_only']
        and not prev_directive['has_edit']
        and not prev_directive['has_new_write']
        and prev_directive['has_delivery_cue']
    ):
        return prev_directive
    return None


def _load_turn_context(session_id):
    """单次读取 state.db 历史，精确区分本轮属于 historical_save / forbidden / new_creative。"""
    from .agent_delivery import _history, _owner
    from .requirement_control import _current
    state = _current(session_id)
    if not state:
        return {'mode': 'unknown', 'state': None}
    rows = _history(session_id)
    if rows:
        turns = history_turns(session_id, rows=rows)
        turn = current_turn(session_id, state, turns=turns)
    else:
        turns, turn = [], None

    if turn is None:
        # 数据库已有原生历史却无法核对本轮身份（UID/hash 不符）时一律 fail-closed 拒绝，绝不退回新创作承接。
        if rows:
            return {'mode': 'forbidden', 'state': state}
        # 尚无原生数据库历史（如轻量化新创作单测）时，仅基于当前合同判定是否明确禁止/只读，绝不启用历史原稿回捞。
        contract = state.get('contract') or {}
        req_text = str((contract.get('source') or {}).get('original_text') or '')
        task = contract.get('current_task') or {}
        directive = parse_save_directive(req_text)
        if not directive['auto_allowed'] or task.get('read_only') or directive.get('explain_only') or not directive['direct_text']:
            return {'mode': 'forbidden', 'state': state}
        if directive['has_edit'] or task.get('correction_only'):
            return {'mode': 'forbidden', 'state': state}
        if directive['has_new_write']:
            return {'mode': 'forbidden' if directive['has_delivery_cue'] else 'new_creative', 'state': state}
        if directive['has_delivery_cue']:
            return {'mode': 'historical_save', 'state': state, 'rows': [], 'turns': [], 'turn': None, 'directive': directive, 'owner': _owner(session_id), 'turn_key': ''}
        if task.get('creative'):
            return {'mode': 'new_creative', 'state': state}
        return {'mode': 'forbidden', 'state': state}

    directive = parse_save_directive(turn['request'])
    task = turn.get('task') or {}
    if not directive['auto_allowed'] or task.get('read_only') or directive.get('explain_only') or not directive['direct_text']:
        return {'mode': 'forbidden', 'state': state}
    if directive['has_edit'] or task.get('correction_only'):
        # 明确要求先修改/润色再保存时，必须在本轮流式写出新稿，既不得回捞旧稿，也不得进入空响应参数承接。
        return {'mode': 'forbidden', 'state': state}
    if directive['has_new_write']:
        # 明确要求续写或新写（含“继续写章纲，写完保存成文件”）绝不允许回捞旧稿；
        # 携带保存要求但未流式写出新正文时同样拒绝，避免空响应内联承接绕过流式展示。
        if not directive['has_delivery_cue'] and task.get('creative'):
            return {'mode': 'new_creative', 'state': state}
        return {'mode': 'forbidden', 'state': state}
    inherited_directive = None
    if not directive['has_delivery_cue']:
        if directive['is_retry_prompt']:
            inherited_directive = _pending_delivery_continuation(turns)
        if inherited_directive is None:
            # 纯闲聊、致谢、评价问答或非交付的新创作请求不自动授予历史保存权。
            if task.get('creative'):
                return {'mode': 'new_creative', 'state': state}
            return {'mode': 'forbidden', 'state': state}
        # 简短重试继承上一轮点名的书名、章号与类型目标，防止先甲后乙时保存甲失败后重试误存乙。
        directive = {
            **directive,
            'books': list(inherited_directive['books']),
            'direct_text': inherited_directive['direct_text'],
            'wants_latest': inherited_directive['wants_latest'],
        }
    owner = _owner(session_id)
    if not owner:
        return {'mode': 'forbidden', 'state': state}
    assistant_request_map = {aid: t['request'] for t in turns for aid in t['assistant_ids']}
    return {
        'mode': 'historical_save',
        'state': state,
        'rows': rows,
        'turns': turns,
        'turn': turn,
        'directive': directive,
        'owner': owner,
        'assistant_request_map': assistant_request_map,
        'turn_key': _verified_turn_key(turn),
    }


def _row_truncation_blocks_target(row, prev_user_request, *, req_books, req_units, user_named_target, wants_latest):
    """判定某条截断/异常助手消息是否阻断继续向前捞取旧稿：无明确点名、要求最新、或截断消息/其来源请求指向同一目标时均阻断。"""
    if not user_named_target or wants_latest:
        return True
    from .reply_text import _named_unit_numbers
    probe_text = f"{prev_user_request or ''}\n{row.get('content') or ''}"
    probe_books = _extract_books(probe_text)
    probe_units = _named_unit_numbers(probe_text)
    if req_books and probe_books and (req_books & probe_books):
        if not req_units or not probe_units or (req_units & probe_units):
            return True
    if req_units and probe_units and (req_units & probe_units):
        if not req_books or not probe_books or (req_books & probe_books):
            return True
    return False


def _item_matches_user_constraints(item, candidate, *, req_books, req_units, req_kind):
    from .reply_text import _candidate_heading_units
    if req_kind and item.get('kind') != req_kind:
        return False
    if req_books:
        title_books = _item_title_books(item)
        if not title_books or not (req_books <= title_books):
            return False
    if req_units:
        cand_units = _candidate_heading_units(candidate)
        if not cand_units or cand_units != req_units:
            return False
    return True


def _item_matches_tool_constraints(item, candidate, *, tool_books, tool_units, tool_kind, target_name):
    from .reply_text import _candidate_heading_units, _target_matches
    if tool_kind and item.get('kind') != tool_kind:
        return False
    if tool_books:
        title_books = _item_title_books(item)
        if not title_books or not (tool_books <= title_books):
            return False
    if tool_units:
        cand_units = _candidate_heading_units(candidate)
        if not cand_units or cand_units != tool_units:
            return False
    elif target_name:
        if not _target_matches(target_name, candidate):
            return False
    return True


def _is_delivery_followup_note(text, prev_user_text, *, had_failed_doc_tool=False):
    """判断一条无稿件的助手说明是否属于同一交付任务内的失败/进度收尾说明，允许继续向前找最近完整原稿。"""
    from .reply_text import work_note
    if not isinstance(text, str) or not text.strip():
        return False
    prev_dir = parse_save_directive(prev_user_text)
    if not prev_dir['auto_allowed'] or prev_dir['has_edit'] or prev_dir['has_new_write']:
        return False
    if prev_dir['direct_text'] and starts_new_task(prev_dir['direct_text']):
        return False
    if not (prev_dir['has_delivery_cue'] or prev_dir['is_retry_prompt'] or had_failed_doc_tool):
        return False
    return bool(had_failed_doc_tool or _DELIVERY_FAILURE_NOTE.search(text) or work_note(None, text))


def resolve_historical_save(session_id, *, target_name=None, target_kind=None, novel=False, provided_content=None, call_turn_id=''):
    """统一历史原稿保存解析（单次读库）：
    返回 dict: {'mode': 'historical_save'|'forbidden'|'new_creative'|'unknown', 'match': dict|None, 'turn_key': str}。
    1. 统一区分最终成稿结束、正常工具步骤与异常截断，落实截断屏障；
    2. 在同一交付任务内允许跳过失败说明/进度收尾继续找到最近唯一完整展示稿件，遇到新任务/截断/歧义/较新不符正文即止；
    3. 交叉核对工具参数与纯排版一致的 provided_content，并返回唯一可信历史正文与已验证本轮键。
    """
    from .agent_delivery import _manuscripts
    from .reply_text import _extract_manuscript, _named_unit_numbers, work_note
    ctx = _load_turn_context(session_id)
    mode = ctx['mode']
    if mode != 'historical_save':
        return {'mode': mode, 'match': None, 'turn_key': ''}

    state = ctx['state']
    state_turn_id = str((state or {}).get('turn_id') or '')
    if call_turn_id and state_turn_id and str(call_turn_id) != state_turn_id:
        return {'mode': 'historical_save', 'match': None, 'turn_key': ''}
    turn_key = ctx.get('turn_key') or ''
    if not turn_key or not ctx.get('rows'):
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    directive = ctx['directive']
    rows = ctx['rows']
    assistant_request_map = ctx.get('assistant_request_map') or {}

    req_books = set(directive['books'])
    req_units = _named_unit_numbers(directive['direct_text'])
    req_kind = _extract_requested_kind(directive['direct_text'])
    wants_latest = bool(directive.get('wants_latest'))

    tool_books = _extract_books(target_name or '')
    tool_units = _named_unit_numbers(target_name)
    tool_kind = target_kind if target_kind in {'outline', 'script', 'novel', 'analysis', 'document'} else None

    if req_books and tool_books and not (req_books & tool_books):
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}
    if req_units and tool_units and req_units != tool_units:
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}
    if req_kind and tool_kind and req_kind != tool_kind:
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    user_named_target = bool(req_books or req_units)
    norm_provided = _format_only_normalize(provided_content) if provided_content is not None else None
    if provided_content is not None and not norm_provided:
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    # 为每条消息预先记录其所属人类用户原话与同轮是否出现过失败的“保存”回执（严格绑定 tool_call_id 对应的 action=='save'，
    # 读稿/列表失败绝不当成保存失败）。
    prev_user_by_idx = {}
    turn_failed_save_by_idx = {}
    last_user_text = ''
    turn_has_failed_save = False
    save_call_ids = set()
    for idx, r in enumerate(rows):
        if r.get('role') == 'user' and not r.get('display_kind') and not r.get('_compressed_summary'):
            last_user_text = str(r.get('content') or '')
            turn_has_failed_save = False
            save_call_ids = set()
        elif r.get('role') == 'assistant':
            for call in _object(r.get('tool_calls')) or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get('function') or {}
                if fn.get('name') == 'drama_agent_document' and call.get('id'):
                    c_args = _object(fn.get('arguments'))
                    if isinstance(c_args, dict) and c_args.get('action') == 'save':
                        save_call_ids.add(call['id'])
        elif r.get('role') == 'tool' and r.get('tool_name') == 'drama_agent_document':
            if r.get('tool_call_id') in save_call_ids:
                payload = _object(r.get('content'))
                if isinstance(payload, dict) and payload.get('ok') is False:
                    turn_has_failed_save = True
        prev_user_by_idx[idx] = last_user_text
        turn_failed_save_by_idx[idx] = turn_has_failed_save

    # 第一步：从新到旧扫描当前会话谱系内的助手消息，严格落实异常截断屏障，并定位唯一最新版本来源。
    saw_any_assistant = False
    chosen_row = None
    chosen_item = None
    chosen_candidate = ''
    chosen_idx = -1
    chosen_items_count = 0

    for idx in range(len(rows) - 1, -1, -1):
        row = rows[idx]
        if row.get('role') != 'assistant' or row.get('display_kind') or row.get('_compressed_summary'):
            continue
        finish_reason = row.get('finish_reason')
        if finish_reason in TOOL_STEP_FINISH_REASONS:
            # 正常工具调用步骤既不触发截断屏障，也绝不作为最终成稿正文（即使 tool_calls 字段为空）。
            continue
        if finish_reason not in FINAL_TEXT_FINISH_REASONS:
            if not saw_any_assistant or _row_truncation_blocks_target(
                row, prev_user_by_idx.get(idx, ''),
                req_books=req_books, req_units=req_units,
                user_named_target=user_named_target, wants_latest=wants_latest,
            ):
                return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}
            saw_any_assistant = True
            continue
        if row.get('tool_calls') or not isinstance(row.get('content'), str) or not row.get('content').strip():
            continue
        # 同一对话谱系内（即使中途切过助手版本）正常展示给用户看过的正文都属于已展示历史原稿。
        source_user_msg = assistant_request_map.get(str(row.get('id')), prev_user_by_idx.get(idx, ''))
        items = _manuscripts(row['content'], source_user_msg)
        if not items:
            if _is_delivery_followup_note(
                row['content'],
                source_user_msg,
                had_failed_doc_tool=turn_failed_save_by_idx.get(idx, False),
            ):
                # 同一交付任务内的失败说明/道歉收尾不阻断继续向前找最近完整原稿。
                continue
            saw_any_assistant = True
            if not user_named_target or wants_latest:
                return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}
            continue
        saw_any_assistant = True
        user_matched = []
        for item_idx, item in enumerate(items):
            candidate = _extract_manuscript(item['content'], novel=novel)
            if len(candidate) < 40 or work_note(req_kind or item.get('kind'), candidate):
                continue
            if _item_matches_user_constraints(item, candidate, req_books=req_books, req_units=req_units, req_kind=req_kind):
                user_matched.append((item_idx, item, candidate))
        if len(user_matched) > 1:
            # 用户原话在最新命中消息中存在多份候选歧义，绝不允许模型参数自行挑选。
            return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}
        if len(user_matched) == 1:
            chosen_row = row
            chosen_idx, chosen_item, chosen_candidate = user_matched[0]
            chosen_items_count = len(items)
            break
        if not user_named_target or wants_latest:
            return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    if chosen_row is None or chosen_item is None:
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    # 第二步：仅对这唯一确定的最新版本来源核对模型工具参数与 provided_content；不符直接拒绝，绝不继续向前捞旧版。
    if not _item_matches_tool_constraints(
        chosen_item, chosen_candidate,
        tool_books=tool_books, tool_units=tool_units, tool_kind=tool_kind,
        target_name=target_name,
    ):
        return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    if norm_provided is not None:
        norm_item = _format_only_normalize(chosen_item['content'])
        norm_cand = _format_only_normalize(chosen_candidate)
        norm_row = _format_only_normalize(chosen_row['content']) if chosen_items_count == 1 else None
        if norm_provided != norm_item and norm_provided != norm_cand and (norm_row is None or norm_provided != norm_row):
            return {'mode': 'historical_save', 'match': None, 'turn_key': turn_key}

    return {
        'mode': 'historical_save',
        'turn_key': turn_key,
        'match': {
            'source_msg_id': str(chosen_row.get('id')),
            'item_index': chosen_idx,
            'kind': chosen_item.get('kind'),
            'name': chosen_item.get('name'),
            'content': chosen_candidate,
            'digest': hashlib.sha256(chosen_candidate.encode('utf-8')).hexdigest()[:24],
        },
    }


def resolve_historical_manuscript(session_id, *, target_name=None, target_kind=None, novel=False, provided_content=None, call_turn_id=''):
    return resolve_historical_save(
        session_id,
        target_name=target_name,
        target_kind=target_kind,
        novel=novel,
        provided_content=provided_content,
        call_turn_id=call_turn_id,
    )['match']


def historical_save_allowed(session_id, content, *, target_name=None, target_kind=None, novel=False):
    """兼容旧签名：判断本次历史原稿保存是否允许，内部统一走 resolve_historical_save。"""
    return resolve_historical_manuscript(
        session_id,
        target_name=target_name,
        target_kind=target_kind,
        novel=novel,
        provided_content=content,
    ) is not None
