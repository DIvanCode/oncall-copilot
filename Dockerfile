FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# В образ попадает только код сервиса и отладочные примеры dev/. Корень репозитория не монтируется,
# контрольные наборы и эталонные метки сервису недоступны.
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
COPY dev ./dev

RUN useradd --create-home --uid 10001 copilot \
    && chown -R copilot:copilot /app
USER copilot

EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && python -m app"]
