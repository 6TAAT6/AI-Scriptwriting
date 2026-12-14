# -*- coding: utf-8 -*-
"""novel.py 的测试。运行：python3 -m unittest discover -s skill/scripts/tests

测试用 tests/fixtures/skill 这个迷你技能包（批大小 2、单章 200 至 300 字），
外加一本原创的迷你修仙小书《我在宗门当账房》。
"""

import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
FIX = HERE / "fixtures"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(FIX))

import novel  # noqa: E402
import fake_runner  # noqa: E402

REAL_VENDOR = SCRIPTS.parent / "vendor" / "human-writing"
HAS_VENDOR = (REAL_VENDOR / "scripts" / "check_prose.py").exists()


def call(*argv):
    """调用 novel.main，返回 (返回码, 输出)。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = novel.main([str(a) for a in argv])
    return code, buf.getvalue()


class Sandbox(unittest.TestCase):
    """每个测试一套临时的 SKILL 和 BOOK。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="novel-test-"))
        self.skill = self.tmp / "skill"
        shutil.copytree(str(FIX / "skill"), str(self.skill))
        if HAS_VENDOR:
            shutil.copytree(str(REAL_VENDOR), str(self.skill / "vendor" / "human-writing"))
        self.book = self.tmp / "books" / "账房"
        code, out = call("--skill", self.skill, "--book", self.book, "init", "我在宗门当账房")
        self.assertEqual(code, 0, out)
        self.ctx = novel.Ctx(self.skill, self.book)

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    # -- 小工具 --
    def run_cmd(self, *argv):
        return call("--skill", self.skill, "--book", self.book, *argv)

    def ok(self, *argv):
        code, out = self.run_cmd(*argv)
        self.assertEqual(code, 0, out)
        return out

    def bad(self, *argv):
        code, out = self.run_cmd(*argv)
        self.assertNotEqual(code, 0, out)
        return out

    def fill_opening(self):
        for rel in ("standing/canon.md", "standing/world.md", "standing/style.md", "outline/pitch.md", "outline/book.md"):
            shutil.copyfile(str(FIX / "minibook" / rel), str(self.book / rel))

    def produce(self, name):
        fake_runner.produce(name, self.book)

    def set_cfg(self, **kwargs):
        path = self.book / "config.json"
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(kwargs)
        novel.write_json(path, cfg)
        self.ctx = novel.Ctx(self.skill, self.book)

    def to_write_stage(self):
        """走到 write 阶段第 1 章 brief。"""
        self.fill_opening()
        self.ok("done")
        self.produce("vol-01-plan")
        self.ok("done")
        self.produce("batch-01-plan")
        self.ok("done")
        self.ok("approve")

    def write_chapter(self, n, text):
        novel.write_text(self.ctx.chapter_file(n), text)

    def check_kinds(self, n):
        items = novel.check_chapter(self.ctx, n)
        return [(level, kind) for level, kind, _, _ in items], items


# ---------------------------------------------------------------------------
# 章纲卡
# ---------------------------------------------------------------------------

CARDS = (FIX / "outputs" / "cards-batch-01.md").read_text(encoding="utf-8")


class CardTests(unittest.TestCase):
    def setUp(self):
        self.cfg = novel.deep_merge(novel.DEFAULT_CONFIG, json.loads((FIX / "skill" / "platforms" / "fanqie.json").read_text(encoding="utf-8")))
        self.ledger = novel.empty_ledger()

    def validate(self, text, first=1, last=2, ledger=None, cfg=None):
        return novel.validate_cards(novel.parse_cards(text), ledger or self.ledger, cfg or self.cfg, first, last)

    def assertRejected(self, text, needle, **kw):
        errors, _ = self.validate(text, **kw)
        self.assertTrue(any(needle in e for e in errors), "期望报错含「%s」，实际：%s" % (needle, errors))

    def test_parse(self):
        cards = novel.parse_cards(CARDS)
        self.assertEqual([c["n"] for c in cards], [1, 2])
        self.assertEqual(cards[0]["title"], "空钱袋")
        self.assertEqual(len(cards[0]["fields"]["升级"]), 2)
        self.assertEqual(novel.card_people(cards[0]), ["沈砚", "钱三通", "顾青禾"])
        self.assertEqual(novel.card_hook(cards[1]), "威胁或承诺")
        self.assertIn("- 单元：空钱袋｜1/2", cards[0]["raw"])

    def test_good_batch_passes(self):
        errors, warnings = self.validate(CARDS)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_rule1_keys(self):
        self.assertRejected(CARDS.replace("- 阻力：钱三通说账上写着他已经领过\n", ""), "「阻力」要出现 1 次")
        self.assertRejected(CARDS.replace("- 升级：排队的杂役开始看笑话\n", ""), "「升级」要正好出现 2 次")
        self.assertRejected(CARDS.replace("- 升级：排队的杂役开始看笑话\n", "- 升级：甲\n- 升级：乙\n"), "「升级」要正好出现 2 次")
        self.assertRejected(CARDS.replace("- 禁区：不得揭示护腕上的字\n", ""), "缺少「禁区」")
        self.assertRejected(CARDS.replace("- 桥段：无\n", "- 桥段：无\n- 过程：旧键\n", 1), "未定义的键「过程」")
        self.assertRejected(CARDS.replace("- 目标：沈砚要领到这个月的灵石", "- 目标:沈砚要领到这个月的灵石"), "格式不对")
        errors, _ = self.validate(CARDS + "- 禁区：再加一条禁区\n")
        self.assertEqual(errors, [])

    def test_rule2_unit(self):
        self.assertRejected(CARDS.replace("空钱袋｜1/2", "空钱袋"), "「单元」的格式")
        self.assertRejected(CARDS.replace("空钱袋｜1/2", "空钱袋｜1/9").replace("空钱袋｜2/2", "空钱袋｜2/9"), "一个单元应为 2 至 5 章")
        self.assertRejected(CARDS.replace("空钱袋｜2/2", "空钱袋｜3/2"), "单元序号 3/2 不合法")
        _, warnings = self.validate(CARDS.replace("空钱袋｜2/2", "另一件事｜2/2"))
        self.assertTrue(any("上一章不是同一单元" in w for w in warnings), warnings)

    def test_rule3_flip_chips(self):
        self.assertRejected(CARDS.replace("｜筹码：开场时他用左手接过空钱袋", ""), "「信息翻转」缺少「｜筹码：」")
        self.assertRejected(CARDS.replace("｜筹码：她从药田那头过来", "｜筹码："), "「关系翻转」缺少「｜筹码：」")
        self.assertRejected(CARDS.replace("｜筹码：护腕内侧缝着字", "｜依据：护腕"), "「代价翻转」缺少「｜筹码：」")

    def test_rule4_cool_points(self):
        self.assertRejected(CARDS.replace("；小｜被偏爱｜师姐把护腕给了他", ""), "正好 3 项")
        self.assertRejected(CARDS.replace("主｜隐忍蓄力｜", "小｜隐忍蓄力｜"), "第 1 项要以「主｜」开头")
        self.assertRejected(CARDS.replace("小｜被偏爱｜师姐把护腕给了他", "主｜被偏爱｜师姐把护腕给了他"), "第 3 项要以「小｜」开头")
        self.assertRejected(CARDS.replace("小｜被偏爱｜师姐把护腕给了他", "小｜被偏爱"), "格式是「小｜类型｜内容」")

    def test_rule5_boom(self):
        self.assertRejected(CARDS.replace("- 爆点：小爆点", "- 爆点：超级爆点"), "「爆点」只能是")
        self.assertRejected(CARDS.replace("- 爆点：小爆点", "- 爆点：无"), "没有一个爆点")
        # 大爆点：big_every=4，写到第 4 章时最近 4 章必须有一个大爆点
        more = CARDS + CARDS.replace("第0001章", "第0003章").replace("第0002章", "第0004章") \
            .replace("关键线索｜", "离奇消失｜").replace("威胁或承诺｜", "倒计时｜") \
            .replace("沈砚（新）、钱三通（新）、顾青禾（新）", "沈砚、钱三通、顾青禾") \
            .replace("埋 新｜情绪｜支线｜师姐的旧护腕｜拟第4章收", "无").replace("空钱袋｜", "翻旧账｜")
        self.assertRejected(more, "没有大爆点", first=3, last=4)
        fixed = more[::-1].replace("点爆小：点爆 -", "点爆大：点爆 -", 1)[::-1]
        errors, _ = self.validate(fixed, first=3, last=4)
        self.assertEqual(errors, [])

    def test_rule6_7_emotion_strand(self):
        self.assertRejected(CARDS.replace("- 情绪：憋屈｜3", "- 情绪：憋屈｜6"), "强度是 1 至 5 的整数")
        self.assertRejected(CARDS.replace("- 情绪：憋屈｜3", "- 情绪：憋屈"), "强度是 1 至 5 的整数")
        self.assertRejected(CARDS.replace("- 线：主线", "- 线：支线", 1), "「线」只能是")

    def test_rule8_people(self):
        self.assertRejected(CARDS.replace("沈砚（新）、", "沈砚、"), "人物「沈砚」不在账本专名表里")
        ledger = novel.empty_ledger()
        ledger["names"].append({"name": "沈砚", "type": "人物", "aliases": ["小沈"], "note": "", "first_chapter": 1})
        errors, _ = self.validate(CARDS.replace("沈砚（新）、", "小沈、"), ledger=ledger)
        self.assertEqual(errors, [])

    def test_rule9_foreshadow(self):
        base = "埋 新｜情绪｜支线｜师姐的旧护腕｜拟第4章收"
        self.assertRejected(CARDS.replace(base, "埋 新｜情绪｜支线｜师姐的旧护腕"), "要有四栏")
        self.assertRejected(CARDS.replace(base, "埋 新｜感情｜支线｜师姐的旧护腕｜拟第4章收"), "伏笔类型只能是")
        self.assertRejected(CARDS.replace(base, "埋 新｜情绪｜主要｜师姐的旧护腕｜拟第4章收"), "伏笔层级只能是")
        self.assertRejected(CARDS.replace(base, "埋 新｜情绪｜支线｜师姐的旧护腕｜以后再收"), "没有拟回收章不许埋")
        self.assertRejected(CARDS.replace(base, "埋 新｜情绪｜支线｜师姐的旧护腕｜拟第1章收"), "必须晚于本章")
        self.assertRejected(CARDS.replace(base, "随便写点什么"), "看不懂")
        self.assertRejected(CARDS.replace(base, "养 P0009"), "伏笔编号 P0009 在账本里不存在")
        self.assertRejected(CARDS.replace("养 新｜师姐的旧护腕", "养 新｜师姐的护腕"), "没有埋过")
        ledger = novel.empty_ledger()
        ledger["foreshadow"].append({"id": "P0001", "type": "情节", "level": "核心", "content": "旧账", "carrier": "", "emotion": "",
                                     "planted_chapter": 1, "payoff_chapter": 9, "touches": [], "status": "已回收", "closed_chapter": 1})
        self.assertRejected(CARDS.replace(base, "养 P0001"), "不能再养", ledger=ledger)
        ledger["foreshadow"][0]["status"] = "已埋"
        errors, warnings = self.validate(CARDS.replace(base, "收 P0001").replace("养 新｜师姐的旧护腕", "无"), ledger=ledger)
        self.assertEqual(errors, [])
        self.assertTrue(any("蓄力只有 0 次" in w for w in warnings), warnings)
        # 本批新埋、同批收，蓄力不足也给警告
        _, warnings = self.validate(CARDS.replace("养 新｜师姐的旧护腕", "收 新｜师姐的旧护腕"))
        self.assertTrue(any("蓄力只有 0 次" in w for w in warnings), warnings)

    def test_rule10_hooks(self):
        self.assertRejected(CARDS.replace("关键线索｜", "悬念钩｜"), "「钩子」的第一栏只能是")
        self.assertRejected(CARDS.replace("关键线索｜护腕内侧缝的字写的是什么", "关键线索"), "缺少第二栏")
        self.assertRejected(CARDS.replace("威胁或承诺｜", "关键线索｜"), "钩子类型「关键线索」与第1章相同")
        # 跨批回看：hook_window=3，第 3 章不能与第 1、2 章相同，第 4 章可以与第 1 章相同
        batch2 = CARDS.replace("第0001章", "第0003章").replace("第0002章", "第0004章") \
            .replace("沈砚（新）、钱三通（新）、顾青禾（新）", "沈砚、钱三通、顾青禾") \
            .replace("埋 新｜情绪｜支线｜师姐的旧护腕｜拟第4章收", "无").replace("空钱袋｜", "翻旧账｜") \
            .replace("- 爆点：小爆点", "- 爆点：大爆点")
        self.assertRejected(CARDS + batch2, "钩子类型「关键线索」与第1章相同", first=3, last=4)
        ok = CARDS + batch2.replace("关键线索｜", "倒计时｜").replace("威胁或承诺｜", "关键线索｜")
        errors, _ = self.validate(ok, first=3, last=4)
        self.assertEqual(errors, [])

    def test_rule11_range(self):
        self.assertRejected(CARDS, "缺少：第3章", first=1, last=3)
        self.assertRejected(CARDS, "超出本批范围", first=1, last=1)
        self.assertRejected(CARDS + CARDS, "出现了两次")


