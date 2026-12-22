"""Строгая проверка типов в ответе модели: текстовые поля — только непустые строки (замечание ревью №2, третий пункт)."""
from __future__ import annotations

import json

import pytest

from app.config import STATUS_ERROR
from app.llm.validate import evaluate

NOT_TEXT = [["oops"], 42, 3.5, True, None, {"a": 1}, "", "   "]


@pytest.mark.parametrize("bad", NOT_TEXT)
def test_hypothesis_text_must_be_non_empty_string(bad):
    raw = json.dumps({"status": "ready", "cause": "memory_pressure", "text": bad, "fact_ids": ["F1"]})
    outcome = evaluate(raw, {"F1"})
    assert outcome.status == STATUS_ERROR and outcome.hypothesis_class is None and outcome.fact_ids == []


@pytest.mark.parametrize("field", ["missing", "next_step"])
@pytest.mark.parametrize("bad", NOT_TEXT)
def test_insufficient_fields_must_be_non_empty_strings(field, bad):
    answer = {"status": "insufficient", "missing": "Нет данных о вызываемом сервисе.", "next_step": "Проверить зависимость."}
    answer[field] = bad
    outcome = evaluate(json.dumps(answer), {"F1"})
    assert outcome.status == STATUS_ERROR and outcome.missing is None and outcome.next_step is None


@pytest.mark.parametrize("cause", [None, True, 1, ["memory_pressure"], "", "  ", "pipeline"])
def test_cause_must_be_a_known_string(cause):
    raw = json.dumps({"status": "ready", "cause": cause, "text": "Причина", "fact_ids": ["F1"]})
    assert evaluate(raw, {"F1"}).status == STATUS_ERROR


@pytest.mark.parametrize("declared", [True, 1, ["resources"], "network", "зависимость"])
def test_declared_class_must_be_a_matching_string(declared):
    raw = json.dumps({"status": "ready", "class": declared, "cause": "memory_pressure", "text": "Причина", "fact_ids": ["F1"]})
    assert evaluate(raw, {"F1"}).status == STATUS_ERROR


def test_fact_ids_must_be_non_empty_strings():
    for ids in (["F1", ""], ["F1", None], ["F1", 2], "F1", [["F1"]], []):
        raw = json.dumps({"status": "ready", "cause": "memory_pressure", "text": "Причина", "fact_ids": ids})
        assert evaluate(raw, {"F1"}).status == STATUS_ERROR
    trimmed = evaluate(json.dumps({"status": "ready", "cause": "memory_pressure", "text": " Причина ", "fact_ids": [" F1 "]}), {"F1"})
    assert trimmed.status == "READY" and trimmed.text == "Причина" and trimmed.fact_ids == ["F1"]


def test_status_must_be_a_string():
    for status in (None, True, 1, ["ready"]):
        assert evaluate(json.dumps({"status": status}), set()).status == STATUS_ERROR
