from urllib.parse import urlencode

from app.core.config import settings
from app.core.logging import get_logger
from app.workers.tasks.email_tasks import send_critical_otp, send_templated_email

logger = get_logger("app.modules.auth.emails")


def _frontend_base() -> str:
    return (settings.FRONTEND_URL or "https://iidrc.com").rstrip("/")


def _brand_prefix() -> str:
    return settings.BRAND_SHORT_NAME or "IIDRC"


def _reply_to() -> str | None:
    return settings.BRAND_SUPPORT_EMAIL or "support@iidrc.com"


def enqueue_borrower_otp_email(
    *,
    to_email: str,
    full_name: str,
    loan_id: str,
    otp_code: str,
    expires_minutes: int,
) -> str | None:
    try:
        res = send_critical_otp.delay(
            to_email=to_email,
            subject=f"{_brand_prefix()} — Borrower Portal Verification Code",
            template_name="borrower_portal_otp.html",
            context={
                "badge_label": "Borrower Verification",
                "full_name": full_name,
                "loan_id": loan_id,
                "otp_code": otp_code,
                "expires_minutes": expires_minutes,
            },
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(f"Failed to enqueue borrower OTP email for loan_id={loan_id}: {exc}")
        return None


def enqueue_password_reset_link_email(
    *,
    to_email: str,
    full_name: str,
    raw_token: str,
    expires_minutes: int,
    reference_id: str | None = None,
) -> str | None:
    reset_url = f"{_frontend_base()}/reset-password?{urlencode({'token': raw_token})}"
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Reset Your Password",
            template_name="password_reset_link.html",
            context={
                "badge_label": "Password Recovery",
                "full_name": full_name,
                "reset_url": reset_url,
                "expires_minutes": expires_minutes,
            },
            reply_to=_reply_to(),
            reference_id=reference_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(f"Failed to enqueue password reset link email ref={reference_id}: {exc}")
        return None


def enqueue_password_reset_decision_email(
    *,
    to_email: str,
    full_name: str,
    staff_code: str | None,
    approved: bool,
    temp_password: str | None,
    review_note: str | None,
    decided_at_ist: str,
    reference_id: str | None = None,
) -> str | None:
    decision_word = "Approved" if approved else "Rejected"
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Password Reset Request {decision_word}",
            template_name="password_reset_decision.html",
            context={
                "badge_label": f"Reset {decision_word}",
                "full_name": full_name,
                "staff_code": staff_code or "N/A",
                "approved": approved,
                "temp_password": temp_password if approved else None,
                "review_note": review_note,
                "decided_at_ist": decided_at_ist,
                "login_url": f"{_frontend_base()}/login",
            },
            reply_to=_reply_to(),
            reference_id=reference_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue password reset decision email ref={reference_id}: {exc}"
        )
        return None


def enqueue_staff_welcome_email(
    *,
    to_email: str,
    full_name: str,
    staff_code: str,
    role_name: str,
    temp_password: str,
    reference_id: str | None = None,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"Welcome to {_brand_prefix()} — Your Staff Credentials ({staff_code})",
            template_name="staff_welcome.html",
            context={
                "badge_label": "Staff Onboarding",
                "full_name": full_name,
                "staff_code": staff_code,
                "role_name": role_name,
                "email": to_email,
                "temp_password": temp_password,
                "login_url": f"{_frontend_base()}/login",
            },
            reply_to=_reply_to(),
            reference_id=reference_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(f"Failed to enqueue staff welcome email staff_code={staff_code}: {exc}")
        return None


def enqueue_role_promoted_email(
    *,
    to_email: str,
    full_name: str,
    old_staff_code: str,
    new_staff_code: str,
    old_role_name: str,
    new_role_name: str,
    temp_password: str,
    effective_at_ist: str,
    reason: str,
    reference_id: str | None = None,
) -> str | None:
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Role Promotion & New Staff ID ({new_staff_code})",
            template_name="role_promoted.html",
            context={
                "badge_label": "Role Promotion",
                "full_name": full_name,
                "old_staff_code": old_staff_code,
                "new_staff_code": new_staff_code,
                "old_role_name": old_role_name,
                "new_role_name": new_role_name,
                "temp_password": temp_password,
                "effective_at_ist": effective_at_ist,
                "reason": reason,
                "login_url": f"{_frontend_base()}/login",
            },
            reply_to=_reply_to(),
            reference_id=reference_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue role promoted email new_staff_code={new_staff_code}: {exc}"
        )
        return None


def enqueue_client_welcome_email(
    *,
    to_email: str,
    full_name: str,
    org_name: str,
    org_code: str,
    client_org_role: str,
    staff_code: str,
    temp_password: str,
    reference_id: str | None = None,
) -> str | None:
    base_url = _frontend_base()
    role_label = client_org_role.replace("_", " ").title()
    try:
        res = send_templated_email.delay(
            to_emails=[to_email],
            subject=f"{_brand_prefix()} — Client Portal Access ({org_code})",
            template_name="client_welcome.html",
            context={
                "badge_label": "Client Portal Onboarding",
                "full_name": full_name,
                "org_name": org_name,
                "org_code": org_code,
                "client_org_role": client_org_role,
                "client_org_role_label": role_label,
                "staff_code": staff_code,
                "email": to_email,
                "temp_password": temp_password,
                "login_url": f"{base_url}/login",
            },
            reply_to=_reply_to(),
            reference_id=reference_id,
        )
        return str(res.id)
    except Exception as exc:
        logger.warning(
            f"Failed to enqueue client welcome email org_code={org_code} staff_code={staff_code}: {exc}"
        )
        return None