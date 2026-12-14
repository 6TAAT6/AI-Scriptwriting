#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小说智能体驱动脚本。

状态机、格式校验、账本记账、提示词包组装都在这里。脚本不调用任何模型，不联网。
格式约定见同级目录上一层的 SPEC.md。
"""

import argparse
import copy
import datetime
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "platform": "fanqie",
    "chapter_chars": [2200, 2600],
    "chapter_chars_float": 200,
    "open_with_dialogue": True,
    "hook_window": 10,
    "unit_len": [3, 5],
    "boom": {"small_every": 10, "big_every": 30},
    "book_plan": {"target_chars": 1000000, "chapters": [400, 460], "volumes": [5, 6], "volume_chapters": [70, 90]},
    "para_target": 150,
    "para_max": 300,
    "short_para_len": 10,
    "short_para_run": 3,
    "batch_size": 10,
    "brief_max": 4000,
    "prev_tail": 800,
    "standing_caps": {"canon.md": 800, "world.md": 2000, "style.md": 1000, "platform.md": 700},
    "outline_caps": {"book": 2000, "volume": 3000},
    "first_chapter": {"max_person_names": 3, "max_place_names": 3, "max_narration_run": 300},
    "suppress_max_chapters": 3,
    "trope_cooldown": 30,
    "foreshadow_min_touches": {"核心": 3, "支线": 2, "装饰": 1},
    "foreshadow_weights": {"核心": 3, "支线": 2, "装饰": 1},
    "max_active_foreshadow": 5,
    "strand_limits": {"主线连续": 5, "感情线断档": 10, "世界观断档": 15},
    "revise_change_warn": 0.4,
    "prose_check": "fail",
    "runner": "",
    "runner_resume": "",
    "runner_timeout": 1800,
    "report_max": 800,
}

STANDING_TOTAL_CAP = 4500
STANDING_FILES = ["canon.md", "world.md", "style.md", "platform.md"]
PLACEHOLDER = "（待填）"

PITCH_HEADINGS = ["一句话高概念", "书名", "简介", "卖点词", "搜索词", "主角记忆点"]
BOOK_HEADINGS = ["一句话故事", "主线目标", "核心冲突", "结局", "起承转合", "分卷表", "核心伏笔", "主角弧光"]
VOL_HEADINGS = ["卷目标", "反派层级", "节拍表", "时间线", "情绪曲线", "伏笔规划", "信息差规划"]
REPORT_HEADINGS = ["写了什么", "自动处理了什么", "需要你确认什么", "四问"]
BRIEF_HEADINGS = ["1 本章目标与节点", "2 接住上章", "3 出场人物", "4 设定与事实", "5 伏笔情绪与落点"]

CARD_KEYS = ["单元", "目标", "阻力", "时间", "地点", "人物", "物品", "开场", "升级",
             "信息翻转", "关系翻转", "代价翻转", "结尾", "爽点", "爆点", "情绪", "线",
             "伏笔", "桥段", "钩子", "禁区"]
FLIP_KEYS = ["信息翻转", "关系翻转", "代价翻转"]
BOOM_KINDS = ["无", "小爆点", "大爆点"]
STRANDS = ["主线", "感情线", "世界观"]
HOOK_KINDS = ["突然揭示", "紧急危机", "未完成动作", "身份反转", "两难选择",
              "关键线索", "倒计时", "威胁或承诺", "离奇消失", "言外之意"]
FS_TYPES = ["情节", "情绪", "信息差"]
FS_LEVELS = ["核心", "支线", "装饰"]
THREAD_TYPES = ["钩子", "承诺", "疑问", "倒计时", "压抑"]
NAME_TYPES = ["人物", "地点", "物品", "功法", "势力", "其他"]
DECL_TYPES = ["人物", "地点", "物品", "功法", "势力", "规则", "数值", "关系", "时间", "其他"]
STATE_KEYS = ["位置", "境界", "持有物", "伤势", "与主角关系", "已知秘密", "其他"]
ARCHETYPES = ["信息截流", "信息篡改", "物品错配", "栽赃嫁祸",
              "财富伪装", "实力伪装", "身份伪装", "目的伪装", "预知隐藏",
              "时机错位", "感官局限", "空间隔绝", "规则锁死",
              "常识误判", "视角盲区", "价值认知错位", "其他"]
SECRET_STATUS = ["保密中", "已揭晓", "作废"]
REVIEW_DIMS = ["设定", "时间线", "连贯", "角色", "逻辑", "章纲覆盖", "文风"]
GATE_ITEMS = ["卖点词", "搜索词", "书名辨题材", "简介三要素", "首章困境与主线",
              "首章专名数量", "首章背景描写", "首章卡点", "主角记忆点"]
DECOR_SYMBOLS = "★☆♥♡△▲√●◆■※"
STEPS = ["brief", "draft", "review", "revise", "gate", "commit"]
STAGE_NAMES = {
    "opening": "开书", "vol-plan": "卷纲", "plan": "拆章纲", "approve": "人审章纲",
    "write": "写章", "audit": "批后复盘",
}
STEP_NAMES = {
    "brief": "编译任务书", "draft": "起草", "review": "审查", "revise": "改稿",
    "gate": "开书闸门", "commit": "记账",
}
VIEW_HEADER = "> 本文件由脚本生成，请勿手改。真源是 ledger/ledger.json。\n"
HAN = "一-鿿"


class NovelError(Exception):
    """用户可读的错误。"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def p4(n):
    return "%04d" % int(n)


def p2(n):
    return "%02d" % int(n)


def nchars(text):
    return len(re.sub(r"\s", "", text or ""))


def norm(text):
    return re.sub(r"\s+", "", text or "")


def read_text(path):
    return Path(path).read_text(encoding="utf-8")


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def read_json(path):
    with open(str(path), "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path, data):
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def deep_merge(base, extra):
    result = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def split_sections(text):
    """按二级标题切分 Markdown，返回 {标题: 内容}。"""
    sections = {}
    current = None
    buf = []
    for line in (text or "").splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match and not line.startswith("###"):
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current = match.group(1).strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return sections


def safe_filename(name):
    return re.sub(r'[\\/:*?"<>|\s]', "_", name)


def empty_ledger():
    return {
        "names": [], "characters": {}, "facts": [], "timeline": [], "threads": [],
        "foreshadow": [], "secrets": [], "tropes_used": [], "chapters": {},
    }


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------

class Ctx(object):
    def __init__(self, skill, book):
        self.skill = Path(skill).resolve()
        self.book = Path(book).resolve()
        self._cfg = None

    # -- 配置、状态、账本 --
    @property
    def cfg(self):
        if self._cfg is None:
            path = self.book / "config.json"
            extra = read_json(path) if path.exists() else {}
            self._cfg = deep_merge(DEFAULT_CONFIG, extra)
        return self._cfg

    def load_state(self):
        path = self.book / "state.json"
        if not path.exists():
            raise NovelError("找不到 %s，这个目录不是一本已初始化的书。" % path)
        return read_json(path)

    def save_state(self, state):
        write_json(self.book / "state.json", state)

    def load_ledger(self):
        path = self.book / "ledger" / "ledger.json"
        if not path.exists():
            return empty_ledger()
        data = read_json(path)
        base = empty_ledger()
        base.update(data)
        return base

    def save_ledger(self, ledger):
        write_json(self.book / "ledger" / "ledger.json", ledger)

    # -- 路径 --
    def vol_file(self, volume):
        return self.book / "outline" / ("vol-%s.md" % p2(volume))

    def cards_file(self, volume):
        return self.book / "outline" / ("vol-%s-chapters.md" % p2(volume))

    def brief_file(self, n):
        return self.book / "briefs" / (p4(n) + ".md")

    def chapter_file(self, n):
        return self.book / "chapters" / (p4(n) + ".md")

    def review_file(self, n):
        return self.book / "reviews" / (p4(n) + ".review.md")

    def check_file(self, n):
        return self.book / "reviews" / (p4(n) + ".check.txt")

    def revise_file(self, n):
        return self.book / "reviews" / (p4(n) + ".revise.md")

    def patch_file(self, n):
        return self.book / "run" / (p4(n) + ".ledger.json")

    def draft_snapshot(self, n):
        return self.book / "run" / (p4(n) + ".draft.md")

    def report_file(self, index):
        return self.book / "reports" / ("batch-%s.md" % p2(index))

    def gate_file(self):
        return self.book / "reviews" / "opening-gate.md"

    def rel(self, path):
        try:
            return Path(path).resolve().relative_to(self.book).as_posix()
        except ValueError:
            try:
                return "SKILL/" + Path(path).resolve().relative_to(self.skill).as_posix()
            except ValueError:
                return str(path)


def add_history(state, note=""):
    chapter = state.get("chapter", {})
    state.setdefault("history", []).append({
        "stage": state.get("stage"),
        "chapter": chapter.get("n") if state.get("stage") == "write" else None,
        "step": chapter.get("step") if state.get("stage") == "write" else None,
        "at": now(),
        "note": note,
    })


# ---------------------------------------------------------------------------
# 章纲卡
# ---------------------------------------------------------------------------

def parse_cards(text):
    """解析章纲卡文件，返回卡片列表。每张卡 {n,title,fields,raw,line}。"""
    cards = []
    current = None
    for lineno, line in enumerate((text or "").splitlines(), 1):
        head = re.match(r"^##\s*第\s*(\d{1,4})\s*章\s*(.*?)\s*$", line)
        if head:
            current = {"n": int(head.group(1)), "title": head.group(2).strip(),
                       "fields": {}, "raw": [line], "line": lineno, "bad_lines": []}
            cards.append(current)
            continue
        if current is None:
            continue
        if re.match(r"^#{1,2}\s", line):
            current = None
            continue
        current["raw"].append(line)
        stripped = line.strip()
        if not stripped:
            continue
        item = re.match(r"^[-*]\s*([^：:]{1,6})：(.*)$", stripped)
        if item:
            key = item.group(1).strip()
            current["fields"].setdefault(key, []).append(item.group(2).strip())
        elif stripped.startswith(("-", "*")):
            current["bad_lines"].append((lineno, stripped))
    for card in cards:
        card["raw"] = "\n".join(card["raw"]).rstrip() + "\n"
    return cards


def split_list(value):
    value = (value or "").strip()
    if not value or value == "无":
        return []
    return [part.strip() for part in re.split(r"[、，,]", value) if part.strip()]


def strip_new(name):
    return re.sub(r"[（(]新[）)]\s*$", "", name).strip()


def is_new(name):
    return bool(re.search(r"[（(]新[）)]\s*$", name))


def card_people(card):
    return [strip_new(x) for x in split_list((card["fields"].get("人物") or [""])[0])]


def card_places(card):
    return [strip_new(x) for x in split_list((card["fields"].get("地点") or [""])[0])]


def card_items(card):
    return [strip_new(x) for x in split_list((card["fields"].get("物品") or [""])[0])]


def parse_card_foreshadow(value):
    """返回 [(动作, 目标, 详情dict)]，解析不了的项以 ('?', 原文, {}) 返回。"""
    value = (value or "").strip()
    if not value or value == "无":
        return []
    items = []
    for part in re.split(r"[；;]", value):
        part = part.strip()
        if not part or part == "无":
            continue
        match = re.match(r"^(埋|养|收)\s*(.+)$", part)
        if not match:
            items.append(("?", part, {}))
            continue
        action, rest = match.group(1), match.group(2).strip()
        cols = [c.strip() for c in rest.split("｜")]
        if cols[0] == "新":
            detail = {"cols": cols[1:]}
            items.append((action, "新", detail))
        elif re.match(r"^P\d{4}$", cols[0]):
            items.append((action, cols[0], {}))
        else:
            items.append(("?", part, {}))
    return items


def known_names(ledger):
    names = set()
    for row in ledger.get("names", []):
        names.add(row.get("name", ""))
        for alias in row.get("aliases", []) or []:
            names.add(alias)
    names.discard("")
    return names


def find_foreshadow(ledger, fid):
    for row in ledger.get("foreshadow", []):
        if row.get("id") == fid:
            return row
    return None


def parse_unit(value):
    """「单元名｜x/y」→ (单元名, x, y)，解析不了返回 None。"""
    cols = [c.strip() for c in (value or "").split("｜")]
    if len(cols) != 2 or not cols[0]:
        return None
    match = re.match(r"^(\d+)\s*/\s*(\d+)$", cols[1])
    if not match:
        return None
    return cols[0], int(match.group(1)), int(match.group(2))


def card_hook(card):
    return (card["fields"].get("钩子") or [""])[0].split("｜")[0].strip()


def card_boom(card):
    return (card["fields"].get("爆点") or [""])[0].strip()


def validate_cards(cards, ledger, cfg, first, last):
    """校验 first..last 这一批章纲卡。返回 (errors, warnings)。

    cards 应包含此前各批的卡，跨批规则（单元衔接、钩子去重、爆点间隔）要回看。
    """
    errors, warnings = [], []
    by_n = {}
    for card in cards:
        if card["n"] in by_n:
            errors.append("第%d章的章纲卡出现了两次（第%d行）。" % (card["n"], card["line"]))
        by_n[card["n"]] = card
    for card in cards:
        if card["n"] > last:
            errors.append("第%d章超出本批范围（本批是第%d至%d章），请删掉或留到下一批。" % (card["n"], first, last))
    names = known_names(ledger)
    new_names = set()
    planted = {}  # 内容 -> {"level":..., "touches":n}
    planned_touch = {}
    unit_lo, unit_hi = cfg["unit_len"]
    window = int(cfg["hook_window"])
    for n in sorted(by_n):
        card = by_n[n]
        in_batch = first <= n <= last
        fields = card["fields"]
        tag = "第%d章" % n
        # 先收集「新」名字与新埋伏笔，供后面的卡引用
        for raw in split_list((fields.get("人物") or [""])[0]) + split_list((fields.get("地点") or [""])[0]) \
                + split_list((fields.get("物品") or [""])[0]):
            if is_new(raw):
                new_names.add(strip_new(raw))
        if not in_batch:
            for action, target, detail in parse_card_foreshadow((fields.get("伏笔") or [""])[0]):
                if action == "埋" and target == "新" and len(detail.get("cols", [])) >= 3:
                    planted.setdefault(detail["cols"][2], {"level": detail["cols"][1], "touches": 0})
            continue
        for lineno, text in card["bad_lines"]:
            errors.append("%s：第%d行格式不对，应为「- 键：值」，键和值之间用全角冒号。原文：%s" % (tag, lineno, text))
        # 规则 1
        for key in fields:
            if key not in CARD_KEYS:
                errors.append("%s：出现了未定义的键「%s」。" % (tag, key))
        for key in CARD_KEYS:
            count = len(fields.get(key, []))
            if key == "升级":
                if count != 2:
                    errors.append("%s：「升级」要正好出现 2 次，现在是 %d 次。" % (tag, count))
            elif key == "禁区":
                if count < 1:
                    errors.append("%s：缺少「禁区」。" % tag)
            elif count != 1:
                errors.append("%s：「%s」要出现 1 次，现在是 %d 次。" % (tag, key, count))
        for key in CARD_KEYS:
            for value in fields.get(key, []):
                if not value:
                    errors.append("%s：「%s」的值是空的。" % (tag, key))
        if not card["title"]:
            errors.append("%s：标题行缺少章名。" % tag)
        # 规则 2
        unit_raw = (fields.get("单元") or [""])[0]
        if unit_raw:
            unit = parse_unit(unit_raw)
            if unit is None:
                errors.append("%s：「单元」的格式是「单元名｜x/y」，例如「杂役院克扣案｜1/4」，现在是「%s」。" % (tag, unit_raw))
            else:
                uname, ux, uy = unit
                if not (unit_lo <= uy <= unit_hi):
                    errors.append("%s：单元「%s」共 %d 章，一个单元应为 %d 至 %d 章。" % (tag, uname, uy, unit_lo, unit_hi))
                if not (1 <= ux <= uy):
                    errors.append("%s：单元序号 %d/%d 不合法，x 要在 1 到 y 之间。" % (tag, ux, uy))
                elif ux > 1:
                    prev = by_n.get(n - 1)
                    prev_unit = parse_unit((prev["fields"].get("单元") or [""])[0]) if prev else None
                    if prev_unit is None or prev_unit[0] != uname or prev_unit[1] != ux - 1:
                        warnings.append("%s：单元是「%s」第 %d/%d 章，但上一章不是同一单元的第 %d 章，检查单元是否接得上。" % (tag, uname, ux, uy, ux - 1))
        # 规则 3
        for key in FLIP_KEYS:
            value = (fields.get(key) or [""])[0]
            if not value:
                continue
            match = re.search(r"｜\s*筹码：\s*(.*)$", value)
            if not match or not match.group(1).strip():
                errors.append("%s：「%s」缺少「｜筹码：」一栏或筹码是空的。反转必须由前文埋过的筹码触发，格式是「反转内容｜筹码：前文哪一处」。" % (tag, key))
            elif not value.split("｜")[0].strip():
                errors.append("%s：「%s」缺少反转内容。" % (tag, key))
        # 规则 4
        cool = (fields.get("爽点") or [""])[0]
        if cool:
            parts = [x.strip() for x in re.split(r"[；;]", cool) if x.strip()]
            if len(parts) != 3:
                errors.append("%s：「爽点」要用分号分成正好 3 项（一主两小），现在是 %d 项。" % (tag, len(parts)))
            else:
                for i, part in enumerate(parts):
                    want = "主" if i == 0 else "小"
                    cols = [c.strip() for c in part.split("｜")]
                    if cols[0] != want:
                        errors.append("%s：「爽点」第 %d 项要以「%s｜」开头，现在是「%s」。" % (tag, i + 1, want, part))
                    elif len(cols) < 3 or not cols[1] or not cols[2]:
                        errors.append("%s：「爽点」第 %d 项的格式是「%s｜类型｜内容」，现在是「%s」。" % (tag, i + 1, want, part))
        # 规则 5（单卡部分）
        boom = card_boom(card)
        if boom and boom not in BOOM_KINDS:
            errors.append("%s：「爆点」只能是 %s，现在是「%s」。" % (tag, "、".join(BOOM_KINDS), boom))
        # 规则 6
        emotion = (fields.get("情绪") or [""])[0]
        if emotion:
            cols = [c.strip() for c in emotion.split("｜")]
            if len(cols) < 2 or not re.match(r"^[1-5]$", cols[1]):
                errors.append("%s：「情绪」的格式是「类型｜强度」，强度是 1 至 5 的整数，现在是「%s」。" % (tag, emotion))
            elif not cols[0]:
                errors.append("%s：「情绪」缺少类型。" % tag)
        # 规则 7
        strand = (fields.get("线") or [""])[0]
        if strand and strand not in STRANDS:
            errors.append("%s：「线」只能是 %s，现在是「%s」。" % (tag, "、".join(STRANDS), strand))
        # 规则 8
        for raw in split_list((fields.get("人物") or [""])[0]):
            name = strip_new(raw)
            if not is_new(raw) and name not in names and name not in new_names:
                errors.append("%s：人物「%s」不在账本专名表里，新人物请写成「%s（新）」。" % (tag, name, name))
        # 规则 9
        for action, target, detail in parse_card_foreshadow((fields.get("伏笔") or [""])[0]):
            if action == "?":
                errors.append("%s：伏笔项「%s」看不懂。应为「埋 新｜类型｜层级｜内容｜拟第N章收」「养 P0001」「收 P0001」之一，多项用分号隔开。" % (tag, target))
                continue
            if target == "新":
                cols = detail.get("cols", [])
                if action == "埋":
                    if len(cols) != 4:
                        errors.append("%s：「埋 新」要有四栏「类型｜层级｜内容｜拟第N章收」，现在是 %d 栏。" % (tag, len(cols)))
                        continue
                    ftype, level, content, payoff = cols
                    if ftype not in FS_TYPES:
                        errors.append("%s：伏笔类型只能是 %s，现在是「%s」。" % (tag, "、".join(FS_TYPES), ftype))
                    if level not in FS_LEVELS:
                        errors.append("%s：伏笔层级只能是 %s，现在是「%s」。" % (tag, "、".join(FS_LEVELS), level))
                    if not content:
                        errors.append("%s：新埋伏笔缺少内容。" % tag)
                    pm = re.match(r"^拟第\s*(\d+)\s*章收$", payoff)
                    if not pm:
                        errors.append("%s：新埋伏笔的最后一栏应为「拟第N章收」，现在是「%s」。没有拟回收章不许埋。" % (tag, payoff))
                    elif int(pm.group(1)) <= n:
                        errors.append("%s：新埋伏笔的拟回收章（第%s章）必须晚于本章。" % (tag, pm.group(1)))
                    if content:
                        planted[content] = {"level": level, "touches": 0}
                else:
                    content = cols[0] if cols else ""
                    if content not in planted:
                        errors.append("%s：「%s 新｜%s」指向的伏笔在此前的章纲卡里没有埋过。引用还没有编号的新伏笔时，内容要和「埋 新」那一栏一字不差。" % (tag, action, content))
                    elif action == "养":
                        planted[content]["touches"] += 1
                    else:
                        need = cfg["foreshadow_min_touches"].get(planted[content]["level"], 1)
                        if planted[content]["touches"] < need:
                            warnings.append("%s：收「%s」时蓄力只有 %d 次，%s伏笔建议至少 %d 次。" % (
                                tag, content, planted[content]["touches"], planted[content]["level"], need))
                continue
            row = find_foreshadow(ledger, target)
            if row is None:
                errors.append("%s：伏笔编号 %s 在账本里不存在。" % (tag, target))
                continue
            if row.get("status") in ("已回收", "作废"):
                errors.append("%s：伏笔 %s 的状态是「%s」，不能再%s。" % (tag, target, row.get("status"), action))
                continue
            if action == "埋":
                errors.append("%s：「埋」只能跟「新」，已有编号的伏笔请用「养」或「收」。" % tag)
            elif action == "养":
                planned_touch[target] = planned_touch.get(target, 0) + 1
            else:
                have = len(row.get("touches", [])) + planned_touch.get(target, 0)
                need = cfg["foreshadow_min_touches"].get(row.get("level"), 1)
                if have < need:
                    warnings.append("%s：收 %s 时蓄力只有 %d 次，%s伏笔建议至少 %d 次。" % (tag, target, have, row.get("level"), need))
        # 规则 10
        hook = (fields.get("钩子") or [""])[0]
        if hook:
            cols = [c.strip() for c in hook.split("｜")]
            if cols[0] not in HOOK_KINDS:
                errors.append("%s：「钩子」的第一栏只能是 %s，现在是「%s」。" % (tag, "、".join(HOOK_KINDS), cols[0]))
            else:
                if len(cols) < 2 or not cols[1]:
                    errors.append("%s：「钩子」缺少第二栏未闭合的问题。" % tag)
                for back in range(n - 1, max(0, n - window), -1):
                    other = by_n.get(back)
                    if other is not None and card_hook(other) == cols[0]:
                        errors.append("%s：钩子类型「%s」与第%d章相同。任何一章的钩子类型不得与它前面 %d 章内的任何一章相同。" % (
                            tag, cols[0], back, window - 1))
                        break
    # 规则 11
    missing = [n for n in range(first, last + 1) if n not in by_n]
    if missing:
        errors.append("本批应有第%d至%d章的章纲卡，缺少：%s。" % (first, last, "、".join("第%d章" % n for n in missing)))
    # 规则 5（跨章部分）
    if not missing:
        small_every = int(cfg["boom"]["small_every"])
        big_every = int(cfg["boom"]["big_every"])
        if last >= small_every:
            span = range(max(1, last - small_every + 1), last + 1)
            if not any(card_boom(by_n[n]) in ("小爆点", "大爆点") for n in span if n in by_n):
                errors.append("第%d至%d章这 %d 章里没有一个爆点。每 %d 章至少要有一章的「爆点」是小爆点或大爆点。" % (
                    span[0], last, len(span), small_every))
        if last >= big_every:
            span = range(max(1, last - big_every + 1), last + 1)
            if not any(card_boom(by_n[n]) == "大爆点" for n in span if n in by_n):
                errors.append("第%d至%d章这 %d 章里没有大爆点。每 %d 章至少要有一个大爆点。" % (
                    span[0], last, len(span), big_every))
    return errors, warnings


def load_cards(ctx, volume):
    path = ctx.cards_file(volume)
    if not path.exists():
        return []
    return parse_cards(read_text(path))


def all_cards(ctx, volume):
    cards = []
    for vol in range(1, int(volume) + 1):
        cards.extend(load_cards(ctx, vol))
    return cards


def get_card(ctx, state, n):
    for card in reversed(all_cards(ctx, state.get("volume", 1))):
        if card["n"] == n:
            return card
    return None


# ---------------------------------------------------------------------------
# 正文
# ---------------------------------------------------------------------------

def parse_chapter(text):
    lines = (text or "").splitlines()
    result = {"title_line": None, "number": None, "title": "", "paragraphs": [],
              "decl": [], "decl_raw": [], "seeds": [], "has_decl": False}
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines):
        match = re.match(r"^#\s*第\s*(\d+)\s*章\s*(.*?)\s*$", lines[i].strip())
        if match:
            result["title_line"] = lines[i].strip()
            result["number"] = int(match.group(1))
            result["title"] = match.group(2).strip()
            i += 1
    section = "body"
    in_panel = False
    for line in lines[i:]:
        stripped = line.strip()
        if stripped == "【新事实申报】":
            section = "decl"
            result["has_decl"] = True
            continue
        if stripped == "【备用种子】":
            section = "seeds"
            continue
        if section == "body":
            if stripped == ":::panel":
                in_panel = True
                continue
            if stripped == ":::" and in_panel:
                in_panel = False
                continue
            if not stripped:
                continue
            result["paragraphs"].append({"text": stripped, "panel": in_panel})
        elif stripped.startswith(("-", "*")):
            item = stripped.lstrip("-*").strip()
            if not item or item == "无":
                continue
            if section == "decl":
                result["decl_raw"].append(item)
                result["decl"].append([c.strip() for c in item.split("｜")])
            else:
                result["seeds"].append(item)
    idx = 0
    for para in result["paragraphs"]:
        if para["panel"]:
            para["idx"] = None
        else:
            idx += 1
            para["idx"] = idx
    result["chars"] = sum(nchars(p["text"]) for p in result["paragraphs"])
    result["body_norm"] = "".join(norm(p["text"]) for p in result["paragraphs"])
    result["prose"] = [p for p in result["paragraphs"] if not p["panel"]]
    return result


