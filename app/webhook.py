"""Приём уведомлений Alertmanager и регистрация срабатываний без дублей (FR-01, R-01)."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .config import SUPPORTED_ALERTNAMES, SUPPORTED_SERVICES, STATUS_RECEIVED, Settings
from .db import parse_iso, to_db, utcnow
from .models import Alert, Analysis

log = logging.getLogger(__name__)


class WebhookFormatError(ValueError):
    """Тело уведомления не разобрать как объект с массивом alerts."""


@dataclass(slots=True)
class Firing:
    alertname: str
    service: str
    fingerprint: str
    starts_at: datetime
    labels: dict


def fingerprint_from_labels(labels: dict) -> str:
    """Стабильный идентификатор, если Alertmanager не прислал fingerprint."""
    canonical = json.dumps(labels, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def classify(payload: object) -> tuple[list[Firing], list[dict]]:
    """Каждый элемент alerts разбирается отдельно. Неподходящие возвращаются с причиной пропуска."""
    if not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list):
        raise WebhookFormatError("ожидается объект с массивом alerts")
    payload_status = payload.get("status")
    firings: list[Firing] = []
    skipped: list[dict] = []
    for index, item in enumerate(payload["alerts"]):
        try:
            firing, reason, name = classify_item(payload_status, item)
        except Exception as exc:  # ошибка одного элемента не мешает соседним
            firing, reason, name = None, f"ошибка разбора ({type(exc).__name__})", None
        if firing is not None:
            firings.append(firing)
        else:
            skipped.append({"index": index, "alertname": name, "reason": reason})
    return firings, skipped


def classify_item(payload_status: object, item: object) -> tuple[Firing | None, str | None, str | None]:
    labels = item.get("labels") if isinstance(item, dict) else None
    if not isinstance(labels, dict):
        return None, "нет labels", None
    name = str(labels.get("alertname", ""))
    service = str(labels.get("service", ""))
    status = item.get("status") or payload_status
    if status != "firing":
        return None, f"статус «{status}», анализируются только firing", name
    if service not in SUPPORTED_SERVICES:
        return None, f"чужой сервис «{service}»", name
    if name not in SUPPORTED_ALERTNAMES:
        return None, f"неподдерживаемый тип «{name}»", name
    starts_at = parse_iso(item.get("startsAt"))
    if starts_at is None:
        return None, "нет корректного startsAt", name
    fingerprint = item.get("fingerprint")
    return (
        Firing(name, service, str(fingerprint) if fingerprint else fingerprint_from_labels(labels), starts_at, labels),
        None,
        name,
    )


def _insert_alert(session: AsyncSession, values: dict):
    """Атомарная вставка с обработкой конфликта по уникальному ключу срабатывания."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        stmt = postgresql_insert(Alert)
    elif dialect == "sqlite":
        stmt = sqlite_insert(Alert)
    else:
        stmt = insert(Alert)
    return (
        stmt.values(**values)
        .on_conflict_do_nothing(index_elements=["service", "alertname", "fingerprint", "starts_at"])
        .returning(Alert.id)
    )


@dataclass(slots=True)
class RegistrationResult:
    """Итог обработки уведомления: сохранённые, штатно пропущенные и не сохранившиеся из-за сбоя."""

    items: list[dict]
    skipped: list[dict]
    failed: list[dict]

    @property
    def incomplete(self) -> bool:
        """Хотя бы один подходящий алерт не сохранён: отправитель должен повторить доставку."""
        return bool(self.failed)

    def as_dict(self) -> dict:
        return {"items": self.items, "skipped": self.skipped, "failed": self.failed}


async def register(payload: object, sessions: async_sessionmaker, settings: Settings) -> RegistrationResult:
    """Регистрирует подходящие срабатывания. Вход и задача сохраняются одной транзакцией.

    Сбой сохранения одного элемента не мешает остальным; такие элементы попадают в failed,
    и webhook отвечает 503, чтобы Alertmanager доставил уведомление повторно. При повторе
    уже сохранённые алерты возвращают прежний ID и повторно не анализируются.
    """
    firings, skipped = classify(payload)
    items: list[dict] = []
    failed: list[dict] = []
    for index, firing in enumerate(firings):
        try:
            items.append(await register_one(firing, sessions, settings))
        except Exception as exc:
            log.exception("не удалось зарегистрировать срабатывание %s", firing.alertname)
            failed.append(
                {"index": index, "alertname": firing.alertname, "reason": f"ошибка сохранения ({type(exc).__name__})"}
            )
    return RegistrationResult(items, skipped, failed)


async def register_one(firing: Firing, sessions: async_sessionmaker, settings: Settings) -> dict:
    now = utcnow()
    async with sessions() as session, session.begin():
        alert_id = (
            await session.execute(
                _insert_alert(
                    session,
                    {
                        "alertname": firing.alertname,
                        "service": firing.service,
                        "fingerprint": firing.fingerprint,
                        "starts_at": to_db(firing.starts_at),
                        "received_at": to_db(now),
                        "labels": firing.labels,
                        "repeat_count": 0,
                    },
                )
            )
        ).scalar_one_or_none()

        if alert_id is not None:
            # Единая точка отсчёта окон данных T — время начала срабатывания (analysis.md §9).
            # Время приёма хранится отдельно: по нему считается длительность обработки.
            analysis = Analysis(
                alert_id=alert_id,
                status=STATUS_RECEIVED,
                reference_at=to_db(firing.starts_at),
                received_at=to_db(now),
            )
            session.add(analysis)
            await session.flush()
            return {"id": analysis.id, "created": True, "status": analysis.status, "url": f"/alerts/{analysis.id}"}

        # Повтор: возвращаем прежнюю карточку, новый анализ не запускаем.
        key = {
            "service": firing.service,
            "alertname": firing.alertname,
            "fingerprint": firing.fingerprint,
            "starts_at": to_db(firing.starts_at),
        }
        existing_alert_id = (await session.execute(select(Alert.id).filter_by(**key))).scalar_one()
        existing = (
            await session.execute(select(Analysis.id).where(Analysis.alert_id == existing_alert_id))
        ).scalar_one()
        await session.execute(
            update(Alert).where(Alert.id == existing_alert_id).values(repeat_count=Alert.repeat_count + 1)
        )
        return {"id": existing, "created": False, "status": "duplicate", "url": f"/alerts/{existing}"}

