from uuid import uuid4

from sqlalchemy import delete, select

from app.core.db import SessionLocal
from app.models.app_user import AppUser, AppUserSession
from app.services.app_sessions import issue_app_session


async def test_same_device_login_reuses_single_active_session() -> None:
    async with SessionLocal() as db:
        user = AppUser(email=f"sessions-{uuid4().hex}@example.com", display_name="会话测试")
        db.add(user)
        await db.flush()

        first = await issue_app_session(
            db,
            user,
            device_name="Test Phone",
            ip="127.0.0.1",
            user_agent="pytest",
        )
        second = await issue_app_session(
            db,
            user,
            device_name="Test Phone",
            ip="127.0.0.1",
            user_agent="pytest",
        )
        await db.commit()

        rows = (
            await db.scalars(
                select(AppUserSession).where(AppUserSession.app_user_id == user.id)
            )
        ).all()
        assert len(rows) == 2
        by_id = {row.id: row for row in rows}
        assert by_id[first.session.id].revoked_at is not None
        assert by_id[second.session.id].revoked_at is None

        await db.execute(delete(AppUser).where(AppUser.id == user.id))
        await db.commit()
