"""FR-08, FR-09, R-04, R-06: решение дежурного хранится отдельно и не меняет исходный ответ."""
from __future__ import annotations


from sqlalchemy import select

from app.models import Analysis
from tests.conftest import send_and_wait, webhook, alert_payload


async def _snapshot(stand, analysis_id: int) -> dict:
    async with stand.ctx.sessions() as session:
        row = (await session.execute(select(Analysis).where(Analysis.id == analysis_id))).scalar_one()
        return {
            "status": row.status,
            "raw_response": row.raw_response,
            "model_version": row.model_version,
            "published_at": row.published_at,
            "hypothesis": (row.hypothesis.hypothesis_class, row.hypothesis.text) if row.hypothesis else None,
        }


async def test_confirm_is_saved_with_time_and_keeps_original_response(stand):
    _, card = await send_and_wait(stand.client)
    before = await _snapshot(stand, card["id"])
    assert card["decision"] is None

    response = await stand.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "confirmed"})
    assert response.status_code == 200, response.text
    after_call = response.json()
    assert after_call["decision"]["result"] == "confirmed" and after_call["decision"]["decided_at"]
    assert {k: v for k, v in after_call.items() if k != "decision"} == {k: v for k, v in card.items() if k != "decision"}

    page = await second_page(stand, card["id"])
    assert "Подтверждена" in page.text and "Ожидает решения" not in page.text
    assert await _snapshot(stand, card["id"]) == before, "решение не меняет исходный ответ, класс и итог"


async def second_page(stand, analysis_id):
    return await stand.client.get(f"/alerts/{analysis_id}")


async def test_reject_replaces_earlier_choice(stand):
    _, card = await send_and_wait(stand.client)
    await stand.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "confirmed"})
    response = await stand.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "rejected"})

    assert response.json()["decision"]["result"] == "rejected"
    assert "Отклонена" in (await stand.client.get(f"/alerts/{card['id']}")).text


async def test_decision_persists_after_restart(stand_factory):
    first = await stand_factory()
    _, card = await send_and_wait(first.client)
    saved = (await first.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "confirmed"})).json()
    second = await stand_factory(keep_db=True)

    again = (await second.client.get(f"/api/alerts/{card['id']}")).json()
    assert again["decision"] == saved["decision"]
    assert again["hypothesis"] == saved["hypothesis"]


async def test_decision_rules(stand):
    _, card = await send_and_wait(stand.client)
    bad_value = await stand.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "maybe"})
    assert bad_value.status_code == 422
    unknown = await stand.client.post("/api/alerts/999999/decision", json={"decision": "confirmed"})
    assert unknown.status_code == 404

    stand.model.fail = "connect"
    failed = (await stand.client.post("/webhooks/alertmanager", json=webhook([alert_payload(fingerprint="7" * 16)]))).json()["items"][0]["id"]
    from tests.conftest import wait_terminal

    assert (await wait_terminal(stand.client, failed))["status"] == "ERROR"
    assert (await stand.client.post(f"/api/alerts/{failed}/decision", json={"decision": "confirmed"})).status_code == 409
    assert (await stand.client.get(f"/alerts/{failed}")).status_code == 200
    assert (await stand.client.get("/alerts/999999")).status_code == 404
