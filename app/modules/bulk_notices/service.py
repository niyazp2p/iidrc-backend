import csv
import io
import json
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.cloudinary_storage import (
    build_bulk_notice_folder,
    configure_cloudinary,
    delete_asset_sync,
    generate_signed_url,
    sanitize_filename,
    upload_bytes_async,
)
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.id_generator import next_bulk_notice_batch_code
from app.core.logging import get_logger
from app.core.model_registry import register_all_models
from app.core.rbac import AuthenticatedPrincipal
from app.core.security import compute_bytes_sha256
from app.core.time_utils import utcnow
from app.modules.bulk_notices.models import (
    BulkNoticeBatch,
    BulkNoticeBatchStatus,
    BulkNoticeDispatchStatus,
    BulkNoticeItem,
    BulkNoticeMatchStatus,
    BulkNoticeSplitMode,
)
from app.modules.bulk_notices.split_service import (
    PRE_SKIP_PREFIX,
    STAGE_DISPATCH_CATALOG,
    _lookup_job,
    extract_party_contacts,
    find_primary_respondent,
    is_pdf_bytes,
)
from app.modules.cases.models import Case, CaseParty, CaseStatus
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.notices.models import (
    Notice,
    NoticeChannel,
    NoticeDelivery,
    NoticeDeliveryStatus,
)
from app.modules.vault.models import CaseDocument, DocumentVisibility, VaultLock
from app.modules.vendors.models import (
    CourierDispatch,
    CourierDispatchStatus,
    CourierTrackingEvent,
    CourierVendor,
    VendorStatus,
)
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.bulk_notices.service")

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_LOCKED_BATCH_STATES = {
    BulkNoticeBatchStatus.DISPATCHING.value,
    BulkNoticeBatchStatus.COMPLETED.value,
    BulkNoticeBatchStatus.PARTIAL.value,
}
_HARD_NON_OVERRIDABLE_STATUSES = {
    BulkNoticeMatchStatus.PAGE_BLEED.value,
    BulkNoticeMatchStatus.DUPLICATE_IN_PDF.value,
}
_PLACEHOLDER_RE = re.compile(r"\{(loan_id|case_no|borrower_name|stage_no)\}")


def _csv_safe(value: object) -> str:
    if value is None:
        return ""
    text_val = str(value).replace("\r\n", " ").replace("\n", " ")
    if text_val.startswith(_FORMULA_PREFIXES):
        return "'" + text_val
    return text_val


def _render_placeholders(template: str, ctx: dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: ctx.get(m.group(1), m.group(0)), template)


def _extract_address_dict(raw_address: object) -> dict[str, Any]:
    if isinstance(raw_address, dict):
        return dict(raw_address)
    if isinstance(raw_address, str) and raw_address.strip():
        return {"line1": raw_address.strip()}
    return {}


def _coerce_error_summary(value: Any) -> str | None:
    """Normalizes JSONB dict/string job error_summary into str | None for API responses."""
    if value is None:
        return None
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, dict):
        exc_type = value.get("exception_type")
        msg = value.get("message") or value.get("detail") or value.get("error")
        if exc_type and msg:
            return f"{exc_type}: {msg}"[:1000]
        if msg:
            return str(msg)[:1000]
        if exc_type:
            return str(exc_type)[:1000]
        try:
            return json.dumps(value)[:1000]
        except Exception:
            return str(value)[:1000]
    return str(value)[:1000]


def _enforce_batch_access(batch: BulkNoticeBatch, principal: AuthenticatedPrincipal) -> None:
    if principal.is_courier_vendor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Courier vendors cannot access bulk notice batches.",
        )
    if (
        not principal.is_super_admin
        and principal.claimant_org_id is not None
        and batch.claimant_org_id is not None
        and batch.claimant_org_id != principal.claimant_org_id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )


def _serialize_batch(batch: BulkNoticeBatch, job: BackgroundJob | None = None) -> dict[str, Any]:
    stage_meta = STAGE_DISPATCH_CATALOG.get(batch.stage_no, {})
    return {
        "id": batch.id,
        "batch_code": batch.batch_code,
        "claimant_org_id": batch.claimant_org_id,
        "folder_id": batch.folder_id,
        "stage_no": batch.stage_no,
        "stage_label": stage_meta.get("label", f"Stage {batch.stage_no:02d}"),
        "doc_type": batch.doc_type,
        "master_file_name": batch.master_file_name,
        "master_sha256": batch.master_sha256,
        "total_pages": batch.total_pages,
        "master_purged_at": batch.master_purged_at,
        "split_mode": batch.split_mode,
        "pages_per_doc": batch.pages_per_doc,
        "id_regex": batch.id_regex,
        "template_code": batch.template_code,
        "subject_header": batch.subject_header,
        "body_preview": batch.body_preview,
        "channels": list(batch.channels or []),
        "courier_config": batch.courier_config,
        "status": batch.status,
        "total_slices": batch.total_slices,
        "ready_count": batch.ready_count,
        "issue_count": batch.issue_count,
        "not_created_count": batch.not_created_count,
        "skipped_count": batch.skipped_count,
        "dispatched_count": batch.dispatched_count,
        "failed_count": batch.failed_count,
        "error_message": batch.error_message,
        "job_id": batch.job_id,
        "job": (
            {
                "id": job.id,
                "job_type": job.job_type,
                "status": job.status,
                "progress_pct": job.progress_pct,
                "total_count": job.total_count,
                "processed_count": job.processed_count,
                "success_count": job.success_count,
                "failed_count": job.failed_count,
                "error_summary": _coerce_error_summary(job.error_summary),
            }
            if job is not None
            else None
        ),
        "created_by_id": batch.created_by_id,
        "confirmed_by_id": batch.confirmed_by_id,
        "confirmed_at": batch.confirmed_at,
        "created_at": batch.created_at,
        "updated_at": batch.updated_at,
    }


