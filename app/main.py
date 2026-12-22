"""Точка входа FastAPI: webhook Alertmanager, карточка (HTML и JSON), решение дежурного."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import select, text

from .collectors import source_modes
from .collectors.types import SOURCE_TITLES
from .config import STATUS_READY, Settings
from .context import AppContext
from .db import create_db_engine, make_session_factory, parse_iso, to_db, utcnow
from .models import Analysis, Decision
from .views import analysis_to_dict, analysis_to_view
from .webhook import WebhookFormatError, register
from .worker import Worker

log = logging.getLogger(__name__)
BASE_DIR = Path(__file__).parent
REFRESH_SECONDS = 1


class DecisionIn(BaseModel):
    decision: Literal["confirmed", "rejected"]


def format_dt(value: object) -> str:
    moment = parse_iso(value)
    return moment.strftime("%d.%m.%Y %H:%M:%S UTC") if moment else "—"


def create_app(settings: Settings | None = None, schema: str | None = None) -> FastAPI:
    """schema — случайная схема PostgreSQL; используется только тестами."""
    settings = settings or Settings()
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    )
    engine = create_db_engine(settings.database_url, schema)
    ctx = AppContext(settings=settings, engine=engine, sessions=make_session_factory(engine))
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
    templates.env.filters["dt"] = format_dt

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        ctx.worker = Worker(ctx)
        await ctx.worker.start()
        try:
            yield
        finally:
            await ctx.worker.stop()
            await engine.dispose()

    app = FastAPI(title="On-call Copilot", version="0.1.0", lifespan=lifespan)
    app.state.ctx = ctx
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    async def load_analysis(analysis_id: int) -> Analysis:
        async with ctx.sessions() as session:
            analysis = await session.get(Analysis, analysis_id)
            if analysis is None:
                raise HTTPException(status_code=404, detail="Анализ не найден")
            return analysis

    def render(request: Request, name: str, **context) -> HTMLResponse:
        # Текущие режимы источников показывает только главная. Карточка — сохранённые режимы анализа:
        # после смены режима или модели готовая карточка не должна выглядеть иначе.
        context.setdefault("modes", None)
        return templates.TemplateResponse(
            request=request, name=name, context={"modes": None, "titles": SOURCE_TITLES, **context}
        )

    @app.post("/webhooks/alertmanager")
    async def alertmanager_webhook(request: Request) -> dict:
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="Тело уведомления не является JSON")
        try:
            result = await register(payload, ctx.sessions, settings)
        except WebhookFormatError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if result.incomplete:
            # 503: отправитель повторит доставку; сохранённые алерты при повторе вернут прежние ID.
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Часть подходящих алертов не удалось сохранить. Повторите доставку уведомления.",
                    **result.as_dict(),
                },
            )
        return result.as_dict()

    @app.get("/healthz")
    async def healthz() -> dict:
        async with ctx.sessions() as session:
            await session.execute(text("SELECT 1"))
        worker = ctx.worker
        return {
            "status": "ok",
            "db": "ok",
            "sources": source_modes(settings),
            "model": {"url": settings.ollama_url, "model": settings.ollama_model, **(worker.model_info if worker else {})},
            "worker": {
                "enabled": settings.worker_enabled,
                "ready": worker.ready if worker else False,
                "running": worker.running if worker else 0,
                "processed": worker.processed if worker else 0,
            },
        }

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        async with ctx.sessions() as session:
            analyses = (await session.execute(select(Analysis).order_by(Analysis.id.desc()).limit(50))).scalars().all()
        return render(
            request, "index.html", cards=[analysis_to_view(a) for a in analyses], modes=source_modes(settings)
        )

    @app.get("/alerts/{analysis_id}", response_class=HTMLResponse)
    async def alert_page(request: Request, analysis_id: int) -> HTMLResponse:
        card = analysis_to_view(await load_analysis(analysis_id))
        return render(request, "alert.html", card=card, refresh=REFRESH_SECONDS if not card["terminal"] else None)

    @app.get("/api/alerts")
    async def list_alerts() -> list[dict]:
        async with ctx.sessions() as session:
            analyses = (await session.execute(select(Analysis).order_by(Analysis.id.desc()).limit(50))).scalars().all()
        return [
            {"id": a.id, "url": f"/alerts/{a.id}", "status": a.status, "elapsed_ms": card["elapsed_ms"],
             "decision": card["decision"], **card["alert"]}
            for a in analyses
            for card in (analysis_to_dict(a),)
        ]

    @app.get("/api/alerts/{analysis_id}")
    async def get_alert(analysis_id: int) -> dict:
        return analysis_to_dict(await load_analysis(analysis_id))

    @app.post("/api/alerts/{analysis_id}/decision")
    async def decide(analysis_id: int, body: DecisionIn) -> dict:
        """Подтверждение или отклонение гипотезы. Исходный ответ модели и итог анализа не меняются (R-06)."""
        async with ctx.sessions() as session, session.begin():
            analysis = await session.get(Analysis, analysis_id)
            if analysis is None:
                raise HTTPException(status_code=404, detail="Анализ не найден")
            if analysis.status != STATUS_READY or analysis.hypothesis is None:
                raise HTTPException(status_code=409, detail="Решение доступно только для опубликованной гипотезы")
            hypothesis = analysis.hypothesis
            if hypothesis.decision is None:
                session.add(Decision(hypothesis_id=hypothesis.id, result=body.decision, decided_at=to_db(utcnow())))
            else:
                hypothesis.decision.result = body.decision
                hypothesis.decision.decided_at = to_db(utcnow())
        return analysis_to_dict(await load_analysis(analysis_id))

    return app


app = create_app()
