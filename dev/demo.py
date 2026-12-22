"""Демонстрации On-call Copilot: одна команда — один сценарий. Python 3.10+, только стандартная библиотека.

Работает против compose-стенда (stand/docker-compose.yml). Перед каждым показом сервис
перезапускается с нужным режимом; база и карточки сохраняются (том PostgreSQL не трогается).

    python dev/demo.py status                 # состояние стенда, режимы источников, последние карточки
    python dev/demo.py ready                  # d01 + локальная модель → READY, гипотеза со ссылками на факты
    python dev/demo.py error                  # d01 + модель отключена → ERROR, факты сохранены
    python dev/demo.py insufficient           # d05 + модель → INSUFFICIENT, пробел и следующий шаг
    python dev/demo.py repeat                 # десять одинаковых webhook подряд → одна карточка
    python dev/demo.py source-failure         # GitLab недоступен → его статус виден, факты Prometheus остались
    python dev/demo.py live --scenario memory --onset-min 20   # алерт через Prometheus → Alertmanager
    python dev/demo.py live --scenario runner --alertname DeployFailed --gitlab live   # GitLab — имитация API
    python dev/demo.py decision               # подтвердить и отклонить гипотезу на последней карточке READY
    python dev/demo.py restart                # перезапуск сервиса: карточка читается по прежнему URL
    python dev/demo.py tests                  # pytest (SQLite; TEST_DATABASE_URL переключает на PostgreSQL)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAND = ROOT / "stand"
COMPOSE = ["docker", "compose", "-f", str(STAND / "docker-compose.yml"), "--project-directory", str(STAND)]


def log(message: str) -> None:
    print(f"[demo] {message}", flush=True)


def call(base: str, path: str, body: dict | None = None, timeout: float = 15):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        base + path, data=data, headers={"Content-Type": "application/json"}, method="POST" if body else "GET"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def compose(*args: str, **env: str) -> None:
    subprocess.run(
        COMPOSE + list(args),
        check=True,
        cwd=str(STAND),
        env={**os.environ, **env},
        stdout=subprocess.DEVNULL,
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
    raise SystemExit(f"сервис не стал готовым за {timeout:g} с")


def restart_copilot(base: str, **env: str) -> dict:
    """Перезапускает copilot с новыми переменными и ждёт готовности."""
    compose("up", "-d", "--wait", "copilot", **env)
    return wait_healthy(base)


def cards(base: str) -> list[dict]:
    return call(base, "/api/alerts")


def wait_new_card(base: str, known: set[int], alertname: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for card in cards(base):
            if card["id"] not in known and card["alertname"] == alertname:
                return card
        time.sleep(2)
    raise SystemExit(f"алерт {alertname} не дошёл до сервиса за {timeout:g} с")


def journal(base: str, card_id: int) -> dict:
    """Строка журнала демо: итог, время, режимы источников, модель."""
    card = call(base, f"/api/alerts/{card_id}")
    sources = ", ".join(f"{s['title']}={s['status']}/{s['mode']}" for s in card["sources"])
    if card["model"]:
        model = card["model"]["version"]
    else:
        model = "не ответила" if card["facts"] else "не вызывалась"
    hyp = card["hypothesis"]["class"] if card["hypothesis"] else "—"
    log(f"карточка {base}/alerts/{card['id']}: {card['status']} за {card['elapsed_ms']} мс"
        f" | класс: {hyp} | фактов: {len(card['facts'])} | повторов: {card['alert']['repeat_count']}"
        f" | модель: {model}")
    log(f"источники: {sources}")
    for item in card["limitations"]:
        log(f"ограничение: {item}")
    if card["hypothesis"]:
        log(f"гипотеза: {card['hypothesis']['text']} [{', '.join(card['hypothesis']['fact_ids'])}]")
    elif card["explanation"]:
        log(f"пояснение: {card['explanation']}")
    return card


def smoke(expect: str, alert: str = "HighHttp5xx") -> None:
    subprocess.run(
        [sys.executable, str(ROOT / "dev" / "smoke.py"), "--base", BASE, "--expect", expect, "--alert", alert],
        check=True,
    )


def card_from_smoke(base: str) -> int:
    return cards(base)[0]["id"]


def cmd_status(base: str, _: argparse.Namespace) -> None:
    health = wait_healthy(base)
    log(f"режимы источников: {health['sources']}")
    log(f"модель: {health['model']['model']} на {health['model']['url']} — "
        + ("загружена" if health["model"].get("loaded") else "НЕ отвечает"))
    log(f"обработчик: {health['worker']}")
    for card in cards(base)[:10]:
        log(f"#{card['id']} {card['alertname']} {card['status']} {card['elapsed_ms']} мс {base}/alerts/{card['id']}")


def cmd_ready(base: str, _: argparse.Namespace) -> None:
    restart_copilot(base, PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d01.json")
    smoke("READY")
    journal(base, card_from_smoke(base))


def cmd_error(base: str, _: argparse.Namespace) -> None:
    restart_copilot(base, PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d01.json",
                    OLLAMA_URL="http://127.0.0.1:9")
    smoke("ERROR")
    journal(base, card_from_smoke(base))


def cmd_insufficient(base: str, _: argparse.Namespace) -> None:
    restart_copilot(base, PROMETHEUS_MODE="replay", GITLAB_MODE="replay", REPLAY_FILE="/app/dev/d05.json")
    smoke("INSUFFICIENT")
    journal(base, card_from_smoke(base))


def cmd_repeat(base: str, _: argparse.Namespace) -> None:
    """smoke.py отправляет десять одинаковых запросов параллельно и сверяет один ID."""
    wait_healthy(base)
    before = len(cards(base))
    smoke("ERROR")
    card = journal(base, card_from_smoke(base))
    assert len(cards(base)) == before + 1, "повтор создал вторую карточку"
    assert card["alert"]["repeat_count"] == 9, card["alert"]["repeat_count"]
    log("десять одновременных уведомлений → одна карточка, девять повторов учтены")


def cmd_source_failure(base: str, _: argparse.Namespace) -> None:
    restart_copilot(base, PROMETHEUS_MODE="live", GITLAB_MODE="live", GITLAB_TOKEN="",
                    OLLAMA_URL="http://127.0.0.1:9")
    smoke("ERROR")
    card = journal(base, card_from_smoke(base))
    sources = {s["source"]: s for s in card["sources"]}
    assert sources["gitlab"]["status"] == "error", sources
    assert sources["prometheus"]["status"] == "ok" and any(f["source"] == "prometheus" for f in card["facts"])
    log(f"GitLab: {sources['gitlab']['reason']} — факты Prometheus ({len(card['facts'])}) сохранены")


# GitLab на показе отвечает примером из dev/, подобранным под сценарий стенда.
REPLAY_FOR = {"baseline": "d01", "memory": "d01", "cpu": "d01", "disk": "d01", "bank": "d03",
              "runner": "d02", "helm": "d04"}


def cmd_live(base: str, args: argparse.Namespace) -> None:
    restart_copilot(base, PROMETHEUS_MODE="live", GITLAB_MODE=args.gitlab,
                    REPLAY_FILE=f"/app/dev/{REPLAY_FOR.get(args.scenario, 'd01')}.json")
    known = {card["id"] for card in cards(base)}
    subprocess.run(
        [sys.executable, str(STAND / "run.py"), "--scenario", args.scenario, "--onset-min", str(args.onset_min)],
        check=True,
    )
    card = wait_new_card(base, known, args.alertname, args.timeout)
    deadline = time.monotonic() + 60
    while card["status"] not in {"READY", "ERROR", "INSUFFICIENT"} and time.monotonic() < deadline:
        time.sleep(1)
        card = call(base, f"/api/alerts/{card['id']}")
    log("доставка Prometheus → Alertmanager → webhook прошла без ручных действий")
    journal(base, card["id"])


def cmd_decision(base: str, _: argparse.Namespace) -> None:
    ready = [card for card in cards(base) if card["status"] == "READY"]
    if not ready:
        raise SystemExit("нет карточки READY: сначала python dev/demo.py ready")
    card_id = ready[0]["id"]
    before = call(base, f"/api/alerts/{card_id}")
    for decision in ("confirmed", "rejected"):
        after = call(base, f"/api/alerts/{card_id}/decision", {"decision": decision})
        assert after["decision"]["result"] == decision and after["decision"]["decided_at"]
        assert after["hypothesis"] == before["hypothesis"] and after["status"] == before["status"]
        log(f"решение «{decision}» сохранено в {after['decision']['decided_at']}; гипотеза и итог не изменились")


def cmd_restart(base: str, _: argparse.Namespace) -> None:
    wait_healthy(base)
    existing = cards(base)
    if not existing:
        raise SystemExit("нет карточек: сначала любой другой показ")
    before = {card["id"]: card["status"] for card in existing}
    compose("restart", "copilot")
    wait_healthy(base)
    for card_id, status in before.items():
        page = urllib.request.urlopen(f"{base}/alerts/{card_id}", timeout=10)
        assert page.status == 200 and call(base, f"/api/alerts/{card_id}")["status"] == status
    log(f"перезапуск: {len(before)} карточек читаются по прежним URL, итоги сохранены")


def cmd_tests(_: str, __: argparse.Namespace) -> None:
    subprocess.run([sys.executable, "-m", "pytest", str(ROOT / "tests"), "-q"], check=True, cwd=str(ROOT))


BASE = "http://127.0.0.1:8000"

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")

# Локальный стенд не ходит через системный прокси (в Windows он берётся из реестра).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
urllib.request.urlopen = OPENER.open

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
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--scenario", default="memory",
                        help="сценарий стенда: baseline, memory, cpu, disk, bank, runner, helm")
    parser.add_argument("--onset-min", type=int, default=20, help="сколько минут назад начался сбой")
    parser.add_argument("--alertname", default="HighHttp5xx")
    parser.add_argument("--gitlab", default="replay", choices=["replay", "live"],
                        help="replay — пример из dev/, live — имитация GitLab API на стенде")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()
    COMMANDS[args.command](args.base.rstrip("/"), args)


if __name__ == "__main__":
    main()
