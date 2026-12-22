"""Запуск сервиса: python -m app. Миграции выполняются заранее командой alembic upgrade head."""
from __future__ import annotations

import os

import uvicorn

from .db import prefer_selector_event_loop


def main() -> None:
    prefer_selector_event_loop()
    # По умолчанию сервис доступен только с этой машины. В контейнере задан HOST=0.0.0.0,
    # а наружу порт всё равно публикуется только на 127.0.0.1.
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
