"""Boundary tests plus an opt-in real native Game/LLMAgent/RunRecorder probe."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core.benchmark_agents import fm_bench


def configuration():
    return {
        "model": "gpt-4o",
        "seed": 42,
        "years": 1,
        "club": "mid",
        "param_overrides": None,
        "spend_cap_usd": 0.000001,
        "ablations": [],
        "max_tokens": 1500,
        "soft_turn_limit": 25,
        "hard_turn_limit": 40,
        "memory_mode": "flat",
    }


def test_rejects_wrong_game_before_native_import():
    recorder = SimpleNamespace(manifest={"config": configuration()})
    with pytest.raises(ValueError, match="seed"):
        fm_bench.play_task(
            SimpleNamespace(world=SimpleNamespace(seed=7)), recorder, api_key="fixture"
        )


def test_rejects_unrecorded_settings_and_missing_resume_cursor():
    cfg = configuration()
    del cfg["hard_turn_limit"]
    game = SimpleNamespace(world=SimpleNamespace(seed=42), started=False)
    recorder = SimpleNamespace(manifest={"config": cfg})
    with pytest.raises(ValueError, match="hard_turn_limit"):
        fm_bench.play_task(game, recorder, api_key="fixture")
    recorder.manifest = {"config": configuration(), "stops_completed": 1}
    with pytest.raises(ValueError, match="live packet"):
        fm_bench.play_task(game, recorder, api_key="fixture")


def test_native_arguments_follow_recorder_and_preserve_state(monkeypatch):
    received = {}
    game = SimpleNamespace(world=SimpleNamespace(seed=42), started=True)
    packet = {"stop_id": "task-stop"}
    recorder = SimpleNamespace(
        manifest={
            "config": configuration(),
            "cost": {"cost_usd": 0.25},
        }
    )

    class Agent:
        def __init__(self, **kwargs):
            received.update(kwargs)

        def play(self, supplied_game, packet):
            assert supplied_game is game
            assert packet is cursor
            return {"aborted_by_spend_cap": True}

    cursor = packet
    monkeypatch.setitem(sys.modules, "runner", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules, "runner.llm_agent", SimpleNamespace(LLMAgent=Agent)
    )
    result = fm_bench.play_task(game, recorder, api_key="fixture", packet=packet)
    assert result == {"aborted_by_spend_cap": True}
    assert received["recorder"] is recorder
    assert received["prior_spend_usd"] == 0.25
    assert received["hard_turn_limit"] == 40


NATIVE_PROBE = r"""
import importlib.util, json, sys
from pathlib import Path
from engine.game import Game
from runner import manifest
from runner.providers import LLMResponse, ToolCall, Usage

spec = importlib.util.spec_from_file_location("bridge", sys.argv[1])
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
cfg = json.loads(sys.argv[3])
manifest.RUNS_DIR = Path(sys.argv[2])
recorder = manifest.RunRecorder("native-fixture", cfg)
# This is explicitly a unit fixture, not an invented benchmark task state.
game = Game(seed=cfg["seed"], years=cfg["years"], player_club=cfg["club"])

class Provider:
    def complete(self, **kwargs):
        return LLMResponse("fixture response", [
            ToolCall("note", "append_note", {"text": "preserved fixture note"}),
            ToolCall("advance", "advance", {}),
        ], Usage(input_tokens=100, output_tokens=100))

result = bridge.play_task(game, recorder, api_key="fixture", adapter=Provider())
assert result["aborted_by_spend_cap"] is True, result
assert result["seed"] == 42
assert recorder.manifest["status"] == "finished"
assert (recorder.dir / "transcript.jsonl").exists()
assert (recorder.dir / "actions.jsonl").exists()
lines = (recorder.dir / "actions.jsonl").read_text().splitlines()
actions = [json.loads(line) for line in lines]
assert any(action.get("tool") == "append_note" for action in actions), actions
print(json.dumps({"status": "passed",
    "native_artifacts": sorted(p.name for p in recorder.dir.iterdir())}))
"""


def test_actual_native_spend_cap_preserves_committed_action(tmp_path):
    source = os.environ.get("GE_FM_BENCH_TEST_SOURCE")
    if not source:
        pytest.skip("Set GE_FM_BENCH_TEST_SOURCE to pinned source for native probe")
    env = {**os.environ, "PYTHONPATH": source}
    result = subprocess.run(
        [
            os.environ.get("GE_FM_BENCH_TEST_PYTHON", sys.executable),
            "-c",
            NATIVE_PROBE,
            str(Path(fm_bench.__file__)),
            str(tmp_path),
            json.dumps(configuration()),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
