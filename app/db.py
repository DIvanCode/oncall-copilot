"""Движок базы и единые правила работы со временем. Везде UTC."""
from __future__ import annotations

import asyncio
import re
import sys
from datetime import datetime, timezone

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# Наносекунды Alertmanager Python не разбирает: оставляем не более шести цифр долей секунды.
_FRACTION_RE = re.compile(r"^(.*T\d\d:\d\d:\d\d\.\d{6})\d+(?=Z|z|[+-]\d\d:?\d\d)$")


def prefer_selector_event_loop() -> None:
    """Асинхронный psycopg не работает с ProactorEventLoop, который в Windows выбран по умолчанию."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def create_db_engine(url: str, schema: str | None = None) -> AsyncEngine:
    """SQLite нужен только для тестов и локальной проверки логики; боевой режим — PostgreSQL.

    schema — случайная схема для тестов PostgreSQL: все обращения идут в неё, public не затрагивается.
    """
    if url.startswith("sqlite"):
        connect_args: dict = {"check_same_thread": False}
        if ":memory:" in url:
            # База в памяти живёт, пока открыта связь: все сессии делят одну.
            return create_async_engine(url, connect_args=connect_args, poolclass=StaticPool)
        # Файловая база даёт каждой сессии свою связь; запись ждёт освобождения блокировки.
        return create_async_engine(url, connect_args={**connect_args, "timeout": 30})
    engine = create_async_engine(url, pool_pre_ping=True)
    if schema:
        @event.listens_for(engine.sync_engine, "connect")
        def _set_search_path(dbapi_connection, _record) -> None:
            # SET search_path у psycopg транзакционен: в обычном режиме он откатится вместе
            # с первой транзакцией связи. Выполняем в autocommit, чтобы настройка жила весь сеанс.
            autocommit = dbapi_connection.autocommit
            dbapi_connection.autocommit = True
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.close()
            dbapi_connection.autocommit = autocommit

    return engine


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_db(dt: datetime) -> datetime:
    """В базу пишем наивное время в UTC — одинаково для PostgreSQL и SQLite."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def from_db(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    """ISO 8601 в UTC с суффиксом Z: 2026-12-22T06:30:00.123456Z."""
    if not dt:
        return None
    return from_db(dt).astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_iso(value: object) -> datetime | None:
    """RFC 3339 с любым смещением; возвращает UTC или None для пустого и некорректного значения."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    cut = _FRACTION_RE.match(text)
    if cut:
        text = cut.group(1) + text[cut.end():]
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    # Нулевое время Go (0001-01-01) означает «не задано».
    return parsed if parsed.year > 1970 else None
