"""Grader-only retry policy shared by the API and worker."""

from __future__ import annotations

from pathlib import Path

from ge_core.harbor.regrade_policy import (
    agent_outputs_recorded,
    harbor_regrade_refusal,
    recorded_trial_complete,
)

# The code-review team task as published before 2026-10-15: reviewer steps inherit
# the task-level shared verifier, only the validator grades in its own container.
_SHARED_REVIEWERS = """
schema_version = "1.4"
multi_step_reward_strategy = "final"

[task]
name = "code-review-team/ge-x632"

[verifier]
timeout_sec = 120.0
environment_mode = "shared"

[[steps]]
name = "security"
[steps.agent]
timeout_sec = 3600.0

[[steps]]
name = "validator"
[steps.agent]
timeout_sec = 3600.0
[steps.verifier]
timeout_sec = 900.0
environment_mode = "separate"
"""

_ALL_SEPARATE = _SHARED_REVIEWERS.replace(
    'timeout_sec = 120.0\nenvironment_mode = "shared"',
    'timeout_sec = 120.0\nenvironment_mode = "separate"',
)

_SINGLE_STEP = """
[task]
name = "org/single"
[verifier]
environment_mode = "{mode}"
"""


def _step(name: str, agent_result: dict[str, object] | None) -> dict[str, object]:
    """One `step_results` row as Harbor writes it."""
    return {"step_name": name, "agent_result": agent_result, "exception_info": None}


def test_a_multi_step_trial_records_its_agent_outputs_per_step() -> None:
    """Harbor leaves the top-level agent_result null, filling each step's (9936ea3f)."""
    payload = {
        "agent_result": None,
        "step_results": [
            _step("security", {"n_input_tokens": 10}),
            _step("validator", {"n_input_tokens": 12}),
        ],
    }
    assert agent_outputs_recorded(payload)


def test_a_step_without_an_agent_result_is_not_recorded() -> None:
    """One step whose agent never finished leaves nothing to regrade for that step."""
    payload = {
        "agent_result": None,
        "step_results": [
            _step("security", {"n_input_tokens": 10}),
            _step("validator", None),
        ],
    }
    assert not agent_outputs_recorded(payload)


def test_a_single_step_trial_reads_the_top_level_agent_result() -> None:
    """A trial without steps keeps today's rule."""
    assert agent_outputs_recorded({"agent_result": {"n_input_tokens": 1}})
    assert not agent_outputs_recorded({"agent_result": None})
    assert not agent_outputs_recorded({"agent_result": None, "step_results": []})


def test_a_shared_reviewer_step_is_refused_by_harbor_rule() -> None:
    """Harbor's check_task_regradable refuses any step that resolves to shared."""
    refusal = harbor_regrade_refusal(_SHARED_REVIEWERS)
    assert refusal is not None
    assert "security" in refusal
    assert "validator" not in refusal


def test_a_multi_step_task_with_separate_verifiers_is_regradable() -> None:
    """Steps are no reason on their own: Harbor 0.24 regrades them all."""
    assert harbor_regrade_refusal(_ALL_SEPARATE) is None


def test_a_single_step_task_follows_its_verifier_mode() -> None:
    """A single-step task is regradable only with a separate verifier."""
    assert harbor_regrade_refusal(_SINGLE_STEP.format(mode="separate")) is None
    assert harbor_regrade_refusal(_SINGLE_STEP.format(mode="shared")) is not None


def test_an_unreadable_task_toml_is_refused() -> None:
    """A task.toml Harbor cannot parse cannot back a regrade."""
    assert harbor_regrade_refusal("[task\nname=") is not None


def _recorded(trial: Path, units: list[Path]) -> Path:
    """A trial folder with its record files and agent outputs in *units*."""
    for unit in units:
        (unit / "agent").mkdir(parents=True)
        (unit / "artifacts").mkdir()
        (unit / "artifacts" / "manifest.json").write_text("[]")
    (trial / "config.json").write_text("{}")
    (trial / "result.json").write_text("{}")
    return trial


def test_a_multi_step_tree_is_complete_without_a_top_level_agent(tmp_path) -> None:
    """Nemotron 9936ea3f's shipped tree: steps/<name>/agent and artifacts only."""
    trial = tmp_path / "trial"
    steps = [trial / "steps" / name for name in ("security", "validator")]
    assert recorded_trial_complete(_recorded(trial, steps))


def test_a_step_missing_its_manifest_is_incomplete(tmp_path) -> None:
    """Harbor's regrade reads every step's manifest; one missing refuses."""
    trial = tmp_path / "trial"
    steps = [trial / "steps" / name for name in ("security", "validator")]
    _recorded(trial, steps)
    (steps[1] / "artifacts" / "manifest.json").unlink()
    assert not recorded_trial_complete(trial)


def test_a_single_step_tree_keeps_its_top_level_layout(tmp_path) -> None:
    """A trial without steps needs agent/ and artifacts at the top, as before."""
    trial = tmp_path / "trial"
    assert recorded_trial_complete(_recorded(trial, [trial]))
    assert not recorded_trial_complete(tmp_path / "missing")


def test_a_version_whose_steps_differ_from_the_record_is_refused() -> None:
    """Harbor replays recorded steps by name and order; another list cannot grade."""
    assert harbor_regrade_refusal(_ALL_SEPARATE, ("security", "validator")) is None
    refusal = harbor_regrade_refusal(_ALL_SEPARATE, ("security", "tests", "validator"))
    assert refusal is not None
    assert "steps" in refusal


def test_a_single_step_record_needs_a_single_step_task() -> None:
    """A trial recorded without steps cannot be regraded by a multi-step version."""
    assert harbor_regrade_refusal(_SINGLE_STEP.format(mode="separate"), ()) is None
    assert harbor_regrade_refusal(_ALL_SEPARATE, ()) is not None


def test_a_recorded_step_with_no_folder_is_incomplete(tmp_path) -> None:
    """Review: the record names three steps but only two folders shipped."""
    trial = tmp_path / "trial"
    steps = [trial / "steps" / name for name in ("security", "validator")]
    _recorded(trial, steps)
    assert recorded_trial_complete(trial, ("security", "validator"))
    assert not recorded_trial_complete(trial, ("security", "tests", "validator"))
