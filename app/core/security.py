import hashlib
import hmac
import re
import secrets
import string
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from jose import ExpiredSignatureError, JWTError, jwt
from passlib.context import CryptContext

from app.core.config import settings
from app.core.exceptions import AuthenticationError
from app.core.time_utils import utcnow

pwd_context = CryptContext(
    schemes=["bcrypt"],
    deprecated="auto",
    bcrypt__rounds=settings.BCRYPT_ROUNDS,
)

_PASSWORD_SPECIAL = "!@#$%^&*()-_=+[]{}?"
_SAFE_TEMP_ALPHABET = (
    string.ascii_uppercase.replace("O", "").replace("I", "")
    + string.ascii_lowercase.replace("l", "").replace("o", "")
    + string.digits.replace("0", "").replace("1", "")
)


# --- Passwords ---
def get_password_hash(plain_password: str) -> str:
    return pwd_context.hash(plain_password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def validate_password_strength(password: str) -> tuple[bool, str | None]:
    if len(password) < 10:
        return False, "Password must be at least 10 characters long."
    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least one uppercase letter."
    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least one lowercase letter."
    if not re.search(r"\d", password):
        return False, "Password must contain at least one digit."
    if not re.search(r"[^A-Za-z0-9]", password):
        return False, "Password must contain at least one special character."
    return True, None


def generate_temporary_password(length: int = 14) -> str:
    if length < 10:
        length = 10
    chars = [
        secrets.choice(string.ascii_uppercase.replace("O", "").replace("I", "")),
        secrets.choice(string.ascii_lowercase.replace("l", "").replace("o", "")),
        secrets.choice(string.digits.replace("0", "").replace("1", "")),
        secrets.choice(_PASSWORD_SPECIAL),
    ]
    pool = _SAFE_TEMP_ALPHABET + _PASSWORD_SPECIAL
    chars.extend(secrets.choice(pool) for _ in range(length - 4))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


# --- OTP & Opaque Tokens ---
def generate_otp(digits: int = 6) -> str:
    upper = 10**digits
    return f"{secrets.randbelow(upper):0{digits}d}"


def hash_otp(otp: str, context_id: str) -> str:
    msg = f"{context_id}:{otp}".encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def generate_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_opaque_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# --- Case Vault SHA-256 Fingerprinting ---
def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(file_path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256_digest(expected_hash: str, computed_hash: str) -> bool:
    return hmac.compare_digest(expected_hash.lower().strip(), computed_hash.lower().strip())


# --- JWT Access & Refresh Tokens ---
def create_access_token(
    *,
    user_id: str,
    scope: str,
    roles: list[str],
    token_version: int,
    staff_code: str | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> tuple[str, str, datetime]:
    """Returns (jwt_string, jti, expires_at_utc)."""
    now = utcnow()
    expires_at = now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    jti = str(uuid.uuid4())

    payload: dict[str, Any] = {
        "sub": str(user_id),
        "jti": jti,
        "type": "access",
        "scope": scope,
        "roles": roles,
        "staff_code": staff_code,
        "ver": token_version,
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    if extra_claims:
        payload.update(extra_claims)

    encoded = jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded, jti, expires_at


def create_refresh_token(
    *,
    user_id: str,
    token_version: int,
) -> tuple[str, str, datetime]:
    """Returns (refresh_jwt_string, jti, expires_at_utc)."""
    now = utcnow()
    expires_at = now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    jti = str(uuid.uuid4())

    payload = {
        "sub": str(user_id),
        "jti": jti,
        "type": "refresh",
        "ver": token_version,
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    encoded = jwt.encode(payload, settings.REFRESH_SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded, jti, expires_at


def _decode_token(token: str, secret: str, expected_type: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[settings.ALGORITHM],
            audience=settings.JWT_AUDIENCE,
            issuer=settings.JWT_ISSUER,
        )
    except ExpiredSignatureError as exc:
        raise AuthenticationError("Token has expired.", code="TOKEN_EXPIRED") from exc
    except JWTError as exc:
        raise AuthenticationError("Invalid authentication token.", code="INVALID_TOKEN") from exc

    if payload.get("type") != expected_type:
        raise AuthenticationError(f"Expected {expected_type} token.", code="INVALID_TOKEN_TYPE")
    if not payload.get("sub") or not payload.get("jti"):
        raise AuthenticationError("Malformed token payload.", code="INVALID_TOKEN")
    return payload


def decode_access_token(token: str) -> dict[str, Any]:
    return _decode_token(token, settings.SECRET_KEY, "access")


def decode_refresh_token(token: str) -> dict[str, Any]:
    return _decode_token(token, settings.REFRESH_SECRET_KEY, "refresh")