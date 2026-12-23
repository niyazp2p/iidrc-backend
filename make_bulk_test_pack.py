import csv
import io
import zipfile
from pathlib import Path
import openpyxl

out_dir = Path("bulk_test_pack")
out_dir.mkdir(exist_ok=True)

headers = [
    "Name of the Borrower *",
    "Borrower's Email *",
    "Borrower's Number *",
    "Borrower's Address *",
    "Loan ID *",
    "Name of the Co-borrower 1",
    "Co-borrower's Email1",
    "Co-borrower's Number 1",
]

rows = [
    [
        "Rohan Sharma",
        "rohan.sharma@example.com",
        "9876543210",
        "14 MG Road, New Delhi 110001",
        "LN100234",
        "Priya Sharma",
        "priya.sharma@example.com",
        "9876543211",
    ],
    [
        "Ananya Verma",
        "ananya.verma@example.com",
        "9876543212",
        "22 Link Road, Mumbai 400001",
        "LN100235",
        "",
        "",
        "",
    ],
    [
        "Vikram Nair",
        "vikram.nair@example.com",
        "123",  # intentionally invalid phone for testing
        "9 Residency Road, Bengaluru 560001",
        "LN100236",
        "",
        "",
        "",
    ],
]

# 1. Excel workbook with Sheet1
wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Sheet1"
ws.append(headers)
for r in rows:
    ws.append(r)
xlsx_path = out_dir / "iidrc_sample_bulk_cases.xlsx"
wb.save(xlsx_path)

# 2. CSV mirror
csv_path = out_dir / "iidrc_sample_bulk_cases.csv"
with csv_path.open("w", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    writer.writerow(headers)
    writer.writerows(rows)

# 3. Minimal valid PDF bytes helper
def fake_pdf(label: str) -> bytes:
    return (
        f"%PDF-1.4\n1 0 obj<< /Type /Catalog >>endobj\n"
        f"% {label}\n%%EOF\n"
    ).encode("utf-8")

# 4. ZIP archive with Loan_ID-prefixed PDFs + 1 orphan + 1 traversal entry
zip_path = out_dir / "iidrc_sample_docs.zip"
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("LN100234_SOA.pdf", fake_pdf("LN100234 Statement of Account"))
    zf.writestr("LN100234_AGREEMENT.pdf", fake_pdf("LN100234 Loan Agreement"))
    zf.writestr("LN999999_KYC.pdf", fake_pdf("Orphan PDF not in Sheet1"))
    zf.writestr("../evil.txt", b"path traversal test")

print("Generated:", xlsx_path, csv_path, zip_path)