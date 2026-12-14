"""语义审稿路由的契约：运营审稿策略里的接入名能落到员工工作区的接入上；主模型出错或超时时，真实 Hermes 辅助调用
只请求主模型一次就换备用模型，不在同一接入上重试。

背景（2026-11-26）：测试版审稿用会话模型 gpt-6.2-astra，60 秒无输出后同接入重试，保存一步用了约 104 秒；
用户要求改为 aigateway 的 gemini-3.8-flash 为主、codex2api.xlbby 的 gpt-6.2-astra 为备用。"""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import threading
import time

import pytest

SERVER = Path(__file__).resolve().parents[3] / 'apps/drama-studio/server'
spec = importlib.util.spec_from_file_location('review_profiles', os.environ.get('PROFILE_SOURCE', str(SERVER / 'profiles.py')))
profiles = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profiles)
settings_spec = importlib.util.spec_from_file_location('review_worker_settings', SERVER / 'worker-settings.py')
worker_settings = importlib.util.module_from_spec(settings_spec)
settings_spec.loader.exec_module(worker_settings)

GEMINI, ASTRA = 'studio-gemini-endpoint', 'studio-astra-endpoint'
POLICY = {'version': 1, 'reasoning_effort': 'low',
          'routes': [{'provider': GEMINI, 'model': 'gemini-3.8-flash'}, {'provider': ASTRA, 'model': 'gpt-6.2-astra'}]}


def _write_policy(root, value):
    path = root / 'studio' / 'review-policy.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def _worker_config(tmp_path, monkeypatch, base):
    """运营配置 → worker-settings 代理接入 → 代理按账号发出的接入 → profiles 生成员工配置，全程用真实函数。"""
    operator = {'model': {'provider': 'jubao-main', 'default': 'gpt-6.2-astra'},
                'providers': {'jubao-main': {'base_url': 'https://main.example/v1', 'key_env': 'MAIN_KEY', 'transport': 'codex_responses',
                                             'models': ['gpt-6.2-astra']},
                              GEMINI: {'base_url': 'https://gemini.example/v1', 'key_env': 'GEMINI_KEY', 'transport': 'chat_completions',
                                       'models': ['gemini-3.8-flash', 'gemini-4-hydrogen']},
                              ASTRA: {'base_url': 'https://astra.example/v1', 'key_env': 'ASTRA_KEY', 'transport': 'chat_completions',
                                      'models': ['gpt-6.2-astra', 'gpt-6.2-sol']}}}
    import hermes_cli.config
    import hermes_cli.runtime_provider
    monkeypatch.setattr(hermes_cli.config, 'load_config', lambda: operator)
    monkeypatch.setattr(hermes_cli.runtime_provider, 'resolve_runtime_provider',
                        lambda **_: {'api_key': 'main', 'base_url': 'https://main.example/v1', 'api_mode': 'codex_responses'})
    connections = worker_settings._profile_connections({'MAIN_KEY': 'm', 'GEMINI_KEY': 'g', 'ASTRA_KEY': 'a'})
    monkeypatch.undo()
    token = 't' * 32
    scope = lambda index: f'{base}/scope/{chr(97 + index) * 32}/v1'.replace('/v1/scope', '/scope')
    inference = {'base_url': scope(0), 'token': token, 'model': connections['defaultModel'], 'models': connections['models'],
                 'api_mode': 'codex_responses',
                 'providers': [{'id': entry['id'], 'name': entry['name'], 'base_url': scope(index), 'token': token,
                                'model': entry['defaultModel'], 'models': entry['models'], 'api_mode': entry['apiMode']}
                               for index, entry in enumerate(connections['providers'], 1)]}
    home = tmp_path / 'studio-workers' / ('studio-' + '0' * 20)
    home.mkdir(parents=True)
    return home, profiles._config(home, profiles._inference_route(inference))


