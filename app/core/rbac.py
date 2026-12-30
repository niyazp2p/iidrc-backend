import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.exceptions import (
    AuthenticationError,
    ForbiddenError,
    NeutralityGateError,
    TokenRevokedError,
)
from app.core.redis_client import is_token_blacklisted
from app.core.security import decode_access_token

bearer_scheme = HTTPBearer(auto_error=False)


class RoleCode(str, Enum):
    SUPER_ADMIN = "SUPER_ADMIN"
    ADMIN = "ADMIN"
    CASE_MANAGER = "CASE_MANAGER"
    ARBITRATOR = "ARBITRATOR"
    CLAIMANT = "CLAIMANT"
    RESPONDENT = "RESPONDENT"
    COURIER_VENDOR = "COURIER_VENDOR"


class ClientOrgRole(str, Enum):
    """Sub-roles scoped strictly inside an onboarded ClientOrg."""

    CLIENT_ADMIN = "CLIENT_ADMIN"
    CLIENT_OPERATOR = "CLIENT_OPERATOR"
    CLIENT_VIEWER = "CLIENT_VIEWER"


class RoleScope(str, Enum):
    PLATFORM = "PLATFORM"
    CASE_PARTY = "CASE_PARTY"


class UserStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    SUSPENDED = "SUSPENDED"
    LOCKED = "LOCKED"
    PENDING = "PENDING"


PERMISSIONS_CATALOG: dict[str, str] = {
    # IAM & Security
    "iam:users:create": "Create staff user accounts",
    "iam:users:read": "View users and profiles",
    "iam:users:status:update": "Activate, deactivate, or suspend users",
    "iam:users:promote": "Promote staff and trigger role-bound ID rotation",
    "iam:users:force_logout": "Revoke all active sessions for a user",
    "iam:roles:manage": "Create roles and update role permissions",
    "iam:delegations:manage": "Grant or revoke temporary Admin delegations",
    "iam:password_resets:approve": "Approve or reject staff password reset requests",
    "audit:logs:read": "Inspect immutable hash-chained audit logs",
    # Staff & Platform Users
    "staff:cm:create": "Create Case Manager accounts",
    "staff:cm:read": "View Case Managers",
    "staff:cm:update": "Update Case Manager details and status",
    "staff:cm:monitor": "View team workload and performance monitoring",
    "users:arbitrators:manage": "Create/manage empanelled arbitrators",
    "users:claimants:manage": "Create/manage Claimant/NBFC organizations",
    # Leads & Cases
    "leads:read": "View website inquiry leads",
    "leads:convert": "Convert leads into formal case dockets",
    "cases:create": "Create draft or direct registered cases",
    "cases:read:all": "View all registered cases",
    "cases:read:assigned": "View assigned or party-bound cases",
    "cases:review": "Start review, approve, return, or reject submitted cases",
    "cases:assign:manager": "Assign, reassign, or unassign Case Managers",
    "cases:assign:arbitrator": "Invite and assign Arbitrators",
    "cases:pause": "Pause case and freeze SLA timers",
    "cases:withdraw": "Withdraw case with formal letter",
    "cases:settle": "Close/settle case with settlement memo",
    "cases:archive:read": "Read permanently archived cases",
    "cases:soft_delete:error_only": "Soft-hide duplicate/test entries prior to notice",
    "cases:export:csv": "Export filtered cases to sanitized 16-field CSV",
    # Bulk Ingestion & Folders
    "imports:template:read": "Download bulk upload Excel template",
    "imports:batch:upload": "Upload Excel/CSV case import batch",
    "imports:batch:read": "Inspect import batches and rows",
    "imports:batch:read:assigned": "Inspect bulk import batches assigned to this Case Manager",
    "imports:batch:review:assigned": "Verify Excel/ZIP and request changes on assigned bulk batches",
    "imports:row:edit": "Correct invalid import rows",
    "imports:batch:confirm": "Confirm and commit valid import rows as cases",
    "imports:batch:archive": "Archive or restore import batches",
    "imports:zip:upload": "Upload bulk document ZIP archives",
    "imports:folder:manage": "Create, update, and assign Bulk Case Folders",
    "imports:folder:read:assigned": "View Bulk Case Folders assigned to this Case Manager",
    "imports:request:create": "Submit org bulk case upload requests (Excel + ZIP)",
    "imports:request:read:own": "View own organization bulk case upload requests",
    "imports:request:resubmit": "Resubmit corrected Excel/ZIP for returned bulk requests",
    # Client Org & Communications
    "client:org:read": "View own organization profile and summary",
    "client:team:read": "View users belonging to own organization",
    "client:comms:read": "Read bulk intake and coordination messages with staff",
    "client:comms:send": "Send messages to assigned Case Managers or Admins",
    "staff:comms:reply:assigned": "Reply to client messages on assigned folders/cases",
    # Workflow, Vault & Notices
    "workflow:stage:progress": "Start and complete 11-stage milestones",
    "workflow:stage:override": "Override/skip stages with mandatory reason",
    "workflow:stage08:skip": "Mark Stage 08 Interim Relief as not applicable",
    "vault:docs:upload": "Upload pleadings, exhibits, orders, or declarations",
    "vault:docs:read:shared": "View shared Case Vault documents",
    "vault:docs:read:internal": "View internal staff-only documents",
    "vault:docs:verify": "Run SHA-256 document integrity verification",
    "notices:send": "Dispatch single-case notices",
    "notices:bulk:send": "Dispatch bulk notices across selected cases",
    "templates:read": "View notice and mail-merge templates",
    "templates:manage": "Create, update, and version notice templates",
    "mail_merge:draft": "Create and edit draft mail-merge batches and stage draft cases",
    "mail_merge:test": "Send internal QA test previews for mail-merge batches",
    "mail_merge:submit": "Submit mail-merge batches to register cases and dispatch notices",
    # Hearings, MIS & Invoicing
    "hearings:manage": "Create/reschedule virtual hearing rooms",
    "hearings:host": "Host hearing, admit participants, control recording",
    "hearings:join": "Join assigned virtual hearing room",
    "mis:reports:read": "View custom date MIS dashboards",
    "mis:reports:export": "Generate and export MIS reports",
    "invoicing:manage": "Create, view, and manage fee invoices & GST",
    "invoicing:override": "Override payment locks with mandatory reason",
    # Courier Vendors & Physical Dispatch
    "vendors:manage": "Onboard, edit, verify, activate, or suspend courier vendors",
    "vendors:read": "View courier vendors and onboarding records",
    "courier:dispatch:assign": "Assign physical notice dispatches to courier vendors",
    "courier:dispatches:read:own": "View physical notice dispatches assigned to own vendor",
    "courier:dispatches:update:own": "Update AWB and tracking status for own vendor dispatches",
    "courier:pod:upload:own": "Upload court-admissible Proof of Delivery (POD) for own dispatches",
    "courier:notice:download:own": "Download bound notice PDF for own assigned dispatches",
}

