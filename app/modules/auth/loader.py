import hmac
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.config import settings
from app.core.exceptions import (
    AuthenticationError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TokenRevokedError,
    ValidationDomainError,
)
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.redis_client import (
    blacklist_token,
    store_otp_hash,
    verify_and_consume_otp_hash,
)
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
    generate_opaque_token,
    generate_otp,
    generate_temporary_password,
    hash_opaque_token,
    hash_otp,
    get_password_hash,
    verify_password,
)
from app.core.time_utils import format_ist, now_ist, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import (
    BCRYPT_MAX_BYTES,
    RequestMeta,
    is_debug_delivery_enabled,
    load_user_role_codes,
    pick_primary_role,
    revoke_all_user_refresh_tokens,
    validate_new_password_or_raise,
)
from app.modules.auth.models import (
    PasswordResetRequest,
    PasswordResetStatus,
    PasswordResetType,
    RefreshToken,
)
from app.modules.auth.schemas import (
    AuthUserSummary,
    BorrowerOtpRequestResponse,
    BorrowerOtpVerifyRequest,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    LoginRequest,
    MeResponse,
    MessageResponse,
    PasswordResetDecisionResponse,
    PasswordResetRequestItem,
    PasswordResetRequestListResponse,
    RefreshTokenRequest,
    RegisterRequest,
    RegisterResponse,
    ResetPasswordRequest,
    TokenResponse,
)
from app.modules.platform_users.models import ClientOrg

MAX_FAILED_LOGIN_ATTEMPTS: int = int(getattr(settings, "MAX_FAILED_LOGIN_ATTEMPTS", 5))
ACCOUNT_LOCKOUT_MINUTES: int = int(getattr(settings, "ACCOUNT_LOCKOUT_MINUTES", 15))
PASSWORD_RESET_EXPIRE_MINUTES: int = int(getattr(settings, "PASSWORD_RESET_EXPIRE_MINUTES", 30))
OTP_MAX_ATTEMPTS: int = int(getattr(settings, "OTP_MAX_ATTEMPTS", 5))
BORROWER_OTP_SCOPE = "borrower_login"

_GENERIC_FORGOT_MSG = (
    "If an account matches the details provided, password recovery instructions have been processed."
)
_GENERIC_OTP_MSG = (
    "If an active borrower account matches that Loan ID, a verification code has been sent."
)


@dataclass(slots=True)
class EmailDispatch:
    kind: str
    kwargs: dict[str, Any]


def _verify_password_safe(plain: str, hashed: str | None) -> bool:
    if not hashed or len(plain.encode("utf-8")) > BCRYPT_MAX_BYTES:
        return False
    try:
        return verify_password(plain, hashed)
    except ValueError:
        return False


async def _get_client_org_meta(
    db: AsyncSession, claimant_org_id: uuid.UUID | None
) -> tuple[bool, str | None, str | None]:
    if claimant_org_id is None:
        return True, None, None
    row = (
        await db.execute(
            select(ClientOrg.is_active, ClientOrg.name, ClientOrg.code).where(
                ClientOrg.id == claimant_org_id
            )
        )
    ).one_or_none()
    if row is None:
        return False, None, None
    return bool(row[0]), row[1], row[2]


async def _find_user_by_email_or_staff_code(
    db: AsyncSession,
    identifier: str,
    *,
    for_update: bool = False,
) -> User | None:
    cleaned = identifier.strip()
    if not cleaned:
        return None
    if "@" in cleaned:
        stmt = select(User).where(func.lower(User.email) == cleaned.lower())
    else:
        stmt = select(User).where(func.upper(User.staff_code) == cleaned.upper())
    if for_update:
        stmt = stmt.with_for_update()
    res = await db.execute(stmt.limit(1))
    return res.scalar_one_or_none()


