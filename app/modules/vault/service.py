import hashlib
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.cloudinary_storage import (
    build_case_doc_folder,
    delete_asset_sync,
    generate_signed_url,
    upload_bytes_sync,
    verify_asset_integrity_sync,
)
from app.core.config import settings
from app.core.rbac import AuthenticatedPrincipal
from app.modules.arbitrators.service import ensure_arbitrator_neutrality_unlocked
from app.modules.vault.models import (
    CaseDocument,
    DocumentView,
    DocumentVisibility,
    VaultLock,
    ViewerPartySide,
)
from app.modules.vault.schemas import (
    BatchVaultVerifyResponse,
    DocumentPreviewResponse,
    DocumentVerifyResponse,
    VaultDeleteResponse,
    VaultDocumentResponse,
    VaultOverviewResponse,
    VaultStageGroup,
)
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

MAX_VAULT_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB per single file


def _resolve_party_side(principal: AuthenticatedPrincipal) -> ViewerPartySide:
    roles = set(principal.roles or [])
    if "ARBITRATOR" in roles:
        return ViewerPartySide.ARBITRATOR
    if "CLAIMANT" in roles:
        return ViewerPartySide.CLAIMANT
    if "RESPONDENT" in roles:
        return ViewerPartySide.RESPONDENT
    return ViewerPartySide.STAFF


def _is_external_party(principal: AuthenticatedPrincipal) -> bool:
    roles = set(principal.roles or [])
    staff_or_admin = {"SUPER_ADMIN", "ADMIN", "CASE_MANAGER"}
    return not bool(roles & staff_or_admin)


async def get_vault_lock(db: AsyncSession, case_id: uuid.UUID) -> VaultLock | None:
    stmt = select(VaultLock).where(VaultLock.case_id == case_id)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _ensure_vault_unlocked_for_write(
    db: AsyncSession, case_id: uuid.UUID, action_label: str
) -> None:
    lock = await get_vault_lock(db, case_id)
    if lock is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "VAULT_LOCKED",
                "message": f"Cannot {action_label}: Case Vault is locked ({lock.lock_reason.value}).",
            },
        )


