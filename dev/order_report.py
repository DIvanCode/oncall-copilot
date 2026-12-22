"""Чувствительность к порядку фактов: таблица «вход × порядок → классы модели» по файлам model_check.py.

    python dev/order_report.py docs/results/3b-priority.json docs/results/3b-reverse.json ...

Сводит только класс, полученный моделью, по каждому входу для каждого порядка фактов. Выводов о
причине различий не делает — это замер.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")


def main(paths: list[str]) -> None:
    runs = []
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        runs.append((data["model"], data["order"], data["summary"]))
    models = list(dict.fromkeys(model for model, _, _ in runs))
    for model in models:
        orders = [order for m, order, _ in runs if m == model]
        summaries = {order: summary for m, order, summary in runs if m == model}
        inputs = list(dict.fromkeys(name for order in orders for name in summaries[order]))
        print(f"\n### {model}")
        print("| вход | ожидался | " + " | ".join(orders) + " |")
        print("|---|---|" + "---|" * len(orders))
        for name in inputs:
            cells = []
            for order in orders:
                row = summaries[order].get(name)
                cells.append(", ".join(f"{key} × {count}" for key, count in row["got"].items()) if row else "—")
            expected = next((summaries[o][name]["expected"] for o in orders if name in summaries[o]), "")
            print(f"| {name} | {expected} | " + " | ".join(cells) + " |")
        print("| всего совпал класс | | " + " | ".join(
            f"{sum(s['class_matches'] for s in summaries[order].values())}"
            f" из {sum(s['attempts'] for s in summaries[order].values())} |" for order in orders))
        print("| обоснование подтверждено | | " + " | ".join(
            f"{sum(s['grounding']['supported'] for s in summaries[order].values())} |" for order in orders))


if __name__ == "__main__":
    main(sys.argv[1:])