async def _find_active_respondent_by_loan_id(
    db: AsyncSession,
    loan_id_upper: str,
) -> User | None:
    stmt = (
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(
            func.upper(User.loan_id) == loan_id_upper,
            User.status == UserStatus.ACTIVE.value,
            Role.code == RoleCode.RESPONDENT.value,
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


def _build_token_response(
    *,
    user: User,
    roles: list[str],
    access_token: str,
    refresh_token: str,
    client_org_name: str | None = None,
    client_org_code: str | None = None,
) -> TokenResponse:
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        refresh_expires_in=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        must_change_password=user.must_change_password,
        user=AuthUserSummary(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            staff_code=user.staff_code,
            scope=RoleScope(user.scope),
            status=UserStatus(user.status),
            roles=roles,
            must_change_password=user.must_change_password,
            claimant_org_id=user.claimant_org_id,
            client_org_role=user.client_org_role,
            client_org_name=client_org_name,
            client_org_code=client_org_code,
            loan_id=user.loan_id,
        ),
    )


async def _issue_session_tokens(
    db: AsyncSession,
    *,
    user: User,
    roles: list[str],
    meta: RequestMeta,
    device_label: str | None = None,
    extra_claims: dict[str, Any] | None = None,
    client_org_name: str | None = None,
    client_org_code: str | None = None,
) -> tuple[TokenResponse, str]:
    access_jwt, _access_jti, _access_exp = create_access_token(
        user_id=str(user.id),
        scope=user.scope,
        roles=roles,
        token_version=user.token_version,
        staff_code=user.staff_code,
        extra_claims=extra_claims,
    )
    refresh_jwt, refresh_jti, refresh_exp = create_refresh_token(
        user_id=str(user.id),
        token_version=user.token_version,
    )
    db.add(
        RefreshToken(
            jti=refresh_jti,
            token_hash=hash_opaque_token(refresh_jwt),
            user_id=user.id,
            token_version=user.token_version,
            device_label=(device_label.strip()[:160] if device_label else None),
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
            expires_at=refresh_exp,
        )
    )
    return (
        _build_token_response(
            user=user,
            roles=roles,
            access_token=access_jwt,
            refresh_token=refresh_jwt,
            client_org_name=client_org_name,
            client_org_code=client_org_code,
        ),
        refresh_jti,
    )


async def register_claimant(
    db: AsyncSession,
    payload: RegisterRequest,
    meta: RequestMeta,
) -> RegisterResponse:
    validate_new_password_or_raise(payload.password)
    email = payload.email.strip().lower()

    existing = (
        await db.execute(select(User.id).where(func.lower(User.email) == email).limit(1))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS")

    claimant_role = (
        await db.execute(select(Role).where(Role.code == RoleCode.CLAIMANT.value))
    ).scalar_one_or_none()
    if claimant_role is None:
        raise ValidationDomainError(
            "System role CLAIMANT is not seeded yet.",
            code="ROLE_NOT_SEEDED",
        )

    user = User(
        email=email,
        phone=payload.phone,
        full_name=payload.full_name,
        password_hash=get_password_hash(payload.password),
        scope=RoleScope.CASE_PARTY.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=False,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS") from exc

    db.add(UserRole(user_id=user.id, role_id=claimant_role.id, assigned_by_id=None))

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_REGISTERED",
            actor_id=user.id,
            actor_role_snapshot=RoleCode.CLAIMANT.value,
            new_value={"email": email, "role": RoleCode.CLAIMANT.value, "scope": user.scope},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(user)

    return RegisterResponse(
        id=user.id,
        email=email,
        full_name=user.full_name,
        phone=user.phone,
        scope=RoleScope(user.scope),
        status=UserStatus(user.status),
        roles=[RoleCode.CLAIMANT.value],
        created_at=user.created_at,
        message="Account registered successfully.",
    )


async def login_user(
    db: AsyncSession,
    payload: LoginRequest,
    meta: RequestMeta,
) -> TokenResponse:
    user = await _find_user_by_email_or_staff_code(db, payload.email, for_update=True)
    if user is None:
        raise AuthenticationError(
            "Invalid email/staff ID or password.",
            code="INVALID_CREDENTIALS",
        )

    if user.status != UserStatus.ACTIVE.value:
        raise ForbiddenError(
            f"Account is {user.status}. Please contact support.",
            code="ACCOUNT_INACTIVE",
        )

    now = utcnow()
    if user.locked_until is not None and user.locked_until > now:
        remaining_min = max(1, int((user.locked_until - now).total_seconds() // 60) + 1)
        raise AuthenticationError(
            f"Account is temporarily locked after repeated failed attempts. "
            f"Try again in {remaining_min} minute(s).",
            code="ACCOUNT_LOCKED",
        )

    if user.locked_until is not None and user.locked_until <= now:
        user.failed_login_attempts = 0
        user.locked_until = None

    if not _verify_password_safe(payload.password, user.password_hash):
        user.failed_login_attempts = int(user.failed_login_attempts or 0) + 1
        if user.failed_login_attempts >= MAX_FAILED_LOGIN_ATTEMPTS:
            user.locked_until = now + timedelta(minutes=ACCOUNT_LOCKOUT_MINUTES)
            await write_audit_log_async(
                db,
                AuditEvent(
                    entity_type="USER",
                    entity_id=str(user.id),
                    action="USER_LOGIN_LOCKED",
                    actor_id=user.id,
                    actor_staff_code_snapshot=user.staff_code,
                    new_value={
                        "failed_login_attempts": user.failed_login_attempts,
                        "locked_until": user.locked_until.isoformat(),
                    },
                    ip_address=meta.ip_address,
                    user_agent=meta.user_agent,
                ),
            )
        await db.commit()
        raise AuthenticationError(
            "Invalid email/staff ID or password.",
            code="INVALID_CREDENTIALS",
        )

    org_is_active, org_name, org_code = await _get_client_org_meta(db, user.claimant_org_id)
    if user.claimant_org_id is not None and not org_is_active:
        raise ForbiddenError(
            "Your organization account is currently inactive. Please contact IIDRC.",
            code="ORG_INACTIVE",
        )

    user.failed_login_attempts = 0
    user.locked_until = None
    user.last_login_at = now

    roles = await load_user_role_codes(db, user.id)
    extra_claims = {"loan_id": user.loan_id} if user.loan_id else None
    token_resp, _jti = await _issue_session_tokens(
        db,
        user=user,
        roles=roles,
        meta=meta,
        device_label=payload.device_label,
        extra_claims=extra_claims,
        client_org_name=org_name,
        client_org_code=org_code,
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_LOGIN",
            actor_id=user.id,
            actor_staff_code_snapshot=user.staff_code,
            actor_role_snapshot=pick_primary_role(roles),
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    return token_resp


async def refresh_session(
    db: AsyncSession,
    payload: RefreshTokenRequest,
    meta: RequestMeta,
) -> TokenResponse:
    claims = decode_refresh_token(payload.refresh_token)
    jti = str(claims["jti"])
    token_ver = int(claims.get("ver", -1))
    presented_hash = hash_opaque_token(payload.refresh_token)

    rt = (
        await db.execute(
            select(RefreshToken).where(RefreshToken.jti == jti).with_for_update()
        )
    ).scalar_one_or_none()

    if rt is None or not hmac.compare_digest(rt.token_hash.strip(), presented_hash):
        raise AuthenticationError("Invalid refresh token.", code="INVALID_REFRESH_TOKEN")

    now = utcnow()
    if rt.revoked_at is not None:
        if rt.replaced_by_jti is not None:
            compromised_user = (
                await db.execute(
                    select(User).where(User.id == rt.user_id).with_for_update()
                )
            ).scalar_one_or_none()
            if compromised_user is not None:
                compromised_user.token_version += 1
                await revoke_all_user_refresh_tokens(db, compromised_user.id, now)
                await write_audit_log_async(
                    db,
                    AuditEvent(
                        entity_type="USER",
                        entity_id=str(compromised_user.id),
                        action="REFRESH_TOKEN_REUSE_DETECTED",
                        actor_id=compromised_user.id,
                        actor_staff_code_snapshot=compromised_user.staff_code,
                        reason="Revoked all active sessions due to replayed refresh token.",
                        new_value={"replayed_jti": jti},
                        ip_address=meta.ip_address,
                        user_agent=meta.user_agent,
                    ),
                )
                await db.commit()
            raise TokenRevokedError(
                "Refresh token reuse detected. All sessions have been revoked."
            )
        raise TokenRevokedError("Refresh token has been revoked.")

    if rt.expires_at <= now:
        raise AuthenticationError("Refresh token has expired.", code="TOKEN_EXPIRED")

    user = (
        await db.execute(select(User).where(User.id == rt.user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise AuthenticationError("Account no longer exists.", code="USER_NOT_FOUND")
    if user.status != UserStatus.ACTIVE.value:
        raise ForbiddenError(f"Account is {user.status}.", code="ACCOUNT_INACTIVE")

    org_is_active, org_name, org_code = await _get_client_org_meta(db, user.claimant_org_id)
    if user.claimant_org_id is not None and not org_is_active:
        raise ForbiddenError(
            "Your organization account is currently inactive. Please contact IIDRC.",
            code="ORG_INACTIVE",
        )

    if token_ver != user.token_version or rt.token_version != user.token_version:
        raise TokenRevokedError("Session invalidated due to security change or promotion.")

    roles = await load_user_role_codes(db, user.id)
    extra_claims = {"loan_id": user.loan_id} if user.loan_id else None
    token_resp, new_refresh_jti = await _issue_session_tokens(
        db,
        user=user,
        roles=roles,
        meta=meta,
        device_label=payload.device_label or rt.device_label,
        extra_claims=extra_claims,
        client_org_name=org_name,
        client_org_code=org_code,
    )
    rt.revoked_at = now
    rt.replaced_by_jti = new_refresh_jti
    await db.commit()
    return token_resp


def build_me_response(principal: AuthenticatedPrincipal) -> MeResponse:
    role_val = (
        principal.client_org_role.value
        if hasattr(principal.client_org_role, "value")
        else principal.client_org_role
    )
    return MeResponse(
        id=principal.user_id,
        email=principal.email,
        full_name=principal.full_name,
        staff_code=principal.staff_code,
        scope=principal.scope,
        status=principal.status,
        must_change_password=principal.must_change_password,
        claimant_org_id=principal.claimant_org_id,
        client_org_role=role_val,
        client_org_name=principal.client_org_name,
        client_org_code=principal.client_org_code,
        client_org_is_active=principal.client_org_is_active,
        loan_id=principal.loan_id,
        roles=sorted(principal.roles),
        permissions=sorted(principal.permissions),
        delegated_permissions=sorted(principal.delegated_permissions),
        effective_permissions=sorted(principal.effective_permissions),
    )


async def change_password(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: ChangePasswordRequest,
    current_access_ttl: int,
    meta: RequestMeta,
) -> TokenResponse:
    user = (
        await db.execute(
            select(User).where(User.id == principal.user_id).with_for_update()
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User account not found.", code="USER_NOT_FOUND")

    if not user.password_hash or not _verify_password_safe(
        payload.current_password, user.password_hash
    ):
        raise AuthenticationError(
            "Current password is incorrect.",
            code="INVALID_CURRENT_PASSWORD",
        )

    if payload.new_password == payload.current_password:
        raise ValidationDomainError(
            "New password must be different from your current password.",
            code="PASSWORD_UNCHANGED",
        )

    validate_new_password_or_raise(payload.new_password)

    now = utcnow()
    user.password_hash = get_password_hash(payload.new_password)
    user.must_change_password = False
    user.failed_login_attempts = 0
    user.locked_until = None
    user.token_version += 1

    await revoke_all_user_refresh_tokens(db, user.id, now)

    _org_active, org_name, org_code = await _get_client_org_meta(db, user.claimant_org_id)
    roles = await load_user_role_codes(db, user.id)
    extra_claims = {"loan_id": user.loan_id} if user.loan_id else None
    token_resp, _jti = await _issue_session_tokens(
        db,
        user=user,
        roles=roles,
        meta=meta,
        device_label=payload.device_label,
        extra_claims=extra_claims,
        client_org_name=org_name,
        client_org_code=org_code,
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_PASSWORD_CHANGED",
            actor_id=user.id,
            actor_staff_code_snapshot=user.staff_code,
            actor_role_snapshot=principal.primary_role,
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    if principal.jti and current_access_ttl > 0:
        await blacklist_token(principal.jti, current_access_ttl)

    return token_resp


async def logout_user(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    refresh_token: str | None,
    current_access_ttl: int,
) -> MessageResponse:
    if refresh_token:
        token_hash = hash_opaque_token(refresh_token.strip())
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == principal.user_id,
                RefreshToken.token_hash == token_hash,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=utcnow())
        )
        await db.commit()

    if principal.jti and current_access_ttl > 0:
        await blacklist_token(principal.jti, current_access_ttl)

    return MessageResponse(message="Logged out successfully.")


async def logout_all_sessions(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    current_access_ttl: int,
    meta: RequestMeta,
) -> MessageResponse:
    user = (
        await db.execute(
            select(User).where(User.id == principal.user_id).with_for_update()
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User account not found.", code="USER_NOT_FOUND")

    now = utcnow()
    user.token_version += 1
    revoked_count = await revoke_all_user_refresh_tokens(db, user.id, now)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_LOGOUT_ALL",
            actor_id=user.id,
            actor_staff_code_snapshot=user.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={"revoked_refresh_tokens": revoked_count},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    if principal.jti and current_access_ttl > 0:
        await blacklist_token(principal.jti, current_access_ttl)

    return MessageResponse(message="All active sessions have been revoked.")


async def request_borrower_otp(
    db: AsyncSession,
    *,
    loan_id: str,
    meta: RequestMeta,
) -> tuple[BorrowerOtpRequestResponse, EmailDispatch | None]:
    normalized_loan_id = loan_id.strip().upper()
    ttl_seconds = settings.OTP_EXPIRE_SECONDS
    expires_minutes = max(1, (ttl_seconds + 59) // 60)

    user = await _find_active_respondent_by_loan_id(db, normalized_loan_id)
    if user is None:
        return (
            BorrowerOtpRequestResponse(
                message=_GENERIC_OTP_MSG,
                expires_in_seconds=ttl_seconds,
            ),
            None,
        )

    otp_code = generate_otp(6)
    otp_hash = hash_otp(otp_code, normalized_loan_id)
    await store_otp_hash(BORROWER_OTP_SCOPE, normalized_loan_id, otp_hash, ttl_seconds)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="BORROWER_OTP_REQUESTED",
            actor_id=user.id,
            actor_role_snapshot=RoleCode.RESPONDENT.value,
            new_value={"loan_id": normalized_loan_id},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch: EmailDispatch | None = None
    if user.email:
        dispatch = EmailDispatch(
            kind="borrower_otp",
            kwargs={
                "to_email": user.email,
                "full_name": user.full_name,
                "loan_id": normalized_loan_id,
                "otp_code": otp_code,
                "expires_minutes": expires_minutes,
            },
        )

    return (
        BorrowerOtpRequestResponse(
            message=_GENERIC_OTP_MSG,
            expires_in_seconds=ttl_seconds,
            debug_otp=otp_code if is_debug_delivery_enabled() else None,
        ),
        dispatch,
    )


async def verify_borrower_otp(
    db: AsyncSession,
    *,
    payload: BorrowerOtpVerifyRequest,
    meta: RequestMeta,
) -> TokenResponse:
    normalized_loan_id = payload.loan_id.strip().upper()
    candidate_hash = hash_otp(payload.otp.strip(), normalized_loan_id)

    user = await _find_active_respondent_by_loan_id(db, normalized_loan_id)
    if user is None:
        raise AuthenticationError(
            "Invalid or expired verification code.",
            code="INVALID_OTP",
        )

    ok = await verify_and_consume_otp_hash(
        BORROWER_OTP_SCOPE,
        normalized_loan_id,
        candidate_hash,
        max_attempts=OTP_MAX_ATTEMPTS,
    )
    if not ok:
        raise AuthenticationError(
            "Invalid or expired verification code.",
            code="INVALID_OTP",
        )

    user.last_login_at = utcnow()
    roles = await load_user_role_codes(db, user.id)
    token_resp, _jti = await _issue_session_tokens(
        db,
        user=user,
        roles=roles,
        meta=meta,
        device_label=payload.device_label,
        extra_claims={"loan_id": user.loan_id or normalized_loan_id},
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="BORROWER_OTP_LOGIN",
            actor_id=user.id,
            actor_role_snapshot=RoleCode.RESPONDENT.value,
            new_value={"loan_id": normalized_loan_id},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    return token_resp


async def forgot_password(
    db: AsyncSession,
    *,
    payload: ForgotPasswordRequest,
    meta: RequestMeta,
) -> tuple[ForgotPasswordResponse, EmailDispatch | None]:
    user = await _find_user_by_email_or_staff_code(db, payload.email)
    if user is None or user.status in {UserStatus.INACTIVE.value, UserStatus.SUSPENDED.value}:
        return ForgotPasswordResponse(message=_GENERIC_FORGOT_MSG), None

    now = utcnow()

    if user.scope == RoleScope.PLATFORM.value:
        existing_pending = (
            await db.execute(
                select(PasswordResetRequest.id)
                .where(
                    PasswordResetRequest.user_id == user.id,
                    PasswordResetRequest.request_type == PasswordResetType.ADMIN_APPROVAL.value,
                    PasswordResetRequest.status == PasswordResetStatus.PENDING.value,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_pending is not None:
            return ForgotPasswordResponse(message=_GENERIC_FORGOT_MSG), None

        ticket = PasswordResetRequest(
            user_id=user.id,
            request_type=PasswordResetType.ADMIN_APPROVAL.value,
            status=PasswordResetStatus.PENDING.value,
            reason=payload.reason.strip() if payload.reason else None,
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        )
        db.add(ticket)
        await db.flush()

        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="PASSWORD_RESET_REQUEST",
                entity_id=str(ticket.id),
                action="PASSWORD_RESET_REQUESTED",
                actor_id=user.id,
                actor_staff_code_snapshot=user.staff_code,
                reason=ticket.reason,
                new_value={"request_type": PasswordResetType.ADMIN_APPROVAL.value},
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        await db.commit()
        return ForgotPasswordResponse(message=_GENERIC_FORGOT_MSG), None

    await db.execute(
        update(PasswordResetRequest)
        .where(
            PasswordResetRequest.user_id == user.id,
            PasswordResetRequest.request_type == PasswordResetType.SELF_SERVICE.value,
            PasswordResetRequest.status == PasswordResetStatus.PENDING.value,
        )
        .values(status=PasswordResetStatus.EXPIRED.value)
    )

    raw_token = generate_opaque_token(32)
    expires_at = now + timedelta(minutes=PASSWORD_RESET_EXPIRE_MINUTES)
    req = PasswordResetRequest(
        user_id=user.id,
        request_type=PasswordResetType.SELF_SERVICE.value,
        status=PasswordResetStatus.PENDING.value,
        token_hash=hash_opaque_token(raw_token),
        expires_at=expires_at,
        ip_address=meta.ip_address,
        user_agent=meta.user_agent,
    )
    db.add(req)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="PASSWORD_RESET_REQUEST",
            entity_id=str(req.id),
            action="PASSWORD_RESET_LINK_ISSUED",
            actor_id=user.id,
            new_value={
                "request_type": PasswordResetType.SELF_SERVICE.value,
                "expires_at": expires_at.isoformat(),
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch: EmailDispatch | None = None
    if user.email:
        dispatch = EmailDispatch(
            kind="reset_link",
            kwargs={
                "to_email": user.email,
                "full_name": user.full_name,
                "raw_token": raw_token,
                "expires_minutes": PASSWORD_RESET_EXPIRE_MINUTES,
                "reference_id": str(req.id),
            },
        )

    return (
        ForgotPasswordResponse(
            message=_GENERIC_FORGOT_MSG,
            debug_reset_token=raw_token if is_debug_delivery_enabled() else None,
        ),
        dispatch,
    )


async def reset_password(
    db: AsyncSession,
    *,
    payload: ResetPasswordRequest,
    meta: RequestMeta,
) -> MessageResponse:
    validate_new_password_or_raise(payload.new_password)
    token_hash = hash_opaque_token(payload.token.strip())

    req = (
        await db.execute(
            select(PasswordResetRequest)
            .where(
                PasswordResetRequest.token_hash == token_hash,
                PasswordResetRequest.request_type == PasswordResetType.SELF_SERVICE.value,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    now = utcnow()
    if (
        req is None
        or req.status != PasswordResetStatus.PENDING.value
        or req.consumed_at is not None
    ):
        raise ValidationDomainError(
            "Password reset token is invalid or has already been used.",
            code="INVALID_RESET_TOKEN",
        )

    if req.expires_at is not None and req.expires_at <= now:
        req.status = PasswordResetStatus.EXPIRED.value
        await db.commit()
        raise ValidationDomainError(
            "Password reset token has expired.",
            code="RESET_TOKEN_EXPIRED",
        )

    user = (
        await db.execute(select(User).where(User.id == req.user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("Account no longer exists.", code="USER_NOT_FOUND")
    if user.status in {UserStatus.INACTIVE.value, UserStatus.SUSPENDED.value}:
        raise ForbiddenError(f"Account is {user.status}.", code="ACCOUNT_INACTIVE")

    user.password_hash = get_password_hash(payload.new_password)
    user.must_change_password = False
    user.failed_login_attempts = 0
    user.locked_until = None
    user.token_version += 1

    await revoke_all_user_refresh_tokens(db, user.id, now)

    req.status = PasswordResetStatus.CONSUMED.value
    req.consumed_at = now

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="PASSWORD_RESET_COMPLETED",
            actor_id=user.id,
            new_value={"request_id": str(req.id)},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    return MessageResponse(message="Password has been reset successfully. Please log in.")


async def list_password_reset_requests(
    db: AsyncSession,
    *,
    status_filter: str = "PENDING",
    limit: int = 20,
    offset: int = 0,
) -> PasswordResetRequestListResponse:
    reviewer = aliased(User)
    filters = [
        PasswordResetRequest.request_type == PasswordResetType.ADMIN_APPROVAL.value,
    ]
    if status_filter != "ALL":
        filters.append(PasswordResetRequest.status == status_filter)

    total = int(
        (
            await db.execute(
                select(func.count(PasswordResetRequest.id)).where(*filters)
            )
        ).scalar_one()
    )

    stmt = (
        select(
            PasswordResetRequest,
            User.email.label("user_email"),
            User.full_name.label("user_full_name"),
            User.staff_code.label("user_staff_code"),
            reviewer.staff_code.label("reviewed_by_staff_code"),
            reviewer.full_name.label("reviewed_by_name"),
        )
        .join(User, User.id == PasswordResetRequest.user_id)
        .outerjoin(reviewer, reviewer.id == PasswordResetRequest.reviewed_by_id)
        .where(*filters)
        .order_by(
            PasswordResetRequest.created_at.desc(),
            PasswordResetRequest.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    rows = (await db.execute(stmt)).all()
    items = [
        PasswordResetRequestItem(
            id=row.PasswordResetRequest.id,
            user_id=row.PasswordResetRequest.user_id,
            user_email=row.user_email,
            user_full_name=row.user_full_name,
            user_staff_code=row.user_staff_code,
            request_type=PasswordResetType(row.PasswordResetRequest.request_type),
            status=PasswordResetStatus(row.PasswordResetRequest.status),
            reason=row.PasswordResetRequest.reason,
            ip_address=row.PasswordResetRequest.ip_address,
            user_agent=row.PasswordResetRequest.user_agent,
            reviewed_by_id=row.PasswordResetRequest.reviewed_by_id,
            reviewed_by_staff_code=row.reviewed_by_staff_code,
            reviewed_by_name=row.reviewed_by_name,
            reviewed_at=row.PasswordResetRequest.reviewed_at,
            review_note=row.PasswordResetRequest.review_note,
            expires_at=row.PasswordResetRequest.expires_at,
            consumed_at=row.PasswordResetRequest.consumed_at,
            created_at=row.PasswordResetRequest.created_at,
            updated_at=row.PasswordResetRequest.updated_at,
        )
        for row in rows
    ]
    return PasswordResetRequestListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


async def _load_pending_admin_ticket_for_decision(
    db: AsyncSession,
    *,
    request_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> tuple[PasswordResetRequest, User]:
    ticket = (
        await db.execute(
            select(PasswordResetRequest)
            .where(
                PasswordResetRequest.id == request_id,
                PasswordResetRequest.request_type == PasswordResetType.ADMIN_APPROVAL.value,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise NotFoundError(
            "Password reset request not found.",
            code="RESET_REQUEST_NOT_FOUND",
        )
    if ticket.status != PasswordResetStatus.PENDING.value:
        raise ConflictError(
            f"Password reset request is already {ticket.status}.",
            code="RESET_REQUEST_ALREADY_PROCESSED",
        )
    if ticket.user_id == principal.user_id:
        raise ForbiddenError(
            "You cannot approve or reject your own password reset request.",
            code="SELF_REVIEW_FORBIDDEN",
        )

    target_user = (
        await db.execute(select(User).where(User.id == ticket.user_id).with_for_update())
    ).scalar_one_or_none()
    if target_user is None:
        raise NotFoundError("Target user account not found.", code="USER_NOT_FOUND")

    target_roles = await load_user_role_codes(db, target_user.id)
    if RoleCode.SUPER_ADMIN.value in target_roles and not principal.is_super_admin:
        raise ForbiddenError(
            "Only a Super Admin can review a Super Admin password reset request.",
            code="INSUFFICIENT_PRIVILEGE",
        )
    return ticket, target_user


async def approve_password_reset_request(
    db: AsyncSession,
    *,
    request_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
    review_note: str | None,
    meta: RequestMeta,
) -> tuple[PasswordResetDecisionResponse, EmailDispatch | None]:
    ticket, target_user = await _load_pending_admin_ticket_for_decision(
        db, request_id=request_id, principal=principal
    )

    now = utcnow()
    temp_password = generate_temporary_password(14)

    target_user.password_hash = get_password_hash(temp_password)
    target_user.must_change_password = True
    target_user.failed_login_attempts = 0
    target_user.locked_until = None
    target_user.token_version += 1

    revoked_count = await revoke_all_user_refresh_tokens(db, target_user.id, now)

    clean_note = review_note.strip() if review_note else None
    ticket.status = PasswordResetStatus.APPROVED.value
    ticket.reviewed_by_id = principal.user_id
    ticket.reviewed_at = now
    ticket.review_note = clean_note

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="PASSWORD_RESET_REQUEST",
            entity_id=str(ticket.id),
            action="PASSWORD_RESET_APPROVED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_note,
            new_value={
                "target_user_id": str(target_user.id),
                "target_staff_code": target_user.staff_code,
                "revoked_refresh_tokens": revoked_count,
                "must_change_password": True,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch: EmailDispatch | None = None
    if target_user.email:
        dispatch = EmailDispatch(
            kind="reset_decision",
            kwargs={
                "to_email": target_user.email,
                "full_name": target_user.full_name,
                "staff_code": target_user.staff_code,
                "approved": True,
                "temp_password": temp_password,
                "review_note": clean_note,
                "decided_at_ist": format_ist(now_ist()),
                "reference_id": str(ticket.id),
            },
        )

    return (
        PasswordResetDecisionResponse(
            id=ticket.id,
            user_id=target_user.id,
            user_staff_code=target_user.staff_code,
            status=PasswordResetStatus.APPROVED,
            reviewed_at=now,
            review_note=clean_note,
            message="Password reset approved. Temporary password issued and all sessions revoked.",
            debug_temporary_password=temp_password if is_debug_delivery_enabled() else None,
        ),
        dispatch,
    )


async def reject_password_reset_request(
    db: AsyncSession,
    *,
    request_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
    review_note: str,
    meta: RequestMeta,
) -> tuple[PasswordResetDecisionResponse, EmailDispatch | None]:
    ticket, target_user = await _load_pending_admin_ticket_for_decision(
        db, request_id=request_id, principal=principal
    )

    now = utcnow()
    clean_note = review_note.strip()
    ticket.status = PasswordResetStatus.REJECTED.value
    ticket.reviewed_by_id = principal.user_id
    ticket.reviewed_at = now
    ticket.review_note = clean_note

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="PASSWORD_RESET_REQUEST",
            entity_id=str(ticket.id),
            action="PASSWORD_RESET_REJECTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_note,
            new_value={
                "target_user_id": str(target_user.id),
                "target_staff_code": target_user.staff_code,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch: EmailDispatch | None = None
    if target_user.email:
        dispatch = EmailDispatch(
            kind="reset_decision",
            kwargs={
                "to_email": target_user.email,
                "full_name": target_user.full_name,
                "staff_code": target_user.staff_code,
                "approved": False,
                "temp_password": None,
                "review_note": clean_note,
                "decided_at_ist": format_ist(now_ist()),
                "reference_id": str(ticket.id),
            },
        )

    return (
        PasswordResetDecisionResponse(
            id=ticket.id,
            user_id=target_user.id,
            user_staff_code=target_user.staff_code,
            status=PasswordResetStatus.REJECTED,
            reviewed_at=now,
            review_note=clean_note,
            message="Password reset request rejected.",
        ),
        dispatch,
    )