def chapter_body_text(parsed, with_panels=True):
    parts = []
    for para in parsed["paragraphs"]:
        if para["panel"] and not with_panels:
            continue
        parts.append(para["text"])
    return "\n\n".join(parts)


def is_pure_dialogue(text):
    return bool(re.match(r"^[“「『].*[”」』][。！？…]*$", text))


def has_dialogue(text):
    return bool(re.search(r"[“「『]", text))


def name_in_text(name, aliases, body_norm):
    for candidate in [name] + list(aliases or []):
        if candidate and candidate in body_norm:
            return True
    return False


def run_prose_check(ctx, parsed):
    """调用 human-writing 的 check_prose.py。返回 (failures, warnings, note)。"""
    script = ctx.skill / "vendor" / "human-writing" / "scripts" / "check_prose.py"
    if not script.exists():
        return [], [], "缺少 vendor/human-writing/scripts/check_prose.py，未做文风检查"
    prose = parsed["prose"]
    if not prose:
        return [], [], None
    handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8", newline="\n")
    try:
        handle.write("\n\n".join(p["text"] for p in prose) + "\n")
        handle.close()
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        try:
            proc = subprocess.run([sys.executable, str(script), handle.name],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=120)
        except Exception as error:  # noqa: BLE001
            return [], [], "check_prose.py 运行失败：%s" % error
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode not in (0, 1):
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return [], [], "check_prose.py 未能完成检查：%s" % (err or "返回码 %d" % proc.returncode)
    failures, warnings = [], []
    section = None
    for line in out.splitlines():
        stripped = line.strip()
        if stripped == "需要修改":
            section = failures
            continue
        if stripped == "需要人工判断":
            section = warnings
            continue
        if section is not None and stripped.startswith("- "):
            message = stripped[2:].strip()
            if message.startswith("引出原话的冒号"):
                continue
            if message.startswith("破折号"):
                continue  # 破折号脚本自己已经逐段报了，不重复
            where = ""
            match = re.search(r"第\s*(\d+)(?:、\d+)*\s*行", message)
            if match:
                para_no = (int(match.group(1)) + 1) // 2
                where = "第%d段" % para_no
            section.append((where, message))
    return failures, warnings, None


def check_chapter(ctx, n, state=None, ledger=None):
    """返回检查项列表 [(级别, 类别, 位置, 详情)]。"""
    cfg = ctx.cfg
    items = []
    path = ctx.chapter_file(n)
    if not path.exists():
        return [("FAIL", "缺少正文", "", "找不到 %s" % ctx.rel(path))]
    parsed = parse_chapter(read_text(path))
    lo, hi = cfg["chapter_chars"]
    if parsed["title_line"] is None:
        items.append(("FAIL", "缺少标题行", "第1行", "第一行应为「# 第%d章 章名」" % n))
    elif parsed["number"] != n:
        items.append(("FAIL", "章号不符", "第1行", "标题行写的是第%d章，文件是第%d章" % (parsed["number"], n)))
    if not parsed["has_decl"]:
        items.append(("FAIL", "缺少新事实申报", "文末", "正文之后要有独占一行的【新事实申报】，没有可申报的写「- 无」"))
    for cols in parsed["decl"]:
        if len(cols) < 2 or cols[0] not in DECL_TYPES:
            items.append(("WARN", "申报格式", "申报块", "应为「类型｜名称或内容｜说明」，类型取 %s。原文：%s" % ("、".join(DECL_TYPES), "｜".join(cols))))
    chars = parsed["chars"]
    flo = int(cfg.get("chapter_chars_float", 0))
    if chars < lo - flo:
        items.append(("FAIL", "字数不足", "全文", "%d 字，硬下限 %d 字（目标 %d 至 %d 字）" % (chars, lo - flo, lo, hi)))
    elif chars > hi + flo:
        items.append(("FAIL", "字数超限", "全文", "%d 字，硬上限 %d 字（目标 %d 至 %d 字）" % (chars, hi + flo, lo, hi)))
    elif chars < lo:
        items.append(("WARN", "字数偏少", "全文", "%d 字，目标 %d 至 %d 字" % (chars, lo, hi)))
    elif chars > hi:
        items.append(("WARN", "字数偏多", "全文", "%d 字，目标 %d 至 %d 字" % (chars, lo, hi)))
    prose = parsed["prose"]
    if cfg.get("open_with_dialogue") and parsed["paragraphs"]:
        opening = parsed["paragraphs"][0]
        if opening["panel"] or not opening["text"].startswith("“"):
            items.append(("FAIL", "开场不是对话", "第1段", "每章必须以一句对话开场，正文第一段要以前引号「“」开头。现在是：%s" % opening["text"][:20]))
    # 逐段检查
    pairs = [("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』")]
    totals = {}
    first_unbalanced = None
    for para in prose:
        text = para["text"]
        where = "第%d段" % para["idx"]
        length = nchars(text)
        if re.search(r"[—–]", text):
            hit = re.search(r".{0,8}[—–]+.{0,8}", text)
            items.append(("FAIL", "破折号", where, hit.group(0)))
        if '"' in text:
            hit = re.search(r'.{0,8}".{0,8}', text)
            items.append(("FAIL", "英文双引号", where, hit.group(0)))
        hit = re.search(r"'[^'\n]*[%s][^'\n]*'" % HAN, text)
        if hit:
            items.append(("FAIL", "英文单引号", where, hit.group(0)[:30]))
        hit = re.search(r"[%s]" % re.escape(DECOR_SYMBOLS), text)
        if hit:
            items.append(("FAIL", "装饰符号", where, "出现「%s」" % hit.group(0)))
        if length > cfg["para_max"]:
            items.append(("FAIL", "段落过长", where, "%d 字，上限 %d 字" % (length, cfg["para_max"])))
        elif length > cfg["para_target"]:
            items.append(("WARN", "段落偏长", where, "%d 字，目标 %d 字内" % (length, cfg["para_target"])))
        hit = re.search(r"[%s][,.?!:;]|[,.?!:;][%s]" % (HAN, HAN), text)
        if hit:
            near = text[max(0, hit.start() - 6): hit.end() + 6]
            items.append(("FAIL", "半角标点", where, near))
        hit = re.search(r"[%s] +[0-9A-Za-z]|[0-9A-Za-z] +[%s]" % (HAN, HAN), text)
        if hit:
            near = text[max(0, hit.start() - 6): hit.end() + 6]
            items.append(("WARN", "中英文间空格", where, near))
        for left, right in pairs:
            lc, rc = text.count(left), text.count(right)
            totals[left] = totals.get(left, 0) + lc - rc
            if lc != rc and first_unbalanced is None:
                first_unbalanced = (where, left + right)
    if any(value != 0 for value in totals.values()):
        where, kind = first_unbalanced or ("全文", "引号")
        items.append(("FAIL", "引号不配对", where, "%s 的左右数量对不上" % kind))
    # 连续过短段落
    run = []
    reported = False
    for para in parsed["paragraphs"]:
        text = para["text"]
        if para["panel"] or is_pure_dialogue(text) or nchars(text) >= cfg["short_para_len"]:
            run = []
            reported = False
            continue
        run.append(para)
        if len(run) >= cfg["short_para_run"] and not reported:
            items.append(("FAIL", "连续过短段落", "第%d至%d段" % (run[0]["idx"], run[-1]["idx"]),
                          "连续 %d 段都不足 %d 字" % (len(run), cfg["short_para_len"])))
            reported = True
    # 文风检查
    mode = cfg.get("prose_check", "fail")
    if mode != "off":
        failures, warns, note = run_prose_check(ctx, parsed)
        if note:
            items.append(("WARN", "[human-writing]", "", note))
        for where, message in failures:
            items.append(("FAIL" if mode == "fail" else "WARN", "[human-writing]", where, message))
        for where, message in warns:
            items.append(("WARN", "[human-writing]", where, message))
    # 专名相关
    if ledger is None:
        ledger = ctx.load_ledger()
    if state is None:
        try:
            state = ctx.load_state()
        except NovelError:
            state = {"volume": 1}
    card = get_card(ctx, state, n)
    body = parsed["body_norm"]
    alias_of = {}
    type_of = {}
    for row in ledger.get("names", []):
        alias_of[row["name"]] = row.get("aliases", []) or []
        type_of[row["name"]] = row.get("type", "")
    decl_people = [c[1] for c in parsed["decl"] if len(c) >= 2 and c[0] == "人物"]
    decl_places = [c[1] for c in parsed["decl"] if len(c) >= 2 and c[0] == "地点"]
    people_listed = card_people(card) if card else []
    if card:
        for name in people_listed:
            if not name_in_text(name, alias_of.get(name), body):
                items.append(("WARN", "章纲人物未出场", "全文", "章纲卡列了「%s」，正文里没有出现" % name))
        for name, ntype in type_of.items():
            if ntype == "人物" and name not in people_listed and name_in_text(name, alias_of.get(name), body):
                items.append(("WARN", "计划外人物", "全文", "账本里的人物「%s」出现在正文，但章纲卡没有列" % name))
    # 疑似错名
    known_all = set(alias_of.keys())
    for aliases in alias_of.values():
        known_all.update(aliases)
    known_all.update(people_listed)
    if card:
        known_all.update(card_places(card))
        known_all.update(card_items(card))
    known_all.update(c[1] for c in parsed["decl"] if len(c) >= 2)
    known_all.discard("")
    suspects = {}
    for name in sorted(k for k in known_all if len(k) >= 3 and re.match(r"^[%s]+$" % HAN, k)):
        length = len(name)
        start = body.find(name[0])
        while start != -1:
            sub = body[start:start + length]
            if (len(sub) == length and sub != name and sub not in known_all
                    and re.match(r"^[%s]+$" % HAN, sub)
                    and sum(1 for a, b in zip(sub, name) if a != b) == 1
                    and not any(body.startswith(k, start) for k in known_all)):
                suspects.setdefault(sub, name)
            start = body.find(name[0], start + 1)
    for sub, name in list(suspects.items())[:5]:
        items.append(("WARN", "疑似错名", "全文", "正文出现「%s」，与已知专名「%s」只差一个字" % (sub, name)))
    # 第 1 章专项
    if n == 1:
        fc = cfg["first_chapter"]
        people = set(people_listed) | set(decl_people) | set(k for k, t in type_of.items() if t == "人物")
        places = set(decl_places) | set(k for k, t in type_of.items() if t == "地点")
        if card:
            places |= set(card_places(card))
        seen_people = sorted(x for x in people if name_in_text(x, alias_of.get(x), body))
        seen_places = sorted(x for x in places if name_in_text(x, alias_of.get(x), body))
        if len(seen_people) > fc["max_person_names"]:
            items.append(("FAIL", "首章人名过多", "全文", "出现 %d 个人名（%s），上限 %d 个" % (
                len(seen_people), "、".join(seen_people), fc["max_person_names"])))
        if len(seen_places) > fc["max_place_names"]:
            items.append(("FAIL", "首章地名过多", "全文", "出现 %d 个地名（%s），上限 %d 个" % (
                len(seen_places), "、".join(seen_places), fc["max_place_names"])))
        best = (0, None, None)
        total, begin = 0, None
        for para in prose:
            if has_dialogue(para["text"]):
                total, begin = 0, None
                continue
            if begin is None:
                begin = para["idx"]
            total += nchars(para["text"])
            if total > best[0]:
                best = (total, begin, para["idx"])
        if best[0] > fc["max_narration_run"]:
            items.append(("WARN", "首章连续叙述", "第%d至%d段" % (best[1], best[2]),
                          "连续 %d 字不含对白，检查是否大段背景设定或环境描写" % best[0]))
    return items


