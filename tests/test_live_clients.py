"""Настоящие HTTP-клиенты Prometheus и GitLab против имитации ответов: окна, тайм-ауты, частичный отказ."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import net
from app.collectors import gitlab, prometheus
from app.collectors.types import STATUS_ERROR, STATUS_OK, MetricObservation
from app.facts import METRIC_META, metric_text, window_notes
from app.db import iso
from app.facts import build_fact_drafts, source_notes  # noqa: F401  (source_notes используется ниже)
from conftest import SECRET, make_settings

T = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
MARKERS = {
    "p95_ms": "histogram_quantile",
    "bank_api_timeout_pct": "payment_bank_api_requests_total{status",
    "http_5xx_pct": "http_requests_total{code=~",
    "oom_kills": "payment_oom_kills_total",
    "cpu_pct": "payment_cpu_utilization_percent",
    "memory_limit_used_pct": "payment_memory_working_set_bytes",
    "disk_limit_used_pct": "payment_disk_used_bytes",
}


def classify(query: str) -> str | None:
    if query.startswith("http_requests_total{job=") and query.endswith("]"):
        return None  # запрос покрытия окна
    # Метку сервиса убираем: в одном из тестов она содержит кавычку.
    bare = re.sub(r'\{job="[^}]*",', "{", query)
    return next(key for key, marker in MARKERS.items() if marker in bare)


def vector(params: dict, value: float | None) -> dict:
    result = [] if value is None else [{"metric": {}, "value": [params["time"], str(value)]}]
    return {"status": "success", "data": {"resultType": "vector", "result": result}}


class PrometheusStub:
    def __init__(self, values=None, coverage_seconds=3600.0, fail_for=(), fail_all=False) -> None:
        self.values = values if values is not None else {("http_5xx_pct", "15m"): 13.0, ("http_5xx_pct", "60m"): 4.0}
        self.coverage_seconds = coverage_seconds
        self.fail_for = set(fail_for)
        self.fail_all = fail_all
        self.queries: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.queries.append(params)
        key = classify(params["query"])
        if self.fail_all or key in self.fail_for:
            raise httpx.ReadTimeout("timed out", request=request)
        moment = float(params["time"])
        if key is None:
            first = moment - min(self.coverage_seconds, 900.0 if "[15m]" in params["query"] else 3600.0)
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": [{"metric": {}, "values": [[first, "1"], [moment, "2"]]}]}})
        window = "15m" if "[15m]" in params["query"] else "60m"
        return httpx.Response(200, json=vector(params, self.values.get((key, window))))


def install_prometheus(stub: PrometheusStub) -> PrometheusStub:
    net.set_transport_override("prometheus", httpx.MockTransport(stub.handler))
    return stub


@pytest.fixture(autouse=True)
def clean_transports():
    yield
    net.set_transport_override("prometheus", None)
    net.set_transport_override("gitlab", None)


async def test_prometheus_asks_every_metric_for_both_windows_at_T():
    values = {(key, window): 1.0 for key in MARKERS for window in ("15m", "60m")}
    stub = install_prometheus(PrometheusStub(values))
    result = await prometheus.prometheus_live(make_settings(prometheus_job="pay'ment"), T)

    assert result.status == STATUS_OK and result.mode == "live"
    assert len(result.metrics) == 14 and result.coverage == {"15m": 900.0, "60m": 3600.0}
    assert len(stub.queries) == 16 and all(q["time"] == f"{T.timestamp():.3f}" for q in stub.queries), "все запросы на момент T"
    assert all("job=\"pay'ment\"" in q["query"] for q in stub.queries), "метка сервиса подставляется во все запросы"
    quoted = install_prometheus(PrometheusStub({("oom_kills", "60m"): 1.0}))
    await prometheus.prometheus_live(make_settings(prometheus_job='pay"ment'), T)
    assert all('job="pay\\"ment"' in q["query"] for q in quoted.queries), "кавычка в метке экранируется в PromQL"
    assert {m.window for m in result.metrics} == {"15m", "60m"}
    assert source_notes(result) == [], "полное покрытие не даёт ограничений"


async def test_prometheus_all_requests_failing_is_error_with_reason():
    install_prometheus(PrometheusStub(fail_all=True))
    result = await prometheus.prometheus_live(make_settings(source_timeout_s=5), T)

    assert result.status == STATUS_ERROR and result.metrics == []
    assert result.reason == "тайм-аут 5 с (16 из 16 запросов)"


async def test_prometheus_partial_failure_keeps_other_metrics():
    install_prometheus(PrometheusStub(fail_for={"p95_ms"}))
    result = await prometheus.prometheus_live(make_settings(), T)

    assert result.status == STATUS_OK, "частичный сбой не делает источник недоступным"
    assert any("Метрика p95_ms за 15m не получена: тайм-аут 5 с" in note for note in result.notes)
    assert [m.key for m in result.metrics] == ["http_5xx_pct", "http_5xx_pct"]


async def test_prometheus_zero_traffic_is_not_invented():
    install_prometheus(PrometheusStub(values={}))
    result = await prometheus.prometheus_live(make_settings(), T)

    assert result.status == STATUS_OK and result.metrics == []
    assert any("Нет данных: http_5xx_pct за 15m" in note for note in result.notes)


async def test_prometheus_short_history_is_reported_honestly():
    install_prometheus(PrometheusStub(coverage_seconds=120.0))
    result = await prometheus.prometheus_live(make_settings(), T)

    notes = source_notes(result)
    assert any("окно 15m покрыто наблюдениями только на 2 из 15 минут" in note for note in notes)
    assert any("окно 60m покрыто наблюдениями только на 2 из 60 минут — это не полноценное окно" in note for note in notes)


async def test_prometheus_nan_is_treated_as_missing():
    class NaNStub(PrometheusStub):
        def handler(self, request):
            params = dict(request.url.params)
            if classify(params["query"]) == "http_5xx_pct":
                return httpx.Response(200, json=vector(params, None))
            return super().handler(request)

    install_prometheus(NaNStub())
    result = await prometheus.prometheus_live(make_settings(), T)
    assert all(m.key != "http_5xx_pct" for m in result.metrics)


async def test_prometheus_real_timeout_is_five_seconds():
    async def silent(reader, writer) -> None:
        await asyncio.sleep(10)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        # Сквозная проверка настоящего тайм-аута: сервер принимает соединение и молчит.
        result = await prometheus.prometheus_live(
            make_settings(prometheus_url=f"http://127.0.0.1:{port}", source_timeout_s=0.5), T
        )
    finally:
        server.close()
    assert result.status == STATUS_ERROR and result.reason.startswith("тайм-аут 0,5 с")
    assert make_settings().source_timeout_s == 5.0, "согласованный тайм-аут на запрос к источнику"


def pipe(pid: int, minutes_ago: float, status="success", ref="main") -> dict:
    created = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return {"id": pid, "status": status, "ref": ref, "sha": "abc" * 8, "created_at": iso(created), "updated_at": iso(created), "web_url": f"http://gitlab.test/p/{pid}", "duration": 60, "yaml_errors": None}


class GitLabStub:
    def __init__(self, pipelines=None, deployments=None, jobs=None, traces=None, fail=()) -> None:
        self.pipelines = pipelines if pipelines is not None else []
        self.deployments = deployments if deployments is not None else []
        self.jobs = jobs or {}
        self.traces = traces or {}
        self.fail = set(fail)
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.headers.get("PRIVATE-TOKEN") != SECRET:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        if path.endswith("/pipelines"):
            return httpx.Response(500) if "pipelines" in self.fail else httpx.Response(200, json=self.pipelines)
        if path.endswith("/deployments"):
            return httpx.Response(503) if "deployments" in self.fail else httpx.Response(200, json=self.deployments)
        jobs = re.search(r"/pipelines/(\d+)/jobs$", path)
        if jobs:
            return httpx.Response(200, json=self.jobs.get(int(jobs.group(1)), []))
        trace = re.search(r"/jobs/(\d+)/trace$", path)
        if trace:
            return httpx.Response(200, text=self.traces.get(int(trace.group(1)), ""))
        return httpx.Response(404, json={"message": "404 Not Found"})


def deploy(did: int, minutes_ago: float, status="success", job="deploy-prod", reason=None) -> dict:
    created = iso(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    return {"id": did, "status": status, "ref": "main", "created_at": created, "updated_at": created,
            "environment": {"id": 3, "name": "production-prod"},
            "deployable": {"id": did + 500, "name": job, "stage": "deploy", "status": status, "failure_reason": reason}}


def install_gitlab(stub: GitLabStub) -> GitLabStub:
    net.set_transport_override("gitlab", httpx.MockTransport(stub.handler))
    return stub


async def test_gitlab_window_and_limit_keep_five_latest_events():
    now = datetime.now(timezone.utc)
    stub = install_gitlab(GitLabStub(
        pipelines=[pipe(i, m, status="failed" if i == 5 else "success") for i, m in enumerate((50, 45, 40, 30, 20, 10, 5), start=1)] + [pipe(8, 90), pipe(9, -5)],
        deployments=[deploy(11, 35), deploy(12, 1, status="failed", reason="script_failure")],
    ))
    result = await gitlab.gitlab_live(make_settings(), now)

    assert result.status == STATUS_OK and len(result.events) == 9, "старое и будущее события отсеяны клиентом"
    drafts = [d for d in build_fact_drafts([result], now) if d.source == "gitlab"]
    assert [d.time_label for d in drafts] == ["T−1м", "T−5м", "T−10м", "T−20м", "T−30м"]
    jobs_calls = [r for r in stub.requests if r.url.path.endswith("/jobs")]
    assert len(jobs_calls) == 1 and "/pipelines/5/jobs" in jobs_calls[0].url.path, "задания запрашиваются только у упавших pipeline"
    listing = [r for r in stub.requests if r.url.path.endswith(("/pipelines", "/deployments"))]
    assert all(r.url.params["updated_after"] == iso(now - timedelta(hours=1)) for r in listing)
    assert all(r.url.path.startswith("/api/v4/projects/payment/") for r in stub.requests), "проект из настройки payment → GitLab"


async def test_gitlab_401_is_error_without_secret():
    stub = install_gitlab(GitLabStub())

    class NoToken(GitLabStub):
        def handler(self, request):
            request.headers.pop("PRIVATE-TOKEN", None)
            return super().handler(request)

    result = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))
    assert result.status == STATUS_OK, "с токеном список пуст — источник доступен"
    net.set_transport_override("gitlab", httpx.MockTransport(NoToken().handler))
    denied = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))
    assert denied.status == STATUS_ERROR and "HTTP 401" in denied.reason and SECRET not in denied.reason
    assert all(r.headers.get("PRIVATE-TOKEN") == SECRET for r in stub.requests), "токен уходит только в заголовке GitLab"


async def test_gitlab_empty_success_is_available():
    install_gitlab(GitLabStub())
    result = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))

    assert result.status == STATUS_OK and result.events == [] and result.reason is None


async def test_gitlab_one_list_failing_keeps_the_other():
    install_gitlab(GitLabStub(pipelines=[pipe(1, 5)], deployments=[deploy(2, 7)], fail={"deployments"}))
    result = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))

    assert result.status == STATUS_OK
    assert [e.kind for e in result.events] == ["pipeline"]
    assert any("Не получены deploy: HTTP 503" in note for note in result.notes)


async def test_gitlab_both_lists_failing_is_error():
    install_gitlab(GitLabStub(fail={"pipelines", "deployments"}))
    result = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))

    assert result.status == STATUS_ERROR and result.reason == "HTTP 500"


async def test_gitlab_failed_job_brings_reason_and_error_lines():
    install_gitlab(GitLabStub(
        pipelines=[pipe(7, 6, status="failed")],
        jobs={7: [{"id": 70, "name": "deploy-prod", "stage": "deploy", "status": "failed", "failure_reason": "script_failure"}]},
        traces={70: "Running with gitlab-runner\nhelm upgrade --install\nError: UPGRADE FAILED: PAYMENT_PORT=abc\nJOB status: failed"},
    ))
    result = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))

    detail = result.events[0].detail
    assert "pipeline #7 (main): failed" in detail
    assert "задание deploy-prod: failed, script_failure" in detail
    assert "Error: UPGRADE FAILED: PAYMENT_PORT=abc" in detail and "JOB status: failed" in detail
    assert "helm upgrade --install" not in detail, "в факт попадают только строки с ошибкой"
    assert result.events[0].ref == "http://gitlab.test/p/7"


async def test_gitlab_requires_url_and_token():
    without_token = await gitlab.gitlab_live(make_settings(gitlab_token=""), T)
    assert without_token.status == STATUS_ERROR and "GITLAB_TOKEN" in without_token.reason
    without_url = await gitlab.gitlab_live(make_settings(gitlab_url=""), T)
    assert without_url.status == STATUS_ERROR and "GITLAB_URL" in without_url.reason


async def test_event_finishing_after_starts_at_is_not_reported_as_failed():
    """Pipeline создан до T, упал после T: для инцидента, начавшегося в T, его итог неизвестен."""
    now = datetime.now(timezone.utc)
    created = iso(now - timedelta(minutes=10))
    late = iso(now + timedelta(minutes=5))
    stub = install_gitlab(GitLabStub(
        pipelines=[{"id": 7, "status": "failed", "ref": "main", "created_at": created, "updated_at": late, "web_url": "http://gitlab.test/p/7", "yaml_errors": None}],
        deployments=[dict(deploy(9, 8, status="failed", reason="script_failure"), updated_at=late)],
        jobs={7: [{"id": 70, "name": "deploy-prod", "status": "failed", "failure_reason": "script_failure", "finished_at": late}]},
        traces={70: "Error: UPGRADE FAILED after the incident started"},
    ))
    result = await gitlab.gitlab_live(make_settings(), now)

    pipeline, deployment = result.events
    assert (pipeline.status, deployment.status) == (gitlab.IN_PROGRESS, gitlab.IN_PROGRESS)
    assert "failed" not in pipeline.detail and "deploy-prod" not in pipeline.detail and "UPGRADE" not in pipeline.detail
    assert not [r for r in stub.requests if r.url.path.endswith(("/jobs", "/trace"))], "задания и логи не запрашиваются"
    drafts = build_fact_drafts([result], now)
    assert all(d.status == gitlab.IN_PROGRESS for d in drafts)


async def test_secrets_from_job_trace_never_reach_facts():
    secrets = ["glpat-1234567890abcdef", "eyJhbGciOiJI.abc", "Sup3rSecret", "hunter2"]
    install_gitlab(GitLabStub(
        pipelines=[pipe(7, 6, status="failed")],
        jobs={7: [{"id": 70, "name": "deploy password=hunter2", "status": "failed", "failure_reason": "script_failure"}]},
        traces={70: "Error: PRIVATE-TOKEN: glpat-1234567890abcdef is invalid\nAuthorization: Bearer eyJhbGciOiJI.abc\n"
                    "fatal: clone https://deploy:Sup3rSecret@gitlab.example.com/repo failed\nJOB status: failed"},
    ))
    result = await gitlab.gitlab_live(make_settings(), datetime.now(timezone.utc))

    detail = result.events[0].detail
    assert "deploy password=***" in detail and "clone https://***@gitlab.example.com/repo failed" in detail
    assert "JOB status: failed" in detail, "строки ошибки сохранены, секреты в них замаскированы"
    leaked = [secret for secret in secrets if secret in detail]
    assert leaked == [], f"секреты из trace попали в факт: {leaked}"
    assert "***" in detail


def test_nested_window_maximum_cannot_shrink():
    short = MetricObservation("memory_limit_used_pct", "15m", 99.0)
    assert window_notes([short, MetricObservation("memory_limit_used_pct", "60m", 99.0)]) == []
    (note,) = window_notes([short, MetricObservation("memory_limit_used_pct", "60m", 74.0)])
    assert "Пик использования лимита памяти за 60 минут (74 %) ниже, чем за 15 минут (99 %)" in note
    # Для средних, p95 и долей правила вложенности нет.
    assert window_notes([MetricObservation("cpu_pct", "15m", 90.0), MetricObservation("cpu_pct", "60m", 40.0)]) == []
    assert window_notes([MetricObservation("p95_ms", "15m", 900.0), MetricObservation("p95_ms", "60m", 100.0)]) == []
    assert window_notes([MetricObservation("http_5xx_pct", "15m", 9.0), MetricObservation("http_5xx_pct", "60m", 1.0)]) == []


def test_live_maximum_uses_one_denominator_for_both_windows():
    for key in ("memory_limit_used_pct", "disk_limit_used_pct"):
        query = prometheus.QUERIES[key]
        assert query.count("max(") == 2 and query.count("/ max(") == 1, "один и тот же лимит в знаменателе для любого окна"
        assert "max_over_time(" in query


def test_fact_wording():
    assert metric_text("oom_kills", 3, "15m") == "Число завершений по OOM за 15 минут — 3"
    assert metric_text("memory_limit_used_pct", 99, "60m") == "Пик использования лимита памяти за 60 минут — 99 %"
    assert METRIC_META["oom_kills"][1] == ""


async def test_long_pipeline_finished_shortly_before_T_counts_by_finish():
    """Pipeline создан 40 минут назад и завершился за 2 минуты до T: свежесть — по завершению."""
    now = datetime.now(timezone.utc)
    created = iso(now - timedelta(minutes=40))
    finished = iso(now - timedelta(minutes=2))
    install_gitlab(GitLabStub(
        pipelines=[{"id": 7, "status": "failed", "ref": "main", "created_at": created, "updated_at": finished,
                    "finished_at": finished, "web_url": "http://gitlab.test/p/7", "yaml_errors": None}],
        jobs={7: [{"id": 70, "name": "build", "status": "failed", "failure_reason": "runner_system_failure"}]},
    ))
    result = await gitlab.gitlab_live(make_settings(), now)

    event, = result.events
    assert event.status == "failed" and event.finished_at is not None
    assert round((now - event.finished_at).total_seconds() / 60) == 2 and round((now - event.created_at).total_seconds() / 60) == 40
    drafts = build_fact_drafts([result], now)
    assert drafts[0].time_label == "T−2м" and "создан T−40м" in drafts[0].text, "время завершения и создания различаются"


async def test_finished_at_wins_over_updated_at():
    now = datetime.now(timezone.utc)
    # updated_at раньше T, а finished_at позже: событие на момент T ещё не завершено.
    install_gitlab(GitLabStub(
        pipelines=[{"id": 7, "status": "failed", "ref": "main", "created_at": iso(now - timedelta(minutes=5)),
                    "updated_at": iso(now - timedelta(minutes=1)), "finished_at": iso(now + timedelta(minutes=3)),
                    "yaml_errors": "bad yaml"}],
    ))
    event, = (await gitlab.gitlab_live(make_settings(), now)).events
    assert event.status == gitlab.IN_PROGRESS and event.finished_at is None
    assert "bad yaml" not in event.detail, "ошибки .gitlab-ci.yml незавершённого события не показываются"


async def test_unfinished_event_hides_yaml_errors():
    now = datetime.now(timezone.utc)
    created = iso(now - timedelta(minutes=10))
    install_gitlab(GitLabStub(
        pipelines=[{"id": 7, "status": "failed", "ref": "main", "created_at": created, "updated_at": iso(now + timedelta(minutes=1)),
                    "yaml_errors": "bad yaml"}],
    ))
    event, = (await gitlab.gitlab_live(make_settings(), now)).events
    assert event.status == gitlab.IN_PROGRESS and "bad yaml" not in event.detail
