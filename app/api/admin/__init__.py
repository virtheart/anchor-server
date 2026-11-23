from fastapi import APIRouter

from app.api.admin import (
    admins,
    alipay_settings,
    app_releases,
    app_users,
    assistant_settings,
    assistant_usage,
    auth,
    auth_settings,
    billing,
    douyin_settings,
    email_settings,
    feedback,
    free_limits_settings,
    membership,
    metrics,
    moderation,
    oauth_settings,
    overview,
    push,
    push_settings,
    search_ops,
    sms_settings,
    storage_settings,
    system_ops,
    wechat_settings,
)

router = APIRouter(prefix="/admin")
router.include_router(auth.router)
router.include_router(admins.router)
router.include_router(system_ops.router)
router.include_router(auth_settings.router)
router.include_router(email_settings.router)
router.include_router(sms_settings.router)
router.include_router(storage_settings.router)
router.include_router(assistant_settings.router)
router.include_router(free_limits_settings.router)
router.include_router(oauth_settings.router)
router.include_router(alipay_settings.router)
router.include_router(douyin_settings.router)
router.include_router(wechat_settings.router)
router.include_router(push_settings.router)
router.include_router(push.router)
router.include_router(app_users.router)
router.include_router(feedback.router)
router.include_router(membership.router)
router.include_router(billing.router)
router.include_router(app_releases.router)
router.include_router(search_ops.router)
router.include_router(assistant_usage.router)
router.include_router(overview.router)
router.include_router(metrics.router)
router.include_router(moderation.router)
