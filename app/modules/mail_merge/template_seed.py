"""Idempotent seed loader for starter IIDRC mail-merge notice templates.

Note: SMS DLT template IDs / headers and WhatsApp template names are starter drafts.
Replace them with your TRAI DLT-registered and Meta-approved values before live sends.

Run standalone:
    python -m app.modules.mail_merge.template_seed
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.modules.mail_merge.models import NoticeTemplate, TemplateFlowType
from app.modules.mail_merge.renderer import extract_all_template_variables
from app.modules.mail_merge.schemas import TemplateChannelConfigs

STARTER_TEMPLATES: list[dict[str, Any]] = [
    {
        "template_code": "BORROWER_PORTAL_CREDENTIALS",
        "name": "Borrower Case Portal Login Details",
        "description": "Shares Case No, Loan ID, and portal login instructions after allocation.",
        "flow_type": TemplateFlowType.GENERIC.value,
        "stage_no": 1,
        "doc_type": "ALLOCATION_UPLOAD",
        "requires_pdf": False,
        "channel_configs": {
            "email": {
                "subject_template": "IIDRC ODR Portal Access - Loan ID {{ loan_id }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>A dispute resolution docket regarding Loan ID <strong>{{ loan_id }}</strong> "
                    "initiated by <strong>{{ claimant_name }}</strong> has been registered with IIDRC.</p>"
                    "<p><strong>Case Ref:</strong> {{ case_no }}<br/>"
                    "<strong>Portal Link:</strong> <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                    "<p>Please sign in using your registered mobile number or email ID to view filings and updates.</p>"
                ),
            },
            "sms": {
                "dlt_template_id": None,
                "dlt_header": None,
                "cta_whitelisted": False,
                "body_template": (
                    "Dear {#alphanumeric#}, track your IIDRC case for Loan {#alphanumeric#} at {#url#}."
                ),
                "var_specs": [
                    {"key": "borrower_name", "tag_type": "alphanumeric", "max_length": 40},
                    {"key": "loan_id", "tag_type": "alphanumeric", "max_length": 40},
                    {"key": "portal_link", "tag_type": "url", "max_length": 120},
                ],
            },
        },
    },
    {
        "template_code": "GENERIC_DEMAND_NOTICE",
        "name": "Generic Pre-Dispute Demand Notice",
        "description": "Standard demand notice with optional ReportLab PDF attachment and payment link.",
        "flow_type": TemplateFlowType.GENERIC.value,
        "stage_no": 2,
        "doc_type": "DEMAND_NOTICE",
        "requires_pdf": True,
        "channel_configs": {
            "email": {
                "subject_template": "Demand Notice - Loan Account {{ loan_id }} ({{ claimant_name }})",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>Please find attached the formal Demand Notice issued on behalf of "
                    "<strong>{{ claimant_name }}</strong> for Loan Account <strong>{{ loan_id }}</strong>.</p>"
                    "<p><strong>Amount Claimed:</strong> INR {{ claim_amount }}<br/>"
                    "<strong>Response / Settlement Due Date:</strong> {{ due_date }}<br/>"
                    "<strong>Payment / Resolution Link:</strong> <a href=\"{{ payment_link }}\">{{ payment_link }}</a></p>"
                    "<p>Kindly treat this notice as urgent and retain a copy for your records.</p>"
                ),
            },
            "pdf": {
                "enabled": True,
                "requires_attachment": True,
                "header_title": "DEMAND NOTICE",
                "body_template": (
                    "To,\n{{ borrower_name }}\n{{ borrower_address }}\n\n"
                    "**Subject: Demand Notice for Loan Account {{ loan_id }}**\n\n"
                    "Under instructions from {{ claimant_name }}, you are hereby notified that "
                    "an amount of INR {{ claim_amount }} remains outstanding against Loan Account "
                    "{{ loan_id }}.\n\n"
                    "You are requested to settle the outstanding dues or submit your response on or "
                    "before {{ due_date }} via {{ payment_link }}.\n\n"
                    "Failing settlement or response within the stipulated timeline, {{ claimant_name }} "
                    "reserves the right to initiate formal dispute resolution proceedings under applicable law."
                ),
                "footer_text": "Note: Replace this starter wording with counsel-approved notice text before live dispatch.",
            },
            "sms": {
                "dlt_template_id": None,
                "dlt_header": None,
                "cta_whitelisted": False,
                "body_template": (
                    "Demand Notice for Loan {#alphanumeric#}: INR {#numeric#} due by {#alphanumeric#}. Pay/view: {#url#}."
                ),
                "var_specs": [
                    {"key": "loan_id", "tag_type": "alphanumeric", "max_length": 40},
                    {"key": "claim_amount", "tag_type": "numeric", "max_length": 20},
                    {"key": "due_date", "tag_type": "alphanumeric", "max_length": 20},
                    {"key": "payment_link", "tag_type": "url", "max_length": 120},
                ],
            },
        },
    },
    {
        "template_code": "SEC_21_DEMAND_INVOCATION",
        "name": "Stage 02 - Section 21 Notice (Arbitration Invocation)",
        "description": "Arbitration invocation notice aligned with Stage 02 (SEC_21_NOTICE).",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 2,
        "doc_type": "SEC_21_NOTICE",
        "requires_pdf": True,
        "channel_configs": {
            "email": {
                "subject_template": "Section 21 Arbitration Invocation Notice - Loan ID {{ loan_id }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>Please take notice that <strong>{{ claimant_name }}</strong> has invoked arbitration "
                    "under Section 21 of the Arbitration and Conciliation Act, 1996 in relation to Loan ID "
                    "<strong>{{ loan_id }}</strong> (Case No: <strong>{{ case_no }}</strong>).</p>"
                    "<p><strong>Claim Amount:</strong> INR {{ claim_amount }}<br/>"
                    "<strong>View Notice &amp; Respond:</strong> <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "pdf": {
                "enabled": True,
                "requires_attachment": True,
                "header_title": "NOTICE UNDER SECTION 21 OF THE ARBITRATION AND CONCILIATION ACT, 1996",
                "body_template": (
                    "To,\n{{ borrower_name }}\n{{ borrower_address }}\n\n"
                    "**Case Ref: {{ case_no }} | Loan ID: {{ loan_id }} | Date: {{ notice_date }}**\n\n"
                    "Pursuant to the loan agreement executed between {{ claimant_name }} and yourself, "
                    "disputes have arisen on account of unpaid dues amounting to INR {{ claim_amount }}.\n\n"
                    "This notice formally invokes arbitration proceedings under Section 21 of the "
                    "Arbitration and Conciliation Act, 1996 to be administered electronically through IIDRC.\n\n"
                    "You may inspect records and submit your response through the case portal: {{ portal_link }}."
                ),
                "footer_text": "Starter draft template. Review with legal counsel before issuing live notices.",
            },
            "whatsapp": {
                "wa_template_name": "iidrc_sec21_notice_v1",
                "category": "utility",
                "language_code": "en_US",
                "header_type": "DOCUMENT",
                "param_mode": "POSITIONAL",
                "body_template": (
                    "Hello {{1}}, a Section 21 arbitration notice has been issued for Loan ID {{2}} "
                    "(Case {{3}}). Please view details on your portal: {{4}}."
                ),
                "param_specs": [
                    {"key": "borrower_name", "position": 1},
                    {"key": "loan_id", "position": 2},
                    {"key": "case_no", "position": 3},
                    {"key": "portal_link", "position": 4},
                ],
            },
        },
    },
    {
        "template_code": "CONCILIATION_INVITATION",
        "name": "Conciliation / Pre-Litigation Invitation",
        "description": "Invites borrower to an online conciliation settlement session.",
        "flow_type": TemplateFlowType.CONCILIATION.value,
        "stage_no": 2,
        "doc_type": "CONCILIATION_NOTICE",
        "requires_pdf": True,
        "channel_configs": {
            "email": {
                "subject_template": "Invitation to Online Conciliation - Loan ID {{ loan_id }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>You are invited to attend an online conciliation session regarding Loan ID "
                    "<strong>{{ loan_id }}</strong> with <strong>{{ claimant_name }}</strong>.</p>"
                    "<p><strong>Session Date:</strong> {{ hearing_date }} at {{ hearing_time }}<br/>"
                    "<strong>Join Link:</strong> <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "pdf": {
                "enabled": True,
                "requires_attachment": True,
                "header_title": "INVITATION FOR ONLINE CONCILIATION",
                "body_template": (
                    "To,\n{{ borrower_name }}\n{{ borrower_address }}\n\n"
                    "**Loan ID: {{ loan_id }} | Claimant: {{ claimant_name }}**\n\n"
                    "In the interest of amicable resolution, you are invited to join an online conciliation "
                    "session scheduled on {{ hearing_date }} at {{ hearing_time }} via {{ portal_link }}.\n\n"
                    "Participation enables mutually agreeable settlement options without prolonged litigation."
                ),
                "footer_text": "Starter draft template. Customize settlement desk details prior to dispatch.",
            },
            "whatsapp": {
                "wa_template_name": "iidrc_conciliation_invite_v1",
                "category": "utility",
                "language_code": "en_US",
                "header_type": "DOCUMENT",
                "param_mode": "POSITIONAL",
                "body_template": (
                    "Dear {{1}}, you are invited to an online conciliation session for Loan {{2}} on {{3}} at {{4}}. Join: {{5}}."
                ),
                "param_specs": [
                    {"key": "borrower_name", "position": 1},
                    {"key": "loan_id", "position": 2},
                    {"key": "hearing_date", "position": 3},
                    {"key": "hearing_time", "position": 4},
                    {"key": "portal_link", "position": 5},
                ],
            },
        },
    },
    {
        "template_code": "COMMENCEMENT_MEMO_NOTICE",
        "name": "Stage 03 - Commencement of Proceedings",
        "description": "Official commencement intimation aligned with Stage 03 (COMMENCEMENT_MEMO).",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 3,
        "doc_type": "COMMENCEMENT_MEMO",
        "requires_pdf": True,
        "channel_configs": {
            "email": {
                "subject_template": "Commencement of Arbitration Proceedings - {{ case_no }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>Arbitration proceedings for Case <strong>{{ case_no }}</strong> (Loan ID "
                    "<strong>{{ loan_id }}</strong>) have formally commenced before IIDRC.</p>"
                    "<p>Track filings and schedules here: <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "pdf": {
                "enabled": True,
                "requires_attachment": True,
                "header_title": "INTIMATION OF COMMENCEMENT OF PROCEEDINGS",
                "body_template": (
                    "Case No: {{ case_no }} | Loan ID: {{ loan_id }} | Date: {{ notice_date }}\n\n"
                    "To {{ borrower_name }},\n\n"
                    "This memo intimates the formal commencement of online arbitration proceedings initiated "
                    "by {{ claimant_name }} under the administration of IIDRC. Access the case portal at "
                    "{{ portal_link }} for procedural timelines."
                ),
            },
        },
    },
    {
        "template_code": "SEC_12_DISCLOSURE_NOTICE",
        "name": "Stage 04 - Arbitrator Appointment & Section 12(1) Disclosure",
        "description": "Intimates arbitrator appointment and attaches Section 12(1) neutrality disclosure.",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 4,
        "doc_type": "SEC_12_DECL",
        "requires_pdf": True,
        "channel_configs": {
            "email": {
                "subject_template": "Arbitrator Appointment & Sec 12(1) Disclosure - {{ case_no }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>Sole Arbitrator <strong>{{ arbitrator_name }}</strong> has been appointed in Case "
                    "<strong>{{ case_no }}</strong> (Loan ID <strong>{{ loan_id }}</strong>).</p>"
                    "<p>The Section 12(1) independence disclosure is attached/available on your portal: "
                    "<a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "pdf": {
                "enabled": True,
                "requires_attachment": True,
                "header_title": "ARBITRATOR APPOINTMENT & SECTION 12(1) INTIMATION",
                "body_template": (
                    "Case No: {{ case_no }} | Loan ID: {{ loan_id }}\n\n"
                    "Notice is hereby given that {{ arbitrator_name }} has been appointed as Sole Arbitrator "
                    "in the matter between {{ claimant_name }} and {{ borrower_name }}.\n\n"
                    "Any objections or disclosures may be viewed and submitted via {{ portal_link }}."
                ),
            },
        },
    },
    {
        "template_code": "SOC_FILING_NOTICE",
        "name": "Stage 06 - Statement of Claim Filing Intimation",
        "description": "Notifies respondent that the Statement of Claim (Sec 23) has been filed.",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 6,
        "doc_type": "SOC",
        "requires_pdf": False,
        "channel_configs": {
            "email": {
                "subject_template": "Statement of Claim Filed - Case {{ case_no }} (Loan {{ loan_id }})",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p><strong>{{ claimant_name }}</strong> has filed the Statement of Claim in Case "
                    "<strong>{{ case_no }}</strong> (Loan ID <strong>{{ loan_id }}</strong>) claiming "
                    "<strong>INR {{ claim_amount }}</strong>.</p>"
                    "<p>Please submit your Statement of Defence on or before <strong>{{ due_date }}</strong> via "
                    "<a href=\"{{ portal_link }}\">{{ portal_link }}</a>.</p>"
                ),
            },
            "sms": {
                "dlt_template_id": None,
                "dlt_header": None,
                "cta_whitelisted": False,
                "body_template": (
                    "Statement of Claim filed in Case {#alphanumeric#}. Submit defence by {#alphanumeric#} at {#url#}."
                ),
                "var_specs": [
                    {"key": "case_no", "tag_type": "alphanumeric", "max_length": 40},
                    {"key": "due_date", "tag_type": "alphanumeric", "max_length": 20},
                    {"key": "portal_link", "tag_type": "url", "max_length": 120},
                ],
            },
        },
    },
    {
        "template_code": "SOD_REMINDER_NOTICE",
        "name": "Stage 07 - Statement of Defence Reminder",
        "description": "Follow-up reminder prior to closing respondent defence window.",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 7,
        "doc_type": "DEFENCE_FOLLOWUP",
        "requires_pdf": False,
        "channel_configs": {
            "email": {
                "subject_template": "Reminder: Statement of Defence Due - {{ case_no }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>This is a reminder to submit your Statement of Defence for Case "
                    "<strong>{{ case_no }}</strong> (Loan ID <strong>{{ loan_id }}</strong>) on or before "
                    "<strong>{{ due_date }}</strong>.</p>"
                    "<p>Access your case portal: <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "whatsapp": {
                "wa_template_name": "iidrc_sod_reminder_v1",
                "category": "utility",
                "language_code": "en_US",
                "header_type": "NONE",
                "param_mode": "POSITIONAL",
                "body_template": (
                    "Reminder for {{1}}: Statement of Defence in Case {{2}} (Loan {{3}}) is due by {{4}}. Portal: {{5}}."
                ),
                "param_specs": [
                    {"key": "borrower_name", "position": 1},
                    {"key": "case_no", "position": 2},
                    {"key": "loan_id", "position": 3},
                    {"key": "due_date", "position": 4},
                    {"key": "portal_link", "position": 5},
                ],
            },
        },
    },
    {
        "template_code": "HEARING_SCHEDULED_NOTICE",
        "name": "Stage 09 - Virtual Hearing Scheduled",
        "description": "Sends hearing date, time, and virtual room link across Email/SMS/WhatsApp.",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 9,
        "doc_type": "HEARING_NOTICE",
        "requires_pdf": False,
        "channel_configs": {
            "email": {
                "subject_template": "Hearing Notice - Case {{ case_no }} on {{ hearing_date }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>Your online hearing in Case <strong>{{ case_no }}</strong> (Loan ID "
                    "<strong>{{ loan_id }}</strong>) before <strong>{{ arbitrator_name }}</strong> is "
                    "scheduled for <strong>{{ hearing_date }} at {{ hearing_time }}</strong>.</p>"
                    "<p><strong>Join Virtual Room:</strong> <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "sms": {
                "dlt_template_id": None,
                "dlt_header": None,
                "cta_whitelisted": False,
                "body_template": (
                    "IIDRC Hearing for Case {#alphanumeric#} on {#alphanumeric#} at {#alphanumeric#}. Join: {#url#}."
                ),
                "var_specs": [
                    {"key": "case_no", "tag_type": "alphanumeric", "max_length": 40},
                    {"key": "hearing_date", "tag_type": "alphanumeric", "max_length": 20},
                    {"key": "hearing_time", "tag_type": "alphanumeric", "max_length": 20},
                    {"key": "portal_link", "tag_type": "url", "max_length": 120},
                ],
            },
            "whatsapp": {
                "wa_template_name": "iidrc_hearing_notice_v1",
                "category": "utility",
                "language_code": "en_US",
                "header_type": "NONE",
                "param_mode": "POSITIONAL",
                "body_template": (
                    "Hearing Notice for {{1}}: Case {{2}} is scheduled on {{3}} at {{4}}. Join link: {{5}}."
                ),
                "param_specs": [
                    {"key": "borrower_name", "position": 1},
                    {"key": "case_no", "position": 2},
                    {"key": "hearing_date", "position": 3},
                    {"key": "hearing_time", "position": 4},
                    {"key": "portal_link", "position": 5},
                ],
            },
        },
    },
    {
        "template_code": "FINAL_AWARD_NOTICE",
        "name": "Stage 11 - Final Award Intimation (Sec 31)",
        "description": "Transmits the final arbitral award intimation and summary PDF.",
        "flow_type": TemplateFlowType.ARBITRATION.value,
        "stage_no": 11,
        "doc_type": "FINAL_AWARD",
        "requires_pdf": True,
        "channel_configs": {
            "email": {
                "subject_template": "Final Arbitral Award Intimation - Case {{ case_no }}",
                "body_html_template": (
                    "<p>Dear {{ borrower_name }},</p>"
                    "<p>Please find attached the Final Arbitral Award intimation in Case "
                    "<strong>{{ case_no }}</strong> (Loan ID <strong>{{ loan_id }}</strong>) between "
                    "<strong>{{ claimant_name }}</strong> and yourself.</p>"
                    "<p>Download the certified record from your portal: <a href=\"{{ portal_link }}\">{{ portal_link }}</a></p>"
                ),
            },
            "pdf": {
                "enabled": True,
                "requires_attachment": True,
                "header_title": "INTIMATION OF FINAL ARBITRAL AWARD (SECTION 31)",
                "body_template": (
                    "Case No: {{ case_no }} | Loan ID: {{ loan_id }} | Date: {{ notice_date }}\n\n"
                    "To {{ borrower_name }},\n{{ borrower_address }}\n\n"
                    "Notice is hereby given that the Final Arbitral Award has been pronounced in the matter "
                    "between {{ claimant_name }} and {{ borrower_name }} by Sole Arbitrator {{ arbitrator_name }}.\n\n"
                    "Please access the digitally signed award copy through your Case Portal: {{ portal_link }}."
                ),
                "footer_text": "Starter cover intimation template. Replace with signed award PDF if uploading externally.",
            },
        },
    },
]


def _build_template_model(spec: dict[str, Any]) -> NoticeTemplate:
    validated = TemplateChannelConfigs.model_validate(spec["channel_configs"])
    cfg_dict = validated.model_dump(mode="json", exclude_none=True)
    req_vars = extract_all_template_variables(cfg_dict)
    return NoticeTemplate(
        template_code=spec["template_code"],
        version=1,
        name=spec["name"],
        description=spec.get("description"),
        flow_type=spec["flow_type"],
        stage_no=spec["stage_no"],
        doc_type=spec["doc_type"],
        claimant_org_id=None,
        channel_configs=cfg_dict,
        required_variables=req_vars,
        variable_aliases={},
        requires_pdf=bool(spec.get("requires_pdf", False)),
        is_active=True,
    )


def seed_default_notice_templates_sync(session: Session) -> dict[str, int]:
    created = 0
    skipped = 0
    for spec in STARTER_TEMPLATES:
        exists = (
            session.execute(
                select(NoticeTemplate.id).where(
                    NoticeTemplate.template_code == spec["template_code"],
                    NoticeTemplate.version == 1,
                )
            )
            .scalar_one_or_none()
        )
        if exists is not None:
            skipped += 1
            continue
        session.add(_build_template_model(spec))
        created += 1
    session.commit()
    return {"created": created, "skipped": skipped}


async def seed_default_notice_templates_async(db: AsyncSession) -> dict[str, int]:
    created = 0
    skipped = 0
    for spec in STARTER_TEMPLATES:
        exists = (
            await db.execute(
                select(NoticeTemplate.id).where(
                    NoticeTemplate.template_code == spec["template_code"],
                    NoticeTemplate.version == 1,
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            skipped += 1
            continue
        db.add(_build_template_model(spec))
        created += 1
    await db.commit()
    return {"created": created, "skipped": skipped}


if __name__ == "__main__":
    from app.core.database import get_sync_db
    from app.core.model_registry import register_all_models

    register_all_models()
    with get_sync_db() as _session:
        summary = seed_default_notice_templates_sync(_session)
    print(f"Notice templates seed complete: {summary}")
