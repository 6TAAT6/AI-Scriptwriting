# 小说智能体数据与稿件结构契约（SPEC）

本文件定义小说 AgentV1.1 各创作阶段的数据字段与稿件结构约定。在 Studio 工作区环境中，所有设定、人物与章节末态账本统一持久化于 `drama_story_bible`，所有面向作者的设定档案、总纲、卷纲、章纲、章节正文、审查/冷读与批次报告统一通过 `drama_agent_document` 保存为独立版本（无需本地文件系统目录或命令行脚本）。下文中出现的逻辑模块名（如 `canon`、`world`、`outline`、`ledger`）对应设定库分类或稿件类型。

## 0. 名词

- `SKILL`：本技能包根目录（用 `skill_view` 按 `file_path` 读取子模块）。
- 字数：一律指去掉空白后的字符数。
- 章号：正文标题写「第1章 章名」。

## 1. 逻辑分层与宿主存储映射

- **常驻设定层（存入 `drama_story_bible`，合计控制在 4500 字内）：**
  - 正典（`canon`，800 字内）、世界规则与力量体系（`world`，2000 字内）、文风契约（`style`，1000 字内）、平台档案（`platform`，700 字内）。
- **大纲与企划层（通过 `drama_agent_document` 保存）：**
  - 书名简介与卖点梗概（`pitch`，`kind="document"`）、全书总纲（`book`，2000 字内，`kind="outline"`）、分卷卷纲（`vol-NN`，3000 字内，`kind="outline"`）、分批章纲卡（`vol-NN-chapters`，`kind="outline"`）。
- **动态账本层（随每章定稿更新入 `drama_story_bible`）：**
  - 专名表、人物固定卡与当前状态、已发生事实、时间线、未了事项（钩子/承诺/疑问/倒计时/压抑）、伏笔埋收进度、信息差与备用种子。
- **章节与报告交付层（通过 `drama_agent_document` 流式写出并用 `from_reply=true` 保存）：**
  - 单章纯正文（`kind="novel"`，不混入内部申报标记）、开篇冷读闸门与批次复盘报告（`kind="analysis"`）。

## 2. 创作阶段状态顺序

`stage` 阶段顺序：

```text
opening → vol-plan → plan → approve → write → audit → plan → …
                                              └→（卷末）vol-plan → plan → …
```

`write` 阶段内 `chapter.step` 的顺序：

```text
brief → draft → review → revise → commit
```

全书第 1 章在 `revise` 和 `commit` 之间多一步 `gate`（开书闸门）。

`history` 每完成一步追加一条 `{"stage","chapter","step","at","note"}`。

## 3. config.json

```json
{
  "platform": "fanqie",
  "chapter_chars": [2200, 2600],
  "chapter_chars_float": 200,
  "open_with_dialogue": true,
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
  "prose_check": "fail"
}
```

以上阈值作为章节规划、撰写、自检与批次复盘的统一量化标准（批报告字数上限默认 800 字）。

## 4. 常驻层与大纲

开书收尾时所有设定字段均须与作者敲定填实，不得遗留任何 `（待填）` 空白占位。

卖点梗概（`pitch`，`kind="document"`）必须包含这些二级标题：`## 一句话高概念`、`## 书名`、`## 简介`、`## 卖点词`、`## 搜索词`、`## 主角记忆点`。一句话高概念要说清谁、什么反差、什么钩子。

全书总纲（`book`，`kind="outline"`）必须包含：`## 一句话故事`、`## 主线目标`、`## 核心冲突`、`## 结局`、`## 起承转合`、`## 分卷表`、`## 核心伏笔`、`## 主角弧光`。

分卷卷纲（`vol-NN`，`kind="outline"`）必须包含：`## 卷目标`、`## 反派层级`、`## 节拍表`、`## 时间线`、`## 情绪曲线`、`## 伏笔规划`、`## 信息差规划`，并且注明本卷章节范围：

```text
- 章节范围：1-50
```

本卷章数偏离 `book_plan.volume_chapters` 范围时须向作者提示说明。

## 5. 章纲卡

