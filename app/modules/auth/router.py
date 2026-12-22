import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    bearer_scheme,
    get_current_principal,
    require_permission,
)
from app.modules.auth import emails, service
from app.modules.auth.dependencies import (
    RequestMeta,
    enforce_rate_limit,
    get_access_token_remaining_ttl,
    get_request_meta,
)
from app.modules.auth.schemas import (
    BorrowerOtpRequest,
    BorrowerOtpRequestResponse,
    BorrowerOtpVerifyRequest,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    LoginRequest,
    LogoutRequest,
    MeResponse,
    MessageResponse,
    PasswordResetApproveRequest,
    PasswordResetDecisionResponse,
    PasswordResetRejectRequest,
    PasswordResetRequestListResponse,
    RefreshTokenRequest,
    RegisterRequest,
    RegisterResponse,
    ResetPasswordRequest,
    TokenResponse,
)

router = APIRouter()

_FIFTEEN_MIN = 900


def _dispatch_email(dispatch: service.EmailDispatch | None) -> bool:
    if dispatch is None:
        return False
    if dispatch.kind == "borrower_otp":
        return emails.enqueue_borrower_otp_email(**dispatch.kwargs) is not None
    if dispatch.kind == "reset_link":
        return emails.enqueue_password_reset_link_email(**dispatch.kwargs) is not None
    if dispatch.kind == "reset_decision":
        return emails.enqueue_password_reset_decision_email(**dispatch.kwargs) is not None
    return False


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@router.post(
    "/auth/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Authentication"],
    summary="Register",
)
async def register(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> RegisterResponse:
    await enforce_rate_limit("auth_register_ip", meta.ip_address, 10, _FIFTEEN_MIN)
    return await service.register_claimant(db, payload, meta)


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    tags=["Authentication"],
    summary="Login",
)
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> TokenResponse:
    max_req = settings.LOGIN_RATE_LIMIT_MAX
    win_s = settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS
    await enforce_rate_limit("auth_login_ip", meta.ip_address, max_req, win_s)
    await enforce_rate_limit("auth_login_id", payload.email, max_req, win_s)
    return await service.login_user(db, payload, meta)


