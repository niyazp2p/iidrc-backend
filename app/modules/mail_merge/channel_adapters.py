"""Provider adapters for Mail-Merge QA tests and multi-channel SMS/WhatsApp delivery."""

from __future__ import annotations

import html
import uuid
from dataclasses import dataclass
from typing import Any

import resend

from app.core.config import settings
from app.core.logging import get_logger
from app.workers.base_task import TRANSIENT_EXCEPTIONS

logger = get_logger("app.mail_merge.adapters")

MAX_QA_ATTACHMENT_BYTES = 15 * 1024 * 1024


class TransientDispatchError(RuntimeError):
    """Raised on HTTP 429 / 5xx provider responses so Celery retries cleanly."""

    def __init__(self, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass(slots=True)
class ChannelSendResult:
    channel: str
    recipient: str
    provider: str
    provider_ref: str | None
    status: str  # "SENT" | "DEMO_DELIVERED" | "FAILED"
    error_message: str | None = None


def extract_retry_after_seconds(exc: Exception) -> int | None:
    headers = getattr(exc, "headers", None)
    if not headers:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                try:
                    return max(1, min(300, int(float(str(v).strip()))))
                except ValueError:
                    return None
    return None


def is_retryable_resend_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if "daily_quota_exceeded" in msg or "monthly_quota_exceeded" in msg:
        return False
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (429, 500, 502, 503, 504):
        return True
    name = type(exc).__name__.lower()
    return (
        any(tok in name for tok in ("ratelimit", "timeout", "connection", "servererror"))
        or "too many requests" in msg
        or "rate limit" in msg
    )


def send_qa_test_email_sync(
    *,
    to_emails: list[str],
    subject: str,
    html_body: str,
    text_body: str,
    batch_code: str,
    loan_id: str | None = None,
    pdf_bytes: bytes | None = None,
    pdf_filename: str | None = None,
) -> ChannelSendResult:
    """Dispatches an isolated [TEST] preview strictly to internal QA email addresses."""
    clean_subject = f"[TEST] {subject}".strip()[:255]
    recipients = list(dict.fromkeys(e.strip().lower() for e in to_emails if e and e.strip()))
    if not recipients:
        return ChannelSendResult(
            channel="EMAIL",
            recipient="",
            provider="none",
            provider_ref=None,
            status="FAILED",
            error_message="No QA test email recipients provided.",
        )

    banner_html = (
        '<div style="background:#0B132B;color:#F4F1EA;border-left:4px solid #C6A343;'
        'padding:10px 14px;margin-bottom:16px;font-family:Helvetica,Arial,sans-serif;font-size:12px;">'
        f'<strong style="color:#C6A343;">INTERNAL QA TEST PREVIEW</strong> &bull; '
        f'Batch {html.escape(batch_code)}'
        f'{f" &bull; Loan {html.escape(loan_id)}" if loan_id else ""}<br/>'
        'This preview was sent strictly to QA addresses. Real borrowers were not contacted.'
        '</div>'
    )
    wrapped_html = f"{banner_html}{html_body}"
    wrapped_text = (
        f"[INTERNAL QA TEST PREVIEW | Batch: {batch_code}"
        f"{f' | Loan: {loan_id}' if loan_id else ''}]\n"
        f"{text_body}"
    )

    if settings.USE_MOCK_NOTICES or not settings.RESEND_API_KEY:
        ref = f"mock_test_email_{uuid.uuid4().hex[:12]}"
        logger.info(
            f"[MOCK QA TEST EMAIL] ref={ref} batch={batch_code} to={recipients} subject='{clean_subject}'"
        )
        return ChannelSendResult(
            channel="EMAIL",
            recipient=", ".join(recipients),
            provider="mock",
            provider_ref=ref,
            status="DEMO_DELIVERED",
        )

    resend.api_key = settings.RESEND_API_KEY
    params: dict[str, Any] = {
        "from": f"{settings.RESEND_FROM_NAME} <{settings.RESEND_FROM_EMAIL}>",
        "to": recipients,
        "subject": clean_subject,
        "html": wrapped_html,
        "text": wrapped_text,
        "reply_to": settings.RESEND_REPLY_TO,
        "headers": {"X-IIDRC-Test-Batch": batch_code},
    }
    if pdf_bytes is not None and len(pdf_bytes) <= MAX_QA_ATTACHMENT_BYTES:
        params["attachments"] = [
            {
                "filename": pdf_filename or f"TEST_{batch_code}.pdf",
                "content": list(pdf_bytes),
            }
        ]

    try:
        res = resend.Emails.send(params)  # type: ignore[arg-type]
        msg_id = res.get("id") if isinstance(res, dict) else getattr(res, "id", None)
        if not msg_id:
            raise RuntimeError("Resend did not return a message id.")
        return ChannelSendResult(
            channel="EMAIL",
            recipient=", ".join(recipients),
            provider="resend",
            provider_ref=str(msg_id)[:180],
            status="SENT",
        )
    except TRANSIENT_EXCEPTIONS as exc:
        return ChannelSendResult(
            channel="EMAIL",
            recipient=", ".join(recipients),
            provider="resend",
            provider_ref=None,
            status="FAILED",
            error_message=f"Transient email error: {exc}"[:400],
        )
    except Exception as exc:
        logger.exception(f"QA test email failed for batch {batch_code}")
        return ChannelSendResult(
            channel="EMAIL",
            recipient=", ".join(recipients),
            provider="resend",
            provider_ref=None,
            status="FAILED",
            error_message=str(exc)[:400],
        )


def send_sms_sync(
    *,
    phone: str,
    body: str,
    dlt_template_id: str | None = None,
    dlt_header: str | None = None,
    reference_id: str | None = None,
    is_test: bool = False,
) -> ChannelSendResult:
    """SMS provider adapter. Wire MSG91/Twilio/etc. here when USE_MOCK_SMS=false."""
    prefix = "[TEST] " if is_test else ""
    if settings.USE_MOCK_SMS:
        ref = f"mock_{'test_' if is_test else ''}sms_{uuid.uuid4().hex[:12]}"
        logger.info(
            f"[MOCK SMS] ref={ref} to={phone} dlt_id={dlt_template_id} body='{(prefix + body)[:120]}'"
        )
        return ChannelSendResult(
            channel="SMS",
            recipient=phone,
            provider="mock",
            provider_ref=ref,
            status="DEMO_DELIVERED",
        )

    return ChannelSendResult(
        channel="SMS",
        recipient=phone,
        provider="unconfigured",
        provider_ref=None,
        status="FAILED",
        error_message=(
            "Live SMS provider adapter is not configured yet (set USE_MOCK_SMS=true for demo mode)."
        ),
    )


def send_whatsapp_sync(
    *,
    phone: str,
    template_payload: dict[str, Any] | None = None,
    body_fallback: str | None = None,
    document_url: str | None = None,
    document_filename: str | None = None,
    reference_id: str | None = None,
    is_test: bool = False,
) -> ChannelSendResult:
    """WhatsApp Business adapter. Wire Interakt/WATI/Meta Cloud API here when USE_MOCK_WHATSAPP=false."""
    tpl_name = (template_payload or {}).get("template_name")
    if settings.USE_MOCK_WHATSAPP:
        ref = f"mock_{'test_' if is_test else ''}wa_{uuid.uuid4().hex[:12]}"
        logger.info(
            f"[MOCK WHATSAPP] ref={ref} to={phone} template={tpl_name} has_doc={bool(document_url)}"
        )
        return ChannelSendResult(
            channel="WHATSAPP",
            recipient=phone,
            provider="mock",
            provider_ref=ref,
            status="DEMO_DELIVERED",
        )

    return ChannelSendResult(
        channel="WHATSAPP",
        recipient=phone,
        provider="unconfigured",
        provider_ref=None,
        status="FAILED",
        error_message=(
            "Live WhatsApp provider adapter is not configured yet (set USE_MOCK_WHATSAPP=true for demo mode)."
        ),
    )
