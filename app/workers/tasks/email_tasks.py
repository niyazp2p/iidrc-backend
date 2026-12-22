import uuid
from typing import Any

import resend

from app.core.config import settings
from app.core.email_renderer import render_email
from app.core.logging import get_logger
from app.workers.base_task import TRANSIENT_EXCEPTIONS, BaseIIDRCTask, mask_email
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.email")


class TransientEmailProviderError(RuntimeError):
    """Raised on 429 / 5xx Resend responses to trigger exponential backoff retry."""


def _is_retryable_provider_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (429, 500, 502, 503, 504):
        return True
    name = type(exc).__name__.lower()
    return any(tok in name for tok in ("ratelimit", "timeout", "connection", "servererror"))


def _dispatch_resend_email(
    *,
    to_emails: list[str],
    subject: str,
    html_body: str,
    plain_body: str,
    reply_to: str | None = None,
    reference_id: str | None = None,
) -> dict[str, Any]:
    if settings.USE_MOCK_NOTICES or not settings.RESEND_API_KEY:
        mock_id = f"mock_{uuid.uuid4().hex[:12]}"
        masked = [mask_email(e) for e in to_emails]
        mode_reason = "USE_MOCK_NOTICES=true" if settings.USE_MOCK_NOTICES else "RESEND_API_KEY missing"
        logger.info(
            f"[MOCK EMAIL] id={mock_id} reason={mode_reason} to={masked} subject='{subject}' ref={reference_id}"
        )
        return {
            "provider": "mock",
            "provider_message_id": mock_id,
            "recipient_count": len(to_emails),
        }

    resend.api_key = settings.RESEND_API_KEY
    params: dict[str, Any] = {
        "from": f"{settings.RESEND_FROM_NAME} <{settings.RESEND_FROM_EMAIL}>",
        "to": to_emails,
        "subject": subject,
        "html": html_body,
        "text": plain_body,
        "reply_to": reply_to or settings.RESEND_REPLY_TO,
    }
    if reference_id:
        params["headers"] = {"X-IIDRC-Ref": reference_id}

    try:
        res = resend.Emails.send(params)  # type: ignore[arg-type]
    except TRANSIENT_EXCEPTIONS:
        raise
    except Exception as exc:
        if _is_retryable_provider_error(exc):
            raise TransientEmailProviderError(str(exc)) from exc
        raise ValueError(f"Resend rejected email payload: {exc}") from exc

    msg_id = res.get("id") if isinstance(res, dict) else str(res)
    return {
        "provider": "resend",
        "provider_message_id": msg_id,
        "recipient_count": len(to_emails),
    }


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="emails.send_templated_email",
    job_type="EMAIL_SEND",
    queue_name=QueueName.EMAILS.value,
    autoretry_for=TRANSIENT_EXCEPTIONS + (TransientEmailProviderError,),
    retry_backoff=True,
    retry_backoff_max=900,
    retry_jitter=True,
    max_retries=5,
    soft_time_limit=60,
    time_limit=90,
)
def send_templated_email(
    self: BaseIIDRCTask,
    *,
    to_emails: list[str],
    subject: str,
    template_name: str,
    context: dict[str, Any] | None = None,
    reply_to: str | None = None,
    reference_id: str | None = None,
    **meta,
) -> dict[str, Any]:
    if not to_emails:
        raise ValueError("to_emails must contain at least one recipient.")
    html_body, plain_body = render_email(template_name, context or {})
    result = _dispatch_resend_email(
        to_emails=to_emails,
        subject=subject,
        html_body=html_body,
        plain_body=plain_body,
        reply_to=reply_to,
        reference_id=reference_id,
    )
    return {
        "status": "sent",
        "template": template_name,
        "recipients_masked": [mask_email(e) for e in to_emails],
        "reference_id": reference_id,
        **result,
    }


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="emails.send_critical_otp",
    track_job=False,       # Prevents persisting OTP-adjacent jobs into DB tracking
    ignore_result=True,
    job_type="CRITICAL_OTP_EMAIL",
    queue_name=QueueName.CRITICAL.value,
    autoretry_for=TRANSIENT_EXCEPTIONS + (TransientEmailProviderError,),
    retry_backoff=5,
    retry_backoff_max=45,
    retry_jitter=True,
    max_retries=3,
    soft_time_limit=30,
    time_limit=45,
)
def send_critical_otp(
    self: BaseIIDRCTask,
    *,
    to_email: str,
    subject: str,
    template_name: str,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Fast-lane OTP / security alert dispatch. Never logs plain OTP digits."""
    html_body, plain_body = render_email(template_name, context)
    return _dispatch_resend_email(
        to_emails=[to_email],
        subject=subject,
        html_body=html_body,
        plain_body=plain_body,
    )