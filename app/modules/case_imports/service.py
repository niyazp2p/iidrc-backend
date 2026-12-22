import csv
import io
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
import phonenumbers
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async, write_audit_log_sync
from app.core.cloudinary_storage import (
    build_import_folder,
    generate_signed_url,
    upload_bytes_async,
)
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    StorageError,
    ValidationDomainError,
)
from app.core.id_generator import (
    next_batch_code,
    next_case_number_sync,
    next_sequence_value_sync,
)
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.time_utils import format_ist, now_ist, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import RequestMeta
from app.modules.case_imports.emails import enqueue_bulk_import_summary_email
from app.modules.case_imports.models import (
    CaseImportBatch,
    CaseImportBatchStatus,
    CaseImportFileFormat,
    CaseImportRow,
    CaseImportRowStatus,
)
from app.modules.case_imports.schemas import (
    BatchActionResponse,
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
from app.modules.cases.models import Case, CaseParty, CaseStatus, CaseStatusHistory, PartyRole
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.platform_users.models import ClientOrg
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

TEMPLATE_COLUMNS: list[str] = [
    "loan_id",
    "title",
    "dispute_category",
    "claim_amount",
    "interest_rate",
    "currency",
    "default_date",
    "claimant_name",
    "claimant_email",
    "claimant_phone",
    "respondent_name",
    "respondent_email",
    "respondent_phone",
    "respondent_address",
    "description",
]

DISPUTE_CATEGORIES = [
    "Arbitration",
    "Mediation",
    "Conciliation",
    "Negotiation",
    "MSME Commercial",
]

INDIAN_STATES = [
    "Andhra Pradesh",
    "Delhi",
    "Gujarat",
    "Karnataka",
    "Maharashtra",
    "Tamil Nadu",
    "Telangana",
    "Uttar Pradesh",
    "West Bengal",
]

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CONFIRM_CHUNK_SIZE = 100


def build_import_template_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Cases"

    header_fill = PatternFill("solid", fgColor="111827")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")

    for col_idx, col_name in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=col_name)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[cell.column_letter].width = max(18, len(col_name) + 6)

    sample = [
        "LN-2026-1001",
        "Apex Finance vs. Rajesh Kumar",
        "Arbitration",
        "250000.00",
        "12.5",
        "INR",
        "2026-06-15",
        "Apex Finance Ltd.",
        "legal@apexfinance.in",
        "+919811111111",
        "Rajesh Kumar",
        "rajesh@example.com",
        "+919822222222",
        "MG Road, Bengaluru, Karnataka",
        "Retail loan default arbitration claim.",
    ]
    ws.append(sample)

    cat_dv = DataValidation(
        type="list",
        formula1=f'"{",".join(DISPUTE_CATEGORIES)}"',
        allow_blank=False,
    )
    ws.add_data_validation(cat_dv)
    cat_dv.add("C2:C1000")

    ref_ws = wb.create_sheet("Reference")
    ref_ws.append(["Dispute Categories", "Sample States"])
    for i in range(max(len(DISPUTE_CATEGORIES), len(INDIAN_STATES))):
        cat = DISPUTE_CATEGORIES[i] if i < len(DISPUTE_CATEGORIES) else ""
        st = INDIAN_STATES[i] if i < len(INDIAN_STATES) else ""
        ref_ws.append([cat, st])

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _normalize_key(k: Any) -> str:
    return str(k or "").strip().lower().replace(" ", "_").replace("-", "_")


def _parse_rows_from_bytes(file_format: str, raw_bytes: bytes) -> list[dict[str, Any]]:
    if file_format == CaseImportFileFormat.CSV.value:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        rows: list[dict[str, Any]] = []
        for r in reader:
            cleaned = {
                _normalize_key(k): (v.strip() if isinstance(v, str) else v)
                for k, v in r.items()
                if k
            }
            if any(v not in (None, "") for v in cleaned.values()):
                rows.append(cleaned)
        return rows

    wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    try:
        ws = wb["Cases"] if "Cases" in wb.sheetnames else wb.active
        iterator = ws.iter_rows(values_only=True)
        headers_raw = next(iterator, None)
        if not headers_raw:
            return []
        headers = [_normalize_key(h) for h in headers_raw]
        rows = []
        for values in iterator:
            if not values or all(v is None or str(v).strip() == "" for v in values):
                continue
            row_dict: dict[str, Any] = {}
            for idx, key in enumerate(headers):
                if not key:
                    continue
                val = values[idx] if idx < len(values) else None
                if isinstance(val, (datetime, date)):
                    row_dict[key] = val.isoformat()[:10]
                elif val is not None:
                    row_dict[key] = str(val).strip()
                else:
                    row_dict[key] = None
            rows.append(row_dict)
        return rows
    finally:
        wb.close()


