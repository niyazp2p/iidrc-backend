import csv
import io
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.cloudinary_storage import (
    delete_asset_sync,
    generate_signed_url,
    upload_bytes_async,
)
from app.core.config import settings
from app.core.exceptions import (
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.rbac import AuthenticatedPrincipal
from app.core.time_utils import utcnow
from app.modules.cases.models import Case
from app.modules.notices.models import (
    Notice,
    NoticeChannel,
    NoticeDelivery,
    NoticeDeliveryStatus,
)
from app.modules.notices.service import enqueue_notice_dispatch
from app.modules.vault.models import CaseDocument, DocumentVisibility
from app.modules.vendors.dispatch_schemas import (
    BulkTrackingRowError,
    BulkTrackingUploadResponse,
    CourierDispatchDetailResponse,
    CourierDispatchItem,
    CourierDispatchListResponse,
    NoticePdfDownloadResponse,
    PodUploadResponse,
    TrackingEventItem,
    TrackingUpdateRequest,
)
from app.modules.vendors.models import (
    CourierDispatch,
    CourierDispatchStatus,
    CourierTrackingEvent,
    CourierVendor,
)

MAX_POD_FILE_MB = 20
_ALLOWED_POD_EXTS = {".pdf", ".jpg", ".jpeg", ".png"}
_BORROWER_SYNC_STATUSES = {
    CourierDispatchStatus.IN_TRANSIT.value,
    CourierDispatchStatus.OUT_FOR_DELIVERY.value,
    CourierDispatchStatus.DELIVERED.value,
    CourierDispatchStatus.REFUSED.value,
    CourierDispatchStatus.DOOR_LOCKED.value,
    CourierDispatchStatus.RTO_INITIATED.value,
}
_TERMINAL_PURGE_STATUSES = {
    CourierDispatchStatus.DELIVERED.value,
    CourierDispatchStatus.RTO_DELIVERED.value,
}
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: object) -> str:
    if value is None:
        return ""
    text_val = str(value).replace("\r\n", " ").replace("\n", " ")
    if text_val.startswith(_FORMULA_PREFIXES):
        return "'" + text_val
    return text_val


def _is_purged(dispatch: CourierDispatch, now: datetime) -> bool:
    if dispatch.purged_at is not None:
        return True
    if dispatch.purge_due_at is not None and now > dispatch.purge_due_at:
        return True
    return False


def _to_dispatch_item(
    dispatch: CourierDispatch,
    vendor: CourierVendor | None = None,
    *,
    mask_if_purged: bool = True,
    now: datetime | None = None,
) -> CourierDispatchItem:
    ts = now or utcnow()
    purged = _is_purged(dispatch, ts)
    if mask_if_purged and purged:
        phone = None
        address = {"masked": True, "reason": "Retention window expired"}
    else:
        phone = dispatch.recipient_phone_snapshot
        address = dict(dispatch.recipient_address_snapshot or {})

    return CourierDispatchItem(
        id=dispatch.id,
        notice_id=dispatch.notice_id,
        case_id=dispatch.case_id,
        stage_no=dispatch.stage_no,
        vendor_id=dispatch.vendor_id,
        vendor_code=vendor.vendor_code if vendor else None,
        vendor_name=(vendor.brand_name or vendor.legal_entity_name) if vendor else None,
        provider_type=dispatch.provider_type,
        service_mode=dispatch.service_mode,
        reference_number=dispatch.reference_number,
        loan_id_snapshot=dispatch.loan_id_snapshot,
        awb_number=dispatch.awb_number,
        notice_doc_id=dispatch.notice_doc_id,
        has_notice_pdf=dispatch.notice_doc_id is not None and not purged,
        recipient_name_snapshot=dispatch.recipient_name_snapshot,
        recipient_phone_snapshot=phone,
        recipient_address_snapshot=address,
        is_data_purged=purged,
        status=dispatch.status,
        attempt_count=dispatch.attempt_count,
        ndr_reason_code=dispatch.ndr_reason_code,
        pod_vault_doc_id=dispatch.pod_vault_doc_id,
        pod_metadata=dispatch.pod_metadata,
        dispatched_at=dispatch.dispatched_at,
        delivered_at=dispatch.delivered_at,
        purge_due_at=dispatch.purge_due_at,
        created_at=dispatch.created_at,
        updated_at=dispatch.updated_at,
    )


async def _get_vendor_dispatch_or_404(
    db: AsyncSession,
    *,
    dispatch_id: uuid.UUID,
    vendor_id: uuid.UUID,
) -> CourierDispatch:
    dispatch = (
        await db.execute(
            select(CourierDispatch).where(
                CourierDispatch.id == dispatch_id,
                CourierDispatch.vendor_id == vendor_id,
            )
        )
    ).scalar_one_or_none()
    if dispatch is None:
        raise NotFoundError("Courier dispatch not found.", code="DISPATCH_NOT_FOUND")
    return dispatch


async def _sync_courier_notice_delivery(
    db: AsyncSession,
    dispatch: CourierDispatch,
    *,
    now: datetime,
) -> None:
    delivery = (
        await db.execute(
            select(NoticeDelivery).where(
                NoticeDelivery.notice_id == dispatch.notice_id,
                NoticeDelivery.channel == NoticeChannel.COURIER,
            )
        )
    ).scalar_one_or_none()
    if delivery is None:
        return

    if dispatch.awb_number:
        delivery.provider_ref = dispatch.awb_number

    st = dispatch.status
    if st in (
        CourierDispatchStatus.MANIFESTED.value,
        CourierDispatchStatus.IN_TRANSIT.value,
        CourierDispatchStatus.OUT_FOR_DELIVERY.value,
    ):
        delivery.status = NoticeDeliveryStatus.SENT
    elif st == CourierDispatchStatus.DELIVERED.value:
        delivery.status = NoticeDeliveryStatus.DELIVERED
        delivery.delivered_at = dispatch.delivered_at or now
        delivery.error_message = None
    elif st in (
        CourierDispatchStatus.REFUSED.value,
        CourierDispatchStatus.RTO_DELIVERED.value,
    ):
        delivery.status = NoticeDeliveryStatus.FAILED
        delivery.error_message = dispatch.ndr_reason_code or st


async def _prepare_borrower_sync_notice(
    db: AsyncSession,
    *,
    dispatch: CourierDispatch,
    actor_id: uuid.UUID,
) -> tuple[uuid.UUID, list[str]] | None:
    """Stages a lightweight digital tracking update notice from the original notice's recipients."""
    if dispatch.status not in _BORROWER_SYNC_STATUSES:
        return None

    orig_deliveries = (
        (
            await db.execute(
                select(NoticeDelivery).where(
                    NoticeDelivery.notice_id == dispatch.notice_id,
                    NoticeDelivery.channel != NoticeChannel.COURIER,
                )
            )
        )
        .scalars()
        .all()
    )
    if not orig_deliveries:
        return None

    channels = list(dict.fromkeys(d.channel for d in orig_deliveries))
    pairs = list(dict.fromkeys((d.channel, d.recipient_address) for d in orig_deliveries))
    if not pairs:
        return None

    status_label = dispatch.status.replace("_", " ").title()
    awb_part = f" (AWB: {dispatch.awb_number})" if dispatch.awb_number else ""
    ndr_part = f" — Reason: {dispatch.ndr_reason_code}" if dispatch.ndr_reason_code else ""
    subject = f"IIDRC Notice Update [{dispatch.reference_number}]: {status_label}"
    body = (
        f"Your physical legal notice for Case {dispatch.reference_number}{awb_part} "
        f"is now marked as {status_label}{ndr_part}."
    )

    sync_notice = Notice(
        case_id=dispatch.case_id,
        stage_no=dispatch.stage_no,
        template_code="COURIER_TRACKING_UPDATE",
        subject_header=subject[:255],
        body_preview=body,
        channels=[c.value for c in channels],
        external_post_ref=dispatch.awb_number,
        sent_by_id=actor_id,
    )
    db.add(sync_notice)
    await db.flush()

    for ch, addr in pairs:
        db.add(
            NoticeDelivery(
                notice_id=sync_notice.id,
                channel=ch,
                recipient_address=addr,
                status=NoticeDeliveryStatus.QUEUED,
            )
        )
    return sync_notice.id, [c.value for c in channels]


