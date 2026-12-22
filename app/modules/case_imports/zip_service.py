from __future__ import annotations

import hashlib
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async, write_audit_log_sync
from app.core.cloudinary_storage import build_case_doc_folder, upload_bytes_sync
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.rbac import AuthenticatedPrincipal
from app.core.security import compute_bytes_sha256
from app.core.time_utils import utcnow
from app.modules.auth.dependencies import RequestMeta
from app.modules.case_imports.models import (
    BulkZipArtifact,
    BulkZipArtifactStatus,
    CaseImportBatch,
    CaseImportBatchStatus,
)
from app.modules.cases.models import Case, CaseStatus
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName
from app.workers.tasks.document_tasks import (
    MAX_ZIP_COMPRESSION_RATIO,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_EXPANDED_BYTES,
    extract_loan_id_from_filename,
    is_safe_zip_member,
)

MAX_ZIP_UPLOAD_BYTES = 200 * 1024 * 1024
ALLOWED_ZIP_DOC_EXTENSIONS = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png"}
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MB


def _has_zip_magic(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            header = fh.read(4)
        return header in {b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"}
    except OSError:
        return False


def _record_artifact(
    session,
    *,
    batch_id: uuid.UUID,
    entry_name: str,
    status: BulkZipArtifactStatus,
    matched_loan_id: str | None = None,
    matched_case_id: uuid.UUID | None = None,
    sha256_hash: str | None = None,
    bytes_size: int = 0,
    cloudinary_public_id: str | None = None,
    cloudinary_url: str | None = None,
    error_message: str | None = None,
) -> None:
    session.add(
        BulkZipArtifact(
            batch_id=batch_id,
            entry_name=entry_name[:512],
            matched_loan_id=matched_loan_id,
            matched_case_id=matched_case_id,
            sha256_hash=sha256_hash,
            bytes_size=max(0, int(bytes_size)),
            cloudinary_public_id=cloudinary_public_id,
            cloudinary_url=cloudinary_url,
            status=status.value,
            error_message=error_message[:1000] if error_message else None,
        )
    )


def process_bulk_zip_sync(
    *,
    batch_id: str,
    zip_path: str,
    job_id: str | None = None,
) -> dict[str, Any]:
    bid = uuid.UUID(batch_id)
    archive_path = Path(zip_path)
    scratch_dir = Path(tempfile.mkdtemp(prefix=f"iidrc_zip_{bid.hex[:8]}_"))

    matched_cnt = 0
    uploaded_cnt = 0
    unmatched_cnt = 0
    rejected_cnt = 0
    failed_cnt = 0
    total_expanded_bytes = 0

    try:
        if not archive_path.is_file():
            raise FileNotFoundError(f"ZIP archive not found at {zip_path}")
        archive_size = archive_path.stat().st_size
        if archive_size <= 0 or archive_size > MAX_ZIP_UPLOAD_BYTES:
            raise ValueError(f"ZIP size {archive_size} outside allowed 1B..200MB range.")
        if not _has_zip_magic(archive_path):
            raise ValueError("Invalid ZIP signature / magic bytes.")

        with get_sync_db() as session:
            batch = session.execute(
                select(CaseImportBatch).where(CaseImportBatch.id == bid)
            ).scalar_one_or_none()
            if batch is None:
                return {"status": "not_found", "batch_id": batch_id}

            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise ValueError(
                        f"ZIP contains {len(infos)} entries (cap: {MAX_ZIP_ENTRIES})."
                    )

                # Preload active cases keyed by upper(loan_id) for O(1) matching
                case_rows = session.execute(
                    select(Case.id, Case.loan_id, Case.case_no).where(
                        Case.loan_id.is_not(None),
                        Case.is_deleted.is_(False),
                        Case.status.notin_(
                            [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                        ),
                    )
                ).all()
                cases_by_loan: dict[str, tuple[uuid.UUID, str | None]] = {
                    str(loan_id).strip().upper(): (cid, case_no)
                    for cid, loan_id, case_no in case_rows
                    if loan_id
                }

                for info in infos:
                    entry_name = info.filename
                    if info.is_dir() or not is_safe_zip_member(entry_name):
                        if not info.is_dir():
                            rejected_cnt += 1
                            _record_artifact(
                                session,
                                batch_id=batch.id,
                                entry_name=entry_name,
                                status=BulkZipArtifactStatus.REJECTED,
                                bytes_size=info.file_size,
                                error_message="Unsafe ZIP member path or metadata entry.",
                            )
                        continue

                    ext = Path(entry_name).suffix.lower()
                    if ext not in ALLOWED_ZIP_DOC_EXTENSIONS:
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.REJECTED,
                            bytes_size=info.file_size,
                            error_message=f"Unsupported extension '{ext}'.",
                        )
                        continue

                    compressed_sz = max(1, int(info.compress_size or 0))
                    ratio = float(info.file_size) / float(compressed_sz)
                    if ratio > MAX_ZIP_COMPRESSION_RATIO:
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.REJECTED,
                            bytes_size=info.file_size,
                            error_message=f"Compression ratio {ratio:.1f}x exceeds cap.",
                        )
                        continue

                    loan_id = extract_loan_id_from_filename(entry_name)
                    match = cases_by_loan.get(loan_id) if loan_id else None
                    if match is None:
                        unmatched_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.UNMATCHED,
                            matched_loan_id=loan_id,
                            bytes_size=info.file_size,
                            error_message="No active case matched extracted Loan ID.",
                        )
                        continue

                    matched_case_id, case_no = match
                    matched_cnt += 1

                    # Stream member to scratch file while enforcing expansion cap
                    member_out = scratch_dir / f"{uuid.uuid4().hex[:10]}_{Path(entry_name).name}"
                    hasher = hashlib.sha256()
                    written = 0
                    exceeded = False
                    with zf.open(info, "r") as src, member_out.open("wb") as dst:
                        while True:
                            chunk = src.read(_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            written += len(chunk)
                            total_expanded_bytes += len(chunk)
                            if total_expanded_bytes > MAX_ZIP_EXPANDED_BYTES:
                                exceeded = True
                                break
                            hasher.update(chunk)
                            dst.write(chunk)

                    if exceeded:
                        member_out.unlink(missing_ok=True)
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.REJECTED,
                            matched_loan_id=loan_id,
                            matched_case_id=matched_case_id,
                            bytes_size=written,
                            error_message="ZIP expanded byte cap exceeded.",
                        )
                        continue

                    raw_bytes = member_out.read_bytes()
                    sha_hex = hasher.hexdigest()
                    assert sha_hex == compute_bytes_sha256(raw_bytes)

                    folder = build_case_doc_folder(
                        case_no or str(matched_case_id), stage_number=1
                    )
                    try:
                        asset = upload_bytes_sync(
                            data=raw_bytes,
                            filename=Path(entry_name).name,
                            folder=folder,
                            delivery_type="authenticated",
                            force_raw=True,
                            max_mb=settings.MAX_UPLOAD_SIZE_MB,
                        )
                        uploaded_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.UPLOADED,
                            matched_loan_id=loan_id,
                            matched_case_id=matched_case_id,
                            sha256_hash=asset.sha256_hash,
                            bytes_size=asset.bytes_size,
                            cloudinary_public_id=asset.public_id,
                            cloudinary_url=asset.secure_url,
                        )
                    except Exception as exc:
                        failed_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.FAILED,
                            matched_loan_id=loan_id,
                            matched_case_id=matched_case_id,
                            sha256_hash=sha_hex,
                            bytes_size=written,
                            error_message=str(exc),
                        )
                    finally:
                        member_out.unlink(missing_ok=True)

            write_audit_log_sync(
                session,
                AuditEvent(
                    entity_type="IMPORT_BATCH",
                    entity_id=str(batch.id),
                    action="BULK_ZIP_PROCESSED",
                    actor_id=batch.uploaded_by_id,
                    new_value={
                        "batch_code": batch.batch_code,
                        "matched": matched_cnt,
                        "uploaded": uploaded_cnt,
                        "unmatched": unmatched_cnt,
                        "rejected": rejected_cnt,
                        "failed": failed_cnt,
                    },
                ),
            )

        return {
            "status": "partial" if (failed_cnt or rejected_cnt or unmatched_cnt) else "completed",
            "partial": bool(failed_cnt or rejected_cnt or unmatched_cnt),
            "batch_id": batch_id,
            "matched": matched_cnt,
            "uploaded": uploaded_cnt,
            "unmatched": unmatched_cnt,
            "rejected": rejected_cnt,
            "failed": failed_cnt,
        }
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
        archive_path.unlink(missing_ok=True)


