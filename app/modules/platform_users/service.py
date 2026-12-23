import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.id_generator import next_staff_code
from app.core.rbac import (
    AuthenticatedPrincipal,
    ClientOrgRole,
    RoleCode,
    RoleScope,
    UserStatus,
)
from app.core.security import generate_temporary_password, get_password_hash
from app.core.time_utils import utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import (
    RequestMeta,
    is_debug_delivery_enabled,
    load_user_role_codes,
    revoke_all_user_refresh_tokens,
    validate_new_password_or_raise,
)
from app.modules.cases.models import Case, CaseManagerAssignment, CaseParty
from app.modules.platform_users.models import (
    ArbitratorProfile,
    ClientOrg,
    ClientOrgType,
    EmpanelmentStatus,
)
from app.modules.platform_users.schemas import (
    ArbitratorCreateRequest,
    ArbitratorCreateResponse,
    ArbitratorDetailResponse,
    ArbitratorItem,
    ArbitratorListResponse,
    ArbitratorUpdateRequest,
    ClaimantOrgUserAttachRequest,
    ClaimantOrgUserAttachResponse,
    ClaimantOrgUserUpdateRequest,
    ClaimantOrgUserUpdateResponse,
    ClientAssignedManagerBrief,
    ClientOrgCreateRequest,
    ClientOrgDetailResponse,
    ClientOrgItem,
    ClientOrgListResponse,
    ClientOrgUpdateRequest,
    ClientOrgUserBrief,
    ClientSelfOrgResponse,
    ClientTeamListResponse,
    ClientTeamMemberItem,
    RespondentDirectoryItem,
    RespondentListResponse,
)


@dataclass(slots=True)
class WelcomeEmailDispatch:
    kwargs: dict[str, Any]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_opt(value: str | None) -> str | None:
    if value is None:
        return None
    s = value.strip()
    return s if s else None


def _build_org_item(org: ClientOrg, user_count: int, case_count: int) -> ClientOrgItem:
    return ClientOrgItem(
        id=org.id,
        code=org.code,
        name=org.name,
        org_type=ClientOrgType(org.org_type),
        gstin=org.gstin,
        pan=org.pan,
        cin=org.cin,
        city=org.city,
        state=org.state,
        primary_contact_name=org.primary_contact_name,
        primary_contact_email=org.primary_contact_email,
        primary_contact_phone=org.primary_contact_phone,
        serial_prefix=org.serial_prefix,
        is_active=org.is_active,
        user_count=user_count,
        case_count=case_count,
        created_at=org.created_at,
        updated_at=org.updated_at,
    )


def _build_arbitrator_item(user: User, profile: ArbitratorProfile | None) -> ArbitratorItem:
    return ArbitratorItem(
        user_id=user.id,
        profile_id=profile.id if profile else None,
        email=user.email,
        full_name=user.full_name,
        phone=user.phone,
        staff_code=user.staff_code,
        user_status=UserStatus(user.status),
        expertise_tags=list(profile.expertise_tags or []) if profile else [],
        qualification=profile.qualification if profile else None,
        bar_council_no=profile.bar_council_no if profile else None,
        years_experience=profile.years_experience if profile else None,
        city=profile.city if profile else None,
        state=profile.state if profile else None,
        languages=list(profile.languages or ["English"]) if profile else ["English"],
        empanelment_status=(
            EmpanelmentStatus(profile.empanelment_status)
            if profile
            else EmpanelmentStatus.ACTIVE
        ),
        max_active_cases=profile.max_active_cases if profile else 30,
        is_active=profile.is_active if profile else True,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


async def _org_counts(
    db: AsyncSession, org_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, int], dict[uuid.UUID, int]]:
    if not org_ids:
        return {}, {}
    u_rows = await db.execute(
        select(User.claimant_org_id, func.count(User.id))
        .where(User.claimant_org_id.in_(org_ids))
        .group_by(User.claimant_org_id)
    )
    c_rows = await db.execute(
        select(Case.claimant_org_id, func.count(Case.id))
        .where(Case.claimant_org_id.in_(org_ids), Case.is_deleted.is_(False))
        .group_by(Case.claimant_org_id)
    )
    return (
        {oid: int(cnt) for oid, cnt in u_rows.all() if oid is not None},
        {oid: int(cnt) for oid, cnt in c_rows.all() if oid is not None},
    )


