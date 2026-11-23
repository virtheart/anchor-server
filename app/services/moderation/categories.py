"""词库分类。

`value` 落库（`moderation_keywords.category`），`label` 只给后台看。
顺序即后台展示顺序：检测类在前，官方保留次之，人工维护的放最后。

新增分类只改这里，后台与导入脚本都读同一份定义，避免两边各写一份中文。
"""

from __future__ import annotations

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("porn", "色情内容检测"),
    ("politics", "涉政内容检测"),
    ("illegal", "违禁内容检测"),
    ("violence", "暴恐内容检测"),
    ("unhealthy", "不良内容检测"),
    ("ad", "广告内容检测"),
    ("religion", "宗教内容检测"),
    ("official", "官方保留"),
    ("abuse", "辱骂攻击"),
    ("custom", "自定义"),
)

CATEGORY_LABELS: dict[str, str] = dict(CATEGORIES)
CATEGORY_VALUES: tuple[str, ...] = tuple(value for value, _ in CATEGORIES)

# 一次导入里出现异常值时用它兜底，保证落库的分类一定能在后台筛出来。
DEFAULT_CATEGORY = "custom"


def category_label(value: str) -> str:
    return CATEGORY_LABELS.get(value, value)


def is_valid_category(value: str) -> bool:
    return value in CATEGORY_LABELS
