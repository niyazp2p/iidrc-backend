import io
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.cloudinary_storage import (
    build_bulk_notice_folder,
    configure_cloudinary,
    delete_asset_sync,
    download_bytes_sync,
    sanitize_filename,
    upload_bytes_sync,
)
from app.core.database import get_sync_db
from app.core.logging import get_logger
from app.core.model_registry import register_all_models
from app.core.security import compute_bytes_sha256
from app.modules.bulk_notices.models import (
    BulkNoticeBatch,
    BulkNoticeBatchStatus,
    BulkNoticeDispatchStatus,
    BulkNoticeItem,
    BulkNoticeMatchStatus,
    BulkNoticeSplitMode,
)
from app.modules.cases.models import Case, CaseParty, CaseStatus
from app.modules.jobs.models import BackgroundJob
from app.modules.notices.models import Notice
from app.modules.vault.models import CaseDocument, VaultLock

logger = get_logger("app.bulk_notices.split")

PDF_MAGIC = b"%PDF-"
MIN_EXTRACTABLE_CHARS = 40
PRE_SKIP_PREFIX = "PRE_SKIP_STATUS:"

# Exact doc_type codes aligned with app/modules/workflow/service.py STAGE_CATALOG
STAGE_DISPATCH_CATALOG: dict[int, dict[str, str]] = {
    2: {
        "doc_type": "SEC_21_NOTICE",
        "default_template_code": "SEC_21_INVOCATION",
        "label": "Section 21 Notice – Invocation",
    },
    3: {
        "doc_type": "COMMENCEMENT_MEMO",
        "default_template_code": "COMMENCEMENT_NOTICE",
        "label": "Commencement of Proceedings",
    },
    4: {
        "doc_type": "SEC_12_DECL",
        "default_template_code": "SEC_12_DISCLOSURE",
        "label": "Arbitrator Appt. & Sec 12(1)",
    },
    5: {
        "doc_type": "PO1",
        "default_template_code": "PO1_ORDER",
        "label": "Tribunal & Prelim. Hearing (PO1)",
    },
    6: {
        "doc_type": "SOC",
        "default_template_code": "SOC_FILING",
        "label": "Statement of Claim (Sec 23)",
    },
    7: {
        "doc_type": "DEFENCE_FOLLOWUP",
        "default_template_code": "SOD_REMINDER",
        "label": "Defence / SoD Follow-up",
    },
    8: {
        "doc_type": "SEC_17_APPLICATION",
        "default_template_code": "SEC_17_NOTICE",
        "label": "Interim Relief (Sec 17)",
    },
    9: {
        "doc_type": "HEARING_NOTICE",
        "default_template_code": "HEARING_SCHEDULED",
        "label": "Hearing Coordination Notice",
    },
    10: {
        "doc_type": "INTERIM_ORDER",
        "default_template_code": "INTERIM_ORDER_NOTICE",
        "label": "Interim Orders / Directions",
    },
    11: {
        "doc_type": "FINAL_AWARD",
        "default_template_code": "FINAL_AWARD_NOTICE",
        "label": "Final Award (Sec 31)",
    },
}

DEFAULT_LOAN_ID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:loan\s*(?:account|a/?c)?\s*(?:no\.?|number|id)|lan)"
        r"(?:\s*[:.\-#]+\s*|\s+)([A-Z0-9][A-Z0-9/_-]{2,})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:case\s*(?:no\.?|number|ref(?:erence)?\s*id)|ref\.?\s*no\.?)"
        r"(?:\s*[:.\-#]+\s*|\s+)([A-Z0-9][A-Z0-9/_-]{2,})",
        re.IGNORECASE,
    ),
    re.compile(r"\b(IIDRC-\d{4}-\d{4,})\b", re.IGNORECASE),
)

