"""Проверка локальной модели на отладочных примерах и, по желанию, на фактах живых карточек.

Только для настройки и выбора модели, не для оценки качества; контрольный набор из 20 сценариев
не используется. Для каждой модели и каждой попытки выполняется ровно тот же путь, что в сервисе:
тот же вход (включая статус отключённого Loki), тот же промпт и параметры, та же проверка схемы
и та же проверка обоснования.

    python dev/model_check.py --model qwen2.5:3b-instruct --runs 10 --out docs/results/3b
    python dev/model_check.py --model qwen2.5:7b-instruct --runs 10 --out docs/results/7b
    python dev/model_check.py --cards 51:resources,52:pipeline --out docs/results/live
    python dev/model_check.py --order reverse --out docs/results/3b-reverse   # чувствительность к порядку
    python dev/order_report.py docs/results/*.json                              # таблица по порядкам фактов

Что фиксируется, чтобы сравнение было честным:
- одно время T для всех входов, моделей и попыток (в сервисе T — время начала срабатывания);
- хеш нормализованного входа: у двух моделей и у всех попыток одного входа он одинаковый;
- модель и её версия по данным сервера, параметры генерации, результат каждой попытки;
- класс, валидность и обоснование оцениваются раздельно. Повтор одного входа — не отдельный
  инцидент: сводка считается по входам.

Пишет два файла: <out>.json (каждая попытка) и <out>.md (сводка). Оценка текста человеком
в сводку не входит — для неё оставлен пустой раздел.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# В Git Bash и при перенаправлении вывода Python по умолчанию пишет в кодировке локали,
# а терминал ждёт UTF-8: кириллица превращается в кракозябры.
if sys.platform == "win32" and (os.environ.get("MSYSTEM") or not sys.stdout.isatty()):
    sys.stdout.reconfigure(encoding="utf-8")

from app.collectors import collect_all  # noqa: E402
from app.collectors.types import SourceResult  # noqa: E402
from app.config import CLASS_CODES, Settings  # noqa: E402
from app.db import parse_iso  # noqa: E402
from app.facts import FactDraft, build_fact_drafts  # noqa: E402
from app.llm.grounding import check as check_grounding  # noqa: E402
from app.llm.ollama import ModelError, chat, warmup  # noqa: E402
from app.llm.prompt import DEFAULT_ORDER, FACT_ORDERS, SYSTEM_PROMPT, build_messages  # noqa: E402
from app.llm.validate import evaluate  # noqa: E402

# Единое время начала срабатывания для всех входов, моделей и попыток.
FIXED_T = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)

# имя → (тип алерта, ожидаемый класс). d0* — примеры комплекта в dev/, остальные — отладочные случаи в dev/cases.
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
STAT_KEYS = ("attempts", "errors", "invalid", "valid")
# Локальный стенд не ходит через системный прокси (в Windows он берётся из реестра).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass(slots=True)
class Input:
    name: str
    expected: str  # код класса или insufficient
    alertname: str
    messages: list[dict]
    drafts: dict[str, FactDraft]

    @property
    def input_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.messages, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


async def example_input(name: str, order: str) -> Input:
    """Тот же вход, что сервис строит в режиме replay: те же сборщики, тот же отключённый Loki."""
    alertname, expected = EXAMPLES[name]
    settings = Settings(
        _env_file=None, prometheus_mode="replay", gitlab_mode="replay", loki_mode="off",
        replay_file=str(ROOT / ("dev" if name.startswith("d0") else "dev/cases") / f"{name}.json"),
    )
    results = await collect_all(SimpleNamespace(settings=settings), FIXED_T)
    assert all(result.status == "ok" for result in results if result.source != "loki"), name
    drafts = build_fact_drafts(results, FIXED_T)
    for index, draft in enumerate(drafts, start=1):
        draft.key = f"F{index}"
    messages = build_messages(alertname, "payment", FIXED_T, results, drafts, order)
    return Input(name, expected, alertname, messages, {draft.key: draft for draft in drafts})


def card_input(card: dict, expected: str, order: str = DEFAULT_ORDER) -> Input:
    """Запрос из сохранённых фактов и статусов источников карточки — только по структурированным полям API."""
    drafts = []
    for fact in card["facts"]:
        draft = FactDraft(source=fact["source"], time_label=fact["period"], text=fact["text"])
        if fact["source"] == "prometheus":
            draft.metric, draft.value, draft.unit = fact["metric"], fact["value"], fact["unit"]
            draft.window = {"[T−15м, T]": "15m", "[T−60м, T]": "60m"}.get(fact["period"])
            draft.estimate = bool(fact.get("estimate"))
            draft.interval_start = parse_iso(fact["interval"]["from"])
            draft.interval_end = parse_iso(fact["interval"]["to"])
        else:
            event = fact.get("event")
            if not event:
                raise SystemExit(
                    f"У факта {fact['id']} карточки {card['id']} нет структурированных полей события: она создана "
                    "до миграции 0002. Возьмите карточку, созданную после обновления."
                )
            draft.kind, draft.status, draft.detail = event["kind"], event["status"], event["detail"]
            draft.observed_at = parse_iso(fact["observed_at"])
            draft.created_at = parse_iso(event.get("created_at")) or draft.observed_at
            draft.finished_at = parse_iso(event.get("finished_at")) or draft.observed_at
        draft.key = fact["id"]
        drafts.append(draft)
    sources = [
        SourceResult(s["source"], s["status"], s["mode"], reason=s["reason"], notes=list(s["notes"]))
        for s in card["sources"]
    ]
    reference = parse_iso(card["reference_at"])
    messages = build_messages(card["alert"]["alertname"], card["alert"]["service"], reference, sources, drafts, order)
    return Input(f"карточка {card['id']}", expected, card["alert"]["alertname"], messages, {d.key: d for d in drafts})


def load_cards(spec: str | None, base: str, order: str) -> list[Input]:
    inputs = []
    for item in (spec or "").split(","):
        if not item:
            continue
        card_id, expected = item.split(":", 1)
        with OPENER.open(f"{base.rstrip('/')}/api/alerts/{card_id}", timeout=10) as response:
            inputs.append(card_input(json.load(response), expected, order))
    return inputs


def model_details(settings: Settings) -> dict:
    """Версия модели по данным сервера (семейство, размер, квантование, digest)."""
    try:
        request = urllib.request.Request(
            settings.ollama_url.rstrip("/") + "/api/show",
            data=json.dumps({"model": settings.ollama_model}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with OPENER.open(request, timeout=10) as response:
            body = json.load(response)
        details = body.get("details") or {}
        return {
            "requested": settings.ollama_model,
            "digest": (body.get("details") or {}).get("digest") or body.get("digest"),
            "family": details.get("family"),
            "parameter_size": details.get("parameter_size"),
            "quantization_level": details.get("quantization_level"),
        }
    except OSError:
        return {"requested": settings.ollama_model}


def generation_speed(attempts: list[dict]) -> float | None:
    tokens = sum(a["eval_count"] or 0 for a in attempts)
    ms = sum(a["eval_ms"] or 0 for a in attempts)
    return round(tokens / (ms / 1000), 1) if ms else None


async def run(settings: Settings, runs: int, inputs: list[Input], order: str) -> tuple[list[dict], dict]:
    info = await warmup(settings)
    details = model_details(settings)
    attempts: list[dict] = []
    for item in inputs:
        for attempt in range(1, runs + 1):
            record = {
                "input": item.name,
                "input_hash": item.input_hash,
                "expected": item.expected,
                "attempt": attempt,
                "model": details,
                "params": {
                    "temperature": settings.model_temperature, "num_predict": settings.model_num_predict,
                    "num_ctx": settings.model_num_ctx, "seed": settings.model_seed, "format": "json",
                    "stream": False, "fact_order": order,
                },
                "request_ms": None, "eval_count": None, "eval_ms": None,
                "outcome": None, "grounding": None, "model_text": None, "published_text": None, "error": None,
            }
            try:
                reply = await chat(settings, item.messages)
            except ModelError as exc:
                record["error"] = str(exc)
                attempts.append(record)
                continue
            outcome = evaluate(reply.text, set(item.drafts), None)
            record.update(
                request_ms=reply.params.get("request_ms"), eval_count=reply.params.get("eval_count"),
                eval_ms=reply.params.get("eval_ms"), model_text=outcome.text,
                outcome={"status": outcome.status, "class": outcome.hypothesis_class, "cause": outcome.cause,
                         "fact_ids": outcome.fact_ids, "explanation": outcome.explanation,
                         "valid": outcome.status != "ERROR"},
            )
            if outcome.status == "READY":
                grounding = check_grounding(outcome.cause, outcome.fact_ids, item.drafts,
                                            parse_iso(json.loads(item.messages[1]["content"])["alert"]["starts_at"]))
                record["grounding"] = grounding.as_dict()
                record["published_text"] = grounding.text if grounding.status == "supported" else None
            attempts.append(record)
    return attempts, {"loaded": info["loaded"], "server_version": info["server_version"], **details}


def summarize(attempts: list[dict]) -> dict[str, dict]:
    """По каждому входу: класс, валидность и обоснование — раздельно."""
    summary: dict[str, dict] = {}
    for name in dict.fromkeys(a["input"] for a in attempts):
        rows = [a for a in attempts if a["input"] == name]
        expected = rows[0]["expected"]
        want = CLASS_CODES.get(expected, expected)
        got_classes: dict[str, int] = {}
        for row in rows:
            key = "ошибка" if row["error"] else (row["outcome"]["class"] or row["outcome"]["status"].lower()) if row["outcome"] else "—"
            got_classes[key] = got_classes.get(key, 0) + 1
        summary[name] = {
            "expected": want,
            "attempts": len(rows),
            "errors": sum(1 for r in rows if r["error"]),
            "invalid": sum(1 for r in rows if r["outcome"] and not r["outcome"]["valid"]),
            "valid": sum(1 for r in rows if r["outcome"] and r["outcome"]["valid"]),
            "class_matches": sum(
                1 for r in rows if r["outcome"] and (
                    r["outcome"]["status"] == "INSUFFICIENT" if want == "insufficient"
                    else r["outcome"]["class"] == want)),
            "grounding": {
                status: sum(1 for r in rows if r["grounding"] and r["grounding"]["status"] == status)
                for status in ("supported", "contradicted", "unsupported")
            },
            "published": sum(1 for r in rows if r["published_text"]),
            "got": got_classes,
        }
    return summary


def write_outputs(out: Path, model: str, runs: int, order: str, attempts: list[dict], meta: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    summary = summarize(attempts)
    totals = {
        "attempts": len(attempts),
        "errors": sum(1 for a in attempts if a["error"]),
        "invalid": sum(1 for a in attempts if a["outcome"] and not a["outcome"]["valid"]),
        "valid": sum(1 for a in attempts if a["outcome"] and a["outcome"]["valid"]),
        "class_matches": sum(s["class_matches"] for s in summary.values()),
        "grounding_supported": sum(s["grounding"]["supported"] for s in summary.values()),
        "grounding_contradicted": sum(s["grounding"]["contradicted"] for s in summary.values()),
        "grounding_unsupported": sum(s["grounding"]["unsupported"] for s in summary.values()),
        "published": sum(s["published"] for s in summary.values()),
    }
    inputs = {name: next(a for a in attempts if a["input"] == name)["input_hash"] for name in summary}
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    prompt_hash = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12]
    out.with_suffix(".json").write_text(
        json.dumps({"model": model, "runs": runs, "order": order, "fixed_T": FIXED_T.isoformat(),
                    "prompt_sha256": prompt_hash, "meta": meta, "stamp": stamp, "inputs": inputs,
                    "summary": summary, "totals": totals, "attempts": attempts}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    speed = generation_speed([a for a in attempts if not a["error"]])
    lines = [
        f"# Проверка модели {model} — {stamp}",
        "",
        f"Прогонов на вход: {runs}. Порядок фактов: {order}. Промпт sha256 {prompt_hash}."
        f" Единое время T: {FIXED_T.isoformat()}. Параметры: temperature {attempts[0]['params']['temperature']},"
        f" num_ctx {attempts[0]['params']['num_ctx']}, seed {attempts[0]['params']['seed']}, формат json.",
        "",
        f"Модель по данным сервера: {meta.get('requested')}; семейство {meta.get('family')},"
        f" параметры {meta.get('parameter_size')}, квантование {meta.get('quantization_level')},"
        f" digest {(meta.get('digest') or '—')[:19]}.",
        "",
        "## Сводка по входам",
        "",
        "Ожидаемый класс — ориентир для отладки, а не эталонная разметка. «Совпал класс» — класс из ответа модели."
        " «Обоснование» — серверная проверка: подтверждают ли процитированные факты названную причину"
        " (подтверждено / противоречит / не относится). Повторы одного входа — не отдельные инциденты.",
        "",
        "| вход | ожидался | попыток | ошибок | невалидных | валидных | совпал класс | обоснование (п/пр/но) | опубликовано | получено |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, s in summary.items():
        g = s["grounding"]
        got = ", ".join(f"{key} × {count}" for key, count in s["got"].items())
        lines.append(
            f"| {name} | {s['expected']} | {s['attempts']} | {s['errors']} | {s['invalid']} | {s['valid']} |"
            f" {s['class_matches']} | {g['supported']} / {g['contradicted']} / {g['unsupported']} | {s['published']} | {got} |"
        )
    lines += [
        "",
        f"Всего: попыток {totals['attempts']}, ошибок {totals['errors']}, невалидных {totals['invalid']},"
        f" валидных {totals['valid']}, совпадений класса {totals['class_matches']},"
        f" обоснование подтверждено {totals['grounding_supported']}, противоречит {totals['grounding_contradicted']},"
        f" не относится {totals['grounding_unsupported']}, опубликовано {totals['published']}."
        + (f" Скорость генерации ~{speed} ток/с." if speed else ""),
        "",
        "## Оценка текста человеком",
        "",
        "| вход | класс модели | текст модели | текст публикации | подтверждён ли смысл (заполняет человек) |",
        "|---|---|---|---|---|",
    ]
    seen = set()
    for a in attempts:
        if a["input"] in seen or not a["outcome"] or not a["outcome"]["valid"] or a["outcome"]["status"] != "READY":
            continue
        seen.add(a["input"])
        text = (a["model_text"] or "").replace("|", "\\|")
        lines.append(f"| {a['input']} | {a['outcome']['class']} | {text} | {a['published_text'] or '—'} |  |")
    lines += ["", f"Хеш входов: {', '.join(f'{name} {value}' for name, value in inputs.items())}.", ""]
    out.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")


async def main_async(args) -> int:
    settings = Settings(
        _env_file=None,
        **({"ollama_model": args.model} if args.model else {}),
        **({"ollama_url": args.url} if args.url else {}),
        prometheus_mode="replay",
        gitlab_mode="replay",
    )
    inputs = [await example_input(name, args.order) for name in EXAMPLES]
    inputs += load_cards(args.cards, args.base, args.order)
    print(f"Модель: {settings.ollama_model} | прогонов на вход: {args.runs} | порядок фактов: {args.order}"
          f" | T: {FIXED_T.isoformat()}")
    attempts, meta = await run(settings, args.runs, inputs, args.order)
    summary = summarize(attempts)
    print("| вход | ожидался | попыток | ошибок | невалидных | валидных | совпал класс | обоснование | опубликовано | получено |")
    for name, s in summary.items():
        print(f"| {name} | {s['expected']} | {s['attempts']} | {s['errors']} | {s['invalid']} | {s['valid']} |"
              f" {s['class_matches']} | {s['grounding']} | {s['published']} | {s['got']} |")
    totals = {key: sum(s[key] for s in summary.values()) for key in ("attempts", "errors", "invalid", "valid", "class_matches", "published")}
    print(f"Всего: {totals} | обоснование подтверждено {sum(s['grounding']['supported'] for s in summary.values())},"
          f" противоречит {sum(s['grounding']['contradicted'] for s in summary.values())},"
          f" не относится {sum(s['grounding']['unsupported'] for s in summary.values())}")
    speed = generation_speed([a for a in attempts if not a["error"]])
    if speed:
        print(f"Скорость генерации: ~{speed} ток/с")
    if args.out:
        out = Path(args.out)
        write_outputs(out, settings.ollama_model, args.runs, args.order, attempts, meta)
        print(f"Результаты: {out.with_suffix('.json')} и {out.with_suffix('.md')}")
    return 0 if totals["errors"] == 0 and totals["invalid"] == 0 else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=None, help="имя модели в Ollama")
    parser.add_argument("--url", default=None, help="адрес сервера Ollama")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cards", default=None, help="например 51:resources,52:pipeline — факты живых карточек")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="адрес сервиса для --cards")
    parser.add_argument("--order", default=DEFAULT_ORDER, choices=FACT_ORDERS, help="порядок метрик внутри окна")
    parser.add_argument("--out", default=None, help="префикс файлов результатов (без расширения)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
