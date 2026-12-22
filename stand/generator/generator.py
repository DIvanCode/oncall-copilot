"""Synthetic metrics generator for the "payment" service (On-call Copilot stand).

The generator is a pure function of (scenario, time): every counter is a
closed-form integral of a piecewise-constant or linearly ramping rate, so the
history sent to Prometheus on the first scrape and the live samples afterwards
always agree.

GET /metrics behaviour:
  * the FIRST request whose User-Agent starts with "Prometheus/" gets the full
    history (now - HISTORY_MINUTES .. now, HISTORY_STEP_S steps) with explicit
    millisecond timestamps in ascending order; the process then clears the
    "history pending" flag;
  * every later request gets exactly ONE live sample per series with no
    explicit timestamp;
  * requests from other user agents (curl, browser) never consume the flag.

Control endpoints:
  POST /__control/rearm_history                    set the history flag again
  GET  /__control/state                            JSON state
  POST /__control/scenario?name=X&onset_min_ago=N  switch the LIVE scenario

Prometheus adds the "job" label itself (scrape job "payment"); no exposed
series carries a "job" label.
"""

import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PROCESS_START = time.time()
HISTORY_MINUTES = float(os.environ.get("HISTORY_MINUTES", "62"))
HISTORY_STEP_S = float(os.environ.get("HISTORY_STEP_S", "10"))
PORT = int(os.environ.get("PORT", "8080"))

# Fixed epoch: all counter integrals start here (a bit before the history window).
EPOCH = PROCESS_START - HISTORY_MINUTES * 60.0 - 300.0

TOTAL_RPS = 200.0      # total request rate (baseline and fault regimes)
BANK_RPS = 20.0        # bank API call rate
HTTP_CODES = ("200", "404", "500", "502", "504")
FIVE_XX_SPLIT = {"500": 0.60, "502": 0.25, "504": 0.15}  # how the 5xx share splits
BUCKETS = ("0.01", "0.05", "0.1", "0.25", "0.5", "1", "2.5", "5", "+Inf")

MEMORY_LIMIT_BYTES = 536870912    # 512 MiB, constant
DISK_LIMIT_BYTES = 10737418240    # 10 GiB, constant

# Cumulative share of requests with latency <= le. Tables are chosen so that
# histogram_quantile(0.95, ...) yields roughly the target p95.
LATENCY_BASE = {  # p95 ~ 135 ms
    "0.01": 0.03, "0.05": 0.30, "0.1": 0.94, "0.25": 0.983, "0.5": 0.99,
    "1": 0.995, "2.5": 0.998, "5": 0.999, "+Inf": 1.0,
}
LATENCY_1250 = {  # p95 ~ 1250 ms (memory, bank)
    "0.01": 0.005, "0.05": 0.03, "0.1": 0.10, "0.25": 0.40, "0.5": 0.70,
    "1": 0.945, "2.5": 0.975, "5": 0.995, "+Inf": 1.0,
}
LATENCY_900 = {  # p95 ~ 900 ms (cpu)
    "0.01": 0.005, "0.05": 0.04, "0.1": 0.15, "0.25": 0.55, "0.5": 0.86,
    "1": 0.9725, "2.5": 0.99, "5": 0.997, "+Inf": 1.0,
}
LATENCY_700 = {  # p95 ~ 700 ms (disk)
    "0.01": 0.005, "0.05": 0.05, "0.1": 0.20, "0.25": 0.65, "0.5": 0.92,
    "1": 0.995, "2.5": 0.999, "5": 0.9995, "+Inf": 1.0,
}

# Baseline regime parameters (also the values "unchanged" fault scenarios keep).
BASELINE = {
    "five_xx": 0.002,                       # 0.2% of requests, split over 500/502/504
    "latency": LATENCY_BASE,
    "mean_latency": 0.05,                   # seconds, feeds _sum
    "bank_timeout": (0.005, 0.005, 0.0),    # (share_from, share_to, ramp_seconds)
    "oom": None,                            # no OOM kills
    "cpu": (25.0, 25.0, 1.0),               # (from_pct, to_pct, ramp_seconds)
    "mem": (65.0, 65.0, 1.0),               # percent of the memory limit
    "disk": (45.0, 45.0, 1.0),
    "deploy_ok": 1,
}

