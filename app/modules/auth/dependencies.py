import uuid
from dataclasses import dataclass
from datetime import datetime

from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    AuthenticationError,
    RateLimitError,
    ValidationDomainError,
)
from app.core.rbac import RoleCode, extract_client_ip
from app.core.redis_client import check_rate_limit
from app.core.security import decode_access_token, validate_password_strength
from app.core.time_utils import utcnow
from app.modules.admin_iam.models import Role, UserRole
from app.modules.auth.models import RefreshToken

BCRYPT_MAX_BYTES = 72


@dataclass(slots=True)
class RequestMeta:
    ip_address: str
    user_agent: str | None


def get_request_meta(request: Request) -> RequestMeta:
    ua = request.headers.get("User-Agent")
    return RequestMeta(
        ip_address=extract_client_ip(request),
        user_agent=ua[:512] if ua else None,
    )


def is_debug_delivery_enabled() -> bool:
    """Only returns True in non-production demo mode with mock notices enabled."""
    return bool(settings.DEMO_MODE and settings.USE_MOCK_NOTICES and not settings.is_production)


def validate_new_password_or_raise(password: str) -> None:
    """Enforces PRD password strength rules and bcrypt's 72-byte UTF-8 ceiling."""
    if len(password.encode("utf-8")) > BCRYPT_MAX_BYTES:
        raise ValidationDomainError(
            "Password must not exceed 72 bytes.",
            code="PASSWORD_TOO_LONG",
        )
    ok, error_msg = validate_password_strength(password)
    if not ok:
        raise ValidationDomainError(
            error_msg or "Password does not meet complexity requirements.",
            code="WEAK_PASSWORD",
        )


def _normalize_rl_part(value: str) -> str:
    return value.strip().lower().replace(":", "_")[:160]


async def enforce_rate_limit(
    bucket: str,
    identifier: str,
    max_requests: int,
    window_seconds: int,
) -> None:
    key = f"{bucket}:{_normalize_rl_part(identifier)}"
    allowed, _remaining, retry_after = await check_rate_limit(
        key,
        max_requests=max_requests,
        window_seconds=window_seconds,
    )
    if not allowed:
        wait_s = max(1, retry_after)
        raise RateLimitError(
            f"Too many requests. Please try again in {wait_s} seconds.",
            code="RATE_LIMIT_EXCEEDED",
        )


def get_access_token_remaining_ttl(credentials: HTTPAuthorizationCredentials | None) -> int:
    """Computes remaining seconds until JWT exp so logout blacklists cleanly without stale keys."""
    if credentials is None or not credentials.credentials:
        return 0
    try:
        payload = decode_access_token(credentials.credentials)
        exp = int(payload.get("exp", 0))
    except (AuthenticationError, ValueError, TypeError):
        return settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    return max(0, exp - int(utcnow().timestamp()))


async def load_user_role_codes(db: AsyncSession, user_id: uuid.UUID) -> list[str]:
    rows = await db.execute(
        select(Role.code)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(UserRole.user_id == user_id)
        .order_by(Role.code.asc())
    )
    return [row[0] for row in rows.all()]


def pick_primary_role(role_codes: list[str] | set[str]) -> str:
    code_set = set(role_codes)
    for role in RoleCode:
        if role.value in code_set:
            return role.value
    return next(iter(sorted(code_set)), "UNKNOWN")


async def revoke_all_user_refresh_tokens(
    db: AsyncSession,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    """Soft-revokes every active refresh token for a user inside the caller's transaction."""
    ts = now or utcnow()
    res = await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=ts)
    )
    return int(res.rowcount or 0)