"""Mail-Merge async API services and sync Celery worker entrypoints."""

from __future__ import annotations

import copy
import csv
import io
import json
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import phonenumbers
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.audit import AuditEvent, write_audit_log_async, write_audit_log_sync
from app.core.cloudinary_storage import (
    configure_cloudinary,
    delete_asset_sync,
    download_bytes_sync,
    generate_signed_url,
    sanitize_filename,
)
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.id_generator import (
    next_case_number_sync,
    next_folder_code_sync,
    next_mail_merge_batch_code,
    next_sequence_value_sync,
)
from app.core.logging import get_logger
from app.core.model_registry import register_all_models
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.time_utils import current_year_ist, now_ist, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.case_imports.models import (
    BatchZipStatus,
    BulkCaseFolder,
    BulkFolderStatus,
    CaseImportBatch,
    CaseImportBatchStatus,
    CaseImportIntakeMode,
    CaseImportRow,
    CaseImportRowStatus,
    CaseImportSourceType,
)
from app.modules.cases.models import (
    Case,
    CaseParty,
    CaseStatus,
    CaseStatusHistory,
    PartyRole,
)
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.mail_merge import channel_adapters
from app.modules.mail_merge.models import (
    MailMergeBatch,
    MailMergeBatchStatus,
    MailMergeDispatchStatus,
    MailMergeItem,
    MailMergeItemStatus,
    NoticeTemplate,
)
from app.modules.mail_merge.pdf_generator import (
    generate_and_upload_notice_pdf_sync,
    render_notice_pdf_bytes,
)
from app.modules.mail_merge.renderer import (
    auto_map_columns,
    canonicalize_key,
    merge_template_snapshot,
    normalize_var_key,
    render_all_channels,
    resolve_row_variables,
    validate_channel_configs_security,
)
from app.modules.mail_merge.schemas import (
    MailMergeBatchCreateRequest,
    MailMergeBatchListResponse,
    MailMergeBatchPatchRequest,
    MailMergeBatchResponse,
    MailMergeCancelResponse,
    MailMergeItemListResponse,
    MailMergeItemPatchRequest,
    MailMergeItemResponse,
    MailMergeJobSummary,
    MailMergePdfPreviewResponse,
    MailMergeSubmitRequest,
    MailMergeSubmitResponse,
    MailMergeTestRequest,
    MailMergeTestResponse,
)
from app.modules.notices.models import (
    Notice,
    NoticeChannel,
    NoticeDelivery,
    NoticeDeliveryStatus,
)
from app.modules.platform_users.models import ClientOrg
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

logger = get_logger("app.mail_merge.service")

_CHUNK_SIZE = 100
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?\d{10,15}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_LOCKED_BATCH_STATES = {
    MailMergeBatchStatus.SUBMITTING.value,
    MailMergeBatchStatus.COMPLETED.value,
    MailMergeBatchStatus.PARTIAL.value,
    MailMergeBatchStatus.CANCELLED.value,
}
_EDIT_BLOCKED_STATES = _LOCKED_BATCH_STATES | {
    MailMergeBatchStatus.STAGING_CASES.value,
}
_STAGE_01_CATALOG = (
    (1, "ALLOCATION_UPLOAD", 3),
    (2, "SEC_21_NOTICE", 7),
    (3, "COMMENCEMENT", 3),
    (4, "ARBITRATOR_SEC_12", 7),
    (5, "TRIBUNAL_PO1", 7),
    (6, "STATEMENT_OF_CLAIM", 14),
    (7, "DEFENCE_FOLLOWUP", 14),
    (8, "INTERIM_RELIEF_SEC_17", 10),
    (9, "HEARING_COORDINATION", 14),
    (10, "INTERIM_ORDERS", 7),
    (11, "FINAL_AWARD_SEC_31", 15),
)


# ---------------------------------------------------------------------------
# Pure Helpers & Access Guards
# ---------------------------------------------------------------------------


def _csv_safe(value: object) -> str:
    if value is None:
        return ""
    s = str(value).replace("\r\n", " ").replace("\n", " ")
    return ("'" + s) if s.startswith(_FORMULA_PREFIXES) else s


def _coerce_error_summary(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, dict):
        msg = value.get("message") or value.get("detail") or value.get("error")
        exc_type = value.get("exception_type")
        if exc_type and msg:
            return f"{exc_type}: {msg}"[:1000]
        if msg:
            return str(msg)[:1000]
        try:
            return json.dumps(value)[:1000]
        except Exception:
            return str(value)[:1000]
    return str(value)[:1000]


