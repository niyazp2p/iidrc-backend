import io
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import AuthenticatedPrincipal, require_permission
from app.modules.auth.dependencies import RequestMeta, get_request_meta
from app.modules.case_imports import service
from app.modules.case_imports.models import CaseImportBatchStatus, CaseImportRowStatus

from app.modules.case_imports.schemas import (
    BatchActionResponse,
    BatchArchiveRequest,
    ConfirmBatchRequest,
    ConfirmBatchResponse,
    ImportBatchCreateResponse,
    ImportBatchListResponse,
    ImportBatchSummary,
    ImportRowListResponse,
    ImportRowPatchRequest,
    ImportRowResponse,
    RevalidateResponse,
)
from app.modules.case_imports import zip_service

router = APIRouter(prefix="/case-imports", tags=["Bulk Case Imports"])


@router.get(
    "/template",
    summary="Download Excel Import Template",
)
async def download_import_template(
    _principal: AuthenticatedPrincipal = Depends(require_permission("imports:template:read")),
) -> StreamingResponse:
    content = service.build_import_template_xlsx()
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="iidrc_case_import_template.xlsx"'},
    )


@router.post(
    "/upload",
    response_model=ImportBatchCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload Bulk Case Excel/CSV Batch",
)
async def upload_import_batch(
    file: UploadFile = File(...),
    client_org_id: uuid.UUID | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:upload")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportBatchCreateResponse:
    raw_bytes = await file.read()
    return await service.upload_import_batch(
        db,
        principal=principal,
        file_name=file.filename or "import.xlsx",
        raw_bytes=raw_bytes,
        client_org_id=client_org_id,
        meta=meta,
    )


@router.get(
    "/archived",
    response_model=ImportBatchListResponse,
    summary="List Archived Import Batches",
)
async def list_archived_batches(
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:read")),
) -> ImportBatchListResponse:
    return await service.list_batches(db, archived_only=True, limit=limit, offset=offset)


@router.get(
    "",
    response_model=ImportBatchListResponse,
    summary="List Import Batches",
)
async def list_batches(
    batch_status: CaseImportBatchStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:read")),
) -> ImportBatchListResponse:
    return await service.list_batches(
        db, archived_only=False, status_filter=batch_status, limit=limit, offset=offset
    )


@router.get(
    "/{batch_id}",
    response_model=ImportBatchSummary,
    summary="Get Import Batch Summary",
)
async def get_batch_summary(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:read")),
) -> ImportBatchSummary:
    return await service.get_batch_summary(db, batch_id)


@router.get(
    "/{batch_id}/rows",
    response_model=ImportRowListResponse,
    summary="List Staged Import Rows",
)
async def list_batch_rows(
    batch_id: uuid.UUID,
    validation_status: CaseImportRowStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:read")),
) -> ImportRowListResponse:
    return await service.list_batch_rows(
        db,
        batch_id=batch_id,
        validation_status=validation_status,
        limit=limit,
        offset=offset,
    )


@router.patch(
    "/{batch_id}/rows/{row_number}",
    response_model=ImportRowResponse,
    summary="Inline Edit Import Row",
)
async def patch_batch_row(
    batch_id: uuid.UUID,
    row_number: int,
    payload: ImportRowPatchRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:row:edit")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportRowResponse:
    return await service.patch_batch_row(
        db,
        principal=principal,
        batch_id=batch_id,
        row_number=row_number,
        payload=payload,
        meta=meta,
    )


@router.post(
    "/{batch_id}/revalidate",
    response_model=RevalidateResponse,
    summary="Revalidate Import Batch Rows",
)
async def revalidate_batch(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:read")),
    meta: RequestMeta = Depends(get_request_meta),
) -> RevalidateResponse:
    return await service.revalidate_batch(
        db, principal=principal, batch_id=batch_id, meta=meta
    )


@router.post(
    "/{batch_id}/confirm",
    response_model=ConfirmBatchResponse,
    summary="Confirm & Create Cases from Batch",
)
async def confirm_batch(
    batch_id: uuid.UUID,
    payload: ConfirmBatchRequest | None = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:confirm")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ConfirmBatchResponse:
    return await service.confirm_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        payload=payload or ConfirmBatchRequest(),
        meta=meta,
    )


@router.post(
    "/{batch_id}/archive",
    response_model=BatchActionResponse,
    summary="Archive Import Batch",
)
async def archive_batch(
    batch_id: uuid.UUID,
    payload: BatchArchiveRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:archive")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchActionResponse:
    return await service.archive_or_restore_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        archive=True,
        reason=payload.reason,
        meta=meta,
    )


@router.post(
    "/{batch_id}/restore",
    response_model=BatchActionResponse,
    summary="Restore Archived Import Batch",
)
async def restore_batch(
    batch_id: uuid.UUID,
    payload: BatchArchiveRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:archive")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchActionResponse:
    return await service.archive_or_restore_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        archive=False,
        reason=payload.reason,
        meta=meta,
    )

@router.post(
    "/{batch_id}/documents-zip",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload 200 MB Documents ZIP for Loan_ID Matching",
)
async def upload_documents_zip(
    batch_id: uuid.UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:zip:upload")),
    meta: RequestMeta = Depends(get_request_meta),
) -> dict:
    return await zip_service.queue_documents_zip_async(
        db,
        principal=principal,
        batch_id=batch_id,
        upload_file_name=file.filename or "documents.zip",
        file_stream=file,
        meta=meta,
    )


@router.get(
    "/{batch_id}/documents-zip/report",
    summary="Get Bulk ZIP Matching & SHA-256 Report",
)
async def get_documents_zip_report(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:read")),
) -> dict:
    return await zip_service.get_zip_report_async(db, batch_id)