# ---------------------------------------------------------------------------
# 正文检查
# ---------------------------------------------------------------------------

FINAL1 = (FIX / "outputs" / "0001-final.md").read_text(encoding="utf-8")
DRAFT1 = (FIX / "outputs" / "0001-draft.md").read_text(encoding="utf-8")
DRAFT2 = (FIX / "outputs" / "0002-draft.md").read_text(encoding="utf-8")


class ChapterCheckTests(Sandbox):
    def setUp(self):
        super(ChapterCheckTests, self).setUp()
        self.produce("batch-01-plan")

    def kinds(self, text, n=1):
        self.write_chapter(n, text)
        return self.check_kinds(n)[0]

    def assertFail(self, text, kind, n=1):
        kinds = self.kinds(text, n)
        self.assertIn(("FAIL", kind), kinds, kinds)

    def assertWarn(self, text, kind, n=1):
        kinds = self.kinds(text, n)
        self.assertIn(("WARN", kind), kinds, kinds)

    def test_parse_chapter(self):
        text = FINAL1.replace("【新事实申报】", ":::panel\n【姓名】沈砚\n【境界】练气\n:::\n\n【新事实申报】")
        parsed = novel.parse_chapter(text)
        self.assertEqual(parsed["number"], 1)
        self.assertEqual(parsed["title"], "空钱袋")
        self.assertTrue(parsed["has_decl"])
        self.assertEqual(len(parsed["decl"]), 3)
        self.assertEqual(parsed["seeds"], ["柜台上那碗凉茶一直没人收"])
        self.assertEqual(sum(1 for p in parsed["paragraphs"] if p["panel"]), 2)
        self.assertEqual(parsed["chars"], novel.parse_chapter(FINAL1)["chars"] + novel.nchars("【姓名】沈砚【境界】练气"))

    def test_clean_chapter_has_no_fail(self):
        kinds, items = (self.kinds(FINAL1), None)
        self.assertEqual([k for k in kinds if k[0] == "FAIL"], [], kinds)
        fails, warns = novel.write_check_report(self.ctx, 1, novel.check_chapter(self.ctx, 1))
        self.assertEqual(fails, 0)
        report = self.ctx.check_file(1).read_text(encoding="utf-8")
        self.assertTrue(report.rstrip().endswith("SUMMARY｜FAIL 0｜WARN %d" % warns))

    def test_chars(self):
        body = "“走。”\n\n" + "他把账本合上，又翻开，手指在第三行停了一下。\n\n"
        head = "# 第2章 左手\n\n"
        tail = "【新事实申报】\n- 无\n"
        self.assertFail(head + body * 2 + tail, "字数不足", n=2)           # 约 50 字 < 150
        self.assertWarn(head + body * 7 + tail, "字数偏少", n=2)           # 182 字，在 150~200
        self.assertFail(head + body * 20 + tail, "字数超限", n=2)          # > 350
        self.assertWarn(head + body * 12 + tail, "字数偏多", n=2)          # 312 字，在 300~350
        kinds = self.kinds(head + body * 10 + tail, n=2)                   # 260 字，目标区间内
        self.assertFalse(any(k[1].startswith("字数") for k in kinds), kinds)

    def test_open_with_dialogue(self):
        text = FINAL1.replace("“你这个月的灵石，没了。”\n\n", "钱三通抬了抬眼皮。\n\n“你这个月的灵石，没了。”\n\n")
        self.assertFail(text, "开场不是对话")
        self.set_cfg(open_with_dialogue=False)
        self.assertNotIn(("FAIL", "开场不是对话"), self.kinds(text))

    def test_title_and_decl(self):
        self.assertFail(FINAL1.replace("# 第1章 空钱袋\n", ""), "缺少标题行")
        self.assertFail(FINAL1.replace("# 第1章", "# 第7章"), "章号不符")
        self.assertFail(FINAL1.split("【新事实申报】")[0], "缺少新事实申报")
        self.assertWarn(FINAL1.replace("- 人物｜钱三通｜青石坊杂役院管事", "- 钱三通是管事"), "申报格式")

    def test_punctuation_fails(self):
        self.assertFail(DRAFT1, "破折号")
        self.assertFail(FINAL1.replace("沈砚没接话。", "沈砚没接话–"), "破折号")
        self.assertFail(FINAL1.replace("“丑死了，你留着。”", '"丑死了，你留着。"'), "英文双引号")
        self.assertFail(FINAL1.replace("“丑死了，你留着。”", "'丑死了，你留着。'"), "英文单引号")
        self.assertFail(FINAL1.replace("“丑死了，你留着。”", "“丑死了，你留着。"), "引号不配对")
        self.assertFail(FINAL1.replace("沈砚没接话。", "沈砚没接话★"), "装饰符号")
        self.assertFail(FINAL1.replace("沈砚没接话。", "沈砚没接话."), "半角标点")
        self.assertFail(FINAL1.replace("捏了捏，里面", "捏了捏,里面"), "半角标点")
        self.assertWarn(FINAL1.replace("半碗凉茶", "3 碗凉茶"), "中英文间空格")

    def test_paragraph_length(self):
        long_para = "沈砚把钱袋翻过来，对着光看了一眼袋底的线脚。" * 8
        text = FINAL1.replace("沈砚弯腰去捡。", long_para)
        self.set_cfg(chapter_chars=[200, 900])
        self.assertWarn(text, "段落偏长")
        self.assertFail(FINAL1.replace("沈砚弯腰去捡。", long_para * 2), "段落过长")
        short = FINAL1.replace("沈砚弯腰去捡。", "他弯腰。\n\n他去捡。\n\n他停住。\n\n")
        self.assertFail(short, "连续过短段落")
        # 纯对白段不算
        talk = FINAL1.replace("沈砚弯腰去捡。", "“嗯。”\n\n“走。”\n\n“好。”\n\n")
        self.assertNotIn(("FAIL", "连续过短段落"), self.kinds(talk))
        # 面板内不算
        panel = FINAL1.replace("【新事实申报】", ":::panel\n【姓名】沈砚\n【境界】练气\n【灵石】零\n:::\n\n【新事实申报】")
        self.assertNotIn(("FAIL", "连续过短段落"), self.kinds(panel))

    @unittest.skipUnless(HAS_VENDOR, "缺少 vendor/human-writing")
    def test_human_writing(self):
        bad = FINAL1.replace("沈砚没接话。", "沈砚没接话。这不是认输，而是一种选择。")
        self.assertFail(bad, "[human-writing]")
        self.set_cfg(prose_check="warn")
        kinds = self.kinds(bad)
        self.assertIn(("WARN", "[human-writing]"), kinds)
        self.assertNotIn(("FAIL", "[human-writing]"), kinds)
        self.set_cfg(prose_check="off")
        self.assertFalse(any(k[1] == "[human-writing]" for k in self.kinds(bad)))

    def test_missing_vendor_is_warning(self):
        shutil.rmtree(str(self.skill / "vendor"), ignore_errors=True)
        kinds = self.kinds(FINAL1)
        self.assertIn(("WARN", "[human-writing]"), kinds)
        self.assertEqual([k for k in kinds if k[0] == "FAIL"], [])

    def test_first_chapter_names(self):
        text = FINAL1.replace("【新事实申报】\n", "【新事实申报】\n- 人物｜杂役｜排队的人\n- 地点｜柜台｜\n- 地点｜院子｜\n- 地点｜怀里｜\n")
        self.assertFail(text, "首章人名过多")
        self.assertFail(text, "首章地名过多")
        kinds = self.kinds(FINAL1)
        self.assertNotIn(("FAIL", "首章人名过多"), kinds)
        self.assertNotIn(("FAIL", "首章地名过多"), kinds)

    def test_first_chapter_narration_run(self):
        path = self.book / "config.json"
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg["first_chapter"]["max_narration_run"] = 60
        novel.write_json(path, cfg)
        self.ctx = novel.Ctx(self.skill, self.book)
        self.assertWarn(FINAL1, "首章连续叙述")
        self.assertNotIn(("WARN", "首章连续叙述"), self.kinds(DRAFT2, n=2))

    def test_name_warnings(self):
        # 章纲卡列了顾青禾，正文没有她
        self.assertWarn(FINAL1.replace("顾青禾从药田那头走过来，", "有人从药田那头走过来，").replace("- 人物｜顾青禾｜沈砚的师姐\n", ""), "章纲人物未出场")
        # 账本里有顾青禾，第 2 章章纲卡没列她，正文却出现
        ledger = novel.empty_ledger()
        for name in ("沈砚", "钱三通", "顾青禾"):
            ledger["names"].append({"name": name, "type": "人物", "aliases": [], "note": "", "first_chapter": 1})
        self.ctx.save_ledger(ledger)
        self.assertWarn(DRAFT2.replace("沈砚把灵石装进钱袋", "顾青禾在门口看着。沈砚把灵石装进钱袋"), "计划外人物", n=2)
        # 疑似错名
        kinds, items = (self.kinds(DRAFT2.replace("钱三通把印泥", "钱三同把印泥"), n=2), None)
        self.assertIn(("WARN", "疑似错名"), kinds)
        self.assertNotIn(("WARN", "疑似错名"), self.kinds(DRAFT2, n=2))


