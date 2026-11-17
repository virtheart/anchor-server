from fastapi import APIRouter

from app.api.admin import (
    app_users,
    auth,
    auth_settings,
    email_settings,
    metrics,
    oauth_settings,
    overview,
    sms_settings,
)

router = APIRouter(prefix="/admin")
router.include_router(auth.router)
router.include_router(auth_settings.router)
router.include_router(email_settings.router)
router.include_router(sms_settings.router)
router.include_router(oauth_settings.router)
router.include_router(app_users.router)
router.include_router(overview.router)
router.include_router(metrics.router)
