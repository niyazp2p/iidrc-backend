import html
import re
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.cloudinary_storage import (
    configure_cloudinary,
    download_bytes_sync,
    generate_signed_url,
)
from app.core.config import settings
from app.core.logging import get_logger
from app.core.rbac import AuthenticatedPrincipal
from app.modules.cases.models import Case, CaseParty
from app.modules.notices.models import (
    Notice,
    NoticeChannel,
    NoticeDelivery,
    NoticeDeliveryStatus,
)
from app.modules.notices.schemas import (
    BulkCourierDispatchConfig,
    BulkNoticeDispatchResponse,
    CourierDispatchConfig,
    CourierDispatchSummary,
    NoticeDeliveryResponse,
    NoticeResponse,
)
from app.modules.vault.models import CaseDocument
from app.modules.vendors.models import (
    CourierDispatch,
    CourierDispatchStatus,
    CourierTrackingEvent,
    CourierVendor,
    VendorStatus,
)
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.notices.service")

MAX_EMAIL_ATTACHMENT_BYTES = 15 * 1024 * 1024  # 15 MB direct PDF cap; larger files use signed link
NOTICE_LINK_TTL_SECONDS = max(settings.CLOUDINARY_SIGNED_URL_TTL_SECONDS, 86400)  # 24h fallback TTL

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?\d{10,15}$")
_FINALIZED_DELIVERY_STATUSES = (
    NoticeDeliveryStatus.SENT,
    NoticeDeliveryStatus.DELIVERED,
    NoticeDeliveryStatus.OPENED,
    NoticeDeliveryStatus.DEMO_DELIVERED,
)


def _normalize_phone(raw: str) -> str:
    return re.sub(r"[\s\-()]+", "", raw.strip())


def _filter_recipients_for_channel(
    channel: NoticeChannel, recipients: list[str]
) -> list[str]:
    """Routes emails strictly to EMAIL and 10-15 digit phone numbers to SMS/WHATSAPP."""
    matched: list[str] = []
    seen: set[str] = set()
    for raw in recipients:
        if not raw or not raw.strip():
            continue
        if channel == NoticeChannel.EMAIL:
            candidate = raw.strip().lower()
            if _EMAIL_RE.match(candidate) and candidate not in seen:
                seen.add(candidate)
                matched.append(candidate)
        elif channel in (NoticeChannel.SMS, NoticeChannel.WHATSAPP):
            candidate = _normalize_phone(raw)
            if _PHONE_RE.match(candidate) and candidate not in seen:
                seen.add(candidate)
                matched.append(candidate)
    return matched


def _extract_address_dict(raw_address: object) -> dict:
    if isinstance(raw_address, dict):
        return raw_address
    if isinstance(raw_address, str) and raw_address.strip():
        return {"line1": raw_address.strip()}
    return {}


async def _resolve_respondent_snapshot(
    db: AsyncSession,
    case: Case,
    courier: CourierDispatchConfig,
) -> tuple[str, str | None, dict]:
    name = (courier.recipient_name or "").strip() or None
    phone = (courier.recipient_phone or "").strip() or None
    address = dict(courier.recipient_address) if courier.recipient_address else None

    if name and phone and address:
        return name, phone, address

    parties = (
        (
            await db.execute(
                select(CaseParty).where(CaseParty.case_id == case.id)
            )
        )
        .scalars()
        .all()
    )
    respondent = next(
        (
            p
            for p in parties
            if str(getattr(p, "party_role", getattr(p, "role", ""))).upper().endswith("RESPONDENT")
        ),
        None,
    )

    if respondent is not None:
        if not name:
            name = (
                getattr(respondent, "full_name", None)
                or getattr(respondent, "name", None)
                or ""
            ).strip() or None
        if not phone:
            phone = (
                getattr(respondent, "phone", None)
                or getattr(respondent, "mobile", None)
                or ""
            ).strip() or None
        if not address:
            raw_addr = (
                getattr(respondent, "address", None)
                or getattr(respondent, "postal_address", None)
            )
            address = _extract_address_dict(raw_addr)
            pin = getattr(respondent, "pincode", None)
            if pin and "pincode" not in address:
                address["pincode"] = str(pin).strip()

    final_name = name or f"Borrower ({case.loan_id or case.case_no})"
    return final_name, phone, address or {}