# ---------------------------------------------------------------------------
# 账本补丁
# ---------------------------------------------------------------------------

PATCH1 = json.loads((FIX / "outputs" / "0001.ledger.json").read_text(encoding="utf-8"))
PATCH2 = json.loads((FIX / "outputs" / "0002.ledger.json").read_text(encoding="utf-8"))
BODY1 = novel.parse_chapter(FINAL1)["body_norm"]
BODY2 = novel.parse_chapter(DRAFT2)["body_norm"]


class PatchTests(Sandbox):
    def cfg(self):
        return self.ctx.cfg

    def errs(self, patch, ledger=None, n=1, body=BODY1, force=False):
        return novel.validate_patch(patch, ledger or novel.empty_ledger(), self.cfg(), n, body, force)

    def assertRejected(self, patch, needle, **kw):
        errors = self.errs(patch, **kw)
        self.assertTrue(any(needle in e for e in errors), "期望报错含「%s」，实际：%s" % (needle, errors))

    def mutate(self, **changes):
        patch = copy.deepcopy(PATCH1)
        patch.update(changes)
        return patch

    def ledger_after_1(self):
        ledger = novel.empty_ledger()
        self.assertEqual(self.errs(PATCH1, ledger), [])
        novel.apply_patch(self.ctx, copy.deepcopy(PATCH1), ledger, 1, {"chars": 255, "title": "空钱袋", "blockers": 1, "issues": 2,
                                                                         "check_fail": 1, "check_warn": 0, "change_ratio": 0.05})
        return ledger

    def test_good_patch(self):
        self.assertEqual(self.errs(PATCH1), [])

    def test_basic_fields(self):
        self.assertRejected(self.mutate(chapter=2), "必须等于当前章号 1")
        self.assertRejected(self.mutate(summary="太短"), "「summary」长度要在 60 至 200 字之间")
        self.assertRejected(self.mutate(summary="长" * 201), "「summary」长度要在 60 至 200 字之间")
        self.assertRejected(self.mutate(timeline={"anchor": " "}), "「timeline.anchor」不能为空")
        self.assertRejected(self.mutate(emotion={"type": "憋屈", "intensity": 6}), "intensity 是 1 至 5 的整数")
        self.assertRejected(self.mutate(emotion={"type": "", "intensity": 3}), "「emotion」要有 type")
        self.assertRejected(self.mutate(strand="支线"), "「strand」只能是")
        self.assertRejected(self.mutate(facts="不是数组"), "「facts」必须是数组")
        self.assertRejected("不是对象", "补丁必须是一个 JSON 对象")

    def test_names_and_characters(self):
        bad = copy.deepcopy(PATCH1)
        bad["names_new"][0]["type"] = "角色"
        self.assertRejected(bad, "type 只能是")
        bad = copy.deepcopy(PATCH1)
        bad["names_new"] = bad["names_new"][1:]
        self.assertRejected(bad, "「沈砚」不在专名表里")
        bad = copy.deepcopy(PATCH1)
        bad["characters"].append({"name": "药田", "fixed_card": "x", "state": dict((k, "") for k in novel.STATE_KEYS), "log": ""})
        self.assertRejected(bad, "类型是「地点」，不是人物")
        bad = copy.deepcopy(PATCH1)
        bad["characters"][0]["fixed_card"] = ""
        self.assertRejected(bad, "是新角色，必须给 fixed_card")
        bad = copy.deepcopy(PATCH1)
        del bad["characters"][0]["state"]["伤势"]
        self.assertRejected(bad, "state 缺少键：伤势")

    def test_fact_quote_must_be_in_text(self):
        bad = copy.deepcopy(PATCH1)
        bad["facts"][0]["quote"] = "沈砚其实是金丹修士"
        self.assertRejected(bad, "quote 在本章正文里找不到")
        bad["facts"][0]["quote"] = ""
        self.assertRejected(bad, "缺少 quote")
        bad["facts"][0]["quote"] = novel.parse_chapter(FINAL1)["paragraphs"][1]["text"]
        self.assertRejected(bad, "不超过 40 字")
        ok = copy.deepcopy(PATCH1)
        ok["facts"][0]["quote"] = "白纸黑字，\n 还按了手印"   # 空白不影响比对
        self.assertEqual(self.errs(ok), [])
        self.assertRejected(self.mutate(facts_void=["F0099"]), "facts_void 里的编号 F0099 不存在")

    def test_threads(self):
        self.assertRejected(self.mutate(threads_new=[{"type": "悬念", "content": "x"}]), "threads_new[0] 的 type 只能是")
        self.assertRejected(self.mutate(threads_new=[{"type": "压抑", "content": ""}]), "缺少 content")
        self.assertRejected(self.mutate(threads_closed=["T0009"]), "threads_closed 里的编号 T0009 不存在")
        ledger = self.ledger_after_1()
        ledger["threads"][0]["status"] = "已了"
        self.assertRejected(PATCH2, "已经了结", ledger=ledger, n=2, body=BODY2)

    def test_foreshadow_new(self):
        fs = PATCH1["foreshadow_new"][0]
        self.assertRejected(self.mutate(foreshadow_new=[dict(fs, type="感情")]), "type 只能是")
        self.assertRejected(self.mutate(foreshadow_new=[dict(fs, level="主要")]), "level 只能是")
        self.assertRejected(self.mutate(foreshadow_new=[dict(fs, payoff_chapter=1)]), "payoff_chapter 必须是大于本章号 1 的整数")
        self.assertRejected(self.mutate(foreshadow_new=[dict(fs, payoff_chapter=None)]), "没有拟回收章不许埋")
        self.assertRejected(self.mutate(foreshadow_new=[dict(fs, carrier="")]), "carrier 和 emotion 必填")
        self.assertRejected(self.mutate(foreshadow_new=[dict(fs, content="")]), "缺少 content")
        self.assertEqual(self.errs(self.mutate(foreshadow_new=[dict(fs, type="情节", carrier="", emotion="")])), [])

    def test_foreshadow_touch_and_payoff_needs_charge(self):
        ledger = self.ledger_after_1()
        self.assertEqual(self.errs(PATCH2, ledger, n=2, body=BODY2), [])
        p = copy.deepcopy(PATCH2)
        p["foreshadow_touch"] = [{"id": "P0009", "action": "养", "note": ""}]
        self.assertRejected(p, "编号 P0009 不存在", ledger=ledger, n=2, body=BODY2)
        p["foreshadow_touch"] = [{"id": "P0001", "action": "提", "note": ""}]
        self.assertRejected(p, "action 只能是「养」或「收」", ledger=ledger, n=2, body=BODY2)
        # 支线伏笔至少养 2 次才能收：没养过直接收，拒绝
        p["foreshadow_touch"] = [{"id": "P0001", "action": "收", "note": ""}]
        self.assertRejected(p, "蓄力不足", ledger=ledger, n=2, body=BODY2)
        # 本补丁里先养一次再收，仍只有 1 次，拒绝
        p["foreshadow_touch"] = [{"id": "P0001", "action": "养", "note": ""}, {"id": "P0001", "action": "收", "note": ""}]
        self.assertRejected(p, "蓄力不足", ledger=ledger, n=2, body=BODY2)
        # --force 放行
        self.assertEqual(self.errs(p, ledger, n=2, body=BODY2, force=True), [])
        # 养够两次后可以收
        ledger["foreshadow"][0]["touches"] = [{"chapter": 2, "note": ""}, {"chapter": 3, "note": ""}]
        p["foreshadow_touch"] = [{"id": "P0001", "action": "收", "note": ""}]
        self.assertEqual(self.errs(p, ledger, n=2, body=BODY2), [])
        ledger["foreshadow"][0]["status"] = "已回收"
        self.assertRejected(p, "不能再收", ledger=ledger, n=2, body=BODY2)

    def test_secrets(self):
        sec = PATCH1["secrets_new"][0]
        self.assertRejected(self.mutate(secrets_new=[dict(sec, archetype="装傻")]), "16 种原型之一")
        self.assertRejected(self.mutate(secrets_new=[dict(sec, why_unspoken="")]), "why_unspoken 不能为空")
        self.assertRejected(self.mutate(secrets_new=[dict(sec, truth="")]), "缺少 truth")
        self.assertRejected(self.mutate(secrets_update=[{"id": "S0009"}]), "编号 S0009 不存在")
        ledger = self.ledger_after_1()
        p = copy.deepcopy(PATCH2)
        p["secrets_update"][0]["status"] = "公开"
        self.assertRejected(p, "status 只能是", ledger=ledger, n=2, body=BODY2)

    def test_no_double_commit(self):
        ledger = self.ledger_after_1()
        self.assertRejected(PATCH1, "已经记过账", ledger=ledger)

    def test_apply_and_views(self):
        ledger = self.ledger_after_1()
        self.assertEqual([r["id"] for r in ledger["facts"]], ["F0001", "F0002"])
        self.assertEqual(ledger["threads"][0]["id"], "T0001")
        self.assertEqual(ledger["foreshadow"][0]["status"], "已埋")
        self.assertEqual(ledger["secrets"][0]["id"], "S0001")
        self.assertEqual(ledger["chapters"]["1"]["undeclared"], 1)
        self.assertEqual(ledger["characters"]["沈砚"]["state"]["持有物"], "空钱袋、旧护腕")
        self.assertEqual(self.errs(PATCH2, ledger, n=2, body=BODY2), [])
        novel.apply_patch(self.ctx, copy.deepcopy(PATCH2), ledger, 2, {"chars": 271, "title": "左手", "blockers": 0, "issues": 0,
                                                                         "check_fail": 0, "check_warn": 0, "change_ratio": 0.0})
        sy = ledger["characters"]["沈砚"]
        self.assertEqual(sy["state"]["持有物"], "灵石、旧护腕")       # 当前状态被覆盖
        self.assertEqual(sy["state_chapter"], 2)
        self.assertEqual([x["chapter"] for x in sy["log"]], [1, 2])    # 日志追加
        self.assertIn("嘴上不争", sy["fixed_card"])                    # 老角色固定卡不变
        self.assertEqual(ledger["foreshadow"][0]["status"], "蓄力中")
        self.assertEqual(ledger["threads"][0]["status"], "已了")
        self.assertEqual(ledger["threads"][0]["closed_chapter"], 2)
        self.assertEqual(ledger["secrets"][0]["status"], "已揭晓")
        self.assertIn("钱三通", ledger["secrets"][0]["knowers"])
        self.ctx.save_ledger(ledger)
        novel.render_views(self.ctx, ledger)
        base = self.book / "ledger"
        for name in ("names.md", "facts.md", "timeline.md", "threads.md", "foreshadow.md", "secrets.md", "summaries.md", "dashboard.md",
                     "characters/沈砚.md", "characters/钱三通.md", "characters/顾青禾.md", "seeds.md"):
            self.assertTrue((base / name).exists(), name)
        self.assertIn("请勿手改", (base / "facts.md").read_text(encoding="utf-8"))
        who = (base / "characters" / "沈砚.md").read_text(encoding="utf-8")
        self.assertIn("## 固定卡", who)
        self.assertIn("## 当前状态（截至第2章）", who)
        self.assertIn("- 第1章：灵石被克扣", who)
        self.assertEqual(novel.check_ledger(self.ctx), [])

    def test_urgency_and_flags(self):
        cfg = self.cfg()
        row = {"level": "支线", "payoff_chapter": 4, "status": "已埋"}
        self.assertEqual(novel.fs_urgency(row, 2, cfg), (1.0, "正常"))      # 2/4*2
        self.assertEqual(novel.fs_urgency(row, 4, cfg), (2.0, "临近"))      # 4/4*2，比值到 0.8 以上
        self.assertEqual(novel.fs_urgency(row, 5, cfg), (2.5, "超期"))
        self.assertEqual(novel.fs_urgency(dict(row, level="核心"), 2, cfg)[0], 1.5)
        self.assertEqual(novel.fs_urgency(dict(row, status="已回收"), 9, cfg)[1], "—")
        thread = {"type": "压抑", "status": "未了", "chapter": 1}
        self.assertEqual(novel.thread_flag(thread, 4, cfg), "")
        self.assertEqual(novel.thread_flag(thread, 5, cfg), "超期")          # 超过 3 章
        self.assertEqual(novel.thread_flag(dict(thread, type="疑问"), 9, cfg), "")
        ledger = self.ledger_after_1()
        view = novel.view_foreshadow(ledger["foreshadow"], 5, cfg)
        self.assertIn("超期", view)
        findings = novel.batch_findings(ledger, cfg, 1, 2)
        self.assertTrue(any("没有一章到 4" in f for f in findings), findings)

    def test_check_ledger_detects_problems(self):
        ledger = self.ledger_after_1()
        ledger["characters"]["路人甲"] = {"fixed_card": "", "state": {}, "state_chapter": 1, "log": []}
        ledger["facts"].append(dict(ledger["facts"][0]))
        self.ctx.save_ledger(ledger)
        errors = novel.check_ledger(self.ctx)
        self.assertTrue(any("路人甲" in e for e in errors), errors)
        self.assertTrue(any("重复编号" in e for e in errors), errors)