# ---------------------------------------------------------------------------
# 1. Claimant Organizations
# ---------------------------------------------------------------------------


async def create_claimant_org(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: ClientOrgCreateRequest,
    meta: RequestMeta,
) -> ClientOrgDetailResponse:
    dup_code = (
        await db.execute(
            select(ClientOrg.id).where(func.upper(ClientOrg.code) == payload.code).limit(1)
        )
    ).scalar_one_or_none()
    if dup_code is not None:
        raise ConflictError(
            f"Organization code '{payload.code}' already exists.",
            code="ORG_CODE_EXISTS",
        )

    if payload.gstin:
        dup_gstin = (
            await db.execute(
                select(ClientOrg.id).where(func.upper(ClientOrg.gstin) == payload.gstin).limit(1)
            )
        ).scalar_one_or_none()
        if dup_gstin is not None:
            raise ConflictError(
                f"Organization with GSTIN '{payload.gstin}' already exists.",
                code="ORG_GSTIN_EXISTS",
            )

    org = ClientOrg(
        code=payload.code,
        name=payload.name,
        org_type=payload.org_type.value,
        gstin=payload.gstin,
        pan=payload.pan,
        cin=payload.cin,
        registered_address=_clean_opt(payload.registered_address),
        city=_clean_opt(payload.city),
        state=_clean_opt(payload.state),
        pincode=_clean_opt(payload.pincode),
        primary_contact_name=_clean_opt(payload.primary_contact_name),
        primary_contact_email=(
            str(payload.primary_contact_email).strip().lower()
            if payload.primary_contact_email
            else None
        ),
        primary_contact_phone=payload.primary_contact_phone,
        serial_prefix=payload.serial_prefix or payload.code,
        mis_recipient_emails=list(payload.mis_recipient_emails),
        is_active=True,
        created_by_id=principal.user_id,
    )
    db.add(org)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "Organization with this code or GSTIN already exists.",
            code="ORG_CONFLICT",
        ) from exc

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CLIENT_ORG",
            entity_id=str(org.id),
            action="CLIENT_ORG_CREATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "code": org.code,
                "name": org.name,
                "org_type": org.org_type,
                "serial_prefix": org.serial_prefix,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(org)

    return ClientOrgDetailResponse(
        **_build_org_item(org, 0, 0).model_dump(),
        registered_address=org.registered_address,
        pincode=org.pincode,
        mis_recipient_emails=list(org.mis_recipient_emails or []),
        created_by_id=org.created_by_id,
        users=[],
    )