def _build_notice_email_content(
    *,
    notice: Notice,
    case: Case | None,
    doc: CaseDocument | None,
    attachment_included: bool,
    signed_download_url: str | None,
) -> tuple[str, str]:
    """Builds plain-text and HTML-escaped IIDRC-branded notice email content."""
    portal_url = f"{settings.FRONTEND_URL.rstrip('/')}/portal/cases/{notice.case_id}"
    case_ref = str(getattr(case, "case_no", None) or notice.case_id)
    loan_id = str(getattr(case, "loan_id", None) or "N/A")
    doc_sha_short = doc.sha256_hash[:16] if doc is not None and doc.sha256_hash else None

    text_lines = [
        f"{settings.BRAND_NAME} ({settings.BRAND_SHORT_NAME})",
        f"Case No: {case_ref} | Loan ID: {loan_id} | Stage: {notice.stage_no:02d}",
        f"Notice Ref: {notice.template_code}",
        "",
        notice.body_preview,
        "",
    ]
    if attachment_included and doc is not None:
        text_lines.append(f"Attached PDF: {doc.original_filename} (SHA-256: {doc_sha_short}...)")
    elif signed_download_url:
        text_lines.append(f"Download Notice PDF (time-limited link): {signed_download_url}")
    text_lines.append(f"View Case Portal: {portal_url}")
    text_body = "\n".join(text_lines)

    esc_brand = html.escape(settings.BRAND_NAME)
    esc_subject = html.escape(notice.subject_header)
    esc_body = html.escape(notice.body_preview).replace("\n", "<br>")
    esc_case_ref = html.escape(case_ref)
    esc_loan_id = html.escape(loan_id)
    esc_template = html.escape(notice.template_code)
    esc_portal = html.escape(portal_url, quote=True)

    logo_block = ""
    if settings.BRAND_LOGO_URL:
        esc_logo = html.escape(settings.BRAND_LOGO_URL, quote=True)
        logo_block = (
            f'<img src="{esc_logo}" alt="{esc_brand}" width="160" '
            'style="display:block;margin-bottom:12px;border:0;outline:none;">'
        )

    doc_block = ""
    if attachment_included and doc is not None:
        esc_fname = html.escape(doc.original_filename)
        esc_sha = html.escape(doc.sha256_hash or "")
        doc_block = (
            '<div style="background:#fdf8ee;border:1px solid #e7e5e4;border-radius:6px;'
            'padding:12px 14px;margin:18px 0;font-size:13px;color:#111827;">'
            f'<strong>Attached Document:</strong> {esc_fname}<br>'
            f'<span style="color:#4b5563;font-size:12px;">SHA-256: {esc_sha}</span>'
            "</div>"
        )
    elif signed_download_url:
        esc_dl = html.escape(signed_download_url, quote=True)
        doc_block = (
            '<div style="background:#fdf8ee;border:1px solid #e7e5e4;border-radius:6px;'
            'padding:12px 14px;margin:18px 0;font-size:13px;color:#111827;">'
            '<strong>Official Notice PDF:</strong> '
            f'<a href="{esc_dl}" style="color:#c8922b;font-weight:600;text-decoration:none;">'
            "Download Notice Document</a><br>"
            '<span style="color:#4b5563;font-size:12px;">This signed link is time-limited for security.</span>'
            "</div>"
        )

    html_body = (
        '<!doctype html><html><body style="margin:0;padding:24px;background:#faf9f6;'
        'font-family:\'Helvetica Neue\',Helvetica,Arial,sans-serif;color:#111827;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="max-width:600px;margin:0 auto;background:#ffffff;border:1px solid #e7e5e4;'
        'border-top:3px solid #c8922b;border-radius:6px;">'
        '<tr><td style="padding:24px;">'
        f"{logo_block}"
        f'<div style="font-size:11px;letter-spacing:0.06em;text-transform:uppercase;color:#c8922b;font-weight:600;">'
        f"Stage {notice.stage_no:02d} &bull; {esc_template}</div>"
        f'<h2 style="margin:8px 0 12px;font-size:18px;color:#111827;">{esc_subject}</h2>'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="background:#faf9f6;border:1px solid #e7e5e4;border-radius:4px;margin-bottom:16px;font-size:12px;">'
        '<tr>'
        f'<td style="padding:8px 12px;color:#4b5563;"><strong>Case No:</strong> {esc_case_ref}</td>'
        f'<td style="padding:8px 12px;color:#4b5563;"><strong>Loan ID:</strong> {esc_loan_id}</td>'
        "</tr></table>"
        f'<div style="font-size:14px;line-height:1.6;color:#111827;">{esc_body}</div>'
        f"{doc_block}"
        '<div style="margin:22px 0 8px;">'
        f'<a href="{esc_portal}" style="display:inline-block;background:#c8922b;color:#ffffff;'
        'text-decoration:none;font-size:13px;font-weight:600;padding:10px 18px;border-radius:4px;">'
        "Open Case Portal</a></div>"
        '<hr style="border:0;border-top:1px solid #e7e5e4;margin:20px 0 12px;">'
        f'<p style="margin:0;font-size:11px;color:#4b5563;line-height:1.5;">'
        f"This is an automated legal communication from {esc_brand}. "
        "Please retain this notice for your records.</p>"
        "</td></tr></table></body></html>"
    )
    return text_body, html_body


