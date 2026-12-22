"""Контекст приложения: настройки, движок базы и обработчик."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from .config import Settings

if TYPE_CHECKING:
    from .worker import Worker


@dataclass(slots=True)
class AppContext:
    settings: Settings
    engine: AsyncEngine
    sessions: async_sessionmaker
    worker: "Worker | None" = None
