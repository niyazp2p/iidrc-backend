import asyncio
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

# Ensure project root is on sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.config import settings
from app.core.database import Base

# Import all ORM models here so --autogenerate detects them
from app.modules.jobs import models as jobs_models  # noqa: F401
from app.modules.admin_iam import models as admin_iam_models  # noqa: F401
from app.modules.auth import models as auth_models  # noqa: F401
from app.modules.audit import models as audit_models  # noqa: F401
from app.modules.case_managers import models as case_managers_models  # noqa: F401
from app.modules.platform_users import models as platform_users_models  # noqa: F401
from app.modules.cases import models as cases_models  # noqa: F401
from app.modules.leads import models as leads_models  # noqa: F401
from app.modules.case_imports import models as case_imports_models  # noqa: F401
from app.modules.arbitrators import models as arbitrators_models  # noqa: F401
from app.modules.workflow import models as workflow_models  # noqa: F401
from app.modules.vault import models as vault_models  # noqa: F401
from app.modules.notices import models as notices_models  # noqa: F401
from app.modules.hearings import models as hearings_models  # noqa: F401
from app.modules.invoicing import models as invoicing_models  # noqa: F401
from app.modules.invoicing import models as invoicing_models  # noqa: F401
from app.modules.vendors import models as vendors_models  # noqa: F401
from app.modules.bulk_notices import models as bulk_notices_models  # noqa: F401

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=settings.async_database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        version_table_num_length=128,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        version_table_num_length=128,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_async_engine(
        settings.async_database_url,
        poolclass=pool.NullPool,
        connect_args={
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
        },
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()