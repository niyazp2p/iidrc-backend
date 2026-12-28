import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.notices.models import NoticeChannel
from app.modules.notices.schemas import (
    BulkNoticeDispatchRequest,
    BulkNoticeDispatchResponse,
    NoticeCreateRequest,
    NoticeResponse,
)
from app.modules.notices.service import (
    create_and_stage_notice,
    enqueue_bulk_notice_dispatch,
    enqueue_notice_dispatch,
    list_case_notices,
)

case_notices_router = APIRouter(prefix="/cases/{case_id}/notices", tags=["Notices"])
bulk_notices_router = APIRouter(prefix="/notices", tags=["Notices"])


@case_notices_router.post(
    "",
    response_model=NoticeResponse,
    dependencies=[Depends(require_permission("notices:send"))],
)
async def send_case_notice_endpoint(
    case_id: uuid.UUID,
    payload: NoticeCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeResponse:
    if (
        NoticeChannel.COURIER in payload.channels or payload.courier is not None
    ) and not principal.has_permission("courier:dispatch:assign"):
        raise ForbiddenError("Missing required permission: courier:dispatch:assign")

    response = await create_and_stage_notice(
        db,
        case_id=case_id,
        stage_no=payload.stage_no,
        template_code=payload.template_code,
        subject_header=payload.subject_header,
        body_preview=payload.body_preview,
        channels=payload.channels,
        recipients=payload.recipients,
        external_post_ref=payload.external_post_ref,
        actor=principal,
        ip_address=extract_client_ip(request),
        courier=payload.courier,
        vault_document_id=payload.vault_document_id,
    )
    enqueue_notice_dispatch(response.id, response.channels)
    return response


@case_notices_router.get("", response_model=list[NoticeResponse])
async def list_case_notices_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> list[NoticeResponse]:
    if principal.is_courier_vendor:
        raise ForbiddenError("Courier vendors cannot access case notice ledgers.")
    return await list_case_notices(db, case_id)


@bulk_notices_router.post(
    "/bulk-dispatch",
    response_model=BulkNoticeDispatchResponse,
    dependencies=[Depends(require_permission("notices:bulk:send"))],
)
async def bulk_dispatch_endpoint(
    payload: BulkNoticeDispatchRequest,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> BulkNoticeDispatchResponse:
    if (
        NoticeChannel.COURIER in payload.channels or payload.courier is not None
    ) and not principal.has_permission("courier:dispatch:assign"):
        raise ForbiddenError("Missing required permission: courier:dispatch:assign")

    return enqueue_bulk_notice_dispatch(
        case_ids=payload.case_ids,
        template_code=payload.template_code,
        stage_no=payload.stage_no,
        subject_header=payload.subject_header,
        body_preview=payload.body_preview,
        channels=payload.channels,
        recipients_by_case=payload.recipients_by_case,
        actor=principal,
        courier=payload.courier,
    )