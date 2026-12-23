#!/usr/bin/env python3
"""
IIDRC ODR — Detailed Bulk Case Intake Demo Pack Generator
Generates:
  1. 01_happy_path/         -> Clean 5-case batch (Excel, CSV, ZIP) for live demo
  2. 02_qa_discrepancies/   -> 8-row QA batch testing all Excel + ZIP edge cases
  3. 03_resubmission_fixed/ -> Corrected replacement pack for resubmission flow
  4. manifest.json          -> SHA-256 checksums, sizes, and expected outcomes
  5. DEMO_GUIDE.txt         -> Step-by-step operator script for walkthroughs

Requirements:
  pip install openpyxl reportlab
  (reportlab is optional; falls back to minimal valid PDF bytes if absent)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

try:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas as rl_canvas

    HAS_REPORTLAB = True
except ImportError:
    HAS_REPORTLAB = False


# Exact Sheet1 headers expected by the IIDRC alias mapper
SHEET1_HEADERS = [
    "Name of the Borrower *",
    "Borrower's Email *",
    "Borrower's Number *",
    "Borrower's Address *",
    "Loan ID *",
    "Name of the Co-borrower 1",
    "Co-borrower's Email1",
    "Co-borrower's Number 1",
]


@dataclass
class CaseRow:
    borrower_name: str
    borrower_email: str
    borrower_phone: str
    borrower_address: str
    loan_id: str
    co_borrower_name: str = ""
    co_borrower_email: str = ""
    co_borrower_phone: str = ""
    expected_row_status: str = "VALID"
    expected_pdf_status: str = "MATCHED"
    notes: str = ""

    def to_sheet_values(self) -> list[str]:
        return [
            self.borrower_name,
            self.borrower_email,
            self.borrower_phone,
            self.borrower_address,
            self.loan_id,
            self.co_borrower_name,
            self.co_borrower_email,
            self.co_borrower_phone,
        ]


@dataclass
class ZipDocSpec:
    archive_name: str
    title: str
    body_lines: list[str]
    mode: str = "digital_pdf"  # digital_pdf | scanned_pdf | raw_bytes
    raw_content: bytes | None = None
    expected_artifact_status: str = "MATCHED"
    expected_doc_type: str = "OTHER"
    notes: str = ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_pdf_bytes(title: str, body_lines: list[str], *, scanned: bool = False) -> bytes:
    """
    Build a valid PDF.
    - scanned=False: includes selectable text so pypdf can verify Loan_ID / name.
    - scanned=True:  blank/image-like page with NO selectable text (tests no false warning).
    """
    if HAS_REPORTLAB:
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=A4)
        c.setTitle(title)
        if not scanned:
            width, height = A4
            c.setFont("Helvetica-Bold", 14)
            c.drawString(50, height - 60, "APEX RETAIL FINANCE DEMO LTD. (IIDRC ODR)")
            c.setFont("Helvetica-Bold", 12)
            c.drawString(50, height - 90, title)
            c.setLineWidth(0.75)
            c.line(50, height - 100, width - 50, height - 100)

            y = height - 130
            c.setFont("Helvetica", 10)
            for line in body_lines:
                c.drawString(50, y, line)
                y -= 18
                if y < 60:
                    c.showPage()
                    y = height - 60
                    c.setFont("Helvetica", 10)

            c.setFont("Helvetica-Oblique", 8)
            c.drawString(
                50,
                35,
                "Synthetic demo document generated for IIDRC ODR testing. Contains no real PII.",
            )
        else:
            # Draw a simple vector rectangle representing a scanned image with no text layer
            c.setStrokeColorRGB(0.6, 0.6, 0.6)
            c.rect(70, 350, 450, 300, stroke=1, fill=0)
        c.showPage()
        c.save()
        return buf.getvalue()

    # Pure-Python minimal PDF 1.4 fallback
    if scanned:
        return (
            b"%PDF-1.4\n"
            b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
            b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
            b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] >>endobj\n"
            b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n"
            b"0000000058 00000 n \n0000000115 00000 n \n"
            b"trailer<< /Size 4 /Root 1 0 R >>\nstartxref\n190\n%%EOF\n"
        )

    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    text_ops = [f"BT /F1 12 Tf 50 780 Td ({_esc(title)}) Tj"]
    for idx, line in enumerate(body_lines, start=1):
        text_ops.append(f"0 -18 Td ({_esc(line)}) Tj")
    text_ops.append("ET")
    stream = "\n".join(text_ops).encode("latin-1", errors="replace")

    objects = [
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n",
        b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n",
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>endobj\n",
        b"4 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n",
        f"5 0 obj<< /Length {len(stream)} >>stream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def write_excel_and_csv(
    folder: Path,
    base_name: str,
    rows: list[CaseRow],
) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    xlsx_path = folder / f"{base_name}.xlsx"
    csv_path = folder / f"{base_name}.csv"

    # 1. Styled Excel workbook on Sheet1
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    header_fill = PatternFill(start_color="111214", end_color="111214", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FAF9F6")
    required_fill = PatternFill(start_color="2A2418", end_color="2A2418", fill_type="solid")

    ws.append(SHEET1_HEADERS)
    for col_idx, header in enumerate(SHEET1_HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = required_fill if "*" in header else header_fill
        cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    for row in rows:
        ws.append(row.to_sheet_values())

    # Auto-fit column widths
    for col_idx in range(1, len(SHEET1_HEADERS) + 1):
        col_letter = get_column_letter(col_idx)
        max_len = max(
            len(str(ws.cell(row=r, column=col_idx).value or ""))
            for r in range(1, len(rows) + 2)
        )
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 16), 44)

    ws.freeze_panes = "A2"
    wb.save(xlsx_path)

    # 2. UTF-8 CSV mirror
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(SHEET1_HEADERS)
        for row in rows:
            writer.writerow(row.to_sheet_values())

    return xlsx_path, csv_path


def write_zip_archive(
    zip_path: Path,
    docs: list[ZipDocSpec],
) -> list[dict[str, Any]]:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_meta: list[dict[str, Any]] = []

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for doc in docs:
            if doc.mode == "raw_bytes":
                payload = doc.raw_content if doc.raw_content is not None else b"test"
            elif doc.mode == "scanned_pdf":
                payload = build_pdf_bytes(doc.title, doc.body_lines, scanned=True)
            else:
                payload = build_pdf_bytes(doc.title, doc.body_lines, scanned=False)

            zf.writestr(doc.archive_name, payload)
            artifact_meta.append(
                {
                    "archive_name": doc.archive_name,
                    "mode": doc.mode,
                    "bytes_size": len(payload),
                    "sha256": sha256_bytes(payload),
                    "expected_artifact_status": doc.expected_artifact_status,
                    "expected_doc_type": doc.expected_doc_type,
                    "notes": doc.notes,
                }
            )

    return artifact_meta


def build_happy_path_pack(out_root: Path, prefix: str) -> dict[str, Any]:
    pack_dir = out_root / "01_happy_path"
    rows = [
        CaseRow(
            borrower_name="Rohan Sharma",
            borrower_email="rohan.sharma@example.test",
            borrower_phone="+919820100101",
            borrower_address="14 MG Road, Connaught Place, New Delhi 110001",
            loan_id=f"{prefix}101",
            co_borrower_name="Priya Sharma",
            co_borrower_email="priya.sharma@example.test",
            co_borrower_phone="+919820100102",
            expected_pdf_status="MULTIPLE_PDFS",
            notes="Valid row with co-borrower + 2 PDFs (LOAN_AGREEMENT & SOA).",
        ),
        CaseRow(
            borrower_name="Ananya Verma",
            borrower_email="ananya.verma@example.test",
            borrower_phone="+919820100103",
            borrower_address="22 Link Road, Bandra West, Mumbai 400050",
            loan_id=f"{prefix}102",
            expected_pdf_status="MATCHED",
            notes="Valid row + single LOAN_AGREEMENT PDF.",
        ),
        CaseRow(
            borrower_name="Karthik Iyer",
            borrower_email="karthik.iyer@example.test",
            borrower_phone="+919820100104",
            borrower_address="88 Indiranagar 100 Feet Rd, Bengaluru 560038",
            loan_id=f"{prefix}103",
            co_borrower_name="Meera Iyer",
            co_borrower_email="meera.iyer@example.test",
            co_borrower_phone="+919820100105",
            expected_pdf_status="MATCHED",
            notes="Valid row with co-borrower + SOA PDF.",
        ),
        CaseRow(
            borrower_name="Sneha Kulkarni",
            borrower_email="sneha.kulkarni@example.test",
            borrower_phone="+919820100106",
            borrower_address="402 FC Road, Shivajinagar, Pune 411004",
            loan_id=f"{prefix}104",
            expected_pdf_status="MATCHED",
            notes="Valid row + KYC PDF (synthetic PAN only).",
        ),
        CaseRow(
            borrower_name="Arjun Malhotra",
            borrower_email="arjun.malhotra@example.test",
            borrower_phone="+919820100107",
            borrower_address="19 Park Street, Kolkata 700016",
            loan_id=f"{prefix}105",
            expected_pdf_status="MATCHED",
            notes="Valid row + LOAN_AGREEMENT PDF.",
        ),
    ]

    docs = [
        ZipDocSpec(
            archive_name=f"{prefix}101_LOAN_AGREEMENT.pdf",
            title="LOAN AGREEMENT",
            body_lines=[
                f"Loan ID: {prefix}101",
                "Borrower: Rohan Sharma",
                "Co-Borrower: Priya Sharma",
                "Sanctioned Amount: INR 4,50,000.00",
                "Arbitration Clause: Disputes referred to IIDRC ODR.",
                "Seat of Arbitration: New Delhi",
            ],
            expected_doc_type="LOAN_AGREEMENT",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}101_SOA.pdf",
            title="STATEMENT OF ACCOUNT",
            body_lines=[
                f"Loan ID: {prefix}101",
                "Borrower: Rohan Sharma",
                "Principal Outstanding: INR 3,12,450.00",
                "Overdue Interest & Charges: INR 24,800.00",
                "Total Claimable Balance: INR 3,37,250.00",
            ],
            expected_doc_type="SOA",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}102_LOAN_AGREEMENT.pdf",
            title="LOAN AGREEMENT",
            body_lines=[
                f"Loan ID: {prefix}102",
                "Borrower: Ananya Verma",
                "Sanctioned Amount: INR 2,75,000.00",
                "Seat of Arbitration: New Delhi",
            ],
            expected_doc_type="LOAN_AGREEMENT",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}103_SOA.pdf",
            title="STATEMENT OF ACCOUNT",
            body_lines=[
                f"Loan ID: {prefix}103",
                "Borrower: Karthik Iyer",
                "Total Claimable Balance: INR 5,18,900.00",
            ],
            expected_doc_type="SOA",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}104_KYC.pdf",
            title="KYC VERIFICATION RECORD",
            body_lines=[
                f"Loan ID: {prefix}104",
                "Borrower: Sneha Kulkarni",
                "PAN Reference: ABCDE1234F (Synthetic)",
                "Government ID: [Redacted for Demo]",
                "Address Verified: Pune 411004",
            ],
            expected_doc_type="KYC",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}105_LOAN_AGREEMENT.pdf",
            title="LOAN AGREEMENT",
            body_lines=[
                f"Loan ID: {prefix}105",
                "Borrower: Arjun Malhotra",
                "Sanctioned Amount: INR 6,00,000.00",
            ],
            expected_doc_type="LOAN_AGREEMENT",
        ),
    ]

    xlsx_path, csv_path = write_excel_and_csv(pack_dir, "iidrc_demo_happy_path", rows)
    zip_path = pack_dir / "iidrc_demo_happy_path_docs.zip"
    artifacts = write_zip_archive(zip_path, docs)

    return {
        "pack": "01_happy_path",
        "purpose": "Clean 5-row intake for fast end-to-end stakeholder demo.",
        "files": {
            "excel": str(xlsx_path.relative_to(out_root)),
            "csv": str(csv_path.relative_to(out_root)),
            "zip": str(zip_path.relative_to(out_root)),
            "zip_sha256": sha256_bytes(zip_path.read_bytes()),
        },
        "expected_batch_summary": {
            "total_rows": 5,
            "valid_rows": 5,
            "invalid_rows": 0,
            "missing_pdf_count": 0,
            "orphan_pdf_count": 0,
            "status": "VALIDATED",
        },
        "rows": [asdict(r) for r in rows],
        "artifacts": artifacts,
    }


def build_qa_discrepancy_pack(
    out_root: Path,
    prefix: str,
    *,
    include_security_tests: bool,
) -> dict[str, Any]:
    pack_dir = out_root / "02_qa_discrepancies"
    rows = [
        CaseRow(
            borrower_name="Devika Menon",
            borrower_email="devika.menon@example.test",
            borrower_phone="+919820200201",
            borrower_address="12 MG Road, Kochi 682016",
            loan_id=f"{prefix}201",
            expected_row_status="VALID",
            expected_pdf_status="MATCHED",
            notes="Valid row + single digital PDF with verified Loan_ID text.",
        ),
        CaseRow(
            borrower_name="Siddharth Rao",
            borrower_email="siddharth.rao@example.test",
            borrower_phone="+919820200202",
            borrower_address="45 Jubilee Hills, Hyderabad 500033",
            loan_id=f"{prefix}202",
            co_borrower_name="Nandini Rao",
            co_borrower_email="nandini.rao@example.test",
            co_borrower_phone="+919820200203",
            expected_row_status="VALID",
            expected_pdf_status="MULTIPLE_PDFS",
            notes="Valid row + 2 PDFs (LOAN_AGREEMENT & SOA) + co-borrower.",
        ),
        CaseRow(
            borrower_name="Pooja Deshmukh",
            borrower_email="pooja.deshmukh@example.test",
            borrower_phone="+919820200204",
            borrower_address="77 Civil Lines, Nagpur 440001",
            loan_id=f"{prefix}203",
            expected_row_status="VALID",
            expected_pdf_status="MATCHED",
            notes="Scanned PDF (no text layer): pdf_text_verified=False, NO warning.",
        ),
        CaseRow(
            borrower_name="Rajesh Khanna",
            borrower_email="rajesh.khanna@example.test",
            borrower_phone="+919820200205",
            borrower_address="33 Sector 17, Chandigarh 160017",
            loan_id=f"{prefix}204",
            expected_row_status="VALID",
            expected_pdf_status="CONTENT_MISMATCH",
            notes="Filename matches, but PDF text mentions a different Loan ID/name (non-blocking warning).",
        ),
        CaseRow(
            borrower_name="Neha Joshi",
            borrower_email="neha.joshi@example.test",
            borrower_phone="+919820200206",
            borrower_address="5 MI Road, Jaipur 302001",
            loan_id=f"{prefix}205",
            expected_row_status="VALID",
            expected_pdf_status="MISSING_PDF",
            notes="Intentionally NO PDF in ZIP -> tests missing_pdf_count=1.",
        ),
        CaseRow(
            borrower_name="Vikram Nair",
            borrower_email="vikram.nair@example.test",
            borrower_phone="123",
            borrower_address="9 Residency Road, Bengaluru 560001",
            loan_id=f"{prefix}206",
            expected_row_status="INVALID",
            expected_pdf_status="MATCHED",
            notes="Intentionally invalid phone number -> tests inline fix & revalidate.",
        ),
        CaseRow(
            borrower_name="Kiran Patel",
            borrower_email="not-an-email",
            borrower_phone="+919820200207",
            borrower_address="101 CG Road, Ahmedabad 380009",
            loan_id=f"{prefix}207",
            expected_row_status="INVALID",
            expected_pdf_status="MATCHED",
            notes="Intentionally invalid email -> tests inline fix & revalidate.",
        ),
        CaseRow(
            borrower_name="Duplicate Test Row",
            borrower_email="dup.test@example.test",
            borrower_phone="+919820200208",
            borrower_address="15 Mall Road, Lucknow 226001",
            loan_id=f"{prefix}201",
            expected_row_status="INVALID",
            expected_pdf_status="MATCHED",
            notes=f"Duplicate Loan_ID ({prefix}201) within the same file.",
        ),
    ]

    docs = [
        ZipDocSpec(
            archive_name=f"{prefix}201_LOAN_AGREEMENT.pdf",
            title="LOAN AGREEMENT",
            body_lines=[f"Loan ID: {prefix}201", "Borrower: Devika Menon"],
            expected_doc_type="LOAN_AGREEMENT",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}202_LOAN_AGREEMENT.pdf",
            title="LOAN AGREEMENT",
            body_lines=[f"Loan ID: {prefix}202", "Borrower: Siddharth Rao"],
            expected_doc_type="LOAN_AGREEMENT",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}202_SOA.pdf",
            title="STATEMENT OF ACCOUNT",
            body_lines=[f"Loan ID: {prefix}202", "Borrower: Siddharth Rao"],
            expected_doc_type="SOA",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}203_SCANNED_DOC.pdf",
            title="SCANNED DOCUMENT",
            body_lines=[],
            mode="scanned_pdf",
            expected_doc_type="OTHER",
            notes="No selectable text; should not trigger false CONTENT_MISMATCH.",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}204_LOAN_AGREEMENT.pdf",
            title="LOAN AGREEMENT",
            body_lines=[
                "Loan ID: DIFFERENT-9999",
                "Borrower: Someone Else Completely",
                "Note: Intentional text mismatch for pypdf warning check.",
            ],
            expected_doc_type="LOAN_AGREEMENT",
            notes="Should match by filename, then emit non-blocking CONTENT_MISMATCH warning.",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}206_SOA.pdf",
            title="STATEMENT OF ACCOUNT",
            body_lines=[f"Loan ID: {prefix}206", "Borrower: Vikram Nair"],
            expected_doc_type="SOA",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}207_SOA.pdf",
            title="STATEMENT OF ACCOUNT",
            body_lines=[f"Loan ID: {prefix}207", "Borrower: Kiran Patel"],
            expected_doc_type="SOA",
        ),
        ZipDocSpec(
            archive_name="LN999999_KYC.pdf",
            title="ORPHAN KYC DOCUMENT",
            body_lines=["Loan ID: LN999999", "Borrower: Not In Spreadsheet"],
            expected_artifact_status="UNMATCHED",
            expected_doc_type="KYC",
            notes="Orphan PDF not present in Sheet1 -> orphan_pdf_count=1.",
        ),
        ZipDocSpec(
            archive_name=f"{prefix}201_notes.txt",
            title="",
            body_lines=[],
            mode="raw_bytes",
            raw_content=b"Unsupported extension test file.",
            expected_artifact_status="REJECTED",
            notes="Unsupported .txt extension -> rejected by allowlist.",
        ),
    ]

    if include_security_tests:
        docs.append(
            ZipDocSpec(
                archive_name="../evil_traversal.txt",
                title="",
                body_lines=[],
                mode="raw_bytes",
                raw_content=b"Path traversal security test payload.",
                expected_artifact_status="REJECTED",
                notes="Tests ../ zip-slip path traversal guard.",
            )
        )

    xlsx_path, csv_path = write_excel_and_csv(pack_dir, "iidrc_qa_discrepancies", rows)
    zip_path = pack_dir / "iidrc_qa_discrepancies_docs.zip"
    artifacts = write_zip_archive(zip_path, docs)

    return {
        "pack": "02_qa_discrepancies",
        "purpose": "Tests invalid phone/email, duplicate Loan_ID, missing PDF, orphan PDF, scanned PDF, content mismatch, and security guards.",
        "files": {
            "excel": str(xlsx_path.relative_to(out_root)),
            "csv": str(csv_path.relative_to(out_root)),
            "zip": str(zip_path.relative_to(out_root)),
            "zip_sha256": sha256_bytes(zip_path.read_bytes()),
        },
        "expected_batch_summary": {
            "total_rows": 8,
            "valid_rows": 5,
            "invalid_rows": 3,
            "missing_pdf_count": 1,
            "orphan_pdf_count": 1,
            "rejected_artifacts": 2 if include_security_tests else 1,
            "status": "HAS_ERRORS",
        },
        "rows": [asdict(r) for r in rows],
        "artifacts": artifacts,
    }


def build_resubmission_fixed_pack(out_root: Path, prefix: str) -> dict[str, Any]:
    pack_dir = out_root / "03_resubmission_fixed"
    rows = [
        CaseRow("Devika Menon", "devika.menon@example.test", "+919820200201", "12 MG Road, Kochi 682016", f"{prefix}201"),
        CaseRow("Siddharth Rao", "siddharth.rao@example.test", "+919820200202", "45 Jubilee Hills, Hyderabad 500033", f"{prefix}202", "Nandini Rao", "nandini.rao@example.test", "+919820200203", expected_pdf_status="MULTIPLE_PDFS"),
        CaseRow("Pooja Deshmukh", "pooja.deshmukh@example.test", "+919820200204", "77 Civil Lines, Nagpur 440001", f"{prefix}203"),
        CaseRow("Rajesh Khanna", "rajesh.khanna@example.test", "+919820200205", "33 Sector 17, Chandigarh 160017", f"{prefix}204"),
        CaseRow("Neha Joshi", "neha.joshi@example.test", "+919820200206", "5 MI Road, Jaipur 302001", f"{prefix}205"),
        CaseRow("Vikram Nair", "vikram.nair@example.test", "+919820200209", "9 Residency Road, Bengaluru 560001", f"{prefix}206"),
        CaseRow("Kiran Patel", "kiran.patel@example.test", "+919820200207", "101 CG Road, Ahmedabad 380009", f"{prefix}207"),
    ]

    docs = [
        ZipDocSpec(f"{prefix}201_LOAN_AGREEMENT.pdf", "LOAN AGREEMENT", [f"Loan ID: {prefix}201", "Borrower: Devika Menon"], expected_doc_type="LOAN_AGREEMENT"),
        ZipDocSpec(f"{prefix}202_LOAN_AGREEMENT.pdf", "LOAN AGREEMENT", [f"Loan ID: {prefix}202", "Borrower: Siddharth Rao"], expected_doc_type="LOAN_AGREEMENT"),
        ZipDocSpec(f"{prefix}202_SOA.pdf", "STATEMENT OF ACCOUNT", [f"Loan ID: {prefix}202", "Borrower: Siddharth Rao"], expected_doc_type="SOA"),
        ZipDocSpec(f"{prefix}203_LOAN_AGREEMENT.pdf", "LOAN AGREEMENT", [f"Loan ID: {prefix}203", "Borrower: Pooja Deshmukh"], expected_doc_type="LOAN_AGREEMENT"),
        ZipDocSpec(f"{prefix}204_LOAN_AGREEMENT.pdf", "LOAN AGREEMENT", [f"Loan ID: {prefix}204", "Borrower: Rajesh Khanna"], expected_doc_type="LOAN_AGREEMENT"),
        ZipDocSpec(f"{prefix}205_LOAN_AGREEMENT.pdf", "LOAN AGREEMENT", [f"Loan ID: {prefix}205", "Borrower: Neha Joshi"], expected_doc_type="LOAN_AGREEMENT"),
        ZipDocSpec(f"{prefix}206_SOA.pdf", "STATEMENT OF ACCOUNT", [f"Loan ID: {prefix}206", "Borrower: Vikram Nair"], expected_doc_type="SOA"),
        ZipDocSpec(f"{prefix}207_SOA.pdf", "STATEMENT OF ACCOUNT", [f"Loan ID: {prefix}207", "Borrower: Kiran Patel"], expected_doc_type="SOA"),
    ]

    xlsx_path, csv_path = write_excel_and_csv(pack_dir, "iidrc_qa_resubmission_fixed", rows)
    zip_path = pack_dir / "iidrc_qa_resubmission_fixed_docs.zip"
    artifacts = write_zip_archive(zip_path, docs)

    return {
        "pack": "03_resubmission_fixed",
        "purpose": "Corrected replacement Excel/ZIP for Pack 02 after Request Changes.",
        "files": {
            "excel": str(xlsx_path.relative_to(out_root)),
            "csv": str(csv_path.relative_to(out_root)),
            "zip": str(zip_path.relative_to(out_root)),
            "zip_sha256": sha256_bytes(zip_path.read_bytes()),
        },
        "expected_batch_summary": {
            "total_rows": 7,
            "valid_rows": 7,
            "invalid_rows": 0,
            "missing_pdf_count": 0,
            "orphan_pdf_count": 0,
            "status": "VALIDATED",
        },
        "rows": [asdict(r) for r in rows],
        "artifacts": artifacts,
    }


def write_demo_guide(out_root: Path, prefix: str) -> None:
    guide = f"""IIDRC ODR — BULK INTAKE DEMO WALKTHROUGH
