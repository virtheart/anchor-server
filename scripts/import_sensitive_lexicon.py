"""把 Sensitive-lexicon 词库按分类导入 `moderation_keywords`。

用法（在 anchor-server 目录）：

    uv run python scripts/import_sensitive_lexicon.py --dry-run   # 先看会导入多少
    uv run python scripts/import_sensitive_lexicon.py             # 真正写入

词库文件随仓库放在 `data/sensitive-lexicon/`（MIT，来源
https://github.com/konsheng/Sensitive-lexicon），这样镜像里自带词表，
在容器里直接跑就行，不用联网。

去重是**全表唯一**：脚本按下面的顺序导入，同一个词先被谁收走就归谁。
所以越靠前的分类优先级越高 —— 色情/暴恐这类硬指标排在通用大表前面。
重复跑是幂等的。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.db import SessionLocal
from app.services.moderation.categories import category_label
from app.services.moderation.importer import import_words, split_lines

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "sensitive-lexicon"
NOTE = "Sensitive-lexicon (MIT)"

# (分类, 等级, 文件名)。顺序即优先级。
FILES: tuple[tuple[str, str, str], ...] = (
    # 色情：命中直接拒绝，昵称里出现基本没有正当理由。
    ("porn", "block", "色情类型.txt"),
    ("porn", "block", "色情词库.txt"),
    # 暴恐、违禁。
    ("violence", "block", "暴恐词库.txt"),
    ("illegal", "block", "涉枪涉爆.txt"),
    # 涉政：合规要求必须拦。
    ("politics", "block", "政治类型.txt"),
    ("politics", "block", "反动词库.txt"),
    ("politics", "block", "GFW补充词库.txt"),
    ("politics", "block", "新思想启蒙.txt"),
    ("politics", "block", "民生词库.txt"),
    ("politics", "block", "贪腐词库.txt"),
    ("politics", "block", "COVID-19词库.txt"),
    # 广告导流：网址只保留主机名。
    ("ad", "block", "广告类型.txt"),
    ("ad", "block", "非法网址.txt"),
    # 通用大表放最后，且只转人工不直接拒：词条宽泛，误伤成本高。
    ("unhealthy", "review", "其他词库.txt"),
    ("unhealthy", "review", "补充词库.txt"),
    ("unhealthy", "review", "网易前端过滤敏感词库.txt"),
    ("unhealthy", "review", "零时-Tencent.txt"),
    ("unhealthy", "review", "微信输入法内置词库26.11.7.txt"),
)


async def run(*, dry_run: bool) -> int:
    if not DATA_DIR.exists():
        print(f"词库目录不存在：{DATA_DIR}")
        return 1
    missing = [name for _, _, name in FILES if not (DATA_DIR / name).exists()]
    if missing:
        print("缺少词库文件：" + "、".join(missing))
        return 1

    totals = {"total": 0, "created": 0, "duplicated": 0, "invalid": 0}
    async with SessionLocal() as db:
        for category, level, name in FILES:
            words = split_lines((DATA_DIR / name).read_text(encoding="utf-8"))
            result = await import_words(
                db,
                category=category,
                words=words,
                level=level,
                note=NOTE,
                source="builtin",
            )
            if not dry_run:
                await db.commit()
            for key in totals:
                totals[key] += getattr(result, key)
            print(
                f"{category_label(category):8s} {name:28s} "
                f"读入 {result.total:6d} 新增 {result.created:6d} "
                f"重复 {result.duplicated:6d} 无效 {result.invalid:5d}"
            )
        if dry_run:
            # 预演也照常插一遍再整体回滚：跨文件去重与真实导入完全一致，
            # 不会像只查不写那样把后面的重复词也算成新增。
            await db.rollback()

    action = "将新增" if dry_run else "已新增"
    print(
        f"\n合计：读入 {totals['total']} 行，{action} {totals['created']} 条，"
        f"重复跳过 {totals['duplicated']} 条，无效丢弃 {totals['invalid']} 条"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="只统计不写库"
    )
    args = parser.parse_args()
    return asyncio.run(run(dry_run=args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