def _validate_phone(
    raw_phone: str | None, field_name: str, errors: list[dict[str, str]]
) -> str | None:
    if not raw_phone:
        return None
    s = str(raw_phone).strip()
    try:
        parsed = phonenumbers.parse(s, "IN")
        if not phonenumbers.is_valid_number(parsed):
            errors.append({"field": field_name, "message": "Invalid phone number."})
            return s
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except Exception:
        errors.append({"field": field_name, "message": "Unparseable phone number."})
        return s


def _validate_email(
    raw_email: str | None, field_name: str, errors: list[dict[str, str]]
) -> str | None:
    if not raw_email:
        return None
    s = str(raw_email).strip().lower()
    if not _EMAIL_RE.match(s):
        errors.append({"field": field_name, "message": "Invalid email address."})
    return s


def _validate_single_row(
    row: CaseImportRow,
    seen_loan_ids: set[str],
    existing_db_loan_ids: set[str],
) -> bool:
    if row.validation_status == CaseImportRowStatus.IMPORTED.value:
        return True
    if row.validation_status == CaseImportRowStatus.SKIPPED.value:
        row.errors = []
        return True

    raw = row.raw_data or {}
    errors: list[dict[str, str]] = []

    loan_id = str(raw.get("loan_id") or "").strip().upper()
    if not loan_id:
        errors.append({"field": "loan_id", "message": "loan_id is required."})
    else:
        if loan_id in seen_loan_ids:
            errors.append(
                {"field": "loan_id", "message": f"Duplicate loan_id '{loan_id}' within batch."}
            )
        elif loan_id in existing_db_loan_ids:
            errors.append(
                {
                    "field": "loan_id",
                    "message": f"Active case already exists for loan_id '{loan_id}'.",
                }
            )
        seen_loan_ids.add(loan_id)

    title = str(raw.get("title") or "").strip()
    if len(title) < 3:
        errors.append({"field": "title", "message": "title must be at least 3 characters."})

    category = str(raw.get("dispute_category") or "Arbitration").strip()
    if not category:
        errors.append({"field": "dispute_category", "message": "dispute_category is required."})

    claim_amount_raw = raw.get("claim_amount")
    claim_amount: Decimal | None = None
    if claim_amount_raw in (None, ""):
        errors.append({"field": "claim_amount", "message": "claim_amount is required."})
    else:
        try:
            claim_amount = Decimal(str(claim_amount_raw).replace(",", "").strip())
            if claim_amount < 0:
                errors.append(
                    {"field": "claim_amount", "message": "claim_amount cannot be negative."}
                )
        except (InvalidOperation, ValueError):
            errors.append(
                {"field": "claim_amount", "message": "claim_amount must be a valid number."}
            )

    interest_rate_str: str | None = None
    if raw.get("interest_rate") not in (None, ""):
        try:
            ir = Decimal(str(raw["interest_rate"]).strip())
            if ir < 0 or ir > 100:
                errors.append(
                    {"field": "interest_rate", "message": "interest_rate must be 0..100."}
                )
            else:
                interest_rate_str = str(ir)
        except (InvalidOperation, ValueError):
            errors.append({"field": "interest_rate", "message": "Invalid interest_rate."})

    currency = str(raw.get("currency") or "INR").strip().upper() or "INR"
    if len(currency) != 3:
        errors.append({"field": "currency", "message": "currency must be a 3-letter code."})

    claimant_name = str(raw.get("claimant_name") or "").strip()
    if len(claimant_name) < 2:
        errors.append({"field": "claimant_name", "message": "claimant_name is required."})

    respondent_name = str(raw.get("respondent_name") or "").strip()
    if len(respondent_name) < 2:
        errors.append({"field": "respondent_name", "message": "respondent_name is required."})

    claimant_email = _validate_email(raw.get("claimant_email"), "claimant_email", errors)
    respondent_email = _validate_email(raw.get("respondent_email"), "respondent_email", errors)
    claimant_phone = _validate_phone(raw.get("claimant_phone"), "claimant_phone", errors)
    respondent_phone = _validate_phone(raw.get("respondent_phone"), "respondent_phone", errors)

    default_date_raw = raw.get("default_date")
    default_date_str: str | None = None
    if default_date_raw not in (None, ""):
        try:
            default_date_str = date.fromisoformat(str(default_date_raw).strip()[:10]).isoformat()
        except ValueError:
            errors.append(
                {"field": "default_date", "message": "default_date must be YYYY-MM-DD."}
            )

    row.errors = errors
    if errors:
        row.validation_status = CaseImportRowStatus.INVALID.value
        row.normalized_data = None
        return False

    row.validation_status = CaseImportRowStatus.VALID.value
    row.normalized_data = {
        "loan_id": loan_id,
        "title": title,
        "dispute_category": category,
        "claim_amount": str(claim_amount),
        "interest_rate": interest_rate_str,
        "currency": currency,
        "default_date": default_date_str,
        "claimant_name": claimant_name,
        "claimant_email": claimant_email,
        "claimant_phone": claimant_phone,
        "respondent_name": respondent_name,
        "respondent_email": respondent_email,
        "respondent_phone": respondent_phone,
        "respondent_address": str(raw.get("respondent_address") or "").strip() or None,
        "description": str(raw.get("description") or "").strip() or None,
    }
    return True


