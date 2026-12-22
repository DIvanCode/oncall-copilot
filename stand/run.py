#!/usr/bin/env python3
"""Start the On-call Copilot training stand with a reproducible history.

Run from the stand directory:

    python run.py --scenario memory --onset-min 20

Steps:
  1. stop and remove the generator/prometheus/alertmanager containers;
  2. remove the oncall_promdata / oncall_alertmanagerdata volumes (fresh
     history; oncall_pgdata is never touched), unless --no-reset is given;
  3. start db prometheus alertmanager generator gitlab-mock with SCENARIO and
     FAULT_START_MIN_AGO from the arguments (the copilot service is declared
     in docker-compose.yml but is NOT started here - it is owned elsewhere);
  4. wait until Prometheus is ready, the payment target is up and the whole
     history got accepted (count_over_time >= 300 per series over 60m);
  5. print the stand URLs and the current alert rule states.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

STAND_DIR = os.path.dirname(os.path.abspath(__file__))
PROMETHEUS = "http://127.0.0.1:9090"
STAND_SERVICES = ["db", "prometheus", "alertmanager", "generator", "gitlab-mock"]
RESTART_SERVICES = ["generator", "alertmanager", "prometheus"]
RESET_VOLUMES = ["oncall_promdata", "oncall_alertmanagerdata"]
REQUIRED_CODES = {"200", "404", "500", "502", "504"}
MIN_SAMPLES = 300
WAIT_SECONDS = 120


def run_cmd(args, env=None, check=True):
    print("+ " + " ".join(args), flush=True)
    return subprocess.run(args, cwd=STAND_DIR, env=env, check=check)


def compose(args, env=None, check=True):
    return run_cmd(["docker", "compose"] + args, env=env, check=check)


def http_get_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def api_query(query):
    body = urllib.parse.urlencode({"query": query}).encode()
    req = urllib.request.Request(PROMETHEUS + "/api/v1/query", data=body)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def prom_ready():
    with urllib.request.urlopen(PROMETHEUS + "/-/ready", timeout=3) as resp:
        return resp.status == 200


def payment_target_up():
    data = http_get_json(PROMETHEUS + "/api/v1/targets")
    for target in data.get("data", {}).get("activeTargets", []):
        if target.get("labels", {}).get("job") == "payment" and target.get("health") == "up":
            return True
    return False


def history_counts():
    """count_over_time(http_requests_total{job="payment"}[60m]) per code."""
    data = api_query('count_over_time(http_requests_total{job="payment"}[60m])')
    counts = {}
    for series in data.get("data", {}).get("result", []):
        code = series.get("metric", {}).get("code", "?")
        counts[code] = float(series.get("value", [0, "0"])[1])
    return counts


def history_accepted():
    counts = history_counts()
    return REQUIRED_CODES.issubset(counts.keys()) \
        and all(v >= MIN_SAMPLES for v in counts.values())


def wait_until(description, fn, deadline):
    while True:
        try:
            result = fn()
            if result:
                print(f"OK: {description}", flush=True)
                return result
        except Exception:
            pass
        if time.time() > deadline:
            print(f"FAILED: {description} (timeout {WAIT_SECONDS}s)", flush=True)
            sys.exit(1)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description="Start the On-call Copilot training stand.")
    parser.add_argument("--scenario", default="baseline",
                        help="baseline, memory, cpu, disk, bank, runner, helm")
    parser.add_argument("--onset-min", type=int, default=0,
                        help="how many minutes ago the fault started")
    parser.add_argument("--no-reset", action="store_true",
                        help="keep prometheus/alertmanager volumes, restart only the "
                             "generator (and gitlab-mock if its config changed)")
    args = parser.parse_args()

    env = os.environ.copy()
    env["SCENARIO"] = args.scenario
    env["FAULT_START_MIN_AGO"] = str(args.onset_min)

    if args.no_reset:
        print(f"== --no-reset: keeping volumes, restarting the generator "
              f"(scenario={args.scenario}, onset={args.onset_min} min ago)", flush=True)
        compose(["stop", "generator"], env, check=False)
        compose(["rm", "-sf", "generator"], env, check=False)
        # Prometheus keeps running with its old data, so the restarted generator
        # must NOT re-send history (it would be rejected as out-of-order).
        env["SEND_HISTORY_ON_START"] = "0"
    else:
        print(f"== stopping {', '.join(RESTART_SERVICES)}", flush=True)
        compose(["stop", *RESTART_SERVICES], env, check=False)
        compose(["rm", "-sf", *RESTART_SERVICES], env, check=False)
        print(f"== removing volumes {', '.join(RESET_VOLUMES)} "
              f"(oncall_pgdata is never touched)", flush=True)
        run_cmd(["docker", "volume", "rm", *RESET_VOLUMES], check=False)

    print(f"== starting stand services (SCENARIO={args.scenario}, "
          f"FAULT_START_MIN_AGO={args.onset_min})", flush=True)
    compose(["up", "-d", *STAND_SERVICES], env)

    deadline = time.time() + WAIT_SECONDS
    wait_until("Prometheus is ready", prom_ready, deadline)
    wait_until("payment target is up", payment_target_up, deadline)
    wait_until(f"history accepted (count_over_time >= {MIN_SAMPLES} per series over 60m)",
               history_accepted, deadline)

    counts = history_counts()
    print("== count_over_time(http_requests_total{job=\"payment\"}[60m]):", flush=True)
    for code in sorted(counts):
        print(f"   code={code}: {counts[code]:.0f}", flush=True)

    print("== URLs:", flush=True)
    print("   Prometheus:       http://127.0.0.1:9090", flush=True)
    print("   Alertmanager:     http://127.0.0.1:9093", flush=True)
    print("   Generator state:  http://127.0.0.1:8081/__control/state", flush=True)

    print("== Alert rules:", flush=True)
    data = http_get_json(PROMETHEUS + "/api/v1/rules")
    for group in data.get("data", {}).get("groups", []):
        for rule in group.get("rules", []):
            print(f"   {rule.get('name')}: {rule.get('state')}", flush=True)


if __name__ == "__main__":
    main()
