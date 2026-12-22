"""Обработчик: забирает ожидающие записи из базы и обрабатывает их без участия человека.

Один процесс, один обработчик. Захват записи атомарный (FOR UPDATE SKIP LOCKED в PostgreSQL),
поэтому одна запись не обрабатывается дважды даже при нескольких процессах.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid

from sqlalchemy import select, update

from .config import STATUS_COLLECTING, STATUS_ERROR, STATUS_GENERATING, STATUS_RECEIVED
from .context import AppContext
from .db import to_db, utcnow
from .llm.ollama import warmup
from .models import Analysis
from .pipeline import fail_analysis, process_analysis

log = logging.getLogger(__name__)

INTERRUPTED_ON_RESTART = "Анализ прерван перезапуском сервиса во время обращения к модели. Собранные факты сохранены."
INTERRUPTED_ON_STOP = "Обработка прервана остановкой сервиса во время обращения к модели. Собранные факты сохранены."


class Worker:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.model_info: dict = {}
        self.processed = 0
        self._running: set[asyncio.Task] = set()
        self._stopping = asyncio.Event()
        self._ready = asyncio.Event()
        self._loop_task: asyncio.Task | None = None

    async def start(self) -> None:
        recovered = await settle(self.ctx.sessions, INTERRUPTED_ON_RESTART)
        log.info("обработчик %s: восстановлено после перезапуска %s", self.worker_id, recovered)
        if not self.ctx.settings.worker_enabled:
            log.info("обработчик отключён настройкой WORKER_ENABLED=false")
            self._ready.set()
            return
        # Пока модель загружается, записи ждут в очереди: иначе первый алерт упрётся в тайм-аут.
        if self.ctx.settings.model_warmup:
            self.model_info = await warmup(self.ctx.settings)
            log.info("модель: %s", self.model_info)
        self._ready.set()
        self._loop_task = asyncio.create_task(self._loop(), name="oncall-worker")

    async def stop(self) -> None:
        self._stopping.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
        running = list(self._running)
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        # Незавершённые записи не остаются висеть до следующего старта.
        await settle(self.ctx.sessions, INTERRUPTED_ON_STOP)

    @property
    def running(self) -> int:
        return len(self._running)

    @property
    def ready(self) -> bool:
        """Модель подготовлена (или не требуется), обработчик берёт записи."""
        return self._ready.is_set()

    async def _loop(self) -> None:
        settings = self.ctx.settings
        while not self._stopping.is_set():
            try:
                while len(self._running) < settings.worker_concurrency and not self._stopping.is_set():
                    claimed = await claim_next(self.ctx.sessions, self.worker_id)
                    if claimed is None:
                        break
                    task = asyncio.create_task(self._run(claimed))
                    self._running.add(task)
                    task.add_done_callback(self._running.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("обработчик: не удалось захватить запись")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=settings.worker_poll_s)
            except TimeoutError:
                pass

    async def _run(self, analysis_id: int) -> None:
        try:
            await process_analysis(self.ctx, analysis_id)
            self.processed += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("анализ %d: внутренняя ошибка обработки", analysis_id)
            await fail_analysis(
                self.ctx, analysis_id, "Внутренняя ошибка анализа. Собранные факты сохранены."
            )


async def settle(sessions, explanation: str) -> dict[str, int]:
    """Незавершённые записи: недособранные возвращаются в очередь, прерванные на модели — явная ошибка."""
    async with sessions() as session, session.begin():
        requeued = (
            await session.execute(
                update(Analysis)
                .where(Analysis.status == STATUS_COLLECTING)
                .values(status=STATUS_RECEIVED, locked_by=None, locked_at=None)
            )
        ).rowcount
        failed = (
            await session.execute(
                update(Analysis)
                .where(Analysis.status == STATUS_GENERATING)
                .values(
                    status=STATUS_ERROR,
                    published_at=to_db(utcnow()),
                    explanation=explanation,
                    locked_by=None,
                    locked_at=None,
                )
            )
        ).rowcount
    return {"requeued": requeued, "failed": failed}


async def claim_next(sessions, worker_id: str) -> int | None:
    """Атомарно забирает самую старую ожидающую запись и ставит ей блокировку обработчика."""
    async with sessions() as session, session.begin():
        pending = (
            select(Analysis.id)
            .where(Analysis.status == STATUS_RECEIVED)
            .order_by(Analysis.id)
            .limit(1)
        )
        if session.get_bind().dialect.name == "postgresql":
            pending = pending.with_for_update(skip_locked=True)
        claimed = await session.execute(
            update(Analysis)
            .where(Analysis.id == pending.scalar_subquery())
            .values(status=STATUS_COLLECTING, locked_by=worker_id, locked_at=to_db(utcnow()))
            .returning(Analysis.id)
        )
        return claimed.scalar_one_or_none()
