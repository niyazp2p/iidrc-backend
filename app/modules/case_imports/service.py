import csv
import io
import mimetypes
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import phonenumbers
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.audit import AuditEvent, write_audit_log_async, write_audit_log_sync
from app.core.cloudinary_storage import (
    build_import_folder,
    delete_asset_sync,
    generate_signed_url,
    sanitize_filename,
    upload_bytes_async,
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
from app.core.id_generator import (
    next_batch_code,
    next_case_number_sync,
    next_folder_code,
    next_folder_code_sync,
    next_sequence_value_sync,
)
from app.core.logging import get_logger
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.security import compute_bytes_sha256
from app.core.time_utils import current_year_ist, format_ist, now_ist, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.arbitrators.models import (
    ArbitratorAssignment,
    ArbitratorAssignmentStatus,
)
from app.modules.auth.dependencies import RequestMeta
from app.modules.case_imports import emails as import_emails
from app.modules.case_imports.models import (
    BatchZipStatus,
    BulkCaseFolder,
    BulkFolderStatus,
    BulkZipArtifact,
    BulkZipArtifactStatus,
    BulkZipDocType,
    CaseImportBatch,
    CaseImportBatchStatus,
    CaseImportFileFormat,
    CaseImportMessage,
    CaseImportRow,
    CaseImportRowStatus,
    CaseImportSourceType,
    RowPdfMatchStatus,
)
from app.modules.case_imports.schemas import (
    BatchActionResponse,
    BatchVerificationReportResponse,
    BulkCaseFolderAssignRequest,
    BulkCaseFolderAssignResponse,
    BulkCaseFolderCreateRequest,
    BulkCaseFolderDetailResponse,
    BulkCaseFolderListResponse,
    BulkCaseFolderSummary,
    BulkZipArtifactItem,
    ConfirmBatchRequest,
    ConfirmBatchResponse,
    FolderAssigneeBrief,
    ImportBatchCreateResponse,
    ImportBatchListResponse,
    ImportBatchSummary,
    ImportErrorDetail,
    ImportMessageCreateRequest,
    ImportMessageListResponse,
    ImportMessageResponse,
    ImportRowListResponse,
    ImportRowPatchRequest,
    ImportRowResponse,
    NormalizedImportRow,
    OrgBulkRequestResubmitResponse,
    RevalidateResponse,
    VerificationDiscrepancyRow,
)
from app.modules.cases.models import (
    AssignmentRole,
    Case,
    CaseManagerAssignment,
    CaseParty,
    CaseStatus,
    CaseStatusHistory,
    PartyRole,
)
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.jobs.service import create_job_record_async
from app.modules.platform_users.models import (
    ArbitratorProfile,
    ClientOrg,
    EmpanelmentStatus,
)
from app.modules.vault.models import CaseDocument, DocumentVisibility
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.modules.case_imports.service")

_LOCAL_FALLBACK_DIR = Path("/tmp/iidrc_imports")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

_CONFIRM_CHUNK_SIZE = 100
_REQUIRED_CORE_HEADERS = (
    "respondent_name",
    "respondent_email",
    "respondent_phone",
    "respondent_address",
    "loan_id",
)

# Maps normalized Excel/CSV header names (Sheet1 screenshot + legacy Phase 5) -> canonical keys
_HEADER_ALIASES: dict[str, str] = {
    # Primary Borrower / Respondent
    "name_of_the_borrower": "respondent_name",
    "name_of_borrower": "respondent_name",
    "borrower_name": "respondent_name",
    "borrowers_name": "respondent_name",
    "respondent_name": "respondent_name",
    "respondent_full_name": "respondent_name",
    # Borrower Email
    "borrowers_email": "respondent_email",
    "borrower_email": "respondent_email",
    "borrowers_email_id": "respondent_email",
    "borrower_email_id": "respondent_email",
    "respondent_email": "respondent_email",
    "email": "respondent_email",
    # Borrower Phone
    "borrowers_number": "respondent_phone",
    "borrower_number": "respondent_phone",
    "borrowers_phone": "respondent_phone",
    "borrower_phone": "respondent_phone",
    "borrowers_mobile": "respondent_phone",
    "borrower_mobile": "respondent_phone",
    "respondent_phone": "respondent_phone",
    "phone": "respondent_phone",
    "mobile": "respondent_phone",
    "contact_number": "respondent_phone",
    # Borrower Address
    "borrowers_address": "respondent_address",
    "borrower_address": "respondent_address",
    "respondent_address": "respondent_address",
    "address": "respondent_address",
    # Loan ID
    "loan_id": "loan_id",
    "loan_no": "loan_id",
    "loan_number": "loan_id",
    "loan_account_no": "loan_id",
    "loan_account_number": "loan_id",
    "lan": "loan_id",
    # Co-borrower 1 (optional)
    "name_of_the_co_borrower_1": "co_borrower_1_name",
    "name_of_co_borrower_1": "co_borrower_1_name",
    "co_borrower_1_name": "co_borrower_1_name",
    "co_borrower_name": "co_borrower_1_name",
    "co_borrower_1": "co_borrower_1_name",
    "co_borrowers_email1": "co_borrower_1_email",
    "co_borrowers_email_1": "co_borrower_1_email",
    "co_borrower_1_email": "co_borrower_1_email",
    "co_borrower_email1": "co_borrower_1_email",
    "co_borrower_email": "co_borrower_1_email",
    "co_borrowers_number_1": "co_borrower_1_phone",
    "co_borrowers_number1": "co_borrower_1_phone",
    "co_borrower_1_number": "co_borrower_1_phone",
    "co_borrower_1_phone": "co_borrower_1_phone",
    "co_borrower_phone": "co_borrower_1_phone",
    # Extended / Legacy Phase 5 fields (optional)
    "title": "title",
    "case_title": "title",
    "dispute_category": "dispute_category",
    "category": "dispute_category",
    "claim_amount": "claim_amount",
    "claim_amount_inr": "claim_amount",
    "amount": "claim_amount",
    "interest_rate": "interest_rate",
    "currency": "currency",
    "claimant_name": "claimant_name",
    "claimant_email": "claimant_email",
    "claimant_phone": "claimant_phone",
    "agreement_date": "agreement_date",
    "default_date": "default_date",
    "default_date_yyyy_mm_dd": "default_date",
    "description": "description",
    "remarks": "description",
}

_HEADER_DISPLAY_LABELS: dict[str, str] = {
    "respondent_name": "Name of the Borrower *",
    "respondent_email": "Borrower's Email *",
    "respondent_phone": "Borrower's Number *",
    "respondent_address": "Borrower's Address *",
    "loan_id": "Loan ID *",
    "co_borrower_1_name": "Name of the Co-borrower 1",
    "co_borrower_1_email": "Co-borrower's Email1",
    "co_borrower_1_phone": "Co-borrower's Number 1",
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

_STAFF_BATCH_READ_PERMS = ("imports:batch:read", "imports:batch:confirm")
_CONFIRM_BLOCKED_STATUSES = {
    CaseImportBatchStatus.SUBMITTED.value,
    CaseImportBatchStatus.PARSING.value,
    CaseImportBatchStatus.CONFIRMING.value,
    CaseImportBatchStatus.COMPLETED.value,
    CaseImportBatchStatus.REJECTED.value,
    CaseImportBatchStatus.ARCHIVED.value,
}
_RESUBMIT_ALLOWED_STATUSES = {
    CaseImportBatchStatus.CHANGES_REQUESTED.value,
    CaseImportBatchStatus.HAS_ERRORS.value,
}
_REQUEST_CHANGES_ALLOWED_STATUSES = {
    CaseImportBatchStatus.SUBMITTED.value,
    CaseImportBatchStatus.VALIDATED.value,
    CaseImportBatchStatus.HAS_ERRORS.value,
    CaseImportBatchStatus.UNDER_REVIEW.value,
}


# ---------------------------------------------------------------------------
# Internal Helpers: Normalization, Parsing, Validation
# ---------------------------------------------------------------------------


def _normalize_header(raw: Any) -> str:
    if raw is None:
        return ""
    s = str(raw).strip().lower()
    s = s.replace("\u2019", "").replace("'", "").replace("*", "")
    s = _NON_ALNUM_RE.sub("_", s).strip("_")
    return _HEADER_ALIASES.get(s, s)


def _cell_to_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val))
        return f"{val:.4f}".rstrip("0").rstrip(".")
    if isinstance(val, Decimal):
        return format(val.normalize(), "f")
    return str(val).strip()


def _parse_optional_decimal(raw: Any) -> tuple[Decimal | None, str | None]:
    s = _cell_to_str(raw)
    if not s:
        return None, None
    cleaned = re.sub(r"^(?:INR|RS\.?|₹)\s*", "", s, flags=re.IGNORECASE).replace(",", "").strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None, f"Invalid numeric amount '{s}'."
    if dec.is_nan() or dec.is_infinite():
        return None, "Amount must be a finite number."
    if dec < 0:
        return None, "Amount cannot be negative."
    return dec.quantize(Decimal("0.01")), None


def _parse_optional_date(raw: Any) -> tuple[str | None, str | None]:
    s = _cell_to_str(raw)
    if not s:
        return None, None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date().isoformat(), None
        except ValueError:
            continue
    return None, f"Invalid date '{s}' (expected YYYY-MM-DD or DD/MM/YYYY)."


def _normalize_phone_in(raw: Any) -> tuple[str | None, str | None]:
    s = _cell_to_str(raw)
    if not s:
        return None, None
    try:
        parsed = phonenumbers.parse(s, "IN")
        if not phonenumbers.is_valid_number(parsed):
            return None, f"Invalid phone number '{s}'."
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164), None
    except phonenumbers.NumberParseException:
        return None, f"Invalid phone number '{s}'."


def _parse_rows_from_bytes(
    data: bytes, file_format: str
) -> tuple[list[str], set[str], list[tuple[int, dict[str, str]]]]:
    """
    Reads Sheet1 (fallback: Cases -> first worksheet) for XLSX or UTF-8 CSV.
    Returns (raw_headers, canonical_header_set, [(excel_row_number, canonical_dict), ...]).
    """
    raw_headers: list[str] = []
    canonical_headers: list[str] = []
    parsed_rows: list[tuple[int, dict[str, str]]] = []

    if file_format == CaseImportFileFormat.XLSX.value:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        try:
            target_ws = None
            lower_map = {name.strip().lower(): name for name in wb.sheetnames}
            if "sheet1" in lower_map:
                target_ws = wb[lower_map["sheet1"]]
            elif "cases" in lower_map:
                target_ws = wb[lower_map["cases"]]
            else:
                target_ws = wb.worksheets[0]

            rows_iter = target_ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            if not header_row:
                return [], set(), []

            raw_headers = [_cell_to_str(c) for c in header_row]
            canonical_headers = [_normalize_header(c) for c in header_row]

            for row_idx, row_vals in enumerate(rows_iter, start=2):
                if row_vals is None:
                    continue
                row_dict: dict[str, str] = {}
                has_any = False
                for col_i, cell_val in enumerate(row_vals):
                    if col_i >= len(canonical_headers):
                        break
                    key = canonical_headers[col_i]
                    if not key:
                        continue
                    sval = _cell_to_str(cell_val)
                    if sval:
                        has_any = True
                    row_dict[key] = sval
                if has_any:
                    parsed_rows.append((row_idx, row_dict))
        finally:
            wb.close()
    else:
        try:
            text_data = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text_data = data.decode("latin-1", errors="replace")
        reader = csv.reader(io.StringIO(text_data))
        header_row = next(reader, None)
        if not header_row:
            return [], set(), []
        raw_headers = [_cell_to_str(c) for c in header_row]
        canonical_headers = [_normalize_header(c) for c in header_row]
        for row_idx, row_vals in enumerate(reader, start=2):
            if not row_vals:
                continue
            row_dict = {}
            has_any = False
            for col_i, cell_val in enumerate(row_vals):
                if col_i >= len(canonical_headers):
                    break
                key = canonical_headers[col_i]
                if not key:
                    continue
                sval = _cell_to_str(cell_val)
                if sval:
                    has_any = True
                row_dict[key] = sval
            if has_any:
                parsed_rows.append((row_idx, row_dict))

    canonical_set = {h for h in canonical_headers if h}
    return raw_headers, canonical_set, parsed_rows


