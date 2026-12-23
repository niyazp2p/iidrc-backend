import re
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.core.rbac import ClientOrgRole, RoleScope, UserStatus
from app.modules.platform_users.models import ClientOrgType, EmpanelmentStatus

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")
_ORG_CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_\-]{1,31}$")
_GSTIN_PATTERN = re.compile(r"^[0-9A-Z]{15}$")
_PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")

_ALLOWED_CLIENT_USER_STATUSES = {
    UserStatus.ACTIVE,
    UserStatus.INACTIVE,
    UserStatus.SUSPENDED,
}


def _clean_optional_str(v: str | None) -> str | None:
    if v is None:
        return None
    cleaned = v.strip()
    return cleaned if cleaned else None


def _clean_optional_phone(v: str | None) -> str | None:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    if not _PHONE_PATTERN.match(cleaned):
        raise ValueError("Invalid phone number format.")
    return cleaned


def _clean_tag_list(v: list[str]) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in v if item and item.strip()))


# ---------------------------------------------------------------------------
# Claimant Org User Updates & Self-Service Client Portal
# ---------------------------------------------------------------------------


class ClaimantOrgUserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_org_role: ClientOrgRole | None = None
    status: UserStatus | None = None
    unlink: bool = False
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _validate_mutation(self) -> "ClaimantOrgUserUpdateRequest":
        if not self.unlink and self.client_org_role is None and self.status is None:
            raise ValueError("Provide client_org_role, status, or unlink=true.")
        if self.unlink and (self.client_org_role is not None or self.status is not None):
            raise ValueError("Cannot combine unlink=true with role or status updates.")
        if self.status is not None and self.status not in _ALLOWED_CLIENT_USER_STATUSES:
            raise ValueError("status must be ACTIVE, INACTIVE, or SUSPENDED.")
        return self


class ClaimantOrgUserUpdateResponse(BaseModel):
    org_id: uuid.UUID
    user_id: uuid.UUID
    staff_code: str | None = None
    email: str | None = None
    full_name: str
    client_org_role: ClientOrgRole | None = None
    status: UserStatus
    unlinked: bool = False
    sessions_revoked: int = 0
    message: str


class ClientAssignedManagerBrief(BaseModel):
    user_id: uuid.UUID
    full_name: str
    staff_code: str | None = None
    email: str | None = None
    phone: str | None = None
    department: str | None = None
    designation: str | None = None
    active_case_count: int = 0


class ClientSelfOrgResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    org_type: str
    gstin: str | None = None
    city: str | None = None
    state: str | None = None
    is_active: bool
    my_client_org_role: ClientOrgRole | None = None
    total_cases: int = 0
    active_cases: int = 0
    active_folders: int = 0
    pending_bulk_requests: int = 0
    assigned_case_managers: list[ClientAssignedManagerBrief] = Field(default_factory=list)


class ClientTeamMemberItem(BaseModel):
    id: uuid.UUID
    email: str | None = None
    full_name: str
    phone: str | None = None
    staff_code: str | None = None
    client_org_role: ClientOrgRole | None = None
    status: UserStatus
    last_login_at: datetime | None = None
    created_at: datetime


class ClientTeamListResponse(BaseModel):
    org_id: uuid.UUID
    org_code: str
    org_name: str
    items: list[ClientTeamMemberItem]
    total: int


# ---------------------------------------------------------------------------
# Claimant Organizations (NBFC / Bank / MSME / Fintech / Corporate)
# ---------------------------------------------------------------------------


class ClientOrgCreateRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=32)
    name: str = Field(..., min_length=2, max_length=200)
    org_type: ClientOrgType = ClientOrgType.NBFC

    gstin: str | None = Field(default=None, max_length=15)
    pan: str | None = Field(default=None, max_length=10)
    cin: str | None = Field(default=None, max_length=21)

    registered_address: str | None = Field(default=None, max_length=1000)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    pincode: str | None = Field(default=None, max_length=10)

    primary_contact_name: str | None = Field(default=None, max_length=160)
    primary_contact_email: EmailStr | None = None
    primary_contact_phone: str | None = Field(default=None, max_length=32)

    serial_prefix: str | None = Field(default=None, max_length=24)
    mis_recipient_emails: list[EmailStr] = Field(default_factory=list, max_length=20)

    @field_validator("code")
    @classmethod
    def _clean_code(cls, v: str) -> str:
        cleaned = v.strip().upper().replace(" ", "_")
        if not _ORG_CODE_PATTERN.match(cleaned):
            raise ValueError("Code must contain only uppercase letters, digits, hyphens, or underscores.")
        return cleaned

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Organization name must be at least 2 characters.")
        return cleaned

    @field_validator("gstin")
    @classmethod
    def _clean_gstin(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _GSTIN_PATTERN.match(upper):
            raise ValueError("GSTIN must be 15 alphanumeric characters.")
        return upper

    @field_validator("pan")
    @classmethod
    def _clean_pan(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _PAN_PATTERN.match(upper):
            raise ValueError("Invalid PAN format.")
        return upper

    @field_validator("cin", "serial_prefix")
    @classmethod
    def _clean_upper_opt(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        return cleaned.upper() if cleaned else None

    @field_validator("primary_contact_phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        return _clean_optional_phone(v)

    @field_validator("mis_recipient_emails")
    @classmethod
    def _clean_mis_emails(cls, v: list[EmailStr]) -> list[str]:
        return list(dict.fromkeys(str(e).strip().lower() for e in v))


class ClientOrgUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    org_type: ClientOrgType | None = None
    gstin: str | None = Field(default=None, max_length=15)
    pan: str | None = Field(default=None, max_length=10)
    cin: str | None = Field(default=None, max_length=21)
    registered_address: str | None = Field(default=None, max_length=1000)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    pincode: str | None = Field(default=None, max_length=10)
    primary_contact_name: str | None = Field(default=None, max_length=160)
    primary_contact_email: EmailStr | None = None
    primary_contact_phone: str | None = Field(default=None, max_length=32)
    serial_prefix: str | None = Field(default=None, max_length=24)
    mis_recipient_emails: list[EmailStr] | None = Field(default=None, max_length=20)
    is_active: bool | None = None

    @field_validator("gstin")
    @classmethod
    def _clean_gstin(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _GSTIN_PATTERN.match(upper):
            raise ValueError("GSTIN must be 15 alphanumeric characters.")
        return upper

    @field_validator("pan")
    @classmethod
    def _clean_pan(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _PAN_PATTERN.match(upper):
            raise ValueError("Invalid PAN format.")
        return upper

    @field_validator("cin", "serial_prefix")
    @classmethod
    def _clean_upper_opt(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        return cleaned.upper() if cleaned else None

    @field_validator("primary_contact_phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        return _clean_optional_phone(v)

    @field_validator("mis_recipient_emails")
    @classmethod
    def _clean_mis_emails(cls, v: list[EmailStr] | None) -> list[str] | None:
        if v is None:
            return None
        return list(dict.fromkeys(str(e).strip().lower() for e in v))


class ClientOrgUserBrief(BaseModel):
    id: uuid.UUID
    email: str | None = None
    full_name: str
    phone: str | None = None
    staff_code: str | None = None
    client_org_role: ClientOrgRole | None = None
    status: UserStatus
    last_login_at: datetime | None = None
    created_at: datetime


class ClientOrgItem(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    org_type: ClientOrgType
    gstin: str | None = None
    pan: str | None = None
    cin: str | None = None
    city: str | None = None
    state: str | None = None
    primary_contact_name: str | None = None
    primary_contact_email: str | None = None
    primary_contact_phone: str | None = None
    serial_prefix: str | None = None
    is_active: bool
    user_count: int = 0
    case_count: int = 0
    created_at: datetime
    updated_at: datetime


class ClientOrgDetailResponse(ClientOrgItem):
    registered_address: str | None = None
    pincode: str | None = None
    mis_recipient_emails: list[str] = Field(default_factory=list)
    created_by_id: uuid.UUID | None = None
    users: list[ClientOrgUserBrief] = Field(default_factory=list)


class ClientOrgListResponse(BaseModel):
    items: list[ClientOrgItem]
    total: int
    limit: int
    offset: int


class ClaimantOrgUserAttachRequest(BaseModel):
    """Link an existing CLAIMANT user OR provision a new one bound to the organization."""

    model_config = ConfigDict(extra="ignore")

    existing_user_id: uuid.UUID | None = None
    email: EmailStr | None = None
    full_name: str | None = Field(default=None, min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    password: str | None = Field(default=None, min_length=10, max_length=128)
    client_org_role: ClientOrgRole = ClientOrgRole.CLIENT_ADMIN

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        return _clean_optional_phone(v)

    @model_validator(mode="after")
    def _validate_mode(self) -> "ClaimantOrgUserAttachRequest":
        if self.existing_user_id is not None:
            return self
        if not self.email or not (self.full_name and self.full_name.strip()):
            raise ValueError(
                "Provide either 'existing_user_id' to link an account, or 'email' and 'full_name' to provision a new Claimant user."
            )
        return self


class ClaimantOrgUserAttachResponse(BaseModel):
    user_id: uuid.UUID
    claimant_org_id: uuid.UUID
    email: str | None = None
    full_name: str
    staff_code: str | None = None
    client_org_role: ClientOrgRole | None = None
    scope: RoleScope
    status: UserStatus
    roles: list[str]
    created_new: bool
    email_queued: bool = False
    debug_temporary_password: str | None = None
    message: str


# ---------------------------------------------------------------------------
# Arbitrators (Empanelled Neutrals)
# ---------------------------------------------------------------------------


class ArbitratorCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    full_name: str = Field(..., min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    password: str | None = Field(default=None, min_length=10, max_length=128)

    expertise_tags: list[str] = Field(default_factory=list, max_length=25)
    qualification: str | None = Field(default=None, max_length=160)
    bar_council_no: str | None = Field(default=None, max_length=80)
    years_experience: int | None = Field(default=None, ge=0, le=70)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    languages: list[str] = Field(default_factory=lambda: ["English"], max_length=15)
    bio: str | None = Field(default=None, max_length=3000)
    empanelment_status: EmpanelmentStatus = EmpanelmentStatus.ACTIVE
    max_active_cases: int = Field(default=30, ge=1, le=500)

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
        return _clean_optional_phone(v)

    @field_validator("expertise_tags", "languages")
    @classmethod
    def _clean_lists(cls, v: list[str]) -> list[str]:
        return _clean_tag_list(v)


class ArbitratorUpdateRequest(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    expertise_tags: list[str] | None = Field(default=None, max_length=25)
    qualification: str | None = Field(default=None, max_length=160)
    bar_council_no: str | None = Field(default=None, max_length=80)
    years_experience: int | None = Field(default=None, ge=0, le=70)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    languages: list[str] | None = Field(default=None, max_length=15)
    bio: str | None = Field(default=None, max_length=3000)
    empanelment_status: EmpanelmentStatus | None = None
    max_active_cases: int | None = Field(default=None, ge=1, le=500)
    is_active: bool | None = None

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        return _clean_optional_phone(v)

    @field_validator("expertise_tags", "languages")
    @classmethod
    def _clean_lists(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return _clean_tag_list(v)


class ArbitratorItem(BaseModel):
    user_id: uuid.UUID
    profile_id: uuid.UUID | None = None
    email: str | None = None
    full_name: str
    phone: str | None = None
    staff_code: str | None = None
    user_status: UserStatus
    expertise_tags: list[str] = Field(default_factory=list)
    qualification: str | None = None
    bar_council_no: str | None = None
    years_experience: int | None = None
    city: str | None = None
    state: str | None = None
    languages: list[str] = Field(default_factory=lambda: ["English"])
    empanelment_status: EmpanelmentStatus = EmpanelmentStatus.ACTIVE
    max_active_cases: int = 30
    is_active: bool = True
    last_login_at: datetime | None = None
    created_at: datetime


class ArbitratorDetailResponse(ArbitratorItem):
    bio: str | None = None
    must_change_password: bool = False
    updated_at: datetime


class ArbitratorCreateResponse(ArbitratorDetailResponse):
    email_queued: bool = False
    debug_temporary_password: str | None = None
    message: str


class ArbitratorListResponse(BaseModel):
    items: list[ArbitratorItem]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------------
# Respondents (Read-Only Borrower Directory)
# ---------------------------------------------------------------------------


class RespondentDirectoryItem(BaseModel):
    user_id: uuid.UUID
    loan_id: str | None = None
    full_name: str
    email: str | None = None
    phone: str | None = None
    status: UserStatus
    case_count: int = 0
    last_login_at: datetime | None = None
    created_at: datetime


class RespondentListResponse(BaseModel):
    items: list[RespondentDirectoryItem]
    total: int
    limit: int
    offset: int