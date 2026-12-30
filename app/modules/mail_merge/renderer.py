"""Mixed-dialect mail-merge renderer, column auto-mapper, and channel validators."""

from __future__ import annotations

import copy
import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from jinja2 import Undefined, meta
from jinja2.sandbox import SandboxedEnvironment

# Sandboxed environments prevent arbitrary attribute/code execution inside templates.
_HTML_ENV = SandboxedEnvironment(autoescape=True, undefined=Undefined)
_TEXT_ENV = SandboxedEnvironment(autoescape=False, undefined=Undefined)

# Plain variable expressions inside {{ ... }} (skips filters/pipes/numeric WhatsApp slots {{1}})
_DOUBLE_BRACE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_ ]*?)\s*\}\}")
# Single-brace legacy tokens like {Loan_ID}, skipping {{...}}, {#...#}, {%...%}, and CSS blocks
_SINGLE_BRACE_VAR_RE = re.compile(
    r"(?<!\{)\{(?![\{#%])\s*([A-Za-z][A-Za-z0-9_ ]{0,62}?)\s*(?<![\}#%])\}(?!\})"
)
# TRAI DLT typed placeholders (Nov 2025 direction) + legacy generic tokens
_DLT_TOKEN_RE = re.compile(
    r"\{#(numeric|alphanumeric|url|urlott|cbn|email|var)#\}|##(var\d+)##",
    re.IGNORECASE,
)
# WhatsApp positional params {{1}}, {{2}}, ...
_WA_POS_RE = re.compile(r"\{\{\s*(\d+)\s*\}\}")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)
_NUMERIC_RE = re.compile(r"^\d+(?:\.\d+)?$")
_CBN_RE = re.compile(r"^\+?\d[\d\-]{6,14}$")
_DANGEROUS_HTML_RE = re.compile(
    r"<\s*script\b|javascript\s*:|\bon(?:error|load|click|mouseover)\s*=",
    re.IGNORECASE,
)

# Canonical variable key -> common Excel / legacy template aliases
DEFAULT_VARIABLE_ALIASES: dict[str, list[str]] = {
    "borrower_name": [
        "name_of_the_borrower",
        "name_of_borrower",
        "borrowers_name",
        "borrower",
        "respondent_name",
        "respondent_full_name",
        "full_name",
        "name",
    ],
    "borrower_email": [
        "borrowers_email",
        "borrower_email_id",
        "borrowers_email_id",
        "respondent_email",
        "email_id",
        "email",
    ],
    "borrower_phone": [
        "borrowers_number",
        "borrower_number",
        "borrowers_phone",
        "borrower_phone",
        "borrowers_mobile",
        "borrower_mobile",
        "respondent_phone",
        "mobile",
        "phone",
        "contact_number",
    ],
    "borrower_address": [
        "borrowers_address",
        "borrower_address",
        "respondent_address",
        "address",
        "postal_address",
    ],
    "loan_id": [
        "loan_number",
        "loan_no",
        "loan_account_no",
        "loan_account_number",
        "lan",
        "case_ref_id",
        "case_ref",
        "case_ref_no",
        "case_reference_id",
        "loan_id_test",
    ],
    "case_no": ["case_number", "docket_no", "iidrc_case_no"],
    "claimant_name": [
        "client_name",
        "bank_name",
        "lender_name",
        "nbfc_name",
        "org_name",
        "organization_name",
    ],
    "claim_amount": [
        "claim_amount_inr",
        "notice_amount",
        "amount",
        "outstanding_amount",
        "total_due",
        "dues_amount",
    ],
    "interest_rate": ["roi", "rate_of_interest", "interest"],
    "agreement_date": ["loan_agreement_date", "sanction_date"],
    "default_date": ["npa_date", "default_date_yyyy_mm_dd", "date_of_default"],
    "notice_date": ["date_of_notice", "issue_date", "letter_date"],
    "due_date": ["response_due_date", "deadline_date", "last_date"],
    "payment_link": ["pay_link", "settlement_link", "portal_payment_link"],
    "portal_link": [
        "login_link",
        "case_url",
        "case_portal_url",
        "meeting_link",
        "hearing_link",
    ],
    "arbitrator_name": [
        "neutral_name",
        "sole_arbitrator",
        "conciliator_name",
        "mediator_name",
    ],
    "case_manager_name": ["cm_name", "coordinator_name"],
    "hearing_date": ["session_date", "camp_date", "scheduled_date"],
    "hearing_time": ["session_time", "camp_time", "scheduled_time"],
    "stage_no": ["stage", "stage_number"],
    "co_borrower_1_name": [
        "name_of_the_co_borrower_1",
        "name_of_co_borrower_1",
        "co_borrower_name",
        "co_borrower_1",
    ],
}