# Fault regime parameters, applied from the fault onset onwards.
SCENARIOS = {
    "baseline": BASELINE,
    "memory": dict(BASELINE,
                   five_xx=0.13, latency=LATENCY_1250, mean_latency=0.60,
                   bank_timeout=(0.005, 0.01, 0.0),
                   oom={"events_s": (120.0, 150.0, 180.0), "every_s": 600.0},
                   cpu=(25.0, 30.0, 1.0), mem=(65.0, 99.0, 600.0),
                   disk=(45.0, 45.0, 1.0), deploy_ok=1),
    "cpu": dict(BASELINE,
                five_xx=0.08, latency=LATENCY_900, mean_latency=0.40,
                bank_timeout=(0.005, 0.01, 0.0), oom=None,
                cpu=(25.0, 97.0, 300.0), mem=(65.0, 65.0, 1.0),
                disk=(45.0, 45.0, 1.0), deploy_ok=1),
    "disk": dict(BASELINE,
                 five_xx=0.06, latency=LATENCY_700, mean_latency=0.30,
                 bank_timeout=(0.005, 0.01, 0.0), oom=None,
                 cpu=(35.0, 35.0, 1.0), mem=(65.0, 65.0, 1.0),
                 disk=(45.0, 99.0, 900.0), deploy_ok=1),
    "bank": dict(BASELINE,
                 five_xx=0.13, latency=LATENCY_1250, mean_latency=0.60,
                 bank_timeout=(0.005, 0.42, 300.0), oom=None,
                 cpu=(28.0, 28.0, 1.0), mem=(60.0, 60.0, 1.0),
                 disk=(45.0, 45.0, 1.0), deploy_ok=1),
    "runner": dict(BASELINE, deploy_ok=0),   # only the deploy flag flips
    "helm": dict(BASELINE, deploy_ok=0),
}


def resolve_scenario(name):
    params = SCENARIOS.get(name)
    if params is None:
        print(f"WARNING: unknown scenario {name!r}, falling back to baseline", flush=True)
        params = BASELINE
    return params


_LOCK = threading.Lock()
_STATE = {
    "scenario": os.environ.get("SCENARIO", "baseline"),
    "params": None,  # set below
    "onset": PROCESS_START - float(os.environ.get("FAULT_START_MIN_AGO", "0") or 0) * 60.0,
    "history_pending": os.environ.get("SEND_HISTORY_ON_START", "1") != "0",
}
_STATE["params"] = resolve_scenario(_STATE["scenario"])
# History is always rendered with the process startup configuration.
_HISTORY_PARAMS = _STATE["params"]
_HISTORY_ONSET = _STATE["onset"]


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds") \
        .replace("+00:00", "Z")


def fmt(value):
    return f"{value:.6f}"


def integral(t, onset, base_rate, fault_rate):
    """Closed-form integral over [EPOCH, t] of a rate that is base_rate before
    the fault onset and fault_rate after it."""
    total = base_rate * max(0.0, min(t, onset) - EPOCH)
    if t > onset:
        total += fault_rate * (t - onset)
    return total


def ramp(spec, t, onset):
    """Gauge value: linear ramp from spec[0] to spec[1] over spec[2] seconds
    after the fault onset, then constant."""
    start, end, dur = spec
    if t <= onset:
        return start
    if dur <= 0:
        return end
    frac = min(1.0, (t - onset) / dur)
    return start + (end - start) * frac


def code_share(code, five_xx_share):
    """Share of all requests carrying this status code."""
    if code == "200":
        return 1.0 - 0.01 - five_xx_share
    if code == "404":
        return 0.01
    return five_xx_share * FIVE_XX_SPLIT[code]