DEFAULT_ROLE_PERMISSIONS: dict[RoleCode, set[str]] = {
    RoleCode.SUPER_ADMIN: set(PERMISSIONS_CATALOG.keys()),
    RoleCode.ADMIN: {
        "iam:users:read",
        "staff:cm:create",
        "staff:cm:read",
        "staff:cm:update",
        "staff:cm:monitor",
        "users:arbitrators:manage",
        "users:claimants:manage",
        "leads:read",
        "leads:convert",
        "cases:create",
        "cases:read:all",
        "cases:review",
        "cases:assign:manager",
        "cases:assign:arbitrator",
        "cases:pause",
        "cases:withdraw",
        "cases:settle",
        "cases:archive:read",
        "cases:export:csv",
        "imports:template:read",
        "imports:batch:upload",
        "imports:batch:read",
        "imports:row:edit",
        "imports:batch:confirm",
        "imports:batch:archive",
        "imports:zip:upload",
        "imports:folder:manage",
        "staff:comms:reply:assigned",
        "workflow:stage:progress",
        "workflow:stage08:skip",
        "vault:docs:upload",
        "vault:docs:read:shared",
        "vault:docs:read:internal",
        "vault:docs:verify",
        "notices:send",
        "notices:bulk:send",
        "hearings:manage",
        "hearings:join",
        "mis:reports:read",
        "mis:reports:export",
    },
    RoleCode.CASE_MANAGER: {
        "cases:read:assigned",
        "cases:pause",
        "cases:archive:read",
        "imports:batch:read:assigned",
        "imports:batch:review:assigned",
        "imports:folder:read:assigned",
        "staff:comms:reply:assigned",
        "workflow:stage:progress",
        "workflow:stage08:skip",
        "vault:docs:upload",
        "vault:docs:read:shared",
        "vault:docs:read:internal",
        "vault:docs:verify",
        "notices:send",
        "hearings:manage",
        "hearings:join",
    },
    RoleCode.ARBITRATOR: {
        "cases:read:assigned",
        "cases:archive:read",
        "workflow:stage:progress",
        "vault:docs:upload",
        "vault:docs:read:shared",
        "vault:docs:verify",
        "hearings:host",
        "hearings:join",
    },
    # Baseline for standalone (non-org) self-registered claimants
    RoleCode.CLAIMANT: {
        "cases:create",
        "cases:read:assigned",
        "cases:archive:read",
        "vault:docs:upload",
        "vault:docs:read:shared",
        "vault:docs:verify",
        "hearings:join",
    },
    RoleCode.RESPONDENT: {
        "cases:read:assigned",
        "cases:archive:read",
        "vault:docs:upload",
        "vault:docs:read:shared",
        "vault:docs:verify",
        "hearings:join",
    },
    RoleCode.COURIER_VENDOR: {
        "courier:dispatches:read:own",
        "courier:dispatches:update:own",
        "courier:pod:upload:own",
        "courier:notice:download:own",
    },
}