文件 `outline/vol-NN-chapters.md`。每章一张卡，格式固定。键和值之间用全角冒号 `：`，并列项用顿号 `、`，同一行内的分栏用全角竖线 `｜`，同一行内的多项用全角分号 `；`。

```text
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
```

一共 21 个键。`升级` 必须正好出现 2 次，`禁区` 出现 1 次以上，其余各 1 次。`物品`、`伏笔`、`桥段` 的值可以是 `无`。

校验规则：

1. 21 个键齐全，出现次数符合上面的要求。
2. `单元` 的格式是 `单元名｜x/y`，y 在 `unit_len` 范围内，x 在 1 到 y 之间。x 大于 1 时，上一张卡的单元名应相同且序号是 x−1，否则给出警告。
3. `信息翻转`、`关系翻转`、`代价翻转` 三行都要有 `｜筹码：` 这一栏且不为空。三次反转必须由前文埋过的筹码触发。
4. `爽点` 用分号分成正好 3 项，第一项以 `主｜` 开头，后两项以 `小｜` 开头，每项是 `主或小｜类型｜内容`。
5. `爆点` 只能是 `无`、`小爆点`、`大爆点`。本批（`boom.small_every` 章）内至少有一章不是 `无`。截至本批最后一章，最近 `boom.big_every` 章内没有 `大爆点` 且章号已达到 `boom.big_every`，判不通过。
6. `情绪` 的第二栏是 1 至 5 的整数。
7. `线` 只能是 `主线`、`感情线`、`世界观`。
8. `人物` 里每个名字要么在账本专名表里，要么带 `（新）` 后缀。
9. `伏笔` 用分号分隔多项。每项是 `埋 新｜类型｜层级｜内容｜拟第N章收`、`养 P0001`、`收 P0001` 三种之一。`养` 和 `收` 的编号必须在账本里存在且未回收。`收` 时蓄力次数未达到 `foreshadow_min_touches` 给出警告。
10. `钩子` 第一栏只能是这十种之一：`突然揭示`、`紧急危机`、`未完成动作`、`身份反转`、`两难选择`、`关键线索`、`倒计时`、`威胁或承诺`、`离奇消失`、`言外之意`。任何一章的钩子类型不得与它前面 `hook_window − 1` 章内的任何一章相同。
11. 本批章号连续，且等于 `state.batch` 的范围。

补充约定：

- 前面的卡里标过 `（新）` 的名字，同一批后面的卡可以直接用，不必再标。
- 同一批里新埋的伏笔还没有编号，后面的卡要养或收它时写 `养 新｜内容`、`收 新｜内容`，内容与 `埋 新` 那一项的内容栏一致。
- 爆点规则按「截至本批最后一章的最近 N 章」判，章号不足 N 时不判。

## 6. 任务书

文件 `briefs/NNNN.md`，不超过 `brief_max` 字，必须有五个二级标题：

```text
## 1 本章目标与节点
## 2 接住上章
## 3 出场人物
## 4 设定与事实
## 5 伏笔情绪与落点
```

关键材料查不到时，在对应位置写一行以 `【阻断】` 开头的说明。脚本见到 `【阻断】` 即判任务书不通过，编排者应停下问人。

## 7. 章节正文与新事实记账

面向作者流式写出并保存为 `kind="novel"` 的章节正文结构：

```text
第1章 章名

正文段落……

【姓名】林渊
【境界】练气一层

正文段落……
```

- 第一行是章标题行（如 `第1章 章名`）。
- 系统面板用清晰的网文正文排版写出，不带内部 `:::panel` 或 `:::` 标记。
- 正文回复中不附带内部新事实申报块或建议卡片；本章新增的人物、地点、物品、功法、势力、规则、数值、关系、时间与备用种子统一在章节保存完成后的 `commit` 步骤核对并写入 `drama_story_bible`。
- 正文字数算标题行之后的全部非空白字符（面板内的字计入）。

## 8. 正文硬性自检清单

章节定稿保存前必须完成以下硬性自检，逐条达标：

```text
FAIL｜破折号｜第12段｜他停了一下——然后……
WARN｜段落偏长｜第7段｜186 字
```

