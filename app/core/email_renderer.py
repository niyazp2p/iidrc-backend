import html
import re
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.config import settings
from app.core.time_utils import format_ist, now_ist

# Shared palette tokens (used by ReportLab PDFs & dynamic helpers)
BRAND_THEME: dict[str, str] = {
    "canvas": "#faf9f6",
    "surface": "#ffffff",
    "border": "#e7e5e4",
    "ink": "#111827",
    "ink_muted": "#4b5563",
    "gold": "#c8922b",
    "gold_hover": "#b07d1e",
    "gold_soft": "#fdf8ee",
    "font_sans": "Helvetica Neue, Helvetica, Arial, sans-serif",
}

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "emails"

_jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def _html_to_plain_text(html_content: str) -> str:
    text = re.sub(r"<(style|script)[^>]*>.*?</\1>", "", html_content, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|tr|h[1-6]|li)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def render_email(
    template_name: str,
    context: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Renders a branded Jinja2 email template into (html_body, plain_text_body)."""
    template = _jinja_env.get_template(template_name)
    merged: dict[str, Any] = {
        "theme": BRAND_THEME,
        "brand_name": settings.BRAND_NAME,
        "brand_short": settings.BRAND_SHORT_NAME,
        "support_email": settings.BRAND_SUPPORT_EMAIL,
        "logo_url": settings.BRAND_LOGO_URL or None,
        "frontend_url": settings.FRONTEND_URL,
        "sent_at_ist": format_ist(now_ist()),
        "year": now_ist().year,
    }
    if context:
        merged.update(context)

    html_body = template.render(**merged)
    plain_body = _html_to_plain_text(html_body)
    return html_body, plain_body