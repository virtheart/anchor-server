"""昵称 / 头像审核。

- [normalize] 把文本塌缩成可比较的形态，抹平全半角、繁简、零宽字符与符号插入
- [keywords] 词库匹配与正则规则，产出命中结果
- [builtin_keywords] 随代码发布的内置词库种子
"""

from app.services.moderation.keywords import (
    KeywordHit,
    RuleHit,
    evaluate_text,
    match_keywords,
    match_rules,
)
from app.services.moderation.normalize import normalize, strip_invisible

__all__ = [
    "KeywordHit",
    "RuleHit",
    "evaluate_text",
    "match_keywords",
    "match_rules",
    "normalize",
    "strip_invisible",
]