_SMS_DEFAULT_MAX_LEN: dict[str, int] = {
    "numeric": 30,
    "alphanumeric": 40,
    "url": 120,
    "urlott": 120,
    "cbn": 20,
    "email": 80,
    "legacy_var": 60,
}


@dataclass(slots=True)
class RenderedChannels:
    extracted_variables: list[str] = field(default_factory=list)
    missing_variables: list[str] = field(default_factory=list)
    email_subject: str | None = None
    email_html: str | None = None
    email_text: str | None = None
    pdf_header_title: str | None = None
    pdf_body: str | None = None
    pdf_footer_text: str | None = None
    sms_body: str | None = None
    whatsapp_body: str | None = None
    whatsapp_payload: dict[str, Any] | None = None
    errors: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _PlainTextExtractor(HTMLParser):
    """Minimal stdlib HTML -> plain-text converter preserving logical line breaks."""

    _SKIP_TAGS = {"script", "style", "head"}
    _BLOCK_BREAK_TAGS = {"p", "div", "tr", "li", "h1", "h2", "h3", "h4", "br", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self._BLOCK_BREAK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        joined = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in joined.splitlines()]
        collapsed = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", collapsed).strip()


def html_to_plain_text(html_body: str) -> str:
    parser = _PlainTextExtractor()
    parser.feed(html_body or "")
    parser.close()
    return html.unescape(parser.get_text())


