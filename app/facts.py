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

# Название (с агрегатом) и единицы известных метрик. Неизвестные ключи проходят как есть.
# Количество — без единицы измерения: «Число завершений по OOM за 15 минут — 3».
METRIC_META: dict[str, tuple[str, str]] = {
    "http_5xx_pct": ("Доля ответов HTTP 5xx", "%"),
    "p95_ms": ("Задержка ответа p95", "мс"),
    "bank_api_timeout_pct": ("Доля тайм-аутов Bank API", "%"),
    "oom_kills": ("Число завершений по OOM", ""),
    "cpu_pct": ("Средняя утилизация CPU", "%"),
    "memory_limit_used_pct": ("Пик использования лимита памяти", "%"),
    "disk_limit_used_pct": ("Пик использования лимита диска", "%"),
}
# Прирост счётчика из Prometheus — оценка с экстраполяцией, а не точное число событий.
ESTIMATE_TITLES = {"oom_kills": "Оценка прироста завершений по OOM"}

# Метрики-максимумы при неизменном знаменателе (лимите): окно 60 минут содержит окно 15 минут,
# поэтому его максимум не может быть меньше. Для средних, p95 и долей такого правила нет.
MAX_METRICS = ("memory_limit_used_pct", "disk_limit_used_pct")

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
    # Окно метрики ("15m" / "60m"); оценка, а не точное число — у прироста счётчика.
    window: str | None = None
    estimate: bool = False
    # Для событий GitLab: вид, статус и описание по отдельности — только они уходят в запрос модели.
    kind: str | None = None
    status: str | None = None
    detail: str | None = None
    # Время создания и завершения события: свежесть сбоя проверяется по завершению.
    created_at: datetime | None = None
    finished_at: datetime | None = None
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


def minutes_before(moment: datetime, reference: datetime) -> int:
    return max(0, round((reference - moment).total_seconds() / 60))


def metric_text(key: str, value: float, window: str, estimate: bool = False) -> str:
    title, unit = METRIC_META.get(key, (key, ""))
    if estimate:
        # Оценку не выдаём за точный подсчёт: знак «≈» и слово «оценка» в названии.
        return f"{ESTIMATE_TITLES.get(key, 'Оценка ' + title.lower())} за {window[:-1]} минут — ≈{format_value(value, unit)}"
    return f"{title} за {window[:-1]} минут — {format_value(value, unit)}"


def event_text(event: GitLabEvent, reference: datetime) -> str:
    """Текст события: момент, к которому оно относится, и отдельно время создания, если оно другое."""
    label = moment_label(event.at, reference)
    kind, status = event.kind, event.status
    if event.finished_at and event.created_at and abs((event.finished_at - event.created_at).total_seconds()) > 60:
        return f"{kind}: {status} (завершён {label}, создан {moment_label(event.created_at, reference)}) — {event.detail}"
    return f"{kind}: {status} ({label}) — {event.detail}"


def select_events(events: list[GitLabEvent], reference: datetime, limit: int = EVENT_LIMIT) -> list[GitLabEvent]:
    """События за [T−60 минут, T], самые свежие первыми, суммарно не более пяти.

    Свежесть — по моменту завершения, если оно известно, иначе по времени создания.
    """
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
                estimates = {m.key for m in result.metrics if m.window == window and m.estimate}
                for key in metric_order(values):
                    drafts.append(
                        FactDraft(
                            source=SOURCE_PROMETHEUS,
                            time_label=window_label(window),
                            text=metric_text(key, values[key], window, key in estimates),
                            interval_start=reference - timedelta(seconds=seconds),
                            interval_end=reference,
                            metric=key,
                            value=values[key],
                            unit=METRIC_META.get(key, (key, ""))[1],
                            window=window,
                            estimate=key in estimates,
                        )
                    )
        elif result.source == SOURCE_GITLAB:
            for event in select_events(result.events, reference):
                drafts.append(
                    FactDraft(
                        source=SOURCE_GITLAB,
                        time_label=moment_label(event.at, reference),
                        text=event_text(event, reference),
                        observed_at=event.at,
                        kind=event.kind,
                        status=event.status,
                        detail=event.detail,
                        created_at=event.created_at,
                        finished_at=event.finished_at,
                        ref=event.ref,
                    )
                )
    return drafts


def window_notes(metrics) -> list[str]:
    """Согласованность вложенных окон для максимумов: 60 минут не меньше 15 минут при том же знаменателе."""
    values = {(m.key, m.window): m.value for m in metrics}
    notes: list[str] = []
    for key in MAX_METRICS:
        short, long = values.get((key, "15m")), values.get((key, "60m"))
        if short is None or long is None or long >= short:
            continue
        title, unit = METRIC_META[key]
        notes.append(
            f"несогласованные окна: {title} за 60 минут ({format_value(long, unit)})"
            f" ниже, чем за 15 минут ({format_value(short, unit)})"
        )
    return notes


def source_notes(result: SourceResult) -> list[str]:
    """Ограничения по одному источнику: замечания клиента, оценка покрытия окна, согласованность окон."""
    notes = list(result.notes)
    if result.source == SOURCE_PROMETHEUS and result.status == STATUS_OK:
        for window, seconds in WINDOWS:
            covered = result.coverage.get(window)
            if covered is not None and covered < seconds - COVERAGE_TOLERANCE_S:
                notes.append(
                    f"окно {window} покрыто наблюдениями только на {format_number(covered / 60)}"
                    f" из {seconds // 60} минут — это не полноценное окно"
                )
        notes.extend(window_notes(result.metrics))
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
