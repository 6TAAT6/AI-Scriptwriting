"""压缩策略 v3 三层接力路由、跨站身份校验、长期记忆隔离与后台写入守卫测试。"""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import hermes_yaml as yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVER_DIR = REPO_ROOT / 'apps/drama-studio/server'
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

spec = importlib.util.spec_from_file_location(
    'studio_compression_profile_test',
    os.environ.get('PROFILE_SOURCE', str(SERVER_DIR / 'profiles.py')),
)
profiles = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profiles)

ALI_OPERATOR = 'studio-353c2450-55c8-4651-9c5f-662d72625fd7'
CODEX_OPERATOR = 'studio-90a8d322-5fed-4a3e-b7cb-bfd40a8db001'
MAIN_OPERATOR = 'studio-main-00000000'
ALI_WORKER = profiles._worker_provider_id(ALI_OPERATOR)
CODEX_WORKER = profiles._worker_provider_id(CODEX_OPERATOR)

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


def make_worker_config():
    """构造贴合真实员工工作区的三接入配置：默认主接入 + 阿里百炼 + codex2api 跨站接入。"""
    providers = {
        'studio-inference': {
            'base_url': 'http://127.0.0.1:34001/v1',
            'key_env': 'STUDIO_INFERENCE_TOKEN',
            'transport': 'codex_responses',
            'models': ['gpt-6.2-astra', 'gpt-6.2-sol'],
            'operator_id': MAIN_OPERATOR,
            'site_id': 'site-main',
        },
        ALI_WORKER: {
            'name': '创作模型服务 2',
            'base_url': 'http://127.0.0.1:34001/scope/' + 'a' * 32 + '/v1',
            'key_env': 'STUDIO_INFERENCE_TOKEN',
            'transport': 'chat_completions',
            'models': ['qwen3.8-flash', 'glm-5.4', 'deepseek-v4.1-flash-1017', 'qwen4-max'],
            'operator_id': ALI_OPERATOR,
            'site_id': 'bailian',
        },
        CODEX_WORKER: {
            'name': '创作模型服务 3',
            'base_url': 'http://127.0.0.1:34001/scope/' + 'c' * 32 + '/v1',
            'key_env': 'STUDIO_INFERENCE_TOKEN',
            'transport': 'chat_completions',
            'models': ['gpt-6.2-astra', 'gpt-6.2-sol'],
            'operator_id': CODEX_OPERATOR,
            'site_id': 'codex2api',
        },
    }
    result = {
        'providers': providers,
        'model': {
            'provider': 'studio-inference',
            'default': 'gpt-6.2-astra',
            'base_url': providers['studio-inference']['base_url'],
            'api_mode': 'codex_responses',
        },
    }
    result['auxiliary'] = {'compression': profiles._summary_route(result)}
    result['auxiliary'].update(
        profiles._plugin_aux(result, Path('/nonexistent-studio-root/studio-workers/studio-' + '0' * 20))
    )
    return result


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve(strict=True)
        self.workers_root = self.root / 'studio-workers'
        self.workers_root.mkdir(parents=True)
        self.home = self.workers_root / 'studio-00000000000000000000'
        self.home.mkdir(parents=True)
        self.policy_file = self.root / 'studio/compression-policy.json'
        self.policy_file.parent.mkdir()
        self.policy_file.write_text(json.dumps(POLICY_V3), encoding='utf-8')
        self.policy_file.chmod(0o600)

    def test_golden_compression_thresholds_and_memory_scope(self):
        """验证压缩上限 27 万、关闭 6.4 万提前裁剪、保留尾部 4 轮，且仅开启 USER.md 个人画像。"""
        self.assertEqual(profiles._COMPRESSION, {
            'threshold_tokens': 270000,
            'proactive_prune_tokens': 0,
            'min_tail_user_messages': 4,
        })
        self.assertEqual(profiles._MEMORY, {
            'memory_enabled': False,
            'user_profile_enabled': True,
            'provider': '',
        })

    def test_v3_policy_maps_operator_providers_to_worker_three_tier_chain(self):
        """策略 v3 精确映射为：主 qwen3.8-flash -> 同站备 glm-5.4 -> 跨站 codex2api 保底 gpt-6.2-sol。"""
        c = make_worker_config()
        route = profiles._summary_route(c, preferred_provider=profiles._summary_policy(self.home))
        self.assertEqual(route['provider'], ALI_WORKER)
        self.assertEqual(route['model'], 'qwen3.8-flash')
        self.assertEqual(route['api_mode'], 'chat_completions')
        self.assertEqual(route['base_url'], c['providers'][ALI_WORKER]['base_url'])
        self.assertFalse(route['allow_main_model_fallback'])
        self.assertEqual(
            [(item['provider'], item['model'], item['base_url']) for item in route['fallback_chain']],
            [
                (ALI_WORKER, 'glm-5.4', c['providers'][ALI_WORKER]['base_url']),
                (CODEX_WORKER, 'gpt-6.2-sol', c['providers'][CODEX_WORKER]['base_url']),
            ],
        )

    def test_v3_policy_resolves_when_bailian_or_codex_is_default_studio_inference_and_persists_on_refresh(self):
        """当百炼或 Codex 被设为员工默认接入（studio-inference）时，v3 仍通过 operator_id 精确解析并落盘。"""
        worker_name = 'studio-' + '2' * 20
        bailian_default_inference = {
            'model': 'qwen4-max',
            'models': ['qwen4-max', 'qwen3.8-flash', 'glm-5.4'],
            'base_url': 'http://127.0.0.1:35101/scope/' + 'a' * 32 + '/v1',
            'token': 't' * 32,
            'api_mode': 'chat_completions',
            'operator_id': ALI_OPERATOR,
            'site_id': 'bailian',
            'providers': [
                {
                    'id': _dest_id(CODEX_OPERATOR),
                    'name': '创作模型服务 2',
                    'base_url': 'http://127.0.0.1:35101/scope/' + 'c' * 32 + '/v1',
                    'token': 't' * 32,
                    'model': 'gpt-6.2-sol',
                    'models': ['gpt-6.2-sol'],
                    'api_mode': 'chat_completions',
                    'operator_id': CODEX_OPERATOR,
                    'site_id': 'codex2api',
                },
            ],
        }
        created = profiles.provision(worker_name, inference=bailian_default_inference, workers_root=self.workers_root)
        worker_home = Path(created['home'])
        cfg1 = yaml.safe_load((worker_home / 'config.yaml').read_text(encoding='utf-8'))
        self.assertEqual(cfg1['memory'], profiles._MEMORY)
        self.assertEqual(cfg1['compression'], profiles._COMPRESSION)
        self.assertEqual(cfg1['auxiliary']['compression']['provider'], 'studio-inference')
        self.assertEqual(cfg1['auxiliary']['compression']['model'], 'qwen3.8-flash')
        self.assertEqual(
            [(row['provider'], row['model']) for row in cfg1['auxiliary']['compression']['fallback_chain']],
            [('studio-inference', 'glm-5.4'), (CODEX_WORKER, 'gpt-6.2-sol')],
        )

        # 切换默认接入到 Codex，再通过真实 refresh_inference 轮换落盘
        codex_default_inference = {
            'model': 'gpt-6.2-sol',
            'models': ['gpt-6.2-astra', 'gpt-6.2-sol'],
            'base_url': 'http://127.0.0.1:35102/scope/' + 'd' * 32 + '/v1',
            'token': 'u' * 32,
            'api_mode': 'chat_completions',
            'operator_id': CODEX_OPERATOR,
            'site_id': 'codex2api',
            'providers': [
                {
                    'id': _dest_id(ALI_OPERATOR),
                    'name': '创作模型服务 2',
                    'base_url': 'http://127.0.0.1:35102/scope/' + 'b' * 32 + '/v1',
                    'token': 'u' * 32,
                    'model': 'qwen3.8-flash',
                    'models': ['qwen3.8-flash', 'glm-5.4'],
                    'api_mode': 'chat_completions',
                    'operator_id': ALI_OPERATOR,
                    'site_id': 'bailian',
                },
            ],
        }
        profiles.refresh_inference(worker_name, inference=codex_default_inference, workers_root=self.workers_root)
        cfg2 = yaml.safe_load((worker_home / 'config.yaml').read_text(encoding='utf-8'))
        self.assertEqual(cfg2['memory'], profiles._MEMORY)
        self.assertEqual(cfg2['auxiliary']['compression']['provider'], ALI_WORKER)
        self.assertEqual(cfg2['auxiliary']['compression']['model'], 'qwen3.8-flash')
        self.assertEqual(
            [(row['provider'], row['model']) for row in cfg2['auxiliary']['compression']['fallback_chain']],
            [(ALI_WORKER, 'glm-5.4'), ('studio-inference', 'gpt-6.2-sol')],
        )

    def test_auto_discovery_enforces_cross_site_codex_even_when_bailian_lists_same_model(self):
        """无策略发现时：即便百炼也列出同名 gpt-6.2-sol，第二备用仍强制选跨站 codex2api；同站多接入也能拼出第一备用。"""
        self.policy_file.unlink()
        ali_2_op = 'studio-ali-secondary-002'
        ali_2_worker = profiles._worker_provider_id(ali_2_op)
        anon_worker = 'studio-model-anonymous0000000'
        cfg = {
            'providers': {
                ALI_WORKER: {
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'a' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'chat_completions',
                    'models': ['qwen3.8-flash', 'gpt-6.2-sol'],
                    'operator_id': ALI_OPERATOR,
                    'site_id': 'bailian',
                },
                ali_2_worker: {
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'b' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'chat_completions',
                    'models': ['glm-5.4', 'gpt-6.2-sol'],
                    'operator_id': ali_2_op,
                    'site_id': 'bailian',
                },
                anon_worker: {
                    # 无 site_id 的匿名本机回环地址绝不能被猜测成跨站 Codex
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'x' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'chat_completions',
                    'models': ['gpt-6.2-sol'],
                },
                CODEX_WORKER: {
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'c' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'chat_completions',
                    'models': ['gpt-6.2-sol'],
                    'operator_id': CODEX_OPERATOR,
                    'site_id': 'codex2api',
                },
            },
        }
        route = profiles._summary_route(cfg, preferred_provider=None)
        self.assertEqual(route['provider'], ALI_WORKER)
        self.assertEqual(route['model'], 'qwen3.8-flash')
        self.assertEqual(
            [(item['provider'], item['model']) for item in route['fallback_chain']],
            [(ali_2_worker, 'glm-5.4'), (CODEX_WORKER, 'gpt-6.2-sol')],
        )

        # 停用 Codex 接入后，绝不复制旧 fallback_chain 中的已停用路由，也不误选百炼或匿名回环的 gpt-6.2-sol
        cfg_with_stale = copy.deepcopy(cfg)
        cfg_with_stale['auxiliary'] = {'compression': copy.deepcopy(route)}
        cfg_with_stale['providers'][CODEX_WORKER]['enabled'] = False
        refreshed_route = profiles._summary_route(cfg_with_stale, preferred_provider=None)
        self.assertEqual(
            [(item['provider'], item['model']) for item in refreshed_route['fallback_chain']],
            [(ali_2_worker, 'glm-5.4')],
        )

        # 首选回环接入缺少可信 site_id 时，无法确认与 Codex 是否跨站，绝不声称建立跨站第二备用
        cfg_unknown_primary = copy.deepcopy(cfg)
        cfg_unknown_primary['providers'][ALI_WORKER].pop('site_id', None)
        cfg_unknown_primary['providers'][ALI_WORKER]['models'] = ['qwen3.8-flash', 'glm-5.4']
        unknown_primary_route = profiles._summary_route(cfg_unknown_primary, preferred_provider=None)
        self.assertEqual(
            [(item['provider'], item['model']) for item in unknown_primary_route['fallback_chain']],
            [(ALI_WORKER, 'glm-5.4')],
        )

    def test_legacy_v1_and_v2_policies_migrate_cleanly_and_missing_primary_branches_validate(self):
        """旧 v1(qwen4-max) 与 v2(gemini-3.8-flash-high) 策略显式识别迁移；缺少新首选时新老员工分支均重验白名单。"""
        for legacy_policy in (
            {'version': 1, 'provider': 'studio-model-0123456789abcdef', 'model': 'qwen4-max'},
            {
                'version': 2,
                'provider': 'studio-inference',
                'operator_provider': 'studio-new-gpt',
                'model': 'gpt-6-astra',
                'replace_model': 'gemini-3.8-flash-high',
            },
        ):
            self.policy_file.write_text(json.dumps(legacy_policy), encoding='utf-8')
            self.assertIsNone(profiles._summary_policy(self.home))
            c = make_worker_config()
            route = profiles._summary_route(c, preferred_provider=profiles._summary_policy(self.home))
            self.assertEqual(route['model'], 'qwen3.8-flash')
            self.assertEqual(
                [(item['provider'], item['model']) for item in route['fallback_chain']],
                [(ALI_WORKER, 'glm-5.4'), (CODEX_WORKER, 'gpt-6.2-sol')],
            )

        # 缺少 qwen3.8-flash 时：_summary_route 显式返回 None；老员工保留仍启用旧模型但剔除已停用 fallback_chain
        self.policy_file.unlink()
        legacy_worker = {
            'model': {'provider': 'studio-inference', 'default': 'gpt-6.2-astra', 'base_url': 'http://127.0.0.1:34001/v1', 'api_mode': 'codex_responses'},
            'providers': {
                'studio-inference': {
                    'base_url': 'http://127.0.0.1:34001/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'codex_responses',
                    'models': ['gpt-6.2-astra', 'gpt-6.1-sol'],
                },
                ALI_WORKER: {
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'n' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'chat_completions',
                    'models': ['qwen4-max'],
                },
                CODEX_WORKER: {
                    'enabled': False,
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'c' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'transport': 'chat_completions',
                    'models': ['gpt-6.2-sol'],
                },
            },
            'auxiliary': {
                'compression': {
                    'provider': ALI_WORKER,
                    'model': 'qwen4-max',
                    'base_url': 'http://127.0.0.1:34001/scope/' + 'o' * 32 + '/v1',
                    'key_env': 'STUDIO_INFERENCE_TOKEN',
                    'api_mode': 'chat_completions',
                    'fallback_chain': [
                        {'provider': CODEX_WORKER, 'model': 'gpt-6.2-sol', 'base_url': 'http://127.0.0.1:34001/scope/' + 'c' * 32 + '/v1'},
                    ],
                },
            },
        }
        self.assertIsNone(profiles._summary_route(legacy_worker, preferred_provider=None))
        fallback_route = profiles._validated_fallback_compression_route(legacy_worker)
        self.assertEqual(fallback_route['provider'], ALI_WORKER)
        self.assertEqual(fallback_route['model'], 'qwen4-max')
        self.assertEqual(fallback_route['base_url'], 'http://127.0.0.1:34001/scope/' + 'n' * 32 + '/v1')
        self.assertEqual(fallback_route['fallback_chain'], [])
        self.assertFalse(fallback_route['allow_main_model_fallback'])

    def test_operator_profile_align_persists_route_compression_and_memory_on_disk(self):
        """运营主 profile 落盘对齐：直接使用原始运营 ID，写入三层压缩链、27 万水位并关闭 MEMORY.md。"""
        op_home = self.root / 'profiles/jubao-drama'
        op_home.mkdir(parents=True)
        op_cfg = {
            'memory': {'memory_enabled': True, 'user_profile_enabled': True, 'provider': ''},
            'compression': {'threshold_tokens': 180000, 'proactive_prune_tokens': 64000, 'min_tail_user_messages': 3},
            'providers': {
                ALI_OPERATOR: {
                    'base_url': 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
                    'key_env': 'ALI_KEY',
                    'api_mode': 'chat_completions',
                    'models': {'qwen3.8-flash': {}, 'glm-5.4': {}},
                },
                CODEX_OPERATOR: {
                    'base_url': 'https://codex2api.xlbby.com/v1',
                    'key_env': 'CODEX_KEY',
                    'api_mode': 'chat_completions',
                    'models': {'gpt-6.2-sol': {}},
                },
            },
        }
        (op_home / 'config.yaml').write_text(yaml.safe_dump(op_cfg), encoding='utf-8')
        profiles._align_operator_config(op_home)
        after = yaml.safe_load((op_home / 'config.yaml').read_text(encoding='utf-8'))
        self.assertEqual(after['memory'], profiles._MEMORY)
        self.assertEqual(after['compression'], profiles._COMPRESSION)
        route = after['auxiliary']['compression']
        self.assertEqual(route['provider'], ALI_OPERATOR)
        self.assertEqual(route['model'], 'qwen3.8-flash')
        self.assertEqual(
            [(item['provider'], item['model']) for item in route['fallback_chain']],
            [(ALI_OPERATOR, 'glm-5.4'), (CODEX_OPERATOR, 'gpt-6.2-sol')],
        )

    def test_unauthorized_primary_target_raises_without_silent_downgrade(self):
        """当策略指定的主压缩模型未在账号授权列表中时，明确拒绝而非静默退回旧模型。"""
        c = make_worker_config()
        c['providers'][ALI_WORKER]['models'] = ['qwen4-max']
        policy = profiles._summary_policy(self.home)
        with self.assertRaises(ValueError):
            profiles._summary_route(c, preferred_provider=policy)

    def test_sync_compression_updates_existing_workers_memory_and_stays_idempotent(self):
        """存量老员工（原 qwen4-max + 16 万阈值 + 开启 MEMORY.md）同步后一次对齐，二次同步幂等不重写。"""
        c = make_worker_config()
        c['memory'] = {'memory_enabled': True, 'user_profile_enabled': True, 'provider': ''}
        c['compression'] = {'threshold_tokens': 160000, 'proactive_prune_tokens': 64000, 'min_tail_user_messages': 3}
        c['auxiliary']['compression'] = {
            'provider': ALI_WORKER,
            'model': 'qwen4-max',
            'base_url': c['providers'][ALI_WORKER]['base_url'],
            'key_env': 'STUDIO_INFERENCE_TOKEN',
            'api_mode': 'chat_completions',
            'fallback_chain': [],
        }
        c['agent'] = {'max_verify_nudges': profiles._MAX_VERIFY_NUDGES}
        c['delegation'] = {'max_concurrent_children': 4}
        (self.home / 'config.yaml').write_text(yaml.safe_dump(c), encoding='utf-8')
        staging = self.home / 'stage'
        staging.mkdir()
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            profiles._sync_compression(self.home, fd, staging)
            after = yaml.safe_load((self.home / 'config.yaml').read_text(encoding='utf-8'))
            self.assertEqual(after['compression'], profiles._COMPRESSION)
            self.assertEqual(after['memory'], profiles._MEMORY)
            self.assertEqual(after['auxiliary']['compression']['model'], 'qwen3.8-flash')
            self.assertEqual(
                [row['model'] for row in after['auxiliary']['compression']['fallback_chain']],
                ['glm-5.4', 'gpt-6.2-sol'],
            )
            self.assertEqual(after['delegation'], {'max_concurrent_children': 4})
            saved = (self.home / 'config.yaml').read_bytes()
            profiles._sync_compression(self.home, fd, staging)
            self.assertEqual((self.home / 'config.yaml').read_bytes(), saved)
        finally:
            os.close(fd)

    def test_worker_refresh_renews_loopback_scopes_and_preserves_profile_isolation_a_b_a(self):
        """A -> B -> A 跨账号工作区隔离验证：刷新 scope 凭据后不串用其他目录策略。"""
        ali_dest = _dest_id(ALI_OPERATOR)
        codex_dest = _dest_id(CODEX_OPERATOR)
        inference = {
            'model': 'gpt-6.2-astra',
            'models': ['gpt-6.2-astra', 'gpt-6.1-sol'],
            'base_url': 'http://127.0.0.1:35002/v1',
            'token': 'b' * 32,
            'api_mode': 'codex_responses',
            'operator_id': MAIN_OPERATOR,
            'site_id': 'site-main',
            'providers': [
                {
                    'id': ali_dest,
                    'name': '创作模型服务 2',
                    'base_url': 'http://127.0.0.1:35002/scope/' + 'd' * 32 + '/v1',
                    'models': ['qwen3.8-flash', 'glm-5.4'],
                    'api_mode': 'chat_completions',
                    'operator_id': ALI_OPERATOR,
                    'site_id': 'bailian',
                },
                {
                    'id': codex_dest,
                    'name': '创作模型服务 3',
                    'base_url': 'http://127.0.0.1:35002/scope/' + 'e' * 32 + '/v1',
                    'models': ['gpt-6.2-sol'],
                    'api_mode': 'chat_completions',
                    'operator_id': CODEX_OPERATOR,
                    'site_id': 'codex2api',
                },
            ],
        }
        minimal_inference = {
            'model': 'gpt-6-astra',
            'models': ['gpt-6-astra', 'gpt-6.1-sol'],
            'base_url': 'http://127.0.0.1:35003/v1',
            'token': 'f' * 32,
            'api_mode': 'codex_responses',
            'providers': [],
        }
        other = self.root / 'isolated/studio-workers/studio-11111111111111111111'
        other.mkdir(parents=True)

        cfg_a1 = profiles._config(self.home, inference)
        cfg_b = profiles._config(other, minimal_inference)
        cfg_a2 = profiles._config(self.home, inference)

        self.assertEqual(cfg_a1['auxiliary']['compression']['model'], 'qwen3.8-flash')
        self.assertEqual([x['model'] for x in cfg_a1['auxiliary']['compression']['fallback_chain']], ['glm-5.4', 'gpt-6.2-sol'])
        self.assertEqual(cfg_b['auxiliary']['compression']['model'], 'gpt-6.1-sol')
        self.assertFalse(cfg_b['auxiliary']['compression']['allow_main_model_fallback'])
        self.assertEqual(cfg_a2['auxiliary']['compression'], cfg_a1['auxiliary']['compression'])

    def test_model_settings_blocks_removing_primary_or_disabling_cross_site_backup_under_v3(self):
        """后台模型保存与启停接口统一走策略解析器：禁止从允许列表移除主/备压缩模型或停用跨站备用接入。"""
        from fastapi import HTTPException
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        import model_settings

        op_home = self.root / 'profiles/jubao-drama'
        op_home.mkdir(parents=True, exist_ok=True)
        base_config = {
            'model': {'provider': MAIN_OPERATOR, 'default': 'gpt-6.2-astra'},
            'providers': {
                MAIN_OPERATOR: {
                    'name': '主对话服务',
                    'base_url': 'https://main.example.com/v1',
                    'key_env': 'MAIN_KEY',
                    'api_mode': 'codex_responses',
                    'models': {'gpt-6.2-astra': {}},
                },
                ALI_OPERATOR: {
                    'name': '百炼接入',
                    'base_url': 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
                    'key_env': 'ALI_KEY',
                    'api_mode': 'chat_completions',
                    'models': {'qwen3.8-flash': {}, 'glm-5.4': {}, 'qwen4-max': {}},
                },
                CODEX_OPERATOR: {
                    'name': 'Codex 跨站接入',
                    'base_url': 'https://codex2api.xlbby.com/v1',
                    'key_env': 'CODEX_KEY',
                    'api_mode': 'chat_completions',
                    'models': {'gpt-6.2-sol': {}, 'gpt-6.2-astra': {}},
                },
            },
        }
        (op_home / 'config.yaml').write_text(yaml.safe_dump(base_config), encoding='utf-8')
        (op_home / '.env').write_text('MAIN_KEY=k1\nALI_KEY=k2\nCODEX_KEY=k3\n', encoding='utf-8')

        old_hermes_home = os.environ.get('HERMES_HOME')
        os.environ['HERMES_HOME'] = str(self.root)
        token = set_hermes_home_override(op_home)
        try:
            self.assertEqual(model_settings.compression_operators(), {ALI_OPERATOR, CODEX_OPERATOR})

            # 1. 移除主压缩模型 qwen3.8-flash -> 400 拦截
            drop_primary = copy.deepcopy(base_config)
            drop_primary['providers'][ALI_OPERATOR]['models'] = {'glm-5.4': {}, 'qwen4-max': {}}
            with self.assertRaises(HTTPException) as ctx1:
                model_settings._validate_compression_change(base_config, drop_primary, disabling=False)
            self.assertEqual(ctx1.exception.status_code, 400)

            # 2. 移除跨站第二备用模型 gpt-6.2-sol -> 400 拦截
            drop_cross = copy.deepcopy(base_config)
            drop_cross['providers'][CODEX_OPERATOR]['models'] = {'gpt-6.2-astra': {}}
            with self.assertRaises(HTTPException) as ctx2:
                model_settings._validate_compression_change(base_config, drop_cross, disabling=False)
            self.assertEqual(ctx2.exception.status_code, 400)

            # 3. 通过启停接口停用跨站第二备用 CODEX_OPERATOR -> 400 拦截且磁盘未落盘 enabled: false
            with self.assertRaises(HTTPException) as ctx3:
                model_settings.set_model_endpoint_enabled(
                    model_settings.StudioEndpointState(id=CODEX_OPERATOR, enabled=False),
                    profile='jubao-drama',
                )
            self.assertEqual(ctx3.exception.status_code, 400)
            persisted = yaml.safe_load((op_home / 'config.yaml').read_text(encoding='utf-8'))
            self.assertNotIn('enabled', persisted['providers'][CODEX_OPERATOR])

            # 4. 真实 save_model_endpoint 入口：将 Codex 地址改成百炼同站地址并保留 gpt-6.2-sol -> 400 拒绝两站变一站
            before_cfg_bytes = (op_home / 'config.yaml').read_bytes()
            before_env_bytes = (op_home / '.env').read_bytes()
            with self.assertRaises(HTTPException) as ctx_same_site:
                model_settings.save_model_endpoint(
                    model_settings.StudioEndpointUpdate(
                        id=CODEX_OPERATOR,
                        name='Codex 跨站接入',
                        base_url='https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
                        api_mode='chat_completions',
                        model='gpt-6.2-sol',
                        models=['gpt-6.2-sol', 'gpt-6.2-astra'],
                    ),
                    profile='jubao-drama',
                )
            self.assertEqual(ctx_same_site.exception.status_code, 400)
            self.assertEqual((op_home / 'config.yaml').read_bytes(), before_cfg_bytes)
            self.assertEqual((op_home / '.env').read_bytes(), before_env_bytes)

            # 5. 真实 save_model_endpoint 入口：同时更换 api_key 并移除主压缩模型 qwen3.8-flash -> 400 拒绝且 .env 与 config.yaml 字节零改动
            with self.assertRaises(HTTPException) as ctx_atomic:
                model_settings.save_model_endpoint(
                    model_settings.StudioEndpointUpdate(
                        id=ALI_OPERATOR,
                        name='百炼接入',
                        base_url='https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
                        api_key='sk-synthetic-uncommitted-99999',
                        api_mode='chat_completions',
                        model='glm-5.4',
                        models=['glm-5.4', 'qwen4-max'],
                    ),
                    profile='jubao-drama',
                )
            self.assertEqual(ctx_atomic.exception.status_code, 400)
            self.assertEqual((op_home / 'config.yaml').read_bytes(), before_cfg_bytes)
            self.assertEqual((op_home / '.env').read_bytes(), before_env_bytes)
            self.assertNotIn(b'sk-synthetic-uncommitted-99999', (op_home / '.env').read_bytes())

            # 6. 保留三层模型与跨站地址时新增普通模型并轮换合成凭据 -> 保存成功并双文件同步落盘
            saved_resp = model_settings.save_model_endpoint(
                model_settings.StudioEndpointUpdate(
                    id=ALI_OPERATOR,
                    name='百炼接入',
                    base_url='https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
                    api_key='sk-synthetic-committed-88888',
                    api_mode='chat_completions',
                    model='qwen3.8-flash',
                    models=['qwen3.8-flash', 'glm-5.4', 'qwen4-max', 'deepseek-v4.1-flash-1017'],
                ),
                profile='jubao-drama',
            )
            self.assertTrue(saved_resp['ok'])
            self.assertIn(b'sk-synthetic-committed-88888', (op_home / '.env').read_bytes())
        finally:
            reset_hermes_home_override(token)
            if old_hermes_home is None:
                os.environ.pop('HERMES_HOME', None)
            else:
                os.environ['HERMES_HOME'] = old_hermes_home

    def test_unsafe_policy_permissions_rejected(self):
        self.policy_file.chmod(0o644)
        with self.assertRaises(ValueError):
            profiles._summary_policy(self.home)


if __name__ == '__main__':
    unittest.main()
