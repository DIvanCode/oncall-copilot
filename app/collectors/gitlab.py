"""Настоящий клиент GitLab: pipeline и deploy проекта за [T−60 минут, T], не более пяти событий."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from urllib.parse import quote

from ..config import Settings
from ..db import iso, parse_iso
from ..net import SourceHttpError, describe_http_error, make_client
from .types import EVENT_WINDOW_SECONDS, STATUS_ERROR, STATUS_OK, GitLabEvent, SourceResult, clean_text

MAX_FAILED_PIPELINES = 5
MAX_FAILED_JOBS = 2
TRACE_CHARS = 200
_ERROR_LINE = re.compile(r"error|fatal|invalid|failed|exception|denied|timeout|not found", re.IGNORECASE)
_FAILED = ("failed", "canceled")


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

        in_window = [p for p in pipelines if isinstance(p, dict) and _in_window(p.get("created_at"), since, reference)]
        failed = [p for p in in_window if p.get("status") in _FAILED][:MAX_FAILED_PIPELINES]
        jobs_lists = await asyncio.gather(
            *(_get_json(client, f"{root}/pipelines/{p['id']}/jobs", {"per_page": 100}) for p in failed),
            return_exceptions=True,
        )

        jobs_by_pipeline = {}
        for pipeline, jobs in zip(failed, jobs_lists):
            if isinstance(jobs, Exception):
                result.notes.append(f"Задания pipeline #{pipeline['id']} не получены: {describe_http_error(jobs, timeout)}")
            else:
                jobs_by_pipeline[pipeline["id"]] = [j for j in jobs if isinstance(j, dict)]

        failed_jobs = [
            (pipeline["id"], job)
            for pipeline in failed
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

    for pipeline in in_window:
        result.events.append(
            GitLabEvent(
                kind="pipeline",
                status=str(pipeline.get("status") or ""),
                at=parse_iso(pipeline["created_at"]),
                detail=_pipeline_text(pipeline, jobs_by_pipeline.get(pipeline["id"], []), traces_by_job),
                ref=pipeline.get("web_url"),
            )
        )
    for deployment in deployments:
        if isinstance(deployment, dict) and _in_window(deployment.get("created_at"), since, reference):
            result.events.append(_deployment_event(deployment))
    return result


def _in_window(raw: object, since: datetime, until: datetime) -> bool:
    moment = parse_iso(raw)
    return moment is not None and since <= moment <= until


def _pipeline_text(pipeline: dict, jobs: list[dict], traces: dict) -> str:
    ref = clean_text(pipeline.get("ref"), 80) or "без ветки"
    parts = [f"pipeline #{pipeline.get('id')} ({ref}): {pipeline.get('status')}"]
    if pipeline.get("yaml_errors"):
        parts.append(f"ошибка .gitlab-ci.yml: {clean_text(pipeline['yaml_errors'], TRACE_CHARS)}")
    for job in [j for j in jobs if j.get("status") in _FAILED][:MAX_FAILED_JOBS]:
        part = f"задание {clean_text(job.get('name'), 80) or job.get('id')}: {job.get('status')}"
        if job.get("failure_reason"):
            part += f", {clean_text(job['failure_reason'], 80)}"
        lines = _error_lines(traces.get(job["id"]))
        if lines:
            part += "; лог: " + " / ".join(lines)
        parts.append(part)
    return "; ".join(parts)


def _deployment_event(deployment: dict) -> GitLabEvent:
    environment = deployment.get("environment") or {}
    deployable = deployment.get("deployable") or {}
    name = clean_text(environment.get("name"), 80) or "неизвестно"
    text = f"deploy в окружение {name}: {deployment.get('status')}"
    if deployable:
        text += f" (задание {clean_text(deployable.get('name'), 80) or deployable.get('id')}"
        if deployable.get("failure_reason"):
            text += f", {clean_text(deployable['failure_reason'], 80)}"
        text += ")"
    return GitLabEvent(
        kind="deploy",
        status=str(deployment.get("status") or ""),
        at=parse_iso(deployment["created_at"]),
        detail=text,
    )


def _error_lines(trace: str | None) -> list[str]:
    """Последние строки лога, похожие на ошибку: по ним видна причина сбоя задания."""
    matches = [clean_text(line, TRACE_CHARS) for line in (trace or "").splitlines()[-60:] if _ERROR_LINE.search(line)]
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
