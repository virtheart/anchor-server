from fastapi import HTTPException, status

from app.services.otp import (
    OtpCooldown,
    OtpInvalid,
    OtpRateLimited,
    OtpTargetError,
    OtpUnavailable,
)


def otp_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (OtpCooldown, OtpRateLimited)):
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, OtpUnavailable):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, OtpTargetError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    if isinstance(exc, OtpInvalid):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="验证码校验失败")
