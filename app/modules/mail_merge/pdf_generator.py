"""Pure-Python ReportLab PDF generator for mail-merge legal notices."""

from __future__ import annotations

import io
import re
from functools import partial
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from fastapi.concurrency import run_in_threadpool
from reportlab.lib import colors
from reportlab.lib.enums import TA_JUSTIFY, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.core.cloudinary_storage import (
    UploadedAsset,
    configure_cloudinary,
    sanitize_filename,
    upload_bytes_sync,
)
from app.core.config import settings
from app.core.time_utils import format_ist, now_ist

# IIDRC institutional palette
_NAVY = colors.HexColor("#0B132B")
_GOLD = colors.HexColor("#C6A343")
_IVORY = colors.HexColor("#F4F1EA")
_TEXT = colors.HexColor("#111827")
_MUTED = colors.HexColor("#4B5563")
_BORDER = colors.HexColor("#D6D3CD")

_BOLD_LINE_RE = re.compile(r"^\*\*(.+?)\*\*$")
_INLINE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def build_mail_merge_folder(batch_code: str) -> str:
    return f"{settings.CLOUDINARY_ROOT_FOLDER}/mail_merge/{batch_code}"


def _ascii_safe_text(raw: str) -> str:
    """Replaces glyphs missing from built-in Type-1 Helvetica/Times fonts (e.g. INR symbol)."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    replacements = (
        ("\u20b9", "INR "),
        ("\u2013", "-"),
        ("\u2014", " - "),
        ("\u2018", "'"),
        ("\u2019", "'"),
        ("\u201c", '"'),
        ("\u201d", '"'),
        ("\u2026", "..."),
        ("\u00a0", " "),
    )
    for src, dst in replacements:
        text = text.replace(src, dst)
    return text


def _xml_safe_with_bold(line: str) -> str:
    escaped = xml_escape(_ascii_safe_text(line))
    return _INLINE_BOLD_RE.sub(r"<b>\1</b>", escaped)


def _draw_chrome(
    canvas: Any,
    doc: Any,
    *,
    brand_name: str,
    brand_short: str,
    doc_ref: str,
) -> None:
    width, height = A4
    canvas.saveState()

    # Top Ochre Gold bar & Midnight Navy header stripe
    canvas.setFillColor(_GOLD)
    canvas.rect(0, height - 4 * mm, width, 4 * mm, stroke=0, fill=1)
    canvas.setFillColor(_NAVY)
    canvas.rect(0, height - 18 * mm, width, 14 * mm, stroke=0, fill=1)

    canvas.setFillColor(_IVORY)
    canvas.setFont("Helvetica-Bold", 10)
    canvas.drawString(18 * mm, height - 12.8 * mm, _ascii_safe_text(brand_name.upper()))
    canvas.setFillColor(_GOLD)
    canvas.setFont("Helvetica-Bold", 8.5)
    canvas.drawRightString(width - 18 * mm, height - 12.8 * mm, _ascii_safe_text(brand_short))

    # Footer hairline & page number
    canvas.setStrokeColor(_BORDER)
    canvas.setLineWidth(0.6)
    canvas.line(18 * mm, 16 * mm, width - 18 * mm, 16 * mm)

    canvas.setFillColor(_MUTED)
    canvas.setFont("Helvetica", 7.5)
    canvas.drawString(
        18 * mm,
        10.5 * mm,
        _ascii_safe_text(f"Ref: {doc_ref} | Issued electronically via {brand_short} ODR Platform"),
    )
    canvas.drawRightString(width - 18 * mm, 10.5 * mm, f"Page {doc.page}")
    canvas.restoreState()


def render_notice_pdf_bytes(
    *,
    header_title: str,
    body_text: str,
    footer_text: str | None = None,
    metadata: dict[str, str | None] | None = None,
    doc_ref: str = "IIDRC-NOTICE",
    brand_name: str | None = None,
    brand_short: str | None = None,
    is_test: bool = False,
) -> bytes:
    """Renders a clean A4 legal notice PDF in memory using pure-Python ReportLab."""
    resolved_brand = brand_name or settings.BRAND_NAME
    resolved_short = brand_short or settings.BRAND_SHORT_NAME
    buf = io.BytesIO()

    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=26 * mm,
        bottomMargin=22 * mm,
        title=_ascii_safe_text(header_title),
        author=_ascii_safe_text(resolved_brand),
    )

    title_style = ParagraphStyle(
        "NoticeTitle",
        fontName="Times-Bold",
        fontSize=15,
        leading=20,
        textColor=_NAVY,
        alignment=TA_LEFT,
        spaceAfter=6,
    )
    eyebrow_style = ParagraphStyle(
        "NoticeEyebrow",
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=11,
        textColor=_GOLD,
        spaceAfter=4,
    )
    body_style = ParagraphStyle(
        "NoticeBody",
        fontName="Times-Roman",
        fontSize=10.5,
        leading=15.5,
        textColor=_TEXT,
        alignment=TA_JUSTIFY,
        spaceAfter=8,
    )
    heading_style = ParagraphStyle(
        "NoticeHeading",
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=13.5,
        textColor=_NAVY,
        spaceBefore=6,
        spaceAfter=4,
    )
    meta_label_style = ParagraphStyle(
        "MetaLabel",
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=_NAVY,
    )
    meta_val_style = ParagraphStyle(
        "MetaVal",
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=_TEXT,
    )
    footer_style = ParagraphStyle(
        "NoticeFooter",
        fontName="Helvetica-Oblique",
        fontSize=8.5,
        leading=12,
        textColor=_MUTED,
        spaceBefore=10,
    )

    story: list[Any] = []
    if is_test:
        story.append(
            Paragraph(
                "<b>[INTERNAL QA TEST PREVIEW - NOT AN OFFICIAL DISPATCH]</b>",
                eyebrow_style,
            )
        )

    story.append(Paragraph(xml_escape(_ascii_safe_text(header_title)), title_style))
    story.append(HRFlowable(width="100%", thickness=1.5, color=_GOLD, spaceAfter=10))

    # Metadata summary grid
    meta_items = [
        (k, v) for k, v in (metadata or {}).items() if v is not None and str(v).strip()
    ]
    if meta_items:
        rows: list[list[Any]] = []
        for idx in range(0, len(meta_items), 2):
            left_k, left_v = meta_items[idx]
            row_cells = [
                Paragraph(xml_escape(_ascii_safe_text(left_k)), meta_label_style),
                Paragraph(xml_escape(_ascii_safe_text(str(left_v))), meta_val_style),
            ]
            if idx + 1 < len(meta_items):
                right_k, right_v = meta_items[idx + 1]
                row_cells.extend(
                    [
                        Paragraph(xml_escape(_ascii_safe_text(right_k)), meta_label_style),
                        Paragraph(xml_escape(_ascii_safe_text(str(right_v))), meta_val_style),
                    ]
                )
            else:
                row_cells.extend(["", ""])
            rows.append(row_cells)

        table = Table(rows, colWidths=[30 * mm, 57 * mm, 30 * mm, 57 * mm])
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), _IVORY),
                    ("BOX", (0, 0), (-1, -1), 0.75, _GOLD),
                    ("INNERGRID", (0, 0), (-1, -1), 0.4, _BORDER),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(table)
        story.append(Spacer(1, 12))

    # Body paragraphs (blank line splits paragraphs; **Line** renders as bold subheading)
    normalized_body = _ascii_safe_text(body_text).strip()
    blocks = re.split(r"\n{2,}", normalized_body) if normalized_body else []
    for block in blocks:
        stripped = block.strip()
        if not stripped:
            continue
        bold_match = _BOLD_LINE_RE.match(stripped)
        if bold_match and "\n" not in stripped:
            story.append(Paragraph(xml_escape(bold_match.group(1)), heading_style))
            continue
        lines_html = "<br/>".join(_xml_safe_with_bold(ln) for ln in stripped.splitlines())
        story.append(Paragraph(lines_html, body_style))

    # Institutional sign-off & timestamp
    story.append(Spacer(1, 10))
    story.append(HRFlowable(width="40%", thickness=0.8, color=_BORDER, hAlign="LEFT", spaceAfter=6))
    story.append(
        Paragraph(
            f"<b>Authorized Registry Desk</b><br/>"
            f"{xml_escape(_ascii_safe_text(resolved_brand))}<br/>"
            f"Generated: {xml_escape(format_ist(now_ist()))}",
            meta_val_style,
        )
    )

    if footer_text and footer_text.strip():
        story.append(
            Paragraph(
                "<br/>".join(
                    xml_escape(ln) for ln in _ascii_safe_text(footer_text).strip().splitlines()
                ),
                footer_style,
            )
        )

    chrome_cb = partial(
        _draw_chrome,
        brand_name=resolved_brand,
        brand_short=resolved_short,
        doc_ref=doc_ref,
    )
    doc.build(story, onFirstPage=chrome_cb, onLaterPages=chrome_cb)
    pdf_bytes = buf.getvalue()
    if not pdf_bytes.startswith(b"%PDF-"):
        raise RuntimeError("ReportLab failed to produce valid PDF bytes.")
    return pdf_bytes


def generate_and_upload_notice_pdf_sync(
    *,
    batch_code: str,
    loan_id: str | None,
    stage_no: int,
    doc_type: str,
    header_title: str,
    body_text: str,
    footer_text: str | None = None,
    metadata: dict[str, str | None] | None = None,
    doc_ref: str | None = None,
    is_test: bool = False,
) -> UploadedAsset:
    safe_ref = sanitize_filename(loan_id or doc_ref or "notice")
    pdf_bytes = render_notice_pdf_bytes(
        header_title=header_title,
        body_text=body_text,
        footer_text=footer_text,
        metadata=metadata,
        doc_ref=doc_ref or f"{batch_code}/{safe_ref}",
        is_test=is_test,
    )
    filename = f"{doc_type}_{safe_ref}_S{stage_no:02d}.pdf"[:180]
    configure_cloudinary()
    return upload_bytes_sync(
        data=pdf_bytes,
        filename=filename,
        folder=build_mail_merge_folder(batch_code),
        delivery_type="authenticated",
        force_raw=True,
    )


async def generate_and_upload_notice_pdf_async(**kwargs: Any) -> UploadedAsset:
    return await run_in_threadpool(partial(generate_and_upload_notice_pdf_sync, **kwargs))