# ---------------------------------------------------------------------------
# 各文件校验
# ---------------------------------------------------------------------------

class FileCheckTests(Sandbox):
    def test_opening_requires_filled_files(self):
        out = self.bad("done")
        self.assertIn("（待填）", out)
        self.fill_opening()
        self.ok("check", "standing")
        self.ok("check", "opening")
        pitch = self.book / "outline" / "pitch.md"
        text = pitch.read_text(encoding="utf-8")
        novel.write_text(pitch, text.replace("## 一句话高概念", "## 高概念"))
        self.assertIn("缺少二级标题「## 一句话高概念」", self.bad("check", "opening"))
        novel.write_text(pitch, text)
        canon = self.book / "standing" / "canon.md"
        novel.write_text(canon, "字" * 900)
        self.assertIn("上限 800 字", self.bad("check", "standing"))

    def test_volume_checks(self):
        self.fill_opening()
        self.ok("done")
        self.assertIn("缺少 outline/vol-01.md", self.bad("done"))
        self.produce("vol-01-plan")
        vol = self.ctx.vol_file(1)
        text = vol.read_text(encoding="utf-8")
        novel.write_text(vol, text.replace("- 章节范围：1-4\n", ""))
        self.assertIn("章节范围", self.bad("done"))
        novel.write_text(vol, text.replace("- 章节范围：1-4", "- 章节范围：2-5"))
        self.assertIn("本卷应从第1章开始", self.bad("done"))
        novel.write_text(vol, text.replace("## 信息差规划", "## 其他"))
        self.assertIn("缺少二级标题「## 信息差规划」", self.bad("done"))
        novel.write_text(vol, text.replace("- 章节范围：1-4", "- 章节范围：1-2"))
        out = self.ok("done")
        self.assertIn("不在全书规划的每卷 3 至 6 章范围内", out)
        state = self.ctx.load_state()
        self.assertEqual(state["volume_range"], [1, 2])
        self.assertEqual(state["stage"], "plan")

    def test_brief_checks(self):
        self.to_write_stage()
        self.assertIn("缺少任务书", self.bad("done"))
        self.produce("0001-brief")
        brief = self.ctx.brief_file(1)
        text = brief.read_text(encoding="utf-8")
        novel.write_text(brief, text.replace("## 3 出场人物", "## 3 人物"))
        self.assertIn("缺少二级标题「## 3 出场人物」", self.bad("done"))
        novel.write_text(brief, text + "\n【阻断】缺少顾青禾的人物档案\n")
        self.assertIn("【阻断】", self.bad("done"))
        novel.write_text(brief, text + "字" * 4100)
        self.assertIn("上限 4000 字", self.bad("done"))
        novel.write_text(brief, text)
        self.ok("done")

    def test_review_checks(self):
        self.to_write_stage()
        self.produce("0001-brief")
        self.ok("done")
        self.produce("0001-draft")
        self.ok("done")
        self.ok("next")
        self.produce("0001-review")
        review = self.ctx.review_file(1)
        text = review.read_text(encoding="utf-8")
        novel.write_text(review, text.replace("- 文风：问题1个\n", ""))
        self.assertIn("缺少「- 文风：」", self.bad("done"))
        novel.write_text(review, text.replace("- 连贯：问题1个", "- 连贯：有问题"))
        self.assertIn("只能写「通过」或「问题N个」", self.bad("done"))
        novel.write_text(review, text.replace("- 原文：他揣好灵石", "- 原文：他把灵石全吞了"))
        self.assertIn("「原文」在正文里找不到", self.bad("done"))
        novel.write_text(review, text.replace("- 账本：本章开场", "- 备注：本章开场"))
        self.assertIn("缺少「- 账本：」", self.bad("done"))
        novel.write_text(review, text.replace("- 文风：问题1个", "- 文风：通过"))
        self.assertIn("两处要对上", self.bad("done"))
        novel.write_text(review, text.replace("### 2 [一般] 文风", "### 2 [阻断] 文风"))
        self.assertIn("文风类问题一律标 [一般]", self.bad("done"))
        novel.write_text(review, text.replace("### 1 [阻断] 连贯", "### 1 [阻断] 情节"))
        self.assertIn("类别「情节」不认识", self.bad("done"))
        novel.write_text(review, text)
        out = self.ok("done")
        self.assertIn("问题 2 个（阻断 1）", out)
        self.assertEqual(self.ctx.load_state()["chapter"]["step"], "revise")

    def test_gate_and_report_format(self):
        rows = novel.parse_gate("- 1 卖点词：通过｜书名里有账房\n- 6 首章专名数量：不通过｜人名 5 个\n- 7 首章背景描写：待判｜")
        self.assertEqual(rows[1], ("卖点词", "通过", "书名里有账房"))
        self.assertEqual(rows[6][1], "不通过")
        self.assertEqual(rows[7][1], "待判")
        novel.write_text(self.ctx.report_file(1), "# 报告\n\n## 写了什么\n\n甲\n")
        errors = novel.check_report(self.ctx, 1)
        self.assertTrue(any("## 四问" in e for e in errors), errors)
        novel.write_text(self.ctx.report_file(1), (FIX / "outputs" / "batch-01.md").read_text(encoding="utf-8") + "字" * 900)
        self.assertTrue(any("上限 800 字" in e for e in novel.check_report(self.ctx, 1)))