async def _recompute_batch_counts_async(db: AsyncSession, batch: BulkNoticeBatch) -> None:
    items = (
        (await db.execute(select(BulkNoticeItem).where(BulkNoticeItem.batch_id == batch.id)))
        .scalars()
        .all()
    )
    total = len(items)
    ready = 0
    issues = 0
    not_created = 0
    skipped = 0

    for it in items:
        if it.is_skipped or it.match_status == BulkNoticeMatchStatus.SKIPPED.value:
            skipped += 1
        elif it.match_status == BulkNoticeMatchStatus.READY.value:
            ready += 1
        else:
            issues += 1
            if it.match_status == BulkNoticeMatchStatus.CASE_NOT_CREATED.value:
                not_created += 1

    batch.total_slices = total
    batch.ready_count = ready
    batch.issue_count = issues
    batch.not_created_count = not_created
    batch.skipped_count = skipped

    if batch.status in (
        BulkNoticeBatchStatus.UPLOADED.value,
        BulkNoticeBatchStatus.SPLITTING.value,
        BulkNoticeBatchStatus.READY_TO_DISPATCH.value,
        BulkNoticeBatchStatus.HAS_ISSUES.value,
    ):
        if total > 0 and issues == 0 and ready > 0:
            batch.status = BulkNoticeBatchStatus.READY_TO_DISPATCH.value
        else:
            batch.status = BulkNoticeBatchStatus.HAS_ISSUES.value


def _cleanup_master_staging(
    *, staging_path: str | None, storage_public_id: str | None
) -> None:
    if staging_path:
        try:
            path = Path(staging_path)
            if path.is_file():
                path.unlink()
        except Exception as exc:
            logger.warning(f"Failed to delete local master staging file {staging_path}: {exc}")
    if storage_public_id:
        configure_cloudinary()
        delete_asset_sync(storage_public_id, resource_type="raw", delivery_type="authenticated")


async def _load_staged_batch_codes_async(
    db: AsyncSession, row_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, int]]:
    if not row_ids:
        return {}
    result: dict[uuid.UUID, tuple[str, int]] = {}
    try:
        from app.modules.case_imports.models import CaseImportBatch, CaseImportRow

        rows = (
            await db.execute(
                select(CaseImportRow.id, CaseImportBatch.batch_code, CaseImportRow.row_number)
                .join(CaseImportBatch, CaseImportBatch.id == CaseImportRow.batch_id)
                .where(CaseImportRow.id.in_(row_ids))
            )
        ).all()
        for rid, bcode, rno in rows:
            result[rid] = (str(bcode or ""), int(rno or 0))
    except Exception as exc:
        logger.warning(f"Unable to enrich staged import row codes: {exc}")
    return result


# ---------------------------------------------------------------------------
# Async FastAPI Service Functions
# ---------------------------------------------------------------------------


async def create_and_queue_bulk_notice_upload(
    db: AsyncSession,
    *,
    file: UploadFile,
    stage_no: int,
    doc_type: str | None,
    claimant_org_id: uuid.UUID | None,
    folder_id: uuid.UUID | None,
    split_mode: BulkNoticeSplitMode,
    pages_per_doc: int | None,
    id_regex: str | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> dict[str, Any]:
    if stage_no not in STAGE_DISPATCH_CATALOG:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="stage_no must be between 2 and 11.",
        )

    if split_mode == BulkNoticeSplitMode.FIXED_ANCHOR_VERIFIED:
        if pages_per_doc is None or pages_per_doc < 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="pages_per_doc (>= 1) is required for FIXED_ANCHOR_VERIFIED mode.",
            )

    clean_regex = (id_regex or "").strip() or None
    if clean_regex:
        try:
            re.compile(clean_regex, re.IGNORECASE)
        except re.error as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid id_regex pattern: {exc}",
            ) from exc

    resolved_org_id = claimant_org_id
    if folder_id is not None:
        from app.modules.case_imports.models import BulkCaseFolder

        folder = await db.get(BulkCaseFolder, folder_id)
        if folder is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Selected bulk case folder not found.",
            )
        folder_org_id = getattr(folder, "claimant_org_id", None) or getattr(
            folder, "client_org_id", None
        )
        if resolved_org_id is None:
            resolved_org_id = folder_org_id
        elif folder_org_id is not None and resolved_org_id != folder_org_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="folder_id does not belong to the specified claimant_org_id.",
            )

    if not actor.is_super_admin and actor.claimant_org_id is not None:
        if resolved_org_id is not None and resolved_org_id != actor.claimant_org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot upload bulk notices for another organization.",
            )
        resolved_org_id = actor.claimant_org_id

    raw_name = file.filename or "bulk_notices.pdf"
    if not raw_name.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Only PDF files (.pdf) are supported for bulk notice splitting.",
        )

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded PDF is empty.",
        )
    if len(raw_bytes) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Master PDF exceeds maximum allowed size of {settings.MAX_UPLOAD_SIZE_MB} MB.",
        )
    if not is_pdf_bytes(raw_bytes):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded file failed PDF magic-byte validation (%PDF-).",
        )

    resolved_doc_type = (
        (doc_type or "").strip().upper()
        or STAGE_DISPATCH_CATALOG[stage_no]["doc_type"]
    )[:48]
    safe_filename = sanitize_filename(raw_name)[:255]
    master_sha256 = compute_bytes_sha256(raw_bytes)
    batch_code = await next_bulk_notice_batch_code(db)

    staging_path_str: str | None = None
    storage_public_id: str | None = None

    if settings.BULK_ZIP_STAGING_DIR:
        staging_dir = Path(settings.BULK_ZIP_STAGING_DIR)
        staging_dir.mkdir(parents=True, exist_ok=True)
        dest = staging_dir / f"{batch_code}_{safe_filename}"
        dest.write_bytes(raw_bytes)
        staging_path_str = str(dest)
    else:
        configure_cloudinary()
        uploaded = await upload_bytes_async(
            data=raw_bytes,
            filename=f"master_{safe_filename}",
            folder=build_bulk_notice_folder(batch_code),
            delivery_type="authenticated",
            force_raw=True,
        )
        storage_public_id = uploaded.public_id

    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"BULK_NOTICE_SPLIT:{batch_code}:{task_id}",
        job_type="BULK_NOTICE_SPLIT",
        queue_name=QueueName.DOCUMENTS.value,
        entity_type="bulk_notice_batch",
        entity_id=batch_code,
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()

    batch = BulkNoticeBatch(
        batch_code=batch_code,
        claimant_org_id=resolved_org_id,
        folder_id=folder_id,
        stage_no=stage_no,
        doc_type=resolved_doc_type,
        master_file_name=safe_filename,
        master_storage_public_id=storage_public_id,
        master_staging_path=staging_path_str,
        master_sha256=master_sha256,
        split_mode=split_mode.value,
        pages_per_doc=pages_per_doc if split_mode == BulkNoticeSplitMode.FIXED_ANCHOR_VERIFIED else None,
        id_regex=clean_regex,
        status=BulkNoticeBatchStatus.UPLOADED.value,
        job_id=job.id,
        created_by_id=actor.user_id,
    )
    db.add(batch)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="bulk_notice_batch",
            entity_id=str(batch.id),
            action="BULK_NOTICE_BATCH_UPLOADED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "batch_code": batch_code,
                "stage_no": stage_no,
                "doc_type": resolved_doc_type,
                "split_mode": split_mode.value,
                "pages_per_doc": pages_per_doc,
                "master_sha256": master_sha256,
                "folder_id": str(folder_id) if folder_id else None,
            },
            ip_address=ip_address,
        ),
    )

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        _cleanup_master_staging(
            staging_path=staging_path_str,
            storage_public_id=storage_public_id,
        )
        raise

    await db.refresh(batch)
    await db.refresh(job)

    # Strict commit-before-dispatch
    try:
        celery_app.send_task(
            "documents.split_bulk_notice_pdf",
            kwargs={"batch_id": str(batch.id), "job_id": str(job.id)},
            queue=QueueName.DOCUMENTS.value,
            task_id=task_id,
        )
    except Exception as exc:
        logger.exception(f"Failed to enqueue split task for bulk notice batch {batch_code}")
        batch.error_message = f"Queue dispatch error: {exc}"[:1000]
        await db.commit()

    return _serialize_batch(batch, job)


