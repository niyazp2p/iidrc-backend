from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.arbitrators.models import ArbitratorAssignmentStatus


class ArbitratorInviteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    arbitrator_user_id: UUID
    expertise_matched: str | None = Field(default=None, max_length=100)
    reason: str | None = Field(default=None, max_length=1000)


class ArbitratorRespondRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    decision: ArbitratorAssignmentStatus = Field(
        ..., description="ACCEPTED or DECLINED"
    )
    reason: str | None = Field(default=None, max_length=1000)


class NeutralityDeclarationResponse(BaseModel):
    id: UUID
    assignment_id: UUID
    case_id: UUID
    declaration_doc_id: UUID | None = None
    cloudinary_public_id: str
    sha256_hash: str
    disclosure_notes: str | None = None
    disclosed_to_claimant_at: datetime | None = None
    disclosed_to_respondent_at: datetime | None = None
    signed_at: datetime


class ArbitratorAssignmentResponse(BaseModel):
    id: UUID
    case_id: UUID
    arbitrator_user_id: UUID
    expertise_matched: str | None = None
    status: ArbitratorAssignmentStatus
    vault_unlocked: bool
    reason: str | None = None
    responded_at: datetime | None = None
    declaration: NeutralityDeclarationResponse | None = None