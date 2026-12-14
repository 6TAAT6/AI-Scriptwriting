"""2026-11-25 正式版审查清单第 23 项回归：一次刷新只构建一份稿件快照，无导出时不读取全账号回执缓存。"""
from contextlib import closing
import importlib
import importlib.util
from pathlib import Path
import shutil

from fastapi import FastAPI
from starlette.testclient import TestClient


ROOT = Path(__file__).resolve().parents[3]


def test_refresh_builds_one_snapshot_and_skips_receipt_cache_without_exports(tmp_path, monkeypatch):
    from agent.secret_scope import is_multiplex_active, set_multiplex_active
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager
    from hermes_cli.web_routers.config_env import _config_profile_scope
    from hermes_state import SessionDB

    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'state'))
    bundled = tmp_path / 'bundled'; bundled.mkdir()
    monkeypatch.setenv('HERMES_BUNDLED_PLUGINS', str(bundled))
    spec = importlib.util.spec_from_file_location('studio_session_documents_snapshot', ROOT / 'apps/drama-studio/server/session_documents.py')
    route = importlib.util.module_from_spec(spec); spec.loader.exec_module(route)
    app = FastAPI(); app.include_router(route.router)
    client = TestClient(app)
    home = tmp_path / 'state/profiles/a'
    before = is_multiplex_active()
    _reset_plugin_managers_for_tests()
    try:
        shutil.copytree(ROOT / 'extensions/jubao-drama', home / 'plugins/jubao-drama', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (home / 'workspace').mkdir()
        (home / 'config.yaml').write_text('plugins:\n  enabled: [jubao-drama]\nstudio_security:\n  restricted: true\n  require_agent_invocation: true\n')
        body = '第04集\n\n4-1场 办公室 日 内\n\n人物：林岚、顾淮\n\n△林岚拿出唯一证据，窗外骤然响起急促的雷声。\n\n林岚：这份记录已经足够证明真相，我们必须赶在天亮之前离开这里。'
        with _config_profile_scope('a'):
            manager = get_plugin_manager(); manager.discover_and_load()
            loaded = manager._plugins['jubao-drama']
            assert loaded.error is None
            loaded.module.activate_agent('one-session', 'gm3-1')
            with closing(SessionDB(home / 'state.db')) as database:
                database.create_session('one-session', source='cli')
                database.append_message('one-session', role='user', content='请生成第04集剧本正文。')
                database.append_message('one-session', role='assistant', content=body)
            delivery = importlib.import_module(loaded.module.__name__ + '.agent_delivery')
        calls = []
        original = delivery._snapshot
        monkeypatch.setattr(delivery, '_snapshot', lambda *args, **kwargs: calls.append(args[0]) or original(*args, **kwargs))
        response = client.post('/api/studio/session-documents?profile=a', json={'session_id': 'one-session'})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload['ok'] is True and [row['content'] for row in payload['documents']] == [body]
        assert 'captures' not in payload
        assert calls == ['one-session']
        # 没有导出时不打开插件库读取回执缓存。
        def unexpected(*_args, **_kwargs):
            raise AssertionError('无导出时不应读取回执缓存')
        monkeypatch.setattr(delivery, 'plugin_db', unexpected)
        assert delivery._verify_exports([], []) == []
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(before)
