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


def _batch_url(batch_id: str, *, is_org_recipient: bool = False) -> str:
    path = f"/portal/bulk-requests/{batch_id}" if is_org_recipient else f"/imports/{batch_id}"
    return f"{_frontend_base()}{path}"


def _clean_emails(to_emails: list[str]) -> list[str]:
    return list(dict.fromkeys(e.strip().lower() for e in to_emails if e and e.strip()))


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
    is_org_recipient: bool = False,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email.strip().lower()],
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
                "batch_url": _batch_url(batch_id, is_org_recipient=is_org_recipient),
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


def enqueue_bulk_request_received_email(
    *,
    to_emails: list[str],
    org_name: str,
    org_code: str,
    batch_code: str,
    submitted_by_name: str,
    excel_file_name: str,
    zip_file_name: str | None,
    submitted_at_ist: str,
    batch_id: str,
    notes: str | None = None,
) -> str | None:
    recipients = _clean_emails(to_emails)
    if not recipients:
        return None
    try:
        res = send_templated_email.delay(
            to_emails=recipients,
            subject=f"{_brand_prefix()} — New Bulk Request from {org_code} ({batch_code})",
            template_name="bulk_request_received.html",
            context={
                "badge_label": "New Bulk Request",
                "org_name": org_name,
                "org_code": org_code,
                "batch_code": batch_code,
                "submitted_by_name": submitted_by_name,
                "excel_file_name": excel_file_name,
                "zip_file_name": zip_file_name or "Not attached",
                "submitted_at_ist": submitted_at_ist,
                "notes": notes,
                "batch_url": _batch_url(batch_id, is_org_recipient=False),
            },
            reply_to=_reply_to(),
            reference_id=batch_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue bulk request received email batch_code={batch_code}: {exc}"
        )
        return None


def enqueue_bulk_request_assigned_cm_email(
    *,
    to_email: str,
    recipient_name: str,
    batch_code: str,
    org_name: str,
    org_code: str,
    total_rows: int,
    zip_attached: bool,
    assigned_by_name: str,
    assigned_at_ist: str,
    batch_id: str,
    reason: str | None = None,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email.strip().lower()],
            subject=f"{_brand_prefix()} — Bulk Request Assigned for Review ({batch_code})",
            template_name="bulk_request_assigned_cm.html",
            context={
                "badge_label": "Review Assignment",
                "recipient_name": recipient_name,
                "batch_code": batch_code,
                "org_name": org_name,
                "org_code": org_code,
                "total_rows": total_rows,
                "zip_attached": zip_attached,
                "assigned_by_name": assigned_by_name,
                "assigned_at_ist": assigned_at_ist,
                "reason": reason or "Assigned for Excel and ZIP verification prior to confirmation.",
                "batch_url": _batch_url(batch_id, is_org_recipient=False),
            },
            reply_to=_reply_to(),
            reference_id=batch_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue CM bulk request assignment email batch_code={batch_code}: {exc}"
        )
        return None


def enqueue_bulk_changes_requested_email(
    *,
    to_emails: list[str],
    recipient_name: str,
    org_name: str,
    batch_code: str,
    action_label: str,
    reason: str,
    invalid_rows: int,
    missing_pdf_count: int,
    orphan_pdf_count: int,
    updated_at_ist: str,
    batch_id: str,
) -> str | None:
    recipients = _clean_emails(to_emails)
    if not recipients:
        return None
    try:
        res = send_templated_email.delay(
            to_emails=recipients,
            subject=f"{_brand_prefix()} — Action Required on Bulk Request {batch_code} ({action_label})",
            template_name="bulk_changes_requested.html",
            context={
                "badge_label": action_label,
                "recipient_name": recipient_name,
                "org_name": org_name,
                "batch_code": batch_code,
                "action_label": action_label,
                "reason": reason,
                "invalid_rows": invalid_rows,
                "missing_pdf_count": missing_pdf_count,
                "orphan_pdf_count": orphan_pdf_count,
                "updated_at_ist": updated_at_ist,
                "batch_url": _batch_url(batch_id, is_org_recipient=True),
            },
            reply_to=_reply_to(),
            reference_id=batch_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue bulk changes requested email batch_code={batch_code}: {exc}"
        )
        return None


def enqueue_bulk_message_notification_email(
    *,
    to_emails: list[str],
    batch_code: str,
    sender_name: str,
    sender_role: str,
    message_preview: str,
    sent_at_ist: str,
    batch_id: str,
    recipient_is_org: bool,
) -> str | None:
    recipients = _clean_emails(to_emails)
    if not recipients:
        return None
    try:
        res = send_templated_email.delay(
            to_emails=recipients,
            subject=f"{_brand_prefix()} — New Message on Bulk Request {batch_code}",
            template_name="bulk_message_notification.html",
            context={
                "badge_label": "Bulk Request Message",
                "batch_code": batch_code,
                "sender_name": sender_name,
                "sender_role": sender_role,
                "message_preview": message_preview[:600],
                "sent_at_ist": sent_at_ist,
                "batch_url": _batch_url(batch_id, is_org_recipient=recipient_is_org),
            },
            reply_to=_reply_to(),
            reference_id=batch_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue bulk message email batch_code={batch_code}: {exc}"
        )
        return None


def enqueue_bulk_folder_assigned_email(
    *,
    to_email: str,
    recipient_name: str,
    recipient_role: str,
    folder_code: str,
    folder_name: str,
    org_name: str,
    case_count: int,
    assigned_at_ist: str,
    folder_id: str,
    reason: str | None = None,
    requires_sec12: bool = False,
) -> str | None:
    path = (
        "/panel"
        if recipient_role.upper() == "ARBITRATOR"
        else f"/imports/folders/{folder_id}"
    )
    try:
        res = send_templated_email.delay(
            to_emails=[to_email.strip().lower()],
            subject=f"{_brand_prefix()} — Bulk Folder Assigned: {folder_code} ({org_name})",
            template_name="bulk_folder_assigned.html",
            context={
                "badge_label": "Folder Assignment",
                "recipient_name": recipient_name,
                "recipient_role": recipient_role,
                "folder_code": folder_code,
                "folder_name": folder_name,
                "org_name": org_name,
                "case_count": case_count,
                "assigned_at_ist": assigned_at_ist,
                "reason": reason or "Assigned as part of bulk portfolio allocation.",
                "requires_sec12": requires_sec12,
                "folder_url": f"{_frontend_base()}{path}",
            },
            reply_to=_reply_to(),
            reference_id=folder_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue bulk folder assigned email folder_code={folder_code}: {exc}"
        )
        return None