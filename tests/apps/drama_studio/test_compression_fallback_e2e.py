"""压缩三层接力端到端契约：穿过真实 inference-broker.mjs 员工代理与真实临时 HERMES_HOME。

覆盖：
1. 主模型 500 故障时穿过真实员工代理秒切同站第一备用 glm-5.4；
2. 阿里百炼网关层 HTTP 400 与 HTTP 200 SSE 流内触发内容风控（data_inspection_failed / inappropriate content）时，
   真实员工代理脱敏原文并投影 provider_content_filtered，Hermes 依次走完 qwen3.8-flash -> glm-5.4 -> 跨站 gpt-6.2-sol；
   普通请求格式 400（provider_request_rejected）直接抛出，绝不误走备用链；
3. 可控时钟下 5 秒隔离走势、同 URL 跨员工目录 A -> B -> A 隔离，以及三层全部耗尽时 ContextCompressor._generate_summary
   严格只发 3 次请求（绝不触发第 4 次重复请求 Qwen 或回退主对话模型）；
4. 真实员工路由启动期 check_compression_model_feasibility 与旧 context_length_cache.yaml（glm-5.4=204800）自动升级，
   确保 27 万压缩阈值不被压低。
"""
from contextlib import contextmanager
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

import hermes_yaml as yaml
from openai import BadRequestError
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BROKER_MJS = REPO_ROOT / 'apps/drama-studio/server/inference-broker.mjs'

spec = importlib.util.spec_from_file_location(
    'fallback_profiles',
    os.environ.get('PROFILE_SOURCE', str(REPO_ROOT / 'apps/drama-studio/server/profiles.py')),
)
profiles = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profiles)

ALI_OPERATOR = 'studio-353c2450-55c8-4651-9c5f-662d72625fd7'
CODEX_OPERATOR = 'studio-90a8d322-5fed-4a3e-b7cb-bfd40a8db001'
MAIN_OPERATOR = 'studio-main-00000000'
SECRET_CANARY = 'UPSTREAM_RAW_SECRET_CANARY_99182'

POLICY_V3 = {
    'version': 3,
    'routes': [
        {'provider': ALI_OPERATOR, 'model': 'qwen3.8-flash'},
        {'provider': ALI_OPERATOR, 'model': 'glm-5.4'},
        {'provider': CODEX_OPERATOR, 'model': 'gpt-6.2-sol'},
    ],
}


def _dest_id(operator_id: str) -> str:
    return 'provider-' + hashlib.sha256(operator_id.encode('utf-8')).hexdigest()[:24]


