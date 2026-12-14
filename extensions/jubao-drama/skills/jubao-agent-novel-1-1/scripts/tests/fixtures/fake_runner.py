#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试用的假执行者：按提示词包的文件名，把预先写好的产出放到产出路径。

用法：fake_runner.py <提示词包路径> <书目录>
它同时充当 novel.py run 的无头命令和测试里手工模拟模型输出的工具。
"""
import re
import shutil
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "outputs"


def produce(prompt_name, book):
    """prompt_name 形如 0001-draft、batch-01-plan、coldread-title。"""
    book = Path(book)

    def copy(src, rel):
        dst = book / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(OUT / src), str(dst))

    if prompt_name == "vol-01-plan":
        copy("vol-01.md", "outline/vol-01.md")
    elif prompt_name == "batch-01-plan":
        dst = book / "outline" / "vol-01-chapters.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        old = dst.read_text(encoding="utf-8") if dst.exists() else "# 第 1 卷章纲\n\n"
        new = (OUT / "cards-batch-01.md").read_text(encoding="utf-8")
        if "## 第0001章" not in old:
            with open(str(dst), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(old + new)
    elif prompt_name == "batch-01-audit":
        copy("batch-01.md", "reports/batch-01.md")
    elif prompt_name.startswith("coldread-"):
        copy(prompt_name + ".md", "reviews/%s.md" % prompt_name)
    else:
        match = re.match(r"^(\d{4})-(brief|draft|review|revise|commit)$", prompt_name)
        if not match:
            raise SystemExit("fake_runner 不认识这个提示词包：%s" % prompt_name)
        num, step = match.group(1), match.group(2)
        if step == "brief":
            copy("%s-brief.md" % num, "briefs/%s.md" % num)
        elif step == "draft":
            copy("%s-draft.md" % num, "chapters/%s.md" % num)
        elif step == "review":
            copy("%s-review.md" % num, "reviews/%s.review.md" % num)
        elif step == "revise":
            copy("%s-final.md" % num, "chapters/%s.md" % num)
            copy("%s-revise.md" % num, "reviews/%s.revise.md" % num)
        elif step == "commit":
            copy("%s.ledger.json" % num, "run/%s.ledger.json" % num)


def main():
    prompt, book = sys.argv[1], sys.argv[2]
    if not Path(prompt).exists():
        raise SystemExit("提示词包不存在：%s" % prompt)
    produce(Path(prompt).name.replace(".prompt.md", ""), book)
    return 0


if __name__ == "__main__":
    sys.exit(main())
