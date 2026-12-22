import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel


class AuditLogItem(BaseModel):
    id: uuid.UUID
    entity_type: str
    entity_id: str
    action: str
    actor_id: uuid.UUID | None = None
    actor_staff_code_snapshot: str | None = None
    actor_role_snapshot: str | None = None
    reason: str | None = None
    old_value: dict[str, Any] | None = None
    new_value: dict[str, Any] | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    request_id: str | None = None
    prev_hash: str
    entry_hash: str
    created_at: datetime
    created_at_ist: str


class AuditLogListResponse(BaseModel):
    items: list[AuditLogItem]
    total: int
    limit: int
    offset: int


class AuditVerifyResponse(BaseModel):
    valid: bool
    checked_count: int
    first_broken_id: uuid.UUID | None = None
    failure_reason: str | None = None
    expected_hash: str | None = None
    actual_hash: str | None = None
    verified_at_ist: str