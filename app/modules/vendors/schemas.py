import re
import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.rbac import RoleScope, UserStatus
from app.modules.vendors.models import (
    VendorCategory,
    VendorConstitution,
    VendorDocumentType,
    VendorIngestionMode,
    VendorStatus,
)

_PHONE_PATTERN = re.compile(r"^[+\d][\d\s\-()]{6,31}$")
_GSTIN_PATTERN = re.compile(r"^[0-9A-Z]{15}$")
_PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_IFSC_PATTERN = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_PIN_PATTERN = re.compile(r"^[1-9][0-9]{5}$")

MANDATORY_VENDOR_DOC_TYPES: tuple[VendorDocumentType, ...] = (
    VendorDocumentType.PAN_CARD,
    VendorDocumentType.GST_CERT,
    VendorDocumentType.CANCELLED_CHEQUE,
    VendorDocumentType.COI_DEED,
    VendorDocumentType.NDA_DPA,
    VendorDocumentType.SAMPLE_POD,
    VendorDocumentType.RATE_CARD_SLA,
)

STANDARD_NDR_CODES: set[str] = {
    "REFUSED",
    "DOOR_LOCKED",
    "SHIFTED",
    "INCOMPLETE_ADDRESS",
    "DECEASED",
}

STANDARD_WEBHOOK_EVENTS: set[str] = {
    "MANIFESTED",
    "IN_TRANSIT",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "REFUSED",
    "RTO_INITIATED",
    "RTO_DELIVERED",
}


def _clean_optional_str(v: str | None) -> str | None:
    if v is None:
        return None
    cleaned = v.strip()
    return cleaned if cleaned else None


def _clean_optional_phone(v: str | None) -> str | None:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    if not _PHONE_PATTERN.match(cleaned):
        raise ValueError("Invalid phone number format.")
    return cleaned


def _clean_upper_list(v: list[str]) -> list[str]:
    return list(
        dict.fromkeys(
            item.strip().upper().replace(" ", "_")
            for item in v
            if item and item.strip()
        )
    )


# ---------------------------------------------------------------------------
# Structured JSONB Sub-Schemas (Sections 2–6)
# ---------------------------------------------------------------------------


