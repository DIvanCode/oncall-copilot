"""Проверка ответа модели на сервере (FR-05). Рядом с сырым ответом публикуется только прошедший проверку."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from ..config import CLASS_CODES, HYPOTHESIS_CLASSES, STATUS_ERROR, STATUS_INSUFFICIENT, STATUS_READY


@dataclass(slots=True)
class Outcome:
    status: str
    hypothesis_class: str | None = None
    text: str | None = None
    fact_ids: list[str] = field(default_factory=list)
    # Пояснение исхода для INSUFFICIENT и ERROR; пробел и следующий шаг — для INSUFFICIENT.
    explanation: str | None = None
    missing: str | None = None
    next_step: str | None = None


def _invalid(reason: str) -> Outcome:
    return Outcome(STATUS_ERROR, explanation=f"Ответ модели не прошёл проверку: {reason}")


def evaluate(raw: str | None, fact_keys: set[str], error: str | None = None) -> Outcome:
    """Строгая проверка: неизвестный класс, пустой список, чужой факт, битый JSON — ERROR."""
    if error is not None:
        return Outcome(STATUS_ERROR, explanation=f"Модель не дала ответ: {error}")
    if not isinstance(raw, str) or not raw.strip():
        return Outcome(STATUS_ERROR, explanation="Модель не дала ответ: пустой ответ")

    try:
        data = json.loads(raw)
    except ValueError:
        return _invalid("ответ не является JSON")
    if not isinstance(data, dict):
        return _invalid("ответ не является объектом JSON")

    status = data.get("status")
    if status == "ready":
        return _ready(data, fact_keys)
    if status == "insufficient":
        return _insufficient(data)
    return _invalid(f"неизвестный статус «{str(status)[:40]}»")


def _ready(data: dict, fact_keys: set[str]) -> Outcome:
    # Класс должен быть одним из четырёх кодов; русское написание класса тоже принимается.
    answer = str(data.get("class") or "").strip().casefold()
    hypothesis_class = CLASS_CODES.get(answer) or (answer if answer in HYPOTHESIS_CLASSES else None)
    if hypothesis_class is None:
        return _invalid(f"неизвестный класс причины «{answer[:40] or 'пусто'}»")

    text = str(data.get("text") or "").strip()
    if not text:
        return _invalid("пустое объяснение")

    ids = data.get("fact_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        return _invalid("пустой или некорректный список fact_ids")
    unknown = [i for i in ids if i not in fact_keys]
    if unknown:
        return _invalid("ссылки на факты, которых нет в анализе: " + ", ".join(unknown[:5]))

    ordered = list(dict.fromkeys(ids))
    return Outcome(STATUS_READY, hypothesis_class, text, ordered)


def _insufficient(data: dict) -> Outcome:
    missing = str(data.get("missing") or "").strip()
    next_step = str(data.get("next_step") or "").strip()
    if not missing or not next_step:
        return _invalid("в ответе insufficient нет описания пробела или следующего шага")
    return Outcome(
        STATUS_INSUFFICIENT,
        explanation="Фактов недостаточно для обоснованной гипотезы: модель отказалась назвать причину.",
        missing=missing,
        next_step=next_step,
    )