_ID_STOPWORDS = {
    "THE",
    "AND",
    "FOR",
    "NOT",
    "WAS",
    "ARE",
    "THIS",
    "THAT",
    "WITH",
    "FROM",
    "SHALL",
    "HAVE",
    "HAS",
    "BEEN",
    "UNDER",
    "NUMBER",
    "ACCOUNT",
    "DETAILS",
    "DATE",
    "NAME",
    "ADDRESS",
    "BORROWER",
    "NOTICE",
    "COPY",
    "PAGE",
    "YES",
    "NONE",
    "NULL",
    "N/A",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?\d{10,15}$")
_SALUTATIONS = {
    "MR",
    "MRS",
    "MS",
    "MISS",
    "DR",
    "SHRI",
    "SMT",
    "KUMARI",
    "MESSRS",
    "LATE",
    "MD",
    "MOHD",
    "PROP",
    "S/O",
    "W/O",
    "D/O",
}
_AADHAAR_RE = re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b")
_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_NON_DISPATCHABLE_PRE_STATES = {
    BulkNoticeBatchStatus.UPLOADED.value,
    BulkNoticeBatchStatus.SPLITTING.value,
    BulkNoticeBatchStatus.READY_TO_DISPATCH.value,
    BulkNoticeBatchStatus.HAS_ISSUES.value,
}


# ---------------------------------------------------------------------------
# Pure Normalization, Contact Routing & Safety Helpers (reused by service.py)
# ---------------------------------------------------------------------------


def normalize_identifier(value: str | None) -> str:
    if not value:
        return ""
    cleaned = re.sub(r"\s+", "", str(value).strip().upper())
    return cleaned.strip(".,;:()[]{}\"'")


def is_valid_email(value: str | None) -> bool:
    if not value:
        return False
    return bool(_EMAIL_RE.match(value.strip()))


def normalize_phone(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[\s\-()]+", "", str(value).strip())


def is_valid_phone(value: str | None) -> bool:
    norm = normalize_phone(value)
    return bool(_PHONE_RE.match(norm))


def find_primary_respondent(parties: list[CaseParty]) -> CaseParty | None:
    return next(
        (
            p
            for p in parties
            if str(getattr(p, "party_role", getattr(p, "role", ""))).upper().endswith("RESPONDENT")
        ),
        None,
    )


def extract_party_contacts(party: CaseParty | None) -> tuple[str | None, list[str], list[str]]:
    """Returns (full_name, valid_emails, valid_phones) from a CaseParty row."""
    if party is None:
        return None, [], []

    name = (
        getattr(party, "full_name", None)
        or getattr(party, "name", None)
        or ""
    ).strip() or None

    raw_emails: list[str] = []
    for attr in ("email", "primary_email", "contact_email"):
        val = getattr(party, attr, None)
        if isinstance(val, str) and val.strip():
            raw_emails.append(val.strip().lower())

    raw_phones: list[str] = []
    for attr in ("phone", "mobile", "primary_phone", "contact_phone"):
        val = getattr(party, attr, None)
        if isinstance(val, str) and val.strip():
            raw_phones.append(normalize_phone(val))

    emails = list(dict.fromkeys(e for e in raw_emails if is_valid_email(e)))
    phones = list(dict.fromkeys(p for p in raw_phones if is_valid_phone(p)))
    return name, emails, phones


def extract_name_tokens(full_name: str | None) -> list[str]:
    if not full_name:
        return []
    raw_tokens = re.findall(r"[A-Za-z]+", full_name.upper())
    return list(
        dict.fromkeys(
            tok for tok in raw_tokens if len(tok) >= 3 and tok not in _SALUTATIONS
        )
    )


def check_name_against_text(
    full_name: str | None, upper_text: str
) -> tuple[bool, bool, list[str]]:
    """Returns (matched_ok, is_partial, missing_tokens)."""
    tokens = extract_name_tokens(full_name)
    if not tokens:
        return True, False, []

    found = [t for t in tokens if re.search(rf"\b{re.escape(t)}\b", upper_text)]
    missing = [t for t in tokens if t not in found]
    if not found:
        return False, False, missing
    return True, bool(missing), missing


def sanitize_text_snippet(text: str, max_len: int = 280) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "").strip())
    masked = _AADHAAR_RE.sub("XXXX-XXXX-XXXX", collapsed)
    masked = _PAN_RE.sub("XXXXXXXXXX", masked)
    return masked[:max_len]


def is_pdf_bytes(data: bytes) -> bool:
    return bool(data) and (PDF_MAGIC in data[:1024])


def recompute_batch_counts_sync(session: Session, batch: BulkNoticeBatch) -> None:
    """Recomputes batch KPI counters and pre-dispatch status from persisted items."""
    items = (
        session.execute(
            select(BulkNoticeItem).where(BulkNoticeItem.batch_id == batch.id)
        )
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

    if batch.status in _NON_DISPATCHABLE_PRE_STATES:
        if total > 0 and issues == 0 and ready > 0:
            batch.status = BulkNoticeBatchStatus.READY_TO_DISPATCH.value
        else:
            batch.status = BulkNoticeBatchStatus.HAS_ISSUES.value


# ---------------------------------------------------------------------------
# Internal Candidate & Extraction Structures
# ---------------------------------------------------------------------------


@dataclass
class _CandidateCase:
    case_id: uuid.UUID
    case_no: str
    loan_id: str | None
    norm_loan_id: str
    norm_case_no: str
    status: str
    current_stage: int
    respondent_name: str | None
    emails: list[str]
    phones: list[str]
    is_vault_locked: bool
    has_existing_doc: bool
    has_existing_notice: bool


@dataclass
class _StagedImportRef:
    row_id: uuid.UUID
    batch_code: str
    row_number: int


@dataclass
class _DraftSlice:
    slice_index: int
    page_start: int
    page_end: int
    pdf_bytes: bytes
    sha256_hash: str
    extracted_loan_id: str | None = None
    extracted_case_no: str | None = None
    extracted_text_snippet: str | None = None
    matched_case_id: uuid.UUID | None = None
    staged_import_row_id: uuid.UUID | None = None
    match_status: str = BulkNoticeMatchStatus.UNMATCHED_ORPHAN.value
    warnings: list[str] = field(default_factory=list)
    error_message: str | None = None
    norm_key: str = ""


def _build_boundary_regex(ident: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Z0-9/_-]){re.escape(ident)}(?![A-Z0-9/_-])")


