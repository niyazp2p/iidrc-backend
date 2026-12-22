import os
import random
import sys
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_sync_db
from app.core.email_renderer import render_email
from app.core.rbac import RoleCode, RoleScope, UserStatus
from app.core.time_utils import utcnow
from app.modules.admin_iam.models import Role, User, UserRole

API_PREFIX = settings.API_V1_PREFIX.rstrip("/")
RUN_OCTET = random.randint(10, 240)
TAG = uuid.uuid4().hex[:6]


def _ip_headers(step: int, token: str | None = None) -> dict[str, str]:
    headers = {"X-Forwarded-For": f"10.250.{RUN_OCTET}.{step}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _expect(resp: httpx.Response, expected: int, label: str) -> None:
    if resp.status_code != expected:
        raise AssertionError(
            f"[FAIL] {label}: expected HTTP {expected}, got {resp.status_code} -> {resp.text}"
        )
    print(f"[PASS] {label} ({resp.status_code})")


def _check_email_templates() -> None:
    samples = [
        (
            "staff_welcome.html",
            {
                "badge_label": "Staff Onboarding",
                "full_name": "Test Manager",
                "staff_code": "IIDRC-CM-001",
                "role_name": "Case Manager",
                "email": "cm@iidrc.com",
                "temp_password": "Temp!Password12",
                "login_url": "https://iidrc.com/login",
            },
        ),
        (
            "role_promoted.html",
            {
                "badge_label": "Role Promotion",
                "full_name": "Test Manager",
                "old_staff_code": "IIDRC-CM-001",
                "new_staff_code": "IIDRC-AD-001",
                "old_role_name": "Case Manager",
                "new_role_name": "Admin",
                "temp_password": "Temp!Password34",
                "effective_at_ist": "21 Dec 2026, 11:15 PM IST",
                "reason": "Annual promotion",
                "login_url": "https://iidrc.com/login",
            },
        ),
        (
            "password_reset_decision.html",
            {
                "badge_label": "Reset Approved",
                "full_name": "Test Manager",
                "staff_code": "IIDRC-AD-001",
                "approved": True,
                "temp_password": "Temp!Password56",
                "review_note": "Verified on call",
                "decided_at_ist": "21 Dec 2026, 11:20 PM IST",
                "login_url": "https://iidrc.com/login",
            },
        ),
        (
            "password_reset_decision.html",
            {
                "badge_label": "Reset Rejected",
                "full_name": "Test Manager",
                "staff_code": "IIDRC-AD-001",
                "approved": False,
                "temp_password": None,
                "review_note": "Could not verify identity",
                "decided_at_ist": "21 Dec 2026, 11:21 PM IST",
                "login_url": "https://iidrc.com/login",
            },
        ),
        (
            "password_reset_link.html",
            {
                "badge_label": "Password Recovery",
                "full_name": "Test Claimant",
                "reset_url": "https://iidrc.com/reset-password?token=abc123",
                "expires_minutes": 30,
            },
        ),
        (
            "borrower_portal_otp.html",
            {
                "badge_label": "Borrower Verification",
                "full_name": "Test Borrower",
                "loan_id": "LN-2026-0001",
                "otp_code": "482910",
                "expires_minutes": 10,
            },
        ),
    ]
    for name, ctx in samples:
        html, plain = render_email(name, ctx)
        assert len(html) > 200 and len(plain) > 20, f"Empty render for {name}"
        assert "&#34;" not in html, f"Escaped quote detected in {name}"
    print("[PASS] All 5 email templates render cleanly (including approved/rejected branches)")


def _create_temp_respondent(loan_id: str, email: str) -> None:
    with get_sync_db() as session:
        role = session.execute(
            select(Role).where(Role.code == RoleCode.RESPONDENT.value)
        ).scalar_one()
        user = User(
            email=email,
            full_name=f"E2E Borrower {TAG}",
            loan_id=loan_id,
            scope=RoleScope.CASE_PARTY.value,
            status=UserStatus.ACTIVE.value,
            token_version=1,
            must_change_password=False,
        )
        session.add(user)
        session.flush()
        session.add(UserRole(user_id=user.id, role_id=role.id, assigned_by_id=None))


def main() -> None:
    base_url = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
    sa_email = (
        getattr(settings, "SEED_SUPERADMIN_EMAIL", None)
        or os.getenv("SEED_SUPERADMIN_EMAIL")
        or "superadmin@iidrc.com"
    )
    sa_password = (
        getattr(settings, "SEED_SUPERADMIN_PASSWORD", None)
        or os.getenv("SEED_SUPERADMIN_PASSWORD")
        or ""
    )
    if not sa_password:
        print("[FAIL] SEED_SUPERADMIN_PASSWORD is not set in environment.", file=sys.stderr)
        sys.exit(1)

    print(f"=== Phase 3B E2E Verification against {base_url} (tag={TAG}) ===")
    _check_email_templates()

    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        # 1. Unauthenticated lock on /admin/jobs
        r = client.get(f"{API_PREFIX}/admin/jobs", headers=_ip_headers(1))
        _expect(r, 401, "Unauthenticated GET /admin/jobs blocked")

        # 2. Super Admin login + /auth/me + /admin/jobs
        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": sa_email, "password": sa_password},
            headers=_ip_headers(2),
        )
        _expect(r, 200, "Super Admin login")
        sa_data = r.json()
        sa_token = sa_data["access_token"]
        sa_id = sa_data["user"]["id"]

        r = client.get(f"{API_PREFIX}/auth/me", headers=_ip_headers(2, sa_token))
        _expect(r, 200, "Super Admin GET /auth/me")
        assert "SUPER_ADMIN" in r.json()["roles"], r.text

        r = client.get(f"{API_PREFIX}/admin/jobs", headers=_ip_headers(2, sa_token))
        _expect(r, 200, "Super Admin GET /admin/jobs")

        # 3. Claimant self-registration boundary (ignores role_code/scope)
        cl_email = f"claimant_{TAG}@iidrc.com"
        cl_pass = "Claimant!Pass2026"
        r = client.post(
            f"{API_PREFIX}/auth/register",
            json={
                "email": cl_email,
                "password": cl_pass,
                "full_name": f"E2E Claimant {TAG}",
                "role_code": "SUPER_ADMIN",
                "scope": "PLATFORM",
            },
            headers=_ip_headers(3),
        )
        _expect(r, 201, "Claimant self-registration")
        cl_reg = r.json()
        assert cl_reg["roles"] == ["CLAIMANT"] and cl_reg["scope"] == "CASE_PARTY", cl_reg

        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": cl_email, "password": cl_pass},
            headers=_ip_headers(3),
        )
        _expect(r, 200, "Claimant login")
        cl_at1 = r.json()["access_token"]
        cl_rt1 = r.json()["refresh_token"]

        r = client.get(f"{API_PREFIX}/admin/jobs", headers=_ip_headers(3, cl_at1))
        _expect(r, 403, "Claimant blocked from GET /admin/jobs")

        # 4. Refresh token rotation & replay detection
        r = client.post(
            f"{API_PREFIX}/auth/refresh",
            json={"refresh_token": cl_rt1},
            headers=_ip_headers(4),
        )
        _expect(r, 200, "Refresh token rotation (rt1 -> rt2)")
        cl_at2 = r.json()["access_token"]
        cl_rt2 = r.json()["refresh_token"]

        r = client.post(
            f"{API_PREFIX}/auth/refresh",
            json={"refresh_token": cl_rt1},
            headers=_ip_headers(4),
        )
        _expect(r, 401, "Replaying old refresh token (rt1) rejected")

        r = client.get(f"{API_PREFIX}/auth/me", headers=_ip_headers(4, cl_at2))
        _expect(r, 401, "Replay killed rotated access token (at2)")

        r = client.post(
            f"{API_PREFIX}/auth/refresh",
            json={"refresh_token": cl_rt2},
            headers=_ip_headers(4),
        )
        _expect(r, 401, "Replay killed rotated refresh token (rt2)")

        # 5. Lockout after 5 failed attempts (dedicated user so SA is untouched)
        lock_email = f"lock_{TAG}@iidrc.com"
        r = client.post(
            f"{API_PREFIX}/auth/register",
            json={
                "email": lock_email,
                "password": "LockUser!Pass2026",
                "full_name": f"E2E Lockout {TAG}",
            },
            headers=_ip_headers(5),
        )
        _expect(r, 201, "Dedicated lockout test user registered")
        lock_id = r.json()["id"]

        for attempt in range(5):
            r = client.post(
                f"{API_PREFIX}/auth/login",
                json={"email": lock_email, "password": "Wrong!Password99"},
                headers=_ip_headers(50 + attempt),
            )
            _expect(r, 401, f"Failed login attempt {attempt + 1}/5")

        r = client.get(f"{API_PREFIX}/admin/users/{lock_id}", headers=_ip_headers(5, sa_token))
        _expect(r, 200, "Inspect locked user detail")
        assert r.json()["locked_until"] is not None, f"Expected locked_until set: {r.text}"
        print("[PASS] Account locked_until persisted after 5 failures")

        # 6. External self-service password reset + logout
        r = client.post(
            f"{API_PREFIX}/auth/forgot-password",
            json={"email": cl_email},
            headers=_ip_headers(6),
        )
        _expect(r, 200, "External forgot-password")
        reset_token = r.json().get("debug_reset_token")
        if reset_token:
            cl_new_pass = "Claimant!New2027"
            r = client.post(
                f"{API_PREFIX}/auth/reset-password",
                json={"token": reset_token, "new_password": cl_new_pass},
                headers=_ip_headers(6),
            )
            _expect(r, 200, "External reset-password consumed")

            r = client.post(
                f"{API_PREFIX}/auth/login",
                json={"email": cl_email, "password": cl_new_pass},
                headers=_ip_headers(6),
            )
            _expect(r, 200, "Claimant login with reset password")
            cl_at3 = r.json()["access_token"]
            cl_rt3 = r.json()["refresh_token"]

            r = client.post(
                f"{API_PREFIX}/auth/logout",
                json={"refresh_token": cl_rt3},
                headers=_ip_headers(6, cl_at3),
            )
            _expect(r, 200, "Claimant logout")

            r = client.get(f"{API_PREFIX}/auth/me", headers=_ip_headers(6, cl_at3))
            _expect(r, 401, "Logged-out access token blacklisted")
        else:
            print("[SKIP] debug_reset_token omitted (DEMO_MODE/USE_MOCK_NOTICES disabled)")

        # 7. Staff provisioning (CM) -> login by staff_code -> promote to ADMIN
        cm_email = f"cm_{TAG}@iidrc.com"
        cm_pass = "CaseMgr!Pass2026"
        r = client.post(
            f"{API_PREFIX}/admin/users",
            json={
                "email": cm_email,
                "full_name": f"E2E Manager {TAG}",
                "role_code": "CASE_MANAGER",
                "password": cm_pass,
            },
            headers=_ip_headers(7, sa_token),
        )
        _expect(r, 201, "Provision Case Manager")
        cm_data = r.json()
        cm_id = cm_data["id"]
        cm_code = cm_data["staff_code"]
        assert cm_code.startswith("IIDRC-CM-"), cm_data
        assert cm_data["must_change_password"] is True, cm_data

        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": cm_code, "password": cm_pass},
            headers=_ip_headers(7),
        )
        _expect(r, 200, f"Case Manager login via staff_code ({cm_code})")
        cm_old_token = r.json()["access_token"]

        r = client.post(
            f"{API_PREFIX}/admin/users/{cm_id}/promote",
            json={"target_role_code": "ADMIN", "reason": "E2E promotion test"},
            headers=_ip_headers(7, sa_token),
        )
        _expect(r, 200, "Promote CM -> ADMIN (Role-Bound ID rotation)")
        promo = r.json()
        ad_code = promo["new_staff_code"]
        ad_temp_pass = promo.get("debug_temporary_password")
        assert ad_code.startswith("IIDRC-AD-"), promo
        print(f"[PASS] Staff ID rotated: {cm_code} -> {ad_code}")

        r = client.get(f"{API_PREFIX}/auth/me", headers=_ip_headers(7, cm_old_token))
        _expect(r, 401, "Old CM token invalidated after promotion")

        r = client.get(f"{API_PREFIX}/admin/users/{cm_id}", headers=_ip_headers(7, sa_token))
        _expect(r, 200, "Fetch promoted user detail")
        history = r.json()["staff_code_history"]
        assert len(history) >= 1 and history[0]["old_staff_code"] == cm_code, history
        print("[PASS] staff_code_history recorded promotion")

        r = client.get(
            f"{API_PREFIX}/admin/audit-logs",
            params={"entity_id": cm_id, "action": "USER_LOGIN"},
            headers=_ip_headers(7, sa_token),
        )
        _expect(r, 200, "Fetch historical CM login audit log")
        logs = r.json()["items"]
        assert any(row["actor_staff_code_snapshot"] == cm_code for row in logs), logs
        print(f"[PASS] Historical audit snapshot preserved as {cm_code}")

        # 8. Delegation grant / verify / revoke + escalation guard
        ad_token = None
        if ad_temp_pass:
            r = client.post(
                f"{API_PREFIX}/auth/login",
                json={"email": cm_email, "password": ad_temp_pass},
                headers=_ip_headers(8),
            )
            _expect(r, 200, f"Promoted ADMIN login ({ad_code})")
            ad_token = r.json()["access_token"]

            r = client.get(f"{API_PREFIX}/admin/audit-logs", headers=_ip_headers(8, ad_token))
            _expect(r, 403, "ADMIN blocked from audit-logs before delegation")

            expires_at = (utcnow() + timedelta(hours=1)).isoformat()
            r = client.post(
                f"{API_PREFIX}/admin/users/{cm_id}/delegations",
                json={
                    "permission_codes": ["audit:logs:read"],
                    "reason": "Temporary audit review",
                    "expires_at": expires_at,
                },
                headers=_ip_headers(8, sa_token),
            )
            _expect(r, 201, "Super Admin grants audit:logs:read delegation")

            r = client.get(f"{API_PREFIX}/admin/audit-logs", headers=_ip_headers(8, ad_token))
            _expect(r, 200, "ADMIN can read audit-logs with active delegation")

            r = client.delete(
                f"{API_PREFIX}/admin/users/{cm_id}/delegations/audit:logs:read",
                headers=_ip_headers(8, sa_token),
            )
            _expect(r, 200, "Super Admin revokes audit:logs:read delegation")

            r = client.get(f"{API_PREFIX}/admin/audit-logs", headers=_ip_headers(8, ad_token))
            _expect(r, 403, "ADMIN blocked from audit-logs after revocation")

            r = client.patch(
                f"{API_PREFIX}/admin/users/{sa_id}/status",
                json={"status": "SUSPENDED", "reason": "Escalation test"},
                headers=_ip_headers(8, ad_token),
            )
            _expect(r, 403, "ADMIN cannot suspend SUPER_ADMIN")
        else:
            print("[SKIP] Promotion temp password omitted (DEMO_MODE/USE_MOCK_NOTICES disabled)")

        # 9. Staff password reset approval queue
        r = client.post(
            f"{API_PREFIX}/auth/forgot-password",
            json={"email": cm_email, "reason": "Forgot after promotion"},
            headers=_ip_headers(9),
        )
        _expect(r, 200, "Staff forgot-password submits approval ticket")
        assert "debug_reset_token" not in r.json(), "Staff must not get self-service token"

        r = client.get(
            f"{API_PREFIX}/admin/password-reset-requests",
            params={"status": "PENDING"},
            headers=_ip_headers(9, sa_token),
        )
        _expect(r, 200, "Super Admin lists PENDING reset requests")
        matches = [item for item in r.json()["items"] if item["user_id"] == cm_id]
        assert matches, "Staff reset ticket not found in PENDING queue"
        ticket_id = matches[0]["id"]

        r = client.post(
            f"{API_PREFIX}/admin/password-reset-requests/{ticket_id}/approve",
            json={"review_note": "Approved in E2E test"},
            headers=_ip_headers(9, sa_token),
        )
        _expect(r, 200, "Super Admin approves staff reset ticket")
        assert r.json()["status"] == "APPROVED", r.text

        if ad_token:
            r = client.get(f"{API_PREFIX}/auth/me", headers=_ip_headers(9, ad_token))
            _expect(r, 401, "Approved reset killed staff active session")

        # 10. Borrower Loan_ID + OTP login
        loan_id = f"LN-E2E-{TAG.upper()}"
        resp_email = f"borrower_{TAG}@iidrc.com"
        _create_temp_respondent(loan_id, resp_email)

        r = client.post(
            f"{API_PREFIX}/auth/borrower/request-otp",
            json={"loan_id": loan_id},
            headers=_ip_headers(10),
        )
        _expect(r, 200, "Borrower request OTP")
        otp_code = r.json().get("debug_otp")
        if otp_code:
            r = client.post(
                f"{API_PREFIX}/auth/borrower/verify-otp",
                json={"loan_id": loan_id, "otp": otp_code},
                headers=_ip_headers(10),
            )
            _expect(r, 200, "Borrower verify OTP")
            assert r.json()["user"]["roles"] == ["RESPONDENT"], r.text
            assert r.json()["user"]["loan_id"] == loan_id, r.text

            r = client.post(
                f"{API_PREFIX}/auth/borrower/verify-otp",
                json={"loan_id": loan_id, "otp": otp_code},
                headers=_ip_headers(10),
            )
            _expect(r, 401, "Replaying consumed borrower OTP rejected")
        else:
            print("[SKIP] debug_otp omitted (DEMO_MODE/USE_MOCK_NOTICES disabled)")

        # 11. Last Super Admin guardrail
        r = client.get(
            f"{API_PREFIX}/admin/users",
            params={"role_code": "SUPER_ADMIN", "status": "ACTIVE"},
            headers=_ip_headers(11, sa_token),
        )
        _expect(r, 200, "Count active SUPER_ADMIN users")
        if r.json()["total"] == 1:
            r = client.patch(
                f"{API_PREFIX}/admin/users/{sa_id}/status",
                json={"status": "SUSPENDED", "reason": "Guardrail test"},
                headers=_ip_headers(11, sa_token),
            )
            _expect(r, 409, "Last Super Admin suspend blocked (409 Conflict)")
        else:
            print(f"[SKIP] {r.json()['total']} active Super Admins present; guardrail not triggered")

        # 12. Roles, permissions & SHA-256 audit chain integrity
        r = client.get(f"{API_PREFIX}/admin/roles", headers=_ip_headers(12, sa_token))
        _expect(r, 200, "List roles")
        assert len(r.json()) >= 6, r.text

        r = client.get(f"{API_PREFIX}/admin/permissions", headers=_ip_headers(12, sa_token))
        _expect(r, 200, "List permissions")
        assert len(r.json()) >= 40, r.text

        r = client.get(f"{API_PREFIX}/admin/audit-logs/verify", headers=_ip_headers(12, sa_token))
        _expect(r, 200, "Verify SHA-256 audit log hash chain")
        verify_data = r.json()
        assert verify_data["valid"] is True and verify_data["checked_count"] >= 5, verify_data
        print(
            f"[PASS] Audit chain intact: valid=True, checked_count={verify_data['checked_count']}"
        )

    print("=== ALL PHASE 3B E2E CHECKS PASSED ===")


if __name__ == "__main__":
    main()