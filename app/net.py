"""Единая точка создания HTTP-клиентов для источников и модели."""
from __future__ import annotations

import httpx


class SourceHttpError(Exception):
    """Источник ответил ошибочным статусом или недоступен по понятной причине."""


# Подмены транспорта по имени клиента (prometheus, gitlab, model). Задаются только тестами,
# чтобы прогнать настоящий HTTP-клиент против имитации ответа.
_transport_overrides: dict[str, httpx.AsyncBaseTransport] = {}


def set_transport_override(client: str, transport: httpx.AsyncBaseTransport | None) -> None:
    if transport is None:
        _transport_overrides.pop(client, None)
    else:
        _transport_overrides[client] = transport


def make_client(
    client: str,
    *,
    base_url: str = "",
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    # Прокси из окружения игнорируем: стенд локальный, а токен источника не должен уходить на прокси.
    # Перенаправления не отслеживаем по той же причине.
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        headers=headers,
        transport=_transport_overrides.get(client),
        follow_redirects=False,
        trust_env=False,
    )


def format_seconds(value: float) -> str:
    """5 → «5», 0.5 → «0,5»: единая запись секунд в reason и пояснениях."""
    return f"{value:g}".replace(".", ",")


def describe_http_error(exc: Exception, timeout: float) -> str:
    """Короткая причина недоступности источника для брифа. Без адресов с учётными данными."""
    if isinstance(exc, SourceHttpError):
        return str(exc)
    if isinstance(exc, httpx.TimeoutException):
        return f"тайм-аут {format_seconds(timeout)} с"
    if isinstance(exc, httpx.ConnectError):
        return "нет соединения с источником"
    if isinstance(exc, httpx.HTTPError):
        return f"ошибка соединения ({type(exc).__name__})"
    if isinstance(exc, ValueError):
        return "некорректный ответ API"
    return f"внутренняя ошибка клиента ({type(exc).__name__})"