def _validate_single_row(
    raw: dict[str, Any],
    *,
    org_name: str | None,
    seen_loan_ids: set[str],
    existing_db_loan_ids: set[str],
) -> tuple[str, dict[str, Any] | None, list[dict[str, str]]]:
    errors: list[dict[str, str]] = []

    def _get(key: str) -> str:
        return _cell_to_str(raw.get(key))

    respondent_name = _get("respondent_name")
    respondent_email = _get("respondent_email").lower()
    respondent_phone_raw = _get("respondent_phone")
    respondent_address = _get("respondent_address")
    loan_id = _get("loan_id").upper()

    if len(respondent_name) < 2:
        errors.append({"field": "respondent_name", "message": "Borrower name is required."})
    if not respondent_email or not _EMAIL_RE.match(respondent_email):
        errors.append({"field": "respondent_email", "message": "Valid borrower email is required."})

    respondent_phone, phone_err = _normalize_phone_in(respondent_phone_raw)
    if not respondent_phone_raw:
        errors.append({"field": "respondent_phone", "message": "Borrower phone number is required."})
    elif phone_err:
        errors.append({"field": "respondent_phone", "message": phone_err})

    if not respondent_address:
        errors.append({"field": "respondent_address", "message": "Borrower address is required."})

    if not loan_id:
        errors.append({"field": "loan_id", "message": "Loan ID is required."})
    elif len(loan_id) > 100:
        errors.append({"field": "loan_id", "message": "Loan ID exceeds 100 characters."})
    else:
        if loan_id in seen_loan_ids:
            errors.append({"field": "loan_id", "message": f"Duplicate Loan ID '{loan_id}' in this file."})
        elif loan_id in existing_db_loan_ids:
            errors.append(
                {"field": "loan_id", "message": f"An active case already exists for Loan ID '{loan_id}'."}
            )
        seen_loan_ids.add(loan_id)

    # Optional Co-borrower 1
    co_name = _get("co_borrower_1_name") or None
    co_email = _get("co_borrower_1_email").lower() or None
    co_phone_raw = _get("co_borrower_1_phone") or None
    co_phone: str | None = None

    if (co_email or co_phone_raw) and not co_name:
        errors.append(
            {
                "field": "co_borrower_1_name",
                "message": "Co-borrower name is required when co-borrower email or phone is provided.",
            }
        )
    if co_email and not _EMAIL_RE.match(co_email):
        errors.append({"field": "co_borrower_1_email", "message": f"Invalid co-borrower email '{co_email}'."})
    if co_phone_raw:
        co_phone, co_phone_err = _normalize_phone_in(co_phone_raw)
        if co_phone_err:
            errors.append({"field": "co_borrower_1_phone", "message": co_phone_err})

    # Optional claim/dispute fields
    claim_amount, amt_err = _parse_optional_decimal(raw.get("claim_amount"))
    if amt_err:
        errors.append({"field": "claim_amount", "message": amt_err})

    interest_rate, rate_err = _parse_optional_decimal(raw.get("interest_rate"))
    if rate_err:
        errors.append({"field": "interest_rate", "message": rate_err})
    elif interest_rate is not None and interest_rate > Decimal("100"):
        errors.append({"field": "interest_rate", "message": "Interest rate cannot exceed 100%."})

    agreement_date, agr_err = _parse_optional_date(raw.get("agreement_date"))
    if agr_err:
        errors.append({"field": "agreement_date", "message": agr_err})

    default_date, def_err = _parse_optional_date(raw.get("default_date"))
    if def_err:
        errors.append({"field": "default_date", "message": def_err})

    claimant_email = _get("claimant_email").lower() or None
    if claimant_email and not _EMAIL_RE.match(claimant_email):
        errors.append({"field": "claimant_email", "message": f"Invalid claimant email '{claimant_email}'."})

    claimant_phone: str | None = None
    claimant_phone_raw = _get("claimant_phone")
    if claimant_phone_raw:
        claimant_phone, cp_err = _normalize_phone_in(claimant_phone_raw)
        if cp_err:
            errors.append({"field": "claimant_phone", "message": cp_err})

    if errors:
        return CaseImportRowStatus.INVALID.value, None, errors

    claimant_name = _get("claimant_name") or org_name or "Claimant"
    title = _get("title") or f"{claimant_name} vs. {respondent_name}"
    dispute_category = _get("dispute_category") or "Arbitration"
    currency = (_get("currency") or "INR").upper()[:3]

    normalized = NormalizedImportRow(
        title=title[:240],
        dispute_category=dispute_category[:80],
        loan_id=loan_id,
        claim_amount=claim_amount,
        interest_rate=interest_rate,
        currency=currency,
        claimant_name=claimant_name[:160],
        claimant_email=claimant_email,
        claimant_phone=claimant_phone,
        respondent_name=respondent_name[:160],
        respondent_email=respondent_email,
        respondent_phone=respondent_phone,
        respondent_address=respondent_address,
        co_borrower_1_name=co_name[:160] if co_name else None,
        co_borrower_1_email=co_email,
        co_borrower_1_phone=co_phone,
        agreement_date=agreement_date,
        default_date=default_date,
        description=_get("description") or None,
    )
    return (
        CaseImportRowStatus.VALID.value,
        normalized.model_dump(mode="json"),
        [],
    )


# ---------------------------------------------------------------------------
# Template Generator (Styled Sheet1 + Instructions)
# ---------------------------------------------------------------------------


def build_import_template_xlsx(*, mode: str = "simple") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    headers = [
        "Name of the Borrower *",
        "Borrower's Email *",
        "Borrower's Number *",
        "Borrower's Address *",
        "Loan ID *",
        "Name of the Co-borrower 1",
        "Co-borrower's Email1",
        "Co-borrower's Number 1",
    ]
    sample_row = [
        "Rohan Sharma",
        "rohan.sharma@example.com",
        "9876543210",
        "14 MG Road, New Delhi 110001",
        "LN100234",
        "Priya Sharma",
        "priya.sharma@example.com",
        "9876543211",
    ]
    if mode.lower() == "full":
        headers.extend(
            [
                "Claim Amount (INR)",
                "Interest Rate (%)",
                "Dispute Category",
                "Agreement Date (YYYY-MM-DD)",
                "Default Date (YYYY-MM-DD)",
                "Description",
            ]
        )
        sample_row.extend(
            [
                250000.00,
                14.5,
                "NBFC Loan Recovery",
                "2024-06-15",
                "2026-08-01",
                "Sample retail loan default entry",
            ]
        )

    header_fill = PatternFill(start_color="111827", end_color="111827", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = 28

    ws.append(sample_row)
    ws.row_dimensions[1].height = 28
    ws.freeze_panes = "A2"

    # Instructions sheet
    info = wb.create_sheet("Instructions")
    info.column_dimensions["A"].width = 32
    info.column_dimensions["B"].width = 72
    rows_info = [
        ("Sheet Name", "Keep case data on Sheet1. Columns marked with * are required."),
        ("Claim Amount", "Optional during organization intake; Admin can fill inline before/after confirmation."),
        ("ZIP Naming Convention", "Name PDFs starting with the exact Loan ID followed by _ or - (e.g., LN100234_LoanAgreement.pdf, LN100234_SOA.pdf, LN100234_KYC.pdf)."),
        ("Allowed Document Types", ".pdf, .jpg, .jpeg, .png, .docx (max 200 MB ZIP archive)."),
        ("Co-borrower Fields", "Optional. If Email1 or Number 1 is entered, Name of the Co-borrower 1 is required."),
        ("Phone Numbers", "10-digit Indian mobile numbers or E.164 format (+91...)."),
    ]
    info.append(["Topic", "Rule"])
    for r in rows_info:
        info.append(list(r))

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Storage Staging & Cleanup Helpers
# ---------------------------------------------------------------------------


def _cleanup_storage_ref(public_id: str | None, url: str | None) -> None:
    if url and url.startswith("local://"):
        try:
            Path(url.removeprefix("local://")).unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"Failed removing local staged file {url}: {exc}")
        return
    if public_id:
        delete_asset_sync(
            public_id=public_id,
            resource_type="raw",
            delivery_type="authenticated",
        )


def _download_staged_bytes_sync(storage_public_id: str | None, storage_url: str | None) -> bytes:
    if storage_url and storage_url.startswith("local://"):
        p = Path(storage_url.removeprefix("local://"))
        if not p.is_file():
            raise StorageError(f"Staged import file not found locally: {p.name}")
        return p.read_bytes()
    if not storage_public_id:
        raise StorageError("Import file storage reference is missing.")
    signed = generate_signed_url(
        public_id=storage_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        as_attachment=True,
    )
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        resp = client.get(signed)
        resp.raise_for_status()
        return resp.content


async def _stage_spreadsheet_async(
    *,
    batch_id: uuid.UUID,
    batch_code: str,
    file_name: str,
    data: bytes,
) -> tuple[str | None, str, str]:
    """Returns (public_id, url, file_format)."""
    ext = Path(file_name).suffix.lower()
    if ext not in {".xlsx", ".csv"}:
        raise ValidationDomainError("Only .xlsx or .csv files are supported.")
    max_mb = int(getattr(settings, "MAX_UPLOAD_SIZE_MB", 25))
    if not data:
        raise ValidationDomainError("Uploaded spreadsheet is empty.")
    if len(data) > max_mb * 1024 * 1024:
        raise ValidationDomainError(f"Spreadsheet exceeds maximum size of {max_mb} MB.")

    file_format = (
        CaseImportFileFormat.XLSX.value if ext == ".xlsx" else CaseImportFileFormat.CSV.value
    )
    safe_name = sanitize_filename(file_name)
    try:
        asset = await upload_bytes_async(
            data=data,
            filename=safe_name,
            folder=build_import_folder(batch_code),
            delivery_type="authenticated",
            force_raw=True,
            max_mb=max_mb,
        )
        return asset.public_id, asset.secure_url, file_format
    except StorageError:
        _LOCAL_FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
        local_path = _LOCAL_FALLBACK_DIR / f"{batch_id}_{safe_name}"
        local_path.write_bytes(data)
        logger.warning(f"Cloudinary upload failed for {safe_name}; staged locally at {local_path}")
        return None, f"local://{local_path}", file_format