FAIL 项：

- 字数低于 `chapter_chars[0] − chapter_chars_float` 或高于 `chapter_chars[1] + chapter_chars_float`。按默认值就是低于 2000 或高于 2800。
- `open_with_dialogue` 为真时，正文第一段不是以前引号 `“` 开头。每章必须以一句对话开场。
- 没有章标题行。
- 出现破折号 `—`、`——`、`–`。
- 正文出现英文双引号 `"` 或英文单引号成对包裹的对白。
- 引号不配对。
- 出现装饰符号 `★ ☆ ♥ ♡ △ ▲ √ ● ◆ ■ ※`。
- 单段超过 `para_max` 字。
- 连续 `short_para_run` 段都不足 `short_para_len` 字（面板除外，纯对白段除外）。
- 半角标点 `, . ? ! : ;` 紧邻汉字。
- human-writing 的 `check_prose.py` 报出的失败项，前缀 `[human-writing]`。`prose_check` 为 `warn` 时降为 WARN，为 `off` 时不跑。
- 第 1 章：出现的人物名超过 `max_person_names`，或地点名超过 `max_place_names`。

WARN 项：

- 字数在浮动范围内但不在 `chapter_chars` 的目标区间内。
- 单段超过 `para_target` 字。
- 汉字与数字、字母之间有空格。
- 章纲卡 `人物` 里的人没在正文出现。
- 账本里已有的人物在正文出现，但章纲卡没列。
- 与已知专名只差一个字的疑似错名（只查 3 字及以上的专名）。
- 第 1 章：连续不含对白的叙述超过 `max_narration_run` 字。
- human-writing 脚本的警告项。

报告最后一行是汇总：`SUMMARY｜FAIL 2｜WARN 3`。

## 9. 审查报告

文件 `reviews/NNNN.review.md`：

```text
# 第1章审查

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
```

- `## 结论` 下必须有这 7 行，每行的值是 `通过` 或 `问题N个`。
- 每个问题的标题是 `### 序号 [阻断] 类别` 或 `### 序号 [一般] 类别`，类别是这 7 项之一。下面四行都要有：`位置`、`原文`、`账本`、`修法`。文风类问题的第三行改用 `依据`，写命中了改稿清单的哪一条。`原文` 必须是正文里能找到的原句片段。
- 文风类问题一律标 `[一般]`，由审查员对照 `references/revision-checklist.md` 的人工判断项找出。脚本已经报过的 FAIL 项审查员不必重复列。
- 没有问题时 `## 问题` 下写 `无`。
- 七行结论里的问题数之和必须等于下面的问题条数。
- 「章纲覆盖」一项包括：开场第一句是否带冲突或信息差，两次升级和三种反转是否都写到并由章纲卡写明的筹码触发，一个主爽点和两个小爽点是否兑现，是否每 300 到 500 字有一个翻页点，章末钩子的类型是否与章纲卡一致。

## 10. 改稿说明

逐条回应审查问题和硬性自检 FAIL 项：

```text
- 审查1：已改｜第14段改为摸空了的怀
- 硬性FAIL 破折号 第12段：已改
- 审查3：【需裁决】按修法改会和第5章冲突，需要人决定
```

出现 `【需裁决】` 时不能直接定稿，须交由作者明确拍板后再继续。审查报告里的每个问题都要有一行以 `- 审查N` 开头的回应。

审查零问题且硬性自检零 FAIL 时，`revise` 步自动跳过，直接输出定稿并保存。

改稿由主会话结合原任务书与章纲卡定向修改命中处；找问题的始终是独立审查子代理与硬性自检清单，改稿只执行定点修正。

## 11. 章节记账要素（写入 `drama_story_bible`）

每章定稿保存后（第 1 章须先完成开篇九项闸门），主会话核对本章实际发生的变化，将核心设定变更通过 `drama_story_bible(action="propose")` 提交作者确认，将时间线、末态摘要、地点、次要人物与伏笔/事实/未了事项通过 `drama_story_bible(action="record")` 直接持久化。记账内容覆盖以下结构化要素：

