import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    get_current_principal,
    require_permission,
)
from app.modules.vendors.models import VendorDocumentType, VendorStatus
from app.modules.vendors.schemas import (
    VendorCreateRequest,
    VendorDetailResponse,
    VendorDocumentDownloadResponse,
    VendorDocumentItem,
    VendorListResponse,
    VendorStatusUpdateRequest,
    VendorStatusUpdateResponse,
    VendorUpdateRequest,
    VendorUserCreateRequest,
    VendorUserCreateResponse,
)
from app.modules.vendors.service import (
    create_vendor,
    get_vendor_detail,
    get_vendor_document_download,
    list_vendors,
    provision_vendor_user,
    update_vendor,
    update_vendor_status,
    upload_vendor_document,
    verify_vendor_document,
)

admin_vendors_router = APIRouter(
    prefix="/admin/vendors",
    tags=["Courier Vendors (Admin)"],
)


@admin_vendors_router.post(
    "",
    response_model=VendorDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("vendors:manage"))],
)
async def create_vendor_endpoint(
    payload: VendorCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VendorDetailResponse:
    return await create_vendor(db, payload, principal)


@admin_vendors_router.get(
    "",
    response_model=VendorListResponse,
    dependencies=[Depends(require_permission("vendors:read"))],
)
async def list_vendors_endpoint(
    search: str | None = Query(default=None, max_length=120),
    vendor_status: VendorStatus | None = Query(default=None, alias="status"),
    category: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> VendorListResponse:
    return await list_vendors(
        db,
        search=search,
        status=vendor_status,
        category=category,
        limit=limit,
        offset=offset,
    )


@admin_vendors_router.get(
    "/{vendor_id}",
    response_model=VendorDetailResponse,
    dependencies=[Depends(require_permission("vendors:read"))],
)
async def get_vendor_endpoint(
    vendor_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> VendorDetailResponse:
    return await get_vendor_detail(db, vendor_id)


@admin_vendors_router.patch(
    "/{vendor_id}",
    response_model=VendorDetailResponse,
    dependencies=[Depends(require_permission("vendors:manage"))],
)
async def update_vendor_endpoint(
    vendor_id: uuid.UUID,
    payload: VendorUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VendorDetailResponse:
    return await update_vendor(db, vendor_id, payload, principal)


@admin_vendors_router.post(
    "/{vendor_id}/documents",
    response_model=VendorDocumentItem,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("vendors:manage"))],
)
async def upload_vendor_document_endpoint(
    vendor_id: uuid.UUID,
    doc_type: VendorDocumentType = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VendorDocumentItem:
    return await upload_vendor_document(
        db,
        vendor_id=vendor_id,
        doc_type=doc_type,
        file=file,
        actor=principal,
    )


@admin_vendors_router.get(
    "/{vendor_id}/documents/{doc_id}/download",
    response_model=VendorDocumentDownloadResponse,
    dependencies=[Depends(require_permission("vendors:read"))],
)
async def download_vendor_document_endpoint(
    vendor_id: uuid.UUID,
    doc_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> VendorDocumentDownloadResponse:
    return await get_vendor_document_download(db, vendor_id=vendor_id, doc_id=doc_id)


@admin_vendors_router.patch(
    "/{vendor_id}/documents/{doc_id}/verify",
    response_model=VendorDocumentItem,
    dependencies=[Depends(require_permission("vendors:manage"))],
)
async def verify_vendor_document_endpoint(
    vendor_id: uuid.UUID,
    doc_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VendorDocumentItem:
    return await verify_vendor_document(
        db,
        vendor_id=vendor_id,
        doc_id=doc_id,
        actor=principal,
    )


@admin_vendors_router.patch(
    "/{vendor_id}/status",
    response_model=VendorStatusUpdateResponse,
    dependencies=[Depends(require_permission("vendors:manage"))],
)
async def update_vendor_status_endpoint(
    vendor_id: uuid.UUID,
    payload: VendorStatusUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VendorStatusUpdateResponse:
    return await update_vendor_status(db, vendor_id=vendor_id, payload=payload, actor=principal)


@admin_vendors_router.post(
    "/{vendor_id}/users",
    response_model=VendorUserCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("vendors:manage"))],
)
async def provision_vendor_user_endpoint(
    vendor_id: uuid.UUID,
    payload: VendorUserCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> VendorUserCreateResponse:
    return await provision_vendor_user(db, vendor_id=vendor_id, payload=payload, actor=principal)