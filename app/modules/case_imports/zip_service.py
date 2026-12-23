from __future__ import annotations

import hashlib
import mimetypes
import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async, write_audit_log_sync
from app.core.cloudinary_storage import (
    build_case_doc_folder,
    build_import_folder,
    delete_asset_sync,
    generate_signed_url,
    sanitize_filename,
    upload_bytes_sync,
)
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    StorageError,
    ValidationDomainError,
)
from app.core.logging import get_logger
from app.core.rbac import AuthenticatedPrincipal, RoleCode
from app.core.security import compute_bytes_sha256
from app.core.time_utils import format_ist, now_ist, utcnow
from app.modules.auth.dependencies import RequestMeta
from app.modules.case_imports import emails as import_emails
from app.modules.case_imports.models import (
    BatchZipStatus,
    BulkCaseFolder,
    BulkZipArtifact,
    BulkZipArtifactStatus,
    BulkZipDocType,
    CaseImportBatch,
    CaseImportBatchStatus,
    CaseImportRow,
    CaseImportRowStatus,
    CaseImportSourceType,
    RowPdfMatchStatus,
)
from app.modules.cases.models import Case, CaseStatus
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.platform_users.models import ClientOrg
from app.modules.vault.models import CaseDocument, DocumentVisibility
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.modules.case_imports.zip_service")

MAX_ZIP_UPLOAD_BYTES = int(getattr(settings, "MAX_ZIP_UPLOAD_MB", 200)) * 1024 * 1024
MAX_ZIP_ENTRIES = 1500
MAX_ZIP_EXPANDED_BYTES = 600 * 1024 * 1024  # 600 MB expansion cap for 200 MB uploads
MAX_ZIP_COMPRESSION_RATIO = 25.0
ALLOWED_ZIP_DOC_EXTENSIONS = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png"}
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MB
_ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_LOAN_ID_PATTERN = re.compile(r"^([A-Za-z0-9-]+?)(?:[_-].*)?$")
_STAFF_READ_PERMS = ("imports:batch:read", "imports:batch:confirm")


# ---------------------------------------------------------------------------
# Safety, Parsing & Doc-Type Helpers
# ---------------------------------------------------------------------------


def is_safe_zip_member(member_name: str) -> bool:
    """Blocks absolute paths, ../ path-traversal entries, and macOS metadata inside bulk ZIPs."""
    norm = member_name.replace("\\", "/")
    path = PurePosixPath(norm)
    return not (
        path.is_absolute()
        or ".." in path.parts
        or norm.startswith("__MACOSX/")
        or norm == "__MACOSX"
        or Path(norm).name.startswith("._")
    )


def extract_loan_id_from_filename(filename: str) -> str | None:
    stem = PurePosixPath(filename.replace("\\", "/")).stem.strip()
    match = _LOAN_ID_PATTERN.match(stem)
    return match.group(1).upper() if match else None


def detect_doc_type(filename: str) -> str:
    """Infers BulkZipDocType from normalized filename keywords."""
    lower = Path(filename).stem.lower()
    if any(k in lower for k in ("agreement", "loan_agr", "sanction", "facility", "contract")):
        return BulkZipDocType.LOAN_AGREEMENT.value
    if any(k in lower for k in ("soa", "statement_of_account", "ledger", "account_statement")):
        return BulkZipDocType.STATEMENT_OF_ACCOUNT.value
    if any(k in lower for k in ("kyc", "pan", "id_proof", "address_proof", "ovd")):
        return BulkZipDocType.KYC.value
    if any(k in lower for k in ("notice", "sec21", "sec_21", "demand", "recall", "lrn")):
        return BulkZipDocType.NOTICE.value
    if any(k in lower for k in ("evidence", "exhibit", "proof", "receipt", "cheque", "ecs", "nach")):
        return BulkZipDocType.EVIDENCE.value
    return BulkZipDocType.OTHER.value