def write_check_report(ctx, n, items):
    lines = ["%s｜%s｜%s｜%s" % (level, kind, where, str(detail).replace("\n", " ")) for level, kind, where, detail in items]
    fails = sum(1 for item in items if item[0] == "FAIL")
    warns = sum(1 for item in items if item[0] == "WARN")
    lines.append("SUMMARY｜FAIL %d｜WARN %d" % (fails, warns))
    write_text(ctx.check_file(n), "\n".join(lines) + "\n")
    return fails, warns


def read_check_summary(ctx, n):
    path = ctx.check_file(n)
    if not path.exists():
        return 0, 0
    match = re.search(r"SUMMARY｜FAIL (\d+)｜WARN (\d+)", read_text(path))
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


# ---------------------------------------------------------------------------
# 各文件校验
# ---------------------------------------------------------------------------

def check_headings(text, headings, label):
    sections = split_sections(text)
    return ["%s 缺少二级标题「## %s」。" % (label, h) for h in headings if h not in sections]


def check_standing(ctx):
    errors = []
    caps = ctx.cfg["standing_caps"]
    total = 0
    for name in STANDING_FILES:
        path = ctx.book / "standing" / name
        if not path.exists():
            errors.append("缺少 standing/%s。" % name)
            continue
        text = read_text(path)
        count = nchars(text)
        total += count
        if PLACEHOLDER in text:
            errors.append("standing/%s 里还有「%s」没填。" % (name, PLACEHOLDER))
        cap = caps.get(name)
        if cap and count > cap:
            errors.append("standing/%s 有 %d 字，上限 %d 字。" % (name, count, cap))
    if total > STANDING_TOTAL_CAP:
        errors.append("常驻层合计 %d 字，上限 %d 字。" % (total, STANDING_TOTAL_CAP))
    return errors


def check_opening(ctx):
    errors = check_standing(ctx)
    for rel, headings, cap in (("outline/pitch.md", PITCH_HEADINGS, None),
                               ("outline/book.md", BOOK_HEADINGS, ctx.cfg["outline_caps"]["book"])):
        path = ctx.book / rel
        if not path.exists():
            errors.append("缺少 %s。" % rel)
            continue
        text = read_text(path)
        errors.extend(check_headings(text, headings, rel))
        if PLACEHOLDER in text:
            errors.append("%s 里还有「%s」没填。" % (rel, PLACEHOLDER))
        sections = split_sections(text)
        for head in headings:
            if head in sections and not sections[head].strip():
                errors.append("%s 的「## %s」下面是空的。" % (rel, head))
        if cap and nchars(text) > cap:
            errors.append("%s 有 %d 字，上限 %d 字。" % (rel, nchars(text), cap))
    return errors


def parse_vol_range(text):
    match = re.search(r"^[-*]\s*章节范围：\s*(\d+)\s*[-—–~至到]\s*(\d+)", text or "", re.M)
    if not match:
        return None
    return [int(match.group(1)), int(match.group(2))]


def volume_warnings(ctx, rng):
    lo, hi = ctx.cfg["book_plan"]["volume_chapters"]
    count = rng[1] - rng[0] + 1
    if count < lo or count > hi:
        return ["本卷共 %d 章，不在全书规划的每卷 %d 至 %d 章范围内，请确认是有意为之。" % (count, lo, hi)]
    return []


def check_volume(ctx, volume, expect_first):
    path = ctx.vol_file(volume)
    rel = ctx.rel(path)
    if not path.exists():
        return ["缺少 %s。" % rel], None
    text = read_text(path)
    errors = check_headings(text, VOL_HEADINGS, rel)
    if PLACEHOLDER in text:
        errors.append("%s 里还有「%s」没填。" % (rel, PLACEHOLDER))
    cap = ctx.cfg["outline_caps"]["volume"]
    if nchars(text) > cap:
        errors.append("%s 有 %d 字，上限 %d 字。" % (rel, nchars(text), cap))
    rng = parse_vol_range(text)
    if rng is None:
        errors.append("%s 缺少一行「- 章节范围：起-止」，例如「- 章节范围：1-50」。" % rel)
    else:
        if rng[1] < rng[0]:
            errors.append("%s 的章节范围 %d-%d 不合法。" % (rel, rng[0], rng[1]))
        if expect_first is not None and rng[0] != expect_first:
            errors.append("%s 的章节范围从第%d章开始，但本卷应从第%d章开始。" % (rel, rng[0], expect_first))
    return errors, rng


def check_brief(ctx, n):
    path = ctx.brief_file(n)
    rel = ctx.rel(path)
    if not path.exists():
        return ["缺少任务书 %s。" % rel]
    text = read_text(path)
    errors = []
    for head in BRIEF_HEADINGS:
        num, title = head.split(" ", 1)
        if not re.search(r"^##\s*%s\s*%s\s*$" % (num, re.escape(title)), text, re.M):
            errors.append("%s 缺少二级标题「## %s」。" % (rel, head))
    count = nchars(text)
    if count > ctx.cfg["brief_max"]:
        errors.append("%s 有 %d 字，上限 %d 字。" % (rel, count, ctx.cfg["brief_max"]))
    for line in text.splitlines():
        stripped = line.strip().lstrip("-*> ").strip()
        if stripped.startswith("【阻断】"):
            errors.append("任务书报告【阻断】，请停下问人：%s" % stripped)
    return errors


def parse_review(text):
    result = {"conclusions": {}, "issues": [], "errors": []}
    sections = split_sections(text)
    if "结论" not in sections:
        result["errors"].append("缺少「## 结论」。")
    else:
        for line in sections["结论"].splitlines():
            match = re.match(r"^[-*]\s*([^：:]+)：\s*(.+?)\s*$", line.strip())
            if match:
                result["conclusions"][match.group(1).strip()] = match.group(2).strip()
    if "问题" not in sections:
        result["errors"].append("缺少「## 问题」，没有问题时在它下面写「无」。")
        return result
    current = None
    for line in sections["问题"].splitlines():
        head = re.match(r"^###\s*(\d+)\s*[\[［【]\s*(阻断|一般)\s*[\]］】]\s*(.*?)\s*$", line.strip())
        if head:
            current = {"no": int(head.group(1)), "level": head.group(2), "category": head.group(3), "fields": {}}
            result["issues"].append(current)
            continue
        if line.strip().startswith("###"):
            result["errors"].append("问题标题格式不对，应为「### 序号 [阻断] 类别」或「### 序号 [一般] 类别」：%s" % line.strip())
            current = None
            continue
        if current is not None:
            match = re.match(r"^[-*]\s*(位置|原文|账本|依据|修法)：\s*(.*?)\s*$", line.strip())
            if match:
                current["fields"][match.group(1)] = match.group(2)
    return result


def quote_found(quote, body_norm):
    quote = norm(quote).strip("“”「」『』\"'")
    pieces = [p for p in re.split(r"…+|\.{3,}", quote) if len(p) >= 2]
    if not pieces:
        return False
    return all(piece in body_norm for piece in pieces)


def check_review(ctx, n):
    path = ctx.review_file(n)
    rel = ctx.rel(path)
    if not path.exists():
        return ["缺少审查报告 %s。" % rel], None
    review = parse_review(read_text(path))
    errors = ["%s：%s" % (rel, e) for e in review["errors"]]
    declared = 0
    for dim in REVIEW_DIMS:
        value = review["conclusions"].get(dim)
        if value is None:
            errors.append("%s 的「## 结论」缺少「- %s：」一行。" % (rel, dim))
            continue
        if value == "通过":
            continue
        match = re.match(r"^问题\s*(\d+)\s*个$", value)
        if not match:
            errors.append("%s：「%s」的结论只能写「通过」或「问题N个」，现在是「%s」。" % (rel, dim, value))
        else:
            declared += int(match.group(1))
    chapter_path = ctx.chapter_file(n)
    body = parse_chapter(read_text(chapter_path))["body_norm"] if chapter_path.exists() else ""
    for issue in review["issues"]:
        if issue["category"] not in REVIEW_DIMS:
            errors.append("%s：问题 %d 的类别「%s」不认识，只能是 %s。" % (rel, issue["no"], issue["category"], "、".join(REVIEW_DIMS)))
        if issue["category"] == "文风" and issue["level"] == "阻断":
            errors.append("%s：问题 %d 是文风类，文风类问题一律标 [一般]。" % (rel, issue["no"]))
        for key in ("位置", "原文", "修法"):
            if not issue["fields"].get(key):
                errors.append("%s：问题 %d 缺少「- %s：」。" % (rel, issue["no"], key))
        if not issue["fields"].get("账本") and not issue["fields"].get("依据"):
            errors.append("%s：问题 %d 缺少「- 账本：」（文风类问题写「- 依据：」）。" % (rel, issue["no"]))
        quote = issue["fields"].get("原文")
        if quote and body and not quote_found(quote, body):
            errors.append("%s：问题 %d 的「原文」在正文里找不到，必须引用正文原句：%s" % (rel, issue["no"], quote))
    if declared != len(review["issues"]):
        errors.append("%s：结论里合计写了 %d 个问题，「## 问题」下面实际列了 %d 个，两处要对上。" % (rel, declared, len(review["issues"])))
    return errors, review


def check_revise(ctx, n, review, force):
    path = ctx.revise_file(n)
    rel = ctx.rel(path)
    if not path.exists():
        return ["缺少改稿说明 %s。" % rel], []
    text = read_text(path)
    errors, warnings = [], []
    if "【需裁决】" in text and not force:
        for line in text.splitlines():
            if "【需裁决】" in line:
                errors.append("改稿员报告【需裁决】，请人决定后改好再执行 done，或用 done --force 接受现状：%s" % line.strip())
    if review:
        for issue in review["issues"]:
            if not re.search(r"审查\s*%d(?!\d)" % issue["no"], text):
                errors.append("%s 没有回应审查问题 %d，每个问题都要写一行「- 审查%d：已改｜……」。" % (rel, issue["no"], issue["no"]))
    return errors, warnings


def change_ratio(ctx, n):
    snap = ctx.draft_snapshot(n)
    final = ctx.chapter_file(n)
    if not snap.exists() or not final.exists():
        return 0.0
    a = chapter_body_text(parse_chapter(read_text(snap)))
    b = chapter_body_text(parse_chapter(read_text(final)))
    if not a and not b:
        return 0.0
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return round(1.0 - matcher.ratio(), 3)


def check_report(ctx, index):
    path = ctx.report_file(index)
    rel = ctx.rel(path)
    if not path.exists():
        return ["缺少批报告 %s。" % rel]
    text = read_text(path)
    errors = check_headings(text, REPORT_HEADINGS, rel)
    cap = ctx.cfg.get("report_max", 800)
    if nchars(text) > cap:
        errors.append("%s 有 %d 字，上限 %d 字。" % (rel, nchars(text), cap))
    return errors


def parse_gate(text):
    rows = {}
    for line in (text or "").splitlines():
        match = re.match(r"^[-*]\s*(\d)\s*([^：:]+)：\s*(通过|不通过|待判)\s*(?:｜\s*(.*))?$", line.strip())
        if match:
            rows[int(match.group(1))] = (match.group(2).strip(), match.group(3), (match.group(4) or "").strip())
    return rows


def check_gate(ctx, force):
    errors = []
    for what in ("title", "blurb", "ch1"):
        path = ctx.book / "reviews" / ("coldread-%s.md" % what)
        if not path.exists() or not read_text(path).strip():
            errors.append("缺少冷读结果 %s。" % ctx.rel(path))
    path = ctx.gate_file()
    if not path.exists():
        errors.append("缺少 %s。" % ctx.rel(path))
        return errors
    rows = parse_gate(read_text(path))
    for i, name in enumerate(GATE_ITEMS, 1):
        row = rows.get(i)
        if row is None:
            errors.append("reviews/opening-gate.md 缺少第 %d 项「- %d %s：通过｜依据」。" % (i, i, name))
            continue
        if row[0] != name:
            errors.append("reviews/opening-gate.md 第 %d 项的名称应为「%s」，现在是「%s」。" % (i, name, row[0]))
        if row[1] != "通过" and not force:
            errors.append("开书闸门第 %d 项「%s」是「%s」：%s。全部通过才能记账，或用 done --force 放行。" % (i, name, row[1], row[2] or "未写依据"))
        if row[1] == "通过" and not row[2]:
            errors.append("开书闸门第 %d 项「%s」写了通过但没有依据，请在「｜」后补一句依据。" % (i, name))
    return errors


