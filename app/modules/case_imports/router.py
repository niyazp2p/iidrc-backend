import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleCode,
    get_current_principal,
    require_any_permission,
    require_permission,
)
from app.modules.auth.dependencies import RequestMeta, get_request_meta
from app.modules.case_imports import service, zip_service
from app.modules.case_imports.models import (
    BulkFolderStatus,
    CaseImportBatchStatus,
    CaseImportRowStatus,
    CaseImportSourceType,
    RowPdfMatchStatus,
)
from app.modules.case_imports.schemas import (
    BatchActionResponse,
    BatchArchiveRequest,
    BatchAssignManagerRequest,
    BatchRejectRequest,
    BatchRequestChangesRequest,
    BatchRestoreRequest,
    BatchVerificationReportResponse,
    BulkCaseFolderAssignRequest,
    BulkCaseFolderAssignResponse,
    BulkCaseFolderCreateRequest,
    BulkCaseFolderDetailResponse,
    BulkCaseFolderListResponse,
    BulkCaseFolderSummary,
    ConfirmBatchRequest,
    ConfirmBatchResponse,
    ImportBatchCreateResponse,
    ImportBatchListResponse,
    ImportBatchSummary,
    ImportMessageCreateRequest,
    ImportMessageListResponse,
    ImportMessageResponse,
    ImportRowListResponse,
    ImportRowPatchRequest,
    ImportRowResponse,
    OrgBulkRequestResubmitResponse,
    RevalidateResponse,
    CaseImportIntakeMode,
)

router = APIRouter(prefix="/case-imports", tags=["Case Imports"])


def _require_org_portal_user(
    principal: AuthenticatedPrincipal,
    *,
    required_permission: str | None = None,
) -> None:
    if principal.has_any_role(RoleCode.ARBITRATOR):
        raise ForbiddenError(
            "Arbitrators cannot access bulk intake routes.",
            code="ARBITRATOR_BULK_BLOCKED",
        )
    if not principal.has_any_role(RoleCode.CLAIMANT) and not principal.is_super_admin:
        raise ForbiddenError(
            "Only claimant organization users can access organization bulk request routes.",
            code="ORG_PORTAL_REQUIRED",
        )
    if required_permission and not principal.has_permission(required_permission):
        raise ForbiddenError(
            f"Missing required permission: {required_permission}",
            code="INSUFFICIENT_PERMISSIONS",
        )


# ---------------------------------------------------------------------------
# Static Routes (MUST stay above /{batch_id})
# ---------------------------------------------------------------------------


