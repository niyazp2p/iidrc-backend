from __future__ import annotations

import hashlib
import io
import mimetypes
import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async, write_audit_log_sync
from app.core.cloudinary_storage import (
    build_case_doc_folder,
    build_import_folder,
    configure_cloudinary,
    delete_asset_sync,
    generate_signed_url,
    sanitize_filename,
    upload_bytes_async,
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

MAX_ZIP_UPLOAD_BYTES = int(settings.MAX_ZIP_UPLOAD_MB) * 1024 * 1024
MAX_ZIP_ENTRIES = 1500
MAX_ZIP_EXPANDED_BYTES = 600 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 25.0
ALLOWED_ZIP_DOC_EXTENSIONS = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png"}
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MB
_ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_PDF_MAGIC = b"%PDF-"
_STAFF_READ_PERMS = ("imports:batch:read", "imports:batch:confirm")

DOC_TYPE_ALIASES: dict[str, str] = {
    "reply": "Reply to Objections",
    "reply_to_objections": "Reply to Objections",
    "rejoinder": "Reply to Objections",
    "objection": "Respondent Objection",
    "objections": "Respondent Objection",
    "respondent_objection": "Respondent Objection",
    "soc": "Statement of Claim",
    "statement_of_claim": "Statement of Claim",
    "sod": "Statement of Defence",
    "statement_of_defence": "Statement of Defence",
    "notice": "Arbitration Notice",
    "arbitration_notice": "Arbitration Notice",
    "sec21": "Section 21 Notice",
    "sec_21_notice": "Section 21 Notice",
    "agreement": "Loan Agreement",
    "loan_agreement": "Loan Agreement",
    "sanction": "Sanction Letter",
    "sanction_letter": "Sanction Letter",
    "soa": "Statement of Account",
    "statement_of_account": "Statement of Account",
    "ledger": "Statement of Account",
    "kyc": "KYC Document",
    "pan": "KYC Document",
    "general_document": "General Document",
}


# ---------------------------------------------------------------------------
# Safety, Access & Parsing Helpers
# ---------------------------------------------------------------------------


def is_safe_zip_member(member_name: str) -> bool:
    """Blocks absolute paths, ../ traversal, macOS metadata, and hidden dotfiles."""
    norm = member_name.replace("\\", "/")
    path = PurePosixPath(norm)
    parts = [p for p in path.parts if p not in ("", ".")]
    if not parts or path.is_absolute() or ".." in parts:
        return False
    if any(p == "__MACOSX" or p.startswith(".") for p in parts):
        return False
    return True


def _is_ignored_os_metadata(member_name: str) -> bool:
    norm = member_name.replace("\\", "/")
    parts = [p for p in PurePosixPath(norm).parts if p not in ("", ".")]
    return any(p == "__MACOSX" or p.startswith("._") or p == ".DS_Store" for p in parts)


def _find_job_sync(session, job_id: str | None) -> BackgroundJob | None:
    if not job_id:
        return None
    raw = str(job_id)
    job = session.execute(
        select(BackgroundJob).where(BackgroundJob.celery_task_id == raw).limit(1)
    ).scalar_one_or_none()
    if job is not None:
        return job
    try:
        return session.get(BackgroundJob, uuid.UUID(raw))
    except (ValueError, TypeError):
        return None


def detect_common_root_folder(
    member_names: list[str], known_case_keys_upper: set[str]
) -> str | None:
    """
    If all valid files share a single top-level wrapper folder (e.g. Kotak_Batch/...)
    and that folder is NOT itself a known Case/Loan ID, return it for stripping.
    """
    top_folders: set[str] = set()
    for name in member_names:
        parts = [p for p in PurePosixPath(name.replace("\\", "/")).parts if p not in ("", ".")]
        if len(parts) < 2:
            return None
        top_folders.add(parts[0])
    if len(top_folders) != 1:
        return None
    candidate = next(iter(top_folders))
    if candidate.strip().upper() in known_case_keys_upper:
        return None
    return candidate


def resolve_case_key_and_doc_tag(
    member_name: str, strip_root: str | None = None
) -> tuple[str | None, str, str | None]:
    """
    3-tier deterministic resolver (returns (case_key_upper, raw_doc_tag, relative_folder)):
      1. Folder-per-case: <CASE_ID>/<DocType>.pdf (or nested)
      2. Flat composite:  <CASE_ID>__<DocType>.pdf (strict __ delimiter)
      3. Flat single-doc: <CASE_ID>.pdf
    """
    parts = [p for p in PurePosixPath(member_name.replace("\\", "/")).parts if p not in ("", ".")]
    if strip_root and parts and parts[0] == strip_root:
        parts = parts[1:]
    if not parts:
        return None, "general_document", None

    filename = parts[-1]
    stem = PurePosixPath(filename).stem.strip()
    if not stem:
        return None, "general_document", None

    if len(parts) >= 2:
        folder_key = parts[0].strip()
        return folder_key.upper(), stem.lower(), folder_key
    if "__" in stem:
        case_part, doc_part = stem.split("__", 1)
        case_key = case_part.strip()
        if not case_key:
            return None, "general_document", None
        return case_key.upper(), (doc_part.strip().lower() or "general_document"), None
    return stem.upper(), "general_document", None


def classify_doc_type(raw_tag: str, filename: str) -> tuple[str, str]:
    """Returns (BulkZipDocType enum value, human-readable doc_type_label)."""
    norm_tag = re.sub(r"[^a-z0-9]+", "_", raw_tag.strip().lower()).strip("_")
    label = DOC_TYPE_ALIASES.get(
        norm_tag,
        norm_tag.replace("_", " ").title() if norm_tag else "General Document",
    )
    probe = f"{norm_tag} {Path(filename).stem.lower()}"
    if any(k in probe for k in ("agreement", "loan_agr", "sanction", "facility", "contract", "loan_doc")):
        return BulkZipDocType.LOAN_AGREEMENT.value, label
    if any(k in probe for k in ("soa", "statement_of_account", "ledger", "account_statement")):
        return BulkZipDocType.SOA.value, label
    if any(k in probe for k in ("kyc", "pan", "id_proof", "address_proof", "ovd")):
        return BulkZipDocType.KYC.value, label
    return BulkZipDocType.OTHER.value, label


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
            configure_cloudinary()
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
        configure_cloudinary()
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


def _check_pdf_text_entities(
    pdf_bytes: bytes, loan_id: str, respondent_name: str | None = None
) -> tuple[bool, str | None]:
    """
    Non-blocking pypdf text check on pages 1-3 for digital PDFs.
    Returns (pdf_text_verified, warning_message_or_none).
    Scanned/image-only PDFs (< 40 chars) return (False, None).
    """
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages_to_scan = min(len(reader.pages), 3)
        chunks = [reader.pages[i].extract_text() or "" for i in range(pages_to_scan)]
        combined = " ".join(chunks).strip()
        if len(combined) < 40:
            return False, None

        haystack = combined.upper()
        if loan_id.upper() in haystack:
            return True, None

        if respondent_name:
            tokens = [t for t in re.split(r"\s+", respondent_name.strip().upper()) if len(t) >= 3]
            if tokens and all(t in haystack for t in tokens[:3]):
                return True, None

        return (
            False,
            f"Digital PDF text scanned ({pages_to_scan} page(s)) did not contain "
            f"Loan ID '{loan_id}' or borrower name. Verify manually.",
        )
    except Exception:
        return False, None


async def _ensure_batch_access_async(
    db: AsyncSession, *, batch: CaseImportBatch, principal: AuthenticatedPrincipal
) -> None:
    if principal.is_super_admin or any(principal.has_permission(p) for p in _STAFF_READ_PERMS):
        return
    if principal.has_any_role(RoleCode.ARBITRATOR):
        raise ForbiddenError("Arbitrators cannot access bulk intake artifacts.")
    if principal.has_any_role(RoleCode.CASE_MANAGER):
        if batch.assigned_case_manager_id == principal.user_id:
            return
        if batch.folder_id is not None:
            fld = await db.get(BulkCaseFolder, batch.folder_id)
            if fld is not None and fld.assigned_case_manager_id == principal.user_id:
                return
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if principal.has_any_role(RoleCode.CLAIMANT):
        if principal.claimant_org_id is None or batch.client_org_id != principal.claimant_org_id:
            raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
        return
    raise ForbiddenError("Not authorized to access this import batch.")


def _record_artifact(
    session,
    *,
    batch_id: uuid.UUID,
    entry_name: str,
    status: BulkZipArtifactStatus,
    doc_type: str | None = None,
    doc_type_label: str | None = None,
    relative_folder: str | None = None,
    matched_loan_id: str | None = None,
    matched_row_id: uuid.UUID | None = None,
    matched_case_id: uuid.UUID | None = None,
    vault_document_id: uuid.UUID | None = None,
    pdf_text_verified: bool = False,
    sha256_hash: str | None = None,
    bytes_size: int = 0,
    cloudinary_public_id: str | None = None,
    secure_url: str | None = None,
    error_message: str | None = None,
) -> BulkZipArtifact:
    art = BulkZipArtifact(
        batch_id=batch_id,
        entry_name=entry_name[:512],
        relative_folder=relative_folder[:255] if relative_folder else None,
        detected_doc_type=doc_type or BulkZipDocType.OTHER.value,
        doc_type_label=doc_type_label[:100] if doc_type_label else None,
        pdf_text_verified=pdf_text_verified,
        matched_loan_id=matched_loan_id,
        matched_row_id=matched_row_id,
        matched_case_id=matched_case_id,
        vault_document_id=vault_document_id,
        sha256_hash=sha256_hash,
        bytes_size=max(0, int(bytes_size)),
        cloudinary_public_id=cloudinary_public_id,
        cloudinary_url=secure_url,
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
    extract_base = (scratch_dir / "extracted").resolve()
    extract_base.mkdir(parents=True, exist_ok=True)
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
        configure_cloudinary()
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

            rows_by_loan: dict[str, CaseImportRow] = {}
            cases_by_loan: dict[str, tuple[uuid.UUID, str | None]] = {}
            all_rows: list[CaseImportRow] = []

            if mode == "pre_confirm":
                all_rows = list(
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
                known_keys = set(rows_by_loan.keys())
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
                known_keys = set(cases_by_loan.keys())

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

                # Detect optional single common wrapper folder (e.g. Kotak_Batch/)
                candidate_names = [
                    inf.filename
                    for inf in infos
                    if not inf.is_dir()
                    and not _is_ignored_os_metadata(inf.filename)
                    and is_safe_zip_member(inf.filename)
                    and Path(inf.filename).suffix.lower() in ALLOWED_ZIP_DOC_EXTENSIONS
                ]
                strip_root = detect_common_root_folder(candidate_names, known_keys)

                for info in infos:
                    entry_name = info.filename
                    if info.is_dir() or _is_ignored_os_metadata(entry_name):
                        continue

                    if not is_safe_zip_member(entry_name):
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.REJECTED,
                            bytes_size=info.file_size,
                            error_message="Unsafe ZIP member path or hidden entry.",
                        )
                        continue

                    # Double-check resolved filesystem path with is_relative_to
                    target_check = (extract_base / entry_name.replace("\\", "/")).resolve()
                    if not target_check.is_relative_to(extract_base):
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            status=BulkZipArtifactStatus.REJECTED,
                            bytes_size=info.file_size,
                            error_message="Security error: path traversal detected.",
                        )
                        continue

                    orig_name = sanitize_filename(Path(entry_name).name)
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

                    loan_id, raw_tag, rel_folder = resolve_case_key_and_doc_tag(
                        entry_name, strip_root=strip_root
                    )
                    doc_type, doc_label = classify_doc_type(raw_tag, orig_name)
                    mime_type = mimetypes.guess_type(orig_name)[0] or "application/pdf"

                    target_row = rows_by_loan.get(loan_id) if (mode == "pre_confirm" and loan_id) else None
                    target_case = cases_by_loan.get(loan_id) if (mode != "pre_confirm" and loan_id) else None

                    if target_row is None and target_case is None:
                        unmatched_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            relative_folder=rel_folder,
                            doc_type=doc_type,
                            doc_type_label=doc_label,
                            status=BulkZipArtifactStatus.UNMATCHED,
                            matched_loan_id=loan_id,
                            bytes_size=info.file_size,
                            error_message=(
                                "No Excel row matched extracted Case/Loan ID."
                                if mode == "pre_confirm"
                                else "No active case matched extracted Case/Loan ID."
                            ),
                        )
                        continue

                    # Stream member to scratch file with expansion cap
                    member_out = scratch_dir / f"{uuid.uuid4().hex[:10]}_{orig_name}"
                    hasher = hashlib.sha256()
                    written = 0
                    exceeded = False
                    header_bytes = b""
                    with zf.open(info, "r") as src, member_out.open("wb") as dst:
                        while True:
                            chunk = src.read(_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            if len(header_bytes) < 8:
                                header_bytes += chunk[: 8 - len(header_bytes)]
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
                            relative_folder=rel_folder,
                            doc_type=doc_type,
                            doc_type_label=doc_label,
                            status=BulkZipArtifactStatus.REJECTED,
                            matched_loan_id=loan_id,
                            matched_row_id=target_row.id if target_row else None,
                            matched_case_id=target_case[0] if target_case else None,
                            bytes_size=written,
                            error_message="ZIP expanded byte cap exceeded.",
                        )
                        continue

                    if written == 0:
                        member_out.unlink(missing_ok=True)
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            relative_folder=rel_folder,
                            doc_type=doc_type,
                            doc_type_label=doc_label,
                            status=BulkZipArtifactStatus.REJECTED,
                            matched_loan_id=loan_id,
                            bytes_size=0,
                            error_message="File is empty (0 bytes).",
                        )
                        continue

                    if ext == ".pdf" and not header_bytes.startswith(_PDF_MAGIC):
                        member_out.unlink(missing_ok=True)
                        rejected_cnt += 1
                        _record_artifact(
                            session,
                            batch_id=batch.id,
                            entry_name=entry_name,
                            relative_folder=rel_folder,
                            doc_type=doc_type,
                            doc_type_label=doc_label,
                            status=BulkZipArtifactStatus.REJECTED,
                            matched_loan_id=loan_id,
                            bytes_size=written,
                            error_message="Invalid PDF signature (missing %PDF- header).",
                        )
                        continue

                    matched_cnt += 1
                    raw_bytes = member_out.read_bytes()
                    sha_hex = hasher.hexdigest()
                    pdf_verified = False

                    if mode == "pre_confirm" and target_row is not None and ext == ".pdf" and loan_id:
                        resp_name = (
                            (target_row.normalized_data or {}).get("respondent_name")
                            or (target_row.raw_data or {}).get("respondent_name")
                        )
                        pdf_verified, warn_msg = _check_pdf_text_entities(
                            raw_bytes, loan_id, resp_name
                        )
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
                            max_mb=int(settings.MAX_UPLOAD_SIZE_MB),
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
                            relative_folder=rel_folder,
                            doc_type=doc_type,
                            doc_type_label=doc_label,
                            pdf_text_verified=pdf_verified,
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
                            relative_folder=rel_folder,
                            doc_type=doc_type,
                            doc_type_label=doc_label,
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
                        from app.modules.admin_iam.models import User

                        org = session.get(ClientOrg, batch.client_org_id) if batch.client_org_id else None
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
                    batch.status = CaseImportBatchStatus.READY_FOR_REVIEW.value
            else:
                batch.orphan_pdf_count = unmatched_cnt
                batch.zip_status = BatchZipStatus.MATCHED.value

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
                        "strip_root": strip_root,
                        "matched": matched_cnt,
                        "uploaded": uploaded_cnt,
                        "unmatched": unmatched_cnt,
                        "rejected": rejected_cnt,
                        "failed": failed_cnt,
                        "missing_pdf_count": missing_pdf_count,
                    },
                ),
            )

            j = _find_job_sync(session, job_id)
            if j is not None:
                j.progress_pct = 100
                j.status = JobStatus.COMPLETED.value
                j.finished_at = utcnow()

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
            ej = _find_job_sync(err_session, job_id)
            if ej is not None:
                ej.status = JobStatus.FAILED.value
                ej.finished_at = utcnow()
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
    await _ensure_batch_access_async(db, batch=batch, principal=principal)
    if batch.status == CaseImportBatchStatus.ARCHIVED.value:
        raise ConflictError("Cannot upload ZIP to an archived batch.", code="BATCH_ARCHIVED")
    if not (upload_file_name or "").lower().endswith(".zip"):
        raise ValidationDomainError("Only .zip archives are accepted.")

    safe_name = sanitize_filename(upload_file_name)
    staging_dir = settings.BULK_ZIP_STAGING_DIR
    spool_dir = Path(staging_dir) if staging_dir else Path("/tmp/iidrc_zip_spool")
    spool_dir.mkdir(parents=True, exist_ok=True)
    spool_path = spool_dir / f"{batch_id}_{uuid.uuid4().hex[:8]}_{safe_name}"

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
                        f"ZIP archive exceeds {settings.MAX_ZIP_UPLOAD_MB} MB limit."
                    )
                out.write(chunk)
    except Exception:
        spool_path.unlink(missing_ok=True)
        raise

    if written == 0 or not _has_zip_magic(spool_path):
        spool_path.unlink(missing_ok=True)
        raise ValidationDomainError("Invalid or empty ZIP archive.")

    zip_pub_id: str | None = None
    zip_url: str = f"local://{spool_path}"
    pass_zip_path: str | None = str(spool_path)

    # When no shared disk is configured, stage to Cloudinary so separate worker dynos can read it
    if not staging_dir:
        try:
            configure_cloudinary()
            asset = await upload_bytes_async(
                data=spool_path.read_bytes(),
                filename=safe_name,
                folder=f"{build_import_folder(batch.batch_code)}/raw_zip",
                delivery_type="authenticated",
                force_raw=True,
                max_mb=settings.MAX_ZIP_UPLOAD_MB,
            )
            zip_pub_id = asset.public_id
            zip_url = asset.secure_url
            spool_path.unlink(missing_ok=True)
            pass_zip_path = None
        except StorageError:
            logger.warning(f"Cloudinary ZIP staging failed for {safe_name}; keeping local spool {spool_path}")

    batch.zip_file_name = safe_name
    batch.zip_storage_public_id = zip_pub_id
    batch.zip_storage_url = zip_url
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
            new_value={"batch_code": batch.batch_code, "mode": mode, "bytes_size": written},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    celery_app.send_task(
        "documents.process_bulk_zip",
        kwargs={"batch_id": str(batch.id), "zip_path": pass_zip_path, "mode": mode},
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
        "message": "ZIP archive queued for 3-tier matching & SHA-256 upload.",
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
    await _ensure_batch_access_async(db, batch=batch, principal=principal)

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
                "relative_folder": a.relative_folder,
                "original_filename": PurePosixPath(a.entry_name.replace("\\", "/")).name,
                "doc_type": a.detected_doc_type,
                "doc_type_label": a.doc_type_label,
                "pdf_text_verified": a.pdf_text_verified,
                "mime_type": mimetypes.guess_type(a.entry_name)[0] or "application/pdf",
                "matched_loan_id": a.matched_loan_id,
                "matched_row_id": str(a.matched_row_id) if a.matched_row_id else None,
                "matched_case_id": str(a.matched_case_id) if a.matched_case_id else None,
                "vault_document_id": str(a.vault_document_id) if a.vault_document_id else None,
                "sha256_hash": a.sha256_hash,
                "file_size_bytes": a.bytes_size,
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
    await _ensure_batch_access_async(db, batch=batch, principal=principal)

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

    configure_cloudinary()
    signed_url = generate_signed_url(
        public_id=art.cloudinary_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        as_attachment=False,
    )
    return {
        "artifact_id": str(art.id),
        "original_filename": PurePosixPath(art.entry_name.replace("\\", "/")).name,
        "doc_type_label": art.doc_type_label,
        "mime_type": mimetypes.guess_type(art.entry_name)[0] or "application/pdf",
        "sha256_hash": art.sha256_hash,
        "preview_url": signed_url,
    }