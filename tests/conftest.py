"""Общая обвязка тестов: приложение на тестовой базе, имитация Ollama, ожидание итога.

По умолчанию база — SQLite во временном файле, Docker не нужен.

TEST_DATABASE_URL задаёт сервер PostgreSQL (например postgresql+psycopg://oncall:oncall@127.0.0.1:5433/oncall).
Тогда фикстура создаёт на этом сервере одноразовую базу с случайным именем, а на каждый тест —
отдельную случайную схему; и база, и схемы удаляются сами. База, указанная в URL, используется только
чтобы подключиться к серверу: тесты никогда не пишут в неё и не трогают схему public, поэтому база
стенда для тестов не используется.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url

from app import net
from app.config import Settings
from app.db import prefer_selector_event_loop
from app.main import create_app

# Должно выполняться до создания циклов событий pytest-asyncio.
prefer_selector_event_loop()
logging.getLogger("httpx").setLevel(logging.WARNING)

REPO = Path(__file__).resolve().parents[1]
# Адрес сервера PostgreSQL. База в этом адресе не используется:_tests создают свою.
GIVEN_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
IS_POSTGRES = GIVEN_DATABASE_URL.startswith("postgresql")
SECRET = "stand-token-SECRET-DO-NOT-LEAK"

TEST_DATABASE_URL: str = ""  # рабочий адрес: файл SQLite или одноразовая база
_SCHEMA: str | None = None  # случайная схема текущего теста (PostgreSQL)
_SQLITE_DIR: Path | None = None


def _sqlite_url() -> str:
    global _SQLITE_DIR
    if _SQLITE_DIR is None:
        _SQLITE_DIR = Path(tempfile.mkdtemp(prefix="oncall-tests-"))
    return f"sqlite+aiosqlite:///{(_SQLITE_DIR / 'test.db').as_posix()}"


def _admin_url(url: str) -> str:
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def _admin(url: str, *statements: str) -> None:
    """Служебная операция на сервере PostgreSQL: синхронный драйвер, вне цикла событий теста."""
    with psycopg.connect(_admin_url(url), autocommit=True) as connection:
        for statement in statements:
            connection.execute(statement)


def _reset_schema(url: str, schema: str) -> None:
    """Схема текущего теста пересоздаётся пустой. Схема public не упоминается и не трогается."""
    _admin(
        url,
        f'DROP SCHEMA IF EXISTS "{schema}" CASCADE',
        f'CREATE SCHEMA "{schema}"',
    )


def _drop_schema(url: str, schema: str) -> None:
    _admin(url, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture(scope="session", autouse=True)
def database():
    """Одноразовая база на сервере из TEST_DATABASE_URL (или файл SQLite). Никогда — база стенда."""
    global TEST_DATABASE_URL
    if not IS_POSTGRES:
        TEST_DATABASE_URL = _sqlite_url()
        yield
        return

    given = make_url(GIVEN_DATABASE_URL)
    disposable = f"oncall_test_{uuid.uuid4().hex[:8]}"
    try:
        _admin(GIVEN_DATABASE_URL, f'CREATE DATABASE "{disposable}"')
    except psycopg.Error as exc:  # нет права CREATEDB — работаем случайными схемами в указанной базе
        if given.database in {"oncall", "postgres"}:
            pytest.exit(
                f"Не удалось создать одноразовую базу на сервере ({type(exc).__name__}). База стенда для тестов "
                "не используется: задайте TEST_DATABASE_URL с правом CREATEDB.",
                returncode=2,
            )
        TEST_DATABASE_URL = GIVEN_DATABASE_URL
    else:
        TEST_DATABASE_URL = given.set(database=disposable).render_as_string(hide_password=False)
    yield
    _admin(GIVEN_DATABASE_URL, f'DROP DATABASE IF EXISTS "{disposable}" WITH (FORCE)')


@pytest.fixture(autouse=True)
def schema_scope():
    """На каждый тест — своя случайная схема PostgreSQL; после теста она удаляется."""
    global _SCHEMA
    _SCHEMA = f"t{uuid.uuid4().hex[:10]}" if IS_POSTGRES else None
    yield
    if _SCHEMA:
        _drop_schema(TEST_DATABASE_URL, _SCHEMA)
    _SCHEMA = None


def make_settings(**overrides) -> Settings:
    values = dict(
        database_url=TEST_DATABASE_URL,
        worker_enabled=True,
        model_warmup=False,
        prometheus_mode="replay",
        gitlab_mode="replay",
        replay_file=str(REPO / "dev" / "d01.json"),
        prometheus_url="http://prometheus.test",
        gitlab_url="http://gitlab.test",
        gitlab_project="payment",
        gitlab_token=SECRET,
        ollama_url="http://model.test",
        ollama_model="test-model:1b",
        model_timeout_s=2.0,
        log_level="WARNING",
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)


def run_migrations(sync_connection) -> None:
    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "migrations"))
    config.set_main_option("prepend_sys_path", str(REPO))
    config.attributes["connection"] = sync_connection
    if _SCHEMA:
        config.attributes["schema"] = _SCHEMA
    command.upgrade(config, "head")


class ModelMock:
    """Имитация сервера Ollama на уровне HTTP: пишет каждый запрос и отвечает по сценарию."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        # d01 в базе: F3 и F7 — завершения по OOM, F4 и F8 — память за 15 и 60 минут.
        self.reply = json.dumps(
            {
                "status": "ready",
                "class": "resources",
                "cause": "memory_pressure",
                "text": "Контейнер payment, вероятно, достиг лимита памяти.",
                "fact_ids": ["F3", "F4"],
            }
        )
        self.fail: str | None = None
        self.version = "test-model:1b-q4_K_M"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.9-test"})
        if self.fail == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.fail == "connect":
            raise httpx.ConnectError("connection refused", request=request)
        if self.fail == "http500":
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(
            200,
            json={
                "model": self.version,
                "message": {"role": "assistant", "content": self.reply},
                "done": True,
                "done_reason": "stop",
                "eval_count": 20,
                "prompt_eval_count": 120,
                "eval_duration": 2_000_000_000,
            },
        )

    def chat_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/api/chat"]

    def payloads(self) -> list[dict]:
        return [json.loads(r.content) for r in self.chat_requests()]


