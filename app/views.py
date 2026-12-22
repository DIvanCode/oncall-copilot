"""Представление анализа для открытого JSON и страницы. Сырой ответ модели сюда не попадает никогда."""
from __future__ import annotations

from .collectors.types import SOURCE_GITLAB, SOURCE_PROMETHEUS, SOURCE_TITLES, WINDOWS
from .config import (
    STATUS_COLLECTING,
    STATUS_ERROR,
    STATUS_GENERATING,
    STATUS_INSUFFICIENT,
    STATUS_READY,
    STATUS_RECEIVED,
    TERMINAL_STATUSES,
)
from .db import from_db, iso, utcnow
from .facts import METRIC_META, format_value, metric_order
from .models import Analysis

STATUS_LABELS = {
    STATUS_RECEIVED: "Получен",
    STATUS_COLLECTING: "Сбор фактов",
    STATUS_GENERATING: "Обращение к модели",
    STATUS_READY: "Гипотеза сформирована",
    STATUS_INSUFFICIENT: "Недостаточно данных",
    STATUS_ERROR: "Ошибка анализа",
}
SOURCE_STATUS_LABELS = {"ok": "Доступен", "error": "Недоступен", "off": "Не подключён"}
MODE_LABELS = {"replay": "replay (пример из dev/)", "live": "live (HTTP)", "off": "выключен"}
DECISION_LABELS = {"confirmed": "Подтверждена", "rejected": "Отклонена"}
STEP_LABELS = ((STATUS_RECEIVED, "Получен"), (STATUS_COLLECTING, "Сбор фактов"), (STATUS_GENERATING, "Обращение к модели"))
WINDOW_TITLES = {"15m": "за 15 минут", "60m": "за 60 минут"}
GROUNDING_LABELS = {"supported": "обоснование подтверждено фактами", "contradicted": "объяснение противоречит фактам",
                    "unsupported": "объяснение не подтверждено фактами"}


def elapsed_ms(analysis: Analysis) -> int:
    """Время от приёма webhook до публикации; для незавершённого анализа — от приёма до текущего момента."""
    end = from_db(analysis.published_at) if analysis.published_at else utcnow()
    return max(0, round((end - from_db(analysis.received_at)).total_seconds() * 1000))


def limitations(sources) -> list[str]:
    items: list[str] = []
    for source in sources:
        title = SOURCE_TITLES.get(source.source, source.source)
        if source.status == "error":
            items.append(f"{title} недоступен: {source.reason}")
        elif source.status == "off":
            items.append(f"{title}: {source.reason}")
        items.extend(f"{title}: {note}" for note in source.notes or [])
    return items


def fact_to_dict(fact) -> dict:
    event = None
    if fact.source == SOURCE_GITLAB and fact.kind:
        event = {
            "kind": fact.kind,
            "status": fact.status,
            "detail": fact.detail,
            "created_at": iso(from_db(fact.event_created_at)) if fact.event_created_at else None,
            "finished_at": iso(from_db(fact.event_finished_at)) if fact.event_finished_at else None,
        }
    return {
        "id": fact.key,
        "source": fact.source,
        "title": SOURCE_TITLES.get(fact.source, fact.source),
        "period": fact.time_label,
        "interval": {
            "from": iso(from_db(fact.interval_start)) if fact.interval_start else None,
            "to": iso(from_db(fact.interval_end)) if fact.interval_end else None,
        },
        "observed_at": iso(from_db(fact.observed_at)) if fact.observed_at else None,
        "metric": fact.metric,
        "value": fact.value,
        "unit": fact.unit,
        "text": fact.text,
        # Оценка (прирост счётчика по PromQL) не выдаётся за точное число.
        "estimate": bool(fact.estimate),
        # Краткое значение для таблицы и списка: «99 %», «3», «1250 мс», «≈ 2,35» для оценки.
        "short": (("≈ " if fact.estimate else "") + format_value(fact.value, fact.unit)) if fact.value is not None else "",
        # Структурированные поля события GitLab (вид, статус, описание); у остальных фактов и старых записей — null.
        "event": event,
        # Ссылкой считается только http(s): произвольную строку источника в href не подставляем.
        "ref": fact.ref if isinstance(fact.ref, str) and fact.ref.startswith(("http://", "https://")) else None,
    }


