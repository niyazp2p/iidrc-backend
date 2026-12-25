from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic_settings import BaseSettings, SettingsConfigDict


def _normalize_db_url(url: str, driver: str, asyncpg_ssl: bool = False) -> str:
    """Normalizes Render/Docker Postgres URLs for asyncpg or psycopg2."""
    if url.startswith("postgres://"):
        url = url.replace("postgres://", f"postgresql+{driver}://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", f"postgresql+{driver}://", 1)
    elif url.startswith("postgresql+asyncpg://") and driver == "psycopg2":
        url = url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    elif url.startswith("postgresql+psycopg2://") and driver == "asyncpg":
        url = url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)

    if asyncpg_ssl:
        parts = urlsplit(url)
        query = [(("ssl" if k == "sslmode" else k), v) for k, v in parse_qsl(parts.query)]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return url


class Settings(BaseSettings):
    # App
    PROJECT_NAME: str = "IIDRC Backend"
    VERSION: str = "1.0.0"
    DESCRIPTION: str = "IIDRC Online Dispute Resolution Platform"
    ENVIRONMENT: str = "development"  # development | staging | production
    DEMO_MODE: bool = True
    API_V1_PREFIX: str = "/api/v1"
    FRONTEND_URL: str = "http://localhost:3000"
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173,https://iidrc-portal.vercel.app"
    TIMEZONE: str = "Asia/Kolkata"

    # Security & JWT (OAuth & reCAPTCHA intentionally deferred)
    SECRET_KEY: str = "dev-only-change-in-production-access-key"
    REFRESH_SECRET_KEY: str = "dev-only-change-in-production-refresh-key"
    ALGORITHM: str = "HS256"
    JWT_ISSUER: str = "iidrc-odr"
    JWT_AUDIENCE: str = "iidrc-platform"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    BCRYPT_ROUNDS: int = 12
    OTP_EXPIRE_SECONDS: int = 300
    LOGIN_RATE_LIMIT_MAX: int = 10
    LOGIN_RATE_LIMIT_WINDOW_SECONDS: int = 300

    # Database & Redis / Celery (set real DATABASE_URL in .env / Render)
    DATABASE_URL: str = "postgresql://postgres:CHANGE_ME@localhost:5432/iidrc_db"
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str | None = None
    CELERY_RESULT_BACKEND: str | None = None

    # Cloudinary (Case Vault & Media Storage)
    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_API_SECRET: str = ""
    CLOUDINARY_ROOT_FOLDER: str = "iidrc_odr"
    CLOUDINARY_SIGNED_URL_TTL_SECONDS: int = 300
    MAX_UPLOAD_SIZE_MB: int = 200

    # Bulk ZIP Staging (optional shared persistent disk path for separate web/worker dynos)
    BULK_ZIP_STAGING_DIR: str | None = None
    MAX_ZIP_UPLOAD_MB: int = 200

    # Resend & Branding
    RESEND_API_KEY: str = ""
    RESEND_FROM_EMAIL: str = "notices@iidrc.com"
    RESEND_FROM_NAME: str = "IIDRC ODR Platform"
    RESEND_REPLY_TO: str = "support@iidrc.com"
    BRAND_NAME: str = "Institutional & Industrial Dispute Resolution Centre"
    BRAND_SHORT_NAME: str = "IIDRC"
    BRAND_SUPPORT_EMAIL: str = "support@iidrc.com"
    BRAND_LOGO_URL: str | None = None

    # Integration Flags
    USE_MOCK_NOTICES: bool = True
    USE_MOCK_SMS: bool = True
    USE_MOCK_WHATSAPP: bool = True
    USE_MOCK_PAYMENTS: bool = True

    # Seed Super Admin (Phase 3 idempotent seed)
    SEED_SUPERADMIN_EMAIL: str = "superadmin@iidrc.com"
    SEED_SUPERADMIN_PASSWORD: str = ""
    SEED_SUPERADMIN_NAME: str = "IIDRC Super Admin"
    SEED_SUPERADMIN_MUST_CHANGE_PASSWORD: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @property
    def cors_origins_list(self) -> list[str]:
        raw = self.CORS_ORIGINS.strip()
        if raw.startswith("["):
            import json
            return [str(item).strip() for item in json.loads(raw) if str(item).strip()]
        return [item.strip() for item in raw.split(",") if item.strip()]

    @property
    def async_database_url(self) -> str:
        return _normalize_db_url(self.DATABASE_URL, driver="asyncpg", asyncpg_ssl=True)

    @property
    def sync_database_url(self) -> str:
        return _normalize_db_url(self.DATABASE_URL, driver="psycopg2", asyncpg_ssl=False)

    @property
    def celery_broker(self) -> str:
        return self.CELERY_BROKER_URL or self.REDIS_URL

    @property
    def celery_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.REDIS_URL

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()