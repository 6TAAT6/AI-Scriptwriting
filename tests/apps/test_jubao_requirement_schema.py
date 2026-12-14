"""要求清单的约束结构必须支持真实落库，不能被受约束生成折叠成空对象。"""
import importlib
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest

import jsonschema

ROOT = Path(os.environ.get('APIB_TEST_SOURCE', Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(ROOT))
package = types.ModuleType('requirement_schema_tests')
package.__path__ = [str(ROOT / 'extensions/jubao-drama')]
sys.modules[package.__name__] = package
ledger = importlib.import_module(package.__name__ + '.ledger')


class RequirementSchemaTests(unittest.TestCase):
    def validate(self, constraint):
        jsonschema.validate({'operations': [{'op': 'add', 'quote': '原话', 'constraint': constraint}]}, ledger._SCHEMA)

    def test_known_contracts_and_null_remain_valid(self):
        for value in [None,
            {'kind': 'min_words', 'minimum': 200, 'maximum': None, 'target': 'novel', 'unit': 'document', 'metric': 'non_whitespace_characters'},
            {'kind': 'episode_range', 'episodes': [4, 6]},
            {'kind': 'series_length', 'total': 30},
            {'kind': 'output_kind', 'output_kind': 'outline'},
            {'kind': 'prose_style', 'rule': 'no_novelistic'},
            {'kind': 'edit_range', 'episodes': [3, 3], 'scenes': ['3-2'], 'part': 'ending'}]:
            with self.subTest(value=value):
                self.validate(value)
                if value is not None:
                    self.assertIsNotNone(ledger.clean_constraint(value))

    def test_empty_or_unknown_contracts_are_rejected(self):
        for value in [{}, {'kind': 'arbitrary'}, {'kind': 'min_words', 'minimum': '200'},
            {'kind': 'min_words', 'minimum': 200, 'unexpected': '业务数据'},
            {'kind': 'episode_range', 'episodes': [4, 6, 8]}]:
            with self.subTest(value=value):
                with self.assertRaises(jsonschema.ValidationError):
                    self.validate(value)

    def test_short_novel_limit_persists_without_deterministic_fallback(self):
        with tempfile.TemporaryDirectory(prefix='requirement-schema-') as home:
            previous = os.environ.get('HERMES_HOME')
            os.environ['HERMES_HOME'] = home
            try:
                self.assertEqual(ledger.hermes_home_key(), os.path.realpath(home))
                text = '主角名保留林溪。短篇小说全文不少于200字。'
                parsed = {'operations': [
                    {'op': 'add', 'quote': '主角名保留林溪', 'text': '保留主角名林溪', 'category': 'character', 'constraint': None},
                    {'op': 'add', 'quote': '短篇小说全文不少于200字', 'text': '短篇小说全文不少于200字', 'category': 'length',
                     'constraint': {'kind': 'min_words', 'minimum': 200, 'maximum': None, 'target': 'novel', 'unit': 'document'}}]}
                jsonschema.validate(parsed, ledger._SCHEMA)
                applied = ledger.apply_extraction('qa', '', 'turn-1', text, parsed)
                self.assertFalse(applied['rejected'])
                rows = ledger.list_requirements('qa')
                self.assertTrue(any('林溪' in row['text'] for row in rows))
                constraint = next(row['constraint'] for row in rows if row['constraint'])
                self.assertEqual((constraint['minimum'], constraint['unit'], constraint['target']), (200, 'document', 'novel'))
            finally:
                if previous is None:
                    os.environ.pop('HERMES_HOME', None)
                else:
                    os.environ['HERMES_HOME'] = previous

    def test_broker_schema_rejection_triggers_auxiliary_fallback_retry(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from agent.auxiliary_client import _call_fallback_candidate_sync, _is_structured_output_rejection
        from agent.plugin_llm import _parse_structured_text

        class BrokerError(Exception):
            status_code = 400

            def __init__(self, msg, body=None):
                super().__init__(msg)
                self.body = body

        # 既支持 SDK 解析后的结构化 body.error.code，也支持字符串兜底；普通 400 不触发格式剥离。
        structured_body_exc = BrokerError("HTTP 400", body={"error": {"code": "provider_response_schema_rejected"}})
        self.assertTrue(_is_structured_output_rejection(structured_body_exc))
        plain_400_exc = BrokerError("HTTP 400", body={"error": {"code": "provider_request_rejected"}})
        self.assertFalse(_is_structured_output_rejection(plain_400_exc))

        sent = []
        client = MagicMock(base_url="http://127.0.0.1:19999/v1")

        def fake_create(**kwargs):
            sent.append(kwargs)
            if "response_format" in (kwargs.get("extra_body") or {}):
                raise BrokerError("HTTP 400", body={"error": {"code": "provider_response_schema_rejected"}})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"operations": []}'))])

        client.chat.completions.create.side_effect = fake_create
        res = _call_fallback_candidate_sync(
            client, "studio-model", "studio-broker", task="jubao_requirement_extract",
            messages=[{"role": "user", "content": "提取要求"}], temperature=0.0, max_tokens=200,
            tools=None, effective_timeout=15.0,
            effective_extra_body={"response_format": {"type": "json_object"}}, reasoning_config=None,
        )
        self.assertEqual([("response_format" in (item.get("extra_body") or {})) for item in sent], [True, False])
        parsed, kind = _parse_structured_text(text=res.choices[0].message.content, json_mode=True, json_schema=None)
        self.assertEqual((parsed, kind), ({"operations": []}, "json"))

        # 本地 schema 校验失败时，异常不泄露模型原始无效文本片段。
        canary = "SENSITIVE_INVALID_OUTPUT_9812"
        with self.assertRaises(ValueError) as ctx:
            _parse_structured_text(
                text='{"operations": "' + canary + '"}', json_mode=True, json_schema=ledger._SCHEMA
            )
        self.assertNotIn(canary, str(ctx.exception))

    def test_bad_single_item_and_huge_numbers_do_not_drop_turn_or_crash_render(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch
        from plugins.plugin_storage import plugin_db

        with tempfile.TemporaryDirectory(prefix='requirement-robust-') as home:
            previous = os.environ.get('HERMES_HOME')
            os.environ['HERMES_HOME'] = home
            try:
                user_text = '保留主角沈舟，不要加旁白。'
                bad_surrogate = '坏字符\ud800片段'
                parsed = {'operations': [
                    {'op': 'add', 'quote': '保留主角沈舟', 'text': '保留主角沈舟', 'category': 'character', 'constraint': None},
                    {'op': 'add', 'quote': '不要加旁白', 'text': bad_surrogate, 'category': 'forbid', 'constraint': None},
                    {'op': bad_surrogate, 'quote': '不要加旁白', 'text': '不要旁白', 'category': 'forbid', 'constraint': None},
                    {'op': 'add', 'quote': '不要加旁白', 'text': '不要加旁白', 'category': 'forbid',
                     'constraint': {'kind': 'min_words', 'minimum': 10 ** 50, 'maximum': None, 'target': 'novel', 'unit': 'document'}},
                ]}
                applied = ledger.apply_extraction('qa', 'sess-1', 'turn-1', user_text, parsed)
                self.assertEqual(len(applied['added']), 2)
                for rej in applied['rejected']:
                    self.assertIn(rej['operation'], ('add', 'update', 'cancel', 'invalid'))
                    rej['reason'].encode('utf-8')
                rows = ledger.list_requirements('qa', session_id='sess-1')
                self.assertEqual({r['text'] for r in rows}, {'保留主角沈舟', '不要加旁白'})
                forbid_row = next(r for r in rows if r['text'] == '不要加旁白')
                self.assertIsNone(forbid_row['constraint'], '超大字数约束不入库，保留纯文字要求')

                # 模拟历史遗留超大整数在数据库中：读取与渲染均须安全降级，不能抛 OverflowError。
                with closing(plugin_db('jubao-drama')) as conn:
                    conn.execute("UPDATE creative_requirements SET constraint_json=? WHERE id=?",
                                 ('{"kind":"min_words","metric":"han_characters","unit":"per_episode","minimum":' + str(10 ** 400) + ',"maximum":null,"episodes":null,"target":"script"}',
                                  forbid_row['id']))
                    conn.commit()
                rendered = ledger.render('qa', session_id='sess-1')
                self.assertIn('不要加旁白', rendered)

                # 数据库瞬时锁故障不能写入空成功回执，恢复后同一 turn_id 可正常重提。
                class DummyLlm:
                    def complete_structured(self, **_kw):
                        from types import SimpleNamespace
                        return SimpleNamespace(parsed={'operations': [
                            {'op': 'add', 'quote': '女主林晚', 'text': '保留女主林晚', 'category': 'character', 'constraint': None}
                        ]})

                with patch.object(ledger, 'apply_extraction', side_effect=sqlite3.OperationalError('database is locked')):
                    with self.assertRaises(sqlite3.OperationalError):
                        ledger._extract(DummyLlm(), 'qa', 'sess-1', 'turn-retry', '女主林晚。')
                self.assertFalse(ledger._turn_extracted('qa', 'turn-retry'))
                ledger._extract(DummyLlm(), 'qa', 'sess-1', 'turn-retry', '女主林晚。')
                self.assertTrue(any('林晚' in r['text'] for r in ledger.list_requirements('qa', session_id='sess-1')))
            finally:
                if previous is None:
                    os.environ.pop('HERMES_HOME', None)
                else:
                    os.environ['HERMES_HOME'] = previous

    def test_deterministic_user_numbers_override_conflicting_model_numbers(self):
        with tempfile.TemporaryDirectory(prefix='requirement-override-') as home:
            previous = os.environ.get('HERMES_HOME')
            os.environ['HERMES_HOME'] = home
            try:
                user_text = '剧本每集不少于1800字，主角叫陆沉。'
                parsed = {'operations': [
                    {'op': 'add', 'quote': '主角叫陆沉', 'text': '主角叫陆沉', 'category': 'character', 'constraint': None},
                    {'op': 'add', 'quote': '每集不少于1800字', 'text': '剧本正文每集不少于200字', 'category': 'length',
                     'constraint': {'kind': 'min_words', 'minimum': 200, 'maximum': None, 'unit': 'per_episode', 'target': 'script'}},
                ]}
                ledger.apply_extraction('qa', 'sess-1', 'turn-1', user_text, parsed)
                rows = ledger.list_requirements('qa', session_id='sess-1')
                self.assertTrue(any('陆沉' in r['text'] for r in rows))
                lengths = [r for r in rows if (r.get('constraint') or {}).get('kind') == 'min_words']
                self.assertEqual(len(lengths), 1, '不能同时保留互斥字数要求')
                self.assertEqual(lengths[0]['constraint']['minimum'], 1800)
                self.assertIn('1800', lengths[0]['text'])

                # 结构字段正确（1800）但模型复述文字写错（200）时，落库文字与胶囊渲染也必须统一为 1800。
                ledger.apply_extraction('qa2', 'sess-2', 'turn-2', user_text, {'operations': [
                    {'op': 'add', 'quote': '每集不少于1800字', 'text': '每集不少于200字', 'category': 'length',
                     'constraint': {'kind': 'min_words', 'minimum': 1800, 'maximum': None, 'unit': 'per_episode', 'target': 'script'}},
                ]})
                rows2 = ledger.list_requirements('qa2', session_id='sess-2')
                self.assertEqual(len(rows2), 1)
                self.assertIn('1800', rows2[0]['text'])
                self.assertNotIn('200字', rows2[0]['text'])
                capsule_text = ledger.render('qa2', session_id='sess-2')
                self.assertIn('1800', capsule_text)
                self.assertNotIn('200字', capsule_text)
            finally:
                if previous is None:
                    os.environ.pop('HERMES_HOME', None)
                else:
                    os.environ['HERMES_HOME'] = previous

    def test_turn_scoped_requirements_isolate_across_sessions_late_turns_and_in_batch_edits(self):
        with tempfile.TemporaryDirectory(prefix='requirement-turns-') as home:
            previous = os.environ.get('HERMES_HOME')
            os.environ['HERMES_HOME'] = home
            try:
                # 1. 同一项目下两个独立会话提出相同的“仅本轮”要求，互不判重、互不可见。
                msg = '这次先写第1集大纲。'
                op = {'operations': [{'op': 'add', 'quote': '这次先写第1集大纲', 'text': '本次只交付第1集大纲',
                                      'category': 'delivery', 'lifetime': 'turn',
                                      'constraint': {'kind': 'output_kind', 'output_kind': 'outline'}}]}
                ledger.begin_turn('proj', 't-a1', 'session-a')
                res_a = ledger.apply_extraction('proj', 'session-a', 't-a1', msg, op)
                ledger.begin_turn('proj', 't-b1', 'session-b')
                res_b = ledger.apply_extraction('proj', 'session-b', 't-b1', msg, op)
                self.assertEqual(len(res_a['added']), 1)
                self.assertEqual(len(res_b['added']), 1)
                rows_a = ledger.list_requirements('proj', session_id='session-a')
                rows_b = ledger.list_requirements('proj', session_id='session-b')
                self.assertEqual([r['id'] for r in rows_a], res_a['added'])
                self.assertEqual([r['id'] for r in rows_b], res_b['added'])

                # 2. 旧轮后台提取在新轮 begin_turn 之后迟到完成：仅本轮项被隔离为 expired，持续要求照常生效。
                ledger.begin_turn('proj', 't-a2', 'session-a')
                ledger.begin_turn('proj', 't-a3', 'session-a')
                late_text = '本轮只改第2集结尾，全剧不要旁白。'
                late_ops = {'operations': [
                    {'op': 'add', 'quote': '本轮只改第2集结尾', 'text': '本次只改第2集结尾',
                     'category': 'delivery', 'lifetime': 'turn',
                     'constraint': {'kind': 'edit_range', 'episodes': [2, 2], 'scenes': [], 'part': 'ending'}},
                    {'op': 'add', 'quote': '全剧不要旁白', 'text': '全剧不要旁白',
                     'category': 'forbid', 'lifetime': 'standing', 'constraint': None},
                ]}
                late_res = ledger.apply_extraction('proj', 'session-a', 't-a2', late_text, late_ops)
                active_a = ledger.list_requirements('proj', session_id='session-a')
                self.assertFalse(any('只改第2集结尾' in r['text'] for r in active_a), '旧轮迟到的仅本轮要求不能污染新轮')
                self.assertTrue(any('全剧不要旁白' in r['text'] for r in active_a), '旧轮迟到的持续要求仍应跨轮保留')
                self.assertEqual(len(late_res['added']), 1)

                # 3. 同一批内先取消再重新添加同内容要求，能够重新生效。
                forbid_id = next(r['id'] for r in active_a if r['text'] == '全剧不要旁白')
                ledger.begin_turn('proj', 't-a4', 'session-a')
                readd_ops = {'operations': [
                    {'op': 'cancel', 'id': forbid_id, 'quote': '先重整不要旁白这条'},
                    {'op': 'add', 'quote': '全剧不要旁白', 'text': '全剧不要旁白', 'category': 'forbid', 'lifetime': 'standing', 'constraint': None},
                ]}
                readd_res = ledger.apply_extraction('proj', 'session-a', 't-a4', '先重整不要旁白这条，全剧不要旁白。', readd_ops)
                self.assertEqual(readd_res['cancelled'], [forbid_id])
                self.assertEqual(len(readd_res['added']), 1)
                self.assertTrue(any(r['text'] == '全剧不要旁白' for r in ledger.list_requirements('proj', session_id='session-a')))

                # 4. 同秒压缩续接且后缀字典序颠倒时，仍共享真实根会话标识，旧会话迟到仅本轮项不会泄漏到续接会话。
                from unittest.mock import patch
                scope_mod = importlib.import_module(package.__name__ + '.creative_scope')
                with patch.object(scope_mod, 'lineage', side_effect=lambda sid: (
                    ['20261204_170000_zz99', '20261204_170000_aa01'] if sid == '20261204_170000_aa01' else ['20261204_170000_zz99']
                )):
                    ledger.begin_turn('proj-seq', 'turn-old', '20261204_170000_zz99')
                    ledger.begin_turn('proj-seq', 'turn-new', '20261204_170000_aa01')
                    ledger.apply_extraction('proj-seq', '20261204_170000_zz99', 'turn-old', msg, op)
                    self.assertEqual(ledger.list_requirements('proj-seq', session_id='20261204_170000_aa01'), [])

                # 5. 迟到的仅本轮 update 不能废止原有的持续要求；迟到的纯文字仅本轮字数要求不能以 standing 生效。
                ledger.begin_turn('proj-upd', 'tu-1', 'sess-u')
                base_res = ledger.apply_extraction('proj-upd', 'sess-u', 'tu-1', '全剧不要旁白。', {'operations': [
                    {'op': 'add', 'quote': '全剧不要旁白', 'text': '全剧不要旁白', 'category': 'forbid', 'lifetime': 'standing', 'constraint': None}
                ]})
                standing_id = base_res['added'][0]
                ledger.begin_turn('proj-upd', 'tu-2', 'sess-u')
                ledger.begin_turn('proj-upd', 'tu-3', 'sess-u')
                late_u_text = '这轮先改一下不要旁白这条，另外这次只写第2集最多800字。'
                ledger.apply_extraction('proj-upd', 'sess-u', 'tu-2', late_u_text, {'operations': [
                    {'op': 'update', 'id': standing_id, 'quote': '这轮先改一下不要旁白这条', 'text': '本轮允许一句旁白',
                     'category': 'forbid', 'lifetime': 'turn', 'constraint': None},
                    {'op': 'add', 'quote': '这次只写第2集最多800字', 'text': '第2集最多800字',
                     'category': 'length', 'lifetime': 'standing', 'constraint': None},
                ]})
                upd_rows = ledger.list_requirements('proj-upd', session_id='sess-u')
                self.assertEqual([r['text'] for r in upd_rows], ['全剧不要旁白'])

                # 6. 模型把本轮一次性要求误标为 lasting 时，归一化留在作品范围而非 account，下一轮 begin_turn 正常过期。
                ledger.begin_turn('proj-last', 'tl-1', 'sess-l')
                ledger.apply_extraction('proj-last', 'sess-l', 'tl-1', '这次只写第2集最多800字。', {'operations': [
                    {'op': 'add', 'quote': '这次只写第2集最多800字', 'text': '第2集最多800字',
                     'category': 'length', 'lifetime': 'lasting', 'constraint': None}
                ]})
                mid_rows = ledger.list_requirements('proj-last', session_id='sess-l')
                self.assertEqual(len(mid_rows), 1)
                self.assertFalse(mid_rows[0]['lasting'])
                self.assertEqual(mid_rows[0]['lifetime'], 'turn')
                ledger.begin_turn('proj-last', 'tl-2', 'sess-l')
                self.assertEqual(ledger.list_requirements('proj-last', session_id='sess-l'), [])
            finally:
                if previous is None:
                    os.environ.pop('HERMES_HOME', None)
                else:
                    os.environ['HERMES_HOME'] = previous


if __name__ == '__main__':
    unittest.main()
