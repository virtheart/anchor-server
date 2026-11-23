"""官方保留词：不让用户拿官方名义做昵称。

这批词不能靠后台手工维护 —— 新环境一部署就得有，否则上线头几个小时
随便谁都能叫「HostBox 官方客服」。所以放在启动期幂等补齐：每次启动
查一次已有词，缺的补上，重复跑没有副作用。

归属 `official`（官方保留），一律 block。这里没有做迁移，是因为
词表会随产品名调整，放在代码里改一行就生效，比改数据迁移直接。
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.moderation import ModerationKeyword
from app.services.moderation.normalize import normalize

logger = logging.getLogger(__name__)

CATEGORY = "official"
NOTE = "官方保留词"

# 品牌词做子串匹配，`hostbox官方`、`Anchor 待办` 这类变体由基础词覆盖，
# 不必逐条列。英文按小写写，归一化会统一。
OFFICIAL_WORDS: tuple[str, ...] = (
    # 品牌与产品名
    "HostBox",
    "VirtHeart",
    "Anchor",
    "Anchor 待办",
    # 官方身份
    "官方",
    "官方认证",
    "官方账号",
    "官方帐号",
    "官方客服",
    "官方团队",
    "官方助手",
    "官方运营",
    "客服",
    "客服中心",
    "客户服务",
    # 系统身份
    "系统通知",
    "系统消息",
    "系统管理员",
    "超级管理员",
    "管理员",
    # 英文身份词
    "admin",
    "administrator",
    "hostbox support",
    "hostbox team",
    "anchor support",
    "anchor team",
)


async def ensure_builtin_keywords(db: AsyncSession) -> bool:
    """把官方保留词收敛成「一条、official 分类、block」。

    词库导入可能先一步把「官方」「管理员」这类词收进通用分类且只标了 review，
    那样冒充官方的昵称只会转人工，起不到拦截作用。所以这里不只是补缺：

    - 已经有 official 行：把等级改回 block，顺手删掉别的分类里的同名词；
    - 只有别的分类的行：直接改判为 official / block；
    - 一条都没有：插入。

    后台想停用某条就设 enabled=false —— 这里不动 enabled，不会被启动任务推翻。
    """
    wanted = {normalize(word): word for word in OFFICIAL_WORDS if normalize(word)}
    if not wanted:
        return False

    rows = list(
        (
            await db.execute(
                select(ModerationKeyword).where(
                    ModerationKeyword.normalized.in_(list(wanted))
                )
            )
        ).scalars()
    )
    by_word: dict[str, list[ModerationKeyword]] = {}
    for row in rows:
        by_word.setdefault(row.normalized, []).append(row)

    changed = False
    for normalized, word in wanted.items():
        existing = by_word.get(normalized, [])
        primary = next((row for row in existing if row.category == CATEGORY), None)
        if primary is None and existing:
            primary = existing[0]
            primary.category = CATEGORY
            changed = True
        if primary is not None:
            if primary.level != "block":
                primary.level = "block"
                changed = True
            for extra in existing:
                if extra is not primary:
                    await db.delete(extra)
                    changed = True
            continue

        db.add(
            ModerationKeyword(
                word=word,
                normalized=normalized,
                category=CATEGORY,
                level="block",
                gap=0,
                source="builtin",
                note=NOTE,
            )
        )
        changed = True

    if changed:
        await db.flush()
        logger.info("官方保留词已同步（缺失补齐 / 等级收敛）")
    return changed
