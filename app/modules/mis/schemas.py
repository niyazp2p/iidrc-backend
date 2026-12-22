from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel


class MisReportResponse(BaseModel):
    generated_at_ist: str
    from_date: datetime | None = None
    to_date: datetime | None = None
    client_org_id: UUID | None = None
    total_cases: int
    total_vault_documents: int
    total_notices: int
    total_hearings: int
    total_invoices: int
    billed_amount_inr: Decimal
    paid_amount_inr: Decimal
    pending_locks: int


class MisExportJobResponse(BaseModel):
    export_format: str
    celery_task_id: str
    status: str