# ---------------------------------------------------------------------------
# Vendor Portal Operations (/vendor/me/*)
# ---------------------------------------------------------------------------


async def list_vendor_dispatches(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    status_filter: CourierDispatchStatus | None = None,
    search: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> CourierDispatchListResponse:
    filters = [CourierDispatch.vendor_id == vendor_id]
    if status_filter is not None:
        filters.append(CourierDispatch.status == status_filter.value)
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                CourierDispatch.reference_number.ilike(pattern),
                CourierDispatch.awb_number.ilike(pattern),
                CourierDispatch.loan_id_snapshot.ilike(pattern),
                CourierDispatch.recipient_name_snapshot.ilike(pattern),
            )
        )

    total = int(
        (await db.execute(select(func.count(CourierDispatch.id)).where(*filters))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(CourierDispatch)
                .where(*filters)
                .order_by(CourierDispatch.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    vendor = await db.get(CourierVendor, vendor_id)
    now = utcnow()
    items = [_to_dispatch_item(r, vendor, mask_if_purged=True, now=now) for r in rows]
    return CourierDispatchListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_vendor_dispatch_detail(
    db: AsyncSession,
    *,
    dispatch_id: uuid.UUID,
    vendor_id: uuid.UUID,
) -> CourierDispatchDetailResponse:
    dispatch = await _get_vendor_dispatch_or_404(
        db, dispatch_id=dispatch_id, vendor_id=vendor_id
    )
    vendor = await db.get(CourierVendor, vendor_id)
    events = (
        (
            await db.execute(
                select(CourierTrackingEvent)
                .where(CourierTrackingEvent.dispatch_id == dispatch.id)
                .order_by(CourierTrackingEvent.occurred_at.asc())
            )
        )
        .scalars()
        .all()
    )
    base = _to_dispatch_item(dispatch, vendor, mask_if_purged=True)
    return CourierDispatchDetailResponse(
        **base.model_dump(),
        tracking_events=[TrackingEventItem.model_validate(e) for e in events],
    )


async def get_vendor_notice_pdf_download(
    db: AsyncSession,
    *,
    dispatch_id: uuid.UUID,
    vendor_id: uuid.UUID,
) -> NoticePdfDownloadResponse:
    dispatch = await _get_vendor_dispatch_or_404(
        db, dispatch_id=dispatch_id, vendor_id=vendor_id
    )
    if _is_purged(dispatch, utcnow()):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Data retention window has expired. This notice PDF is no longer accessible.",
        )
    if dispatch.notice_doc_id is None:
        raise NotFoundError(
            "No notice PDF is attached to this dispatch.",
            code="NOTICE_PDF_NOT_ATTACHED",
        )
    doc = await db.get(CaseDocument, dispatch.notice_doc_id)
    if doc is None:
        raise NotFoundError("Notice PDF record not found in Vault.", code="VAULT_DOC_NOT_FOUND")

    ttl = getattr(settings, "CLOUDINARY_SIGNED_URL_TTL_SECONDS", 300)
    signed_url = generate_signed_url(
        public_id=doc.cloudinary_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        ttl_seconds=ttl,
        as_attachment=True,
    )
    return NoticePdfDownloadResponse(
        dispatch_id=dispatch.id,
        reference_number=dispatch.reference_number,
        original_filename=doc.original_filename,
        sha256_hash=doc.sha256_hash,
        signed_url=signed_url,
        expires_in_seconds=ttl,
    )


async def export_vendor_manifest_csv(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    status_filter: CourierDispatchStatus | None = None,
) -> bytes:
    filters = [CourierDispatch.vendor_id == vendor_id]
    if status_filter is not None:
        filters.append(CourierDispatch.status == status_filter.value)

    rows = (
        (
            await db.execute(
                select(CourierDispatch)
                .where(*filters)
                .order_by(CourierDispatch.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    now = utcnow()
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(
        [
            "reference_number",
            "loan_id",
            "stage_no",
            "service_mode",
            "status",
            "awb_number",
            "recipient_name",
            "recipient_phone",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "pincode",
            "assigned_at_utc",
        ]
    )
    for d in rows:
        purged = _is_purged(d, now)
        addr = {} if purged else (d.recipient_address_snapshot or {})
        writer.writerow(
            [
                _csv_safe(d.reference_number),
                _csv_safe(d.loan_id_snapshot),
                _csv_safe(d.stage_no),
                _csv_safe(d.service_mode),
                _csv_safe(d.status),
                _csv_safe(d.awb_number),
                _csv_safe(d.recipient_name_snapshot),
                _csv_safe("" if purged else d.recipient_phone_snapshot),
                _csv_safe("[PURGED]" if purged else addr.get("line1", "")),
                _csv_safe("" if purged else addr.get("line2", "")),
                _csv_safe("" if purged else addr.get("city", "")),
                _csv_safe("" if purged else addr.get("state", "")),
                _csv_safe("" if purged else addr.get("pincode", "")),
                _csv_safe(d.created_at.isoformat() if d.created_at else ""),
            ]
        )
    return buf.getvalue().encode("utf-8")


async def update_vendor_dispatch_tracking(
    db: AsyncSession,
    *,
    dispatch_id: uuid.UUID,
    payload: TrackingUpdateRequest,
    actor: AuthenticatedPrincipal,
) -> CourierDispatchDetailResponse:
    assert actor.vendor_id is not None
    dispatch = await _get_vendor_dispatch_or_404(
        db, dispatch_id=dispatch_id, vendor_id=actor.vendor_id
    )
    now = utcnow()
    new_status = payload.status.value
    prev_status = dispatch.status

    if payload.awb_number:
        dispatch.awb_number = payload.awb_number
    if payload.ndr_reason_code is not None:
        dispatch.ndr_reason_code = payload.ndr_reason_code
    if payload.attempt_count is not None:
        dispatch.attempt_count = payload.attempt_count
    elif new_status in (
        CourierDispatchStatus.OUT_FOR_DELIVERY.value,
        CourierDispatchStatus.REFUSED.value,
        CourierDispatchStatus.DOOR_LOCKED.value,
    ):
        dispatch.attempt_count = int(dispatch.attempt_count or 0) + 1

    dispatch.status = new_status
    if new_status in (
        CourierDispatchStatus.MANIFESTED.value,
        CourierDispatchStatus.IN_TRANSIT.value,
    ) and dispatch.dispatched_at is None:
        dispatch.dispatched_at = payload.occurred_at or now

    if new_status == CourierDispatchStatus.DELIVERED.value and dispatch.delivered_at is None:
        dispatch.delivered_at = payload.occurred_at or now

    if new_status in _TERMINAL_PURGE_STATUSES and dispatch.purge_due_at is None:
        vendor = await db.get(CourierVendor, actor.vendor_id)
        retention_days = int(vendor.data_retention_days if vendor else 30)
        dispatch.purge_due_at = (dispatch.delivered_at or now) + timedelta(days=retention_days)

    gps_coords = None
    if payload.gps_lat is not None and payload.gps_lng is not None:
        gps_coords = {"lat": payload.gps_lat, "lng": payload.gps_lng}

    db.add(
        CourierTrackingEvent(
            dispatch_id=dispatch.id,
            status=new_status,
            location=payload.location,
            remarks=payload.remarks,
            ndr_reason_code=payload.ndr_reason_code,
            gps_coords=gps_coords,
            recorded_by_id=actor.user_id,
            occurred_at=payload.occurred_at or now,
        )
    )
    await _sync_courier_notice_delivery(db, dispatch, now=now)

    sync_payload = None
    if new_status != prev_status:
        sync_payload = await _prepare_borrower_sync_notice(
            db, dispatch=dispatch, actor_id=actor.user_id
        )

    await db.commit()

    if sync_payload is not None:
        enqueue_notice_dispatch(sync_payload[0], sync_payload[1])

    return await get_vendor_dispatch_detail(
        db, dispatch_id=dispatch.id, vendor_id=actor.vendor_id
    )


async def upload_vendor_pod(
    db: AsyncSession,
    *,
    dispatch_id: uuid.UUID,
    file: UploadFile,
    receiver_name: str,
    relationship: str | None,
    receiver_mobile: str | None,
    gps_lat: float | None,
    gps_lng: float | None,
    remarks: str | None,
    actor: AuthenticatedPrincipal,
) -> PodUploadResponse:
    assert actor.vendor_id is not None
    dispatch = await _get_vendor_dispatch_or_404(
        db, dispatch_id=dispatch_id, vendor_id=actor.vendor_id
    )
    clean_receiver = receiver_name.strip()
    if len(clean_receiver) < 2:
        raise ValidationDomainError(
            "Receiver name is required for court-admissible POD.",
            code="RECEIVER_NAME_REQUIRED",
        )

    filename = file.filename or f"{dispatch.reference_number}_POD.pdf"
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if ext not in _ALLOWED_POD_EXTS:
        raise ValidationDomainError(
            f"Unsupported POD file type '{ext}'. Allowed: {', '.join(sorted(_ALLOWED_POD_EXTS))}",
            code="INVALID_FILE_TYPE",
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise ValidationDomainError("Uploaded POD file is empty.", code="EMPTY_FILE")

    case = await db.get(Case, dispatch.case_id)
    case_folder_key = str(getattr(case, "case_no", None) or dispatch.case_id)
    folder = f"{settings.CLOUDINARY_ROOT_FOLDER}/cases/{case_folder_key}/stage_{dispatch.stage_no:02d}"

    uploaded = await upload_bytes_async(
        data=raw_bytes,
        filename=filename,
        folder=folder,
        delivery_type="authenticated",
        force_raw=True,
        max_mb=MAX_POD_FILE_MB,
    )

    now = utcnow()
    doc_type = "SEC_21_POD" if dispatch.stage_no == 2 else f"STAGE_{dispatch.stage_no:02d}_POD"

    existing_versions = int(
        (
            await db.execute(
                select(func.count(CaseDocument.id)).where(
                    CaseDocument.case_id == dispatch.case_id,
                    CaseDocument.stage_no == dispatch.stage_no,
                    CaseDocument.doc_type == doc_type,
                )
            )
        ).scalar_one()
        or 0
    )

    vault_doc = CaseDocument(
        case_id=dispatch.case_id,
        stage_no=dispatch.stage_no,
        doc_type=doc_type,
        visibility=DocumentVisibility.SHARED_WITH_PARTIES,
        version_no=existing_versions + 1,
        original_filename=uploaded.original_filename,
        mime_type=file.content_type or "application/pdf",
        file_size_bytes=uploaded.bytes_size,
        cloudinary_public_id=uploaded.public_id,
        secure_url=uploaded.secure_url,
        sha256_hash=uploaded.sha256_hash,
        uploaded_by_id=actor.user_id,
        is_locked=False,
    )
    db.add(vault_doc)
    await db.flush()

    gps_coords = {"lat": gps_lat, "lng": gps_lng} if (gps_lat is not None and gps_lng is not None) else None
    pod_metadata = {
        "receiver_name": clean_receiver,
        "relationship": relationship.strip() if relationship and relationship.strip() else None,
        "mobile": receiver_mobile.strip() if receiver_mobile and receiver_mobile.strip() else None,
        "gps_lat": gps_lat,
        "gps_lng": gps_lng,
        "captured_at": now.isoformat(),
    }

    vendor = await db.get(CourierVendor, actor.vendor_id)
    retention_days = int(vendor.data_retention_days if vendor else 30)

    dispatch.pod_vault_doc_id = vault_doc.id
    dispatch.pod_metadata = pod_metadata
    dispatch.status = CourierDispatchStatus.DELIVERED.value
    dispatch.delivered_at = dispatch.delivered_at or now
    dispatch.purge_due_at = dispatch.delivered_at + timedelta(days=retention_days)

    db.add(
        CourierTrackingEvent(
            dispatch_id=dispatch.id,
            status=CourierDispatchStatus.DELIVERED.value,
            remarks=remarks.strip() if remarks and remarks.strip() else f"POD uploaded (received by {clean_receiver}).",
            gps_coords=gps_coords,
            recorded_by_id=actor.user_id,
            occurred_at=now,
        )
    )
    await _sync_courier_notice_delivery(db, dispatch, now=now)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="courier_dispatch",
            entity_id=str(dispatch.id),
            action="COURIER_POD_VAULTED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "case_id": str(dispatch.case_id),
                "stage_no": dispatch.stage_no,
                "reference_number": dispatch.reference_number,
                "vault_doc_id": str(vault_doc.id),
                "doc_type": doc_type,
                "sha256_hash": vault_doc.sha256_hash,
            },
            ip_address=actor.ip_address,
        ),
    )

    sync_payload = await _prepare_borrower_sync_notice(
        db, dispatch=dispatch, actor_id=actor.user_id
    )

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        delete_asset_sync(uploaded.public_id, resource_type="raw", delivery_type="authenticated")
        raise

    if sync_payload is not None:
        enqueue_notice_dispatch(sync_payload[0], sync_payload[1])

    return PodUploadResponse(
        dispatch_id=dispatch.id,
        reference_number=dispatch.reference_number,
        status=dispatch.status,
        pod_vault_doc_id=vault_doc.id,
        doc_type=doc_type,
        stage_no=dispatch.stage_no,
        sha256_hash=vault_doc.sha256_hash,
        purge_due_at=dispatch.purge_due_at,
        message=f"POD uploaded and vaulted as {doc_type} in Stage {dispatch.stage_no:02d}.",
    )


async def process_bulk_tracking_csv(
    db: AsyncSession,
    *,
    file: UploadFile,
    actor: AuthenticatedPrincipal,
) -> BulkTrackingUploadResponse:
    assert actor.vendor_id is not None
    raw = await file.read()
    if not raw:
        raise ValidationDomainError("Uploaded CSV is empty.", code="EMPTY_FILE")
    try:
        text_data = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationDomainError("CSV must be UTF-8 encoded.", code="INVALID_ENCODING") from exc

    reader = csv.DictReader(io.StringIO(text_data))
    if not reader.fieldnames:
        raise ValidationDomainError("CSV has no header row.", code="MISSING_HEADERS")

    required_cols = {"reference_number", "status"}
    headers = {h.strip().lower() for h in reader.fieldnames if h}
    if not required_cols.issubset(headers):
        raise ValidationDomainError(
            f"CSV must include columns: {', '.join(sorted(required_cols))}.",
            code="MISSING_HEADERS",
        )

    rows = list(reader)
    updated_count = 0
    errors: list[BulkTrackingRowError] = []

    for idx, row in enumerate(rows, start=2):
        norm = {(k.strip().lower() if k else ""): (v.strip() if v else "") for k, v in row.items()}
        ref = norm.get("reference_number", "")
        raw_status = norm.get("status", "").upper().replace(" ", "_")
        if not ref:
            errors.append(BulkTrackingRowError(row_number=idx, error="Missing reference_number."))
            continue
        try:
            target_status = CourierDispatchStatus(raw_status)
        except ValueError:
            errors.append(
                BulkTrackingRowError(
                    row_number=idx,
                    reference_number=ref,
                    error=f"Invalid status '{raw_status}'.",
                )
            )
            continue

        dispatch = (
            await db.execute(
                select(CourierDispatch)
                .where(
                    CourierDispatch.vendor_id == actor.vendor_id,
                    CourierDispatch.reference_number == ref,
                )
                .order_by(CourierDispatch.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if dispatch is None:
            errors.append(
                BulkTrackingRowError(
                    row_number=idx,
                    reference_number=ref,
                    error="No dispatch found for this reference_number under your vendor.",
                )
            )
            continue

        payload = TrackingUpdateRequest(
            status=target_status,
            awb_number=norm.get("awb_number") or None,
            location=norm.get("location") or None,
            remarks=norm.get("remarks") or None,
            ndr_reason_code=norm.get("ndr_reason_code") or None,
        )
        try:
            await update_vendor_dispatch_tracking(
                db, dispatch_id=dispatch.id, payload=payload, actor=actor
            )
            updated_count += 1
        except Exception as exc:
            await db.rollback()
            errors.append(
                BulkTrackingRowError(row_number=idx, reference_number=ref, error=str(exc))
            )

    return BulkTrackingUploadResponse(
        total_rows=len(rows),
        updated_count=updated_count,
        failed_count=len(errors),
        errors=errors,
    )


# ---------------------------------------------------------------------------
# Case-Level Inspection & Tracking Log Export (Staff / Parties)
# ---------------------------------------------------------------------------


async def list_case_courier_dispatches(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> list[CourierDispatchDetailResponse]:
    if principal.is_courier_vendor:
        raise ForbiddenError("Courier vendors must use /vendor/me/dispatches.")

    rows = (
        await db.execute(
            select(CourierDispatch, CourierVendor)
            .outerjoin(CourierVendor, CourierVendor.id == CourierDispatch.vendor_id)
            .where(CourierDispatch.case_id == case_id)
            .order_by(CourierDispatch.created_at.desc())
        )
    ).all()
    if not rows:
        return []

    dispatch_ids = [d.id for d, _ in rows]
    events = (
        (
            await db.execute(
                select(CourierTrackingEvent)
                .where(CourierTrackingEvent.dispatch_id.in_(dispatch_ids))
                .order_by(CourierTrackingEvent.occurred_at.asc())
            )
        )
        .scalars()
        .all()
    )
    events_by_dispatch: dict[uuid.UUID, list[TrackingEventItem]] = {did: [] for did in dispatch_ids}
    for e in events:
        events_by_dispatch[e.dispatch_id].append(TrackingEventItem.model_validate(e))

    result: list[CourierDispatchDetailResponse] = []
    for disp, vend in rows:
        base = _to_dispatch_item(disp, vend, mask_if_purged=False)
        result.append(
            CourierDispatchDetailResponse(
                **base.model_dump(),
                tracking_events=events_by_dispatch[disp.id],
            )
        )
    return result


async def export_dispatch_tracking_log_csv(
    db: AsyncSession,
    *,
    dispatch_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> tuple[str, bytes]:
    dispatch = await db.get(CourierDispatch, dispatch_id)
    if dispatch is None:
        raise NotFoundError("Courier dispatch not found.", code="DISPATCH_NOT_FOUND")
    if principal.is_courier_vendor and dispatch.vendor_id != principal.vendor_id:
        raise NotFoundError("Courier dispatch not found.", code="DISPATCH_NOT_FOUND")

    vendor = await db.get(CourierVendor, dispatch.vendor_id) if dispatch.vendor_id else None
    events = (
        (
            await db.execute(
                select(CourierTrackingEvent)
                .where(CourierTrackingEvent.dispatch_id == dispatch.id)
                .order_by(CourierTrackingEvent.occurred_at.asc())
            )
        )
        .scalars()
        .all()
    )
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(
        [
            "reference_number",
            "awb_number",
            "vendor_code",
            "service_mode",
            "status",
            "location",
            "ndr_reason_code",
            "remarks",
            "gps_lat",
            "gps_lng",
            "occurred_at_utc",
        ]
    )
    for e in events:
        gps = e.gps_coords or {}
        writer.writerow(
            [
                _csv_safe(dispatch.reference_number),
                _csv_safe(dispatch.awb_number),
                _csv_safe(vendor.vendor_code if vendor else ""),
                _csv_safe(dispatch.service_mode),
                _csv_safe(e.status),
                _csv_safe(e.location),
                _csv_safe(e.ndr_reason_code),
                _csv_safe(e.remarks),
                _csv_safe(gps.get("lat", "")),
                _csv_safe(gps.get("lng", "")),
                _csv_safe(e.occurred_at.isoformat() if e.occurred_at else ""),
            ]
        )
    filename = f"tracking_log_{dispatch.reference_number}.csv"
    return filename, buf.getvalue().encode("utf-8")