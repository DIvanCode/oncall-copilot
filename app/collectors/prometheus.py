"""Настоящий клиент Prometheus: мгновенные запросы на момент T за 15 и 60 минут."""
from __future__ import annotations

import asyncio
import math
from datetime import datetime

from ..config import Settings
from ..net import SourceHttpError, describe_http_error, make_client
from .types import STATUS_ERROR, STATUS_OK, WINDOWS, MetricObservation, SourceResult

# Каждая метрика — один запрос. Делители с нулевым трафиком не дают ряда: числа не выдумываем.
QUERIES: dict[str, str] = {
    "http_5xx_pct": (
        '100 * sum(rate(http_requests_total{job="%(job)s",code=~"5.."}[%(w)s]))'
        ' / sum(rate(http_requests_total{job="%(job)s"}[%(w)s]))'
    ),
    "p95_ms": (
        'histogram_quantile(0.95, sum(rate(http_request_duration_seconds_bucket{job="%(job)s"}[%(w)s])) by (le)) * 1000'
    ),
    "bank_api_timeout_pct": (
        '100 * sum(rate(payment_bank_api_requests_total{job="%(job)s",status="timeout"}[%(w)s]))'
        ' / sum(rate(payment_bank_api_requests_total{job="%(job)s"}[%(w)s]))'
    ),
    "oom_kills": 'sum(increase(payment_oom_kills_total{job="%(job)s"}[%(w)s]))',
    "cpu_pct": 'avg(avg_over_time(payment_cpu_utilization_percent{job="%(job)s"}[%(w)s]))',
    "memory_limit_used_pct": (
        '100 * max(max_over_time(payment_memory_working_set_bytes{job="%(job)s"}[%(w)s]))'
        ' / max(payment_memory_limit_bytes{job="%(job)s"})'
    ),
    "disk_limit_used_pct": (
        '100 * max(max_over_time(payment_disk_used_bytes{job="%(job)s"}[%(w)s]))'
        ' / max(payment_disk_limit_bytes{job="%(job)s"})'
    ),
}

# Сырые образцы счётчика запросов: по ним честно считаем, какую часть окна покрывают наблюдения.
COVERAGE_QUERY = 'http_requests_total{job="%(job)s"}[%(w)s]'


async def prometheus_live(settings: Settings, reference: datetime) -> SourceResult:
    """Параллельные запросы к API на момент T; при тайм-ауте 5 с источник целиком укладывается в 5 с."""
    result = SourceResult("prometheus", STATUS_OK, "live")
    moment = reference.timestamp()
    job = settings.prometheus_job.replace("\\", "\\\\").replace('"', '\\"')
    timeout = settings.source_timeout_s

    async with make_client("prometheus", base_url=settings.prometheus_url.rstrip("/"), timeout=timeout) as client:
        tasks = []
        labels = []
        for window, seconds in WINDOWS:
            context = {"job": job, "w": window}
            for key, template in QUERIES.items():
                tasks.append(_scalar(client, template % context, moment))
                labels.append((key, window))
            tasks.append(_covered_seconds(client, COVERAGE_QUERY % context, moment, seconds))
            labels.append((None, window))
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    failures = 0
    for (key, window), outcome in zip(labels, outcomes):
        if isinstance(outcome, Exception):
            failures += 1
            reason = describe_http_error(outcome, timeout)
            if key:
                result.notes.append(f"Метрика {key} за {window} не получена: {reason}")
            else:
                result.notes.append(f"Не удалось оценить покрытие окна {window}: {reason}")
            continue
        if key is None:
            result.coverage[window] = outcome
        elif outcome is None:
            result.notes.append(f"Нет данных: {key} за {window}")
        else:
            # Прирост счётчика по PromQL increase — оценка с экстраполяцией, не точное число событий.
            result.metrics.append(MetricObservation(key, window, outcome, estimate=(key == "oom_kills")))

    if failures == len(outcomes):
        result.status = STATUS_ERROR
        first = next(o for o in outcomes if isinstance(o, Exception))
        result.reason = f"{describe_http_error(first, timeout)} ({failures} из {len(outcomes)} запросов)"
    return result


async def _scalar(client, query: str, moment: float) -> float | None:
    """Одно число из вектора; пустой вектор и NaN означают «нет данных»."""
    body = _body(await client.get("/api/v1/query", params={"query": query, "time": f"{moment:.3f}"}))
    series = body.get("result") or []
    if not series:
        return None
    try:
        value = float(series[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    # Четыре знака после запятой: доли процента и миллисекунды точнее не нужны.
    return round(value, 4) if math.isfinite(value) else None


async def _covered_seconds(client, query: str, moment: float, window: int) -> float:
    """Сколько секунд наблюдений есть в окне — от самого раннего образца до T, не длиннее окна."""
    body = _body(await client.get("/api/v1/query", params={"query": query, "time": f"{moment:.3f}"}))
    firsts = []
    for series in body.get("result") or []:
        values = series.get("values") or []
        if values:
            firsts.append(float(values[0][0]))
    return min(float(window), max(0.0, moment - min(firsts))) if firsts else 0.0


def _body(response) -> dict:
    if response.status_code != 200:
        raise SourceHttpError(f"HTTP {response.status_code}")
    body = response.json()
    if not isinstance(body, dict) or body.get("status") != "success" or not isinstance(body.get("data"), dict):
        raise ValueError("data")
    return body["data"]
