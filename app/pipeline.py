"""Обработка одного анализа: сбор фактов → сохранение → одно обращение к модели → проверка → публикация."""
from __future__ import annotations

import logging
from typing import Iterable

from sqlalchemy import delete, select, update

from .collectors import collect_all
from .config import (
    STATUS_COLLECTING,
    STATUS_ERROR,
    STATUS_GENERATING,
    STATUS_INSUFFICIENT,
    STATUS_READY,
    TERMINAL_STATUSES,
)
from .context import AppContext
from .db import from_db, to_db, utcnow
from .facts import FactDraft, build_fact_drafts, source_notes
from .llm import prompt as model_prompt
from .llm.grounding import SUPPORTED, Grounding, check as check_grounding
from .llm.ollama import ModelError, chat
from .llm.validate import Outcome, evaluate
from .models import Analysis, Fact, Hypothesis, SourceStatus

log = logging.getLogger(__name__)


async def process_analysis(ctx: AppContext, analysis_id: int) -> None:
    """Обрабатывает только запись в состоянии COLLECTING, захваченную этим обработчиком."""
    async with ctx.sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        if analysis is None or analysis.status != STATUS_COLLECTING:
            return
        alert = analysis.alert
        alertname, service, starts_at = alert.alertname, alert.service, from_db(alert.starts_at)
        reference = from_db(analysis.reference_at)

    # 1. Источники опрашиваются параллельно с общей точкой отсчёта T.
    results = await collect_all(ctx, reference)
    drafts = build_fact_drafts(results, reference)
    for index, draft in enumerate(drafts, start=1):
        draft.key = f"F{index}"

    # 2. Факты и статусы источников сохраняются до обращения к модели.
    async with ctx.sessions() as session, session.begin():
        await session.execute(delete(Fact).where(Fact.analysis_id == analysis_id))
        await session.execute(delete(SourceStatus).where(SourceStatus.analysis_id == analysis_id))
        session.add_all(_fact_rows(analysis_id, drafts))
        session.add_all(
            SourceStatus(
                analysis_id=analysis_id,
                source=result.source,
                status=result.status,
                mode=result.mode,
                reason=result.reason,
                notes=source_notes(result),
            )
            for result in results
        )
        await session.execute(
            update(Analysis).where(Analysis.id == analysis_id).values(status=STATUS_GENERATING)
        )

    # 3. Без единого факта модель не вызывается: обоснованная гипотеза невозможна (R-07).
    if not drafts:
        unavailable = [f"{result.title}: {result.reason}" for result in results if result.status != "ok"]
        outcome = Outcome(
            STATUS_INSUFFICIENT,
            explanation="Не собрано ни одного факта: обоснованная гипотеза невозможна.",
            missing="Нет ни одного наблюдения от источников"
            + (": " + "; ".join(unavailable) if unavailable else ""),
            next_step="Проверить доступность источников и их настройки, затем дождаться нового срабатывания алерта.",
        )
        await publish(ctx, analysis_id, outcome, raw=None, version=None, params=None)
        return

    # 4. Ровно один вызов модели. Ответ не исправляется повторным запросом.
    messages = model_prompt.build_messages(alertname, service, starts_at, results, drafts)
    raw, version, params, error = None, None, None, None
    try:
        reply = await chat(ctx.settings, messages)
        raw, version, params = reply.text, reply.version, reply.params
    except ModelError as exc:
        error = str(exc)

    outcome = evaluate(raw, {draft.key for draft in drafts}, error)
    model_answer: dict | None = None
    grounding: Grounding | None = None
    if outcome.status == STATUS_READY:
        # Исходный ответ модели сохраняется как есть; оценка точности идёт по его классу.
        model_answer = {
            "class": outcome.hypothesis_class,
            "cause": outcome.cause,
            "text": outcome.text,
            "fact_ids": outcome.fact_ids,
        }
        # Обоснование проверяется по фактам этого анализа, без повторного обращения к модели.
        grounding = check_grounding(outcome.cause, outcome.fact_ids, {draft.key: draft for draft in drafts}, reference)
        if grounding.status == SUPPORTED:
            # Публикуется класс модели и текст, собранный из фактов, прошедших проверку.
            outcome = Outcome(STATUS_READY, outcome.hypothesis_class, grounding.text, grounding.supports, outcome.cause)
        else:
            outcome = Outcome(
                STATUS_ERROR,
                explanation="Объяснение модели не подтверждается фактами: " + grounding.summary(),
            )
    await publish(
        ctx, analysis_id, outcome, raw=raw, version=version, params=params,
        model_answer=model_answer, grounding=grounding,
    )