@router.get(
    "/template",
    summary="Download Styled Case Import Excel Template",
)
async def download_import_template(
    mode: str = Query(default="simple", pattern="^(simple|full)$"),
    _principal: AuthenticatedPrincipal = Depends(
        require_any_permission("imports:template:read", "imports:batch:upload", "client:org:read")
    ),
) -> Response:
    content = service.build_import_template_xlsx(mode=mode)
    filename = (
        "iidrc_case_import_template_full.xlsx"
        if mode == "full"
        else "iidrc_case_import_template.xlsx"
    )
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/upload",
    response_model=ImportBatchCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload Bulk Case Import File (Admin Direct)",
)
async def upload_import_batch(
    file: UploadFile = File(...),
    client_org_id: uuid.UUID | None = Form(default=None),
    intake_mode: CaseImportIntakeMode = Form(default=CaseImportIntakeMode.FULL_CASE),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:upload")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportBatchCreateResponse:
    file_bytes = await file.read()
    return await service.upload_admin_batch(
        db,
        principal=principal,
        file_name=file.filename or "import.xlsx",
        file_bytes=file_bytes,
        client_org_id=client_org_id,
        intake_mode=intake_mode,
        meta=meta,
    )


@router.post(
    "/requests",
    response_model=ImportBatchCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit Organisation Bulk Case Request (Excel/CSV + Optional ZIP)",
)
async def create_org_bulk_request(
    excel_file: UploadFile = File(...),
    zip_file: UploadFile | None = File(default=None),
    folder_title: str | None = Form(default=None),
    notes: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportBatchCreateResponse:
    _require_org_portal_user(principal, required_permission="imports:request:create")
    excel_bytes = await excel_file.read()
    zip_bytes: bytes | None = None
    zip_name: str | None = None
    if zip_file is not None and (zip_file.filename or "").strip():
        zip_name = zip_file.filename
        zip_bytes = await zip_file.read()

    return await service.create_org_bulk_request(
        db,
        principal=principal,
        excel_file_name=excel_file.filename or "cases.xlsx",
        excel_bytes=excel_bytes,
        zip_file_name=zip_name,
        zip_bytes=zip_bytes,
        folder_title=folder_title,
        notes=notes,
        meta=meta,
    )


@router.get(
    "/my-requests",
    response_model=ImportBatchListResponse,
    summary="List Current Organisation's Bulk Requests",
)
async def list_my_org_bulk_requests(
    status_filter: CaseImportBatchStatus | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ImportBatchListResponse:
    _require_org_portal_user(principal, required_permission="imports:request:read:own")
    if principal.claimant_org_id is None and not principal.is_super_admin:
        raise ForbiddenError("No claimant organization bound to account.", code="ORG_NOT_BOUND")

    return await service.list_batches(
        db,
        principal=principal,
        source_type=CaseImportSourceType.ORG_REQUEST,
        status=status_filter,
        client_org_id=principal.claimant_org_id,
        search=search,
        archived_only=False,
        limit=limit,
        offset=offset,
    )


@router.get(
    "",
    response_model=ImportBatchListResponse,
    summary="List Active Case Import Batches",
)
async def list_import_batches(
    source_type: CaseImportSourceType | None = Query(default=None),
    status_filter: CaseImportBatchStatus | None = Query(default=None, alias="status"),
    client_org_id: uuid.UUID | None = Query(default=None),
    folder_id: uuid.UUID | None = Query(default=None),
    unassigned_only: bool = Query(default=False),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> ImportBatchListResponse:
    return await service.list_batches(
        db,
        principal=principal,
        source_type=source_type,
        status=status_filter,
        client_org_id=client_org_id,
        folder_id=folder_id,
        unassigned_only=unassigned_only,
        search=search,
        archived_only=False,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/archived",
    response_model=ImportBatchListResponse,
    summary="List Archived Case Import Batches",
)
async def list_archived_import_batches(
    source_type: CaseImportSourceType | None = Query(default=None),
    client_org_id: uuid.UUID | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("imports:batch:read", "imports:batch:archive")
    ),
) -> ImportBatchListResponse:
    return await service.list_batches(
        db,
        principal=principal,
        source_type=source_type,
        client_org_id=client_org_id,
        search=search,
        archived_only=True,
        limit=limit,
        offset=offset,
    )


# ---------------------------------------------------------------------------
# Bulk Case Folders (/case-imports/folders) — Static above /{batch_id}
# ---------------------------------------------------------------------------


@router.post(
    "/folders",
    response_model=BulkCaseFolderSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Create Bulk Case Folder",
)
async def create_bulk_folder(
    payload: BulkCaseFolderCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:confirm")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BulkCaseFolderSummary:
    return await service.create_bulk_folder(
        db, principal=principal, payload=payload, meta=meta
    )


@router.get(
    "/folders",
    response_model=BulkCaseFolderListResponse,
    summary="List Bulk Case Folders",
)
async def list_bulk_folders(
    client_org_id: uuid.UUID | None = Query(default=None),
    status_filter: BulkFolderStatus | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("imports:batch:read", "imports:folder:read:assigned")
    ),
) -> BulkCaseFolderListResponse:
    return await service.list_bulk_folders(
        db,
        principal=principal,
        client_org_id=client_org_id,
        status=status_filter,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/folders/{folder_id}",
    response_model=BulkCaseFolderDetailResponse,
    summary="Get Bulk Case Folder Detail",
)
async def get_bulk_folder_detail(
    folder_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("imports:batch:read", "imports:folder:read:assigned")
    ),
) -> BulkCaseFolderDetailResponse:
    return await service.get_bulk_folder_detail(
        db, principal=principal, folder_id=folder_id
    )


@router.patch(
    "/folders/{folder_id}/assign",
    response_model=BulkCaseFolderAssignResponse,
    summary="Assign Folder Case Manager / Arbitrator (Optional Cascade)",
)
async def assign_bulk_folder(
    folder_id: uuid.UUID,
    payload: BulkCaseFolderAssignRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:assign:manager", "cases:assign:arbitrator")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> BulkCaseFolderAssignResponse:
    return await service.assign_bulk_folder(
        db, principal=principal, folder_id=folder_id, payload=payload, meta=meta
    )


# ---------------------------------------------------------------------------
# Batch Detail, Rows, CM Assignment, Verification, Review & Actions
# ---------------------------------------------------------------------------


@router.get(
    "/{batch_id}",
    response_model=ImportBatchSummary,
    summary="Get Import Batch Detail",
)
async def get_import_batch(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> ImportBatchSummary:
    return await service.get_batch_detail(db, principal=principal, batch_id=batch_id)


@router.patch(
    "/{batch_id}/assign-manager",
    response_model=ImportBatchSummary,
    summary="Assign Case Manager to Bulk Request (Pre-Confirm Review)",
)
async def assign_manager_to_batch(
    batch_id: uuid.UUID,
    payload: BatchAssignManagerRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:manager")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportBatchSummary:
    return await service.assign_batch_case_manager(
        db,
        principal=principal,
        batch_id=batch_id,
        case_manager_id=payload.case_manager_id,
        reason=payload.reason,
        meta=meta,
    )


@router.get(
    "/{batch_id}/rows",
    response_model=ImportRowListResponse,
    summary="List Staged Import Batch Rows",
)
async def list_import_batch_rows(
    batch_id: uuid.UUID,
    validation_status: CaseImportRowStatus | None = Query(default=None),
    pdf_match_status: RowPdfMatchStatus | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=250),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> ImportRowListResponse:
    return await service.list_batch_rows(
        db,
        principal=principal,
        batch_id=batch_id,
        validation_status=validation_status,
        pdf_match_status=pdf_match_status,
        limit=limit,
        offset=offset,
    )


@router.patch(
    "/{batch_id}/rows/{row_number}",
    response_model=ImportRowResponse,
    summary="Inline Edit or Skip Import Row",
)
async def patch_import_row(
    batch_id: uuid.UUID,
    row_number: int,
    payload: ImportRowPatchRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:row:edit")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportRowResponse:
    return await service.patch_import_row(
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
    summary="Revalidate Import Batch Rows & ZIP Matches",
)
async def revalidate_import_batch(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:review:assigned",
        )
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> RevalidateResponse:
    return await service.revalidate_batch(
        db, principal=principal, batch_id=batch_id, meta=meta
    )


@router.post(
    "/{batch_id}/verify",
    response_model=BatchVerificationReportResponse,
    summary="Run Two-Way Excel vs. ZIP Cross-Check Report",
)
async def verify_import_batch(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:review:assigned",
        )
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchVerificationReportResponse:
    return await service.verify_batch_excel_vs_zip(
        db, principal=principal, batch_id=batch_id, meta=meta
    )


@router.get(
    "/{batch_id}/validation-report",
    summary="Download Excel vs. ZIP Validation Report (JSON or CSV)",
)
async def download_validation_report(
    batch_id: uuid.UUID,
    fmt: str = Query(default="json", alias="format", pattern="^(json|csv)$"),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> Response:
    content, media_type, filename = await service.build_validation_report_async(
        db, principal=principal, batch_id=batch_id, fmt=fmt
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/{batch_id}/resubmit",
    response_model=OrgBulkRequestResubmitResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Resubmit Replacement Excel/CSV and/or ZIP for Org Request",
)
async def resubmit_org_bulk_request(
    batch_id: uuid.UUID,
    excel_file: UploadFile | None = File(default=None),
    zip_file: UploadFile | None = File(default=None),
    notes: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    meta: RequestMeta = Depends(get_request_meta),
) -> OrgBulkRequestResubmitResponse:
    _require_org_portal_user(principal, required_permission="imports:request:resubmit")
    excel_name: str | None = None
    excel_bytes: bytes | None = None
    if excel_file is not None and (excel_file.filename or "").strip():
        excel_name = excel_file.filename
        excel_bytes = await excel_file.read()

    zip_name: str | None = None
    zip_bytes: bytes | None = None
    if zip_file is not None and (zip_file.filename or "").strip():
        zip_name = zip_file.filename
        zip_bytes = await zip_file.read()

    return await service.resubmit_org_bulk_request(
        db,
        principal=principal,
        batch_id=batch_id,
        excel_file_name=excel_name,
        excel_bytes=excel_bytes,
        zip_file_name=zip_name,
        zip_bytes=zip_bytes,
        notes=notes,
        meta=meta,
    )


@router.post(
    "/{batch_id}/request-changes",
    response_model=BatchActionResponse,
    summary="Request Changes on Bulk Import Batch",
)
async def request_changes_on_batch(
    batch_id: uuid.UUID,
    payload: BatchRequestChangesRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("imports:batch:confirm", "imports:batch:review:assigned")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchActionResponse:
    return await service.request_changes_on_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        reason=payload.reason,
        meta=meta,
    )


@router.post(
    "/{batch_id}/reject",
    response_model=BatchActionResponse,
    summary="Reject Bulk Import Batch (Admin Only)",
)
async def reject_import_batch(
    batch_id: uuid.UUID,
    payload: BatchRejectRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:confirm")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchActionResponse:
    return await service.reject_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        reason=payload.reason,
        meta=meta,
    )


@router.post(
    "/{batch_id}/confirm",
    response_model=ConfirmBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Confirm Import Batch & Queue Case Creation (Admin Only)",
)
async def confirm_import_batch(
    batch_id: uuid.UUID,
    payload: ConfirmBatchRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:confirm")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ConfirmBatchResponse:
    return await service.queue_confirm_batch(
        db, principal=principal, batch_id=batch_id, payload=payload, meta=meta
    )


@router.post(
    "/{batch_id}/archive",
    response_model=BatchActionResponse,
    summary="Archive Import Batch",
)
async def archive_import_batch(
    batch_id: uuid.UUID,
    payload: BatchArchiveRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:archive")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchActionResponse:
    return await service.archive_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        reason=payload.reason,
        meta=meta,
    )


@router.post(
    "/{batch_id}/restore",
    response_model=BatchActionResponse,
    summary="Restore Archived Import Batch",
)
async def restore_import_batch(
    batch_id: uuid.UUID,
    payload: BatchRestoreRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("imports:batch:archive")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BatchActionResponse:
    return await service.restore_batch(
        db,
        principal=principal,
        batch_id=batch_id,
        reason=payload.reason,
        meta=meta,
    )


# ---------------------------------------------------------------------------
# Threaded Communications
# ---------------------------------------------------------------------------


@router.get(
    "/{batch_id}/messages",
    response_model=ImportMessageListResponse,
    summary="List Batch Communication Thread Messages",
)
async def list_batch_messages(
    batch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> ImportMessageListResponse:
    return await service.list_batch_messages(db, principal=principal, batch_id=batch_id)


@router.post(
    "/{batch_id}/messages",
    response_model=ImportMessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Post Message in Batch Communication Thread",
)
async def create_batch_message(
    batch_id: uuid.UUID,
    payload: ImportMessageCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    meta: RequestMeta = Depends(get_request_meta),
) -> ImportMessageResponse:
    return await service.create_batch_message(
        db, principal=principal, batch_id=batch_id, payload=payload, meta=meta
    )


# ---------------------------------------------------------------------------
# Documents ZIP Upload, Report & Signed Preview
# ---------------------------------------------------------------------------


@router.post(
    "/{batch_id}/documents-zip",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload 200 MB Documents ZIP for 3-Tier Matching",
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
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> dict:
    return await zip_service.get_zip_report_async(
        db, principal=principal, batch_id=batch_id
    )


@router.get(
    "/{batch_id}/documents-zip/artifacts/{artifact_id}/preview",
    summary="Get Short-Lived Signed Preview URL for Extracted ZIP Artifact",
)
async def preview_zip_artifact(
    batch_id: uuid.UUID,
    artifact_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission(
            "imports:batch:read",
            "imports:batch:confirm",
            "imports:batch:read:assigned",
            "client:org:read",
        )
    ),
) -> dict:
    return await zip_service.get_artifact_preview_url_async(
        db, principal=principal, batch_id=batch_id, artifact_id=artifact_id
    )