import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.config import settings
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
) -> NoticeResponse:
    unique_channels = list(dict.fromkeys(channels))
    clean_channels = [c.value for c in unique_channels]
    digital_channels = [c for c in unique_channels if c != NoticeChannel.COURIER]
    clean_recipients = list(dict.fromkeys(r.strip() for r in recipients if r and r.strip()))

    if digital_channels and not clean_recipients:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one non-empty recipient is required for digital channels.",
        )

    case = await db.get(Case, case_id)
    if case is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found.")

    vendor: CourierVendor | None = None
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
        if courier.notice_doc_id is not None:
            doc = await db.get(CaseDocument, courier.notice_doc_id)
            if doc is None or doc.case_id != case.id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="notice_doc_id must belong to the target case in the Case Vault.",
                )

    notice = Notice(
        case_id=case_id,
        stage_no=stage_no,
        template_code=template_code.strip().upper(),
        subject_header=subject_header.strip(),
        body_preview=body_preview.strip(),
        channels=clean_channels,
        external_post_ref=external_post_ref.strip() if external_post_ref else None,
        sent_by_id=actor.user_id,
    )
    db.add(notice)
    await db.flush()

    deliveries: list[NoticeDelivery] = []
    for ch in digital_channels:
        for addr in clean_recipients:
            delivery = NoticeDelivery(
                notice_id=notice.id,
                channel=ch,
                recipient_address=addr,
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
            notice_doc_id=courier.notice_doc_id,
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
                "channels": clean_channels,
                "recipient_count": len(clean_recipients),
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


def enqueue_notice_dispatch(notice_id: uuid.UUID, channels: list[str]) -> None:
    digital = [c for c in channels if c != NoticeChannel.COURIER.value]
    if not digital:
        return
    try:
        celery_app.send_task(
            "notices.dispatch_multi_channel",
            kwargs={"notice_id": str(notice_id), "channels": digital},
            queue=QueueName.EMAILS.value,
        )
    except Exception:
        pass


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
    """Worker bridge: dispatches digital channels only; physical COURIER is tracked by the vendor."""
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
    now_utc = datetime.now(timezone.utc)
    updated = 0

    for d in deliveries:
        if d.channel == NoticeChannel.COURIER:
            continue
        if d.status in (NoticeDeliveryStatus.DELIVERED, NoticeDeliveryStatus.DEMO_DELIVERED):
            continue
        if d.channel == NoticeChannel.EMAIL and not settings.USE_MOCK_NOTICES and settings.RESEND_API_KEY:
            d.provider_ref = f"resend_{uuid.uuid4().hex[:12]}"
            d.status = NoticeDeliveryStatus.SENT
        else:
            d.provider_ref = f"mock_{d.channel.value.lower()}_{uuid.uuid4().hex[:12]}"
            d.status = NoticeDeliveryStatus.DEMO_DELIVERED
        d.delivered_at = now_utc
        d.error_message = None
        updated += 1

    session.commit()
    return {
        "status": "completed",
        "notice_id": str(notice.id),
        "updated_deliveries": updated,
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
        external_post_ref=notice.external_post_ref,
        created_at=notice.created_at,
        deliveries=[
            NoticeDeliveryResponse.model_validate(d) for d in deliveries
        ],
        courier_dispatch=courier_dispatch,
    )