```json
{
  "chapter": 1,
  "summary": "100 到 150 字的本章摘要",
  "timeline": {"anchor": "入门第三日清晨", "delta": "距上章一夜", "countdown": "距外门考核还有三日"},
  "emotion": {"type": "憋屈", "intensity": 3},
  "strand": "主线",
  "names_new": [
    {"name": "赵管事", "type": "人物", "aliases": ["赵扒皮"], "note": "外门杂役院管事"}
  ],
  "characters": [
    {
      "name": "林渊",
      "fixed_card": "",
      "state": {"位置": "外门杂役院", "境界": "练气一层", "持有物": "旧护腕", "伤势": "无", "与主角关系": "本人", "已知秘密": "无", "其他": ""},
      "log": "被赵管事克扣灵石，记下这笔账"
    }
  ],
  "facts": [
    {"subject": "外门考核", "fact": "每三月一次，未到练气二层者送往矿脉", "quote": "未到练气二层的，一律送去黑煞矿脉"}
  ],
  "facts_void": [],
  "threads_new": [
    {"type": "压抑", "content": "赵管事当众克扣林渊灵石"}
  ],
  "threads_closed": [],
  "foreshadow_new": [
    {"type": "情绪", "level": "支线", "content": "师姐的旧护腕", "carrier": "旧护腕", "emotion": "心疼", "payoff_chapter": 30}
  ],
  "foreshadow_touch": [
    {"id": "P0001", "action": "养", "note": "发现护腕内侧缝过三次"}
  ],
  "secrets_new": [
    {"archetype": "实力伪装", "truth": "师姐其实是内门弟子", "knowers": ["师姐"], "deceived": [{"who": "林渊", "believes": "她是普通杂役"}], "reader_knows": false, "why_unspoken": "师姐奉命暗查外门", "reveal_chapter": 40}
  ],
  "secrets_update": [
    {"id": "S0001", "add_knowers": ["林渊"], "status": "已揭晓", "note": ""}
  ],
  "tropes_used": ["扮猪吃虎"],
  "undeclared": ["正文出现「黑煞矿脉」，写手未申报"],
  "seeds_new": ["药田边那口井夜里有回声"]
}
```

字段规则：

- `chapter` 必须等于 `state.chapter.n`。
- `summary` 长度 60 至 200 字。
- `timeline.anchor` 非空。
- `emotion.intensity` 是 1 至 5。`strand` 取 `主线`、`感情线`、`世界观`。
- `characters[].name` 必须在专名表里（含本补丁的 `names_new`），类型是 `人物`。新角色必须给 `fixed_card`（Markdown 文本，写性格、心理、说话倾向、辨识技法、弧光），老角色的 `fixed_card` 留空串表示不改。`state` 整体覆盖旧状态，七个键都要有。`log` 追加到变更日志。
- `facts[].quote` 必须是本章正文里原样能找到的片段（比对时忽略空白），不超过 40 字。这是防止记账员自己编事实的硬校验。
- `facts_void` 列出要作废的事实编号，编号必须存在。
- `threads_new[].type` 取 `钩子`、`承诺`、`疑问`、`倒计时`、`压抑`。`threads_closed` 的编号必须存在且未了结。
- `foreshadow_new[].type` 取 `情节`、`情绪`、`信息差`，`level` 取 `核心`、`支线`、`装饰`，`payoff_chapter` 必须大于本章号。类型是 `情绪` 时 `carrier` 和 `emotion` 必填。
- `foreshadow_touch[].action` 取 `养` 或 `收`，编号必须存在且状态不是 `已回收`、`作废`。`收` 时蓄力次数（含埋设那次不算，只数 `养`）少于 `foreshadow_min_touches[level]` 时须提示作者确认是否提前回收。
- `secrets_new[].archetype` 是 16 种原型之一或 `其他`，`why_unspoken` 非空。
- 除 `chapter`、`summary`、`timeline`、`emotion`、`strand` 外，其余键都可以省略或给空数组。

## 12. 设定库账本状态规则