def _has_zip_magic(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) in _ZIP_MAGIC_PREFIXES
    except OSError:
        return False


def _cleanup_storage_ref(public_id: str | None, url: str | None) -> None:
    if url and url.startswith("local://"):
        try:
            Path(url.removeprefix("local://")).unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"Failed removing local staged ZIP {url}: {exc}")
        return
    if public_id:
        try:
            delete_asset_sync(
                public_id=public_id,
                resource_type="raw",
                delivery_type="authenticated",
            )
        except Exception as exc:
            logger.warning(f"Failed deleting Cloudinary staged ZIP {public_id}: {exc}")


def _materialize_zip_to_path(
    *,
    zip_path: str | None,
    storage_public_id: str | None,
    storage_url: str | None,
    scratch_dir: Path,
) -> tuple[Path, bool]:
    """
    Returns (local_zip_path, should_delete_after).
    Supports direct local path, local:// URI, and authenticated Cloudinary raw asset.
    """
    if zip_path:
        p = Path(zip_path)
        if p.is_file():
            return p, True
    if storage_url and storage_url.startswith("local://"):
        p = Path(storage_url.removeprefix("local://"))
        if not p.is_file():
            raise FileNotFoundError(f"Staged ZIP not found locally: {p.name}")
        return p, False
    if storage_public_id:
        signed = generate_signed_url(
            public_id=storage_public_id,
            resource_type="raw",
            delivery_type="authenticated",
            as_attachment=True,
        )
        dest = scratch_dir / "staged_archive.zip"
        with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            with client.stream("GET", signed) as resp:
                resp.raise_for_status()
                with dest.open("wb") as out:
                    for chunk in resp.iter_bytes(_STREAM_CHUNK_BYTES):
                        out.write(chunk)
        return dest, True
    raise FileNotFoundError("No readable ZIP path or storage reference found for batch.")


def _check_pdf_text_for_loan_id(pdf_bytes: bytes, loan_id: str) -> str | None:
    """
    Non-blocking pypdf text check for digital PDFs.
    Returns None when matched or when PDF appears scanned/empty; returns a warning message
    only if extractable text exists but does not contain the expected Loan ID.
    """
    try:
        import io
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages_to_scan = min(len(reader.pages), 3)
        chunks: list[str] = []
        for idx in range(pages_to_scan):
            txt = reader.pages[idx].extract_text() or ""
            if txt:
                chunks.append(txt)
        combined = " ".join(chunks).strip()
        if len(combined) < 40:
            # Likely scanned image PDF — do not flag false mismatch
            return None
        if loan_id.upper() not in combined.upper():
            return (
                f"Digital PDF text scanned ({pages_to_scan} page(s)) did not contain "
                f"expected Loan ID '{loan_id}'. Verify manually."
            )
        return None
    except Exception:
        return None


def _record_artifact(
    session,
    *,
    batch_id: uuid.UUID,
    entry_name: str,
    original_filename: str,
    status: BulkZipArtifactStatus,
    doc_type: str | None = None,
    mime_type: str | None = None,
    matched_loan_id: str | None = None,
    matched_row_id: uuid.UUID | None = None,
    matched_case_id: uuid.UUID | None = None,
    vault_document_id: uuid.UUID | None = None,
    sha256_hash: str | None = None,
    bytes_size: int = 0,
    cloudinary_public_id: str | None = None,
    secure_url: str | None = None,
    error_message: str | None = None,
) -> BulkZipArtifact:
    art = BulkZipArtifact(
        batch_id=batch_id,
        entry_name=entry_name[:512],
        original_filename=original_filename[:255],
        doc_type=doc_type or BulkZipDocType.OTHER.value,
        mime_type=(mime_type or "application/octet-stream")[:120],
        matched_loan_id=matched_loan_id,
        matched_row_id=matched_row_id,
        matched_case_id=matched_case_id,
        vault_document_id=vault_document_id,
        sha256_hash=sha256_hash,
        file_size_bytes=max(0, int(bytes_size)),
        cloudinary_public_id=cloudinary_public_id,
        secure_url=secure_url,
        status=status.value,
        error_message=error_message[:1000] if error_message else None,
    )
    session.add(art)
    return art


