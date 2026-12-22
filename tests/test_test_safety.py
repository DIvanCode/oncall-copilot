"""Тесты PostgreSQL никогда не работают в переданной базе и не трогают схему public (замечание ревью №1)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

import conftest
from app.db import create_db_engine


def test_conftest_never_drops_public_schema():
    source = (Path(__file__).resolve().parents[1] / "tests" / "conftest.py").read_text(encoding="utf-8")
    code = "\\n".join(line for line in source.splitlines() if not line.lstrip().startswith(("#", '"""')))
    assert "DROP SCHEMA public" not in code
    assert "CREATE SCHEMA public" not in code


@pytest.mark.skipif(not conftest.IS_POSTGRES, reason="только при TEST_DATABASE_URL на PostgreSQL")
async def test_postgres_run_uses_disposable_database_and_private_schema():
    given, used = make_url(conftest.GIVEN_DATABASE_URL), make_url(conftest.TEST_DATABASE_URL)
    assert used.database != "oncall", "база стенда для тестов не используется"
    if used.database == given.database:  # нет права CREATEDB — работаем случайными схемами в указанной базе
        assert given.database not in {"oncall", "postgres"}
    assert conftest._SCHEMA and conftest._SCHEMA.startswith("t") and conftest._SCHEMA != "public"

    # В этом тесте приложение не поднимается, поэтому схему теста создаём сами.
    await asyncio.to_thread(conftest._reset_schema, conftest.TEST_DATABASE_URL, conftest._SCHEMA)
    engine = create_db_engine(conftest.TEST_DATABASE_URL, conftest._SCHEMA)
    try:
        async with engine.connect() as connection:
            schemas = (await connection.execute(text("select current_schemas(false)"))).scalar()
            public_tables = (
                await connection.execute(text("select count(*) from information_schema.tables where table_schema = 'public'"))
            ).scalar()
    finally:
        await engine.dispose()
    assert schemas == [conftest._SCHEMA] and public_tables == 0