_CLIENT_VIEWER_PERMS: set[str] = {
    "client:org:read",
    "imports:template:read",
    "imports:request:read:own",
    "client:comms:read",
    "cases:read:assigned",
    "cases:archive:read",
    "vault:docs:read:shared",
    "vault:docs:verify",
    "hearings:join",
}

_CLIENT_OPERATOR_PERMS: set[str] = _CLIENT_VIEWER_PERMS | {
    "imports:request:create",
    "imports:request:resubmit",
    "client:comms:send",
    "cases:create",
    "cases:export:csv",
    "vault:docs:upload",
}

CLIENT_ORG_ROLE_PERMISSIONS: dict[ClientOrgRole, set[str]] = {
    ClientOrgRole.CLIENT_VIEWER: _CLIENT_VIEWER_PERMS,
    ClientOrgRole.CLIENT_OPERATOR: _CLIENT_OPERATOR_PERMS,
    ClientOrgRole.CLIENT_ADMIN: _CLIENT_OPERATOR_PERMS | {
        "client:team:read",
    },
}


@dataclass(slots=True)
class AuthenticatedPrincipal:
    user_id: uuid.UUID
    email: str | None
    full_name: str
    staff_code: str | None
    scope: RoleScope
    status: UserStatus
    roles: set[str]
    permissions: set[str]
    delegated_permissions: set[str] = field(default_factory=set)
    token_version: int = 1
    must_change_password: bool = False
    jti: str = ""
    claimant_org_id: uuid.UUID | None = None
    client_org_role: str | None = None
    client_org_is_active: bool = True
    client_org_name: str | None = None
    client_org_code: str | None = None
    vendor_id: uuid.UUID | None = None
    vendor_is_active: bool = True
    vendor_code: str | None = None
    vendor_name: str | None = None
    loan_id: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None

    @property
    def is_super_admin(self) -> bool:
        return RoleCode.SUPER_ADMIN.value in self.roles

    @property
    def is_platform_staff(self) -> bool:
        return self.scope == RoleScope.PLATFORM

    @property
    def is_client_org_user(self) -> bool:
        return (
            not self.is_platform_staff
            and self.claimant_org_id is not None
            and RoleCode.CLAIMANT.value in self.roles
        )

    @property
    def effective_permissions(self) -> set[str]:
        if self.is_client_org_user and self.client_org_role:
            try:
                sub_role = ClientOrgRole(self.client_org_role)
                return CLIENT_ORG_ROLE_PERMISSIONS[sub_role] | self.delegated_permissions
            except ValueError:
                return set()
        return self.permissions | self.delegated_permissions

    @property
    def primary_role(self) -> str:
        priority = [r.value for r in RoleCode]
        for code in priority:
            if code in self.roles:
                return code
        return next(iter(self.roles), "UNKNOWN")

    @property
    def is_courier_vendor(self) -> bool:
        return (
            not self.is_platform_staff
            and self.vendor_id is not None
            and RoleCode.COURIER_VENDOR.value in self.roles
        )

    def has_permission(self, permission_code: str) -> bool:
        if self.is_super_admin:
            return True
        return permission_code in self.effective_permissions

    def has_any_role(self, *role_codes: RoleCode | str) -> bool:
        allowed = {r.value if isinstance(r, RoleCode) else r for r in role_codes}
        return bool(self.roles & allowed)


PrincipalLoader = Callable[[dict, Request], Awaitable[AuthenticatedPrincipal | None]]
_principal_loader: PrincipalLoader | None = None


def register_principal_loader(loader: PrincipalLoader) -> None:
    """Registered during startup to load fresh user/roles/delegations from PostgreSQL."""
    global _principal_loader
    _principal_loader = loader


def extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedPrincipal:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AuthenticationError("Missing Bearer authentication token.")

    payload = decode_access_token(credentials.credentials)

    if await is_token_blacklisted(payload["jti"]):
        raise TokenRevokedError()

    if _principal_loader is None:
        raise AuthenticationError(
            "Identity provider loader not initialized yet.",
            code="AUTH_NOT_CONFIGURED",
        )

    principal = await _principal_loader(payload, request)
    if principal is None:
        raise AuthenticationError("Account no longer exists.", code="USER_NOT_FOUND")
    if principal.status != UserStatus.ACTIVE:
        raise ForbiddenError(f"Account is {principal.status.value}.", code="ACCOUNT_INACTIVE")
    if principal.claimant_org_id is not None and not principal.client_org_is_active:
        raise ForbiddenError(
            "Your organization account is currently inactive. Please contact IIDRC support.",
            code="ORG_INACTIVE",
        )
    if principal.vendor_id is not None and not principal.vendor_is_active:
        raise ForbiddenError(
            "Your courier vendor account is currently inactive. Please contact IIDRC support.",
            code="VENDOR_INACTIVE",
        )
    if int(payload.get("ver", -1)) != principal.token_version:
        raise TokenRevokedError("Session invalidated due to security change or promotion.")

    principal.jti = payload["jti"]
    principal.ip_address = extract_client_ip(request)
    principal.user_agent = request.headers.get("User-Agent")
    return principal


def require_permission(permission_code: str):
    async def _dependency(
        principal: AuthenticatedPrincipal = Depends(get_current_principal),
    ) -> AuthenticatedPrincipal:
        if not principal.has_permission(permission_code):
            raise ForbiddenError(f"Missing required permission: {permission_code}")
        return principal

    return _dependency


def require_any_permission(*permission_codes: str):
    async def _dependency(
        principal: AuthenticatedPrincipal = Depends(get_current_principal),
    ) -> AuthenticatedPrincipal:
        if not any(principal.has_permission(code) for code in permission_codes):
            raise ForbiddenError("Insufficient permissions for this action.")
        return principal

    return _dependency


def require_client_permission(permission_code: str):
    """Restricts a route strictly to active, org-bound client users holding the sub-role permission."""

    async def _dependency(
        principal: AuthenticatedPrincipal = Depends(get_current_principal),
    ) -> AuthenticatedPrincipal:
        if not principal.is_client_org_user:
            raise ForbiddenError(
                "This endpoint is restricted to onboarded organization users.",
                code="CLIENT_ORG_REQUIRED",
            )
        if not principal.has_permission(permission_code):
            raise ForbiddenError(f"Missing required client permission: {permission_code}")
        return principal

    return _dependency


def require_roles(*role_codes: RoleCode | str):
    async def _dependency(
        principal: AuthenticatedPrincipal = Depends(get_current_principal),
    ) -> AuthenticatedPrincipal:
        if not principal.has_any_role(*role_codes):
            raise ForbiddenError("Your role is not authorized to access this resource.")
        return principal

    return _dependency


def ensure_can_access_case(
    principal: AuthenticatedPrincipal,
    *,
    is_assigned_manager: bool = False,
    is_assigned_arbitrator: bool = False,
    arbitrator_vault_unlocked: bool = False,
    claimant_org_id: uuid.UUID | None = None,
    case_loan_id: str | None = None,
    allow_pre_declaration_arbitrator: bool = False,
) -> None:
    """Object-level anti-IDOR guard enforcing role isolation and the Section 12(1) Neutrality Gate."""
    if principal.is_super_admin or principal.has_permission("cases:read:all"):
        return
    if principal.has_any_role(RoleCode.CASE_MANAGER) and is_assigned_manager:
        return
    if principal.has_any_role(RoleCode.ARBITRATOR) and is_assigned_arbitrator:
        if not arbitrator_vault_unlocked and not allow_pre_declaration_arbitrator:
            raise NeutralityGateError()
        return
    if (
        principal.has_any_role(RoleCode.CLAIMANT)
        and principal.claimant_org_id is not None
        and claimant_org_id == principal.claimant_org_id
    ):
        return
    if (
        principal.has_any_role(RoleCode.RESPONDENT)
        and principal.loan_id is not None
        and case_loan_id == principal.loan_id
    ):
        return
    raise ForbiddenError("You are not authorized to access this case.", code="CASE_ACCESS_DENIED")


def ensure_can_view_document(principal: AuthenticatedPrincipal, *, visibility: str) -> None:
    if visibility.upper() == "INTERNAL" and not principal.has_permission("vault:docs:read:internal"):
        raise ForbiddenError("Internal staff documents are not accessible to case parties.")

def require_vendor_permission(permission_code: str):
    """Restricts a route strictly to active, vendor-bound courier portal users."""

    async def _dependency(
        principal: AuthenticatedPrincipal = Depends(get_current_principal),
    ) -> AuthenticatedPrincipal:
        if not principal.is_courier_vendor:
            raise ForbiddenError(
                "This endpoint is restricted to onboarded courier vendor operators.",
                code="COURIER_VENDOR_REQUIRED",
            )
        if not principal.has_permission(permission_code):
            raise ForbiddenError(f"Missing required vendor permission: {permission_code}")
        return principal

    return _dependency