"""Minimal imitation of the GitLab REST API (On-call Copilot training stand).

This is explicitly an imitation for the stand, NOT a real GitLab: a small
stdlib HTTP service that mimics the JSON shapes of the /api/v4/... endpoints
the Copilot's GitLab client calls. Event timestamps are computed relative to
the current time on every request, so they always fall into the caller's
last-hour window. Ids are fixed per scenario (pipelines 1000+, jobs 2000+).

Every /api/v4/... request must carry a non-empty PRIVATE-TOKEN header
(any non-empty value is accepted), otherwise 401.
"""

import json
import os
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCENARIO = os.environ.get("SCENARIO", "baseline")
KNOWN_SCENARIOS = ("baseline", "memory", "cpu", "disk", "bank", "runner", "helm")
if SCENARIO not in KNOWN_SCENARIOS:
    print(f"WARNING: unknown scenario {SCENARIO!r}, falling back to baseline", flush=True)
    SCENARIO = "baseline"
PROJECT_ID = os.environ.get("PROJECT_ID", "payment")
PORT = int(os.environ.get("PORT", "8080"))

BASE_URL = "http://gitlab-mock:8080"
SHA_OK = "3f2a9c8e1d7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f"
SHA_FAIL = "b47e1f30a2c9d8b7a6f5e4d3c2b1a0f9e8d7c6b5"
PIPELINE_OK_ID = 1000      # the older, successful pipeline
PIPELINE_FAIL_ID = 1001    # the newer, failed pipeline (runner/helm)
JOB_BUILD_ID = 2000
JOB_TEST_ID = 2001
JOB_FAIL_BUILD_ID = 2002
JOB_FAIL_TEST_ID = 2003
JOB_DEPLOY_ID = 2004       # deploy-prod, referenced by deployments as deployable
ENVIRONMENT = {"id": 1, "name": "production-prod"}

TRACE_BUILD_OK = "$ make build\nBuilding payment v1.4.2\nBuild finished\nJOB status: success"
TRACE_TEST_OK = "$ make test\nRunning 42 tests...\nAll tests passed\nJOB status: success"
TRACE_DEPLOY_OK = "$ helm upgrade payment ./chart\nRelease payment has been upgraded\nJOB status: success"
TRACE_DEPLOY_FAIL = (
    "$ helm upgrade payment ./chart --set-string port=abc\n"
    "Upgrading release for payment\n"
    "Error: UPGRADE FAILED: execution error at (payment/templates/deployment.yaml:12:7): PAYMENT_PORT=abc\n"
    "Error: values don't meet the specifications of the schemas: payment.port - Invalid type. Expected: integer, given: string\n"
    "JOB status: failed"
)


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") \
        + f"{int(ts * 1000) % 1000:03d}Z"


