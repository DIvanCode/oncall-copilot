"""Клиент локальной модели Ollama: POST /api/chat без стриминга, JSON, тайм-аут 30 с (C-06)."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import httpx

from ..config import Settings
from ..net import format_seconds, make_client

log = logging.getLogger(__name__)


class ModelError(Exception):
    """Модель недоступна или не ответила за отведённое время. Повторных запросов нет."""


@dataclass(slots=True)
class ModelReply:
    text: str
    version: str
    params: dict = field(default_factory=dict)


def _ms(nanoseconds: object) -> int | None:
    return round(int(nanoseconds) / 1_000_000) if isinstance(nanoseconds, (int, float)) else None


async def chat(settings: Settings, messages: list[dict]) -> ModelReply:
    """Один вызов модели. Любой сбой — ModelError; сервис его не повторяет."""
    timeout = settings.model_timeout_s
    body = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
        "format": "json",
        "keep_alive": settings.model_keep_alive,
        "options": {
            "temperature": settings.model_temperature,
            "num_predict": settings.model_num_predict,
            "num_ctx": settings.model_num_ctx,
            "seed": settings.model_seed,
        },
    }
    started = time.monotonic()
    try:
        async with make_client("model", base_url=settings.ollama_url.rstrip("/"), timeout=timeout) as client:
            response = await client.post("/api/chat", json=body)
    except httpx.TimeoutException as exc:
        raise ModelError(f"тайм-аут {format_seconds(timeout)} с") from exc
    except httpx.ConnectError as exc:
        raise ModelError("сервер модели недоступен (нет соединения)") from exc
    except httpx.HTTPError as exc:
        raise ModelError(f"ошибка соединения с сервером модели ({type(exc).__name__})") from exc

    if response.status_code == 404:
        raise ModelError(f"модель «{settings.ollama_model}» не найдена на сервере (HTTP 404)")
    if response.status_code >= 400:
        raise ModelError(f"сервер модели ответил HTTP {response.status_code}")
    try:
        data = response.json()
        text = data["message"]["content"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ModelError("сервер модели вернул некорректный ответ") from exc

    return ModelReply(
        text=str(text),
        version=str(data.get("model") or settings.ollama_model),
        params={
            "requested_model": settings.ollama_model,
            "temperature": settings.model_temperature,
            "num_predict": settings.model_num_predict,
            "num_ctx": settings.model_num_ctx,
            "seed": settings.model_seed,
            "format": "json",
            "stream": False,
            "timeout_s": timeout,
            "request_ms": round((time.monotonic() - started) * 1000),
            "prompt_eval_count": data.get("prompt_eval_count"),
            "eval_count": data.get("eval_count"),
            "prompt_eval_ms": _ms(data.get("prompt_eval_duration")),
            "eval_ms": _ms(data.get("eval_duration")),
            "total_ms": _ms(data.get("total_duration")),
            "done": data.get("done"),
            "done_reason": data.get("done_reason"),
        },
    )


async def warmup(settings: Settings) -> dict:
    """Загрузить модель в память до первого алерта и узнать версию сервера. Не считается анализом.

    Ждёт дольше тайм-аута анализа: первое чтение весов с холодного диска идёт заметно дольше.
    """
    info: dict = {"url": settings.ollama_url, "model": settings.ollama_model, "server_version": None, "loaded": False}
    timeout = settings.model_warmup_timeout_s
    try:
        async with make_client("model", base_url=settings.ollama_url.rstrip("/"), timeout=timeout) as client:
            version = await client.get("/api/version")
            if version.status_code == 200:
                info["server_version"] = version.json().get("version")
            response = await client.post(
                "/api/chat",
                json={
                    "model": settings.ollama_model,
                    "messages": [{"role": "user", "content": "1"}],
                    "stream": False,
                    "keep_alive": settings.model_keep_alive,
                    "options": {"num_predict": 1, "num_ctx": settings.model_num_ctx},
                },
            )
            if response.status_code == 200:
                info["loaded"] = True
                info["model"] = response.json().get("model") or settings.ollama_model
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("модель не подготовлена заранее: %s (%s)", settings.ollama_url, type(exc).__name__)
    return info