def _start_upstream(site_tag: str, seen: list, behavior_holder: dict):
    """启动单个真实上游模拟服务（main / bailian / codex），支持 JSON 与 SSE 响应。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            model = body.get('model')
            is_stream = bool(body.get('stream'))
            seen.append((site_tag, model))
            action = behavior_holder['fn'](site_tag, model, is_stream, body)
            mode = action[0]
            if mode == 'sse_error':
                _, event_payload = action
                self.send_response(200)
                self.send_header('content-type', 'text/event-stream; charset=utf-8')
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"\xe5\xbc\x80\xe5\xa4\xb4"}}]}\n\n')
                self.wfile.flush()
                err_frame = f'event: error\ndata: {json.dumps(event_payload, ensure_ascii=False)}\n\n'.encode('utf-8')
                self.wfile.write(err_frame)
                self.wfile.flush()
                return
            if mode == 'sse_ok':
                _, text = action
                self.send_response(200)
                self.send_header('content-type', 'text/event-stream; charset=utf-8')
                self.end_headers()
                chunk = {
                    'id': f'ok-{model}',
                    'object': 'chat.completion.chunk',
                    'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
                }
                self.wfile.write(f'data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n'.encode('utf-8'))
                self.wfile.flush()
                return
            _, status, payload = action
            if status == 200 and is_stream and isinstance(payload, dict) and 'choices' in payload:
                text = payload['choices'][0]['message']['content']
                self.send_response(200)
                self.send_header('content-type', 'text/event-stream; charset=utf-8')
                self.end_headers()
                chunk = {
                    'id': payload.get('id', 'ok-stream'),
                    'object': 'chat.completion.chunk',
                    'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
                }
                self.wfile.write(f'data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n'.encode('utf-8'))
                self.wfile.flush()
                return
            raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('content-type', 'application/json; charset=utf-8')
            self.send_header('content-length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_address[1]}/v1'


@contextmanager
def _running_real_broker_and_workers(tmp_path, initial_behavior):
    """启动 3 个独立上游 + 真实 Node inference-broker.mjs + 两个真实 provision 员工工作区。"""
    seen = []
    behavior_holder = {'fn': initial_behavior}
    srv_main, main_url = _start_upstream('main', seen, behavior_holder)
    srv_ali, ali_url = _start_upstream('bailian', seen, behavior_holder)
    srv_codex, codex_url = _start_upstream('codex', seen, behavior_holder)

    profile_a = 'studio-' + 'a' * 20
    profile_b = 'studio-' + 'b' * 20

    broker_cfg = {
        'brokerPath': str(BROKER_MJS),
        'profiles': [profile_a, profile_b],
        'settings': {
            'baseUrl': main_url,
            'apiKey': 'secret-main-' + SECRET_CANARY,
            'models': ['gemini-3.8-flash'],
            'defaultModel': 'gemini-3.8-flash',
            'apiMode': 'chat_completions',
            'operatorId': MAIN_OPERATOR,
            'siteId': 'site-main',
            'providers': [
                {
                    'id': _dest_id(ALI_OPERATOR),
                    'name': '创作模型服务 2',
                    'baseUrl': ali_url,
                    'apiKey': 'secret-ali-' + SECRET_CANARY,
                    'models': ['qwen3.8-flash', 'glm-5.4'],
                    'defaultModel': 'qwen3.8-flash',
                    'apiMode': 'chat_completions',
                    'operatorId': ALI_OPERATOR,
                    'siteId': 'bailian',
                },
                {
                    'id': _dest_id(CODEX_OPERATOR),
                    'name': '创作模型服务 3',
                    'baseUrl': codex_url,
                    'apiKey': 'secret-codex-' + SECRET_CANARY,
                    'models': ['gpt-6.2-sol'],
                    'defaultModel': 'gpt-6.2-sol',
                    'apiMode': 'chat_completions',
                    'operatorId': CODEX_OPERATOR,
                    'siteId': 'codex2api',
                },
            ],
        },
    }
    node_script = """