def _extract_identifiers_from_text(
    text: str, custom_pattern: re.Pattern[str] | None
) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    patterns = (custom_pattern,) if custom_pattern is not None else DEFAULT_LOAN_ID_PATTERNS
    for pat in patterns:
        for m in pat.finditer(text):
            raw = m.group(1) if m.groups() else m.group(0)
            norm = normalize_identifier(raw)
            if len(norm) >= 3 and norm not in _ID_STOPWORDS and norm not in found:
                found.append(norm)
    return found


def _find_candidate_hits(
    upper_text: str,
    compiled_patterns: list[tuple[str, re.Pattern[str], _CandidateCase]],
) -> set[uuid.UUID]:
    hits: set[uuid.UUID] = set()
    for _, pat, cand in compiled_patterns:
        if pat.search(upper_text):
            hits.add(cand.case_id)
    return hits


def _lookup_job(session: Session, job_id: str | None) -> BackgroundJob | None:
    if not job_id:
        return None
    try:
        job_uuid = uuid.UUID(str(job_id))
        job = session.get(BackgroundJob, job_uuid)
        if job is not None:
            return job
    except ValueError:
        pass
    return (
        session.execute(
            select(BackgroundJob).where(BackgroundJob.celery_task_id == str(job_id))
        )
        .scalars()
        .first()
    )


def _load_master_pdf_bytes(batch: BulkNoticeBatch) -> bytes:
    if batch.master_staging_path:
        path = Path(batch.master_staging_path)
        if path.is_file():
            return path.read_bytes()

    if batch.master_storage_public_id:
        configure_cloudinary()
        return download_bytes_sync(
            public_id=batch.master_storage_public_id,
            resource_type="raw",
            delivery_type="authenticated",
            timeout_seconds=120.0,
        )

    raise FileNotFoundError(
        f"Master PDF source missing for batch {batch.batch_code}."
    )


def _load_candidates(
    session: Session, batch: BulkNoticeBatch
) -> tuple[
    dict[str, _CandidateCase],
    dict[str, _CandidateCase],
    dict[uuid.UUID, _CandidateCase],
    list[tuple[str, re.Pattern[str], _CandidateCase]],
]:
    stmt = select(Case).where(Case.is_deleted.is_(False))
    if batch.claimant_org_id is not None:
        stmt = stmt.where(Case.claimant_org_id == batch.claimant_org_id)
    if batch.folder_id is not None:
        stmt = stmt.where(Case.bulk_folder_id == batch.folder_id)

    cases = session.execute(stmt).scalars().all()
    if not cases:
        return {}, {}, {}, []

    case_ids = [c.id for c in cases]

    # Parties grouped by case
    parties = (
        session.execute(select(CaseParty).where(CaseParty.case_id.in_(case_ids)))
        .scalars()
        .all()
    )
    parties_by_case: dict[uuid.UUID, list[CaseParty]] = {cid: [] for cid in case_ids}
    for p in parties:
        parties_by_case[p.case_id].append(p)

    # Vault locks
    locked_case_ids = set(
        session.execute(
            select(VaultLock.case_id).where(VaultLock.case_id.in_(case_ids))
        )
        .scalars()
        .all()
    )

    # Existing docs matching exact stage_no + doc_type
    existing_doc_case_ids = set(
        session.execute(
            select(CaseDocument.case_id).where(
                CaseDocument.case_id.in_(case_ids),
                CaseDocument.stage_no == batch.stage_no,
                CaseDocument.doc_type == batch.doc_type,
            )
        )
        .scalars()
        .all()
    )

    # Existing notices for this stage + default/selected template code
    expected_template = (
        (batch.template_code or "").strip().upper()
        or STAGE_DISPATCH_CATALOG.get(batch.stage_no, {}).get("default_template_code", "")
    )
    notice_stmt = select(Notice.case_id).where(
        Notice.case_id.in_(case_ids),
        Notice.stage_no == batch.stage_no,
    )
    if expected_template:
        notice_stmt = notice_stmt.where(Notice.template_code == expected_template)
    existing_notice_case_ids = set(session.execute(notice_stmt).scalars().all())

    by_loan: dict[str, _CandidateCase] = {}
    by_case_no: dict[str, _CandidateCase] = {}
    by_id: dict[uuid.UUID, _CandidateCase] = {}
    compiled_patterns: list[tuple[str, re.Pattern[str], _CandidateCase]] = []

    for c in cases:
        respondent = find_primary_respondent(parties_by_case[c.id])
        resp_name, emails, phones = extract_party_contacts(respondent)
        norm_loan = normalize_identifier(getattr(c, "loan_id", None))
        norm_cno = normalize_identifier(getattr(c, "case_no", None))

        cand = _CandidateCase(
            case_id=c.id,
            case_no=str(c.case_no),
            loan_id=getattr(c, "loan_id", None),
            norm_loan_id=norm_loan,
            norm_case_no=norm_cno,
            status=str(c.status),
            current_stage=int(getattr(c, "current_stage", 1) or 1),
            respondent_name=resp_name,
            emails=emails,
            phones=phones,
            is_vault_locked=c.id in locked_case_ids,
            has_existing_doc=c.id in existing_doc_case_ids,
            has_existing_notice=c.id in existing_notice_case_ids,
        )
        by_id[c.id] = cand
        if norm_loan:
            by_loan[norm_loan] = cand
            if len(norm_loan) >= 4:
                compiled_patterns.append((norm_loan, _build_boundary_regex(norm_loan), cand))
        if norm_cno:
            by_case_no[norm_cno] = cand
            if len(norm_cno) >= 6:
                compiled_patterns.append((norm_cno, _build_boundary_regex(norm_cno), cand))

    return by_loan, by_case_no, by_id, compiled_patterns


