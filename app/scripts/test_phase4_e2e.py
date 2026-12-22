import os
import random
import sys
import uuid

import httpx

from app.core.config import settings
from app.core.email_renderer import render_email

API_PREFIX = settings.API_V1_PREFIX.rstrip("/")
RUN_OCTET = random.randint(10, 240)
TAG = uuid.uuid4().hex[:6]


def _headers(step: int, token: str | None = None) -> dict[str, str]:
    h = {"X-Forwarded-For": f"10.251.{RUN_OCTET}.{step}"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _expect(resp: httpx.Response, expected: int, label: str) -> None:
    if resp.status_code != expected:
        raise AssertionError(
            f"[FAIL] {label}: expected {expected}, got {resp.status_code} -> {resp.text}"
        )
    print(f"[PASS] {label} ({resp.status_code})")


def _check_templates() -> None:
    samples = [
        (
            "lead_acknowledgement.html",
            {
                "badge_label": "Inquiry Received",
                "name": "Rahul Sharma",
                "lead_code": "LD-2026-0001",
                "dispute_category": "Loan Recovery",
                "portal_url": "https://iidrc.com",
            },
        ),
        (
            "case_assigned_cm.html",
            {
                "badge_label": "Case Assignment",
                "manager_name": "Priya Nair",
                "case_no": "IIDRC-2026-0001",
                "case_title": "NBFC vs Borrower",
                "assignment_role": "PRIMARY",
                "reason": "Initial docket allocation",
                "case_url": "https://iidrc.com/cases/test",
            },
        ),
        (
            "case_status_update.html",
            {
                "badge_label": "Case Registered",
                "recipient_name": "Apex Finance",
                "case_ref": "IIDRC-2026-0001",
                "case_title": "NBFC vs Borrower",
                "new_status": "REGISTERED",
                "status_label": "Registered",
                "notes": "Approved",
                "updated_at_ist": "21 Dec 2026, 11:55 PM IST",
                "case_url": "https://iidrc.com/cases/test",
            },
        ),
    ]
    for tpl, ctx in samples:
        html, text = render_email(tpl, ctx)
        assert len(html) > 150 and len(text) > 20, tpl
    print("[PASS] All 3 Phase 4 email templates render cleanly")


def main() -> None:
    base_url = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
    sa_email = os.getenv("SEED_SUPERADMIN_EMAIL", settings.SEED_SUPERADMIN_EMAIL or "superadmin@iidrc.com")
    sa_password = os.getenv("SEED_SUPERADMIN_PASSWORD", settings.SEED_SUPERADMIN_PASSWORD or "")
    if not sa_password:
        print("[FAIL] SEED_SUPERADMIN_PASSWORD missing.", file=sys.stderr)
        sys.exit(1)

    _check_templates()

    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        # 1. Super Admin login & Admin Dashboard KPIs
        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": sa_email, "password": sa_password},
            headers=_headers(1),
        )
        _expect(r, 200, "Super Admin login")
        sa_token = r.json()["access_token"]

        r = client.get(f"{API_PREFIX}/admin/dashboard", headers=_headers(1, sa_token))
        _expect(r, 200, "Admin dashboard KPIs")

        # 2. Claimant Org + Link/Provision Claimant User
        r = client.post(
            f"{API_PREFIX}/admin/platform-users/claimant-orgs",
            json={
                "code": f"NBFC_{TAG.upper()}",
                "name": f"Apex Finance {TAG}",
                "org_type": "NBFC",
                "serial_prefix": "APX",
            },
            headers=_headers(2, sa_token),
        )
        _expect(r, 201, "Create NBFC Claimant Org")
        org_id = r.json()["id"]

        cl_email = f"cl_{TAG}@iidrc.com"
        cl_pass = "Claimant!Pass2026"
        r = client.post(
            f"{API_PREFIX}/admin/platform-users/claimant-orgs/{org_id}/users",
            json={
                "email": cl_email,
                "full_name": f"Claimant {TAG}",
                "password": cl_pass,
            },
            headers=_headers(2, sa_token),
        )
        _expect(r, 201, "Provision Claimant bound to org")

        # 3. Arbitrator empanelment + tag filter
        r = client.post(
            f"{API_PREFIX}/admin/platform-users/arbitrators",
            json={
                "email": f"arb_{TAG}@iidrc.com",
                "full_name": f"Justice {TAG}",
                "expertise_tags": ["NBFC", "Commercial"],
            },
            headers=_headers(3, sa_token),
        )
        _expect(r, 201, "Empanel Arbitrator")
        r = client.get(
            f"{API_PREFIX}/admin/platform-users/arbitrators",
            params={"expertise_tag": "NBFC"},
            headers=_headers(3, sa_token),
        )
        _expect(r, 200, "Filter Arbitrators by expertise_tag")
        assert r.json()["total"] >= 1

        # 4. Case Managers: create 2, monitoring, CM me dashboard
        cm1_email = f"cm1_{TAG}@iidrc.com"
        cm_pass = "CaseMgr!Pass2026"
        r = client.post(
            f"{API_PREFIX}/admin/case-managers",
            json={"email": cm1_email, "full_name": f"CM One {TAG}", "password": cm_pass},
            headers=_headers(4, sa_token),
        )
        _expect(r, 201, "Provision CM #1")
        cm1_id = r.json()["user_id"]

        r = client.post(
            f"{API_PREFIX}/admin/case-managers",
            json={"email": f"cm2_{TAG}@iidrc.com", "full_name": f"CM Two {TAG}"},
            headers=_headers(4, sa_token),
        )
        _expect(r, 201, "Provision CM #2")
        cm2_id = r.json()["user_id"]

        r = client.get(f"{API_PREFIX}/admin/case-managers/team/monitoring", headers=_headers(4, sa_token))
        _expect(r, 200, "CM team monitoring")

        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": cm1_email, "password": cm_pass},
            headers=_headers(4),
        )
        _expect(r, 200, "CM #1 login")
        cm1_token = r.json()["access_token"]
        r = client.get(f"{API_PREFIX}/case-manager/me/dashboard", headers=_headers(4, cm1_token))
        _expect(r, 200, "CM #1 portal dashboard")

        # 5. Public Lead -> Convert to Case
        r = client.post(
            f"{API_PREFIX}/leads",
            json={
                "name": f"Lead {TAG}",
                "email": f"lead_{TAG}@iidrc.com",
                "dispute_category": "Loan Recovery",
                "claim_amount_estimate": "250000.00",
                "summary": "Overdue retail loan arbitration request.",
            },
            headers=_headers(5),
        )
        _expect(r, 201, "Submit public lead")
        lead_id = r.json()["id"]

        loan_id = f"LN-{TAG.upper()}"
        r = client.post(
            f"{API_PREFIX}/leads/{lead_id}/convert",
            json={
                "target_status": "DRAFT",
                "claimant_org_id": org_id,
                "loan_id": loan_id,
                "parties": [
                    {"party_role": "CLAIMANT", "full_name": f"Apex {TAG}", "email": cl_email, "is_primary": True},
                    {"party_role": "RESPONDENT", "full_name": f"Borrower {TAG}", "email": f"bor_{TAG}@iidrc.com", "is_primary": True},
                ],
            },
            headers=_headers(5, sa_token),
        )
        _expect(r, 200, "Convert lead to DRAFT case")
        case_id = r.json()["case_id"]

        # 6. Claimant login, submit, anti-IDOR check, review approve -> REGISTERED
        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": cl_email, "password": cl_pass},
            headers=_headers(6),
        )
        _expect(r, 200, "Claimant login")
        cl_token = r.json()["access_token"]

        r = client.post(f"{API_PREFIX}/cases/{case_id}/submit", headers=_headers(6, cl_token))
        _expect(r, 200, "Submit case")
        r = client.get(f"{API_PREFIX}/cases/{case_id}", headers=_headers(6, cm1_token))
        _expect(r, 403, "Unassigned CM blocked by anti-IDOR")

        r = client.get(f"{API_PREFIX}/cases/review-queue", headers=_headers(6, sa_token))
        _expect(r, 200, "Review queue")
        r = client.post(f"{API_PREFIX}/cases/{case_id}/review/start", headers=_headers(6, sa_token))
        _expect(r, 200, "Start review")
        r = client.post(
            f"{API_PREFIX}/cases/{case_id}/review/approve",
            json={"review_notes": "Complete documentation"},
            headers=_headers(6, sa_token),
        )
        _expect(r, 200, "Approve & register case")
        assert r.json()["case_no"] and r.json()["status"] == "REGISTERED", r.text

        # 7. Assign CM #1 -> Reassign to CM #2 -> Pause -> Resume -> Withdraw
        r = client.post(
            f"{API_PREFIX}/cases/{case_id}/assignments",
            json={"case_manager_id": cm1_id, "assignment_role": "PRIMARY", "reason": "Initial assignment"},
            headers=_headers(7, sa_token),
        )
        _expect(r, 201, "Assign CM #1 as PRIMARY")

        r = client.post(
            f"{API_PREFIX}/cases/{case_id}/assignments/reassign",
            json={"new_case_manager_id": cm2_id, "reason": "Load balancing"},
            headers=_headers(7, sa_token),
        )
        _expect(r, 200, "Reassign PRIMARY to CM #2")

        r = client.post(
            f"{API_PREFIX}/cases/{case_id}/pause",
            json={"reason": "Settlement talks"},
            headers=_headers(7, sa_token),
        )
        _expect(r, 200, "Pause case")
        assert r.json()["is_sla_paused"] is True

        r = client.post(
            f"{API_PREFIX}/cases/{case_id}/resume",
            json={"reason": "Settlement failed"},
            headers=_headers(7, sa_token),
        )
        _expect(r, 200, "Resume case")
        assert r.json()["is_sla_paused"] is False

        r = client.post(
            f"{API_PREFIX}/cases/{case_id}/withdraw",
            json={"reason": "Withdrawn in E2E"},
            headers=_headers(7, sa_token),
        )
        _expect(r, 200, "Withdraw & archive case")
        assert r.json()["is_archived"] is True

        # 8. Soft-delete guard (409 on archived case) & audit chain verify
        r = client.delete(
            f"{API_PREFIX}/cases/{case_id}",
            params={"reason": "Should fail"},
            headers=_headers(8, sa_token),
        )
        _expect(r, 409, "Archived case soft-delete blocked (409)")

        r = client.get(f"{API_PREFIX}/admin/audit-logs/verify", headers=_headers(8, sa_token))
        _expect(r, 200, "Audit chain verification")
        assert r.json()["valid"] is True, r.text

    print("=== ALL PHASE 4 E2E CHECKS PASSED ===")


if __name__ == "__main__":
    main()