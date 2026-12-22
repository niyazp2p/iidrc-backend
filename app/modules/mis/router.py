import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import require_permission, require_roles
from app.modules.mis.schemas import MisExportJobResponse, MisReportResponse
from app.modules.mis.service import (
    build_mis_report,
    queue_mis_export,
    queue_weekly_mis_now,
)

router = APIRouter(prefix="/mis", tags=["MIS & Exports"])


@router.get(
    "/report",
    response_model=MisReportResponse,
    dependencies=[Depends(require_permission("mis:reports:read"))],
)
async def get_mis_report_endpoint(
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    client_org_id: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> MisReportResponse:
    return await build_mis_report(
        db,
        from_date=from_date,
        to_date=to_date,
        client_org_id=client_org_id,
    )


@router.post(
    "/exports/csv",
    response_model=MisExportJobResponse,
    dependencies=[Depends(require_permission("mis:reports:export"))],
)
async def export_mis_csv_endpoint(
    client_org_id: uuid.UUID | None = Query(default=None),
) -> MisExportJobResponse:
    filters = {"client_org_id": str(client_org_id)} if client_org_id else {}
    return queue_mis_export(export_format="csv", filters=filters)


@router.post(
    "/weekly/trigger",
    response_model=MisExportJobResponse,
    dependencies=[Depends(require_roles("SUPER_ADMIN"))],
)
async def trigger_weekly_mis_endpoint() -> MisExportJobResponse:
    return queue_weekly_mis_now()