def write_gate_draft(ctx, check_items):
    path = ctx.gate_file()
    existing = parse_gate(read_text(path)) if path.exists() else {}
    name_fail = [i for i in check_items if i[0] == "FAIL" and i[1] in ("首章人名过多", "首章地名过多")]
    narr = [i for i in check_items if i[1] == "首章连续叙述"]
    fc = ctx.cfg["first_chapter"]
    auto = {}
    if name_fail:
        auto[6] = ("不通过", "脚本检查：" + "；".join(i[3] for i in name_fail))
    else:
        auto[6] = ("通过", "脚本检查：人名不超过 %d 个，地名不超过 %d 个" % (fc["max_person_names"], fc["max_place_names"]))
    if narr:
        auto[7] = ("待判", "脚本提示：%s%s，请判断是否背景设定或环境描写" % (narr[0][2], narr[0][3]))
    else:
        auto[7] = ("通过", "脚本检查：没有超过 %d 字的连续无对白叙述" % fc["max_narration_run"])
    lines = ["# 开书闸门", "",
             "九项全部「通过」才能给第 1 章记账。每行格式：- 序号 名称：通过｜依据。第 6、7 项由脚本预填，其余请对照冷读结果判定。", ""]
    for i, name in enumerate(GATE_ITEMS, 1):
        if i in auto and not (i == 7 and existing.get(7, ("", "", ""))[1] in ("通过", "不通过") and auto[7][0] == "待判"):
            verdict, basis = auto[i]
        elif i in existing:
            verdict, basis = existing[i][1], existing[i][2]
        else:
            verdict, basis = "待判", ""
        lines.append("- %d %s：%s｜%s" % (i, name, verdict, basis))
    write_text(path, "\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# 账本补丁
# ---------------------------------------------------------------------------

def next_id(rows, prefix):
    best = 0
    for row in rows:
        match = re.match(r"^%s(\d+)$" % prefix, str(row.get("id", "")))
        if match:
            best = max(best, int(match.group(1)))
    return "%s%04d" % (prefix, best + 1)


def find_by_id(rows, rid):
    for row in rows:
        if row.get("id") == rid:
            return row
    return None


def validate_patch(patch, ledger, cfg, n, body_norm, force=False):
    errors = []
    if not isinstance(patch, dict):
        return ["补丁必须是一个 JSON 对象。"]

    def as_list(key):
        value = patch.get(key, [])
        if value is None:
            return []
        if not isinstance(value, list):
            errors.append("「%s」必须是数组。" % key)
            return []
        return value

    if patch.get("chapter") != n:
        errors.append("「chapter」是 %r，必须等于当前章号 %d。" % (patch.get("chapter"), n))
    if str(n) in ledger.get("chapters", {}):
        errors.append("第%d章已经记过账，不能重复记。" % n)
    summary = patch.get("summary")
    if not isinstance(summary, str) or not (60 <= nchars(summary) <= 200):
        errors.append("「summary」长度要在 60 至 200 字之间，现在是 %d 字。" % nchars(summary if isinstance(summary, str) else ""))
    timeline = patch.get("timeline")
    if not isinstance(timeline, dict) or not str(timeline.get("anchor", "")).strip():
        errors.append("「timeline.anchor」不能为空。")
    emotion = patch.get("emotion")
    if not isinstance(emotion, dict) or not str(emotion.get("type", "")).strip() \
            or emotion.get("intensity") not in (1, 2, 3, 4, 5) or isinstance(emotion.get("intensity"), bool):
        errors.append("「emotion」要有 type，intensity 是 1 至 5 的整数。")
    if patch.get("strand") not in STRANDS:
        errors.append("「strand」只能是 %s。" % "、".join(STRANDS))
    # 专名
    name_type = {}
    for row in ledger.get("names", []):
        name_type[row["name"]] = row.get("type")
    for i, row in enumerate(as_list("names_new")):
        if not isinstance(row, dict) or not str(row.get("name", "")).strip():
            errors.append("names_new[%d] 缺少 name。" % i)
            continue
        if row.get("type") not in NAME_TYPES:
            errors.append("names_new[%d]（%s）的 type 只能是 %s。" % (i, row.get("name"), "、".join(NAME_TYPES)))
        if not isinstance(row.get("aliases", []), list):
            errors.append("names_new[%d]（%s）的 aliases 必须是数组。" % (i, row.get("name")))
        name_type.setdefault(row["name"], row.get("type"))
    # 人物
    for i, row in enumerate(as_list("characters")):
        if not isinstance(row, dict) or not str(row.get("name", "")).strip():
            errors.append("characters[%d] 缺少 name。" % i)
            continue
        name = row["name"]
        if name not in name_type:
            errors.append("characters[%d]：「%s」不在专名表里，新人物要先写进 names_new。" % (i, name))
        elif name_type[name] != "人物":
            errors.append("characters[%d]：「%s」在专名表里的类型是「%s」，不是人物。" % (i, name, name_type[name]))
        if name not in ledger.get("characters", {}) and not str(row.get("fixed_card", "")).strip():
            errors.append("characters[%d]：「%s」是新角色，必须给 fixed_card。" % (i, name))
        state = row.get("state")
        if not isinstance(state, dict):
            errors.append("characters[%d]：「%s」缺少 state。" % (i, name))
        else:
            missing = [k for k in STATE_KEYS if k not in state]
            if missing:
                errors.append("characters[%d]：「%s」的 state 缺少键：%s。七个键都要有。" % (i, name, "、".join(missing)))
        if not isinstance(row.get("log", ""), str):
            errors.append("characters[%d]：「%s」的 log 必须是字符串。" % (i, name))
    # 事实
    for i, row in enumerate(as_list("facts")):
        if not isinstance(row, dict):
            errors.append("facts[%d] 必须是对象。" % i)
            continue
        if not str(row.get("subject", "")).strip() or not str(row.get("fact", "")).strip():
            errors.append("facts[%d] 的 subject 和 fact 都不能为空。" % i)
        quote = norm(str(row.get("quote", "")))
        if not quote:
            errors.append("facts[%d] 缺少 quote，每条事实都要附本章正文里的原文片段。" % i)
        elif len(quote) > 40:
            errors.append("facts[%d] 的 quote 有 %d 字，不超过 40 字。" % (i, len(quote)))
        elif quote not in body_norm:
            errors.append("facts[%d] 的 quote 在本章正文里找不到，必须一字不差地摘自正文：%s" % (i, row.get("quote")))
    for fid in as_list("facts_void"):
        if find_by_id(ledger.get("facts", []), fid) is None:
            errors.append("facts_void 里的编号 %s 不存在。" % fid)
    # 未了事项
    for i, row in enumerate(as_list("threads_new")):
        if not isinstance(row, dict) or row.get("type") not in THREAD_TYPES:
            errors.append("threads_new[%d] 的 type 只能是 %s。" % (i, "、".join(THREAD_TYPES)))
        elif not str(row.get("content", "")).strip():
            errors.append("threads_new[%d] 缺少 content。" % i)
    for tid in as_list("threads_closed"):
        row = find_by_id(ledger.get("threads", []), tid)
        if row is None:
            errors.append("threads_closed 里的编号 %s 不存在。" % tid)
        elif row.get("status") != "未了":
            errors.append("未了事项 %s 已经了结，不能再了结一次。" % tid)
    # 伏笔
    for i, row in enumerate(as_list("foreshadow_new")):
        if not isinstance(row, dict):
            errors.append("foreshadow_new[%d] 必须是对象。" % i)
            continue
        if row.get("type") not in FS_TYPES:
            errors.append("foreshadow_new[%d] 的 type 只能是 %s。" % (i, "、".join(FS_TYPES)))
        if row.get("level") not in FS_LEVELS:
            errors.append("foreshadow_new[%d] 的 level 只能是 %s。" % (i, "、".join(FS_LEVELS)))
        if not str(row.get("content", "")).strip():
            errors.append("foreshadow_new[%d] 缺少 content。" % i)
        payoff = row.get("payoff_chapter")
        if not isinstance(payoff, int) or isinstance(payoff, bool) or payoff <= n:
            errors.append("foreshadow_new[%d] 的 payoff_chapter 必须是大于本章号 %d 的整数。没有拟回收章不许埋。" % (i, n))
        if row.get("type") == "情绪":
            if not str(row.get("carrier", "")).strip() or not str(row.get("emotion", "")).strip():
                errors.append("foreshadow_new[%d] 是情绪伏笔，carrier 和 emotion 必填。" % i)
    touched = {}
    for i, row in enumerate(as_list("foreshadow_touch")):
        if not isinstance(row, dict) or row.get("action") not in ("养", "收"):
            errors.append("foreshadow_touch[%d] 的 action 只能是「养」或「收」。" % i)
            continue
        target = find_by_id(ledger.get("foreshadow", []), row.get("id"))
        if target is None:
            errors.append("foreshadow_touch[%d] 的编号 %s 不存在。" % (i, row.get("id")))
            continue
        if target.get("status") in ("已回收", "作废"):
            errors.append("伏笔 %s 的状态是「%s」，不能再%s。" % (row.get("id"), target.get("status"), row["action"]))
            continue
        if row["action"] == "养":
            touched[row["id"]] = touched.get(row["id"], 0) + 1
        else:
            have = len(target.get("touches", [])) + touched.get(row["id"], 0)
            need = cfg["foreshadow_min_touches"].get(target.get("level"), 1)
            if have < need and not force:
                errors.append("伏笔 %s 蓄力不足：%s伏笔至少要「养」%d 次才能收，现在只有 %d 次。确实要收请用 done --force。" % (
                    row["id"], target.get("level"), need, have))
    # 信息差
    for i, row in enumerate(as_list("secrets_new")):
        if not isinstance(row, dict):
            errors.append("secrets_new[%d] 必须是对象。" % i)
            continue
        if row.get("archetype") not in ARCHETYPES:
            errors.append("secrets_new[%d] 的 archetype 必须是 16 种原型之一或「其他」，现在是「%s」。" % (i, row.get("archetype")))
        if not str(row.get("truth", "")).strip():
            errors.append("secrets_new[%d] 缺少 truth。" % i)
        if not str(row.get("why_unspoken", "")).strip():
            errors.append("secrets_new[%d] 的 why_unspoken 不能为空，说不清为什么说不破的信息差不许用。" % i)
        if not isinstance(row.get("knowers", []), list) or not isinstance(row.get("deceived", []), list):
            errors.append("secrets_new[%d] 的 knowers 和 deceived 必须是数组。" % i)
    for i, row in enumerate(as_list("secrets_update")):
        if not isinstance(row, dict) or find_by_id(ledger.get("secrets", []), row.get("id")) is None:
            errors.append("secrets_update[%d] 的编号 %s 不存在。" % (i, row.get("id") if isinstance(row, dict) else row))
        elif row.get("status") and row["status"] not in SECRET_STATUS:
            errors.append("secrets_update[%d] 的 status 只能是 %s。" % (i, "、".join(SECRET_STATUS)))
    for key in ("tropes_used", "undeclared", "seeds_new"):
        for i, value in enumerate(as_list(key)):
            if not isinstance(value, str):
                errors.append("%s[%d] 必须是字符串。" % (key, i))
    return errors


def apply_patch(ctx, patch, ledger, n, stats):
    """把已校验的补丁写进账本（原地修改 ledger）。"""
    for row in patch.get("names_new") or []:
        existing = None
        for old in ledger["names"]:
            if old["name"] == row["name"]:
                existing = old
                break
        if existing:
            for alias in row.get("aliases") or []:
                if alias not in existing.setdefault("aliases", []):
                    existing["aliases"].append(alias)
        else:
            ledger["names"].append({"name": row["name"], "type": row["type"],
                                    "aliases": list(row.get("aliases") or []),
                                    "note": row.get("note", ""), "first_chapter": n})
    for row in patch.get("characters") or []:
        entry = ledger["characters"].setdefault(row["name"], {"fixed_card": "", "state": {}, "state_chapter": n, "log": []})
        if str(row.get("fixed_card", "")).strip():
            entry["fixed_card"] = row["fixed_card"].strip()
        entry["state"] = dict((k, row["state"].get(k, "")) for k in STATE_KEYS)
        entry["state_chapter"] = n
        if str(row.get("log", "")).strip():
            entry.setdefault("log", []).append({"chapter": n, "text": row["log"].strip()})
    for row in patch.get("facts") or []:
        ledger["facts"].append({"id": next_id(ledger["facts"], "F"), "chapter": n, "subject": row["subject"].strip(),
                                "fact": row["fact"].strip(), "quote": row["quote"].strip(), "status": "有效"})
    for fid in patch.get("facts_void") or []:
        row = find_by_id(ledger["facts"], fid)
        row["status"] = "作废"
        row["void_chapter"] = n
    for row in patch.get("threads_new") or []:
        ledger["threads"].append({"id": next_id(ledger["threads"], "T"), "chapter": n, "type": row["type"],
                                  "content": row["content"].strip(), "status": "未了", "closed_chapter": None})
    for tid in patch.get("threads_closed") or []:
        row = find_by_id(ledger["threads"], tid)
        row["status"] = "已了"
        row["closed_chapter"] = n
    for row in patch.get("foreshadow_new") or []:
        ledger["foreshadow"].append({
            "id": next_id(ledger["foreshadow"], "P"), "type": row["type"], "level": row["level"],
            "content": row["content"].strip(), "carrier": row.get("carrier", ""), "emotion": row.get("emotion", ""),
            "planted_chapter": n, "payoff_chapter": row["payoff_chapter"], "touches": [],
            "status": "已埋", "closed_chapter": None})
    for row in patch.get("foreshadow_touch") or []:
        target = find_by_id(ledger["foreshadow"], row["id"])
        if row["action"] == "养":
            target.setdefault("touches", []).append({"chapter": n, "note": row.get("note", "")})
            target["status"] = "蓄力中"
        else:
            target["status"] = "已回收"
            target["closed_chapter"] = n
            target["closed_note"] = row.get("note", "")
    for row in patch.get("secrets_new") or []:
        ledger["secrets"].append({
            "id": next_id(ledger["secrets"], "S"), "archetype": row["archetype"], "truth": row["truth"].strip(),
            "knowers": list(row.get("knowers") or []), "deceived": list(row.get("deceived") or []),
            "reader_knows": bool(row.get("reader_knows", False)), "why_unspoken": row["why_unspoken"].strip(),
            "reveal_chapter": row.get("reveal_chapter"), "status": "保密中", "chapter": n, "notes": []})
    for row in patch.get("secrets_update") or []:
        target = find_by_id(ledger["secrets"], row["id"])
        for knower in row.get("add_knowers") or []:
            if knower not in target.setdefault("knowers", []):
                target["knowers"].append(knower)
        if row.get("status"):
            target["status"] = row["status"]
        if str(row.get("note", "")).strip():
            target.setdefault("notes", []).append({"chapter": n, "text": row["note"].strip()})
    for trope in patch.get("tropes_used") or []:
        if trope.strip():
            ledger["tropes_used"].append({"chapter": n, "trope": trope.strip()})
    tl = patch["timeline"]
    ledger["timeline"].append({"chapter": n, "anchor": str(tl.get("anchor", "")).strip(),
                               "delta": str(tl.get("delta", "")).strip(), "countdown": str(tl.get("countdown", "")).strip()})
    entry = {"summary": patch["summary"].strip(), "emotion": {"type": patch["emotion"]["type"], "intensity": patch["emotion"]["intensity"]},
             "strand": patch["strand"], "undeclared": len(patch.get("undeclared") or []),
             "undeclared_list": list(patch.get("undeclared") or [])}
    entry.update(stats)
    ledger["chapters"][str(n)] = entry


def append_seeds(ctx, n, seeds):
    seeds = [s.strip() for s in seeds if s and s.strip()]
    if not seeds:
        return
    path = ctx.book / "ledger" / "seeds.md"
    text = read_text(path) if path.exists() else "# 种子库\n"
    added = []
    for seed in seeds:
        if seed not in text and seed not in added:
            added.append(seed)
    if added:
        if not text.endswith("\n"):
            text += "\n"
        text += "".join("- （第%d章）%s\n" % (n, seed) for seed in added)
        write_text(path, text)


# ---------------------------------------------------------------------------
# 视图渲染
# ---------------------------------------------------------------------------

def cell(value):
    return str(value if value is not None else "").replace("|", "｜").replace("\n", " ")


def md_table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(cell(v) for v in row) + " |")
    if not rows:
        lines.append("| " + " | ".join("" for _ in headers) + " |")
    return "\n".join(lines) + "\n"


def last_chapter(ledger):
    nums = [int(k) for k in ledger.get("chapters", {})]
    return max(nums) if nums else 0


def fs_urgency(row, current, cfg):
    payoff = row.get("payoff_chapter") or 1
    weight = cfg["foreshadow_weights"].get(row.get("level"), 1)
    ratio = float(current) / float(payoff) if payoff else 0.0
    urgency = round(ratio * weight, 2)
    if row.get("status") in ("已回收", "作废"):
        flag = "—"
    elif current > payoff:
        flag = "超期"
    elif ratio >= 0.8:
        flag = "临近"
    else:
        flag = "正常"
    return urgency, flag


def view_names(ledger, rows=None):
    rows = ledger["names"] if rows is None else rows
    return md_table(["标准名", "类型", "别名", "首次出现章", "备注"],
                    [[r["name"], r.get("type", ""), "、".join(r.get("aliases") or []), r.get("first_chapter", ""), r.get("note", "")] for r in rows])


def view_character(name, entry, with_log=True):
    lines = ["# %s" % name, "", "## 固定卡", "", entry.get("fixed_card", "") or "（无）", "",
             "## 当前状态（截至第%s章）" % entry.get("state_chapter", "?"), ""]
    for key in STATE_KEYS:
        lines.append("- %s：%s" % (key, entry.get("state", {}).get(key, "")))
    if with_log:
        lines += ["", "## 变更日志", ""]
        for item in entry.get("log", []):
            lines.append("- 第%s章：%s" % (item.get("chapter"), item.get("text")))
        if not entry.get("log"):
            lines.append("（无）")
    return "\n".join(lines) + "\n"


def view_facts(rows):
    return md_table(["编号", "章", "主体", "事实", "原文短引", "状态"],
                    [[r["id"], r["chapter"], r["subject"], r["fact"], r["quote"], r["status"]] for r in rows])


def view_timeline(rows):
    return md_table(["章", "时间锚点", "与上章时间差", "倒计时"],
                    [[r["chapter"], r["anchor"], r.get("delta", ""), r.get("countdown", "")] for r in rows])


def thread_flag(row, current, cfg):
    if row.get("status") != "未了":
        return ""
    if row.get("type") == "压抑" and current - row.get("chapter", current) > cfg["suppress_max_chapters"]:
        return "超期"
    return ""


def view_threads(rows, current, cfg):
    return md_table(["编号", "产生章", "类型", "内容", "状态", "了结章", "标记"],
                    [[r["id"], r["chapter"], r["type"], r["content"], r["status"], r.get("closed_chapter") or "",
                      thread_flag(r, current, cfg)] for r in rows])


def view_foreshadow(rows, current, cfg):
    table = []
    for r in rows:
        urgency, flag = fs_urgency(r, current, cfg)
        touches = "；".join("第%s章 %s" % (t.get("chapter"), t.get("note", "")) for t in r.get("touches", []))
        table.append([r["id"], r["type"], r["level"], r["content"], r.get("carrier", ""), r.get("emotion", ""),
                      r["planted_chapter"], r["payoff_chapter"], "%d 次%s" % (len(r.get("touches", [])), ("：" + touches) if touches else ""),
                      r["status"], urgency, flag])
    return md_table(["编号", "类型", "层级", "内容", "载体", "目标情绪", "埋设章", "拟回收章", "蓄力记录", "状态", "紧急度", "标记"], table)


def view_secrets(rows):
    table = []
    for r in rows:
        deceived = "；".join("%s以为%s" % (d.get("who", ""), d.get("believes", "")) if isinstance(d, dict) else str(d)
                            for d in r.get("deceived", []))
        table.append([r["id"], r["archetype"], r["truth"], "、".join(r.get("knowers", [])), deceived,
                      "是" if r.get("reader_knows") else "否", r["why_unspoken"], r.get("reveal_chapter") or "", r["status"]])
    return md_table(["编号", "原型", "真相", "知情者", "被蒙者及其误信", "读者知情", "为什么说不破", "拟揭晓章", "状态"], table)


def view_summaries(ledger, first=None, last=None):
    lines = []
    for n in sorted(int(k) for k in ledger["chapters"]):
        if first is not None and n < first:
            continue
        if last is not None and n > last:
            continue
        entry = ledger["chapters"][str(n)]
        lines.append("- 第%d章 %s：%s" % (n, entry.get("title", ""), entry.get("summary", "")))
    return ("\n".join(lines) + "\n") if lines else "（暂无）\n"


