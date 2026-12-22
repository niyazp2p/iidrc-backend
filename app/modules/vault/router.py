import uuid

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.vault.models import DocumentVisibility
from app.modules.vault.schemas import (
    BatchVaultVerifyResponse,
    DocumentPreviewResponse,
    DocumentVerifyResponse,
    VaultDocumentResponse,
    VaultDeleteResponse,
    VaultOverviewResponse,
)
from app.modules.vault.service import (
    delete_document,
    list_case_vault,
    preview_document,
    queue_verify_case_vault,
    upload_vault_document,
    verify_document_integrity,
)

case_vault_router = APIRouter(prefix="/cases/{case_id}/vault", tags=["Case Vault"])
docs_router = APIRouter(prefix="/vault/documents", tags=["Case Vault"])


@case_vault_router.post(
    "/documents",
    response_model=VaultDocumentResponse,
    dependencies=[Depends(require_permission("vault:docs:upload"))],
)
async def upload_document_endpoint(
    case_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    stage_no: int = Form(..., ge=1, le=11),
    doc_type: str = Form(..., min_length=2, max_length=48),
    visibility: DocumentVisibility = Form(default=DocumentVisibility.SHARED_WITH_PARTIES),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VaultDocumentResponse:
    return await upload_vault_document(
        db,
        case_id=case_id,
        stage_no=stage_no,
        doc_type=doc_type,
        visibility=visibility,
        file=file,
        parent_doc_id=None,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@case_vault_router.get("", response_model=VaultOverviewResponse)
async def get_vault_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VaultOverviewResponse:
    return await list_case_vault(db, case_id=case_id, actor=principal)


@case_vault_router.post(
    "/verify-all",
    response_model=BatchVaultVerifyResponse,
    dependencies=[Depends(require_permission("vault:docs:verify"))],
)
async def verify_all_endpoint(
    case_id: uuid.UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BatchVaultVerifyResponse:
    return await queue_verify_case_vault(case_id=case_id, actor=principal)


@docs_router.get("/{doc_id}/preview", response_model=DocumentPreviewResponse)
async def preview_document_endpoint(
    doc_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> DocumentPreviewResponse:
    return await preview_document(
        db,
        doc_id=doc_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@docs_router.post(
    "/{doc_id}/addendum",
    response_model=VaultDocumentResponse,
    dependencies=[Depends(require_permission("vault:docs:upload"))],
)
async def upload_addendum_endpoint(
    doc_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    stage_no: int = Form(..., ge=1, le=11),
    doc_type: str = Form(..., min_length=2, max_length=48),
    visibility: DocumentVisibility = Form(default=DocumentVisibility.SHARED_WITH_PARTIES),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VaultDocumentResponse:
    parent = await db.get(CaseDocument, doc_id)
    if parent is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Document not found.")
    return await upload_vault_document(
        db,
        case_id=parent.case_id,
        stage_no=stage_no,
        doc_type=doc_type,
        visibility=visibility,
        file=file,
        parent_doc_id=parent.id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@docs_router.delete("/{doc_id}", response_model=VaultDeleteResponse)
async def delete_document_endpoint(
    doc_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VaultDeleteResponse:
    return await delete_document(
        db,
        doc_id=doc_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@docs_router.post(
    "/{doc_id}/verify",
    response_model=DocumentVerifyResponse,
    dependencies=[Depends(require_permission("vault:docs:verify"))],
)
async def verify_document_endpoint(
    doc_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> DocumentVerifyResponse:
    return await verify_document_integrity(db, doc_id=doc_id)