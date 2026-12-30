from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

from app.core.cloudinary_storage import configure_cloudinary
from app.core.config import settings
from app.core.database import check_db_health, engine
from app.core.exceptions import register_exception_handlers
from app.core.logging import RequestContextMiddleware, configure_logging, get_logger
from app.core.rbac import register_principal_loader
from app.core.redis_client import check_redis_health, close_async_redis
from app.modules.admin_iam.router import router as admin_iam_router
from app.modules.admin_portal.router import router as admin_portal_router
from app.modules.arbitrators.router import router as arbitrators_router
from app.modules.audit.router import router as audit_router
from app.modules.auth.loader import load_principal
from app.modules.auth.router import router as auth_router
from app.modules.case_imports.bulk_router import router as case_imports_bulk_router
from app.modules.case_imports.router import router as case_imports_router
from app.modules.case_managers.router import router as case_managers_router
from app.modules.cases.router import router as cases_router
from app.modules.hearings.router import case_hearings_router, hearings_router
from app.modules.invoicing.router import admin_invoices_router, webhooks_router
from app.modules.jobs.router import router as jobs_router
from app.modules.leads.router import router as leads_router
from app.modules.mis.router import router as mis_router
from app.modules.notices.router import bulk_notices_router, case_notices_router
from app.modules.platform_users import router as platform_users_router_module
from app.modules.platform_users.router import router as platform_users_router
from app.modules.vault.router import case_vault_router, docs_router
from app.modules.workflow.router import router as workflow_router
from app.modules.vendors.router import admin_vendors_router
from app.modules.arbitrators.workload_router import admin_arbitrators_router
from app.modules.bulk_notices.router import router as bulk_notices_pdf_router
from app.modules.mail_merge.templates_router import router as notice_templates_router
from app.modules.vendors.dispatch_router import (
    case_courier_router,
    courier_dispatches_router,
    vendor_portal_router,
)
from app.modules.arbitrators.router import (
    arbitrator_me_router,
    router as arbitrators_router,
)
from app.workers.celery_app import celery_app

configure_logging()
logger = get_logger("app.main")


def _ping_celery_workers() -> dict:
    try:
        replies = celery_app.control.inspect(timeout=1.5).ping() or {}
        return {
            "status": "up" if replies else "down",
            "worker_count": len(replies),
            "workers": list(replies.keys()),
        }
    except Exception as exc:
        logger.warning(f"Celery worker ping failed: {exc}")
        return {"status": "down", "worker_count": 0, "workers": []}


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        f"Starting {settings.PROJECT_NAME} v{settings.VERSION} [{settings.ENVIRONMENT}]"
    )
    configure_cloudinary()
    yield
    await close_async_redis()
    await engine.dispose()
    logger.info("Shutdown complete.")


def create_app() -> FastAPI:
    show_docs = (not settings.is_production) or settings.DEMO_MODE
    app = FastAPI(
        title=settings.PROJECT_NAME,
        version=settings.VERSION,
        description=settings.DESCRIPTION,
        openapi_url=f"{settings.API_V1_PREFIX}/openapi.json" if show_docs else None,
        docs_url="/docs" if show_docs else None,
        redoc_url="/redoc" if show_docs else None,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestContextMiddleware)

    register_exception_handlers(app)
    register_principal_loader(load_principal)

    # API Routers
    app.include_router(auth_router, prefix=settings.API_V1_PREFIX)
    app.include_router(admin_iam_router, prefix=settings.API_V1_PREFIX)
    app.include_router(admin_portal_router, prefix=settings.API_V1_PREFIX)
    app.include_router(audit_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_managers_router, prefix=settings.API_V1_PREFIX)
    app.include_router(platform_users_router, prefix=settings.API_V1_PREFIX)
    app.include_router(admin_vendors_router, prefix=settings.API_V1_PREFIX)
    app.include_router(vendor_portal_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_courier_router, prefix=settings.API_V1_PREFIX)
    app.include_router(courier_dispatches_router, prefix=settings.API_V1_PREFIX)
    app.include_router(admin_arbitrators_router, prefix=settings.API_V1_PREFIX)
    app.include_router(arbitrators_router, prefix=settings.API_V1_PREFIX)
    app.include_router(arbitrator_me_router, prefix=settings.API_V1_PREFIX)
    app.include_router(bulk_notices_pdf_router, prefix=settings.API_V1_PREFIX)
    app.include_router(notice_templates_router, prefix=settings.API_V1_PREFIX)

    client_portal_router = getattr(platform_users_router_module, "client_router", None)
    if client_portal_router is not None:
        app.include_router(client_portal_router, prefix=settings.API_V1_PREFIX)

    app.include_router(leads_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_imports_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_imports_bulk_router, prefix=settings.API_V1_PREFIX)
    app.include_router(cases_router, prefix=settings.API_V1_PREFIX)
    app.include_router(jobs_router, prefix=settings.API_V1_PREFIX)
    app.include_router(arbitrators_router, prefix=settings.API_V1_PREFIX)
    app.include_router(workflow_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_vault_router, prefix=settings.API_V1_PREFIX)
    app.include_router(docs_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_notices_router, prefix=settings.API_V1_PREFIX)
    app.include_router(bulk_notices_router, prefix=settings.API_V1_PREFIX)
    app.include_router(case_hearings_router, prefix=settings.API_V1_PREFIX)
    app.include_router(hearings_router, prefix=settings.API_V1_PREFIX)
    app.include_router(admin_invoices_router, prefix=settings.API_V1_PREFIX)
    app.include_router(webhooks_router, prefix=settings.API_V1_PREFIX)
    app.include_router(mis_router, prefix=settings.API_V1_PREFIX)

    @app.get("/", tags=["System"])
    async def root():
        return {
            "service": settings.PROJECT_NAME,
            "version": settings.VERSION,
            "environment": settings.ENVIRONMENT,
            "demo_mode": settings.DEMO_MODE,
            "docs": "/docs" if show_docs else None,
        }

    @app.get("/health", tags=["System"])
    async def health_check():
        db_ok = await check_db_health()
        redis_ok = await check_redis_health()
        overall = "healthy" if (db_ok and redis_ok) else "degraded"
        return {
            "status": overall,
            "database": "up" if db_ok else "down",
            "redis": "up" if redis_ok else "down",
        }

    @app.get("/health/workers", tags=["System"])
    async def health_workers():
        return await run_in_threadpool(_ping_celery_workers)

    return app


app = create_app()