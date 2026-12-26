import secrets
import string
import uuid
from datetime import datetime

from fastapi import UploadFile
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cloudinary_storage import (
    delete_asset_sync,
    generate_signed_url,
    upload_bytes_async,
)
from app.core.config import settings
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.id_generator import next_staff_code, next_vendor_code
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.security import get_password_hash
from app.core.time_utils import utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import (
    is_debug_delivery_enabled,
    revoke_all_user_refresh_tokens,
    validate_new_password_or_raise,
)
from app.modules.vendors.emails import enqueue_vendor_welcome_email
from app.modules.vendors.models import (
    CourierDispatch,
    CourierDispatchStatus,
    CourierVendor,
    VendorDocument,
    VendorDocumentType,
    VendorStatus,
)
from app.modules.vendors.schemas import (
    MANDATORY_VENDOR_DOC_TYPES,
    VendorCreateRequest,
    VendorDetailResponse,
    VendorDocumentDownloadResponse,
    VendorDocumentItem,
    VendorListItem,
    VendorListResponse,
    VendorStatusUpdateRequest,
    VendorStatusUpdateResponse,
    VendorUpdateRequest,
    VendorUserBrief,
    VendorUserCreateRequest,
    VendorUserCreateResponse,
)

MAX_VENDOR_DOC_MB = 20
_ALLOWED_VENDOR_DOC_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".docx"}
_ACTIVE_DISPATCH_STATUSES = (
    CourierDispatchStatus.ASSIGNED.value,
    CourierDispatchStatus.MANIFESTED.value,
    CourierDispatchStatus.IN_TRANSIT.value,
    CourierDispatchStatus.OUT_FOR_DELIVERY.value,
)


def _generate_temp_password() -> str:
    """Generates a compliant 14-char temporary password (upper, lower, digit, symbol)."""
    rng = secrets.SystemRandom()
    chars = [
        rng.choice(string.ascii_uppercase),
        rng.choice(string.ascii_uppercase),
        rng.choice(string.ascii_lowercase),
        rng.choice(string.ascii_lowercase),
        rng.choice(string.digits),
        rng.choice(string.digits),
        rng.choice("@#$%&*!?"),
        rng.choice("@#$%&*!?"),
    ]
    pool = string.ascii_letters + string.digits + "@#$%&*!?"
    chars.extend(rng.choice(pool) for _ in range(6))
    rng.shuffle(chars)
    return "".join(chars)


def _compute_missing_activation_requirements(
    vendor: CourierVendor,
    uploaded_doc_types: set[str],
) -> list[str]:
    missing: list[str] = []
    if not vendor.verified_evidentiary_validity:
        missing.append("Verify Evidentiary Validity (POD format / India Post fallback).")
    if not vendor.verified_case_id_binding:
        missing.append("Verify Case ID <-> AWB reference_number binding.")
    if not vendor.verified_nda_data_purge:
        missing.append("Verify strict NDA & automated data purge SLA.")
    if not vendor.declaration_accepted:
        missing.append("Accept Section 8 declaration & confidentiality sign-off.")
    if not vendor.supports_case_id_binding:
        missing.append("Vendor must support Case ID binding to be activated.")

    for doc_type in MANDATORY_VENDOR_DOC_TYPES:
        if doc_type.value not in uploaded_doc_types:
            missing.append(f"Upload mandatory document: {doc_type.value}.")
    if vendor.iso_soc_certified and VendorDocumentType.ISO_SOC_CERT.value not in uploaded_doc_types:
        missing.append("Upload ISO_SOC_CERT certificate (marked ISO/SOC certified).")
    return missing


def _doc_to_item(doc: VendorDocument) -> VendorDocumentItem:
    return VendorDocumentItem(
        id=doc.id,
        vendor_id=doc.vendor_id,
        doc_type=doc.doc_type,
        original_filename=doc.original_filename,
        mime_type=doc.mime_type,
        file_size_bytes=doc.file_size_bytes,
        sha256_hash=doc.sha256_hash,
        uploaded_by_id=doc.uploaded_by_id,
        verified_by_id=doc.verified_by_id,
        verified_at=doc.verified_at,
        created_at=doc.created_at,
    )


