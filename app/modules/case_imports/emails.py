from app.core.config import settings
from app.core.logging import get_logger
from app.workers.tasks.email_tasks import send_templated_email

logger = get_logger("app.modules.case_imports.emails")


def _frontend_base() -> str:
    return (settings.FRONTEND_URL or "https://iidrc.com").rstrip("/")


def _brand_prefix() -> str:
    return settings.BRAND_SHORT_NAME or "IIDRC"


def _reply_to() -> str | None:
    return settings.BRAND_SUPPORT_EMAIL or "support@iidrc.com"


def enqueue_bulk_import_summary_email(
    *,
    to_email: str,
    full_name: str,
    batch_code: str,
    file_name: str,
    status: str,
    total_rows: int,
    valid_rows: int,
    invalid_rows: int,
    created_cases_count: int,
    completed_at_ist: str,
    batch_id: str,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Bulk Import Summary ({batch_code})",
            template_name="bulk_import_summary.html",
            context={
                "badge_label": "Bulk Import Summary",
                "full_name": full_name,
                "batch_code": batch_code,
                "file_name": file_name,
                "status": status,
                "total_rows": total_rows,
                "valid_rows": valid_rows,
                "invalid_rows": invalid_rows,
                "created_cases_count": created_cases_count,
                "completed_at_ist": completed_at_ist,
                "batch_url": f"{_frontend_base()}/admin/case-imports/{batch_id}",
            },
            reply_to=_reply_to(),
            reference_id=batch_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue bulk import summary email batch_code={batch_code}: {exc}"
        )
        return None