"""FastAPI router for Mail-Merge Batch Draft -> Test -> Submit workflow."""

from __future__ import annotations

import json
import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import ForbiddenError, ValidationDomainError
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.mail_merge import service
from app.modules.mail_merge.models import (
    MailMergeBatchStatus,
    MailMergeDispatchStatus,
    MailMergeItemStatus,
)
from app.modules.mail_merge.schemas import (
    MailMergeBatchCreateRequest,
    MailMergeBatchListResponse,
    MailMergeBatchPatchRequest,
    MailMergeBatchResponse,
    MailMergeCancelRequest,
    MailMergeCancelResponse,
    MailMergeItemListResponse,
    MailMergeItemPatchRequest,
    MailMergeItemResponse,
    MailMergePdfPreviewResponse,
    MailMergeSubmitRequest,
    MailMergeSubmitResponse,
    MailMergeTestRequest,
    MailMergeTestResponse,
)
from app.modules.notices.models import NoticeChannel

router = APIRouter(prefix="/mail-merge", tags=["Mail Merge"])


def _parse_json_field(raw: str | None, field_name: str, default):
    if raw is None or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationDomainError(f"Invalid JSON in '{field_name}': {exc}") from exc


# ---------------------------------------------------------------------------
# Static routes (declared strictly before /batches/{batch_id})
# ---------------------------------------------------------------------------