def _normalize_phone_e164(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        parsed = phonenumbers.parse(s, "IN")
        if phonenumbers.is_valid_number(parsed):
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except phonenumbers.NumberParseException:
        pass
    cleaned = re.sub(r"[\s\-()]+", "", s)
    return cleaned if _PHONE_RE.match(cleaned) else None


def _parse_optional_decimal(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    cleaned = re.sub(r"^(?:INR|RS\.?|₹)\s*", "", s, flags=re.IGNORECASE).replace(",", "").strip()
    try:
        dec = Decimal(cleaned)
        if dec.is_nan() or dec.is_infinite() or dec < 0:
            return None
        return dec.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _parse_optional_date(raw: Any) -> date | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def _pdf_is_enabled(snapshot: dict[str, Any]) -> bool:
    pdf_cfg = snapshot.get("pdf") or {}
    return bool(pdf_cfg.get("enabled") and (pdf_cfg.get("body_template") or "").strip())


def _extract_address_dict(raw_address: object) -> dict[str, Any]:
    if isinstance(raw_address, dict):
        return dict(raw_address)
    if isinstance(raw_address, str) and raw_address.strip():
        return {"line1": raw_address.strip()}
    return {}


def _lookup_job_sync(session: Session, job_id: str | None) -> BackgroundJob | None:
    if not job_id:
        return None
    try:
        j = session.get(BackgroundJob, uuid.UUID(str(job_id)))
        if j is not None:
            return j
    except ValueError:
        pass
    return (
        session.execute(
            select(BackgroundJob).where(BackgroundJob.celery_task_id == str(job_id))
        )
        .scalars()
        .first()
    )


def _enforce_batch_access(batch: MailMergeBatch, principal: AuthenticatedPrincipal) -> None:
    if principal.is_courier_vendor:
        raise ForbiddenError("Courier vendors cannot access mail-merge batches.")
    if (
        not principal.is_super_admin
        and principal.claimant_org_id is not None
        and batch.claimant_org_id is not None
        and batch.claimant_org_id != principal.claimant_org_id
    ):
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")


async def _validate_courier_config_async(
    db: AsyncSession, courier_dict: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not courier_dict:
        return None
    provider_type = str(courier_dict.get("provider_type", "MANUAL_VENDOR")).upper()
    if provider_type == "SHIPROCKET":
        raise ValidationDomainError(
            "Shiprocket integration is coming soon. Select an active onboarded courier vendor."
        )
    vendor_id_raw = courier_dict.get("vendor_id")
    if not vendor_id_raw:
        raise ValidationDomainError("Active courier vendor_id is required for COURIER channel.")
    try:
        vendor_uuid = uuid.UUID(str(vendor_id_raw))
    except ValueError as exc:
        raise ValidationDomainError("Invalid courier vendor_id UUID.") from exc

    vendor = await db.get(CourierVendor, vendor_uuid)
    if vendor is None or vendor.status != VendorStatus.ACTIVE.value:
        raise ValidationDomainError("Selected courier vendor does not exist or is not ACTIVE.")
    return {
        "provider_type": provider_type,
        "vendor_id": str(vendor.id),
        "service_mode": str(courier_dict.get("service_mode", "PRIVATE")).upper(),
    }


def _serialize_batch(
    batch: MailMergeBatch, job: BackgroundJob | None = None
) -> MailMergeBatchResponse:
    return MailMergeBatchResponse(
        id=batch.id,
        batch_code=batch.batch_code,
        import_batch_id=batch.import_batch_id,
        claimant_org_id=batch.claimant_org_id,
        folder_id=batch.folder_id,
        template_id=batch.template_id,
        stage_no=batch.stage_no,
        doc_type=batch.doc_type,
        channels=list(batch.channels or []),
        courier_config=batch.courier_config,
        column_mapping=dict(batch.column_mapping or {}),
        template_snapshot=dict(batch.template_snapshot or {}),
        register_on_submit=batch.register_on_submit,
        require_test_before_submit=batch.require_test_before_submit,
        default_seat_of_arbitration=batch.default_seat_of_arbitration,
        default_language=batch.default_language,
        draft_revision=batch.draft_revision,
        last_tested_revision=batch.last_tested_revision,
        is_test_fresh=(
            batch.last_tested_revision is not None
            and batch.last_tested_revision == batch.draft_revision
        ),
        last_tested_at=batch.last_tested_at,
        last_test_summary=batch.last_test_summary,
        status=MailMergeBatchStatus(batch.status),
        total_items=batch.total_items,
        staged_cases_count=batch.staged_cases_count,
        valid_items_count=batch.valid_items_count,
        error_items_count=batch.error_items_count,
        skipped_count=batch.skipped_count,
        dispatched_count=batch.dispatched_count,
        failed_count=batch.failed_count,
        error_message=batch.error_message,
        job_id=batch.job_id,
        job=(
            MailMergeJobSummary(
                id=job.id,
                job_type=job.job_type,
                status=job.status,
                progress_pct=job.progress_pct,
                total_count=job.total_count,
                processed_count=job.processed_count,
                success_count=job.success_count,
                failed_count=job.failed_count,
                error_summary=_coerce_error_summary(job.error_summary),
            )
            if job is not None
            else None
        ),
        created_by_id=batch.created_by_id,
        submitted_by_id=batch.submitted_by_id,
        submitted_at=batch.submitted_at,
        cancelled_at=batch.cancelled_at,
        cancel_reason=batch.cancel_reason,
        created_at=batch.created_at,
        updated_at=batch.updated_at,
    )


def _enqueue_stage_task(batch_id: uuid.UUID, task_id: str) -> None:
    celery_app.send_task(
        "imports.stage_mail_merge_draft",
        kwargs={"batch_id": str(batch_id)},
        queue=QueueName.IMPORTS.value,
        task_id=task_id,
    )


def _enqueue_pdf_task(batch_id: uuid.UUID, task_id: str) -> None:
    celery_app.send_task(
        "documents.generate_mail_merge_pdfs",
        kwargs={"batch_id": str(batch_id)},
        queue=QueueName.DOCUMENTS.value,
        task_id=task_id,
    )


def _recompute_counts_sync(session: Session, batch: MailMergeBatch) -> None:
    items = (
        session.execute(select(MailMergeItem).where(MailMergeItem.batch_id == batch.id))
        .scalars()
        .all()
    )
    total = len(items)
    staged_cases = sum(1 for it in items if it.case_id is not None and not it.is_skipped)
    valid = sum(
        1
        for it in items
        if not it.is_skipped and it.item_status == MailMergeItemStatus.STAGED.value
    )
    errors = sum(
        1
        for it in items
        if not it.is_skipped and it.item_status == MailMergeItemStatus.ERROR.value
    )
    skipped = sum(
        1
        for it in items
        if it.is_skipped or it.item_status == MailMergeItemStatus.SKIPPED.value
    )
    batch.total_items = total
    batch.staged_cases_count = staged_cases
    batch.valid_items_count = valid
    batch.error_items_count = errors
    batch.skipped_count = skipped

    if batch.status not in _LOCKED_BATCH_STATES:
        if total > 0 and errors == 0 and valid > 0:
            if (
                batch.last_tested_revision is not None
                and batch.last_tested_revision == batch.draft_revision
            ):
                batch.status = MailMergeBatchStatus.READY_TO_SUBMIT.value
            else:
                batch.status = MailMergeBatchStatus.READY_TO_TEST.value
        else:
            batch.status = MailMergeBatchStatus.HAS_ISSUES.value


async def _recompute_counts_async(db: AsyncSession, batch: MailMergeBatch) -> None:
    items = (
        (await db.execute(select(MailMergeItem).where(MailMergeItem.batch_id == batch.id)))
        .scalars()
        .all()
    )
    total = len(items)
    staged_cases = sum(1 for it in items if it.case_id is not None and not it.is_skipped)
    valid = sum(
        1
        for it in items
        if not it.is_skipped and it.item_status == MailMergeItemStatus.STAGED.value
    )
    errors = sum(
        1
        for it in items
        if not it.is_skipped and it.item_status == MailMergeItemStatus.ERROR.value
    )
    skipped = sum(
        1
        for it in items
        if it.is_skipped or it.item_status == MailMergeItemStatus.SKIPPED.value
    )
    batch.total_items = total
    batch.staged_cases_count = staged_cases
    batch.valid_items_count = valid
    batch.error_items_count = errors
    batch.skipped_count = skipped

    if batch.status not in _EDIT_BLOCKED_STATES:
        if total > 0 and errors == 0 and valid > 0:
            if (
                batch.last_tested_revision is not None
                and batch.last_tested_revision == batch.draft_revision
            ):
                batch.status = MailMergeBatchStatus.READY_TO_SUBMIT.value
            else:
                batch.status = MailMergeBatchStatus.READY_TO_TEST.value
        else:
            batch.status = MailMergeBatchStatus.HAS_ISSUES.value


# ---------------------------------------------------------------------------
# Async API Services
# ---------------------------------------------------------------------------


async def create_mail_merge_batch(
    db: AsyncSession,
    *,
    payload: MailMergeBatchCreateRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeBatchResponse:
    import_batch = await db.get(CaseImportBatch, payload.import_batch_id)
    if import_batch is None:
        raise NotFoundError("Source CaseImportBatch not found.", code="IMPORT_BATCH_NOT_FOUND")
    if import_batch.status in (
        CaseImportBatchStatus.REJECTED.value,
        CaseImportBatchStatus.ARCHIVED.value,
        CaseImportBatchStatus.FAILED.value,
    ):
        raise ConflictError(
            f"Cannot build a mail-merge batch from import batch in '{import_batch.status}' state."
        )

    template = await db.get(NoticeTemplate, payload.template_id)
    if template is None or not template.is_active:
        raise NotFoundError("Selected active NoticeTemplate not found.", code="TEMPLATE_NOT_FOUND")

    org_id = import_batch.client_org_id
    if not actor.is_super_admin and actor.claimant_org_id is not None:
        if org_id is not None and org_id != actor.claimant_org_id:
            raise ForbiddenError("Cannot create mail-merge batch for another organization.")
        org_id = actor.claimant_org_id

    if template.claimant_org_id is not None and template.claimant_org_id != org_id:
        raise ValidationDomainError("Selected template belongs to a different organization.")

    folder_id = payload.folder_id or import_batch.folder_id
    if folder_id is not None:
        folder = await db.get(BulkCaseFolder, folder_id)
        if folder is None:
            raise NotFoundError("BulkCaseFolder not found.", code="FOLDER_NOT_FOUND")
        if org_id is not None and folder.client_org_id != org_id:
            raise ValidationDomainError("Selected folder belongs to a different organization.")

    overrides_dict = (
        payload.template_overrides.model_dump(mode="json", exclude_none=True)
        if payload.template_overrides is not None
        else None
    )
    snapshot = merge_template_snapshot(template.channel_configs or {}, overrides_dict)
    sec_issues = validate_channel_configs_security(snapshot)
    if sec_issues:
        raise ValidationDomainError("; ".join(sec_issues), code="UNSAFE_TEMPLATE_HTML")

    unique_channels = list(dict.fromkeys(payload.channels))
    courier_dict: dict[str, Any] | None = None
    if NoticeChannel.COURIER in unique_channels:
        if payload.courier is None:
            raise ValidationDomainError("courier configuration is required for COURIER channel.")
        courier_dict = await _validate_courier_config_async(
            db,
            {
                "provider_type": payload.courier.provider_type.value,
                "vendor_id": str(payload.courier.vendor_id) if payload.courier.vendor_id else None,
                "service_mode": payload.courier.service_mode.value,
            },
        )

    # Auto-map Excel columns from first row when available (explicit mappings win)
    sample_row = (
        await db.execute(
            select(CaseImportRow)
            .where(CaseImportRow.batch_id == import_batch.id)
            .order_by(CaseImportRow.row_number.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    headers = list((sample_row.raw_data or {}).keys()) if sample_row else []
    merged_mapping = auto_map_columns(
        list(template.required_variables or []),
        headers,
        template.variable_aliases or {},
    )
    for k, v in (payload.column_mapping or {}).items():
        ck = canonicalize_key(k)
        if ck and isinstance(v, str) and v.strip():
            merged_mapping[ck] = v.strip()

    batch_code = await next_mail_merge_batch_code(db)
    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"MAIL_MERGE_STAGE:{batch_code}:{task_id}",
        job_type="MAIL_MERGE_STAGE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="mail_merge_batch",
        entity_id=batch_code,
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()

    batch = MailMergeBatch(
        batch_code=batch_code,
        import_batch_id=import_batch.id,
        claimant_org_id=org_id,
        folder_id=folder_id,
        template_id=template.id,
        stage_no=template.stage_no,
        doc_type=template.doc_type,
        channels=[c.value for c in unique_channels],
        courier_config=courier_dict,
        column_mapping=merged_mapping,
        template_snapshot=snapshot,
        register_on_submit=payload.register_on_submit,
        require_test_before_submit=payload.require_test_before_submit,
        default_seat_of_arbitration=payload.default_seat_of_arbitration.strip(),
        default_language=payload.default_language.strip(),
        draft_revision=1,
        status=MailMergeBatchStatus.STAGING_CASES.value,
        job_id=job.id,
        created_by_id=actor.user_id,
    )
    db.add(batch)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_BATCH_CREATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "batch_code": batch_code,
                "import_batch_id": str(import_batch.id),
                "template_id": str(template.id),
                "template_code": template.template_code,
                "channels": batch.channels,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(batch)
    await db.refresh(job)

    # Strict commit-before-dispatch
    try:
        _enqueue_stage_task(batch.id, task_id)
    except Exception as exc:
        logger.exception(f"Failed to enqueue staging for mail-merge batch {batch_code}")
        batch.error_message = f"Queue dispatch error: {exc}"[:1000]
        await db.commit()

    return _serialize_batch(batch, job)


async def upload_and_create_mail_merge_batch(
    db: AsyncSession,
    *,
    file_name: str,
    file_bytes: bytes,
    client_org_id: uuid.UUID | None,
    template_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    channels: list[NoticeChannel],
    column_mapping: dict[str, str],
    template_overrides: dict[str, Any] | None,
    courier_dict: dict[str, Any] | None,
    register_on_submit: bool,
    require_test_before_submit: bool,
    default_seat_of_arbitration: str,
    default_language: str,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeBatchResponse:
    """One-step Excel/CSV upload (intake_mode=MAIL_MERGE) -> MailMergeBatch + queued staging."""
    from app.core.id_generator import next_batch_code
    from app.modules.case_imports.service import _stage_spreadsheet_async

    if client_org_id is not None and await db.get(ClientOrg, client_org_id) is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    template = await db.get(NoticeTemplate, template_id)
    if template is None or not template.is_active:
        raise NotFoundError("Selected active NoticeTemplate not found.", code="TEMPLATE_NOT_FOUND")

    if template.claimant_org_id is not None and template.claimant_org_id != client_org_id:
        raise ValidationDomainError("Selected template belongs to a different organization.")

    if folder_id is not None:
        folder = await db.get(BulkCaseFolder, folder_id)
        if folder is None:
            raise NotFoundError("BulkCaseFolder not found.", code="FOLDER_NOT_FOUND")
        if client_org_id is not None and folder.client_org_id != client_org_id:
            raise ValidationDomainError("Selected folder belongs to a different organization.")

    snapshot = merge_template_snapshot(template.channel_configs or {}, template_overrides)
    sec_issues = validate_channel_configs_security(snapshot)
    if sec_issues:
        raise ValidationDomainError("; ".join(sec_issues), code="UNSAFE_TEMPLATE_HTML")

    unique_channels = list(dict.fromkeys(channels))
    clean_courier = None
    if NoticeChannel.COURIER in unique_channels:
        clean_courier = await _validate_courier_config_async(db, courier_dict)

    import_id = uuid.uuid4()
    imp_code = await next_batch_code(db)
    pub_id, storage_url, file_format = await _stage_spreadsheet_async(
        batch_id=import_id,
        batch_code=imp_code,
        file_name=file_name,
        data=file_bytes,
    )
    import_batch = CaseImportBatch(
        id=import_id,
        batch_code=imp_code,
        client_org_id=client_org_id,
        folder_id=folder_id,
        uploaded_by_id=actor.user_id,
        source_type=CaseImportSourceType.ADMIN_DIRECT.value,
        intake_mode=CaseImportIntakeMode.MAIL_MERGE.value,
        file_name=sanitize_filename(file_name),
        file_format=file_format,
        storage_public_id=pub_id,
        storage_url=storage_url,
        zip_status=BatchZipStatus.NONE.value,
        status=CaseImportBatchStatus.PARSING.value,
    )
    db.add(import_batch)
    await db.flush()

    batch_code = await next_mail_merge_batch_code(db)
    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"MAIL_MERGE_STAGE:{batch_code}:{task_id}",
        job_type="MAIL_MERGE_STAGE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="mail_merge_batch",
        entity_id=batch_code,
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()

    clean_map = {
        canonicalize_key(k): v.strip()
        for k, v in (column_mapping or {}).items()
        if canonicalize_key(k) and isinstance(v, str) and v.strip()
    }
    batch = MailMergeBatch(
        batch_code=batch_code,
        import_batch_id=import_batch.id,
        claimant_org_id=client_org_id,
        folder_id=folder_id,
        template_id=template.id,
        stage_no=template.stage_no,
        doc_type=template.doc_type,
        channels=[c.value for c in unique_channels],
        courier_config=clean_courier,
        column_mapping=clean_map,
        template_snapshot=snapshot,
        register_on_submit=register_on_submit,
        require_test_before_submit=require_test_before_submit,
        default_seat_of_arbitration=default_seat_of_arbitration.strip(),
        default_language=default_language.strip(),
        draft_revision=1,
        status=MailMergeBatchStatus.STAGING_CASES.value,
        job_id=job.id,
        created_by_id=actor.user_id,
    )
    db.add(batch)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_UPLOAD_AND_CREATE",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "batch_code": batch_code,
                "import_batch_code": imp_code,
                "intake_mode": CaseImportIntakeMode.MAIL_MERGE.value,
                "template_code": template.template_code,
                "file_name": import_batch.file_name,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(batch)
    await db.refresh(job)

    try:
        _enqueue_stage_task(batch.id, task_id)
    except Exception as exc:
        logger.exception(f"Failed to enqueue staging for {batch_code}")
        batch.error_message = f"Queue dispatch error: {exc}"[:1000]
        await db.commit()

    return _serialize_batch(batch, job)


async def list_mail_merge_batches(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    status_filter: str | None = None,
    stage_no: int | None = None,
    claimant_org_id: uuid.UUID | None = None,
    folder_id: uuid.UUID | None = None,
    limit: int = 25,
    offset: int = 0,
) -> MailMergeBatchListResponse:
    if principal.is_courier_vendor:
        raise ForbiddenError("Courier vendors cannot access mail-merge batches.")

    filters = []
    if status_filter:
        filters.append(MailMergeBatch.status == status_filter.strip().upper())
    if stage_no is not None:
        filters.append(MailMergeBatch.stage_no == stage_no)
    if folder_id is not None:
        filters.append(MailMergeBatch.folder_id == folder_id)
    if claimant_org_id is not None:
        filters.append(MailMergeBatch.claimant_org_id == claimant_org_id)
    if not principal.is_super_admin and principal.claimant_org_id is not None:
        filters.append(MailMergeBatch.claimant_org_id == principal.claimant_org_id)

    total = int(
        (await db.execute(select(func.count(MailMergeBatch.id)).where(*filters))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(MailMergeBatch)
                .where(*filters)
                .order_by(MailMergeBatch.created_at.desc())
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

    return MailMergeBatchListResponse(
        items=[_serialize_batch(r, jobs_by_id.get(r.job_id)) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_mail_merge_batch_detail(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> MailMergeBatchResponse:
    batch = await db.get(MailMergeBatch, batch_id)
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, principal)
    job = await db.get(BackgroundJob, batch.job_id) if batch.job_id else None
    return _serialize_batch(batch, job)


async def patch_mail_merge_batch(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    payload: MailMergeBatchPatchRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeBatchResponse:
    batch = (
        await db.execute(
            select(MailMergeBatch).where(MailMergeBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, actor)

    if batch.status in _EDIT_BLOCKED_STATES:
        raise ConflictError(f"Cannot edit batch while status is '{batch.status}'.")

    data = payload.model_dump(exclude_unset=True)
    if not data:
        job = await db.get(BackgroundJob, batch.job_id) if batch.job_id else None
        return _serialize_batch(batch, job)

    old_pdf_cfg = copy.deepcopy((batch.template_snapshot or {}).get("pdf") or {})
    template_changed = False
    mapping_changed = False

    if payload.template_id is not None and payload.template_id != batch.template_id:
        tpl = await db.get(NoticeTemplate, payload.template_id)
        if tpl is None or not tpl.is_active:
            raise NotFoundError("Selected active NoticeTemplate not found.", code="TEMPLATE_NOT_FOUND")
        if tpl.claimant_org_id is not None and tpl.claimant_org_id != batch.claimant_org_id:
            raise ValidationDomainError("Template belongs to a different organization.")
        batch.template_id = tpl.id
        batch.stage_no = tpl.stage_no
        batch.doc_type = tpl.doc_type
        base_cfg = copy.deepcopy(tpl.channel_configs or {})
        template_changed = True
    else:
        base_cfg = copy.deepcopy(batch.template_snapshot or {})

    if payload.template_overrides is not None:
        ov_dict = payload.template_overrides.model_dump(mode="json", exclude_none=True)
        new_snapshot = merge_template_snapshot(base_cfg, ov_dict)
    else:
        new_snapshot = base_cfg

    sec_issues = validate_channel_configs_security(new_snapshot)
    if sec_issues:
        raise ValidationDomainError("; ".join(sec_issues), code="UNSAFE_TEMPLATE_HTML")
    batch.template_snapshot = new_snapshot

    if payload.column_mapping is not None:
        clean_map = {
            canonicalize_key(k): v.strip()
            for k, v in payload.column_mapping.items()
            if canonicalize_key(k) and isinstance(v, str) and v.strip()
        }
        if clean_map != dict(batch.column_mapping or {}):
            batch.column_mapping = clean_map
            mapping_changed = True

    if payload.channels is not None:
        uniq = list(dict.fromkeys(payload.channels))
        batch.channels = [c.value for c in uniq]
        if NoticeChannel.COURIER in uniq:
            courier_in = payload.courier
            if courier_in is None:
                raise ValidationDomainError("courier config required when COURIER is selected.")
            batch.courier_config = await _validate_courier_config_async(
                db,
                {
                    "provider_type": courier_in.provider_type.value,
                    "vendor_id": str(courier_in.vendor_id) if courier_in.vendor_id else None,
                    "service_mode": courier_in.service_mode.value,
                },
            )
        else:
            batch.courier_config = None
    elif payload.courier is not None:
        batch.courier_config = await _validate_courier_config_async(
            db,
            {
                "provider_type": payload.courier.provider_type.value,
                "vendor_id": str(payload.courier.vendor_id) if payload.courier.vendor_id else None,
                "service_mode": payload.courier.service_mode.value,
            },
        )

    if payload.register_on_submit is not None:
        batch.register_on_submit = payload.register_on_submit
    if payload.require_test_before_submit is not None:
        batch.require_test_before_submit = payload.require_test_before_submit
    if payload.default_seat_of_arbitration is not None:
        batch.default_seat_of_arbitration = payload.default_seat_of_arbitration.strip()
    if payload.default_language is not None:
        batch.default_language = payload.default_language.strip()

    # Bump draft_revision to invalidate prior QA test gate
    batch.draft_revision = int(batch.draft_revision or 1) + 1
    new_pdf_cfg = (batch.template_snapshot or {}).get("pdf") or {}
    pdf_dirty = template_changed or mapping_changed or (old_pdf_cfg != new_pdf_cfg)
    if pdf_dirty:
        items = (
            (await db.execute(select(MailMergeItem).where(MailMergeItem.batch_id == batch.id)))
            .scalars()
            .all()
        )
        for it in items:
            it.pdf_rendered_revision = None

    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"MAIL_MERGE_STAGE:{batch.batch_code}:r{batch.draft_revision}:{task_id}",
        job_type="MAIL_MERGE_STAGE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="mail_merge_batch",
        entity_id=str(batch.id),
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()
    batch.job_id = job.id
    batch.status = MailMergeBatchStatus.STAGING_CASES.value
    batch.error_message = None

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_DRAFT_UPDATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "draft_revision": batch.draft_revision,
                "template_id": str(batch.template_id),
                "channels": batch.channels,
                "pdf_dirty": pdf_dirty,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(batch)
    await db.refresh(job)

    try:
        _enqueue_stage_task(batch.id, task_id)
    except Exception as exc:
        logger.exception(f"Failed to enqueue re-staging for {batch.batch_code}")
        batch.error_message = f"Queue dispatch error: {exc}"[:1000]
        await db.commit()

    return _serialize_batch(batch, job)


async def list_mail_merge_items(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
    item_status: str | None = None,
    dispatch_status: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> MailMergeItemListResponse:
    batch = await db.get(MailMergeBatch, batch_id)
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, principal)

    filters = [MailMergeItem.batch_id == batch_id]
    if item_status:
        filters.append(MailMergeItem.item_status == item_status.strip().upper())
    if dispatch_status:
        filters.append(MailMergeItem.dispatch_status == dispatch_status.strip().upper())
    if search and search.strip():
        pat = f"%{search.strip()}%"
        filters.append(
            or_(
                MailMergeItem.loan_id.ilike(pat),
                MailMergeItem.borrower_name.ilike(pat),
                MailMergeItem.recipient_email.ilike(pat),
                MailMergeItem.recipient_phone.ilike(pat),
            )
        )

    total = int(
        (await db.execute(select(func.count(MailMergeItem.id)).where(*filters))).scalar_one()
        or 0
    )
    items = (
        (
            await db.execute(
                select(MailMergeItem)
                .where(*filters)
                .order_by(MailMergeItem.row_number.asc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return MailMergeItemListResponse(
        items=[MailMergeItemResponse.model_validate(it) for it in items],
        total=total,
        limit=limit,
        offset=offset,
    )


async def patch_mail_merge_item(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: MailMergeItemPatchRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeItemResponse:
    batch = (
        await db.execute(
            select(MailMergeBatch).where(MailMergeBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, actor)
    if batch.status in _EDIT_BLOCKED_STATES:
        raise ConflictError(f"Cannot edit rows while batch is '{batch.status}'.")

    item = (
        await db.execute(
            select(MailMergeItem)
            .where(MailMergeItem.id == item_id, MailMergeItem.batch_id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if item is None:
        raise NotFoundError("Mail-merge item not found.", code="MAIL_MERGE_ITEM_NOT_FOUND")

    data = payload.model_dump(exclude_unset=True)
    if not data:
        return MailMergeItemResponse.model_validate(item)

    if payload.is_skipped is not None:
        item.is_skipped = payload.is_skipped
        if payload.is_skipped:
            item.item_status = MailMergeItemStatus.SKIPPED.value
            item.dispatch_status = MailMergeDispatchStatus.SKIPPED.value
        else:
            item.dispatch_status = MailMergeDispatchStatus.PENDING.value
            if item.item_status == MailMergeItemStatus.SKIPPED.value:
                item.item_status = MailMergeItemStatus.PENDING.value

    if payload.recipient_email is not None:
        item.recipient_email = str(payload.recipient_email).strip().lower()
    if payload.recipient_phone is not None:
        item.recipient_phone = payload.recipient_phone
    if payload.row_overrides is not None:
        merged_ov = dict(item.row_overrides or {})
        merged_ov.update(payload.row_overrides)
        item.row_overrides = merged_ov

    # Only mark this single item's PDF stale (avoids regenerating all other rows!)
    needs_restage = bool(
        {"recipient_email", "recipient_phone", "row_overrides"} & set(data.keys())
        or (payload.is_skipped is False and item.item_status == MailMergeItemStatus.PENDING.value)
    )
    if needs_restage:
        item.pdf_rendered_revision = None

    batch.draft_revision = int(batch.draft_revision or 1) + 1
    await db.flush()
    await _recompute_counts_async(db, batch)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_item",
            entity_id=str(item.id),
            action="MAIL_MERGE_ITEM_UPDATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "batch_id": str(batch.id),
                "is_skipped": item.is_skipped,
                "needs_restage": needs_restage,
            },
            ip_address=ip_address,
        ),
    )

    task_id: str | None = None
    if needs_restage:
        task_id = str(uuid.uuid4())
        job = BackgroundJob(
            celery_task_id=task_id,
            idempotency_key=f"MAIL_MERGE_STAGE:{batch.batch_code}:item:{item.row_number}:{task_id}",
            job_type="MAIL_MERGE_STAGE",
            queue_name=QueueName.IMPORTS.value,
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            triggered_by_id=actor.user_id,
            status=JobStatus.QUEUED.value,
        )
        db.add(job)
        await db.flush()
        batch.job_id = job.id
        batch.status = MailMergeBatchStatus.STAGING_CASES.value

    await db.commit()
    await db.refresh(item)
    if task_id is not None:
        try:
            _enqueue_stage_task(batch.id, task_id)
        except Exception as exc:
            logger.warning(f"Failed to enqueue restage after item edit: {exc}")
    return MailMergeItemResponse.model_validate(item)


async def get_item_pdf_preview_url(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    item_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> MailMergePdfPreviewResponse:
    batch = await db.get(MailMergeBatch, batch_id)
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, principal)

    item = (
        await db.execute(
            select(MailMergeItem).where(
                MailMergeItem.id == item_id, MailMergeItem.batch_id == batch_id
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise NotFoundError("Mail-merge item not found.", code="MAIL_MERGE_ITEM_NOT_FOUND")
    if not item.pdf_storage_public_id or not item.pdf_sha256:
        raise ConflictError("PDF has not been generated yet for this row.")

    configure_cloudinary()
    ttl = settings.CLOUDINARY_SIGNED_URL_TTL_SECONDS
    signed_url = generate_signed_url(
        public_id=item.pdf_storage_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        ttl_seconds=ttl,
        as_attachment=False,
    )
    return MailMergePdfPreviewResponse(
        item_id=item.id,
        batch_id=batch.id,
        loan_id=item.loan_id,
        sha256_hash=item.pdf_sha256,
        signed_url=signed_url,
        expires_in_seconds=ttl,
    )


async def send_mail_merge_test(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    payload: MailMergeTestRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeTestResponse:
    """Renders 1-3 sample rows and dispatches strictly to QA test_emails/test_phones."""
    batch = (
        await db.execute(
            select(MailMergeBatch).where(MailMergeBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, actor)
    if batch.status in _EDIT_BLOCKED_STATES:
        raise ConflictError(f"Cannot run QA test when batch status is '{batch.status}'.")

    if payload.sample_item_ids:
        items = (
            (
                await db.execute(
                    select(MailMergeItem)
                    .where(
                        MailMergeItem.batch_id == batch.id,
                        MailMergeItem.id.in_(payload.sample_item_ids),
                    )
                    .order_by(MailMergeItem.row_number.asc())
                )
            )
            .scalars()
            .all()
        )
        if not items:
            raise NotFoundError("No matching sample items found in this batch.")
    else:
        items = (
            (
                await db.execute(
                    select(MailMergeItem)
                    .where(
                        MailMergeItem.batch_id == batch.id,
                        MailMergeItem.is_skipped.is_(False),
                        MailMergeItem.item_status == MailMergeItemStatus.STAGED.value,
                    )
                    .order_by(MailMergeItem.row_number.asc())
                    .limit(payload.sample_count)
                )
            )
            .scalars()
            .all()
        )
        if not items:
            raise ConflictError("No STAGED items available yet for testing.")

    requested_channels = (
        [c.value for c in payload.channels] if payload.channels else list(batch.channels or [])
    )
    # Physical courier is never triggered in QA test mode
    test_channels = [c for c in requested_channels if c != NoticeChannel.COURIER.value]
    if not test_channels:
        raise ValidationDomainError("No testable digital channels selected (EMAIL/SMS/WHATSAPP).")

    snapshot = dict(batch.template_snapshot or {})
    pdf_enabled = _pdf_is_enabled(snapshot)
    results: list[dict[str, Any]] = []
    now = utcnow()
    tested_ids: list[uuid.UUID] = []

    for it in items:
        rendered = render_all_channels(
            snapshot,
            dict(it.resolved_vars or {}),
            strict_required=False,
        )
        pdf_bytes: bytes | None = None
        pdf_filename: str | None = None
        if pdf_enabled:
            if it.pdf_storage_public_id:
                try:
                    configure_cloudinary()
                    pdf_bytes = download_bytes_sync(
                        public_id=it.pdf_storage_public_id,
                        resource_type="raw",
                        delivery_type="authenticated",
                        timeout_seconds=30.0,
                    )
                except Exception as exc:
                    logger.warning(f"Falling back to in-memory test PDF render: {exc}")
            if pdf_bytes is None and rendered.pdf_body:
                pdf_bytes = render_notice_pdf_bytes(
                    header_title=rendered.pdf_header_title or batch.doc_type,
                    body_text=rendered.pdf_body,
                    footer_text=rendered.pdf_footer_text,
                    metadata={
                        "Batch": batch.batch_code,
                        "Loan ID": it.loan_id,
                        "Borrower": it.borrower_name,
                        "Stage": f"{batch.stage_no:02d}",
                    },
                    doc_ref=f"TEST/{batch.batch_code}/{it.loan_id or it.row_number}",
                    is_test=True,
                )
            pdf_filename = f"TEST_{batch.doc_type}_{sanitize_filename(it.loan_id or str(it.row_number))}.pdf"

        item_results: list[dict[str, Any]] = []
        if NoticeChannel.EMAIL.value in test_channels and payload.test_emails:
            res = channel_adapters.send_qa_test_email_sync(
                to_emails=[str(e) for e in payload.test_emails],
                subject=rendered.email_subject or f"{batch.doc_type} Preview",
                html_body=rendered.email_html or f"<p>{rendered.email_text or ''}</p>",
                text_body=rendered.email_text or "",
                batch_code=batch.batch_code,
                loan_id=it.loan_id,
                pdf_bytes=pdf_bytes,
                pdf_filename=pdf_filename,
            )
            item_results.append(
                {
                    "channel": res.channel,
                    "recipient": res.recipient,
                    "status": res.status,
                    "provider": res.provider,
                    "provider_ref": res.provider_ref,
                    "error": res.error_message,
                }
            )

        for qa_phone in payload.test_phones:
            if NoticeChannel.SMS.value in test_channels and rendered.sms_body:
                sms_cfg = snapshot.get("sms") or {}
                res = channel_adapters.send_sms_sync(
                    phone=qa_phone,
                    body=rendered.sms_body,
                    dlt_template_id=sms_cfg.get("dlt_template_id"),
                    dlt_header=sms_cfg.get("dlt_header"),
                    reference_id=f"TEST:{batch.batch_code}:{it.row_number}",
                    is_test=True,
                )
                item_results.append(
                    {
                        "channel": res.channel,
                        "recipient": res.recipient,
                        "status": res.status,
                        "provider": res.provider,
                        "provider_ref": res.provider_ref,
                        "error": res.error_message,
                    }
                )
            if NoticeChannel.WHATSAPP.value in test_channels and rendered.whatsapp_payload:
                res = channel_adapters.send_whatsapp_sync(
                    phone=qa_phone,
                    template_payload=rendered.whatsapp_payload,
                    body_fallback=rendered.whatsapp_body,
                    document_filename=pdf_filename,
                    reference_id=f"TEST:{batch.batch_code}:{it.row_number}",
                    is_test=True,
                )
                item_results.append(
                    {
                        "channel": res.channel,
                        "recipient": res.recipient,
                        "status": res.status,
                        "provider": res.provider,
                        "provider_ref": res.provider_ref,
                        "error": res.error_message,
                    }
                )

        it.test_count = int(it.test_count or 0) + 1
        it.last_tested_at = now
        tested_ids.append(it.id)
        results.append(
            {
                "item_id": str(it.id),
                "row_number": it.row_number,
                "loan_id": it.loan_id,
                "pdf_attached": pdf_bytes is not None,
                "deliveries": item_results,
            }
        )

    batch.last_tested_revision = batch.draft_revision
    batch.last_tested_at = now
    batch.last_test_summary = {
        "tested_at": now.isoformat(),
        "draft_revision": batch.draft_revision,
        "tested_item_count": len(tested_ids),
        "channels": test_channels,
        "results": results,
    }
    if batch.error_items_count == 0 and batch.valid_items_count > 0:
        batch.status = MailMergeBatchStatus.READY_TO_SUBMIT.value

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_TEST_SENT",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "draft_revision": batch.draft_revision,
                "tested_item_ids": [str(x) for x in tested_ids],
                "qa_emails": [str(e) for e in payload.test_emails],
                "qa_phones": list(payload.test_phones),
                "channels": test_channels,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    return MailMergeTestResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        draft_revision=batch.draft_revision,
        tested_item_ids=tested_ids,
        channels_tested=test_channels,
        results=results,
        status=MailMergeBatchStatus(batch.status),
    )


async def submit_mail_merge_batch(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    payload: MailMergeSubmitRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeSubmitResponse:
    batch = (
        await db.execute(
            select(MailMergeBatch).where(MailMergeBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, actor)

    if batch.status in _EDIT_BLOCKED_STATES:
        raise ConflictError(f"Batch cannot be submitted from status '{batch.status}'.")

    if NoticeChannel.COURIER.value in (batch.channels or []):
        if not actor.has_permission("courier:dispatch:assign"):
            raise ForbiddenError("Missing required permission: courier:dispatch:assign")
        await _validate_courier_config_async(db, batch.courier_config)

    if payload.bypass_test_gate and not actor.has_any_role(
        RoleCode.SUPER_ADMIN, RoleCode.ADMIN
    ):
        raise ForbiddenError("Only Admin or Super Admin can bypass the QA test gate.")

    if (
        batch.require_test_before_submit
        and not payload.bypass_test_gate
        and batch.last_tested_revision != batch.draft_revision
    ):
        raise ConflictError(
            "Run a QA test send for the current draft revision before submitting."
        )

    await _recompute_counts_async(db, batch)
    if batch.valid_items_count <= 0:
        raise ValidationDomainError("No valid STAGED items available to submit.")
    if batch.error_items_count > 0 and not payload.allow_partial:
        raise ConflictError(
            f"Batch has {batch.error_items_count} error item(s). Fix/skip them or set allow_partial=true."
        )

    if _pdf_is_enabled(batch.template_snapshot or {}):
        missing_pdf = (
            await db.execute(
                select(func.count(MailMergeItem.id)).where(
                    MailMergeItem.batch_id == batch.id,
                    MailMergeItem.is_skipped.is_(False),
                    MailMergeItem.item_status == MailMergeItemStatus.STAGED.value,
                    or_(
                        MailMergeItem.pdf_storage_public_id.is_(None),
                        MailMergeItem.pdf_rendered_revision.is_(None),
                    ),
                )
            )
        ).scalar_one()
        if int(missing_pdf or 0) > 0:
            raise ConflictError(
                f"{missing_pdf} item(s) are still awaiting ReportLab PDF generation. Wait and retry Submit."
            )

    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"MAIL_MERGE_SUBMIT:{batch.batch_code}:{task_id}",
        job_type="MAIL_MERGE_SUBMIT",
        queue_name=QueueName.EMAILS.value,
        entity_type="mail_merge_batch",
        entity_id=str(batch.id),
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
        total_count=batch.valid_items_count,
    )
    db.add(job)
    await db.flush()

    batch.status = MailMergeBatchStatus.SUBMITTING.value
    batch.submitted_by_id = actor.user_id
    batch.submitted_at = utcnow()
    batch.job_id = job.id
    batch.error_message = None

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_SUBMIT_QUEUED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            reason=payload.reason,
            new_value={
                "draft_revision": batch.draft_revision,
                "queued_items": batch.valid_items_count,
                "allow_partial": payload.allow_partial,
                "bypass_test_gate": payload.bypass_test_gate,
                "channels": batch.channels,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()

    # Strict commit-before-dispatch
    try:
        celery_app.send_task(
            "notices.submit_mail_merge_batch",
            kwargs={"batch_id": str(batch.id)},
            queue=QueueName.EMAILS.value,
            task_id=task_id,
        )
    except Exception as exc:
        logger.exception(f"Failed to enqueue submit for {batch.batch_code}")
        batch.error_message = f"Queue dispatch error: {exc}"[:1000]
        await db.commit()

    return MailMergeSubmitResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=MailMergeBatchStatus(batch.status),
        queued_items=batch.valid_items_count,
        job_id=job.id,
        celery_task_id=task_id,
    )


async def retry_failed_mail_merge_items(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeSubmitResponse:
    """Re-queues items that failed prior to Notice creation OR have FAILED NoticeDelivery rows."""
    batch = (
        await db.execute(
            select(MailMergeBatch).where(MailMergeBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, actor)
    if batch.status not in (
        MailMergeBatchStatus.PARTIAL.value,
        MailMergeBatchStatus.FAILED.value,
    ):
        raise ConflictError("Only PARTIAL or FAILED batches can retry failed items.")

    items = (
        (await db.execute(select(MailMergeItem).where(MailMergeItem.batch_id == batch.id)))
        .scalars()
        .all()
    )
    notice_ids = [it.notice_id for it in items if it.notice_id is not None]
    requeued_notices: list[tuple[str, list[str]]] = []
    if notice_ids:
        failed_deliveries = (
            (
                await db.execute(
                    select(NoticeDelivery).where(
                        NoticeDelivery.notice_id.in_(notice_ids),
                        NoticeDelivery.status == NoticeDeliveryStatus.FAILED,
                        NoticeDelivery.channel != NoticeChannel.COURIER,
                    )
                )
            )
            .scalars()
            .all()
        )
        channels_by_notice: dict[uuid.UUID, list[str]] = {}
        for d in failed_deliveries:
            d.status = NoticeDeliveryStatus.QUEUED
            d.error_message = None
            channels_by_notice.setdefault(d.notice_id, []).append(d.channel.value)
        for nid, chs in channels_by_notice.items():
            requeued_notices.append((str(nid), list(dict.fromkeys(chs))))

    items_to_resubmit = 0
    for it in items:
        if (
            not it.is_skipped
            and it.item_status == MailMergeItemStatus.STAGED.value
            and it.dispatch_status == MailMergeDispatchStatus.FAILED.value
            and it.notice_id is None
        ):
            it.dispatch_status = MailMergeDispatchStatus.PENDING.value
            items_to_resubmit += 1

    total_retry = len(requeued_notices) + items_to_resubmit
    if total_retry == 0:
        raise ConflictError("No failed deliveries or items found to retry.")

    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"MAIL_MERGE_RETRY:{batch.batch_code}:{task_id}",
        job_type="MAIL_MERGE_SUBMIT",
        queue_name=QueueName.EMAILS.value,
        entity_type="mail_merge_batch",
        entity_id=str(batch.id),
        triggered_by_id=actor.user_id,
        status=JobStatus.QUEUED.value,
        total_count=total_retry,
    )
    db.add(job)
    await db.flush()
    batch.job_id = job.id
    if items_to_resubmit > 0:
        batch.status = MailMergeBatchStatus.SUBMITTING.value

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_RETRY_QUEUED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "requeued_notices": len(requeued_notices),
                "items_to_resubmit": items_to_resubmit,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()

    # Commit-before-dispatch with gentle stagger
    for idx, (nid_str, chs) in enumerate(requeued_notices):
        try:
            celery_app.send_task(
                "notices.dispatch_multi_channel",
                kwargs={"notice_id": nid_str, "channels": chs},
                queue=QueueName.EMAILS.value,
                countdown=idx // 5,
            )
        except Exception:
            logger.exception(f"Failed retry enqueue for notice {nid_str}")

    if items_to_resubmit > 0:
        celery_app.send_task(
            "notices.submit_mail_merge_batch",
            kwargs={"batch_id": str(batch.id)},
            queue=QueueName.EMAILS.value,
            task_id=task_id,
        )

    return MailMergeSubmitResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=MailMergeBatchStatus(batch.status),
        queued_items=total_retry,
        job_id=job.id,
        celery_task_id=task_id,
    )


async def cancel_mail_merge_batch(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    reason: str,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> MailMergeCancelResponse:
    """Cancels an unsubmitted batch and soft-deletes its DRAFT cases to free Loan IDs."""
    batch = (
        await db.execute(
            select(MailMergeBatch).where(MailMergeBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, actor)
    if batch.status in _LOCKED_BATCH_STATES:
        raise ConflictError(f"Cannot cancel batch once status is '{batch.status}'.")

    clean_reason = reason.strip()
    now = utcnow()
    items = (
        (await db.execute(select(MailMergeItem).where(MailMergeItem.batch_id == batch.id)))
        .scalars()
        .all()
    )
    case_ids = [it.case_id for it in items if it.case_id is not None]
    soft_deleted = 0
    if case_ids:
        cases = (
            (await db.execute(select(Case).where(Case.id.in_(case_ids)).with_for_update()))
            .scalars()
            .all()
        )
        for c in cases:
            if (
                c.status == CaseStatus.DRAFT.value
                and not c.is_deleted
                and c.current_stage == 0
            ):
                c.is_deleted = True
                c.deleted_at = now
                c.deleted_by_id = actor.user_id
                c.deleted_reason = f"Mail-merge batch {batch.batch_code} cancelled: {clean_reason}"
                soft_deleted += 1

    batch.status = MailMergeBatchStatus.CANCELLED.value
    batch.cancelled_at = now
    batch.cancelled_by_id = actor.user_id
    batch.cancel_reason = clean_reason

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="mail_merge_batch",
            entity_id=str(batch.id),
            action="MAIL_MERGE_BATCH_CANCELLED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            reason=clean_reason,
            new_value={"soft_deleted_draft_cases": soft_deleted},
            ip_address=ip_address,
        ),
    )
    await db.commit()
    return MailMergeCancelResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=MailMergeBatchStatus.CANCELLED,
        soft_deleted_draft_cases=soft_deleted,
        message=f"Batch cancelled. {soft_deleted} draft case(s) soft-deleted to release Loan IDs.",
    )


async def export_mail_merge_report_csv(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> tuple[str, bytes]:
    batch = await db.get(MailMergeBatch, batch_id)
    if batch is None:
        raise NotFoundError("Mail-merge batch not found.", code="MAIL_MERGE_BATCH_NOT_FOUND")
    _enforce_batch_access(batch, principal)

    items = (
        (
            await db.execute(
                select(MailMergeItem)
                .where(MailMergeItem.batch_id == batch_id)
                .order_by(MailMergeItem.row_number.asc())
            )
        )
        .scalars()
        .all()
    )
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(
        [
            "row_number",
            "loan_id",
            "borrower_name",
            "recipient_email",
            "recipient_phone",
            "case_id",
            "notice_id",
            "vault_document_id",
            "item_status",
            "dispatch_status",
            "is_skipped",
            "test_count",
            "pdf_sha256",
            "validation_errors",
            "warnings",
            "error_message",
        ]
    )
    for it in items:
        err_txt = "; ".join(
            f"{e.get('field', '')}: {e.get('message', '')}" for e in (it.validation_errors or [])
        )
        writer.writerow(
            [
                _csv_safe(it.row_number),
                _csv_safe(it.loan_id),
                _csv_safe(it.borrower_name),
                _csv_safe(it.recipient_email),
                _csv_safe(it.recipient_phone),
                _csv_safe(it.case_id),
                _csv_safe(it.notice_id),
                _csv_safe(it.vault_document_id),
                _csv_safe(it.item_status),
                _csv_safe(it.dispatch_status),
                _csv_safe("YES" if it.is_skipped else "NO"),
                _csv_safe(it.test_count),
                _csv_safe(it.pdf_sha256),
                _csv_safe(err_txt),
                _csv_safe("; ".join(it.warnings or [])),
                _csv_safe(it.error_message),
            ]
        )
    return f"mail_merge_report_{batch.batch_code}.csv", buf.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# Sync Celery Worker Helpers
# ---------------------------------------------------------------------------


def _ensure_respondent_user_sync(
    session: Session, *, loan_id: str, full_name: str, email: str | None, phone: str | None
) -> uuid.UUID | None:
    loan_upper = loan_id.strip().upper()
    existing = (
        session.execute(select(User).where(func.upper(User.loan_id) == loan_upper).limit(1))
        .scalar_one_or_none()
    )
    if existing is not None:
        return existing.id
    role = session.execute(select(Role).where(Role.code == RoleCode.RESPONDENT.value)).scalar_one_or_none()
    if role is None:
        return None
    safe_email = email.strip().lower() if email and email.strip() else None
    if (
        safe_email
        and session.execute(
            select(User.id).where(func.lower(User.email) == safe_email).limit(1)
        ).scalar_one_or_none()
    ):
        safe_email = None
    user = User(
        email=safe_email,
        phone=phone,
        full_name=full_name[:160],
        password_hash=None,
        loan_id=loan_upper,
        scope=RoleScope.CASE_PARTY.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=False,
    )
    session.add(user)
    session.flush()
    session.add(UserRole(user_id=user.id, role_id=role.id, assigned_by_id=None))
    return user.id


def _init_workflow_stage_01_sync(
    session: Session, *, case_id: uuid.UUID, actor_id: uuid.UUID, actor_staff_code: str | None
) -> None:
    try:
        from app.modules.workflow.models import (
            CaseStageState,
            CaseStageTransition,
            StageAction,
            StageStatus,
        )
    except ImportError:
        return
    if (
        session.execute(
            select(CaseStageState.id).where(CaseStageState.case_id == case_id).limit(1)
        ).scalar_one_or_none()
    ):
        return
    now = utcnow()
    for stage_no, code, sla_days in _STAGE_01_CATALOG:
        session.add(
            CaseStageState(
                case_id=case_id,
                stage_no=stage_no,
                milestone_code=code,
                status=StageStatus.IN_PROGRESS if stage_no == 1 else StageStatus.PENDING,
                sla_due_at=now + timedelta(days=sla_days),
                started_at=now if stage_no == 1 else None,
            )
        )
    session.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=None,
            to_stage=1,
            action=StageAction.START,
            actor_id=actor_id,
            actor_staff_code_snapshot=actor_staff_code,
            reason="Initialized automatically from submitted mail-merge batch.",
        )
    )


def _upsert_party_sync(
    session: Session,
    *,
    case_id: uuid.UUID,
    party_role: str,
    full_name: str,
    email: str | None,
    phone: str | None,
    address: str | None,
    is_primary: bool,
) -> None:
    existing = (
        session.execute(
            select(CaseParty).where(
                CaseParty.case_id == case_id,
                CaseParty.party_role == party_role,
                CaseParty.is_primary.is_(is_primary),
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        existing.full_name = full_name[:160]
        existing.email = email[:255] if email else None
        existing.phone = phone[:32] if phone else None
        existing.address = address
    else:
        session.add(
            CaseParty(
                case_id=case_id,
                party_role=party_role,
                full_name=full_name[:160],
                email=email[:255] if email else None,
                phone=phone[:32] if phone else None,
                address=address,
                is_primary=is_primary,
            )
        )


# ---------------------------------------------------------------------------
# Sync Celery Entrypoint 1: Stage Draft Cases In Place
# ---------------------------------------------------------------------------


def stage_mail_merge_draft_sync(
    *, batch_id: str, job_id: str | None = None
) -> dict[str, Any]:
    register_all_models()
    bid = uuid.UUID(str(batch_id))
    chain_pdf_task_id: str | None = None

    with get_sync_db() as session:
        batch = session.get(MailMergeBatch, bid)
        if batch is None:
            return {"status": "not_found", "batch_id": batch_id}
        if batch.status in _LOCKED_BATCH_STATES:
            return {"status": "skipped_locked_batch", "batch_id": batch_id}

        import_batch = session.get(CaseImportBatch, batch.import_batch_id)
        if import_batch is None:
            batch.status = MailMergeBatchStatus.FAILED.value
            batch.error_message = "Linked CaseImportBatch not found."
            session.commit()
            return {"status": "failed", "reason": batch.error_message}

        # One-step upload support: parse spreadsheet first if rows are missing
        import_rows = (
            session.execute(
                select(CaseImportRow)
                .where(CaseImportRow.batch_id == import_batch.id)
                .order_by(CaseImportRow.row_number.asc())
            )
            .scalars()
            .all()
        )
        if not import_rows and import_batch.storage_url:
            from app.modules.case_imports.service import run_parse_and_validate_sync

            session.commit()
            run_parse_and_validate_sync(batch_id=str(import_batch.id))
            session.expire_all()
            batch = session.get(MailMergeBatch, bid)
            import_batch = session.get(CaseImportBatch, batch.import_batch_id)
            import_rows = (
                session.execute(
                    select(CaseImportRow)
                    .where(CaseImportRow.batch_id == import_batch.id)
                    .order_by(CaseImportRow.row_number.asc())
                )
                .scalars()
                .all()
            )

        if not import_rows:
            batch.status = MailMergeBatchStatus.HAS_ISSUES.value
            batch.error_message = import_batch.error_summary or "Source Excel/CSV contains no rows."
            session.commit()
            return {"status": "has_issues", "reason": batch.error_message}

        template = session.get(NoticeTemplate, batch.template_id)
        org = session.get(ClientOrg, batch.claimant_org_id) if batch.claimant_org_id else None
        actor_user = session.get(User, batch.created_by_id) if batch.created_by_id else None
        actor_id = actor_user.id if actor_user else import_batch.uploaded_by_id
        actor_staff_code = actor_user.staff_code if actor_user else None

        existing_items_by_row = {
            it.import_row_id: it
            for it in session.execute(
                select(MailMergeItem).where(MailMergeItem.batch_id == batch.id)
            )
            .scalars()
            .all()
        }

        # Auto-fill missing column mappings when upload-and-create ran before parsing
        headers = list((import_rows[0].raw_data or {}).keys())
        auto_map = auto_map_columns(
            list(template.required_variables or []) if template else [],
            headers,
            template.variable_aliases if template else {},
        )
        effective_mapping = dict(auto_map)
        effective_mapping.update(dict(batch.column_mapping or {}))
        batch.column_mapping = effective_mapping

        snapshot = dict(batch.template_snapshot or {})
        batch_channels = list(batch.channels or [])
        extra_aliases = template.variable_aliases if template else {}
        req_vars = list(template.required_variables or []) if template else []
        today_str = now_ist().strftime("%d-%b-%Y")

        job = _lookup_job_sync(session, job_id or (str(batch.job_id) if batch.job_id else None))
        if job is not None:
            job.total_count = len(import_rows)
            job.processed_count = 0
            job.progress_pct = 5
            session.flush()

        seen_loans_in_batch: set[str] = set()
        staged_ok = 0
        err_cnt = 0

        for idx in range(0, len(import_rows), _CHUNK_SIZE):
            chunk = import_rows[idx : idx + _CHUNK_SIZE]
            for pos_offset, row in enumerate(chunk, start=1):
                item = existing_items_by_row.get(row.id)
                if item is None:
                    item = MailMergeItem(
                        batch_id=batch.id,
                        import_row_id=row.id,
                        row_number=row.row_number,
                    )
                    session.add(item)
                    session.flush()
                    existing_items_by_row[row.id] = item

                if item.is_skipped or row.validation_status == CaseImportRowStatus.SKIPPED.value:
                    item.is_skipped = True
                    item.item_status = MailMergeItemStatus.SKIPPED.value
                    item.dispatch_status = MailMergeDispatchStatus.SKIPPED.value
                    continue

                base_sys_ctx = {
                    "claimant_name": org.name if org else "Claimant",
                    "notice_date": today_str,
                    "stage_no": f"{batch.stage_no:02d}",
                    "portal_link": f"{settings.FRONTEND_URL.rstrip('/')}/portal",
                }
                if item.case_id is not None:
                    existing_case = session.get(Case, item.case_id)
                    if existing_case is not None and existing_case.case_no:
                        base_sys_ctx["case_no"] = existing_case.case_no
                    base_sys_ctx["portal_link"] = (
                        f"{settings.FRONTEND_URL.rstrip('/')}/portal/cases/{item.case_id}"
                    )

                ctx = resolve_row_variables(
                    raw_data=row.raw_data,
                    normalized_data=row.normalized_data,
                    column_mapping=effective_mapping,
                    row_overrides=item.row_overrides,
                    system_context=base_sys_ctx,
                    extra_aliases=extra_aliases,
                )

                loan_id_raw = str(ctx.get("loan_id") or "").strip().upper()
                borrower_name = str(ctx.get("borrower_name") or "").strip()
                email_val = str(
                    item.row_overrides.get("recipient_email")
                    if item.row_overrides and item.row_overrides.get("recipient_email")
                    else (item.recipient_email or ctx.get("borrower_email") or "")
                ).strip().lower() or None
                phone_raw = (
                    item.row_overrides.get("recipient_phone")
                    if item.row_overrides and item.row_overrides.get("recipient_phone")
                    else (item.recipient_phone or ctx.get("borrower_phone"))
                )
                phone_val = _normalize_phone_e164(phone_raw)
                addr_val = str(ctx.get("borrower_address") or "").strip() or None

                row_errors: list[dict[str, str]] = []
                if not loan_id_raw:
                    row_errors.append({"field": "loan_id", "message": "Loan ID is required."})
                elif loan_id_raw in seen_loans_in_batch:
                    row_errors.append(
                        {"field": "loan_id", "message": f"Duplicate Loan ID '{loan_id_raw}' inside this batch."}
                    )
                else:
                    seen_loans_in_batch.add(loan_id_raw)

                if len(borrower_name) < 2:
                    row_errors.append({"field": "borrower_name", "message": "Borrower name is required."})

                if NoticeChannel.EMAIL.value in batch_channels:
                    if not email_val or not _EMAIL_RE.match(email_val):
                        row_errors.append(
                            {"field": "recipient_email", "message": "Valid email required for EMAIL channel."}
                        )
                if (
                    NoticeChannel.SMS.value in batch_channels
                    or NoticeChannel.WHATSAPP.value in batch_channels
                ):
                    if not phone_val:
                        row_errors.append(
                            {"field": "recipient_phone", "message": "Valid 10-15 digit phone required for SMS/WHATSAPP."}
                        )

                # Filter template snapshot to active channels (keep pdf if enabled)
                active_cfg: dict[str, Any] = {}
                if NoticeChannel.EMAIL.value in batch_channels and snapshot.get("email"):
                    active_cfg["email"] = snapshot["email"]
                if snapshot.get("pdf") and _pdf_is_enabled(snapshot):
                    active_cfg["pdf"] = snapshot["pdf"]
                if NoticeChannel.SMS.value in batch_channels and snapshot.get("sms"):
                    active_cfg["sms"] = snapshot["sms"]
                if NoticeChannel.WHATSAPP.value in batch_channels and snapshot.get("whatsapp"):
                    active_cfg["whatsapp"] = snapshot["whatsapp"]

                ctx["loan_id"] = loan_id_raw
                ctx["borrower_name"] = borrower_name
                if email_val:
                    ctx["borrower_email"] = email_val
                if phone_val:
                    ctx["borrower_phone"] = phone_val
                if addr_val:
                    ctx["borrower_address"] = addr_val

                # Check required variables scoped to the channels actually selected
                rendered = render_all_channels(
                    active_cfg,
                    ctx,
                    required_variables=None,
                    extra_aliases=extra_aliases,
                    strict_required=True,
                )
                row_errors.extend(rendered.errors)

                item.loan_id = loan_id_raw[:100] or None
                item.borrower_name = borrower_name[:160] or None
                item.recipient_email = email_val[:255] if email_val else None
                item.recipient_phone = phone_val[:32] if phone_val else None
                item.resolved_vars = ctx
                item.rendered_subject = rendered.email_subject
                item.rendered_email_body = rendered.email_html
                item.rendered_sms_body = rendered.sms_body
                item.rendered_whatsapp_params = rendered.whatsapp_payload
                item.warnings = rendered.warnings

                if row_errors:
                    item.item_status = MailMergeItemStatus.ERROR.value
                    item.validation_errors = row_errors
                    item.error_message = "; ".join(
                        f"{e['field']}: {e['message']}" for e in row_errors[:4]
                    )[:1000]
                    err_cnt += 1
                    continue

                # Upsert DRAFT Case in place (respects uq_cases_loan_id_active!)
                try:
                    with session.begin_nested():
                        claimant_name = str(ctx.get("claimant_name") or (org.name if org else "Claimant"))
                        title = str(ctx.get("title") or f"{claimant_name} vs. {borrower_name}")[:240]
                        dispute_category = str(ctx.get("dispute_category") or "Arbitration")[:80]
                        claim_amount = _parse_optional_decimal(ctx.get("claim_amount"))
                        interest_rate = _parse_optional_decimal(ctx.get("interest_rate"))
                        if interest_rate is not None and interest_rate > Decimal("100"):
                            interest_rate = None
                        agreement_date = _parse_optional_date(ctx.get("agreement_date"))
                        default_date = _parse_optional_date(ctx.get("default_date"))
                        currency = str(ctx.get("currency") or "INR").upper()[:3]

                        # Detect global loan_id collision with another non-deleted active case
                        active_hit = (
                            session.execute(
                                select(Case).where(
                                    func.upper(Case.loan_id) == loan_id_raw,
                                    Case.is_deleted.is_(False),
                                    Case.status.notin_(
                                        [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                                    ),
                                )
                            )
                            .scalars()
                            .first()
                        )
                        if active_hit is not None and active_hit.id != item.case_id:
                            raise ValueError(
                                f"An active case ({active_hit.case_no or active_hit.status}) "
                                f"already exists for Loan ID '{loan_id_raw}'."
                            )

                        case_obj = session.get(Case, item.case_id) if item.case_id else None
                        if case_obj is not None and not case_obj.is_deleted:
                            if case_obj.status != CaseStatus.DRAFT.value:
                                raise ValueError(
                                    f"Linked case is already '{case_obj.status}' and cannot be re-drafted."
                                )
                            case_obj.loan_id = loan_id_raw
                            case_obj.title = title
                            case_obj.dispute_category = dispute_category
                            case_obj.claim_amount = claim_amount
                            case_obj.interest_rate = interest_rate
                            case_obj.currency = currency
                            case_obj.agreement_date = agreement_date
                            case_obj.default_date = default_date
                            case_obj.seat_of_arbitration = batch.default_seat_of_arbitration
                            case_obj.language = batch.default_language
                            case_obj.description = str(ctx.get("description")) if ctx.get("description") else None
                        else:
                            case_obj = Case(
                                case_no=None,
                                loan_id=loan_id_raw,
                                claimant_org_id=batch.claimant_org_id,
                                created_by_id=actor_id,
                                import_batch_id=import_batch.id,
                                bulk_folder_id=batch.folder_id,
                                title=title,
                                dispute_category=dispute_category,
                                claim_amount=claim_amount,
                                interest_rate=interest_rate,
                                currency=currency,
                                agreement_date=agreement_date,
                                default_date=default_date,
                                seat_of_arbitration=batch.default_seat_of_arbitration,
                                language=batch.default_language,
                                description=str(ctx.get("description")) if ctx.get("description") else None,
                                status=CaseStatus.DRAFT.value,
                                current_stage=0,
                                is_deleted=False,
                            )
                            session.add(case_obj)
                            session.flush()
                            session.add(
                                CaseStatusHistory(
                                    case_id=case_obj.id,
                                    from_status=None,
                                    to_status=CaseStatus.DRAFT.value,
                                    changed_by_id=actor_id,
                                    actor_staff_code_snapshot=actor_staff_code,
                                    reason=f"Staged DRAFT from mail-merge batch {batch.batch_code}",
                                )
                            )

                        _upsert_party_sync(
                            session,
                            case_id=case_obj.id,
                            party_role=PartyRole.CLAIMANT.value,
                            full_name=claimant_name,
                            email=str(ctx.get("claimant_email")).lower() if ctx.get("claimant_email") else None,
                            phone=_normalize_phone_e164(ctx.get("claimant_phone")),
                            address=None,
                            is_primary=True,
                        )
                        _upsert_party_sync(
                            session,
                            case_id=case_obj.id,
                            party_role=PartyRole.RESPONDENT.value,
                            full_name=borrower_name,
                            email=email_val,
                            phone=phone_val,
                            address=addr_val,
                            is_primary=True,
                        )
                        if ctx.get("co_borrower_1_name"):
                            _upsert_party_sync(
                                session,
                                case_id=case_obj.id,
                                party_role=PartyRole.CO_BORROWER.value,
                                full_name=str(ctx["co_borrower_1_name"]),
                                email=str(ctx.get("co_borrower_1_email")).lower()
                                if ctx.get("co_borrower_1_email")
                                else None,
                                phone=_normalize_phone_e164(ctx.get("co_borrower_1_phone")),
                                address=None,
                                is_primary=False,
                            )

                        # Update case portal link context cleanly
                        if "portal_link" in ctx and "/portal" in str(ctx["portal_link"]):
                            ctx["portal_link"] = (
                                f"{settings.FRONTEND_URL.rstrip('/')}/portal/cases/{case_obj.id}"
                            )
                            item.resolved_vars = ctx

                        item.case_id = case_obj.id
                        item.item_status = MailMergeItemStatus.STAGED.value
                        item.validation_errors = []
                        item.error_message = None
                        staged_ok += 1
                except Exception as exc:
                    item.item_status = MailMergeItemStatus.ERROR.value
                    item.validation_errors = [{"field": "case_staging", "message": str(exc)[:300]}]
                    item.error_message = str(exc)[:1000]
                    err_cnt += 1

                if job is not None and (idx + pos_offset) % 10 == 0:
                    job.processed_count = idx + pos_offset
                    job.progress_pct = min(90, 5 + int(85 * (idx + pos_offset) / max(1, len(import_rows))))

        session.flush()
        _recompute_counts_sync(session, batch)

        # Chain ReportLab PDF generation when template snapshot enables PDFs
        need_pdfs = _pdf_is_enabled(snapshot) and staged_ok > 0
        if need_pdfs:
            pdf_task_id = str(uuid.uuid4())
            pdf_job = BackgroundJob(
                celery_task_id=pdf_task_id,
                idempotency_key=f"MAIL_MERGE_PDF:{batch.batch_code}:r{batch.draft_revision}:{pdf_task_id}",
                job_type="MAIL_MERGE_PDF_GEN",
                queue_name=QueueName.DOCUMENTS.value,
                entity_type="mail_merge_batch",
                entity_id=str(batch.id),
                triggered_by_id=actor_id,
                status=JobStatus.QUEUED.value,
                total_count=staged_ok,
            )
            session.add(pdf_job)
            session.flush()
            batch.job_id = pdf_job.id
            chain_pdf_task_id = pdf_task_id

        summary = {
            "status": batch.status,
            "batch_id": str(batch.id),
            "batch_code": batch.batch_code,
            "draft_revision": batch.draft_revision,
            "staged_cases": staged_ok,
            "error_items": err_cnt,
            "chained_pdf_job": bool(chain_pdf_task_id),
        }
        if job is not None:
            job.processed_count = len(import_rows)
            job.success_count = staged_ok
            job.failed_count = err_cnt
            job.progress_pct = 100
            job.result_summary = summary

        session.commit()

    if chain_pdf_task_id is not None:
        try:
            _enqueue_pdf_task(bid, chain_pdf_task_id)
        except Exception:
            logger.exception(f"Failed to chain PDF generation for batch {batch_id}")

    return summary


# ---------------------------------------------------------------------------
# Sync Celery Entrypoint 2: Generate ReportLab PDFs for Staged Items
# ---------------------------------------------------------------------------


def generate_mail_merge_pdfs_sync(
    *, batch_id: str, job_id: str | None = None
) -> dict[str, Any]:
    register_all_models()
    bid = uuid.UUID(str(batch_id))

    with get_sync_db() as session:
        batch = session.get(MailMergeBatch, bid)
        if batch is None:
            return {"status": "not_found", "batch_id": batch_id}
        if batch.status in _LOCKED_BATCH_STATES:
            return {"status": "skipped_locked_batch", "batch_id": batch_id}

        snapshot = dict(batch.template_snapshot or {})
        if not _pdf_is_enabled(snapshot):
            return {"status": "pdf_disabled", "batch_id": batch_id}

        items = (
            session.execute(
                select(MailMergeItem)
                .where(
                    MailMergeItem.batch_id == batch.id,
                    MailMergeItem.is_skipped.is_(False),
                    MailMergeItem.item_status == MailMergeItemStatus.STAGED.value,
                    or_(
                        MailMergeItem.pdf_rendered_revision.is_(None),
                        MailMergeItem.pdf_storage_public_id.is_(None),
                    ),
                )
                .order_by(MailMergeItem.row_number.asc())
            )
            .scalars()
            .all()
        )
        job = _lookup_job_sync(session, job_id or (str(batch.job_id) if batch.job_id else None))
        if job is not None:
            job.total_count = len(items)
            job.processed_count = 0
            job.progress_pct = 5
            session.flush()

        generated = 0
        failed = 0
        old_assets_to_delete: list[str] = []

        for idx, it in enumerate(items, start=1):
            try:
                rendered = render_all_channels(
                    {"pdf": snapshot["pdf"]},
                    dict(it.resolved_vars or {}),
                    strict_required=False,
                )
                if not rendered.pdf_body:
                    raise ValueError("Rendered PDF body is empty.")

                old_pub_id = (
                    it.pdf_storage_public_id
                    if it.vault_document_id is None and it.pdf_storage_public_id
                    else None
                )
                asset = generate_and_upload_notice_pdf_sync(
                    batch_code=batch.batch_code,
                    loan_id=it.loan_id,
                    stage_no=batch.stage_no,
                    doc_type=batch.doc_type,
                    header_title=rendered.pdf_header_title or batch.doc_type,
                    body_text=rendered.pdf_body,
                    footer_text=rendered.pdf_footer_text,
                    metadata={
                        "Batch": batch.batch_code,
                        "Loan ID": it.loan_id,
                        "Borrower": it.borrower_name,
                        "Stage": f"{batch.stage_no:02d}",
                    },
                    doc_ref=f"{batch.batch_code}/{it.loan_id or it.row_number}",
                    is_test=False,
                )
                it.pdf_storage_public_id = asset.public_id
                it.pdf_secure_url = asset.secure_url
                it.pdf_sha256 = asset.sha256_hash
                it.pdf_bytes = asset.bytes_size
                it.pdf_rendered_revision = batch.draft_revision
                if old_pub_id and old_pub_id != asset.public_id:
                    old_assets_to_delete.append(old_pub_id)
                generated += 1
            except Exception as exc:
                logger.exception(f"PDF generation failed for batch {batch.batch_code} row {it.row_number}")
                it.error_message = f"PDF generation failed: {exc}"[:1000]
                failed += 1

            if job is not None and (idx % 5 == 0 or idx == len(items)):
                job.processed_count = idx
                job.success_count = generated
                job.failed_count = failed
                job.progress_pct = min(98, 5 + int(93 * idx / max(1, len(items))))

        summary = {
            "status": "partial" if failed else "completed",
            "batch_id": str(batch.id),
            "generated_pdfs": generated,
            "failed_pdfs": failed,
        }
        if job is not None:
            job.processed_count = len(items)
            job.success_count = generated
            job.failed_count = failed
            job.progress_pct = 100
            job.result_summary = summary

        session.commit()

    if old_assets_to_delete:
        configure_cloudinary()
        for pub_id in old_assets_to_delete:
            delete_asset_sync(pub_id, resource_type="raw", delivery_type="authenticated")

    return summary


# ---------------------------------------------------------------------------
# Sync Celery Entrypoint 3: Submit Batch (Register Cases + Promote PDFs + Dispatch)
# ---------------------------------------------------------------------------


def submit_mail_merge_batch_sync(
    *, batch_id: str, job_id: str | None = None
) -> dict[str, Any]:
    register_all_models()
    bid = uuid.UUID(str(batch_id))
    notices_to_enqueue: list[tuple[str, list[str]]] = []

    with get_sync_db() as session:
        batch = session.get(MailMergeBatch, bid)
        if batch is None:
            return {"status": "not_found", "batch_id": batch_id}
        if batch.status == MailMergeBatchStatus.COMPLETED.value:
            return {
                "status": "already_completed",
                "batch_id": batch_id,
                "dispatched_count": batch.dispatched_count,
            }

        template = session.get(NoticeTemplate, batch.template_id)
        template_code = (
            template.template_code if template else f"STAGE_{batch.stage_no:02d}_NOTICE"
        )[:64]
        org = session.get(ClientOrg, batch.claimant_org_id) if batch.claimant_org_id else None
        actor_user = session.get(User, batch.submitted_by_id) if batch.submitted_by_id else None
        actor_id = actor_user.id if actor_user else batch.created_by_id
        actor_staff_code = actor_user.staff_code if actor_user else None

        batch_channels = [NoticeChannel(c) for c in (batch.channels or [])]
        digital_channels = [c for c in batch_channels if c != NoticeChannel.COURIER]
        use_courier = NoticeChannel.COURIER in batch_channels
        vendor: CourierVendor | None = None
        if use_courier:
            cfg = batch.courier_config or {}
            vendor_raw = cfg.get("vendor_id")
            if vendor_raw:
                vendor = session.get(CourierVendor, uuid.UUID(str(vendor_raw)))
            if vendor is None or vendor.status != VendorStatus.ACTIVE.value:
                batch.status = MailMergeBatchStatus.FAILED.value
                batch.error_message = "Configured courier vendor is missing or no longer ACTIVE."
                session.commit()
                return {"status": "failed", "reason": batch.error_message}

        # Auto-create BulkCaseFolder for org if missing when registering cases
        folder: BulkCaseFolder | None = (
            session.get(BulkCaseFolder, batch.folder_id) if batch.folder_id else None
        )
        if batch.register_on_submit and folder is None and org is not None and actor_id is not None:
            folder = BulkCaseFolder(
                folder_code=next_folder_code_sync(session),
                name=f"{org.name} — {batch.batch_code}"[:200],
                client_org_id=org.id,
                created_by_id=actor_id,
                status=BulkFolderStatus.OPEN.value,
            )
            session.add(folder)
            session.flush()
            batch.folder_id = folder.id

        items = (
            session.execute(
                select(MailMergeItem)
                .where(MailMergeItem.batch_id == batch.id)
                .order_by(MailMergeItem.row_number.asc())
            )
            .scalars()
            .all()
        )
        eligible = [
            it
            for it in items
            if not it.is_skipped
            and it.item_status == MailMergeItemStatus.STAGED.value
            and it.dispatch_status != MailMergeDispatchStatus.DISPATCHED.value
        ]
        for it in items:
            if it.is_skipped or it.item_status != MailMergeItemStatus.STAGED.value:
                it.dispatch_status = MailMergeDispatchStatus.SKIPPED.value

        job = _lookup_job_sync(session, job_id or (str(batch.job_id) if batch.job_id else None))
        if job is not None:
            job.total_count = len(eligible)
            job.processed_count = 0
            job.progress_pct = 5
            session.flush()

        yr = current_year_ist()
        now = utcnow()
        dispatched = int(batch.dispatched_count or 0)
        failed = 0
        serial_prefix = ((org.serial_prefix or org.code).upper()) if org else None

        for idx, it in enumerate(eligible, start=1):
            try:
                created_notice_id: uuid.UUID | None = None
                created_digital_vals: list[str] = []

                with session.begin_nested():
                    if it.case_id is None:
                        raise ValueError("Missing staged case_id.")
                    case = session.get(Case, it.case_id)
                    if case is None or case.is_deleted:
                        raise ValueError("Staged case no longer exists or was deleted.")

                    if folder is not None and case.bulk_folder_id is None:
                        case.bulk_folder_id = folder.id

                    # 1. Register DRAFT case -> REGISTERED (assign sequential IIDRC-YYYY-XXXX)
                    if batch.register_on_submit and case.status == CaseStatus.DRAFT.value:
                        if not case.case_no:
                            case.case_no = next_case_number_sync(session, yr)
                        if not case.client_serial_no and serial_prefix:
                            sseq = next_sequence_value_sync(
                                session, f"CLIENT_SERIAL:{serial_prefix}:{yr}"
                            )
                            case.client_serial_no = f"{serial_prefix}-{yr}-{sseq:04d}"
                        case.status = CaseStatus.REGISTERED.value
                        case.current_stage = 1
                        case.registered_at = now
                        session.add(
                            CaseStatusHistory(
                                case_id=case.id,
                                from_status=CaseStatus.DRAFT.value,
                                to_status=CaseStatus.REGISTERED.value,
                                changed_by_id=actor_id,
                                actor_staff_code_snapshot=actor_staff_code,
                                reason=f"Registered via mail-merge submit ({batch.batch_code})",
                            )
                        )
                        if actor_id is not None:
                            _init_workflow_stage_01_sync(
                                session,
                                case_id=case.id,
                                actor_id=actor_id,
                                actor_staff_code=actor_staff_code,
                            )

                        resp_user_id = _ensure_respondent_user_sync(
                            session,
                            loan_id=case.loan_id or it.loan_id or str(case.id),
                            full_name=it.borrower_name or "Borrower",
                            email=it.recipient_email,
                            phone=it.recipient_phone,
                        )
                        if resp_user_id is not None:
                            resp_party = (
                                session.execute(
                                    select(CaseParty).where(
                                        CaseParty.case_id == case.id,
                                        CaseParty.party_role == PartyRole.RESPONDENT.value,
                                        CaseParty.is_primary.is_(True),
                                    )
                                )
                                .scalars()
                                .first()
                            )
                            if resp_party is not None and resp_party.user_id is None:
                                resp_party.user_id = resp_user_id

                        imp_row = session.get(CaseImportRow, it.import_row_id)
                        if imp_row is not None and imp_row.created_case_id is None:
                            imp_row.created_case_id = case.id
                            imp_row.validation_status = CaseImportRowStatus.IMPORTED.value

                    # 2. Check VaultLock before promotion
                    has_lock = (
                        session.execute(select(VaultLock.id).where(VaultLock.case_id == case.id))
                        .scalar_one_or_none()
                    )
                    if has_lock is not None:
                        raise ValueError("Case Vault is permanently locked.")

                    # 3. Promote generated ReportLab PDF into Case Vault (zero re-upload)
                    vault_doc_id = it.vault_document_id
                    if it.pdf_storage_public_id and vault_doc_id is None:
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
                        safe_ref = sanitize_filename(case.loan_id or case.case_no or str(case.id))
                        doc = CaseDocument(
                            case_id=case.id,
                            stage_no=batch.stage_no,
                            doc_type=batch.doc_type,
                            visibility=DocumentVisibility.SHARED_WITH_PARTIES,
                            version_no=version_no,
                            original_filename=f"{batch.doc_type}_{safe_ref}_S{batch.stage_no:02d}_v{version_no}.pdf"[:255],
                            mime_type="application/pdf",
                            file_size_bytes=int(it.pdf_bytes or 0),
                            cloudinary_public_id=it.pdf_storage_public_id,
                            secure_url=it.pdf_secure_url or "",
                            sha256_hash=it.pdf_sha256 or "",
                            uploaded_by_id=actor_id,
                            is_locked=False,
                        )
                        session.add(doc)
                        session.flush()
                        vault_doc_id = doc.id
                        it.vault_document_id = vault_doc_id

                    # 4. Re-render with assigned case_no so final Notice has real docket ID
                    ctx = dict(it.resolved_vars or {})
                    if case.case_no:
                        ctx["case_no"] = case.case_no
                    ctx["portal_link"] = f"{settings.FRONTEND_URL.rstrip('/')}/portal/cases/{case.id}"
                    final_rendered = render_all_channels(
                        dict(batch.template_snapshot or {}),
                        ctx,
                        strict_required=False,
                    )

                    # 5. Strictly route targets by channel
                    channel_targets: list[tuple[NoticeChannel, str]] = []
                    for ch in digital_channels:
                        if ch == NoticeChannel.EMAIL and it.recipient_email:
                            channel_targets.append((ch, it.recipient_email))
                        elif ch in (NoticeChannel.SMS, NoticeChannel.WHATSAPP) and it.recipient_phone:
                            channel_targets.append((ch, it.recipient_phone))

                    if not channel_targets and not (use_courier and vendor is not None):
                        raise ValueError("No valid recipients matched selected channels.")

                    active_channel_names = list(dict.fromkeys(ch.value for ch, _ in channel_targets))
                    if use_courier and vendor is not None:
                        active_channel_names.append(NoticeChannel.COURIER.value)

                    subject_final = (
                        final_rendered.email_subject
                        or it.rendered_subject
                        or f"{batch.doc_type} Notice"
                    )[:255]
                    body_final = (
                        final_rendered.email_text
                        or final_rendered.sms_body
                        or it.rendered_sms_body
                        or "Official IIDRC notice issued."
                    )

                    notice = Notice(
                        case_id=case.id,
                        stage_no=batch.stage_no,
                        template_code=template_code,
                        subject_header=subject_final,
                        body_preview=body_final,
                        channels=active_channel_names,
                        vault_document_id=vault_doc_id,
                        sent_by_id=actor_id,
                    )
                    session.add(notice)
                    session.flush()

                    for ch, addr in channel_targets:
                        session.add(
                            NoticeDelivery(
                                notice_id=notice.id,
                                channel=ch,
                                recipient_address=addr[:255],
                                status=NoticeDeliveryStatus.QUEUED,
                            )
                        )
                        if ch.value not in created_digital_vals:
                            created_digital_vals.append(ch.value)

                    if use_courier and vendor is not None:
                        cfg = batch.courier_config or {}
                        ref_no = str(case.case_no or case.id)[:64]
                        session.add(
                            NoticeDelivery(
                                notice_id=notice.id,
                                channel=NoticeChannel.COURIER,
                                recipient_address=f"{vendor.vendor_code}:{ref_no}"[:255],
                                status=NoticeDeliveryStatus.QUEUED,
                            )
                        )
                        resp_party = (
                            session.execute(
                                select(CaseParty).where(
                                    CaseParty.case_id == case.id,
                                    CaseParty.party_role == PartyRole.RESPONDENT.value,
                                    CaseParty.is_primary.is_(True),
                                )
                            )
                            .scalars()
                            .first()
                        )
                        disp = CourierDispatch(
                            notice_id=notice.id,
                            case_id=case.id,
                            stage_no=batch.stage_no,
                            vendor_id=vendor.id,
                            provider_type=str(cfg.get("provider_type", "MANUAL_VENDOR")),
                            service_mode=str(cfg.get("service_mode", "PRIVATE")),
                            reference_number=ref_no,
                            loan_id_snapshot=case.loan_id,
                            notice_doc_id=vault_doc_id,
                            recipient_name_snapshot=(it.borrower_name or f"Borrower ({ref_no})")[:160],
                            recipient_phone_snapshot=it.recipient_phone[:32] if it.recipient_phone else None,
                            recipient_address_snapshot=_extract_address_dict(
                                resp_party.address if resp_party else None
                            ),
                            status=CourierDispatchStatus.ASSIGNED.value,
                            assigned_by_id=actor_id,
                        )
                        session.add(disp)
                        session.flush()
                        session.add(
                            CourierTrackingEvent(
                                dispatch_id=disp.id,
                                status=CourierDispatchStatus.ASSIGNED.value,
                                remarks=f"Mail-merge batch {batch.batch_code} assigned to {vendor.vendor_code}.",
                                recorded_by_id=actor_id,
                            )
                        )

                    it.rendered_subject = subject_final
                    it.rendered_email_body = final_rendered.email_html or it.rendered_email_body
                    it.rendered_sms_body = final_rendered.sms_body or it.rendered_sms_body
                    it.rendered_whatsapp_params = final_rendered.whatsapp_payload or it.rendered_whatsapp_params
                    it.notice_id = notice.id
                    it.dispatch_status = MailMergeDispatchStatus.DISPATCHED.value
                    it.error_message = None
                    created_notice_id = notice.id

                if created_notice_id is not None and created_digital_vals:
                    notices_to_enqueue.append((str(created_notice_id), created_digital_vals))
                dispatched += 1
            except Exception as exc:
                logger.exception(
                    f"Mail-merge submit failed for batch {batch.batch_code} row {it.row_number}"
                )
                it.dispatch_status = MailMergeDispatchStatus.FAILED.value
                it.error_message = str(exc)[:1000]
                failed += 1

            if job is not None and (idx % 5 == 0 or idx == len(eligible)):
                job.processed_count = idx
                job.success_count = dispatched
                job.failed_count = failed
                job.progress_pct = min(98, 5 + int(93 * idx / max(1, len(eligible))))

        batch.dispatched_count = dispatched
        batch.failed_count = failed
        if dispatched > 0 and failed == 0:
            batch.status = MailMergeBatchStatus.COMPLETED.value
        elif dispatched > 0 and failed > 0:
            batch.status = MailMergeBatchStatus.PARTIAL.value
        else:
            batch.status = MailMergeBatchStatus.FAILED.value
            if not eligible:
                batch.error_message = "No eligible STAGED items found to submit."

        write_audit_log_sync(
            session,
            AuditEvent(
                entity_type="mail_merge_batch",
                entity_id=str(batch.id),
                action="MAIL_MERGE_BATCH_SUBMITTED",
                actor_id=actor_id,
                actor_staff_code_snapshot=actor_staff_code,
                new_value={
                    "status": batch.status,
                    "dispatched_count": dispatched,
                    "failed_count": failed,
                    "queued_digital_notices": len(notices_to_enqueue),
                },
            ),
        )

        summary = {
            "status": batch.status,
            "batch_id": str(batch.id),
            "batch_code": batch.batch_code,
            "dispatched_count": dispatched,
            "failed_count": failed,
            "queued_digital_notices": len(notices_to_enqueue),
        }
        if job is not None:
            job.processed_count = len(eligible)
            job.success_count = dispatched
            job.failed_count = failed
            job.progress_pct = 100
            job.result_summary = summary

        # Strict commit-before-dispatch
        session.commit()

    # Staggered fan-out (~5/sec) keeps bursts below Resend's default 10 req/s limit
    for idx, (notice_id_str, d_channels) in enumerate(notices_to_enqueue):
        try:
            celery_app.send_task(
                "notices.dispatch_multi_channel",
                kwargs={"notice_id": notice_id_str, "channels": d_channels},
                queue=QueueName.EMAILS.value,
                countdown=idx // 5,
            )
        except Exception:
            logger.exception(f"Failed to enqueue notice delivery {notice_id_str}")

    return summary
