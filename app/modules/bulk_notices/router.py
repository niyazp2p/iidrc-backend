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
from app.core.exceptions import ForbiddenError
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.bulk_notices.models import (
    BulkNoticeBatchStatus,
    BulkNoticeDispatchStatus,
    BulkNoticeMatchStatus,
    BulkNoticeSplitMode,
)
from app.modules.bulk_notices.schemas import (
    BulkNoticeBatchListResponse,
    BulkNoticeBatchResponse,
    BulkNoticeConfirmRequest,
    BulkNoticeConfirmResponse,
    BulkNoticeItemListResponse,
    BulkNoticeItemPatchRequest,
    BulkNoticeItemPatchResponse,
    BulkNoticePreviewResponse,
    StageCatalogItem,
)
from app.modules.bulk_notices.service import (
    confirm_bulk_notice_batch,
    create_and_queue_bulk_notice_upload,
    export_bulk_notice_report_csv,
    get_bulk_notice_batch_detail,
    get_bulk_notice_item_preview_url,
    list_bulk_notice_batches,
    list_bulk_notice_items,
    patch_bulk_notice_item,
)
from app.modules.bulk_notices.split_service import STAGE_DISPATCH_CATALOG
from app.modules.notices.models import NoticeChannel

router = APIRouter(prefix="/bulk-notices", tags=["Bulk Notices"])


# ---------------------------------------------------------------------------
# Static routes (declared strictly before /{batch_id})
# ---------------------------------------------------------------------------


