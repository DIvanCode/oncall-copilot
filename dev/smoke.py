"""Python 3.10+, standard library. Run against your local instance only."""
import argparse
import concurrent.futures
import datetime as dt
import json
import time
import urllib.request
import uuid
from urllib.parse import quote

def check(ok, message):
    if not ok:
        raise RuntimeError(message)

# Локальная проверка не должна уходить в системный прокси.
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--expect", choices=["READY","ERROR","INSUFFICIENT"],default="READY")
    parser.add_argument("--alert",choices=["HighHttp5xx","DeployFailed"],default="HighHttp5xx")
    args = parser.parse_args()
    base = args.base.rstrip("/")
    def call(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data,headers={"Content-Type":"application/json"})
        with urllib.request.urlopen(req,timeout=10) as res:
            return json.load(res)
    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    alert = {"status":"firing","labels":{"service":"payment","alertname":args.alert},
             "startsAt":stamp,"fingerprint":uuid.uuid4().hex[:16],
             "annotations":{"test_marker":"MUST_NOT_REACH_MODEL"}}
    def send(_):
        out = call("/webhooks/alertmanager",{"version":"4","status":"firing","alerts":[alert]})
        return out["items"][0]
    start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as workers:
        items = list(workers.map(send,range(10)))
    check(len({str(item["id"]) for item in items})==1,"Duplicate IDs")
    check(sum(item["created"] is True for item in items)==1,"Expected exactly one creation")
    key = quote(str(items[0]["id"]),safe="")
    print("Card:",base + "/alerts/" + key,flush=True)
    while True:
        result = call("/api/alerts/" + key)
        if result["status"] in {"READY","ERROR","INSUFFICIENT"}:
            break
        check(time.monotonic()-start<85,"No terminal status")
        time.sleep(0.5)
    check(result["status"]==args.expect,"Unexpected status: "+result["status"])
    check(result["facts"] and result["sources"],"Missing facts or source statuses")
    hyp = result.get("hypothesis")
    if args.expect=="READY":
        check(isinstance(hyp,dict) and hyp["class"] in {"pipeline","зависимость","ресурсы","конфиг"},"Wrong hypothesis")
        check(hyp["text"].strip() and hyp["fact_ids"] and set(hyp["fact_ids"]) <= {v["id"] for v in result["facts"]},"Bad evidence")
    else:
        check(hyp is None and result.get("explanation"),"Expected explanation without hypothesis")
    check(isinstance(result["elapsed_ms"],(float,int)) and result["elapsed_ms"]>=0,"Missing elapsed_ms")
    with urllib.request.urlopen(base+"/alerts/"+key,timeout=10) as page:
        check(page.headers.get_content_type()=="text/html" and page.read().strip(),"Missing HTML")
    print("PASS",result["status"],result["elapsed_ms"],"ms","(over target)" if result["elapsed_ms"]>60000 else "")
if __name__=="__main__":
    main()