def _load_staged_import_refs(
    session: Session, batch: BulkNoticeBatch
) -> dict[str, _StagedImportRef]:
    """Defensive lookup of uncreated case_import_rows so CASE_NOT_CREATED cites batch code."""
    refs: dict[str, _StagedImportRef] = {}
    try:
        from app.modules.case_imports.models import CaseImportBatch, CaseImportRow

        stmt = select(CaseImportRow, CaseImportBatch.batch_code).join(
            CaseImportBatch, CaseImportBatch.id == CaseImportRow.batch_id
        )
        org_col = (
            getattr(CaseImportBatch, "claimant_org_id", None)
            or getattr(CaseImportBatch, "client_org_id", None)
        )
        if batch.claimant_org_id is not None and org_col is not None:
            stmt = stmt.where(org_col == batch.claimant_org_id)

        case_col = (
            getattr(CaseImportRow, "created_case_id", None)
            or getattr(CaseImportRow, "case_id", None)
        )
        if case_col is not None:
            stmt = stmt.where(case_col.is_(None))

        stmt = stmt.limit(5000)
        rows = session.execute(stmt).all()
        for row, import_batch_code in rows:
            loan_raw = getattr(row, "loan_id", None)
            if not loan_raw:
                for dict_attr in ("normalized_data", "parsed_data", "raw_data"):
                    payload = getattr(row, dict_attr, None)
                    if isinstance(payload, dict):
                        for k in ("loan_id", "Loan_ID", "case_ref_id", "loan_account_no"):
                            if payload.get(k):
                                loan_raw = str(payload[k])
                                break
                    if loan_raw:
                        break
            norm = normalize_identifier(loan_raw)
            if norm and norm not in refs:
                refs[norm] = _StagedImportRef(
                    row_id=row.id,
                    batch_code=str(import_batch_code or ""),
                    row_number=int(getattr(row, "row_number", 0) or 0),
                )
    except Exception as exc:
        logger.warning(f"Staged import row lookup skipped for {batch.batch_code}: {exc}")
    return refs


