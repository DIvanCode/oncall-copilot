"""Демонстрации On-call Copilot: одна команда — один сценарий. Python 3.10+, только стандартная библиотека.

Работает против compose-стенда (stand/docker-compose.yml). Каждая команда самодостаточна: она сама
перезапускает сервис с нужным профилем, проверяет свой результат и в конце возвращает конфигурацию
стенда из stand/.env. Успех команды не зависит от того, какая команда была قبل неё. База и карточки
сохраняются (том PostgreSQL не трогается).

    python dev/demo.py status                 # состояние стенда, режимы источников, последние карточки
    python dev/demo.py ready                  # d01 + локальная модель → READY, гипотеза со ссылками на факты
    python dev/demo.py error                  # d01 + модель отключена → ERROR, факты сохранены
    python dev/demo.py insufficient           # d05 + модель → INSUFFICIENT, пробел и следующий шаг
    python dev/demo.py repeat                 # десять одинаковых webhook одновременно → одна карточка
    python dev/demo.py source-failure         # факты памяти с OOM + отказ GitLab; модель работает
    python dev/demo.py live --scenario memory --onset-min 20 [--accept]   # алерт через Prometheus → Alertmanager
    python dev/demo.py decision               # две новые карточки: одну подтвердить, другую отклонить
    python dev/demo.py restart                # перезапуск сервиса: карточка читается по прежнему URL
    python dev/demo.py tests                  # pytest (SQLite; TEST_DATABASE_URL — одноразовая база PostgreSQL)

Коды возврата: 0 — всё сошлось; 1 — получен не тот итог; 2 — не доставилось или не завершилось.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAND = ROOT / "stand"
COMPOSE = ["docker", "compose", "-f", str(STAND / "docker-compose.yml"), "--project-directory", str(STAND)]
BASE = "http://127.0.0.1:8000"
TERMINAL = {"READY", "INSUFFICIENT", "ERROR"}

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")

# Локальный стенд не ходит через системный прокси (в Windows он берётся из реестра).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
urllib.request.urlopen = OPENER.open


class DemoError(Exception):
    """Показ не удался. code: 1 — не тот итог, 2 — не доставилось или не завершилось."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    print(f"[demo] {message}", flush=True)


def call(base: str, path: str, body: dict | None = None, timeout: float = 15):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        base + path, data=data, headers={"Content-Type": "application/json"}, method="POST" if body else "GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise DemoError(f"{path}: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:300]}") from exc


def compose(*args: str, **env: str) -> None:
    subprocess.run(
        COMPOSE + list(args), check=True, cwd=str(STAND), env={**os.environ, **env},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def wait_healthy(base: str, timeout: float = 360.0) -> dict:
    """Ждёт базу и готовности обработчика: модель загружена с диска (с холодного HDD — больше минуты)."""
    started = time.monotonic()
    deadline = started + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=3) as response:
                data = json.load(response)
                if data.get("status") == "ok" and data["worker"].get("ready"):
                    log(f"сервис готов за {time.monotonic() - started:.1f} с; модель "
                        + ("загружена" if data["model"].get("loaded") else "НЕ отвечает"))
                    return data
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(1)
    raise DemoError(f"сервис не стал готовым за {timeout:g} с")


@contextmanager
def profile(**env: str):
    """Профиль показа: перезапускает copilot с явными переменными, в конце возвращает стендовую конфигурацию."""
    compose("up", "-d", "--wait", "copilot", **env)
    wait_healthy(BASE)
    try:
        yield
    finally:
        compose("up", "-d", "--wait", "copilot")  # только stand/.env


def cards(base: str) -> list[dict]:
    return call(base, "/api/alerts")