@router.get(
    "/stages",
    response_model=list[StageCatalogItem],
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def list_bulk_notice_stages() -> list[StageCatalogItem]:
    """Returns canonical stage numbers, Vault doc_type codes, and default notice templates."""
    return [
        StageCatalogItem(
            stage_no=stage_no,
            doc_type=meta["doc_type"],
            default_template_code=meta["default_template_code"],
            label=meta["label"],
        )
        for stage_no, meta in sorted(STAGE_DISPATCH_CATALOG.items())
    ]


@router.post(
    "/upload",
    response_model=BulkNoticeBatchResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def upload_bulk_notice_pdf(
    request: Request,
    file: UploadFile = File(..., description="Combined mail-merge PDF containing multiple notices."),
    stage_no: int = Form(..., ge=2, le=11),
    doc_type: str | None = Form(default=None, max_length=48),
    claimant_org_id: uuid.UUID | None = Form(default=None),
    folder_id: uuid.UUID | None = Form(default=None),
    split_mode: BulkNoticeSplitMode = Form(default=BulkNoticeSplitMode.FIXED_ANCHOR_VERIFIED),
    pages_per_doc: int | None = Form(default=None, ge=1),
    id_regex: str | None = Form(default=None, max_length=255),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeBatchResponse:
    """Gate 1: stages master PDF and queues async split + 6-rule verification."""
    if principal.is_courier_vendor:
        raise ForbiddenError("Courier vendors cannot upload bulk notice PDFs.")

    data = await create_and_queue_bulk_notice_upload(
        db,
        file=file,
        stage_no=stage_no,
        doc_type=doc_type,
        claimant_org_id=claimant_org_id,
        folder_id=folder_id,
        split_mode=split_mode,
        pages_per_doc=pages_per_doc,
        id_regex=id_regex,
        actor=principal,
        ip_address=extract_client_ip(request),
    )
    return BulkNoticeBatchResponse(**data)


@router.get(
    "",
    response_model=BulkNoticeBatchListResponse,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def list_batches_endpoint(
    status_filter: BulkNoticeBatchStatus | None = Query(default=None, alias="status"),
    stage_no: int | None = Query(default=None, ge=2, le=11),
    folder_id: uuid.UUID | None = Query(default=None),
    claimant_org_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeBatchListResponse:
    data = await list_bulk_notice_batches(
        db,
        principal=principal,
        status_filter=status_filter.value if status_filter else None,
        stage_no=stage_no,
        folder_id=folder_id,
        claimant_org_id=claimant_org_id,
        limit=limit,
        offset=offset,
    )
    return BulkNoticeBatchListResponse(**data)


# ---------------------------------------------------------------------------
# Batch detail, slice review, signed preview, CSV report & Gate 2 confirm
# ---------------------------------------------------------------------------


@router.get(
    "/{batch_id}",
    response_model=BulkNoticeBatchResponse,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def get_batch_endpoint(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeBatchResponse:
    data = await get_bulk_notice_batch_detail(
        db,
        batch_id=batch_id,
        principal=principal,
    )
    return BulkNoticeBatchResponse(**data)


@router.get(
    "/{batch_id}/items",
    response_model=BulkNoticeItemListResponse,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def list_batch_items_endpoint(
    batch_id: uuid.UUID,
    match_status: BulkNoticeMatchStatus | None = Query(default=None),
    dispatch_status: BulkNoticeDispatchStatus | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeItemListResponse:
    data = await list_bulk_notice_items(
        db,
        batch_id=batch_id,
        principal=principal,
        match_status=match_status.value if match_status else None,
        dispatch_status=dispatch_status.value if dispatch_status else None,
        search=search,
        limit=limit,
        offset=offset,
    )
    return BulkNoticeItemListResponse(**data)


@router.get(
    "/{batch_id}/items/{item_id}/preview",
    response_model=BulkNoticePreviewResponse,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def preview_batch_item_endpoint(
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticePreviewResponse:
    """Returns a short-lived signed Cloudinary URL for inline PDF review of one slice."""
    data = await get_bulk_notice_item_preview_url(
        db,
        batch_id=batch_id,
        item_id=item_id,
        principal=principal,
    )
    response.headers["Cache-Control"] = "no-store"
    return BulkNoticePreviewResponse(**data)


@router.patch(
    "/{batch_id}/items/{item_id}",
    response_model=BulkNoticeItemPatchResponse,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def patch_batch_item_endpoint(
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: BulkNoticeItemPatchRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeItemPatchResponse:
    """Skip/unskip a slice or manually bind a reviewable slice to a live case with audit reason."""
    data = await patch_bulk_notice_item(
        db,
        batch_id=batch_id,
        item_id=item_id,
        is_skipped=payload.is_skipped,
        matched_case_id=payload.matched_case_id,
        manual_override_reason=payload.manual_override_reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )
    return BulkNoticeItemPatchResponse(**data)


@router.get(
    "/{batch_id}/report",
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def download_batch_report_csv(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> Response:
    """Downloads a formula-safe UTF-8 CSV report showing Created vs. Not Created cases and issues."""
    filename, csv_bytes = await export_bulk_notice_report_csv(
        db,
        batch_id=batch_id,
        principal=principal,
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
    "/{batch_id}/confirm",
    response_model=BulkNoticeConfirmResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def confirm_batch_endpoint(
    batch_id: uuid.UUID,
    payload: BulkNoticeConfirmRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeConfirmResponse:
    """Gate 2: promotes verified slices into Case Vault and queues multi-channel notice dispatch."""
    if (
        NoticeChannel.COURIER in payload.channels or payload.courier is not None
    ) and not principal.has_permission("courier:dispatch:assign"):
        raise ForbiddenError("Missing required permission: courier:dispatch:assign")

    courier_dict = (
        {
            "provider_type": payload.courier.provider_type.value,
            "vendor_id": str(payload.courier.vendor_id) if payload.courier.vendor_id else None,
            "service_mode": payload.courier.service_mode.value,
        }
        if payload.courier is not None
        else None
    )

    data = await confirm_bulk_notice_batch(
        db,
        batch_id=batch_id,
        channels=payload.channels,
        template_code=payload.template_code,
        subject_header=payload.subject_header,
        body_preview=payload.body_preview,
        allow_partial=payload.allow_partial,
        courier_config=courier_dict,
        actor=principal,
        ip_address=extract_client_ip(request),
    )
    return BulkNoticeConfirmResponse(**data)