def _download_batch_bytes_sync(batch: CaseImportBatch) -> bytes:
    if batch.storage_public_id:
        url = generate_signed_url(
            public_id=batch.storage_public_id,
            resource_type="raw",
            delivery_type="authenticated",
            as_attachment=True,
        )
        try:
            with httpx.Client(timeout=60.0, follow_redirects=True) as client:
                resp = client.get(url)
                resp.raise_for_status()
                return resp.content
        except Exception as exc:
            raise StorageError(
                f"Failed downloading import file for {batch.batch_code}: {exc}"
            ) from exc

    local_fallback = Path(f"/tmp/iidrc_imports/{batch.id}_{Path(batch.file_name).name}")
    if local_fallback.is_file():
        return local_fallback.read_bytes()
    raise StorageError(f"No stored file found for batch {batch.batch_code}.")


def _revalidate_batch_sync(session, batch: CaseImportBatch) -> tuple[int, int]:
    rows = (
        session.execute(
            select(CaseImportRow)
            .where(CaseImportRow.batch_id == batch.id)
            .order_by(CaseImportRow.row_number.asc())
        )
        .scalars()
        .all()
    )

    candidate_loans = {
        str((r.raw_data or {}).get("loan_id") or "").strip().upper()
        for r in rows
        if (r.raw_data or {}).get("loan_id")
    }
    existing_db_loans: set[str] = set()
    if candidate_loans:
        db_rows = session.execute(
            select(func.upper(Case.loan_id)).where(
                Case.loan_id.is_not(None),
                Case.is_deleted.is_(False),
                Case.status.notin_([CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]),
                func.upper(Case.loan_id).in_(list(candidate_loans)),
            )
        ).all()
        existing_db_loans = {r[0] for r in db_rows if r[0]}

    seen_loans: set[str] = set()
    valid_cnt = 0
    invalid_cnt = 0
    for r in rows:
        ok = _validate_single_row(r, seen_loans, existing_db_loans)
        if r.validation_status == CaseImportRowStatus.INVALID.value:
            invalid_cnt += 1
        elif ok:
            valid_cnt += 1

    batch.total_rows = len(rows)
    batch.valid_rows = valid_cnt
    batch.invalid_rows = invalid_cnt
    batch.status = (
        CaseImportBatchStatus.HAS_ERRORS.value
        if invalid_cnt > 0
        else CaseImportBatchStatus.VALIDATED.value
    )
    return valid_cnt, invalid_cnt


