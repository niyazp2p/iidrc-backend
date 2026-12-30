"""Async CRUD, preview, and versioning service for NoticeTemplate."""

from __future__ import annotations

import copy
import uuid
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.rbac import AuthenticatedPrincipal
from app.modules.mail_merge.models import (
    MailMergeBatch,
    MailMergeBatchStatus,
    NoticeTemplate,
)
from app.modules.mail_merge.renderer import (
    build_alias_lookup,
    canonicalize_key,
    extract_all_template_variables,
    merge_template_snapshot,
    render_all_channels,
    resolve_row_variables,
    validate_channel_configs_security,
)
from app.modules.mail_merge.schemas import (
    NoticeTemplateCreateRequest,
    NoticeTemplateListResponse,
    NoticeTemplatePreviewRequest,
    NoticeTemplatePreviewResponse,
    NoticeTemplateResponse,
    NoticeTemplateUpdateRequest,
)
from app.modules.platform_users.models import ClientOrg

_MUTABLE_ONLY_STATES = {
    MailMergeBatchStatus.DRAFT.value,
    MailMergeBatchStatus.CANCELLED.value,
}


def _normalize_aliases(raw_aliases: dict[str, list[str]] | None) -> dict[str, list[str]]:
    if not raw_aliases:
        return {}
    clean: dict[str, list[str]] = {}
    for k, vals in raw_aliases.items():
        ck = canonicalize_key(k)
        if not ck:
            continue
        items = list(dict.fromkeys(str(v).strip() for v in (vals or []) if str(v).strip()))
        if items:
            clean[ck] = items
    return clean


def _normalize_required_vars(
    explicit: list[str] | None,
    channel_configs: dict[str, Any],
    aliases: dict[str, list[str]],
) -> list[str]:
    extracted = extract_all_template_variables(channel_configs, aliases)
    if not explicit:
        return extracted
    lookup = build_alias_lookup(aliases)
    cleaned = [canonicalize_key(v, lookup) for v in explicit]
    return list(dict.fromkeys([c for c in cleaned if c] + extracted))


def _ensure_template_read_access(
    template: NoticeTemplate, principal: AuthenticatedPrincipal
) -> None:
    if (
        not principal.is_super_admin
        and principal.claimant_org_id is not None
        and template.claimant_org_id is not None
        and template.claimant_org_id != principal.claimant_org_id
    ):
        raise NotFoundError("Notice template not found.", code="TEMPLATE_NOT_FOUND")


async def _get_template_or_404(
    db: AsyncSession, template_id: uuid.UUID, *, for_update: bool = False
) -> NoticeTemplate:
    stmt = select(NoticeTemplate).where(NoticeTemplate.id == template_id)
    if for_update:
        stmt = stmt.with_for_update()
    tpl = (await db.execute(stmt)).scalar_one_or_none()
    if tpl is None:
        raise NotFoundError("Notice template not found.", code="TEMPLATE_NOT_FOUND")
    return tpl


async def _validate_org_if_set(db: AsyncSession, org_id: uuid.UUID | None) -> None:
    if org_id is None:
        return
    org = await db.get(ClientOrg, org_id)
    if org is None:
        raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")


async def _next_template_version(db: AsyncSession, template_code: str) -> int:
    max_ver = int(
        (
            await db.execute(
                select(func.coalesce(func.max(NoticeTemplate.version), 0)).where(
                    NoticeTemplate.template_code == template_code
                )
            )
        ).scalar_one()
        or 0
    )
    return max_ver + 1


