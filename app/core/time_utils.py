from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def utcnow() -> datetime:
    """Returns timezone-aware current UTC datetime."""
    return datetime.now(UTC)


def now_ist() -> datetime:
    """Returns timezone-aware current IST (Asia/Kolkata) datetime."""
    return datetime.now(IST)


def to_ist(dt: datetime) -> datetime:
    """Converts an aware (or naive UTC) datetime into IST."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST)


def format_ist(dt: datetime | None, fmt: str = "%d %b %Y, %I:%M %p IST") -> str:
    if dt is None:
        return ""
    return to_ist(dt).strftime(fmt)


def format_ist_date(value: datetime | date | None, fmt: str = "%d %b %Y") -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return to_ist(value).strftime(fmt)
    return value.strftime(fmt)


def current_year_ist() -> int:
    return now_ist().year


def sanitize_csv_cell(value: Any) -> str | int | float:
    """Prevents Excel/Sheets formula injection while preserving real numeric types."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return format_ist(value, "%Y-%m-%d %H:%M:%S IST")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    return text