def alert_payload(
    alertname: str = "HighHttp5xx",
    status: str = "firing",
    service: str = "payment",
    starts_at: datetime | None = None,
    fingerprint: str | None = None,
    **extra,
) -> dict:
    return {
        "status": status,
        "labels": {"alertname": alertname, "service": service},
        "startsAt": (starts_at or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z"),
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": fingerprint or uuid.uuid4().hex[:16],
        "generatorURL": "http://alertmanager.test/graph?x=secret-generator",
        "annotations": {"summary": "Доля 5xx выше порога", "test_marker": "MUST_NOT_REACH_MODEL"},
        **extra,
    }


def webhook(alerts: list[dict], status: str = "firing", group_key: str = "secret-group-key") -> dict:
    return {"version": "4", "groupKey": group_key, "status": status, "receiver": "copilot", "alerts": alerts}


async def wait_terminal(client: AsyncClient, analysis_id: int, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        response = await client.get(f"/api/alerts/{analysis_id}")
        assert response.status_code == 200, response.text
        card = response.json()
        if card["status"] in {"READY", "INSUFFICIENT", "ERROR"}:
            return card
        assert time.monotonic() < deadline, f"нет итогового статуса за {timeout} с: {card['status']}"
        await asyncio.sleep(0.05)


async def send_and_wait(client: AsyncClient, alerts: list[dict] | None = None, **payload_options) -> tuple[dict, dict]:
    alerts = alerts if alerts is not None else [alert_payload()]
    response = await client.post("/webhooks/alertmanager", json=webhook(alerts, **payload_options))
    assert response.status_code == 200, response.text
    body = response.json()
    return body, await wait_terminal(client, body["items"][0]["id"])


@asynccontextmanager
async def running_app(**overrides):
    """Приложение с запущенным обработчиком, имитацией модели и готовой схемой базы.

    keep_db=True оставляет базу как есть — так проверяется перезапуск процесса.
    """
    keep_db = overrides.pop("keep_db", False)
    model = ModelMock()
    net.set_transport_override("model", httpx.MockTransport(model.handler))
    if _SCHEMA:
        if not keep_db:
            await asyncio.to_thread(_reset_schema, TEST_DATABASE_URL, _SCHEMA)
    elif not keep_db:
        Path(TEST_DATABASE_URL.split("///", 1)[1]).unlink(missing_ok=True)
    app = create_app(make_settings(**overrides), schema=_SCHEMA)
    ctx = app.state.ctx
    try:
        async with ctx.engine.begin() as connection:
            await connection.run_sync(run_migrations)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield SimpleNamespace(client=client, app=app, ctx=ctx, model=model, settings=ctx.settings)
    finally:
        for source in ("model", "prometheus", "gitlab"):
            net.set_transport_override(source, None)
        await ctx.engine.dispose()


@pytest.fixture
async def stand_factory():
    """make(**настройки) поднимает ещё один экземпляр приложения; все закрываются после теста."""
    stack = AsyncExitStack()

    async def make(**overrides) -> SimpleNamespace:
        return await stack.enter_async_context(running_app(**overrides))

    try:
        yield make
    finally:
        await stack.aclose()


@pytest.fixture
async def stand(stand_factory):
    return await stand_factory()


@pytest.fixture
def starts_ago() -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=3)