def _user_to_brief(user: User) -> VendorUserBrief:
    return VendorUserBrief(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        phone=user.phone,
        staff_code=user.staff_code,
        status=UserStatus(user.status),
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


def _vendor_to_list_item(
    vendor: CourierVendor,
    *,
    user_count: int = 0,
    active_dispatch_count: int = 0,
) -> VendorListItem:
    pin_cov = vendor.pin_coverage or {}
    return VendorListItem(
        id=vendor.id,
        vendor_code=vendor.vendor_code,
        category=vendor.category,
        status=vendor.status,
        legal_entity_name=vendor.legal_entity_name,
        brand_name=vendor.brand_name,
        constitution=vendor.constitution,
        ingestion_mode=vendor.ingestion_mode,
        india_post_fallback=bool(pin_cov.get("india_post_fallback", False)),
        supports_case_id_binding=vendor.supports_case_id_binding,
        data_retention_days=vendor.data_retention_days,
        next_audit_date=vendor.next_audit_date,
        verified_evidentiary_validity=vendor.verified_evidentiary_validity,
        verified_case_id_binding=vendor.verified_case_id_binding,
        verified_nda_data_purge=vendor.verified_nda_data_purge,
        declaration_accepted=vendor.declaration_accepted,
        user_count=user_count,
        active_dispatch_count=active_dispatch_count,
        created_at=vendor.created_at,
        updated_at=vendor.updated_at,
    )


async def _get_vendor_or_404(db: AsyncSession, vendor_id: uuid.UUID) -> CourierVendor:
    vendor = await db.get(CourierVendor, vendor_id)
    if vendor is None:
        raise NotFoundError("Courier vendor not found.", code="VENDOR_NOT_FOUND")
    return vendor


async def _check_unique_pan_gstin(
    db: AsyncSession,
    *,
    pan_number: str | None,
    gstin: str | None,
    exclude_vendor_id: uuid.UUID | None = None,
) -> None:
    if pan_number:
        stmt = select(CourierVendor.id).where(
            func.upper(CourierVendor.pan_number) == pan_number.upper(),
            CourierVendor.status != VendorStatus.REJECTED.value,
        )
        if exclude_vendor_id:
            stmt = stmt.where(CourierVendor.id != exclude_vendor_id)
        if (await db.execute(stmt)).scalar_one_or_none() is not None:
            raise ConflictError(
                f"A vendor with PAN '{pan_number}' already exists.",
                code="VENDOR_PAN_EXISTS",
            )

    if gstin:
        stmt = select(CourierVendor.id).where(
            func.upper(CourierVendor.gstin) == gstin.upper(),
            CourierVendor.status != VendorStatus.REJECTED.value,
        )
        if exclude_vendor_id:
            stmt = stmt.where(CourierVendor.id != exclude_vendor_id)
        if (await db.execute(stmt)).scalar_one_or_none() is not None:
            raise ConflictError(
                f"A vendor with GSTIN '{gstin}' already exists.",
                code="VENDOR_GSTIN_EXISTS",
            )


async def _build_vendor_detail(
    db: AsyncSession,
    vendor: CourierVendor,
) -> VendorDetailResponse:
    docs_rows = (
        await db.execute(
            select(VendorDocument)
            .where(VendorDocument.vendor_id == vendor.id)
            .order_by(VendorDocument.created_at.desc())
        )
    ).scalars().all()

    user_rows = (
        await db.execute(
            select(User)
            .where(User.vendor_id == vendor.id)
            .order_by(User.created_at.desc())
        )
    ).scalars().all()

    active_dispatches = int(
        (
            await db.execute(
                select(func.count(CourierDispatch.id)).where(
                    CourierDispatch.vendor_id == vendor.id,
                    CourierDispatch.status.in_(_ACTIVE_DISPATCH_STATUSES),
                )
            )
        ).scalar_one()
        or 0
    )

    uploaded_types = {d.doc_type for d in docs_rows}
    missing = _compute_missing_activation_requirements(vendor, uploaded_types)
    pin_cov = vendor.pin_coverage or {}

    return VendorDetailResponse(
        id=vendor.id,
        vendor_code=vendor.vendor_code,
        category=vendor.category,
        status=vendor.status,
        legal_entity_name=vendor.legal_entity_name,
        brand_name=vendor.brand_name,
        constitution=vendor.constitution,
        ingestion_mode=vendor.ingestion_mode,
        india_post_fallback=bool(pin_cov.get("india_post_fallback", False)),
        supports_case_id_binding=vendor.supports_case_id_binding,
        data_retention_days=vendor.data_retention_days,
        next_audit_date=vendor.next_audit_date,
        verified_evidentiary_validity=vendor.verified_evidentiary_validity,
        verified_case_id_binding=vendor.verified_case_id_binding,
        verified_nda_data_purge=vendor.verified_nda_data_purge,
        declaration_accepted=vendor.declaration_accepted,
        user_count=len(user_rows),
        active_dispatch_count=active_dispatches,
        created_at=vendor.created_at,
        updated_at=vendor.updated_at,
        compliance_approver_id=vendor.compliance_approver_id,
        registered_address=vendor.registered_address or {},
        dispatch_hub_address=vendor.dispatch_hub_address,
        account_manager=vendor.account_manager or {},
        escalation_contact=vendor.escalation_contact or {},
        dpo_contact=vendor.dpo_contact,
        pin_coverage=pin_cov,
        tat_config=vendor.tat_config or {},
        max_delivery_attempts=vendor.max_delivery_attempts,
        supported_ndr_codes=vendor.supported_ndr_codes or [],
        pod_capabilities=vendor.pod_capabilities or {},
        webhook_events=vendor.webhook_events or [],
        auto_pod_push_24h=vendor.auto_pod_push_24h,
        pan_number=vendor.pan_number,
        gstin=vendor.gstin,
        udyam_number=vendor.udyam_number,
        dpdp_encrypted=vendor.dpdp_encrypted,
        iso_soc_certified=vendor.iso_soc_certified,
        rate_card=vendor.rate_card or {},
        billing_cycle=vendor.billing_cycle,
        bank_details=vendor.bank_details or {},
        signatory_name=vendor.signatory_name,
        signatory_designation=vendor.signatory_designation,
        signed_at=vendor.signed_at,
        notes=vendor.notes,
        created_by_id=vendor.created_by_id,
        missing_activation_requirements=missing,
        documents=[_doc_to_item(d) for d in docs_rows],
        users=[_user_to_brief(u) for u in user_rows],
    )


async def create_vendor(
    db: AsyncSession,
    payload: VendorCreateRequest,
    actor: AuthenticatedPrincipal,
) -> VendorDetailResponse:
    await _check_unique_pan_gstin(
        db, pan_number=payload.pan_number, gstin=payload.gstin
    )
    vendor_code = await next_vendor_code(db)

    vendor = CourierVendor(
        vendor_code=vendor_code,
        category=payload.category.value,
        status=VendorStatus.PENDING_REVIEW.value,
        next_audit_date=payload.next_audit_date,
        legal_entity_name=payload.legal_entity_name,
        brand_name=payload.brand_name,
        constitution=payload.constitution.value,
        registered_address=payload.registered_address.model_dump(mode="json", exclude_none=True),
        dispatch_hub_address=(
            payload.dispatch_hub_address.model_dump(mode="json", exclude_none=True)
            if payload.dispatch_hub_address
            else None
        ),
        account_manager=payload.account_manager.model_dump(mode="json", exclude_none=True),
        escalation_contact=payload.escalation_contact.model_dump(mode="json", exclude_none=True),
        dpo_contact=(
            payload.dpo_contact.model_dump(mode="json", exclude_none=True)
            if payload.dpo_contact
            else None
        ),
        pin_coverage=payload.pin_coverage.model_dump(mode="json", exclude_none=True),
        tat_config=payload.tat_config.model_dump(mode="json", exclude_none=True),
        max_delivery_attempts=payload.max_delivery_attempts,
        supported_ndr_codes=payload.supported_ndr_codes,
        pod_capabilities=payload.pod_capabilities.model_dump(mode="json", exclude_none=True),
        ingestion_mode=payload.ingestion_mode.value,
        supports_case_id_binding=payload.supports_case_id_binding,
        webhook_events=payload.webhook_events,
        auto_pod_push_24h=payload.auto_pod_push_24h,
        pan_number=payload.pan_number,
        gstin=payload.gstin,
        udyam_number=payload.udyam_number,
        dpdp_encrypted=payload.dpdp_encrypted,
        data_retention_days=payload.data_retention_days,
        iso_soc_certified=payload.iso_soc_certified,
        rate_card=payload.rate_card.model_dump(mode="json", exclude_none=True),
        billing_cycle=payload.billing_cycle,
        bank_details=payload.bank_details.model_dump(mode="json", exclude_none=True),
        verified_evidentiary_validity=payload.verified_evidentiary_validity,
        verified_case_id_binding=payload.verified_case_id_binding,
        verified_nda_data_purge=payload.verified_nda_data_purge,
        declaration_accepted=payload.declaration_accepted,
        signatory_name=payload.signatory_name,
        signatory_designation=payload.signatory_designation,
        signed_at=payload.signed_at or (utcnow() if payload.declaration_accepted else None),
        notes=payload.notes,
        created_by_id=actor.user_id,
    )
    db.add(vendor)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Vendor conflicts with an existing record (code, PAN, or GSTIN).",
            code="VENDOR_CONFLICT",
        ) from exc

    await db.refresh(vendor)
    return await _build_vendor_detail(db, vendor)