def _validate_vault_doc_belongs_to_case(
    doc: CaseDocument | None, case_id: uuid.UUID, label: str
) -> None:
    if doc is None or doc.case_id != case_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{label} must belong to the target case in the Case Vault.",
        )


async def create_and_stage_notice(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    stage_no: int,
    template_code: str,
    subject_header: str,
    body_preview: str,
    channels: list[NoticeChannel],
    recipients: list[str],
    external_post_ref: str | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
    courier: CourierDispatchConfig | None = None,
    vault_document_id: uuid.UUID | None = None,
) -> NoticeResponse:
    unique_channels = list(dict.fromkeys(channels))
    digital_channels = [c for c in unique_channels if c != NoticeChannel.COURIER]
    clean_recipients = list(dict.fromkeys(r.strip() for r in recipients if r and r.strip()))

    # Strictly route emails -> EMAIL and phones -> SMS / WHATSAPP
    channel_targets: list[tuple[NoticeChannel, str]] = []
    matched_digital_channels: list[NoticeChannel] = []
    for ch in digital_channels:
        routed = _filter_recipients_for_channel(ch, clean_recipients)
        if routed:
            matched_digital_channels.append(ch)
            for addr in routed:
                channel_targets.append((ch, addr))

    if digital_channels and not channel_targets:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "No valid recipients matched the selected digital channels "
                "(EMAIL requires email addresses; SMS/WHATSAPP require 10-15 digit phone numbers)."
            ),
        )

    case = await db.get(Case, case_id)
    if case is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found.")

    # Resolve and verify Vault document links
    resolved_vault_doc_id = vault_document_id or (
        courier.notice_doc_id if courier is not None else None
    )
    if vault_document_id is not None:
        vdoc = await db.get(CaseDocument, vault_document_id)
        _validate_vault_doc_belongs_to_case(vdoc, case.id, "vault_document_id")

    vendor: CourierVendor | None = None
    courier_notice_doc_id: uuid.UUID | None = None
    if NoticeChannel.COURIER in unique_channels:
        if courier is None or courier.vendor_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="An active courier vendor is required for the COURIER channel.",
            )
        vendor = await db.get(CourierVendor, courier.vendor_id)
        if vendor is None or vendor.status != VendorStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Selected courier vendor does not exist or is not ACTIVE.",
            )
        courier_notice_doc_id = courier.notice_doc_id or resolved_vault_doc_id
        if courier.notice_doc_id is not None and courier.notice_doc_id != vault_document_id:
            cdoc = await db.get(CaseDocument, courier.notice_doc_id)
            _validate_vault_doc_belongs_to_case(cdoc, case.id, "courier.notice_doc_id")

    effective_channels = [c.value for c in matched_digital_channels]
    if NoticeChannel.COURIER in unique_channels:
        effective_channels.append(NoticeChannel.COURIER.value)

    notice = Notice(
        case_id=case_id,
        stage_no=stage_no,
        template_code=template_code.strip().upper(),
        subject_header=subject_header.strip(),
        body_preview=body_preview.strip(),
        channels=effective_channels,
        vault_document_id=resolved_vault_doc_id,
        external_post_ref=external_post_ref.strip() if external_post_ref else None,
        sent_by_id=actor.user_id,
    )
    db.add(notice)
    await db.flush()

    deliveries: list[NoticeDelivery] = []
    for ch, addr in channel_targets:
        delivery = NoticeDelivery(
            notice_id=notice.id,
            channel=ch,
            recipient_address=addr[:255],
            status=NoticeDeliveryStatus.QUEUED,
        )
        db.add(delivery)
        deliveries.append(delivery)

    courier_dispatch: CourierDispatch | None = None
    if NoticeChannel.COURIER in unique_channels and courier is not None and vendor is not None:
        recip_name, recip_phone, recip_addr = await _resolve_respondent_snapshot(db, case, courier)
        reference_number = str(getattr(case, "case_no", None) or case.id)
        loan_id_snapshot = getattr(case, "loan_id", None)

        courier_label = f"{vendor.vendor_code}:{reference_number}"
        courier_delivery = NoticeDelivery(
            notice_id=notice.id,
            channel=NoticeChannel.COURIER,
            recipient_address=courier_label[:255],
            provider_ref=None,
            status=NoticeDeliveryStatus.QUEUED,
        )
        db.add(courier_delivery)
        deliveries.append(courier_delivery)

        courier_dispatch = CourierDispatch(
            notice_id=notice.id,
            case_id=case.id,
            stage_no=stage_no,
            vendor_id=vendor.id,
            provider_type=courier.provider_type.value,
            service_mode=courier.service_mode.value,
            reference_number=reference_number[:64],
            loan_id_snapshot=loan_id_snapshot,
            notice_doc_id=courier_notice_doc_id,
            recipient_name_snapshot=recip_name[:160],
            recipient_phone_snapshot=recip_phone[:32] if recip_phone else None,
            recipient_address_snapshot=recip_addr,
            status=CourierDispatchStatus.ASSIGNED.value,
            assigned_by_id=actor.user_id,
        )
        db.add(courier_dispatch)
        await db.flush()

        db.add(
            CourierTrackingEvent(
                dispatch_id=courier_dispatch.id,
                status=CourierDispatchStatus.ASSIGNED.value,
                remarks=f"Assigned to {vendor.brand_name or vendor.legal_entity_name} ({vendor.vendor_code}).",
                recorded_by_id=actor.user_id,
            )
        )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="notice",
            entity_id=str(notice.id),
            action="NOTICE_DISPATCH_QUEUED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "case_id": str(case_id),
                "stage_no": stage_no,
                "template_code": notice.template_code,
                "channels": effective_channels,
                "delivery_count": len(deliveries),
                "vault_document_id": str(resolved_vault_doc_id) if resolved_vault_doc_id else None,
                "vendor_code": vendor.vendor_code if vendor else None,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(notice)
    for d in deliveries:
        await db.refresh(d)
    if courier_dispatch is not None:
        await db.refresh(courier_dispatch)

    summary = (
        _to_courier_summary(courier_dispatch, vendor)
        if courier_dispatch is not None
        else None
    )
    return _to_notice_response(notice, deliveries, summary)


