import ssl

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_process_init, worker_ready

from app.core.cloudinary_storage import configure_cloudinary
from app.core.config import settings
from app.core.database import sync_engine
from app.core.logging import configure_logging, get_logger
from app.core.model_registry import register_all_models
from app.workers.queues import CELERY_QUEUES, CELERY_TASK_ROUTES, QueueName

logger = get_logger("app.workers")


def _ssl_options(url: str) -> dict | None:
    if url.startswith("rediss://"):
        return {"ssl_cert_reqs": ssl.CERT_REQUIRED}
    return None


def create_celery_app() -> Celery:
    app = Celery(
        "iidrc_odr",
        broker=settings.celery_broker,
        backend=settings.celery_backend,
        include=[
            "app.workers.tasks.system_tasks",
            "app.workers.tasks.email_tasks",
            "app.workers.tasks.notice_tasks",
            "app.workers.tasks.import_tasks",
            "app.workers.tasks.document_tasks",
            "app.workers.tasks.pdf_tasks",
            "app.workers.tasks.scheduler_tasks",
        ],
    )

    broker_ssl = _ssl_options(settings.celery_broker)
    backend_ssl = _ssl_options(settings.celery_backend)

    app.conf.update(
        # Serialization & Timezone
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone=settings.TIMEZONE,  # Asia/Kolkata
        enable_utc=True,
        # Queues & Routing
        task_queues=CELERY_QUEUES,
        task_routes=CELERY_TASK_ROUTES,
        task_default_queue=QueueName.EMAILS.value,
        task_create_missing_queues=False,
        # Broker & Redis Key Isolation
        broker_connection_retry_on_startup=True,
        broker_transport_options={
            "global_keyprefix": "iidrc:celery:",
            "visibility_timeout": 7200,  # 2h prevents re-queue during large ZIP/import tasks
        },
        result_expires=3600,
        result_backend_transport_options={
            "global_keyprefix": "iidrc:celery_res:",
        },
        # Reliability & Memory Protection
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        worker_max_tasks_per_child=50,
        task_track_started=True,
        task_send_sent_event=True,
        worker_send_task_events=True,
        worker_hijack_root_logger=False,
        # Redundant default limits (individual tasks override)
        task_soft_time_limit=120,
        task_time_limit=180,
        # Celery Beat Schedule (evaluated in Asia/Kolkata IST)
        beat_schedule={
            "sod-followup-check-daily": {
                "task": "scheduler.check_sod_followups",
                "schedule": crontab(hour=9, minute=0),
            },
            "hearing-reminders-sweep-15m": {
                "task": "scheduler.send_hearing_reminders",
                "schedule": crontab(minute="*/15"),
            },
            "invoice-overdue-check-daily": {
                "task": "scheduler.check_overdue_invoices",
                "schedule": crontab(hour=10, minute=0),
            },
            "weekly-client-mis-monday": {
                "task": "scheduler.send_weekly_client_mis",
                "schedule": crontab(day_of_week="mon", hour=8, minute=0),
            },
            "reap-stale-jobs-nightly": {
                "task": "system.reap_stale_jobs",
                "schedule": crontab(hour=2, minute=0),
            },
            "cleanup-temp-dirs-nightly": {
                "task": "system.cleanup_temp_files",
                "schedule": crontab(hour=2, minute=30),
            },
        },
    )

    if broker_ssl:
        app.conf.broker_use_ssl = broker_ssl
    if backend_ssl:
        app.conf.redis_backend_use_ssl = backend_ssl

    return app


celery_app = create_celery_app()
register_all_models()


@worker_process_init.connect
def _on_worker_process_init(**kwargs) -> None:
    """Disposes inherited DB sockets after prefork and initializes logging/models/Cloudinary."""
    configure_logging()
    sync_engine.dispose(close=False)
    register_all_models()
    configure_cloudinary()
    logger.info("Celery worker process initialized (fresh DB pool + models + Cloudinary configured).")


@worker_ready.connect
def _on_worker_ready(**kwargs) -> None:
    """Ensures solo-pool workers also configure logging, ORM models, and Cloudinary."""
    configure_logging()
    register_all_models()
    configure_cloudinary()
    logger.info(f"IIDRC Celery worker ready [env={settings.ENVIRONMENT}, tz={settings.TIMEZONE}].")