"""End-to-end selector transport through a generated APEX verifier."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
from harbor.utils.env import resolve_env_vars
from rewardkit.models import AgentJudge
from rewardkit.runner import _build_judge_from_toml

from ge_adapter_apex.adapter import AdapterConfig, ApexAdapter, WorldSource
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.ports.runner import JobSpec


def _render_apex_task(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    entry = {
        "task_id": "task-selector-transport",
        "task_name": "Selector Transport",
        "world_id": "world-selector-transport",
        "domain": "Management Consulting",
        "expected_output": "message_in_console",
        "gold_response_type": "text",
        "gold_response": "Reference answer",
        "prompt": "Produce a concise recommendation.",
        "rubric": [
            {
                "verifier_id": "criterion-selector-transport",
                "criteria": "The answer contains a recommendation.",
            }
        ],
    }
    (source / "tasks_and_rubrics.json").write_text(json.dumps([entry]))
    (source / "world_descriptions.json").write_text(
        json.dumps(
            [
                {
                    "world_id": entry["world_id"],
                    "world_name": "Selector Transport World",
                }
            ]
        )
    )
    adapter = ApexAdapter(
        AdapterConfig(
            source_dir=source,
            output_dir=tmp_path / "rendered",
            world_source=WorldSource.IMAGE,
        )
    )
    return adapter.convert(entry)


def test_rendered_verifier_transports_model_selector_to_pinned_rewardkit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real producer, Harbor resolver, and RewardKit consumer."""
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    rubric = tomllib.loads((task_dir / "tests" / "rubric" / "rubric.toml").read_text())
    selectors = {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "openai/gpt-5-mini",
    }

    # Start without either selector, then use the same runner boundary that a
    # submitted job crosses to populate Harbor's host environment.
    for name in selectors:
        monkeypatch.delenv(name, raising=False)
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    child_env = runner._child_env(
        JobSpec(
            job_id=uuid4(),
            harbor_job_config={"agents": [{"name": "claude-code"}]},
            extra_env=selectors,
        )
    )
    for name in selectors:
        monkeypatch.setenv(name, child_env[name])

    # Harbor resolves the generated [verifier.env] before passing it into the
    # verifier container. Rebuild that container environment from the resolved
    # values so RewardKit cannot accidentally inherit the host selectors.
    verifier_env = resolve_env_vars(task_config["verifier"]["env"])
    for name in selectors:
        monkeypatch.delenv(name)
    for name, value in verifier_env.items():
        monkeypatch.setenv(name, value)

    judge = _build_judge_from_toml(rubric["judge"])

    assert isinstance(judge, AgentJudge)
    assert judge.model == selectors["REWARDKIT_MODEL"]
    assert os.environ["REWARDKIT_MODEL"] == selectors["REWARDKIT_MODEL"]