@router.post(
    "/auth/refresh",
    response_model=TokenResponse,
    tags=["Authentication"],
    summary="Refresh Token",
)
async def refresh_token(
    payload: RefreshTokenRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> TokenResponse:
    await enforce_rate_limit("auth_refresh_ip", meta.ip_address, 30, _FIFTEEN_MIN)
    return await service.refresh_session(db, payload, meta)


@router.get(
    "/auth/me",
    response_model=MeResponse,
    tags=["Authentication"],
    summary="Get Me",
)
async def get_me(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MeResponse:
    return service.build_me_response(principal)


@router.post(
    "/auth/change-password",
    response_model=TokenResponse,
    tags=["Authentication"],
    summary="Change Password",
)
async def change_password(
    payload: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    meta: RequestMeta = Depends(get_request_meta),
) -> TokenResponse:
    ttl = get_access_token_remaining_ttl(credentials)
    return await service.change_password(
        db,
        principal=principal,
        payload=payload,
        current_access_ttl=ttl,
        meta=meta,
    )


@router.post(
    "/auth/logout",
    response_model=MessageResponse,
    tags=["Authentication"],
    summary="Logout",
)
async def logout(
    payload: LogoutRequest | None = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> MessageResponse:
    ttl = get_access_token_remaining_ttl(credentials)
    return await service.logout_user(
        db,
        principal=principal,
        refresh_token=payload.refresh_token if payload else None,
        current_access_ttl=ttl,
    )


@router.post(
    "/auth/logout-all",
    response_model=MessageResponse,
    tags=["Authentication"],
    summary="Logout All",
)
async def logout_all(
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    meta: RequestMeta = Depends(get_request_meta),
) -> MessageResponse:
    ttl = get_access_token_remaining_ttl(credentials)
    return await service.logout_all_sessions(
        db,
        principal=principal,
        current_access_ttl=ttl,
        meta=meta,
    )


@router.post(
    "/auth/borrower/request-otp",
    response_model=BorrowerOtpRequestResponse,
    response_model_exclude_none=True,
    tags=["Authentication"],
    summary="Request Borrower OTP",
)
async def request_borrower_otp(
    payload: BorrowerOtpRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> BorrowerOtpRequestResponse:
    await enforce_rate_limit("auth_otp_req_ip", meta.ip_address, 5, _FIFTEEN_MIN)
    await enforce_rate_limit("auth_otp_req_loan", payload.loan_id, 5, _FIFTEEN_MIN)
    resp, dispatch = await service.request_borrower_otp(
        db, loan_id=payload.loan_id, meta=meta
    )
    _dispatch_email(dispatch)
    return resp


@router.post(
    "/auth/borrower/verify-otp",
    response_model=TokenResponse,
    tags=["Authentication"],
    summary="Verify Borrower OTP",
)
async def verify_borrower_otp(
    payload: BorrowerOtpVerifyRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> TokenResponse:
    await enforce_rate_limit("auth_otp_ver_ip", meta.ip_address, 10, _FIFTEEN_MIN)
    await enforce_rate_limit("auth_otp_ver_loan", payload.loan_id, 10, _FIFTEEN_MIN)
    return await service.verify_borrower_otp(db, payload=payload, meta=meta)


# ---------------------------------------------------------------------------
# Password Recovery
# ---------------------------------------------------------------------------


@router.post(
    "/auth/forgot-password",
    response_model=ForgotPasswordResponse,
    response_model_exclude_none=True,
    tags=["Password Recovery"],
    summary="Forgot Password",
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> ForgotPasswordResponse:
    await enforce_rate_limit("auth_forgot_ip", meta.ip_address, 5, _FIFTEEN_MIN)
    await enforce_rate_limit("auth_forgot_id", payload.email, 5, _FIFTEEN_MIN)
    resp, dispatch = await service.forgot_password(db, payload=payload, meta=meta)
    _dispatch_email(dispatch)
    return resp


@router.post(
    "/auth/reset-password",
    response_model=MessageResponse,
    tags=["Password Recovery"],
    summary="Reset Password",
)
async def reset_password(
    payload: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> MessageResponse:
    await enforce_rate_limit("auth_reset_ip", meta.ip_address, 10, _FIFTEEN_MIN)
    return await service.reset_password(db, payload=payload, meta=meta)


@router.get(
    "/admin/password-reset-requests",
    response_model=PasswordResetRequestListResponse,
    tags=["Password Recovery"],
    summary="List Staff Password Reset Requests",
)
async def list_password_reset_requests(
    status_filter: Literal[
        "PENDING", "APPROVED", "REJECTED", "CONSUMED", "EXPIRED", "ALL"
    ] = Query(default="PENDING", alias="status"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:password_resets:approve")
    ),
) -> PasswordResetRequestListResponse:
    return await service.list_password_reset_requests(
        db,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/admin/password-reset-requests/{request_id}/approve",
    response_model=PasswordResetDecisionResponse,
    response_model_exclude_none=True,
    tags=["Password Recovery"],
    summary="Approve Staff Password Reset Request",
)
async def approve_password_reset_request(
    request_id: uuid.UUID,
    payload: PasswordResetApproveRequest | None = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:password_resets:approve")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> PasswordResetDecisionResponse:
    resp, dispatch = await service.approve_password_reset_request(
        db,
        request_id=request_id,
        principal=principal,
        review_note=payload.review_note if payload else None,
        meta=meta,
    )
    resp.email_queued = _dispatch_email(dispatch)
    return resp


@router.post(
    "/admin/password-reset-requests/{request_id}/reject",
    response_model=PasswordResetDecisionResponse,
    response_model_exclude_none=True,
    tags=["Password Recovery"],
    summary="Reject Staff Password Reset Request",
)
async def reject_password_reset_request(
    request_id: uuid.UUID,
    payload: PasswordResetRejectRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:password_resets:approve")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> PasswordResetDecisionResponse:
    resp, dispatch = await service.reject_password_reset_request(
        db,
        request_id=request_id,
        principal=principal,
        review_note=payload.review_note,
        meta=meta,
    )
    resp.email_queued = _dispatch_email(dispatch)
    return resp