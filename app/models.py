"""Модель данных (analysis.md §7). Время хранится в UTC без часового пояса."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


# HYPOTHESIS_FACT: ID гипотезы и ID подтверждающего факта из того же анализа.
hypothesis_facts = Table(
    "hypothesis_facts",
    Base.metadata,
    Column("hypothesis_id", ForeignKey("hypotheses.id", ondelete="CASCADE"), nullable=False),
    Column("fact_id", ForeignKey("facts.id", ondelete="CASCADE"), nullable=False, unique=True),
    PrimaryKeyConstraint("hypothesis_id", "fact_id"),
)


class Alert(Base):
    """ALERT: одно срабатывание = одна карточка, даже при одновременных повторах."""

    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("service", "alertname", "fingerprint", "starts_at", name="uq_alert_firing"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alertname: Mapped[str] = mapped_column(String(128))
    service: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))
    starts_at: Mapped[datetime] = mapped_column(DateTime())
    received_at: Mapped[datetime] = mapped_column(DateTime())
    # Атрибуты алерта. В запрос модели не передаются.
    labels: Mapped[dict[str, Any]] = mapped_column(JSON)
    # Сколько раз приходило повторное уведомление о том же срабатывании.
    repeat_count: Mapped[int] = mapped_column(Integer, default=0)

    analysis: Mapped["Analysis | None"] = relationship(back_populates="alert", lazy="selectin")


class Analysis(Base):
    """ANALYSIS: итог, время приёма и публикации, исходный ответ модели и версия."""

    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("alerts.id"), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # Единая точка отсчёта окон данных T, зафиксированная при приёме.
    reference_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime())
    # Захват записи обработчиком.
    locked_by: Mapped[str | None] = mapped_column(String(64))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime())
    # Сырой ответ модели хранится отдельно от опубликованной гипотезы и не показывается на странице.
    raw_response: Mapped[str | None] = mapped_column(Text)
    model_version: Mapped[str | None] = mapped_column(String(128))
    model_params: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Пояснение исхода для INSUFFICIENT и ERROR; для READY не заполняется.
    explanation: Mapped[str | None] = mapped_column(Text)
    missing: Mapped[str | None] = mapped_column(Text)
    next_step: Mapped[str | None] = mapped_column(Text)
    # Ответ модели в том виде, как она его дала (класс, причина, текст, ссылки), — отдельно от
    # публикуемой гипотезы. Для оценки точности используется исходный класс модели.
    model_class: Mapped[str | None] = mapped_column(String(32))
    model_cause: Mapped[str | None] = mapped_column(String(64))
    model_text: Mapped[str | None] = mapped_column(Text)
    model_fact_ids: Mapped[list[str] | None] = mapped_column(JSON)
    # Проверка обоснования: подтвердили ли процитированные факты названную причину.
    grounding: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    alert: Mapped[Alert] = relationship(back_populates="analysis", lazy="selectin")
    facts: Mapped[list["Fact"]] = relationship(order_by="Fact.id", lazy="selectin")
    sources: Mapped[list["SourceStatus"]] = relationship(order_by="SourceStatus.id", lazy="selectin")
    hypothesis: Mapped["Hypothesis | None"] = relationship(back_populates="analysis", lazy="selectin", uselist=False)


class Fact(Base):
    """FACT: наблюдение с источником, временем или интервалом и значением."""

    __tablename__ = "facts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id"), nullable=False)
    # Уникальный внутри анализа идентификатор вида F1, на него ссылается гипотеза.
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    interval_start: Mapped[datetime | None] = mapped_column(DateTime())
    interval_end: Mapped[datetime | None] = mapped_column(DateTime())
    observed_at: Mapped[datetime | None] = mapped_column(DateTime())
    time_label: Mapped[str] = mapped_column(String(32), nullable=False)
    # Название метрики, значение и единицы (для событий GitLab и строк логов могут быть пустыми).
    metric: Mapped[str | None] = mapped_column(String(64))
    value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Идентификатор или ссылка на исходные данные, если источник её дал.
    ref: Mapped[str | None] = mapped_column(String(512))
    # Для событий GitLab — вид, статус и описание отдельными полями (у записей до миграции 0002 пусто).
    kind: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(Text)
    # Время создания и завершения события (миграция 0003); оценка, а не точное число (у прироста счётчика).
    event_created_at: Mapped[datetime | None] = mapped_column(DateTime())
    event_finished_at: Mapped[datetime | None] = mapped_column(DateTime())
    estimate: Mapped[bool | None] = mapped_column(Boolean)


class SourceStatus(Base):
    """SOURCE_STATUS: доступен / недоступен / не подключён, с причиной и режимом."""

    __tablename__ = "source_statuses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    # Ограничения анализа по этому источнику: неполные данные, частичный сбой запросов.
    notes: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)


class Hypothesis(Base):
    """HYPOTHESIS: опубликованная гипотеза — класс и текст. Не более одной на анализ (R-03)."""

    __tablename__ = "hypotheses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(ForeignKey("analyses.id"), unique=True, nullable=False)
    hypothesis_class: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Причина модели и происхождение текста: "facts" — собран из проверенных значений (миграция 0003).
    cause: Mapped[str | None] = mapped_column(String(64))
    text_source: Mapped[str | None] = mapped_column(String(16))

    analysis: Mapped[Analysis] = relationship(back_populates="hypothesis")
    facts: Mapped[list[Fact]] = relationship(secondary=hypothesis_facts, lazy="selectin")
    decision: Mapped["Decision | None"] = relationship(back_populates="hypothesis", lazy="selectin", uselist=False)


class Decision(Base):
    """DECISION: выбор дежурного и время. Автора не храним (В7)."""

    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    hypothesis_id: Mapped[int] = mapped_column(ForeignKey("hypotheses.id"), unique=True, nullable=False)
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    hypothesis: Mapped[Hypothesis] = relationship(back_populates="decision")