Generated: {datetime.now(timezone.utc).isoformat()}
Loan ID Prefix: {prefix} (re-run with --prefix to avoid DB duplicate Loan_IDs on repeat demos)
PDF Engine: {"reportlab (real selectable text PDFs)" if HAS_REPORTLAB else "minimal pure-Python PDF fallback"}

----------------------------------------------------------------------
SCENARIO A: FAST HAPPY PATH (01_happy_path/)
----------------------------------------------------------------------
1. Sign in as CLIENT_ADMIN -> go to /portal/bulk-requests.
2. Click "New bulk request" and upload:
   - Excel: 01_happy_path/iidrc_demo_happy_path.xlsx
   - ZIP:   01_happy_path/iidrc_demo_happy_path_docs.zip
3. Sign in as SUPER_ADMIN -> go to /imports -> open the batch.
4. Confirm KPIs: 5 rows | 5 valid | 0 invalid | 0 missing PDFs | 0 orphan PDFs.
5. Click "Confirm & create cases" -> auto-create folder -> pick Case Manager & Arbitrator.
6. Open the created folder (/imports/folders/[folderId]) -> click "View cases".

----------------------------------------------------------------------
SCENARIO B: FULL QA + REQUEST CHANGES + RESUBMIT (02 -> 03)
----------------------------------------------------------------------
1. As CLIENT_ADMIN, upload 02_qa_discrepancies/iidrc_qa_discrepancies.xlsx + ZIP.
2. As SUPER_ADMIN, open /imports/[batchId] and verify:
   - {prefix}201 -> VALID, MATCHED (verified text)
   - {prefix}202 -> VALID, MULTIPLE_PDFS (2 PDFs + co-borrower)
   - {prefix}203 -> VALID, MATCHED (scanned PDF, no warning)
   - {prefix}204 -> VALID, CONTENT_MISMATCH (non-blocking text warning)
   - {prefix}205 -> VALID, MISSING_PDF
   - {prefix}206 -> INVALID (bad phone "123")
   - {prefix}207 -> INVALID (bad email "not-an-email")
   - Row #8     -> INVALID (duplicate {prefix}201)
   - ZIP tab    -> LN999999_KYC.pdf (UNMATCHED), {prefix}201_notes.txt (REJECTED),
                   ../evil_traversal.txt (REJECTED if enabled)