async def _stage_zip_async(
    *,
    batch_id: uuid.UUID,
    batch_code: str,
    zip_file_name: str,
    data: bytes,
) -> tuple[str | None, str]:
    """Validates ZIP magic bytes + size cap and stages to shared disk / Cloudinary / local fallback."""
    ext = Path(zip_file_name).suffix.lower()
    if ext != ".zip":
        raise ValidationDomainError("Documents archive must be a .zip file.")
    max_zip_mb = int(getattr(settings, "MAX_ZIP_UPLOAD_MB", 200))
    if not data:
        raise ValidationDomainError("Uploaded ZIP archive is empty.")
    if len(data) > max_zip_mb * 1024 * 1024:
        raise ValidationDomainError(f"ZIP archive exceeds maximum size of {max_zip_mb} MB.")
    if len(data) < 4 or data[:4] not in _ZIP_MAGIC_PREFIXES:
        raise ValidationDomainError("Uploaded file is not a valid ZIP archive.")

    safe_name = sanitize_filename(zip_file_name)
    staging_dir = getattr(settings, "BULK_ZIP_STAGING_DIR", None)
    if staging_dir:
        out_dir = Path(staging_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"{batch_id}_{safe_name}"
        dest.write_bytes(data)
        return None, f"local://{dest}"

    try:
        asset = await upload_bytes_async(
            data=data,
            filename=safe_name,
            folder=f"{build_import_folder(batch_code)}/raw_zip",
            delivery_type="authenticated",
            force_raw=True,
            max_mb=max_zip_mb,
        )
        return asset.public_id, asset.secure_url
    except StorageError:
        _LOCAL_FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
        dest = _LOCAL_FALLBACK_DIR / f"{batch_id}_{safe_name}"
        dest.write_bytes(data)
        logger.warning(f"Cloudinary raw ZIP staging failed for {safe_name}; staged locally at {dest}")
        return None, f"local://{dest}"


# ---------------------------------------------------------------------------
# Role / Tenant Access & Assignee Validation Helpers
# ---------------------------------------------------------------------------


def _is_platform_staff_reader(principal: AuthenticatedPrincipal) -> bool:
    return principal.is_super_admin or any(
        principal.has_permission(p) for p in _STAFF_BATCH_READ_PERMS
    )


async def _ensure_can_access_batch(
    db: AsyncSession,
    *,
    batch: CaseImportBatch,
    principal: AuthenticatedPrincipal,
) -> None:
    if _is_platform_staff_reader(principal):
        return
    if principal.has_any_role(RoleCode.ARBITRATOR):
        raise ForbiddenError(
            "Arbitrators cannot access bulk intake batches.",
            code="ARBITRATOR_BULK_BLOCKED",
        )
    if principal.has_any_role(RoleCode.CASE_MANAGER):
        if batch.folder_id is None:
            raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
        folder = await db.get(BulkCaseFolder, batch.folder_id)
        if folder is None or folder.assigned_case_manager_id != principal.user_id:
            raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
        return
    if principal.has_any_role(RoleCode.CLAIMANT):
        if (
            principal.claimant_org_id is None
            or batch.client_org_id != principal.claimant_org_id
        ):
            raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
        return
    raise ForbiddenError("Not authorized to access this import batch.")


async def _validate_case_manager_async(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if user is None or user.status != UserStatus.ACTIVE.value:
        raise ValidationDomainError("Selected Case Manager is not an active account.")
    roles = set(
        (
            await db.execute(
                select(Role.code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == user.id)
            )
        )
        .scalars()
        .all()
    )
    if RoleCode.CASE_MANAGER.value not in roles:
        raise ValidationDomainError("Selected user does not hold the CASE_MANAGER role.")
    return user


async def _validate_arbitrator_async(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if user is None or user.status != UserStatus.ACTIVE.value:
        raise ValidationDomainError("Selected Arbitrator is not an active account.")
    roles = set(
        (
            await db.execute(
                select(Role.code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == user.id)
            )
        )
        .scalars()
        .all()
    )
    if RoleCode.ARBITRATOR.value not in roles:
        raise ValidationDomainError("Selected user does not hold the ARBITRATOR role.")
    profile = (
        await db.execute(
            select(ArbitratorProfile).where(ArbitratorProfile.user_id == user.id)
        )
    ).scalar_one_or_none()
    if profile is not None and (
        not profile.is_active
        or profile.empanelment_status != EmpanelmentStatus.ACTIVE.value
    ):
        raise ValidationDomainError("Selected Arbitrator is not actively empanelled.")
    return user


async def _fetch_staff_admin_emails_async(db: AsyncSession) -> list[str]:
    rows = (
        await db.execute(
            select(User.email)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(
                Role.code.in_([RoleCode.SUPER_ADMIN.value, RoleCode.ADMIN.value]),
                User.status == UserStatus.ACTIVE.value,
                User.email.is_not(None),
            )
        )
    ).scalars().all()
    return list(dict.fromkeys(e.strip().lower() for e in rows if e and e.strip()))


async def _fetch_org_contact_emails_async(
    db: AsyncSession, batch: CaseImportBatch
) -> tuple[str, str, list[str]]:
    recipient_name = "Client Team"
    org_name = "Your Organization"
    emails: list[str] = []

    uploader = await db.get(User, batch.uploaded_by_id)
    if uploader is not None:
        recipient_name = uploader.full_name
        if uploader.email:
            emails.append(uploader.email)
    if batch.client_org_id is not None:
        org = await db.get(ClientOrg, batch.client_org_id)
        if org is not None:
            org_name = org.name
            if org.primary_contact_email:
                emails.append(org.primary_contact_email)
    return recipient_name, org_name, list(dict.fromkeys(e.strip().lower() for e in emails if e))


def _enqueue_celery_safely(
    *,
    task_name: str,
    queue_name: str,
    task_id: str,
    kwargs: dict[str, Any],
) -> bool:
    try:
        celery_app.send_task(
            task_name,
            kwargs=kwargs,
            queue=queue_name,
            task_id=task_id,
        )
        return True
    except Exception as exc:
        logger.warning(f"Failed to enqueue Celery task {task_name} ({task_id}): {exc}")
        return False


# ---------------------------------------------------------------------------
# Summary Hydrators
# ---------------------------------------------------------------------------


async def _hydrate_batch_summaries(
    db: AsyncSession, batches: list[CaseImportBatch]
) -> list[ImportBatchSummary]:
    if not batches:
        return []
    org_ids = {b.client_org_id for b in batches if b.client_org_id is not None}
    folder_ids = {b.folder_id for b in batches if b.folder_id is not None}
    user_ids = {b.uploaded_by_id for b in batches if b.uploaded_by_id is not None}

    org_map: dict[uuid.UUID, tuple[str, str]] = {}
    if org_ids:
        for oid, oname, ocode in (
            await db.execute(
                select(ClientOrg.id, ClientOrg.name, ClientOrg.code).where(
                    ClientOrg.id.in_(org_ids)
                )
            )
        ).all():
            org_map[oid] = (oname, ocode)

    folder_map: dict[uuid.UUID, tuple[str, str]] = {}
    if folder_ids:
        for fid, fcode, fname in (
            await db.execute(
                select(
                    BulkCaseFolder.id, BulkCaseFolder.folder_code, BulkCaseFolder.name
                ).where(BulkCaseFolder.id.in_(folder_ids))
            )
        ).all():
            folder_map[fid] = (fcode, fname)

    user_map: dict[uuid.UUID, str] = {}
    if user_ids:
        for uid, uname in (
            await db.execute(select(User.id, User.full_name).where(User.id.in_(user_ids)))
        ).all():
            user_map[uid] = uname

    items: list[ImportBatchSummary] = []
    for b in batches:
        org_info = org_map.get(b.client_org_id) if b.client_org_id else None
        fld_info = folder_map.get(b.folder_id) if b.folder_id else None
        items.append(
            ImportBatchSummary(
                id=b.id,
                batch_code=b.batch_code,
                client_org_id=b.client_org_id,
                client_org_name=org_info[0] if org_info else None,
                client_org_code=org_info[1] if org_info else None,
                folder_id=b.folder_id,
                folder_code=fld_info[0] if fld_info else None,
                folder_name=fld_info[1] if fld_info else None,
                uploaded_by_id=b.uploaded_by_id,
                uploaded_by_name=user_map.get(b.uploaded_by_id),
                source_type=CaseImportSourceType(b.source_type),
                file_name=b.file_name,
                file_format=CaseImportFileFormat(b.file_format),
                zip_file_name=b.zip_file_name,
                zip_status=BatchZipStatus(b.zip_status),
                missing_pdf_count=b.missing_pdf_count,
                orphan_pdf_count=b.orphan_pdf_count,
                status=CaseImportBatchStatus(b.status),
                total_rows=b.total_rows,
                valid_rows=b.valid_rows,
                invalid_rows=b.invalid_rows,
                created_cases_count=b.created_cases_count,
                error_summary=b.error_summary,
                submitted_at=b.submitted_at,
                reviewed_by_id=b.reviewed_by_id,
                reviewed_at=b.reviewed_at,
                rejection_reason=b.rejection_reason,
                archived_at=b.archived_at,
                archived_by_id=b.archived_by_id,
                restore_reason=b.restore_reason,
                job_id=b.job_id,
                created_at=b.created_at,
                updated_at=b.updated_at,
            )
        )
    return items


async def _hydrate_folder_summaries(
    db: AsyncSession, folders: list[BulkCaseFolder]
) -> list[BulkCaseFolderSummary]:
    if not folders:
        return []
    folder_ids = [f.id for f in folders]
    org_ids = {f.client_org_id for f in folders}
    user_ids = {
        uid
        for f in folders
        for uid in (f.assigned_case_manager_id, f.assigned_arbitrator_id)
        if uid is not None
    }

    org_map: dict[uuid.UUID, tuple[str, str]] = {}
    for oid, oname, ocode in (
        await db.execute(
            select(ClientOrg.id, ClientOrg.name, ClientOrg.code).where(
                ClientOrg.id.in_(org_ids)
            )
        )
    ).all():
        org_map[oid] = (oname, ocode)

    user_map: dict[uuid.UUID, FolderAssigneeBrief] = {}
    if user_ids:
        for uid, fname, scode, email in (
            await db.execute(
                select(User.id, User.full_name, User.staff_code, User.email).where(
                    User.id.in_(user_ids)
                )
            )
        ).all():
            user_map[uid] = FolderAssigneeBrief(
                user_id=uid, full_name=fname, staff_code=scode, email=email
            )

    batch_counts: dict[uuid.UUID, int] = dict(
        (
            await db.execute(
                select(CaseImportBatch.folder_id, func.count(CaseImportBatch.id))
                .where(CaseImportBatch.folder_id.in_(folder_ids))
                .group_by(CaseImportBatch.folder_id)
            )
        ).all()
    )
    case_counts: dict[uuid.UUID, int] = dict(
        (
            await db.execute(
                select(Case.bulk_folder_id, func.count(Case.id))
                .where(
                    Case.bulk_folder_id.in_(folder_ids),
                    Case.is_deleted.is_(False),
                )
                .group_by(Case.bulk_folder_id)
            )
        ).all()
    )

    items: list[BulkCaseFolderSummary] = []
    for f in folders:
        org_info = org_map.get(f.client_org_id)
        items.append(
            BulkCaseFolderSummary(
                id=f.id,
                folder_code=f.folder_code,
                name=f.name,
                client_org_id=f.client_org_id,
                client_org_name=org_info[0] if org_info else None,
                client_org_code=org_info[1] if org_info else None,
                created_by_id=f.created_by_id,
                assigned_case_manager=(
                    user_map.get(f.assigned_case_manager_id)
                    if f.assigned_case_manager_id
                    else None
                ),
                assigned_arbitrator=(
                    user_map.get(f.assigned_arbitrator_id)
                    if f.assigned_arbitrator_id
                    else None
                ),
                status=BulkFolderStatus(f.status),
                notes=f.notes,
                batch_count=int(batch_counts.get(f.id, 0)),
                case_count=int(case_counts.get(f.id, 0)),
                created_at=f.created_at,
                updated_at=f.updated_at,
            )
        )
    return items


# ---------------------------------------------------------------------------
# Upload / Org Request / Resubmit Services
# ---------------------------------------------------------------------------


async def upload_admin_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    file_name: str,
    file_bytes: bytes,
    client_org_id: uuid.UUID | None,
    meta: RequestMeta,
) -> ImportBatchCreateResponse:
    if client_org_id is not None:
        org = await db.get(ClientOrg, client_org_id)
        if org is None:
            raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    batch_id = uuid.uuid4()
    batch_code = await next_batch_code(db)
    public_id, storage_url, file_format = await _stage_spreadsheet_async(
        batch_id=batch_id,
        batch_code=batch_code,
        file_name=file_name,
        data=file_bytes,
    )

    task_id = str(uuid.uuid4())
    job = await create_job_record_async(
        db,
        celery_task_id=task_id,
        job_type="IMPORT_PARSE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="case_import_batch",
        entity_id=str(batch_id),
        triggered_by_id=principal.user_id,
    )

    batch = CaseImportBatch(
        id=batch_id,
        batch_code=batch_code,
        client_org_id=client_org_id,
        uploaded_by_id=principal.user_id,
        source_type=CaseImportSourceType.ADMIN_DIRECT.value,
        file_name=sanitize_filename(file_name),
        file_format=file_format,
        storage_public_id=public_id,
        storage_url=storage_url,
        zip_status=BatchZipStatus.NONE.value,
        status=CaseImportBatchStatus.PARSING.value,
        job_id=job.id,
    )
    db.add(batch)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_UPLOADED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "batch_code": batch_code,
                "source_type": batch.source_type,
                "file_name": batch.file_name,
                "client_org_id": str(client_org_id) if client_org_id else None,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(batch)

    queued = _enqueue_celery_safely(
        task_name="imports.parse_and_validate_batch",
        queue_name=QueueName.IMPORTS.value,
        task_id=task_id,
        kwargs={"batch_id": str(batch.id), "trigger_zip_verify": False},
    )

    return ImportBatchCreateResponse(
        id=batch.id,
        batch_code=batch.batch_code,
        client_org_id=batch.client_org_id,
        folder_id=batch.folder_id,
        source_type=CaseImportSourceType(batch.source_type),
        file_name=batch.file_name,
        file_format=CaseImportFileFormat(batch.file_format),
        zip_file_name=batch.zip_file_name,
        zip_status=BatchZipStatus(batch.zip_status),
        status=CaseImportBatchStatus(batch.status),
        job_id=job.id,
        celery_task_id=task_id if queued else None,
        created_at=batch.created_at,
        message="Bulk import batch uploaded and queued for validation.",
    )


async def create_org_bulk_request(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    excel_file_name: str,
    excel_bytes: bytes,
    zip_file_name: str | None,
    zip_bytes: bytes | None,
    folder_title: str | None,
    notes: str | None,
    meta: RequestMeta,
) -> ImportBatchCreateResponse:
    if principal.claimant_org_id is None:
        raise ForbiddenError(
            "No claimant organization is bound to this account.",
            code="ORG_NOT_BOUND",
        )
    org = await db.get(ClientOrg, principal.claimant_org_id)
    if org is None or not org.is_active:
        raise ForbiddenError(
            "Organization is inactive or unavailable.",
            code="ORG_INACTIVE",
        )

    batch_id = uuid.uuid4()
    batch_code = await next_batch_code(db)
    excel_pub_id, excel_url, file_format = await _stage_spreadsheet_async(
        batch_id=batch_id,
        batch_code=batch_code,
        file_name=excel_file_name,
        data=excel_bytes,
    )

    has_zip = bool(zip_file_name and zip_bytes is not None)
    zip_pub_id: str | None = None
    zip_url: str | None = None
    clean_zip_name: str | None = None
    if has_zip and zip_file_name and zip_bytes is not None:
        clean_zip_name = sanitize_filename(zip_file_name)
        zip_pub_id, zip_url = await _stage_zip_async(
            batch_id=batch_id,
            batch_code=batch_code,
            zip_file_name=clean_zip_name,
            data=zip_bytes,
        )

    now = utcnow()
    task_id = str(uuid.uuid4())
    job = await create_job_record_async(
        db,
        celery_task_id=task_id,
        job_type="IMPORT_PARSE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="case_import_batch",
        entity_id=str(batch_id),
        triggered_by_id=principal.user_id,
    )

    batch = CaseImportBatch(
        id=batch_id,
        batch_code=batch_code,
        client_org_id=org.id,
        uploaded_by_id=principal.user_id,
        source_type=CaseImportSourceType.ORG_REQUEST.value,
        file_name=sanitize_filename(excel_file_name),
        file_format=file_format,
        storage_public_id=excel_pub_id,
        storage_url=excel_url,
        zip_file_name=clean_zip_name,
        zip_storage_public_id=zip_pub_id,
        zip_storage_url=zip_url,
        zip_status=BatchZipStatus.QUEUED.value if has_zip else BatchZipStatus.NONE.value,
        status=CaseImportBatchStatus.SUBMITTED.value,
        submitted_at=now,
        job_id=job.id,
    )
    db.add(batch)
    await db.flush()

    clean_notes = notes.strip() if notes and notes.strip() else None
    if folder_title and folder_title.strip():
        header_note = f"Requested folder label: {folder_title.strip()}"
        clean_notes = f"{header_note}\n\n{clean_notes}" if clean_notes else header_note

    if clean_notes:
        db.add(
            CaseImportMessage(
                batch_id=batch.id,
                sender_id=principal.user_id,
                sender_role_snapshot=str(principal.client_org_role or RoleCode.CLAIMANT.value),
                body=clean_notes,
                is_internal=False,
            )
        )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="ORG_BULK_REQUEST_SUBMITTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=str(principal.client_org_role or RoleCode.CLAIMANT.value),
            new_value={
                "batch_code": batch_code,
                "client_org_id": str(org.id),
                "org_code": org.code,
                "excel_file_name": batch.file_name,
                "has_zip": has_zip,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )

    staff_emails = await _fetch_staff_admin_emails_async(db)
    await db.commit()
    await db.refresh(batch)

    queued = _enqueue_celery_safely(
        task_name="imports.parse_and_validate_batch",
        queue_name=QueueName.IMPORTS.value,
        task_id=task_id,
        kwargs={"batch_id": str(batch.id), "trigger_zip_verify": has_zip},
    )

    import_emails.enqueue_bulk_request_received_email(
        to_emails=staff_emails,
        org_name=org.name,
        org_code=org.code,
        batch_code=batch.batch_code,
        submitted_by_name=principal.full_name,
        excel_file_name=batch.file_name,
        zip_file_name=batch.zip_file_name,
        submitted_at_ist=format_ist(now_ist()),
        batch_id=str(batch.id),
        notes=clean_notes,
    )

    return ImportBatchCreateResponse(
        id=batch.id,
        batch_code=batch.batch_code,
        client_org_id=batch.client_org_id,
        folder_id=batch.folder_id,
        source_type=CaseImportSourceType(batch.source_type),
        file_name=batch.file_name,
        file_format=CaseImportFileFormat(batch.file_format),
        zip_file_name=batch.zip_file_name,
        zip_status=BatchZipStatus(batch.zip_status),
        status=CaseImportBatchStatus(batch.status),
        job_id=job.id,
        celery_task_id=task_id if queued else None,
        created_at=batch.created_at,
        message="Bulk request submitted and queued for Excel/ZIP verification.",
    )


async def resubmit_org_bulk_request(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    excel_file_name: str | None,
    excel_bytes: bytes | None,
    zip_file_name: str | None,
    zip_bytes: bytes | None,
    notes: str | None,
    meta: RequestMeta,
) -> OrgBulkRequestResubmitResponse:
    if principal.claimant_org_id is None:
        raise ForbiddenError("No claimant organization bound to this account.", code="ORG_NOT_BOUND")

    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None or batch.client_org_id != principal.claimant_org_id:
        raise NotFoundError("Bulk request not found.", code="BATCH_NOT_FOUND")
    if batch.status not in _RESUBMIT_ALLOWED_STATUSES:
        raise ConflictError(
            f"Cannot resubmit batch in status '{batch.status}'. Allowed: CHANGES_REQUESTED, HAS_ERRORS.",
            code="RESUBMIT_NOT_ALLOWED",
        )

    replaced_excel = bool(excel_file_name and excel_bytes is not None)
    replaced_zip = bool(zip_file_name and zip_bytes is not None)
    if not replaced_excel and not replaced_zip:
        raise ValidationDomainError("Attach a replacement Excel/CSV and/or ZIP file to resubmit.")

    old_refs_to_cleanup: list[tuple[str | None, str | None]] = []

    if replaced_excel and excel_file_name and excel_bytes is not None:
        old_refs_to_cleanup.append((batch.storage_public_id, batch.storage_url))
        new_pub, new_url, new_fmt = await _stage_spreadsheet_async(
            batch_id=batch.id,
            batch_code=batch.batch_code,
            file_name=excel_file_name,
            data=excel_bytes,
        )
        batch.file_name = sanitize_filename(excel_file_name)
        batch.file_format = new_fmt
        batch.storage_public_id = new_pub
        batch.storage_url = new_url

        # Clear prior staging rows cleanly before re-parse
        old_rows = list(
            (await db.execute(select(CaseImportRow).where(CaseImportRow.batch_id == batch.id)))
            .scalars()
            .all()
        )
        for r in old_rows:
            await db.delete(r)
        batch.total_rows = 0
        batch.valid_rows = 0
        batch.invalid_rows = 0

    if replaced_zip and zip_file_name and zip_bytes is not None:
        old_refs_to_cleanup.append((batch.zip_storage_public_id, batch.zip_storage_url))
        clean_zip = sanitize_filename(zip_file_name)
        new_zip_pub, new_zip_url = await _stage_zip_async(
            batch_id=batch.id,
            batch_code=batch.batch_code,
            zip_file_name=clean_zip,
            data=zip_bytes,
        )
        # Remove only unpromoted artifacts (never touch promoted Vault documents)
        unpromoted = list(
            (
                await db.execute(
                    select(BulkZipArtifact).where(
                        BulkZipArtifact.batch_id == batch.id,
                        BulkZipArtifact.vault_document_id.is_(None),
                        BulkZipArtifact.matched_case_id.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for art in unpromoted:
            old_refs_to_cleanup.append((art.cloudinary_public_id, None))
            await db.delete(art)

        batch.zip_file_name = clean_zip
        batch.zip_storage_public_id = new_zip_pub
        batch.zip_storage_url = new_zip_url
        batch.zip_status = BatchZipStatus.QUEUED.value
        batch.missing_pdf_count = 0
        batch.orphan_pdf_count = 0
    elif batch.zip_status == BatchZipStatus.MATCHED.value:
        # Existing extracted artifacts will be re-matched against the new Excel rows
        batch.missing_pdf_count = 0
        batch.orphan_pdf_count = 0

    task_id = str(uuid.uuid4())
    job = await create_job_record_async(
        db,
        celery_task_id=task_id,
        job_type="IMPORT_PARSE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="case_import_batch",
        entity_id=str(batch.id),
        triggered_by_id=principal.user_id,
    )
    batch.status = CaseImportBatchStatus.SUBMITTED.value
    batch.error_summary = None
    batch.submitted_at = utcnow()
    batch.job_id = job.id

    if notes and notes.strip():
        db.add(
            CaseImportMessage(
                batch_id=batch.id,
                sender_id=principal.user_id,
                sender_role_snapshot=str(principal.client_org_role or RoleCode.CLAIMANT.value),
                body=f"[Resubmitted] {notes.strip()}",
                is_internal=False,
            )
        )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="ORG_BULK_REQUEST_RESUBMITTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=str(principal.client_org_role or RoleCode.CLAIMANT.value),
            new_value={
                "replaced_excel": replaced_excel,
                "replaced_zip": replaced_zip,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    staff_emails = await _fetch_staff_admin_emails_async(db)
    org = await db.get(ClientOrg, principal.claimant_org_id)
    await db.commit()

    # Delete superseded raw blobs strictly after DB commit
    for pub_id, url in old_refs_to_cleanup:
        _cleanup_storage_ref(pub_id, url)

    queued = _enqueue_celery_safely(
        task_name="imports.parse_and_validate_batch",
        queue_name=QueueName.IMPORTS.value,
        task_id=task_id,
        kwargs={
            "batch_id": str(batch.id),
            "trigger_zip_verify": replaced_zip,
        },
    )

    if org is not None:
        import_emails.enqueue_bulk_request_received_email(
            to_emails=staff_emails,
            org_name=org.name,
            org_code=org.code,
            batch_code=batch.batch_code,
            submitted_by_name=principal.full_name,
            excel_file_name=batch.file_name,
            zip_file_name=batch.zip_file_name,
            submitted_at_ist=format_ist(now_ist()),
            batch_id=str(batch.id),
            notes=notes.strip() if notes and notes.strip() else "Replacement files uploaded.",
        )

    return OrgBulkRequestResubmitResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        zip_status=BatchZipStatus(batch.zip_status),
        replaced_excel=replaced_excel,
        replaced_zip=replaced_zip,
        job_id=job.id,
        celery_task_id=task_id if queued else None,
        message="Replacement files received and queued for verification.",
    )


# ---------------------------------------------------------------------------
# Listings, Detail, Rows & Inline Editing
# ---------------------------------------------------------------------------


async def list_batches(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    source_type: CaseImportSourceType | None = None,
    status: CaseImportBatchStatus | None = None,
    client_org_id: uuid.UUID | None = None,
    folder_id: uuid.UUID | None = None,
    search: str | None = None,
    archived_only: bool = False,
    limit: int = 25,
    offset: int = 0,
) -> ImportBatchListResponse:
    filters = []
    if archived_only:
        filters.append(CaseImportBatch.status == CaseImportBatchStatus.ARCHIVED.value)
    elif status is not None:
        filters.append(CaseImportBatch.status == status.value)
    else:
        filters.append(CaseImportBatch.status != CaseImportBatchStatus.ARCHIVED.value)

    if source_type is not None:
        filters.append(CaseImportBatch.source_type == source_type.value)
    if client_org_id is not None:
        filters.append(CaseImportBatch.client_org_id == client_org_id)
    if folder_id is not None:
        filters.append(CaseImportBatch.folder_id == folder_id)
    if search and search.strip():
        pat = f"%{search.strip()}%"
        filters.append(
            or_(
                CaseImportBatch.batch_code.ilike(pat),
                CaseImportBatch.file_name.ilike(pat),
                CaseImportBatch.zip_file_name.ilike(pat),
            )
        )

    # Strict role scoping
    if _is_platform_staff_reader(principal):
        pass
    elif principal.has_any_role(RoleCode.CASE_MANAGER):
        cm_folder_ids = select(BulkCaseFolder.id).where(
            BulkCaseFolder.assigned_case_manager_id == principal.user_id
        )
        filters.append(CaseImportBatch.folder_id.in_(cm_folder_ids))
    elif principal.has_any_role(RoleCode.CLAIMANT):
        if principal.claimant_org_id is None:
            return ImportBatchListResponse(items=[], total=0, limit=limit, offset=offset)
        filters.append(CaseImportBatch.client_org_id == principal.claimant_org_id)
    else:
        return ImportBatchListResponse(items=[], total=0, limit=limit, offset=offset)

    total = int(
        (await db.execute(select(func.count(CaseImportBatch.id)).where(*filters))).scalar_one()
    )
    rows = list(
        (
            await db.execute(
                select(CaseImportBatch)
                .where(*filters)
                .order_by(CaseImportBatch.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return ImportBatchListResponse(
        items=await _hydrate_batch_summaries(db, rows),
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_batch_detail(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
) -> ImportBatchSummary:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    await _ensure_can_access_batch(db, batch=batch, principal=principal)
    return (await _hydrate_batch_summaries(db, [batch]))[0]


async def list_batch_rows(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    validation_status: CaseImportRowStatus | None = None,
    pdf_match_status: RowPdfMatchStatus | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ImportRowListResponse:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    await _ensure_can_access_batch(db, batch=batch, principal=principal)

    filters = [CaseImportRow.batch_id == batch.id]
    if validation_status is not None:
        filters.append(CaseImportRow.validation_status == validation_status.value)
    if pdf_match_status is not None:
        filters.append(CaseImportRow.pdf_match_status == pdf_match_status.value)

    total = int(
        (await db.execute(select(func.count(CaseImportRow.id)).where(*filters))).scalar_one()
    )
    rows = list(
        (
            await db.execute(
                select(CaseImportRow)
                .where(*filters)
                .order_by(CaseImportRow.row_number.asc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return ImportRowListResponse(
        batch_id=batch.id,
        items=[ImportRowResponse.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def patch_import_row(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    row_number: int,
    payload: ImportRowPatchRequest,
    meta: RequestMeta,
) -> ImportRowResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status in {
        CaseImportBatchStatus.CONFIRMING.value,
        CaseImportBatchStatus.COMPLETED.value,
        CaseImportBatchStatus.ARCHIVED.value,
    }:
        raise ConflictError(f"Rows cannot be edited while batch is '{batch.status}'.")

    row = (
        await db.execute(
            select(CaseImportRow)
            .where(
                CaseImportRow.batch_id == batch.id,
                CaseImportRow.row_number == row_number,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Row {row_number} not found in batch.")
    if row.validation_status == CaseImportRowStatus.IMPORTED.value:
        raise ConflictError("Already imported rows cannot be modified.")

    merged = dict(row.raw_data or {})
    for k, v in payload.updates.items():
        canon_k = _normalize_header(k) or k
        merged[canon_k] = _cell_to_str(v) if v is not None else ""
    row.raw_data = merged
    row.corrected_by_id = principal.user_id
    row.corrected_at = utcnow()

    if payload.mark_skipped:
        row.validation_status = CaseImportRowStatus.SKIPPED.value
        row.errors = []
    else:
        org_name = None
        if batch.client_org_id:
            org = await db.get(ClientOrg, batch.client_org_id)
            org_name = org.name if org else None
        loan_id = _cell_to_str(merged.get("loan_id")).upper()
        existing_db_loans: set[str] = set()
        if loan_id:
            hit = (
                await db.execute(
                    select(func.upper(Case.loan_id)).where(
                        func.upper(Case.loan_id) == loan_id,
                        Case.is_deleted.is_(False),
                        Case.status.notin_(
                            [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                        ),
                    )
                )
            ).scalar_one_or_none()
            if hit:
                existing_db_loans.add(hit)

        other_loans = set()
        for (other_raw,) in (
            await db.execute(
                select(CaseImportRow.raw_data).where(
                    CaseImportRow.batch_id == batch.id,
                    CaseImportRow.id != row.id,
                    CaseImportRow.validation_status != CaseImportRowStatus.SKIPPED.value,
                )
            )
        ).all():
            ol = _cell_to_str((other_raw or {}).get("loan_id")).upper()
            if ol:
                other_loans.add(ol)

        status_val, norm, errs = _validate_single_row(
            merged,
            org_name=org_name,
            seen_loan_ids=other_loans,
            existing_db_loan_ids=existing_db_loans,
        )
        row.validation_status = status_val
        row.normalized_data = norm
        row.errors = errs

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_row",
            entity_id=str(row.id),
            action="IMPORT_ROW_EDITED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "batch_id": str(batch.id),
                "row_number": row.row_number,
                "validation_status": row.validation_status,
                "mark_skipped": payload.mark_skipped,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(row)
    return ImportRowResponse.model_validate(row)


# ---------------------------------------------------------------------------
# Cross-Check Helpers (Two-Way Excel <-> ZIP Artifacts)
# ---------------------------------------------------------------------------


def _reconcile_rows_and_artifacts_common(
    rows: list[CaseImportRow],
    artifacts: list[BulkZipArtifact],
) -> tuple[int, int, int, int]:
    """
    Mutates rows & artifacts in-memory to align matched_row_id, pdf_match_status,
    and batch counters. Returns (matched_rows, missing_pdf_count, multiple_pdf_rows, orphan_pdf_count).
    """
    loan_to_row: dict[str, CaseImportRow] = {}
    for r in rows:
        if r.validation_status == CaseImportRowStatus.SKIPPED.value:
            continue
        lid = _cell_to_str(
            (r.normalized_data or {}).get("loan_id") or (r.raw_data or {}).get("loan_id")
        ).upper()
        if lid and lid not in loan_to_row:
            loan_to_row[lid] = r

    row_artifacts: dict[uuid.UUID, list[BulkZipArtifact]] = {r.id: [] for r in rows}
    orphan_count = 0

    for art in artifacts:
        if art.status == BulkZipArtifactStatus.REJECTED.value:
            continue
        lid = (art.matched_loan_id or "").strip().upper()
        target_row = loan_to_row.get(lid) if lid else None
        if target_row is not None:
            art.matched_row_id = target_row.id
            if art.status != BulkZipArtifactStatus.UPLOADED.value:
                art.status = BulkZipArtifactStatus.MATCHED.value
            row_artifacts[target_row.id].append(art)
        else:
            art.matched_row_id = None
            if art.status != BulkZipArtifactStatus.UPLOADED.value:
                art.status = BulkZipArtifactStatus.UNMATCHED.value
                orphan_count += 1

    matched_rows = 0
    missing_pdf_count = 0
    multiple_pdf_rows = 0

    for r in rows:
        if r.validation_status == CaseImportRowStatus.SKIPPED.value:
            continue
        matched = row_artifacts.get(r.id, [])
        r.matched_artifact_count = len(matched)
        has_content_mismatch = any(
            (w.get("field") == "pdf_content") for w in (r.verification_warnings or [])
        )
        if len(matched) == 0:
            r.pdf_match_status = RowPdfMatchStatus.MISSING_PDF.value
            missing_pdf_count += 1
        elif has_content_mismatch:
            r.pdf_match_status = RowPdfMatchStatus.CONTENT_MISMATCH.value
            matched_rows += 1
        elif len(matched) > 1:
            r.pdf_match_status = RowPdfMatchStatus.MULTIPLE_PDFS.value
            multiple_pdf_rows += 1
            matched_rows += 1
        else:
            r.pdf_match_status = RowPdfMatchStatus.MATCHED.value
            matched_rows += 1

    return matched_rows, missing_pdf_count, multiple_pdf_rows, orphan_count


async def revalidate_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    meta: RequestMeta,
) -> RevalidateResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status in {
        CaseImportBatchStatus.CONFIRMING.value,
        CaseImportBatchStatus.COMPLETED.value,
        CaseImportBatchStatus.ARCHIVED.value,
    }:
        raise ConflictError(f"Cannot revalidate batch in status '{batch.status}'.")

    org_name = None
    if batch.client_org_id:
        org = await db.get(ClientOrg, batch.client_org_id)
        org_name = org.name if org else None

    rows = list(
        (
            await db.execute(
                select(CaseImportRow)
                .where(CaseImportRow.batch_id == batch.id)
                .order_by(CaseImportRow.row_number.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )

    candidate_loans = {
        _cell_to_str((r.raw_data or {}).get("loan_id")).upper()
        for r in rows
        if r.validation_status not in {CaseImportRowStatus.SKIPPED.value, CaseImportRowStatus.IMPORTED.value}
    }
    candidate_loans.discard("")

    existing_db_loans: set[str] = set()
    if candidate_loans:
        existing_db_loans = set(
            (
                await db.execute(
                    select(func.upper(Case.loan_id)).where(
                        func.upper(Case.loan_id).in_(candidate_loans),
                        Case.is_deleted.is_(False),
                        Case.status.notin_(
                            [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )

    seen_loans: set[str] = set()
    valid_count = 0
    invalid_count = 0
    for r in rows:
        if r.validation_status == CaseImportRowStatus.IMPORTED.value:
            valid_count += 1
            continue
        if r.validation_status == CaseImportRowStatus.SKIPPED.value:
            continue
        st, norm, errs = _validate_single_row(
            r.raw_data or {},
            org_name=org_name,
            seen_loan_ids=seen_loans,
            existing_db_loan_ids=existing_db_loans,
        )
        r.validation_status = st
        r.normalized_data = norm
        r.errors = errs
        if st == CaseImportRowStatus.VALID.value:
            valid_count += 1
        else:
            invalid_count += 1

    missing_pdfs = batch.missing_pdf_count
    orphan_pdfs = batch.orphan_pdf_count
    if batch.zip_status == BatchZipStatus.MATCHED.value:
        artifacts = list(
            (
                await db.execute(
                    select(BulkZipArtifact).where(BulkZipArtifact.batch_id == batch.id)
                )
            )
            .scalars()
            .all()
        )
        _matched, missing_pdfs, _multi, orphan_pdfs = _reconcile_rows_and_artifacts_common(
            rows, artifacts
        )
        batch.missing_pdf_count = missing_pdfs
        batch.orphan_pdf_count = orphan_pdfs

    batch.total_rows = len(rows)
    batch.valid_rows = valid_count
    batch.invalid_rows = invalid_count
    has_missing_blocker = batch.zip_status == BatchZipStatus.MATCHED.value and missing_pdfs > 0
    batch.status = (
        CaseImportBatchStatus.HAS_ERRORS.value
        if (invalid_count > 0 or has_missing_blocker)
        else CaseImportBatchStatus.VALIDATED.value
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_REVALIDATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "status": batch.status,
                "valid_rows": valid_count,
                "invalid_rows": invalid_count,
                "missing_pdf_count": missing_pdfs,
                "orphan_pdf_count": orphan_pdfs,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return RevalidateResponse(
        batch_id=batch.id,
        status=CaseImportBatchStatus(batch.status),
        total_rows=batch.total_rows,
        valid_rows=batch.valid_rows,
        invalid_rows=batch.invalid_rows,
        missing_pdf_count=missing_pdfs,
        orphan_pdf_count=orphan_pdfs,
        message="Batch revalidated successfully.",
    )


async def verify_batch_excel_vs_zip(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    meta: RequestMeta,
) -> BatchVerificationReportResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")

    requeued = False
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None

    # Re-queue ZIP worker only if raw ZIP is still staged and extraction failed/queued
    if (
        batch.zip_status in {BatchZipStatus.QUEUED.value, BatchZipStatus.FAILED.value}
        and (batch.zip_storage_public_id or batch.zip_storage_url)
    ):
        task_id = str(uuid.uuid4())
        job = await create_job_record_async(
            db,
            celery_task_id=task_id,
            job_type="ZIP_INGEST",
            queue_name=QueueName.DOCUMENTS.value,
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            triggered_by_id=principal.user_id,
        )
        batch.zip_status = BatchZipStatus.QUEUED.value
        batch.job_id = job.id
        job_id = job.id
        celery_task_id = task_id
        requeued = True

    rows = list(
        (
            await db.execute(
                select(CaseImportRow)
                .where(CaseImportRow.batch_id == batch.id)
                .order_by(CaseImportRow.row_number.asc())
            )
        )
        .scalars()
        .all()
    )
    artifacts = list(
        (
            await db.execute(
                select(BulkZipArtifact)
                .where(BulkZipArtifact.batch_id == batch.id)
                .order_by(BulkZipArtifact.entry_name.asc())
            )
        )
        .scalars()
        .all()
    )

    matched_rows = 0
    missing_pdf_count = batch.missing_pdf_count
    multiple_pdf_rows = 0
    orphan_pdf_count = batch.orphan_pdf_count

    if not requeued and (artifacts or batch.zip_status == BatchZipStatus.MATCHED.value):
        (
            matched_rows,
            missing_pdf_count,
            multiple_pdf_rows,
            orphan_pdf_count,
        ) = _reconcile_rows_and_artifacts_common(rows, artifacts)
        batch.missing_pdf_count = missing_pdf_count
        batch.orphan_pdf_count = orphan_pdf_count

        if batch.status in _REQUEST_CHANGES_ALLOWED_STATUSES:
            batch.status = (
                CaseImportBatchStatus.HAS_ERRORS.value
                if (batch.invalid_rows > 0 or missing_pdf_count > 0)
                else CaseImportBatchStatus.VALIDATED.value
            )

    invalid_items: list[VerificationDiscrepancyRow] = []
    missing_items: list[VerificationDiscrepancyRow] = []
    mismatch_items: list[VerificationDiscrepancyRow] = []
    for r in rows:
        lid = _cell_to_str((r.raw_data or {}).get("loan_id")).upper() or None
        rname = _cell_to_str((r.raw_data or {}).get("respondent_name")) or None
        entry = VerificationDiscrepancyRow(
            row_id=r.id,
            row_number=r.row_number,
            loan_id=lid,
            respondent_name=rname,
            validation_status=CaseImportRowStatus(r.validation_status),
            pdf_match_status=RowPdfMatchStatus(r.pdf_match_status),
            errors=[ImportErrorDetail(**e) for e in (r.errors or [])],
            warnings=[ImportErrorDetail(**w) for w in (r.verification_warnings or [])],
        )
        if r.validation_status == CaseImportRowStatus.INVALID.value:
            invalid_items.append(entry)
        if r.pdf_match_status == RowPdfMatchStatus.MISSING_PDF.value:
            missing_items.append(entry)
        if r.pdf_match_status == RowPdfMatchStatus.CONTENT_MISMATCH.value:
            mismatch_items.append(entry)

    orphan_items = [
        BulkZipArtifactItem.model_validate(a)
        for a in artifacts
        if a.status == BulkZipArtifactStatus.UNMATCHED.value
    ]

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_VERIFIED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "requeued_zip_job": requeued,
                "invalid_rows": batch.invalid_rows,
                "missing_pdf_count": missing_pdf_count,
                "orphan_pdf_count": orphan_pdf_count,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    if requeued and celery_task_id:
        _enqueue_celery_safely(
            task_name="documents.process_bulk_zip",
            queue_name=QueueName.DOCUMENTS.value,
            task_id=celery_task_id,
            kwargs={"batch_id": str(batch.id), "mode": "pre_confirm"},
        )

    return BatchVerificationReportResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        zip_status=BatchZipStatus(batch.zip_status),
        requeued_zip_job=requeued,
        job_id=job_id,
        celery_task_id=celery_task_id,
        total_rows=batch.total_rows,
        valid_rows=batch.valid_rows,
        invalid_rows=batch.invalid_rows,
        matched_pdf_rows=matched_rows,
        missing_pdf_count=missing_pdf_count,
        multiple_pdf_rows=multiple_pdf_rows,
        content_mismatch_rows=len(mismatch_items),
        orphan_pdf_count=orphan_pdf_count,
        invalid_row_items=invalid_items,
        missing_pdf_items=missing_items,
        content_mismatch_items=mismatch_items,
        orphan_pdfs=orphan_items,
        message=(
            "ZIP verification re-queued in background."
            if requeued
            else "Two-way Excel vs. ZIP verification report refreshed."
        ),
    )


# ---------------------------------------------------------------------------
# Review Actions: Request Changes / Reject / Archive / Restore
# ---------------------------------------------------------------------------


async def request_changes_on_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> BatchActionResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status not in _REQUEST_CHANGES_ALLOWED_STATUSES:
        raise ConflictError(f"Cannot request changes while batch is '{batch.status}'.")

    clean_reason = reason.strip()
    old_status = batch.status
    batch.status = CaseImportBatchStatus.CHANGES_REQUESTED.value
    batch.reviewed_by_id = principal.user_id
    batch.reviewed_at = utcnow()

    db.add(
        CaseImportMessage(
            batch_id=batch.id,
            sender_id=principal.user_id,
            sender_role_snapshot=principal.primary_role,
            body=f"[Changes Requested] {clean_reason}",
            is_internal=False,
        )
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_CHANGES_REQUESTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"status": old_status},
            new_value={"status": batch.status},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    recipient_name, org_name, org_emails = await _fetch_org_contact_emails_async(db, batch)
    await db.commit()

    import_emails.enqueue_bulk_changes_requested_email(
        to_emails=org_emails,
        recipient_name=recipient_name,
        org_name=org_name,
        batch_code=batch.batch_code,
        action_label="Changes Requested",
        reason=clean_reason,
        invalid_rows=batch.invalid_rows,
        missing_pdf_count=batch.missing_pdf_count,
        orphan_pdf_count=batch.orphan_pdf_count,
        updated_at_ist=format_ist(now_ist()),
        batch_id=str(batch.id),
    )

    return BatchActionResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        message="Changes requested and organization notified.",
    )


async def reject_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> BatchActionResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status in {
        CaseImportBatchStatus.CONFIRMING.value,
        CaseImportBatchStatus.COMPLETED.value,
        CaseImportBatchStatus.REJECTED.value,
        CaseImportBatchStatus.ARCHIVED.value,
    }:
        raise ConflictError(f"Cannot reject batch in status '{batch.status}'.")

    clean_reason = reason.strip()
    old_status = batch.status
    raw_zip_pub = batch.zip_storage_public_id
    raw_zip_url = batch.zip_storage_url

    batch.status = CaseImportBatchStatus.REJECTED.value
    batch.rejection_reason = clean_reason
    batch.reviewed_by_id = principal.user_id
    batch.reviewed_at = utcnow()
    batch.zip_storage_public_id = None
    batch.zip_storage_url = None

    db.add(
        CaseImportMessage(
            batch_id=batch.id,
            sender_id=principal.user_id,
            sender_role_snapshot=principal.primary_role,
            body=f"[Rejected] {clean_reason}",
            is_internal=False,
        )
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_REJECTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"status": old_status},
            new_value={"status": batch.status},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    recipient_name, org_name, org_emails = await _fetch_org_contact_emails_async(db, batch)
    await db.commit()

    if raw_zip_pub or raw_zip_url:
        _cleanup_storage_ref(raw_zip_pub, raw_zip_url)

    import_emails.enqueue_bulk_changes_requested_email(
        to_emails=org_emails,
        recipient_name=recipient_name,
        org_name=org_name,
        batch_code=batch.batch_code,
        action_label="Rejected",
        reason=clean_reason,
        invalid_rows=batch.invalid_rows,
        missing_pdf_count=batch.missing_pdf_count,
        orphan_pdf_count=batch.orphan_pdf_count,
        updated_at_ist=format_ist(now_ist()),
        batch_id=str(batch.id),
    )

    return BatchActionResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        message="Bulk import batch rejected.",
    )


async def archive_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> BatchActionResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status == CaseImportBatchStatus.CONFIRMING.value:
        raise ConflictError("Cannot archive a batch currently confirming cases.")
    if batch.status == CaseImportBatchStatus.ARCHIVED.value:
        raise ConflictError("Batch is already archived.")

    old_status = batch.status
    batch.status = CaseImportBatchStatus.ARCHIVED.value
    batch.archived_at = utcnow()
    batch.archived_by_id = principal.user_id

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_ARCHIVED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=reason.strip(),
            old_value={"status": old_status},
            new_value={"status": batch.status},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    return BatchActionResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        message="Import batch archived.",
    )


async def restore_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> BatchActionResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status != CaseImportBatchStatus.ARCHIVED.value:
        raise ConflictError("Only archived batches can be restored.")

    if batch.created_cases_count > 0:
        restored = CaseImportBatchStatus.COMPLETED.value
    elif batch.invalid_rows > 0:
        restored = CaseImportBatchStatus.HAS_ERRORS.value
    else:
        restored = CaseImportBatchStatus.VALIDATED.value

    batch.status = restored
    batch.archived_at = None
    batch.archived_by_id = None
    batch.restore_reason = reason.strip()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_RESTORED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=reason.strip(),
            old_value={"status": CaseImportBatchStatus.ARCHIVED.value},
            new_value={"status": restored},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    return BatchActionResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        message="Import batch restored.",
    )


# ---------------------------------------------------------------------------
# Threaded Communications (Strict is_internal Isolation)
# ---------------------------------------------------------------------------


async def list_batch_messages(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
) -> ImportMessageListResponse:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    await _ensure_can_access_batch(db, batch=batch, principal=principal)

    filters = [CaseImportMessage.batch_id == batch.id]
    # Hard neutrality / tenant wall: internal staff notes NEVER returned to external org roles
    if not _is_platform_staff_reader(principal) and not principal.has_any_role(RoleCode.CASE_MANAGER):
        filters.append(CaseImportMessage.is_internal.is_(False))

    msgs = list(
        (
            await db.execute(
                select(CaseImportMessage)
                .where(*filters)
                .order_by(CaseImportMessage.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    sender_ids = {m.sender_id for m in msgs}
    sender_map: dict[uuid.UUID, tuple[str, str | None]] = {}
    if sender_ids:
        for uid, fname, scode in (
            await db.execute(
                select(User.id, User.full_name, User.staff_code).where(User.id.in_(sender_ids))
            )
        ).all():
            sender_map[uid] = (fname, scode)

    items = [
        ImportMessageResponse(
            id=m.id,
            batch_id=m.batch_id,
            sender_id=m.sender_id,
            sender_name=sender_map.get(m.sender_id, ("User", None))[0],
            sender_staff_code=sender_map.get(m.sender_id, ("User", None))[1],
            sender_role_snapshot=m.sender_role_snapshot,
            body=m.body,
            is_internal=m.is_internal,
            attachment_url=m.attachment_url,
            created_at=m.created_at,
            created_at_ist=format_ist(m.created_at),
        )
        for m in msgs
    ]
    return ImportMessageListResponse(batch_id=batch.id, items=items, total=len(items))


async def create_batch_message(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    payload: ImportMessageCreateRequest,
    meta: RequestMeta,
) -> ImportMessageResponse:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    await _ensure_can_access_batch(db, batch=batch, principal=principal)

    is_staff = _is_platform_staff_reader(principal) or principal.has_any_role(RoleCode.CASE_MANAGER)
    if not is_staff:
        # Must hold client:comms:send (CLIENT_VIEWER is blocked)
        if not principal.has_permission("client:comms:send"):
            raise ForbiddenError("Your role has read-only access to bulk request messages.")
        effective_internal = False
        sender_role = str(principal.client_org_role or RoleCode.CLAIMANT.value)
    else:
        if not _is_platform_staff_reader(principal) and not principal.has_permission(
            "staff:comms:reply:assigned"
        ):
            raise ForbiddenError("Missing permission to reply to bulk request messages.")
        effective_internal = bool(payload.is_internal)
        sender_role = principal.primary_role

    msg = CaseImportMessage(
        batch_id=batch.id,
        sender_id=principal.user_id,
        sender_role_snapshot=sender_role,
        body=payload.body,
        is_internal=effective_internal,
        attachment_url=payload.attachment_url,
    )
    db.add(msg)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_message",
            entity_id=str(msg.id),
            action="IMPORT_MESSAGE_SENT",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=sender_role,
            new_value={
                "batch_id": str(batch.id),
                "is_internal": effective_internal,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )

    notify_emails: list[str] = []
    recipient_is_org = False
    if not effective_internal:
        if is_staff:
            recipient_is_org = True
            _rname, _oname, notify_emails = await _fetch_org_contact_emails_async(db, batch)
        else:
            recipient_is_org = False
            notify_emails = await _fetch_staff_admin_emails_async(db)
            if batch.folder_id is not None:
                fld = await db.get(BulkCaseFolder, batch.folder_id)
                if fld and fld.assigned_case_manager_id:
                    cm = await db.get(User, fld.assigned_case_manager_id)
                    if cm and cm.email and cm.email.lower() not in notify_emails:
                        notify_emails.append(cm.email.lower())

    await db.commit()
    await db.refresh(msg)

    if notify_emails:
        import_emails.enqueue_bulk_message_notification_email(
            to_emails=notify_emails,
            batch_code=batch.batch_code,
            sender_name=principal.full_name,
            sender_role=sender_role,
            message_preview=msg.body,
            sent_at_ist=format_ist(msg.created_at),
            batch_id=str(batch.id),
            recipient_is_org=recipient_is_org,
        )

    return ImportMessageResponse(
        id=msg.id,
        batch_id=msg.batch_id,
        sender_id=msg.sender_id,
        sender_name=principal.full_name,
        sender_staff_code=principal.staff_code,
        sender_role_snapshot=msg.sender_role_snapshot,
        body=msg.body,
        is_internal=msg.is_internal,
        attachment_url=msg.attachment_url,
        created_at=msg.created_at,
        created_at_ist=format_ist(msg.created_at),
    )


# ---------------------------------------------------------------------------
# Bulk Case Folders CRUD & Assignment Cascade
# ---------------------------------------------------------------------------


async def create_bulk_folder(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: BulkCaseFolderCreateRequest,
    meta: RequestMeta,
) -> BulkCaseFolderSummary:
    org = await db.get(ClientOrg, payload.client_org_id)
    if org is None or not org.is_active:
        raise ValidationDomainError("Target claimant organization not found or inactive.")

    cm_user: User | None = None
    arb_user: User | None = None
    if payload.assigned_case_manager_id is not None:
        cm_user = await _validate_case_manager_async(db, payload.assigned_case_manager_id)
    if payload.assigned_arbitrator_id is not None:
        arb_user = await _validate_arbitrator_async(db, payload.assigned_arbitrator_id)

    folder_code = await next_folder_code(db)
    folder = BulkCaseFolder(
        folder_code=folder_code,
        name=payload.name,
        client_org_id=org.id,
        created_by_id=principal.user_id,
        assigned_case_manager_id=cm_user.id if cm_user else None,
        assigned_arbitrator_id=arb_user.id if arb_user else None,
        status=BulkFolderStatus.OPEN.value,
        notes=payload.notes.strip() if payload.notes and payload.notes.strip() else None,
    )
    db.add(folder)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="bulk_case_folder",
            entity_id=str(folder.id),
            action="BULK_FOLDER_CREATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "folder_code": folder_code,
                "name": folder.name,
                "client_org_id": str(org.id),
                "assigned_case_manager_id": str(cm_user.id) if cm_user else None,
                "assigned_arbitrator_id": str(arb_user.id) if arb_user else None,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(folder)
    return (await _hydrate_folder_summaries(db, [folder]))[0]


async def list_bulk_folders(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    client_org_id: uuid.UUID | None = None,
    status: BulkFolderStatus | None = None,
    search: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> BulkCaseFolderListResponse:
    filters = []
    if client_org_id is not None:
        filters.append(BulkCaseFolder.client_org_id == client_org_id)
    if status is not None:
        filters.append(BulkCaseFolder.status == status.value)
    if search and search.strip():
        pat = f"%{search.strip()}%"
        filters.append(
            or_(
                BulkCaseFolder.folder_code.ilike(pat),
                BulkCaseFolder.name.ilike(pat),
            )
        )

    if not _is_platform_staff_reader(principal):
        if principal.has_any_role(RoleCode.CASE_MANAGER):
            filters.append(BulkCaseFolder.assigned_case_manager_id == principal.user_id)
        else:
            raise ForbiddenError("Not authorized to list bulk case folders.")

    total = int(
        (await db.execute(select(func.count(BulkCaseFolder.id)).where(*filters))).scalar_one()
    )
    folders = list(
        (
            await db.execute(
                select(BulkCaseFolder)
                .where(*filters)
                .order_by(BulkCaseFolder.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return BulkCaseFolderListResponse(
        items=await _hydrate_folder_summaries(db, folders),
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_bulk_folder_detail(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    folder_id: uuid.UUID,
) -> BulkCaseFolderDetailResponse:
    folder = await db.get(BulkCaseFolder, folder_id)
    if folder is None:
        raise NotFoundError("Bulk case folder not found.", code="FOLDER_NOT_FOUND")
    if not _is_platform_staff_reader(principal):
        if not (
            principal.has_any_role(RoleCode.CASE_MANAGER)
            and folder.assigned_case_manager_id == principal.user_id
        ):
            raise NotFoundError("Bulk case folder not found.", code="FOLDER_NOT_FOUND")

    summary = (await _hydrate_folder_summaries(db, [folder]))[0]
    batches = list(
        (
            await db.execute(
                select(CaseImportBatch)
                .where(CaseImportBatch.folder_id == folder.id)
                .order_by(CaseImportBatch.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return BulkCaseFolderDetailResponse(
        **summary.model_dump(),
        batches=await _hydrate_batch_summaries(db, batches),
    )


async def assign_bulk_folder(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    folder_id: uuid.UUID,
    payload: BulkCaseFolderAssignRequest,
    meta: RequestMeta,
) -> BulkCaseFolderAssignResponse:
    folder = (
        await db.execute(
            select(BulkCaseFolder)
            .where(BulkCaseFolder.id == folder_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if folder is None:
        raise NotFoundError("Bulk case folder not found.", code="FOLDER_NOT_FOUND")

    cm_user: User | None = None
    arb_user: User | None = None

    if payload.assigned_case_manager_id is not None:
        if not principal.has_permission("cases:assign:manager"):
            raise ForbiddenError("Missing permission: cases:assign:manager")
        cm_user = await _validate_case_manager_async(db, payload.assigned_case_manager_id)
        folder.assigned_case_manager_id = cm_user.id

    if payload.assigned_arbitrator_id is not None:
        if not principal.has_permission("cases:assign:arbitrator"):
            raise ForbiddenError("Missing permission: cases:assign:arbitrator")
        arb_user = await _validate_arbitrator_async(db, payload.assigned_arbitrator_id)
        folder.assigned_arbitrator_id = arb_user.id

    now = utcnow()
    cm_assigned = 0
    cm_skipped = 0
    arb_invited = 0
    arb_skipped = 0
    cascade_errors: list[str] = []

    if payload.cascade_to_existing_cases:
        cases = list(
            (
                await db.execute(
                    select(Case)
                    .where(
                        Case.bulk_folder_id == folder.id,
                        Case.is_deleted.is_(False),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for c in cases:
            if c.status not in {CaseStatus.REGISTERED.value, CaseStatus.PAUSED.value}:
                if cm_user is not None:
                    cm_skipped += 1
                if arb_user is not None:
                    arb_skipped += 1
                continue

            if cm_user is not None:
                try:
                    # Check if already active PRIMARY for this exact CM
                    active_rows = list(
                        (
                            await db.execute(
                                select(CaseManagerAssignment)
                                .where(
                                    CaseManagerAssignment.case_id == c.id,
                                    CaseManagerAssignment.is_active.is_(True),
                                )
                                .with_for_update()
                            )
                        )
                        .scalars()
                        .all()
                    )
                    already_primary = any(
                        a.case_manager_id == cm_user.id
                        and a.assignment_role == AssignmentRole.PRIMARY.value
                        for a in active_rows
                    )
                    if already_primary:
                        cm_skipped += 1
                    else:
                        for a in active_rows:
                            if (
                                a.assignment_role == AssignmentRole.PRIMARY.value
                                or a.case_manager_id == cm_user.id
                            ):
                                a.is_active = False
                                a.unassigned_at = now
                                a.unassigned_by_id = principal.user_id
                                a.unassign_reason = payload.reason.strip()
                        await db.flush()
                        db.add(
                            CaseManagerAssignment(
                                case_id=c.id,
                                case_manager_id=cm_user.id,
                                assignment_role=AssignmentRole.PRIMARY.value,
                                is_active=True,
                                manager_staff_code_snapshot=cm_user.staff_code,
                                assigned_by_id=principal.user_id,
                                assigned_at=now,
                                reason=payload.reason.strip(),
                            )
                        )
                        cm_assigned += 1
                except Exception as exc:
                    cascade_errors.append(f"CM cascade failed for {c.case_no or c.id}: {exc}")

            if arb_user is not None:
                try:
                    existing_arb = (
                        await db.execute(
                            select(ArbitratorAssignment.id).where(
                                ArbitratorAssignment.case_id == c.id,
                                ArbitratorAssignment.status.in_(
                                    [
                                        ArbitratorAssignmentStatus.INVITED,
                                        ArbitratorAssignmentStatus.ACCEPTED,
                                    ]
                                ),
                            )
                        )
                    ).scalar_one_or_none()
                    if existing_arb is not None:
                        arb_skipped += 1
                    else:
                        db.add(
                            ArbitratorAssignment(
                                case_id=c.id,
                                arbitrator_user_id=arb_user.id,
                                status=ArbitratorAssignmentStatus.INVITED,
                                vault_unlocked=False,
                                invited_by_id=principal.user_id,
                                reason=payload.reason.strip(),
                            )
                        )
                        arb_invited += 1
                except Exception as exc:
                    cascade_errors.append(f"Arbitrator cascade failed for {c.case_no or c.id}: {exc}")

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="bulk_case_folder",
            entity_id=str(folder.id),
            action="BULK_FOLDER_ASSIGNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=payload.reason.strip(),
            new_value={
                "assigned_case_manager_id": str(cm_user.id) if cm_user else None,
                "assigned_arbitrator_id": str(arb_user.id) if arb_user else None,
                "cascade": payload.cascade_to_existing_cases,
                "cm_assigned_count": cm_assigned,
                "arbitrator_invited_count": arb_invited,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    org = await db.get(ClientOrg, folder.client_org_id)
    summary = (await _hydrate_folder_summaries(db, [folder]))[0]
    await db.commit()

    org_name = org.name if org else "Client Organization"
    ts_ist = format_ist(now_ist())
    if cm_user is not None and cm_user.email:
        import_emails.enqueue_bulk_folder_assigned_email(
            to_email=cm_user.email,
            recipient_name=cm_user.full_name,
            recipient_role="CASE_MANAGER",
            folder_code=folder.folder_code,
            folder_name=folder.name,
            org_name=org_name,
            case_count=summary.case_count,
            assigned_at_ist=ts_ist,
            folder_id=str(folder.id),
            reason=payload.reason.strip(),
            requires_sec12=False,
        )
    if arb_user is not None and arb_user.email:
        import_emails.enqueue_bulk_folder_assigned_email(
            to_email=arb_user.email,
            recipient_name=arb_user.full_name,
            recipient_role="ARBITRATOR",
            folder_code=folder.folder_code,
            folder_name=folder.name,
            org_name=org_name,
            case_count=summary.case_count,
            assigned_at_ist=ts_ist,
            folder_id=str(folder.id),
            reason=payload.reason.strip(),
            requires_sec12=True,
        )

    return BulkCaseFolderAssignResponse(
        folder=summary,
        cm_assigned_count=cm_assigned,
        cm_skipped_count=cm_skipped,
        arbitrator_invited_count=arb_invited,
        arbitrator_skipped_count=arb_skipped,
        cascade_errors=cascade_errors,
        message="Bulk folder assignment updated.",
    )


# ---------------------------------------------------------------------------
# Confirm Queue Entrypoint (Resolves Folder + Validates Assignees Upfront)
# ---------------------------------------------------------------------------


async def queue_confirm_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    payload: ConfirmBatchRequest,
    meta: RequestMeta,
) -> ConfirmBatchResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch)
            .where(CaseImportBatch.id == batch_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status in _CONFIRM_BLOCKED_STATUSES:
        raise ConflictError(
            f"Cannot confirm batch while status is '{batch.status}'.",
            code="CONFIRM_NOT_ALLOWED",
        )
    if batch.zip_status in {BatchZipStatus.QUEUED.value, BatchZipStatus.MATCHING.value}:
        raise ConflictError(
            "Wait until ZIP document verification finishes before confirming.",
            code="ZIP_VERIFICATION_IN_PROGRESS",
        )
    if batch.valid_rows == 0:
        raise ValidationDomainError("Batch has zero valid rows to import.")
    if batch.invalid_rows > 0 and not payload.allow_partial:
        raise ValidationDomainError(
            f"Batch still has {batch.invalid_rows} invalid row(s). Fix them or enable allow_partial."
        )
    if (
        batch.zip_status == BatchZipStatus.MATCHED.value
        and batch.missing_pdf_count > 0
        and not payload.allow_missing_pdfs
    ):
        raise ValidationDomainError(
            f"Batch has {batch.missing_pdf_count} row(s) missing PDF documents. "
            "Upload missing PDFs or enable allow_missing_pdfs."
        )

    cm_user: User | None = None
    arb_user: User | None = None
    if payload.case_manager_id is not None:
        cm_user = await _validate_case_manager_async(db, payload.case_manager_id)
    if payload.arbitrator_id is not None:
        arb_user = await _validate_arbitrator_async(db, payload.arbitrator_id)

    folder: BulkCaseFolder | None = None
    if payload.folder_id is not None:
        folder = await db.get(BulkCaseFolder, payload.folder_id)
        if folder is None:
            raise NotFoundError("Selected bulk case folder not found.", code="FOLDER_NOT_FOUND")
        if batch.client_org_id is not None and folder.client_org_id != batch.client_org_id:
            raise ValidationDomainError(
                "Selected folder belongs to a different claimant organization."
            )
    elif batch.folder_id is not None:
        folder = await db.get(BulkCaseFolder, batch.folder_id)
    elif batch.client_org_id is not None:
        org = await db.get(ClientOrg, batch.client_org_id)
        default_name = (
            payload.folder_name.strip()
            if payload.folder_name and payload.folder_name.strip()
            else f"{org.name if org else 'Client'} — {now_ist().strftime('%B %Y')}"
        )
        folder = BulkCaseFolder(
            folder_code=await next_folder_code(db),
            name=default_name[:200],
            client_org_id=batch.client_org_id,
            created_by_id=principal.user_id,
            assigned_case_manager_id=cm_user.id if cm_user else None,
            assigned_arbitrator_id=arb_user.id if arb_user else None,
            status=BulkFolderStatus.OPEN.value,
        )
        db.add(folder)
        await db.flush()

    if folder is not None:
        batch.folder_id = folder.id
        if cm_user is not None:
            folder.assigned_case_manager_id = cm_user.id
        if arb_user is not None:
            folder.assigned_arbitrator_id = arb_user.id

    task_id = str(uuid.uuid4())
    job = await create_job_record_async(
        db,
        celery_task_id=task_id,
        job_type="IMPORT_CONFIRM",
        queue_name=QueueName.IMPORTS.value,
        entity_type="case_import_batch",
        entity_id=str(batch.id),
        triggered_by_id=principal.user_id,
        total_count=batch.valid_rows,
    )
    batch.status = CaseImportBatchStatus.CONFIRMING.value
    batch.reviewed_by_id = principal.user_id
    batch.reviewed_at = utcnow()
    batch.job_id = job.id

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_import_batch",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_CONFIRM_QUEUED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=payload.reason,
            new_value={
                "folder_id": str(folder.id) if folder else None,
                "folder_code": folder.folder_code if folder else None,
                "case_manager_id": str(cm_user.id) if cm_user else None,
                "arbitrator_id": str(arb_user.id) if arb_user else None,
                "allow_partial": payload.allow_partial,
                "allow_missing_pdfs": payload.allow_missing_pdfs,
                "register_immediately": payload.register_immediately,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    queued = _enqueue_celery_safely(
        task_name="imports.confirm_and_create_cases",
        queue_name=QueueName.IMPORTS.value,
        task_id=task_id,
        kwargs={
            "batch_id": str(batch.id),
            "actor_id": str(principal.user_id),
            "folder_id": str(folder.id) if folder else None,
            "folder_name": payload.folder_name,
            "case_manager_id": str(cm_user.id) if cm_user else None,
            "arbitrator_id": str(arb_user.id) if arb_user else None,
            "register_immediately": payload.register_immediately,
            "allow_partial": payload.allow_partial,
            "allow_missing_pdfs": payload.allow_missing_pdfs,
            "default_seat_of_arbitration": payload.default_seat_of_arbitration,
            "default_language": payload.default_language,
            "reason": payload.reason,
        },
    )

    return ConfirmBatchResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        folder_id=folder.id if folder else None,
        folder_code=folder.folder_code if folder else None,
        status=CaseImportBatchStatus(batch.status),
        job_id=job.id,
        celery_task_id=task_id if queued else None,
        message="Batch confirmation queued. Cases, Vault links, and assignments are processing.",
    )


# ---------------------------------------------------------------------------
# Sync Celery Worker Bridges
# ---------------------------------------------------------------------------


def _ensure_respondent_user_sync(
    session: Session,
    *,
    loan_id: str,
    full_name: str,
    email: str | None,
    phone: str | None,
) -> uuid.UUID | None:
    loan_upper = loan_id.strip().upper()
    existing = session.execute(
        select(User).where(func.upper(User.loan_id) == loan_upper).limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        return existing.id

    role = session.execute(
        select(Role).where(Role.code == RoleCode.RESPONDENT.value)
    ).scalar_one_or_none()
    if role is None:
        return None

    safe_email = email.strip().lower() if email and email.strip() else None
    if safe_email:
        email_taken = session.execute(
            select(User.id).where(func.lower(User.email) == safe_email).limit(1)
        ).scalar_one_or_none()
        if email_taken is not None:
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
    session: Session,
    *,
    case_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_staff_code: str | None,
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

    exists = session.execute(
        select(CaseStageState.id).where(CaseStageState.case_id == case_id).limit(1)
    ).scalar_one_or_none()
    if exists is not None:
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
            reason="Initialized automatically from confirmed bulk import.",
        )
    )


def run_parse_and_validate_sync(
    *,
    batch_id: str,
    job_id: str | None = None,
    trigger_zip_verify: bool = False,
) -> dict[str, Any]:
    bid = uuid.UUID(str(batch_id))
    should_chain_zip = False
    notify_error_ctx: dict[str, Any] | None = None

    with get_sync_db() as session:
        batch = session.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == bid).with_for_update()
        ).scalar_one_or_none()
        if batch is None:
            return {"status": "missing_batch", "batch_id": str(bid)}

        batch.status = CaseImportBatchStatus.PARSING.value
        batch.error_summary = None
        session.flush()

        org_name: str | None = None
        org_emails: list[str] = []
        uploader_name = "Client Team"
        uploader = session.get(User, batch.uploaded_by_id)
        if uploader:
            uploader_name = uploader.full_name
            if uploader.email:
                org_emails.append(uploader.email)
        if batch.client_org_id:
            org = session.get(ClientOrg, batch.client_org_id)
            if org:
                org_name = org.name
                if org.primary_contact_email:
                    org_emails.append(org.primary_contact_email)

        try:
            raw_bytes = _download_staged_bytes_sync(
                batch.storage_public_id, batch.storage_url
            )
            _raw_headers, canon_headers, raw_rows = _parse_rows_from_bytes(
                raw_bytes, batch.file_format
            )
        except Exception as exc:
            batch.status = CaseImportBatchStatus.FAILED.value
            batch.error_summary = f"Failed to read spreadsheet: {exc}"[:1500]
            return {"status": "failed", "batch_id": str(bid), "error": batch.error_summary}

        missing_headers = [h for h in _REQUIRED_CORE_HEADERS if h not in canon_headers]
        if missing_headers:
            labels = [_HEADER_DISPLAY_LABELS.get(h, h) for h in missing_headers]
            batch.status = CaseImportBatchStatus.HAS_ERRORS.value
            batch.total_rows = 0
            batch.valid_rows = 0
            batch.invalid_rows = 0
            batch.error_summary = f"Missing required column header(s): {', '.join(labels)}"
            if batch.source_type == CaseImportSourceType.ORG_REQUEST.value and org_emails:
                notify_error_ctx = {
                    "to_emails": org_emails,
                    "recipient_name": uploader_name,
                    "org_name": org_name or "Your Organization",
                    "batch_code": batch.batch_code,
                    "action_label": "Missing Required Headers",
                    "reason": batch.error_summary,
                    "invalid_rows": 0,
                    "missing_pdf_count": 0,
                    "orphan_pdf_count": 0,
                    "batch_id": str(batch.id),
                }
            return {
                "status": "has_errors",
                "batch_id": str(bid),
                "missing_headers": labels,
            }

        # Clear any leftover staging rows before inserting freshly parsed ones
        for old_r in (
            session.execute(select(CaseImportRow).where(CaseImportRow.batch_id == bid))
            .scalars()
            .all()
        ):
            session.delete(old_r)
        session.flush()

        candidate_loans = {
            _cell_to_str(rdict.get("loan_id")).upper() for _rn, rdict in raw_rows
        }
        candidate_loans.discard("")
        existing_db_loans: set[str] = set()
        if candidate_loans:
            existing_db_loans = set(
                session.execute(
                    select(func.upper(Case.loan_id)).where(
                        func.upper(Case.loan_id).in_(candidate_loans),
                        Case.is_deleted.is_(False),
                        Case.status.notin_(
                            [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                        ),
                    )
                )
                .scalars()
                .all()
            )

        seen_loans: set[str] = set()
        valid_count = 0
        invalid_count = 0
        inserted_rows: list[CaseImportRow] = []

        for row_num, row_dict in raw_rows:
            st, norm, errs = _validate_single_row(
                row_dict,
                org_name=org_name,
                seen_loan_ids=seen_loans,
                existing_db_loan_ids=existing_db_loans,
            )
            if st == CaseImportRowStatus.VALID.value:
                valid_count += 1
            else:
                invalid_count += 1

            ir = CaseImportRow(
                batch_id=bid,
                row_number=row_num,
                raw_data=row_dict,
                normalized_data=norm,
                validation_status=st,
                errors=errs,
                pdf_match_status=RowPdfMatchStatus.PENDING.value,
            )
            session.add(ir)
            inserted_rows.append(ir)

        session.flush()

        has_staged_zip = bool(
            batch.zip_storage_public_id or batch.zip_storage_url
        )
        should_chain_zip = bool(trigger_zip_verify and has_staged_zip)

        missing_pdf_count = 0
        orphan_pdf_count = 0
        if not should_chain_zip:
            existing_artifacts = (
                session.execute(
                    select(BulkZipArtifact).where(BulkZipArtifact.batch_id == bid)
                )
                .scalars()
                .all()
            )
            if existing_artifacts:
                (
                    _matched,
                    missing_pdf_count,
                    _multi,
                    orphan_pdf_count,
                ) = _reconcile_rows_and_artifacts_common(
                    inserted_rows, existing_artifacts
                )
                batch.zip_status = BatchZipStatus.MATCHED.value
                batch.missing_pdf_count = missing_pdf_count
                batch.orphan_pdf_count = orphan_pdf_count

        batch.total_rows = len(inserted_rows)
        batch.valid_rows = valid_count
        batch.invalid_rows = invalid_count

        if should_chain_zip:
            batch.status = CaseImportBatchStatus.PARSING.value
            batch.zip_status = BatchZipStatus.QUEUED.value
        elif invalid_count > 0 or missing_pdf_count > 0:
            batch.status = CaseImportBatchStatus.HAS_ERRORS.value
            if batch.source_type == CaseImportSourceType.ORG_REQUEST.value and org_emails:
                notify_error_ctx = {
                    "to_emails": org_emails,
                    "recipient_name": uploader_name,
                    "org_name": org_name or "Your Organization",
                    "batch_code": batch.batch_code,
                    "action_label": "Discrepancies Found",
                    "reason": (
                        f"Validation found {invalid_count} invalid row(s) and "
                        f"{missing_pdf_count} missing PDF document(s)."
                    ),
                    "invalid_rows": invalid_count,
                    "missing_pdf_count": missing_pdf_count,
                    "orphan_pdf_count": orphan_pdf_count,
                    "batch_id": str(batch.id),
                }
        else:
            batch.status = CaseImportBatchStatus.VALIDATED.value

        result = {
            "status": batch.status.lower(),
            "batch_id": str(bid),
            "total_rows": batch.total_rows,
            "valid_rows": valid_count,
            "invalid_rows": invalid_count,
            "missing_pdf_count": missing_pdf_count,
            "orphan_pdf_count": orphan_pdf_count,
            "chained_zip_verify": should_chain_zip,
        }

    # Strictly post-commit: chain pre-confirm ZIP verifier (zero Excel-vs-ZIP race!)
    if should_chain_zip:
        _enqueue_celery_safely(
            task_name="documents.process_bulk_zip",
            queue_name=QueueName.DOCUMENTS.value,
            task_id=str(uuid.uuid4()),
            kwargs={"batch_id": str(bid), "mode": "pre_confirm"},
        )
    elif notify_error_ctx is not None:
        import_emails.enqueue_bulk_changes_requested_email(
            **notify_error_ctx,
            updated_at_ist=format_ist(now_ist()),
        )

    return result


def run_confirm_and_create_cases_sync(
    *,
    batch_id: str,
    job_id: str | None = None,
    actor_id: str | None = None,
    folder_id: str | None = None,
    folder_name: str | None = None,
    case_manager_id: str | None = None,
    arbitrator_id: str | None = None,
    register_immediately: bool = True,
    allow_partial: bool = False,
    allow_missing_pdfs: bool = False,
    default_seat_of_arbitration: str = "New Delhi",
    default_language: str = "English",
    reason: str | None = None,
) -> dict[str, Any]:
    bid = uuid.UUID(str(batch_id))
    created_count = 0
    skipped_count = 0
    failed_count = 0
    promoted_docs_count = 0
    row_errors: list[str] = []
    cm_notify_ctx: dict[str, Any] | None = None
    arb_notify_ctx: dict[str, Any] | None = None
    summary_email_ctx: dict[str, Any] | None = None
    raw_zip_to_cleanup: tuple[str | None, str | None] | None = None

    with get_sync_db() as session:
        batch = session.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == bid).with_for_update()
        ).scalar_one_or_none()
        if batch is None:
            return {"status": "missing_batch", "batch_id": str(bid)}

        resolved_actor_id = uuid.UUID(actor_id) if actor_id else batch.uploaded_by_id
        actor_user = session.get(User, resolved_actor_id)
        actor_staff_code = actor_user.staff_code if actor_user else None

        org: ClientOrg | None = (
            session.get(ClientOrg, batch.client_org_id) if batch.client_org_id else None
        )
        serial_prefix = (org.serial_prefix or org.code) if org else None

        # Resolve folder (prefer pre-created folder_id from queue_confirm_batch)
        folder: BulkCaseFolder | None = None
        if folder_id:
            folder = session.get(BulkCaseFolder, uuid.UUID(folder_id))
        elif batch.folder_id:
            folder = session.get(BulkCaseFolder, batch.folder_id)
        elif org is not None:
            f_name = (
                folder_name.strip()
                if folder_name and folder_name.strip()
                else f"{org.name} — {now_ist().strftime('%B %Y')}"
            )
            folder = BulkCaseFolder(
                folder_code=next_folder_code_sync(session),
                name=f_name[:200],
                client_org_id=org.id,
                created_by_id=resolved_actor_id,
                status=BulkFolderStatus.OPEN.value,
            )
            session.add(folder)
            session.flush()
            batch.folder_id = folder.id

        resolved_cm_id = (
            uuid.UUID(case_manager_id)
            if case_manager_id
            else (folder.assigned_case_manager_id if folder else None)
        )
        resolved_arb_id = (
            uuid.UUID(arbitrator_id)
            if arbitrator_id
            else (folder.assigned_arbitrator_id if folder else None)
        )
        cm_user = session.get(User, resolved_cm_id) if resolved_cm_id else None
        arb_user = session.get(User, resolved_arb_id) if resolved_arb_id else None
        if folder is not None:
            if cm_user:
                folder.assigned_case_manager_id = cm_user.id
            if arb_user:
                folder.assigned_arbitrator_id = arb_user.id

        rows = (
            session.execute(
                select(CaseImportRow)
                .where(CaseImportRow.batch_id == bid)
                .order_by(CaseImportRow.row_number.asc())
            )
            .scalars()
            .all()
        )
        yr = current_year_ist()
        now = utcnow()
        assign_reason = (reason or f"Bulk confirmed from batch {batch.batch_code}").strip()

        for chunk_start in range(0, len(rows), _CONFIRM_CHUNK_SIZE):
            chunk = rows[chunk_start : chunk_start + _CONFIRM_CHUNK_SIZE]
            for row in chunk:
                if row.validation_status == CaseImportRowStatus.IMPORTED.value:
                    continue
                if row.validation_status == CaseImportRowStatus.SKIPPED.value:
                    skipped_count += 1
                    continue
                if row.validation_status != CaseImportRowStatus.VALID.value:
                    if allow_partial:
                        row.validation_status = CaseImportRowStatus.SKIPPED.value
                        skipped_count += 1
                        continue
                    failed_count += 1
                    row_errors.append(f"Row {row.row_number}: status {row.validation_status}")
                    continue
                if (
                    batch.zip_status == BatchZipStatus.MATCHED.value
                    and row.pdf_match_status == RowPdfMatchStatus.MISSING_PDF.value
                    and not allow_missing_pdfs
                ):
                    row.validation_status = CaseImportRowStatus.SKIPPED.value
                    skipped_count += 1
                    row_errors.append(f"Row {row.row_number}: skipped (missing PDF).")
                    continue

                norm = row.normalized_data or {}
                try:
                    with session.begin_nested():
                        loan_id = str(norm["loan_id"]).strip().upper()
                        case_no = next_case_number_sync(session, yr) if register_immediately else None
                        client_serial_no: str | None = None
                        if register_immediately and serial_prefix:
                            sseq = next_sequence_value_sync(
                                session, f"CLIENT_SERIAL:{serial_prefix.upper()}:{yr}"
                            )
                            client_serial_no = f"{serial_prefix.upper()}-{yr}-{sseq:04d}"

                        claim_amt = (
                            Decimal(str(norm["claim_amount"]))
                            if norm.get("claim_amount") is not None
                            else None
                        )
                        int_rate = (
                            Decimal(str(norm["interest_rate"]))
                            if norm.get("interest_rate") is not None
                            else None
                        )
                        agr_date = (
                            date.fromisoformat(norm["agreement_date"])
                            if norm.get("agreement_date")
                            else None
                        )
                        def_date = (
                            date.fromisoformat(norm["default_date"])
                            if norm.get("default_date")
                            else None
                        )

                        case = Case(
                            case_no=case_no,
                            client_serial_no=client_serial_no,
                            loan_id=loan_id,
                            claimant_org_id=batch.client_org_id,
                            created_by_id=resolved_actor_id,
                            import_batch_id=batch.id,
                            bulk_folder_id=folder.id if folder else None,
                            title=str(norm.get("title") or f"Dispute {loan_id}")[:240],
                            dispute_category=str(norm.get("dispute_category") or "Arbitration")[:80],
                            claim_amount=claim_amt,
                            interest_rate=int_rate,
                            currency=str(norm.get("currency") or "INR")[:3],
                            agreement_date=agr_date,
                            default_date=def_date,
                            seat_of_arbitration=default_seat_of_arbitration,
                            language=default_language,
                            description=norm.get("description"),
                            status=(
                                CaseStatus.REGISTERED.value
                                if register_immediately
                                else CaseStatus.DRAFT.value
                            ),
                            registered_at=now if register_immediately else None,
                            is_deleted=False,
                        )
                        session.add(case)
                        session.flush()

                        # Primary Claimant party
                        session.add(
                            CaseParty(
                                case_id=case.id,
                                role=PartyRole.CLAIMANT.value,
                                full_name=str(norm.get("claimant_name") or (org.name if org else "Claimant"))[:160],
                                email=norm.get("claimant_email"),
                                phone=norm.get("claimant_phone"),
                                is_primary=True,
                            )
                        )

                        # Primary Respondent (Borrower) user & party
                        resp_user_id = _ensure_respondent_user_sync(
                            session,
                            loan_id=loan_id,
                            full_name=str(norm["respondent_name"]),
                            email=norm.get("respondent_email"),
                            phone=norm.get("respondent_phone"),
                        )
                        session.add(
                            CaseParty(
                                case_id=case.id,
                                user_id=resp_user_id,
                                role=PartyRole.RESPONDENT.value,
                                full_name=str(norm["respondent_name"])[:160],
                                email=norm.get("respondent_email"),
                                phone=norm.get("respondent_phone"),
                                address=norm.get("respondent_address"),
                                is_primary=True,
                            )
                        )

                        # Optional Co-borrower 1
                        if norm.get("co_borrower_1_name"):
                            session.add(
                                CaseParty(
                                    case_id=case.id,
                                    role=PartyRole.RESPONDENT.value,
                                    full_name=str(norm["co_borrower_1_name"])[:160],
                                    email=norm.get("co_borrower_1_email"),
                                    phone=norm.get("co_borrower_1_phone"),
                                    is_primary=False,
                                )
                            )

                        # Status history
                        session.add(
                            CaseStatusHistory(
                                case_id=case.id,
                                from_status=None,
                                to_status=case.status,
                                actor_id=resolved_actor_id,
                                actor_staff_code_snapshot=actor_staff_code,
                                reason=assign_reason,
                            )
                        )

                        # Initialize Stage 01 workflow when registered immediately
                        if register_immediately:
                            _init_workflow_stage_01_sync(
                                session,
                                case_id=case.id,
                                actor_id=resolved_actor_id,
                                actor_staff_code=actor_staff_code,
                            )

                        # Promote matched ZIP artifacts into Stage 01 Case Vault
                        matched_artifacts = (
                            session.execute(
                                select(BulkZipArtifact).where(
                                    BulkZipArtifact.batch_id == bid,
                                    BulkZipArtifact.matched_row_id == row.id,
                                    BulkZipArtifact.status.in_(
                                        [
                                            BulkZipArtifactStatus.MATCHED.value,
                                            BulkZipArtifactStatus.UPLOADED.value,
                                        ]
                                    ),
                                    BulkZipArtifact.vault_document_id.is_(None),
                                )
                            )
                            .scalars()
                            .all()
                        )
                        for art in matched_artifacts:
                            mime = (
                                art.mime_type
                                or mimetypes.guess_type(art.original_filename)[0]
                                or "application/pdf"
                            )
                            doc = CaseDocument(
                                case_id=case.id,
                                stage_no=1,
                                doc_type=art.doc_type or BulkZipDocType.OTHER.value,
                                visibility=DocumentVisibility.SHARED_WITH_PARTIES.value,
                                version_no=1,
                                original_filename=art.original_filename,
                                mime_type=mime[:120],
                                file_size_bytes=int(art.file_size_bytes or 0),
                                cloudinary_public_id=art.cloudinary_public_id,
                                secure_url=art.secure_url,
                                sha256_hash=art.sha256_hash,
                                uploaded_by_id=resolved_actor_id,
                                is_locked=False,
                            )
                            session.add(doc)
                            session.flush()
                            art.matched_case_id = case.id
                            art.vault_document_id = doc.id
                            art.status = BulkZipArtifactStatus.UPLOADED.value
                            promoted_docs_count += 1

                        # Folder Case Manager assignment
                        if cm_user is not None:
                            session.add(
                                CaseManagerAssignment(
                                    case_id=case.id,
                                    case_manager_id=cm_user.id,
                                    assignment_role=AssignmentRole.PRIMARY.value,
                                    is_active=True,
                                    manager_staff_code_snapshot=cm_user.staff_code,
                                    assigned_by_id=resolved_actor_id,
                                    assigned_at=now,
                                    reason=assign_reason,
                                )
                            )

                        # Folder Arbitrator invitation (Vault remains locked until Sec 12(1))
                        if arb_user is not None:
                            session.add(
                                ArbitratorAssignment(
                                    case_id=case.id,
                                    arbitrator_user_id=arb_user.id,
                                    status=ArbitratorAssignmentStatus.INVITED,
                                    vault_unlocked=False,
                                    invited_by_id=resolved_actor_id,
                                    reason=assign_reason,
                                )
                            )

                        row.created_case_id = case.id
                        row.validation_status = CaseImportRowStatus.IMPORTED.value
                        created_count += 1

                except Exception as exc:
                    failed_count += 1
                    row_errors.append(f"Row {row.row_number}: {exc}"[:300])
                    logger.warning(
                        f"Bulk confirm failed for batch {batch.batch_code} row {row.row_number}: {exc}"
                    )

            # Update job progress per chunk
            if job_id:
                try:
                    j = session.get(BackgroundJob, uuid.UUID(str(job_id)))
                    if j is not None:
                        done = created_count + skipped_count + failed_count
                        j.processed_count = done
                        total = max(j.total_count or len(rows), 1)
                        j.progress_pct = min(99, int((done / total) * 100))
                except Exception:
                    pass
            session.flush()

        # Finalize batch counters & status
        batch.created_cases_count = (batch.created_cases_count or 0) + created_count
        if failed_count == 0 and created_count > 0:
            batch.status = CaseImportBatchStatus.COMPLETED.value
        elif created_count > 0 and failed_count > 0:
            batch.status = CaseImportBatchStatus.COMPLETED.value
            batch.error_summary = f"Completed with {failed_count} failed row(s): " + "; ".join(
                row_errors[:5]
            )[:1200]
        elif created_count == 0 and failed_count > 0:
            batch.status = CaseImportBatchStatus.FAILED.value
            batch.error_summary = "; ".join(row_errors[:10])[:1500]
        else:
            batch.status = CaseImportBatchStatus.COMPLETED.value

        # Schedule raw ZIP cleanup after commit if all done
        if batch.zip_storage_public_id or batch.zip_storage_url:
            raw_zip_to_cleanup = (batch.zip_storage_public_id, batch.zip_storage_url)
            batch.zip_storage_public_id = None
            batch.zip_storage_url = None

        write_audit_log_sync(
            session,
            AuditEvent(
                entity_type="case_import_batch",
                entity_id=str(batch.id),
                action="IMPORT_BATCH_CONFIRMED",
                actor_id=resolved_actor_id,
                actor_staff_code_snapshot=actor_staff_code,
                actor_role_snapshot=actor_user.primary_role if actor_user else "SYSTEM",
                reason=assign_reason,
                new_value={
                    "status": batch.status,
                    "created_cases_count": created_count,
                    "skipped_count": skipped_count,
                    "failed_count": failed_count,
                    "promoted_docs_count": promoted_docs_count,
                    "folder_id": str(folder.id) if folder else None,
                    "folder_code": folder.folder_code if folder else None,
                },
            ),
        )

        # Prepare post-commit notification contexts
        org_name = org.name if org else "Client Organization"
        ts_ist = format_ist(now_ist())
        if cm_user is not None and cm_user.email and created_count > 0 and folder is not None:
            cm_notify_ctx = {
                "to_email": cm_user.email,
                "recipient_name": cm_user.full_name,
                "recipient_role": "CASE_MANAGER",
                "folder_code": folder.folder_code,
                "folder_name": folder.name,
                "org_name": org_name,
                "case_count": created_count,
                "assigned_at_ist": ts_ist,
                "folder_id": str(folder.id),
                "reason": assign_reason,
                "requires_sec12": False,
            }
        if arb_user is not None and arb_user.email and created_count > 0 and folder is not None:
            arb_notify_ctx = {
                "to_email": arb_user.email,
                "recipient_name": arb_user.full_name,
                "recipient_role": "ARBITRATOR",
                "folder_code": folder.folder_code,
                "folder_name": folder.name,
                "org_name": org_name,
                "case_count": created_count,
                "assigned_at_ist": ts_ist,
                "folder_id": str(folder.id),
                "reason": assign_reason,
                "requires_sec12": True,
            }
        if actor_user is not None and actor_user.email:
            summary_email_ctx = {
                "to_email": actor_user.email,
                "recipient_name": actor_user.full_name,
                "batch_code": batch.batch_code,
                "org_name": org_name,
                "created_count": created_count,
                "skipped_count": skipped_count,
                "failed_count": failed_count,
                "promoted_docs_count": promoted_docs_count,
                "folder_code": folder.folder_code if folder else None,
                "completed_at_ist": ts_ist,
                "batch_id": str(batch.id),
            }

        if job_id:
            try:
                j = session.get(BackgroundJob, uuid.UUID(str(job_id)))
                if j is not None:
                    j.progress_pct = 100
                    j.status = (
                        JobStatus.FAILED.value
                        if (created_count == 0 and failed_count > 0)
                        else JobStatus.COMPLETED.value
                    )
                    j.finished_at = utcnow()
            except Exception:
                pass

        result = {
            "status": batch.status.lower(),
            "batch_id": str(bid),
            "batch_code": batch.batch_code,
            "folder_id": str(folder.id) if folder else None,
            "folder_code": folder.folder_code if folder else None,
            "created_count": created_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "promoted_docs_count": promoted_docs_count,
            "errors": row_errors[:20],
        }

    # Strictly post-commit cleanup & email dispatch
    if raw_zip_to_cleanup is not None:
        _cleanup_storage_ref(*raw_zip_to_cleanup)
    if cm_notify_ctx is not None:
        import_emails.enqueue_bulk_folder_assigned_email(**cm_notify_ctx)
    if arb_notify_ctx is not None:
        import_emails.enqueue_bulk_folder_assigned_email(**arb_notify_ctx)
    if summary_email_ctx is not None and hasattr(import_emails, "enqueue_bulk_import_summary_email"):
        import_emails.enqueue_bulk_import_summary_email(**summary_email_ctx)

    return result