from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.invoicing.models import (
    InvoiceOverrideType,
    InvoiceStatus,
    InvoiceType,
)


class InvoiceGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_id: UUID | None = None
    client_org_id: UUID | None = None
    invoice_type: InvoiceType
    trigger_stage: int | None = Field(default=None, ge=1, le=11)
    base_amount: Decimal = Field(..., gt=0, max_digits=14, decimal_places=2)
    gst_rate: Decimal = Field(default=Decimal("18.00"), ge=0, le=100, max_digits=5, decimal_places=2)
    blocks_stage: bool = Field(default=False)
    due_at: datetime | None = None


class InvoiceOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    override_type: InvoiceOverrideType
    reason: str = Field(..., min_length=5, max_length=1500)


class PaymentMockWebhookRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    invoice_no: str = Field(..., min_length=4, max_length=40)
    provider_ref: str = Field(default="mock_txn_001", max_length=120)


class InvoiceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    invoice_no: str
    case_id: UUID | None = None
    client_org_id: UUID | None = None
    invoice_type: InvoiceType
    trigger_stage: int | None = None
    base_amount: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    total_amount: Decimal
    status: InvoiceStatus
    payment_link: str | None = None
    blocks_stage: bool
    due_at: datetime | None = None
    paid_at: datetime | None = None
    created_at: datetime