设定库（`drama_story_bible`）中维护的动态账本逻辑结构示例：

```json
{
  "names": [{"name": "", "type": "", "aliases": [], "note": "", "first_chapter": 1}],
  "characters": {"林渊": {"fixed_card": "", "state": {}, "state_chapter": 1, "log": [{"chapter": 1, "text": ""}]}},
  "facts": [{"id": "F0001", "chapter": 1, "subject": "", "fact": "", "quote": "", "status": "有效"}],
  "timeline": [{"chapter": 1, "anchor": "", "delta": "", "countdown": ""}],
  "threads": [{"id": "T0001", "chapter": 1, "type": "", "content": "", "status": "未了", "closed_chapter": null}],
  "foreshadow": [{"id": "P0001", "type": "", "level": "", "content": "", "carrier": "", "emotion": "", "planted_chapter": 1, "payoff_chapter": 30, "touches": [{"chapter": 5, "note": ""}], "status": "已埋", "closed_chapter": null}],
  "secrets": [{"id": "S0001", "archetype": "", "truth": "", "knowers": [], "deceived": [], "reader_knows": false, "why_unspoken": "", "reveal_chapter": 40, "status": "保密中", "chapter": 1}],
  "tropes_used": [{"chapter": 1, "trope": ""}],
  "chapters": {"1": {"summary": "", "emotion": {"type": "", "intensity": 3}, "strand": "", "chars": 2300, "blockers": 0, "issues": 0, "check_fail": 0, "check_warn": 0, "undeclared": 0, "change_ratio": 0.0, "title": ""}}
}
```

- 伏笔状态：`已埋` → 第一次 `养` 后变 `蓄力中` → `收` 后变 `已回收`。
- 伏笔紧急度按 `当前章号 ÷ payoff_chapter × 层级权重` 核算：当前章号大于 `payoff_chapter` 且未回收标 `超期`，比值达到 0.8 标 `临近`，其余 `正常`。
- 类型为 `压抑` 的未了事项，超过 `suppress_max_chapters` 章未了结标 `超期`。

## 13. 子代理审读与阶段材料切分

在 Studio 工作区中，编排者使用 `delegate_task` 启动独立上下文只读子代理（如章节独立审查 `review`、开篇盲测冷读 `gate`）时，在子任务 `context` 中直接装入该步骤所需材料切片：

| 步骤 | 角色模块 | 交付形态 |
| --- | --- | --- |
| vol-plan | `agents/planner.md` | 流式写出卷纲并用 `drama_agent_document` 保存 `kind="outline"` |
| plan | `agents/planner.md` | 流式写出本批章纲并用 `drama_agent_document` 保存 `kind="outline"` |
| brief & draft | `agents/compiler.md`、`agents/writer.md` | 按章纲与设定库切片撰写章节初稿 |
| review | `agents/reviewer.md` | 优先通过 `delegate_task` 独立审稿，输出七维问题清单 |
| revise | `agents/reviser.md` | 定向修改命中处，流式写出定稿并保存 `kind="novel"` |
| gate | `agents/coldreader.md` | 仅第 1 章：用 `delegate_task` 在无设定盲测下冷读书名、简介、首章，完成九项闸门判定 |
| commit | `agents/keeper.md` | 将本章新事实、人物状态与伏笔变化更新至 `drama_story_bible` |
| audit | `agents/auditor.md` | 每批 10 章流式写出批报告并保存 `kind="analysis"` |

子任务材料切分原则：
- 冷读子代理（`gate`）严禁传入任何设定、大纲或作者意图，只传书名、简介或第 1 章正文，确保真实读者第一眼盲测；
- 独立审稿子代理（`review`）传入本章初稿、本章章纲及相关的常驻设定与人物当前状态。

各步骤装入的材料：