class VendorAddress(BaseModel):
    model_config = ConfigDict(extra="allow")

    line1: str | None = Field(default=None, max_length=255)
    line2: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    pincode: str | None = Field(default=None, max_length=10)

    @field_validator("pincode")
    @classmethod
    def _clean_pin(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        if not _PIN_PATTERN.match(cleaned):
            raise ValueError("PIN code must be a valid 6-digit Indian postal code.")
        return cleaned


class VendorContact(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = Field(default=None, max_length=160)
    designation: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    email: EmailStr | None = None

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        return _clean_optional_phone(v)


class VendorPinCoverage(BaseModel):
    model_config = ConfigDict(extra="allow")

    metro_tier1_pct: float | None = Field(default=None, ge=0, le=100)
    tier2_tier3_rural_count: int | None = Field(default=None, ge=0)
    india_post_fallback: bool = False


class VendorTatConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    print_to_handover_hours: int | None = Field(default=None, ge=0, le=720)
    local_days: int | None = Field(default=None, ge=0, le=60)
    metro_days: int | None = Field(default=None, ge=0, le=60)
    rest_of_india_days: int | None = Field(default=None, ge=0, le=60)


class VendorPodCapabilities(BaseModel):
    model_config = ConfigDict(extra="allow")

    recipient_signature_and_id: bool = False
    geo_tagged_photo_on_ndr: bool = False
    digital_tracking_log_export: bool = False
    physical_signed_pod_card_return: bool = False


class VendorRateCard(BaseModel):
    model_config = ConfigDict(extra="allow")

    local_inr: float | None = Field(default=None, ge=0)
    metro_inr: float | None = Field(default=None, ge=0)
    national_inr: float | None = Field(default=None, ge=0)
    print_envelope_franking_inr: float | None = Field(default=None, ge=0)
    rto_inr: float | None = Field(default=None, ge=0)


class VendorBankDetails(BaseModel):
    model_config = ConfigDict(extra="allow")

    account_holder_name: str | None = Field(default=None, max_length=200)
    bank_name: str | None = Field(default=None, max_length=160)
    branch: str | None = Field(default=None, max_length=160)
    account_number: str | None = Field(default=None, max_length=40)
    ifsc: str | None = Field(default=None, max_length=16)

    @field_validator("ifsc")
    @classmethod
    def _clean_ifsc(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _IFSC_PATTERN.match(upper):
            raise ValueError("Invalid IFSC format (expected e.g. HDFC0001234).")
        return upper


# ---------------------------------------------------------------------------
# Vendor Create / Update / Status Requests
# ---------------------------------------------------------------------------


class VendorCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Section 1: Internal Classification
    category: VendorCategory
    next_audit_date: date | None = None

    # Section 2: Entity & Contact Details
    legal_entity_name: str = Field(..., min_length=2, max_length=200)
    brand_name: str | None = Field(default=None, max_length=160)
    constitution: VendorConstitution
    registered_address: VendorAddress = Field(default_factory=VendorAddress)
    dispatch_hub_address: VendorAddress | None = None
    account_manager: VendorContact = Field(default_factory=VendorContact)
    escalation_contact: VendorContact = Field(default_factory=VendorContact)
    dpo_contact: VendorContact | None = None

    # Section 3: Dispatch, Tracking & Evidentiary Capabilities
    pin_coverage: VendorPinCoverage = Field(default_factory=VendorPinCoverage)
    tat_config: VendorTatConfig = Field(default_factory=VendorTatConfig)
    max_delivery_attempts: int = Field(default=3, ge=2, le=3)
    supported_ndr_codes: list[str] = Field(default_factory=list, max_length=20)
    pod_capabilities: VendorPodCapabilities = Field(default_factory=VendorPodCapabilities)

    # Section 4: API & ODR System Integration Readiness
    ingestion_mode: VendorIngestionMode = VendorIngestionMode.VENDOR_PORTAL
    supports_case_id_binding: bool = True
    webhook_events: list[str] = Field(default_factory=list, max_length=20)
    auto_pod_push_24h: bool = False

    # Section 5: Data Security, Confidentiality & KYC (India)
    pan_number: str | None = Field(default=None, max_length=16)
    gstin: str | None = Field(default=None, max_length=20)
    udyam_number: str | None = Field(default=None, max_length=32)
    dpdp_encrypted: bool = False
    data_retention_days: int = Field(default=30, ge=7, le=365)
    iso_soc_certified: bool = False

    # Section 6: Commercials & Banking Details
    rate_card: VendorRateCard = Field(default_factory=VendorRateCard)
    billing_cycle: str = Field(default="MONTHLY_CONSOLIDATED", max_length=48)
    bank_details: VendorBankDetails = Field(default_factory=VendorBankDetails)

    # Section 8: Declaration & Sign-Off + 3 Pre-Go-Live Checks
    verified_evidentiary_validity: bool = False
    verified_case_id_binding: bool = False
    verified_nda_data_purge: bool = False
    declaration_accepted: bool = False
    signatory_name: str | None = Field(default=None, max_length=160)
    signatory_designation: str | None = Field(default=None, max_length=120)
    signed_at: datetime | None = None
    notes: str | None = Field(default=None, max_length=3000)

    @field_validator("legal_entity_name")
    @classmethod
    def _clean_entity_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Registered legal entity name must be at least 2 characters.")
        return cleaned

    @field_validator("pan_number")
    @classmethod
    def _clean_pan(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _PAN_PATTERN.match(upper):
            raise ValueError("Invalid PAN format.")
        return upper

    @field_validator("gstin")
    @classmethod
    def _clean_gstin(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _GSTIN_PATTERN.match(upper):
            raise ValueError("GSTIN must be 15 alphanumeric characters.")
        return upper

    @field_validator("udyam_number")
    @classmethod
    def _clean_udyam(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        return cleaned.upper() if cleaned else None

    @field_validator("supported_ndr_codes", "webhook_events")
    @classmethod
    def _clean_codes(cls, v: list[str]) -> list[str]:
        return _clean_upper_list(v)


class VendorUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category: VendorCategory | None = None
    next_audit_date: date | None = None

    legal_entity_name: str | None = Field(default=None, min_length=2, max_length=200)
    brand_name: str | None = Field(default=None, max_length=160)
    constitution: VendorConstitution | None = None
    registered_address: VendorAddress | None = None
    dispatch_hub_address: VendorAddress | None = None
    account_manager: VendorContact | None = None
    escalation_contact: VendorContact | None = None
    dpo_contact: VendorContact | None = None

    pin_coverage: VendorPinCoverage | None = None
    tat_config: VendorTatConfig | None = None
    max_delivery_attempts: int | None = Field(default=None, ge=2, le=3)
    supported_ndr_codes: list[str] | None = Field(default=None, max_length=20)
    pod_capabilities: VendorPodCapabilities | None = None

    ingestion_mode: VendorIngestionMode | None = None
    supports_case_id_binding: bool | None = None
    webhook_events: list[str] | None = Field(default=None, max_length=20)
    auto_pod_push_24h: bool | None = None

    pan_number: str | None = Field(default=None, max_length=16)
    gstin: str | None = Field(default=None, max_length=20)
    udyam_number: str | None = Field(default=None, max_length=32)
    dpdp_encrypted: bool | None = None
    data_retention_days: int | None = Field(default=None, ge=7, le=365)
    iso_soc_certified: bool | None = None

    rate_card: VendorRateCard | None = None
    billing_cycle: str | None = Field(default=None, max_length=48)
    bank_details: VendorBankDetails | None = None

    verified_evidentiary_validity: bool | None = None
    verified_case_id_binding: bool | None = None
    verified_nda_data_purge: bool | None = None
    declaration_accepted: bool | None = None
    signatory_name: str | None = Field(default=None, max_length=160)
    signatory_designation: str | None = Field(default=None, max_length=120)
    signed_at: datetime | None = None
    notes: str | None = Field(default=None, max_length=3000)

    @field_validator("pan_number")
    @classmethod
    def _clean_pan(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _PAN_PATTERN.match(upper):
            raise ValueError("Invalid PAN format.")
        return upper

    @field_validator("gstin")
    @classmethod
    def _clean_gstin(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not _GSTIN_PATTERN.match(upper):
            raise ValueError("GSTIN must be 15 alphanumeric characters.")
        return upper

    @field_validator("udyam_number")
    @classmethod
    def _clean_udyam(cls, v: str | None) -> str | None:
        cleaned = _clean_optional_str(v)
        return cleaned.upper() if cleaned else None

    @field_validator("supported_ndr_codes", "webhook_events")
    @classmethod
    def _clean_codes(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return _clean_upper_list(v)


class VendorStatusUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: VendorStatus
    reason: str | None = Field(default=None, max_length=500)


# ---------------------------------------------------------------------------
# Vendor Documents & Operator Provisioning
# ---------------------------------------------------------------------------


class VendorDocumentItem(BaseModel):
    id: uuid.UUID
    vendor_id: uuid.UUID
    doc_type: str
    original_filename: str
    mime_type: str
    file_size_bytes: int
    sha256_hash: str
    uploaded_by_id: uuid.UUID | None = None
    verified_by_id: uuid.UUID | None = None
    verified_at: datetime | None = None
    created_at: datetime


class VendorDocumentDownloadResponse(BaseModel):
    id: uuid.UUID
    doc_type: str
    original_filename: str
    sha256_hash: str
    signed_url: str
    expires_in_seconds: int


class VendorUserBrief(BaseModel):
    id: uuid.UUID
    email: str | None = None
    full_name: str
    phone: str | None = None
    staff_code: str | None = None
    status: UserStatus
    last_login_at: datetime | None = None
    created_at: datetime


class VendorUserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    full_name: str = Field(..., min_length=2, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    password: str | None = Field(default=None, min_length=10, max_length=128)

    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return cleaned

    @field_validator("phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        return _clean_optional_phone(v)


class VendorUserCreateResponse(BaseModel):
    user_id: uuid.UUID
    vendor_id: uuid.UUID
    vendor_code: str
    email: str
    full_name: str
    staff_code: str | None = None
    scope: RoleScope
    status: UserStatus
    roles: list[str]
    email_queued: bool = False
    debug_temporary_password: str | None = None
    message: str


# ---------------------------------------------------------------------------
# Vendor List & Detail Responses
# ---------------------------------------------------------------------------


class VendorListItem(BaseModel):
    id: uuid.UUID
    vendor_code: str
    category: str
    status: str
    legal_entity_name: str
    brand_name: str | None = None
    constitution: str
    ingestion_mode: str
    india_post_fallback: bool = False
    supports_case_id_binding: bool = True
    data_retention_days: int = 30
    next_audit_date: date | None = None
    verified_evidentiary_validity: bool = False
    verified_case_id_binding: bool = False
    verified_nda_data_purge: bool = False
    declaration_accepted: bool = False
    user_count: int = 0
    active_dispatch_count: int = 0
    created_at: datetime
    updated_at: datetime


class VendorDetailResponse(VendorListItem):
    compliance_approver_id: uuid.UUID | None = None
    registered_address: dict = Field(default_factory=dict)
    dispatch_hub_address: dict | None = None
    account_manager: dict = Field(default_factory=dict)
    escalation_contact: dict = Field(default_factory=dict)
    dpo_contact: dict | None = None
    pin_coverage: dict = Field(default_factory=dict)
    tat_config: dict = Field(default_factory=dict)
    max_delivery_attempts: int = 3
    supported_ndr_codes: list[str] = Field(default_factory=list)
    pod_capabilities: dict = Field(default_factory=dict)
    webhook_events: list[str] = Field(default_factory=list)
    auto_pod_push_24h: bool = False
    pan_number: str | None = None
    gstin: str | None = None
    udyam_number: str | None = None
    dpdp_encrypted: bool = False
    iso_soc_certified: bool = False
    rate_card: dict = Field(default_factory=dict)
    billing_cycle: str = "MONTHLY_CONSOLIDATED"
    bank_details: dict = Field(default_factory=dict)
    signatory_name: str | None = None
    signatory_designation: str | None = None
    signed_at: datetime | None = None
    notes: str | None = None
    created_by_id: uuid.UUID | None = None
    missing_activation_requirements: list[str] = Field(default_factory=list)
    documents: list[VendorDocumentItem] = Field(default_factory=list)
    users: list[VendorUserBrief] = Field(default_factory=list)


class VendorListResponse(BaseModel):
    items: list[VendorListItem]
    total: int
    limit: int
    offset: int


class VendorStatusUpdateResponse(BaseModel):
    id: uuid.UUID
    vendor_code: str
    previous_status: str
    status: str
    sessions_revoked: int = 0
    message: str