async def list_bulk_notice_batches(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    status_filter: str | None = None,
    stage_no: int | None = None,
    folder_id: uuid.UUID | None = None,
    claimant_org_id: uuid.UUID | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    if principal.is_courier_vendor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Courier vendors cannot access bulk notice batches.",
        )

    filters = []
    if status_filter:
        filters.append(BulkNoticeBatch.status == status_filter.strip().upper())
    if stage_no is not None:
        filters.append(BulkNoticeBatch.stage_no == stage_no)
    if folder_id is not None:
        filters.append(BulkNoticeBatch.folder_id == folder_id)
    if claimant_org_id is not None:
        filters.append(BulkNoticeBatch.claimant_org_id == claimant_org_id)
    if not principal.is_super_admin and principal.claimant_org_id is not None:
        filters.append(BulkNoticeBatch.claimant_org_id == principal.claimant_org_id)

    total = int(
        (await db.execute(select(func.count(BulkNoticeBatch.id)).where(*filters))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(BulkNoticeBatch)
                .where(*filters)
                .order_by(BulkNoticeBatch.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    job_ids = [r.job_id for r in rows if r.job_id is not None]
    jobs_by_id: dict[uuid.UUID, BackgroundJob] = {}
    if job_ids:
        jobs = (
            (await db.execute(select(BackgroundJob).where(BackgroundJob.id.in_(job_ids))))
            .scalars()
            .all()
        )
        jobs_by_id = {j.id: j for j in jobs}

    return {
        "items": [_serialize_batch(r, jobs_by_id.get(r.job_id)) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


async def get_bulk_notice_batch_detail(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> dict[str, Any]:
    batch = await db.get(BulkNoticeBatch, batch_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )
    _enforce_batch_access(batch, principal)
    job = await db.get(BackgroundJob, batch.job_id) if batch.job_id else None
    return _serialize_batch(batch, job)


async def list_bulk_notice_items(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
    match_status: str | None = None,
    dispatch_status: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    batch = await db.get(BulkNoticeBatch, batch_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )
    _enforce_batch_access(batch, principal)

    filters = [BulkNoticeItem.batch_id == batch_id]
    if match_status:
        filters.append(BulkNoticeItem.match_status == match_status.strip().upper())
    if dispatch_status:
        filters.append(BulkNoticeItem.dispatch_status == dispatch_status.strip().upper())
    if search and search.strip():
        pat = f"%{search.strip()}%"
        filters.append(
            or_(
                BulkNoticeItem.extracted_loan_id.ilike(pat),
                BulkNoticeItem.extracted_case_no.ilike(pat),
                BulkNoticeItem.error_message.ilike(pat),
            )
        )

    total = int(
        (await db.execute(select(func.count(BulkNoticeItem.id)).where(*filters))).scalar_one()
        or 0
    )
    items = (
        (
            await db.execute(
                select(BulkNoticeItem)
                .where(*filters)
                .order_by(BulkNoticeItem.slice_index.asc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    case_ids = [it.matched_case_id for it in items if it.matched_case_id is not None]
    cases_by_id: dict[uuid.UUID, Case] = {}
    parties_by_case: dict[uuid.UUID, list[CaseParty]] = {}
    if case_ids:
        cases = (await db.execute(select(Case).where(Case.id.in_(case_ids)))).scalars().all()
        cases_by_id = {c.id: c for c in cases}
        parties = (
            (await db.execute(select(CaseParty).where(CaseParty.case_id.in_(case_ids))))
            .scalars()
            .all()
        )
        for p in parties:
            parties_by_case.setdefault(p.case_id, []).append(p)

    staged_ids = [it.staged_import_row_id for it in items if it.staged_import_row_id is not None]
    staged_map = await _load_staged_batch_codes_async(db, staged_ids)

    payload_items: list[dict[str, Any]] = []
    for it in items:
        c = cases_by_id.get(it.matched_case_id) if it.matched_case_id else None
        resp_name, emails, phones = (
            extract_party_contacts(find_primary_respondent(parties_by_case.get(c.id, [])))
            if c is not None
            else (None, [], [])
        )
        staged_info = staged_map.get(it.staged_import_row_id) if it.staged_import_row_id else None
        payload_items.append(
            {
                "id": it.id,
                "batch_id": it.batch_id,
                "slice_index": it.slice_index,
                "page_start": it.page_start,
                "page_end": it.page_end,
                "extracted_loan_id": it.extracted_loan_id,
                "extracted_case_no": it.extracted_case_no,
                "extracted_text_snippet": it.extracted_text_snippet,
                "matched_case_id": it.matched_case_id,
                "case_created": c is not None,
                "matched_case_no": c.case_no if c else None,
                "matched_case_loan_id": getattr(c, "loan_id", None) if c else None,
                "matched_case_status": c.status if c else None,
                "matched_case_stage": getattr(c, "current_stage", None) if c else None,
                "staged_import_row_id": it.staged_import_row_id,
                "staged_import_batch_code": staged_info[0] if staged_info else None,
                "staged_import_row_number": staged_info[1] if staged_info else None,
                "borrower_name": resp_name,
                "borrower_emails": emails,
                "borrower_phones": phones,
                "slice_sha256": it.slice_sha256,
                "slice_bytes": it.slice_bytes,
                "vault_document_id": it.vault_document_id,
                "notice_id": it.notice_id,
                "dispatch_status": it.dispatch_status,
                "match_status": it.match_status,
                "warnings": list(it.warnings or []),
                "error_message": it.error_message,
                "is_skipped": it.is_skipped,
                "manual_override_reason": it.manual_override_reason,
                "overridden_by_id": it.overridden_by_id,
                "overridden_at": it.overridden_at,
                "created_at": it.created_at,
                "updated_at": it.updated_at,
            }
        )

    return {"items": payload_items, "total": total, "limit": limit, "offset": offset}


async def get_bulk_notice_item_preview_url(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> dict[str, Any]:
    batch = await db.get(BulkNoticeBatch, batch_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )
    _enforce_batch_access(batch, principal)

    item = (
        await db.execute(
            select(BulkNoticeItem).where(
                BulkNoticeItem.id == item_id,
                BulkNoticeItem.batch_id == batch_id,
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice slice not found in this batch.",
        )

    configure_cloudinary()
    ttl = settings.CLOUDINARY_SIGNED_URL_TTL_SECONDS
    signed_url = generate_signed_url(
        public_id=item.slice_storage_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        ttl_seconds=ttl,
        as_attachment=False,
    )
    return {
        "item_id": item.id,
        "batch_id": batch.id,
        "slice_index": item.slice_index,
        "page_start": item.page_start,
        "page_end": item.page_end,
        "sha256_hash": item.slice_sha256,
        "signed_url": signed_url,
        "expires_in_seconds": ttl,
    }


async def patch_bulk_notice_item(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    is_skipped: bool | None,
    matched_case_id: uuid.UUID | None,
    manual_override_reason: str | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> dict[str, Any]:
    batch = await db.get(BulkNoticeBatch, batch_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )
    _enforce_batch_access(batch, principal=actor)

    if batch.status in _LOCKED_BATCH_STATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot modify slices once batch is in '{batch.status}' state.",
        )

    item = (
        await db.execute(
            select(BulkNoticeItem).where(
                BulkNoticeItem.id == item_id,
                BulkNoticeItem.batch_id == batch_id,
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice slice not found in this batch.",
        )

    now = utcnow()
    warnings = list(item.warnings or [])
    old_snapshot = {
        "match_status": item.match_status,
        "matched_case_id": str(item.matched_case_id) if item.matched_case_id else None,
        "is_skipped": item.is_skipped,
    }

    # Manual case bind / override
    if matched_case_id is not None:
        if not manual_override_reason or len(manual_override_reason.strip()) < 5:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="manual_override_reason (>= 5 chars) is required when manually binding a slice.",
            )
        if item.match_status in _HARD_NON_OVERRIDABLE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot manually bind a slice flagged '{item.match_status}'. "
                    "Skip it and re-upload a corrected PDF."
                ),
            )

        target_case = await db.get(Case, matched_case_id)
        if target_case is None or target_case.is_deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Target case not found.",
            )
        if (
            batch.claimant_org_id is not None
            and target_case.claimant_org_id != batch.claimant_org_id
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Target case does not belong to this batch's organization.",
            )
        if target_case.status != CaseStatus.REGISTERED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Target case is '{target_case.status}' (must be REGISTERED).",
            )
        lock = (
            await db.execute(select(VaultLock.id).where(VaultLock.case_id == target_case.id))
        ).scalar_one_or_none()
        if lock is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Target case Vault is permanently locked.",
            )

        # Prevent binding two non-skipped slices to the same case inside one batch
        dup = (
            await db.execute(
                select(BulkNoticeItem.slice_index).where(
                    BulkNoticeItem.batch_id == batch_id,
                    BulkNoticeItem.id != item.id,
                    BulkNoticeItem.matched_case_id == target_case.id,
                    BulkNoticeItem.is_skipped.is_(False),
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Case {target_case.case_no} is already bound to slice #{dup} in this batch.",
            )

        item.matched_case_id = target_case.id
        item.is_skipped = False
        item.dispatch_status = BulkNoticeDispatchStatus.PENDING.value
        item.match_status = BulkNoticeMatchStatus.READY.value
        item.error_message = None
        item.manual_override_reason = manual_override_reason.strip()
        item.overridden_by_id = actor.user_id
        item.overridden_at = now
        warnings = [w for w in warnings if not w.startswith(PRE_SKIP_PREFIX)]
        if "MANUAL_OVERRIDE" not in warnings:
            warnings.append("MANUAL_OVERRIDE")

    # Skip / unskip toggle
    if is_skipped is not None:
        if is_skipped and not item.is_skipped:
            warnings = [w for w in warnings if not w.startswith(PRE_SKIP_PREFIX)]
            warnings.append(f"{PRE_SKIP_PREFIX}{item.match_status}")
            item.is_skipped = True
            item.match_status = BulkNoticeMatchStatus.SKIPPED.value
            item.dispatch_status = BulkNoticeDispatchStatus.SKIPPED.value
            if manual_override_reason and manual_override_reason.strip():
                item.manual_override_reason = manual_override_reason.strip()
            item.overridden_by_id = actor.user_id
            item.overridden_at = now
        elif not is_skipped and item.is_skipped:
            prev_status = next(
                (w[len(PRE_SKIP_PREFIX) :] for w in warnings if w.startswith(PRE_SKIP_PREFIX)),
                None,
            )
            warnings = [w for w in warnings if not w.startswith(PRE_SKIP_PREFIX)]
            item.is_skipped = False
            item.dispatch_status = BulkNoticeDispatchStatus.PENDING.value
            item.match_status = prev_status or (
                BulkNoticeMatchStatus.READY.value
                if item.matched_case_id is not None
                else BulkNoticeMatchStatus.NEEDS_MANUAL_REVIEW.value
            )

    item.warnings = warnings
    await db.flush()
    await _recompute_batch_counts_async(db, batch)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="bulk_notice_item",
            entity_id=str(item.id),
            action="BULK_NOTICE_ITEM_UPDATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            old_value=old_snapshot,
            new_value={
                "match_status": item.match_status,
                "matched_case_id": str(item.matched_case_id) if item.matched_case_id else None,
                "is_skipped": item.is_skipped,
                "batch_status": batch.status,
            },
            reason=manual_override_reason,
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(batch)
    await db.refresh(item)
    return {
        "item_id": item.id,
        "batch_id": batch.id,
        "slice_index": item.slice_index,
        "match_status": item.match_status,
        "matched_case_id": item.matched_case_id,
        "is_skipped": item.is_skipped,
        "dispatch_status": item.dispatch_status,
        "warnings": list(item.warnings or []),
        "batch_status": batch.status,
        "ready_count": batch.ready_count,
        "issue_count": batch.issue_count,
        "skipped_count": batch.skipped_count,
    }


async def export_bulk_notice_report_csv(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> tuple[str, bytes]:
    batch = await db.get(BulkNoticeBatch, batch_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )
    _enforce_batch_access(batch, principal)

    items = (
        (
            await db.execute(
                select(BulkNoticeItem)
                .where(BulkNoticeItem.batch_id == batch_id)
                .order_by(BulkNoticeItem.slice_index.asc())
            )
        )
        .scalars()
        .all()
    )
    case_ids = [it.matched_case_id for it in items if it.matched_case_id is not None]
    cases_by_id: dict[uuid.UUID, Case] = {}
    parties_by_case: dict[uuid.UUID, list[CaseParty]] = {}
    if case_ids:
        cases = (await db.execute(select(Case).where(Case.id.in_(case_ids)))).scalars().all()
        cases_by_id = {c.id: c for c in cases}
        parties = (
            (await db.execute(select(CaseParty).where(CaseParty.case_id.in_(case_ids))))
            .scalars()
            .all()
        )
        for p in parties:
            parties_by_case.setdefault(p.case_id, []).append(p)

    staged_ids = [it.staged_import_row_id for it in items if it.staged_import_row_id is not None]
    staged_map = await _load_staged_batch_codes_async(db, staged_ids)

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(
        [
            "slice_index",
            "page_start",
            "page_end",
            "extracted_loan_id",
            "extracted_case_no",
            "db_case_created",
            "matched_case_no",
            "matched_case_loan_id",
            "case_status",
            "current_stage",
            "staged_import_batch_code",
            "borrower_name",
            "borrower_emails",
            "borrower_phones",
            "match_status",
            "dispatch_status",
            "is_skipped",
            "slice_sha256",
            "warnings",
            "error_message",
            "manual_override_reason",
        ]
    )
    for it in items:
        c = cases_by_id.get(it.matched_case_id) if it.matched_case_id else None
        resp_name, emails, phones = (
            extract_party_contacts(find_primary_respondent(parties_by_case.get(c.id, [])))
            if c is not None
            else (None, [], [])
        )
        staged_info = staged_map.get(it.staged_import_row_id) if it.staged_import_row_id else None
        writer.writerow(
            [
                _csv_safe(it.slice_index),
                _csv_safe(it.page_start),
                _csv_safe(it.page_end),
                _csv_safe(it.extracted_loan_id),
                _csv_safe(it.extracted_case_no),
                _csv_safe("YES" if c is not None else "NO"),
                _csv_safe(c.case_no if c else ""),
                _csv_safe(getattr(c, "loan_id", "") if c else ""),
                _csv_safe(c.status if c else ""),
                _csv_safe(getattr(c, "current_stage", "") if c else ""),
                _csv_safe(staged_info[0] if staged_info else ""),
                _csv_safe(resp_name),
                _csv_safe("; ".join(emails)),
                _csv_safe("; ".join(phones)),
                _csv_safe(it.match_status),
                _csv_safe(it.dispatch_status),
                _csv_safe("YES" if it.is_skipped else "NO"),
                _csv_safe(it.slice_sha256),
                _csv_safe("; ".join(it.warnings or [])),
                _csv_safe(it.error_message),
                _csv_safe(it.manual_override_reason),
            ]
        )

    filename = f"bulk_notice_report_{batch.batch_code}.csv"
    return filename, buf.getvalue().encode("utf-8")


async def confirm_bulk_notice_batch(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    channels: list[NoticeChannel],
    template_code: str | None,
    subject_header: str,
    body_preview: str,
    allow_partial: bool,
    courier_config: dict[str, Any] | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> dict[str, Any]:
    batch = await db.get(BulkNoticeBatch, batch_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bulk notice batch not found.",
        )
    _enforce_batch_access(batch, actor)

    if batch.status == BulkNoticeBatchStatus.HAS_ISSUES.value and not allow_partial:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Batch has {batch.issue_count} unresolved issue(s). "
                "Skip/resolve issues or pass allow_partial=true to dispatch READY slices only."
            ),
        )
    if batch.status not in (
        BulkNoticeBatchStatus.READY_TO_DISPATCH.value,
        BulkNoticeBatchStatus.HAS_ISSUES.value,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Batch cannot be confirmed from status '{batch.status}'.",
        )

    await _recompute_batch_counts_async(db, batch)
    if batch.ready_count <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No READY slices available to dispatch.",
        )

    unique_channels = list(dict.fromkeys(channels))
    if not unique_channels:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one dispatch channel is required.",
        )

    clean_courier_cfg: dict[str, Any] | None = None
    if NoticeChannel.COURIER in unique_channels:
        if not courier_config or not courier_config.get("vendor_id"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Active courier vendor_id is required when COURIER channel is selected.",
            )
        provider_type = str(courier_config.get("provider_type", "MANUAL_VENDOR")).upper()
        if provider_type == "SHIPROCKET":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Shiprocket integration is coming soon. Select an active onboarded courier vendor.",
            )
        try:
            vendor_uuid = uuid.UUID(str(courier_config["vendor_id"]))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid courier vendor_id UUID.",
            ) from exc

        vendor = await db.get(CourierVendor, vendor_uuid)
        if vendor is None or vendor.status != VendorStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Selected courier vendor does not exist or is not ACTIVE.",
            )
        clean_courier_cfg = {
            "provider_type": provider_type,
            "vendor_id": str(vendor.id),
            "service_mode": str(courier_config.get("service_mode", "PRIVATE")).upper(),
        }

    resolved_template = (
        (template_code or "").strip().upper()
        or STAGE_DISPATCH_CATALOG.get(batch.stage_no, {}).get(
            "default_template_code", f"STAGE_{batch.stage_no:02d}_NOTICE"
        )
    )[:64]

    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"BULK_NOTICE_DISPATCH:{batch.batch_code}:{task_id}",
        job_type="BULK_NOTICE_PDF_DISPATCH",
        queue_name=QueueName.EMAILS.value,
        entity_type="bulk_notice_batch",
        entity_id=str(batch.id),
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()

    batch.template_code = resolved_template
    batch.subject_header = subject_header.strip()[:255]
    batch.body_preview = body_preview.strip()
    batch.channels = [c.value for c in unique_channels]
    batch.courier_config = clean_courier_cfg
    batch.status = BulkNoticeBatchStatus.DISPATCHING.value
    batch.confirmed_by_id = actor.user_id
    batch.confirmed_at = utcnow()
    batch.job_id = job.id
    batch.error_message = None

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="bulk_notice_batch",
            entity_id=str(batch.id),
            action="BULK_NOTICE_BATCH_CONFIRMED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "batch_code": batch.batch_code,
                "stage_no": batch.stage_no,
                "doc_type": batch.doc_type,
                "template_code": resolved_template,
                "channels": batch.channels,
                "ready_count": batch.ready_count,
                "allow_partial": allow_partial,
                "courier_vendor_id": clean_courier_cfg["vendor_id"] if clean_courier_cfg else None,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(batch)

    # Strict commit-before-dispatch
    try:
        celery_app.send_task(
            "notices.dispatch_bulk_pdf_batch",
            kwargs={"batch_id": str(batch.id), "job_id": str(job.id)},
            queue=QueueName.EMAILS.value,
            task_id=task_id,
        )
    except Exception as exc:
        logger.exception(f"Failed to enqueue Gate 2 dispatch for batch {batch.batch_code}")
        batch.error_message = f"Queue dispatch error: {exc}"[:1000]
        await db.commit()

    return {
        "batch_id": batch.id,
        "batch_code": batch.batch_code,
        "status": batch.status,
        "queued_slices": batch.ready_count,
        "job_id": job.id,
        "celery_task_id": task_id,
    }


# ---------------------------------------------------------------------------
# Sync Celery Worker Entrypoint (Gate 2: Promote to Vault & Fan-Out Notices)
# ---------------------------------------------------------------------------


def dispatch_bulk_notice_batch_sync(
    *,
    batch_id: str,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Promotes verified PDF slices into Case Vault (zero re-upload), creates Notices with strict channel routing, and queues digital delivery post-commit."""
    register_all_models()
    bid = uuid.UUID(str(batch_id))
    notices_to_enqueue: list[tuple[str, list[str]]] = []
    purge_staging_path: str | None = None
    purge_public_id: str | None = None
    should_purge_master = False

    try:
        with get_sync_db() as session:
            batch = session.get(BulkNoticeBatch, bid)
            if batch is None:
                return {"status": "not_found", "batch_id": batch_id}

            if batch.status in (
                BulkNoticeBatchStatus.COMPLETED.value,
                BulkNoticeBatchStatus.PARTIAL.value,
            ):
                return {
                    "status": "already_completed",
                    "batch_id": batch_id,
                    "dispatched_count": batch.dispatched_count,
                    "failed_count": batch.failed_count,
                }

            job = _lookup_job(session, job_id or (str(batch.job_id) if batch.job_id else None))
            batch_channels = [NoticeChannel(c) for c in (batch.channels or [])]
            digital_channels = [c for c in batch_channels if c != NoticeChannel.COURIER]
            use_courier = NoticeChannel.COURIER in batch_channels

            vendor: CourierVendor | None = None
            if use_courier:
                cfg = batch.courier_config or {}
                vendor_id_raw = cfg.get("vendor_id")
                if vendor_id_raw:
                    vendor = session.get(CourierVendor, uuid.UUID(str(vendor_id_raw)))
                if vendor is None or vendor.status != VendorStatus.ACTIVE.value:
                    batch.status = BulkNoticeBatchStatus.FAILED.value
                    batch.error_message = "Configured courier vendor is missing or no longer ACTIVE."
                    session.commit()
                    return {"status": "failed", "reason": batch.error_message}

            items = (
                session.execute(
                    select(BulkNoticeItem)
                    .where(BulkNoticeItem.batch_id == batch.id)
                    .order_by(BulkNoticeItem.slice_index.asc())
                )
                .scalars()
                .all()
            )

            eligible_items: list[BulkNoticeItem] = []
            for it in items:
                if it.dispatch_status == BulkNoticeDispatchStatus.DISPATCHED.value:
                    continue
                if it.is_skipped or it.match_status != BulkNoticeMatchStatus.READY.value:
                    it.dispatch_status = BulkNoticeDispatchStatus.SKIPPED.value
                    continue
                eligible_items.append(it)

            if job is not None:
                job.total_count = len(eligible_items)
                job.processed_count = 0
                job.progress_pct = 5
                session.flush()

            dispatched = int(batch.dispatched_count or 0)
            failed = 0

            for idx, it in enumerate(eligible_items, start=1):
                if it.matched_case_id is None:
                    it.dispatch_status = BulkNoticeDispatchStatus.FAILED.value
                    it.error_message = "No matched_case_id on READY slice."
                    failed += 1
                    continue

                # Re-verify live Case & VaultLock right before promotion
                case = session.get(Case, it.matched_case_id)
                if case is None or case.is_deleted:
                    it.dispatch_status = BulkNoticeDispatchStatus.FAILED.value
                    it.error_message = "Target case no longer exists or was deleted."
                    failed += 1
                    continue

                if case.status != CaseStatus.REGISTERED.value:
                    it.dispatch_status = BulkNoticeDispatchStatus.FAILED.value
                    it.error_message = f"Target case status changed to '{case.status}'."
                    failed += 1
                    continue

                has_lock = (
                    session.execute(select(VaultLock.id).where(VaultLock.case_id == case.id))
                    .scalar_one_or_none()
                )
                if has_lock is not None:
                    it.match_status = BulkNoticeMatchStatus.VAULT_LOCKED.value
                    it.dispatch_status = BulkNoticeDispatchStatus.FAILED.value
                    it.error_message = "Case Vault was locked before dispatch."
                    failed += 1
                    continue

                parties = (
                    session.execute(select(CaseParty).where(CaseParty.case_id == case.id))
                    .scalars()
                    .all()
                )
                respondent = find_primary_respondent(parties)
                resp_name, emails, phones = extract_party_contacts(respondent)

                # Strictly route email -> EMAIL and phone -> SMS / WHATSAPP
                channel_targets: list[tuple[NoticeChannel, str]] = []
                seen_targets: set[tuple[NoticeChannel, str]] = set()
                for ch in digital_channels:
                    candidates = emails if ch == NoticeChannel.EMAIL else phones
                    for addr in candidates:
                        key = (ch, addr)
                        if key not in seen_targets:
                            seen_targets.add(key)
                            channel_targets.append(key)

                if not channel_targets and not (use_courier and vendor is not None):
                    it.match_status = BulkNoticeMatchStatus.NO_CONTACTS.value
                    it.dispatch_status = BulkNoticeDispatchStatus.FAILED.value
                    it.error_message = (
                        "No valid Email/Phone contacts matched the selected digital channels."
                    )
                    failed += 1
                    continue

                try:
                    created_notice_id: uuid.UUID | None = None
                    created_digital_values: list[str] = []

                    with session.begin_nested():
                        # 1. Zero-reupload promotion into Case Vault
                        existing_ver = int(
                            session.execute(
                                select(func.coalesce(func.max(CaseDocument.version_no), 0)).where(
                                    CaseDocument.case_id == case.id,
                                    CaseDocument.stage_no == batch.stage_no,
                                    CaseDocument.doc_type == batch.doc_type,
                                )
                            ).scalar_one()
                            or 0
                        )
                        version_no = existing_ver + 1
                        safe_ref = sanitize_filename(
                            str(getattr(case, "loan_id", None) or case.case_no)
                        )
                        doc_filename = (
                            f"{batch.doc_type}_{safe_ref}_S{batch.stage_no:02d}_v{version_no}.pdf"
                        )[:255]

                        vault_doc = CaseDocument(
                            case_id=case.id,
                            stage_no=batch.stage_no,
                            doc_type=batch.doc_type,
                            visibility=DocumentVisibility.SHARED_WITH_PARTIES,
                            version_no=version_no,
                            original_filename=doc_filename,
                            mime_type="application/pdf",
                            file_size_bytes=it.slice_bytes,
                            cloudinary_public_id=it.slice_storage_public_id,
                            secure_url=it.slice_secure_url,
                            sha256_hash=it.slice_sha256,
                            uploaded_by_id=batch.confirmed_by_id,
                            is_locked=False,
                        )
                        session.add(vault_doc)
                        session.flush()

                        # 2. Personalize subject/body & create Notice linked to Vault PDF
                        ctx = {
                            "loan_id": str(getattr(case, "loan_id", None) or case.case_no),
                            "case_no": str(case.case_no),
                            "borrower_name": resp_name or "Borrower",
                            "stage_no": f"{batch.stage_no:02d}",
                        }
                        subject = _render_placeholders(batch.subject_header or "", ctx)[:255]
                        body = _render_placeholders(batch.body_preview or "", ctx)

                        active_channels: list[str] = []
                        for ch, _ in channel_targets:
                            if ch.value not in active_channels:
                                active_channels.append(ch.value)
                        if use_courier and vendor is not None:
                            active_channels.append(NoticeChannel.COURIER.value)

                        notice = Notice(
                            case_id=case.id,
                            stage_no=batch.stage_no,
                            template_code=(batch.template_code or f"STAGE_{batch.stage_no:02d}_NOTICE")[:64],
                            subject_header=subject,
                            body_preview=body,
                            channels=active_channels,
                            vault_document_id=vault_doc.id,
                            sent_by_id=batch.confirmed_by_id,
                        )
                        session.add(notice)
                        session.flush()

                        # 3. Create strictly channel-routed NoticeDelivery rows
                        for ch, addr in channel_targets:
                            session.add(
                                NoticeDelivery(
                                    notice_id=notice.id,
                                    channel=ch,
                                    recipient_address=addr[:255],
                                    status=NoticeDeliveryStatus.QUEUED,
                                )
                            )
                            if ch.value not in created_digital_values:
                                created_digital_values.append(ch.value)

                        # 4. Stage physical CourierDispatch if COURIER requested
                        if use_courier and vendor is not None:
                            cfg = batch.courier_config or {}
                            ref_no = str(getattr(case, "case_no", None) or case.id)[:64]
                            courier_label = f"{vendor.vendor_code}:{ref_no}"[:255]
                            session.add(
                                NoticeDelivery(
                                    notice_id=notice.id,
                                    channel=NoticeChannel.COURIER,
                                    recipient_address=courier_label,
                                    status=NoticeDeliveryStatus.QUEUED,
                                )
                            )
                            raw_addr = (
                                getattr(respondent, "address", None)
                                or getattr(respondent, "postal_address", None)
                                if respondent is not None
                                else None
                            )
                            addr_dict = _extract_address_dict(raw_addr)
                            pin = getattr(respondent, "pincode", None) if respondent is not None else None
                            if pin and "pincode" not in addr_dict:
                                addr_dict["pincode"] = str(pin).strip()

                            recip_phone = phones[0] if phones else None
                            dispatch = CourierDispatch(
                                notice_id=notice.id,
                                case_id=case.id,
                                stage_no=batch.stage_no,
                                vendor_id=vendor.id,
                                provider_type=str(cfg.get("provider_type", "MANUAL_VENDOR")),
                                service_mode=str(cfg.get("service_mode", "PRIVATE")),
                                reference_number=ref_no,
                                loan_id_snapshot=getattr(case, "loan_id", None),
                                notice_doc_id=vault_doc.id,
                                recipient_name_snapshot=(
                                    resp_name or f"Borrower ({getattr(case, 'loan_id', None) or case.case_no})"
                                )[:160],
                                recipient_phone_snapshot=recip_phone[:32] if recip_phone else None,
                                recipient_address_snapshot=addr_dict,
                                status=CourierDispatchStatus.ASSIGNED.value,
                                assigned_by_id=batch.confirmed_by_id,
                            )
                            session.add(dispatch)
                            session.flush()
                            session.add(
                                CourierTrackingEvent(
                                    dispatch_id=dispatch.id,
                                    status=CourierDispatchStatus.ASSIGNED.value,
                                    remarks=(
                                        f"Bulk notice batch {batch.batch_code} assigned to "
                                        f"{vendor.brand_name or vendor.legal_entity_name} ({vendor.vendor_code})."
                                    ),
                                    recorded_by_id=batch.confirmed_by_id,
                                )
                            )

                        it.vault_document_id = vault_doc.id
                        it.notice_id = notice.id
                        it.dispatch_status = BulkNoticeDispatchStatus.DISPATCHED.value
                        it.error_message = None

                        created_notice_id = notice.id

                    if created_notice_id is not None and created_digital_values:
                        notices_to_enqueue.append((str(created_notice_id), created_digital_values))
                    dispatched += 1

                except Exception as exc:
                    logger.exception(
                        f"Gate 2 dispatch failed for batch {batch.batch_code} slice #{it.slice_index}"
                    )
                    it.dispatch_status = BulkNoticeDispatchStatus.FAILED.value
                    it.error_message = str(exc)[:1000]
                    failed += 1

                if job is not None and (idx % 5 == 0 or idx == len(eligible_items)):
                    job.processed_count = idx
                    job.progress_pct = min(98, 5 + int(93 * idx / max(1, len(eligible_items))))

            batch.dispatched_count = dispatched
            batch.failed_count = failed
            if dispatched > 0 and failed == 0:
                batch.status = BulkNoticeBatchStatus.COMPLETED.value
                should_purge_master = batch.master_purged_at is None
            elif dispatched > 0 and failed > 0:
                batch.status = BulkNoticeBatchStatus.PARTIAL.value
                should_purge_master = batch.master_purged_at is None
            else:
                batch.status = BulkNoticeBatchStatus.FAILED.value
                if not eligible_items:
                    batch.error_message = "No eligible READY slices found to dispatch."

            if should_purge_master:
                purge_staging_path = batch.master_staging_path
                purge_public_id = batch.master_storage_public_id

            summary = {
                "status": batch.status,
                "batch_id": str(batch.id),
                "batch_code": batch.batch_code,
                "dispatched_count": dispatched,
                "failed_count": failed,
                "queued_digital_notices": len(notices_to_enqueue),
            }
            if job is not None:
                job.processed_count = len(eligible_items)
                job.success_count = dispatched
                job.failed_count = failed
                job.progress_pct = 100
                job.result_summary = summary

            # Strict commit-before-dispatch
            session.commit()

    except Exception as exc:
        logger.exception(f"Gate 2 bulk notice dispatch failed for batch {batch_id}")
        try:
            with get_sync_db() as err_session:
                b = err_session.get(BulkNoticeBatch, bid)
                if b is not None and b.status not in (
                    BulkNoticeBatchStatus.COMPLETED.value,
                    BulkNoticeBatchStatus.PARTIAL.value,
                ):
                    b.status = BulkNoticeBatchStatus.FAILED.value
                    b.error_message = str(exc)[:1000]
                fallback_job_id = job_id or (str(b.job_id) if b is not None and b.job_id else None)
                j = _lookup_job(err_session, fallback_job_id)
                if j is not None:
                    j.error_summary = {
                        "exception_type": type(exc).__name__,
                        "message": str(exc)[:1000],
                    }
                    j.last_error = str(exc)[:2000]
                err_session.commit()
        except Exception:
            logger.exception(f"Failed to record Gate 2 error status for batch {batch_id}")
        raise

    # Fan out individual multi-channel delivery tasks AFTER DB commit
    for notice_id_str, d_channels in notices_to_enqueue:
        try:
            celery_app.send_task(
                "notices.dispatch_multi_channel",
                kwargs={"notice_id": notice_id_str, "channels": d_channels},
                queue=QueueName.EMAILS.value,
            )
        except Exception:
            logger.exception(
                f"Failed to enqueue notices.dispatch_multi_channel for notice {notice_id_str}"
            )

    # DPDP cleanup: purge ONLY the combined master PDF; individual slices stay in Case Vault
    if should_purge_master and (purge_staging_path or purge_public_id):
        _cleanup_master_staging(
            staging_path=purge_staging_path,
            storage_public_id=purge_public_id,
        )
        try:
            with get_sync_db() as p_session:
                b = p_session.get(BulkNoticeBatch, bid)
                if b is not None and b.master_purged_at is None:
                    b.master_purged_at = utcnow()
                    p_session.commit()
        except Exception:
            logger.warning(f"Failed to stamp master_purged_at for batch {batch_id}")

    return summary