# ---------------------------------------------------------------------------
# Sync Celery Worker Bridge (Pre-Confirm & Post-Confirm Modes)
# ---------------------------------------------------------------------------


def process_bulk_zip_sync(
    *,
    batch_id: str,
    zip_path: str | None = None,
    mode: str = "pre_confirm",
    job_id: str | None = None,
) -> dict[str, Any]:
    bid = uuid.UUID(str(batch_id))
    scratch_dir = Path(tempfile.mkdtemp(prefix=f"iidrc_zip_{bid.hex[:8]}_"))
    archive_path: Path | None = None
    delete_archive_file = False

    matched_cnt = 0
    uploaded_cnt = 0
    unmatched_cnt = 0
    rejected_cnt = 0
    failed_cnt = 0
    total_expanded_bytes = 0
    raw_zip_ref_to_cleanup: tuple[str | None, str | None] | None = None
    notify_error_ctx: dict[str, Any] | None = None

    try:
        with get_sync_db() as session:
            batch = session.execute(
                select(CaseImportBatch).where(CaseImportBatch.id == bid).with_for_update()
            ).scalar_one_or_none()
            if batch is None:
                return {"status": "not_found", "batch_id": str(bid)}

            batch.zip_status = BatchZipStatus.MATCHING.value
            session.flush()

            archive_path, delete_archive_file = _materialize_zip_to_path(
                zip_path=zip_path,
                storage_public_id=batch.zip_storage_public_id,
                storage_url=batch.zip_storage_url,
                scratch_dir=scratch_dir,
            )

            archive_size = archive_path.stat().st_size
            if archive_size <= 0 or archive_size > MAX_ZIP_UPLOAD_BYTES:
                raise ValueError(
                    f"ZIP size {archive_size} outside allowed 1B..{MAX_ZIP_UPLOAD_BYTES} range."
                )
            if not _has_zip_magic(archive_path):
                raise ValueError("Invalid ZIP signature / magic bytes.")

            # Preload matching targets based on mode
            rows_by_loan: dict[str, CaseImportRow] = {}
            cases_by_loan: dict[str, tuple[uuid.UUID, str | None]] = {}
            all_rows: list[CaseImportRow] = []

            if mode == "pre_confirm":
                all_rows = (
                    session.execute(
                        select(CaseImportRow)
                        .where(CaseImportRow.batch_id == bid)
                        .order_by(CaseImportRow.row_number.asc())
                    )
                    .scalars()
                    .all()
                )
                for r in all_rows:
                    if r.validation_status == CaseImportRowStatus.SKIPPED.value:
                        continue
                    lid = str(
                        (r.normalized_data or {}).get("loan_id")
                        or (r.raw_data or {}).get("loan_id")
                        or ""
                    ).strip().upper()
                    if lid and lid not in rows_by_loan:
                        rows_by_loan[lid] = r
                    r.verification_warnings = []
                    r.matched_artifact_count = 0
            else:
                case_rows = session.execute(
                    select(Case.id, Case.loan_id, Case.case_no).where(
                        Case.loan_id.is_not(None),
                        Case.is_deleted.is_(False),
                        Case.status.notin_(
                            [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                        ),
                    )
                ).all()
                cases_by_loan = {
                    str(loan_id).strip().upper(): (cid, case_no)
                    for cid, loan_id, case_no in case_rows
                    if loan_id
                }

            row_artifact_counts: dict[uuid.UUID, int] = {r.id: 0 for r in all_rows}
            row_content_warnings: dict[uuid.UUID, list[dict[str, str]]] = {
                r.id: [] for r in all_rows
            }

            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise ValueError(
                        f"ZIP contains {len(infos)} entries (cap: {MAX_ZIP_ENTRIES})."
                    )

                for info in infos:
                    entry_name = info.filename
                    if info.is_dir():
                        continue
                    orig_name = sanitize_filename(Path(entry_name).name)
                    if not is_safe_zip_member(entry_name):
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            original_filename=orig_name,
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
                            original_filename=orig_name,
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
                            original_filename=orig_name,
                            status=BulkZipArtifactStatus.REJECTED,
                            bytes_size=info.file_size,
                            error_message=f"Compression ratio {ratio:.1f}x exceeds cap.",
                        )
                        continue

                    loan_id = extract_loan_id_from_filename(entry_name)
                    doc_type = detect_doc_type(orig_name)
                    mime_type = mimetypes.guess_type(orig_name)[0] or "application/pdf"

                    if mode == "pre_confirm":
                        target_row = rows_by_loan.get(loan_id) if loan_id else None
                        target_case = None
                    else:
                        target_row = None
                        target_case = cases_by_loan.get(loan_id) if loan_id else None

                    if target_row is None and target_case is None:
                        unmatched_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            original_filename=orig_name,
                            doc_type=doc_type,
                            mime_type=mime_type,
                            status=BulkZipArtifactStatus.UNMATCHED,
                            matched_loan_id=loan_id,
                            bytes_size=info.file_size,
                            error_message=(
                                "No Excel row matched extracted Loan ID."
                                if mode == "pre_confirm"
                                else "No active case matched extracted Loan ID."
                            ),
                        )
                        continue

                    matched_cnt += 1

                    # Stream member to scratch file with expansion cap
                    member_out = scratch_dir / f"{uuid.uuid4().hex[:10]}_{orig_name}"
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
                            original_filename=orig_name,
                            doc_type=doc_type,
                            mime_type=mime_type,
                            status=BulkZipArtifactStatus.REJECTED,
                            matched_loan_id=loan_id,
                            matched_row_id=target_row.id if target_row else None,
                            matched_case_id=target_case[0] if target_case else None,
                            bytes_size=written,
                            error_message="ZIP expanded byte cap exceeded.",
                        )
                        continue

                    raw_bytes = member_out.read_bytes()
                    sha_hex = hasher.hexdigest()
                    assert sha_hex == compute_bytes_sha256(raw_bytes)

                    # Optional non-blocking pypdf digital text check in pre_confirm mode
                    if mode == "pre_confirm" and target_row is not None and ext == ".pdf" and loan_id:
                        warn_msg = _check_pdf_text_for_loan_id(raw_bytes, loan_id)
                        if warn_msg:
                            row_content_warnings[target_row.id].append(
                                {"field": "pdf_content", "message": warn_msg}
                            )

                    if mode == "pre_confirm":
                        folder = f"{build_import_folder(batch.batch_code)}/staging/{loan_id}"
                    else:
                        matched_case_id, case_no = target_case  # type: ignore[misc]
                        folder = build_case_doc_folder(
                            case_no or str(matched_case_id), stage_number=1
                        )

                    try:
                        asset = upload_bytes_sync(
                            data=raw_bytes,
                            filename=orig_name,
                            folder=folder,
                            delivery_type="authenticated",
                            force_raw=True,
                            max_mb=int(getattr(settings, "MAX_UPLOAD_SIZE_MB", 25)),
                        )
                        uploaded_cnt += 1

                        vault_doc_id: uuid.UUID | None = None
                        if mode != "pre_confirm" and target_case is not None:
                            matched_case_id, _case_no = target_case
                            doc = CaseDocument(
                                case_id=matched_case_id,
                                stage_no=1,
                                doc_type=doc_type,
                                visibility=DocumentVisibility.SHARED_WITH_PARTIES.value,
                                version_no=1,
                                original_filename=orig_name,
                                mime_type=mime_type[:120],
                                file_size_bytes=asset.bytes_size,
                                cloudinary_public_id=asset.public_id,
                                secure_url=asset.secure_url,
                                sha256_hash=asset.sha256_hash,
                                uploaded_by_id=batch.uploaded_by_id,
                                is_locked=False,
                            )
                            session.add(doc)
                            session.flush()
                            vault_doc_id = doc.id

                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            original_filename=orig_name,
                            doc_type=doc_type,
                            mime_type=mime_type,
                            status=(
                                BulkZipArtifactStatus.MATCHED
                                if mode == "pre_confirm"
                                else BulkZipArtifactStatus.UPLOADED
                            ),
                            matched_loan_id=loan_id,
                            matched_row_id=target_row.id if target_row else None,
                            matched_case_id=target_case[0] if target_case else None,
                            vault_document_id=vault_doc_id,
                            sha256_hash=asset.sha256_hash,
                            bytes_size=asset.bytes_size,
                            cloudinary_public_id=asset.public_id,
                            secure_url=asset.secure_url,
                        )
                        if target_row is not None:
                            row_artifact_counts[target_row.id] = (
                                row_artifact_counts.get(target_row.id, 0) + 1
                            )
                    except Exception as exc:
                        failed_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            original_filename=orig_name,
                            doc_type=doc_type,
                            mime_type=mime_type,
                            status=BulkZipArtifactStatus.FAILED,
                            matched_loan_id=loan_id,
                            matched_row_id=target_row.id if target_row else None,
                            matched_case_id=target_case[0] if target_case else None,
                            sha256_hash=sha_hex,
                            bytes_size=written,
                            error_message=str(exc),
                        )
                    finally:
                        member_out.unlink(missing_ok=True)

            # Finalize row match states & batch counters in pre_confirm mode
            missing_pdf_count = 0
            if mode == "pre_confirm":
                for r in all_rows:
                    if r.validation_status == CaseImportRowStatus.SKIPPED.value:
                        continue
                    cnt = row_artifact_counts.get(r.id, 0)
                    warns = row_content_warnings.get(r.id, [])
                    r.matched_artifact_count = cnt
                    r.verification_warnings = warns
                    if cnt == 0:
                        r.pdf_match_status = RowPdfMatchStatus.MISSING_PDF.value
                        missing_pdf_count += 1
                    elif warns:
                        r.pdf_match_status = RowPdfMatchStatus.CONTENT_MISMATCH.value
                    elif cnt > 1:
                        r.pdf_match_status = RowPdfMatchStatus.MULTIPLE_PDFS.value
                    else:
                        r.pdf_match_status = RowPdfMatchStatus.MATCHED.value

                batch.missing_pdf_count = missing_pdf_count
                batch.orphan_pdf_count = unmatched_cnt
                batch.zip_status = BatchZipStatus.MATCHED.value

                if batch.invalid_rows > 0 or missing_pdf_count > 0:
                    batch.status = CaseImportBatchStatus.HAS_ERRORS.value
                    if batch.source_type == CaseImportSourceType.ORG_REQUEST.value:
                        org = (
                            session.get(ClientOrg, batch.client_org_id)
                            if batch.client_org_id
                            else None
                        )
                        from app.modules.admin_iam.models import User

                        uploader = session.get(User, batch.uploaded_by_id)
                        emails: list[str] = []
                        if uploader and uploader.email:
                            emails.append(uploader.email)
                        if org and org.primary_contact_email:
                            emails.append(org.primary_contact_email)
                        if emails:
                            notify_error_ctx = {
                                "to_emails": list(dict.fromkeys(e.lower() for e in emails)),
                                "recipient_name": uploader.full_name if uploader else "Client Team",
                                "org_name": org.name if org else "Your Organization",
                                "batch_code": batch.batch_code,
                                "action_label": "Discrepancies Found",
                                "reason": (
                                    f"Excel/ZIP check found {batch.invalid_rows} invalid row(s), "
                                    f"{missing_pdf_count} missing PDF(s), and "
                                    f"{unmatched_cnt} orphan PDF(s)."
                                ),
                                "invalid_rows": batch.invalid_rows,
                                "missing_pdf_count": missing_pdf_count,
                                "orphan_pdf_count": unmatched_cnt,
                                "batch_id": str(batch.id),
                            }
                else:
                    batch.status = CaseImportBatchStatus.VALIDATED.value
            else:
                batch.orphan_pdf_count = unmatched_cnt
                batch.zip_status = BatchZipStatus.MATCHED.value

            # Mark raw staged ZIP for post-commit cleanup once extracted
            if batch.zip_storage_public_id or batch.zip_storage_url:
                raw_zip_ref_to_cleanup = (batch.zip_storage_public_id, batch.zip_storage_url)
                batch.zip_storage_public_id = None
                batch.zip_storage_url = None

            write_audit_log_sync(
                session,
                AuditEvent(
                    entity_type="case_import_batch",
                    entity_id=str(batch.id),
                    action="BULK_ZIP_PROCESSED",
                    actor_id=batch.uploaded_by_id,
                    new_value={
                        "batch_code": batch.batch_code,
                        "mode": mode,
                        "matched": matched_cnt,
                        "uploaded": uploaded_cnt,
                        "unmatched": unmatched_cnt,
                        "rejected": rejected_cnt,
                        "failed": failed_cnt,
                        "missing_pdf_count": missing_pdf_count,
                    },
                ),
            )

            if job_id:
                try:
                    j = session.get(BackgroundJob, uuid.UUID(str(job_id)))
                    if j is not None:
                        j.progress_pct = 100
                        j.status = JobStatus.COMPLETED.value
                        j.finished_at = utcnow()
                except Exception:
                    pass

        return {
            "status": "partial" if (failed_cnt or rejected_cnt or unmatched_cnt) else "completed",
            "partial": bool(failed_cnt or rejected_cnt or unmatched_cnt),
            "mode": mode,
            "batch_id": str(bid),
            "matched": matched_cnt,
            "uploaded": uploaded_cnt,
            "unmatched": unmatched_cnt,
            "rejected": rejected_cnt,
            "failed": failed_cnt,
        }
    except Exception:
        with get_sync_db() as err_session:
            err_batch = err_session.get(CaseImportBatch, bid)
            if err_batch is not None:
                err_batch.zip_status = BatchZipStatus.FAILED.value
        raise
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
        if delete_archive_file and archive_path is not None:
            archive_path.unlink(missing_ok=True)
        if raw_zip_ref_to_cleanup is not None:
            _cleanup_storage_ref(*raw_zip_ref_to_cleanup)
        if notify_error_ctx is not None:
            import_emails.enqueue_bulk_changes_requested_email(
                **notify_error_ctx,
                updated_at_ist=format_ist(now_ist()),
            )


