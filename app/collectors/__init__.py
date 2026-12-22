"""Сбор фактов: два взаимозаменяемых режима на каждый источник — replay и live."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from ..config import Settings, SourceMode
from ..context import AppContext
from .gitlab import gitlab_live
from .prometheus import prometheus_live
from .replay import gitlab_from_replay, prometheus_from_replay
from .types import (
    SOURCE_GITLAB,
    SOURCE_LOKI,
    SOURCE_PROMETHEUS,
    STATUS_ERROR,
    STATUS_OFF,
    SourceResult,
)

log = logging.getLogger(__name__)

SOURCE_ORDER = (SOURCE_PROMETHEUS, SOURCE_GITLAB, SOURCE_LOKI)


def source_modes(settings: Settings) -> dict[str, SourceMode | str]:
    """Режим каждого источника: показывается на странице, в health и в журнале демо."""
    return {
        SOURCE_PROMETHEUS: settings.prometheus_mode,
        SOURCE_GITLAB: settings.gitlab_mode,
        SOURCE_LOKI: "off",
    }


async def collect_all(ctx: AppContext, reference: datetime) -> list[SourceResult]:
    """Источники опрашиваются параллельно; сбой одного не мешает остальным."""
    settings = ctx.settings
    calls = [
        (SOURCE_PROMETHEUS, settings.prometheus_mode, _prometheus(settings, reference)),
        (SOURCE_GITLAB, settings.gitlab_mode, _gitlab(settings, reference)),
        (SOURCE_LOKI, "off", _loki(settings)),
    ]
    return list(await asyncio.gather(*(_guarded(source, mode, coro) for source, mode, coro in calls)))


async def _prometheus(settings: Settings, reference: datetime) -> SourceResult:
    mode = settings.prometheus_mode
    if mode == "replay":
        return await asyncio.to_thread(prometheus_from_replay, settings.replay_file)
    if mode == "off":
        return _off(SOURCE_PROMETHEUS, "Отключён настройкой PROMETHEUS_MODE=off")
    return await prometheus_live(settings, reference)


async def _gitlab(settings: Settings, reference: datetime) -> SourceResult:
    mode = settings.gitlab_mode
    if mode == "replay":
        return await asyncio.to_thread(gitlab_from_replay, settings.replay_file, reference)
    if mode == "off":
        return _off(SOURCE_GITLAB, "Отключён настройкой GITLAB_MODE=off")
    return await gitlab_live(settings, reference)


async def _loki(settings: Settings) -> SourceResult:
    note = "" if settings.loki_mode == "off" else f" Выбран режим {settings.loki_mode}, но Loki не входит в MVP."
    return _off(SOURCE_LOKI, "Не подключён" + note)


def _off(source: str, reason: str) -> SourceResult:
    return SourceResult(source, STATUS_OFF, "off", reason=reason)


async def _guarded(source: str, mode: str, coro) -> SourceResult:
    try:
        return await coro
    except Exception:  # непойманная ошибка клиента — статус источника, а не крах анализа
        log.exception("источник %s: внутренняя ошибка клиента", source)
        return SourceResult(source, STATUS_ERROR, mode, reason="внутренняя ошибка клиента")