@router.post(
    "/batches/upload-and-create",
    response_model=MailMergeBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="One-Step Excel/CSV Upload + Mail-Merge Draft Batch Creation",
)
async def upload_and_create_batch(
    request: Request,
    file: UploadFile = File(...),
    template_id: uuid.UUID = Form(...),
    client_org_id: uuid.UUID | None = Form(default=None),
    folder_id: uuid.UUID | None = Form(default=None),
    channels_json: str | None = Form(default='["EMAIL"]'),
    column_mapping_json: str | None = Form(default="{}"),
    template_overrides_json: str | None = Form(default=None),
    courier_json: str | None = Form(default=None),
    register_on_submit: bool = Form(default=True),
    require_test_before_submit: bool = Form(default=True),
    default_seat_of_arbitration: str = Form(default="New Delhi"),
    default_language: str = Form(default="English"),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeBatchResponse:
    raw_channels = _parse_json_field(channels_json, "channels_json", ["EMAIL"])
    if not isinstance(raw_channels, list) or not raw_channels:
        raise ValidationDomainError("channels_json must be a non-empty JSON array.")
    try:
        channels = [NoticeChannel(str(c).upper()) for c in raw_channels]
    except ValueError as exc:
        raise ValidationDomainError(f"Invalid channel in channels_json: {exc}") from exc

    column_mapping = _parse_json_field(column_mapping_json, "column_mapping_json", {})
    template_overrides = _parse_json_field(
        template_overrides_json, "template_overrides_json", None
    )
    courier_dict = _parse_json_field(courier_json, "courier_json", None)

    if (NoticeChannel.COURIER in channels or courier_dict) and not principal.has_permission(
        "courier:dispatch:assign"
    ):
        raise ForbiddenError("Missing required permission: courier:dispatch:assign")

    file_bytes = await file.read()
    return await service.upload_and_create_mail_merge_batch(
        db,
        file_name=file.filename or "mail_merge.xlsx",
        file_bytes=file_bytes,
        client_org_id=client_org_id,
        template_id=template_id,
        folder_id=folder_id,
        channels=channels,
        column_mapping=column_mapping if isinstance(column_mapping, dict) else {},
        template_overrides=template_overrides if isinstance(template_overrides, dict) else None,
        courier_dict=courier_dict if isinstance(courier_dict, dict) else None,
        register_on_submit=register_on_submit,
        require_test_before_submit=require_test_before_submit,
        default_seat_of_arbitration=default_seat_of_arbitration,
        default_language=default_language,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post(
    "/batches",
    response_model=MailMergeBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Create Draft Mail-Merge Batch From Existing Import Batch",
)
async def create_batch(
    payload: MailMergeBatchCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeBatchResponse:
    if (
        NoticeChannel.COURIER in payload.channels or payload.courier is not None
    ) and not principal.has_permission("courier:dispatch:assign"):
        raise ForbiddenError("Missing required permission: courier:dispatch:assign")
    return await service.create_mail_merge_batch(
        db,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.get(
    "/batches",
    response_model=MailMergeBatchListResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="List Mail-Merge Batches",
)
async def list_batches(
    status_filter: MailMergeBatchStatus | None = Query(default=None, alias="status"),
    stage_no: int | None = Query(default=None, ge=1, le=11),
    claimant_org_id: uuid.UUID | None = Query(default=None),
    folder_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeBatchListResponse:
    return await service.list_mail_merge_batches(
        db,
        principal=principal,
        status_filter=status_filter.value if status_filter else None,
        stage_no=stage_no,
        claimant_org_id=claimant_org_id,
        folder_id=folder_id,
        limit=limit,
        offset=offset,
    )


# ---------------------------------------------------------------------------
# Batch Detail, Edit Draft, Items, Preview, TEST, SUBMIT, Retry & Cancel
# ---------------------------------------------------------------------------


@router.get(
    "/batches/{batch_id}",
    response_model=MailMergeBatchResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Get Mail-Merge Batch Detail & Progress",
)
async def get_batch_detail(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeBatchResponse:
    return await service.get_mail_merge_batch_detail(
        db, batch_id=batch_id, principal=principal
    )


@router.patch(
    "/batches/{batch_id}",
    response_model=MailMergeBatchResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Edit Draft Template/Mapping (Updates Staged DRAFT Cases In Place)",
)
async def patch_batch(
    batch_id: uuid.UUID,
    payload: MailMergeBatchPatchRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeBatchResponse:
    return await service.patch_mail_merge_batch(
        db,
        batch_id=batch_id,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.get(
    "/batches/{batch_id}/items",
    response_model=MailMergeItemListResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="List Per-Borrower Mail-Merge Items",
)
async def list_batch_items(
    batch_id: uuid.UUID,
    item_status: MailMergeItemStatus | None = Query(default=None),
    dispatch_status: MailMergeDispatchStatus | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeItemListResponse:
    return await service.list_mail_merge_items(
        db,
        batch_id=batch_id,
        principal=principal,
        item_status=item_status.value if item_status else None,
        dispatch_status=dispatch_status.value if dispatch_status else None,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.patch(
    "/batches/{batch_id}/items/{item_id}",
    response_model=MailMergeItemResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Skip/Unskip or Override Individual Row Before Submit",
)
async def patch_batch_item(
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: MailMergeItemPatchRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeItemResponse:
    return await service.patch_mail_merge_item(
        db,
        batch_id=batch_id,
        item_id=item_id,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.get(
    "/batches/{batch_id}/items/{item_id}/preview-pdf",
    response_model=MailMergePdfPreviewResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Get Signed Cloudinary URL For Generated Row PDF",
)
async def preview_item_pdf(
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergePdfPreviewResponse:
    data = await service.get_item_pdf_preview_url(
        db, batch_id=batch_id, item_id=item_id, principal=principal
    )
    response.headers["Cache-Control"] = "no-store"
    return data


@router.post(
    "/batches/{batch_id}/test",
    response_model=MailMergeTestResponse,
    dependencies=[Depends(require_permission("mail_merge:test"))],
    summary="Send Isolated [TEST] Preview Strictly To Internal QA Contacts",
)
async def test_batch(
    batch_id: uuid.UUID,
    payload: MailMergeTestRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeTestResponse:
    return await service.send_mail_merge_test(
        db,
        batch_id=batch_id,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post(
    "/batches/{batch_id}/submit",
    response_model=MailMergeSubmitResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("mail_merge:submit"))],
    summary="Lock Template, Register DRAFT Cases & Dispatch Notices",
)
async def submit_batch(
    batch_id: uuid.UUID,
    payload: MailMergeSubmitRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeSubmitResponse:
    return await service.submit_mail_merge_batch(
        db,
        batch_id=batch_id,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post(
    "/batches/{batch_id}/retry-failed",
    response_model=MailMergeSubmitResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("mail_merge:submit"))],
    summary="Retry Failed Items & Deliveries Only",
)
async def retry_failed_items(
    batch_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeSubmitResponse:
    return await service.retry_failed_mail_merge_items(
        db,
        batch_id=batch_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.get(
    "/batches/{batch_id}/report",
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Download Formula-Safe UTF-8 CSV Report",
)
async def download_batch_report(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> Response:
    filename, csv_bytes = await service.export_mail_merge_report_csv(
        db, batch_id=batch_id, principal=principal
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/batches/{batch_id}/cancel",
    response_model=MailMergeCancelResponse,
    dependencies=[Depends(require_permission("mail_merge:draft"))],
    summary="Cancel Draft Batch & Soft-Delete Unsubmitted DRAFT Cases",
)
async def cancel_batch(
    batch_id: uuid.UUID,
    payload: MailMergeCancelRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> MailMergeCancelResponse:
    return await service.cancel_mail_merge_batch(
        db,
        batch_id=batch_id,
        reason=payload.reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )
