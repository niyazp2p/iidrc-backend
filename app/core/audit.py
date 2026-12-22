import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.logging import request_id_ctx
from app.core.time_utils import utcnow

GENESIS_HASH = "0" * 64
_AUDIT_CHAIN_LOCK_ID = 824_190_001

_REDACTED_KEYS = {
    "password",
    "new_password",
    "old_password",
    "hashed_password",
    "temp_password",
    "token",
    "access_token",
    "refresh_token",
    "otp",
    "secret",
    "api_key",
    "authorization",
}

_INSERT_AUDIT_SQL = text(
    """
    INSERT INTO audit_logs (
        id, entity_type, entity_id, action,
        actor_id, actor_staff_code_snapshot, actor_role_snapshot,
        reason, old_value, new_value,
        ip_address, user_agent, request_id,
        prev_hash, entry_hash, created_at
    )
    VALUES (
        CAST(:id AS uuid), :entity_type, :entity_id, :action,
        CAST(:actor_id AS uuid), :actor_staff_code_snapshot, :actor_role_snapshot,
        :reason, CAST(:old_value AS jsonb), CAST(:new_value AS jsonb),
        :ip_address, :user_agent, :request_id,
        :prev_hash, :entry_hash, :created_at
    )
    """
)


@dataclass(slots=True)
class AuditEvent:
    entity_type: str
    entity_id: str
    action: str
    actor_id: uuid.UUID | str | None = None
    actor_staff_code_snapshot: str | None = None
    actor_role_snapshot: str | None = None
    reason: str | None = None
    old_value: dict[str, Any] | None = None
    new_value: dict[str, Any] | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    request_id: str | None = None


def sanitize_audit_payload(data: Any) -> Any:
    """Recursively redacts sensitive fields before writing to immutable audit storage."""
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if str(k).lower() in _REDACTED_KEYS:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = sanitize_audit_payload(v)
        return cleaned
    if isinstance(data, list):
        return [sanitize_audit_payload(item) for item in data]
    return data


def canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def compute_audit_entry_hash(prev_hash: str, entry_payload: dict[str, Any]) -> str:
    raw = f"{prev_hash}:{canonical_json(entry_payload)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _build_params(event: AuditEvent, prev_hash: str, created_at: datetime) -> dict[str, Any]:
    entry_id = uuid.uuid4()
    old_clean = sanitize_audit_payload(event.old_value) if event.old_value is not None else None
    new_clean = sanitize_audit_payload(event.new_value) if event.new_value is not None else None
    req_id = event.request_id or request_id_ctx.get()

    hash_payload = {
        "id": str(entry_id),
        "entity_type": event.entity_type,
        "entity_id": str(event.entity_id),
        "action": event.action,
        "actor_id": str(event.actor_id) if event.actor_id else None,
        "actor_staff_code_snapshot": event.actor_staff_code_snapshot,
        "actor_role_snapshot": event.actor_role_snapshot,
        "reason": event.reason,
        "old_value": old_clean,
        "new_value": new_clean,
        "ip_address": event.ip_address,
        "created_at": created_at.isoformat(),
    }
    entry_hash = compute_audit_entry_hash(prev_hash, hash_payload)

    return {
        "id": entry_id,
        "entity_type": event.entity_type,
        "entity_id": str(event.entity_id),
        "action": event.action,
        "actor_id": str(event.actor_id) if event.actor_id else None,
        "actor_staff_code_snapshot": event.actor_staff_code_snapshot,
        "actor_role_snapshot": event.actor_role_snapshot,
        "reason": event.reason,
        "old_value": json.dumps(old_clean, default=str) if old_clean is not None else None,
        "new_value": json.dumps(new_clean, default=str) if new_clean is not None else None,
        "ip_address": event.ip_address,
        "user_agent": (event.user_agent or "")[:512] or None,
        "request_id": req_id,
        "prev_hash": prev_hash,
        "entry_hash": entry_hash,
        "created_at": created_at,
    }


async def write_audit_log_async(session: AsyncSession, event: AuditEvent) -> str:
    """Writes a hash-chained audit record inside the caller's active transaction."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:lid)"), {"lid": _AUDIT_CHAIN_LOCK_ID})
    prev_res = await session.execute(
        text("SELECT entry_hash FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT 1")
    )
    prev_hash = prev_res.scalar_one_or_none() or GENESIS_HASH
    params = _build_params(event, prev_hash, utcnow())
    await session.execute(_INSERT_AUDIT_SQL, params)
    return params["entry_hash"]


def write_audit_log_sync(session: Session, event: AuditEvent) -> str:
    """Sync version for Celery workers and CLI seed scripts."""
    session.execute(text("SELECT pg_advisory_xact_lock(:lid)"), {"lid": _AUDIT_CHAIN_LOCK_ID})
    prev_res = session.execute(
        text("SELECT entry_hash FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT 1")
    )
    prev_hash = prev_res.scalar_one_or_none() or GENESIS_HASH
    params = _build_params(event, prev_hash, utcnow())
    session.execute(_INSERT_AUDIT_SQL, params)
    return params["entry_hash"]