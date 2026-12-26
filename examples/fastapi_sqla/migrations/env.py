from __future__ import annotations

import os
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    # alembic can also run inside a process that already logs: keep its loggers
    fileConfig(config.config_file_name, disable_existing_loggers=False)

db_dir = os.environ.get("SHARPIT_SQLA_DB_DIR")
resolved_db_dir = Path(db_dir).resolve() if db_dir else Path(__file__).resolve().parent.parent
db_file = (resolved_db_dir / "sample.db").resolve().as_posix()
config.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

target_metadata = None


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