def run_parse_and_validate_sync(*, batch_id: str, job_id: str | None = None) -> dict[str, Any]:
    bid = uuid.UUID(batch_id)
    with get_sync_db() as session:
        batch = session.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == bid)
        ).scalar_one_or_none()
        if batch is None:
            return {"status": "not_found", "batch_id": batch_id}

        batch.status = CaseImportBatchStatus.PARSING.value
        session.flush()

        try:
            raw_bytes = _download_batch_bytes_sync(batch)
            parsed_rows = _parse_rows_from_bytes(batch.file_format, raw_bytes)
        except Exception as exc:
            batch.status = CaseImportBatchStatus.FAILED.value
            batch.error_summary = str(exc)[:1000]
            return {"status": "failed", "batch_id": batch_id, "error": str(exc)}

        existing_rows = (
            session.execute(select(CaseImportRow).where(CaseImportRow.batch_id == batch.id))
            .scalars()
            .all()
        )
        if not existing_rows:
            for idx, rdata in enumerate(parsed_rows, start=1):
                session.add(
                    CaseImportRow(
                        batch_id=batch.id,
                        row_number=idx,
                        raw_data=rdata,
                        validation_status=CaseImportRowStatus.PENDING.value,
                        errors=[],
                    )
                )
            session.flush()

        valid_cnt, invalid_cnt = _revalidate_batch_sync(session, batch)
        return {
            "status": batch.status,
            "batch_id": batch_id,
            "batch_code": batch.batch_code,
            "total_rows": batch.total_rows,
            "valid_rows": valid_cnt,
            "invalid_rows": invalid_cnt,
        }


