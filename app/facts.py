"""Единый формат фактов и нумерация F1…Fn. Одинаков для replay и live (FR-02, FR-03, NFR-05)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .collectors.types import (
    EVENT_LIMIT,
    EVENT_WINDOW_SECONDS,
    SOURCE_GITLAB,
    SOURCE_PROMETHEUS,
    STATUS_OK,
    WINDOWS,
    GitLabEvent,
    SourceResult,
)

# Название и единицы известных метрик. Неизвестные ключи проходят как есть, с именем ключа вместо названия.
METRIC_META: dict[str, tuple[str, str]] = {
    "http_5xx_pct": ("Доля ответов HTTP 5xx", "%"),
    "p95_ms": ("Задержка ответа p95", "мс"),
    "bank_api_timeout_pct": ("Доля тайм-аутов Bank API", "%"),
    "oom_kills": ("Завершения контейнера по OOM", "раз"),
    "cpu_pct": ("Утилизация CPU", "%"),
    "memory_limit_used_pct": ("Использование лимита памяти", "%"),
    "disk_limit_used_pct": ("Использование лимита диска", "%"),
}

# Окно считается непокрытым, если наблюдений меньше его длины больше чем на минуту.
COVERAGE_TOLERANCE_S = 60.0


@dataclass(slots=True)
class FactDraft:
    source: str
    time_label: str
    text: str
    interval_start: datetime | None = None
    interval_end: datetime | None = None
    observed_at: datetime | None = None
    metric: str | None = None
    value: float | None = None
    unit: str = ""
    # Для событий GitLab: вид, статус и описание по отдельности — только они уходят в запрос модели.
    kind: str | None = None
    status: str | None = None
    detail: str | None = None
    # Присваивается при сохранении: F1, F2, …
    key: str = ""
    ref: str | None = None


def format_number(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",") if text else "0"


def format_value(value: float, unit: str) -> str:
    return f"{format_number(value)} {unit}".strip()


def window_label(window: str) -> str:
    """Подпись окна, привязанного к T."""
    return f"[T−{window[:-1]}м, T]"


def moment_label(moment: datetime, reference: datetime) -> str:
    minutes = round((reference - moment).total_seconds() / 60)
    return "T" if minutes == 0 else f"T−{minutes}м"


def select_events(events: list[GitLabEvent], reference: datetime, limit: int = EVENT_LIMIT) -> list[GitLabEvent]:
    """События за [T−60 минут, T], самые свежие первыми, суммарно не более пяти."""
    since = reference - timedelta(seconds=EVENT_WINDOW_SECONDS)
    in_window = [event for event in events if since <= event.at <= reference]
    return sorted(in_window, key=lambda event: event.at, reverse=True)[:limit]


def metric_order(keys) -> list[str]:
    known = [key for key in METRIC_META if key in keys]
    return known + sorted(key for key in keys if key not in METRIC_META)


def build_fact_drafts(results: list[SourceResult], reference: datetime) -> list[FactDraft]:
    """Из результатов источников — единый список фактов; ID присваиваются позже по порядку."""
    drafts: list[FactDraft] = []
    for result in results:
        if result.source == SOURCE_PROMETHEUS:
            for window, seconds in WINDOWS:
                values = {m.key: m.value for m in result.metrics if m.window == window}
                for key in metric_order(values):
                    title, unit = METRIC_META.get(key, (key, ""))
                    value = values[key]
                    drafts.append(
                        FactDraft(
                            source=SOURCE_PROMETHEUS,
                            time_label=window_label(window),
                            text=f"{title} за {window[:-1]} минут до T: {format_value(value, unit)}",
                            interval_start=reference - timedelta(seconds=seconds),
                            interval_end=reference,
                            metric=key,
                            value=value,
                            unit=unit,
                        )
                    )
        elif result.source == SOURCE_GITLAB:
            for event in select_events(result.events, reference):
                label = moment_label(event.at, reference)
                drafts.append(
                    FactDraft(
                        source=SOURCE_GITLAB,
                        time_label=label,
                        text=f"{event.kind}: {event.status} ({label}) — {event.detail}",
                        observed_at=event.at,
                        kind=event.kind,
                        status=event.status,
                        detail=event.detail,
                        ref=event.ref,
                    )
                )
    return drafts


def source_notes(result: SourceResult) -> list[str]:
    """Ограничения по одному источнику: замечания клиента и честная оценка покрытия окна."""
    notes = list(result.notes)
    if result.source == SOURCE_PROMETHEUS and result.status == STATUS_OK:
        for window, seconds in WINDOWS:
            covered = result.coverage.get(window)
            if covered is not None and covered < seconds - COVERAGE_TOLERANCE_S:
                notes.append(
                    f"окно {window} покрыто наблюдениями только на {format_number(covered / 60)}"
                    f" из {seconds // 60} минут — это не полноценное окно"
                )
    return notes


def build_limitations(results: list[SourceResult]) -> list[str]:
    """Ограничения анализа видны всегда: недоступные источники, неполные данные, частично покрытые окна."""
    items: list[str] = []
    for result in results:
        if result.status == "error":
            items.append(f"{result.title} недоступен: {result.reason}")
        elif result.status == "off":
            items.append(f"{result.title}: {result.reason}")
        items.extend(f"{result.title}: {note}" for note in source_notes(result))
    return items
