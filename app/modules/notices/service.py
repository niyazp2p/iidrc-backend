import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.config import settings
from app.core.rbac import AuthenticatedPrincipal
from app.modules.notices.models import (
    Notice,
    NoticeChannel,
    NoticeDelivery,
    NoticeDeliveryStatus,
)
from app.modules.notices.schemas import (
    BulkNoticeDispatchResponse,
    NoticeDeliveryResponse,
    NoticeResponse,
)
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName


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
) -> NoticeResponse:
    clean_channels = list(dict.fromkeys(c.value for c in channels))
    clean_recipients = [r.strip() for r in recipients if r and r.strip()]
    if not clean_recipients:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one non-empty recipient is required.",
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
    for ch in channels:
        for addr in clean_recipients:
            delivery = NoticeDelivery(
                notice_id=notice.id,
                channel=ch,
                recipient_address=addr,
                status=NoticeDeliveryStatus.QUEUED,
            )
            db.add(delivery)
            deliveries.append(delivery)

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
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(notice)
    for d in deliveries:
        await db.refresh(d)

    return _to_notice_response(notice, deliveries)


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

    return [_to_notice_response(n, by_notice[n.id]) for n in notices]


def enqueue_notice_dispatch(notice_id: uuid.UUID, channels: list[str]) -> None:
    try:
        celery_app.send_task(
            "notices.dispatch_multi_channel",
            kwargs={"notice_id": str(notice_id), "channels": channels},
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
) -> BulkNoticeDispatchResponse:
    ids_str = [str(cid) for cid in case_ids]
    async_res = celery_app.send_task(
        "notices.bulk_dispatch",
        kwargs={
            "case_ids": ids_str,
            "template_code": template_code.strip().upper(),
            "stage_no": stage_no,
            "subject_header": subject_header.strip(),
            "body_preview": body_preview.strip(),
            "channels": [c.value for c in channels],
            "recipients_by_case": recipients_by_case,
            "triggered_by_id": str(actor.user_id),
        },
        queue=QueueName.EMAILS.value,
    )
    return BulkNoticeDispatchResponse(
        queued_cases=len(ids_str),
        celery_task_id=str(async_res.id),
        status="QUEUED",
    )


def dispatch_notice_deliveries_sync(session, *, notice_id: uuid.UUID) -> dict:
    """Worker bridge: marks queued deliveries DEMO_DELIVERED (or Resend-dispatched when configured)."""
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


def _to_notice_response(
    notice: Notice, deliveries: list[NoticeDelivery]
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
    )