# ---------------------------------------------------------------------------
# Async Router Helpers: Queue ZIP, Report & Signed Preview URL
# ---------------------------------------------------------------------------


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

    staging_dir = getattr(settings, "BULK_ZIP_STAGING_DIR", None)
    spool_dir = Path(staging_dir) if staging_dir else Path("/tmp/iidrc_zip_spool")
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
                    raise ValidationDomainError(
                        f"ZIP archive exceeds {int(getattr(settings, 'MAX_ZIP_UPLOAD_MB', 200))} MB limit."
                    )
                out.write(chunk)
    except Exception:
        spool_path.unlink(missing_ok=True)
        raise

    if written == 0 or not _has_zip_magic(spool_path):
        spool_path.unlink(missing_ok=True)
        raise ValidationDomainError("Invalid or empty ZIP archive.")

    batch.zip_file_name = sanitize_filename(upload_file_name)
    batch.zip_storage_url = f"local://{spool_path}"
    batch.zip_status = BatchZipStatus.QUEUED.value

    mode = (
        "post_confirm"
        if batch.status == CaseImportBatchStatus.COMPLETED.value
        else "pre_confirm"
    )
    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"ZIP_INGEST:{batch.id}:{task_id}",
        job_type="ZIP_INGEST",
        queue_name=QueueName.DOCUMENTS.value,
        entity_type="case_import_batch",
        entity_id=str(batch.id),
        triggered_by_id=principal.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()
    batch.job_id = job.id

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="BULK_ZIP_QUEUED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "batch_code": batch.batch_code,
                "mode": mode,
                "bytes_size": written,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    celery_app.send_task(
        "documents.process_bulk_zip",
        kwargs={
            "batch_id": str(batch.id),
            "zip_path": str(spool_path),
            "mode": mode,
        },
        queue=QueueName.DOCUMENTS.value,
        task_id=task_id,
    )

    return {
        "batch_id": str(batch.id),
        "batch_code": batch.batch_code,
        "mode": mode,
        "bytes_uploaded": written,
        "job_id": str(job.id),
        "celery_task_id": task_id,
        "status": "QUEUED",
        "message": "ZIP archive queued for Loan_ID matching & SHA-256 upload.",
    }


