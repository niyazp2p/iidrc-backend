import hmac
import uuid
from datetime import datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import GENESIS_HASH, compute_audit_entry_hash
from app.core.time_utils import UTC, format_ist, now_ist
from app.modules.audit.models import AuditLog
from app.modules.audit.schemas import (
    AuditLogItem,
    AuditLogListResponse,
    AuditVerifyResponse,
)

_VERIFY_BATCH_SIZE = 500


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def list_audit_logs(
    db: AsyncSession,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    action: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = 25,
    offset: int = 0,
) -> AuditLogListResponse:
    filters = []
    if entity_type and entity_type.strip():
        filters.append(AuditLog.entity_type == entity_type.strip().upper())
    if entity_id and entity_id.strip():
        filters.append(AuditLog.entity_id == entity_id.strip())
    if actor_id is not None:
        filters.append(AuditLog.actor_id == actor_id)
    if action and action.strip():
        filters.append(AuditLog.action == action.strip().upper())

    start_utc = _ensure_utc(from_date)
    end_utc = _ensure_utc(to_date)
    if start_utc is not None:
        filters.append(AuditLog.created_at >= start_utc)
    if end_utc is not None:
        filters.append(AuditLog.created_at <= end_utc)

    total = int(
        (await db.execute(select(func.count(AuditLog.id)).where(*filters))).scalar_one()
    )
    rows = (
        (
            await db.execute(
                select(AuditLog)
                .where(*filters)
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    items = [
        AuditLogItem(
            id=r.id,
            entity_type=r.entity_type,
            entity_id=r.entity_id,
            action=r.action,
            actor_id=r.actor_id,
            actor_staff_code_snapshot=r.actor_staff_code_snapshot,
            actor_role_snapshot=r.actor_role_snapshot,
            reason=r.reason,
            old_value=r.old_value,
            new_value=r.new_value,
            ip_address=r.ip_address,
            user_agent=r.user_agent,
            request_id=r.request_id,
            prev_hash=r.prev_hash.strip(),
            entry_hash=r.entry_hash.strip(),
            created_at=r.created_at,
            created_at_ist=format_ist(r.created_at),
        )
        for r in rows
    ]
    return AuditLogListResponse(items=items, total=total, limit=limit, offset=offset)


async def verify_audit_chain(db: AsyncSession) -> AuditVerifyResponse:
    expected_prev = GENESIS_HASH
    checked_count = 0
    last_cursor: tuple[datetime, uuid.UUID] | None = None

    while True:
        stmt = (
            select(AuditLog)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
            .limit(_VERIFY_BATCH_SIZE)
        )
        if last_cursor is not None:
            stmt = stmt.where(
                tuple_(AuditLog.created_at, AuditLog.id) > tuple_(*last_cursor)
            )

        batch = (await db.execute(stmt)).scalars().all()
        if not batch:
            break

        for row in batch:
            checked_count += 1
            actual_prev = row.prev_hash.strip()
            actual_entry = row.entry_hash.strip()

            if not hmac.compare_digest(actual_prev, expected_prev):
                return AuditVerifyResponse(
                    valid=False,
                    checked_count=checked_count,
                    first_broken_id=row.id,
                    failure_reason="prev_hash link mismatch",
                    expected_hash=expected_prev,
                    actual_hash=actual_prev,
                    verified_at_ist=format_ist(now_ist()),
                )

            created_utc = (
                row.created_at.replace(tzinfo=UTC)
                if row.created_at.tzinfo is None
                else row.created_at.astimezone(UTC)
            )
            # Mirrors the exact 12 keys hashed in app/core/audit.py (excludes user_agent & request_id)
            hash_payload = {
                "id": str(row.id),
                "entity_type": row.entity_type,
                "entity_id": str(row.entity_id),
                "action": row.action,
                "actor_id": str(row.actor_id) if row.actor_id else None,
                "actor_staff_code_snapshot": row.actor_staff_code_snapshot,
                "actor_role_snapshot": row.actor_role_snapshot,
                "reason": row.reason,
                "old_value": row.old_value,
                "new_value": row.new_value,
                "ip_address": row.ip_address,
                "created_at": created_utc.isoformat(),
            }
            computed_hash = compute_audit_entry_hash(actual_prev, hash_payload)

            if not hmac.compare_digest(actual_entry, computed_hash):
                return AuditVerifyResponse(
                    valid=False,
                    checked_count=checked_count,
                    first_broken_id=row.id,
                    failure_reason="entry_hash payload mismatch",
                    expected_hash=computed_hash,
                    actual_hash=actual_entry,
                    verified_at_ist=format_ist(now_ist()),
                )

            expected_prev = actual_entry

        last_row = batch[-1]
        last_cursor = (last_row.created_at, last_row.id)
        if len(batch) < _VERIFY_BATCH_SIZE:
            break

    return AuditVerifyResponse(
        valid=True,
        checked_count=checked_count,
        verified_at_ist=format_ist(now_ist()),
    )