from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import settings
from app.core.logging import get_logger, request_id_ctx

logger = get_logger("app.exceptions")


class IIDRCException(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        code: str = "BAD_REQUEST",
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details


class AuthenticationError(IIDRCException):
    def __init__(self, message: str = "Authentication required.", code: str = "AUTH_REQUIRED"):
        super().__init__(message, status_code=status.HTTP_401_UNAUTHORIZED, code=code)


class TokenRevokedError(AuthenticationError):
    def __init__(self, message: str = "Session expired or revoked. Please log in again."):
        super().__init__(message, code="TOKEN_REVOKED")


class ForbiddenError(IIDRCException):
    def __init__(self, message: str = "You do not have permission to perform this action.", code: str = "FORBIDDEN"):
        super().__init__(message, status_code=status.HTTP_403_FORBIDDEN, code=code)


class NeutralityGateError(ForbiddenError):
    def __init__(
        self,
        message: str = "Upload your signed Section 12(1) Declaration of Independence & Impartiality to unlock case files.",
    ):
        super().__init__(message, code="SECTION_12_DECLARATION_REQUIRED")


class VaultLockedError(ForbiddenError):
    def __init__(self, message: str = "This Case Vault is permanently sealed in read-only mode."):
        super().__init__(message, code="VAULT_READ_ONLY")


class DocumentViewedError(ForbiddenError):
    def __init__(
        self,
        message: str = "Document cannot be deleted after being viewed by the opposite party or Arbitrator. Upload an addendum instead.",
    ):
        super().__init__(message, code="DOCUMENT_ALREADY_VIEWED")


class PaymentLockError(IIDRCException):
    def __init__(self, message: str = "Action locked pending invoice settlement.", details: Any = None):
        super().__init__(
            message,
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            code="PAYMENT_LOCK_ACTIVE",
            details=details,
        )


class NotFoundError(IIDRCException):
    def __init__(self, message: str = "Requested resource not found.", code: str = "NOT_FOUND"):
        super().__init__(message, status_code=status.HTTP_404_NOT_FOUND, code=code)


class ConflictError(IIDRCException):
    def __init__(self, message: str = "Resource conflict.", code: str = "CONFLICT", details: Any = None):
        super().__init__(message, status_code=status.HTTP_409_CONFLICT, code=code, details=details)


class ValidationDomainError(IIDRCException):
    def __init__(self, message: str, details: Any = None, code: str = "VALIDATION_ERROR"):
        super().__init__(message, status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, code=code, details=details)


class RateLimitError(IIDRCException):
    def __init__(self, message: str = "Too many requests. Please try again later.", retry_after: int = 60):
        super().__init__(
            message,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="RATE_LIMIT_EXCEEDED",
            details={"retry_after_seconds": retry_after},
        )


class StorageError(IIDRCException):
    def __init__(self, message: str = "Document storage operation failed."):
        super().__init__(message, status_code=status.HTTP_502_BAD_GATEWAY, code="STORAGE_ERROR")


class ExternalServiceError(IIDRCException):
    def __init__(self, message: str = "External communication provider failed.", code: str = "EXTERNAL_SERVICE_ERROR"):
        super().__init__(message, status_code=status.HTTP_502_BAD_GATEWAY, code=code)


def _error_response(status_code: int, code: str, message: str, details: Any = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details,
                "request_id": request_id_ctx.get(),
            }
        },
    )


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(IIDRCException)
    async def iidrc_exception_handler(request: Request, exc: IIDRCException) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error_response(exc.status_code, f"HTTP_{exc.status_code}", str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        sanitized = [
            {
                "field": ".".join(str(loc) for loc in err["loc"] if loc != "body"),
                "message": err["msg"],
                "type": err["type"],
            }
            for err in exc.errors()
        ]
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "REQUEST_VALIDATION_ERROR",
            "Request validation failed.",
            sanitized,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(f"Unhandled error on {request.method} {request.url.path}")
        msg = "Internal server error." if settings.is_production else f"Unhandled error: {exc}"
        return _error_response(status.HTTP_500_INTERNAL_SERVER_ERROR, "INTERNAL_SERVER_ERROR", msg)