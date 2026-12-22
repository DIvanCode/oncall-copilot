"""Известные причины сбоя: связь с классом (R-02), признаки и условия, фразы из проверенных значений.

Причину называет модель. Сервер проверяет, что процитированные факты действительно её подтверждают,
и для подтверждённой причины собирает краткий текст из проверенных значений (модуль grounding).

Это общая таксономия из analysis.md §11 и уточнения В3, а не эталонные метки: эталонный класс
сценария сервису недоступен. Список расширяем: новая причина — одна запись здесь.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MetricRule:
    """Условие на метрику причины: доля/уровень не ниже порога либо положительный прирост счётчика.

    Метрика узнаётся по ключевым словам в имени (а не по одному точному ключу): так правило
    работает и для других названий метрик того же смысла — memory_used_pct, db_timeouts_pct и т. п.
    """

    metric: str  # ключевая метрика стенда — для справки и тестов
    keywords: tuple[str, ...]
    threshold: float = 0.0
    strictly_positive: bool = False

    def matches(self, key: str | None) -> bool:
        return key is not None and any(word in key.casefold() for word in self.keywords)

    def holds(self, value: float) -> bool:
        return value > 0 if self.strictly_positive else value >= self.threshold


@dataclass(frozen=True)
class EventRule:
    """Условие на событие GitLab: упавшее, завершённое незадолго до T, с ключевыми словами описания."""

    keywords: tuple[str, ...] = ()  # пусто — любое свежее упавшее событие


@dataclass(frozen=True)
class Cause:
    code: str
    hypothesis_class: str  # класс карточки из R-02, к которому относится причина
    title: str
    # Главный признак: факт этой метрики подтверждает причину только при выполнении условия.
    primary: MetricRule | None = None
    # Сопутствующие метрики: подтверждают при выполнении условия, иначе просто не относятся к причине.
    corroborating: tuple[MetricRule, ...] = ()
    event: EventRule | None = None


_LIMIT = 85.0
_TIMEOUTS = 5.0
CONFIG_WORDS = ("helm", "values", "переменн", "env", "настрой", "конфигур", "не преобразуется",
                "invalid type", "values.yaml", "secret", "манифест", "schema", "схем", "порт", "port=")
CI_WORDS = ("gitlab-ci", ".gitlab-ci.yml", "yaml", "yml", "синтаксис", "lint")
RUNNER_WORDS = ("runner", "раннер", "координатор", "executor")

CAUSES: dict[str, Cause] = {
    cause.code: cause
    for cause in (
        Cause("memory_pressure", "ресурсы", "Давление памяти",
              primary=MetricRule("memory_limit_used_pct", ("memory", "mem_"), _LIMIT),
              corroborating=(MetricRule("oom_kills", ("oom",), strictly_positive=True),)),
        Cause("memory_oom", "ресурсы", "Завершения по OOM",
              primary=MetricRule("oom_kills", ("oom",), strictly_positive=True)),
        Cause("disk_pressure", "ресурсы", "Давление на диск",
              primary=MetricRule("disk_limit_used_pct", ("disk",), _LIMIT)),
        Cause("cpu_pressure", "ресурсы", "Исчерпание CPU",
              primary=MetricRule("cpu_pct", ("cpu",), _LIMIT)),
        Cause("dependency_timeout", "зависимость", "Таймауты внешнего компонента",
              primary=MetricRule("bank_api_timeout_pct", ("timeout", "bank", "db_", "database", "dependenc"), _TIMEOUTS)),
        Cause("pipeline_failure", "pipeline", "Сбой pipeline или deploy", event=EventRule()),
        Cause("runner_failure", "pipeline", "Отказ runner", event=EventRule(RUNNER_WORDS)),
        Cause("ci_config_error", "pipeline", "Ошибка в .gitlab-ci.yml", event=EventRule(CI_WORDS)),
        Cause("deploy_config_error", "конфиг", "Ошибка настройки deploy", event=EventRule(CONFIG_WORDS)),
    )
}