# ---------------------------------------------------------------------------
# 状态机全流程
# ---------------------------------------------------------------------------

class FlowTests(Sandbox):
    def stage(self):
        state = self.ctx.load_state()
        if state["stage"] == "write":
            return "write:%d:%s" % (state["chapter"]["n"], state["chapter"]["step"])
        return state["stage"]

    def test_init_layout(self):
        for rel in ("state.json", "config.json", "ledger/ledger.json", "ledger/names.md", "ledger/seeds.md",
                    "standing/platform.md", "outline/pitch.md", "briefs", "chapters", "reviews", "reports", "run"):
            self.assertTrue((self.book / rel).exists(), rel)
        self.assertIn("番茄小说（测试用）", (self.book / "standing" / "platform.md").read_text(encoding="utf-8"))
        cfg = json.loads((self.book / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["batch_size"], 2)
        self.assertEqual(cfg["para_max"], 300)          # 平台文件没写的键用默认值
        self.assertEqual(self.stage(), "opening")
        code, out = self.run_cmd("init", "再来一本")
        self.assertEqual(code, 2)
        self.assertIn("已经存在", out)
        out = self.ok("status")
        self.assertIn("阶段：opening", out)

    def test_full_flow(self):
        # opening
        out = self.ok("next")
        self.assertIn("阶段：opening", out)
        self.assertIn("开书确认", out)
        self.fill_opening()
        self.ok("done")
        self.assertEqual(self.stage(), "vol-plan")
        # vol-plan
        out = self.ok("next")
        prompt = self.book / "run" / "vol-01-plan.prompt.md"
        self.assertIn("提示词包：%s" % prompt, out)
        self.assertIn("产出文件：%s" % self.ctx.vol_file(1), out)
        text = prompt.read_text(encoding="utf-8")
        for needle in ("# 角色指令", "planner（测试用占位指令）", "# 本次任务", "卷纲模式", "# 材料",
                       "## 材料：standing/canon.md", "## 材料：outline/pitch.md", "- 章节范围：1-N", "不能写文件"):
            self.assertIn(needle, text)
        self.produce("vol-01-plan")
        self.ok("done")
        self.assertEqual(self.stage(), "plan")
        state = self.ctx.load_state()
        self.assertEqual(state["volume_range"], [1, 4])
        self.assertEqual((state["batch"]["first"], state["batch"]["last"]), (1, 2))
        # plan
        out = self.ok("next")
        text = (self.book / "run" / "batch-01-plan.prompt.md").read_text(encoding="utf-8")
        for needle in ("批次模式", "第1章至第2章", "- 单元：杂役院克扣案｜1/4", "21 个键", "## 材料：SKILL/references/hooks.md",
                       "## 材料：ledger/seeds.md", "## 材料：outline/vol-01.md"):
            self.assertIn(needle, text)
        self.assertIn("没有章纲卡", self.bad("done"))
        self.produce("batch-01-plan")
        self.ok("check", "outline")
        self.ok("done")
        self.assertEqual(self.stage(), "approve")
        # approve
        out = self.ok("next")
        self.assertIn("请人审阅本批章纲", out)
        self.assertIn("批准后执行", out)
        self.assertIn("approve", out)
        self.ok("approve")
        self.assertEqual(self.stage(), "write:1:brief")
        code, out = self.run_cmd("approve")
        self.assertEqual(code, 2)
        # 第 1 章 brief
        out = self.ok("next")
        self.assertIn("阶段：write　章：1　步骤：brief", out)
        text = (self.book / "run" / "0001-brief.prompt.md").read_text(encoding="utf-8")
        for needle in ("compiler（测试用占位指令）", "## 材料：本章章纲卡", "- 单元：空钱袋｜1/2", "第2章开场：钱三通让他再按一次手印对质",
                       "## 1 本章目标与节点", "【阻断】", "本章是全书第 1 章，没有上一章"):
            self.assertIn(needle, text)
        self.produce("0001-brief")
        self.ok("done")
        # draft
        out = self.ok("next")
        text = (self.book / "run" / "0001-draft.prompt.md").read_text(encoding="utf-8")
        for needle in ("writer（测试用占位指令）", "## 材料：SKILL/references/writer-rules.md", "## 材料：standing/platform.md",
                       "## 材料：本章任务书 briefs/0001.md", "目标 200 至 300 字", "低于 150 或高于 350", "正文第一段必须是一句对话", "【新事实申报】"):
            self.assertIn(needle, text)
        if HAS_VENDOR:
            self.assertIn("虚构写作让人物自己把事做出来", text)
        else:
            self.assertIn("（缺少文件：SKILL/vendor/human-writing/references/fiction.md）", text)
        self.assertIn("缺少正文", self.bad("done"))
        self.produce("0001-draft")
        self.ok("done")
        self.assertTrue(self.ctx.draft_snapshot(1).exists())
        self.assertEqual(self.stage(), "write:1:review")
        # review：next 先跑脚本检查
        out = self.ok("next")
        self.assertIn("脚本检查已完成：FAIL 1", out)
        check = self.ctx.check_file(1).read_text(encoding="utf-8")
        self.assertIn("FAIL｜破折号｜第5段", check)
        text = (self.book / "run" / "0001-review.prompt.md").read_text(encoding="utf-8")
        for needle in ("reviewer（测试用占位指令）", "- 文风：通过", "## 材料：SKILL/references/revision-checklist.md", "## 材料：standing/style.md",
                       "## 材料：脚本检查报告 reviews/0001.check.txt", "## 材料：SKILL/references/opening-gate.md", "FAIL｜破折号"):
            self.assertIn(needle, text)
        self.produce("0001-review")
        self.ok("done")
        self.assertEqual(self.stage(), "write:1:revise")
        # revise
        out = self.ok("next")
        self.assertIn("优先让写这一章的那个执行者接着改（续用同一个会话）", out)
        text = (self.book / "run" / "0001-revise.prompt.md").read_text(encoding="utf-8")
        for needle in ("reviser（测试用占位指令）", "## 材料：本章章纲卡", "## 材料：本章任务书 briefs/0001.md",
                       "## 材料：审查报告 reviews/0001.review.md", "【需裁决】", "=====正文====="):
            self.assertIn(needle, text)
        novel.write_text(self.ctx.revise_file(1), "- 审查1：已改\n- 审查2：未改\n")
        out = self.bad("done")                                   # 正文没改，破折号还在
        self.assertIn("改稿后脚本检查仍有 FAIL：破折号", out)
        self.produce("0001-revise")
        revise = self.ctx.revise_file(1)
        good = revise.read_text(encoding="utf-8")
        novel.write_text(revise, good.replace("- 审查2：未改｜群像反应只有一句，保留\n", ""))
        self.assertIn("没有回应审查问题 2", self.bad("done"))
        novel.write_text(revise, good + "- 审查2：【需裁决】要不要删\n")
        self.assertIn("【需裁决】", self.bad("done"))
        novel.write_text(revise, good)
        self.ok("done")
        self.assertEqual(self.stage(), "write:1:gate")
        ratio = self.ctx.load_state()["chapter"]["change_ratio"]
        self.assertTrue(0 < ratio < 0.2, ratio)
        # gate
        out = self.ok("next")
        self.assertIn("开书闸门", out)
        for what in ("title", "blurb", "ch1"):
            self.assertIn("coldread-%s.prompt.md" % what, out)
        title_pack = (self.book / "run" / "coldread-title.prompt.md").read_text(encoding="utf-8")
        self.assertIn("我在宗门当账房", title_pack)
        self.assertNotIn("沈砚", title_pack)                      # 冷读者只看到书名
        ch1_pack = (self.book / "run" / "coldread-ch1.prompt.md").read_text(encoding="utf-8")
        self.assertIn("你这个月的灵石，没了。", ch1_pack)
        self.assertNotIn("新事实申报", ch1_pack)
        gate = self.ctx.gate_file().read_text(encoding="utf-8")
        self.assertIn("- 6 首章专名数量：通过｜脚本检查", gate)
        self.assertIn("- 1 卖点词：待判｜", gate)
        self.assertIn("缺少冷读结果", self.bad("done"))
        for what in ("title", "blurb", "ch1"):
            self.produce("coldread-" + what)
        self.assertIn("「卖点词」是「待判」", self.bad("done"))
        lines = []
        for i, name in enumerate(novel.GATE_ITEMS, 1):
            lines.append("- %d %s：通过｜冷读结果与设定一致" % (i, name))
        lines[4] = "- 5 首章困境与主线：不通过｜冷读者说不清主线"
        novel.write_text(self.ctx.gate_file(), "\n".join(lines) + "\n")
        self.assertIn("「首章困境与主线」是「不通过」", self.bad("done"))
        self.ok("next")                                           # 重新生成草稿不会抹掉人工判定
        self.assertIn("- 5 首章困境与主线：不通过", self.ctx.gate_file().read_text(encoding="utf-8"))
        lines[4] = "- 5 首章困境与主线：通过｜第 1 段就是灵石被克扣"
        novel.write_text(self.ctx.gate_file(), "\n".join(lines) + "\n")
        self.ok("done")
        self.assertEqual(self.stage(), "write:1:commit")
        self.assertTrue(self.ctx.load_state()["gate_passed"])
        # commit
        out = self.ok("next")
        text = (self.book / "run" / "0001-commit.prompt.md").read_text(encoding="utf-8")
        for needle in ("keeper（测试用占位指令）", '"chapter": 1', "## 材料：本章定稿 chapters/0001.md", "## 材料：账本·专名表（全部）",
                       "quote 必须是本章正文里原样能找到的片段"):
            self.assertIn(needle, text)
        self.assertIn("缺少记账补丁", self.bad("done"))
        patch = copy.deepcopy(PATCH1)
        patch["facts"][0]["quote"] = "账上根本没有手印"
        novel.write_json(self.ctx.patch_file(1), patch)
        out = self.bad("done")
        self.assertIn("整个补丁都没有写入", out)
        self.assertEqual(self.ctx.load_ledger()["names"], [])     # 一条不过，整个补丁不写入
        novel.write_text(self.ctx.patch_file(1), "{不是 JSON")
        self.assertIn("不是合法的 JSON", self.bad("done"))
        self.produce("0001-commit")
        out = self.ok("done")
        self.assertIn("第1章已记账", out)
        self.assertEqual(self.stage(), "write:2:brief")
        ledger = self.ctx.load_ledger()
        ch1 = ledger["chapters"]["1"]
        self.assertEqual((ch1["blockers"], ch1["issues"], ch1["check_fail"], ch1["undeclared"], ch1["title"]), (1, 2, 1, 1, "空钱袋"))
        self.assertEqual(ch1["chars"], novel.parse_chapter(FINAL1)["chars"])
        seeds = (self.book / "ledger" / "seeds.md").read_text(encoding="utf-8")
        self.assertIn("钱袋袋底的线脚", seeds)
        self.assertIn("柜台上那碗凉茶一直没人收", seeds)             # 正文【备用种子】也进了种子库
        # 第 2 章：审查零问题、脚本零 FAIL，自动跳过改稿；不是第 1 章，没有 gate
        out = self.ok("next")
        text = (self.book / "run" / "0002-brief.prompt.md").read_text(encoding="utf-8")
        for needle in ("# 沈砚", "## 当前状态（截至第1章）", "F0001", "T0001", "P0001", "S0001", "月初清晨",
                       "沈砚弯腰去捡", "下一章的章纲卡还没有"):
            self.assertIn(needle, text)
        self.assertNotIn("## 变更日志", text)                      # 写手和编译员不读变更日志
        self.produce("0002-brief")
        self.ok("done")
        self.ok("next")
        self.assertIn("钱三通已经在身后喊下一个人的名字", (self.book / "run" / "0002-draft.prompt.md").read_text(encoding="utf-8"))
        self.produce("0002-draft")
        self.ok("done")
        out = self.ok("next")
        self.assertIn("脚本检查已完成：FAIL 0", out)
        self.assertNotIn("opening-gate.md", (self.book / "run" / "0002-review.prompt.md").read_text(encoding="utf-8"))
        self.produce("0002-review")
        out = self.ok("done")
        self.assertIn("自动跳过改稿", out)
        self.assertEqual(self.stage(), "write:2:commit")
        self.ok("next")
        self.produce("0002-commit")
        self.ok("done")
        self.assertEqual(self.stage(), "audit")
        # audit
        out = self.ok("stats")
        self.assertIn("| 1 | 空钱袋 |", out)
        self.assertIn("合计：阻断问题 1，未申报发明 1，初稿脚本 FAIL 1。", out)
        out = self.ok("next")
        text = (self.book / "run" / "batch-01-audit.prompt.md").read_text(encoding="utf-8")
        for needle in ("auditor（测试用占位指令）", "## 写了什么", "## 材料：脚本算好的本批统计", "正文出现「执事堂」，写手未申报",
                       "## 材料：本批章纲卡", "## 材料：本批各章摘要", "# 总览"):
            self.assertIn(needle, text)
        self.assertNotIn("本批是卷末", text)
        self.assertIn("缺少批报告", self.bad("done"))
        self.produce("batch-01-audit")
        out = self.ok("done")
        self.assertEqual(self.stage(), "plan")
        state = self.ctx.load_state()
        self.assertEqual(state["batch"], {"index": 2, "first": 3, "last": 4})
        self.assertEqual(state["volume"], 1)
        # 下一批的 plan 包带上了回看材料
        self.ok("next")
        text = (self.book / "run" / "batch-02-plan.prompt.md").read_text(encoding="utf-8")
        for needle in ("第3章至第4章", "## 材料：reports/batch-01.md", "| 2 | 空钱袋｜2/2 | 威胁或承诺 | 小爆点 |", "- 第2章：当众反杀",
                       "## 第0002章 左手", "- 第2章 左手："):
            self.assertIn(needle, text)
        self.assertEqual(novel.check_ledger(self.ctx), [])
        history = [h["note"] for h in state["history"]]
        self.assertIn("审查零问题且脚本零 FAIL，自动跳过改稿", history)
        self.assertIn("开书闸门通过", history)

    def test_volume_end_goes_to_vol_plan(self):
        self.to_write_stage()
        state = self.ctx.load_state()
        state["volume_range"] = [1, 2]
        state["stage"] = "audit"
        state["chapter"] = {"n": 2, "step": "done"}
        self.ctx.save_state(state)
        self.ok("next")
        text = (self.book / "run" / "batch-01-audit.prompt.md").read_text(encoding="utf-8")
        self.assertIn("本批是卷末", text)
        self.produce("batch-01-audit")
        out = self.ok("done")
        self.assertIn("写第 2 卷卷纲", out)
        state = self.ctx.load_state()
        self.assertEqual((state["stage"], state["volume"], state["batch"]["first"]), ("vol-plan", 2, 3))
        self.ok("next")
        text = (self.book / "run" / "vol-02-plan.prompt.md").read_text(encoding="utf-8")
        self.assertIn("本卷从第 3 章开始", text)
        self.assertIn("## 材料：outline/vol-01.md", text)
        self.assertIn("## 材料：reports/batch-01.md", text)

    def test_force_gate(self):
        self.to_write_stage()
        self.produce("0001-brief")
        self.ok("done")
        novel.write_text(self.ctx.chapter_file(1), FINAL1)
        self.ok("done")
        self.ok("next")
        review = (FIX / "outputs" / "0002-review.md").read_text(encoding="utf-8").replace("第2章", "第1章")
        novel.write_text(self.ctx.review_file(1), review)
        out = self.ok("done")
        self.assertIn("自动跳过改稿", out)
        self.assertEqual(self.ctx.load_state()["chapter"]["step"], "gate")     # 第 1 章跳过改稿后仍要过闸门
        self.ok("next")
        for what in ("title", "blurb", "ch1"):
            self.produce("coldread-" + what)
        self.bad("done")
        out = self.ok("done", "--force")
        self.assertEqual(self.ctx.load_state()["chapter"]["step"], "commit")

    def test_gate_rechecks_chapter(self):
        self.to_write_stage()
        self.produce("0001-brief")
        self.ok("done")
        novel.write_text(self.ctx.chapter_file(1), FINAL1)
        self.ok("done")
        self.ok("next")
        novel.write_text(self.ctx.review_file(1), (FIX / "outputs" / "0002-review.md").read_text(encoding="utf-8"))
        self.ok("done")
        self.ok("next")
        for what in ("title", "blurb", "ch1"):
            self.produce("coldread-" + what)
        lines = ["- %d %s：通过｜冷读结果与设定一致" % (i, name) for i, name in enumerate(novel.GATE_ITEMS, 1)]
        novel.write_text(self.ctx.gate_file(), "\n".join(lines) + "\n")
        novel.write_text(self.ctx.chapter_file(1), DRAFT1)          # 闸门期间把正文改坏了
        self.assertIn("第 1 章脚本检查有 FAIL：破折号", self.bad("done"))
        novel.write_text(self.ctx.chapter_file(1), FINAL1)
        self.ok("done")

    def test_git_commit_after_chapter(self):
        if shutil.which("git") is None:
            self.skipTest("没有 git")
        import subprocess
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        subprocess.check_call(["git", "init", "-q", str(self.tmp / "books")], env=env)
        old_env = dict(os.environ)
        os.environ.update(env)
        try:
            self.to_write_stage()
            for name in ("0001-brief", "0001-draft"):
                self.produce(name)
                self.ok("done")
            self.ok("next")
            self.produce("0001-review")
            self.ok("done")
            self.produce("0001-revise")
            self.ok("done")
            self.ok("next")
            for what in ("title", "blurb", "ch1"):
                self.produce("coldread-" + what)
            self.ok("done", "--force")
            self.produce("0001-commit")
            out = self.ok("done")
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        self.assertIn("已 git 提交：第1章 空钱袋", out)
        log = subprocess.check_output(["git", "-C", str(self.tmp / "books"), "log", "--oneline"]).decode("utf-8")
        self.assertIn("第1章 空钱袋", log)

    def test_no_git_repo_is_skipped(self):
        self.assertIn("跳过", novel.git_commit(self.ctx, "x"))

    def test_render_and_check_commands(self):
        self.ok("render")
        self.ok("check", "ledger")
        self.produce("batch-01-plan")
        novel.write_text(self.ctx.chapter_file(1), DRAFT1)
        out = self.bad("check", "chapter", "1")
        self.assertIn("FAIL｜破折号｜第5段", out)
        self.assertIn("SUMMARY｜FAIL 1", out)
        code, out = self.run_cmd("check", "chapter")
        self.assertEqual(code, 2)

    def test_missing_material_warns_not_crashes(self):
        self.to_write_stage()
        os.remove(str(self.skill / "agents" / "compiler.md"))
        os.remove(str(self.book / "standing" / "world.md"))
        out = self.ok("next")
        self.assertIn("警告：缺少文件：SKILL/agents/compiler.md", out)
        self.assertIn("警告：缺少文件：standing/world.md", out)
        text = (self.book / "run" / "0001-brief.prompt.md").read_text(encoding="utf-8")
        self.assertIn("（缺少文件：SKILL/agents/compiler.md）", text)
        self.assertIn("（缺少文件：standing/world.md）", text)

    def test_export(self):
        self.to_write_stage()
        novel.write_text(self.ctx.chapter_file(1), FINAL1.replace("【新事实申报】", ":::panel\n【姓名】沈砚\n:::\n\n【新事实申报】"))
        novel.write_text(self.ctx.chapter_file(2), DRAFT2)
        out = self.ok("export")
        self.assertIn("已导出 2 章", out)
        path = self.book / "export" / "我在宗门当账房-0001-0002.txt"
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("第1章 空钱袋\n\n“你这个月的灵石，没了。”"))
        self.assertIn("第2章 左手", text)
        self.assertIn("【姓名】沈砚", text)
        for banned in ("新事实申报", "备用种子", ":::", "#", "凉茶一直没人收", "- 人物｜"):
            self.assertNotIn(banned, text)
        target = self.tmp / "one.txt"
        self.ok("export", "--from", "2", "--to", "2", "--out", target)
        self.assertNotIn("第1章", target.read_text(encoding="utf-8"))

    def test_locate_book_errors(self):
        code, out = call("--skill", self.skill, "--book", self.tmp / "nowhere", "status")
        self.assertEqual(code, 2)
        self.assertIn("不是一本已初始化的书", out)


