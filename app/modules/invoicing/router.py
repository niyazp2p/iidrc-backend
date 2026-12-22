import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_roles,
)
from app.modules.invoicing.models import InvoiceStatus
from app.modules.invoicing.schemas import (
    InvoiceGenerateRequest,
    InvoiceOverrideRequest,
    InvoiceResponse,
    PaymentMockWebhookRequest,
)
from app.modules.invoicing.service import (
    apply_mock_payment_webhook,
    generate_invoice,
    list_invoices,
    override_invoice,
)

admin_invoices_router = APIRouter(prefix="/admin/invoices", tags=["Invoicing (Super Admin)"])
webhooks_router = APIRouter(prefix="/webhooks", tags=["Invoicing Webhooks"])


@admin_invoices_router.post(
    "/generate",
    response_model=InvoiceResponse,
    dependencies=[Depends(require_roles("SUPER_ADMIN"))],
)
async def generate_invoice_endpoint(
    payload: InvoiceGenerateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> InvoiceResponse:
    return await generate_invoice(
        db,
        case_id=payload.case_id,
        client_org_id=payload.client_org_id,
        invoice_type=payload.invoice_type,
        trigger_stage=payload.trigger_stage,
        base_amount=payload.base_amount,
        gst_rate=payload.gst_rate,
        blocks_stage=payload.blocks_stage,
        due_at=payload.due_at,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@admin_invoices_router.get(
    "",
    response_model=list[InvoiceResponse],
    dependencies=[Depends(require_roles("SUPER_ADMIN"))],
)
async def list_invoices_endpoint(
    status_filter: InvoiceStatus | None = Query(default=None),
    client_org_id: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[InvoiceResponse]:
    return await list_invoices(db, status_filter=status_filter, client_org_id=client_org_id)


@admin_invoices_router.patch(
    "/{invoice_id}/override",
    response_model=InvoiceResponse,
    dependencies=[Depends(require_roles("SUPER_ADMIN"))],
)
async def override_invoice_endpoint(
    invoice_id: uuid.UUID,
    payload: InvoiceOverrideRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> InvoiceResponse:
    return await override_invoice(
        db,
        invoice_id=invoice_id,
        override_type=payload.override_type,
        reason=payload.reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@webhooks_router.post("/payment-mock", response_model=InvoiceResponse)
async def payment_mock_webhook_endpoint(
    payload: PaymentMockWebhookRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    return await apply_mock_payment_webhook(
        db,
        invoice_no=payload.invoice_no,
        provider_ref=payload.provider_ref,
        ip_address=extract_client_ip(request),
    )