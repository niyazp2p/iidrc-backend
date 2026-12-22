from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.vault.models import DocumentVisibility, ViewerPartySide


class VaultDocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    case_id: UUID
    stage_no: int
    doc_type: str
    visibility: DocumentVisibility
    version_no: int
    parent_doc_id: UUID | None = None
    original_filename: str
    mime_type: str
    file_size_bytes: int
    cloudinary_public_id: str
    sha256_hash: str
    uploaded_by_id: UUID | None = None
    is_locked: bool
    created_at: datetime


class VaultStageGroup(BaseModel):
    stage_no: int
    documents: list[VaultDocumentResponse]


class VaultOverviewResponse(BaseModel):
    case_id: UUID
    is_locked: bool
    lock_reason: str | None = None
    total_documents: int
    stages: list[VaultStageGroup]


class DocumentPreviewResponse(BaseModel):
    document_id: UUID
    signed_url: str
    sha256_hash: str
    viewer_party_side: ViewerPartySide
    viewed_at: datetime


class DocumentVerifyResponse(BaseModel):
    document_id: UUID
    valid: bool
    stored_sha256: str
    computed_sha256: str
    bytes_checked: int


class BatchVaultVerifyResponse(BaseModel):
    case_id: UUID
    job_id: str
    celery_task_id: str
    status: str


class VaultDeleteResponse(BaseModel):
    deleted: bool
    document_id: UUID
    message: str