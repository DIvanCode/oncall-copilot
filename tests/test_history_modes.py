"""Готовая карточка показывает режимы и версию модели, сохранённые при анализе, а не текущие настройки."""
from __future__ import annotations

import re

from conftest import alert_payload, send_and_wait, webhook


def plain(html: str) -> str:
    return re.sub("<[^>]+>", "", html)


async def test_finished_card_keeps_modes_and_model_after_configuration_changes(stand_factory):
    first = await stand_factory(prometheus_mode="replay", gitlab_mode="replay", ollama_model="test-model:1b")
    first.model.version = "qwen2.5:3b-instruct-q4_K_M"
    _, card = await send_and_wait(first.client)
    assert card["model"]["version"] == "qwen2.5:3b-instruct-q4_K_M"

    second = await stand_factory(keep_db=True, prometheus_mode="live", gitlab_mode="off", ollama_model="other-model:9b")

    again = (await second.client.get(f"/api/alerts/{card['id']}")).json()
    assert again == {**card, "elapsed_ms": again["elapsed_ms"]}
    assert [(s["source"], s["mode"]) for s in again["sources"]] == [("prometheus", "replay"), ("gitlab", "replay"), ("loki", "off")]
    assert again["model"]["version"] == "qwen2.5:3b-instruct-q4_K_M"
    page = plain((await second.client.get(f"/alerts/{card['id']}")).text)
    assert "Prometheus=live" not in page and "Текущие режимы источников" not in page
    assert "replay" in page and "qwen2.5:3b-instruct-q4_K_M" in page and "other-model" not in page
    index = plain((await second.client.get("/")).text)
    assert "Текущие режимы источников: Prometheus=live" in index, "текущая конфигурация остаётся на главной"


async def test_active_analysis_does_not_show_unpolled_sources_as_available(stand_factory):
    stand = await stand_factory(worker_enabled=False)
    item = (await stand.client.post("/webhooks/alertmanager", json=webhook([alert_payload()]))).json()["items"][0]
    card = (await stand.client.get(f"/api/alerts/{item['id']}")).json()
    assert card["status"] == "RECEIVED" and card["sources"] == [] and card["limitations"] == []
    page = plain((await stand.client.get(f"/alerts/{item['id']}")).text)
    assert "Доступен" not in page and "=live" not in page and "=replay" not in page
    assert "появятся после сбора фактов" in page


async def test_card_page_shows_window_table_cited_values_and_no_current_modes(stand):
    _, card = await send_and_wait(stand.client)
    page = await stand.client.get(f"/alerts/{card['id']}")
    html = page.text
    assert html.count("<td class=\"num\"><span id=\"F") >= 8, "каждое значение метрики лежит в своей ячейке таблицы"
    assert "Число завершений по OOM" in html and "раз</span>" not in html and "OOM-kill" not in html
    for fact_id in card["hypothesis"]["fact_ids"]:
        cited = next(f for f in card["facts"] if f["id"] == fact_id)
        assert cited["text"] in html and f'href="#{fact_id}"' in html, "значение процитированного факта рядом с выводом"
    assert "<details" in html and "Время обработки и отсчёта окон" in html
    assert "Текущие режимы источников" not in html