def strand_findings(ledger, cfg, upto=None):
    findings = []
    nums = sorted(int(k) for k in ledger["chapters"])
    if upto is not None:
        nums = [n for n in nums if n <= upto]
    if not nums:
        return findings
    limits = cfg["strand_limits"]
    run = 0
    last_seen = {"感情线": None, "世界观": None}
    for n in nums:
        strand = ledger["chapters"][str(n)].get("strand")
        if strand == "主线":
            run += 1
            if run == limits["主线连续"] + 1:
                findings.append("主线已连续 %d 章（到第%d章），超过上限 %d 章。" % (run, n, limits["主线连续"]))
        else:
            run = 0
        if strand in last_seen:
            last_seen[strand] = n
    current = nums[-1]
    for strand, key in (("感情线", "感情线断档"), ("世界观", "世界观断档")):
        since = last_seen[strand]
        gap = current - since if since is not None else current - nums[0] + 1
        if gap > limits[key]:
            findings.append("%s已断档 %d 章，超过上限 %d 章。" % (strand, gap, limits[key]))
    return findings


def batch_findings(ledger, cfg, first, last):
    findings = []
    nums = [n for n in range(first, last + 1) if str(n) in ledger["chapters"]]
    chapters = ledger["chapters"]
    # 情绪
    streak = []
    for n in nums:
        etype = chapters[str(n)]["emotion"]["type"]
        if streak and streak[-1][1] == etype:
            streak.append((n, etype))
        else:
            streak = [(n, etype)]
        if len(streak) == 3:
            findings.append("第%d至%d章连续 3 章都是「%s」，同类型情绪连用要预警。" % (streak[0][0], n, etype))
    if nums:
        peak = max(chapters[str(n)]["emotion"]["intensity"] for n in nums)
        if peak < 4:
            findings.append("本批情绪强度最高只有 %d，没有一章到 4。" % peak)
        for n in nums:
            if chapters[str(n)]["emotion"]["intensity"] == 5 and str(n + 1) in chapters \
                    and chapters[str(n + 1)]["emotion"]["intensity"] >= 4:
                findings.append("第%d章强度 5，第%d章没有缓冲（强度 %d）。" % (n, n + 1, chapters[str(n + 1)]["emotion"]["intensity"]))
    findings.extend(strand_findings(ledger, cfg, upto=last))
    current = max(nums) if nums else last
    for row in ledger["foreshadow"]:
        urgency, flag = fs_urgency(row, current, cfg)
        if flag == "超期":
            findings.append("伏笔 %s「%s」已超期（拟第%s章收），必须进入下一批章纲。" % (row["id"], row["content"], row["payoff_chapter"]))
        elif flag == "临近":
            findings.append("伏笔 %s「%s」临近回收（拟第%s章收）。" % (row["id"], row["content"], row["payoff_chapter"]))
    active = [r for r in ledger["foreshadow"] if r.get("status") in ("已埋", "蓄力中")]
    if len(active) > cfg["max_active_foreshadow"]:
        findings.append("同时推进的伏笔有 %d 条，超过上限 %d 条。" % (len(active), cfg["max_active_foreshadow"]))
    for row in ledger["threads"]:
        if thread_flag(row, current, cfg) == "超期":
            findings.append("压抑 %s「%s」从第%s章拖到现在还没释放，超过 %d 章。" % (row["id"], row["content"], row["chapter"], cfg["suppress_max_chapters"]))
    seen = {}
    for row in ledger["tropes_used"]:
        prev = seen.get(row["trope"])
        if prev is not None and row["chapter"] - prev <= cfg["trope_cooldown"] and first <= row["chapter"] <= last and row["chapter"] != prev:
            findings.append("桥段「%s」在第%d章和第%d章重复，间隔不足 %d 章。" % (row["trope"], prev, row["chapter"], cfg["trope_cooldown"]))
        seen[row["trope"]] = row["chapter"]
    return findings


def stats_table(ledger, first, last):
    rows = []
    for n in range(first, last + 1):
        entry = ledger["chapters"].get(str(n))
        if not entry:
            continue
        rows.append([n, entry.get("title", ""), entry.get("chars", ""), entry["emotion"]["type"], entry["emotion"]["intensity"],
                     entry.get("strand", ""), entry.get("blockers", 0), entry.get("issues", 0), entry.get("undeclared", 0),
                     entry.get("check_fail", 0), entry.get("check_warn", 0), entry.get("change_ratio", 0.0)])
    return md_table(["章", "章名", "字数", "情绪", "强度", "线", "阻断问题", "审查问题", "未申报发明", "初稿脚本FAIL", "定稿脚本WARN", "改动比例"], rows)


def batch_stats_text(ledger, cfg, first, last):
    text = "### 各章统计（第%d至%d章）\n\n" % (first, last) + stats_table(ledger, first, last)
    nums = [n for n in range(first, last + 1) if str(n) in ledger["chapters"]]
    total = lambda key: sum(ledger["chapters"][str(n)].get(key, 0) for n in nums)  # noqa: E731
    text += "\n合计：阻断问题 %d，未申报发明 %d，初稿脚本 FAIL %d。\n" % (total("blockers"), total("undeclared"), total("check_fail"))
    undeclared = []
    for n in nums:
        for item in ledger["chapters"][str(n)].get("undeclared_list", []):
            undeclared.append("- 第%d章：%s" % (n, item))
    if undeclared:
        text += "\n### 未申报发明明细\n\n" + "\n".join(undeclared) + "\n"
    findings = batch_findings(ledger, cfg, first, last)
    text += "\n### 脚本发现\n\n" + ("\n".join("- " + f for f in findings) if findings else "- 无") + "\n"
    return text


def view_dashboard(ledger, cfg):
    current = last_chapter(ledger)
    lines = ["# 总览", "", VIEW_HEADER, "已记账到第 %d 章。" % current, "", "## 情绪曲线", ""]
    rows = []
    for n in sorted(int(k) for k in ledger["chapters"]):
        entry = ledger["chapters"][str(n)]
        rows.append([n, entry["emotion"]["type"], entry["emotion"]["intensity"], "█" * int(entry["emotion"]["intensity"]), entry.get("strand", "")])
    lines.append(md_table(["章", "情绪", "强度", "曲线", "线"], rows))
    lines += ["## 三股线", ""]
    findings = strand_findings(ledger, cfg)
    lines.append("\n".join("- " + f for f in findings) if findings else "- 未触发红线")
    lines += ["", "## 伏笔紧急度", "", view_foreshadow([r for r in ledger["foreshadow"] if r["status"] in ("已埋", "蓄力中")], current, cfg)]
    lines += ["## 未了事项", "", view_threads([r for r in ledger["threads"] if r["status"] == "未了"], current, cfg)]
    lines += ["## 各章统计", "", stats_table(ledger, 1, current) if current else "（暂无）\n"]
    return "\n".join(lines)


def render_views(ctx, ledger=None):
    if ledger is None:
        ledger = ctx.load_ledger()
    cfg = ctx.cfg
    base = ctx.book / "ledger"
    current = last_chapter(ledger)
    write_text(base / "names.md", "# 专名表\n\n" + VIEW_HEADER + "\n" + view_names(ledger))
    write_text(base / "facts.md", "# 事实账本\n\n" + VIEW_HEADER + "\n" + view_facts(ledger["facts"]))
    write_text(base / "timeline.md", "# 时间线\n\n" + VIEW_HEADER + "\n" + view_timeline(ledger["timeline"]))
    write_text(base / "threads.md", "# 未了事项\n\n" + VIEW_HEADER + "\n" + view_threads(ledger["threads"], current, cfg))
    write_text(base / "foreshadow.md", "# 伏笔台账\n\n" + VIEW_HEADER + "\n紧急度 = 当前章号 ÷ 拟回收章号 × 层级权重。当前章号：%d。\n\n" % current
               + view_foreshadow(ledger["foreshadow"], current, cfg))
    write_text(base / "secrets.md", "# 信息差台账\n\n" + VIEW_HEADER + "\n" + view_secrets(ledger["secrets"]))
    write_text(base / "summaries.md", "# 章摘要\n\n" + VIEW_HEADER + "\n" + view_summaries(ledger))
    write_text(base / "dashboard.md", view_dashboard(ledger, cfg))
    for name, entry in ledger["characters"].items():
        write_text(base / "characters" / (safe_filename(name) + ".md"), VIEW_HEADER + "\n" + view_character(name, entry))
    seeds = base / "seeds.md"
    if not seeds.exists():
        write_text(seeds, "# 种子库\n\n人和脚本都可以往下追加，一行一条。\n\n## 情绪碎片\n\n## 故事种子\n\n## 钩子\n")


def check_ledger(ctx):
    errors = []
    path = ctx.book / "ledger" / "ledger.json"
    if not path.exists():
        return ["缺少 ledger/ledger.json。"]
    try:
        ledger = read_json(path)
    except ValueError as error:
        return ["ledger/ledger.json 不是合法的 JSON：%s" % error]
    for key, kind in (("names", list), ("characters", dict), ("facts", list), ("timeline", list), ("threads", list),
                      ("foreshadow", list), ("secrets", list), ("tropes_used", list), ("chapters", dict)):
        if not isinstance(ledger.get(key), kind):
            errors.append("ledger.json 的「%s」缺失或类型不对。" % key)
    if errors:
        return errors
    for key in ("facts", "threads", "foreshadow", "secrets"):
        ids = [r.get("id") for r in ledger[key]]
        if len(ids) != len(set(ids)):
            errors.append("ledger.json 的「%s」里有重复编号。" % key)
    names = dict((r.get("name"), r.get("type")) for r in ledger["names"])
    if len(names) != len(ledger["names"]):
        errors.append("专名表里有重复的标准名。")
    for name, entry in ledger["characters"].items():
        if names.get(name) != "人物":
            errors.append("人物「%s」不在专名表里，或类型不是人物。" % name)
        log = entry.get("log", [])
        if log and entry.get("state_chapter") is not None and log[-1].get("chapter", 0) > entry["state_chapter"]:
            errors.append("人物「%s」的当前状态停在第%s章，但变更日志已到第%s章。" % (name, entry["state_chapter"], log[-1].get("chapter")))
    nums = sorted(int(k) for k in ledger["chapters"])
    if nums and nums != list(range(nums[0], nums[-1] + 1)):
        errors.append("已记账的章号不连续：%s。" % nums)
    tl = [r.get("chapter") for r in ledger["timeline"]]
    if tl != sorted(tl):
        errors.append("时间线的章号不是递增的。")
    return errors


# ---------------------------------------------------------------------------
# 提示词包
# ---------------------------------------------------------------------------

FMT_OUTPUT_RULE = "能写文件就把结果写到上面的产出路径；不能写文件（聊天窗口）就只输出文件内容本身，不加任何解释、不加代码围栏。"

FMT_VOL = """卷纲必须有这七个二级标题：## 卷目标、## 反派层级、## 节拍表、## 时间线、## 情绪曲线、## 伏笔规划、## 信息差规划。
另外必须有单独一行（脚本靠它读出本卷起止章号）：
- 章节范围：%(first)d-N
全文不超过 %(cap)d 字，不能留「（待填）」。本卷章数建议在 %(vlo)d 至 %(vhi)d 章之间。"""

FMT_CARD = """每章一张卡。键和值之间用全角冒号「：」，并列项用顿号「、」，同一行内分栏用全角竖线「｜」，同一行内多项用全角分号「；」。示例：

## 第0001章 章名
- 单元：杂役院克扣案｜1/4
- 目标：主角本章要办成的事
- 阻力：谁或什么挡着
- 时间：入门第三日清晨｜距上章一夜
- 地点：外门杂役院、后山药田
- 人物：林渊、赵管事（新）
- 物品：旧护腕
- 开场：赵管事当众说「你这个月的灵石，没了」，林渊明知账目被改却拿不出凭据
- 升级：赵管事拿出按了手印的假账，围观的杂役开始起哄
- 升级：执事路过，赵管事反咬林渊偷盗
- 信息翻转：账本上的手印是左手，林渊是右手残过的人｜筹码：开场时他用左手接过空钱袋
- 关系翻转：上风从赵管事转到林渊｜筹码：执事认得那本账的纸是内门的纸
- 代价翻转：灵石拿回来了，赵管事背后的人记住了他｜筹码：赵管事临走时看了一眼药田方向
- 结尾：林渊回屋，发现床板下的旧护腕不见了
- 爽点：主｜反杀｜当众戳穿假账；小｜信息差｜读者先于赵管事知道手印不对；小｜被认可｜执事多看了他一眼
- 爆点：无
- 情绪：先憋后爽｜4
- 线：主线
- 伏笔：埋 新｜情绪｜支线｜师姐的旧护腕｜拟第30章收；养 P0001
- 桥段：无
- 钩子：离奇消失｜谁拿走了护腕
- 禁区：不得揭示师姐的真实身份

硬规则（脚本会逐条校验）：
1. 21 个键都要出现。「升级」正好 2 次，「禁区」1 次以上，其余各 1 次。「物品」「伏笔」「桥段」可以写「无」。
2. 「单元」的格式是「单元名｜x/y」，y 在 %(ulo)d 至 %(uhi)d 之间，x 在 1 到 y 之间；x 大于 1 时上一章应是同一单元的第 x−1 章。
3. 「信息翻转」「关系翻转」「代价翻转」三行都要有「｜筹码：」一栏且不为空，写明由前文哪一处触发。
4. 「爽点」用分号分成正好 3 项，第一项以「主｜」开头，后两项以「小｜」开头，每项是「主或小｜类型｜内容」。
5. 「爆点」只能是 无、小爆点、大爆点。每 %(small)d 章至少有一章不是「无」；每 %(big)d 章至少有一个「大爆点」。
6. 「情绪」第二栏是 1 至 5 的整数。
7. 「线」只能是 主线、感情线、世界观。
8. 「人物」里的名字要么已在专名表里，要么带「（新）」后缀（前面的卡标过「（新）」，后面的卡可以直接用）。
9. 「伏笔」多项用分号隔开，每项是「埋 新｜类型｜层级｜内容｜拟第N章收」「养 P0001」「收 P0001」之一。类型取 情节、情绪、信息差，层级取 核心、支线、装饰。要养或收还没有编号的新伏笔，写「养 新｜内容」「收 新｜内容」，内容与「埋 新」那一栏一字不差。
10. 「钩子」第一栏只能是这十种之一：%(hooks)s。任何一章的钩子类型不得与它前面 %(win)d 章内的任何一章相同（要回看上一批的章纲卡，见材料）。
11. 章号连续，正好覆盖本批范围，标题行写「## 第NNNN章 章名」。"""

FMT_BRIEF = """任务书不超过 %(cap)d 字，必须有且按顺序有这五个二级标题：

## 1 本章目标与节点
## 2 接住上章
## 3 出场人物
## 4 设定与事实
## 5 伏笔情绪与落点

每条事实后面注明出处章号。关键材料在下面的材料里查不到时，在对应位置写一行以「【阻断】」开头的说明，不要自己补。"""

FMT_CHAPTER = """正文文件的格式：

# 第%(n)d章 章名

正文段落……（一段一行，段与段之间空一行）

:::panel
【姓名】林渊
【境界】练气一层
:::

【新事实申报】
- 类型｜名称或内容｜说明
【备用种子】
- 想到但没用上的细节

- 第一行必须是标题行。
- 系统面板、属性列表放在「:::panel」与「:::」之间。
- 「【新事实申报】」独占一行，必须有。没有可申报的写一行「- 无」。类型取 人物、地点、物品、功法、势力、规则、数值、关系、时间、其他。
- 「【备用种子】」可选。
- 正文字数（不含标题行和申报块）目标 %(lo)d 至 %(hi)d 字，低于 %(flo)d 或高于 %(fhi)d 字脚本直接判不通过。单段目标 %(target)d 字内，硬上限 %(pmax)d 字。%(opening)s
- 不用破折号，不用英文引号，不用半角标点，不用装饰符号。"""

FMT_REVIEW = """审查报告的格式：

# 第%(n)d章审查

## 结论
- 设定：通过
- 时间线：通过
- 连贯：问题1个
- 角色：通过
- 逻辑：通过
- 章纲覆盖：通过
- 文风：通过

## 问题

### 1 [阻断] 连贯
- 位置：第14段
- 原文：他把灵石揣进怀里
- 账本：上章结尾灵石已被赵管事收走（第2章摘要）
- 修法：改成他摸了摸空了的怀

- 「## 结论」下这 7 行都要有，值只能是「通过」或「问题N个」。7 行里的 N 加起来必须等于「## 问题」下列出的问题数。
- 每个问题的标题是「### 序号 [阻断] 类别」或「### 序号 [一般] 类别」，类别是上面 7 项之一。下面「位置」「原文」「账本」「修法」四行都要有。
- 文风类问题一律标 [一般]，第三行改用「- 依据：」，写命中了改稿清单的哪一条。脚本检查报告里已经报过的 FAIL 项不必重复列。
- 「原文」必须是正文里一字不差能找到的片段，脚本会核对。
- 没有问题时「## 问题」下写「无」。"""

FMT_REVISE = """改稿的两个产出：
1. 直接修改正文文件（只改命中处，其余一字不动；保留标题行、面板标记和【新事实申报】块）。
2. 写改稿说明，逐条回应每个审查问题和每个脚本 FAIL 项，一行一条：

- 审查1：已改｜第14段改为摸空了的怀
- 脚本FAIL 破折号 第12段：已改
- 审查3：【需裁决】按修法改会和第5章冲突，需要人决定

每个审查问题都要有一行以「- 审查N：」开头的回应。确实改不了的写「【需裁决】」加原因。
不能写文件时，先输出改稿说明，再输出一行「=====正文=====」，然后输出修改后的完整正文。"""

