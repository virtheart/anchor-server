"""真机回归用：从本地 email_outbox 取指定账号最新的 6 位登录验证码。

用法（在 anchor-server 目录）：
    uv run python scripts/dev_login_code.py test-alpha@virtheart.com
    uv run python scripts/dev_login_code.py test-beta@virtheart.com

先在 App 里点「发送验证码」，再执行本脚本。
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

# 直接 `uv run python scripts/dev_login_code.py` 运行时，sys.path[0] 是 scripts/，
# 这里把仓库根目录补进去，避免 No module named 'app'。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models.email import EmailOutbox

CODE_PATTERN = re.compile(r"\b\d{6}\b")


async def latest_code(email: str) -> str | None:
    async with SessionLocal() as db:
        row = await db.scalar(
            select(EmailOutbox)
            .where(EmailOutbox.to_addresses.contains([email]))
            .order_by(EmailOutbox.created_at.desc())
            .limit(1)
        )
    if row is None or not row.text_body:
        return None
    matches = CODE_PATTERN.findall(row.text_body)
    return matches[-1] if matches else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email", help="测试账号邮箱")
    args = parser.parse_args()
    code = asyncio.run(latest_code(args.email))
    if code is None:
        raise SystemExit(f"没有找到 {args.email} 的登录验证码，请先在 App 里点发送验证码")
    print(code)


if __name__ == "__main__":
    main()
