"""把要求清单、设定库、真实读取及稿件验收接入同一轮工具链，每份稿件最多定向返修一次。

要求来自 ``ledger``（用户亲口提出、经引文校验的条目），不再从用户原话用正则推断；
本模块只负责本轮的读取证据、确定性检查与返修预算。
"""
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
import hashlib
import logging
import json
import os
import re
from threading import RLock

from hermes_constants import hermes_home_key
from plugins.plugin_storage import plugin_db
from . import ledger, story_bible
from .creative_scope import scope_for
from .requirement_checks import check_draft, ending_boundaries
from .task_requirement_extract import _authored_request, source_for_turn
from .requirement_policy import source_world_requirements
from . import requirement_revision

_LOCK=RLock()
_TURNS={}
_MAX_DRAFTS=2
# 附件 SHA-256 按 (规范路径, 设备号, inode, 大小, mtime_ns) 有界缓存，避免每轮重复读取数 MB 附件重算哈希。
_FILE_HASH_CACHE_MAX=256
_FILE_HASH_CACHE: OrderedDict[tuple, str | None] = OrderedDict()


def _reply_only_requirement(requirement):
    """识别应由回复卡片满足的下一步要求，不把它误判为稿件正文缺陷。

    ``studio-suggestions`` 是交付协议的一部分。员工说“剧本结尾给出下一步建议”
    时，建议出现在正文下方的下一步卡片中；把这条回复要求送进稿件语义审稿会
    造成稿件永远因“正文里没有建议卡片”而 ``revision_required``。
    """
    if not isinstance(requirement,dict):
        return False
    text=' '.join(str(requirement.get(key) or '') for key in ('text','value','quote','description'))
    return '下一步' in text and ('建议' in text or '卡片' in text)


def _document_contract(contract):
    """返回只包含稿件应满足的要求，保留回复级要求给收尾卡片处理。"""
    rows=[row for row in contract.get('active_requirements',[]) if not _reply_only_requirement(row)]
    semantic=[row for row in contract.get('semantic_requirements',[]) if not _reply_only_requirement(row)]
    return {**contract,'active_requirements':rows,'semantic_requirements':semantic}


def revision_base(session_id,kind):
    """本轮上一稿未通过核验时返回其正文，供“只重写未达标的几集”合并回整批稿件。"""
    state=_current(session_id)
    last=state and state.get('last')
    if not last or last.get('kind')!=kind or (last.get('report') or {}).get('status')=='pass':
        return None
    return last.get('content')


