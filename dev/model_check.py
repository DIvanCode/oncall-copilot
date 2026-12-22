"""Проверка локальной модели на отладочных примерах dev/d01…d05 и, по желанию, на фактах живых карточек.

Только для настройки и выбора модели, не для оценки качества. Скрипт собирает запрос ровно так же,
как сервис (тот же белый список, промпт и параметры), отправляет его в Ollama и проверяет ответ
той же схемой. Замеряет скорость генерации и видеопамять.

Запуск из корня репозитория с настроенным окружением (venv):

    python dev/model_check.py                                  # пять отладочных примеров, по 3 прогона
    python dev/model_check.py --model qwen2.5:3b-instruct      # другая модель, код не меняется
    python dev/model_check.py --runs 10
    python dev/model_check.py --cards 9:resources,10:pipeline  # добавить факты карточек стенда с ожидаемым классом

Ожидаемые классы примеров — из README комплекта (d01 ресурсы, d02 pipeline, d03 зависимость,
d04 конфиг, d05 недостаточно данных). Классы в --cards задаются кодами: pipeline, dependency,
resources, config, insufficient.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.collectors.replay import gitlab_from_replay, prometheus_from_replay  # noqa: E402
from app.collectors.types import STATUS_OK, SourceResult  # noqa: E402
from app.config import CLASS_CODES, Settings  # noqa: E402
from app.db import parse_iso  # noqa: E402
from app.facts import FactDraft, build_fact_drafts  # noqa: E402
from app.llm.ollama import ModelError, chat, warmup  # noqa: E402
from app.llm.prompt import build_messages  # noqa: E402
from app.llm.validate import evaluate  # noqa: E402

# Ожидаемый итог по отладочным примерам: (тип алерта, класс-код или insufficient).
EXAMPLES = {
    "d01": ("HighHttp5xx", "resources"),
    "d02": ("DeployFailed", "pipeline"),
    "d03": ("HighHttp5xx", "dependency"),
    "d04": ("DeployFailed", "config"),
    "d05": ("HighHttp5xx", "insufficient"),
}
import os  # noqa: E402

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")

# Локальный стенд не ходит через системный прокси (в Windows он берётся из реестра).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def gpu_memory() -> tuple[int, int] | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip().splitlines()[0]
        used, total = (int(x.strip()) for x in out.split(","))
        return used, total
    except (OSError, IndexError, ValueError, subprocess.SubprocessError):
        return None


def loaded_vram_mb(base_url: str) -> dict[str, int]:
    try:
        with OPENER.open(base_url.rstrip("/") + "/api/ps", timeout=5) as response:
            return {m["name"]: round(m["size_vram"] / 1e6) for m in json.load(response).get("models", [])}
    except OSError:
        return {}


def example_input(name: str) -> tuple[list[dict], set[str]]:
    """Тот же запрос, что отправил бы сервис для этого примера в режиме replay."""
    path = str(ROOT / "dev" / f"{name}.json")
    reference = datetime.now(timezone.utc) - timedelta(minutes=3)
    results = [prometheus_from_replay(path), gitlab_from_replay(path, reference)]
    assert all(r.status == STATUS_OK for r in results), "пример не прочитался"
    drafts = build_fact_drafts(results, reference)
    for index, draft in enumerate(drafts, start=1):
        draft.key = f"F{index}"
    return build_messages(EXAMPLES[name][0], "payment", reference, results, drafts), {d.key for d in drafts}


def card_input(base: str, card_id: int) -> tuple[list[dict], set[str]]:
    """Запрос из фактов уже обработанной карточки: так проверяются живые данные стенда."""
    with OPENER.open(f"{base.rstrip('/')}/api/alerts/{card_id}", timeout=10) as response:
        card = json.load(response)
    drafts = []
    for fact in card["facts"]:
        draft = FactDraft(source=fact["source"], time_label=fact["period"], text=fact["text"])
        if fact["source"] == "prometheus":
            draft.metric, draft.value, draft.unit = fact["metric"], fact["value"], fact["unit"]
        else:
            kind, rest = fact["text"].split(":", 1)
            status, detail = rest.split("—", 1)
            draft.kind, draft.status, draft.detail = kind, status.strip(" ()"), detail.strip()
        draft.key = fact["id"]
        drafts.append(draft)
    sources = [SourceResult(s["source"], s["status"], s["mode"], reason=s["reason"]) for s in card["sources"]]
    return (
        build_messages(card["alert"]["alertname"], card["alert"]["service"], parse_iso(card["reference_at"]), sources, drafts),
        {d.key for d in drafts},
    )


async def check(settings: Settings, runs: int, inputs: dict[str, tuple[str, list[dict], set[str]]]) -> int:
    print(f"Сервер: {settings.ollama_url} | модель: {settings.ollama_model} | прогонов на вход: {runs}")
    idle = gpu_memory()
    info = await warmup(settings)
    print(f"Модель в памяти: {info['loaded']} (сервер {info['server_version']})")

    rows, valid = [], 0
    for name, (expected, messages, keys) in inputs.items():
        counts: dict[str, int] = {}
        for run in range(runs):
            try:
                reply = await chat(settings, messages)
            except ModelError as exc:
                counts[f"ОШИБКА: {exc}"] = counts.get(f"ОШИБКА: {exc}", 0) + 1
                continue
            outcome = evaluate(reply.text, keys)
            got = outcome.hypothesis_class or outcome.status.lower()
            counts[got] = counts.get(got, 0) + 1
            valid += outcome.status != "ERROR"
            if run == 0:
                params = reply.params
                print(f"\n[{name}] ожидался {expected}: {outcome.status} {got} | факты {outcome.fact_ids}"
                      f" | {params['request_ms']} мс | {params.get('eval_count')} ток. за {params.get('eval_ms')} мс")
                if outcome.text:
                    print(f"    {outcome.text}")
                if outcome.missing:
                    print(f"    не хватает: {outcome.missing}\n    дальше: {outcome.next_step}")
        rows.append((name, CLASS_CODES.get(expected, expected), counts))

    print("\n| вход | ожидался | получено (число прогонов) | верно |")
    print("|---|---|---|---|")
    correct = 0
    for name, want, counts in rows:
        hits = counts.get(want, 0)
        correct += hits == runs
        print(f"| {name} | {want} | {counts} | {'да' if hits == runs else f'{hits} из {runs}'} |")
    total = runs * len(inputs)
    print(f"\nОтветов прошло схему: {valid} из {total}; входы с верным итогом во всех прогонах: {correct} из {len(inputs)}")
    if idle:
        print(f"Видеопамять до загрузки: {idle[0]} МБ из {idle[1]} МБ")
    after = gpu_memory()
    if after:
        print(f"Видеопамять после прогонов: {after[0]} МБ из {after[1]} МБ (занято всеми приложениями)")
    print(f"Модели в памяти (VRAM по данным Ollama): {loaded_vram_mb(settings.ollama_url)}")
    return 0 if valid == total else 1


def parse_cards(spec: str | None, base: str) -> dict[str, tuple[str, list[dict], set[str]]]:
    if not spec:
        return {}
    inputs = {}
    for item in spec.split(","):
        card_id, expected = item.split(":", 1)
        messages, keys = card_input(base, int(card_id))
        inputs[f"карточка {card_id}"] = (expected, messages, keys)
    return inputs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=None, help="имя модели в Ollama")
    parser.add_argument("--url", default=None, help="адрес сервера Ollama")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cards", default=None, help="например 9:resources,10:pipeline — факты живых карточек")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="адрес сервиса для --cards")
    args = parser.parse_args()
    settings = Settings(
        _env_file=None,
        **({"ollama_model": args.model} if args.model else {}),
        **({"ollama_url": args.url} if args.url else {}),
        prometheus_mode="replay",
        gitlab_mode="replay",
    )
    inputs = {name: (expected, *example_input(name)) for name, (_, expected) in EXAMPLES.items()}
    inputs.update(parse_cards(args.cards, args.base))
    sys.exit(asyncio.run(check(settings, args.runs, inputs)))


if __name__ == "__main__":
    main()
