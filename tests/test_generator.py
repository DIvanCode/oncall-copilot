"""Генератор стенда: счётчик OOM растёт дискретными событиями, а не непрерывно."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "generator", Path(__file__).resolve().parents[1] / "stand" / "generator" / "generator.py"
)
generator = importlib.util.module_from_spec(_SPEC)
sys.modules["generator"] = generator
_SPEC.loader.exec_module(generator)

OOM = {"events_s": (120.0, 150.0, 180.0), "every_s": 600.0}


def oom(dt):
    onset = 1_000_000.0
    return generator.oom_total(onset + dt, onset, OOM)


def test_oom_counter_steps_at_discrete_moments():
    assert [oom(dt) for dt in (0, 60, 119.9)] == [0.0, 0.0, 0.0]
    assert [oom(dt) for dt in (120.0, 149.9, 150.0, 180.0, 400.0)] == [1.0, 1.0, 2.0, 3.0, 3.0], "между событиями счётчик не растёт"
    assert oom(779.9) == 3.0 and oom(780.0) == 4.0 and oom(1380.0) == 5.0, "далее — по одному событию раз в every_s"
    assert {oom(dt) for dt in range(0, 2000, 7)} <= {0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0}, "только целые события"
    assert generator.oom_total(999_999.0, 1_000_000.0, OOM) == 0.0 and generator.oom_total(1_000_010.0, 1_000_000.0, None) == 0.0


def test_memory_scenario_uses_discrete_oom():
    memory = generator.SCENARIOS["memory"]
    assert "events_s" in memory["oom"] and "ramp_to" not in memory["oom"]