def bank_timeout_total(t, onset, spec):
    """Closed-form integral of BANK_RPS * timeout_share over [EPOCH, t].
    spec is (share_from, share_to, ramp_seconds); ramp_seconds=0 means a step."""
    share_from, share_to, dur = spec
    total = BANK_RPS * share_from * max(0.0, min(t, onset) - EPOCH)
    if t <= onset:
        return total
    if dur > 0:
        seg = min(t, onset + dur) - onset
        total += BANK_RPS * (share_from * seg + (share_to - share_from) * seg * seg / (2.0 * dur))
        if t > onset + dur:
            total += BANK_RPS * share_to * (t - onset - dur)
    else:
        total += BANK_RPS * share_to * (t - onset)
    return total


def oom_total(t, onset, spec):
    """OOM kill counter as discrete events: it steps by one at the moments listed in
    spec["events_s"] (seconds after the fault onset), then by one every every_s.
    Between events the counter stays flat, so an increase() over a window is an estimate
    of how many events fell into it, not a continuous quantity."""
    if spec is None or t <= onset:
        return 0.0
    dt = t - onset
    events = spec.get("events_s", ())
    count = sum(1 for offset in events if dt >= offset)
    every = spec.get("every_s")
    if every and events and dt > events[-1]:
        count += int((dt - events[-1]) // every)
    return float(count)


HEADER_LINES = (
    "# HELP http_requests_total Synthetic payment HTTP requests by status code.",
    "# TYPE http_requests_total counter",
    "# HELP http_request_duration_seconds Synthetic payment request latency.",
    "# TYPE http_request_duration_seconds histogram",
    "# HELP payment_bank_api_requests_total Synthetic bank API calls by status.",
    "# TYPE payment_bank_api_requests_total counter",
    "# HELP payment_oom_kills_total Synthetic container OOM kills.",
    "# TYPE payment_oom_kills_total counter",
    "# HELP payment_cpu_utilization_percent Synthetic CPU utilization.",
    "# TYPE payment_cpu_utilization_percent gauge",
    "# HELP payment_memory_working_set_bytes Synthetic memory working set.",
    "# TYPE payment_memory_working_set_bytes gauge",
    "# HELP payment_memory_limit_bytes Memory limit (constant 512 MiB).",
    "# TYPE payment_memory_limit_bytes gauge",
    "# HELP payment_disk_used_bytes Synthetic disk usage.",
    "# TYPE payment_disk_used_bytes gauge",
    "# HELP payment_disk_limit_bytes Disk limit (constant 10 GiB).",
    "# TYPE payment_disk_limit_bytes gauge",
    "# HELP payment_last_deploy_successful 1 if the last deploy succeeded.",
    "# TYPE payment_last_deploy_successful gauge",
)


def samples(params, onset, t, ts_ms):
    """Metric sample lines for one instant. Appends the explicit millisecond
    timestamp when ts_ms is not None (history mode)."""
    end = f" {ts_ms}" if ts_ms is not None else ""
    lines = []

    def add(name, labels, value):
        if labels:
            lines.append(f"{name}{{{labels}}} {fmt(value)}{end}")
        else:
            lines.append(f"{name} {fmt(value)}{end}")

    # HTTP requests per status code (counter integrals).
    for code in HTTP_CODES:
        base = TOTAL_RPS * code_share(code, BASELINE["five_xx"])
        fault = TOTAL_RPS * code_share(code, params["five_xx"])
        add("http_requests_total", f'code="{code}"', integral(t, onset, base, fault))

    # Request latency histogram.
    for le in BUCKETS:
        base = TOTAL_RPS * LATENCY_BASE[le]
        fault = TOTAL_RPS * params["latency"][le]
        add("http_request_duration_seconds_bucket", f'le="{le}"',
            integral(t, onset, base, fault))
    add("http_request_duration_seconds_sum", "",
        integral(t, onset, TOTAL_RPS * BASELINE["mean_latency"],
                 TOTAL_RPS * params["mean_latency"]))
    add("http_request_duration_seconds_count", "",
        integral(t, onset, TOTAL_RPS, TOTAL_RPS))

    # Bank API calls.
    timeouts = bank_timeout_total(t, onset, params["bank_timeout"])
    add("payment_bank_api_requests_total", 'status="timeout"', timeouts)
    add("payment_bank_api_requests_total", 'status="ok"', BANK_RPS * (t - EPOCH) - timeouts)

    # OOM kills.
    add("payment_oom_kills_total", "", oom_total(t, onset, params["oom"]))

    # Gauges.
    add("payment_cpu_utilization_percent", "", ramp(params["cpu"], t, onset))
    add("payment_memory_working_set_bytes", "",
        MEMORY_LIMIT_BYTES * ramp(params["mem"], t, onset) / 100.0)
    add("payment_memory_limit_bytes", "", MEMORY_LIMIT_BYTES)
    add("payment_disk_used_bytes", "",
        DISK_LIMIT_BYTES * ramp(params["disk"], t, onset) / 100.0)
    add("payment_disk_limit_bytes", "", DISK_LIMIT_BYTES)
    add("payment_last_deploy_successful", "", params["deploy_ok"])
    return lines


def render_history(now):
    """Full history with explicit ms timestamps: only ever sent once, to the
    first Prometheus scrape, so Prometheus ingests it with the same scrape."""
    params, onset = _HISTORY_PARAMS, _HISTORY_ONSET
    start = now - HISTORY_MINUTES * 60.0
    steps = int(round(HISTORY_MINUTES * 60.0 / HISTORY_STEP_S))
    out = list(HEADER_LINES)
    for i in range(steps + 1):
        ts = min(now, start + i * HISTORY_STEP_S)
        out.extend(samples(params, onset, ts, int(ts * 1000)))
    return ("\n".join(out) + "\n").encode()


def render_live(now):
    with _LOCK:
        params, onset = _STATE["params"], _STATE["onset"]
    out = list(HEADER_LINES)
    out.extend(samples(params, onset, now, None))
    return ("\n".join(out) + "\n").encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_body(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/metrics":
            send_history = False
            ua = self.headers.get("User-Agent") or ""
            if ua.startswith("Prometheus/"):
                with _LOCK:
                    send_history = _STATE["history_pending"]
                    _STATE["history_pending"] = False
            now = time.time()
            body = render_history(now) if send_history else render_live(now)
            self.send_body(200, body, "text/plain; version=0.0.4")
        elif path == "/__control/state":
            with _LOCK:
                payload = {
                    "scenario": _STATE["scenario"],
                    "fault_start": iso(_STATE["onset"]),
                    "history_pending": _STATE["history_pending"],
                    "started_at": iso(PROCESS_START),
                }
            self.send_body(200, json.dumps(payload).encode(), "application/json")
        else:
            self.send_body(404, b'{"error": "not found"}', "application/json")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/__control/rearm_history":
            with _LOCK:
                _STATE["history_pending"] = True
            print("control: history flag re-armed", flush=True)
            self.send_body(200, b'{"ok": true, "history_pending": true}', "application/json")
        elif parsed.path == "/__control/scenario":
            qs = parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0]
            onset_min_ago = float((qs.get("onset_min_ago") or ["0"])[0] or 0)
            if not name:
                self.send_body(400, b'{"error": "missing ?name="}', "application/json")
                return
            onset = time.time() - onset_min_ago * 60.0
            with _LOCK:
                _STATE.update(scenario=name, params=resolve_scenario(name), onset=onset)
            print(f"control: live scenario switched to {name} "
                  f"(onset {onset_min_ago:g} min ago)", flush=True)
            body = json.dumps({"ok": True, "scenario": name, "fault_start": iso(onset)}).encode()
            self.send_body(200, body, "application/json")
        else:
            self.send_body(404, b'{"error": "not found"}', "application/json")

    def log_message(self, fmt, *args):  # keep container logs quiet
        pass


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    with _LOCK:
        payload = {
            "scenario": _STATE["scenario"],
            "fault_start": iso(_STATE["onset"]),
            "history_pending": _STATE["history_pending"],
            "started_at": iso(PROCESS_START),
        }
    print(f"generator up on :{PORT} {json.dumps(payload)}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