def analysis_to_dict(analysis: Analysis) -> dict:
    alert = analysis.alert
    hypothesis = analysis.hypothesis
    decision = hypothesis.decision if hypothesis else None
    return {
        "id": analysis.id,
        "status": analysis.status,
        "alert": {
            "alertname": alert.alertname,
            "service": alert.service,
            "starts_at": iso(from_db(alert.starts_at)),
            "labels": {key: value for key, value in (alert.labels or {}).items() if key not in ("alertname", "service")},
            "repeat_count": alert.repeat_count,
        },
        "reference_at": iso(from_db(analysis.reference_at)),
        "received_at": iso(from_db(analysis.received_at)),
        "published_at": iso(from_db(analysis.published_at)) if analysis.published_at else None,
        "elapsed_ms": elapsed_ms(analysis),
        "facts": [fact_to_dict(fact) for fact in analysis.facts],
        "sources": [
            {
                "source": source.source,
                "title": SOURCE_TITLES.get(source.source, source.source),
                "status": source.status,
                "mode": source.mode,
                "reason": source.reason,
                "notes": list(source.notes or []),
            }
            for source in analysis.sources
        ],
        "hypothesis": None
        if hypothesis is None
        else {
            "class": hypothesis.hypothesis_class,
            "text": hypothesis.text,
            "fact_ids": [fact.key for fact in sorted(hypothesis.facts, key=lambda f: f.id)],
            "cause": hypothesis.cause,
            # "facts" — текст собран на сервере из фактов, прошедших проверку обоснования.
            "text_source": hypothesis.text_source,
        },
        # Исходный ответ модели и проверка его обоснования (у карточек до миграции 0003 — null).
        "model_answer": None
        if analysis.model_class is None
        else {
            "class": analysis.model_class,
            "cause": analysis.model_cause,
            "text": analysis.model_text,
            "fact_ids": analysis.model_fact_ids or [],
        },
        "grounding": analysis.grounding,
        "explanation": analysis.explanation,
        "missing": analysis.missing,
        "next_step": analysis.next_step,
        "limitations": limitations(analysis.sources),
        "model": None
        if analysis.model_version is None
        else {"version": analysis.model_version, "params": analysis.model_params or {}},
        "decision": None
        if decision is None
        else {"result": decision.result, "decided_at": iso(from_db(decision.decided_at))},
    }


def _window_of(fact) -> str | None:
    if not fact.interval_start or not fact.interval_end:
        return None
    seconds = (from_db(fact.interval_end) - from_db(fact.interval_start)).total_seconds()
    return next((window for window, length in WINDOWS if seconds == length), None)


def metric_table(facts) -> list[dict]:
    """Сравнительная таблица: строка — метрика, колонки — окна 15 и 60 минут. Суммы по окнам не считаются."""
    cells: dict[str, dict[str, dict]] = {}
    for fact in facts:
        window = _window_of(fact) if fact.source == SOURCE_PROMETHEUS and fact.metric else None
        if window:
            cells.setdefault(fact.metric, {})[window] = fact_to_dict(fact)
    rows = []
    for key in metric_order(cells):
        title, unit = METRIC_META.get(key, (key, ""))
        rows.append({"key": key, "title": title, "unit": unit, "cells": {w: cells[key].get(w) for w, _ in WINDOWS}})
    return rows


def analysis_to_view(analysis: Analysis) -> dict:
    card = analysis_to_dict(analysis)
    terminal = analysis.status in TERMINAL_STATUSES
    step = _step_index(analysis.status)
    facts = card["facts"]
    cited_ids = card["hypothesis"]["fact_ids"] if card["hypothesis"] else []
    by_id = {fact["id"]: fact for fact in facts}
    in_table = {cell["id"] for row in metric_table(analysis.facts) for cell in row["cells"].values() if cell}
    card.update(
        status_label=STATUS_LABELS.get(analysis.status, analysis.status),
        status_kind="busy" if not terminal else {"READY": "ok", "INSUFFICIENT": "warn", "ERROR": "err"}[analysis.status],
        terminal=terminal,
        steps=[
            {"label": label, "state": "done" if index < step else "active" if index == step else "todo"}
            for index, (_, label) in enumerate(STEP_LABELS)
        ],
        source_status_labels=SOURCE_STATUS_LABELS,
        mode_labels=MODE_LABELS,
        decision_label=DECISION_LABELS.get(card["decision"]["result"]) if card["decision"] else None,
        can_decide=analysis.status == STATUS_READY,
        titles=SOURCE_TITLES,
        window_titles=WINDOW_TITLES,
        metric_table=metric_table(analysis.facts),
        events=[fact for fact in facts if fact["source"] == SOURCE_GITLAB],
        other_facts=[fact for fact in facts if fact["id"] not in in_table and fact["source"] != SOURCE_GITLAB],
        # Значения процитированных фактов — рядом с выводом, с переходом к строке таблицы.
        cited=[by_id[fact_id] for fact_id in cited_ids if fact_id in by_id],
        grounding_label=GROUNDING_LABELS.get(card["grounding"]["status"]) if card["grounding"] else None,
    )
    return card


def _step_index(status: str) -> int:
    return {STATUS_RECEIVED: 0, STATUS_COLLECTING: 1}.get(status, 2)
