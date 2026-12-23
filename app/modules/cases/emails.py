from app.core.config import settings
from app.core.logging import get_logger
from app.workers.tasks.email_tasks import send_templated_email

logger = get_logger("app.modules.cases.emails")


def _frontend_base() -> str:
    return (settings.FRONTEND_URL or "https://iidrc.com").rstrip("/")


def _brand_prefix() -> str:
    return settings.BRAND_SHORT_NAME or "IIDRC"


def _reply_to() -> str | None:
    return settings.BRAND_SUPPORT_EMAIL or "support@iidrc.com"


def enqueue_lead_acknowledgement_email(
    *,
    to_email: str,
    name: str,
    lead_code: str,
    dispute_category: str,
    reference_id: str | None = None,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Inquiry Received ({lead_code})",
            template_name="lead_acknowledgement.html",
            context={
                "badge_label": "Inquiry Received",
                "name": name,
                "lead_code": lead_code,
                "dispute_category": dispute_category,
                "portal_url": _frontend_base(),
            },
            reply_to=_reply_to(),
            reference_id=reference_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(f"Failed to enqueue lead acknowledgement email lead_code={lead_code}: {exc}")
        return None


def enqueue_case_assigned_cm_email(
    *,
    to_email: str,
    manager_name: str,
    case_no: str,
    case_title: str,
    assignment_role: str,
    reason: str,
    case_id: str,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Case Assigned: {case_no} ({assignment_role})",
            template_name="case_assigned_cm.html",
            context={
                "badge_label": "Case Assignment",
                "manager_name": manager_name,
                "case_no": case_no,
                "case_title": case_title,
                "assignment_role": assignment_role,
                "reason": reason,
                "case_url": f"{_frontend_base()}/cases/{case_id}",
            },
            reply_to=_reply_to(),
            reference_id=case_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(f"Failed to enqueue CM assignment email case_no={case_no}: {exc}")
        return None


def enqueue_case_status_update_email(
    *,
    to_emails: list[str],
    recipient_name: str,
    case_ref: str,
    case_title: str,
    new_status: str,
    notes: str | None,
    updated_at_ist: str,
    case_id: str,
    case_url_path: str | None = None,
) -> str | None:
    recipients = list(dict.fromkeys(e.strip().lower() for e in to_emails if e and e.strip()))
    if not recipients:
        return None
    status_label = new_status.replace("_", " ").title()
    resolved_path = (case_url_path or f"/cases/{case_id}").strip()
    if not resolved_path.startswith("/"):
        resolved_path = f"/{resolved_path}"
    try:
        res = send_templated_email.delay(
            to_emails=recipients,
            subject=f"{_brand_prefix()} — Case {case_ref} Status Update: {status_label}",
            template_name="case_status_update.html",
            context={
                "badge_label": f"Case {status_label}",
                "recipient_name": recipient_name,
                "case_ref": case_ref,
                "case_title": case_title,
                "new_status": new_status,
                "status_label": status_label,
                "notes": notes,
                "updated_at_ist": updated_at_ist,
                "case_url": f"{_frontend_base()}{resolved_path}",
            },
            reply_to=_reply_to(),
            reference_id=case_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(f"Failed to enqueue case status email case_ref={case_ref}: {exc}")
        return None