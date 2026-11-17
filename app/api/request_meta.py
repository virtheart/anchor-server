import ipaddress

from fastapi import Request


def get_client_ip(request: Request) -> str | None:
    for header in ("x-real-ip", "x-forwarded-for"):
        value = request.headers.get(header)
        if not value:
            continue
        candidate = value.split(",")[0].strip()
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            continue
        return candidate
    return request.client.host if request.client else None


def get_user_agent(request: Request) -> str | None:
    value = request.headers.get("user-agent")
    return value[:512] if value else None
