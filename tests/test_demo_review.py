"""Regression checks for the demo script and the development inputs only."""
from contextlib import nullcontext
from itertools import count
from pathlib import Path
import runpy

import pytest

from app.collectors.replay import prometheus_from_replay
from app.facts import window_notes

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("existing", [49, 50, 75])
def test_repeat_after_first_page_is_full(monkeypatch, existing):
    # The API intentionally exposes at most 50 cards. Simulate a successful
    # delivery and one analysis without touching Docker or the user's stand.
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", urllib.request.urlopen)
    repeat = runpy.run_path(str(ROOT / "dev" / "demo.py"))["cmd_repeat"]
    ids = list(range(1, existing + 1))
    seq = count()
    key = existing + 1

    def send(base, path, *args, **kwargs):
        if path == "/healthz":
            return {"worker": {"processed": 1}}
        assert path == "/webhooks/alertmanager"
        first = next(seq) == 0
        if first:
            ids.append(key)
        return {"items": [{"id": key, "created": first}]}

    monkeypatch.setitem(repeat.__globals__, "profile", lambda **_: nullcontext())
    monkeypatch.setitem(repeat.__globals__, "cards", lambda base: [{"id": i} for i in ids[::-1][:50]])
    monkeypatch.setitem(repeat.__globals__, "call", send)
    monkeypatch.setitem(repeat.__globals__, "wait_healthy", lambda base: {"worker": {"processed": 0}})
    monkeypatch.setitem(repeat.__globals__, "wait_terminal",
                        lambda base, i: {"id": i, "alert": {"repeat_count": 9}})
    monkeypatch.setitem(repeat.__globals__, "journal", lambda card: card)
    repeat("", None)
    assert next(seq) == 10
    assert len(ids) == existing + 1


@pytest.mark.parametrize("path", sorted((ROOT / "dev").glob("d[0-9]*.json")) +
                         sorted((ROOT / "dev" / "cases").glob("*.json")), ids=lambda p: p.stem)
def test_development_maxima_are_consistent(path):
    source = prometheus_from_replay(str(path))
    assert source.status == "ok" and source.metrics
    assert not window_notes(source.metrics), window_notes(source.metrics)
