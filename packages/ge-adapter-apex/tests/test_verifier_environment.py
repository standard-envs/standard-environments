"""End-to-end selector transport through a generated APEX verifier."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
from harbor.utils.env import resolve_env_vars

from ge_adapter_apex.adapter import AdapterConfig, ApexAdapter, WorldSource
from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeJobEnvironment
from ge_core.models.job_env import JOB_ENV_SELECTOR_VALUES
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
        "REWARDKIT_MODEL": "gpt-5.2",
    }
    referenced = {
        match.group(1)
        for value in task_config["verifier"]["env"].values()
        if (match := re.fullmatch(r"\$\{([^}:]+)(?::-[^}]*)?\}", value))
    }

    # Start without any provider/selector value referenced by the task. Tests
    # must not read a developer's real API key merely because it was exported
    # in the shell running pytest.
    for name in referenced:
        monkeypatch.delenv(name, raising=False)
    # RewardKit imports LiteLLM, whose default is a mutable remote model-map
    # fetch during import. Force its pinned local backup before importing it.
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from rewardkit.agents import get_agent, known_agents
    from rewardkit.models import AgentJudge
    from rewardkit.runner import _build_judge_from_toml

    assert JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"] == known_agents()
    assert JOB_ENV_SELECTOR_VALUES["REWARDKIT_MODEL"] == frozenset({"gpt-5.2"})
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
    for name in referenced:
        monkeypatch.delenv(name, raising=False)
    for name, value in verifier_env.items():
        monkeypatch.setenv(name, value)

    judge = _build_judge_from_toml(rubric["judge"])

    assert isinstance(judge, AgentJudge)
    assert judge.model == selectors["REWARDKIT_MODEL"]
    # RewardKit 0.1.7's Codex backend passes the selected model through without
    # the provider prefix that Codex itself does not accept.
    assert get_agent(judge.agent).model_args(judge.model) == ["-m", "gpt-5.2"]
    assert os.environ["REWARDKIT_MODEL"] == selectors["REWARDKIT_MODEL"]
    assert os.environ["ANTHROPIC_API_KEY"] == ""
    assert os.environ["OPENAI_API_KEY"] == ""


@pytest.mark.parametrize(
    "selectors",
    [
        {"REWARDKIT_MODEL": "gpt-5.2"},
        {
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
    ],
)
def test_rendered_verifier_rejects_model_without_reviewed_codex_pairing(
    tmp_path: Path, selectors: dict[str, str]
) -> None:
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    verifier_env = task_config["verifier"]["env"]
    assert {
        name: verifier_env[name] for name in ("REWARDKIT_JUDGE", "REWARDKIT_MODEL")
    } == {
        "REWARDKIT_JUDGE": "${REWARDKIT_JUDGE:-}",
        "REWARDKIT_MODEL": "${REWARDKIT_MODEL:-}",
    }

    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    with pytest.raises(UnsafeJobEnvironment) as excinfo:
        runner._child_env(
            JobSpec(
                job_id=uuid4(),
                harbor_job_config={"agents": [{"name": "claude-code"}]},
                extra_env=selectors,
            )
        )

    error = str(excinfo.value)
    assert "REWARDKIT_MODEL" in error
    assert all(value not in error for value in selectors.values())
