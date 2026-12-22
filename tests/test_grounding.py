"""Проверка обоснования: подтверждают ли процитированные факты причину модели (повторное ревью 2f2140a).

Четыре обязательных отладочных случая: нормальный диск при высокой памяти, нормальные ресурсы
при тайм-аутах банка, одна старая отменённая сборка при свежих OOM, только 5xx без прямых признаков.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.config import STATUS_ERROR, STATUS_READY
from app.llm import grounding as g
from app.llm.causes import CAUSES
from app.llm.validate import evaluate
from app.facts import FactDraft
from conftest import send_and_wait

T = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def metric(key: str, value: float, window: str = "15m", estimate: bool = False) -> FactDraft:
    return FactDraft(source="prometheus", time_label=f"[T−{window[:-1]}м, T]", text="", metric=key, value=value,
                     unit="%", window=window, estimate=estimate, key=f"{key}@{window}")


def event(kind: str, status: str, detail: str, minutes_ago: float, finished: bool = True) -> FactDraft:
    moment = T - timedelta(minutes=minutes_ago)
    return FactDraft(source="gitlab", time_label=f"T−{minutes_ago}м", text="", kind=kind, status=status, detail=detail,
                     observed_at=moment, created_at=moment, finished_at=moment if finished else None, key=f"{kind}#{minutes_ago}")


def check(cause: str, drafts: list[FactDraft]):
    return g.check(cause, [d.key for d in drafts], {d.key: d for d in drafts}, T)


def test_high_memory_with_normal_disk_is_supported_and_disk_is_not_named():
    memory, oom, disk, five_xx = (metric("memory_limit_used_pct", 99), metric("oom_kills", 2.36, estimate=True),
                                  metric("disk_limit_used_pct", 45), metric("http_5xx_pct", 13))
    result = check("memory_pressure", [memory, disk, oom, five_xx])
    assert result.status == g.SUPPORTED
    assert result.supports == [memory.key, oom.key], "сопутствующие OOM подтверждают давление памяти"
    assert result.unrelated == [disk.key, five_xx.key], "диск 45% и 5xx к давлению памяти не относятся"
    text = result.text
    assert "Память payment почти достигает лимита" in text and "99 %" in text
    assert "диск" not in text.lower() and "утеч" not in text.lower()
    assert "оценка прироста ≈2,36" in text and "2,36" in text, "дробная оценка не выдаётся за точное число"


def test_disk_45_cannot_support_disk_pressure():
    disk = metric("disk_limit_used_pct", 45)
    result = check("disk_pressure", [disk])
    assert result.status == g.CONTRADICTED
    assert result.contradictions == [{"id": disk.key, "reason": "disk_limit_used_pct за окно 15m — 45 %, ниже порога 85"}]
    assert "Давление на диск" in result.summary() and result.text is None


def test_normal_resources_with_bank_timeouts():
    bank = metric("bank_api_timeout_pct", 38)
    long_bank = metric("bank_api_timeout_pct", 9, "60m")
    normal = [metric("memory_limit_used_pct", 60), metric("disk_limit_used_pct", 45), metric("cpu_pct", 28)]
    supported = check("dependency_timeout", [bank, long_bank, *normal])
    assert supported.status == g.SUPPORTED and "38 %" in supported.text and "9 %" in supported.text
    assert supported.unrelated == [d.key for d in normal]
    # Та же совокупность фактов не подтверждает давление ресурсов.
    assert check("memory_pressure", [metric("memory_limit_used_pct", 60)]).status == g.CONTRADICTED


def test_old_canceled_build_with_fresh_oom():
    old_build = event("pipeline", "canceled", "Сборка отменена пользователем", 50)
    fresh_oom = metric("oom_kills", 3)
    assert check("memory_oom", [fresh_oom, old_build]).status == g.SUPPORTED
    rejected = check("runner_failure", [old_build])
    assert rejected.status == g.CONTRADICTED and "раньше 15 минут" in rejected.contradictions[0]["reason"]
    rejected_generic = check("pipeline_failure", [old_build])
    assert rejected_generic.status == g.CONTRADICTED, "старая отменённая сборка не подтверждает сбой pipeline"


def test_only_5xx_does_not_support_any_cause():
    facts = [metric("http_5xx_pct", 9), metric("p95_ms", 700)]
    for cause in ("memory_pressure", "disk_pressure", "cpu_pressure", "dependency_timeout", "memory_oom"):
        assert check(cause, facts).status == g.UNSUPPORTED, cause
    assert "не относится к причине" in check("memory_pressure", facts).summary()


def test_event_freshness_and_keywords():
    deploy = event("deploy", "failed", "Значение PAYMENT_PORT=abc не преобразуется в целое число", 7)
    supported = check("deploy_config_error", [deploy])
    assert supported.status == g.SUPPORTED
    assert supported.text == ("Deploy упал из-за значения настройки (за 7 минут до T): "
                              "Значение PAYMENT_PORT=abc не преобразуется в целое число.")
    assert check("runner_failure", [deploy]).status == g.CONTRADICTED, "в описании нет runner"
    runner = event("pipeline", "failed", "Задание не запущено, у runner отсутствует связь с координатором", 8)
    assert check("runner_failure", [runner]).status == g.SUPPORTED
    assert check("ci_config_error", [runner]).status == g.CONTRADICTED
    unfinished = event("pipeline", "failed", "runner failed", 3, finished=False)
    assert check("runner_failure", [unfinished]).status == g.CONTRADICTED
    successful = event("deploy", "success", "ok", 5)
    assert check("pipeline_failure", [successful]).status == g.CONTRADICTED
    # Упавшее событие относится к сбою в пределах часа; отменённое — только пока отмена свежая.
    assert check("runner_failure", [event("pipeline", "failed", "runner failed", 40)]).status == g.SUPPORTED
    assert check("runner_failure", [event("pipeline", "failed", "runner failed", 61)]).status == g.CONTRADICTED
    assert check("pipeline_failure", [event("pipeline", "canceled", "отменена", 10)]).status == g.SUPPORTED
    assert check("pipeline_failure", [event("pipeline", "canceled", "отменена", 16)]).status == g.CONTRADICTED
    long_build = event("pipeline", "failed", "runner failed", 2)
    long_build.created_at = T - timedelta(minutes=40)
    assert check("runner_failure", [long_build]).status == g.SUPPORTED, "свежесть по завершению, не по созданию"


@pytest.mark.parametrize(("value", "word"), [(105, "превышает лимит"), (100, "достигает лимита"),
                                             (99, "почти достигает лимита"), (87, "близка к лимиту")])
def test_limit_word_distinguishes_close_reached_exceeded(value, word):
    assert g.limit_word(value) == word


def test_declared_class_must_match_cause():
    raw = json.dumps({"status": "ready", "class": "pipeline", "cause": "memory_pressure", "text": "x", "fact_ids": ["F1"]})
    outcome = evaluate(raw, {"F1"})
    assert outcome.status == STATUS_ERROR and "не соответствует причине" in outcome.explanation
    assert all(cause.hypothesis_class in {"pipeline", "зависимость", "ресурсы", "конфиг"} for cause in CAUSES.values())


def test_metric_rules_match_by_meaning_not_exact_key():
    memory = metric("memory_limit_used_pct", 90)
    memory.metric = "heap_used_pct"
    assert check("memory_pressure", [memory]).status == g.UNSUPPORTED, "нет ключевого слова — не та метрика"
    memory.metric = "pod_memory_usage_pct"
    assert check("memory_pressure", [memory]).status == g.SUPPORTED
    timeouts = metric("db_connection_timeouts_pct", 12)
    assert check("dependency_timeout", [timeouts]).status == g.SUPPORTED


def write_example(path, data) -> str:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def ids_by_metric(card: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for fact in card["facts"]:
        if fact["source"] == "prometheus":
            out.setdefault(fact["metric"], []).append(fact["id"])
    return out


CARDFILE = {
    "alertname": "HighHttp5xx", "service": "payment",
    "prometheus": {
        "15m": {"http_5xx_pct": 13, "p95_ms": 1250, "bank_api_timeout_pct": 1, "oom_kills": 2.36, "cpu_pct": 30,
                "memory_limit_used_pct": 99, "disk_limit_used_pct": 45},
        "60m": {"http_5xx_pct": 4, "p95_ms": 840, "bank_api_timeout_pct": 0.67, "oom_kills": 4.06, "cpu_pct": 27,
                "memory_limit_used_pct": 99, "disk_limit_used_pct": 45}},
    "gitlab": [],
}


async def test_card_like_33_publishes_only_verified_claims(stand_factory, tmp_path):
    stand = await stand_factory(replay_file=write_example(tmp_path / "card33.json", CARDFILE))
    posted = (await stand.client.post("/webhooks/alertmanager", json=__import__("conftest").webhook([__import__("conftest").alert_payload()]))).json()["items"][0]
    # Модель ссылается на память, диск и OOM и пишет про диск — как в карточке 33.
    stand.model.reply = json.dumps({
        "status": "ready", "class": "resources", "cause": "memory_pressure",
        "text": "Исчерпание ресурсов: память и диск превышают лимиты.", "fact_ids": [],
    })
    # ID становятся известны после сбора фактов: подставляем их в ответ по фактическому запросу.
    original = stand.model.handler

    def handler(request):
        if request.url.path == "/api/chat":
            sent = json.loads(request.content)
            facts = json.loads(sent["messages"][1]["content"])["facts"]
            by_metric = {}
            for fact in facts:
                by_metric.setdefault(fact.get("metric"), []).append(fact["id"])
            stand.model.reply = json.dumps({
                "status": "ready", "class": "resources", "cause": "memory_pressure",
                "text": "Исчерпание ресурсов: память и диск превышают лимиты.",
                "fact_ids": by_metric["memory_limit_used_pct"] + by_metric["disk_limit_used_pct"] + by_metric["oom_kills"],
            })
        return original(request)

    import httpx
    from app import net
    net.set_transport_override("model", httpx.MockTransport(handler))

    from conftest import wait_terminal
    card = await wait_terminal(stand.client, posted["id"])
    assert card["status"] == STATUS_READY, card
    text = card["hypothesis"]["text"]
    assert "диск" not in text.lower() and "99 %" in text and "2,36" in text
    assert card["hypothesis"]["text_source"] == "facts" and card["hypothesis"]["cause"] == "memory_pressure"
    ids = ids_by_metric(card)
    assert set(card["hypothesis"]["fact_ids"]) == set(ids["memory_limit_used_pct"] + ids["oom_kills"]), "ссылки — только подтверждающие факты"
    grounding = card["grounding"]
    assert grounding["status"] == "supported" and sorted(grounding["unrelated"]) == sorted(ids["disk_limit_used_pct"])
    assert card["model_answer"]["text"] == "Исчерпание ресурсов: память и диск превышают лимиты.", "исходная формулировка сохранена"
    assert card["model_answer"]["class"] == "ресурсы" and card["model_answer"]["cause"] == "memory_pressure"
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Текст собран на сервере из фактов" in page and "Проверка обоснования" in page
    assert "Формулировка модели — исходная" in page and "диск превышают лимиты" in page, "исходный текст показан, а не переписан"
    async with stand.ctx.sessions() as session:
        raw = (await session.execute(__import__("sqlalchemy").text("select raw_response from analyses where id = :id"), {"id": card["id"]})).scalar_one()
    assert json.loads(raw)["text"] == "Исчерпание ресурсов: память и диск превышают лимиты.", "сырой ответ сохранён дословно"


async def test_contradicted_explanation_is_not_published(stand_factory, tmp_path):
    stand = await stand_factory(replay_file=write_example(tmp_path / "card33.json", CARDFILE))
    item = (await stand.client.post("/webhooks/alertmanager", json=__import__("conftest").webhook([__import__("conftest").alert_payload()]))).json()["items"][0]
    from conftest import wait_terminal
    from app import net
    import httpx
    original = stand.model.handler

    def handler(request):
        if request.url.path == "/api/chat":
            facts = json.loads(json.loads(request.content)["messages"][1]["content"])["facts"]
            disk = [f["id"] for f in facts if f.get("metric") == "disk_limit_used_pct"]
            stand.model.reply = json.dumps({"status": "ready", "class": "resources", "cause": "disk_pressure",
                                            "text": "Диск payment переполнен.", "fact_ids": disk})
        return original(request)

    net.set_transport_override("model", httpx.MockTransport(handler))
    card = await wait_terminal(stand.client, item["id"])
    assert card["status"] == STATUS_ERROR and card["hypothesis"] is None
    assert "не подтверждается фактами" in card["explanation"] and "Давление на диск" in card["explanation"]
    assert card["grounding"]["status"] == "contradicted" and "45 %" in card["grounding"]["contradictions"][0]["reason"]
    assert card["model_answer"]["class"] == "ресурсы" and card["model_answer"]["text"] == "Диск payment переполнен."
    assert card["facts"], "факты сохранены"
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Проверка обоснования" in page and "Диск payment переполнен." in page and "Подтвердить" not in page


async def test_historical_card_without_grounding_renders_as_before(stand_factory):
    stand = await stand_factory()
    _, card = await send_and_wait(stand.client)
    # Карточка, созданная до миграции 0003: у гипотезы нет причины и проверки обоснования.
    async with stand.ctx.sessions() as session, session.begin():
        from sqlalchemy import text
        await session.execute(text("update analyses set grounding = null, model_class = null where id = :id"), {"id": card["id"]})
        await session.execute(text("update hypotheses set cause = null, text_source = null where analysis_id = :id"), {"id": card["id"]})
    old = (await stand.client.get(f"/api/alerts/{card['id']}")).json()
    assert old["grounding"] is None and old["model_answer"] is None and old["hypothesis"]["cause"] is None
    page = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "Текст собран на сервере" not in page and "Проверка обоснования" not in page and old["hypothesis"]["text"] in page
