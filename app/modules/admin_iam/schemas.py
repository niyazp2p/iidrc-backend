import re
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.core.rbac import RoleCode, RoleScope, UserStatus

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")
_ROLE_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


class MessageResponse(BaseModel):
    message: str


class RoleBrief(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    scope: RoleScope
    is_system_role: bool


class PermissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    namespace: str
    description: str
    created_at: datetime


class RoleResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    description: str | None = None
    scope: RoleScope
    is_system_role: bool
    permissions: list[str]
    created_at: datetime
    updated_at: datetime


class RoleCreateRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    scope: RoleScope = RoleScope.PLATFORM
    permission_codes: list[str] = Field(default_factory=list)

    @field_validator("code")
    @classmethod
    def _clean_code(cls, v: str) -> str:
        cleaned = v.strip().upper().replace(" ", "_").replace("-", "_")
        if not _ROLE_CODE_PATTERN.match(cleaned):
            raise ValueError(
                "Role code must start with a letter and contain only uppercase letters, digits, and underscores."
            )
        return cleaned

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Role name must be at least 2 characters.")
        return cleaned


class RolePermissionUpdateRequest(BaseModel):
    permission_codes: list[str] = Field(default_factory=list)


class RoleAssignmentRequest(BaseModel):
    role_id: uuid.UUID | None = None
    role_code: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _require_role_identifier(self) -> "RoleAssignmentRequest":
        if self.role_id is None and not (self.role_code and self.role_code.strip()):
            raise ValueError("Either 'role_id' or 'role_code' must be provided.")
        return self


class RoleAssignmentResponse(BaseModel):
    user_id: uuid.UUID
    role_id: uuid.UUID
    role_code: str
    assigned_at: datetime
    message: str


class RoleRevokeResponse(BaseModel):
    user_id: uuid.UUID
    role_id: uuid.UUID
    role_code: str
    message: str


class AdminDelegationItem(BaseModel):
    id: uuid.UUID
    target_user_id: uuid.UUID
    permission_code: str
    granted_by_id: uuid.UUID
    granted_by_staff_code: str | None = None
    reason: str
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by_id: uuid.UUID | None = None
    is_active: bool
    created_at: datetime


class AdminDelegationGrantRequest(BaseModel):
    permission_codes: list[str] = Field(..., min_length=1, max_length=50)
    reason: str = Field(..., min_length=3, max_length=1000)
    expires_at: datetime | None = None

    @field_validator("permission_codes")
    @classmethod
    def _clean_codes(cls, v: list[str]) -> list[str]:
        deduped = list(dict.fromkeys(code.strip() for code in v if code and code.strip()))
        if not deduped:
            raise ValueError("At least one valid permission code is required.")
        return deduped


class AdminDelegationListResponse(BaseModel):
    target_user_id: uuid.UUID
    items: list[AdminDelegationItem]


class StaffCodeHistoryItem(BaseModel):
    id: uuid.UUID
    old_staff_code: str
    new_staff_code: str
    old_role_code: str
    new_role_code: str
    promoted_by_id: uuid.UUID
    promoted_by_staff_code: str | None = None
    reason: str
    effective_at: datetime


class StaffUserCreateRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(..., min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    role_code: RoleCode = RoleCode.CASE_MANAGER
    password: str | None = Field(
        default=None,
        min_length=10,
        max_length=128,
        description="Optional initial password; auto-generated if omitted.",
    )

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


class StaffUserCreateResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    phone: str | None = None
    staff_code: str
    scope: RoleScope
    status: UserStatus
    roles: list[str]
    must_change_password: bool
    email_queued: bool = False
    debug_temporary_password: str | None = None
    created_at: datetime
    message: str


class AdminUserListItem(BaseModel):
    id: uuid.UUID
    email: str | None = None
    phone: str | None = None
    full_name: str
    staff_code: str | None = None
    loan_id: str | None = None
    scope: RoleScope
    status: UserStatus
    roles: list[str]
    must_change_password: bool
    last_login_at: datetime | None = None
    created_at: datetime


class AdminUserListResponse(BaseModel):
    items: list[AdminUserListItem]
    total: int
    limit: int
    offset: int


class AdminUserDetailResponse(BaseModel):
    id: uuid.UUID
    email: str | None = None
    phone: str | None = None
    full_name: str
    staff_code: str | None = None
    loan_id: str | None = None
    claimant_org_id: uuid.UUID | None = None
    scope: RoleScope
    status: UserStatus
    token_version: int
    must_change_password: bool
    failed_login_attempts: int
    locked_until: datetime | None = None
    last_login_at: datetime | None = None
    roles: list[RoleBrief]
    active_delegations: list[AdminDelegationItem]
    staff_code_history: list[StaffCodeHistoryItem]
    created_at: datetime
    updated_at: datetime


class UserStatusUpdateRequest(BaseModel):
    status: UserStatus
    reason: str | None = Field(default=None, max_length=1000)


class UserStatusUpdateResponse(BaseModel):
    id: uuid.UUID
    staff_code: str | None = None
    previous_status: UserStatus
    status: UserStatus
    sessions_revoked: bool
    updated_at: datetime
    message: str


class StaffPromoteRequest(BaseModel):
    target_role_code: RoleCode
    reason: str = Field(..., min_length=3, max_length=1000)


class StaffPromoteResponse(BaseModel):
    id: uuid.UUID
    old_staff_code: str
    new_staff_code: str
    old_role_code: str
    new_role_code: str
    effective_at: datetime
    effective_at_ist: str
    must_change_password: bool
    email_queued: bool = False
    debug_temporary_password: str | None = None
    message: str


class ForceLogoutRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)


class ForceLogoutResponse(BaseModel):
    user_id: uuid.UUID
    staff_code: str | None = None
    revoked_refresh_tokens: int
    token_version: int
    message: str