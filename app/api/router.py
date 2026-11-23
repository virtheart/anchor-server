from fastapi import APIRouter

from app.api import (
    admin,
    alipay_notify,
    app_account,
    app_assistant,
    app_auth,
    app_billing,
    app_collaboration,
    app_feedback,
    app_focus,
    app_habits,
    app_identities,
    app_insights,
    app_membership,
    app_notifications,
    app_oauth,
    app_password,
    app_profile,
    app_push,
    app_search,
    app_sharing,
    app_tasks,
    health,
    public_app,
)
from app.core.config import settings

api_router = APIRouter(prefix=settings.api_prefix)
api_router.include_router(health.router)
api_router.include_router(app_auth.router)
api_router.include_router(app_oauth.router)
api_router.include_router(app_password.router)
api_router.include_router(app_account.router)
api_router.include_router(app_identities.router)
api_router.include_router(app_profile.router)
api_router.include_router(app_tasks.router)
api_router.include_router(app_search.router)
api_router.include_router(app_sharing.router)
api_router.include_router(app_notifications.router)
api_router.include_router(app_push.router)
api_router.include_router(app_collaboration.router)
api_router.include_router(app_insights.router)
api_router.include_router(app_habits.router)
api_router.include_router(app_focus.router)
api_router.include_router(app_feedback.router)
api_router.include_router(app_membership.router)
api_router.include_router(app_billing.router)
api_router.include_router(app_assistant.router)
api_router.include_router(alipay_notify.router)
api_router.include_router(public_app.router)
api_router.include_router(admin.router)