async def get_zip_report_async(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
) -> dict[str, Any]:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")

    is_staff = principal.is_super_admin or any(
        principal.has_permission(p) for p in _STAFF_READ_PERMS
    )
    if not is_staff:
        if principal.has_any_role(RoleCode.ARBITRATOR):
            raise ForbiddenError("Arbitrators cannot access bulk intake artifacts.")
        if principal.has_any_role(RoleCode.CASE_MANAGER):
            fld = await db.get(BulkCaseFolder, batch.folder_id) if batch.folder_id else None
            if fld is None or fld.assigned_case_manager_id != principal.user_id:
                raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
        elif principal.has_any_role(RoleCode.CLAIMANT):
            if (
                principal.claimant_org_id is None
                or batch.client_org_id != principal.claimant_org_id
            ):
                raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
        else:
            raise ForbiddenError("Not authorized to view ZIP report.")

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
                .limit(500)
            )
        )
        .scalars()
        .all()
    )

    return {
        "batch_id": str(batch.id),
        "batch_code": batch.batch_code,
        "zip_status": batch.zip_status,
        "counts": counts,
        "items": [
            {
                "id": str(a.id),
                "entry_name": a.entry_name,
                "original_filename": a.original_filename,
                "doc_type": a.doc_type,
                "mime_type": a.mime_type,
                "matched_loan_id": a.matched_loan_id,
                "matched_row_id": str(a.matched_row_id) if a.matched_row_id else None,
                "matched_case_id": str(a.matched_case_id) if a.matched_case_id else None,
                "vault_document_id": str(a.vault_document_id) if a.vault_document_id else None,
                "sha256_hash": a.sha256_hash,
                "file_size_bytes": a.file_size_bytes,
                "cloudinary_public_id": a.cloudinary_public_id,
                "status": a.status,
                "error_message": a.error_message,
                "created_at": a.created_at.isoformat(),
            }
            for a in artifacts
        ],
    }


async def get_artifact_preview_url_async(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    artifact_id: uuid.UUID,
) -> dict[str, Any]:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    art = (
        await db.execute(
            select(BulkZipArtifact).where(
                BulkZipArtifact.id == artifact_id,
                BulkZipArtifact.batch_id == batch_id,
            )
        )
    ).scalar_one_or_none()
    if art is None:
        raise NotFoundError("ZIP artifact not found.", code="ARTIFACT_NOT_FOUND")

    if not art.cloudinary_public_id:
        raise ValidationDomainError("Artifact does not have a previewable cloud asset.")

    signed_url = generate_signed_url(
        public_id=art.cloudinary_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        as_attachment=False,
    )
    return {
        "artifact_id": str(art.id),
        "original_filename": art.original_filename,
        "mime_type": art.mime_type,
        "sha256_hash": art.sha256_hash,
        "preview_url": signed_url,
    }