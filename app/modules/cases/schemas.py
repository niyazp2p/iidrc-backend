import re
import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.modules.cases.models import AssignmentRole, CaseClosureType, CaseStatus, PartyRole

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")


def _clean_opt(v: str | None) -> str | None:
    if v is None:
        return None
    s = v.strip()
    return s if s else None


class CasePartyInput(BaseModel):
    party_role: PartyRole
    full_name: str = Field(..., min_length=2, max_length=160)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=32)
    address: str | None = Field(default=None, max_length=1000)
    is_primary: bool = False

    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 2:
            raise ValueError("Party full name must be at least 2 characters.")
        return s

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        s = _clean_opt(v)
        if s is None:
            return None
        if not _PHONE_PATTERN.match(s):
            raise ValueError("Invalid phone number format.")
        return s


class CasePartyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID | None = None
    party_role: PartyRole
    full_name: str
    email: str | None = None
    phone: str | None = None
    address: str | None = None
    is_primary: bool
    created_at: datetime


class CaseDraftCreateRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=240)
    dispute_category: str = Field(..., min_length=2, max_length=80)
    loan_id: str | None = Field(default=None, max_length=100)
    claimant_org_id: uuid.UUID | None = None
    claim_amount: Decimal | None = Field(default=None, ge=0, max_digits=15, decimal_places=2)
    interest_rate: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    agreement_date: date | None = None
    default_date: date | None = None
    seat_of_arbitration: str = Field(default="New Delhi", min_length=2, max_length=100)
    language: str = Field(default="English", min_length=2, max_length=40)
    description: str | None = Field(default=None, max_length=5000)
    parties: list[CasePartyInput] = Field(default_factory=list, max_length=25)

    @field_validator("currency")
    @classmethod
    def _upper_currency(cls, v: str) -> str:
        return v.strip().upper()


class CaseDirectRegisterRequest(CaseDraftCreateRequest):
    claim_amount: Decimal = Field(..., ge=0, max_digits=15, decimal_places=2)
    parties: list[CasePartyInput] = Field(..., min_length=2, max_length=25)


class CaseUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=240)
    dispute_category: str | None = Field(default=None, min_length=2, max_length=80)
    loan_id: str | None = Field(default=None, max_length=100)
    claimant_org_id: uuid.UUID | None = None
    claim_amount: Decimal | None = Field(default=None, ge=0, max_digits=15, decimal_places=2)
    interest_rate: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    agreement_date: date | None = None
    default_date: date | None = None
    seat_of_arbitration: str | None = Field(default=None, min_length=2, max_length=100)
    language: str | None = Field(default=None, min_length=2, max_length=40)
    description: str | None = Field(default=None, max_length=5000)
    parties: list[CasePartyInput] | None = Field(default=None, max_length=25)


class CaseAssignmentResponse(BaseModel):
    id: uuid.UUID
    case_id: uuid.UUID
    case_manager_id: uuid.UUID
    manager_full_name: str | None = None
    manager_staff_code: str | None = None
    assignment_role: AssignmentRole
    is_active: bool
    assigned_by_id: uuid.UUID
    assigned_at: datetime
    reason: str
    unassigned_at: datetime | None = None
    unassign_reason: str | None = None


class CaseStatusHistoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    from_status: str | None = None
    to_status: str
    changed_by_id: uuid.UUID
    actor_staff_code_snapshot: str | None = None
    reason: str | None = None
    created_at: datetime


class CaseListItem(BaseModel):
    id: uuid.UUID
    case_no: str | None = None
    client_serial_no: str | None = None
    loan_id: str | None = None
    claimant_org_id: uuid.UUID | None = None
    bulk_folder_id: uuid.UUID | None = None
    import_batch_id: uuid.UUID | None = None
    title: str
    dispute_category: str
    claim_amount: Decimal | None = None
    currency: str
    status: CaseStatus
    current_stage: int
    is_archived: bool
    is_sla_paused: bool
    primary_manager_id: uuid.UUID | None = None
    primary_manager_staff_code: str | None = None
    submitted_at: datetime | None = None
    registered_at: datetime | None = None
    created_at: datetime


class CaseListResponse(BaseModel):
    items: list[CaseListItem]
    total: int
    limit: int
    offset: int


class CaseDetailResponse(BaseModel):
    id: uuid.UUID
    case_no: str | None = None
    client_serial_no: str | None = None
    loan_id: str | None = None
    claimant_org_id: uuid.UUID | None = None
    created_by_id: uuid.UUID
    import_batch_id: uuid.UUID | None = None
    bulk_folder_id: uuid.UUID | None = None
    source_lead_id: uuid.UUID | None = None
    source_lead_id: uuid.UUID | None = None
    title: str
    dispute_category: str
    claim_amount: Decimal | None = None
    interest_rate: Decimal | None = None
    currency: str
    agreement_date: date | None = None
    default_date: date | None = None
    seat_of_arbitration: str
    language: str
    description: str | None = None
    status: CaseStatus
    current_stage: int
    is_archived: bool
    is_sla_paused: bool
    paused_at: datetime | None = None
    pause_reason: str | None = None
    closure_type: CaseClosureType | None = None
    closure_reason: str | None = None
    closed_at: datetime | None = None
    submitted_at: datetime | None = None
    registered_at: datetime | None = None
    reviewed_by_id: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    review_notes: str | None = None
    parties: list[CasePartyResponse] = Field(default_factory=list)
    active_assignments: list[CaseAssignmentResponse] = Field(default_factory=list)
    status_history: list[CaseStatusHistoryResponse] = Field(default_factory=list)
    respondent_account_warning: str | None = None
    created_at: datetime
    updated_at: datetime


class CaseReviewApproveRequest(BaseModel):
    review_notes: str | None = Field(default=None, max_length=2000)


class CaseReviewReturnRequest(BaseModel):
    review_notes: str = Field(..., min_length=3, max_length=2000)


class CaseReviewRejectRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=2000)


class CaseAssignManagerRequest(BaseModel):
    case_manager_id: uuid.UUID
    assignment_role: AssignmentRole = AssignmentRole.PRIMARY
    reason: str = Field(..., min_length=3, max_length=1000)


class CaseReassignManagerRequest(BaseModel):
    new_case_manager_id: uuid.UUID
    reason: str = Field(..., min_length=3, max_length=1000)


class CaseReasonRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=2000)


class CaseMessageResponse(BaseModel):
    case_id: uuid.UUID
    message: str