FMT_PATCH = """只输出一个 JSON 对象（记账补丁），不加解释。示例：

{
  "chapter": %(n)d,
  "summary": "100 到 150 字的本章摘要",
  "timeline": {"anchor": "入门第三日清晨", "delta": "距上章一夜", "countdown": "距外门考核还有三日"},
  "emotion": {"type": "憋屈", "intensity": 3},
  "strand": "主线",
  "names_new": [{"name": "赵管事", "type": "人物", "aliases": ["赵扒皮"], "note": "外门杂役院管事"}],
  "characters": [{"name": "林渊", "fixed_card": "", "state": {"位置": "", "境界": "", "持有物": "", "伤势": "", "与主角关系": "", "已知秘密": "", "其他": ""}, "log": "本章变化一句话"}],
  "facts": [{"subject": "外门考核", "fact": "每三月一次", "quote": "正文里一字不差的片段"}],
  "facts_void": [],
  "threads_new": [{"type": "压抑", "content": "赵管事当众克扣林渊灵石"}],
  "threads_closed": [],
  "foreshadow_new": [{"type": "情绪", "level": "支线", "content": "师姐的旧护腕", "carrier": "旧护腕", "emotion": "心疼", "payoff_chapter": 30}],
  "foreshadow_touch": [{"id": "P0001", "action": "养", "note": "发现护腕内侧缝过三次"}],
  "secrets_new": [{"archetype": "实力伪装", "truth": "", "knowers": [], "deceived": [{"who": "", "believes": ""}], "reader_knows": false, "why_unspoken": "", "reveal_chapter": 40}],
  "secrets_update": [{"id": "S0001", "add_knowers": [], "status": "已揭晓", "note": ""}],
  "tropes_used": [],
  "undeclared": ["正文出现但写手没有申报的新事实"],
  "seeds_new": []
}

硬规则（任何一条不过，整个补丁都不会写入）：
- chapter 必须是 %(n)d。summary 60 至 200 字。timeline.anchor 非空。emotion.intensity 是 1 至 5 的整数。strand 取 主线、感情线、世界观。
- names_new 的 type 取 人物、地点、物品、功法、势力、其他。
- characters 的 name 必须在专名表里（含本补丁的 names_new）且类型是人物。新角色必须给 fixed_card；老角色 fixed_card 留空串。state 整体覆盖旧状态，七个键（位置、境界、持有物、伤势、与主角关系、已知秘密、其他）都要有。
- facts 的 quote 必须是本章正文里原样能找到的片段，不超过 40 字。找不到原文支撑的事实不许记。
- threads_new 的 type 取 钩子、承诺、疑问、倒计时、压抑。threads_closed、facts_void、foreshadow_touch、secrets_update 用到的编号必须在下面的账本材料里存在。
- foreshadow_new 的 type 取 情节、情绪、信息差，level 取 核心、支线、装饰，payoff_chapter 必须大于 %(n)d；情绪伏笔的 carrier 和 emotion 必填。
- foreshadow_touch 的 action 取 养 或 收。收的时候，此前「养」的次数不够（核心 %(c)d、支线 %(s)d、装饰 %(d)d）会被拒绝。
- secrets_new 的 archetype 取 %(arch)s；why_unspoken 必填。
- 除 chapter、summary、timeline、emotion、strand 外，其余键没有内容就给空数组。"""

FMT_REPORT = """批报告必须有这四个二级标题：## 写了什么、## 自动处理了什么、## 需要你确认什么、## 四问。全文不超过 %(cap)d 字。"""

FMT_COLDREAD = {
    "title": "你只看到下面这个书名，别的什么都不知道。回答：1. 你猜这本书是什么题材；2. 你凭书名里的哪个词猜的；3. 你会不会点进去看，为什么。",
    "blurb": "你只看到下面这段简介，别的什么都不知道。用你自己的话复述三样：1. 这本书的卖点是什么；2. 主角是什么样的人、什么性格；3. 主线是什么。哪一样从简介里看不出来，就直接写「看不出来」。",
    "ch1": "你只看到下面这一章正文，别的什么都不知道。回答：1. 主角眼下具体的困境是什么，原文哪一段写的；2. 你认为这本书接下来的主线是什么；3. 读完之后，下一章你最想知道的一个具体问题是什么（答不出具体问题就写「没有」）；4. 主角给你留下的最深的一个印象是什么。",
}


class Pack(object):
    def __init__(self, ctx, role):
        self.ctx = ctx
        self.role = role
        self.task = []
        self.materials = []
        self.warnings = []

    def _read(self, base, rel):
        path = (self.ctx.skill if base == "skill" else self.ctx.book) / rel
        if not path.exists():
            self.warnings.append("缺少文件：%s%s" % ("SKILL/" if base == "skill" else "", rel))
            return None
        return read_text(path)

    def add_file(self, base, rel, label=None):
        text = self._read(base, rel)
        shown = label or (("SKILL/" + rel) if base == "skill" else rel)
        if text is None:
            self.materials.append((shown, "（缺少文件：%s）" % shown))
        else:
            self.materials.append((shown, text.strip()))

    def add_text(self, label, text):
        self.materials.append((label, (text or "").strip() or "（无）"))

    def write(self, path):
        role_rel = "agents/%s.md" % self.role
        role_text = self._read("skill", role_rel)
        if role_text is None:
            role_text = "（缺少文件：SKILL/%s）" % role_rel
        parts = ["# 角色指令", "", role_text.strip(), "", "# 本次任务", "", "\n".join(self.task).strip(), "", "# 材料", ""]
        for label, text in self.materials:
            parts += ["## 材料：%s" % label, "", text, ""]
        write_text(path, "\n".join(parts))
        return path


def prev_tail(ctx, n):
    if n <= 1:
        return "（本章是全书第 1 章，没有上一章。）"
    path = ctx.chapter_file(n - 1)
    if not path.exists():
        return "（缺少文件：%s）" % ctx.rel(path)
    body = chapter_body_text(parse_chapter(read_text(path)))
    limit = ctx.cfg["prev_tail"]
    if len(body) <= limit:
        return body
    tail = body[-limit:]
    cut = tail.find("\n\n")
    if 0 <= cut < limit // 2:
        tail = tail[cut + 2:]
    return tail


def ledger_slice(ctx, ledger, card, n):
    """按章纲卡点名的专名，从账本切出相关条目，返回 [(标签, 文本)]。"""
    cfg = ctx.cfg
    people = card_people(card) if card else []
    names = list(people)
    if card:
        names += card_places(card) + card_items(card)
    alias_of = dict((r["name"], r.get("aliases") or []) for r in ledger["names"])
    out = []
    parts = []
    for name in people:
        entry = ledger["characters"].get(name)
        if entry:
            parts.append(view_character(name, entry, with_log=False))
        else:
            parts.append("# %s\n\n（账本里还没有这个人物的档案。章纲卡标了「新」的属于正常；否则请按【阻断】处理。）\n" % name)
    out.append(("账本·出场人物的固定卡与当前状态", "\n".join(parts) if parts else "（章纲卡没有点名人物）"))
    rows = [r for r in ledger["names"] if r["name"] in names]
    out.append(("账本·点名专名", view_names(ledger, rows) if rows else "（点名的专名都还没有登记）"))
    facts = []
    seen = set()
    for name in names:
        keys = [name] + alias_of.get(name, [])
        hits = [r for r in ledger["facts"] if r["status"] == "有效" and any(k in r["subject"] or k in r["fact"] for k in keys)]
        for row in hits[-15:]:
            if row["id"] not in seen:
                seen.add(row["id"])
                facts.append(row)
    facts.sort(key=lambda r: r["id"])
    out.append(("账本·相关事实", view_facts(facts) if facts else "（没有与点名专名相关的已记事实）"))
    secrets = []
    for row in ledger["secrets"]:
        if row["status"] != "保密中":
            continue
        involved = set(row.get("knowers", [])) | set(d.get("who", "") for d in row.get("deceived", []) if isinstance(d, dict))
        if any(p in involved or p in row.get("truth", "") for p in people):
            secrets.append(row)
    out.append(("账本·涉及出场人物的信息差", view_secrets(secrets) if secrets else "（无）"))
    threads = [r for r in ledger["threads"] if r["status"] == "未了"]
    out.append(("账本·全部未了事项", view_threads(threads, n, cfg) if threads else "（无）"))
    ref_ids = set()
    if card:
        for action, target, detail in parse_card_foreshadow((card["fields"].get("伏笔") or [""])[0]):
            if target != "新":
                ref_ids.add(target)
            elif action in ("养", "收") and detail.get("cols"):
                # 章纲卡用「养 新｜内容」引用拆纲时还没有编号的伏笔，这里按内容到账本里对号
                content = detail["cols"][0]
                for row in ledger["foreshadow"]:
                    if row.get("status") in ("已埋", "蓄力中") and content and (
                            row["content"] == content or content in row["content"] or row["content"] in content):
                        ref_ids.add(row["id"])
    fs = []
    for row in ledger["foreshadow"]:
        urgency, flag = fs_urgency(row, n, cfg)
        if row["id"] in ref_ids or flag in ("临近", "超期"):
            fs.append(row)
    out.append(("账本·本章引用的伏笔与临近、超期的伏笔", view_foreshadow(fs, n, cfg) if fs else "（无）"))
    out.append(("账本·时间线最近 3 行", view_timeline(ledger["timeline"][-3:]) if ledger["timeline"] else "（无）"))
    out.append(("账本·前 3 章摘要", view_summaries(ledger, max(1, n - 3), n - 1)))
    return out


def next_card_opening(ctx, state, n):
    card = get_card(ctx, state, n + 1)
    if not card:
        return "（下一章的章纲卡还没有，本章是本批最后一章或全书末章。）"
    return "第%d章开场：%s" % (n + 1, (card["fields"].get("开场") or ["（未写）"])[0])


def task_header(ctx, state, stage_label, n, outputs):
    lines = ["- 书名：%s" % state.get("book", ""), "- 阶段：%s" % stage_label]
    if n is not None:
        lines.append("- 章号：第%d章" % n)
    for label, path in outputs:
        lines.append("- %s：%s" % (label, path))
    lines.append("- " + FMT_OUTPUT_RULE)
    return lines


def build_pack(ctx, state, ledger, kind, what=None):
    """组装一个提示词包。返回 (prompt_path, output_path, warnings)。"""
    cfg = ctx.cfg
    run = ctx.book / "run"
    volume = state.get("volume", 1)
    batch = state.get("batch", {})
    n = state.get("chapter", {}).get("n", 1)
    current = last_chapter(ledger)
    if kind == "vol-plan":
        pack = Pack(ctx, "planner")
        out = ctx.vol_file(volume)
        first = batch.get("first", 1)
        pack.task = task_header(ctx, state, "卷纲模式：写第 %d 卷的卷纲" % volume, None, [("产出文件", out)])
        pack.task += ["", "本卷从第 %d 章开始。" % first, "", FMT_VOL % {"first": first, "cap": cfg["outline_caps"]["volume"],
                                                                    "vlo": cfg["book_plan"]["volume_chapters"][0],
                                                                    "vhi": cfg["book_plan"]["volume_chapters"][1]}]
        for rel in ("references/planning.md", "references/foreshadow.md", "references/info-gap.md"):
            pack.add_file("skill", rel)
        for name in STANDING_FILES:
            pack.add_file("book", "standing/" + name)
        pack.add_file("book", "outline/pitch.md")
        pack.add_file("book", "outline/book.md")
        if volume > 1:
            pack.add_file("book", "outline/vol-%s.md" % p2(volume - 1))
            if batch.get("index", 1) > 1:
                pack.add_file("book", "reports/batch-%s.md" % p2(batch["index"] - 1))
        pack.add_text("账本·伏笔台账", view_foreshadow(ledger["foreshadow"], current, cfg))
        pack.add_text("账本·信息差台账", view_secrets(ledger["secrets"]))
        pack.add_text("账本·未了事项", view_threads([r for r in ledger["threads"] if r["status"] == "未了"], current, cfg))
        pack.add_text("账本·专名表", view_names(ledger))
        prompt = run / ("vol-%s-plan.prompt.md" % p2(volume))
    elif kind == "plan":
        pack = Pack(ctx, "planner")
        out = ctx.cards_file(volume)
        first, last = batch["first"], batch["last"]
        pack.task = task_header(ctx, state, "批次模式：拆第 %d 批章纲（第 %d 卷）" % (batch["index"], volume), None,
                                [("产出文件（在文件末尾追加，不要改动已有的卡）", out)])
        pack.task += ["", "本批章号范围：第%d章至第%d章，共 %d 章。" % (first, last, last - first + 1), "",
                      FMT_CARD % {"ulo": cfg["unit_len"][0], "uhi": cfg["unit_len"][1], "small": cfg["boom"]["small_every"],
                                  "big": cfg["boom"]["big_every"], "hooks": "、".join(HOOK_KINDS), "win": cfg["hook_window"] - 1}]
        for rel in ("references/planning.md", "references/foreshadow.md", "references/info-gap.md",
                    "references/hooks.md", "references/tropes.md"):
            pack.add_file("skill", rel)
        for name in STANDING_FILES:
            pack.add_file("book", "standing/" + name)
        pack.add_file("book", "outline/book.md")
        pack.add_file("book", "outline/vol-%s.md" % p2(volume))
        prev_cards = [c for c in all_cards(ctx, volume) if c["n"] < first][-3:]
        pack.add_text("上一批最后 3 张章纲卡", "\n".join(c["raw"] for c in prev_cards) if prev_cards else "（本批是第一批）")
        back = [c for c in all_cards(ctx, volume) if first - max(cfg["hook_window"], cfg["boom"]["big_every"]) < c["n"] < first]
        pack.add_text("此前各章的单元、钩子类型、爆点（钩子去重和爆点间隔要回看这张表）",
                      md_table(["章", "单元", "钩子类型", "爆点"],
                               [[c["n"], (c["fields"].get("单元") or [""])[0], card_hook(c), card_boom(c)] for c in back])
                      if back else "（本批是第一批）")
        pack.add_text("最近 10 章摘要", view_summaries(ledger, max(1, current - 9), current))
        pack.add_text("账本·伏笔台账", view_foreshadow(ledger["foreshadow"], current, cfg))
        pack.add_text("账本·信息差台账", view_secrets(ledger["secrets"]))
        pack.add_text("账本·未了事项", view_threads([r for r in ledger["threads"] if r["status"] == "未了"], current, cfg))
        pack.add_text("账本·专名表", view_names(ledger))
        recent = [view_character(name, entry, with_log=False) for name, entry in ledger["characters"].items()
                  if entry.get("state_chapter", 0) >= current - 19]
        pack.add_text("最近 20 章出场人物的当前状态", "\n".join(recent))
        pack.add_file("book", "ledger/seeds.md")
        tropes = [r for r in ledger["tropes_used"] if r["chapter"] > current - cfg["trope_cooldown"]]
        pack.add_text("最近 %d 章用过的桥段" % cfg["trope_cooldown"],
                      "\n".join("- 第%d章：%s" % (r["chapter"], r["trope"]) for r in tropes))
        if batch.get("index", 1) > 1:
            pack.add_file("book", "reports/batch-%s.md" % p2(batch["index"] - 1))
        else:
            pack.add_text("上一份批报告", "（本批是第一批）")
        prompt = run / ("batch-%s-plan.prompt.md" % p2(batch["index"]))
    elif kind == "brief":
        pack = Pack(ctx, "compiler")
        out = ctx.brief_file(n)
        card = get_card(ctx, state, n)
        pack.task = task_header(ctx, state, "编译第 %d 章的任务书" % n, n, [("产出文件", out)])
        pack.task += ["", FMT_BRIEF % {"cap": cfg["brief_max"]}]
        pack.add_text("本章章纲卡", card["raw"] if card else "（缺少第%d章的章纲卡）" % n)
        if not card:
            pack.warnings.append("缺少第%d章的章纲卡" % n)
        pack.add_text("下一章的开场节点", next_card_opening(ctx, state, n))
        pack.add_file("book", "standing/canon.md")
        pack.add_file("book", "standing/world.md")
        for label, text in ledger_slice(ctx, ledger, card, n):
            pack.add_text(label, text)
        pack.add_text("上一章正文结尾", prev_tail(ctx, n))
        prompt = run / (p4(n) + "-brief.prompt.md")
    elif kind == "draft":
        pack = Pack(ctx, "writer")
        out = ctx.chapter_file(n)
        pack.task = task_header(ctx, state, "起草第 %d 章初稿" % n, n, [("产出文件", out)])
        flo = int(cfg.get("chapter_chars_float", 0))
        pack.task += ["", FMT_CHAPTER % {"n": n, "lo": cfg["chapter_chars"][0], "hi": cfg["chapter_chars"][1],
                                         "flo": cfg["chapter_chars"][0] - flo, "fhi": cfg["chapter_chars"][1] + flo,
                                         "target": cfg["para_target"], "pmax": cfg["para_max"],
                                         "opening": "\n- 正文第一段必须是一句对话，以前引号「“」开头。" if cfg.get("open_with_dialogue") else ""}]
        pack.add_file("skill", "references/writer-rules.md")
        pack.add_file("skill", "vendor/human-writing/references/fiction.md")
        for name in STANDING_FILES:
            pack.add_file("book", "standing/" + name)
        pack.add_file("book", "briefs/%s.md" % p4(n), "本章任务书 briefs/%s.md" % p4(n))
        pack.add_text("上一章正文结尾", prev_tail(ctx, n))
        prompt = run / (p4(n) + "-draft.prompt.md")
    elif kind == "review":
        pack = Pack(ctx, "reviewer")
        out = ctx.review_file(n)
        card = get_card(ctx, state, n)
        pack.task = task_header(ctx, state, "审查第 %d 章" % n, n, [("产出文件", out)])
        pack.task += ["", "你没有修改正文的权限，只写审查报告。", "", FMT_REVIEW % {"n": n}]
        if n == 1:
            pack.task += ["", "本章是全书第 1 章，另按材料里的 references/opening-gate.md 检查首章专项，发现的问题同样列进「## 问题」并计入对应维度。"]
        pack.add_file("skill", "references/revision-checklist.md")
        pack.add_file("book", "chapters/%s.md" % p4(n), "本章正文 chapters/%s.md" % p4(n))
        pack.add_text("本章章纲卡", card["raw"] if card else "（缺少第%d章的章纲卡）" % n)
        pack.add_file("book", "briefs/%s.md" % p4(n), "本章任务书 briefs/%s.md" % p4(n))
        pack.add_file("book", "standing/canon.md")
        pack.add_file("book", "standing/world.md")
        pack.add_file("book", "standing/style.md")
        for label, text in ledger_slice(ctx, ledger, card, n):
            pack.add_text(label, text)
        pack.add_file("book", "reviews/%s.check.txt" % p4(n), "脚本检查报告 reviews/%s.check.txt" % p4(n))
        if n == 1:
            pack.add_file("skill", "references/opening-gate.md")
        prompt = run / (p4(n) + "-review.prompt.md")
    elif kind == "revise":
        pack = Pack(ctx, "reviser")
        out = ctx.revise_file(n)
        pack.task = task_header(ctx, state, "改第 %d 章" % n, n,
                                [("要修改的正文文件", ctx.chapter_file(n)), ("改稿说明产出文件", out)])
        pack.task += ["", FMT_REVISE, "", "改完后脚本会重跑检查，仍有 FAIL 项则不通过。字数须保持在 %d 至 %d 字。" % (
            cfg["chapter_chars"][0] - int(cfg.get("chapter_chars_float", 0)),
            cfg["chapter_chars"][1] + int(cfg.get("chapter_chars_float", 0)))]
        pack.add_file("skill", "references/revision-checklist.md")
        pack.add_file("skill", "vendor/human-writing/references/revision.md")
        pack.add_file("book", "standing/style.md")
        pack.add_file("book", "standing/platform.md")
        card = get_card(ctx, state, n)
        pack.add_text("本章章纲卡", card["raw"] if card else "（缺少第%d章的章纲卡）" % n)
        pack.add_file("book", "briefs/%s.md" % p4(n), "本章任务书 briefs/%s.md" % p4(n))
        pack.add_file("book", "chapters/%s.md" % p4(n), "本章正文 chapters/%s.md" % p4(n))
        pack.add_file("book", "reviews/%s.review.md" % p4(n), "审查报告 reviews/%s.review.md" % p4(n))
        pack.add_file("book", "reviews/%s.check.txt" % p4(n), "脚本检查报告 reviews/%s.check.txt" % p4(n))
        prompt = run / (p4(n) + "-revise.prompt.md")
    elif kind == "coldread":
        pack = Pack(ctx, "coldreader")
        out = ctx.book / "reviews" / ("coldread-%s.md" % what)
        label = {"title": "只看书名", "blurb": "只看简介", "ch1": "只看第 1 章"}[what]
        pack.task = ["- 阶段：开书闸门冷读（%s）" % label, "- 产出文件：%s" % out, "- " + FMT_OUTPUT_RULE, "", FMT_COLDREAD[what]]
        pitch_path = ctx.book / "outline" / "pitch.md"
        sections = split_sections(read_text(pitch_path)) if pitch_path.exists() else {}
        if not pitch_path.exists():
            pack.warnings.append("缺少文件：outline/pitch.md")
        if what == "title":
            pack.add_text("书名", sections.get("书名", "（缺少文件：outline/pitch.md）"))
        elif what == "blurb":
            pack.add_text("简介", sections.get("简介", "（缺少文件：outline/pitch.md）"))
        else:
            path = ctx.chapter_file(1)
            if path.exists():
                parsed = parse_chapter(read_text(path))
                pack.add_text("第 1 章正文", (parsed["title_line"] or "").lstrip("# ") + "\n\n" + chapter_body_text(parsed))
            else:
                pack.warnings.append("缺少文件：chapters/0001.md")
                pack.add_text("第 1 章正文", "（缺少文件：chapters/0001.md）")
        prompt = run / ("coldread-%s.prompt.md" % what)
    elif kind == "commit":
        pack = Pack(ctx, "keeper")
        out = ctx.patch_file(n)
        card = get_card(ctx, state, n)
        mins = cfg["foreshadow_min_touches"]
        pack.task = task_header(ctx, state, "给第 %d 章记账" % n, n, [("产出文件", out)])
        pack.task += ["", "你不直接改账本，只写一个记账补丁，由脚本校验后写入。", "",
                      FMT_PATCH % {"n": n, "c": mins.get("核心", 3), "s": mins.get("支线", 2), "d": mins.get("装饰", 1),
                                   "arch": "、".join(ARCHETYPES)}]
        pack.add_file("book", "chapters/%s.md" % p4(n), "本章定稿 chapters/%s.md" % p4(n))
        pack.add_text("本章章纲卡", card["raw"] if card else "（缺少第%d章的章纲卡）" % n)
        pack.add_file("book", "briefs/%s.md" % p4(n), "本章任务书 briefs/%s.md" % p4(n))
        pack.add_text("账本·专名表（全部）", view_names(ledger))
        for label, text in ledger_slice(ctx, ledger, card, n):
            if label in ("账本·点名专名", "账本·全部未了事项", "账本·本章引用的伏笔与临近、超期的伏笔"):
                continue
            pack.add_text(label, text)
        pack.add_text("账本·全部未回收伏笔", view_foreshadow([r for r in ledger["foreshadow"] if r["status"] in ("已埋", "蓄力中")], n, cfg))
        pack.add_text("账本·全部保密中的信息差", view_secrets([r for r in ledger["secrets"] if r["status"] == "保密中"]))
        pack.add_text("账本·全部未了事项", view_threads([r for r in ledger["threads"] if r["status"] == "未了"], n, cfg))
        prompt = run / (p4(n) + "-commit.prompt.md")
    elif kind == "audit":
        pack = Pack(ctx, "auditor")
        out = ctx.report_file(batch["index"])
        first, last = batch["first"], batch["last"]
        vol_end = (state.get("volume_range") or [None, None])[1]
        pack.task = task_header(ctx, state, "复盘第 %d 批（第%d至%d章）" % (batch["index"], first, last), None, [("产出文件", out)])
        pack.task += ["", FMT_REPORT % {"cap": cfg.get("report_max", 800)}]
        if vol_end is not None and last >= vol_end:
            pack.task += ["", "本批是卷末：另写第 %d 卷的卷摘要，放在批报告的「## 写了什么」里；并在「## 需要你确认什么」里列出要写回大纲分卷表的下一卷核心冲突和仍未收的伏笔。" % volume]
        pack.add_file("book", "standing/canon.md")
        pack.add_file("book", "outline/book.md")
        pack.add_file("book", "outline/vol-%s.md" % p2(volume))
        cards = [c for c in all_cards(ctx, volume) if first <= c["n"] <= last]
        pack.add_text("本批章纲卡", "\n".join(c["raw"] for c in cards))
        pack.add_text("本批各章摘要", view_summaries(ledger, first, last))
        pack.add_text("脚本算好的本批统计", batch_stats_text(ledger, cfg, first, last))
        pack.add_text("ledger/dashboard.md", view_dashboard(ledger, cfg))
        pack.add_text("账本·伏笔台账", view_foreshadow(ledger["foreshadow"], current, cfg))
        pack.add_text("账本·未了事项", view_threads([r for r in ledger["threads"] if r["status"] == "未了"], current, cfg))
        pack.add_file("book", "ledger/seeds.md")
        prompt = run / ("batch-%s-audit.prompt.md" % p2(batch["index"]))
    else:
        raise NovelError("不认识的提示词包类型：%s" % kind)
    pack.write(prompt)
    return prompt, out, pack.warnings


