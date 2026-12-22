"""model_check строит ровно тот же запрос, что приложение отправило для этой карточки (по структурированным полям)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

from app import net
from conftest import send_and_wait
from test_live_clients import GitLabStub, pipe

# Скрипт лежит в dev/, а не в пакете: загружаем его по пути.
_SPEC = importlib.util.spec_from_file_location("model_check", Path(__file__).resolve().parents[1] / "dev" / "model_check.py")
mc = importlib.util.module_from_spec(_SPEC)
sys.modules["model_check"] = mc
_SPEC.loader.exec_module(mc)


def sent_request(stand) -> dict:
    return json.loads(stand.model.chat_requests()[-1].content)


async def test_replay_card_request_is_identical(stand):
    _, card = await send_and_wait(stand.client)

    messages, keys = mc.card_input(card)
    assert messages == sent_request(stand)["messages"]
    assert keys == {fact["id"] for fact in card["facts"]}


async def test_live_gitlab_card_with_event_and_notes_is_identical(stand_factory):
    stub = GitLabStub(
        pipelines=[pipe(7, 6, status="failed")],
        jobs={7: [{"id": 70, "name": "deploy-prod", "status": "failed", "failure_reason": "script_failure"}]},
        traces={70: "Error: UPGRADE FAILED: PAYMENT_PORT=abc\nError: password=do-not-leak\nJOB status: failed"},
    )
    stand = await stand_factory(gitlab_mode="live")
    handler = stub.handler

    def route(request: httpx.Request) -> httpx.Response:
        # Список deploy недоступен: у источника появляется ограничение, оно должно попасть в запрос так же.
        return httpx.Response(503) if request.url.path.endswith("/deployments") else handler(request)

    net.set_transport_override("gitlab", httpx.MockTransport(route))
    _, card = await send_and_wait(stand.client)

    event_fact = next(fact for fact in card["facts"] if fact["source"] == "gitlab")
    assert event_fact["event"] == {
        "kind": "pipeline",
        "status": "failed",
        "detail": "pipeline #7 (main): failed; задание deploy-prod: failed, script_failure;"
                  " лог: Error: password=*** / JOB status: failed",
    }
    assert "do-not-leak" not in json.dumps(card) and "do-not-leak" not in json.dumps(sent_request(stand))
    assert mc.card_input(card)[0] == sent_request(stand)["messages"], "ограничения источника и поля события переданы так же"


def test_card_without_structured_event_is_refused_not_parsed():
    card = {
        "id": 5, "alert": {"alertname": "HighHttp5xx", "service": "payment"}, "reference_at": "2026-12-22T10:00:00Z",
        "sources": [],
        "facts": [{"id": "F1", "source": "gitlab", "period": "T−8м", "text": "pipeline: failed (T−8м) — x", "event": None}],
    }
    with pytest.raises(SystemExit, match="до миграции 0002"):
        mc.card_input(card)


def test_debug_cases_produce_numbered_facts():
    for name in mc.EXAMPLES:
        messages, keys = mc.example_input(name)
        assert keys == {f"F{i + 1}" for i in range(len(keys))}, name
