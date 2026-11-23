"""按分类批量导入词库。

去重按**归一化后的全表唯一**：同一个词不会同时出现在两个分类里，先导入的分类
占住这个词。重复提交同一批词是幂等的，可以反复跑。

几条入库前的清理规则（宁可少导，也别让昵称被莫名其妙拒掉）：

- 单字词直接丢弃：一个字到处都是，放进昵称几乎必然误伤。
- 超过 64 字的丢弃：列宽就 64，存进去也会被截断成另一个词。
- 网址只留主机名：`https://a.com/x?y=1` → `a.com`；抓不出主机的丢弃。
- 归一化后为空的丢弃（纯符号、零宽字符之类）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.moderation import ModerationKeyword
from app.services.moderation.categories import is_valid_category
from app.services.moderation.normalize import normalize

MAX_WORD_LENGTH = 64
_BATCH = 1000
_SAMPLES = 8

_URL_PREFIX = re.compile(r"^(?:https?://|//)", re.IGNORECASE)
_HOST = re.compile(
    r"^(?:https?://)?([a-z0-9][a-z0-9.\-]{1,62}\.[a-z]{2,12})(?:[/:?#].*)?$",
    re.IGNORECASE,
)


class InvalidCategory(ValueError):
    def __init__(self, category: str) -> None:
        super().__init__(f"未知分类：{category}")
        self.category = category


@dataclass(slots=True)
class ImportResult:
    total: int = 0
    created: int = 0
    duplicated: int = 0
    invalid: int = 0
    samples: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "created": self.created,
            "duplicated": self.duplicated,
            "invalid": self.invalid,
            "samples": self.samples,
        }


def split_lines(text: str) -> list[str]:
    """一行一个词。`#` 开头的行当注释，和词库文件里的分组标题兼容。"""
    words: list[str] = []
    for line in text.splitlines():
        word = line.strip()
        if not word or word.startswith("#"):
            continue
        words.append(word)
    return words


def _clean(raw: str) -> tuple[str, str] | None:
    """返回 (展示词, 归一化词)，不可入库的返回 None。"""
    word = raw.strip()
    if not word:
        return None
    if _URL_PREFIX.match(word) or ("/" in word and "." in word):
        match = _HOST.match(word)
        if match is None:
            return None
        word = match.group(1).lower()
    normalized = normalize(word)
    if len(normalized) < 2 or len(normalized) > MAX_WORD_LENGTH:
        return None
    return word[:MAX_WORD_LENGTH], normalized


def clean_words(words: Iterable[str]) -> tuple[list[tuple[str, str]], ImportResult]:
    """清洗 + 批内去重。批内重复算 duplicated，不重复计 total。"""
    result = ImportResult()
    batch: dict[str, str] = {}
    for raw in words:
        result.total += 1
        cleaned = _clean(raw)
        if cleaned is None:
            result.invalid += 1
            if len(result.samples) < _SAMPLES:
                result.samples.append(raw.strip()[:40])
            continue
        word, normalized = cleaned
        if normalized in batch:
            result.duplicated += 1
            continue
        batch[normalized] = word
    return [(word, normalized) for normalized, word in batch.items()], result


async def import_words(
    db: AsyncSession,
    *,
    category: str,
    words: Iterable[str],
    level: str = "block",
    gap: int = 0,
    note: str = "",
    source: str = "builtin",
    dry_run: bool = False,
) -> ImportResult:
    """把一批词导入指定分类，返回统计。不 commit，由调用方决定事务边界。"""
    if not is_valid_category(category):
        raise InvalidCategory(category)

    cleaned, result = clean_words(words)
    if not cleaned:
        return result

    existing = set(
        (await db.execute(select(ModerationKeyword.normalized))).scalars().all()
    )
    pending = [(word, normalized) for word, normalized in cleaned if normalized not in existing]
    result.duplicated += len(cleaned) - len(pending)
    if dry_run:
        # 预演：告诉调用方「会新增多少」，不落库。
        result.created = len(pending)
        return result
    if not pending:
        return result

    created = 0
    for start in range(0, len(pending), _BATCH):
        chunk: Sequence[tuple[str, str]] = pending[start : start + _BATCH]
        statement = (
            pg_insert(ModerationKeyword)
            .values(
                [
                    {
                        "word": word,
                        "normalized": normalized,
                        "category": category,
                        "level": level,
                        "gap": gap,
                        "source": source,
                        "note": note,
                    }
                    for word, normalized in chunk
                ]
            )
            .on_conflict_do_nothing(index_elements=["normalized", "category"])
            .returning(ModerationKeyword.id)
        )
        created += len((await db.execute(statement)).scalars().all())
    result.created = created
    return result
