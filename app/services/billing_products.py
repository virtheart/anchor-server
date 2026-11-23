"""可售商品目录。

价格与赠送点数集中在这里，客户端只提交 product_code，金额永远由服务端决定。
后续若要调整价格，只需改这一处并发版，或在后台增加商品表。
"""

from __future__ import annotations

from dataclasses import dataclass

PRO_LIFETIME_DAYS = 36500
PRO_LIFETIME_GIFT_POINTS = 100


@dataclass(frozen=True, slots=True)
class BillingProduct:
    code: str
    name: str
    subtitle: str
    kind: str
    amount_cents: int
    points: int = 0
    duration_days: int | None = None
    badge: str | None = None
    sort_order: int = 0

    @property
    def price(self) -> str:
        return f"{self.amount_cents / 100:.2f}"


PRODUCTS: dict[str, BillingProduct] = {
    "pro_lifetime": BillingProduct(
        code="pro_lifetime",
        name="Pro 永久版",
        subtitle="一次买断，解锁提醒、历史、统计与协作等全部非 AI 功能",
        kind="pro_lifetime",
        amount_cents=3990,
        points=PRO_LIFETIME_GIFT_POINTS,
        duration_days=PRO_LIFETIME_DAYS,
        badge="一次买断",
        sort_order=10,
    ),
    "ai_100": BillingProduct(
        code="ai_100",
        name="100 AI 点",
        subtitle="约 50–100 次 AI 规划、对话或拆解",
        kind="ai_credits",
        amount_cents=990,
        points=100,
        sort_order=20,
    ),
    "ai_300": BillingProduct(
        code="ai_300",
        name="300 AI 点",
        subtitle="适合日常使用，约 150–300 次 AI 操作",
        kind="ai_credits",
        amount_cents=2490,
        points=300,
        badge="最常用",
        sort_order=30,
    ),
    "ai_1000": BillingProduct(
        code="ai_1000",
        name="1000 AI 点",
        subtitle="重度使用更划算，约 500–1000 次 AI 操作",
        kind="ai_credits",
        amount_cents=6990,
        points=1000,
        sort_order=40,
    ),
}


def list_products() -> list[BillingProduct]:
    return sorted(PRODUCTS.values(), key=lambda item: item.sort_order)


def get_product(code: str) -> BillingProduct | None:
    return PRODUCTS.get(code)
