import re
import uuid
from datetime import datetime

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.rbac import RoleScope, UserStatus
from app.modules.auth.models import PasswordResetStatus, PasswordResetType

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")


class MessageResponse(BaseModel):
    message: str


class AuthUserSummary(BaseModel):
    id: uuid.UUID
    email: str | None = None
    full_name: str
    staff_code: str | None = None
    scope: RoleScope
    status: UserStatus
    roles: list[str]
    must_change_password: bool = False
    claimant_org_id: uuid.UUID | None = None
    client_org_role: str | None = None
    client_org_name: str | None = None
    client_org_code: str | None = None
    loan_id: str | None = None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_expires_in: int
    must_change_password: bool = False
    user: AuthUserSummary


class RegisterRequest(BaseModel):
    """Public self-registration is strictly restricted to CLAIMANT accounts."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    password: str = Field(..., min_length=10, max_length=128)
    full_name: str = Field(..., min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)

    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return cleaned

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if not _PHONE_PATTERN.match(cleaned):
            raise ValueError("Invalid phone number format.")
        return cleaned


class RegisterResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    phone: str | None = None
    scope: RoleScope
    status: UserStatus
    roles: list[str]
    created_at: datetime
    message: str


class LoginRequest(BaseModel):
    email: str = Field(
        ...,
        validation_alias=AliasChoices("email", "identifier"),
        min_length=3,
        max_length=255,
        description="Registered email address or staff code (e.g., IIDRC-SA-001).",
    )
    password: str = Field(..., min_length=1, max_length=128)
    device_label: str | None = Field(default=None, max_length=160)


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(..., min_length=16, max_length=2048)
    device_label: str | None = Field(default=None, max_length=160)


class LogoutRequest(BaseModel):
    refresh_token: str | None = Field(default=None, max_length=2048)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=10, max_length=128)
    device_label: str | None = Field(default=None, max_length=160)


class MeResponse(BaseModel):
    id: uuid.UUID
    email: str | None = None
    full_name: str
    staff_code: str | None = None
    scope: RoleScope
    status: UserStatus
    must_change_password: bool = False
    claimant_org_id: uuid.UUID | None = None
    client_org_role: str | None = None
    client_org_name: str | None = None
    client_org_code: str | None = None
    client_org_is_active: bool = True
    loan_id: str | None = None
    roles: list[str]
    permissions: list[str]
    delegated_permissions: list[str]
    effective_permissions: list[str]


class BorrowerOtpRequest(BaseModel):
    loan_id: str = Field(..., min_length=2, max_length=100)


class BorrowerOtpRequestResponse(BaseModel):
    message: str
    expires_in_seconds: int
    debug_otp: str | None = None


class BorrowerOtpVerifyRequest(BaseModel):
    loan_id: str = Field(..., min_length=2, max_length=100)
    otp: str = Field(..., min_length=4, max_length=12)
    device_label: str | None = Field(default=None, max_length=160)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(
        ...,
        validation_alias=AliasChoices("email", "identifier"),
        min_length=3,
        max_length=255,
        description="Registered email address or staff code.",
    )
    reason: str | None = Field(
        default=None,
        max_length=1000,
        description="Optional reason (recorded on Super Admin approval tickets for staff).",
    )


class ForgotPasswordResponse(BaseModel):
    message: str
    debug_reset_token: str | None = None


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=512)
    new_password: str = Field(..., min_length=10, max_length=128)


class PasswordResetRequestItem(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    user_email: str | None = None
    user_full_name: str
    user_staff_code: str | None = None
    request_type: PasswordResetType
    status: PasswordResetStatus
    reason: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    reviewed_by_id: uuid.UUID | None = None
    reviewed_by_staff_code: str | None = None
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None
    expires_at: datetime | None = None
    consumed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PasswordResetRequestListResponse(BaseModel):
    items: list[PasswordResetRequestItem]
    total: int
    limit: int
    offset: int


class PasswordResetApproveRequest(BaseModel):
    review_note: str | None = Field(default=None, max_length=1000)


class PasswordResetRejectRequest(BaseModel):
    review_note: str = Field(..., min_length=3, max_length=1000)


class PasswordResetDecisionResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    user_staff_code: str | None = None
    status: PasswordResetStatus
    reviewed_at: datetime | None = None
    review_note: str | None = None
    message: str
    email_queued: bool = False
    debug_temporary_password: str | None = None