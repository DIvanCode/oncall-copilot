"""Асинхронная миграция Alembic. URL берётся из DATABASE_URL, схема — из app.models."""
from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app import models  # noqa: F401  (импорт нужен, чтобы метаданные были зарегистрированы)
from app.db import prefer_selector_event_loop
from app.models import Base

prefer_selector_event_loop()

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

_database_url = os.environ.get("DATABASE_URL")
if _database_url:
    config.set_main_option("sqlalchemy.url", _database_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Режим без соединения: печать SQL."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    options: dict = {}
    schema = config.attributes.get("schema")
    if schema:
        # Тесты PostgreSQL работают в случайной схеме: таблицы и журнал версий создаются в ней,
        # схема public не затрагивается.
        connection.execute(text(f'SET search_path TO "{schema}"'))
        options = {"version_table_schema": schema, "include_schemas": True}
    context.configure(
        connection=connection, target_metadata=target_metadata, render_as_batch=True, **options
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(config.get_main_option("sqlalchemy.url"), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
elif isinstance(config.attributes.get("connection"), Connection):
    # Тесты передают готовое соединение: мигрируем синхронно, без нового цикла событий.
    do_run_migrations(config.attributes["connection"])
else:
    asyncio.run(run_async_migrations())
