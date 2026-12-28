import io
import re
import time
import uuid
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import cloudinary
import cloudinary.uploader
import cloudinary.utils
import httpx
from fastapi.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.exceptions import StorageError, ValidationDomainError
from app.core.logging import get_logger
from app.core.security import compute_bytes_sha256, verify_sha256_digest

logger = get_logger("app.storage")

ALLOWED_DOC_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".jpg",
    ".jpeg",
    ".png",
    ".xlsx",
    ".csv",
    ".zip",
}

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}


def configure_cloudinary() -> None:
    if not (
        settings.CLOUDINARY_CLOUD_NAME
        and settings.CLOUDINARY_API_KEY
        and settings.CLOUDINARY_API_SECRET
    ):
        logger.warning("Cloudinary credentials missing; storage uploads will fail until configured.")
        return

    cloudinary.config(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        secure=True,
    )


def sanitize_filename(filename: str) -> str:
    base = Path(filename).name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned or f"file_{uuid.uuid4().hex[:8]}"


def validate_upload_file(filename: str, size_bytes: int, max_mb: int | None = None) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        raise ValidationDomainError(
            f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_DOC_EXTENSIONS))}"
        )
    limit_bytes = (max_mb or settings.MAX_UPLOAD_SIZE_MB) * 1024 * 1024
    if size_bytes <= 0:
        raise ValidationDomainError("Uploaded file is empty.")
    if size_bytes > limit_bytes:
        raise ValidationDomainError(
            f"File exceeds maximum allowed size of {max_mb or settings.MAX_UPLOAD_SIZE_MB} MB."
        )
    return ext


def build_case_doc_folder(case_no: str, stage_number: int) -> str:
    return f"{settings.CLOUDINARY_ROOT_FOLDER}/cases/{case_no}/stage_{stage_number:02d}"


def build_import_folder(batch_code: str) -> str:
    return f"{settings.CLOUDINARY_ROOT_FOLDER}/imports/{batch_code}"


def build_bulk_notice_folder(batch_code: str) -> str:
    return f"{settings.CLOUDINARY_ROOT_FOLDER}/bulk_notices/{batch_code}"


def build_brand_folder() -> str:
    return f"{settings.CLOUDINARY_ROOT_FOLDER}/brand"


@dataclass(slots=True)
class UploadedAsset:
    public_id: str
    resource_type: str
    delivery_type: str
    secure_url: str
    bytes_size: int
    sha256_hash: str
    original_filename: str
    ext: str


def upload_bytes_sync(
    *,
    data: bytes,
    filename: str,
    folder: str,
    delivery_type: str = "authenticated",
    force_raw: bool = True,
    max_mb: int | None = None,
) -> UploadedAsset:
    """Computes SHA-256 and uploads exact bytes to Cloudinary. Uses raw by default so Vault hashes remain intact."""
    ext = validate_upload_file(filename, len(data), max_mb=max_mb)
    sha256_hash = compute_bytes_sha256(data)
    safe_name = sanitize_filename(filename)

    resource_type = "raw" if (force_raw or ext not in IMAGE_EXTENSIONS) else "image"
    unique_stem = f"{uuid.uuid4().hex[:12]}_{Path(safe_name).stem}"
    public_id = f"{folder}/{unique_stem}{ext}" if resource_type == "raw" else f"{folder}/{unique_stem}"

    try:
        result = cloudinary.uploader.upload(
            io.BytesIO(data),
            public_id=public_id,
            resource_type=resource_type,
            type=delivery_type,
            overwrite=False,
            unique_filename=False,
            use_filename=False,
        )
    except Exception as exc:
        logger.exception(f"Cloudinary upload failed for {safe_name}")
        raise StorageError(f"Failed to upload '{safe_name}' to document vault.") from exc

    return UploadedAsset(
        public_id=result["public_id"],
        resource_type=result.get("resource_type", resource_type),
        delivery_type=result.get("type", delivery_type),
        secure_url=result["secure_url"],
        bytes_size=int(result.get("bytes", len(data))),
        sha256_hash=sha256_hash,
        original_filename=safe_name,
        ext=ext,
    )


async def upload_bytes_async(**kwargs) -> UploadedAsset:
    return await run_in_threadpool(partial(upload_bytes_sync, **kwargs))


def upload_brand_asset_sync(local_path: str | Path, asset_name: str) -> str:
    """Uploads public logo/brand images to Cloudinary for email templates."""
    path = Path(local_path)
    if not path.is_file():
        raise FileNotFoundError(f"Brand asset not found: {path}")

    result = cloudinary.uploader.upload(
        str(path),
        public_id=f"{build_brand_folder()}/{asset_name}",
        resource_type="image",
        type="upload",
        overwrite=True,
        invalidate=True,
    )
    return result["secure_url"]


def generate_signed_url(
    *,
    public_id: str,
    resource_type: str = "raw",
    delivery_type: str = "authenticated",
    ttl_seconds: int | None = None,
    as_attachment: bool = False,
    file_format: str = "",
) -> str:
    """Generates a time-limited signed URL for both inline previews and downloads."""
    expires_at = int(time.time()) + (ttl_seconds or settings.CLOUDINARY_SIGNED_URL_TTL_SECONDS)
    fmt = "" if resource_type == "raw" else file_format.lstrip(".")
    return cloudinary.utils.private_download_url(
        public_id,
        fmt,
        resource_type=resource_type,
        type=delivery_type,
        attachment=bool(as_attachment),
        expires_at=expires_at,
    )


def download_bytes_sync(
    *,
    public_id: str,
    resource_type: str = "raw",
    delivery_type: str = "authenticated",
    timeout_seconds: float = 60.0,
) -> bytes:
    """Downloads exact bytes from a private/authenticated Cloudinary asset via a short-lived signed URL."""
    url = generate_signed_url(
        public_id=public_id,
        resource_type=resource_type,
        delivery_type=delivery_type,
        as_attachment=True,
    )
    try:
        with httpx.Client(timeout=timeout_seconds, follow_redirects=True) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.content
    except Exception as exc:
        logger.exception(f"Cloudinary download failed for {public_id}")
        raise StorageError("Unable to retrieve document bytes from storage.") from exc


async def download_bytes_async(**kwargs) -> bytes:
    return await run_in_threadpool(partial(download_bytes_sync, **kwargs))


def verify_asset_integrity_sync(
    *,
    public_id: str,
    expected_sha256: str,
    resource_type: str = "raw",
    delivery_type: str = "authenticated",
) -> tuple[bool, str, int]:
    """Downloads exact bytes and compares SHA-256 fingerprint against stored Vault hash."""
    raw = download_bytes_sync(
        public_id=public_id,
        resource_type=resource_type,
        delivery_type=delivery_type,
        timeout_seconds=30.0,
    )
    computed = compute_bytes_sha256(raw)
    return verify_sha256_digest(expected_sha256, computed), computed, len(raw)


async def verify_asset_integrity_async(**kwargs) -> tuple[bool, str, int]:
    return await run_in_threadpool(partial(verify_asset_integrity_sync, **kwargs))


def delete_asset_sync(
    public_id: str,
    resource_type: str = "raw",
    delivery_type: str = "authenticated",
) -> bool:
    """Strictly for cleaning up failed transactions or temporary import files—never viewed Vault evidence."""
    try:
        res = cloudinary.uploader.destroy(
            public_id,
            resource_type=resource_type,
            type=delivery_type,
            invalidate=True,
        )
        return res.get("result") in {"ok", "not found"}
    except Exception as exc:
        logger.warning(f"Cloudinary cleanup failed for {public_id}: {exc}")
        return False