def _tables(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS requirement_reads (session_id TEXT NOT NULL,identity TEXT NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(session_id,identity))')


def _key(sid):
    return hermes_home_key(),sid


def _current(sid):
    with _LOCK:
        value=_TURNS.get(_key(sid))
        if value is not None:
            return value
        # 压缩只能沿原生验证过的祖先继承同轮状态，不能借其他分支重开修订。
        for ancestor in reversed(_scope_sessions(sid)[:-1]):
            value=_TURNS.get(_key(ancestor))
            if value is not None:
                _TURNS[_key(sid)]=value
                del _TURNS[_key(ancestor)]
                value['contract']={**value['contract'],'session_id':sid}
                if value.get('baseline'):
                    value['baseline']={**value['baseline'],'session_id':sid}
                return value
        return None


def _draft_text(text):
    return re.sub(r'```studio-suggestions\s*[\s\S]*?```','',text or '').strip()


def _baseline(history, contract):
    for row in reversed(history[:-1]):
        content=row.get('content')
        if row.get('role')=='assistant' and isinstance(content,str) and re.search(r'(?m)^\s*(?:[#*]*\s*)?第\s*\d+\s*集',content):
            text=_draft_text(content)
            return {'content':text,'content_sha256':hashlib.sha256(text.encode()).hexdigest(),
                    'home_key':contract['home_key'],'session_id':contract['session_id'],'source':'当前会话上一稿'}
    return None


def _source_baseline(contract):
    """Use a complete manuscript pasted in the current user turn as the edit baseline.

    An edit request may include the source text inline instead of referring to a saved
    document.  That text is already user supplied and session scoped, so requiring a
    second ``drama_agent_document.read`` makes legitimate edits report
    ``missing_or_foreign_baseline``.  Stop before the trailing edit instructions; those
    instructions are requirements, not part of the manuscript.
    """
    source = contract.get('source') or {}
    raw = source.get('original_text')
    if not isinstance(raw, str) or not raw.strip():
        return None
    if not re.search(r'原稿|以下是|如下|在这个基础上|按下面内容|根据下面|粘贴', raw):
        return None
    from .requirement_checks import _episodes
    heading_pattern = re.compile(r'第\s*(?:\d{1,4}|[零〇一二两三四五六七八九十百千]{1,6})\s*集')
    candidates = []
    for match in heading_pattern.finditer(raw):
        if not re.search(r'\n(?:\s*\d{1,4}[-—.]\d{1,4}|\s*(?:人物|△|▲|场景)|\s*[^\n]{1,20}[：:])', raw[match.end():match.end() + 400]):
            continue
        line_start = raw.rfind('\n', 0, match.start()) + 1
        prefix = raw[line_start:match.start()].strip()
        # A heading on its own line is the strongest source boundary.  A heading after
        # “以下是原稿：” is also valid; an inline instruction such as “修改第3集” is not.
        rank = 0 if not prefix else 1 if re.search(r'(?:原稿|正文|稿件|如下)\s*[:：]?', prefix) else 2
        candidates.append((rank, match.start(), match))
    start = min(candidates, key=lambda item: (item[0], item[1]))[2] if candidates else None
    if not start:
        return None
    text = raw[start.start():].strip()
    # Common inline edit instructions follow the pasted manuscript on the same turn.
    cut = re.search(r'\n[^\n]{0,16}集在这个基础上(?:扩充|扩写|精简|修改|重写)|\n(?:再次强调|请(?:精简|扩充|修改|重写))', text)
    if cut:
        text = text[:cut.start()].rstrip()
    if not _episodes(text) or len(text) < 24:
        return None
    return {
        'content': text,
        'content_sha256': hashlib.sha256(text.encode()).hexdigest(),
        'home_key': contract.get('home_key'),
        'session_id': contract.get('session_id'),
        'source': '当前用户消息中的原稿',
    }


def _owned_baseline(baseline,reads):
    if not baseline or baseline.get('document_id'):return baseline
    matching=[row for row in reads if row.get('document_id') and row.get('content_sha256')==baseline.get('content_sha256')
              and row.get('home_key')==baseline.get('home_key') and row.get('session_id')==baseline.get('session_id')]
    # 阅读账本按最近真实读取排序；全文和版本都验证后才补齐直接前版身份。
    verified=_read_baseline(matching)
    return {**baseline,'document_id':verified['document_id']} if verified else baseline


def _saved_baseline(session_id):
    """按当前会话确切稿件归属（document_owner）跨压缩谱系找回最新已保存分集稿件；归属未确定时不放宽到其他 Agent。"""
    from .capability_selection import document_owner
    try:
        owner = document_owner(session_id)
    except PermissionError:
        return None
    if not owner:
        return None
    sessions = _scope_sessions(session_id) or [session_id]
    placeholders = ','.join('?' for _ in sessions)
    with closing(plugin_db('jubao-drama')) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='agent_documents'").fetchone():
            return None
        rows = conn.execute(
            f"SELECT id,content FROM agent_documents WHERE session_id IN ({placeholders}) AND agent_id=? ORDER BY rowid DESC LIMIT 20",
            (*sessions, owner),
        ).fetchall()
    from .requirement_checks import _episodes
    for identifier, content in rows:
        if not isinstance(content, str) or not _episodes(content):
            continue
        return {'content': content, 'content_sha256': hashlib.sha256(content.encode()).hexdigest(),
                'document_id': identifier, 'home_key': hermes_home_key(),
                'session_id': session_id, 'source': '当前会话已保存稿件'}
    return None


def _initial_baseline(history,contract):
    reads=_read_evidence(contract['session_id'])
    inline = _source_baseline(contract) if (contract.get('current_task') or {}).get('edit_range') else None
    return (inline
            or (_saved_baseline(contract['session_id']) if (contract.get('current_task') or {}).get('edit_range') else None)
            or _owned_baseline(_baseline(history,contract),reads)
            or _read_baseline(reads))


def _ending_context(state):
    value=(state['contract'].get('current_task') or {}).get('edit_range') or {}
    if value.get('part')!='ending':return ''
    policy=('\n【只改结尾的宿主执行边界】\n用户仅授权修改结尾。以下origin=host_boundary是宿主保守解释，'
            '不是用户说过“4段”。默认最多4个末尾非空段落，限最后一场且不超过正文末20%，其前原文原样保留；'
            '不得为润色结尾重新措辞前文。若确需改更早部分，只报告所需扩大范围，不能自行改。')
    baseline=state.get('baseline')
    if not baseline:return policy+'请先读取当前原稿；核验会返回可修改原文及锁定前缀。'
    return policy+'\n'+json.dumps(ending_boundaries(baseline['content'],value),ensure_ascii=False)


def _snapshot(user_message,history,session_id,turn_id,source=None):
    """本轮核验合同 = 要求清单的生效条目 + 经来源校验的本轮用户原话。"""
    from agent.delegation_context import is_delegated_child_context
    scope=scope_for(session_id)
    contract=ledger.check_contract(scope,session_id,turn_id)
    contract['scope_id']=scope
    if not isinstance(turn_id,str) or not turn_id or len(turn_id)>512:
        contract['capture_status']='missing_turn_id'
    elif is_delegated_child_context():
        contract['capture_status']='delegated_read_only'
    else:
        if source is None:
            from .task_requirement_extract import source_for_delegation_completion
            source = source_for_delegation_completion(user_message, history, session_id, turn_id)
        source = source if source is not None else source_for_turn(user_message,history,turn_id)
        if source is None:
            contract['capture_status']='untrusted_source'
        else:
            contract['source']=source
    return contract


def pre_llm_call(*,user_message='',conversation_history=None,session_id='',turn_id='',**_kwargs):
    """登记本轮核验状态；要求与设定由创作胶囊注入，这里只在“只改结尾”时补充宿主边界。

    本轮先不进入强制核验：只有模型实际保存或核验稿件时才按本轮要求审稿，普通问答不被要求调用稿件工具。
    """
    if not session_id:return None
    snapshot=_snapshot(user_message,conversation_history or [],session_id,turn_id)
    from .continuation_context import bind_contract, render as continuation_context
    snapshot=bind_contract(snapshot,user_message=user_message,conversation_history=conversation_history or [],
                           session_id=session_id,turn_id=turn_id)
    from .agent_delivery import native_delivery_input, mark_managed_input
    delivery_input=native_delivery_input(user_message,conversation_history or [])
    with _LOCK:
        current=_TURNS.get(_key(session_id))
        if not current or current['turn_id']!=turn_id:
            _TURNS[_key(session_id)]={'contract':snapshot,'turn_id':turn_id,'active':False,
                'last':None,'validation_lock':RLock(),'baseline':_initial_baseline(conversation_history or [],snapshot)}
        state=_TURNS[_key(session_id)]
        state.update(contract=snapshot,untrusted_creative=False,delivery_input=delivery_input)
    mark_managed_input(session_id,delivery_input)
    ending='\n\n'.join(filter(None,[_ending_context(state),continuation_context(snapshot)]))
    from .agent_profiles import own_protocol
    # 自带协议的 Agent 用自己的确认词与断点规则推进，不接收宿主的续写/只改结尾合同。
    if own_protocol(session_id):return None
    return {'context':ending} if ending else None


def _same_contract_word_scope(row, constraint):
    if row.get('kind') != 'min_words' or row.get('origin') == 'default_policy':
        return False
    value = row.get('value') or {}
    scope = row.get('scope') or {}
    expected_unit = 'per_episode' if constraint.get('unit') == 'per_episode' else 'whole_document'
    return (
        value.get('unit') == expected_unit
        and (scope.get('episodes') or None) == constraint.get('episodes')
        and scope.get('target', 'script') == constraint.get('target', 'script')
    )


def _merge_sync_deterministic_rules(fresh, contract, session_id, *, turn_extracted, is_extraction_pending):
    """对照本轮可信原话补齐确定性硬规则：
    - 提取未落库前：同步合并字数、全剧集数与文风（避免等待 25 秒或短稿误通过）；
    - 提取无论是否落库：始终按去重与取消语义补齐本次交付范围、修改范围及按编号引用的来源义务
      （模型返回空操作或提取降级时，ledger._hard_fallback 不会写入这三类本轮规则）。
    """
    rows = list(fresh.get('active_requirements') or [])
    task = dict(fresh.get('current_task') or {})
    source = contract.get('source') or {}
    original = source.get('original_text')
    if contract.get('capture_status') != 'captured' or not isinstance(original, str) or not original.strip():
        return rows, task
    clean_text = ledger._strip_control(original)
    from .agent_profiles import active_agent
    from .task_requirement_extract import extract as extract_task

    det_ops, det_task, _det_pending = extract_task(
        source, task, selected_agent=active_agent(session_id) or ''
    )
    cancelled_kinds = {op.get('kind') for op in det_ops if op.get('action') == 'cancel' and op.get('kind')}
    if not turn_extracted:
        if is_extraction_pending and 'min_words' in cancelled_kinds:
            rows = [row for row in rows if row.get('kind') != 'min_words']

        det_rules = ledger._deterministic_rules(clean_text)
        for index, (quote, lifetime, constraint) in enumerate(det_rules):
            kind = constraint.get('kind')
            if kind == 'min_words':
                value = {k: constraint[k] for k in ('metric', 'unit', 'minimum', 'maximum')}
                value['unit'] = 'per_episode' if value['unit'] == 'per_episode' else 'whole_document'
                row_scope = {
                    'lifetime': 'turn' if lifetime == 'turn' else 'conversation',
                    'episodes': constraint.get('episodes'),
                    'document_id': None,
                    'target': constraint.get('target', 'script'),
                }
                if row_scope['target'] == 'script' and not row_scope['episodes']:
                    rows = [row for row in rows if row.get('id') != 'default-script-length']
                rows = [row for row in rows if not _same_contract_word_scope(row, constraint)]
                subject = 'length'
            elif kind == 'series_length':
                value = {'total': constraint['total']}
                row_scope = {'lifetime': 'conversation', 'episodes': None, 'document_id': None}
                rows = [row for row in rows if row.get('kind') != 'series_length']
                subject = 'episodes'
            elif kind == 'prose_style':
                value = {'rule': constraint['rule']}
                row_scope = {'lifetime': 'conversation', 'episodes': None, 'document_id': None}
                rows = [row for row in rows if row.get('kind') != 'prose_style']
                subject = 'style'
            else:
                continue
            identity = 'sync-det-' + hashlib.sha256(
                f"{session_id}|{contract.get('turn_id', '')}|{kind}|{index}|{quote}".encode()
            ).hexdigest()[:16]
            rows.append({
                'id': identity, 'kind': kind, 'value': value, 'scope': row_scope,
                'quote': quote, 'subject': subject, 'status': 'active', 'origin': 'user_text',
            })

    existing_kinds = {row.get('kind') for row in rows if row.get('status', 'active') == 'active'}
    for index, op in enumerate(det_ops):
        if op.get('action') != 'set':
            continue
        op_kind = op.get('kind')
        if op_kind in cancelled_kinds:
            continue
        if op_kind in {'edit_range', 'episode_range'}:
            if op_kind in existing_kinds:
                continue
            identity = 'sync-det-' + hashlib.sha256(
                f"{session_id}|{contract.get('turn_id', '')}|{op_kind}|{index}|{op.get('quote', '')}".encode()
            ).hexdigest()[:16]
            rows.append({
                'id': identity, 'kind': op_kind, 'value': deepcopy(op.get('value')),
                'scope': deepcopy(op.get('scope') or {'lifetime': 'turn', 'episodes': None, 'document_id': None}),
                'quote': op.get('quote', ''), 'subject': op.get('subject') or op_kind,
                'status': 'active', 'origin': 'user_text',
            })
            existing_kinds.add(op_kind)
            if op_kind == 'edit_range' and not task.get('edit_range'):
                task['edit_range'] = deepcopy(op.get('value'))
            elif op_kind == 'episode_range' and not task.get('episode_range'):
                task['episode_range'] = deepcopy(op.get('value'))
        elif op_kind == 'source_read':
            value = op.get('value')
            if isinstance(value, dict) and not any(
                row.get('kind') == 'source_read' and row.get('value') == value for row in rows
            ):
                identity = 'sync-det-' + hashlib.sha256(
                    f"{session_id}|{contract.get('turn_id', '')}|source_read|{index}|{json.dumps(value, sort_keys=True, ensure_ascii=False)}".encode()
                ).hexdigest()[:16]
                rows.append({
                    'id': identity, 'kind': 'source_read', 'value': deepcopy(value),
                    'scope': deepcopy(op.get('scope') or {'lifetime': 'turn', 'episodes': None, 'document_id': None}),
                    'quote': op.get('quote', ''), 'subject': 'source_read',
                    'status': 'active', 'origin': 'user_text',
                })
    for flag in ('read_only', 'correction_only'):
        if det_task.get(flag):
            task[flag] = True
    return rows, task


def _refresh_contract(state,session_id):
    """核验在同一快照读取已提交清单与提取状态，并同步补齐本轮可信确定性硬规则，绝不阻塞等待后台提取线程。"""
    contract=state['contract']
    scope=contract.get('scope_id') or scope_for(session_id)
    turn_id=state.get('turn_id') or ''
    fresh,turn_extracted=ledger.check_contract_snapshot(scope,session_id,turn_id)
    is_extraction_pending=bool(not turn_extracted and ledger.extraction_pending(scope))
    merged_rows,merged_task=_merge_sync_deterministic_rules(
        fresh,contract,session_id,turn_extracted=turn_extracted,is_extraction_pending=is_extraction_pending
    )
    kept=[row for row in contract.get('active_requirements',[]) if row.get('subject')=='current_user_request']
    updated={**contract,**{key:fresh[key] for key in ('active_requirements','semantic_requirements','current_task','revision')}}
    updated['active_requirements']=[*merged_rows,*kept]
    updated['semantic_requirements']=[*fresh['semantic_requirements'],*kept]
    updated['current_task']=merged_task
    updated['extraction_pending']=is_extraction_pending
    if contract.get('current_task',{}).get('creative'):
        updated['current_task']={**updated['current_task'],**{k:v for k,v in contract['current_task'].items()
                                                              if k not in updated['current_task']}}
    state['contract']=updated
    from .delivery_authorization import apply_contract
    apply_contract(state)
    from .continuation_context import apply_contract as apply_continuation
    state['contract']=apply_continuation(state['contract'])


def _scope_sessions(sid):
    from .creative_scope import lineage
    return lineage(sid)


def observe_result(tool_name,args,result,session_id):
    state=_current(session_id)
    if not state or state['contract'].get('capture_status')!='captured':return
    try:payload=json.loads(result) if isinstance(result,str) else result
    except (TypeError,ValueError):return
    if not isinstance(payload,dict) or payload.get('ok') is not True:return
    source=None
    if tool_name=='drama_material_import':
        material=payload.get('material') or {}
        source={'path':args.get('path'),'file_sha256':material.get('sha256'),'content_sha256':material.get('content_sha256'),
            'text':material.get('text',''),'start_char':material.get('start_char',material.get('source_start_char',0)),'end_char':material.get('end_char',material.get('source_end_char')),
            'characters':material.get('characters',material.get('source_characters'))}
        # 整表分页同样保留表身份，不能把另一张表的全文当作指定原稿已读。
        source.update({key:material[key] for key in ('sheet','sheet_visibility','read_sheets','unread_sheets','workbook_coverage_complete') if key in material})
        source['coverage_complete']=_valid_page(source)
        if material.get('mode')=='cells':
            source.update(sheet=material.get('sheet'),range=material.get('cell_range'),
                cells=[{**c,'cell':c['address']} for c in material.get('cells',[]) if isinstance(c,dict) and 'address' in c],
                coverage_complete=material.get('coverage_complete') is True)
    elif tool_name=='drama_agent_document' and args.get('action')=='read':
        doc=payload.get('document') or {}
        source={'document_id':doc.get('id'),'content_sha256':payload.get('content_sha256'),
            'text':doc.get('content',''),'start_char':payload.get('start_char',0),'end_char':payload.get('end_char'),
            'characters':payload.get('characters')}
        source['coverage_complete']=_valid_page(source)
    if source is None:return
    source.update(home_key=hermes_home_key(),session_id=session_id,turn_id=state['turn_id'])
    identity=hashlib.sha256(json.dumps({k:v for k,v in source.items() if k not in {'text','turn_id'}},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with closing(plugin_db('jubao-drama')) as conn:
        _tables(conn);conn.execute('INSERT OR REPLACE INTO requirement_reads VALUES(?,?,?)',(session_id,identity,json.dumps(source,ensure_ascii=False)));conn.commit()
    if source.get('document_id'):
        state['baseline']=_read_baseline(_read_evidence(session_id)) or state.get('baseline')


def _valid_page(source):
    start,end,total=(source.get(key) for key in ('start_char','end_char','characters'))
    return (all(type(value) is int for value in (start,end,total)) and 0<=start<=end<=total
            and isinstance(source.get('text'),str) and len(source['text'])==end-start)


def _current_file_hash(path):
    """通过安全打开的文件描述符核验对象边界与元数据（含 ctime/nlink），命中摘要缓存时跳过重复全量读取。"""
    import stat as _stat
    from .documents import _path, MAX_FILE_BYTES
    from .security import _DENIED, _parent_descriptor, restricted

    candidate = _path(path, {'.txt', '.md', '.docx', '.xlsx', '.xls', '.xlsm', '.csv', '.pdf'})
    home_key = hermes_home_key()

    def _hash_from_fd(fd: int, *, require_single_link: bool) -> str | None:
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not _stat.S_ISREG(before.st_mode):
                raise PermissionError(_DENIED) if require_single_link else ValueError("材料必须是存在的普通文件，不能是目录或符号链接")
            if require_single_link and before.st_nlink != 1:
                raise PermissionError(_DENIED)
            if before.st_size > MAX_FILE_BYTES:
                return None
            cache_key = (
                home_key, str(candidate), before.st_dev, before.st_ino,
                before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_nlink,
            )
            with _LOCK:
                if cache_key in _FILE_HASH_CACHE:
                    _FILE_HASH_CACHE.move_to_end(cache_key)
                    return _FILE_HASH_CACHE[cache_key]
            data = handle.read(MAX_FILE_BYTES + 1)
            after = os.fstat(handle.fileno())
            digest = hashlib.sha256(data).hexdigest() if len(data) <= MAX_FILE_BYTES else None
            # 仅在读取前后文件元数据完全一致时写入缓存，避免并发修改污染证据。
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink) == (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_nlink
            ):
                with _LOCK:
                    _FILE_HASH_CACHE[cache_key] = digest
                    _FILE_HASH_CACHE.move_to_end(cache_key)
                    while len(_FILE_HASH_CACHE) > _FILE_HASH_CACHE_MAX:
                        _FILE_HASH_CACHE.popitem(last=False)
            return digest

    if not restricted():
        if candidate.is_symlink():
            raise ValueError("材料必须是存在的普通文件，不能是目录或符号链接")
        if not candidate.exists():
            raise FileNotFoundError("资料文件不存在，请核对实际上传或保存的文件。")
        if not candidate.is_file():
            raise ValueError("材料必须是存在的普通文件，不能是目录或符号链接")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(candidate, flags)
        return _hash_from_fd(descriptor, require_single_link=False)

    with _parent_descriptor(candidate) as (directory, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        return _hash_from_fd(descriptor, require_single_link=True)


def _document_versions(lineage):
    with closing(plugin_db('jubao-drama')) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='agent_documents'").fetchone():return {}
        rows=conn.execute('SELECT id,content FROM agent_documents WHERE session_id IN ('+
                          ','.join('?' for _ in lineage)+')',lineage).fetchall()
    return {identifier:(text,hashlib.sha256(text.encode()).hexdigest()) for identifier,text in rows}


def _read_evidence(sid):
    lineage=_scope_sessions(sid)
    with closing(plugin_db('jubao-drama')) as conn:
        _tables(conn)
        rows=conn.execute('SELECT evidence FROM requirement_reads WHERE session_id IN ('+','.join('?' for _ in lineage)+') ORDER BY rowid DESC',lineage).fetchall()
    if not rows:
        return []
    parsed_rows = [json.loads(raw) for raw, in rows]
    needs_docs = any(isinstance(ev, dict) and ev.get('document_id') for ev in parsed_rows)
    results=[];files={};documents=_document_versions(lineage) if needs_docs else {}
    for evidence in parsed_rows:
        if evidence.get('home_key')!=hermes_home_key() or evidence.get('session_id') not in lineage:continue
        if evidence.get('path'):
            path=evidence['path']
            if path not in files:
                try:files[path]=_current_file_hash(path)
                except (OSError,ValueError,TypeError):files[path]=None
            if not files[path] or files[path]!=evidence.get('file_sha256'):continue
        elif evidence.get('document_id'):
            current=documents.get(evidence['document_id'])
            if (not current or current[1]!=evidence.get('content_sha256') or not _valid_page(evidence)
                    or current[0][evidence['start_char']:evidence['end_char']]!=evidence['text']):continue
        else:continue
        evidence['source_session_id']=evidence['session_id'];evidence['session_id']=sid;results.append(evidence)
    return results


def _read_baseline(reads):
    grouped={}
    for row in reads:
        if row.get('document_id') and row.get('coverage_complete'):
            grouped.setdefault((row['document_id'],row['content_sha256']),[]).append(row)
    for (identifier,digest),pages in grouped.items():
        text=''
        for page in sorted(pages,key=lambda row:row['start_char']):
            if page['start_char']>len(text):break
            text+=page['text'][max(0,len(text)-page['start_char']):]
        if len(text)==pages[0]['characters'] and hashlib.sha256(text.encode()).hexdigest()==digest:
            return {'content':text,'content_sha256':digest,'document_id':identifier,
                    'home_key':hermes_home_key(),'session_id':pages[0]['session_id']}
    return None


def _contract_issues(state,session_id):
    contract=state['contract']
    if (contract.get('capture_status')!='captured' or contract.get('home_key')!=hermes_home_key()
            or contract.get('session_id')!=session_id or contract.get('turn_id')!=state['turn_id']):
        return [{'kind':'contract','code':'untrusted_contract','message':'本轮要求来源尚未确认，不能判定通过。'}]
    if contract.get('pending'):
        legacy_pending = (contract.get('bootstrap') or {}).get('pending')
        message = ('历史用户原文的来源或范围尚未完全核实，不能把附件内容或压缩摘要当作要求；草稿已保留，暂不能判定通过。'
                   if legacy_pending else '部分要求的修改或取消范围尚未确认，不能判定全部通过。')
        return [{'kind':'contract','code':'pending_requirements','message':message}]
    if not any(row.get('status','active')=='active' for row in contract.get('active_requirements',[])):
        return [{'kind':'contract','code':'no_active_requirements','message':'本轮没有可核验的明确要求，不能判定全部通过。'}]
    return []


def _source_read_requirements(contract):
    return [row for row in contract.get('active_requirements', [])
            if row.get('kind') == 'source_read' and row.get('status', 'active') == 'active']


def _with_current_source_reads(contract, reads, turn_id):
    """来源义务来自可信用户文件引用或本轮实际读取，不以成功读完为前提。"""
    from agent.context_references import parse_context_references
    from .documents import _path
    def path_key(value):
        try:
            return str(_path(value, {'.txt', '.md', '.docx', '.xlsx', '.xls', '.xlsm', '.csv', '.pdf'}))
        except (ValueError, TypeError, PermissionError):
            return None
    explicit = _source_read_requirements(contract)
    covered = {key for row in explicit if isinstance(row.get('value'), dict)
               and row['value'].get('path') and (key := path_key(row['value']['path'])) is not None}
    references = [ref for ref in parse_context_references((contract.get('source') or {}).get('original_text', ''))
                  if ref.kind == 'file']
    sources = [{'path': ref.target} for ref in references]
    if not references:
        if explicit:
            return contract
        sources = [{key: row[key] for key in ('path', 'document_id') if row.get(key) is not None}
                   for row in reads]
    if not sources or not (contract.get('current_task') or {}).get('creative'):
        return contract
    result = deepcopy(contract)
    seen = set()
    for value in sources:
        if value.get('path') and path_key(value['path']) in covered:
            continue
        identity = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
        if identity in seen:
            continue
        seen.add(identity)
        result['active_requirements'].append({'id': 'source-read-' + identity, 'kind': 'source_read',
            'value': value, 'status': 'active', 'origin': 'runtime_source_reference', 'source_turn_id': turn_id,
            'scope': {'lifetime': 'turn'}, 'quote': '本轮引用的原始资料须有完整且同版本的读取证据。'})
    return result


def _relevant_reads(contract,reads,*,basis_only=False):
    from .documents import _path
    requirements=_source_read_requirements(contract)
    relevant=[]
    for row in reads:
        for requirement in requirements:
            if (requirement.get('origin') == 'runtime_source_reference'
                    and row.get('turn_id') != requirement.get('source_turn_id')):
                continue
            value = requirement.get('value') or {}
            # 未指定局部范围时需读完整工作簿；工具自选单表不能缩小用户的来源义务。
            if row.get('unread_sheets') and not any(value.get(key) for key in ('sheet', 'range', 'requested_cells', 'basis_cells')):
                continue
            if value.get('path'):
                try:
                    suffixes={'.txt','.md','.docx','.xlsx','.xls','.xlsm','.csv','.pdf'}
                    if not row.get('path') or _path(row['path'],suffixes)!=_path(value['path'],suffixes):continue
                except (ValueError,TypeError,PermissionError):continue
            identifier=value.get('source_id') or value.get('document_id')
            if identifier and identifier!=row.get('document_id'):continue
            if value.get('sheet') and value['sheet']!=row.get('sheet'):continue
            selection={**value,'requested_cells':value['basis_cells']} if basis_only and value.get('basis_cells') else value
            selected=_source_cells(row,selection)
            if selected is None:continue
            relevant.append({**selected,**({'path':value['path']} if value.get('path') else {})})
            break
    return relevant


def _source_cells(row,value):
    ranges=value.get('requested_cells') or ([value['range']] if value.get('range') else [])
    if not ranges:return row
    from .requirement_checks import _cells
    wanted=_cells(ranges if isinstance(ranges,list) else [ranges])
    if not wanted:return None
    cells=[cell for cell in row.get('cells',[]) if str(cell.get('cell','')).upper().replace('$','') in wanted]
    if not cells:return None
    text=json.dumps(cells,ensure_ascii=False)
    return {**row,'cells':cells,'range':ranges,'text':text,'content_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'start_char':0,'end_char':len(text),'characters':len(text)}


def _evidence_fingerprint(contract,reads,baseline):
    return hashlib.sha256(json.dumps({'contract':contract,'reads':reads,'baseline':baseline},
                                    sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def _current_evidence(state,session_id):
    reads=_read_evidence(session_id)
    baseline=_owned_baseline(state.get('baseline'),reads)
    if baseline and baseline.get('document_id'):
        # 已保存原稿由宿主完整读取；核验其真实归属和版本，不要求模型再补一次 read。
        with closing(plugin_db('jubao-drama')) as conn:
            current=conn.execute('SELECT session_id,content FROM agent_documents WHERE id=?',
                                 (baseline['document_id'],)).fetchone()
        if (baseline.get('home_key')!=hermes_home_key() or baseline.get('session_id')!=session_id
                or not current or current[0] not in _scope_sessions(session_id)
                or current[1]!=baseline.get('content')
                or hashlib.sha256(current[1].encode()).hexdigest()!=baseline.get('content_sha256')):
            baseline=None
    contract=_with_market(_with_story_bible(state['contract']))
    current_reads=[row for row in reads if row.get('turn_id')==state['turn_id']]
    contract=_with_current_source_reads(contract,current_reads,state['turn_id'])
    relevant=_relevant_reads(contract,reads)
    contract=source_world_requirements(contract,relevant)
    return relevant,baseline,_evidence_fingerprint(contract,relevant,baseline),contract


def _for_document_kind(contract,kind):
    """字数要求只核对其适用的稿件类型：正文字数不能拿来判大纲或分析稿不达标。"""
    rows=contract.get('active_requirements',[])
    kept=[row for row in rows if row.get('kind')!='min_words' or (row.get('scope') or {}).get('target','script') in {kind,'any'}]
    if len(kept)==len(rows):return contract
    return {**contract,'active_requirements':kept}


def _with_story_bible(contract):
    """创作稿件统一对照设定库审查世界观与人物；设定库为空时审稿只核对正文自身前后一致。"""
    if not (contract.get('current_task') or {}).get('creative'):
        return contract
    scope=contract.get('scope_id')
    entries=story_bible.list_entries(scope,include_proposed=True) if scope else []
    core=[{**{k:row[k] for k in ('id','category_label','name','aliases','content')},'confirmed':row['status']=='active'}
          for row in entries if row['core']]
    timeline=sorted((row for row in entries if row['category']=='timeline'),key=lambda row:row['updated_at'],reverse=True)[:3]
    result=deepcopy(contract)
    result['active_requirements'].append({'id':'story-bible-consistency','kind':'story_bible_consistency',
        'value':{'core_entries':core,'timeline':[{**{k:row[k] for k in ('id','name','content')},
                                                   'source':row.get('source'),'status':row.get('status'),
                                                   'confirmed':row.get('source') == 'user'} for row in timeline],
                 'empty':not core},
        'scope':{'lifetime':'turn','episodes':(contract.get('current_task') or {}).get('episode_range'),'document_id':None},
        'status':'active','origin':'story_bible','quote':'设定库为用户确认的权威设定；新增核心设定须经用户确认。'})
    return result


def _with_market(contract):
    """北美项目保留市场上下文供本土化词表提醒核对。"""
    if not (contract.get('current_task') or {}).get('creative'):
        return contract
    from .market import market_for
    market,fantasy=market_for(contract.get('scope_id') or '')
    if market!='north_america':
        return contract
    result=deepcopy(contract)
    result['active_requirements'].append({'id':'market-north-america','kind':'semantic',
        'value':'目标市场为北美：人名、地名、机构、称呼、节日、法律与家庭关系、情节习俗（如婚俗、查验、宗族、株连）和台词口吻都要符合北美语境，'
                '台词是北美人会说的口语，不用中式成语俗语和文绉绉的书面语；'+('用户已要求东方奇幻元素，可保留其设定。' if fantasy else
                '奇幻只用西方体系，不出现修仙、宗门、境界与网文式力量等级修辞，冲突规模不升级。')+'中文只是表达语言，不是故事世界。',
        'scope':{'lifetime':'turn','episodes':(contract.get('current_task') or {}).get('episode_range'),'document_id':None},
        'status':'active','origin':'market_policy','subject':'market','quote':'目标市场：北美（海外付费短剧）'})
    return result


def _readonly_artifact_block(state, session_id):
    """核验激活前复用可信本轮授权判定：只读或仅记录纠正的回合不得将稿件升级为通过。"""
    task = (state.get('contract') or {}).get('current_task') or {}
    if task.get('read_only') or task.get('correction_only'):
        return {'status': 'unverified', 'issues': [{'kind': 'contract', 'code': 'readonly_artifact_request',
                 'message': '本轮只读或仅记录纠正，未授权交付新稿，不能将此稿标记为通过。'}]}
    from .delivery_authorization import turn_write_authorization
    auth = turn_write_authorization(session_id, state.get('turn_id') or '')
    if auth.get('has_state') and auth.get('trusted') and (
        auth.get('read_only') or auth.get('correction_only')
        or auth.get('reason') in {'read_only_turn', 'correction_only_turn'}
    ):
        return {'status': 'unverified', 'issues': [{'kind': 'contract', 'code': 'readonly_artifact_request',
                 'message': '本轮只读或仅记录纠正，未授权交付新稿，不能将此稿标记为通过。'}]}
    return None


def _activate_artifact_review(state,kind,session_id):
    """实际稿件操作必须核对真实本轮要求，不把分类器漏识别当作无要求。"""
    contract=state['contract']
    task=contract.get('current_task') or {}
    source=contract.get('source') or {}
    original=source.get('original_text')
    if (contract.get('capture_status')!='captured' or contract.get('home_key')!=hermes_home_key()
            or contract.get('session_id')!=session_id or contract.get('turn_id')!=state['turn_id']
            or source.get('turn_id')!=state['turn_id'] or not isinstance(original,str) or not original.strip()
            or source.get('text_sha256')!=hashlib.sha256(original.encode()).hexdigest()):
        return {'status':'unverified','issues':[{'kind':'contract','code':'untrusted_artifact_request',
                 'message':'本轮稿件操作缺少可核验的真实用户原文，保留为未核验草稿。'}]}
    readonly_blocked = _readonly_artifact_block(state, session_id)
    if readonly_blocked:
        return readonly_blocked
    authored=_authored_request(original)
    if not authored or len(authored)>8000:
        return {'status':'unverified','issues':[{'kind':'contract','code':'artifact_request_scope_unverified',
                 'message':'本轮用户原文为空或超过 8000 字，未能完整纳入本地核验范围，保留为未核验草稿。'}]}
    updated=deepcopy(contract)
    requirements=updated['active_requirements']
    if not any(row.get('subject')=='current_user_request' for row in requirements):
        identity=hashlib.sha256((session_id+state['turn_id']+'current_user_request'+authored).encode()).hexdigest()[:24]
        requirements.append({'id':identity,'kind':'semantic','subject':'current_user_request','value':authored,
            'quote':authored,'scope':{'lifetime':'turn','episodes':task.get('episode_range'),'document_id':None},
            'source_turn_id':state['turn_id'],'status':'active','origin':'user_text'})
    updated['semantic_requirements']=[*updated.get('semantic_requirements',[]),
        *[row for row in requirements if row.get('subject')=='current_user_request'
          and not any(prior.get('id')==row['id'] for prior in updated.get('semantic_requirements',[]))]]
    updated['current_task']={**task,'creative':True,'read_only':False,'output_kind':task.get('output_kind') or kind,
                             'source_query':original,'activation_source':'actual_document_operation'}
    state.update(contract=updated,active=True)
    return None


def validate(content,kind,session_id,llm=None,document_id=None):
    if not isinstance(content,str) or not content.strip() or len(content)>1_000_000:raise ValueError('核验需要完整稿件正文')
    state=_current(session_id)
    if not state:
        return {'status':'unverified','issues':[{'kind':'contract','code':'no_active_creative_task','message':'没有本轮真实创作任务合同，未进行达标判定。'}]}
    # 同一轮并行工具调用共享返修预算，审核中的调用不能同时读取旧计数。
    with state['validation_lock']:
        _refresh_contract(state,session_id)
        readonly_blocked=_readonly_artifact_block(state,session_id)
        if readonly_blocked:
            return readonly_blocked
        if not state['active']:
            blocked=_activate_artifact_review(state,kind,session_id)
            if blocked:return blocked
        return _validate(content,kind,session_id,llm,document_id,state)


def _market_check(report,text,scope_id,kind='script'):
    """把北美本土化词表命中作为非阻塞提醒随质量回执返回，不单独判稿件失败。"""
    from .market import market_for, mismatch
    if market_for(scope_id)[0] != 'north_america' or kind not in {'script', 'outline', 'novel'}:
        return
    groups=mismatch(scope_id,text,kind)
    terms=[term for group in groups for term in group['terms']]
    market_requirements = report.setdefault('semantic_requirements', [])
    if not any(row.get('id') in {'market-north-america', 'market:north_america'}
               or row.get('requirement_id') in {'market-north-america', 'market:north_america'}
               for row in market_requirements):
        market_requirements.append({'id':'market-north-america','kind':'semantic',
            'value':'词表命中仅作为语义审稿线索，须结合上下文判断北美市场要求。',
            'scope':{'lifetime':'turn'},'status':'active','origin':'market_policy',
            'subject':'market','quote':'目标市场：北美（海外付费短剧）'})
        report.setdefault('checks', []).append({'requirement_id':'market-north-america','kind':'semantic',
            'status':'unverified','actual':terms,'target':None,'evidence':{},'issues':[]})
    report.setdefault('market_hints', []).extend({
        'group':group['group'],'terms':group['terms'],'fix':group['fix']
    } for group in groups)
    # Repeated calls must remain idempotent and must not duplicate hint cards.
    report['market_hints'] = list({json.dumps(item, ensure_ascii=False, sort_keys=True): item
                                   for item in report['market_hints']}.values())


def _validate(content,kind,session_id,llm,document_id,state):
    contract=state['contract'];text=content;digest=hashlib.sha256(text.encode()).hexdigest()
    blocked=_contract_issues(state,session_id)
    if blocked:return {'status':'unverified','checks':[],'issues':blocked}
    if document_id and requirement_revision.repairing(state,document_id,content=content,kind=kind):
        with closing(plugin_db('jubao-drama')) as conn:
            stored=conn.execute('SELECT content_sha256,report FROM agent_document_quality WHERE document_id=?', (document_id,)).fetchone()
        if stored and stored[0]==digest:
            report=json.loads(stored[1])
            stale_pending=any(
                isinstance(issue,dict) and issue.get('code')=='requirement_extraction_pending'
                for issue in report.get('issues',[])
            )
            if report.get('contract_revision')==contract['revision'] and not (stale_pending and not contract.get('extraction_pending')):
                report['revisions_remaining']=0
                state['last']={'content':text,'content_sha256':digest,'kind':kind,'report':report,
                               'document_id':document_id,'evidence_fingerprint':None}
                return deepcopy(report)
    reads,baseline,fingerprint,contract=_current_evidence(state,session_id)
    contract=_for_document_kind(contract,kind)
    document_contract=_document_contract(contract)
    last=state['last']
    if last and last['content_sha256']==digest and last['kind']==kind and last['evidence_fingerprint']==fingerprint:
        if document_id:
            last['document_id']=document_id
            last['report']['document_id']=document_id
        cached={**deepcopy(last['report']),'document_id':document_id or last.get('document_id')}
        if requirement_revision.repairing(state,document_id,content=content,kind=kind):
            cached['revisions_remaining']=0
        if cached.get('previous_document_id')==cached.get('document_id'):
            cached.pop('previous_document_id',None);cached.pop('previous_content_sha256',None)
        return cached
    limit=_MAX_DRAFTS
    # 独立稿件分别计算新稿次数；重复核验同一正文不占用返修预算。
    from .requirement_turn_delivery import draft_identity
    identity_key=draft_identity(document_id,session_id,kind)
    drafts=state.setdefault('draft_versions',{}).setdefault(identity_key,[])
    new_draft=digest not in drafts
    used=len(drafts)
    if new_draft and used>=limit:
        return {'status':'unverified','issues':[{'kind':'budget','code':'revision_limit','message':'本轮返修次数已用完：不要再改写或保存，保留当前稿件，在回复中如实说明未达标项，由用户决定是否继续修改。'}]}
    report=check_draft(text,kind,document_contract,baseline,reads)
    _market_check(report,text,document_contract.get('scope_id') or scope_for(session_id),kind)
    semantic_ids={r['id'] for r in report.get('semantic_requirements',[])}
    hard=[c for c in report['checks'] if c['requirement_id'] not in semantic_ids]
    objective=('fail' if any(c['status']=='fail' for c in hard)
               else 'unverified' if any(c['status']=='unverified' for c in hard)
               else 'pass')
    report['objective_status']=objective
    # 方案 A（2026-12-18 梅元知拍板）：保存与核验链路关闭同步大模型语义审稿，
    # 仅执行毫秒级本地客观核验（字数、集数、范围、资料读取与本土化词表），避免大稿件同步审稿拖爆 420 秒超时。
    report['checks']=hard
    report['issues']=[issue for issue in report.get('issues',[])
                      if issue.get('code')!='independent_semantic_review_required'
                      and issue.get('requirement_id') not in semantic_ids]
    report['semantic_review']={'status':'disabled','checks':[],'issues':[],'performed':False}
    if objective == 'fail':
        report['status']='fail'
    elif contract.get('extraction_pending'):
        report['status']='unverified'
        report['issues'].append({
            'kind':'contract',
            'code':'requirement_extraction_pending',
            'message':'本轮要求提取尚未完成，已先完成导出与本地客观规则核验；待提取完成后可再核验确认。',
        })
    else:
        report['status']=objective
    if new_draft:
        drafts.append(digest)
    attempt=drafts.index(digest)+1
    report.update(contract_revision=contract['revision'],content_sha256=digest,attempt=attempt,
        revisions_remaining=0 if requirement_revision.repairing(state,document_id,content=content,kind=kind) else max(0,limit-len(drafts)),document_id=document_id)
    if ((contract.get('current_task') or {}).get('edit_range') and baseline and baseline.get('document_id')
            and baseline['document_id']!=document_id):
        report.update(previous_document_id=baseline['document_id'],previous_content_sha256=baseline['content_sha256'])
    state['last']={'content':text,'content_sha256':digest,'kind':kind,'report':report,'document_id':document_id,
                   'evidence_fingerprint':fingerprint}
    return deepcopy(report)


_NON_RECORDING_CHECK_CODES = frozenset({
    'readonly_artifact_request',
    'untrusted_artifact_request',
    'untrusted_contract',
    'no_active_creative_task',
    'revision_limit',
})


def document_check(args,session_id,llm,*,document_id=None):
    from .requirement_delivery import public_report
    if set(args)-{'action','content','kind','name'}:raise ValueError('check仅接受完整content、kind及可选name')
    kind=args.get('kind','script')
    if kind not in {'script','outline','analysis','novel','document'}:raise ValueError('核验稿件类型不正确')
    report=validate(args.get('content'),kind,session_id,llm,document_id)
    if document_id:
        issue_codes={issue.get('code') for issue in report.get('issues',[]) if isinstance(issue,dict)}
        if issue_codes & _NON_RECORDING_CHECK_CODES:
            next_text = (
                requirement_revision.guidance(report,session_id)
                if 'revision_limit' in issue_codes
                else '本轮只读或未授权修改稿件核验状态，原有稿件质量记录已保持不变。'
            )
            return {'ok':True,'quality_check':public_report(report),'draft_saved':False,'next':next_text}
        from .requirement_delivery import record
        record({'id':document_id,'content':args['content'],'kind':kind},session_id,
               checker=lambda _document,_session:report)
        return {'ok':True,'quality_check':public_report(report),'draft_saved':bool(_current(session_id) and _current(session_id)['last']),
                'next':requirement_revision.guidance(report,session_id)}
    return {'ok':True,'quality_check':public_report(report),'saved':False,'next':_unsaved_check_guidance(report,session_id)}


def _unsaved_check_guidance(report,session_id):
    """核验回复里的正文不产生稿件，回执必须如实说明未保存。

    2026-11-19 测试版实测：核验回执沿用已存稿件的“当前稿件已保存”，第二次又说“不再另存新版本”，
    模型据此对用户说已保存，修改版却从未落库，卡片一直停在修改前的旧稿。
    """
    from .reply_text import _creative
    if not session_id or not _creative(session_id):
        return '本次只做了核验，没有保存任何稿件；面向用户只说明核验发现的事实，不要说已保存。'
    save='drama_agent_document(action="save", kind=同一类型, name=同一稿件名, from_reply=true)'
    if report.get('status')=='fail' and report.get('revisions_remaining',0)>0:
        return ('这份稿件只做了核验，还没有保存。先用一句话说明修改什么，再在回复中写出修订后的完整正文，紧接着用 '+save+
                ' 保存（保存时会自动核验，不必再调用 check）。\n'+_feedback(report))
    if report.get('status')=='fail':
        lead,tail='修改次数已用完，这份稿件还没有保存。不要再改写，','保存后用一两句话向用户说明实际改动和仍未满足的要求。'
    else:
        lead,tail='核验已结束，但这份稿件还没有保存。','保存后再向用户交付。'
    return (lead+'紧接着用 '+save+' 保存刚核验的这份正文（不必重写，系统沿用刚核验的正文）；'+tail+
            '保存成功之前不要对用户说已保存。')


def _self_delivering(session_id):
    """自带协议、并在能力条目登记了稿件工具的 Agent（小说 Agent）：稿件由它自己保存，宿主不替它补存，也不按剧本口径核验。

    Vee 也是自带协议，但不保存稿件；正式版员工一直在用收尾补存下来的 Vee 稿件卡下载 Word，这里不改变它。
    """
    from .agent_profiles import AGENT_PROFILES, active_agent
    profile = AGENT_PROFILES.get(active_agent(session_id) or '', {})
    return bool(profile.get('own_protocol')) and 'drama_agent_document' in profile.get('host_tools', ())


def saved_quality(document,session_id,llm=None):
    if document.get('kind')=='internal':return None
    self_delivering=_self_delivering(session_id)
    if not self_delivering:
        requirement_revision.track_document(_current(session_id),document)
    # 自己用稿件工具交付的自带协议 Agent（小说 Agent）按自身规则自审：宿主按剧本分集口径的要求核验与返修不适用，
    # 否则账号里“每集1000字”这类长期要求会把小说章节误判为未达标。Vee 的收尾补存稿照旧核验。
    report=None if self_delivering else validate(document['content'],document['kind'],session_id,llm,document['id'])
    from .requirement_turn_delivery import track
    track(_current(session_id),document,session_id)
    return report


def automatic_quality(document,session_id):
    """收尾仅复用本稿已有结论；历史协调不能拿本轮合同重验旧稿或消耗返修次数。"""
    state=_current(session_id)
    last=state.get('last') if state else None
    digest=hashlib.sha256(document['content'].encode()).hexdigest()
    if last and last['content_sha256']==digest and last['kind']==document['kind']:
        return deepcopy(last['report'])
    if document.get('quality_check'):
        return document['quality_check']
    if document.get('kind')!='internal' and state and (state['active'] or state.get('untrusted_creative')):
        return {'status':'unverified','content_sha256':digest,'contract_revision':state['contract']['revision'],
                'issues':[{'kind':'contract','code':'automatic_draft_unchecked',
                           'message':'此稿由交付收尾保存，尚无对应正文的要求核验回执，保留为待核验草稿。'}]}
    return None


def _issue_message(issue,report):
    if issue.get('message'):return str(issue['message'])
    code=issue.get('code','')
    episode=issue.get('episode')
    subject=f'第{episode}集正文' if episode is not None else '本次正文'
    if code in {'below_minimum','above_maximum'}:
        check=next((row for row in report.get('checks',[]) if row.get('requirement_id')==issue.get('requirement_id')),{})
        metric=(check.get('target') or {}).get('metric')
        unit='个汉字' if metric=='han_characters' else '个非空白字符' if metric=='non_whitespace_characters' else '字'
        actual,target=issue.get('actual'),issue.get('target')
        difference=issue.get('difference')
        # 只给差额时模型常常改过头（超上限删到低于下限）；同时给出完整区间和建议字数。
        low,high=(check.get('target') or {}).get('minimum'),(check.get('target') or {}).get('maximum')
        span_text=f'，目标区间{low}—{high}{unit}，建议改到约{(low+high)//2}{unit}' if low is not None and high is not None else ''
        # 模型数不准字但能数段：按该集现有段数等比例给出目标段数；没有段数时按每段约 34 个非空白字符、28 个汉字换算。
        # 大区间的返修目标留出模型计数与段落波动余量；这是写作建议，不改变用户合同边界。
        if low is not None and high is not None:
            width = high - low
            goal = low + round(width * 0.30) if width >= 200 else (low + high) / 2
            span_text = f'，目标区间{low}—{high}{unit}，安全目标约{round(goal)}{unit}'
        else:
            goal = target*1.1 if code=='below_minimum' else target*0.9
        lines=issue.get('lines')
        # 整集重新创作时段落长短跟着变：测试版重放中第31—35集从约1400字改到约800字、再改回约1500字；
        # 在原文上整段增删、保留的段落一字不改，字数才会按段数等比例变化。
        sentences=issue.get('sentences')
        if (isinstance(lines,int) and 0<lines<4 and isinstance(sentences,int) and sentences>=3
                and isinstance(actual,int) and actual>0):
            # 分集大纲每集只有一两段：按字数说“删去约74字”时模型删过头（测试版重放：270字左右删到110—160字），
            # 按句增删、保留的句子一字不改，字数才按比例变化。
            wanted=max(1,round(sentences*goal/actual))
            verb='补写' if code=='below_minimum' else '删去'
            return (f'{subject}实际{actual}{unit}，'+(f'少于至少{target}{unit}的要求，还差' if code=='below_minimum' else f'超过最多{target}{unit}的要求，需减少')
                    +f'{difference}{unit}{span_text}（该集现有{sentences}句，{verb}约{max(1,abs(wanted-sentences))}句，改到约{wanted}句）；'
                    +('在原段落里补写具体事件、冲突或钩子的句子，原有句子一字不改，不改动其他集。' if code=='below_minimum'
                      else '只整句删去重复或说明性的句子，保留的句子一字不改，剧情与钩子不变，不改动其他集。'))
        if isinstance(lines,int) and 0<lines<4 and isinstance(difference,int):
            # 句子太少时按字数说明。
            change=round(abs(goal-actual)) if isinstance(actual,int) else difference
            return (f'{subject}实际{actual}{unit}，少于至少{target}{unit}的要求，还差{difference}{unit}{span_text}；在原段落里补写约{change}{unit}的具体事件、'
                    '冲突或钩子，原有内容保留，不改动其他集。' if code=='below_minimum'
                    else f'{subject}实际{actual}{unit}，超过最多{target}{unit}的要求，需减少{difference}{unit}{span_text}；在原段落里删去约{change}{unit}'
                    '重复或说明性的句子，剧情与钩子不变，不改动其他集。')
        if isinstance(lines,int) and lines>0 and isinstance(actual,int) and actual>0:
            wanted=max(1,round(lines*goal/actual))
            span_text+=f'（该集现有{lines}段，{"补" if code=="below_minimum" else "删"}约{max(1,abs(wanted-lines))}段，改到约{wanted}段）'
        else:
            per=28 if metric=='han_characters' else 34
            if isinstance(difference,int) and difference>=per:
                span_text+=f'（约{"补" if code=="below_minimum" else "删"} {round(difference/per)} 段）'
        return (f'{subject}实际{actual}{unit}，少于至少{target}{unit}的要求，还差{difference}{unit}{span_text}；在原文上补写：原有段落一字不改地保留，'
                '在合适位置新增具体动作、冲突或对白段落，不重新创作这一集，不改动其他集。' if code=='below_minimum'
                else f'{subject}实际{actual}{unit}，超过最多{target}{unit}的要求，需减少{difference}{unit}{span_text}；在原文上删减：保留的段落一字不改，'
                '只整段删去重复的动作与说明性台词，不重新创作这一集，剧情与卡点不变，不改动其他集。')
    episodes='、'.join(f'第{number}集' for number in issue.get('episodes',[]))
    descriptions={
        'missing_episodes':f'本次正文缺少要求交付的{episodes}。',
        'missing_scoped_episodes':f'本次正文缺少需核验字数的{episodes}。',
        'unexpected_episodes':f'本次正文包含未授权交付的{episodes}。',
        'duplicate_episodes':f'本次正文重复出现{episodes}，请保留正确版本。',
        'episode_order':f'集数顺序不符合要求，当前顺序为{episodes}。',
        'changed_outside_edit_range':f'未经授权修改了第{episode}集，请恢复该集原文。' if episode is not None else '未经授权修改了集正文以外的原文，请恢复。',
        'changed_before_ending_boundary':f'第{episode}集结尾边界之前的原文被改动，请恢复第{issue.get("start_line")}行之前的原文，只修订工具标出的结尾。',
        'ending_boundary_unresolved':'结尾的完整段落超出默认末20%边界或尚未读到原稿，需先读稿或明确更大的修改范围，不能改写前文。',
        'ending_removed':f'第{episode}集结尾正文被删除，请保留完整结尾。',
        'episode_added_or_removed_during_edit':f'修改时新增或删除了第{episode}集，未满足保留原稿的要求。',
        'episode_sequence_changed_during_edit':'修改时改变了原稿集数或先后顺序，请按原稿范围保留。',
        'changed_outside_scene_range':'修改了指定场次以外的正文，请恢复未授权修改的场次。',
        'missing_requested_scene':'缺少指定场次'+ '、'.join(issue.get('scenes',[]))+'的完整正文，无法核验。',
        'source_read_incomplete':'指定单元格尚未完整读取，缺少'+ '、'.join(issue.get('missing_cells',[]))+ '。',
        'source_read_not_proven':'尚无当前资料版本已完整读取的证据，请读取缺失正文后再核验。',
        'unresolved_source_identity':'待核验的参考资料尚未唯一对应到原稿，请核对资料名称与版本。',
        'invalid_source_cell_range':'资料要求中的单元格范围尚未解析，请核对实际工作表和坐标。',
        'unresolved_edit_range':'修改范围尚未明确，无法核对范围外原文是否保留。',
        'ambiguous_baseline_episode_structure':'原稿集标题存在歧义，尚不能逐集比对修改范围。',
        'missing_or_foreign_baseline':'缺少属于当前会话的完整原稿，无法核验修改范围。',
        'baseline_hash_mismatch':'原稿内容与记录的版本不一致，请重新读取原稿。',
        'baseline_document_mismatch':'读取的原稿不是本轮指定稿件，请核对稿件后再修改。',
        'output_kind_mismatch':f'本次稿件类型为{issue.get("actual")}，用户要求为{issue.get("target")}。',
        'premature_finale':f'全剧共{issue.get("target")}集，第{episode}集不是结局：不要写成大结局或“全剧终”，主线冲突与核心期待保留到后面的集数，集尾留下一集的钩子。',
        'truncated_ending':f'第{episode}集在句子中途中断（末句为“{issue.get("tail","")}”），没有写完：从该集标题开始完整重写这一集，写到本集卡点为止。',
        'beyond_series_end':f'全剧共{issue.get("target")}集，本次稿件出现了第{episode}集，超出全剧集数。',
        'novelistic_prose':f'用户要求不要小说化描写，第{episode}集的动作或环境行仍有'+'、'.join(issue.get('terms',[]))+'（如“'+'”“'.join(issue.get('lines',[])[:2])+'”）：改成镜头能拍到的动作、表情和声音，不用比喻和心理描写。',
        'no_recognized_target_body':'尚未识别到需要核验的完整分集正文，请补齐对应集标题和正文。',
    }
    return descriptions.get(code,'检查项“'+(code or issue.get('kind') or '未知')+'”尚未完成核验，请保留草稿并核对具体回执。')


_EPISODE_FIXES={'below_minimum','above_maximum','premature_finale','novelistic_prose','truncated_ending'}


def _feedback(report,for_user=False):
    """先展示实际阻塞，待执行项目只说明一次，不把审核状态冒充内容缺陷。

    for_user：回合结束后追加在回复末尾、给用户看的说明，只列未达标项，不含给模型的保存与返修操作说明。
    """
    pending=[];messages=[]
    for issue in report.get('issues',[]):
        text=_issue_message(issue,report)
        target=pending if issue.get('code')=='independent_semantic_review_required' else messages
        if text not in target:target.append(text)
    visible=messages[:12]
    if len(messages)>12:visible.append(f'另有{len(messages)-12}项具体问题，完整信息见稿件核验回执。')
    if for_user:
        if not visible:
            return '这份稿件的要求核验尚未完成，结论出来后会更新到稿件上。'
        return '这份稿件还有以下地方没达到要求，可按以下问题继续调整：\n\n'+'\n'.join('- '+message for message in visible)
    visible.extend(pending[:1])
    if not visible:visible=['尚未取得完整验收结果，不能判定稿件已达标。']
    failing={issue.get('episode') for issue in report.get('issues',[]) if issue.get('code') in _EPISODE_FIXES}
    episodes={row.get('episode_number') for row in (report.get('statistics') or {}).get('episodes',[])}
    if failing and None not in failing and len(episodes)>1 and failing<episodes:
        names='、'.join(f'第{number}集' for number in sorted(failing))
        visible.append(f'返修方法：只在回复中从集标题开始完整写出修订后的{names}（在原文上按上面的段数增删，不重新创作），其余集不要写；'
                       '写完用同一名称 from_reply=true 保存，系统会把这几集替换进本批稿件后整体核验。')
    prefix=('本轮草稿需要修订，具体问题如下：' if report.get('status')=='fail'
            else '本轮草稿的核验尚未完成，以下是待处理事项；这不代表这些内容已经判定不合格：')
    return prefix+'\n\n'+'\n'.join('- '+message for message in visible)


def _as_requested(manuscript,requested):
    """回复识别出的稿件类型与用户本轮要的不一致时，按内容核对后采用用户要的类型。

    员工的分集大纲常带“【场景】【主要人物】【剧情脉络】”栏目，会被识别成剧本，进而按剧本字数核验
    （测试版重放：要第12—15集大纲，被当成剧本按每集1000—1500字判不达标）。没有一集带场次、动作行
    或台词的“剧本”按大纲处理；分析、文档类回复里带集标题的按用户要的剧本或大纲处理。
    """
    from .requirement_checks import _episodes, script_like
    rows=_episodes(manuscript['content'])
    if not rows:
        return manuscript
    if requested in {'script','outline'} and manuscript['kind'] in {'analysis','document'}:
        return {**manuscript,'kind':requested}
    if requested=='outline' and manuscript['kind']=='script' and not any(script_like(row['body']) for row in rows):
        return {**manuscript,'kind':'outline'}
    return manuscript


def pre_verify(*,session_id='',final_response='',coding=False,attempt=0,total_attempts=0,max_total_attempts=0,**_kwargs):
    """模型准备结束本轮时只处理稿件交付、客观核验与定向返修。"""
    from .creative_delegation import waiting_for_analysis
    from .agent_delivery import mark_managed_input
    state=_current(session_id)
    if state and not coding:
        mark_managed_input(session_id,state.get('delivery_input'))
        from .delivery_authorization import apply_clarification
        apply_clarification(state,session_id)
    if waiting_for_analysis(state, session_id):
        return None
    return _revision_verdict(
        session_id=session_id, final_response=final_response, coding=coding,
        attempt=attempt, total_attempts=total_attempts, max_total_attempts=max_total_attempts,
    )


# 开关：本轮结束时是否自动追加“系统核验”和“自动返修”续轮。用户 2026-11-17 要求关闭（“感觉没什么用”）；
# 改回 True 并部署即可恢复。关闭时仍会把回复里写出但未保存的稿件补存。
AUTO_REVIEW_CONTINUATION = False


def _delivery_target_key(delivery_type: str, *, number: int | None = None, name: str = '') -> tuple:
    """提醒端与落库回执端共用同一目标键规范：单集/单章按整型编号，全书大纲/分析摘要/文档按整类唯一键。"""
    if delivery_type == 'episode_outline':
        return ('episode_outline', int(number)) if number is not None else ('episode_outline', name or 'default')
    if delivery_type == 'novel':
        return ('novel', int(number)) if number is not None else ('novel', name or 'default')
    if delivery_type in {'outline', 'analysis', 'document'}:
        return (delivery_type, 'full')
    return (delivery_type or 'document', 'full')


def _document_target_key(document) -> tuple | None:
    if not isinstance(document, dict):
        return None
    kind = str(document.get('kind') or '').strip()
    name = str(document.get('name') or '').strip()
    content = str(document.get('content') or '')
    if not kind:
        return None
    from . import reply_text
    units = reply_text._named_unit_numbers(name)
    if kind == 'outline':
        ep_nums = [n for u, n in units if u == '集']
        if len(ep_nums) == 1:
            return _delivery_target_key('episode_outline', number=ep_nums[0], name=name)
        return _delivery_target_key('outline')
    if kind == 'novel':
        ch_nums = [n for u, n in units if u == '章']
        if not ch_nums and content:
            head_units = reply_text._candidate_heading_units(content, first_line_only=True) or set()
            ch_nums = [n for u, n in head_units if u == '章']
        if len(ch_nums) == 1:
            return _delivery_target_key('novel', number=ch_nums[0], name=name)
        return _delivery_target_key('novel', name=name)
    return _delivery_target_key(kind, name=name)


def on_document_saved(session_id, *, turn_id='', reply_seq=None, content_sha256='', document=None):
    """稿件真实入库后按轮次与展示版本序精准更新自交付进度，防止跨轮或同轮晚到回执清除新版等待状态。"""
    if not session_id:
        return
    state = _current(session_id)
    if state is None:
        return
    call_turn = str(turn_id or '').strip()
    with _LOCK:
        state_turn = str(state.get('turn_id') or '').strip()
        if call_turn and state_turn and call_turn != state_turn:
            return
        state['self_delivery_saved_count'] = int(state.get('self_delivery_saved_count') or 0) + 1
        if content_sha256:
            state.setdefault('self_delivery_saved_digests', set()).add(content_sha256)
        saved_targets = state.setdefault('self_delivery_saved_targets', set())
        tkey = _document_target_key(document)
        if tkey is not None:
            saved_targets.add(tkey)
        # 若本轮确定性交付目标为单稿类型（analysis/outline/document），任意成功入库即封口该单稿目标，避免同轮重复存多版。
        intent_type = str(state.get('self_delivery_intent_type') or '')
        if intent_type in {'analysis', 'outline', 'document'} and (tkey is None or tkey[0] != 'episode_outline'):
            saved_targets.add(_delivery_target_key(intent_type))

        pending_seq = state.get('self_delivery_pending_seq')
        pending_digest = str(state.get('self_delivery_pending_digest') or '')
        matches_pending = (
            pending_seq is None
            or (reply_seq is not None and int(reply_seq) >= int(pending_seq))
            or (bool(content_sha256) and bool(pending_digest) and content_sha256 == pending_digest)
        )
        if matches_pending:
            state['self_delivery_awaiting_save'] = False
            state['self_delivery_pending_mode'] = ''
            state['self_delivery_pending_seq'] = None
            state['self_delivery_pending_digest'] = ''
            state['self_delivery_last_event'] = 'saved'


def on_document_save_failed(session_id, *, turn_id='', reply_seq=None, reason=''):
    """保存工具实际被调用但失败时，仅在轮次与版本序匹配当前等待版本时清除“忽略提醒”阻塞态。"""
    if not session_id:
        return
    state = _current(session_id)
    if state is None:
        return
    call_turn = str(turn_id or '').strip()
    with _LOCK:
        state_turn = str(state.get('turn_id') or '').strip()
        if call_turn and state_turn and call_turn != state_turn:
            return
        pending_seq = state.get('self_delivery_pending_seq')
        if pending_seq is not None and (reply_seq is None or int(reply_seq) < int(pending_seq)):
            return
        state['self_delivery_awaiting_save'] = False
        state['self_delivery_pending_mode'] = ''
        state['self_delivery_pending_seq'] = None
        state['self_delivery_pending_digest'] = ''
        state['self_delivery_last_event'] = 'tool_failed'
        state['self_delivery_last_fail_reason'] = str(reason or '')


def _looks_like_direction_menu(text: str) -> bool:
    """识别“方向一 / **方向一** / 方案1”及“请选择：1. 确认… 2. 修改…”类待选菜单，绝不把选项列表误催存为成稿。"""
    dir_hits = re.findall(
        r'(?m)^[\t >*+\-#]*(?:\d+[.)、]\s*)?[*#【\[]*(?:方向|思路|方案)[一二三四五1-5][*#】\]]*(?:[\t :：·—\-（(]|$)',
        text,
    )
    if len(dir_hits) >= 2:
        return True
    if re.search(r'(?m)^[\t >*#]*(?:请(?:选择|确认|回复选择)|你更倾向|选定方向后)[^\n]{0,20}[：:?？]?\s*$', text):
        choice_lines = re.findall(r'(?m)^[\t >*+\-]*(?:\d+[.)、]|[A-D][.)、]|[-*+])\s*(?:确认|我要修改|选择|直接|跳过|按方向)', text)
        if len(choice_lines) >= 2:
            return True
    return False


def _looks_like_delivery_closing(cleaned: str, saved_count: int) -> bool:
    """识别本轮已完成保存后的收尾说明或交付回执（含带 ##/### 二级标题的汇总说明），避免已存稿后再重复催存。"""
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return True
    first_plain = re.sub(r'^[#>*+\-\s`]+', '', lines[0]).strip()
    head_plain = '\n'.join(re.sub(r'^[#>*+\-\s`]+', '', ln).strip() for ln in lines[:4])[:260]
    has_receipt_cue = bool(re.search(r'Word|\.docx|稿件卡|资料栏|下载|回读核验通过|已保存为|已导出为', head_plain, re.I))
    has_done_cue = bool(re.search(r'已(?:完成|分别|成功|将|把|经)[^\n]{0,36}(?:保存|导出|生成|核对并保存|交付|入库)', head_plain))
    if has_done_cue and has_receipt_cue:
        return True
    if saved_count > 0:
        if re.match(r'^(?:本轮|本批|这批|交付|保存|已完成|已保存|总结|收尾|下一步|说明)', first_plain) and (has_done_cue or has_receipt_cue):
            return True
        if has_receipt_cue and len(lines) <= 10 and not re.match(r'^(?:第[0-9〇零一二三四五六七八九十百千两]+[集章回]\s+\S)', first_plain):
            return True
    return False


def _resolve_novel12_delivery_intent(auth: dict) -> dict | None:
    """严格基于可信本轮用户原话判定小说 V1.2 是否明确要求交付稿件，以及确定性的交付类型与明确范围。"""
    directive = auth.get('directive') or {}
    task = auth.get('task') or {}
    raw_text = auth.get('raw_text') or ''
    direct = _authored_request(raw_text)
    if not direct:
        return None

    # 纯问答、确认性问句（如“改编大纲保存后能下载吗？”）、比较问句、机制解释问句绝不凭字面出现“保存”触发催存。
    stripped = direct.strip()
    is_question = bool(
        re.search(r'[？?]\s*$', stripped)
        or re.match(r'^(?:请(?:问)?)?(?:为什么|为何|为啥|怎么|如何|是什么|什么意思|是否|能否|可否|哪个|哪一个|哪版|比较|对比)', stripped)
    )
    has_explicit_creative_verb = bool(
        directive.get('has_edit_or_write')
        or re.search(
            r'(?:交付|写出|编写|撰写|创作|生成|输出|整理|拆解|拆出|续写|改写|修改|修订|继续写|接着写)',
            direct,
        )
    )
    has_creative_verb = bool(has_explicit_creative_verb or auth.get('has_deliverable_creation'))
    # 复用 parse_save_directive 已排除确认性疑问句与纯评价问句后的 has_delivery_cue（放行礼貌请求与催补责问）。
    # 对纯疑问句（如“改编大纲保存后能下载吗？”），绝不因名词触发 merged_task.creative 而绕过问句守卫。
    has_delivery_action = bool(directive.get('has_delivery_cue'))
    if is_question and not has_explicit_creative_verb and not has_delivery_action:
        return None
    if directive.get('explain_only') and not directive.get('has_edit_or_write'):
        return None
    if not (has_creative_verb or has_delivery_action):
        return None

    # 明确要求提出/讨论“改编方向/改编思路”时属于讨论选方向阶段（即便句中提到“结合全书逐章摘要提出改编方向”也不得误判为交付摘要）。
    if re.search(r'(?:提出|给出|给我|给|聊聊|讨论|参考[^\n。！？]{0,20}提出|结合[^\n。！？]{0,20}提出)[^\n。！？]{0,16}改编(?:方向|思路)', direct):
        if not re.search(r'(?:写出|编写|撰写|生成|输出|交付|保存|导出)[^\n。！？]{0,20}(?:改编大纲|全书大纲|分集细纲|单集细纲|细纲|大纲|逐章摘要|小说正文|章节正文)', direct):
            return None

    # 先剥离条件兜底分支（如“；若该集细纲仍待审，请先展示该集细纲供我确认。”）与前置读取取材动作，再判定主交付目标。
    target_text = re.sub(
        r'[；;，,。]?\s*(?:若|如果|倘若|如)(?:该集|下一集|本章|对应)?[^。！？\n]{0,36}(?:待审|未定稿|未确认|还没定稿|尚未定稿)[^。！？\n]*',
        '',
        direct,
    )
    target_text = re.sub(
        r'(?:请)?(?:先)?(?:读回|读取|取回|查看)[^。！？；;，,\n]{0,28}(?:已定细纲|细纲|大纲|上章|上一章|原书)[，,；;\s]*',
        '',
        target_text,
    )
    target_text = re.sub(
        r'(?:结合|依据|根据|对照|基于|参考|围绕|按照|按)(?:当前|已确认的|已定的|刚展示的|全书|原书|本书|上一版|第[零〇一二三四五六七八九十百千两\d]+[集章回]的?)?'
        r'(?:全书逐章摘要|逐章摘要|分章摘要|全书改编大纲|改编大纲|全书大纲|分集细纲|单集细纲|细纲|大纲|原书|原文|原稿)',
        '',
        target_text,
    )
    # 确认语严格限于当前分句（遇到逗号也停止），绝不吞掉逗号后的真实交付目标（如“我确认改编大纲定稿，请只写第2集细纲并保存。”）。
    target_text = re.sub(
        r'(?:我)?确认[^\n。！？;；，,]{0,24}(?:定稿|大纲|细纲|通过)[。！？;；，,\s]*',
        '',
        target_text,
    ).strip() or direct

    from . import reply_text
    target_units = reply_text._named_unit_numbers(target_text)
    req_episodes = {n for u, n in target_units if u == '集'}
    req_chapters = {n for u, n in target_units if u == '章'}
    min_episode = None
    # 区分“从第X集起/编写下一批”（开放起点，允许连续交付后续集）与“只写第X集/第2、3集/第1至3集”（封闭目标集）。
    if len(req_episodes) == 1 and re.search(
        r'(?:从\s*第\s*[0-9〇零一二三四五六七八九十百千两]+\s*集\s*(?:起|开始|继续|编写|往下|往后|之后)|'
        r'第\s*[0-9〇零一二三四五六七八九十百千两]+\s*集起)',
        target_text,
    ):
        min_episode = next(iter(req_episodes))
        req_episodes = set()
    # 手改稿照存例外：必须明确是作者亲手改写并要求照存，绝不因“生成第1集细纲，写完后按原文保存”误放行 AI 生成短稿。
    asks_ai_generate = bool(re.search(r'(?:请|帮我|给我)?(?:生成|编写|写出|撰写|创作)(?:一份|一集)?[^。！？\n]{0,20}(?:单集细纲|分集细纲|细纲)', direct))
    author_hand_edited = bool(
        re.search(r'(?:手改|亲手改|我自己改|我改好了|我修改了|按我改的|我贴回的|以下是我改|照我改的)', direct)
        and re.search(r'(?:保存|另存|存稿|导出|照存)', direct)
        and not asks_ai_generate
    )

    delivery_type = None
    # 1. 小说正文优先于单集细纲（含技能卡片“衔接上一章继续写 / 继续写下一章”）。
    if re.search(r'(?:小说正文|章节正文|完整小说正文|继续写下一章|写下一章|衔接上一章继续写|接着上一章继续写|第[零〇一二三四五六七八九十百千两\d]+章(?:完整)?(?:小说)?正文)', target_text) or (
        req_chapters
        and not re.search(r'(?:逐章摘要|分章摘要|拆书|摘要|大纲|细纲|章纲|卷纲|总纲)', target_text)
        and re.search(r'(?:写出|编写|撰写|创作|生成|输出|续写|改写|修改|写)', target_text)
    ):
        delivery_type = 'novel'
    # 2. 逐章摘要 / 拆书 / 冷读 / 审查报告（动作目标必须确实是产出该分析稿）。
    elif re.search(r'(?:逐章摘要|分章摘要|拆书摘要|冷读|批次审查|审查报告|审读报告|原书分析|拆解原书)', target_text):
        delivery_type = 'analysis'
    # 3. 单集 / 分集细纲（除非用户明确贴回手改全文照存）。
    elif re.search(r'(?:单集细纲|分集细纲|逐集(?:编)?(?:写)?细纲|细纲|下一批分集细纲)', target_text) or (
        req_episodes
        and not re.search(r'(?:全书改编大纲|改编大纲|全书大纲|总纲|小说正文|章节正文|逐章摘要)', target_text)
        and re.search(r'(?:写出|编写|撰写|创作|生成|输出|续写|改写|修改|修订|继续|接着|写|保存|导出)', target_text)
    ):
        delivery_type = 'outline' if author_hand_edited else 'episode_outline'
    # 4. 全书改编大纲 / 总纲 / 章纲 / 卷纲 / 梗概。
    elif re.search(r'(?:改编大纲|全书大纲|全书梗概|大纲|章纲|卷纲|总纲|提纲|梗概)', target_text):
        delivery_type = 'outline'
    # 5. 设定档案 / 人物小传 / 上架资料。
    elif re.search(r'(?:设定档案|人物小传|角色档案|世界观|上架资料)', target_text):
        delivery_type = 'document'
    else:
        return None

    return {
        'delivery_type': delivery_type,
        'requested_episodes': req_episodes or None,
        'min_episode': min_episode,
        'requested_chapters': req_chapters or None,
        'books': list(directive.get('books') or []),
        'author_hand_edited': author_hand_edited,
    }


def _novel_v12_save_nudge(state, final_response, session_id, *, attempt=0, total_attempts=0, max_total_attempts=0):
    """小说 Agent V1.2 写完正文但以纯文本结束本跳时，给一次受控续跳让模型自行调用保存或按规范修订。

    宿主绝不替模型切分或代存稿件：
    - 仅作用于获批的 novel-1-2，共用可信本轮授权判定（拒存/只读/仅纠正/来源不可信一律放行不催）；
    - 先从用户原话定交付类型与明确范围，再校验展示文本的顶层结构、集号/章号与单集字数（450–600 汉字），
      单集解析失败、多集混写或短稿绝不降级成普通大纲保存；
    - 区分忽略、工具失败与真实入库三态：真实入库后交付下一独立目标时走 delivery_progress 受控额度，
      临近整轮硬上限前明确提示收批，绝不先展示下一集再无声结束。
    """
    if not isinstance(final_response, str) or not final_response.strip():
        return None
    turn_id = str(state.get('turn_id') or '').strip()
    if not turn_id:
        return None

    from .delivery_authorization import turn_write_authorization
    auth = turn_write_authorization(session_id, turn_id)
    if not (auth['trusted'] and auth['allow_nudge'] and auth['write_allowed']):
        return None

    intent = _resolve_novel12_delivery_intent(auth)
    if intent is None:
        return None

    from .agent_delivery import novel_chapter_body
    from .document_evidence import check_episode_outline_length, episode_outline_from_reply
    from . import reply_text

    unsaved = reply_text.pending_unsaved_reply_info(session_id, turn_id)
    if unsaved is None or not unsaved.text:
        return None
    cleaned = reply_text._manuscript_text(final_response)
    compact = reply_text._compact(cleaned)
    if len(compact) < 80 or reply_text.work_note(None, cleaned):
        return None
    if reply_text._compact(reply_text._manuscript_text(unsaved.text)) != compact:
        return None
    if _looks_like_direction_menu(cleaned):
        return None

    with _LOCK:
        saved_count = int(state.get('self_delivery_saved_count') or 0)
        saved_targets = set(state.get('self_delivery_saved_targets') or ())
        saved_digests = set(state.get('self_delivery_saved_digests') or ())
        awaiting_save = bool(state.get('self_delivery_awaiting_save'))
        pending_mode = str(state.get('self_delivery_pending_mode') or '')
        last_event = str(state.get('self_delivery_last_event') or 'none')
        correction_count = int(state.get('self_delivery_correction_count') or 0)
        nudged_digests = set(state.get('self_delivery_nudged_digests') or ())
        state['self_delivery_intent_type'] = intent['delivery_type']

    # 若上次已发出“立即调用保存”的提醒而模型未调工具直接停在纯文本，视为忽略并立即止步防循环。
    if awaiting_save and pending_mode == 'save':
        return None
    if _looks_like_delivery_closing(cleaned, saved_count):
        return None

    digest = reply_text._text_digest(cleaned)
    if digest in nudged_digests or digest in saved_digests:
        return None

    delivery_type = intent['delivery_type']
    req_episodes = intent['requested_episodes']
    min_episode = intent.get('min_episode')
    req_chapters = intent['requested_chapters']
    book_hint = f'《{intent["books"][0]}》' if intent['books'] else '《书名》'
    near_cap = bool(max_total_attempts and (total_attempts + 1) >= max_total_attempts)
    tail_close = (
        '这是本轮最后一次保存额度：请仅调用保存工具落库本份稿件，保存成功后立即结束本批并清晰说明已交付范围与下一集起点，不要在本轮继续展示下一集。'
        if near_cap else
        '保存成功后，若本轮还有未交付的后续集数再继续逐集核验、展示并保存；全部完成后简短收尾并给出下一步建议卡。'
    )

    nudge = None
    mode = 'save'  # 'save' 表示合规成稿直接保存；'correct' 表示结构/范围/字数未达标需模型重写
    target_key = None

    if delivery_type == 'episode_outline':
        units = reply_text._candidate_heading_units(cleaned)
        ep_nums = sorted(n for u, n in (units or set()) if u == '集')
        ep_outline = episode_outline_from_reply(final_response)
        # 多集混写或单集顶层格式不合规：绝不降级成普通 kind="outline"，要求模型按单集规则重写。
        if len(ep_nums) > 1 or not ep_outline:
            mode = 'correct'
            nudge = (
                '你刚才展示的单集细纲未满足小说 V1.2 的单集格式要求（每次只能单独展示一集，首行独占一行写“第X集 集名”，'
                '不能在同一条回复里混写多集，也不能省略独立集标题）。请先用 drama_agent_document(action="check", '
                'kind="outline", episode_outline_length=true, content=本集完整标题和细纲) 核对单集正文字数至 450–600 汉字，'
                '通过后再单独完整展示这一集，并用 drama_agent_document(action="save", kind="outline", '
                f'name="{book_hint}第X集细纲 V1", episode_outline_length=true, from_reply=true) 保存。'
            )
        else:
            title_line = ep_outline.splitlines()[0].strip()
            ep_units = reply_text._candidate_heading_units(ep_outline, first_line_only=True) or set()
            ep_num = next((n for u, n in ep_units if u == '集'), None)
            if (req_episodes and (ep_num is None or ep_num not in req_episodes)) or (
                min_episode is not None and (ep_num is None or ep_num < min_episode)
            ):
                mode = 'correct'
                wanted = (
                    '、'.join(f'第{n}集' for n in sorted(req_episodes))
                    if req_episodes else f'第{min_episode}集起'
                )
                nudge = (
                    f'本轮用户明确要求交付的是 {wanted} 的单集细纲，而刚才展示的是「{title_line}」（不在请求范围内），请勿保存错集。'
                    f'请按要求改为编写 {wanted} 的单集细纲，先用 episode_outline_length=true 核验正文至 450–600 汉字，再单独展示并保存。'
                )
            else:
                chk = check_episode_outline_length(ep_outline)
                if not chk.get('ok'):
                    mode = 'correct'
                    actual = chk.get('han_characters', 0)
                    nudge = (
                        f'刚才展示的单集细纲「{title_line}」正文约 {actual} 个汉字，未达到单集 450–600 汉字要求，不能直接保存。'
                        '请按字数要求补足或精简后，先调用 drama_agent_document(action="check", kind="outline", '
                        'episode_outline_length=true, content=修改后完整单集细纲) 核验通过，再单独展示完整细纲并用 '
                        f'drama_agent_document(action="save", kind="outline", name="{book_hint}第{ep_num or "X"}集细纲 V1", '
                        'episode_outline_length=true, from_reply=true) 保存。'
                    )
                else:
                    target_key = _delivery_target_key('episode_outline', number=ep_num, name=title_line)
                    if target_key in saved_targets:
                        return None
                    nudge = (
                        f'你刚才已经在回复中完整展示了单集细纲「{title_line}」，尚未调用保存工具生成稿件卡与 Word。'
                        f'请现在直接调用 drama_agent_document(action="save", kind="outline", name="{book_hint}第{ep_num or "X"}集细纲 V1", '
                        'episode_outline_length=true, from_reply=true) 保存刚写出的这份正文（系统会自动承接刚才写出的正文，不要重复输出全文）。'
                        + tail_close
                    )

    elif delivery_type == 'novel':
        novel_body = novel_chapter_body(final_response)
        # 严格检查章节正文结构，缺少独立章标题时绝不降级成普通大纲。
        if not novel_body or len(reply_text._compact(novel_body)) < 160:
            mode = 'correct'
            nudge = (
                '本轮要求交付小说章节正文，但刚才回复缺少规范的独立章标题开头（首行独占一行写“第X章 章名”，其后空行写完整故事正文），'
                '不能按普通大纲保存。请从规范章标题开始完整写出本章正文，再用 drama_agent_document(action="save", kind="novel", '
                f'name="{book_hint}第X章", from_reply=true) 保存。'
            )
        else:
            title_line = novel_body.splitlines()[0].strip()
            ch_units = reply_text._candidate_heading_units(novel_body, first_line_only=True) or set()
            ch_num = next((n for u, n in ch_units if u == '章'), None)
            if req_chapters and (ch_num is None or ch_num not in req_chapters):
                mode = 'correct'
                wanted = '、'.join(f'第{n}章' for n in sorted(req_chapters))
                nudge = (
                    f'本轮用户要求的是 {wanted} 的小说正文，刚才展示的是「{title_line}」，请勿保存错章；'
                    f'请改为完整写出 {wanted} 的小说正文后再按 kind="novel", from_reply=true 保存。'
                )
            else:
                target_key = _delivery_target_key('novel', number=ch_num, name=title_line)
                if target_key in saved_targets:
                    return None
                nudge = (
                    f'你刚才已经在回复中完整写出了章节正文「{title_line}」，尚未调用保存工具生成稿件卡与 Word。'
                    f'请现在直接调用 drama_agent_document(action="save", kind="novel", name="{book_hint}第{ch_num or "X"}章", '
                    'from_reply=true) 保存刚写出的这份正文（系统会自动承接刚才写出的正文，不要重复输出全文）；保存完成后简短收尾并给出下一步建议卡。'
                )

    elif delivery_type == 'analysis':
        if req_chapters:
            units = reply_text._candidate_heading_units(cleaned)
            actual_chapters = {n for u, n in (units or set()) if u == '章'}
            if units is None or not req_chapters.issubset(actual_chapters):
                mode = 'correct'
                missing = sorted(req_chapters - actual_chapters)
                miss_text = '、'.join(f'第{n}章' for n in missing) if missing else '部分章节内容不完整'
                nudge = (
                    f'本轮要求的逐章摘要范围尚未写全（缺少或为空壳：{miss_text}），暂不能保存。'
                    '请按每章独立标题加完整摘要正文（或“第X章 章名：完整摘要”）补齐全部目标章节，'
                    '完整展示后再调用 drama_agent_document(action="save", kind="analysis", name="具体摘要稿件名", from_reply=true) 保存。'
                )
        if nudge is None:
            if len(compact) < 180:
                return None
            target_key = _delivery_target_key('analysis')
            if target_key in saved_targets:
                return None
            nudge = (
                '你刚才已经在回复中完整写出了分析/逐章摘要稿件，尚未调用保存工具生成稿件卡与 Word。'
                '请现在直接调用 drama_agent_document(action="save", kind="analysis", name="具体稿件名", from_reply=true) '
                '保存刚写出的这份正文（系统会自动承接刚才写出的正文，不要重复输出全文）；保存完成后简短收尾并给出下一步建议卡。'
            )

    elif delivery_type == 'outline':
        if len(compact) < 180:
            return None
        # 全书改编大纲 / 总纲 / 手改稿：绝不截取尾部单集，整篇按 kind="outline" 提示保存。
        target_key = _delivery_target_key('outline')
        if target_key in saved_targets:
            return None
        nudge = (
            '你刚才已经在回复中完整写出了大纲正文，尚未调用保存工具生成稿件卡与 Word。'
            f'请现在直接调用 drama_agent_document(action="save", kind="outline", name="{book_hint}改编大纲 V1", from_reply=true) '
            '保存刚才写出的完整大纲（将书名与版本替换为实际稿名；系统会自动承接完整正文，不要重复输出全文）；保存完成后简短收尾并给出下一步建议卡。'
        )

    elif delivery_type == 'document':
        if len(compact) < 180:
            return None
        target_key = _delivery_target_key('document')
        if target_key in saved_targets:
            return None
        nudge = (
            '你刚才已经在回复中完整写出了设定/资料文档，尚未调用保存工具生成稿件卡与 Word。'
            '请现在直接调用 drama_agent_document(action="save", kind="document", name="具体文档名", from_reply=true) '
            '保存刚写出的这份正文（系统会自动承接刚才写出的正文，不要重复输出全文）；保存完成后简短收尾并给出下一步建议卡。'
        )

    if not nudge:
        return None

    # 纠错类提醒最多给 2 次，且不享真实进展豁免；合规新目标保存提醒仅在首次交付或真实落库后切换到不同目标时享 delivery_progress 额度。
    if mode == 'correct':
        if correction_count >= 2:
            return None
        delivery_progress = False
    else:
        delivery_progress = (
            last_event != 'tool_failed'
            and target_key is not None
            and target_key not in saved_targets
            and (saved_count == 0 or last_event == 'saved')
        )

    with _LOCK:
        nudged = state.setdefault('self_delivery_nudged_digests', set())
        if digest in nudged:
            return None
        nudged.add(digest)
        state['self_delivery_awaiting_save'] = True
        state['self_delivery_pending_mode'] = mode
        state['self_delivery_pending_seq'] = unsaved.seq
        state['self_delivery_pending_digest'] = digest
        state['self_delivery_last_event'] = 'nudged'
        if mode == 'correct':
            state['self_delivery_correction_count'] = int(state.get('self_delivery_correction_count') or 0) + 1
    return {'action': 'continue', 'message': nudge, 'delivery_progress': delivery_progress}


def _revision_verdict(*,session_id='',final_response='',coding=False,attempt=0,total_attempts=0,max_total_attempts=0):
    """模型准备结束本轮时把关：回复里写了稿件却没保存，就按正常流程保存并核验；未通过且还有返修机会时让本轮继续返修。

    重放正式版员工的真实会话时，多集稿件的轮次里模型常常只在回复中写出正文、不调用保存，核验只能在收尾
    进行，字数不达标也无法在本轮返修。这里在本轮结束前补上保存与核验，返回 continue 让模型只重写未达标的集。
    """
    if coding or not session_id:
        return None
    state=_current(session_id)
    # 本轮状态在模型首次保存或核验时才激活；没保存过的稿件正是这里要补核的。
    if not state:
        return None
    from .agent_profiles import active_agent
    from .reply_text import _creative
    try:
        if not _creative(session_id) or active_agent(session_id)=='oa6-1':
            return None
        # 小说 Agent 只保留它自己用工具保存的稿件：宿主绝不按剧本标题规则代存；
        # 仅获批的小说 V1.2 在写完正文停住时启用受控续跳，V1.0/V1.1 保持原收尾逻辑。
        if _self_delivering(session_id):
            if active_agent(session_id) != 'novel-1-2':
                return None
            return _novel_v12_save_nudge(
                state, final_response, session_id,
                attempt=attempt, total_attempts=total_attempts, max_total_attempts=max_total_attempts,
            )
        if not state['last'] and not _deliverable_requested(state,session_id):
            return None
        source = (state.get('contract') or {}).get('source') or {}
        if source.get('message_uid') or source.get('message_row_id'):
            from .agent_delivery import mark_managed_turn
            mark_managed_turn(session_id, source)
        _save_checked_draft(state,session_id)
        _save_unsaved_reply(state,final_response,session_id)
    except Exception as exc:
        logging.getLogger(__name__).warning('结束前稿件核验失败（session=%s）: %s',session_id,exc,exc_info=True)
        return None
    if not AUTO_REVIEW_CONTINUATION:
        return _length_repair(state,session_id)
    from .requirement_turn_delivery import next_review
    pending=next_review(state,session_id)
    if pending is not None:
        return pending
    requested=requirement_revision.begin_repair(state,session_id)
    if not requested:
        return None
    issues=[row['name']+'：\n'+_feedback(row['report']) for row in requested]
    return {'action':'continue','message':'【以下稿件各自仅修改一次】'+ '\n\n'.join(issues)+
            '\n只处理各稿的具体问题，沿用各自原名保存，不再次检查同稿。其他独立新内容仍有自己的首次核验和一次修改。'
            '先用一句话流式说明修改什么，再输出需修改的正文并用 drama_agent_document(action="save", from_reply=true) 保存。'
            '结束时用一两句话说明实际修改；不输出通过、未通过或达标标签，不再复述全稿。'}


_LENGTH_CODES={'below_minimum','above_maximum'}


def _length_repair(state,session_id):
    """自动核验续轮关闭时，能力目录标了 length_revision 的主 Agent（Agent2.2）仍对字数不达标的稿件当轮返修一次。

    只交字数问题，不追加系统语义核验续轮；每份稿件只领取一次（requirement_revision.begin_repair），其他 Agent 维持关闭。
    2026-11-23 测试版：模型写完不调保存，收尾补存判三集低于下限却无人修订，员工拿到的是偏短稿。
    """
    from .agent_profiles import active_profile
    if not active_profile(session_id).get('length_revision'):
        return None
    current=requirement_revision.cycle(state)
    eligible=[]
    with closing(plugin_db('jubao-drama')) as conn:
        for identifier,target in current['targets'].items():
            if target['repair_requested'] or identifier in current['revised']:
                continue
            row=conn.execute('SELECT report FROM agent_document_quality WHERE document_id=?',(identifier,)).fetchone()
            report=json.loads(row[0]) if row else {}
            if (report.get('status')=='fail' and report.get('revisions_remaining',0)>0
                    and any(issue.get('code') in _LENGTH_CODES for issue in report.get('issues',[]))):
                eligible.append(identifier)
    requested=requirement_revision.begin_repair(state,session_id,eligible) if eligible else []
    if not requested:
        return None
    issues=[]
    for row in requested:
        report=row['report']
        length={**report,'issues':[issue for issue in report.get('issues',[]) if issue.get('code') in _LENGTH_CODES]}
        issues.append(row['name']+'：\n'+_feedback(length))
    return {'action':'continue','message':'【以下稿件仅按字数修改一次】'+'\n\n'.join(issues)+
            '\n只调整篇幅：保留已写的剧情、人物、台词意图、集尾卡点和格式，不足补具体动作与冲突，超出删重复动作与说明性台词，不灌水。'
            '沿用各自原名保存，不再次检查同稿。先用一句话流式说明修改什么，再输出需修改的正文并用 '
            'drama_agent_document(action="save", from_reply=true) 保存。结束时用一两句话说明实际修改；'
            '不输出通过、未通过或达标标签，不再复述全稿。'}


def _deliverable_requested(state,session_id):
    """本轮用户是否要了稿件：要求清单里有本轮的稿件类型或集数，或原话里有“写/续写/生成…剧本/大纲”。

    只让读稿、提问、分析的轮次（如“请你读取一下剧本内容”）不被当成交付：模型复述用户原稿时，
    原稿里的写法不能算作本轮稿件去核验。
    """
    contract=state['contract']
    text=((state.get('contract') or {}).get('source') or {}).get('original_text') or ''
    if not text:
        return False
    # “改编方案为什么…”中的“改编”是名词的一部分，纯问题不能变成自动存稿授权。
    direct=_authored_request(text)
    question=re.fullmatch(r'[^。！？?\n]*(?:为什么|怎么|如何|是什么|什么意思|是否|能否|可否)[^。！？?\n]*[？?]?',direct)
    requested=re.search(r'(?:帮我|替我|为我|请|我要|我想)[^。！？\n]{0,12}(?:写|生成|输出|制作|保存|导出)|'
                        r'^(?:(?:能否|可否|是否可以|你可以|你能|可以)\s*)?(?:写|撰写|生成|输出|给我|制作|保存|导出)',direct)
    if question and not requested:
        return False
    if requested:
        return True
    if any(row.get('kind') in {'output_kind','episode_range','edit_range'} for row in contract.get('active_requirements',[])):
        return True
    from .plain_documents import _delivery_requested
    if _delivery_requested(text):
        return True
    from .task_requirement_extract import extract
    try:
        from .agent_profiles import active_agent
        return bool(extract({'original_text':text,'wrapper_settings':{}},{},selected_agent=active_agent(session_id) or '')[1].get('creative'))
    except Exception:
        return False


def _requested_kind(state,session_id):
    contract=state['contract']
    return next((row.get('value') for row in contract.get('active_requirements',[]) if row.get('kind')=='output_kind'),None)


def _save_checked_draft(state,session_id):
    """本轮核验过、模型却没保存的最后一版在收尾时补存，卡片才显示最新稿。

    先于回复补存执行：最终回复若又写出更新的正文，会作为更新版本保存；与刚补存的相同则按摘要去重。
    """
    from . import reply_text
    pending=reply_text.take_checked(session_id,state.get('turn_id'))
    if not pending:
        return
    from .agent_delivery import _auto_capture_allowed
    from .agent_documents import document_action
    request=((state.get('contract') or {}).get('source') or {}).get('original_text') or ''
    task=(state.get('contract') or {}).get('current_task') or {}
    if task.get('read_only') or task.get('correction_only') or not _auto_capture_allowed(request):
        return
    saved=document_action({'action':'save','kind':pending['kind'],'name':pending['name'],'content':pending['content']},session_id,
                          quality_checker=lambda document,session:saved_quality(document,session,None),defer_revision=True)
    key=(reply_text.hermes_home_key(),session_id)
    reply_text._NAMES[key]=(saved.get('document') or {}).get('name') or pending['name']


def _save_unsaved_reply(state,response_text,session_id):
    """回复中未保存的稿件走与工具保存相同的流程；只重写了未达标几集时先合并回整批稿件。"""
    from .agent_delivery import _auto_capture_allowed, _manuscripts
    from .agent_documents import document_action
    from . import reply_text
    from .requirement_checks import merge_revised_episodes
    request=((state.get('contract') or {}).get('source') or {}).get('original_text') or ''
    task=state.get('contract',{}).get('current_task') or {}
    if task.get('read_only') or task.get('correction_only') or not _auto_capture_allowed(request):
        return
    from .agent_delivery import _clean
    from .requirement_checks import _episodes
    requested=_requested_kind(state,session_id)
    if not state.get('last'):
        from .continuation_context import merge_unfinished_reply
        response_text=merge_unfinished_reply(state['contract'],response_text or '')
    manuscripts=_manuscripts(response_text or '',request, allow_fallback=not bool(state.get('delivery_checks') or state.get('last')))
    whole=_clean(response_text or '')
    if requested in {'script','outline'} and len(manuscripts)>1 and _episodes(whole):
        # 用户本轮要的是一份大纲或一批剧本：回复里按“阶段”“一、二、三”分节写出时仍是同一份稿件。
        from .reply_text import _PREAMBLE
        lines=whole.splitlines()
        while lines and (not lines[0].strip() or _PREAMBLE.match(lines[0])):
            lines=lines[1:]
        manuscripts=[{'kind':requested,'name':manuscripts[0]['name'],'content':'\n'.join(lines).strip()}]
    for manuscript in manuscripts:
        manuscript=_as_requested(manuscript,requested)
        # 分集正文仍需真实集标题；明确识别出的分析、方案与资料稿在补建议卡之前同样保存核验。
        if manuscript['kind'] not in {'analysis', 'document', 'novel', 'outline', 'script'}:
            continue
        if manuscript['kind'] == 'script' and not _episodes(manuscript['content']):
            continue
        content,name=manuscript['content'],manuscript['name']
        last=state['last']
        if last and hashlib.sha256(content.encode()).hexdigest()==last['content_sha256']:
            continue
        base=revision_base(session_id,manuscript['kind']) if len(manuscripts)==1 and manuscript['kind'] in {'script','outline'} else None
        merged=merge_revised_episodes(base,content) if base else None
        key=(reply_text.hermes_home_key(),session_id)
        if merged:
            content=merged
        if merged or (len(manuscripts)==1 and manuscript['kind'] in {'script','outline'}
                      and reply_text._revises_last_draft(session_id,manuscript['kind'],content)):
            name=reply_text._NAMES.get(key) or name
        # pre_verify 钩子只有 30 秒，这里仅保存并做本地客观核验。
        saved=document_action({'action':'save','kind':manuscript['kind'],'name':name,'content':content},session_id,
                              quality_checker=lambda document,session:saved_quality(document,session,None), defer_revision=True)
        reply_text._NAMES[key]=(saved.get('document') or {}).get('name') or name


_LABEL_KEYS=('label','title','name','action','option')
_PROMPT_KEYS=('prompt','content','message','request','text','value','description')


def _normalize_suggestions(text):
    """前端只认 label/prompt：模型写成 title/content 等近义字段时整张卡片不显示（测试版重放中出现过），收尾时统一改正。"""
    def fix(match):
        body=match.group(2)
        try:
            # 与前端一致：去掉 ]、} 前多余的逗号，引号内的内容不动。
            values=json.loads(re.sub(r'("(?:\\.|[^"\\])*")|,\s*([}\]])',lambda m:m.group(1) or m.group(2),
                                     re.sub(r'^json[ \t]*\r?\n','',body.strip(),flags=re.I)))
        except ValueError:
            return match.group(0)
        if isinstance(values,dict):
            values=next((values[key] for key in ('suggestions','options','items') if key in values),values)
        if not isinstance(values,list):
            return match.group(0)
        cards=[]
        for item in values:
            if not isinstance(item,dict):
                continue
            label=next((item[key] for key in _LABEL_KEYS if isinstance(item.get(key),str) and item[key].strip()),'')
            prompt=next((item[key] for key in _PROMPT_KEYS if isinstance(item.get(key),str) and item[key].strip()),'') or label
            if not label and prompt:
                label=prompt
            if not label:
                continue
            card={'label':label.strip().splitlines()[0][:30],'prompt':prompt.strip()}
            if item.get('recommended') is True and not any(row.get('recommended') for row in cards):
                card['recommended']=True
            cards.append(card)
        if not cards or cards==values:
            return match.group(0)
        return match.group(1)+json.dumps(cards,ensure_ascii=False)+match.group(3)
    return re.sub(r'((?:^|\n)[ \t]*```[ \t]*studio-suggestions[ \t]*\r?\n)([\s\S]*?)(\r?\n[ \t]*```)',fix,text or '',flags=re.I)


def transform_llm_output(*,response_text='',session_id='',turn_id='',**_kwargs):
    """保留模型的流式修改说明，只规范下一步卡片并去掉上游截断留下的符号乱码；内部核验状态不追加到正文。"""
    from .agent_delivery import SYMBOL_RUN_NOTE, strip_symbol_runs
    text,_=strip_symbol_runs(response_text or '','\n\n'+SYMBOL_RUN_NOTE+'\n\n')
    fixed=_normalize_suggestions(text)
    return fixed if fixed!=(response_text or '') else None



def on_session_end(*,session_id='',turn_id='',**_kwargs):
    """交付收尾完成后仅清理当前轮内存；已保存正文及阅读证据继续保留。"""
    with _LOCK:
        state=_TURNS.get(_key(session_id))
        if state and turn_id==state['turn_id']:
            from .agent_delivery import mark_managed_input
            mark_managed_input(session_id,state.get('delivery_input'))
            del _TURNS[_key(session_id)]
