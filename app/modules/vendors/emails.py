from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("app.vendors.emails")


def enqueue_vendor_welcome_email(
    *,
    to_email: str,
    full_name: str,
    vendor_name: str,
    vendor_code: str,
    staff_code: str | None,
    temporary_password: str,
) -> bool:
    """Queues vendor_welcome.html via Celery strictly after DB commit."""
    login_url = f"{settings.FRONTEND_URL.rstrip('/')}/login"
    portal_url = f"{settings.FRONTEND_URL.rstrip('/')}/vendor"
    subject = f"IIDRC ODR — Courier Vendor Portal Access ({vendor_code})"
    context = {
        "recipient_name": full_name,
        "vendor_name": vendor_name,
        "vendor_code": vendor_code,
        "staff_code": staff_code or vendor_code,
        "email": to_email,
        "temporary_password": temporary_password,
        "login_url": login_url,
        "portal_url": portal_url,
        "support_email": settings.RESEND_REPLY_TO,
    }
    try:
        from app.workers.tasks.email_tasks import send_templated_email

        send_templated_email.delay(
            to_emails=[to_email],
            subject=subject,
            template_name="vendor_welcome.html",
            context=context,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to enqueue vendor_welcome.html for %s (%s): %s",
            to_email,
            vendor_code,
            exc,
        )
        return False