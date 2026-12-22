"""Проверка локальной модели на отладочных примерах и, по желанию, на фактах живых карточек.

Только для настройки и выбора модели, не для оценки качества. Запрос собирается ровно так же,
как сервис (тот же белый список, промпт и параметры), ответ проверяется той же схемой.
Для каждого входа считает попытки, ошибки, невалидные и валидные ответы, совпадения с ожиданием.

Запуск из корня репозитория с настроенным окружением (venv):

    python dev/model_check.py                                   # отладочные примеры, по 3 прогона
    python dev/model_check.py --model qwen2.5:7b-instruct       # другая модель, код не меняется
    python dev/model_check.py --runs 10
    python dev/model_check.py --cards 9:resources,10:pipeline   # добавить факты карточек стенда с ожидаемым классом
    python dev/model_check.py --report docs/model-comparison.md # дописать результаты в отчёт

Входы: dev/d01…d05 и отладочные случаи dev/cases. Ожидаются: d01 ресурсы, d02 pipeline,
d03 зависимость, d04 конфиг, d05 недостаточно данных; c1 ресурсы, c2 ресурсы, c3 зависимость,
c4 недостаточно данных. Это ориентир для выбора модели, а не оценка качества: контрольный набор
из 20 сценариев здесь не используется.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")

from app.collectors.replay import gitlab_from_replay, prometheus_from_replay  # noqa: E402
from app.collectors.types import STATUS_OK, SourceResult  # noqa: E402
from app.config import CLASS_CODES, Settings  # noqa: E402
from app.db import parse_iso  # noqa: E402
from app.facts import FactDraft, build_fact_drafts  # noqa: E402
from app.llm.ollama import ModelError, chat, warmup  # noqa: E402
from app.llm.prompt import SYSTEM_PROMPT, build_messages  # noqa: E402
from app.llm.validate import evaluate  # noqa: E402

# имя → (тип алерта, ожидаемый итог). d0* — примеры комплекта в dev/, остальные — отладочные случаи в dev/cases.
EXAMPLES = {
    "d01": ("HighHttp5xx", "resources"),
    "d02": ("DeployFailed", "pipeline"),
    "d03": ("HighHttp5xx", "dependency"),
    "d04": ("DeployFailed", "config"),
    "d05": ("HighHttp5xx", "insufficient"),
    "c1_old_cancel_plus_oom": ("HighHttp5xx", "resources"),
    "c2_memory_full_disk_ok": ("HighHttp5xx", "resources"),
    "c3_bank_timeouts_normal_resources": ("HighHttp5xx", "dependency"),
    "c4_only_5xx": ("HighHttp5xx", "insufficient"),
}
STAT_KEYS = ("attempts", "errors", "invalid", "valid", "matches")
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
    path = str(ROOT / ("dev" if name.startswith("d0") else "dev/cases") / f"{name}.json")
    reference = datetime.now(timezone.utc) - timedelta(minutes=3)
    results = [prometheus_from_replay(path), gitlab_from_replay(path, reference)]
    assert all(r.status == STATUS_OK for r in results), "пример не прочитался"
    drafts = build_fact_drafts(results, reference)
    for index, draft in enumerate(drafts, start=1):
        draft.key = f"F{index}"
    return build_messages(EXAMPLES[name][0], "payment", reference, results, drafts), {d.key for d in drafts}


def card_input(card: dict) -> tuple[list[dict], set[str]]:
    """Запрос из сохранённых фактов и статусов источников карточки — только по структурированным полям API."""
    card_id = card.get("id")
    drafts = []
    for fact in card["facts"]:
        draft = FactDraft(source=fact["source"], time_label=fact["period"], text=fact["text"])
        if fact["source"] == "prometheus":
            draft.metric, draft.value, draft.unit = fact["metric"], fact["value"], fact["unit"]
        else:
            event = fact.get("event")
            if not event:
                raise SystemExit(
                    f"У факта {fact['id']} карточки {card_id} нет структурированных полей события: она создана "
                    "до миграции 0002. Возьмите карточку, созданную после обновления."
                )
            draft.kind, draft.status, draft.detail = event["kind"], event["status"], event["detail"]
        draft.key = fact["id"]
        drafts.append(draft)
    sources = [
        SourceResult(s["source"], s["status"], s["mode"], reason=s["reason"], notes=list(s["notes"]))
        for s in card["sources"]
    ]
    return (
        build_messages(
            card["alert"]["alertname"], card["alert"]["service"], parse_iso(card["reference_at"]), sources, drafts
        ),
        {d.key for d in drafts},
    )


def parse_cards(spec: str | None, base: str) -> dict[str, tuple[str, list[dict], set[str]]]:
    if not spec:
        return {}
    inputs = {}
    for item in spec.split(","):
        card_id, expected = item.split(":", 1)
        with OPENER.open(f"{base.rstrip('/')}/api/alerts/{card_id}", timeout=10) as response:
            card = json.load(response)
        inputs[f"карточка {card_id}"] = (expected, *card_input(card))
    return inputs


async def check(settings: Settings, runs: int, inputs: dict[str, tuple[str, list[dict], set[str]]], report: Path | None) -> int:
    prompt_hash = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12]
    print(f"Сервер: {settings.ollama_url} | модель: {settings.ollama_model} | прогонов на вход: {runs}")
    print(f"Промпт sha256 {prompt_hash} | temperature {settings.model_temperature},"
          f" num_ctx {settings.model_num_ctx}, seed {settings.model_seed}")
    idle = gpu_memory()
    info = await warmup(settings)
    print(f"Модель в памяти: {info['loaded']} (сервер {info['server_version']})")

    rows = []
    for name, (expected, messages, keys) in inputs.items():
        want = CLASS_CODES.get(expected, expected)
        stats = dict.fromkeys(STAT_KEYS, 0)
        got_counts: dict[str, int] = {}
        gen_tokens = gen_ms = 0
        for run in range(runs):
            stats["attempts"] += 1
            try:
                reply = await chat(settings, messages)
            except ModelError as exc:
                stats["errors"] += 1
                key = f"ОШИБКА: {exc}"
                got_counts[key] = got_counts.get(key, 0) + 1
                continue
            outcome = evaluate(reply.text, keys)
            gen_tokens += reply.params.get("eval_count") or 0
            gen_ms += reply.params.get("eval_ms") or 0
            got = outcome.hypothesis_class or outcome.status.lower()
            stats["invalid" if outcome.status == "ERROR" else "valid"] += 1
            stats["matches"] += got == want
            got_counts[got] = got_counts.get(got, 0) + 1
            if run == 0:
                print(f"\n[{name}] ожидался {want}: {outcome.status} {got} | факты {outcome.fact_ids}"
                      f" | {reply.params['request_ms']} мс")
                if outcome.text:
                    print(f"    {outcome.text}")
                if outcome.missing:
                    print(f"    не хватает: {outcome.missing}\n    дальше: {outcome.next_step}")
        rows.append((name, want, stats, got_counts, gen_tokens, gen_ms))

    total = {key: sum(row[2][key] for row in rows) for key in STAT_KEYS}
    gen_ms_total = sum(row[5] for row in rows)
    tok_s = round(sum(row[4] for row in rows) / (gen_ms_total / 1000), 1) if gen_ms_total else None
    vram = loaded_vram_mb(settings.ollama_url).get(settings.ollama_model)

    print("\n| вход | ожидался | попыток | ошибок | невалидных | валидных | совпало | получено |")
    print("|---|---|---|---|---|---|---|---|")
    for name, want, stats, got_counts, _, _ in rows:
        print(f"| {name} | {want} | {stats['attempts']} | {stats['errors']} | {stats['invalid']} | {stats['valid']}"
              f" | {stats['matches']} | {got_counts} |")
    print(f"\nВсего: попыток {total['attempts']}, ошибок {total['errors']}, невалидных {total['invalid']},"
          f" валидных {total['valid']}, совпадений {total['matches']}")
    if tok_s:
        print(f"Скорость генерации: ~{tok_s} ток/с (по данным Ollama)")
    if vram:
        print(f"Видеопамять под модель (Ollama): {vram} МБ")
    if idle:
        print(f"Видеопамять до загрузки: {idle[0]} МБ из {idle[1]} МБ")

    if report is not None:
        write_report(report, settings, runs, rows, total, tok_s, vram, prompt_hash)
        print(f"Результаты дописаны в {report}")
    return 0 if total["valid"] == total["attempts"] else 1


def write_report(path: Path, settings: Settings, runs: int, rows, total: dict, tok_s, vram, prompt_hash: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "",
        f"## {settings.ollama_model} — {stamp}",
        "",
        f"Прогонов на вход: {runs}. Промпт sha256 {prompt_hash}, temperature {settings.model_temperature},"
        f" num_ctx {settings.model_num_ctx}, seed {settings.model_seed}, формат json, стриминг выключен.",
        "",
        "| вход | ожидался | попыток | ошибок | невалидных | валидных | совпало | получено |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, want, stats, got_counts, _, _ in rows:
        got = ", ".join(f"{key} × {count}" for key, count in got_counts.items())
        lines.append(
            f"| {name} | {want} | {stats['attempts']} | {stats['errors']} | {stats['invalid']} | {stats['valid']}"
            f" | {stats['matches']} | {got} |"
        )
    summary = (
        f"Всего: попыток {total['attempts']}, ошибок {total['errors']}, невалидных {total['invalid']},"
        f" валидных {total['valid']}, совпадений {total['matches']}."
    )
    if tok_s:
        summary += f" Генерация ~{tok_s} ток/с."
    if vram:
        summary += f" Видеопамять под модель {vram} МБ."
    lines += ["", summary, ""]
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# Сравнение локальных моделей\n\n"
            "Одинаковые входы для всех моделей: отладочные примеры и, если указано, факты живых карточек стенда.\n"
            "«Совпало» — итог модели совпал с ожидаемым для входа. Это выбор модели, а не оценка качества:\n"
            "контрольный набор из 20 сценариев не используется.\n",
            encoding="utf-8",
        )
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=None, help="имя модели в Ollama")
    parser.add_argument("--url", default=None, help="адрес сервера Ollama")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cards", default=None, help="например 9:resources,10:pipeline — факты живых карточек")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="адрес сервиса для --cards")
    parser.add_argument("--report", default=None, help="дописать результаты в Markdown-файл")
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
    sys.exit(asyncio.run(check(settings, args.runs, inputs, Path(args.report) if args.report else None)))


if __name__ == "__main__":
    main()