def _compute_slice_ranges(
    *,
    split_mode: str,
    total_pages: int,
    pages_per_doc: int | None,
    page_texts: list[str],
    custom_pattern: re.Pattern[str] | None,
    compiled_patterns: list[tuple[str, re.Pattern[str], _CandidateCase]],
    by_id: dict[uuid.UUID, _CandidateCase],
) -> list[tuple[int, int]]:
    """Returns 1-indexed inclusive (page_start, page_end) tuples."""
    if split_mode == BulkNoticeSplitMode.FIXED_ANCHOR_VERIFIED.value:
        if not pages_per_doc or pages_per_doc < 1:
            raise ValueError("pages_per_doc >= 1 is required for FIXED_ANCHOR_VERIFIED mode.")
        if total_pages % pages_per_doc != 0:
            raise ValueError(
                f"Master PDF has {total_pages} page(s), not divisible by "
                f"pages_per_doc={pages_per_doc}. Check for missing or shifted pages."
            )
        return [
            (start + 1, start + pages_per_doc)
            for start in range(0, total_pages, pages_per_doc)
        ]

    # DYNAMIC_ANCHOR: start a new slice whenever a page introduces a different primary ID
    ranges: list[tuple[int, int]] = []
    cur_start: int | None = None
    cur_anchor: str | None = None

    for idx, text in enumerate(page_texts, start=1):
        extracted = _extract_identifiers_from_text(text, custom_pattern)
        page_anchor: str | None = extracted[0] if extracted else None
        if not page_anchor:
            hits = _find_candidate_hits(text.upper(), compiled_patterns)
            if len(hits) == 1:
                cand = by_id[next(iter(hits))]
                page_anchor = cand.norm_loan_id or cand.norm_case_no or None

        if cur_start is None:
            cur_start = idx
            cur_anchor = page_anchor
            continue

        if page_anchor is not None and cur_anchor is None:
            # Earlier page(s) had no ID; isolate them so they don't bleed into this notice
            ranges.append((cur_start, idx - 1))
            cur_start = idx
            cur_anchor = page_anchor
        elif page_anchor is not None and page_anchor != cur_anchor:
            ranges.append((cur_start, idx - 1))
            cur_start = idx
            cur_anchor = page_anchor

    if cur_start is not None:
        ranges.append((cur_start, total_pages))

    return ranges


def _slice_pdf_bytes(reader: PdfReader, page_start: int, page_end: int) -> bytes:
    writer = PdfWriter()
    for p_idx in range(page_start - 1, page_end):
        writer.add_page(reader.pages[p_idx])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _cleanup_previous_items(session: Session, batch_id: uuid.UUID) -> None:
    existing_items = (
        session.execute(
            select(BulkNoticeItem).where(BulkNoticeItem.batch_id == batch_id)
        )
        .scalars()
        .all()
    )
    if not existing_items:
        return
    configure_cloudinary()
    for it in existing_items:
        # Never delete an asset already promoted into the Case Vault
        if it.vault_document_id is None and it.slice_storage_public_id:
            delete_asset_sync(
                it.slice_storage_public_id,
                resource_type="raw",
                delivery_type="authenticated",
            )
    session.execute(delete(BulkNoticeItem).where(BulkNoticeItem.batch_id == batch_id))
    session.flush()


# ---------------------------------------------------------------------------
# Public Sync Worker Entrypoint (Gate 1)
# ---------------------------------------------------------------------------