def parse_iso(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def build_state(now):
    """Return (pipelines, deployments, jobs, traces) for the configured
    scenario. All timestamps are computed relative to `now` (request time)."""
    pipelines = []
    deployments = []
    jobs = {}    # pipeline_id -> [job, ...]
    traces = {}  # job_id -> log text

    def success_pipeline(pid, min_ago):
        dur = 240.0
        finished = now - min_ago * 60.0
        created = finished - dur
        pipelines.append({
            "id": pid, "status": "success", "ref": "main", "sha": SHA_OK,
            "created_at": iso(created), "updated_at": iso(finished),
            "web_url": f"{BASE_URL}/{PROJECT_ID}/-/pipelines/{pid}",
            "duration": dur, "yaml_errors": None,
        })
        b_start = created + 2.0
        b_fin = b_start + dur * 0.4
        t_start = b_fin + 2.0
        t_fin = finished - 2.0
        jobs[pid] = [
            {
                "id": JOB_BUILD_ID, "name": "build", "stage": "build", "status": "success",
                "failure_reason": None,
                "web_url": f"{BASE_URL}/{PROJECT_ID}/-/jobs/{JOB_BUILD_ID}",
                "created_at": iso(created + 1.0), "started_at": iso(b_start),
                "finished_at": iso(b_fin), "duration": b_fin - b_start,
            },
            {
                "id": JOB_TEST_ID, "name": "test", "stage": "test", "status": "success",
                "failure_reason": None,
                "web_url": f"{BASE_URL}/{PROJECT_ID}/-/jobs/{JOB_TEST_ID}",
                "created_at": iso(b_fin + 1.0), "started_at": iso(t_start),
                "finished_at": iso(t_fin), "duration": t_fin - t_start,
            },
        ]
        traces[JOB_BUILD_ID] = TRACE_BUILD_OK
        traces[JOB_TEST_ID] = TRACE_TEST_OK

    def failed_pipeline(pid, min_ago, kind):
        dur = 10.0 if kind == "runner" else 300.0
        finished = now - min_ago * 60.0
        created = finished - dur
        pipelines.append({
            "id": pid, "status": "failed", "ref": "main", "sha": SHA_FAIL,
            "created_at": iso(created), "updated_at": iso(finished),
            "web_url": f"{BASE_URL}/{PROJECT_ID}/-/pipelines/{pid}",
            "duration": dur, "yaml_errors": None,
        })
        if kind == "runner":
            # The runner died before the job even started.
            jobs[pid] = [{
                "id": JOB_FAIL_BUILD_ID, "name": "build", "stage": "build", "status": "failed",
                "failure_reason": "runner_system_failure",
                "web_url": f"{BASE_URL}/{PROJECT_ID}/-/jobs/{JOB_FAIL_BUILD_ID}",
                "created_at": iso(created + 1.0), "started_at": None,
                "finished_at": None, "duration": None,
            }]
            traces[JOB_FAIL_BUILD_ID] = ""
        else:  # helm
            b_start = created + 2.0
            b_fin = b_start + 78.0
            t_start = b_fin + 2.0
            t_fin = t_start + 88.0
            d_start = t_fin + 2.0
            d_fin = finished
            jobs[pid] = [
                {
                    "id": JOB_FAIL_BUILD_ID, "name": "build", "stage": "build", "status": "success",
                    "failure_reason": None,
                    "web_url": f"{BASE_URL}/{PROJECT_ID}/-/jobs/{JOB_FAIL_BUILD_ID}",
                    "created_at": iso(created + 1.0), "started_at": iso(b_start),
                    "finished_at": iso(b_fin), "duration": b_fin - b_start,
                },
                {
                    "id": JOB_FAIL_TEST_ID, "name": "test", "stage": "test", "status": "success",
                    "failure_reason": None,
                    "web_url": f"{BASE_URL}/{PROJECT_ID}/-/jobs/{JOB_FAIL_TEST_ID}",
                    "created_at": iso(b_fin + 1.0), "started_at": iso(t_start),
                    "finished_at": iso(t_fin), "duration": t_fin - t_start,
                },
                {
                    "id": JOB_DEPLOY_ID, "name": "deploy-prod", "stage": "deploy", "status": "failed",
                    "failure_reason": "script_failure",
                    "web_url": f"{BASE_URL}/{PROJECT_ID}/-/jobs/{JOB_DEPLOY_ID}",
                    "created_at": iso(t_fin + 1.0), "started_at": iso(d_start),
                    "finished_at": iso(d_fin), "duration": d_fin - d_start,
                },
            ]
            traces[JOB_FAIL_BUILD_ID] = TRACE_BUILD_OK
            traces[JOB_FAIL_TEST_ID] = TRACE_TEST_OK
            traces[JOB_DEPLOY_ID] = TRACE_DEPLOY_FAIL

    def success_deployment(min_ago):
        finished = now - min_ago * 60.0
        deployments.append({
            "id": 3000, "status": "success", "ref": "main",
            "created_at": iso(finished - 60.0), "updated_at": iso(finished),
            "environment": dict(ENVIRONMENT),
            "deployable": {
                "id": JOB_DEPLOY_ID, "name": "deploy-prod", "stage": "deploy",
                "status": "success", "failure_reason": None,
            },
        })
        traces.setdefault(JOB_DEPLOY_ID, TRACE_DEPLOY_OK)

    def failed_deployment(min_ago):
        finished = now - min_ago * 60.0
        deployments.append({
            "id": 3000, "status": "failed", "ref": "main",
            "created_at": iso(finished - 60.0), "updated_at": iso(finished),
            "environment": dict(ENVIRONMENT),
            "deployable": {
                "id": JOB_DEPLOY_ID, "name": "deploy-prod", "stage": "deploy",
                "status": "failed", "failure_reason": "script_failure",
            },
        })

    if SCENARIO == "baseline":
        success_pipeline(PIPELINE_OK_ID, 35)
        success_deployment(34)
    elif SCENARIO == "memory":
        success_pipeline(PIPELINE_OK_ID, 36)
        success_deployment(35)
    elif SCENARIO == "cpu":
        success_pipeline(PIPELINE_OK_ID, 51)
        success_deployment(50)
    elif SCENARIO == "disk":
        success_pipeline(PIPELINE_OK_ID, 20)
        success_deployment(19)
    elif SCENARIO == "bank":
        pass  # no pipelines, no deployments
    elif SCENARIO == "runner":
        failed_pipeline(PIPELINE_FAIL_ID, 8, "runner")
        success_pipeline(PIPELINE_OK_ID, 55)
        # no deployments in the last hour
    elif SCENARIO == "helm":
        failed_pipeline(PIPELINE_FAIL_ID, 7, "helm")
        success_pipeline(PIPELINE_OK_ID, 65)   # deliberately outside the last-hour window
        failed_deployment(6)

    pipelines.sort(key=lambda p: p["updated_at"], reverse=True)
    deployments.sort(key=lambda d: d["updated_at"], reverse=True)
    return pipelines, deployments, jobs, traces


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_body(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_body(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if not parts or parts[0] != "api":
            self.send_json(404, {"message": "404 Not Found"})
            return
        token = (self.headers.get("PRIVATE-TOKEN") or "").strip()
        if not token:
            self.send_json(401, {"message": "401 Unauthorized"})
            return
        if len(parts) < 4 or parts[1] != "v4" or parts[2] != "projects":
            self.send_json(404, {"message": "404 Not Found"})
            return
        project_id = parts[3]
        if project_id != PROJECT_ID:
            self.send_json(404, {"message": "404 Project Not Found"})
            return

        pipelines, deployments, jobs, traces = build_state(time.time())
        rest = parts[4:]
        qs = parse_qs(parsed.query)

        if rest == ["pipelines"]:
            items = pipelines
            if "updated_after" in qs:
                try:
                    after = parse_iso(qs["updated_after"][0])
                    items = [p for p in items if parse_iso(p["updated_at"]) > after]
                except ValueError:
                    self.send_json(400, {"message": "400 Bad Request (updated_after)"})
                    return
            per_page = (qs.get("per_page") or [None])[0]
            if per_page and per_page.isdigit():
                items = items[: int(per_page)]
            self.send_json(200, items)
        elif rest == ["deployments"]:
            self.send_json(200, deployments)
        elif len(rest) == 3 and rest[0] == "pipelines" and rest[2] == "jobs":
            try:
                plid = int(rest[1])
            except ValueError:
                self.send_json(404, {"message": "404 Not Found"})
                return
            items = jobs.get(plid)
            if items is None:
                self.send_json(404, {"message": "404 Not Found"})
                return
            self.send_json(200, items)
        elif len(rest) == 3 and rest[0] == "jobs" and rest[2] == "trace":
            try:
                jid = int(rest[1])
            except ValueError:
                self.send_json(404, {"message": "404 Not Found"})
                return
            trace = traces.get(jid)
            if trace is None:
                self.send_json(404, {"message": "404 Not Found"})
                return
            self.send_body(200, trace.encode(), "text/plain; charset=utf-8")
        else:
            self.send_json(404, {"message": "404 Not Found"})

    def log_message(self, fmt, *args):  # keep container logs quiet
        pass


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"gitlab-mock (imitation of the GitLab API, not a real GitLab) up on :{PORT}, "
          f"scenario={SCENARIO}, project={PROJECT_ID}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
