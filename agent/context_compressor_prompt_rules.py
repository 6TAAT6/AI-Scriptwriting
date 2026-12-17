"""长对话压缩摘要的诚实假设规则与分栏文本（移植自 Hermes Agent v1.0.6）。

对话压缩常会先删掉限定词（“可能”“推测”“尚未确认”），导致未核实的假设被硬化成既成事实，
或彻底丢失排查/设定线索。将不确定推断显式归入 ``## Unverified / Working Hypotheses`` 分栏，
且仅注入摘要器提示词（不碰系统提示词前缀），完全不破坏提示词缓存。
"""

from __future__ import annotations

UNVERIFIED_SECTION_HEADING = "## Unverified / Working Hypotheses"

EPISTEMIC_STANCE_RULE = (
    "Never restate an uncertain claim (suspicion, hypothesis, unverified inference) as fact: list "
    f'each under {UNVERIFIED_SECTION_HEADING} as "UNVERIFIED: <claim> — <basis>". '
)

UNVERIFIED_HYPOTHESES_SECTION = f"""

{UNVERIFIED_SECTION_HEADING}
[UNVERIFIED: <claim> — <basis so far>, one per line. If none, write "None."]"""
