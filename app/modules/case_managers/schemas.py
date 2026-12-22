import re
import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.rbac import RoleScope, UserStatus

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")


def _clean_phone(v: str | None) -> str | None:
    if v is None:
        return None
    cleaned = v.strip()
    if not cleaned:
        return None
    if not _PHONE_PATTERN.match(cleaned):
        raise ValueError("Invalid phone number format.")
    return cleaned


class CaseManagerAdminCreate(BaseModel):
    """Provisions a new CASE_MANAGER user + workload profile."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    full_name: str = Field(..., min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    password: str | None = Field(default=None, min_length=10, max_length=128)

    department: str | None = Field(default=None, max_length=100)
    designation: str | None = Field(default=None, max_length=120)
    specializations: list[str] = Field(default_factory=list, max_length=25)
    max_active_cases: int = Field(default=50, ge=1, le=1000)
    is_available_for_assignment: bool = True
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return cleaned

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, v: str | None) -> str | None:
        return _clean_phone(v)

    @field_validator("specializations")
    @classmethod
    def _clean_specs(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(s.strip() for s in v if s and s.strip()))


class CaseManagerAdminUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    department: str | None = Field(default=None, max_length=100)
    designation: str | None = Field(default=None, max_length=120)
    specializations: list[str] | None = Field(default=None, max_length=25)
    max_active_cases: int | None = Field(default=None, ge=1, le=1000)
    is_available_for_assignment: bool | None = None
    notes: str | None = Field(default=None, max_length=2000)
    status: UserStatus | None = None
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, v: str | None) -> str | None:
        return _clean_phone(v)

    @field_validator("specializations")
    @classmethod
    def _clean_specs(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return list(dict.fromkeys(s.strip() for s in v if s and s.strip()))


class CaseManagerWorkloadResponse(BaseModel):
    user_id: uuid.UUID
    staff_code: str | None = None
    full_name: str
    email: str | None = None
    status: UserStatus
    department: str | None = None
    designation: str | None = None
    is_available_for_assignment: bool = True
    primary_count: int = 0
    co_manager_count: int = 0
    paused_count: int = 0
    total_active: int = 0
    max_active_cases: int = 50
    utilization_pct: float = 0.0


class CaseManagerListItem(CaseManagerWorkloadResponse):
    profile_id: uuid.UUID | None = None
    phone: str | None = None
    specializations: list[str] = Field(default_factory=list)
    last_login_at: datetime | None = None
    created_at: datetime


class CaseManagerListResponse(BaseModel):
    items: list[CaseManagerListItem]
    total: int
    limit: int
    offset: int


class CaseManagerAssignmentBrief(BaseModel):
    assignment_id: uuid.UUID
    case_id: uuid.UUID
    case_no: str | None = None
    title: str
    case_status: str
    current_stage: int
    is_sla_paused: bool
    claim_amount: Decimal | None = None
    assignment_role: str
    is_active: bool
    assigned_at: datetime
    unassigned_at: datetime | None = None


class CaseManagerDetailResponse(CaseManagerListItem):
    notes: str | None = None
    scope: RoleScope = RoleScope.PLATFORM
    must_change_password: bool = False
    recent_assignments: list[CaseManagerAssignmentBrief] = Field(default_factory=list)


class CaseManagerCreateResponse(CaseManagerListItem):
    notes: str | None = None
    scope: RoleScope = RoleScope.PLATFORM
    must_change_password: bool = True
    email_queued: bool = False
    debug_temporary_password: str | None = None
    message: str


class CaseManagerUpdateResponse(CaseManagerDetailResponse):
    sessions_revoked: bool = False
    active_cases_requiring_reassignment: int = 0
    message: str


class TeamMonitoringResponse(BaseModel):
    managers: list[CaseManagerWorkloadResponse]
    total_managers: int
    available_managers: int
    unassigned_registered_cases: int


class CaseManagerCasesResponse(BaseModel):
    case_manager_id: uuid.UUID
    items: list[CaseManagerAssignmentBrief]
    total: int
    limit: int
    offset: int


class CaseManagerMeDashboardResponse(BaseModel):
    user_id: uuid.UUID
    staff_code: str | None = None
    full_name: str
    department: str | None = None
    designation: str | None = None
    is_available_for_assignment: bool = True
    primary_count: int = 0
    co_manager_count: int = 0
    paused_count: int = 0
    total_active: int = 0
    max_active_cases: int = 50
    utilization_pct: float = 0.0
    newly_assigned_last_7_days: int = 0