async def list_templates(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    stage_no: int | None = None,
    flow_type: str | None = None,
    channel: str | None = None,
    is_active: bool | None = True,
    claimant_org_id: uuid.UUID | None = None,
    include_global: bool = True,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> NoticeTemplateListResponse:
    filters = []
    if stage_no is not None:
        filters.append(NoticeTemplate.stage_no == stage_no)
    if flow_type:
        filters.append(NoticeTemplate.flow_type == flow_type.strip().upper())
    if is_active is not None:
        filters.append(NoticeTemplate.is_active.is_(is_active))
    if channel:
        ch_key = channel.strip().lower()
        filters.append(NoticeTemplate.channel_configs.has_key(ch_key))

    scoped_org_id = claimant_org_id
    if not principal.is_super_admin and principal.claimant_org_id is not None:
        scoped_org_id = principal.claimant_org_id

    if scoped_org_id is not None:
        if include_global:
            filters.append(
                or_(
                    NoticeTemplate.claimant_org_id == scoped_org_id,
                    NoticeTemplate.claimant_org_id.is_(None),
                )
            )
        else:
            filters.append(NoticeTemplate.claimant_org_id == scoped_org_id)

    if search and search.strip():
        pat = f"%{search.strip()}%"
        filters.append(
            or_(
                NoticeTemplate.template_code.ilike(pat),
                NoticeTemplate.name.ilike(pat),
                NoticeTemplate.doc_type.ilike(pat),
            )
        )

    total = int(
        (await db.execute(select(func.count(NoticeTemplate.id)).where(*filters))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(NoticeTemplate)
                .where(*filters)
                .order_by(
                    NoticeTemplate.stage_no.asc(),
                    NoticeTemplate.template_code.asc(),
                    NoticeTemplate.version.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return NoticeTemplateListResponse(
        items=[NoticeTemplateResponse.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_template_detail(
    db: AsyncSession,
    *,
    template_id: uuid.UUID,
    principal: AuthenticatedPrincipal,
) -> NoticeTemplateResponse:
    tpl = await _get_template_or_404(db, template_id)
    _ensure_template_read_access(tpl, principal)
    return NoticeTemplateResponse.model_validate(tpl)


async def create_template(
    db: AsyncSession,
    *,
    payload: NoticeTemplateCreateRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> NoticeTemplateResponse:
    await _validate_org_if_set(db, payload.claimant_org_id)
    exists = (
        await db.execute(
            select(NoticeTemplate.id).where(
                NoticeTemplate.template_code == payload.template_code,
                NoticeTemplate.version == 1,
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError(
            f"Template code '{payload.template_code}' already exists. Use PATCH or /new-version to iterate.",
            code="TEMPLATE_CODE_EXISTS",
        )

    cfg_dict = payload.channel_configs.model_dump(mode="json", exclude_none=True)
    sec_issues = validate_channel_configs_security(cfg_dict)
    if sec_issues:
        raise ValidationDomainError("; ".join(sec_issues), code="UNSAFE_TEMPLATE_HTML")

    aliases = _normalize_aliases(payload.variable_aliases)
    req_vars = _normalize_required_vars(payload.required_variables, cfg_dict, aliases)
    requires_pdf = bool(
        payload.requires_pdf or ((cfg_dict.get("pdf") or {}).get("requires_attachment"))
    )

    tpl = NoticeTemplate(
        template_code=payload.template_code,
        version=1,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        flow_type=payload.flow_type.value,
        stage_no=payload.stage_no,
        doc_type=payload.doc_type,
        claimant_org_id=payload.claimant_org_id,
        channel_configs=cfg_dict,
        required_variables=req_vars,
        variable_aliases=aliases,
        requires_pdf=requires_pdf,
        is_active=payload.is_active,
        created_by_id=actor.user_id,
    )
    db.add(tpl)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="notice_template",
            entity_id=str(tpl.id),
            action="NOTICE_TEMPLATE_CREATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "template_code": tpl.template_code,
                "version": tpl.version,
                "stage_no": tpl.stage_no,
                "doc_type": tpl.doc_type,
                "channels": list(cfg_dict.keys()),
                "required_variables": req_vars,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(tpl)
    return NoticeTemplateResponse.model_validate(tpl)


async def update_template(
    db: AsyncSession,
    *,
    template_id: uuid.UUID,
    payload: NoticeTemplateUpdateRequest,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> NoticeTemplateResponse:
    """
    Metadata edits update in place. Content/structural edits on a template already referenced
    by a non-DRAFT mail-merge batch automatically mint a new version to protect history.
    """
    tpl = await _get_template_or_404(db, template_id, for_update=True)
    _ensure_template_read_access(tpl, actor)

    data = payload.model_dump(exclude_unset=True)
    if not data:
        return NoticeTemplateResponse.model_validate(tpl)

    content_fields = {
        "stage_no",
        "doc_type",
        "channel_configs",
        "required_variables",
        "variable_aliases",
        "requires_pdf",
    }
    touches_content = bool(content_fields & set(data.keys()))

    has_locked_refs = False
    if touches_content:
        ref_id = (
            await db.execute(
                select(MailMergeBatch.id)
                .where(
                    MailMergeBatch.template_id == tpl.id,
                    MailMergeBatch.status.notin_(list(_MUTABLE_ONLY_STATES)),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        has_locked_refs = ref_id is not None

    new_cfg = (
        payload.channel_configs.model_dump(mode="json", exclude_none=True)
        if payload.channel_configs is not None
        else copy.deepcopy(tpl.channel_configs or {})
    )
    sec_issues = validate_channel_configs_security(new_cfg)
    if sec_issues:
        raise ValidationDomainError("; ".join(sec_issues), code="UNSAFE_TEMPLATE_HTML")

    new_aliases = (
        _normalize_aliases(payload.variable_aliases)
        if payload.variable_aliases is not None
        else copy.deepcopy(tpl.variable_aliases or {})
    )
    explicit_req = (
        payload.required_variables
        if payload.required_variables is not None
        else (tpl.required_variables if "channel_configs" not in data else None)
    )
    new_req_vars = _normalize_required_vars(explicit_req, new_cfg, new_aliases)
    new_requires_pdf = (
        bool(payload.requires_pdf)
        if payload.requires_pdf is not None
        else bool(tpl.requires_pdf or (new_cfg.get("pdf") or {}).get("requires_attachment"))
    )

    if has_locked_refs:
        next_ver = await _next_template_version(db, tpl.template_code)
        cloned = NoticeTemplate(
            template_code=tpl.template_code,
            version=next_ver,
            name=(payload.name.strip() if payload.name else tpl.name),
            description=(
                payload.description.strip()
                if payload.description is not None
                else tpl.description
            ),
            flow_type=(payload.flow_type.value if payload.flow_type else tpl.flow_type),
            stage_no=(payload.stage_no if payload.stage_no is not None else tpl.stage_no),
            doc_type=(payload.doc_type if payload.doc_type else tpl.doc_type),
            claimant_org_id=tpl.claimant_org_id,
            channel_configs=new_cfg,
            required_variables=new_req_vars,
            variable_aliases=new_aliases,
            requires_pdf=new_requires_pdf,
            is_active=(payload.is_active if payload.is_active is not None else True),
            created_by_id=actor.user_id,
        )
        db.add(cloned)
        await db.flush()
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="notice_template",
                entity_id=str(cloned.id),
                action="NOTICE_TEMPLATE_AUTO_VERSIONED",
                actor_id=actor.user_id,
                actor_staff_code_snapshot=actor.staff_code,
                actor_role_snapshot=actor.primary_role,
                old_value={"source_template_id": str(tpl.id), "source_version": tpl.version},
                new_value={
                    "template_code": cloned.template_code,
                    "version": cloned.version,
                    "channels": list(new_cfg.keys()),
                },
                ip_address=ip_address,
            ),
        )
        await db.commit()
        await db.refresh(cloned)
        return NoticeTemplateResponse.model_validate(cloned)

    old_snap = {
        "name": tpl.name,
        "stage_no": tpl.stage_no,
        "doc_type": tpl.doc_type,
        "is_active": tpl.is_active,
    }
    if payload.name is not None:
        tpl.name = payload.name.strip()
    if payload.description is not None:
        tpl.description = payload.description.strip() or None
    if payload.flow_type is not None:
        tpl.flow_type = payload.flow_type.value
    if payload.stage_no is not None:
        tpl.stage_no = payload.stage_no
    if payload.doc_type is not None:
        tpl.doc_type = payload.doc_type
    if payload.is_active is not None:
        tpl.is_active = payload.is_active

    tpl.channel_configs = new_cfg
    tpl.variable_aliases = new_aliases
    tpl.required_variables = new_req_vars
    tpl.requires_pdf = new_requires_pdf

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="notice_template",
            entity_id=str(tpl.id),
            action="NOTICE_TEMPLATE_UPDATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            old_value=old_snap,
            new_value={
                "name": tpl.name,
                "stage_no": tpl.stage_no,
                "doc_type": tpl.doc_type,
                "is_active": tpl.is_active,
                "channels": list(new_cfg.keys()),
                "required_variables": new_req_vars,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(tpl)
    return NoticeTemplateResponse.model_validate(tpl)


async def clone_new_template_version(
    db: AsyncSession,
    *,
    template_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> NoticeTemplateResponse:
    source = await _get_template_or_404(db, template_id)
    _ensure_template_read_access(source, actor)
    next_ver = await _next_template_version(db, source.template_code)

    cloned = NoticeTemplate(
        template_code=source.template_code,
        version=next_ver,
        name=source.name,
        description=source.description,
        flow_type=source.flow_type,
        stage_no=source.stage_no,
        doc_type=source.doc_type,
        claimant_org_id=source.claimant_org_id,
        channel_configs=copy.deepcopy(source.channel_configs or {}),
        required_variables=list(source.required_variables or []),
        variable_aliases=copy.deepcopy(source.variable_aliases or {}),
        requires_pdf=source.requires_pdf,
        is_active=True,
        created_by_id=actor.user_id,
    )
    db.add(cloned)
    await db.flush()
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="notice_template",
            entity_id=str(cloned.id),
            action="NOTICE_TEMPLATE_VERSION_CLONED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            old_value={"source_template_id": str(source.id), "source_version": source.version},
            new_value={"template_code": cloned.template_code, "version": cloned.version},
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(cloned)
    return NoticeTemplateResponse.model_validate(cloned)


async def preview_template(
    db: AsyncSession,
    *,
    template_id: uuid.UUID,
    payload: NoticeTemplatePreviewRequest,
    principal: AuthenticatedPrincipal,
) -> NoticeTemplatePreviewResponse:
    tpl = await _get_template_or_404(db, template_id)
    _ensure_template_read_access(tpl, principal)

    overrides_dict = (
        payload.channel_overrides.model_dump(mode="json", exclude_none=True)
        if payload.channel_overrides is not None
        else None
    )
    merged_cfg = merge_template_snapshot(tpl.channel_configs or {}, overrides_dict)
    context = resolve_row_variables(
        raw_data=payload.sample_vars,
        extra_aliases=tpl.variable_aliases or {},
    )
    rendered = render_all_channels(
        merged_cfg,
        context,
        required_variables=tpl.required_variables or None,
        extra_aliases=tpl.variable_aliases or {},
        strict_required=False,
    )
    error_msgs = [f"{e['field']}: {e['message']}" for e in rendered.errors]
    return NoticeTemplatePreviewResponse(
        template_id=tpl.id,
        template_code=tpl.template_code,
        extracted_variables=rendered.extracted_variables,
        missing_variables=rendered.missing_variables,
        rendered_email_subject=rendered.email_subject,
        rendered_email_html=rendered.email_html,
        rendered_email_text=rendered.email_text,
        rendered_pdf_body=rendered.pdf_body,
        rendered_sms_body=rendered.sms_body,
        rendered_whatsapp_body=rendered.whatsapp_body,
        warnings=list(dict.fromkeys(rendered.warnings + error_msgs)),
    )
