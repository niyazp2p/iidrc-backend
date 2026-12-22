import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.modules.cases.schemas import CasePartyInput
from app.modules.leads.models import LeadStatus

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")


class LeadCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=160)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=32)
    organization_name: str | None = Field(default=None, max_length=200)
    dispute_category: str = Field(..., min_length=2, max_length=80)
    claim_amount_estimate: Decimal | None = Field(
        default=None, ge=0, max_digits=15, decimal_places=2
    )
    summary: str = Field(..., min_length=10, max_length=5000)
    source: str = Field(default="WEBSITE", min_length=2, max_length=40)

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        s = v.strip()
        if not _PHONE_PATTERN.match(s):
            raise ValueError("Invalid phone number format.")
        return s


class LeadUpdateRequest(BaseModel):
    status: Literal[LeadStatus.CONTACTED, LeadStatus.REJECTED] | None = None
    rejection_reason: str | None = Field(default=None, max_length=1000)
    internal_notes: str | None = Field(default=None, max_length=3000)
    assigned_to_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _check_rejection_reason(self) -> "LeadUpdateRequest":
        if self.status == LeadStatus.REJECTED and not (
            self.rejection_reason and self.rejection_reason.strip()
        ):
            raise ValueError("rejection_reason is required when rejecting a lead.")
        return self


class LeadConvertRequest(BaseModel):
    target_status: Literal["DRAFT", "REGISTERED"] = "DRAFT"
    title: str | None = Field(default=None, min_length=3, max_length=240)
    claimant_org_id: uuid.UUID | None = None
    loan_id: str | None = Field(default=None, max_length=100)
    claim_amount: Decimal | None = Field(default=None, ge=0, max_digits=15, decimal_places=2)
    parties: list[CasePartyInput] = Field(default_factory=list, max_length=25)


class LeadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    lead_code: str
    name: str
    email: str
    phone: str | None = None
    organization_name: str | None = None
    dispute_category: str
    claim_amount_estimate: Decimal | None = None
    summary: str
    source: str
    status: LeadStatus
    rejection_reason: str | None = None
    internal_notes: str | None = None
    assigned_to_id: uuid.UUID | None = None
    converted_case_id: uuid.UUID | None = None
    converted_case_no: str | None = None
    converted_by_id: uuid.UUID | None = None
    converted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class LeadCreateResponse(BaseModel):
    id: uuid.UUID
    lead_code: str
    status: LeadStatus
    message: str


class LeadListResponse(BaseModel):
    items: list[LeadResponse]
    total: int
    limit: int
    offset: int


class LeadConvertResponse(BaseModel):
    lead_id: uuid.UUID
    lead_code: str
    case_id: uuid.UUID
    case_no: str | None = None
    case_status: str
    respondent_account_warning: str | None = None
    message: str