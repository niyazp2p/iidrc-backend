import io
import os
import random
import sys
import time
import uuid
import zipfile

import httpx

from app.core.config import settings
from app.core.email_renderer import render_email
from app.workers.tasks.document_tasks import extract_loan_id_from_filename, is_safe_zip_member

API_PREFIX = settings.API_V1_PREFIX.rstrip("/")
RUN_OCTET = random.randint(10, 240)
TAG = uuid.uuid4().hex[:6]


def _headers(step: int, token: str | None = None) -> dict[str, str]:
    h = {"X-Forwarded-For": f"10.252.{RUN_OCTET}.{step}"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _expect(resp: httpx.Response, expected: int, label: str) -> None:
    if resp.status_code != expected:
        raise AssertionError(
            f"[FAIL] {label}: expected {expected}, got {resp.status_code} -> {resp.text}"
        )
    print(f"[PASS] {label} ({resp.status_code})")


def _check_helpers() -> None:
    assert is_safe_zip_member("LN100_SOA.pdf") is True
    assert is_safe_zip_member("../etc/passwd") is False
    assert is_safe_zip_member("/abs/path.pdf") is False
    assert is_safe_zip_member("__MACOSX/._LN100_SOA.pdf") is False
    assert extract_loan_id_from_filename("LN-2026-100_SOA.pdf") == "LN-2026-100"

    html, text = render_email(
        "bulk_import_summary.html",
        {
            "badge_label": "Bulk Import Summary",
            "full_name": "Super Admin",
            "batch_code": "IMP-2026-0001",
            "file_name": "batch.csv",
            "status": "COMPLETED",
            "total_rows": 2,
            "valid_rows": 2,
            "invalid_rows": 0,
            "created_cases_count": 2,
            "completed_at_ist": "22 Dec 2026, 12:45 AM IST",
            "batch_url": "https://iidrc.com/admin/case-imports/test",
        },
    )
    assert "IMP-2026-0001" in html and len(text) > 20
    print("[PASS] ZIP security helpers & bulk_import_summary.html template")


def _build_csv_with_intentional_error(loan_ok: str, loan_bad: str) -> bytes:
    csv_text = (
        "loan_id,title,dispute_category,claim_amount,interest_rate,currency,default_date,"
        "claimant_name,claimant_email,claimant_phone,respondent_name,respondent_email,respondent_phone,respondent_address,description\n"
        f"{loan_ok},Case OK {TAG},Arbitration,150000.00,12.0,INR,2026-06-01,"
        f"Org {TAG},org_{TAG}@iidrc.com,+919811111111,Resp One {TAG},r1_{TAG}@iidrc.com,+919822222222,Delhi,Valid row\n"
        f"{loan_bad},Case Bad {TAG},Arbitration,-50.00,12.0,INR,2026-06-01,"
        f"Org {TAG},org_{TAG}@iidrc.com,+919811111111,Resp Two {TAG},r2_{TAG}@iidrc.com,+919822222222,Mumbai,Negative amount row\n"
    )
    return csv_text.encode("utf-8")


def _build_zip_bytes(loan_ok: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{loan_ok}_SOA.pdf", b"%PDF-1.4 mock statement of account")
        zf.writestr("../evil.txt", b"traversal attempt")
    return buf.getvalue()


def main() -> None:
    base_url = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
    sa_email = os.getenv("SEED_SUPERADMIN_EMAIL", settings.SEED_SUPERADMIN_EMAIL or "superadmin@iidrc.com")
    sa_password = os.getenv("SEED_SUPERADMIN_PASSWORD", settings.SEED_SUPERADMIN_PASSWORD or "")
    if not sa_password:
        print("[FAIL] SEED_SUPERADMIN_PASSWORD missing.", file=sys.stderr)
        sys.exit(1)

    _check_helpers()
    loan_ok = f"LN5OK-{TAG.upper()}"
    loan_bad = f"LN5BAD-{TAG.upper()}"

    with httpx.Client(base_url=base_url, timeout=20.0) as client:
        r = client.post(
            f"{API_PREFIX}/auth/login",
            json={"email": sa_email, "password": sa_password},
            headers=_headers(1),
        )
        _expect(r, 200, "Super Admin login")
        sa_token = r.json()["access_token"]

        # 1. Template download
        r = client.get(f"{API_PREFIX}/case-imports/template", headers=_headers(2, sa_token))
        _expect(r, 200, "Download XLSX import template")
        assert len(r.content) > 1000

        # 2. Upload CSV with intentional error on row 2
        csv_bytes = _build_csv_with_intentional_error(loan_ok, loan_bad)
        r = client.post(
            f"{API_PREFIX}/case-imports/upload",
            files={"file": (f"batch_{TAG}.csv", csv_bytes, "text/csv")},
            headers=_headers(3, sa_token),
        )
        _expect(r, 201, "Upload CSV import batch")
        batch_id = r.json()["id"]

        # Poll worker parse/validate up to ~15s
        batch_data = {}
        for _ in range(15):
            time.sleep(1.0)
            r = client.get(f"{API_PREFIX}/case-imports/{batch_id}", headers=_headers(3, sa_token))
            _expect(r, 200, "Poll batch status")
            batch_data = r.json()
            if batch_data["status"] in {"HAS_ERRORS", "VALIDATED", "FAILED"}:
                break
        assert batch_data.get("status") == "HAS_ERRORS", batch_data
        assert batch_data.get("invalid_rows") == 1, batch_data
        print("[PASS] Worker detected intentional row 2 error (HAS_ERRORS)")

        # 3. Inline fix row 2 -> revalidate -> confirm
        r = client.patch(
            f"{API_PREFIX}/case-imports/{batch_id}/rows/2",
            json={"updates": {"claim_amount": "180000.00"}},
            headers=_headers(4, sa_token),
        )
        _expect(r, 200, "Inline fix row 2")

        r = client.post(f"{API_PREFIX}/case-imports/{batch_id}/revalidate", headers=_headers(4, sa_token))
        _expect(r, 200, "Revalidate batch")
        assert r.json()["invalid_rows"] == 0 and r.json()["valid_rows"] == 2, r.json()

        r = client.post(
            f"{API_PREFIX}/case-imports/{batch_id}/confirm",
            json={"register_immediately": True, "allow_partial": False},
            headers=_headers(4, sa_token),
        )
        _expect(r, 202, "Confirm batch") if r.status_code == 202 else _expect(r, 200, "Confirm batch")

        for _ in range(20):
            time.sleep(1.0)
            r = client.get(f"{API_PREFIX}/case-imports/{batch_id}", headers=_headers(4, sa_token))
            batch_data = r.json()
            if batch_data["status"] in {"COMPLETED", "PARTIAL", "FAILED"}:
                break
        assert batch_data.get("created_cases_count") == 2, batch_data
        print("[PASS] Batch confirmed & 2 cases created")

        # 4. ZIP upload + report (path traversal rejected, Loan_ID matched)
        zip_bytes = _build_zip_bytes(loan_ok)
        r = client.post(
            f"{API_PREFIX}/case-imports/{batch_id}/documents-zip",
            files={"file": (f"docs_{TAG}.zip", zip_bytes, "application/zip")},
            headers=_headers(5, sa_token),
        )
        _expect(r, 202, "Upload documents ZIP")

        for _ in range(20):
            time.sleep(1.0)
            r = client.get(
                f"{API_PREFIX}/case-imports/{batch_id}/documents-zip/report",
                headers=_headers(5, sa_token),
            )
            _expect(r, 200, "Fetch ZIP report")
            rep = r.json()
            if rep.get("counts"):
                break
        assert rep["counts"].get("REJECTED", 0) >= 1, rep
        print("[PASS] ZIP security guard & report verified")

        # 5. 16-field formula-safe CSV export
        r = client.get(f"{API_PREFIX}/cases/export/csv", headers=_headers(6, sa_token))
        _expect(r, 200, "Export 16-field CSV")
        header_line = r.content.decode("utf-8-sig").splitlines()[0]
        assert len(header_line.split(",")) == 16, header_line
        print("[PASS] 16-field CSV export verified")

        # 6. Audit chain verification
        r = client.get(f"{API_PREFIX}/admin/audit-logs/verify", headers=_headers(7, sa_token))
        _expect(r, 200, "Verify audit hash chain")
        assert r.json()["valid"] is True, r.json()

    print("=== ALL PHASE 5 E2E CHECKS PASSED ===")


if __name__ == "__main__":
    main()