"""Настоящий клиент GitLab: pipeline и deploy проекта за [T−60 минут, T], не более пяти событий."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from urllib.parse import quote

from ..config import Settings
from ..db import iso, parse_iso
from ..net import SourceHttpError, describe_http_error, make_client
from .types import (
    EVENT_WINDOW_SECONDS,
    STATUS_ERROR,
    STATUS_OK,
    GitLabEvent,
    SourceResult,
    clean_text,
    redact_secrets,
)

MAX_FAILED_PIPELINES = 5
MAX_FAILED_JOBS = 2
TRACE_CHARS = 200
_ERROR_LINE = re.compile(r"error|fatal|invalid|failed|exception|denied|timeout|not found", re.IGNORECASE)
_FAILED = ("failed", "canceled")
# Событие создано до T, но завершилось позже: для инцидента, начавшегося в T, его итог неизвестен.
IN_PROGRESS = "в процессе на момент T"


def _clean(raw: object, limit: int = 80) -> str:
    """Текст из источника: одной строкой, без управляющих символов и без секретов."""
    return redact_secrets(clean_text(raw, limit))


async def gitlab_live(settings: Settings, reference: datetime) -> SourceResult:
    if not settings.gitlab_url:
        return SourceResult("gitlab", STATUS_ERROR, "live", reason="не задан адрес GitLab (GITLAB_URL)")
    if not settings.gitlab_token_value:
        return SourceResult("gitlab", STATUS_ERROR, "live", reason="не задан read-only токен (GITLAB_TOKEN)")

    result = SourceResult("gitlab", STATUS_OK, "live")
    timeout = settings.source_timeout_s
    since = reference - timedelta(seconds=EVENT_WINDOW_SECONDS)
    root = f"/api/v4/projects/{quote(settings.gitlab_project, safe='')}"
    params = {"updated_after": iso(since), "order_by": "updated_at", "sort": "desc", "per_page": 100}
    headers = {"PRIVATE-TOKEN": settings.gitlab_token_value, "Accept": "application/json"}

    async with make_client("gitlab", base_url=settings.gitlab_url.rstrip("/"), timeout=timeout, headers=headers) as client:
        pipelines, deployments = await asyncio.gather(
            _get_json(client, f"{root}/pipelines", params),
            _get_json(client, f"{root}/deployments", params),
            return_exceptions=True,
        )
        if isinstance(pipelines, Exception) and isinstance(deployments, Exception):
            return SourceResult("gitlab", STATUS_ERROR, "live", reason=describe_http_error(pipelines, timeout))

        # Сбой одного из списков не теряет второй.
        if isinstance(pipelines, Exception):
            result.notes.append(f"Не получены pipeline: {describe_http_error(pipelines, timeout)}")
            pipelines = []
        if isinstance(deployments, Exception):
            result.notes.append(f"Не получены deploy: {describe_http_error(deployments, timeout)}")
            deployments = []

        in_window = _spans(pipelines, since, reference)
        # Задания и логи запрашиваются только у завершившихся до T упавших pipeline: сведения
        # о завершении после startsAt не должны попадать в анализ более раннего инцидента.
        failed = [(p, c, f) for p, c, f in in_window if f is not None and p.get("status") in _FAILED][
            :MAX_FAILED_PIPELINES
        ]
        jobs_lists = await asyncio.gather(
            *(_get_json(client, f"{root}/pipelines/{p['id']}/jobs", {"per_page": 100}) for p, _, _ in failed),
            return_exceptions=True,
        )

        jobs_by_pipeline = {}
        for (pipeline, _, _), jobs in zip(failed, jobs_lists):
            if isinstance(jobs, Exception):
                result.notes.append(f"Задания pipeline #{pipeline['id']} не получены: {describe_http_error(jobs, timeout)}")
            else:
                # Достаточно того, что pipeline завершился до T: итоги его заданий известны в этот момент.
                jobs_by_pipeline[pipeline["id"]] = [j for j in jobs if isinstance(j, dict)]

        failed_jobs = [
            (pipeline["id"], job)
            for pipeline, _, _ in failed
            for job in jobs_by_pipeline.get(pipeline["id"], [])
            if job.get("status") in _FAILED
        ][: MAX_FAILED_PIPELINES * MAX_FAILED_JOBS]
        traces = await asyncio.gather(
            *(_get_text(client, f"{root}/jobs/{job['id']}/trace") for _, job in failed_jobs),
            return_exceptions=True,
        )
        traces_by_job = {}
        for (_, job), trace in zip(failed_jobs, traces):
            if isinstance(trace, Exception):
                result.notes.append(f"Лог задания {job['id']} не получен: {describe_http_error(trace, timeout)}")
            else:
                traces_by_job[job["id"]] = trace

    for pipeline, created, finished in in_window:
        result.events.append(
            GitLabEvent(
                kind="pipeline",
                status=str(pipeline.get("status") or "") if finished else IN_PROGRESS,
                at=finished or created,
                detail=_pipeline_text(pipeline, jobs_by_pipeline.get(pipeline["id"], []), traces_by_job, finished),
                ref=pipeline.get("web_url"),
                created_at=created,
                finished_at=finished,
            )
        )
    for deployment, created, finished in _spans(deployments, since, reference):
        result.events.append(_deployment_event(deployment, created, finished))
    return result


def _spans(items: list, since: datetime, reference: datetime) -> list[tuple[dict, datetime, datetime | None]]:
    """События часа с моментами создания и завершения.

    Событие входит, если в [T−60 минут, T] попало хотя бы время создания: сборка, начатая раньше,
    но завершившаяся незадолго до T, относится к инциденту.
    """
    spans = []
    for item in items:
        created = parse_iso(item.get("created_at")) if isinstance(item, dict) else None
        if created is None:
            continue
        finished = _finished_at(item, reference)
        moment = finished or created
        if since <= moment <= reference or since <= created <= reference:
            spans.append((item, created, finished))
    return spans


def _finished_at(item: dict, reference: datetime) -> datetime | None:
    """Время завершения, если событие успело завершиться до T; иначе None.

    При обоих полях ориентируемся на finished_at: updated_at меняется и без завершения.
    """
    finished = parse_iso(item.get("finished_at") or item.get("updated_at"))
    return finished if finished is not None and finished <= reference else None


def _pipeline_text(pipeline: dict, jobs: list[dict], traces: dict, finished: datetime | None) -> str:
    ref = _clean(pipeline.get("ref")) or "без ветки"
    status = (_clean(pipeline.get("status")) or "статус неизвестен") if finished else IN_PROGRESS
    parts = [f"pipeline #{pipeline.get('id')} ({ref}): {status}"]
    # Ошибки .gitlab-ci.yml показываем только у завершённого события: для незавершённого неизвестно,
    # были ли они доступны на момент T.
    if finished and pipeline.get("yaml_errors"):
        parts.append(f"ошибка .gitlab-ci.yml: {_clean(pipeline['yaml_errors'], TRACE_CHARS)}")
    for job in [j for j in jobs if j.get("status") in _FAILED][:MAX_FAILED_JOBS]:
        part = f"задание {_clean(job.get('name')) or job.get('id')}: {_clean(job.get('status'))}"
        if job.get("failure_reason"):
            part += f", {_clean(job['failure_reason'])}"
        lines = _error_lines(traces.get(job["id"]))
        if lines:
            part += "; лог: " + " / ".join(lines)
        parts.append(part)
    return "; ".join(parts)


def _deployment_event(deployment: dict, created: datetime, finished: datetime | None) -> GitLabEvent:
    environment = deployment.get("environment") or {}
    deployable = deployment.get("deployable") or {}
    name = _clean(environment.get("name")) or "неизвестно"
    if not finished:
        return GitLabEvent(kind="deploy", status=IN_PROGRESS, at=created, created_at=created,
                           detail=f"deploy в окружение {name}: {IN_PROGRESS}")
    status = _clean(deployment.get("status")) or "статус неизвестен"
    text = f"deploy в окружение {name}: {status}"
    if deployable:
        text += f" (задание {_clean(deployable.get('name')) or deployable.get('id')}"
        if deployable.get("failure_reason"):
            text += f", {_clean(deployable['failure_reason'])}"
        text += ")"
    return GitLabEvent(kind="deploy", status=status, at=finished, created_at=created, finished_at=finished, detail=text)


def _error_lines(trace: str | None) -> list[str]:
    """Последние строки лога, похожие на ошибку: по ним видна причина сбоя задания. Секреты маскируются."""
    matches = [_clean(line, TRACE_CHARS) for line in (trace or "").splitlines()[-60:] if _ERROR_LINE.search(line)]
    return matches[-2:]


async def _get_json(client, path: str, params: dict | None = None) -> list:
    response = await client.get(path, params=params)
    if response.status_code in (401, 403):
        raise SourceHttpError(f"доступ запрещён (HTTP {response.status_code}): проверьте read-only токен и его права")
    if response.status_code == 404:
        raise SourceHttpError("проект или ресурс не найден (HTTP 404)")
    if response.status_code >= 400:
        raise SourceHttpError(f"HTTP {response.status_code}")
    body = response.json()
    if not isinstance(body, list):
        raise ValueError("data")
    return body


async def _get_text(client, path: str) -> str:
    response = await client.get(path)
    if response.status_code >= 400:
        raise SourceHttpError(f"HTTP {response.status_code}")
    return response.text