async def list_case_notices(
    db: AsyncSession, case_id: uuid.UUID
) -> list[NoticeResponse]:
    notices = (
        (
            await db.execute(
                select(Notice)
                .where(Notice.case_id == case_id)
                .order_by(Notice.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    if not notices:
        return []

    notice_ids = [n.id for n in notices]
    deliveries = (
        (
            await db.execute(
                select(NoticeDelivery).where(NoticeDelivery.notice_id.in_(notice_ids))
            )
        )
        .scalars()
        .all()
    )
    by_notice: dict[uuid.UUID, list[NoticeDelivery]] = {nid: [] for nid in notice_ids}
    for d in deliveries:
        by_notice[d.notice_id].append(d)

    dispatch_rows = (
        await db.execute(
            select(CourierDispatch, CourierVendor)
            .outerjoin(CourierVendor, CourierVendor.id == CourierDispatch.vendor_id)
            .where(CourierDispatch.notice_id.in_(notice_ids))
        )
    ).all()
    dispatch_by_notice: dict[uuid.UUID, CourierDispatchSummary] = {}
    for disp, vend in dispatch_rows:
        dispatch_by_notice[disp.notice_id] = _to_courier_summary(disp, vend)

    return [
        _to_notice_response(n, by_notice[n.id], dispatch_by_notice.get(n.id))
        for n in notices
    ]


def enqueue_notice_dispatch(notice_id: uuid.UUID, channels: list[str]) -> str | None:
    digital = [c for c in channels if c != NoticeChannel.COURIER.value]
    if not digital:
        return None
    try:
        async_res = celery_app.send_task(
            "notices.dispatch_multi_channel",
            kwargs={"notice_id": str(notice_id), "channels": digital},
            queue=QueueName.EMAILS.value,
        )
        return str(async_res.id)
    except Exception:
        logger.exception(
            f"Failed to enqueue notices.dispatch_multi_channel for notice {notice_id} (channels={digital})"
        )
        return None


def enqueue_bulk_notice_dispatch(
    *,
    case_ids: list[uuid.UUID],
    template_code: str,
    stage_no: int,
    subject_header: str,
    body_preview: str,
    channels: list[NoticeChannel],
    recipients_by_case: dict[str, list[str]],
    actor: AuthenticatedPrincipal,
    courier: BulkCourierDispatchConfig | None = None,
) -> BulkNoticeDispatchResponse:
    ids_str = [str(cid) for cid in case_ids]
    kwargs = {
        "case_ids": ids_str,
        "template_code": template_code.strip().upper(),
        "stage_no": stage_no,
        "subject_header": subject_header.strip(),
        "body_preview": body_preview.strip(),
        "channels": list(dict.fromkeys(c.value for c in channels)),
        "recipients_by_case": recipients_by_case,
        "triggered_by_id": str(actor.user_id),
    }
    if courier is not None:
        kwargs["courier"] = {
            "provider_type": courier.provider_type.value,
            "vendor_id": str(courier.vendor_id) if courier.vendor_id else None,
            "service_mode": courier.service_mode.value,
        }

    async_res = celery_app.send_task(
        "notices.bulk_dispatch",
        kwargs=kwargs,
        queue=QueueName.EMAILS.value,
    )
    return BulkNoticeDispatchResponse(
        queued_cases=len(ids_str),
        celery_task_id=str(async_res.id),
        status="QUEUED",
    )


def dispatch_notice_deliveries_sync(session, *, notice_id: uuid.UUID) -> dict:
    """Worker bridge: dispatches digital channels only; attaches Vault PDF to live Resend emails and retries 429/5xx."""
    from app.modules.mail_merge.channel_adapters import (
        TransientDispatchError,
        extract_retry_after_seconds,
        is_retryable_resend_error,
        send_sms_sync,
        send_whatsapp_sync,
    )

    notice = session.get(Notice, notice_id)
    if notice is None:
        return {"status": "not_found", "notice_id": str(notice_id)}

    deliveries = (
        session.execute(
            select(NoticeDelivery).where(NoticeDelivery.notice_id == notice.id)
        )
        .scalars()
        .all()
    )
    pending = [
        d
        for d in deliveries
        if d.channel != NoticeChannel.COURIER and d.status not in _FINALIZED_DELIVERY_STATUSES
    ]
    if not pending:
        return {
            "status": "completed",
            "notice_id": str(notice.id),
            "updated_deliveries": 0,
            "sent_count": 0,
            "demo_count": 0,
            "failed_count": 0,
            "attachment_included": False,
        }

    case = session.get(Case, notice.case_id)
    doc = (
        session.get(CaseDocument, notice.vault_document_id)
        if notice.vault_document_id is not None
        else None
    )

    has_live_email = any(
        d.channel == NoticeChannel.EMAIL
        and not settings.USE_MOCK_NOTICES
        and bool(settings.RESEND_API_KEY)
        for d in pending
    )

    attachment_bytes: bytes | None = None
    signed_download_url: str | None = None
    attachment_error: str | None = None

    if doc is not None:
        configure_cloudinary()
        if has_live_email and doc.file_size_bytes <= MAX_EMAIL_ATTACHMENT_BYTES:
            try:
                raw = download_bytes_sync(
                    public_id=doc.cloudinary_public_id,
                    resource_type="raw",
                    delivery_type="authenticated",
                    timeout_seconds=60.0,
                )
                if len(raw) <= MAX_EMAIL_ATTACHMENT_BYTES:
                    attachment_bytes = raw
                else:
                    signed_download_url = generate_signed_url(
                        public_id=doc.cloudinary_public_id,
                        resource_type="raw",
                        delivery_type="authenticated",
                        ttl_seconds=NOTICE_LINK_TTL_SECONDS,
                        as_attachment=True,
                    )
            except Exception as exc:
                logger.exception(
                    f"Failed to download Vault PDF {doc.id} for notice {notice.id}"
                )
                attachment_error = str(exc)[:400]
        elif (
            has_live_email
            or any(d.channel in (NoticeChannel.SMS, NoticeChannel.WHATSAPP) for d in pending)
        ):
            try:
                signed_download_url = generate_signed_url(
                    public_id=doc.cloudinary_public_id,
                    resource_type="raw",
                    delivery_type="authenticated",
                    ttl_seconds=NOTICE_LINK_TTL_SECONDS,
                    as_attachment=True,
                )
            except Exception as exc:
                logger.warning(
                    f"Failed to sign Vault PDF URL for notice {notice.id}: {exc}"
                )

    now_utc = datetime.now(timezone.utc)
    updated = 0
    sent_count = 0
    demo_count = 0
    failed_count = 0
    transient_exc: TransientDispatchError | None = None

    for d in pending:
        if d.channel == NoticeChannel.EMAIL:
            if not settings.USE_MOCK_NOTICES and settings.RESEND_API_KEY:
                if attachment_error is not None:
                    d.status = NoticeDeliveryStatus.FAILED
                    d.error_message = f"Vault PDF download failed: {attachment_error}"[:500]
                    d.delivered_at = None
                    failed_count += 1
                    updated += 1
                    continue
                try:
                    import resend

                    resend.api_key = settings.RESEND_API_KEY
                    text_body, html_body = _build_notice_email_content(
                        notice=notice,
                        case=case,
                        doc=doc,
                        attachment_included=attachment_bytes is not None,
                        signed_download_url=signed_download_url,
                    )
                    params: dict = {
                        "from": f"{settings.RESEND_FROM_NAME} <{settings.RESEND_FROM_EMAIL}>",
                        "to": [d.recipient_address],
                        "subject": notice.subject_header,
                        "text": text_body,
                        "html": html_body,
                        "reply_to": settings.RESEND_REPLY_TO,
                    }
                    if attachment_bytes is not None and doc is not None:
                        params["attachments"] = [
                            {
                                "filename": doc.original_filename,
                                "content": list(attachment_bytes),
                            }
                        ]
                    res = resend.Emails.send(params)
                    msg_id = (
                        res.get("id")
                        if isinstance(res, dict)
                        else getattr(res, "id", None)
                    )
                    if not msg_id:
                        raise RuntimeError("Resend did not return a message id.")
                    d.provider_ref = str(msg_id)[:180]
                    d.status = NoticeDeliveryStatus.SENT
                    d.delivered_at = now_utc
                    d.error_message = None
                    sent_count += 1
                except Exception as exc:
                    if is_retryable_resend_error(exc):
                        transient_exc = TransientDispatchError(
                            str(exc)[:400],
                            retry_after_seconds=extract_retry_after_seconds(exc),
                        )
                        logger.warning(
                            f"Retryable Resend error for notice {notice.id} -> {d.recipient_address}: {exc}"
                        )
                        continue
                    logger.exception(
                        f"Resend dispatch failed for notice {notice.id} -> {d.recipient_address}"
                    )
                    d.status = NoticeDeliveryStatus.FAILED
                    d.error_message = str(exc)[:500]
                    d.delivered_at = None
                    failed_count += 1
            else:
                d.provider_ref = f"mock_email_{uuid.uuid4().hex[:12]}"
                d.status = NoticeDeliveryStatus.DEMO_DELIVERED
                d.delivered_at = now_utc
                d.error_message = None
                demo_count += 1
            updated += 1
            continue

        if d.channel == NoticeChannel.SMS:
            sms_res = send_sms_sync(
                phone=d.recipient_address,
                body=notice.body_preview,
                reference_id=str(notice.id),
                is_test=False,
            )
            d.provider_ref = sms_res.provider_ref[:180] if sms_res.provider_ref else None
            d.status = NoticeDeliveryStatus(sms_res.status)
            d.error_message = sms_res.error_message[:500] if sms_res.error_message else None
            d.delivered_at = now_utc if sms_res.status != "FAILED" else None
            if sms_res.status == "DEMO_DELIVERED":
                demo_count += 1
            elif sms_res.status == "SENT":
                sent_count += 1
            else:
                failed_count += 1
            updated += 1
            continue

        if d.channel == NoticeChannel.WHATSAPP:
            wa_res = send_whatsapp_sync(
                phone=d.recipient_address,
                body_fallback=notice.body_preview,
                document_url=signed_download_url,
                document_filename=doc.original_filename if doc else None,
                reference_id=str(notice.id),
                is_test=False,
            )
            d.provider_ref = wa_res.provider_ref[:180] if wa_res.provider_ref else None
            d.status = NoticeDeliveryStatus(wa_res.status)
            d.error_message = wa_res.error_message[:500] if wa_res.error_message else None
            d.delivered_at = now_utc if wa_res.status != "FAILED" else None
            if wa_res.status == "DEMO_DELIVERED":
                demo_count += 1
            elif wa_res.status == "SENT":
                sent_count += 1
            else:
                failed_count += 1
            updated += 1
            continue

    # Persist all succeeded/terminal deliveries before raising so retries never duplicate sends
    session.commit()
    if transient_exc is not None:
        raise transient_exc

    if failed_count > 0 and (sent_count + demo_count) > 0:
        overall = "partial"
    elif failed_count > 0:
        overall = "failed"
    else:
        overall = "completed"

    return {
        "status": overall,
        "notice_id": str(notice.id),
        "updated_deliveries": updated,
        "sent_count": sent_count,
        "demo_count": demo_count,
        "failed_count": failed_count,
        "attachment_included": attachment_bytes is not None,
    }


def _to_courier_summary(
    dispatch: CourierDispatch,
    vendor: CourierVendor | None = None,
) -> CourierDispatchSummary:
    return CourierDispatchSummary(
        id=dispatch.id,
        vendor_id=dispatch.vendor_id,
        vendor_code=vendor.vendor_code if vendor else None,
        vendor_name=(vendor.brand_name or vendor.legal_entity_name) if vendor else None,
        provider_type=dispatch.provider_type,
        service_mode=dispatch.service_mode,
        reference_number=dispatch.reference_number,
        awb_number=dispatch.awb_number,
        status=dispatch.status,
        attempt_count=dispatch.attempt_count,
        ndr_reason_code=dispatch.ndr_reason_code,
        pod_vault_doc_id=dispatch.pod_vault_doc_id,
        dispatched_at=dispatch.dispatched_at,
        delivered_at=dispatch.delivered_at,
    )


def _to_notice_response(
    notice: Notice,
    deliveries: list[NoticeDelivery],
    courier_dispatch: CourierDispatchSummary | None = None,
) -> NoticeResponse:
    return NoticeResponse(
        id=notice.id,
        case_id=notice.case_id,
        stage_no=notice.stage_no,
        template_code=notice.template_code,
        subject_header=notice.subject_header,
        body_preview=notice.body_preview,
        channels=list(notice.channels or []),
        vault_document_id=notice.vault_document_id,
        external_post_ref=notice.external_post_ref,
        created_at=notice.created_at,
        deliveries=[
            NoticeDeliveryResponse.model_validate(d) for d in deliveries
        ],
        courier_dispatch=courier_dispatch,
    )