import { pathToFileURL } from 'node:url';
const cfg = JSON.parse(process.env.BROKER_TEST_CFG);
const { createInferenceBroker } = await import(pathToFileURL(cfg.brokerPath).href);
const broker = await createInferenceBroker(cfg.settings);
const scopes = Object.fromEntries(cfg.profiles.map(p => [p, broker.scope(p)]));
process.stdout.write(JSON.stringify({ baseUrl: broker.baseUrl, scopes }) + '\\n');
process.stdin.resume();
process.stdin.on('end', async () => { await broker.close(); process.exit(0); });
"""
    proc = subprocess.Popen(
        ['node', '--input-type=module', '-e', node_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, 'BROKER_TEST_CFG': json.dumps(broker_cfg)},
    )
    try:
        ready_line = proc.stdout.readline()
        assert ready_line, f'inference-broker.mjs 启动失败: {proc.stderr.read()}'
        broker_info = json.loads(ready_line)
        scopes = broker_info['scopes']

        policy = tmp_path / 'studio' / 'compression-policy.json'
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps(POLICY_V3), encoding='utf-8')
        policy.chmod(0o600)

        workers_root = tmp_path / 'studio-workers'
        res_a = profiles.provision(profile_a, inference=scopes[profile_a], workers_root=workers_root)
        res_b = profiles.provision(profile_b, inference=scopes[profile_b], workers_root=workers_root)
        home_a = Path(res_a['home'])
        home_b = Path(res_b['home'])
        yield {
            'seen': seen,
            'behavior': behavior_holder,
            'scopes': scopes,
            'home_a': home_a,
            'home_b': home_b,
            'profile_a': profile_a,
            'profile_b': profile_b,
        }
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)
        srv_main.shutdown()
        srv_ali.shutdown()
        srv_codex.shutdown()


def _activate_worker_env(monkeypatch, home: Path, token: str):
    from agent import auxiliary_client
    from hermes_constants import set_hermes_home_override

    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('STUDIO_INFERENCE_TOKEN', token)
    set_hermes_home_override(home)
    auxiliary_client._client_cache.clear()


def _ok_chat(model: str, text: str):
    return (
        'json',
        200,
        {
            'id': f'ok-{model}',
            'object': 'chat.completion',
            'model': model,
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 24, 'completion_tokens': 12, 'total_tokens': 36},
        },
    )


def test_real_broker_primary_500_switches_to_first_backup_glm_5_4(tmp_path, monkeypatch):
    def behavior(site, model, is_stream, body):
        if site == 'bailian' and model == 'glm-5.4':
            return _ok_chat(model, '## 同站第一备用摘要')
        return ('json', 500, {'error': {'message': 'qwen3.8-flash transient error ' + SECRET_CANARY, 'type': 'server_error'}})

    with _running_real_broker_and_workers(tmp_path, behavior) as env:
        from agent import auxiliary_client
        auxiliary_client._aux_unhealthy_until.clear()
        scope_a = env['scopes'][env['profile_a']]
        _activate_worker_env(monkeypatch, env['home_a'], scope_a['token'])

        response = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': '把短剧历史压缩成交接摘要'}],
            main_runtime={
                'model': 'gemini-3.8-flash',
                'provider': 'studio-inference',
                'base_url': scope_a['base_url'],
                'api_key': scope_a['token'],
                'api_mode': 'chat_completions',
            },
        )
        assert '同站第一备用摘要' in response.choices[0].message.content
        assert env['seen'][0] == ('bailian', 'qwen3.8-flash')
        assert env['seen'][-1] == ('bailian', 'glm-5.4')
        assert all(site == 'bailian' for site, _ in env['seen'])


def test_real_broker_http400_and_sse_content_filter_cascade_while_ordinary_400_aborts(tmp_path, monkeypatch):
    """真实员工代理同时覆盖：HTTP 400 风控、HTTP 200 SSE 流内风控（脱敏且级联跨站 Sol）、普通 400 直接抛错不级联。"""
    def http400_filter(site, model, is_stream, body):
        if site == 'bailian':
            return (
                'json',
                400,
                {
                    'error': {
                        'code': 'data_inspection_failed',
                        'message': f'Output data may contain inappropriate content. {SECRET_CANARY}',
                        'type': 'data_inspection_failed',
                    }
                },
            )
        if site == 'codex' and model == 'gpt-6.2-sol':
            return _ok_chat(model, '## 跨站保底摘要：HTTP 400 风控救援成功')
        return ('json', 500, {'error': {'message': 'unexpected route'}})

    with _running_real_broker_and_workers(tmp_path, http400_filter) as env:
        from agent import auxiliary_client
        auxiliary_client._aux_unhealthy_until.clear()
        scope_a = env['scopes'][env['profile_a']]
        _activate_worker_env(monkeypatch, env['home_a'], scope_a['token'])
        main_rt = {
            'model': 'gemini-3.8-flash',
            'provider': 'studio-inference',
            'base_url': scope_a['base_url'],
            'api_key': scope_a['token'],
            'api_mode': 'chat_completions',
        }

        # 1. 先直接探测真实员工代理对百炼 400 风控的公开投影：错误码固定为 provider_content_filtered 且绝不泄露原文密钥
        import urllib.error
        import urllib.request

        ali_scope_url = scope_a['providers'][0]['base_url'] + '/chat/completions'
        req = urllib.request.Request(
            ali_scope_url,
            data=json.dumps({'model': 'qwen3.8-flash', 'messages': [{'role': 'user', 'content': '测试'}]}).encode('utf-8'),
            headers={'authorization': f"Bearer {scope_a['token']}", 'content-type': 'application/json'},
            method='POST',
        )
        with pytest.raises(urllib.error.HTTPError) as http_err:
            urllib.request.urlopen(req, timeout=5)
        assert http_err.value.code == 400
        err_text = http_err.value.read().decode('utf-8')
        assert SECRET_CANARY not in err_text
        assert json.loads(err_text)['error']['code'] == 'provider_content_filtered'
        env['seen'].clear()

        # 2. HTTP 400 内容风控完整穿过真实员工代理：依次请求百炼 Qwen -> 百炼 GLM -> Codex Sol
        resp1 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': '压缩含鹤顶红与曼陀罗毒粉冲突桥段的短剧对话'}],
            main_runtime=main_rt,
        )
        assert 'HTTP 400 风控救援成功' in resp1.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]

        # 3a. HTTP 200 SSE 流中途触发嵌套结构内容风控：投影 provider_content_filtered 并级联到跨站 Sol
        auxiliary_client._aux_unhealthy_until.clear()
        env['seen'].clear()

        def sse_filter(site, model, is_stream, body):
            if site == 'bailian':
                return (
                    'sse_error',
                    {
                        'error': {
                            'code': 'data_inspection_failed',
                            'message': f'Output data may contain inappropriate content. {SECRET_CANARY}',
                        }
                    },
                )
            if site == 'codex' and model == 'gpt-6.2-sol':
                return ('sse_ok', '## 跨站保底摘要：嵌套 SSE 流内风控救援成功')
            return ('json', 500, {'error': {'message': 'unexpected route'}})

        env['behavior']['fn'] = sse_filter
        monkeypatch.setattr(auxiliary_client, '_provider_requires_stream', lambda provider, base_url='': True)
        resp2 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': '流式摘要强冲突反转剧情'}],
            main_runtime=main_rt,
        )
        assert '嵌套 SSE 流内风控救援成功' in resp2.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]

        # 3b. HTTP 200 SSE 流中途触发顶层 ResponseErrorEvent 形状（{type:"error", code, message} 无嵌套 .error）：同样投影 provider_content_filtered 并级联
        auxiliary_client._aux_unhealthy_until.clear()
        env['seen'].clear()

        def sse_top_level_filter(site, model, is_stream, body):
            if site == 'bailian':
                return (
                    'sse_error',
                    {
                        'type': 'error',
                        'code': 'data_inspection_failed',
                        'message': f'Output data may contain inappropriate content. {SECRET_CANARY}',
                    },
                )
            if site == 'codex' and model == 'gpt-6.2-sol':
                return ('sse_ok', '## 跨站保底摘要：顶层 ResponseErrorEvent 风控救援成功')
            return ('json', 500, {'error': {'message': 'unexpected route'}})

        env['behavior']['fn'] = sse_top_level_filter
        resp2_top = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': '顶层 SSE 错误帧流式摘要'}],
            main_runtime=main_rt,
        )
        assert '顶层 ResponseErrorEvent 风控救援成功' in resp2_top.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]
        monkeypatch.undo()
        _activate_worker_env(monkeypatch, env['home_a'], scope_a['token'])

        # 4. 普通 HTTP 400（即便错误文本提及 content_filter 字段名）与明确 context_length_exceeded（提及 content_filter）均不得误判为内容风控
        auxiliary_client._aux_unhealthy_until.clear()
        env['seen'].clear()

        def ordinary_400_mentioning_field(site, model, is_stream, body):
            return (
                'json',
                400,
                {
                    'error': {
                        'code': 'invalid_request_error',
                        'message': 'Unrecognized request argument supplied: content_filter ' + SECRET_CANARY,
                    }
                },
            )

        env['behavior']['fn'] = ordinary_400_mentioning_field
        with pytest.raises(BadRequestError) as bad_req:
            auxiliary_client.call_llm(
                task='compression',
                messages=[{'role': 'user', 'content': '提及 content_filter 字段名的普通参数 400 不应级联'}],
                main_runtime=main_rt,
            )
        assert SECRET_CANARY not in str(bad_req.value)
        assert 'provider_request_rejected' in str(bad_req.value)
        assert env['seen'] == [('bailian', 'qwen3.8-flash')]

        env['seen'].clear()

        def context_length_400_mentioning_field(site, model, is_stream, body):
            return (
                'json',
                400,
                {
                    'error': {
                        'code': 'context_length_exceeded',
                        'message': 'Prompt exceeds maximum context length (content_filter skipped) ' + SECRET_CANARY,
                    }
                },
            )

        env['behavior']['fn'] = context_length_400_mentioning_field
        with pytest.raises(BadRequestError) as ctx_req:
            auxiliary_client.call_llm(
                task='compression',
                messages=[{'role': 'user', 'content': '上下文超限提及 content_filter 不得丢原分类'}],
                main_runtime=main_rt,
            )
        assert SECRET_CANARY not in str(ctx_req.value)
        assert 'context_length_exceeded' in str(ctx_req.value)
        assert env['seen'] == [('bailian', 'qwen3.8-flash')]


def test_controllable_clock_5s_quarantine_same_url_a_b_a_and_exhaustion_without_4th_call(tmp_path, monkeypatch):
    """可控时钟下验证同 URL 临时员工 A -> B -> A、5 秒隔离期内跳过显式首选 Qwen+GLM，以及耗尽时不发第 4 次重复请求。"""
    def filter_bailian_ok_codex(site, model, is_stream, body):
        if site == 'bailian':
            return (
                'json',
                400,
                {'error': {'code': 'data_inspection_failed', 'message': 'Output data may contain inappropriate content.'}},
            )
        if site == 'codex' and model == 'gpt-6.2-sol':
            return _ok_chat(model, '## 跨站摘要成功')
        return ('json', 500, {'error': {'message': 'unexpected'}})

    with _running_real_broker_and_workers(tmp_path, filter_bailian_ok_codex) as env:
        from agent import auxiliary_client
        from agent.context_compressor import ContextCompressor

        auxiliary_client._aux_unhealthy_until.clear()
        auxiliary_client._aux_unhealthy_reason.clear()
        auxiliary_client._aux_unhealthy_logged_at.clear()

        # 让临时员工 B 与员工 A 共用完全相同的回环 scope URL 与 token（严格复现审查要求的“同 URL 的 A->B->A”）
        scope_a = env['scopes'][env['profile_a']]
        cfg_a_bytes = (env['home_a'] / 'config.yaml').read_bytes()
        (env['home_b'] / 'config.yaml').write_bytes(cfg_a_bytes)
        (env['home_b'] / '.env').write_bytes((env['home_a'] / '.env').read_bytes())

        clock = {'now': 1000.0}
        monkeypatch.setattr(auxiliary_client.time, 'time', lambda: clock['now'])

        main_rt = {
            'model': 'gemini-3.8-flash',
            'provider': 'studio-inference',
            'base_url': scope_a['base_url'],
            'api_key': scope_a['token'],
            'api_mode': 'chat_completions',
        }

        # t = 0s (1000.0): 员工 A 首次触发百炼风控 -> 依次请求 Qwen, GLM, Sol，且对员工 A 的百炼端点建立 5s 隔离
        _activate_worker_env(monkeypatch, env['home_a'], scope_a['token'])
        env['seen'].clear()
        r_a0 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': 'A 第 0 秒摘要'}],
            main_runtime=main_rt,
        )
        assert '跨站摘要成功' in r_a0.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]

        # t = 1s (1001.0): 切换到同 URL 的员工 B -> 不受员工 A 隔离影响，仍完整尝试 Qwen, GLM, Sol
        clock['now'] = 1001.0
        _activate_worker_env(monkeypatch, env['home_b'], scope_a['token'])
        env['seen'].clear()
        r_b1 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': 'B 第 1 秒摘要'}],
            main_runtime=main_rt,
        )
        assert '跨站摘要成功' in r_b1.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]

        # t = 4s (1004.0): 切回员工 A（仍在 5 秒隔离窗口内）-> 显式首选 Qwen 与同站 GLM 均被跳过，直达 Sol！
        clock['now'] = 1004.0
        _activate_worker_env(monkeypatch, env['home_a'], scope_a['token'])
        env['seen'].clear()
        r_a4 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': 'A 第 4 秒摘要'}],
            main_runtime=main_rt,
        )
        assert '跨站摘要成功' in r_a4.choices[0].message.content
        assert env['seen'] == [('codex', 'gpt-6.2-sol')]

        # t = 6s (1006.0, > 5s): 员工 A 的 5 秒隔离已到期 -> 恢复探测 Qwen, GLM, Sol
        clock['now'] = 1006.0
        env['seen'].clear()
        r_a6 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': 'A 第 6 秒恢复探测'}],
            main_runtime=main_rt,
        )
        assert '跨站摘要成功' in r_a6.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]

        # t = 20s (1020.0): 三层全部风控拒绝时，通过 ContextCompressor._generate_summary 实测外层不触发第 4 次重复调用
        clock['now'] = 1020.0
        env['seen'].clear()

        def reject_all_three(site, model, is_stream, body):
            return (
                'json',
                400,
                {'error': {'code': 'data_inspection_failed', 'message': 'Output data may contain inappropriate content.'}},
            )

        env['behavior']['fn'] = reject_all_three
        cfg_a = yaml.safe_load((env['home_a'] / 'config.yaml').read_text(encoding='utf-8'))
        compressor = ContextCompressor(
            model='gemini-3.8-flash',
            provider='studio-inference',
            base_url=scope_a['base_url'],
            api_key=scope_a['token'],
            api_mode='chat_completions',
            quiet_mode=True,
            threshold_tokens_cap=cfg_a['compression']['threshold_tokens'],
            proactive_prune_tokens=cfg_a['compression']['proactive_prune_tokens'],
            min_tail_user_messages=cfg_a['compression']['min_tail_user_messages'],
        )
        summary = compressor._generate_summary([
            {'role': 'user', 'content': '第一集冲突大纲'},
            {'role': 'assistant', 'content': '已起草第一集开场'},
        ])
        assert summary is None
        assert not getattr(compressor, '_summary_model_fallen_back', False)
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]

        # t = 21s (1021.0, 百炼与 Codex 均在 5s 隔离窗口内): 同一员工再次调用辅助摘要必须零上游请求，绝不回访隔离中的显式首选 Qwen
        clock['now'] = 1021.0
        env['seen'].clear()
        compressor_next = ContextCompressor(
            model='gemini-3.8-flash',
            provider='studio-inference',
            base_url=scope_a['base_url'],
            api_key=scope_a['token'],
            api_mode='chat_completions',
            quiet_mode=True,
            threshold_tokens_cap=cfg_a['compression']['threshold_tokens'],
            proactive_prune_tokens=cfg_a['compression']['proactive_prune_tokens'],
            min_tail_user_messages=cfg_a['compression']['min_tail_user_messages'],
        )
        summary_during_full_quarantine = compressor_next._generate_summary([
            {'role': 'user', 'content': '第二集冲突大纲'},
            {'role': 'assistant', 'content': '已起草第二集开场'},
        ])
        assert summary_during_full_quarantine is None
        assert env['seen'] == [], f'全部候选处于隔离期时必须零上游请求，实际发出: {env["seen"]}'

        # t = 26s (1026.0, > 5s): 两端隔离均到期后恢复完整三层探测
        clock['now'] = 1026.0
        env['seen'].clear()
        env['behavior']['fn'] = filter_bailian_ok_codex
        r_a26 = auxiliary_client.call_llm(
            task='compression',
            messages=[{'role': 'user', 'content': 'A 第 26 秒两端隔离到期恢复'}],
            main_runtime=main_rt,
        )
        assert '跨站摘要成功' in r_a26.choices[0].message.content
        assert env['seen'] == [
            ('bailian', 'qwen3.8-flash'),
            ('bailian', 'glm-5.4'),
            ('codex', 'gpt-6.2-sol'),
        ]


def test_worker_startup_feasibility_and_stale_glm_context_cache_upgrade(tmp_path, monkeypatch):
    """实际员工路由启动可行性检查与旧 context_length_cache.yaml（glm-5.4=204800）自动升级：绝不压低 27 万阈值。"""
    with _running_real_broker_and_workers(tmp_path, lambda s, m, st, b: _ok_chat(m, 'ok')) as env:
        from agent.context_compressor import ContextCompressor
        from agent.conversation_compression import check_compression_model_feasibility
        from agent import model_metadata

        home_a = env['home_a']
        scope_a = env['scopes'][env['profile_a']]

        # 在员工根目录写入真实格式的旧 context_length_cache.yaml（glm-5.4 曾被 glm-5 兜底写成 204800，gpt-6.2-sol 为 256000）
        cfg_a = yaml.safe_load((home_a / 'config.yaml').read_text(encoding='utf-8'))
        threshold = profiles._COMPRESSION['threshold_tokens']
        ali_route_url = cfg_a['auxiliary']['compression']['base_url']
        codex_route_url = cfg_a['auxiliary']['compression']['fallback_chain'][1]['base_url']

        stale_cache_path = home_a / 'context_length_cache.yaml'
        stale_cache_path.write_text(
            yaml.safe_dump({
                'context_lengths': {
                    'glm-5.4': 204800,
                    f"glm-5.4@{ali_route_url.rstrip('/')}": 204800,
                    f"gpt-6.2-sol@{codex_route_url.rstrip('/')}": 256000,
                },
            }),
            encoding='utf-8',
        )

        _activate_worker_env(monkeypatch, home_a, scope_a['token'])

        for model, route_url, provider_id in (
            ('qwen3.8-flash', ali_route_url, cfg_a['auxiliary']['compression']['provider']),
            ('glm-5.4', ali_route_url, cfg_a['auxiliary']['compression']['fallback_chain'][0]['provider']),
            ('gpt-6.2-sol', codex_route_url, cfg_a['auxiliary']['compression']['fallback_chain'][1]['provider']),
        ):
            ctx = model_metadata.get_model_context_length(model, base_url=route_url, provider=provider_id)
            assert ctx >= 1_000_000 and ctx > threshold, f'{model} 在员工代理路由下识别窗口过小: {ctx}'

        custom_providers = [
            {'name': pid, **pentry}
            for pid, pentry in cfg_a['providers'].items()
            if isinstance(pentry, dict)
        ]
        compressor = ContextCompressor(
            model='gpt-6.2-astra',
            provider='studio-inference',
            base_url=scope_a['base_url'],
            api_key=scope_a['token'],
            api_mode='chat_completions',
            quiet_mode=True,
            threshold_tokens_cap=threshold,
            custom_providers=custom_providers,
        )
        fake_agent = SimpleNamespace(
            compression_enabled=True,
            provider='studio-inference',
            model='gpt-6.2-astra',
            base_url=scope_a['base_url'],
            api_key=scope_a['token'],
            api_mode='chat_completions',
            _custom_providers=custom_providers,
            _aux_compression_context_length_config=None,
            context_compressor=compressor,
            _last_feasibility_notice=None,
            _compression_warning=None,
            _current_main_runtime=lambda: {
                'model': 'gpt-6.2-astra',
                'provider': 'studio-inference',
                'base_url': scope_a['base_url'],
                'api_key': scope_a['token'],
                'api_mode': 'chat_completions',
            },
        )
        check_compression_model_feasibility(fake_agent)
        assert fake_agent._compression_warning is None
        assert fake_agent._last_feasibility_notice is None
        assert compressor.threshold_tokens == threshold