3. Post a message in the Messages tab (try toggling "Internal staff note" to verify
   it stays hidden from the organization).
4. Click "Request changes" with a reason.
5. Switch back to CLIENT_ADMIN -> open /portal/bulk-requests/[batchId].
6. Upload 03_resubmission_fixed/iidrc_qa_resubmission_fixed.xlsx + ZIP -> Resubmit.
7. As SUPER_ADMIN, confirm the batch is now VALIDATED (7/7 valid, 0 missing PDFs).
"""
    (out_root / "DEMO_GUIDE.txt").write_text(guide, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate IIDRC ODR bulk demo pack.")
    parser.add_argument(
        "--out",
        default="iidrc_demo_pack",
        help="Output directory (default: iidrc_demo_pack)",
    )
    parser.add_argument(
        "--prefix",
        default="LN26D",
        help="Loan ID prefix (default: LN26D). Change on re-runs to avoid duplicate Loan_IDs in DB.",
    )
    parser.add_argument(
        "--no-security-tests",
        action="store_true",
        help="Omit ../evil_traversal.txt from the QA ZIP archive.",
    )
    args = parser.parse_args()

    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    prefix = args.prefix.strip().upper().replace("_", "").replace("-", "")

    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "loan_id_prefix": prefix,
        "reportlab_used": HAS_REPORTLAB,
        "packs": [
            build_happy_path_pack(out_root, prefix),
            build_qa_discrepancy_pack(
                out_root, prefix, include_security_tests=not args.no_security_tests
            ),
            build_resubmission_fixed_pack(out_root, prefix),
        ],
    }

    manifest_path = out_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    write_demo_guide(out_root, prefix)

    print(f"Done! Demo pack created at: {out_root}")
    print(f"PDF engine: {'reportlab' if HAS_REPORTLAB else 'minimal fallback'}")
    print(f"Manifest:   {manifest_path}")
    print(f"Guide:      {out_root / 'DEMO_GUIDE.txt'}")


if __name__ == "__main__":
    main()