# ---------------------------------------------------------------------------
# run 命令（用假执行者）
# ---------------------------------------------------------------------------

class RunTests(Sandbox):
    def runner(self):
        return '"%s" "%s" "{prompt}" "{book}"' % (sys.executable, FIX / "fake_runner.py")

    def test_run_requires_runner(self):
        code, out = self.run_cmd("run")
        self.assertEqual(code, 2)
        self.assertIn("runner 是空的", out)

    def test_run_whole_batch(self):
        self.set_cfg(runner=self.runner())
        out = self.ok("run")                                   # opening 是人工步骤，直接停
        self.assertIn("已停下：这一步需要人来做", out)
        self.fill_opening()
        self.ok("done")
        out = self.ok("run")                                   # 卷纲、章纲，然后停在人审
        self.assertIn("阶段：approve", out)
        self.assertEqual(self.ctx.load_state()["stage"], "approve")
        self.ok("approve")
        out = self.ok("run")                                   # 第 1 章跑到闸门，冷读跑完后停下等人判定
        self.assertIn("请人对照冷读结果填写", out)
        state = self.ctx.load_state()
        self.assertEqual((state["chapter"]["n"], state["chapter"]["step"]), (1, "gate"))
        for what in ("title", "blurb", "ch1"):
            self.assertTrue((self.book / "reviews" / ("coldread-%s.md" % what)).exists())
        self.assertTrue((self.book / "run" / "0001-draft.runner.log").exists())
        lines = ["- %d %s：通过｜冷读结果与设定一致" % (i, name) for i, name in enumerate(novel.GATE_ITEMS, 1)]
        novel.write_text(self.ctx.gate_file(), "\n".join(lines) + "\n")
        self.ok("done")
        out = self.ok("run", "--until", "chapter")             # 只给第 1 章记账
        state = self.ctx.load_state()
        self.assertEqual((state["chapter"]["n"], state["chapter"]["step"]), (2, "brief"))
        out = self.ok("run", "--until", "step")
        self.assertEqual(self.ctx.load_state()["chapter"]["step"], "draft")
        out = self.ok("run")                                   # 跑完第 2 章和批后复盘
        state = self.ctx.load_state()
        self.assertEqual((state["stage"], state["batch"]["index"]), ("plan", 2))
        self.assertTrue(self.ctx.report_file(1).exists())
        self.assertEqual(sorted(self.ctx.load_ledger()["chapters"]), ["1", "2"])

    def test_run_uses_resume_runner_for_revise(self):
        marker = self.tmp / "resumed.txt"
        resume = self.tmp / "resume_runner.py"
        novel.write_text(resume, (
            "import subprocess, sys\n"
            "open(r'%s', 'a', encoding='utf-8').write(sys.argv[1] + '\\n')\n"
            "sys.exit(subprocess.call([sys.executable, r'%s', sys.argv[1], sys.argv[2]]))\n") % (marker, FIX / "fake_runner.py"))
        self.set_cfg(runner=self.runner(), runner_resume='"%s" "%s" "{prompt}" "{book}"' % (sys.executable, resume))
        self.to_write_stage()
        self.ok("run")
        used = marker.read_text(encoding="utf-8").split()
        self.assertEqual(len(used), 1)
        self.assertTrue(used[0].endswith("0001-revise.prompt.md"))

    def test_run_stops_on_block(self):
        bad = self.tmp / "bad_runner.py"
        novel.write_text(bad, (
            "import sys\n"
            "from pathlib import Path\n"
            "book = Path(sys.argv[2])\n"
            "(book / 'briefs').mkdir(exist_ok=True)\n"
            "text = '## 1 本章目标与节点\\n\\n## 2 接住上章\\n\\n## 3 出场人物\\n\\n【阻断】缺少顾青禾的档案\\n\\n## 4 设定与事实\\n\\n## 5 伏笔情绪与落点\\n'\n"
            "open(str(book / 'briefs' / '0001.md'), 'w', encoding='utf-8').write(text)\n"))
        self.set_cfg(runner='"%s" "%s" "{prompt}" "{book}"' % (sys.executable, bad))
        self.to_write_stage()
        code, out = self.run_cmd("run")
        self.assertEqual(code, 2)
        self.assertIn("需要人来处理上面的【阻断】或【需裁决】", out)
        self.assertNotIn("重试一次", out)

    def test_run_retries_once_then_stops(self):
        self.set_cfg(runner='"%s" -c "import sys; sys.exit(3)" "{prompt}"' % sys.executable)
        self.to_write_stage()
        code, out = self.run_cmd("run")
        self.assertEqual(code, 1)
        self.assertIn("第 1 次未通过，重试一次", out)
        self.assertIn("重试一次后仍未通过", out)
        self.assertEqual(out.count("无头命令返回码 3"), 2)


if __name__ == "__main__":
    unittest.main()