def normalize_var_key(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    cleaned = cleaned.replace("\u2019", "").replace("'", "").replace("*", "")
    return _NON_ALNUM_RE.sub("_", cleaned).strip("_")


def build_alias_lookup(
    extra_aliases: dict[str, list[str]] | None = None,
) -> dict[str, str]:
    """Builds alias_key -> canonical_key lookup table."""
    lookup: dict[str, str] = {}
    for canonical, aliases in DEFAULT_VARIABLE_ALIASES.items():
        ck = normalize_var_key(canonical)
        lookup[ck] = ck
        for alias in aliases:
            ak = normalize_var_key(alias)
            if ak:
                lookup[ak] = ck

    if extra_aliases:
        for canonical, aliases in extra_aliases.items():
            ck = normalize_var_key(canonical)
            if not ck:
                continue
            lookup[ck] = ck
            for alias in aliases or []:
                ak = normalize_var_key(alias)
                if ak:
                    lookup[ak] = ck
    return lookup


def canonicalize_key(raw: str, alias_lookup: dict[str, str] | None = None) -> str:
    norm = normalize_var_key(raw)
    if not norm:
        return ""
    lookup = alias_lookup if alias_lookup is not None else build_alias_lookup()
    return lookup.get(norm, norm)


def normalize_template_syntax(
    template: str,
    alias_lookup: dict[str, str] | None = None,
) -> str:
    """Converts mixed {{Borrower_Name}}, {{ CM Name }}, and {Loan_ID} tokens to canonical {{ var }}."""
    if not template:
        return ""
    lookup = alias_lookup if alias_lookup is not None else build_alias_lookup()

    def _replace_match(m: re.Match[str]) -> str:
        raw_name = m.group(1).strip()
        canon = canonicalize_key(raw_name, lookup)
        if not canon or canon[0].isdigit():
            return m.group(0)
        return "{{ " + canon + " }}"

    # Pass 1: normalize {{ ... }} simple variable names
    out = _DOUBLE_BRACE_VAR_RE.sub(_replace_match, template)
    # Pass 2: normalize single-brace {Loan_ID} tokens while skipping CSS/DLT/Jinja tags
    out = _SINGLE_BRACE_VAR_RE.sub(_replace_match, out)
    return out


def validate_channel_configs_security(channel_configs: dict[str, Any]) -> list[str]:
    """Blocks raw script tags, javascript: URLs, and inline event handlers in HTML templates."""
    issues: list[str] = []
    email_cfg = channel_configs.get("email") or {}
    html_tpl = email_cfg.get("body_html_template") or ""
    if _DANGEROUS_HTML_RE.search(html_tpl):
        issues.append(
            "email.body_html_template contains disallowed active HTML (<script>, javascript:, or inline event handler)."
        )
    subj_tpl = email_cfg.get("subject_template") or ""
    if "<script" in subj_tpl.lower():
        issues.append("email.subject_template cannot contain <script> tags.")
    return issues


def merge_template_snapshot(
    base_channel_configs: dict[str, Any],
    overrides: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deep-copies base config and merges ONLY email/pdf overrides (SMS/WhatsApp stay locked)."""
    merged = copy.deepcopy(base_channel_configs or {})
    if not overrides:
        return merged
    for editable_channel in ("email", "pdf"):
        override_val = overrides.get(editable_channel)
        if override_val is not None:
            merged[editable_channel] = copy.deepcopy(override_val)
    return merged


def _extract_jinja_vars(template: str, alias_lookup: dict[str, str], *, is_html: bool) -> set[str]:
    if not template:
        return set()
    norm = normalize_template_syntax(template, alias_lookup)
    env = _HTML_ENV if is_html else _TEXT_ENV
    try:
        ast = env.parse(norm)
        return {v for v in meta.find_undeclared_variables(ast) if not v.isdigit()}
    except Exception:
        # Fallback regex extraction if template has partial syntax during editing
        return {
            m.group(1).strip()
            for m in _DOUBLE_BRACE_VAR_RE.finditer(norm)
            if m.group(1).strip() and not m.group(1).strip().isdigit()
        }


def extract_all_template_variables(
    channel_configs: dict[str, Any],
    extra_aliases: dict[str, list[str]] | None = None,
) -> list[str]:
    """Returns sorted unique canonical variable keys referenced across all configured channels."""
    lookup = build_alias_lookup(extra_aliases)
    found: set[str] = set()

    email_cfg = channel_configs.get("email") or {}
    if email_cfg:
        found |= _extract_jinja_vars(email_cfg.get("subject_template") or "", lookup, is_html=False)
        found |= _extract_jinja_vars(email_cfg.get("body_html_template") or "", lookup, is_html=True)
        found |= _extract_jinja_vars(email_cfg.get("body_text_template") or "", lookup, is_html=False)

    pdf_cfg = channel_configs.get("pdf") or {}
    if pdf_cfg:
        found |= _extract_jinja_vars(pdf_cfg.get("header_title") or "", lookup, is_html=False)
        found |= _extract_jinja_vars(pdf_cfg.get("body_template") or "", lookup, is_html=False)
        found |= _extract_jinja_vars(pdf_cfg.get("footer_text") or "", lookup, is_html=False)

    sms_cfg = channel_configs.get("sms") or {}
    if sms_cfg:
        for spec in sms_cfg.get("var_specs") or []:
            key = canonicalize_key(spec.get("key") or "", lookup)
            if key:
                found.add(key)
        found |= _extract_jinja_vars(sms_cfg.get("body_template") or "", lookup, is_html=False)

    wa_cfg = channel_configs.get("whatsapp") or {}
    if wa_cfg:
        for spec in wa_cfg.get("param_specs") or []:
            key = canonicalize_key(spec.get("key") or "", lookup)
            if key:
                found.add(key)
        if (wa_cfg.get("param_mode") or "POSITIONAL").upper() == "NAMED":
            found |= _extract_jinja_vars(wa_cfg.get("body_template") or "", lookup, is_html=False)

    return sorted(found)


def auto_map_columns(
    required_vars: list[str],
    available_headers: list[str],
    extra_aliases: dict[str, list[str]] | None = None,
) -> dict[str, str]:
    """Best-effort mapping of canonical template variables to Excel header keys."""
    lookup = build_alias_lookup(extra_aliases)
    header_by_canon: dict[str, str] = {}
    for h in available_headers:
        raw_norm = normalize_var_key(h)
        if raw_norm and raw_norm not in header_by_canon:
            header_by_canon[raw_norm] = h
        canon = lookup.get(raw_norm, raw_norm)
        if canon and canon not in header_by_canon:
            header_by_canon[canon] = h

    mapping: dict[str, str] = {}
    for var in required_vars:
        cv = canonicalize_key(var, lookup)
        if cv in header_by_canon:
            mapping[cv] = header_by_canon[cv]
    return mapping


def resolve_row_variables(
    *,
    raw_data: dict[str, Any] | None = None,
    normalized_data: dict[str, Any] | None = None,
    column_mapping: dict[str, str] | None = None,
    row_overrides: dict[str, Any] | None = None,
    system_context: dict[str, Any] | None = None,
    extra_aliases: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """
    Resolves canonical template context with precedence:
      row_overrides > column_mapping (const: or Excel col) > system_context > normalized_data > raw_data
    """
    lookup = build_alias_lookup(extra_aliases)
    ctx: dict[str, Any] = {}

    def _ingest(source: dict[str, Any] | None, *, overwrite: bool) -> None:
        if not source:
            return
        for k, v in source.items():
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            raw_norm = normalize_var_key(k)
            canon = lookup.get(raw_norm, raw_norm)
            val = v.strip() if isinstance(v, str) else v
            if raw_norm and (overwrite or raw_norm not in ctx):
                ctx[raw_norm] = val
            if canon and (overwrite or canon not in ctx):
                ctx[canon] = val

    _ingest(raw_data, overwrite=False)
    _ingest(normalized_data, overwrite=True)
    _ingest(system_context, overwrite=True)

    # Raw lookup dictionary for column_mapping lookups
    raw_lookup: dict[str, Any] = {}
    for src in (raw_data or {}, normalized_data or {}):
        for k, v in src.items():
            nk = normalize_var_key(k)
            if nk and v is not None and str(v).strip() != "":
                raw_lookup[nk] = v.strip() if isinstance(v, str) else v
            if k and v is not None and str(v).strip() != "":
                raw_lookup[k] = v.strip() if isinstance(v, str) else v

    if column_mapping:
        for target_var, src_expr in column_mapping.items():
            canon_target = canonicalize_key(target_var, lookup)
            if not canon_target or not isinstance(src_expr, str):
                continue
            expr = src_expr.strip()
            if expr.startswith("const:"):
                ctx[canon_target] = expr[6:]
            elif expr in raw_lookup:
                ctx[canon_target] = raw_lookup[expr]
            elif normalize_var_key(expr) in raw_lookup:
                ctx[canon_target] = raw_lookup[normalize_var_key(expr)]

    _ingest(row_overrides, overwrite=True)
    return ctx


def _render_jinja(template: str, context: dict[str, Any], lookup: dict[str, str], *, is_html: bool) -> str:
    norm = normalize_template_syntax(template, lookup)
    env = _HTML_ENV if is_html else _TEXT_ENV
    compiled = env.from_string(norm)
    return compiled.render(**context)


def _validate_sms_value(
    value: str,
    tag_type: str,
    max_length: int | None,
    key_label: str,
) -> tuple[list[dict[str, str]], list[str]]:
    errors: list[dict[str, str]] = []
    warnings: list[str] = []
    tag = (tag_type or "alphanumeric").lower()
    cap = max_length or _SMS_DEFAULT_MAX_LEN.get(tag, 40)

    if len(value) > cap:
        errors.append(
            {
                "field": f"sms.{key_label}",
                "message": f"Value length ({len(value)}) exceeds SMS DLT limit ({cap}) for '{tag}'.",
            }
        )

    if tag == "numeric" and not _NUMERIC_RE.match(value):
        errors.append(
            {
                "field": f"sms.{key_label}",
                "message": f"SMS {{#{tag}#}} expects digits/decimal only (got '{value}'). Remove commas/symbols.",
            }
        )
    elif tag in ("url", "urlott") and not _URL_RE.match(value):
        errors.append(
            {
                "field": f"sms.{key_label}",
                "message": f"SMS {{#{tag}#}} expects a valid http(s) URL (got '{value}').",
            }
        )
    elif tag == "cbn" and not _CBN_RE.match(value):
        errors.append(
            {
                "field": f"sms.{key_label}",
                "message": f"SMS {{#cbn#}} expects a valid callback number (got '{value}').",
            }
        )
    elif tag == "email" and not _EMAIL_RE.match(value):
        errors.append(
            {
                "field": f"sms.{key_label}",
                "message": f"SMS {{#email#}} expects a valid email address (got '{value}').",
            }
        )
    elif tag == "legacy_var":
        warnings.append(f"LEGACY_DLT_VAR_TOKEN:{key_label}")

    return errors, warnings


def _render_sms(
    sms_cfg: dict[str, Any],
    context: dict[str, Any],
    lookup: dict[str, str],
) -> tuple[str, list[dict[str, str]], list[str]]:
    body_tpl = sms_cfg.get("body_template") or ""
    specs = list(sms_cfg.get("var_specs") or [])
    errors: list[dict[str, str]] = []
    warnings: list[str] = []

    if not sms_cfg.get("dlt_template_id"):
        warnings.append("SMS_DLT_TEMPLATE_ID_MISSING")
    if not sms_cfg.get("cta_whitelisted") and any(
        (s.get("tag_type") or "").lower() in ("url", "urlott", "cbn") for s in specs
    ):
        warnings.append("SMS_CTA_NOT_WHITELISTED")

    matches = list(_DLT_TOKEN_RE.finditer(body_tpl))
    if not matches:
        rendered = _render_jinja(body_tpl, context, lookup, is_html=False).strip()
        return rendered, errors, warnings

    if len(matches) != len(specs):
        warnings.append(
            f"SMS_VAR_SPEC_COUNT_MISMATCH:tokens={len(matches)}:specs={len(specs)}"
        )

    slot_idx = 0

    def _sub_dlt(m: re.Match[str]) -> str:
        nonlocal slot_idx
        token_kind = (m.group(1) or "legacy_var").lower()
        if m.group(2):
            token_kind = "legacy_var"
        spec = specs[slot_idx] if slot_idx < len(specs) else {}
        slot_idx += 1

        raw_key = spec.get("key") or f"var{slot_idx}"
        ck = canonicalize_key(raw_key, lookup)
        raw_val = context.get(ck)
        val = "" if raw_val is None else str(raw_val).strip()

        required = bool(spec.get("required", True))
        if not val:
            if required:
                errors.append(
                    {
                        "field": f"sms.{ck}",
                        "message": f"Missing required SMS variable '{ck}'.",
                    }
                )
            return ""

        declared_type = (spec.get("tag_type") or token_kind).lower()
        if token_kind == "var" or m.group(2):
            warnings.append(f"LEGACY_DLT_VAR_TOKEN:{ck}")
        errs, warns = _validate_sms_value(
            val, declared_type, spec.get("max_length"), ck
        )
        errors.extend(errs)
        warnings.extend(warns)
        return val

    rendered = _DLT_TOKEN_RE.sub(_sub_dlt, body_tpl).strip()
    return rendered, errors, list(dict.fromkeys(warnings))


def _render_whatsapp(
    wa_cfg: dict[str, Any],
    context: dict[str, Any],
    lookup: dict[str, str],
) -> tuple[str, dict[str, Any], list[dict[str, str]], list[str]]:
    body_tpl = wa_cfg.get("body_template") or ""
    mode = (wa_cfg.get("param_mode") or "POSITIONAL").upper()
    specs = list(wa_cfg.get("param_specs") or [])
    errors: list[dict[str, str]] = []
    warnings: list[str] = []
    parameters: list[dict[str, Any]] = []

    def _check_wa_value(val: str, field_name: str, required: bool) -> str:
        if not val:
            if required:
                errors.append(
                    {
                        "field": f"whatsapp.{field_name}",
                        "message": f"Missing required WhatsApp parameter '{field_name}'.",
                    }
                )
            return ""
        # Meta Cloud API disallows newlines/tabs or >4 consecutive spaces in template body params
        if "\n" in val or "\r" in val or "\t" in val:
            warnings.append(f"WA_PARAM_WHITESPACE_NORMALIZED:{field_name}")
            val = re.sub(r"[\r\n\t]+", " ", val)
        if "     " in val:
            val = re.sub(r" {5,}", "    ", val)
            warnings.append(f"WA_PARAM_MULTISPACE_COLLAPSED:{field_name}")
        return val.strip()

    if mode == "POSITIONAL":
        by_pos: dict[int, dict[str, Any]] = {}
        for idx, spec in enumerate(specs, start=1):
            pos = int(spec.get("position") or idx)
            by_pos[pos] = spec

        for pos in sorted(by_pos.keys()):
            spec = by_pos[pos]
            ck = canonicalize_key(spec.get("key") or "", lookup)
            raw_val = context.get(ck)
            val = _check_wa_value(
                "" if raw_val is None else str(raw_val).strip(),
                ck or str(pos),
                bool(spec.get("required", True)),
            )
            parameters.append({"position": pos, "key": ck, "value": val})

        param_map = {p["position"]: p["value"] for p in parameters}

        def _sub_pos(m: re.Match[str]) -> str:
            pos = int(m.group(1))
            if pos not in param_map:
                warnings.append(f"WA_UNMAPPED_POSITION:{pos}")
                return m.group(0)
            return param_map[pos]

        rendered_body = _WA_POS_RE.sub(_sub_pos, body_tpl).strip()
    else:
        for spec in specs:
            ck = canonicalize_key(spec.get("key") or "", lookup)
            pname = (spec.get("name") or ck).strip()
            raw_val = context.get(ck)
            val = _check_wa_value(
                "" if raw_val is None else str(raw_val).strip(),
                ck or pname,
                bool(spec.get("required", True)),
            )
            parameters.append({"name": pname, "key": ck, "value": val})
        rendered_body = _render_jinja(body_tpl, context, lookup, is_html=False).strip()

    payload = {
        "template_name": wa_cfg.get("wa_template_name"),
        "language_code": wa_cfg.get("language_code") or "en_US",
        "category": wa_cfg.get("category") or "utility",
        "header_type": wa_cfg.get("header_type") or "NONE",
        "mode": mode,
        "parameters": parameters,
    }
    return rendered_body, payload, errors, list(dict.fromkeys(warnings))


def render_all_channels(
    channel_configs: dict[str, Any],
    context: dict[str, Any],
    *,
    required_variables: list[str] | None = None,
    extra_aliases: dict[str, list[str]] | None = None,
    strict_required: bool = False,
) -> RenderedChannels:
    """Renders all configured channels safely and collects errors/warnings."""
    lookup = build_alias_lookup(extra_aliases)
    extracted = extract_all_template_variables(channel_configs, extra_aliases)
    req_list = [
        canonicalize_key(v, lookup)
        for v in (required_variables if required_variables is not None else extracted)
        if canonicalize_key(v, lookup)
    ]
    missing: list[str] = []
    for var in req_list:
        val = context.get(var)
        if val is None or (isinstance(val, str) and not val.strip()):
            missing.append(var)

    result = RenderedChannels(
        extracted_variables=extracted,
        missing_variables=missing,
    )

    if strict_required and missing:
        for mv in missing:
            result.errors.append(
                {
                    "field": mv,
                    "message": f"Missing required template variable '{mv}'.",
                }
            )

    sec_issues = validate_channel_configs_security(channel_configs)
    for issue in sec_issues:
        result.errors.append({"field": "template_security", "message": issue})

    email_cfg = channel_configs.get("email") or {}
    if email_cfg:
        result.email_subject = _render_jinja(
            email_cfg.get("subject_template") or "", context, lookup, is_html=False
        ).strip()[:255]
        result.email_html = _render_jinja(
            email_cfg.get("body_html_template") or "", context, lookup, is_html=True
        ).strip()
        if email_cfg.get("body_text_template"):
            result.email_text = _render_jinja(
                email_cfg["body_text_template"], context, lookup, is_html=False
            ).strip()
        else:
            result.email_text = html_to_plain_text(result.email_html)

    pdf_cfg = channel_configs.get("pdf") or {}
    if pdf_cfg and (pdf_cfg.get("enabled") or pdf_cfg.get("body_template")):
        if pdf_cfg.get("header_title"):
            result.pdf_header_title = _render_jinja(
                pdf_cfg["header_title"], context, lookup, is_html=False
            ).strip()
        if pdf_cfg.get("body_template"):
            result.pdf_body = _render_jinja(
                pdf_cfg["body_template"], context, lookup, is_html=False
            ).strip()
        if pdf_cfg.get("footer_text"):
            result.pdf_footer_text = _render_jinja(
                pdf_cfg["footer_text"], context, lookup, is_html=False
            ).strip()

    sms_cfg = channel_configs.get("sms") or {}
    if sms_cfg and sms_cfg.get("body_template"):
        sms_text, sms_errs, sms_warns = _render_sms(sms_cfg, context, lookup)
        result.sms_body = sms_text
        result.errors.extend(sms_errs)
        result.warnings.extend(sms_warns)

    wa_cfg = channel_configs.get("whatsapp") or {}
    if wa_cfg and wa_cfg.get("body_template"):
        wa_text, wa_payload, wa_errs, wa_warns = _render_whatsapp(
            wa_cfg, context, lookup
        )
        result.whatsapp_body = wa_text
        result.whatsapp_payload = wa_payload
        result.errors.extend(wa_errs)
        result.warnings.extend(wa_warns)

    result.warnings = list(dict.fromkeys(result.warnings))
    return result
