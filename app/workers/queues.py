from enum import Enum

from kombu import Exchange, Queue


class QueueName(str, Enum):
    CRITICAL = "critical"
    EMAILS = "emails"
    IMPORTS = "imports"
    DOCUMENTS = "documents"
    REPORTS = "reports"


ALL_QUEUES_CSV = ",".join(q.value for q in QueueName)

_default_exchange = Exchange("iidrc", type="direct")

CELERY_QUEUES: tuple[Queue, ...] = (
    Queue(QueueName.CRITICAL.value, _default_exchange, routing_key=QueueName.CRITICAL.value),
    Queue(QueueName.EMAILS.value, _default_exchange, routing_key=QueueName.EMAILS.value),
    Queue(QueueName.IMPORTS.value, _default_exchange, routing_key=QueueName.IMPORTS.value),
    Queue(QueueName.DOCUMENTS.value, _default_exchange, routing_key=QueueName.DOCUMENTS.value),
    Queue(QueueName.REPORTS.value, _default_exchange, routing_key=QueueName.REPORTS.value),
)

CELERY_TASK_ROUTES: dict[str, dict[str, str]] = {
    # System
    "system.ping": {"queue": QueueName.CRITICAL.value, "routing_key": QueueName.CRITICAL.value},
    "system.reap_stale_jobs": {"queue": QueueName.REPORTS.value, "routing_key": QueueName.REPORTS.value},
    "system.cleanup_temp_files": {"queue": QueueName.DOCUMENTS.value, "routing_key": QueueName.DOCUMENTS.value},
    # Emails & OTPs
    "emails.send_critical_otp": {"queue": QueueName.CRITICAL.value, "routing_key": QueueName.CRITICAL.value},
    "emails.send_templated_email": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    # Notices
    "notices.dispatch_multi_channel": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    "notices.bulk_dispatch": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    "notices.dispatch_bulk_pdf_batch": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    # Bulk Imports
    "imports.parse_and_validate_batch": {"queue": QueueName.IMPORTS.value, "routing_key": QueueName.IMPORTS.value},
    "imports.confirm_and_create_cases": {"queue": QueueName.IMPORTS.value, "routing_key": QueueName.IMPORTS.value},
    # Documents / Case Vault
    "documents.process_bulk_zip": {"queue": QueueName.DOCUMENTS.value, "routing_key": QueueName.DOCUMENTS.value},
    "documents.verify_case_vault": {"queue": QueueName.DOCUMENTS.value, "routing_key": QueueName.DOCUMENTS.value},
    "documents.split_bulk_notice_pdf": {"queue": QueueName.DOCUMENTS.value, "routing_key": QueueName.DOCUMENTS.value},
    # PDFs & Exports
    "pdf.generate_invoice_pdf": {"queue": QueueName.REPORTS.value, "routing_key": QueueName.REPORTS.value},
    "pdf.generate_mis_export": {"queue": QueueName.REPORTS.value, "routing_key": QueueName.REPORTS.value},
    # Beat Schedulers
    "scheduler.check_sod_followups": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    "scheduler.send_hearing_reminders": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    "scheduler.check_overdue_invoices": {"queue": QueueName.REPORTS.value, "routing_key": QueueName.REPORTS.value},
    "scheduler.send_weekly_client_mis": {"queue": QueueName.REPORTS.value, "routing_key": QueueName.REPORTS.value},
    #Notices
    "notices.submit_mail_merge_batch": {"queue": QueueName.EMAILS.value, "routing_key": QueueName.EMAILS.value},
    "imports.stage_mail_merge_draft": {"queue": QueueName.IMPORTS.value, "routing_key": QueueName.IMPORTS.value},
    "documents.generate_mail_merge_pdfs": {"queue": QueueName.DOCUMENTS.value, "routing_key": QueueName.DOCUMENTS.value},
}