"""Webhook отвечает 503 при сбое сохранения подходящего алерта; повторная доставка завершает регистрацию."""
from __future__ import annotations

import app.webhook as ingress
from conftest import alert_payload, wait_terminal, webhook


async def test_partial_batch_failure_returns_503_and_redelivery_keeps_ids(stand, monkeypatch):
    real = ingress.register_one
    broken = {"times": 0}

    async def flaky(firing, sessions, settings):
        if firing.fingerprint == "b" * 16 and broken["times"] == 0:
            broken["times"] += 1
            raise RuntimeError("база временно недоступна")
        return await real(firing, sessions, settings)

    monkeypatch.setattr(ingress, "register_one", flaky)
    alerts = [
        alert_payload(fingerprint="a" * 16),
        alert_payload(fingerprint="b" * 16, alertname="DeployFailed"),
        alert_payload(fingerprint="c" * 16, status="resolved"),
    ]
    first = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts))
    assert first.status_code == 503, first.text
    body = first.json()["detail"]
    assert len(body["items"]) == 1 and body["items"][0]["created"] is True, "соседний элемент сохранён"
    assert [f["alertname"] for f in body["failed"]] == ["DeployFailed"]
    assert len(body["skipped"]) == 1, "resolved пропущен штатно и не считается сбоем"

    # База восстановилась: Alertmanager повторяет то же уведомление.
    monkeypatch.setattr(ingress, "register_one", real)
    second = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts))
    assert second.status_code == 200, second.text
    items = second.json()["items"]
    assert len(items) == 2 and second.json()["failed"] == []
    assert items[0]["id"] == body["items"][0]["id"] and items[0]["created"] is False, "прежний ID без повторного анализа"
    assert items[1]["created"] is True

    for item in items:
        assert (await wait_terminal(stand.client, item["id"]))["status"] == "READY"
    assert len(stand.model.chat_requests()) == 2, "каждый алерт обработан ровно один раз"
    assert len((await stand.client.get("/api/alerts")).json()) == 2


async def test_all_items_failing_gives_503_and_nothing_is_lost(stand, monkeypatch):
    real = ingress.register_one

    async def down(firing, sessions, settings):
        raise RuntimeError("база временно недоступна")

    monkeypatch.setattr(ingress, "register_one", down)
    alerts = [alert_payload(fingerprint="a" * 16), alert_payload(fingerprint="b" * 16)]
    first = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts))
    assert first.status_code == 503
    assert first.json()["detail"]["items"] == [] and len(first.json()["detail"]["failed"]) == 2
    assert (await stand.client.get("/api/alerts")).json() == []

    monkeypatch.setattr(ingress, "register_one", real)
    second = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts))
    assert second.status_code == 200 and all(item["created"] for item in second.json()["items"])


async def test_routinely_skipped_items_do_not_cause_503(stand):
    alerts = [alert_payload(status="resolved"), alert_payload(service="billing"), alert_payload(alertname="Other")]
    response = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts))
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [] and body["failed"] == [] and len(body["skipped"]) == 3
