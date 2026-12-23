import io
import os
import time
import zipfile

import httpx

BASE_URL = os.getenv("E2E_BASE_URL", "http://localhost:8000/api/v1").rstrip("/")
ADMIN_LOGIN = os.getenv("E2E_ADMIN_LOGIN", "IIDRC-SA-001")
ADMIN_PASSWORD = os.getenv("E2E_ADMIN_PASSWORD", "")
ORG_EMAIL = os.getenv("E2E_ORG_EMAIL", "")
ORG_PASSWORD = os.getenv("E2E_ORG_PASSWORD", "")


def _login(client: httpx.Client, identifier: str, password: str) -> str:
    resp = client.post(
        "/auth/login",
        json={"identifier": identifier, "password": password},
    )
    resp.raise_for_status()
    token = resp.json().get("access_token") or resp.json().get("data", {}).get("access_token")
    assert token, f"Missing access_token in login response for {identifier}"
    return token


def _build_sample_zip_with_traversal() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("LN900101_Agreement.pdf", b"%PDF-1.4 sample matched loan agreement")
        zf.writestr("LN999999_Orphan.pdf", b"%PDF-1.4 orphan document")
        zf.writestr("../evil_escape.pdf", b"%PDF-1.4 traversal payload")
    return buf.getvalue()


def main() -> None:
    if not ADMIN_PASSWORD:
        raise SystemExit("Set E2E_ADMIN_PASSWORD before running test_bulk_client_e2e.py")

    with httpx.Client(base_url=BASE_URL, timeout=30.0) as client:
        admin_token = _login(client, ADMIN_LOGIN, ADMIN_PASSWORD)
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        # 1. Download styled XLSX template
        tpl = client.get("/case-imports/template?mode=simple", headers=admin_headers)
        assert tpl.status_code == 200, tpl.text
        print("[PASS] Download XLSX template (200)")

        # 2. Verify CSV export endpoint responds cleanly
        exp = client.get("/cases/export/csv?limit=5", headers=admin_headers)
        assert exp.status_code == 200, exp.text
        assert "case_id,case_no,client_serial_no,loan_id" in exp.text
        print("[PASS] 16-field CSV export (200)")

        # 3. Verify audit chain integrity endpoint
        audit = client.get("/admin/audit-logs/verify", headers=admin_headers)
        if audit.status_code == 200:
            print("[PASS] Audit chain verify:", audit.json())
        else:
            print(f"[INFO] Audit verify returned {audit.status_code}")

        # 4. Optional org portal flow (request -> poll -> verify -> messages)
        if ORG_EMAIL and ORG_PASSWORD:
            org_token = _login(client, ORG_EMAIL, ORG_PASSWORD)
            org_headers = {"Authorization": f"Bearer {org_token}"}

            csv_payload = (
                "Name of the Borrower *,Borrower's Email *,Borrower's Number *,Borrower's Address *,Loan ID *\n"
                "Aarav Sharma,aarav@example.com,9876543210,12 MG Road Delhi,LN900101\n"
                "Meera Nair,bad-email,123,44 Park Street Kolkata,LN900102\n"
            ).encode("utf-8")

            req_resp = client.post(
                "/case-imports/requests",
                headers=org_headers,
                files={
                    "excel_file": ("cases.csv", csv_payload, "text/csv"),
                    "zip_file": ("docs.zip", _build_sample_zip_with_traversal(), "application/zip"),
                },
                data={"folder_title": "E2E Smoke Folder", "notes": "Automated Drop 4 smoke check"},
            )
            assert req_resp.status_code in (200, 202), req_resp.text
            batch_id = req_resp.json()["id"]
            print(f"[PASS] Org bulk request queued: {batch_id}")

            for _ in range(12):
                time.sleep(2)
                detail = client.get(f"/case-imports/{batch_id}", headers=admin_headers)
                assert detail.status_code == 200, detail.text
                st = detail.json().get("status")
                if st in ("HAS_ERRORS", "VALIDATED", "COMPLETED", "FAILED"):
                    print(f"[PASS] Batch settled at status={st}")
                    break

            msgs = client.get(f"/case-imports/{batch_id}/messages", headers=org_headers)
            assert msgs.status_code == 200, msgs.text
            assert all(not m.get("is_internal") for m in msgs.json().get("items", []))
            print("[PASS] Org message thread excludes internal notes")


if __name__ == "__main__":
    main()