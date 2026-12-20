from logging.config import fileConfig
import os

from alembic import context
from sqlalchemy import engine_from_config, pool

from services.database import Base

config = context.config
configured_url = os.getenv("DATABASE_URL")
if configured_url:
    if configured_url.startswith("postgres://"):
        configured_url = "postgresql+psycopg://" + configured_url[len("postgres://"):]
    elif configured_url.startswith("postgresql://"):
        configured_url = "postgresql+psycopg://" + configured_url[len("postgresql://"):]
    config.set_main_option("sqlalchemy.url", configured_url.replace("%", "%%"))
elif config.get_main_option("sqlalchemy.url") == "sqlite:///instance/tripthesis.sqlite3":
    from services.database import default_database_url
    config.set_main_option("sqlalchemy.url", default_database_url().replace("%", "%%"))
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline():
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}) or {},
        prefix="sqlalchemy.", poolclass=pool.NullPool, pool_pre_ping=True,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