def wait_terminal(base: str, card_id: int, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        card = call(base, f"/api/alerts/{card_id}")
        if card["status"] in TERMINAL:
            return card
        time.sleep(0.5)
    raise DemoError(f"карточка {card_id} не достигла конечного состояния за {timeout:g} с (статус {card['status']})")


def firing(alertname: str = "HighHttp5xx", starts_at: str | None = None) -> dict:
    """Учебный firing-алерт с уникальным fingerprint: каждое срабатывание — новая карточка."""
    return {
        "status": "firing",
        "labels": {"service": "payment", "alertname": alertname},
        "startsAt": starts_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": uuid.uuid4().hex[:16],
        "annotations": {"test_marker": "MUST_NOT_REACH_MODEL"},
    }


def journal(card: dict) -> dict:
    """Журнал показа: итог, время webhook → карточка, режимы источников, модель, класс, факты."""
    sources = ", ".join(f"{s['title']}={s['status']}/{s['mode']}" for s in card["sources"])
    if card["model"]:
        model = card["model"]["version"]
    else:
        model = "не ответила" if card["facts"] else "не вызывалась"
    hyp = card["hypothesis"]["class"] if card["hypothesis"] else "—"
    log(f"карточка {BASE}/alerts/{card['id']}: {card['status']} за {card['elapsed_ms']} мс от webhook до публикации"
        f" | класс: {hyp} | фактов: {len(card['facts'])} | повторов: {card['alert']['repeat_count']}"
        f" | модель: {model}")
    log(f"режимы источников: {sources}")
    for item in card["limitations"]:
        log(f"ограничение: {item}")
    cited = {fact["id"]: fact["text"] for fact in card["facts"]}
    if card["hypothesis"]:
        log(f"гипотеза: {card['hypothesis']['text']}")
        for fact_id in card["hypothesis"]["fact_ids"]:
            log(f"  {fact_id}: {cited.get(fact_id, '?')}")
    elif card["explanation"]:
        log(f"пояснение: {card['explanation']}")
        if card["missing"]:
            log(f"  не хватает: {card['missing']}")
        if card["next_step"]:
            log(f"  дальше: {card['next_step']}")
    grounding = card.get("grounding")
    if grounding:
        # Результат проверки обоснования — отдельно от проверки класса.
        detail = "; ".join(f"{item['id']} — {item['reason']}" for item in grounding["contradictions"])
        log(f"проверка обоснования: {grounding['status']} — причина «{grounding['title']}»,"
            f" подтверждают {', '.join(grounding['supports']) or '—'}"
            + (f"; противоречат: {detail}" if detail else "")
            + (f"; не относятся: {', '.join(grounding['unrelated'])}" if grounding["unrelated"] else ""))
        model = card.get("model_answer")
        if model:
            log(f"исходная формулировка модели ({model['class']}, {model['cause']}): {model['text']}")
    return card


def smoke(expect: str, alert: str = "HighHttp5xx") -> int:
    """Комплектный smoke.py; возвращает ID карточки из его собственно вывода («Card: …/alerts/N»)."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "dev" / "smoke.py"), "--base", BASE, "--expect", expect, "--alert", alert],
        capture_output=True, text=True, encoding="utf-8",
    )
    print(result.stdout.rstrip())
    if result.returncode != 0:
        print(result.stderr.rstrip())
        raise DemoError(f"smoke.py --expect {expect}: {result.returncode}", code=1)
    found = re.search(r"/alerts/(\d+)", result.stdout)
    if not found:
        raise DemoError("smoke.py не напечатал адрес карточки")
    return int(found.group(1))


def cmd_status(_: str, __: argparse.Namespace) -> None:
    health = wait_healthy(BASE)
    log(f"режимы источников: {health['sources']}")
    log(f"модель: {health['model']['model']} на {health['model']['url']} — "
        + ("загружена" if health["model"].get("loaded") else "НЕ отвечает"))
    log(f"обработчик: {health['worker']}")
    for card in cards(BASE)[:10]:
        log(f"#{card['id']} {card['alertname']} {card['status']} {card['elapsed_ms']} мс {BASE}/alerts/{card['id']}")


def cmd_ready(_: str, __: argparse.Namespace) -> None:
    with profile(PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d01.json"):
        journal(call(BASE, f"/api/alerts/{smoke('READY')}"))


def cmd_error(_: str, __: argparse.Namespace) -> None:
    with profile(PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d01.json",
                 OLLAMA_URL="http://127.0.0.1:9"):
        journal(call(BASE, f"/api/alerts/{smoke('ERROR')}"))


def cmd_insufficient(_: str, __: argparse.Namespace) -> None:
    with profile(PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d05.json"):
        journal(call(BASE, f"/api/alerts/{smoke('INSUFFICIENT')}"))


def cmd_repeat(_: str, __: argparse.Namespace) -> None:
    """Дедупликация проверяется независимо от итога анализа: 10 запросов, 1 ID, 1 создание, 9 повторов, 1 обработка."""
    with profile(PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d01.json"):
        processed = wait_healthy(BASE)["worker"]["processed"]
        alert = firing()
        payload = {"version": "4", "status": "firing", "alerts": [alert]}
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as workers:
            responses = list(workers.map(lambda _: call(BASE, "/webhooks/alertmanager", payload, timeout=30), range(10)))
        items = [response["items"][0] for response in responses]
        ids = {item["id"] for item in items}
        created = [item for item in items if item["created"]]
        if len(ids) != 1 or len(created) != 1:
            raise DemoError(f"10 одинаковых уведомлений дали ID {sorted(ids)}, создано {len(created)}", code=1)
        card_id = items[0]["id"]
        log(f"10 одновременных уведомлений → один ID {card_id}, создано 1, повторов 9")
        card = wait_terminal(BASE, card_id)
        # /api/alerts возвращает только 50 последних карточек. Проверяем именно
        # это срабатывание по ответам webhook и ID, даже если список заполнен.
        after_processed = call(BASE, "/healthz")["worker"]["processed"]
        if card["id"] != card_id or card["alert"]["repeat_count"] != 9 or after_processed - processed != 1:
            raise DemoError(
                f"дедупликация: повторов {card['alert']['repeat_count']}, ID {card_id}, "
                f"обработок +{after_processed - processed}", code=1)
        log("обработка запущена один раз; вторая карточка не создана (итог анализа на это не влияет)")
        journal(card)


def cmd_source_failure(_: str, __: argparse.Namespace) -> None:
    """Факты памяти с OOM (d01) + отказ GitLab; модель доступна. Итог показывает фактический ответ модели."""
    with profile(PROMETHEUS_MODE="replay", REPLAY_FILE="/app/dev/d01.json", GITLAB_MODE="live", GITLAB_TOKEN=""):
        item = call(BASE, "/webhooks/alertmanager", {"version": "4", "status": "firing", "alerts": [firing()]})["items"][0]
        card = journal(wait_terminal(BASE, item["id"]))
        sources = {source["source"]: source for source in card["sources"]}
        if sources["gitlab"]["status"] != "error":
            raise DemoError(f"GitLab не отмечен недоступным: {sources['gitlab']}", code=1)
        metrics = [fact["metric"] for fact in card["facts"] if fact["source"] == "prometheus"]
        for needed in ("memory_limit_used_pct", "oom_kills"):
            if needed not in metrics:
                raise DemoError(f"факты Prometheus потеряны: нет {needed}", code=1)
        if not card["model"] or card["model"]["version"] is None:
            raise DemoError("модель не вызвана", code=1)
        log(f"модель вызвана ({card['model']['version']}), сведения Prometheus сохранены ({len(metrics)} метрик),"
            f" GitLab недоступен: {sources['gitlab']['reason']} | фактический итог: {card['status']}")


# Ожидаемый итог живого показа по сценарию стенда: тип алерта и класс.
LIVE_EXPECT = {
    "baseline": ("HighHttp5xx", None),
    "memory": ("HighHttp5xx", "ресурсы"),
    "cpu": ("HighHttp5xx", "ресурсы"),
    "disk": ("HighHttp5xx", "ресурсы"),
    "bank": ("HighHttp5xx", "зависимость"),
    "runner": ("DeployFailed", "pipeline"),
    "helm": ("DeployFailed", "конфиг"),
}
# GitLab в режиме replay отвечает примером из dev/, подобранным под сценарий.
REPLAY_FOR = {"baseline": "d01", "memory": "d01", "cpu": "d01", "disk": "d01", "bank": "d03",
              "runner": "d02", "helm": "d04"}


def cmd_live(_: str, args: argparse.Namespace) -> None:
    """Живая доставка: генератор → Prometheus → Alertmanager → webhook. Доставка и диагноз различаются."""
    alertname, expected_class = LIVE_EXPECT[args.scenario]
    if args.alertname and args.alertname != alertname:
        alertname = args.alertname
    with profile(PROMETHEUS_MODE="live", GITLAB_MODE=args.gitlab,
                 REPLAY_FILE=f"/app/dev/{REPLAY_FOR.get(args.scenario, 'd01')}.json"):
        known = {card["id"] for card in cards(BASE)}
        subprocess.run(
            [sys.executable, str(STAND / "run.py"), "--scenario", args.scenario, "--onset-min", str(args.onset_min)],
            check=True,
        )
        deadline = time.monotonic() + args.timeout
        card = None
        while card is None and time.monotonic() < deadline:
            for candidate in cards(BASE):
                if candidate["id"] not in known and candidate["alertname"] == alertname:
                    card = candidate
            if card is None:
                time.sleep(2)
        if card is None:
            raise DemoError(f"алерт {alertname} не дошёл до сервиса за {args.timeout:g} с — доставка не состоялась")
        log(f"доставка Prometheus → Alertmanager → webhook состоялась: карточка {card['id']}")
        card = wait_terminal(BASE, card["id"], timeout=90)
        journal(card)
        # Проверка класса — отдельно от проверки обоснования.
        if args.accept:
            got = card["hypothesis"]["class"] if card["hypothesis"] else None
            if card["status"] != "READY" or got != expected_class:
                raise DemoError(
                    f"проверка класса не пройдена: ожидался READY/{expected_class}, получено {card['status']}/{got}", code=1)
            log(f"проверка класса: READY/{got} — совпало с ожидаемым")
        if args.accept_grounding:
            grounding = card.get("grounding")
            if not grounding or grounding["status"] != "supported":
                raise DemoError(f"проверка обоснования не пройдена: {grounding and grounding['status']}", code=1)
            model = card["model_answer"]
            if set(card["hypothesis"]["fact_ids"]) - set(grounding["supports"]):
                raise DemoError("гипотеза ссылается на факты, не прошедшие проверку", code=1)
            log(f"проверка обоснования: подтверждено; в гипотезе только проверенные факты;"
                f" исходные ссылки модели: {', '.join(model['fact_ids'])}")


def cmd_decision(_: str, __: argparse.Namespace) -> None:
    """Две новые карточки: одну подтверждаем, другую отклоняем. Чужие решения не меняются. Третья — для ручного показа."""
    with profile(PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d01.json"):
        # Решения существовавших карточек команда не меняет: запоминаем их и сверяем в конце.
        untouched_before = {card["id"]: card["decision"] for card in cards(BASE)}
        created = []
        for _ in range(3):
            item = call(BASE, "/webhooks/alertmanager", {"version": "4", "status": "firing", "alerts": [firing()]})["items"][0]
            card = wait_terminal(BASE, item["id"])
            if card["status"] != "READY":
                raise DemoError(f"новая карточка {card['id']} не READY: {card['status']} — решение показать нельзя", code=1)
            created.append(card)
        for card, decision in zip(created[:2], ("confirmed", "rejected")):
            after = call(BASE, f"/api/alerts/{card['id']}/decision", {"decision": decision})
            if after["decision"]["result"] != decision or not after["decision"]["decided_at"]:
                raise DemoError(f"решение {decision} не сохранено для карточки {card['id']}", code=1)
            for field in ("status", "hypothesis", "model", "explanation"):
                if after[field] != card[field]:
                    raise DemoError(f"исходный ответ изменился после решения ({field})", code=1)
            log(f"карточка {card['id']}: решение «{decision}» в {after['decision']['decided_at']}; исходный ответ не изменился")
        # Список отдаёт только 50 последних карточек: сверяем те, что видны в обоих списках.
        untouched_after = {card["id"]: card["decision"] for card in cards(BASE) if card["id"] in untouched_before}
        if any(untouched_after.get(card_id) != decision for card_id, decision in untouched_before.items() if card_id in untouched_after):
            raise DemoError("изменилось решение существовавшей карточки", code=1)
        manual = created[2]
        if call(BASE, f"/api/alerts/{manual['id']}")["decision"] is not None:
            raise DemoError("карточка для ручного показа уже с решением", code=1)
        log(f"решения остальных карточек не менялись; для ручного показа оставлена новая карточка без решения:"
            f" {BASE}/alerts/{manual['id']}")


def cmd_restart(_: str, __: argparse.Namespace) -> None:
    wait_healthy(BASE)
    existing = cards(BASE)
    if not existing:
        raise DemoError("нет карточек: сначала любой другой показ")
    before = {card["id"]: card["status"] for card in existing}
    compose("restart", "copilot")
    wait_healthy(BASE)
    for card_id, status in before.items():
        page = urllib.request.urlopen(f"{BASE}/alerts/{card_id}", timeout=10)
        if page.status != 200 or call(BASE, f"/api/alerts/{card_id}")["status"] != status:
            raise DemoError(f"карточка {card_id} не читается после перезапуска", code=1)
    log(f"перезапуск: {len(before)} карточек читаются по прежним URL, итоги сохранены")


def cmd_tests(_: str, __: argparse.Namespace) -> None:
    subprocess.run([sys.executable, "-m", "pytest", str(ROOT / "tests"), "-q"], check=True, cwd=str(ROOT))


COMMANDS = {
    "status": cmd_status,
    "ready": cmd_ready,
    "error": cmd_error,
    "insufficient": cmd_insufficient,
    "repeat": cmd_repeat,
    "source-failure": cmd_source_failure,
    "live": cmd_live,
    "decision": cmd_decision,
    "restart": cmd_restart,
    "tests": cmd_tests,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("--scenario", default="memory",
                        help="сценарий стенда: baseline, memory, cpu, disk, bank, runner, helm")
    parser.add_argument("--onset-min", type=int, default=20, help="сколько минут назад начался сбой")
    parser.add_argument("--alertname", default=None, help="переопределить ожидаемый тип алерта")
    parser.add_argument("--gitlab", default="replay", choices=["replay", "live"],
                        help="replay — пример из dev/, live — имитация GitLab API на стенде")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--accept", action="store_true", help="для live: проверка класса — не тот итог или класс — ошибка")
    parser.add_argument("--accept-grounding", action="store_true",
                        help="для live: проверка обоснования — объяснение не подтверждено фактами — ошибка")
    args = parser.parse_args()
    try:
        COMMANDS[args.command](BASE, args)
    except DemoError as exc:
        log(f"ОШИБКА: {exc}")
        sys.exit(exc.code)
    except subprocess.CalledProcessError as exc:
        log(f"ОШИБКА: команда завершилась с кодом {exc.returncode}")
        sys.exit(2)


if __name__ == "__main__":
    main()