async def list_vendors(
    db: AsyncSession,
    *,
    search: str | None = None,
    status: VendorStatus | None = None,
    category: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> VendorListResponse:
    filters = []
    if status is not None:
        filters.append(CourierVendor.status == status.value)
    if category:
        filters.append(CourierVendor.category == category.strip().upper())
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                CourierVendor.vendor_code.ilike(pattern),
                CourierVendor.legal_entity_name.ilike(pattern),
                CourierVendor.brand_name.ilike(pattern),
                CourierVendor.gstin.ilike(pattern),
            )
        )

    total = int(
        (await db.execute(select(func.count(CourierVendor.id)).where(*filters))).scalar_one()
        or 0
    )

    vendors = (
        await db.execute(
            select(CourierVendor)
            .where(*filters)
            .order_by(CourierVendor.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    vendor_ids = [v.id for v in vendors]
    user_counts: dict[uuid.UUID, int] = {}
    dispatch_counts: dict[uuid.UUID, int] = {}

    if vendor_ids:
        u_rows = await db.execute(
            select(User.vendor_id, func.count(User.id))
            .where(User.vendor_id.in_(vendor_ids))
            .group_by(User.vendor_id)
        )
        user_counts = {row[0]: int(row[1]) for row in u_rows.all() if row[0] is not None}

        d_rows = await db.execute(
            select(CourierDispatch.vendor_id, func.count(CourierDispatch.id))
            .where(
                CourierDispatch.vendor_id.in_(vendor_ids),
                CourierDispatch.status.in_(_ACTIVE_DISPATCH_STATUSES),
            )
            .group_by(CourierDispatch.vendor_id)
        )
        dispatch_counts = {row[0]: int(row[1]) for row in d_rows.all() if row[0] is not None}

    items = [
        _vendor_to_list_item(
            v,
            user_count=user_counts.get(v.id, 0),
            active_dispatch_count=dispatch_counts.get(v.id, 0),
        )
        for v in vendors
    ]
    return VendorListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_vendor_detail(
    db: AsyncSession,
    vendor_id: uuid.UUID,
) -> VendorDetailResponse:
    vendor = await _get_vendor_or_404(db, vendor_id)
    return await _build_vendor_detail(db, vendor)


async def update_vendor(
    db: AsyncSession,
    vendor_id: uuid.UUID,
    payload: VendorUpdateRequest,
    actor: AuthenticatedPrincipal,
) -> VendorDetailResponse:
    vendor = await _get_vendor_or_404(db, vendor_id)
    data = payload.model_dump(exclude_unset=True)

    await _check_unique_pan_gstin(
        db,
        pan_number=data.get("pan_number"),
        gstin=data.get("gstin"),
        exclude_vendor_id=vendor.id,
    )

    nested_models = {
        "registered_address",
        "dispatch_hub_address",
        "account_manager",
        "escalation_contact",
        "dpo_contact",
        "pin_coverage",
        "tat_config",
        "pod_capabilities",
        "rate_card",
        "bank_details",
    }
    enum_fields = {"category", "constitution", "ingestion_mode"}

    for key, val in data.items():
        if key in enum_fields and val is not None:
            setattr(vendor, key, val.value if hasattr(val, "value") else val)
        elif key in nested_models and val is not None:
            setattr(vendor, key, val.model_dump(mode="json", exclude_none=True) if hasattr(val, "model_dump") else val)
        else:
            setattr(vendor, key, val)

    if data.get("declaration_accepted") is True and vendor.signed_at is None:
        vendor.signed_at = utcnow()

    if any(
        k in data
        for k in (
            "verified_evidentiary_validity",
            "verified_case_id_binding",
            "verified_nda_data_purge",
        )
    ):
        vendor.compliance_approver_id = actor.user_id

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Updated PAN or GSTIN conflicts with another vendor.",
            code="VENDOR_CONFLICT",
        ) from exc

    await db.refresh(vendor)
    return await _build_vendor_detail(db, vendor)


async def upload_vendor_document(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    doc_type: VendorDocumentType,
    file: UploadFile,
    actor: AuthenticatedPrincipal,
) -> VendorDocumentItem:
    vendor = await _get_vendor_or_404(db, vendor_id)
    filename = file.filename or f"{doc_type.value.lower()}.pdf"
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if ext not in _ALLOWED_VENDOR_DOC_EXTS:
        raise ValidationDomainError(
            f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(_ALLOWED_VENDOR_DOC_EXTS))}",
            code="INVALID_FILE_TYPE",
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise ValidationDomainError("Uploaded document is empty.", code="EMPTY_FILE")

    folder = f"{settings.CLOUDINARY_ROOT_FOLDER}/vendors/{vendor.vendor_code}"
    uploaded = await upload_bytes_async(
        data=raw_bytes,
        filename=filename,
        folder=folder,
        delivery_type="authenticated",
        force_raw=True,
        max_mb=MAX_VENDOR_DOC_MB,
    )

    doc = VendorDocument(
        vendor_id=vendor.id,
        doc_type=doc_type.value,
        original_filename=uploaded.original_filename,
        mime_type=file.content_type or "application/octet-stream",
        file_size_bytes=uploaded.bytes_size,
        cloudinary_public_id=uploaded.public_id,
        secure_url=uploaded.secure_url,
        sha256_hash=uploaded.sha256_hash,
        uploaded_by_id=actor.user_id,
    )
    db.add(doc)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        delete_asset_sync(uploaded.public_id, resource_type="raw", delivery_type="authenticated")
        raise

    await db.refresh(doc)
    return _doc_to_item(doc)


async def get_vendor_document_download(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    doc_id: uuid.UUID,
) -> VendorDocumentDownloadResponse:
    doc = await db.get(VendorDocument, doc_id)
    if doc is None or doc.vendor_id != vendor_id:
        raise NotFoundError("Vendor document not found.", code="VENDOR_DOCUMENT_NOT_FOUND")

    ttl = getattr(settings, "CLOUDINARY_SIGNED_URL_TTL_SECONDS", 300)
    signed_url = generate_signed_url(
        public_id=doc.cloudinary_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        ttl_seconds=ttl,
        as_attachment=True,
    )
    return VendorDocumentDownloadResponse(
        id=doc.id,
        doc_type=doc.doc_type,
        original_filename=doc.original_filename,
        sha256_hash=doc.sha256_hash,
        signed_url=signed_url,
        expires_in_seconds=ttl,
    )


async def verify_vendor_document(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    doc_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
) -> VendorDocumentItem:
    doc = await db.get(VendorDocument, doc_id)
    if doc is None or doc.vendor_id != vendor_id:
        raise NotFoundError("Vendor document not found.", code="VENDOR_DOCUMENT_NOT_FOUND")

    doc.verified_by_id = actor.user_id
    doc.verified_at = utcnow()
    await db.commit()
    await db.refresh(doc)
    return _doc_to_item(doc)


async def update_vendor_status(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    payload: VendorStatusUpdateRequest,
    actor: AuthenticatedPrincipal,
) -> VendorStatusUpdateResponse:
    vendor = await _get_vendor_or_404(db, vendor_id)
    previous = vendor.status
    target = payload.status.value

    if previous == target:
        return VendorStatusUpdateResponse(
            id=vendor.id,
            vendor_code=vendor.vendor_code,
            previous_status=previous,
            status=target,
            sessions_revoked=0,
            message=f"Vendor is already {target}.",
        )

    if target == VendorStatus.ACTIVE.value:
        uploaded_types = set(
            (
                await db.execute(
                    select(VendorDocument.doc_type).where(
                        VendorDocument.vendor_id == vendor.id
                    )
                )
            ).scalars().all()
        )
        missing = _compute_missing_activation_requirements(vendor, uploaded_types)
        if missing:
            raise ValidationDomainError(
                "Cannot activate vendor until all pre-go-live checks and mandatory documents are complete: "
                + "; ".join(missing),
                code="VENDOR_ACTIVATION_GATE_FAILED",
            )
        vendor.compliance_approver_id = actor.user_id

    if target in (VendorStatus.SUSPENDED.value, VendorStatus.REJECTED.value):
        if payload.reason and payload.reason.strip():
            stamp = utcnow().strftime("%Y-%m-%d %H:%M UTC")
            note_line = f"[{stamp} | {target}] {payload.reason.strip()}"
            vendor.notes = f"{vendor.notes}\n{note_line}" if vendor.notes else note_line

    vendor.status = target
    sessions_revoked = 0

    # Kill switch: invalidate all active vendor operator sessions on suspension/rejection
    if target in (VendorStatus.SUSPENDED.value, VendorStatus.REJECTED.value):
        now = utcnow()
        user_ids = (
            await db.execute(select(User.id).where(User.vendor_id == vendor.id))
        ).scalars().all()
        if user_ids:
            await db.execute(
                update(User)
                .where(User.id.in_(user_ids))
                .values(token_version=User.token_version + 1)
            )
            for uid in user_ids:
                sessions_revoked += await revoke_all_user_refresh_tokens(db, uid, now=now)

    await db.commit()
    return VendorStatusUpdateResponse(
        id=vendor.id,
        vendor_code=vendor.vendor_code,
        previous_status=previous,
        status=target,
        sessions_revoked=sessions_revoked,
        message=f"Vendor {vendor.vendor_code} status updated from {previous} to {target}.",
    )


async def provision_vendor_user(
    db: AsyncSession,
    *,
    vendor_id: uuid.UUID,
    payload: VendorUserCreateRequest,
    actor: AuthenticatedPrincipal,
) -> VendorUserCreateResponse:
    vendor = await _get_vendor_or_404(db, vendor_id)
    if vendor.status == VendorStatus.REJECTED.value:
        raise ValidationDomainError(
            "Cannot provision users for a rejected vendor.",
            code="VENDOR_REJECTED",
        )

    email_lower = str(payload.email).strip().lower()
    existing = (
        await db.execute(select(User.id).where(func.lower(User.email) == email_lower))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(
            f"An account with email '{email_lower}' already exists.",
            code="EMAIL_ALREADY_EXISTS",
        )

    role = (
        await db.execute(
            select(Role).where(Role.code == RoleCode.COURIER_VENDOR.value)
        )
    ).scalar_one_or_none()
    if role is None:
        raise ValidationDomainError(
            "COURIER_VENDOR role is missing. Run 'python -m app.scripts.seed_rbac' first.",
            code="ROLE_NOT_SEEDED",
        )

    if payload.password:
        validate_new_password_or_raise(payload.password)
        raw_password = payload.password
    else:
        raw_password = _generate_temp_password()

    staff_code = await next_staff_code(db, RoleCode.COURIER_VENDOR.value)
    user = User(
        email=email_lower,
        phone=payload.phone,
        full_name=payload.full_name,
        password_hash=get_password_hash(raw_password),
        staff_code=staff_code,
        vendor_id=vendor.id,
        scope=RoleScope.CASE_PARTY.value,
        status=UserStatus.ACTIVE.value,
        must_change_password=True,
    )
    db.add(user)
    await db.flush()

    db.add(
        UserRole(
            user_id=user.id,
            role_id=role.id,
            assigned_by_id=actor.user_id,
        )
    )
    await db.commit()
    await db.refresh(user)

    email_queued = enqueue_vendor_welcome_email(
        to_email=email_lower,
        full_name=user.full_name,
        vendor_name=vendor.brand_name or vendor.legal_entity_name,
        vendor_code=vendor.vendor_code,
        staff_code=staff_code,
        temporary_password=raw_password,
    )

    debug_pw = raw_password if is_debug_delivery_enabled() else None
    return VendorUserCreateResponse(
        user_id=user.id,
        vendor_id=vendor.id,
        vendor_code=vendor.vendor_code,
        email=email_lower,
        full_name=user.full_name,
        staff_code=staff_code,
        scope=RoleScope.CASE_PARTY,
        status=UserStatus(user.status),
        roles=[RoleCode.COURIER_VENDOR.value],
        email_queued=email_queued,
        debug_temporary_password=debug_pw,
        message=f"Vendor operator {user.full_name} provisioned under {vendor.vendor_code}.",
    )