def split_and_verify_bulk_notice_sync(
    *,
    batch_id: str,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Splits master PDF, runs 6 security checks per slice, stages slices, and sets batch status."""
    register_all_models()
    bid = uuid.UUID(str(batch_id))
    uploaded_public_ids: list[str] = []

    try:
        with get_sync_db() as session:
            batch = session.get(BulkNoticeBatch, bid)
            if batch is None:
                return {"status": "not_found", "batch_id": batch_id}

            if batch.status in (
                BulkNoticeBatchStatus.DISPATCHING.value,
                BulkNoticeBatchStatus.COMPLETED.value,
                BulkNoticeBatchStatus.PARTIAL.value,
            ):
                return {"status": "skipped_already_confirmed", "batch_id": batch_id}

            job = _lookup_job(session, job_id or (str(batch.job_id) if batch.job_id else None))
            batch.status = BulkNoticeBatchStatus.SPLITTING.value
            batch.error_message = None
            session.commit()

            # 1. Validate optional custom regex
            custom_pattern: re.Pattern[str] | None = None
            if batch.id_regex and batch.id_regex.strip():
                try:
                    custom_pattern = re.compile(batch.id_regex.strip(), re.IGNORECASE)
                except re.error as exc:
                    raise ValueError(f"Invalid id_regex: {exc}") from exc

            # 2. Load & cryptographically verify master PDF
            master_bytes = _load_master_pdf_bytes(batch)
            if not is_pdf_bytes(master_bytes):
                raise ValueError("Uploaded master file is not a valid PDF (%PDF- header missing).")

            actual_sha256 = compute_bytes_sha256(master_bytes)
            if actual_sha256.lower() != batch.master_sha256.lower():
                raise ValueError(
                    "Master PDF SHA-256 integrity mismatch; upload may have been corrupted."
                )

            reader = PdfReader(io.BytesIO(master_bytes))
            if reader.is_encrypted:
                raise ValueError(
                    "Master PDF is password-protected. Upload an unlocked PDF."
                )

            total_pages = len(reader.pages)
            if total_pages <= 0:
                raise ValueError("Master PDF contains zero pages.")
            batch.total_pages = total_pages

            # 3. Extract text per page safely
            page_texts: list[str] = []
            for p_idx, page in enumerate(reader.pages, start=1):
                try:
                    txt = page.extract_text() or ""
                except Exception as exc:
                    logger.warning(
                        f"Text extraction failed on page {p_idx} of {batch.batch_code}: {exc}"
                    )
                    txt = ""
                page_texts.append(txt)

            # 4. Load DB lookup candidates scoped to org / folder
            by_loan, by_case_no, by_id, compiled_patterns = _load_candidates(session, batch)
            staged_refs = _load_staged_import_refs(session, batch)

            # 5. Compute page slice boundaries
            slice_ranges = _compute_slice_ranges(
                split_mode=batch.split_mode,
                total_pages=total_pages,
                pages_per_doc=batch.pages_per_doc,
                page_texts=page_texts,
                custom_pattern=custom_pattern,
                compiled_patterns=compiled_patterns,
                by_id=by_id,
            )

            # 6. Phase A — Evaluate Rules 1, 2, 4, 5, 6 per slice
            drafts: list[_DraftSlice] = []
            for slice_idx, (p_start, p_end) in enumerate(slice_ranges, start=1):
                slice_pdf = _slice_pdf_bytes(reader, p_start, p_end)
                slice_sha = compute_bytes_sha256(slice_pdf)
                first_page_text = page_texts[p_start - 1]
                full_slice_text = "\n".join(page_texts[p_start - 1 : p_end])
                upper_full = full_slice_text.upper()
                non_ws_len = len(re.sub(r"\s+", "", full_slice_text))

                draft = _DraftSlice(
                    slice_index=slice_idx,
                    page_start=p_start,
                    page_end=p_end,
                    pdf_bytes=slice_pdf,
                    sha256_hash=slice_sha,
                    extracted_text_snippet=sanitize_text_snippet(first_page_text or full_slice_text),
                )

                # Rule 1: Scanned / low-text PDF guard
                if non_ws_len < MIN_EXTRACTABLE_CHARS:
                    draft.match_status = BulkNoticeMatchStatus.NEEDS_MANUAL_REVIEW.value
                    draft.warnings.append("SCANNED_OR_LOW_TEXT")
                    draft.error_message = (
                        f"Only {non_ws_len} extractable character(s) found. "
                        "Scanned or image-only PDFs require manual verification."
                    )
                    drafts.append(draft)
                    continue

                # Rule 2: Page-bleed / shift guard across ALL pages of the slice
                bleed_hits = _find_candidate_hits(upper_full, compiled_patterns)
                p1_extracted = _extract_identifiers_from_text(first_page_text, custom_pattern)
                all_extracted = p1_extracted or _extract_identifiers_from_text(
                    full_slice_text, custom_pattern
                )
                primary_id = all_extracted[0] if all_extracted else None

                # If custom regex found 2+ distinct IDs on page 1, treat as bleed
                if custom_pattern is not None and len(p1_extracted) >= 2:
                    draft.extracted_loan_id = primary_id[:100] if primary_id else None
                    draft.match_status = BulkNoticeMatchStatus.PAGE_BLEED.value
                    draft.warnings.append("MULTIPLE_IDS_ON_PAGE_1")
                    draft.error_message = (
                        f"Page {p_start} matched multiple IDs ({', '.join(p1_extracted[:4])}). "
                        "Check page alignment."
                    )
                    drafts.append(draft)
                    continue

                # Two or more distinct DB cases appearing inside the same slice = bleed
                if len(bleed_hits) >= 2:
                    hit_labels = [
                        by_id[cid].loan_id or by_id[cid].case_no
                        for cid in sorted(bleed_hits, key=lambda x: str(x))
                    ]
                    draft.extracted_loan_id = (primary_id or hit_labels[0])[:100]
                    draft.match_status = BulkNoticeMatchStatus.PAGE_BLEED.value
                    draft.warnings.append("PAGE_BLEED_MULTI_CASE")
                    draft.error_message = (
                        f"Pages {p_start}-{p_end} contain identifiers from multiple cases: "
                        f"{', '.join(hit_labels[:4])}. Blocked to prevent wrong-borrower leak."
                    )
                    drafts.append(draft)
                    continue

                # Uncreated-to-created bleed: page 1 ID differs from the single known DB hit
                if len(bleed_hits) == 1 and primary_id:
                    sole_cand = by_id[next(iter(bleed_hits))]
                    if primary_id not in (sole_cand.norm_loan_id, sole_cand.norm_case_no):
                        if primary_id in staged_refs or (custom_pattern is not None):
                            draft.extracted_loan_id = primary_id[:100]
                            draft.match_status = BulkNoticeMatchStatus.PAGE_BLEED.value
                            draft.warnings.append("PAGE_BLEED_CROSS_REF")
                            draft.error_message = (
                                f"Page {p_start} references '{primary_id}' while slice also "
                                f"contains '{sole_cand.loan_id or sole_cand.case_no}'. "
                                "Possible page shift."
                            )
                            drafts.append(draft)
                            continue

                # Rule 4: DB Existence & Scope Guard
                cand: _CandidateCase | None = None
                for ext_id in all_extracted:
                    if ext_id in by_loan:
                        cand = by_loan[ext_id]
                        draft.extracted_loan_id = ext_id[:100]
                        break
                    if ext_id in by_case_no:
                        cand = by_case_no[ext_id]
                        draft.extracted_case_no = ext_id[:64]
                        draft.extracted_loan_id = (cand.loan_id or ext_id)[:100]
                        break

                if cand is None and len(bleed_hits) == 1:
                    cand = by_id[next(iter(bleed_hits))]
                    draft.extracted_loan_id = (cand.loan_id or cand.case_no)[:100]
                    draft.extracted_case_no = cand.case_no[:64]
                    if primary_id and primary_id not in (cand.norm_loan_id, cand.norm_case_no):
                        draft.warnings.append("MATCHED_VIA_BODY_SCAN")

                if cand is None:
                    draft.extracted_loan_id = primary_id[:100] if primary_id else None
                    draft.norm_key = primary_id or ""
                    staged_hit = None
                    for ext_id in all_extracted:
                        if ext_id in staged_refs:
                            staged_hit = staged_refs[ext_id]
                            draft.extracted_loan_id = ext_id[:100]
                            draft.norm_key = ext_id
                            break
                    if staged_hit is not None:
                        draft.staged_import_row_id = staged_hit.row_id
                        draft.match_status = BulkNoticeMatchStatus.CASE_NOT_CREATED.value
                        draft.error_message = (
                            f"Loan ID '{draft.extracted_loan_id}' is still staged in import batch "
                            f"{staged_hit.batch_code} (row {staged_hit.row_number}); case not created yet."
                        )
                    else:
                        draft.match_status = BulkNoticeMatchStatus.UNMATCHED_ORPHAN.value
                        draft.error_message = (
                            f"Extracted ID '{draft.extracted_loan_id or 'NONE'}' did not match "
                            "any live case in the selected organization/folder scope."
                        )
                    drafts.append(draft)
                    continue

                # Bind matched candidate metadata
                draft.matched_case_id = cand.case_id
                draft.extracted_case_no = cand.case_no[:64]
                draft.extracted_loan_id = (draft.extracted_loan_id or cand.loan_id or cand.case_no)[:100]
                draft.norm_key = cand.norm_loan_id or cand.norm_case_no

                # Rule 5: Dual-Entity Borrower Name Guard
                name_ok, is_partial, missing_tokens = check_name_against_text(
                    cand.respondent_name, upper_full
                )
                if not name_ok:
                    draft.match_status = BulkNoticeMatchStatus.NAME_MISMATCH.value
                    draft.warnings.append("NAME_NOT_FOUND_IN_SLICE")
                    draft.error_message = (
                        f"Matched case {cand.case_no}, but borrower name "
                        f"'{cand.respondent_name}' was not found in pages {p_start}-{p_end}."
                    )
                    drafts.append(draft)
                    continue
                if is_partial:
                    draft.warnings.append(
                        f"PARTIAL_NAME_MATCH:MISSING_{'_'.join(missing_tokens[:3])}"
                    )

                # Rule 6: Lifecycle, VaultLock & Idempotency Guards
                if cand.is_vault_locked:
                    draft.match_status = BulkNoticeMatchStatus.VAULT_LOCKED.value
                    draft.error_message = (
                        f"Case {cand.case_no} Vault is permanently locked; cannot attach new PDF."
                    )
                    drafts.append(draft)
                    continue

                if cand.status != CaseStatus.REGISTERED.value:
                    draft.match_status = BulkNoticeMatchStatus.CASE_PAUSED_OR_CLOSED.value
                    draft.error_message = (
                        f"Case {cand.case_no} is '{cand.status}' (must be REGISTERED to dispatch)."
                    )
                    drafts.append(draft)
                    continue

                if cand.has_existing_doc or cand.has_existing_notice:
                    draft.match_status = BulkNoticeMatchStatus.ALREADY_SENT.value
                    draft.error_message = (
                        f"Case {cand.case_no} already has a Stage {batch.stage_no:02d} "
                        f"'{batch.doc_type}' document or notice dispatched."
                    )
                    drafts.append(draft)
                    continue

                # Non-blocking operational warnings
                if batch.stage_no != 8 and cand.current_stage not in (
                    batch.stage_no - 1,
                    batch.stage_no,
                ):
                    draft.warnings.append(
                        f"STAGE_MISMATCH:CASE_AT_STAGE_{cand.current_stage:02d}"
                    )
                if not cand.emails and not cand.phones:
                    draft.warnings.append("MISSING_DIGITAL_CONTACTS")

                draft.match_status = BulkNoticeMatchStatus.READY.value
                drafts.append(draft)

            # 7. Phase B — Cross-slice Duplicate-in-PDF Guard (Rule 3)
            by_case_group: dict[uuid.UUID, list[_DraftSlice]] = {}
            by_key_group: dict[str, list[_DraftSlice]] = {}
            for d in drafts:
                if d.matched_case_id is not None:
                    by_case_group.setdefault(d.matched_case_id, []).append(d)
                elif d.norm_key:
                    by_key_group.setdefault(d.norm_key, []).append(d)

            for group in list(by_case_group.values()) + list(by_key_group.values()):
                if len(group) >= 2:
                    all_indices = [g.slice_index for g in group]
                    for g in group:
                        others = [str(i) for i in all_indices if i != g.slice_index]
                        g.match_status = BulkNoticeMatchStatus.DUPLICATE_IN_PDF.value
                        g.warnings.append(f"DUPLICATE_WITH_SLICE_{'_'.join(others[:4])}")
                        g.error_message = (
                            f"Duplicate identifier '{g.extracted_loan_id or g.extracted_case_no}' "
                            f"appears in slices {', '.join(str(i) for i in all_indices)}. "
                            "All duplicate slices are blocked."
                        )

            # 8. Clear prior uncommitted slices (retry-safe), then upload fresh slices
            _cleanup_previous_items(session, batch.id)
            configure_cloudinary()
            folder = build_bulk_notice_folder(batch.batch_code)

            if job is not None:
                job.total_count = len(drafts)
                job.processed_count = 0
                job.progress_pct = 10
                session.flush()

            for d in drafts:
                safe_id = sanitize_filename(d.extracted_loan_id or d.extracted_case_no or "unmatched")
                slice_filename = f"slice_{d.slice_index:04d}_{safe_id[:48]}.pdf"
                asset = upload_bytes_sync(
                    data=d.pdf_bytes,
                    filename=slice_filename,
                    folder=folder,
                    delivery_type="authenticated",
                    force_raw=True,
                )
                uploaded_public_ids.append(asset.public_id)

                session.add(
                    BulkNoticeItem(
                        batch_id=batch.id,
                        slice_index=d.slice_index,
                        page_start=d.page_start,
                        page_end=d.page_end,
                        extracted_loan_id=d.extracted_loan_id,
                        extracted_case_no=d.extracted_case_no,
                        extracted_text_snippet=d.extracted_text_snippet,
                        matched_case_id=d.matched_case_id,
                        staged_import_row_id=d.staged_import_row_id,
                        slice_storage_public_id=asset.public_id,
                        slice_secure_url=asset.secure_url,
                        slice_sha256=asset.sha256_hash,
                        slice_bytes=asset.bytes_size,
                        dispatch_status=BulkNoticeDispatchStatus.PENDING.value,
                        match_status=d.match_status,
                        warnings=list(dict.fromkeys(d.warnings)),
                        error_message=d.error_message[:1000] if d.error_message else None,
                    )
                )

                if job is not None and (d.slice_index % 5 == 0 or d.slice_index == len(drafts)):
                    job.processed_count = d.slice_index
                    job.progress_pct = min(95, 10 + int(85 * d.slice_index / max(1, len(drafts))))

            session.flush()
            recompute_batch_counts_sync(session, batch)

            summary = {
                "status": batch.status,
                "batch_id": str(batch.id),
                "batch_code": batch.batch_code,
                "total_pages": batch.total_pages,
                "total_slices": batch.total_slices,
                "ready_count": batch.ready_count,
                "issue_count": batch.issue_count,
                "not_created_count": batch.not_created_count,
            }
            if job is not None:
                job.processed_count = batch.total_slices
                job.success_count = batch.ready_count
                job.failed_count = batch.issue_count
                job.progress_pct = 100
                job.result_summary = summary

            session.commit()
            return summary

    except Exception as exc:
        logger.exception(f"Bulk notice split failed for batch {batch_id}")
        # Clean up newly uploaded slice assets from the aborted transaction
        if uploaded_public_ids:
            configure_cloudinary()
            for pub_id in uploaded_public_ids:
                delete_asset_sync(pub_id, resource_type="raw", delivery_type="authenticated")
        try:
            with get_sync_db() as err_session:
                b = err_session.get(BulkNoticeBatch, bid)
                if b is not None and b.status not in (
                    BulkNoticeBatchStatus.DISPATCHING.value,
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
            logger.exception(f"Failed to record error status for batch {batch_id}")
        raise