async def upload_vault_document(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    stage_no: int,
    doc_type: str,
    visibility: DocumentVisibility,
    file: UploadFile,
    parent_doc_id: uuid.UUID | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> VaultDocumentResponse:
    await _ensure_vault_unlocked_for_write(db, case_id, "upload documents")
    if stage_no >= 4:
        await ensure_arbitrator_neutrality_unlocked(db, case_id, actor)

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded document is empty.")
    if len(raw_bytes) > MAX_VAULT_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Document exceeds 25 MB limit.")

    version_no = 1
    if parent_doc_id is not None:
        parent = await db.get(CaseDocument, parent_doc_id)
        if parent is None or parent.case_id != case_id:
            raise HTTPException(status_code=404, detail="Parent document not found in case.")
        existing_max = (
            await db.execute(
                select(CaseDocument.version_no)
                .where(CaseDocument.parent_doc_id == parent_doc_id)
                .order_by(CaseDocument.version_no.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        version_no = max(parent.version_no + 1, (existing_max or 1) + 1)

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    folder = build_case_doc_folder(str(case_id), stage_no)
    asset = upload_bytes_sync(
        data=raw_bytes,
        filename=file.filename or f"doc_s{stage_no:02d}.pdf",
        folder=folder,
        delivery_type="authenticated",
        force_raw=True,
        max_mb=settings.MAX_UPLOAD_SIZE_MB,
    )

    doc = CaseDocument(
        case_id=case_id,
        stage_no=stage_no,
        doc_type=doc_type.strip().upper(),
        visibility=visibility,
        version_no=version_no,
        parent_doc_id=parent_doc_id,
        original_filename=asset.original_filename,
        mime_type=file.content_type or "application/octet-stream",
        file_size_bytes=asset.bytes_size,
        cloudinary_public_id=asset.public_id,
        secure_url=asset.secure_url,
        sha256_hash=sha256_hex,
        uploaded_by_id=actor.user_id,
        is_locked=False,
    )
    db.add(doc)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_document",
            entity_id=str(doc.id),
            action="VAULT_DOCUMENT_UPLOADED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "case_id": str(case_id),
                "stage_no": stage_no,
                "doc_type": doc.doc_type,
                "visibility": visibility.value,
                "version_no": version_no,
                "sha256_hash": sha256_hex,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(doc)
    return VaultDocumentResponse.model_validate(doc)


async def list_case_vault(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
) -> VaultOverviewResponse:
    await ensure_arbitrator_neutrality_unlocked(db, case_id, actor)
    lock = await get_vault_lock(db, case_id)

    stmt = (
        select(CaseDocument)
        .where(CaseDocument.case_id == case_id)
        .order_by(CaseDocument.stage_no.asc(), CaseDocument.created_at.desc())
    )
    if _is_external_party(actor):
        stmt = stmt.where(CaseDocument.visibility == DocumentVisibility.SHARED_WITH_PARTIES)

    docs = (await db.execute(stmt)).scalars().all()
    grouped: dict[int, list[VaultDocumentResponse]] = {s: [] for s in range(1, 12)}
    for doc in docs:
        grouped[doc.stage_no].append(VaultDocumentResponse.model_validate(doc))

    return VaultOverviewResponse(
        case_id=case_id,
        is_locked=lock is not None,
        lock_reason=lock.lock_reason.value if lock else None,
        total_documents=len(docs),
        stages=[
            VaultStageGroup(stage_no=s, documents=grouped[s]) for s in range(1, 12)
        ],
    )


async def preview_document(
    db: AsyncSession,
    *,
    doc_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> DocumentPreviewResponse:
    doc = await db.get(CaseDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")

    await ensure_arbitrator_neutrality_unlocked(db, doc.case_id, actor)
    if _is_external_party(actor) and doc.visibility != DocumentVisibility.SHARED_WITH_PARTIES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document is marked INTERNAL_ONLY.",
        )

    party_side = _resolve_party_side(actor)
    now_utc = datetime.now(timezone.utc)

    db.add(
        DocumentView(
            document_id=doc.id,
            case_id=doc.case_id,
            viewer_user_id=actor.user_id,
            viewer_role_snapshot=actor.primary_role or (actor.roles[0] if actor.roles else "USER"),
            viewer_party_side=party_side,
            ip_address=ip_address,
            viewed_at=now_utc,
        )
    )
    await db.commit()

    signed_url = generate_signed_url(
        public_id=doc.cloudinary_public_id,
        resource_type="raw",
        delivery_type="authenticated",
    )
    return DocumentPreviewResponse(
        document_id=doc.id,
        signed_url=signed_url,
        sha256_hash=doc.sha256_hash,
        viewer_party_side=party_side,
        viewed_at=now_utc,
    )


async def delete_document(
    db: AsyncSession,
    *,
    doc_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> VaultDeleteResponse:
    doc = await db.get(CaseDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")

    await _ensure_vault_unlocked_for_write(db, doc.case_id, "delete documents")

    actor_side = _resolve_party_side(actor)
    views = (
        await db.execute(
            select(DocumentView).where(DocumentView.document_id == doc.id)
        )
    ).scalars().all()

    # No-delete-once-viewed rule: block if an opposing party or Arbitrator viewed it.
    blocking_sides: set[ViewerPartySide]
    if actor_side == ViewerPartySide.CLAIMANT:
        blocking_sides = {ViewerPartySide.RESPONDENT, ViewerPartySide.ARBITRATOR}
    elif actor_side == ViewerPartySide.RESPONDENT:
        blocking_sides = {ViewerPartySide.CLAIMANT, ViewerPartySide.ARBITRATOR}
    else:
        blocking_sides = {
            ViewerPartySide.CLAIMANT,
            ViewerPartySide.RESPONDENT,
            ViewerPartySide.ARBITRATOR,
        }

    if any(v.viewer_party_side in blocking_sides for v in views):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DOCUMENT_ALREADY_VIEWED",
                "message": "Document has already been viewed by an opposing party or Arbitrator; upload an addendum instead.",
            },
        )

    public_id = doc.cloudinary_public_id
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_document",
            entity_id=str(doc.id),
            action="VAULT_DOCUMENT_DELETED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            old_value={
                "case_id": str(doc.case_id),
                "sha256_hash": doc.sha256_hash,
                "original_filename": doc.original_filename,
            },
            ip_address=ip_address,
        ),
    )
    await db.delete(doc)
    await db.commit()

    delete_asset_sync(public_id=public_id, resource_type="raw", delivery_type="authenticated")
    return VaultDeleteResponse(
        deleted=True,
        document_id=doc_id,
        message="Document removed prior to opposing-party/arbitrator view.",
    )


async def verify_document_integrity(
    db: AsyncSession, *, doc_id: uuid.UUID
) -> DocumentVerifyResponse:
    doc = await db.get(CaseDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")

    valid, computed_hash, bytes_checked = verify_asset_integrity_sync(
        public_id=doc.cloudinary_public_id,
        expected_sha256=doc.sha256_hash,
        resource_type="raw",
        delivery_type="authenticated",
    )
    return DocumentVerifyResponse(
        document_id=doc.id,
        valid=valid,
        stored_sha256=doc.sha256_hash,
        computed_sha256=computed_hash,
        bytes_checked=bytes_checked,
    )


async def queue_verify_case_vault(
    *, case_id: uuid.UUID, actor: AuthenticatedPrincipal
) -> BatchVaultVerifyResponse:
    async_res = celery_app.send_task(
        "documents.verify_case_vault",
        kwargs={"case_id": str(case_id), "triggered_by_id": str(actor.user_id)},
        queue=QueueName.DOCUMENTS.value,
    )
    return BatchVaultVerifyResponse(
        case_id=case_id,
        job_id=str(async_res.id),
        celery_task_id=str(async_res.id),
        status="QUEUED",
    )