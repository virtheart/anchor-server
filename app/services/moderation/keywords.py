"""本地规则引擎：词库匹配 + 正则规则。

三档匹配：精确子串 → 插字匹配（`巨大的乳` 命中 `巨乳`）→ 白名单豁免。
插字命中沿用词条自身的 level，易误伤的词在词库里本身就标 review。
正则跑在 [normalize_loose] 的文本上，否则域名与联系方式规则会被塌掉。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.services.moderation.normalize import normalize, normalize_loose

# 一条文本里同一个词最多报这么多次，防止「哈哈哈哈」刷满结果。
_MAX_HITS_PER_WORD = 20

VERDICT_BLOCK = "block"
VERDICT_REVIEW = "review"
VERDICT_PASS = "pass"


@dataclass(frozen=True, slots=True)
class KeywordSpec:
    """一条待匹配的词。字段与 `moderation_keywords` 表一一对应，ORM 实体可直接传入。"""

    word: str
    normalized: str
    category: str
    level: str = "block"
    gap: int = 0

    @classmethod
    def build(
        cls,
        word: str,
        *,
        category: str = "custom",
        level: str = "block",
        gap: int = 0,
    ) -> KeywordSpec:
        return cls(
            word=word,
            normalized=normalize(word),
            category=category,
            level=level,
            gap=gap,
        )


@dataclass(frozen=True, slots=True)
class KeywordHit:
    word: str
    category: str
    level: str
    mode: str
    matched: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class RuleHit:
    rule: str
    category: str
    level: str
    matched: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class TextEvaluation:
    verdict: str
    normalized: str
    hits: tuple[KeywordHit, ...] = ()
    rule_hits: tuple[RuleHit, ...] = ()
    allowlisted: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return self.verdict == VERDICT_BLOCK

    @property
    def needs_review(self) -> bool:
        return self.verdict == VERDICT_REVIEW


def _find_all(haystack: str, needle: str) -> list[tuple[int, int]]:
    """不重叠地找出 needle 的全部出现位置。"""
    spans: list[tuple[int, int]] = []
    start = 0
    while len(spans) < _MAX_HITS_PER_WORD:
        index = haystack.find(needle, start)
        if index < 0:
            break
        spans.append((index, index + len(needle)))
        start = index + len(needle)
    return spans


def _gap_match(text: str, word: str, gap: int) -> tuple[int, int] | None:
    """字按序出现且首尾跨度受限的匹配。

    `巨乳` (gap=2) 在 `巨大的乳` 上：巨@0、乳@3，跨度 4 <= 2+2+1=5，命中。
    单字词不参与——一个字到处都是，插字没有意义且必然误伤。
    """
    length = len(word)
    if gap <= 0 or length < 2:
        return None
    max_span = length + gap + 1
    start = text.find(word[0])
    while start >= 0:
        cursor = start
        matched = True
        for offset in range(1, length):
            nxt = text.find(word[offset], cursor + 1)
            if nxt < 0 or nxt - start + 1 > max_span:
                matched = False
                break
            cursor = nxt
        if matched:
            return start, cursor + 1
        start = text.find(word[0], start + 1)
    return None


def _allow_spans(text: str, allowlist: Iterable[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for phrase in allowlist:
        normalized = normalize(phrase)
        if normalized:
            spans.extend(_find_all(text, normalized))
    return spans


def _covered(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(low <= start and end <= high for low, high in spans)


def match_keywords(
    text: str,
    specs: Iterable[KeywordSpec],
    allowlist: Iterable[str] = (),
) -> tuple[list[KeywordHit], list[str]]:
    """在**已归一化**的文本上匹配词库。

    返回 (命中列表, 被白名单豁免的词)。白名单只能豁免，不能让文本变成违规。
    """
    if not text:
        return [], []
    allowed = _allow_spans(text, allowlist)
    hits: list[KeywordHit] = []
    skipped: list[str] = []
    seen: set[tuple[int, int]] = set()

    for spec in specs:
        word = spec.normalized
        # 词比待查文本还长就不可能命中：导入大词库后这条短路省掉大半扫描。
        if not word or len(word) > len(text):
            continue
        spans = _find_all(text, word)
        mode = "exact"
        if not spans and spec.gap > 0:
            span = _gap_match(text, word, spec.gap)
            if span is not None:
                spans = [span]
                mode = "gap"
        for start, end in spans:
            if (start, end) in seen:
                continue
            if _covered(start, end, allowed):
                if spec.word not in skipped:
                    skipped.append(spec.word)
                continue
            seen.add((start, end))
            hits.append(
                KeywordHit(
                    word=spec.word,
                    category=spec.category,
                    level=spec.level,
                    mode=mode,
                    matched=text[start:end],
                    start=start,
                    end=end,
                )
            )
    return hits, skipped


# 正则规则跑在 normalize_loose 的文本上，所以能看见 `-`、`.`、`:` 这些分隔符。
_PHONE = re.compile(r"(?<!\d)1[3-9](?:[\s\-()]?\d){9}(?!\d)")
_URL = re.compile(
    r"(?:https?://|www\.)[\w.\-/?#=&%]+"
    r"|(?<![\w.])(?:[a-z0-9][a-z0-9\-]{0,62}\.)+"
    r"(?:com|cn|net|org|top|xyz|vip|cc|me|io|tv|info|shop|site|club|ltd|link)(?![\w])"
)
_CONTACT = re.compile(
    r"(?:加我|加v|加微|加威信|威信|薇信|v信|vx|wx|qq|扣扣|私聊|私信)"
    r"[\s:：]{0,3}[a-z0-9]{5,}"
)
_REPEAT = re.compile(r"(.)\1{5,}")
_DIGITS_ONLY = re.compile(r"[0-9]{6,}")


def match_rules(loose_text: str) -> list[RuleHit]:
    """正则规则。这些模式在昵称里没有正常用途，命中即按规则级别处置。"""
    if not loose_text:
        return []
    hits: list[RuleHit] = []

    def collect(rule: str, category: str, level: str, pattern: re.Pattern[str]) -> None:
        for match in pattern.finditer(loose_text):
            hits.append(
                RuleHit(
                    rule=rule,
                    category=category,
                    level=level,
                    matched=match.group(0),
                    start=match.start(),
                    end=match.end(),
                )
            )

    collect("phone", "ad", VERDICT_BLOCK, _PHONE)
    collect("url", "ad", VERDICT_BLOCK, _URL)
    collect("contact", "ad", VERDICT_BLOCK, _CONTACT)
    collect("repeat", "spam", VERDICT_REVIEW, _REPEAT)

    # 整串都是长数字：像账号而不像名字，交给人看，不直接拒。
    if _DIGITS_ONLY.fullmatch(loose_text.strip()):
        hits.append(
            RuleHit(
                rule="digits_only",
                category="spam",
                level=VERDICT_REVIEW,
                matched=loose_text.strip(),
                start=0,
                end=len(loose_text.strip()),
            )
        )
    return hits


def evaluate_text(
    raw: str | None,
    specs: Iterable[KeywordSpec],
    allowlist: Iterable[str] = (),
) -> TextEvaluation:
    """完整评估一条文本：归一化 → 词库 → 正则 → 汇总判定。"""
    normalized = normalize(raw)
    if not normalized:
        return TextEvaluation(verdict=VERDICT_PASS, normalized="")

    hits, skipped = match_keywords(normalized, specs, allowlist)
    rule_hits = match_rules(normalize_loose(raw))

    levels = {hit.level for hit in hits} | {rule.level for rule in rule_hits}
    if VERDICT_BLOCK in levels:
        verdict = VERDICT_BLOCK
    elif levels:
        verdict = VERDICT_REVIEW
    else:
        verdict = VERDICT_PASS

    return TextEvaluation(
        verdict=verdict,
        normalized=normalized,
        hits=tuple(hits),
        rule_hits=tuple(rule_hits),
        allowlisted=tuple(skipped),
    )
