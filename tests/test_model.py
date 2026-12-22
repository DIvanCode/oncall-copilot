"""R-05, C-06: изоляция разметки. Перехватываем фактическое тело запроса к модели и сверяем с белым списком."""
from __future__ import annotations

import json

import httpx
import pytest

from app import net
from app.config import STATUS_ERROR, STATUS_READY, Settings
from app.llm.ollama import warmup
from app.llm.validate import evaluate
from conftest import SECRET, alert_payload, send_and_wait

FACT_FIELDS = {"id", "source", "period", "metric", "value", "unit", "estimate", "signs", "event", "status",
              "detail", "created", "finished"}
# Всё, что не должно попадать в запрос: разметка сценария, служебные поля webhook, секреты, пути файлов.
MARKERS = (
    "MUST_NOT_REACH_MODEL",  # аннотация алерта
    "LABEL_MUST_NOT_LEAK",  # лишняя метка алерта
    "fp-MUST-NOT-LEAK",  # fingerprint
    "secret-generator",  # generatorURL
    "secret-group-key",  # groupKey
    "summary above",  # аннотация summary
    SECRET,  # токен GitLab из окружения
    "d01.json",  # имя файла примера
    "replay",  # режим источника
    "payments-1",  # instance
)


async def test_model_request_matches_whitelist_and_leaks_nothing(stand):
    alert = alert_payload(
        fingerprint="fp-MUST-NOT-LEAK",
        annotations={"summary": "the summary above", "test_marker": "MUST_NOT_REACH_MODEL"},
    )
    alert["labels"]["instance"] = "payments-1"
    _, card = await send_and_wait(stand.client, [alert], group_key="secret-group-key")

    payloads = stand.model.payloads()
    assert len(payloads) == 1, "ровно один вызов модели на анализ"
    request = payloads[0]
    assert request["stream"] is False and request["format"] == "json" and request["model"] == "test-model:1b"
    assert request["messages"][0]["role"] == "system"
    assert all(word in request["messages"][0]["content"] for word in ("дежурному", "данными", "pipeline", "зависимость", "ресурсы", "конфиг", "fact_ids"))

    sent = json.loads(request["messages"][1]["content"])
    assert set(sent) == {"alert", "sources", "candidates", "facts"}, "белый список полей запроса"
    assert set(sent["candidates"][0]) == {"cause", "fact_ids"}
    assert set(sent["alert"]) == {"alertname", "service", "starts_at"}
    assert sent["alert"]["alertname"] == "HighHttp5xx" and sent["alert"]["service"] == "payment"
    assert set(sent["sources"]) == {"prometheus", "gitlab", "loki"}
    for entry in sent["sources"].values():
        assert set(entry) <= {"status", "reason", "limitations"}
        assert entry["status"] in {"ok", "error", "off"}
    for fact in sent["facts"]:
        assert set(fact) <= FACT_FIELDS
        if fact["source"] == "prometheus":
            assert {"metric", "value", "unit", "period"} <= set(fact) and "detail" not in fact
        else:
            assert {"event", "status", "detail", "period"} <= set(fact) and "metric" not in fact
    # Модель видит те же факты, что и карточка, — в порядке значимости: события, затем метрики-причины.
    assert {fact["id"] for fact in sent["facts"]} == {fact["id"] for fact in card["facts"]}
    sources_in_order = [fact["source"] for fact in sent["facts"]]
    assert sources_in_order == sorted(sources_in_order, key=lambda s: s != "gitlab"), "события первыми"
    windows = [fact["period"] for fact in sent["facts"] if fact["source"] == "prometheus"]
    assert windows == sorted(windows), "окно 15 минут, затем окно 60 минут"
    window = [fact for fact in sent["facts"] if fact["source"] == "prometheus" and fact["period"] == "[T−15м, T]"]
    signed = [fact["metric"] for fact in window if fact["signs"]]
    assert signed == ["memory_limit_used_pct", "oom_kills"], "факты с признаками причины идут первыми"
    rest = [fact["metric"] for fact in window if not fact["signs"]]
    assert rest == sorted(rest) == ["http_5xx_pct", "p95_ms"], "остальные — по алфавиту"
    assert {c["cause"] for c in sent["candidates"]} == {"memory_pressure", "memory_oom"}, "кандидаты собраны сервером"
    supporting = [fact["id"] for fact in sent["facts"] if "memory_pressure" in fact.get("signs", [])]
    assert sorted(next(c for c in sent["candidates"] if c["cause"] == "memory_pressure")["fact_ids"]) == sorted(supporting)


