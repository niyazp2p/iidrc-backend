import importlib

MODEL_MODULES: tuple[str, ...] = (
    "app.modules.jobs.models",
    "app.modules.admin_iam.models",
    "app.modules.auth.models",
    "app.modules.audit.models",
    "app.modules.case_managers.models",
    "app.modules.platform_users.models",
    "app.modules.cases.models",
    "app.modules.leads.models",
    "app.modules.case_imports.models",
    "app.modules.arbitrators.models",
    "app.modules.workflow.models",
    "app.modules.vault.models",
    "app.modules.notices.models",
    "app.modules.hearings.models",
    "app.modules.invoicing.models",
    "app.modules.vendors.models",
    "app.modules.bulk_notices.models",
    "app.modules.mail_merge.models",
)


def register_all_models() -> None:
    """Import every leaf ORM module so SQLAlchemy Base.metadata can resolve all string FKs."""
    for module_path in MODEL_MODULES:
        importlib.import_module(module_path)