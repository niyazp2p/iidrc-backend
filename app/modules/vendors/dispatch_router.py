import uuid

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    get_current_principal,
    require_vendor_permission,
)
from app.modules.vendors.dispatch_schemas import (
    BulkTrackingUploadResponse,
    CourierDispatchDetailResponse,
    CourierDispatchListResponse,
    NoticePdfDownloadResponse,
    PodUploadResponse,
    TrackingUpdateRequest,
)
from app.modules.vendors.dispatch_service import (
    export_dispatch_tracking_log_csv,
    export_vendor_manifest_csv,
    get_vendor_dispatch_detail,
    get_vendor_notice_pdf_download,
    list_case_courier_dispatches,
    list_vendor_dispatches,
    process_bulk_tracking_csv,
    update_vendor_dispatch_tracking,
    upload_vendor_pod,
)
from app.modules.vendors.models import CourierDispatchStatus

vendor_portal_router = APIRouter(prefix="/vendor/me", tags=["Courier Vendor Portal"])
case_courier_router = APIRouter(
    prefix="/cases/{case_id}/courier-dispatches", tags=["Courier Dispatches"]
)
courier_dispatches_router = APIRouter(
    prefix="/courier-dispatches", tags=["Courier Dispatches"]
)


@vendor_portal_router.get(
    "/dispatches",
    response_model=CourierDispatchListResponse,
)
async def list_my_dispatches(
    dispatch_status: CourierDispatchStatus | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:dispatches:read:own")
    ),
) -> CourierDispatchListResponse:
    assert principal.vendor_id is not None
    return await list_vendor_dispatches(
        db,
        vendor_id=principal.vendor_id,
        status_filter=dispatch_status,
        search=search,
        limit=limit,
        offset=offset,
    )


@vendor_portal_router.get("/dispatches/manifest.csv")
async def download_my_manifest_csv(
    dispatch_status: CourierDispatchStatus | None = Query(default=None, alias="status"),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:dispatches:read:own")
    ),
) -> Response:
    assert principal.vendor_id is not None
    csv_bytes = await export_vendor_manifest_csv(
        db, vendor_id=principal.vendor_id, status_filter=dispatch_status
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="iidrc_courier_manifest.csv"'},
    )


@vendor_portal_router.post(
    "/dispatches/bulk-tracking",
    response_model=BulkTrackingUploadResponse,
)
async def upload_bulk_tracking_csv(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:dispatches:update:own")
    ),
) -> BulkTrackingUploadResponse:
    return await process_bulk_tracking_csv(db, file=file, actor=principal)


@vendor_portal_router.get(
    "/dispatches/{dispatch_id}",
    response_model=CourierDispatchDetailResponse,
)
async def get_my_dispatch(
    dispatch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:dispatches:read:own")
    ),
) -> CourierDispatchDetailResponse:
    assert principal.vendor_id is not None
    return await get_vendor_dispatch_detail(
        db, dispatch_id=dispatch_id, vendor_id=principal.vendor_id
    )


@vendor_portal_router.get(
    "/dispatches/{dispatch_id}/notice-pdf",
    response_model=NoticePdfDownloadResponse,
)
async def download_my_dispatch_notice_pdf(
    dispatch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:notice:download:own")
    ),
) -> NoticePdfDownloadResponse:
    assert principal.vendor_id is not None
    return await get_vendor_notice_pdf_download(
        db, dispatch_id=dispatch_id, vendor_id=principal.vendor_id
    )


@vendor_portal_router.patch(
    "/dispatches/{dispatch_id}/tracking",
    response_model=CourierDispatchDetailResponse,
)
async def update_my_dispatch_tracking(
    dispatch_id: uuid.UUID,
    payload: TrackingUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:dispatches:update:own")
    ),
) -> CourierDispatchDetailResponse:
    return await update_vendor_dispatch_tracking(
        db, dispatch_id=dispatch_id, payload=payload, actor=principal
    )


@vendor_portal_router.post(
    "/dispatches/{dispatch_id}/pod",
    response_model=PodUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_my_dispatch_pod(
    dispatch_id: uuid.UUID,
    file: UploadFile = File(...),
    receiver_name: str = Form(...),
    relationship: str | None = Form(default=None),
    receiver_mobile: str | None = Form(default=None),
    gps_lat: float | None = Form(default=None),
    gps_lng: float | None = Form(default=None),
    remarks: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_vendor_permission("courier:pod:upload:own")
    ),
) -> PodUploadResponse:
    return await upload_vendor_pod(
        db,
        dispatch_id=dispatch_id,
        file=file,
        receiver_name=receiver_name,
        relationship=relationship,
        receiver_mobile=receiver_mobile,
        gps_lat=gps_lat,
        gps_lng=gps_lng,
        remarks=remarks,
        actor=principal,
    )


@case_courier_router.get(
    "",
    response_model=list[CourierDispatchDetailResponse],
)
async def list_case_dispatches_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> list[CourierDispatchDetailResponse]:
    return await list_case_courier_dispatches(db, case_id=case_id, principal=principal)


@courier_dispatches_router.get("/{dispatch_id}/tracking-log")
async def export_tracking_log_endpoint(
    dispatch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> Response:
    filename, csv_bytes = await export_dispatch_tracking_log_csv(
        db, dispatch_id=dispatch_id, principal=principal
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )