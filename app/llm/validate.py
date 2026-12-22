"""Проверка ответа модели на сервере (FR-05). Рядом с сырым ответом публикуется только прошедший проверку."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from ..config import CLASS_CODES, STATUS_ERROR, STATUS_INSUFFICIENT, STATUS_READY
from .causes import CAUSES


@dataclass(slots=True)
class Outcome:
    status: str
    hypothesis_class: str | None = None
    # Текст модели в том виде, как она его написала. Публикуемый текст собирается из фактов (grounding).
    text: str | None = None
    fact_ids: list[str] = field(default_factory=list)
    # Причина, названная моделью (код из causes.CAUSES); класс должен ей соответствовать.
    cause: str | None = None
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


def _text(value: object) -> str | None:
    """Непустая строка после strip. Числа, коллекции, bool и null текстом не считаются."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _ready(data: dict, fact_keys: set[str]) -> Outcome:
    # Класс определяется причиной, которую назвала модель; так класс и причина не расходятся.
    cause = _text(data.get("cause"))
    if cause is None or cause not in CAUSES:
        return _invalid(f"неизвестная причина «{(cause or 'пусто')[:40]}»")
    hypothesis_class = CAUSES[cause].hypothesis_class

    text = _text(data.get("text"))
    if text is None:
        return _invalid("пустое объяснение: text должен быть непустой строкой")

    raw_ids = data.get("fact_ids")
    if not isinstance(raw_ids, list) or not raw_ids or not all(isinstance(i, str) for i in raw_ids):
        return _invalid("пустой или некорректный список fact_ids")
    ids = [i.strip() for i in raw_ids]
    if not all(ids):
        return _invalid("пустой или некорректный список fact_ids")
    unknown = [i for i in ids if i not in fact_keys]
    if unknown:
        return _invalid("ссылки на факты, которых нет в анализе: " + ", ".join(unknown[:5]))

    declared = data.get("class")
    if declared is not None:  # модель назвала класс вдобавок к причине — он обязан совпасть
        answer = (_text(declared) or "").casefold()
        answer = CLASS_CODES.get(answer) or answer
        if answer != hypothesis_class:
            return _invalid(f"класс «{answer[:40]}» не соответствует причине «{cause}»")

    return Outcome(STATUS_READY, hypothesis_class, text, list(dict.fromkeys(ids)), cause)


def _insufficient(data: dict) -> Outcome:
    missing = _text(data.get("missing"))
    next_step = _text(data.get("next_step"))
    if missing is None or next_step is None:
        return _invalid("в ответе insufficient missing и next_step должны быть непустыми строками")
    return Outcome(
        STATUS_INSUFFICIENT,
        explanation="Фактов недостаточно для обоснованной гипотезы: модель отказалась назвать причину.",
        missing=missing,
        next_step=next_step,
    )
