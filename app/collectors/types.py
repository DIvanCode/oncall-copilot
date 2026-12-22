"""Общие типы результатов опроса источников."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

SOURCE_PROMETHEUS = "prometheus"
SOURCE_GITLAB = "gitlab"
SOURCE_LOKI = "loki"

SOURCE_TITLES = {SOURCE_PROMETHEUS: "Prometheus", SOURCE_GITLAB: "GitLab", SOURCE_LOKI: "Loki"}

# Состояния источника: доступен / недоступен / не подключён.
STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_OFF = "off"

# Окна метрик: имя → секунды.
WINDOWS = (("15m", 900), ("60m", 3600))

# Окно событий GitLab.
EVENT_WINDOW_SECONDS = 3600
EVENT_LIMIT = 5

MAX_DETAIL_CHARS = 300
_WHITESPACE = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(slots=True)
class MetricObservation:
    """Нормализованное наблюдение метрики за окно. Одиночный формат для replay и live."""

    key: str
    window: str
    value: float
    # Оценка, а не точное число (например, прирост счётчика по PromQL increase).
    estimate: bool = False


@dataclass(slots=True)
class GitLabEvent:
    kind: str
    status: str
    # at — момент, к которому событие относится: время завершения, если оно известно, иначе создания.
    at: datetime
    detail: str
    ref: str | None = None
    created_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(slots=True)
class SourceResult:
    source: str
    status: str
    mode: str
    metrics: list[MetricObservation] = field(default_factory=list)
    events: list[GitLabEvent] = field(default_factory=list)
    # Ограничения анализа: неполные данные, покрытые не полностью окна, сбой части запросов.
    notes: list[str] = field(default_factory=list)
    # Причина недоступности, когда status == error.
    reason: str | None = None
    # Сколько секунд наблюдений реально есть в каждом окне.
    coverage: dict[str, float] = field(default_factory=dict)

    @property
    def title(self) -> str:
        return SOURCE_TITLES.get(self.source, self.source)


def clean_text(raw: object, limit: int = MAX_DETAIL_CHARS) -> str:
    """Произвольный текст источника приводим к одной строке без управляющих символов."""
    text = _CONTROL.sub(" ", "" if raw is None else str(raw))
    text = _WHITESPACE.sub(" ", text).strip()
    return text[:limit]


# Секреты в тексте источника (логи заданий, описания): пара «имя = значение», заголовки авторизации
# и реквизиты в URL. Маскируются до сохранения в базу, показа в интерфейсе и передачи модели.
_SECRET_VALUE = re.compile(
    r"(?i)\b(token|secret|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?token|authorization|auth)"
    r"(\s*[=:]\s*)(\S+)"
)
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._=+/]{8,}")
_URL_CREDENTIALS = re.compile(r"://[^\s/@:]+:[^\s/@]+")


def redact_secrets(text: str) -> str:
    text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)} ***", text)
    text = _SECRET_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    return _URL_CREDENTIALS.sub("://***", text)