def run_confirm_and_create_cases_sync(
    *, batch_id: str, job_id: str | None = None
) -> dict[str, Any]:
    bid = uuid.UUID(batch_id)
    now = utcnow()
    year = now.year

    created_count = 0
    failed_count = 0
    summary_payload: dict[str, Any] | None = None

    with get_sync_db() as session:
        batch = session.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == bid)
        ).scalar_one_or_none()
        if batch is None:
            return {"status": "not_found", "batch_id": batch_id}

        org = session.get(ClientOrg, batch.client_org_id) if batch.client_org_id else None
        resp_role = session.execute(
            select(Role).where(Role.code == RoleCode.RESPONDENT.value)
        ).scalar_one_or_none()

        rows = (
            session.execute(
                select(CaseImportRow)
                .where(
                    CaseImportRow.batch_id == batch.id,
                    CaseImportRow.validation_status == CaseImportRowStatus.VALID.value,
                    CaseImportRow.created_case_id.is_(None),
                )
                .order_by(CaseImportRow.row_number.asc())
            )
            .scalars()
            .all()
        )

        for idx in range(0, len(rows), _CONFIRM_CHUNK_SIZE):
            chunk = rows[idx : idx + _CONFIRM_CHUNK_SIZE]
            for row in chunk:
                norm = row.normalized_data or {}
                loan_id = str(norm.get("loan_id") or "").strip().upper()
                try:
                    with session.begin_nested():
                        case_no = next_case_number_sync(session, year=year)
                        client_serial: str | None = None
                        if org is not None:
                            prefix = (org.serial_prefix or org.code).upper()
                            seq = next_sequence_value_sync(
                                session, f"CLIENT_SERIAL:{org.code.upper()}:{year}"
                            )
                            client_serial = f"{prefix}-{year}-{seq:04d}"

                        claim_amt = Decimal(str(norm["claim_amount"]))
                        interest_rate = (
                            Decimal(str(norm["interest_rate"]))
                            if norm.get("interest_rate") is not None
                            else None
                        )
                        default_dt = (
                            date.fromisoformat(norm["default_date"])
                            if norm.get("default_date")
                            else None
                        )

                        case = Case(
                            case_no=case_no,
                            client_serial_no=client_serial,
                            loan_id=loan_id or None,
                            claimant_org_id=batch.client_org_id,
                            created_by_id=batch.uploaded_by_id,
                            import_batch_id=batch.id,
                            title=str(norm["title"]),
                            dispute_category=str(norm["dispute_category"]),
                            claim_amount=claim_amt,
                            interest_rate=interest_rate,
                            currency=str(norm.get("currency") or "INR"),
                            default_date=default_dt,
                            description=norm.get("description"),
                            status=CaseStatus.REGISTERED.value,
                            current_stage=1,
                            registered_at=now,
                        )
                        session.add(case)
                        session.flush()

                        resp_user_id: uuid.UUID | None = None
                        if loan_id and resp_role is not None:
                            existing_resp = session.execute(
                                select(User).where(func.upper(User.loan_id) == loan_id).limit(1)
                            ).scalar_one_or_none()
                            if existing_resp is not None:
                                resp_user_id = existing_resp.id
                            else:
                                r_email = norm.get("respondent_email")
                                if (
                                    r_email
                                    and session.execute(
                                        select(User.id)
                                        .where(func.lower(User.email) == r_email)
                                        .limit(1)
                                    ).scalar_one_or_none()
                                ):
                                    r_email = None
                                resp_user = User(
                                    email=r_email,
                                    phone=norm.get("respondent_phone"),
                                    full_name=str(norm["respondent_name"]),
                                    password_hash=None,
                                    loan_id=loan_id,
                                    scope=RoleScope.CASE_PARTY.value,
                                    status=UserStatus.ACTIVE.value,
                                    token_version=1,
                                    must_change_password=False,
                                )
                                session.add(resp_user)
                                session.flush()
                                session.add(
                                    UserRole(
                                        user_id=resp_user.id,
                                        role_id=resp_role.id,
                                        assigned_by_id=batch.uploaded_by_id,
                                    )
                                )
                                resp_user_id = resp_user.id

                        session.add(
                            CaseParty(
                                case_id=case.id,
                                party_role=PartyRole.CLAIMANT.value,
                                full_name=str(norm["claimant_name"]),
                                email=norm.get("claimant_email"),
                                phone=norm.get("claimant_phone"),
                                is_primary=True,
                            )
                        )
                        session.add(
                            CaseParty(
                                case_id=case.id,
                                user_id=resp_user_id,
                                party_role=PartyRole.RESPONDENT.value,
                                full_name=str(norm["respondent_name"]),
                                email=norm.get("respondent_email"),
                                phone=norm.get("respondent_phone"),
                                address=norm.get("respondent_address"),
                                is_primary=True,
                            )
                        )
                        session.add(
                            CaseStatusHistory(
                                case_id=case.id,
                                from_status=None,
                                to_status=CaseStatus.REGISTERED.value,
                                changed_by_id=batch.uploaded_by_id,
                                reason=(
                                    f"Bulk import batch {batch.batch_code} row {row.row_number}"
                                ),
                            )
                        )

                        row.validation_status = CaseImportRowStatus.IMPORTED.value
                        row.created_case_id = case.id
                        row.errors = []
                    created_count += 1
                except Exception as exc:
                    failed_count += 1
                    row.validation_status = CaseImportRowStatus.INVALID.value
                    row.errors = [{"field": "import", "message": str(exc)[:400]}]
            session.flush()

        batch.created_cases_count = int(batch.created_cases_count or 0) + created_count
        if failed_count > 0 and created_count > 0:
            batch.status = CaseImportBatchStatus.PARTIAL.value
        elif failed_count > 0 and created_count == 0:
            batch.status = CaseImportBatchStatus.FAILED.value
        else:
            batch.status = CaseImportBatchStatus.COMPLETED.value

        write_audit_log_sync(
            session,
            AuditEvent(
                entity_type="IMPORT_BATCH",
                entity_id=str(batch.id),
                action="IMPORT_BATCH_CONFIRMED",
                actor_id=batch.uploaded_by_id,
                new_value={
                    "batch_code": batch.batch_code,
                    "created_cases": created_count,
                    "failed_rows": failed_count,
                    "status": batch.status,
                },
            ),
        )

        uploader = session.get(User, batch.uploaded_by_id)
        if uploader and uploader.email:
            summary_payload = {
                "to_email": uploader.email,
                "full_name": uploader.full_name,
                "batch_code": batch.batch_code,
                "file_name": batch.file_name,
                "status": batch.status,
                "total_rows": batch.total_rows,
                "valid_rows": batch.valid_rows,
                "invalid_rows": batch.invalid_rows,
                "created_cases_count": batch.created_cases_count,
                "completed_at_ist": format_ist(now_ist()),
                "batch_id": str(batch.id),
            }

        result = {
            "status": batch.status,
            "batch_id": batch_id,
            "batch_code": batch.batch_code,
            "created_cases": created_count,
            "failed_rows": failed_count,
            "partial": batch.status == CaseImportBatchStatus.PARTIAL.value,
        }

    if summary_payload is not None:
        enqueue_bulk_import_summary_email(**summary_payload)

    return result