async def test_control_markers_absent_from_every_byte_of_the_request(stand):
    alert = alert_payload(
        fingerprint="fp-MUST-NOT-LEAK",
        annotations={"summary": "the summary above", "test_marker": "MUST_NOT_REACH_MODEL"},
    )
    alert["labels"]["instance"] = "payments-1"
    await send_and_wait(stand.client, [alert], group_key="secret-group-key")

    raw = "\n".join(
        part for request in stand.model.chat_requests() for part in (request.content.decode(), str(request.headers), str(request.url))
    )
    leaked = [marker for marker in MARKERS if marker in raw]
    assert leaked == [], f"в запросе модели найдены служебные строки: {leaked}"


async def test_source_failure_reason_carries_no_secret(stand_factory):
    def unauthorized(request):
        import httpx

        return httpx.Response(401, json={"message": "401 Unauthorized"})

    stand = await stand_factory(gitlab_mode="live")
    net.set_transport_override("gitlab", __import__("httpx").MockTransport(unauthorized))
    _, card = await send_and_wait(stand.client)

    gitlab = {source["source"]: source for source in card["sources"]}["gitlab"]
    assert gitlab["status"] == "error" and "HTTP 401" in gitlab["reason"] and SECRET not in gitlab["reason"]
    sent = json.loads(stand.model.payloads()[0]["messages"][1]["content"])
    assert sent["sources"]["gitlab"]["status"] == "error" and SECRET not in json.dumps(sent)


@pytest.mark.parametrize(
    ("declared", "cause", "expected", "fragment"),
    [
        (None, "pipeline_failure", "pipeline", None),
        (None, "runner_failure", "pipeline", None),
        (None, "ci_config_error", "pipeline", None),
        (None, "dependency_timeout", "зависимость", None),
        (None, "memory_pressure", "ресурсы", None),
        (None, "memory_oom", "ресурсы", None),
        (None, "disk_pressure", "ресурсы", None),
        (None, "cpu_pressure", "ресурсы", None),
        (None, "deploy_config_error", "конфиг", None),
        ("Ресурсы", "cpu_pressure", "ресурсы", None),  # названный класс совпал — принимается
        ("network", "memory_pressure", None, "не соответствует причине"),
        ("依赖性", "memory_pressure", None, "не соответствует причине"),
        ("pipeline", "memory_pressure", None, "не соответствует причине"),
        (None, "leak_somewhere", None, "неизвестная причина"),
        (None, "pipeline", None, "неизвестная причина"),  # название класса — не код причины
    ],
)
def test_class_follows_the_cause_and_a_declared_class_must_agree(declared, cause, expected, fragment):
    answer = {"status": "ready", "cause": cause, "text": "Причина", "fact_ids": ["F1"]}
    if declared is not None:
        answer["class"] = declared
    outcome = evaluate(json.dumps(answer), {"F1", "F2"})
    if expected is None:
        assert outcome.status == STATUS_ERROR and fragment in outcome.explanation
    else:
        assert (outcome.status, outcome.hypothesis_class, outcome.cause) == (STATUS_READY, expected, cause)


def test_cause_must_be_a_known_string():
    for cause in (None, True, 1, ["memory_pressure"], "", "  "):
        raw = json.dumps({"status": "ready", "cause": cause, "text": "Причина", "fact_ids": ["F1"]})
        assert evaluate(raw, {"F1"}).status == STATUS_ERROR


async def test_warmup_loads_model_once_and_is_not_an_analysis_call(stand_factory):
    stand = await stand_factory(model_warmup=True)
    health = (await stand.client.get("/healthz")).json()
    assert health["worker"]["ready"] is True and health["model"]["loaded"] is True
    assert health["model"]["server_version"] == "0.9-test" and health["model"]["model"] == "test-model:1b-q4_K_M"

    _, card = await send_and_wait(stand.client)

    bodies = [json.loads(r.content) for r in stand.model.chat_requests()]
    assert bodies[0]["messages"][0]["content"] == "1", "первый вызов — прогрев, а не анализ"
    assert len(bodies) == 2 and card["status"] == "READY"
    assert card["model"]["version"] == "test-model:1b-q4_K_M"
    assert bodies[1]["options"] == {
        "temperature": 0.0, "num_predict": 400, "num_ctx": 4096, "seed": 42,
    }
    assert bodies[1]["keep_alive"] == "1h" and bodies[1]["format"] == "json" and bodies[1]["stream"] is False


async def test_warmup_reports_unavailable_model_without_blocking():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    net.set_transport_override("model", httpx.MockTransport(refuse))
    try:
        info = await warmup(Settings(_env_file=None, ollama_url="http://model.test"))
    finally:
        net.set_transport_override("model", None)
    assert info["loaded"] is False and info["server_version"] is None and info["model"] == "qwen2.5:3b-instruct"
    assert Settings(_env_file=None).model_warmup_timeout_s > Settings(_env_file=None).model_timeout_s


def test_model_is_switched_by_configuration_only():
    assert Settings(_env_file=None, ollama_model="qwen2.5:7b-instruct").ollama_model == "qwen2.5:7b-instruct"
    assert Settings(_env_file=None).ollama_model == "qwen2.5:3b-instruct"
