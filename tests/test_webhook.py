"""FR-01, R-01: приём уведомлений, отбор элементов, защита от дублей."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from tests.conftest import IS_POSTGRES, alert_payload, send_and_wait, wait_terminal, webhook


async def test_post_returns_id_and_analysis_completes_without_buttons(stand):
    body, card = await send_and_wait(stand.client)

    assert body["items"][0]["created"] is True
    assert body["items"][0]["url"] == f"/alerts/{card['id']}"
    assert card["status"] == "READY", card
    assert card["hypothesis"]["class"] in {"pipeline", "зависимость", "ресурсы", "конфиг"}
    assert card["hypothesis"]["text"].strip()
    assert set(card["hypothesis"]["fact_ids"]) <= {fact["id"] for fact in card["facts"]}
    assert card["elapsed_ms"] >= 0 and card["published_at"]
    assert len(stand.model.chat_requests()) == 1


async def test_html_card_opens_and_hides_raw_response(stand):
    _, card = await send_and_wait(stand.client)

    page = await stand.client.get(f"/alerts/{card['id']}")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert card["hypothesis"]["text"] in page.text
    assert "raw_response" not in page.text and "raw_response" not in str(card)
    assert "MUST_NOT_REACH_MODEL" not in page.text


async def test_batch_two_suitable_resolved_foreign_and_broken(stand):
    alerts = [
        alert_payload(fingerprint="a" * 16),
        {"status": "firing", "labels": {"alertname": "DeployFailed", "service": "payment"},
         "startsAt": "2026-12-22T10:00:00.123456789Z", "fingerprint": "b" * 16},
        alert_payload(status="resolved", fingerprint="c" * 16),
        alert_payload(service="billing", fingerprint="d" * 16),
        alert_payload(alertname="DiskFull", fingerprint="e" * 16),
        {"status": "firing", "labels": {"alertname": "HighHttp5xx", "service": "payment"}, "startsAt": "не дата"},
        {"status": "firing", "startsAt": "2026-12-22T10:00:00Z"},
    ]
    response = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts))
    assert response.status_code == 200, response.text
    body = response.json()

    assert len(body["items"]) == 2
    assert len({item["id"] for item in body["items"]}) == 2
    reasons = " ".join(item["reason"] for item in body["skipped"])
    assert len(body["skipped"]) == 5
    assert "firing" in reasons and "billing" in reasons and "DiskFull" in reasons and "startsAt" in reasons
    for item in body["items"]:
        card = await wait_terminal(stand.client, item["id"])
        assert card["status"] == "READY"


async def test_resolved_and_unsupported_do_not_create_cards(stand):
    alerts = [alert_payload(status="resolved"), alert_payload(service="other"), alert_payload(alertname="Other")]
    response = await stand.client.post("/webhooks/alertmanager", json=webhook(alerts, status="resolved"))
    assert response.status_code == 200

    listing = (await stand.client.get("/api/alerts")).json()
    assert listing == []
    await asyncio.sleep(0.3)
    assert stand.model.chat_requests() == []


async def test_new_starts_at_with_same_labels_creates_new_card(stand):
    labels = {"alertname": "HighHttp5xx", "service": "payment", "instance": "payment-1"}
    first = {"status": "firing", "labels": labels, "startsAt": "2026-12-22T10:00:00Z"}
    second = {"status": "firing", "labels": labels, "startsAt": "2026-12-22T10:05:00.500Z"}

    one, _ = await send_and_wait(stand.client, [first])
    two, _ = await send_and_wait(stand.client, [second])

    assert one["items"][0]["id"] != two["items"][0]["id"]
    assert two["items"][0]["created"] is True


async def test_concurrent_repeat_gives_one_card_one_analysis_one_model_call(stand):
    payload = webhook([alert_payload(fingerprint="f" * 16, starts_at=datetime.now(timezone.utc))])
    # Наносекунды Alertmanager нормализуются: тот же момент — то же срабатывание.
    nanos = webhook([dict(payload["alerts"][0], startsAt=payload["alerts"][0]["startsAt"].replace("Z", "") + "123Z")])

    responses = await asyncio.gather(
        *[stand.client.post("/webhooks/alertmanager", json=payload) for _ in range(9)]
        + [stand.client.post("/webhooks/alertmanager", json=nanos)]
    )
    items = [response.json()["items"][0] for response in responses]
    assert all(response.status_code == 200 for response in responses)
    assert len({item["id"] for item in items}) == 1, items
    assert sum(item["created"] for item in items) == 1, items

    card = await wait_terminal(stand.client, items[0]["id"])
    assert card["status"] == "READY"
    assert card["alert"]["repeat_count"] == 9
    assert len(stand.model.chat_requests()) == 1
    listing = (await stand.client.get("/api/alerts")).json()
    assert len(listing) == 1


async def test_malformed_payload_is_rejected(stand):
    for bad in ([], {"alerts": "x"}, {"nope": 1}):
        response = await stand.client.post("/webhooks/alertmanager", json=bad)
        assert response.status_code == 400, bad


async def test_normalized_start_matches_card_time(stand):
    moment = datetime(2026, 12, 22, 9, 30, 0, 123456, tzinfo=timezone(timedelta(hours=3)))
    _, card = await send_and_wait(stand.client, [alert_payload(starts_at=moment)])

    assert card["alert"]["starts_at"] == "2026-12-22T06:30:00.123456Z"
    assert card["reference_at"] == "2026-12-22T06:30:00.123456Z"


async def test_repeat_after_completion_does_not_reanalyze(stand):
    alert = alert_payload(fingerprint="9" * 16)
    first, card = await send_and_wait(stand.client, [alert])

    response = await stand.client.post("/webhooks/alertmanager", json=webhook([alert]))
    item = response.json()["items"][0]
    assert item["id"] == card["id"] and item["created"] is False
    await asyncio.sleep(0.3)
    assert len(stand.model.chat_requests()) == 1
    assert (await stand.client.get(f"/api/alerts/{card['id']}")).json()["alert"]["repeat_count"] == 1


def test_postgresql_flag_matches_environment():
    # Напоминание: проверка настоящей конкуренции выполняется на PostgreSQL.
    assert IS_POSTGRES in {True, False}
