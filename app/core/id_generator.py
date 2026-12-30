from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.time_utils import current_year_ist

ROLE_ID_PREFIXES: dict[str, str] = {
    "SUPER_ADMIN": "SA",
    "ADMIN": "AD",
    "CASE_MANAGER": "CM",
    "ARBITRATOR": "ARB",
    "CLAIMANT": "CL",
    "COURIER_VENDOR": "VN",
}

_UPSERT_SEQ_SQL = text(
    """
    INSERT INTO id_sequences (sequence_key, last_value, updated_at)
    VALUES (:sequence_key, 1, NOW())
    ON CONFLICT (sequence_key)
    DO UPDATE SET
        last_value = id_sequences.last_value + 1,
        updated_at = NOW()
    RETURNING last_value
    """
)


def format_staff_code(role_code: str, seq: int) -> str:
    prefix = ROLE_ID_PREFIXES.get(role_code.upper(), "STF")
    return f"IIDRC-{prefix}-{seq:03d}"


def format_vendor_code(seq: int) -> str:
    return f"IIDRC-VN-{seq:03d}"


def format_case_number(year: int, seq: int) -> str:
    return f"IIDRC-{year}-{seq:04d}"


def format_lead_code(year: int, seq: int) -> str:
    return f"LD-{year}-{seq:04d}"


def format_invoice_number(year: int, seq: int) -> str:
    return f"INV-{year}-{seq:04d}"


def format_batch_code(year: int, seq: int) -> str:
    return f"IMP-{year}-{seq:04d}"


def format_folder_code(year: int, seq: int) -> str:
    return f"FLD-{year}-{seq:04d}"


def format_bulk_notice_batch_code(year: int, seq: int) -> str:
    return f"BNB-{year}-{seq:04d}"


async def next_sequence_value(session: AsyncSession, sequence_key: str) -> int:
    result = await session.execute(_UPSERT_SEQ_SQL, {"sequence_key": sequence_key})
    return int(result.scalar_one())


def next_sequence_value_sync(session: Session, sequence_key: str) -> int:
    result = session.execute(_UPSERT_SEQ_SQL, {"sequence_key": sequence_key})
    return int(result.scalar_one())


async def next_staff_code(session: AsyncSession, role_code: str) -> str:
    prefix = ROLE_ID_PREFIXES.get(role_code.upper(), "STF")
    seq = await next_sequence_value(session, f"STAFF:{prefix}")
    return format_staff_code(role_code, seq)


async def next_vendor_code(session: AsyncSession) -> str:
    seq = await next_sequence_value(session, "VENDOR:ORG")
    return format_vendor_code(seq)


def next_vendor_code_sync(session: Session) -> str:
    seq = next_sequence_value_sync(session, "VENDOR:ORG")
    return format_vendor_code(seq)


async def next_case_number(session: AsyncSession, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"CASE:{yr}")
    return format_case_number(yr, seq)


def next_case_number_sync(session: Session, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = next_sequence_value_sync(session, f"CASE:{yr}")
    return format_case_number(yr, seq)


async def next_lead_code(session: AsyncSession, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"LEAD:{yr}")
    return format_lead_code(yr, seq)


async def next_invoice_number(session: AsyncSession, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"INV:{yr}")
    return format_invoice_number(yr, seq)


async def next_batch_code(session: AsyncSession, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"BATCH:{yr}")
    return format_batch_code(yr, seq)


async def next_folder_code(session: AsyncSession, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"FOLDER:{yr}")
    return format_folder_code(yr, seq)


def next_folder_code_sync(session: Session, year: int | None = None) -> str:
    yr = year or current_year_ist()
    seq = next_sequence_value_sync(session, f"FOLDER:{yr}")
    return format_folder_code(yr, seq)


async def next_bulk_notice_batch_code(
    session: AsyncSession, year: int | None = None
) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"BULK_NOTICE:{yr}")
    return format_bulk_notice_batch_code(yr, seq)


def next_bulk_notice_batch_code_sync(
    session: Session, year: int | None = None
) -> str:
    yr = year or current_year_ist()
    seq = next_sequence_value_sync(session, f"BULK_NOTICE:{yr}")
    return format_bulk_notice_batch_code(yr, seq)

def format_mail_merge_batch_code(year: int, seq: int) -> str:
    return f"MMB-{year}-{seq:04d}"


async def next_mail_merge_batch_code(
    session: AsyncSession, year: int | None = None
) -> str:
    yr = year or current_year_ist()
    seq = await next_sequence_value(session, f"MAIL_MERGE:{yr}")
    return format_mail_merge_batch_code(yr, seq)


def next_mail_merge_batch_code_sync(
    session: Session, year: int | None = None
) -> str:
    yr = year or current_year_ist()
    seq = next_sequence_value_sync(session, f"MAIL_MERGE:{yr}")
    return format_mail_merge_batch_code(yr, seq)