# ---------------------------------------------------------------------------
# 状态机：next
# ---------------------------------------------------------------------------

def script_cmd(ctx, sub):
    exe = "python" if os.name == "nt" else "python3"
    return '%s "%s" --book "%s" %s' % (exe, Path(__file__).resolve(), ctx.book, sub)


def plan_action(ctx, state=None):
    """算出下一步该做什么，生成需要的提示词包。返回 dict。"""
    if state is None:
        state = ctx.load_state()
    ledger = ctx.load_ledger()
    stage = state["stage"]
    action = {"stage": stage, "chapter": None, "step": None, "kind": "agent", "todo": "", "packs": [],
              "after": script_cmd(ctx, "done"), "warnings": [], "extra": []}
    if stage == "opening":
        action["kind"] = "human"
        action["todo"] = ("和作者一起完成开书确认（流程见 %s），写好 standing/ 下四个文件、outline/pitch.md、outline/book.md，"
                          "不留「（待填）」。" % (ctx.skill / "references" / "opening.md"))
    elif stage == "vol-plan":
        prompt, out, warns = build_pack(ctx, state, ledger, "vol-plan")
        action["packs"] = [(prompt, out)]
        action["warnings"] = warns
        action["todo"] = "启动一个新上下文的执行者（规划师），让它读取并执行下面这个提示词包，写出本卷卷纲。"
    elif stage == "plan":
        prompt, out, warns = build_pack(ctx, state, ledger, "plan")
        action["packs"] = [(prompt, out)]
        action["warnings"] = warns
        action["todo"] = "启动一个新上下文的执行者（规划师），让它读取并执行下面这个提示词包，把本批章纲卡追加到产出文件末尾。"
    elif stage == "approve":
        batch = state["batch"]
        action["kind"] = "human"
        action["todo"] = "请人审阅本批章纲 %s（第%d至%d章）。" % (ctx.cards_file(state["volume"]), batch["first"], batch["last"])
        action["after"] = script_cmd(ctx, "approve")
    elif stage == "write":
        n = state["chapter"]["n"]
        step = state["chapter"]["step"]
        action["chapter"], action["step"] = n, step
        if step == "review":
            items = check_chapter(ctx, n, state, ledger)
            fails, warns = write_check_report(ctx, n, items)
            state["chapter"]["draft_check"] = {"fail": fails, "warn": warns}
            ctx.save_state(state)
            action["extra"].append("脚本检查已完成：FAIL %d，WARN %d，报告在 %s" % (fails, warns, ctx.check_file(n)))
        if step == "gate":
            items = check_chapter(ctx, 1, state, ledger)
            write_gate_draft(ctx, items)
            for what in ("title", "blurb", "ch1"):
                prompt, out, warns = build_pack(ctx, state, ledger, "coldread", what)
                action["packs"].append((prompt, out))
                action["warnings"].extend(warns)
            action["kind"] = "gate"
            action["todo"] = ("开书闸门。先为下面三个提示词包各启动一个新上下文的执行者（冷读者），三个可以并行。"
                              "然后对照冷读结果，把 %s 里九项逐项判定为「通过」或「不通过」并写依据。有不通过的，先改书名、简介或第 1 章再重判。" % ctx.gate_file())
        else:
            prompt, out, warns = build_pack(ctx, state, ledger, step)
            action["packs"] = [(prompt, out)]
            action["warnings"] = warns
            role = {"brief": "编译员", "draft": "写手", "review": "审查员", "revise": "改稿员", "commit": "记账员"}[step]
            if step == "revise":
                action["todo"] = ("优先让写这一章的那个执行者接着改（续用同一个会话），把下面这个提示词包交给它。"
                                  "做不到就启动一个新上下文的执行者，提示词包里已含全部材料。")
            else:
                action["todo"] = "启动一个新上下文的执行者（%s），让它读取并执行下面这个提示词包。" % role
    elif stage == "audit":
        prompt, out, warns = build_pack(ctx, state, ledger, "audit")
        action["packs"] = [(prompt, out)]
        action["warnings"] = warns
        action["todo"] = "启动一个新上下文的执行者（复盘员），让它读取并执行下面这个提示词包，写出批报告。批报告写完后请人过目。"
    else:
        raise NovelError("state.json 里的 stage「%s」不认识。" % stage)
    return action


def print_action(action):
    head = "阶段：%s" % action["stage"]
    if action["chapter"] is not None:
        head += "　章：%d　步骤：%s" % (action["chapter"], action["step"])
    print(head)
    for line in action["extra"]:
        print(line)
    print("要做的事：%s" % action["todo"])
    for prompt, out in action["packs"]:
        print("提示词包：%s" % prompt)
        print("产出文件：%s" % out)
    for warn in action["warnings"]:
        print("警告：%s" % warn)
    label = "批准后执行" if action["stage"] == "approve" else "完成后执行"
    print("%s：%s" % (label, action["after"]))


# ---------------------------------------------------------------------------
# 状态机：done
# ---------------------------------------------------------------------------

