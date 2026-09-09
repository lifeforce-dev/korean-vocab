"""Configure Alembic with the application's synchronous PostgreSQL URL."""

from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context
from k_recall.config import as_sync_url, get_settings
from k_recall.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

configured_database_url = config.attributes.get("database_url")
database_url_value = (
    configured_database_url
    if isinstance(configured_database_url, str)
    else get_settings().database_url
)
database_url = as_sync_url(database_url_value).render_as_string(hide_password=False)
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations without creating an Engine."""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations through psycopg2."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