- **vol-plan**：planner 指令、`references/planning.md`、`references/foreshadow.md`、`references/info-gap.md`、常驻层四个文件、`pitch.md`、`book.md`、上一卷卷纲（若有）、上一卷最后一份批报告（若有）、伏笔视图、信息差视图、未了事项视图、专名表。
- **plan**：planner 指令、`references/planning.md`、`references/foreshadow.md`、`references/info-gap.md`、`references/hooks.md`、`references/tropes.md`、常驻层四个文件、`book.md`、本卷卷纲、上一批最后 3 张章纲卡、最近 10 章摘要、伏笔视图、信息差视图、未了事项视图、专名表、最近 20 章出场人物的当前状态、`seeds.md`、最近 `trope_cooldown` 章用过的桥段、上一份批报告、本批章号范围。
- **brief**：compiler 指令、本章章纲卡、下一章章纲卡的 `开场` 行、`canon.md`、`world.md`、章纲卡点名人物的固定卡与当前状态、与点名专名有关的事实（每个专名最近 15 条有效事实）、涉及这些人物的信息差、全部未了事项、章纲卡引用的伏笔以及所有 `临近`、`超期` 的伏笔、时间线最近 3 行、前 3 章摘要、上一章正文结尾 `prev_tail` 字。
- **draft**：writer 指令、`references/writer-rules.md`、`vendor/human-writing/references/fiction.md`、常驻层四个文件、本章任务书、上一章正文结尾 `prev_tail` 字。
- **review**：reviewer 指令、`references/revision-checklist.md`、本章正文、本章章纲卡、本章任务书、`canon.md`、`world.md`、`style.md`、与 brief 相同的账本切片、脚本检查报告。第 1 章另加 `references/opening-gate.md`。
- **revise**：reviser 指令、`references/revision-checklist.md`、`vendor/human-writing/references/revision.md`、`style.md`、`platform.md`、本章章纲卡、本章任务书、本章正文、审查报告、脚本检查报告。
- **gate**：coldreader 指令加上只含书名、只含简介、只含第 1 章正文的三份材料，各成一包。
- **commit**：keeper 指令（内含补丁格式）、本章定稿、本章章纲卡、本章任务书、专名表、与 brief 相同的账本切片、全部未回收伏笔、全部保密中的信息差、全部未了事项。
- **audit**：auditor 指令、`canon.md`、`book.md`、本卷卷纲、本批章纲卡、本批各章摘要、脚本算好的本批统计表、`ledger/dashboard.md`、伏笔视图、未了事项视图、`seeds.md`。卷末那一批在任务说明里注明「本批是卷末，另写卷摘要」。

## 14. 批报告

文件 `reports/batch-NN.md`，必须有这四个二级标题：`## 写了什么`、`## 自动处理了什么`、`## 需要你确认什么`、`## 四问`。全文不超过 800 字。

## 15. 开书闸门

文件 `reviews/opening-gate.md`，九行，每行：

```text
- 1 卖点词：通过｜依据一句话
```

九项的名称依次是 `卖点词`、`搜索词`、`书名辨题材`、`简介三要素`、`首章困境与主线`、`首章专名数量`、`首章背景描写`、`首章卡点`、`主角记忆点`。值是 `通过` 或 `不通过`。全部通过（或作者明确确认带项放行）才能进入第 1 章记账。

写 `通过` 的行必须带可回查的段号、原词或冷读原话依据。

## 16. Studio 宿主工具与进度恢复约定

| 宿主工具 | 用途 |
| --- | --- |
| `drama_story_bible` | 维护常驻设定（正典、世界规则、文风、平台参数）与每章末态账本（人物状态、事实、时间线、伏笔、信息差、种子） |
| `drama_agent_document` | `list`/`read` 恢复已保存的大纲与前文章节；`save(..., from_reply=true)` 保存流式写出的设定、大纲、章节正文与报告并生成 Word |
| `delegate_task` | 启动最多 2 个只读独立上下文子代理执行章节挑刺审查或首章盲测冷读 |
| `clarify` | 遇到无法给默认项的关键分歧时向作者单次提问并等待拍板 |
| `todo_list` | 跟踪当前开书、拆纲或单章五步闭环进度 |

恢复会话时，编排者通过 `drama_story_bible(action="list")` 与 `drama_agent_document(action="list")` 自动识别当前所处阶段与最新已保存章号，衔接推进下一步，不依赖本地命令行脚本。
