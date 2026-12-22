"""Режим replay: источник отвечает локальным примером из dev/.

Это отладочный режим. Он проверяет обработку и отображение фактов, но не является
проверкой настоящих API — те проверяются в режиме live и отдельными тестами клиентов.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from .types import (
    STATUS_ERROR,
    STATUS_OK,
    WINDOWS,
    GitLabEvent,
    MetricObservation,
    SourceResult,
    clean_text,
)


def load_replay(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("пример должен быть объектом JSON")
    return data


def as_number(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return round(float(str(raw).strip().rstrip("%")), 4)
    except ValueError:
        return None


def _unreadable(source: str, exc: Exception) -> SourceResult:
    if isinstance(exc, OSError):
        reason = f"файл примера не читается ({exc.strerror or type(exc).__name__})"
    else:
        reason = f"файл примера не разобрать ({type(exc).__name__})"
    return SourceResult(source, STATUS_ERROR, "replay", reason=reason)


def prometheus_from_replay(path: str) -> SourceResult:
    try:
        data = load_replay(path)
    except (OSError, ValueError) as exc:
        return _unreadable("prometheus", exc)

    result = SourceResult("prometheus", STATUS_OK, "replay")
    section = data.get("prometheus")
    if not isinstance(section, dict):
        result.notes.append("В примере нет секции prometheus: наблюдений нет")
        return result
    for window, seconds in WINDOWS:
        values = section.get(window)
        if not isinstance(values, dict):
            result.notes.append(f"В примере нет окна {window}")
            continue
        for key, raw in values.items():
            value = as_number(raw)
            if value is None:
                result.notes.append(f"Значение {key} за {window} не число и пропущено")
                continue
            result.metrics.append(MetricObservation(str(key), window, value))
        # Пример содержит агрегат за всё окно.
        result.coverage[window] = float(seconds)
    return result


def gitlab_from_replay(path: str, reference: datetime) -> SourceResult:
    try:
        data = load_replay(path)
    except (OSError, ValueError) as exc:
        return _unreadable("gitlab", exc)

    result = SourceResult("gitlab", STATUS_OK, "replay")
    events = data.get("gitlab", [])
    if not isinstance(events, list):
        result.notes.append("В примере нет списка gitlab: событий нет")
        return result
    for index, raw in enumerate(events):
        if not isinstance(raw, dict):
            result.notes.append(f"Событие gitlab #{index + 1} пропущено: не объект")
            continue
        minutes = as_number(raw.get("minutes_ago"))
        if minutes is None:
            result.notes.append(f"Событие gitlab #{index + 1} пропущено: нет minutes_ago")
            continue
        # Смещения в примере отсчитываются назад от T; событие считается завершённым в этот момент.
        moment = reference - timedelta(minutes=minutes)
        result.events.append(
            GitLabEvent(
                kind=str(raw.get("kind") or "pipeline"),
                status=str(raw.get("status") or ""),
                at=moment,
                detail=clean_text(raw.get("detail")),
                created_at=moment,
                finished_at=moment,
            )
        )
    return result