def git_commit(ctx, message):
    try:
        probe = subprocess.run(["git", "-C", str(ctx.book), "rev-parse", "--is-inside-work-tree"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if probe.returncode != 0 or probe.stdout.strip() != b"true":
            return "书目录不在 git 仓库里，跳过提交。"
        subprocess.run(["git", "-C", str(ctx.book), "add", "-A", "."], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result = subprocess.run(["git", "-C", str(ctx.book), "commit", "-m", message],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode != 0:
            return "git 提交没有成功（可能没有改动或没有配置用户名），已跳过。"
        return "已 git 提交：%s" % message
    except (OSError, ValueError):
        return "没有可用的 git，跳过提交。"


def advance(ctx, force=False):
    """校验当前步骤并推进。返回 (ok, messages)。"""
    state = ctx.load_state()
    cfg = ctx.cfg
    stage = state["stage"]
    msgs = []

    def fail(errors):
        return False, ["不通过：" + e for e in errors]

    if stage == "opening":
        errors = check_opening(ctx)
        if errors:
            return fail(errors)
        add_history(state, "开书完成")
        state["stage"] = "vol-plan"
        ctx.save_state(state)
        return True, ["开书材料通过校验。下一步：写第 1 卷卷纲。"]

    if stage == "vol-plan":
        volume = state["volume"]
        errors, rng = check_volume(ctx, volume, state["batch"]["first"])
        if errors:
            return fail(errors)
        msgs.extend("提醒：" + w for w in volume_warnings(ctx, rng))
        add_history(state, "第%d卷卷纲完成" % volume)
        state["volume_range"] = rng
        first = rng[0]
        state["batch"]["first"] = first
        state["batch"]["last"] = min(first + cfg["batch_size"] - 1, rng[1])
        state["stage"] = "plan"
        ctx.save_state(state)
        return True, msgs + ["卷纲通过校验，本卷第%d至%d章。下一步：拆第%d批章纲（第%d至%d章）。" % (
            rng[0], rng[1], state["batch"]["index"], state["batch"]["first"], state["batch"]["last"])]

    if stage == "plan":
        batch = state["batch"]
        cards = all_cards(ctx, state["volume"])
        if not cards:
            return fail(["%s 里没有章纲卡。" % ctx.rel(ctx.cards_file(state["volume"]))])
        errors, warnings = validate_cards(cards, ctx.load_ledger(), cfg, batch["first"], batch["last"])
        msgs.extend("提醒：" + w for w in warnings)
        if errors:
            return False, msgs + ["不通过：" + e for e in errors]
        add_history(state, "第%d批章纲完成" % batch["index"])
        state["stage"] = "approve"
        ctx.save_state(state)
        return True, msgs + ["章纲格式通过校验。下一步：请人审阅章纲。"]

    if stage == "approve":
        batch = state["batch"]
        cards = all_cards(ctx, state["volume"])
        errors, warnings = validate_cards(cards, ctx.load_ledger(), cfg, batch["first"], batch["last"])
        if errors:
            return fail(["章纲在审阅期间被改动后不再合格。"] + errors)
        add_history(state, "第%d批章纲已批准" % batch["index"])
        state["stage"] = "write"
        state["chapter"] = {"n": batch["first"], "step": "brief"}
        ctx.save_state(state)
        return True, ["章纲已批准。下一步：第%d章，编译任务书。" % batch["first"]]

    if stage == "audit":
        batch = state["batch"]
        errors = check_report(ctx, batch["index"])
        if errors:
            return fail(errors)
        add_history(state, "第%d批复盘完成" % batch["index"])
        vol_end = state["volume_range"][1]
        nxt = batch["last"] + 1
        if batch["last"] >= vol_end:
            state["volume"] += 1
            state["volume_range"] = None
            state["batch"] = {"index": batch["index"] + 1, "first": nxt, "last": nxt + cfg["batch_size"] - 1}
            state["stage"] = "vol-plan"
            msg = "本卷写完。下一步：写第 %d 卷卷纲。" % state["volume"]
        else:
            state["batch"] = {"index": batch["index"] + 1, "first": nxt, "last": min(nxt + cfg["batch_size"] - 1, vol_end)}
            state["stage"] = "plan"
            msg = "下一步：拆第%d批章纲（第%d至%d章）。" % (state["batch"]["index"], state["batch"]["first"], state["batch"]["last"])
        ctx.save_state(state)
        return True, ["批报告通过校验，请人过目 %s。%s" % (ctx.report_file(batch["index"]), msg)]

    if stage != "write":
        raise NovelError("state.json 里的 stage「%s」不认识。" % stage)

    chapter = state["chapter"]
    n, step = chapter["n"], chapter["step"]
    first_book_chapter = (n == 1 and not state.get("gate_passed"))

    def after_revise():
        return "gate" if first_book_chapter else "commit"

    if step == "brief":
        errors = check_brief(ctx, n)
        if errors:
            return fail(errors)
        add_history(state, "任务书完成")
        chapter["step"] = "draft"
        ctx.save_state(state)
        return True, ["第%d章任务书通过。下一步：起草。" % n]

    if step == "draft":
        path = ctx.chapter_file(n)
        if not path.exists():
            return fail(["缺少正文 %s。" % ctx.rel(path)])
        parsed = parse_chapter(read_text(path))
        errors = []
        lo, hi = cfg["chapter_chars"]
        if parsed["title_line"] is None:
            errors.append("%s 第一行应为「# 第%d章 章名」。" % (ctx.rel(path), n))
        elif parsed["number"] != n:
            errors.append("%s 的标题行写的是第%d章，应为第%d章。" % (ctx.rel(path), parsed["number"], n))
        if not parsed["has_decl"]:
            errors.append("%s 缺少独占一行的【新事实申报】，没有可申报的写「- 无」。" % ctx.rel(path))
        flo = int(cfg.get("chapter_chars_float", 0))
        if parsed["chars"] < lo - flo:
            errors.append("正文 %d 字，硬下限 %d 字（目标 %d 至 %d 字）。" % (parsed["chars"], lo - flo, lo, hi))
        elif parsed["chars"] > hi + flo:
            errors.append("正文 %d 字，硬上限 %d 字（目标 %d 至 %d 字）。" % (parsed["chars"], hi + flo, lo, hi))
        if errors:
            return fail(errors)
        shutil.copyfile(str(path), str(ctx.draft_snapshot(n)))
        add_history(state, "初稿完成，%d 字" % parsed["chars"])
        chapter["step"] = "review"
        chapter["title"] = parsed["title"]
        ctx.save_state(state)
        return True, ["第%d章初稿通过基本校验（%d 字），已存快照。下一步：审查。" % (n, parsed["chars"])]

    if step == "review":
        errors, review = check_review(ctx, n)
        if errors:
            return fail(errors)
        if not ctx.check_file(n).exists():
            items = check_chapter(ctx, n, state)
            fails, warns = write_check_report(ctx, n, items)
            chapter["draft_check"] = {"fail": fails, "warn": warns}
        fails, warns = read_check_summary(ctx, n)
        chapter.setdefault("draft_check", {"fail": fails, "warn": warns})
        blockers = sum(1 for i in review["issues"] if i["level"] == "阻断")
        chapter["review"] = {"issues": len(review["issues"]), "blockers": blockers}
        add_history(state, "审查完成：问题 %d 个，其中阻断 %d 个；脚本 FAIL %d" % (len(review["issues"]), blockers, fails))
        if not review["issues"] and fails == 0:
            chapter["step"] = after_revise()
            chapter["change_ratio"] = 0.0
            add_history(state, "审查零问题且脚本零 FAIL，自动跳过改稿")
            ctx.save_state(state)
            return True, ["第%d章审查零问题、脚本零 FAIL，自动跳过改稿。下一步：%s。" % (n, STEP_NAMES[chapter["step"]])]
        chapter["step"] = "revise"
        ctx.save_state(state)
        return True, ["第%d章审查报告通过校验：问题 %d 个（阻断 %d），脚本 FAIL %d。下一步：改稿。" % (n, len(review["issues"]), blockers, fails)]

    if step == "revise":
        _, review = check_review_lenient(ctx, n)
        errors, warnings = check_revise(ctx, n, review, force)
        items = check_chapter(ctx, n, state)
        fails, warns = write_check_report(ctx, n, items)
        for item in items:
            if item[0] == "FAIL":
                errors.append("改稿后脚本检查仍有 FAIL：%s｜%s｜%s" % (item[1], item[2], item[3]))
        if errors:
            return fail(errors)
        ratio = change_ratio(ctx, n)
        chapter["change_ratio"] = ratio
        if ratio > cfg["revise_change_warn"]:
            msgs.append("提醒：定稿相对初稿改动了 %.0f%%，超过 %.0f%% 的提醒线。改稿应当只改命中处。" % (ratio * 100, cfg["revise_change_warn"] * 100))
        add_history(state, "改稿完成，改动比例 %.3f" % ratio)
        chapter["step"] = after_revise()
        ctx.save_state(state)
        return True, msgs + ["第%d章改稿通过。下一步：%s。" % (n, STEP_NAMES[chapter["step"]])]

    if step == "gate":
        errors = check_gate(ctx, force)
        # 闸门期间第 1 章可能又被改过，重跑一次脚本检查
        items = check_chapter(ctx, n, state)
        write_check_report(ctx, n, items)
        for item in items:
            if item[0] == "FAIL":
                errors.append("第 1 章脚本检查有 FAIL：%s｜%s｜%s" % (item[1], item[2], item[3]))
        if errors:
            return fail(errors)
        add_history(state, "开书闸门通过" + ("（--force）" if force else ""))
        state["gate_passed"] = True
        chapter["step"] = "commit"
        ctx.save_state(state)
        return True, ["开书闸门九项通过。下一步：给第 1 章记账。"]

    if step == "commit":
        path = ctx.patch_file(n)
        if not path.exists():
            return fail(["缺少记账补丁 %s。" % ctx.rel(path)])
        try:
            patch = read_json(path)
        except ValueError as error:
            return fail(["%s 不是合法的 JSON：%s" % (ctx.rel(path), error)])
        chapter_path = ctx.chapter_file(n)
        if not chapter_path.exists():
            return fail(["缺少正文 %s。" % ctx.rel(chapter_path)])
        parsed = parse_chapter(read_text(chapter_path))
        ledger = ctx.load_ledger()
        errors = validate_patch(patch, ledger, cfg, n, parsed["body_norm"], force)
        if errors:
            return fail(["记账补丁有 %d 处不合格，整个补丁都没有写入。" % len(errors)] + errors)
        final_fail, final_warn = read_check_summary(ctx, n)
        draft_check = chapter.get("draft_check", {"fail": final_fail, "warn": final_warn})
        review = chapter.get("review", {"issues": 0, "blockers": 0})
        stats = {"chars": parsed["chars"], "title": parsed["title"], "blockers": review["blockers"], "issues": review["issues"],
                 "check_fail": draft_check.get("fail", 0), "check_warn": final_warn, "change_ratio": chapter.get("change_ratio", 0.0)}
        apply_patch(ctx, patch, ledger, n, stats)
        ctx.save_ledger(ledger)
        append_seeds(ctx, n, list(patch.get("seeds_new") or []) + parsed["seeds"])
        render_views(ctx, ledger)
        add_history(state, "记账完成")
        batch = state["batch"]
        if n < batch["last"]:
            state["chapter"] = {"n": n + 1, "step": "brief"}
            msg = "下一步：第%d章，编译任务书。" % (n + 1)
        else:
            state["stage"] = "audit"
            state["chapter"] = {"n": n, "step": "done"}
            msg = "本批 %d 章写完。下一步：批后复盘。" % (batch["last"] - batch["first"] + 1)
        ctx.save_state(state)
        note = git_commit(ctx, "第%d章 %s" % (n, parsed["title"]))
        return True, ["第%d章已记账，账本视图已更新。%s" % (n, note), msg]

    raise NovelError("state.json 里的步骤「%s」不认识。" % step)


def check_review_lenient(ctx, n):
    path = ctx.review_file(n)
    if not path.exists():
        return [], None
    return [], parse_review(read_text(path))


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------

def cmd_init(args, skill):
    name = args.name
    if getattr(args, "book", None):
        book = Path(args.book)
    else:
        book = Path(args.dir or "books") / name
    if book.exists() and any(book.iterdir()):
        raise NovelError("%s 已经存在而且不是空的。" % book)
    book.mkdir(parents=True, exist_ok=True)
    ctx = Ctx(skill, book)
    template = ctx.skill / "templates" / "book"
    notes = []
    if template.exists():
        for src in template.rglob("*"):
            dst = book / src.relative_to(template)
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(src), str(dst))
    else:
        notes.append("警告：缺少模板目录 %s，只建了空目录。" % template)
    for sub in ("standing", "outline", "ledger", "briefs", "chapters", "reviews", "reports", "run"):
        (book / sub).mkdir(parents=True, exist_ok=True)
    config = copy.deepcopy(DEFAULT_CONFIG)
    existing_cfg = book / "config.json"
    if existing_cfg.exists():
        config = deep_merge(config, read_json(existing_cfg))
    platform_json = ctx.skill / "platforms" / (args.platform + ".json")
    if platform_json.exists():
        config = deep_merge(config, read_json(platform_json))
    else:
        notes.append("警告：缺少平台参数 %s，使用默认阈值。" % platform_json)
    config["platform"] = args.platform
    write_json(book / "config.json", config)
    platform_md = ctx.skill / "platforms" / (args.platform + ".md")
    if platform_md.exists():
        shutil.copyfile(str(platform_md), str(book / "standing" / "platform.md"))
    state = {"book": name, "stage": "opening", "volume": 1, "volume_range": None,
             "batch": {"index": 1, "first": 1, "last": config["batch_size"]},
             "chapter": {"n": 1, "step": "brief"}, "gate_passed": False, "history": []}
    ctx.save_state(state)
    if not (book / "ledger" / "ledger.json").exists():
        ctx.save_ledger(empty_ledger())
    render_views(ctx)
    print("已建好书目录：%s" % ctx.book)
    for note in notes:
        print(note)
    print("下一步执行：%s" % script_cmd(ctx, "next"))
    return 0


def cmd_status(ctx, args):
    state = ctx.load_state()
    ledger = ctx.load_ledger()
    print("书名：%s" % state.get("book"))
    print("阶段：%s（%s）" % (state["stage"], STAGE_NAMES.get(state["stage"], "")))
    rng = state.get("volume_range")
    print("卷：第 %d 卷%s" % (state.get("volume", 1), "（第%d至%d章）" % (rng[0], rng[1]) if rng else ""))
    batch = state.get("batch", {})
    print("批：第 %d 批（第%d至%d章）" % (batch.get("index", 1), batch.get("first", 1), batch.get("last", 1)))
    if state["stage"] == "write":
        ch = state["chapter"]
        print("章：第 %d 章，步骤 %s（%s）" % (ch["n"], ch["step"], STEP_NAMES.get(ch["step"], "")))
    print("已记账：%d 章" % len(ledger["chapters"]))
    history = state.get("history", [])
    if history:
        last = history[-1]
        print("最近一步：%s %s" % (last.get("at"), last.get("note")))
    return 0


def cmd_next(ctx, args):
    print_action(plan_action(ctx))
    return 0


def cmd_done(ctx, args):
    ok, msgs = advance(ctx, getattr(args, "force", False))
    for msg in msgs:
        print(msg)
    if ok:
        print("继续执行：%s" % script_cmd(ctx, "next"))
    return 0 if ok else 1


def cmd_approve(ctx, args):
    state = ctx.load_state()
    if state["stage"] != "approve":
        raise NovelError("现在的阶段是「%s」，不在人审章纲这一步，不需要 approve。" % state["stage"])
    return cmd_done(ctx, args)


def cmd_check(ctx, args):
    what = args.what
    if what == "standing":
        errors = check_standing(ctx)
    elif what == "opening":
        errors = check_opening(ctx)
    elif what == "outline":
        state = ctx.load_state()
        batch = state["batch"]
        errors, warnings = validate_cards(all_cards(ctx, state["volume"]), ctx.load_ledger(), ctx.cfg, batch["first"], batch["last"])
        for w in warnings:
            print("提醒：" + w)
    elif what == "ledger":
        errors = check_ledger(ctx)
    elif what == "chapter":
        if args.n is None:
            raise NovelError("check chapter 要给章号，例如：check chapter 3")
        items = check_chapter(ctx, args.n)
        fails, warns = write_check_report(ctx, args.n, items)
        print(read_text(ctx.check_file(args.n)).rstrip())
        print("报告已写入 %s" % ctx.check_file(args.n))
        return 1 if fails else 0
    else:
        raise NovelError("check 后面只能跟 standing、opening、outline、chapter N、ledger。")
    for e in errors:
        print("不通过：" + e)
    if not errors:
        print("通过。")
    return 1 if errors else 0


def cmd_render(ctx, args):
    render_views(ctx)
    print("账本视图已重新渲染：%s" % (ctx.book / "ledger"))
    return 0


def cmd_stats(ctx, args):
    state = ctx.load_state()
    batch = state["batch"]
    print(batch_stats_text(ctx.load_ledger(), ctx.cfg, batch["first"], batch["last"]))
    return 0


def cmd_export(ctx, args):
    existing = sorted(int(p.stem) for p in (ctx.book / "chapters").glob("[0-9][0-9][0-9][0-9].md"))
    if not existing:
        raise NovelError("chapters/ 下还没有正文。")
    first = args.start if args.start is not None else existing[0]
    last = args.end if args.end is not None else existing[-1]
    parts = []
    for n in existing:
        if n < first or n > last:
            continue
        parsed = parse_chapter(read_text(ctx.chapter_file(n)))
        title = "第%d章 %s" % (n, parsed["title"]) if parsed["title_line"] else "第%d章" % n
        parts.append(title.strip() + "\n\n" + chapter_body_text(parsed) + "\n")
    if not parts:
        raise NovelError("第%d至%d章范围内没有正文。" % (first, last))
    state = ctx.load_state()
    out = Path(args.out) if args.out else ctx.book / "export" / ("%s-%s-%s.txt" % (safe_filename(state.get("book", "book")), p4(first), p4(last)))
    write_text(out, "\n\n".join(parts))
    print("已导出 %d 章到 %s" % (len(parts), out.resolve()))
    return 0


def run_runner(ctx, prompt, log, resume=False):
    template = ctx.cfg.get("runner", "")
    if resume and str(ctx.cfg.get("runner_resume", "")).strip():
        template = ctx.cfg["runner_resume"]
    cmd = template.replace("{prompt}", str(prompt)).replace("{book}", str(ctx.book))
    log.append("执行：%s" % cmd)
    try:
        proc = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=ctx.cfg.get("runner_timeout", 1800))
    except subprocess.TimeoutExpired:
        log.append("超时。")
        return False
    output = proc.stdout.decode("utf-8", errors="replace") if proc.stdout else ""
    name = Path(prompt).name.replace(".prompt.md", "")
    write_text(ctx.book / "run" / (name + ".runner.log"), output)
    if proc.returncode != 0:
        log.append("无头命令返回码 %d，输出见 run/%s.runner.log" % (proc.returncode, name))
        return False
    return True


def cmd_run(ctx, args):
    if not str(ctx.cfg.get("runner", "")).strip():
        raise NovelError("config.json 里的 runner 是空的。请填一个含 {prompt} 的无头命令模板，例如：claude -p \"读取 {prompt} 并严格执行其中的指令\"")
    until = args.until
    for _ in range(1000):
        state = ctx.load_state()
        action = plan_action(ctx, state)
        print_action(action)
        if action["kind"] == "human":
            print("已停下：这一步需要人来做。")
            return 0
        for attempt in (1, 2):
            log = []
            resume = action["step"] == "revise"
            ok = all(run_runner(ctx, prompt, log, resume) for prompt, _ in action["packs"])
            for line in log:
                print(line)
            if action["kind"] == "gate":
                break
            if ok:
                done_ok, msgs = advance(ctx, False)
            else:
                done_ok, msgs = False, ["不通过：无头命令执行失败。"]
            for msg in msgs:
                print(msg)
            if done_ok:
                break
            if any("【阻断】" in m or "【需裁决】" in m for m in msgs):
                print("已停下：需要人来处理上面的【阻断】或【需裁决】。")
                return 2
            if attempt == 2:
                print("已停下：重试一次后仍未通过。")
                return 1
            print("第 1 次未通过，重试一次。")
        if action["kind"] == "gate":
            gate_ok, msgs = advance(ctx, False)
            if not gate_ok:
                print("已停下：三份冷读已生成，请人对照冷读结果填写 %s 的判定，然后执行 done。" % ctx.gate_file())
                return 0
            for msg in msgs:
                print(msg)
        if until == "step":
            return 0
        new_state = ctx.load_state()
        if until == "chapter" and action["step"] == "commit":
            return 0
        if until == "batch" and action["stage"] == "audit" and new_state["stage"] != "audit":
            return 0
    print("已停下：循环次数过多。")
    return 1


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def locate_book(args):
    if getattr(args, "book", None):
        return Path(args.book)
    env = os.environ.get("NOVEL_BOOK")
    if env:
        return Path(env)
    books = Path.cwd() / "books"
    if books.is_dir():
        found = [p for p in books.iterdir() if p.is_dir() and (p / "state.json").exists()]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise NovelError("books/ 下有多本书（%s），请用 --book 指定。" % "、".join(p.name for p in found))
    raise NovelError("找不到书目录。请用 --book PATH 指定，或设置环境变量 NOVEL_BOOK，或在含 books/ 的目录下执行。")


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--book", default=argparse.SUPPRESS, help="书目录")
    common.add_argument("--skill", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(prog="novel.py", description="小说智能体驱动脚本", parents=[common])
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("init", parents=[common], help="建书目录")
    p.add_argument("name")
    p.add_argument("--platform", default="fanqie")
    p.add_argument("--dir", default=None)
    sub.add_parser("status", parents=[common], help="当前状态")
    sub.add_parser("next", parents=[common], help="生成下一步的提示词包")
    p = sub.add_parser("done", parents=[common], help="校验当前步骤并推进")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("approve", parents=[common], help="批准本批章纲")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("check", parents=[common], help="单独校验")
    p.add_argument("what", choices=["standing", "opening", "outline", "chapter", "ledger"])
    p.add_argument("n", nargs="?", type=int)
    sub.add_parser("render", parents=[common], help="重新渲染账本视图")
    sub.add_parser("stats", parents=[common], help="当前批统计")
    p = sub.add_parser("run", parents=[common], help="无头执行")
    p.add_argument("--until", choices=["step", "chapter", "batch"], default="batch")
    p = sub.add_parser("export", parents=[common], help="导出可发布正文")
    p.add_argument("--from", dest="start", type=int, default=None)
    p.add_argument("--to", dest="end", type=int, default=None)
    p.add_argument("--out", default=None)
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0
    skill = getattr(args, "skill", None) or os.environ.get("NOVEL_SKILL") or Path(__file__).resolve().parent.parent
    try:
        if args.cmd == "init":
            return cmd_init(args, skill)
        ctx = Ctx(skill, locate_book(args))
        handler = {"status": cmd_status, "next": cmd_next, "done": cmd_done, "approve": cmd_approve,
                   "check": cmd_check, "render": cmd_render, "stats": cmd_stats, "run": cmd_run,
                   "export": cmd_export}[args.cmd]
        return handler(ctx, args)
    except NovelError as error:
        print("错误：%s" % error)
        return 2


if __name__ == "__main__":
    sys.exit(main())