# ---------------------------------------------------------------------------
# Async FastAPI Service Functions
# ---------------------------------------------------------------------------


async def upload_import_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    file_name: str,
    raw_bytes: bytes,
    client_org_id: uuid.UUID | None,
    meta: RequestMeta,
) -> ImportBatchCreateResponse:
    ext = Path(file_name).suffix.lower()
    if ext == ".xlsx":
        file_format = CaseImportFileFormat.XLSX
    elif ext == ".csv":
        file_format = CaseImportFileFormat.CSV
    else:
        raise ValidationDomainError("Only .xlsx and .csv files are supported.")

    if not raw_bytes:
        raise ValidationDomainError("Uploaded file is empty.")
    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(raw_bytes) > max_bytes:
        raise ValidationDomainError(f"File exceeds {settings.MAX_UPLOAD_SIZE_MB} MB limit.")

    if client_org_id is not None:
        org = await db.get(ClientOrg, client_org_id)
        if org is None:
            raise NotFoundError("Client organization not found.", code="ORG_NOT_FOUND")

    batch_id = uuid.uuid4()
    batch_code = await next_batch_code(db)
    storage_public_id: str | None = None
    storage_url: str | None = None

    try:
        uploaded = await upload_bytes_async(
            data=raw_bytes,
            filename=file_name,
            folder=build_import_folder(batch_code),
            delivery_type="authenticated",
            force_raw=True,
        )
        storage_public_id = uploaded.public_id
        storage_url = uploaded.secure_url
    except StorageError:
        local_dir = Path("/tmp/iidrc_imports")
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / f"{batch_id}_{Path(file_name).name}").write_bytes(raw_bytes)

    batch = CaseImportBatch(
        id=batch_id,
        batch_code=batch_code,
        client_org_id=client_org_id,
        uploaded_by_id=principal.user_id,
        file_name=file_name,
        file_format=file_format.value,
        storage_public_id=storage_public_id,
        storage_url=storage_url,
        status=CaseImportBatchStatus.PARSING.value,
    )
    db.add(batch)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_UPLOADED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "batch_code": batch_code,
                "file_name": file_name,
                "format": file_format.value,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(batch)

    async_res = celery_app.send_task(
        "imports.parse_and_validate_batch",
        kwargs={"batch_id": str(batch.id)},
        queue=QueueName.IMPORTS.value,
    )
    job = BackgroundJob(
        celery_task_id=str(async_res.id),
        idempotency_key=f"IMPORT_PARSE:{batch.id}:{async_res.id}",
        job_type="IMPORT_PARSE",
        queue_name=QueueName.IMPORTS.value,
        entity_type="IMPORT_BATCH",
        entity_id=str(batch.id),
        triggered_by_id=principal.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()
    batch.job_id = job.id
    await db.commit()

    return ImportBatchCreateResponse(
        id=batch.id,
        batch_code=batch.batch_code,
        client_org_id=batch.client_org_id,
        file_name=batch.file_name,
        file_format=file_format,
        status=CaseImportBatchStatus(batch.status),
        job_id=job.id,
        celery_task_id=str(async_res.id),
        created_at=batch.created_at,
        message=f"Batch {batch.batch_code} uploaded and queued for parsing.",
    )


async def list_batches(
    db: AsyncSession,
    *,
    archived_only: bool = False,
    status_filter: CaseImportBatchStatus | None = None,
    limit: int = 25,
    offset: int = 0,
) -> ImportBatchListResponse:
    filters = []
    if archived_only:
        filters.append(CaseImportBatch.status == CaseImportBatchStatus.ARCHIVED.value)
    elif status_filter is not None:
        filters.append(CaseImportBatch.status == status_filter.value)
    else:
        filters.append(CaseImportBatch.status != CaseImportBatchStatus.ARCHIVED.value)

    total = int(
        (
            await db.execute(select(func.count(CaseImportBatch.id)).where(*filters))
        ).scalar_one()
    )
    rows = (
        (
            await db.execute(
                select(CaseImportBatch)
                .where(*filters)
                .order_by(CaseImportBatch.created_at.desc(), CaseImportBatch.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return ImportBatchListResponse(
        items=[ImportBatchSummary.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_batch_summary(db: AsyncSession, batch_id: uuid.UUID) -> ImportBatchSummary:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    return ImportBatchSummary.model_validate(batch)


async def list_batch_rows(
    db: AsyncSession,
    *,
    batch_id: uuid.UUID,
    validation_status: CaseImportRowStatus | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ImportRowListResponse:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")

    filters = [CaseImportRow.batch_id == batch_id]
    if validation_status is not None:
        filters.append(CaseImportRow.validation_status == validation_status.value)

    total = int(
        (await db.execute(select(func.count(CaseImportRow.id)).where(*filters))).scalar_one()
    )
    rows = (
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
        batch_id=batch_id,
        items=[ImportRowResponse.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def patch_batch_row(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    row_number: int,
    payload: ImportRowPatchRequest,
    meta: RequestMeta,
) -> ImportRowResponse:
    batch = await db.get(CaseImportBatch, batch_id)
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status == CaseImportBatchStatus.ARCHIVED.value:
        raise ConflictError("Archived batch rows cannot be edited.", code="BATCH_ARCHIVED")

    row = (
        await db.execute(
            select(CaseImportRow)
            .where(
                CaseImportRow.batch_id == batch_id, CaseImportRow.row_number == row_number
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Row {row_number} not found in batch.", code="ROW_NOT_FOUND")
    if row.validation_status == CaseImportRowStatus.IMPORTED.value:
        raise ConflictError("Already imported rows cannot be modified.", code="ROW_IMPORTED")

    merged = dict(row.raw_data or {})
    for k, v in payload.updates.items():
        merged[_normalize_key(k)] = v
    row.raw_data = merged
    row.corrected_by_id = principal.user_id
    row.corrected_at = utcnow()
    row.validation_status = (
        CaseImportRowStatus.SKIPPED.value
        if payload.mark_skipped
        else CaseImportRowStatus.PENDING.value
    )
    row.errors = []

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            action="IMPORT_ROW_UPDATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={"row_number": row_number, "updates": payload.updates},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(row)
    return ImportRowResponse.model_validate(row)


async def revalidate_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    meta: RequestMeta,
) -> RevalidateResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status == CaseImportBatchStatus.ARCHIVED.value:
        raise ConflictError("Archived batch cannot be revalidated.", code="BATCH_ARCHIVED")

    rows = (
        (
            await db.execute(
                select(CaseImportRow)
                .where(CaseImportRow.batch_id == batch_id)
                .order_by(CaseImportRow.row_number.asc())
            )
        )
        .scalars()
        .all()
    )

    candidate_loans = {
        str((r.raw_data or {}).get("loan_id") or "").strip().upper()
        for r in rows
        if (r.raw_data or {}).get("loan_id")
    }
    existing_db_loans: set[str] = set()
    if candidate_loans:
        db_rows = (
            await db.execute(
                select(func.upper(Case.loan_id)).where(
                    Case.loan_id.is_not(None),
                    Case.is_deleted.is_(False),
                    Case.status.notin_(
                        [CaseStatus.REJECTED.value, CaseStatus.WITHDRAWN.value]
                    ),
                    func.upper(Case.loan_id).in_(list(candidate_loans)),
                )
            )
        ).all()
        existing_db_loans = {r[0] for r in db_rows if r[0]}

    seen_loans: set[str] = set()
    valid_cnt = 0
    invalid_cnt = 0
    for r in rows:
        ok = _validate_single_row(r, seen_loans, existing_db_loans)
        if r.validation_status == CaseImportRowStatus.INVALID.value:
            invalid_cnt += 1
        elif ok:
            valid_cnt += 1

    batch.total_rows = len(rows)
    batch.valid_rows = valid_cnt
    batch.invalid_rows = invalid_cnt
    batch.status = (
        CaseImportBatchStatus.HAS_ERRORS.value
        if invalid_cnt > 0
        else CaseImportBatchStatus.VALIDATED.value
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_REVALIDATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={"valid_rows": valid_cnt, "invalid_rows": invalid_cnt},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return RevalidateResponse(
        batch_id=batch.id,
        status=CaseImportBatchStatus(batch.status),
        total_rows=batch.total_rows,
        valid_rows=valid_cnt,
        invalid_rows=invalid_cnt,
        job_id=batch.job_id,
        message="Revalidation complete.",
    )


async def confirm_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    payload: ConfirmBatchRequest,
    meta: RequestMeta,
) -> ConfirmBatchResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")
    if batch.status in {
        CaseImportBatchStatus.ARCHIVED.value,
        CaseImportBatchStatus.CONFIRMING.value,
    }:
        raise ConflictError(
            f"Batch cannot be confirmed from status {batch.status}.",
            code="INVALID_BATCH_STATE",
        )

    if batch.invalid_rows > 0 and not payload.allow_partial:
        raise ConflictError(
            f"Batch has {batch.invalid_rows} invalid row(s). Fix them or set allow_partial=true.",
            code="BATCH_HAS_ERRORS",
        )
    if batch.valid_rows <= 0:
        raise ValidationDomainError("No valid rows available to confirm.")

    batch.status = CaseImportBatchStatus.CONFIRMING.value
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            action="IMPORT_BATCH_CONFIRM_QUEUED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={"allow_partial": payload.allow_partial, "valid_rows": batch.valid_rows},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    async_res = celery_app.send_task(
        "imports.confirm_and_create_cases",
        kwargs={"batch_id": str(batch.id)},
        queue=QueueName.IMPORTS.value,
    )
    job = BackgroundJob(
        celery_task_id=str(async_res.id),
        idempotency_key=f"IMPORT_CONFIRM:{batch.id}:{async_res.id}",
        job_type="IMPORT_CONFIRM",
        queue_name=QueueName.IMPORTS.value,
        entity_type="IMPORT_BATCH",
        entity_id=str(batch.id),
        triggered_by_id=principal.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()
    batch.job_id = job.id
    await db.commit()

    return ConfirmBatchResponse(
        batch_id=batch.id,
        batch_code=batch.batch_code,
        status=CaseImportBatchStatus(batch.status),
        job_id=job.id,
        celery_task_id=str(async_res.id),
        message="Batch confirmation queued on imports worker.",
    )


async def archive_or_restore_batch(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    batch_id: uuid.UUID,
    archive: bool,
    reason: str,
    meta: RequestMeta,
) -> BatchActionResponse:
    batch = (
        await db.execute(
            select(CaseImportBatch).where(CaseImportBatch.id == batch_id).with_for_update()
        )
    ).scalar_one_or_none()
    if batch is None:
        raise NotFoundError("Import batch not found.", code="BATCH_NOT_FOUND")

    now = utcnow()
    clean_reason = reason.strip()
    if archive:
        batch.status = CaseImportBatchStatus.ARCHIVED.value
        batch.archived_at = now
        batch.archived_by_id = principal.user_id
        action = "IMPORT_BATCH_ARCHIVED"
        msg = f"Batch {batch.batch_code} archived."
    else:
        if batch.status != CaseImportBatchStatus.ARCHIVED.value:
            raise ConflictError("Only archived batches can be restored.", code="BATCH_NOT_ARCHIVED")
        batch.status = (
            CaseImportBatchStatus.COMPLETED.value
            if batch.created_cases_count > 0
            else CaseImportBatchStatus.VALIDATED.value
        )
        batch.restore_reason = clean_reason
        action = "IMPORT_BATCH_RESTORED"
        msg = f"Batch {batch.batch_code} restored."

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="IMPORT_BATCH",
            entity_id=str(batch.id),
            action=action,
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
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
        message=msg,
    )