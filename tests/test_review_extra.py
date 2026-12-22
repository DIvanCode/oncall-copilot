"""Regression cases for 8a1a5ca. Run in this project's tests directory on isolated SQLite."""
import json
import re
from unittest.mock import AsyncMock

from app.llm.validate import evaluate
from conftest import alert_payload, running_app, send_and_wait, webhook


async def test_db_failure_is_retryable(monkeypatch, stand):
    import app.webhook as ingress
    monkeypatch.setattr(ingress, "register_one", AsyncMock(side_effect=RuntimeError("test DB failure")))
    response = await stand.client.post("/webhooks/alertmanager", json=webhook([alert_payload()]))
    assert 500 <= response.status_code < 600, response.text


async def test_history_does_not_claim_live_data():
    async with running_app(prometheus_mode="replay") as first:
        _, card = await send_and_wait(first.client)
    async with running_app(keep_db=True, prometheus_mode="live") as second:
        result = await second.client.get(f"/alerts/{card['id']}")
        assert result.status_code == 200
        plain = re.sub("<[^>]+>", "", result.text)
        assert "Режимы источников: Prometheus=live" not in plain
        assert "replay" in plain


def test_non_string_hypothesis_is_invalid():
    raw = json.dumps({"status":"ready","text":["oops"],"class":"resources","fact_ids":["F1"]})
    result = evaluate(raw, {"F1"})
    assert result.status == "ERROR", result