def _fact_rows(analysis_id: int, drafts: Iterable[FactDraft]) -> list[Fact]:
    return [
        Fact(
            analysis_id=analysis_id,
            key=draft.key,
            source=draft.source,
            interval_start=to_db(draft.interval_start) if draft.interval_start else None,
            interval_end=to_db(draft.interval_end) if draft.interval_end else None,
            observed_at=to_db(draft.observed_at) if draft.observed_at else None,
            time_label=draft.time_label,
            metric=draft.metric,
            value=draft.value,
            unit=draft.unit,
            text=draft.text,
            ref=draft.ref,
            kind=draft.kind,
            status=draft.status,
            detail=draft.detail,
            event_created_at=to_db(draft.created_at) if draft.created_at else None,
            event_finished_at=to_db(draft.finished_at) if draft.finished_at else None,
            estimate=draft.estimate,
        )
        for draft in drafts
    ]


async def publish(
    ctx: AppContext,
    analysis_id: int,
    outcome: Outcome,
    *,
    raw: str | None,
    version: str | None,
    params: dict | None,
    model_answer: dict | None = None,
    grounding: Grounding | None = None,
) -> None:
    """Публикует итог: статус, пояснение, при READY — гипотезу со ссылками на факты этого анализа.

    Исходный ответ модели и результат проверки обоснования сохраняются рядом, отдельно от гипотезы.
    """
    now = utcnow()
    async with ctx.sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        if analysis is None or analysis.status in TERMINAL_STATUSES:
            return
        analysis.status = outcome.status
        analysis.published_at = to_db(now)
        analysis.raw_response = raw
        analysis.model_version = version
        analysis.model_params = params
        analysis.explanation = outcome.explanation
        analysis.missing = outcome.missing
        analysis.next_step = outcome.next_step
        analysis.locked_by = None
        analysis.locked_at = None
        if model_answer is not None:
            analysis.model_class = model_answer["class"]
            analysis.model_cause = model_answer["cause"]
            analysis.model_text = model_answer["text"]
            analysis.model_fact_ids = model_answer["fact_ids"]
        analysis.grounding = grounding.as_dict() if grounding is not None else None

        if outcome.status == STATUS_READY:
            facts = (await session.execute(select(Fact).where(Fact.analysis_id == analysis_id))).scalars().all()
            by_key = {fact.key: fact for fact in facts}
            session.add(
                Hypothesis(
                    analysis_id=analysis_id,
                    hypothesis_class=outcome.hypothesis_class,
                    text=outcome.text,
                    cause=outcome.cause,
                    text_source="facts",
                    facts=[by_key[key] for key in outcome.fact_ids],
                )
            )

    elapsed_ms = round((now - from_db(analysis.received_at)).total_seconds() * 1000)
    log.info("анализ %d: %s за %d мс (модель: %s)", analysis_id, outcome.status, elapsed_ms, version or "нет")


async def fail_analysis(ctx: AppContext, analysis_id: int, explanation: str) -> None:
    """Явная ошибка с сохранёнными фактами — при сбое обработки или остановке сервиса."""
    async with ctx.sessions() as session, session.begin():
        result = await session.execute(
            update(Analysis)
            .where(Analysis.id == analysis_id, Analysis.status.not_in(TERMINAL_STATUSES))
            .values(
                status=STATUS_ERROR,
                published_at=to_db(utcnow()),
                explanation=explanation,
                locked_by=None,
                locked_at=None,
            )
        )
        if result.rowcount:
            log.warning("анализ %d завершён ошибкой: %s", analysis_id, explanation)