@pytest.fixture
def upstream():
    seen, behaviour = [], {'gemini-3.8-flash': 'error'}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            seen.append((self.path, body))
            mode = behaviour.get(body.get('model'), 'ok')
            if mode == 'slow':
                time.sleep(4)
            if mode == 'error':
                data = json.dumps({'error': {'message': 'upstream overloaded', 'type': 'server_error'}}).encode()
                self.send_response(500)
            else:
                content = json.dumps({'checks': [{'requirement_id': 'R1', 'status': 'pass', 'evidence': 'P00001', 'reason': body['model']}]})
                data = json.dumps({'id': 'x', 'object': 'chat.completion', 'model': body['model'], 'choices': [
                    {'index': 0, 'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}).encode()
                self.send_response(200)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_address[1]}/v1', seen, behaviour
    server.shutdown()


def test_policy_names_operator_endpoints_and_reaches_worker_route(tmp_path, monkeypatch):
    _write_policy(tmp_path, POLICY)
    home, config = _worker_config(tmp_path, monkeypatch, 'http://127.0.0.1:34001/v1')
    route = config['auxiliary']['jubao_requirement_review']
    providers = config['providers']
    assert providers[route['provider']]['base_url'].endswith('/v1') and 'gemini-3.8-flash' in providers[route['provider']]['models']
    assert route['model'] == 'gemini-3.8-flash' and route['extra_body'] == {'reasoning_effort': 'low'}
    assert route['transient_retries'] == 0 and route['timeout'] < route['fallback_chain'][0]['timeout']
    backup = route['fallback_chain'][0]
    assert backup['model'] == 'gpt-6.2-astra' and 'gpt-6.2-sol' in providers[backup['provider']]['models']
    assert 'api_key' not in route and 'api_key' not in backup
    # 要求提取（每轮后台跑，下一次模型调用前最多等 30 秒）同走策略接入，主模型等待比审稿更短。
    extract = config['auxiliary']['jubao_requirement_extract']
    assert (extract['provider'], extract['model'], extract['transient_retries']) == (route['provider'], route['model'], 0)
    assert extract['extra_body'] == route['extra_body'] and extract['timeout'] < route['timeout']
    assert [row['model'] for row in extract['fallback_chain']] == [row['model'] for row in route['fallback_chain']]
    # 其他插件任务与无策略时一致，仍用会话模型、账号默认模型作后备。
    assert config['auxiliary']['jubao_timeline']['provider'] == 'auto'


def test_without_policy_or_authorized_endpoint_review_keeps_default_route(tmp_path, monkeypatch):
    home, config = _worker_config(tmp_path, monkeypatch, 'http://127.0.0.1:34001/v1')
    default = config['auxiliary']['jubao_requirement_extract']
    assert config['auxiliary']['jubao_requirement_review'] == default
    # 没有策略接入时仍跟随会话模型，但超时或断连直接换账号默认模型，不在同一接入上再等两轮。
    assert default['provider'] == 'auto' and default['transient_retries'] == 0 and default['fallback_chain']
    _write_policy(tmp_path, {'version': 1, 'routes': [{'provider': 'studio-removed', 'model': 'gemini-3.8-flash'},
                                                      {'provider': GEMINI, 'model': 'gpt-6.2-astra'}]})
    assert profiles._plugin_aux(config, home)['jubao_requirement_review'] == default


def test_malformed_or_shared_policy_is_refused(tmp_path):
    home = tmp_path / 'studio-workers' / ('studio-' + '0' * 20)
    home.mkdir(parents=True)
    for value in ({**POLICY, 'api_key': 'x'}, {**POLICY, 'routes': []}, {**POLICY, 'reasoning_effort': 'ultra'},
                  {**POLICY, 'routes': [{'provider': GEMINI, 'model': 'gemini-3.8-flash', 'base_url': 'https://evil.example'}]}):
        _write_policy(tmp_path, value)
        with pytest.raises(ValueError):
            profiles._review_policy(home)
    _write_policy(tmp_path, POLICY)
    (tmp_path / 'studio' / 'review-policy.json').chmod(0o644)
    with pytest.raises(ValueError):
        profiles._review_policy(home)


def _call_review(home, base, monkeypatch):
    from hermes_constants import set_hermes_home_override
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('STUDIO_INFERENCE_TOKEN', 'fixture-token')
    set_hermes_home_override(home)
    from agent.auxiliary_client import call_llm
    schema = {'type': 'object', 'properties': {'checks': {'type': 'array'}}, 'required': ['checks']}
    return call_llm(task='jubao_requirement_review', messages=[{'role': 'user', 'content': '核对稿件'}],
                        temperature=0.0, max_tokens=800,
                        extra_body={'response_format': {'type': 'json_schema', 'json_schema': {
                            'name': 'plugin_structured_output', 'schema': schema, 'strict': False}}},
                        main_runtime={'model': 'gpt-6.2-astra', 'provider': 'studio-inference', 'base_url': base,
                                      'api_key': 'fixture-token', 'api_mode': 'chat_completions'})


@pytest.mark.parametrize('failure', ['error', 'slow'])
def test_primary_failure_switches_to_backup_without_same_provider_retry(tmp_path, monkeypatch, upstream, failure):
    import hermes_yaml as yaml
    base, seen, behaviour = upstream
    behaviour['gemini-3.8-flash'] = failure
    _write_policy(tmp_path, POLICY)
    home, config = _worker_config(tmp_path, monkeypatch, base)
    route = config['auxiliary']['jubao_requirement_review']
    route['timeout'] = 2  # 生产为 60 秒；这里只缩短主模型等待，验证超时也直接换备用。
    for provider in config['providers'].values():
        provider['transport'] = 'chat_completions'
    for entry in [route, *route['fallback_chain']]:
        entry['api_mode'] = 'chat_completions'
    config['model']['api_mode'] = 'chat_completions'
    (home / 'config.yaml').write_text(yaml.safe_dump(config))
    response = _call_review(home, base, monkeypatch)
    models = [body['model'] for _, body in seen]
    assert models == ['gemini-3.8-flash', 'gpt-6.2-astra'], models
    assert 'gpt-6.2-astra' in response.choices[0].message.content
    primary, backup = (body for _, body in seen)
    assert primary['reasoning_effort'] == 'low' and primary['response_format']['type'] == 'json_schema'
    assert seen[0][0] != seen[1][0], '主备必须走各自的代理接入'
    assert backup['response_format']['type'] == 'json_schema'