async def list_claimant_orgs(
    db: AsyncSession,
    *,
    search: str | None = None,
    org_type: ClientOrgType | None = None,
    is_active: bool | None = None,
    limit: int = 25,
    offset: int = 0,
) -> ClientOrgListResponse:
    filters = []
    if search and search.strip():
        pat = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                ClientOrg.name.ilike(pat, escape="\\"),
                ClientOrg.code.ilike(pat, escape="\\"),
                ClientOrg.gstin.ilike(pat, escape="\\"),
            )
        )
    if org_type is not None:
        filters.append(ClientOrg.org_type == org_type.value)
    if is_active is not None:
        filters.append(ClientOrg.is_active.is_(is_active))

    total = int((await db.execute(select(func.count(ClientOrg.id)).where(*filters))).scalar_one())
    orgs = (
        (
            await db.execute(
                select(ClientOrg)
                .where(*filters)
                .order_by(ClientOrg.created_at.desc(), ClientOrg.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    u_counts, c_counts = await _org_counts(db, [o.id for o in orgs])
    items = [
        _build_org_item(o, u_counts.get(o.id, 0), c_counts.get(o.id, 0))
        for o in orgs
    ]
    return ClientOrgListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_claimant_org_detail(
    db: AsyncSession, *, org_id: uuid.UUID
) -> ClientOrgDetailResponse:
    org = await db.get(ClientOrg, org_id)
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    users = (
        (
            await db.execute(
                select(User)
                .where(User.claimant_org_id == org.id)
                .order_by(User.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    case_count = int(
        (
            await db.execute(
                select(func.count(Case.id)).where(
                    Case.claimant_org_id == org.id, Case.is_deleted.is_(False)
                )
            )
        ).scalar_one()
    )

    return ClientOrgDetailResponse(
        **_build_org_item(org, len(users), case_count).model_dump(),
        registered_address=org.registered_address,
        pincode=org.pincode,
        mis_recipient_emails=list(org.mis_recipient_emails or []),
        created_by_id=org.created_by_id,
        users=[
            ClientOrgUserBrief(
                id=u.id,
                email=u.email,
                full_name=u.full_name,
                phone=u.phone,
                staff_code=u.staff_code,
                client_org_role=(
                    ClientOrgRole(u.client_org_role) if u.client_org_role else None
                ),
                status=UserStatus(u.status),
                last_login_at=u.last_login_at,
                created_at=u.created_at,
            )
            for u in users
        ],
    )


async def update_claimant_org(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    org_id: uuid.UUID,
    payload: ClientOrgUpdateRequest,
    meta: RequestMeta,
) -> ClientOrgDetailResponse:
    org = (
        await db.execute(select(ClientOrg).where(ClientOrg.id == org_id).with_for_update())
    ).scalar_one_or_none()
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    data = payload.model_dump(exclude_unset=True)
    if not data:
        return await get_claimant_org_detail(db, org_id=org_id)

    old_snapshot: dict[str, Any] = {}
    new_snapshot: dict[str, Any] = {}

    if "gstin" in data and data["gstin"]:
        dup = (
            await db.execute(
                select(ClientOrg.id)
                .where(func.upper(ClientOrg.gstin) == data["gstin"], ClientOrg.id != org.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise ConflictError(
                f"GSTIN '{data['gstin']}' is already assigned to another organization.",
                code="ORG_GSTIN_EXISTS",
            )

    for field_name, new_val in data.items():
        if field_name == "org_type" and new_val is not None:
            new_val = new_val.value
        elif field_name == "primary_contact_email" and new_val is not None:
            new_val = str(new_val).strip().lower()
        elif field_name in {"name", "registered_address", "city", "state", "pincode", "primary_contact_name"}:
            new_val = _clean_opt(new_val)
            if field_name == "name" and not new_val:
                raise ValidationDomainError("Organization name cannot be blank.")
        old_val = getattr(org, field_name)
        if old_val != new_val:
            old_snapshot[field_name] = old_val
            new_snapshot[field_name] = new_val
            setattr(org, field_name, new_val)

    if new_snapshot:
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="CLIENT_ORG",
                entity_id=str(org.id),
                action="CLIENT_ORG_UPDATED",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                actor_role_snapshot=principal.primary_role,
                old_value=old_snapshot,
                new_value=new_snapshot,
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        await db.commit()

    return await get_claimant_org_detail(db, org_id=org_id)


async def attach_or_provision_claimant_user(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    org_id: uuid.UUID,
    payload: ClaimantOrgUserAttachRequest,
    meta: RequestMeta,
) -> tuple[ClaimantOrgUserAttachResponse, WelcomeEmailDispatch | None]:
    org = await db.get(ClientOrg, org_id)
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")
    if not org.is_active:
        raise ValidationDomainError(
            "Cannot attach users to an inactive organization.",
            code="ORG_INACTIVE",
        )

    # Mode A: Link an existing CLAIMANT user
    if payload.existing_user_id is not None:
        user = (
            await db.execute(
                select(User).where(User.id == payload.existing_user_id).with_for_update()
            )
        ).scalar_one_or_none()
        if user is None:
            raise NotFoundError("User not found.", code="USER_NOT_FOUND")

        roles = await load_user_role_codes(db, user.id)
        if RoleCode.CLAIMANT.value not in roles:
            raise ValidationDomainError(
                "Only users holding the CLAIMANT role can be linked to a claimant organization.",
                code="INVALID_USER_ROLE",
            )
        if user.claimant_org_id is not None and user.claimant_org_id != org.id:
            raise ConflictError(
                "User is already linked to a different claimant organization.",
                code="USER_ALREADY_LINKED",
            )

        user.claimant_org_id = org.id
        user.client_org_role = payload.client_org_role.value
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="CLIENT_ORG",
                entity_id=str(org.id),
                action="CLAIMANT_USER_LINKED",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                actor_role_snapshot=principal.primary_role,
                new_value={
                    "user_id": str(user.id),
                    "email": user.email,
                    "org_code": org.code,
                    "client_org_role": user.client_org_role,
                },
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        await db.commit()
        return (
            ClaimantOrgUserAttachResponse(
                user_id=user.id,
                claimant_org_id=org.id,
                email=user.email,
                full_name=user.full_name,
                staff_code=user.staff_code,
                client_org_role=(
                    ClientOrgRole(user.client_org_role) if user.client_org_role else None
                ),
                scope=RoleScope(user.scope),
                status=UserStatus(user.status),
                roles=roles,
                created_new=False,
                message=f"User linked to {org.name}.",
            ),
            None,
        )

    # Mode B: Provision a new CLAIMANT user bound to this org
    email = str(payload.email).strip().lower()
    dup_email = (
        await db.execute(select(User.id).where(func.lower(User.email) == email).limit(1))
    ).scalar_one_or_none()
    if dup_email is not None:
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS")

    claimant_role = (
        await db.execute(select(Role).where(Role.code == RoleCode.CLAIMANT.value))
    ).scalar_one_or_none()
    if claimant_role is None:
        raise ValidationDomainError("System role CLAIMANT is not seeded yet.", code="ROLE_NOT_SEEDED")

    if payload.password is not None:
        validate_new_password_or_raise(payload.password)
        temp_password = payload.password
    else:
        temp_password = generate_temporary_password(14)

    staff_code = await next_staff_code(db, RoleCode.CLAIMANT.value)
    user = User(
        email=email,
        phone=payload.phone,
        full_name=(payload.full_name or "").strip(),
        password_hash=get_password_hash(temp_password),
        staff_code=staff_code,
        claimant_org_id=org.id,
        client_org_role=payload.client_org_role.value,
        scope=RoleScope.CASE_PARTY.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS") from exc

    db.add(UserRole(user_id=user.id, role_id=claimant_role.id, assigned_by_id=principal.user_id))

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CLIENT_ORG",
            entity_id=str(org.id),
            action="CLAIMANT_USER_PROVISIONED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "user_id": str(user.id),
                "email": email,
                "staff_code": staff_code,
                "org_code": org.code,
                "client_org_role": user.client_org_role,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch = WelcomeEmailDispatch(
        kwargs={
            "to_email": email,
            "full_name": user.full_name,
            "org_name": org.name,
            "org_code": org.code,
            "client_org_role": payload.client_org_role.value,
            "staff_code": staff_code,
            "temp_password": temp_password,
            "reference_id": str(user.id),
        }
    )
    return (
        ClaimantOrgUserAttachResponse(
            user_id=user.id,
            claimant_org_id=org.id,
            email=email,
            full_name=user.full_name,
            staff_code=staff_code,
            client_org_role=payload.client_org_role,
            scope=RoleScope.CASE_PARTY,
            status=UserStatus.ACTIVE,
            roles=[RoleCode.CLAIMANT.value],
            created_new=True,
            debug_temporary_password=temp_password if is_debug_delivery_enabled() else None,
            message=f"Claimant account {staff_code} provisioned for {org.name}.",
        ),
        dispatch,
    )


async def update_claimant_org_user(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: ClaimantOrgUserUpdateRequest,
    meta: RequestMeta,
) -> ClaimantOrgUserUpdateResponse:
    org = await db.get(ClientOrg, org_id)
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    user = (
        await db.execute(
            select(User)
            .where(User.id == user_id, User.claimant_org_id == org.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError(
            "User is not linked to this claimant organization.",
            code="ORG_USER_NOT_FOUND",
        )

    now = utcnow()
    sessions_revoked = 0
    old_snap: dict[str, Any] = {}
    new_snap: dict[str, Any] = {}
    clean_reason = _clean_opt(payload.reason)

    if payload.unlink:
        old_snap = {
            "claimant_org_id": str(org.id),
            "client_org_role": user.client_org_role,
        }
        user.claimant_org_id = None
        user.client_org_role = None
        user.token_version = int(user.token_version or 1) + 1
        sessions_revoked = await revoke_all_user_refresh_tokens(db, user.id, now=now)
        new_snap = {"claimant_org_id": None, "client_org_role": None, "unlinked": True}
    else:
        if payload.client_org_role is not None:
            old_snap["client_org_role"] = user.client_org_role
            user.client_org_role = payload.client_org_role.value
            new_snap["client_org_role"] = user.client_org_role
            user.token_version = int(user.token_version or 1) + 1
            sessions_revoked = await revoke_all_user_refresh_tokens(db, user.id, now=now)

        if payload.status is not None:
            old_snap["status"] = user.status
            user.status = payload.status.value
            new_snap["status"] = user.status
            if payload.status != UserStatus.ACTIVE:
                user.token_version = int(user.token_version or 1) + 1
                sessions_revoked += await revoke_all_user_refresh_tokens(db, user.id, now=now)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CLIENT_ORG_USER",
            entity_id=str(user.id),
            action="CLAIMANT_ORG_USER_UPDATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value=old_snap,
            new_value=new_snap,
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(user)

    return ClaimantOrgUserUpdateResponse(
        org_id=org.id,
        user_id=user.id,
        staff_code=user.staff_code,
        email=user.email,
        full_name=user.full_name,
        client_org_role=(
            ClientOrgRole(user.client_org_role) if user.client_org_role else None
        ),
        status=UserStatus(user.status),
        unlinked=bool(payload.unlink),
        sessions_revoked=sessions_revoked,
        message=(
            f"Unlinked {user.full_name} from {org.name}."
            if payload.unlink
            else f"Updated {user.full_name} in {org.name}."
        ),
    )


async def get_client_self_org(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
) -> ClientSelfOrgResponse:
    if principal.claimant_org_id is None:
        raise NotFoundError("No organization bound to this account.", code="ORG_NOT_BOUND")

    org = await db.get(ClientOrg, principal.claimant_org_id)
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    total_cases = int(
        (
            await db.execute(
                select(func.count(Case.id)).where(
                    Case.claimant_org_id == org.id,
                    Case.is_deleted.is_(False),
                )
            )
        ).scalar_one()
    )
    active_cases = int(
        (
            await db.execute(
                select(func.count(Case.id)).where(
                    Case.claimant_org_id == org.id,
                    Case.is_deleted.is_(False),
                    Case.is_archived.is_(False),
                )
            )
        ).scalar_one()
    )

    from app.modules.case_imports.models import (
        BulkCaseFolder,
        BulkFolderStatus,
        CaseImportBatch,
        CaseImportBatchStatus,
        CaseImportSourceType,
    )

    active_folders = int(
        (
            await db.execute(
                select(func.count(BulkCaseFolder.id)).where(
                    BulkCaseFolder.client_org_id == org.id,
                    BulkCaseFolder.status.in_(
                        [BulkFolderStatus.OPEN.value, BulkFolderStatus.ACTIVE.value]
                    ),
                )
            )
        ).scalar_one()
    )
    pending_bulk_requests = int(
        (
            await db.execute(
                select(func.count(CaseImportBatch.id)).where(
                    CaseImportBatch.client_org_id == org.id,
                    CaseImportBatch.source_type == CaseImportSourceType.ORG_REQUEST.value,
                    CaseImportBatch.status.in_(
                        [
                            CaseImportBatchStatus.SUBMITTED.value,
                            CaseImportBatchStatus.PARSING.value,
                            CaseImportBatchStatus.UNDER_REVIEW.value,
                            CaseImportBatchStatus.CHANGES_REQUESTED.value,
                            CaseImportBatchStatus.HAS_ERRORS.value,
                            CaseImportBatchStatus.VALIDATED.value,
                            CaseImportBatchStatus.CONFIRMING.value,
                        ]
                    ),
                )
            )
        ).scalar_one()
    )

    mgr_rows = (
        await db.execute(
            select(
                User.id,
                User.full_name,
                User.staff_code,
                User.email,
                User.phone,
                func.count(func.distinct(Case.id)),
            )
            .join(CaseManagerAssignment, CaseManagerAssignment.case_manager_id == User.id)
            .join(Case, Case.id == CaseManagerAssignment.case_id)
            .where(
                Case.claimant_org_id == org.id,
                Case.is_deleted.is_(False),
                Case.is_archived.is_(False),
                CaseManagerAssignment.is_active.is_(True),
            )
            .group_by(User.id, User.full_name, User.staff_code, User.email, User.phone)
        )
    ).all()

    managers = [
        ClientAssignedManagerBrief(
            user_id=uid,
            full_name=fname,
            staff_code=scode,
            email=em,
            phone=ph,
            department=None,
            designation="Case Manager",
            active_case_count=int(cnt),
        )
        for uid, fname, scode, em, ph, cnt in mgr_rows
    ]

    return ClientSelfOrgResponse(
        id=org.id,
        code=org.code,
        name=org.name,
        org_type=org.org_type,
        gstin=org.gstin,
        city=org.city,
        state=org.state,
        is_active=org.is_active,
        my_client_org_role=(
            ClientOrgRole(principal.client_org_role)
            if principal.client_org_role
            else None
        ),
        total_cases=total_cases,
        active_cases=active_cases,
        active_folders=active_folders,
        pending_bulk_requests=pending_bulk_requests,
        assigned_case_managers=managers,
    )


async def list_client_self_team(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
) -> ClientTeamListResponse:
    if principal.claimant_org_id is None:
        raise NotFoundError("No organization bound to this account.", code="ORG_NOT_BOUND")

    org = await db.get(ClientOrg, principal.claimant_org_id)
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")

    members = (
        (
            await db.execute(
                select(User)
                .where(User.claimant_org_id == org.id)
                .order_by(User.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    items = [
        ClientTeamMemberItem(
            id=m.id,
            email=m.email,
            full_name=m.full_name,
            phone=m.phone,
            staff_code=m.staff_code,
            client_org_role=(
                ClientOrgRole(m.client_org_role) if m.client_org_role else None
            ),
            status=UserStatus(m.status),
            last_login_at=m.last_login_at,
            created_at=m.created_at,
        )
        for m in members
    ]
    return ClientTeamListResponse(
        org_id=org.id,
        org_code=org.code,
        org_name=org.name,
        items=items,
        total=len(items),
    )


# ---------------------------------------------------------------------------
# 2. Arbitrators
# ---------------------------------------------------------------------------


async def create_arbitrator(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: ArbitratorCreateRequest,
    meta: RequestMeta,
) -> tuple[ArbitratorCreateResponse, WelcomeEmailDispatch]:
    email = str(payload.email).strip().lower()
    dup_email = (
        await db.execute(select(User.id).where(func.lower(User.email) == email).limit(1))
    ).scalar_one_or_none()
    if dup_email is not None:
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS")

    arb_role = (
        await db.execute(select(Role).where(Role.code == RoleCode.ARBITRATOR.value))
    ).scalar_one_or_none()
    if arb_role is None:
        raise ValidationDomainError(
            "System role ARBITRATOR is not seeded yet.", code="ROLE_NOT_SEEDED"
        )

    if payload.password is not None:
        validate_new_password_or_raise(payload.password)
        temp_password = payload.password
    else:
        temp_password = generate_temporary_password(14)

    staff_code = await next_staff_code(db, RoleCode.ARBITRATOR.value)
    user = User(
        email=email,
        phone=payload.phone,
        full_name=payload.full_name,
        password_hash=get_password_hash(temp_password),
        staff_code=staff_code,
        scope=RoleScope.CASE_PARTY.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "An account with this email or code already exists.", code="USER_CONFLICT"
        ) from exc

    db.add(UserRole(user_id=user.id, role_id=arb_role.id, assigned_by_id=principal.user_id))

    profile = ArbitratorProfile(
        user_id=user.id,
        expertise_tags=payload.expertise_tags,
        qualification=_clean_opt(payload.qualification),
        bar_council_no=_clean_opt(payload.bar_council_no),
        years_experience=payload.years_experience,
        city=_clean_opt(payload.city),
        state=_clean_opt(payload.state),
        languages=payload.languages or ["English"],
        bio=_clean_opt(payload.bio),
        empanelment_status=payload.empanelment_status.value,
        max_active_cases=payload.max_active_cases,
        is_active=True,
    )
    db.add(profile)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="ARBITRATOR",
            entity_id=str(user.id),
            action="ARBITRATOR_CREATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "email": email,
                "staff_code": staff_code,
                "expertise_tags": payload.expertise_tags,
                "empanelment_status": profile.empanelment_status,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(user)
    await db.refresh(profile)

    dispatch = WelcomeEmailDispatch(
        kwargs={
            "to_email": email,
            "full_name": user.full_name,
            "staff_code": staff_code,
            "role_name": arb_role.name,
            "temp_password": temp_password,
            "reference_id": str(user.id),
        }
    )
    return (
        ArbitratorCreateResponse(
            **_build_arbitrator_item(user, profile).model_dump(),
            bio=profile.bio,
            must_change_password=user.must_change_password,
            updated_at=profile.updated_at,
            debug_temporary_password=temp_password if is_debug_delivery_enabled() else None,
            message=f"Arbitrator {staff_code} empanelled successfully.",
        ),
        dispatch,
    )


async def list_arbitrators(
    db: AsyncSession,
    *,
    search: str | None = None,
    expertise_tag: str | None = None,
    empanelment_status: EmpanelmentStatus | None = None,
    is_active: bool | None = None,
    limit: int = 25,
    offset: int = 0,
) -> ArbitratorListResponse:
    arb_user_ids = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.code == RoleCode.ARBITRATOR.value)
    )
    filters = [User.id.in_(arb_user_ids)]

    if search and search.strip():
        pat = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                User.full_name.ilike(pat, escape="\\"),
                User.email.ilike(pat, escape="\\"),
                User.staff_code.ilike(pat, escape="\\"),
                ArbitratorProfile.bar_council_no.ilike(pat, escape="\\"),
                ArbitratorProfile.city.ilike(pat, escape="\\"),
            )
        )
    if expertise_tag and expertise_tag.strip():
        filters.append(ArbitratorProfile.expertise_tags.contains([expertise_tag.strip()]))
    if empanelment_status is not None:
        filters.append(ArbitratorProfile.empanelment_status == empanelment_status.value)
    if is_active is not None:
        filters.append(ArbitratorProfile.is_active.is_(is_active))

    total = int(
        (
            await db.execute(
                select(func.count(User.id))
                .outerjoin(ArbitratorProfile, ArbitratorProfile.user_id == User.id)
                .where(*filters)
            )
        ).scalar_one()
    )

    rows = (
        await db.execute(
            select(User, ArbitratorProfile)
            .outerjoin(ArbitratorProfile, ArbitratorProfile.user_id == User.id)
            .where(*filters)
            .order_by(User.created_at.desc(), User.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    items = [_build_arbitrator_item(u, p) for u, p in rows]
    return ArbitratorListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_arbitrator_detail(
    db: AsyncSession, *, user_id: uuid.UUID
) -> ArbitratorDetailResponse:
    row = (
        await db.execute(
            select(User, ArbitratorProfile)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .outerjoin(ArbitratorProfile, ArbitratorProfile.user_id == User.id)
            .where(User.id == user_id, Role.code == RoleCode.ARBITRATOR.value)
            .limit(1)
        )
    ).first()
    if row is None:
        raise NotFoundError("Arbitrator not found.", code="ARBITRATOR_NOT_FOUND")

    user, profile = row
    return ArbitratorDetailResponse(
        **_build_arbitrator_item(user, profile).model_dump(),
        bio=profile.bio if profile else None,
        must_change_password=user.must_change_password,
        updated_at=profile.updated_at if profile else user.updated_at,
    )


async def update_arbitrator(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    user_id: uuid.UUID,
    payload: ArbitratorUpdateRequest,
    meta: RequestMeta,
) -> ArbitratorDetailResponse:
    user = (
        await db.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(User.id == user_id, Role.code == RoleCode.ARBITRATOR.value)
            .with_for_update(of=User)
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("Arbitrator not found.", code="ARBITRATOR_NOT_FOUND")

    data = payload.model_dump(exclude_unset=True)
    if not data:
        return await get_arbitrator_detail(db, user_id=user_id)

    profile = (
        await db.execute(
            select(ArbitratorProfile)
            .where(ArbitratorProfile.user_id == user.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if profile is None:
        profile = ArbitratorProfile(user_id=user.id)
        db.add(profile)
        await db.flush()

    old_snapshot: dict[str, Any] = {}
    new_snapshot: dict[str, Any] = {}

    if "full_name" in data and data["full_name"] is not None:
        cleaned = data["full_name"].strip()
        if cleaned != user.full_name:
            old_snapshot["full_name"] = user.full_name
            new_snapshot["full_name"] = cleaned
            user.full_name = cleaned
    if "phone" in data:
        if data["phone"] != user.phone:
            old_snapshot["phone"] = user.phone
            new_snapshot["phone"] = data["phone"]
            user.phone = data["phone"]

    profile_fields = {
        "expertise_tags",
        "qualification",
        "bar_council_no",
        "years_experience",
        "city",
        "state",
        "languages",
        "bio",
        "empanelment_status",
        "max_active_cases",
        "is_active",
    }
    for fname in profile_fields & set(data.keys()):
        new_val = data[fname]
        if fname == "empanelment_status" and new_val is not None:
            new_val = new_val.value
        elif fname in {"qualification", "bar_council_no", "city", "state", "bio"}:
            new_val = _clean_opt(new_val)
        old_val = getattr(profile, fname)
        if old_val != new_val:
            old_snapshot[fname] = old_val
            new_snapshot[fname] = new_val
            setattr(profile, fname, new_val)

    if new_snapshot:
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="ARBITRATOR",
                entity_id=str(user.id),
                action="ARBITRATOR_UPDATED",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                actor_role_snapshot=principal.primary_role,
                old_value=old_snapshot,
                new_value=new_snapshot,
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        await db.commit()

    return await get_arbitrator_detail(db, user_id=user_id)


# ---------------------------------------------------------------------------
# 3. Respondents (Read-Only Directory)
# ---------------------------------------------------------------------------


async def list_respondents(
    db: AsyncSession,
    *,
    search: str | None = None,
    status: UserStatus | None = None,
    limit: int = 25,
    offset: int = 0,
) -> RespondentListResponse:
    resp_user_ids = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.code == RoleCode.RESPONDENT.value)
    )
    filters = [User.id.in_(resp_user_ids)]

    if search and search.strip():
        pat = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                User.loan_id.ilike(pat, escape="\\"),
                User.full_name.ilike(pat, escape="\\"),
                User.email.ilike(pat, escape="\\"),
                User.phone.ilike(pat, escape="\\"),
            )
        )
    if status is not None:
        filters.append(User.status == status.value)

    total = int((await db.execute(select(func.count(User.id)).where(*filters))).scalar_one())
    users = (
        (
            await db.execute(
                select(User)
                .where(*filters)
                .order_by(User.created_at.desc(), User.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    uids = [u.id for u in users]
    case_counts: dict[uuid.UUID, int] = {}
    if uids:
        rows = await db.execute(
            select(CaseParty.user_id, func.count(func.distinct(CaseParty.case_id)))
            .join(Case, Case.id == CaseParty.case_id)
            .where(CaseParty.user_id.in_(uids), Case.is_deleted.is_(False))
            .group_by(CaseParty.user_id)
        )
        case_counts = {uid: int(cnt) for uid, cnt in rows.all() if uid is not None}

    items = [
        RespondentDirectoryItem(
            user_id=u.id,
            loan_id=u.loan_id,
            full_name=u.full_name,
            email=u.email,
            phone=u.phone,
            status=UserStatus(u.status),
            case_count=case_counts.get(u.id, 0),
            last_login_at=u.last_login_at,
            created_at=u.created_at,
        )
        for u in users
    ]
    return RespondentListResponse(items=items, total=total, limit=limit, offset=offset)