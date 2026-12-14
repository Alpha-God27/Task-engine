from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers defaults to True, which is hostile to a library:
    # importing the engine and then running a migration in-process would silently
    # disable the host application's loggers (including workflow_engine.fire).
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# db.migrations sets this to the adapter's URL and the schema. When Alembic is run
# directly it is empty, so fall back to the same environment the engine reads: one
# source of truth for the connection.
if not config.get_main_option("sqlalchemy.url"):
    from workflow_engine.db.settings import load_settings

    settings = load_settings()
    if settings.database_url:
        config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = None


def _configure_kwargs() -> dict:
    """Where the version table lives, so `alembic_version` sits with our tables."""
    kwargs: dict = {"target_metadata": target_metadata}
    version_table_schema = config.get_main_option("version_table_schema")
    if version_table_schema:
        kwargs["version_table_schema"] = version_table_schema
    return kwargs


def run_migrations_offline() -> None:
    """Emit SQL instead of running it (`alembic upgrade head --sql`)."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **_configure_kwargs(),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connect_args = {}
    # The engine's adapter reports the schema it wants; without search_path the
    # DDL would land in `public` while the runtime connection looks elsewhere.
    schema = config.get_main_option("workflow_schema")
    if schema:
        connect_args["options"] = f"-c search_path={schema},public"

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, **_configure_kwargs())
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
