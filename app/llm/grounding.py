"""Проверка обоснования: подтверждают ли процитированные факты причину, которую назвала модель.

Это отдельная проверка, не проверка схемы (validate) и не оценка качества. Схема отвечает
«ответ корректно устроен», обоснование — «указанные факты действительно говорят о названной причине».

Логика публикации:
- supported — есть хотя бы один подтверждающий факт и ни одного противоречащего. Публикуется
  гипотеза с классом модели и текстом, собранным из проверенных значений. Исходная формулировка
  модели сохраняется отдельно (analysis.model_text) и не переписывается.
- contradicted — процитированный факт относится к причине, но не выполняет её условие
  (например, диск 45% назван переполнением). Объяснение не публикуется: итог ERROR с причиной
  отклонения, исходные данные сохранены. Повторных запросов к модели нет.
- unsupported — ни один из процитированных фактов не относится к причине. Итог ERROR.

Текст собирается только из фактов, прошедших проверку. Значения ниже порога в него не попадают:
для диска 45% нельзя сказать о переполнении, одного высокого значения памяти мало для «утечки».
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..collectors.types import SOURCE_GITLAB
from ..facts import FactDraft, format_number, minutes_before
from .causes import CAUSES, Cause, EventRule

SUPPORTED = "supported"
CONTRADICTED = "contradicted"
UNSUPPORTED = "unsupported"

FAILED_STATUSES = ("failed", "canceled")
# Свежесть события: упавшее (failed) относится к сбою, если завершилось в пределах часа до T;
# отменённое (canceled) — только если отмена свежая, старая отмена к сбою не относится.
FRESH_FAILED = timedelta(minutes=60)
FRESH_CANCELED = timedelta(minutes=15)

_SUBJECT = {
    "memory_limit_used_pct": "Память payment",
    "disk_limit_used_pct": "Диск payment",
    "cpu_pct": "Загрузка CPU payment",
    "bank_api_timeout_pct": "Доля таймаутов вызовов bank_api",
}


@dataclass(slots=True)
class Grounding:
    status: str
    cause: str
    supports: list[str] = field(default_factory=list)
    contradictions: list[dict] = field(default_factory=list)
    unrelated: list[str] = field(default_factory=list)
    # Текст гипотезы, собранный из проверенных значений; только при supported.
    text: str | None = None

    @property
    def title(self) -> str:
        return CAUSES[self.cause].title

    def summary(self) -> str:
        """Причина отклонения для карточки."""
        parts = [f"{item['id']} — {item['reason']}" for item in self.contradictions]
        if self.status == UNSUPPORTED:
            return f"ни один из процитированных фактов ({', '.join(self.unrelated) or 'нет'}) не относится к причине «{self.title}»"
        head = f"причина «{self.title}» не подтверждается: "
        return head + "; ".join(parts)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "cause": self.cause,
            "title": self.title,
            "supports": self.supports,
            "contradictions": self.contradictions,
            "unrelated": self.unrelated,
        }


def check(cause_code: str, fact_ids: list[str], drafts: dict[str, FactDraft], reference: datetime) -> Grounding:
    """Сопоставляет причину с каждым процитированным фактом этого анализа."""
    cause = CAUSES[cause_code]
    grounding = Grounding(UNSUPPORTED, cause_code)
    for key in fact_ids:
        draft = drafts[key]
        verdict, reason = _verdict(cause, draft, reference)
        if verdict == SUPPORTED:
            grounding.supports.append(key)
        elif verdict == CONTRADICTED:
            grounding.contradictions.append({"id": key, "reason": reason})
        else:
            grounding.unrelated.append(key)
    if grounding.contradictions:
        grounding.status = CONTRADICTED
    elif grounding.supports:
        grounding.status = SUPPORTED
        grounding.text = phrase(cause, [drafts[key] for key in grounding.supports], reference)
    return grounding


def signs(draft: FactDraft, reference: datetime) -> list[str]:
    """Причины, чьё условие факт выполняет, — по тем же правилам, что при проверке обоснования.

    Поле signs у факта в запросе к модели избавляет её от сравнения многих чисел с порогами:
    результат перестаёт зависеть от того, какая метрика попалась первой в списке.
    """
    found = []
    for code, cause in CAUSES.items():
        verdict, _ = _verdict(cause, draft, reference)
        if verdict == SUPPORTED:
            found.append(code)
    return found


def _verdict(cause: Cause, draft: FactDraft, reference: datetime) -> tuple[str, str | None]:
    if cause.event is not None:
        if draft.source != SOURCE_GITLAB:
            return UNSUPPORTED, None
        return _event_verdict(cause.event, draft, reference)
    if draft.source == SOURCE_GITLAB or draft.metric is None or draft.value is None:
        return UNSUPPORTED, None
    assert cause.primary is not None
    if cause.primary.matches(draft.metric):
        if cause.primary.holds(draft.value):
            return SUPPORTED, None
        return CONTRADICTED, _fails(cause.primary, draft)
    for rule in cause.corroborating:
        if rule.matches(draft.metric):
            # Сопутствующий признак не выполняется — он просто не относится к причине.
            return (SUPPORTED, None) if rule.holds(draft.value) else (UNSUPPORTED, None)
    return UNSUPPORTED, None


def _fails(rule, draft: FactDraft) -> str:
    shown = format_number(draft.value) + (f" {draft.unit}" if draft.unit else "")
    if rule.strictly_positive:
        return f"прирост {draft.metric} за окно {draft.window} равен нулю, а не положителен"
    return f"{draft.metric} за окно {draft.window} — {shown}, ниже порога {format_number(rule.threshold)}"


def _event_verdict(rule: EventRule, draft: FactDraft, reference: datetime) -> tuple[str, str | None]:
    if draft.status not in FAILED_STATUSES:
        return CONTRADICTED, f"событие {draft.kind} завершилось со статусом «{draft.status}», а не сбоем"
    if draft.finished_at is None:
        return CONTRADICTED, f"на момент T событие {draft.kind} ещё не завершено"
    fresh = FRESH_CANCELED if draft.status == "canceled" else FRESH_FAILED
    if reference - draft.finished_at > fresh:
        limit = fresh // timedelta(minutes=1)
        return CONTRADICTED, (f"событие завершено за {minutes_before(draft.finished_at, reference)} минут до T"
                              f" — раньше {limit} минут, к сбою не относится")
    if rule.keywords and not any(word in (draft.detail or "").casefold() for word in rule.keywords):
        return CONTRADICTED, "в описании события нет признака этой причины"
    return SUPPORTED, None


def limit_word(value: float) -> str:
    """Близость к лимиту, достижение и превышение — разные утверждения."""
    if value > 100:
        return "превышает лимит"
    if value >= 100:
        return "достигает лимита"
    if value >= 95:
        return "почти достигает лимита"
    return "близка к лимиту"


def _windows(drafts: list[FactDraft]) -> list[FactDraft]:
    return sorted(drafts, key=lambda d: (d.window or ""))


def _value(draft: FactDraft) -> str:
    return format_number(draft.value) + (f" {draft.unit}" if draft.unit else "")


def _oom(draft: FactDraft) -> str:
    kind = "оценка прироста ≈" + format_number(draft.value) if draft.estimate else format_number(draft.value)
    return f"за {draft.window[:-1]} минут до T — {kind}"


def phrase(cause: Cause, supporting: list[FactDraft], reference: datetime) -> str:
    """Краткая фраза из проверенных значений; никаких утверждений сверх фактов."""
    if cause.event is not None:
        return _event_phrase(cause, supporting[0], reference)
    assert cause.primary is not None
    metric = cause.primary.metric
    own = [d for d in supporting if cause.primary.matches(d.metric)]
    extra = [d for d in supporting if not cause.primary.matches(d.metric)]
    subject = _SUBJECT.get(metric, metric)
    windows = _windows(own)
    if metric in ("memory_limit_used_pct", "disk_limit_used_pct"):
        text = f"{subject} {limit_word(windows[0].value)}: пик {_value(windows[0])} за {windows[0].window[:-1]} минут до T"
        if len(windows) > 1:
            text += f", за {windows[1].window[:-1]} минут — {_value(windows[1])}"
        text += "."
    elif metric == "cpu_pct":
        text = f"{subject} {limit_word(windows[0].value)}: в среднем {_value(windows[0])} за {windows[0].window[:-1]} минут до T."
    elif metric == "oom_kills":
        text = "; ".join(f"За {d.window[:-1]} минут до T зафиксированы завершения payment по OOM — {_oom_value(d)}" for d in windows) + "."
    else:
        text = f"{subject} достигает {_value(windows[0])} за {windows[0].window[:-1]} минут до T"
        if len(windows) > 1:
            text += f" против {_value(windows[1])} за {windows[1].window[:-1]} минут"
        text += "."
    if extra:
        text += " " + "Завершения по OOM: " + ", ".join(_oom(d) for d in _windows(extra)) + "."
    return text


def _oom_value(draft: FactDraft) -> str:
    return "оценка прироста ≈" + format_number(draft.value) if draft.estimate else format_number(draft.value)


def _event_phrase(cause: Cause, draft: FactDraft, reference: datetime) -> str:
    assert draft.finished_at is not None
    minutes = minutes_before(draft.finished_at, reference)
    when = "в момент T" if minutes == 0 else f"за {minutes} минут до T"
    detail = draft.detail or ""
    if cause.code == "runner_failure":
        return f"Сборка не выполнена из-за runner ({when}): {detail}."
    if cause.code == "ci_config_error":
        return f"Ошибка в .gitlab-ci.yml ({when}): {detail}."
    if cause.code == "deploy_config_error":
        return f"Deploy упал из-за значения настройки ({when}): {detail}."
    return f"Упавший {draft.kind}, завершённый {when}: {detail}."