async def queue_documents_zip_async(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    upload_file_name: str,
    file_stream,
    meta: RequestMeta,
) -> dict[str, Any]:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status == CaseImportBatchStatus.ARCHIVED.value:
        raise ConflictError("Cannot upload ZIP to an archived batch.", code="BATCH_ARCHIVED")

    if not (upload_file_name or "").lower().endswith(".zip"):
        raise ValidationDomainError("Only .zip archives are accepted.")

    spool_dir = Path("/tmp/iidrc_zip_spool")
    spool_dir.mkdir(parents=True, exist_ok=True)
    spool_path = spool_dir / f"{batch_id}_{uuid.uuid4().hex[:8]}.zip"

    written = 0
    try:
        with spool_path.open("wb") as out:
            while True:
                chunk = await file_stream.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_ZIP_UPLOAD_BYTES:
                    raise ValidationDomainError("ZIP archive exceeds 200 MB limit.")
                out.write(chunk)
    except Exception:
        spool_path.unlink(missing_ok=True)
        raise

    if written == 0 or not _has_zip_magic(spool_path):
        spool_path.unlink(missing_ok=True)
        raise ValidationDomainError("Invalid or empty ZIP archive.")

    async_res = celery_app.send_task(
        "documents.process_bulk_zip",
        kwargs={"batch_id": str(batch.id), "zip_path": str(spool_path)},
        queue=QueueName.DOCUMENTS.value,
    )
    job = BackgroundJob(
        celery_task_id=str(async_res.id),
        idempotency_key=f"ZIP_INGEST:{batch.id}:{async_res.id}",
        job_type="ZIP_INGEST",
        queue_name=QueueName.DOCUMENTS.value,
        entity_type="IMPORT_BATCH",
        entity_id=str(batch.id),
        triggered_by_id=principal.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            action="BULK_ZIP_QUEUED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={"batch_code": batch.batch_code, "bytes_size": written},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return {
        "batch_id": str(batch.id),
        "batch_code": batch.batch_code,
        "bytes_uploaded": written,
        "job_id": str(job.id),
        "celery_task_id": str(async_res.id),
        "status": "QUEUED",
        "message": "200 MB ZIP queued on documents worker for Loan_ID matching & SHA-256 upload.",
    }


async def get_zip_report_async(db: AsyncSession, batch_id: uuid.UUID) -> dict[str, Any]:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")

    counts_rows = (
        await db.execute(
            select(BulkZipArtifact.status, func.count(BulkZipArtifact.id))
            .where(BulkZipArtifact.batch_id == batch_id)
            .group_by(BulkZipArtifact.status)
        )
    ).all()
    counts = {st: int(cnt) for st, cnt in counts_rows}

    artifacts = (
        (
            await db.execute(
                select(BulkZipArtifact)
                .where(BulkZipArtifact.batch_id == batch_id)
                .order_by(BulkZipArtifact.created_at.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )

    return {
        "batch_id": str(batch.id),
        "batch_code": batch.batch_code,
        "counts": counts,
        "items": [
            {
                "id": str(a.id),
                "entry_name": a.entry_name,
                "matched_loan_id": a.matched_loan_id,
                "matched_case_id": str(a.matched_case_id) if a.matched_case_id else None,
                "sha256_hash": a.sha256_hash,
                "bytes_size": a.bytes_size,
                "cloudinary_public_id": a.cloudinary_public_id,
                "status": a.status,
                "error_message": a.error_message,
                "created_at": a.created_at.isoformat(),
            }
            for a in artifacts
        ],
    }