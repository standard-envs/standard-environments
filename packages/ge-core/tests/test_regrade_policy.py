"""Grader-only retry policy shared by the API and worker."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from harbor.models.task.config import TaskOS
from manifest_rows import convention_row, copy_row

from ge_core.harbor.regrade_policy import (
    agent_outputs_recorded,
    collection_failed,
    collection_lost,
    harbor_regrade_refusal,
    recorded_trial_complete,
)


def _manifest(unit: Path, text: str) -> Path:
    """*unit* with *text* as its artifacts manifest, where Harbor's collection does."""
    (unit / "artifacts").mkdir(parents=True, exist_ok=True)
    (unit / "artifacts" / "manifest.json").write_text(text)
    return unit


def test_a_missing_or_unreadable_manifest_is_a_lost_collection(tmp_path) -> None:
    """Harbor's regrade refuses both (`read_artifact_manifest`); a full disk can
    truncate the manifest write Harbor swallows."""
    missing = tmp_path / "missing"
    missing.mkdir()
    truncated = _manifest(tmp_path / "truncated", '[{"source": "/app", "dest')
    step = _manifest(tmp_path / "multi" / "steps" / "solve", json.dumps([]))
    (step.parent / "grade").mkdir()

    assert collection_failed(missing)
    assert collection_failed(truncated)
    assert collection_failed(tmp_path / "multi")


def _without(field: str) -> dict[str, object]:
    """An `ok` copy row missing *field*."""
    return {k: v for k, v in copy_row("ok").items() if k != field}


@pytest.mark.parametrize(
    "text",
    [
        json.dumps([convention_row(), {**copy_row("ok"), "destination": []}]),
        json.dumps([convention_row(), {**copy_row("ok"), "service": {"name": "main"}}]),
        "[" * 100_000 + "]" * 100_000,
        json.dumps([convention_row(), {**copy_row("ok"), "destination": None}]),
        json.dumps([convention_row(), _without("destination")]),
        json.dumps([convention_row(), _without("status")]),
        json.dumps([convention_row(), {**copy_row("ok"), "status": "lost"}]),
        json.dumps([convention_row(), _without("type")]),
        "null",
        "\ufeff" + json.dumps([convention_row(), copy_row("ok")]),
    ],
    ids=[
        "list-destination",
        "mapping-service",
        "nested-past-recursion",
        "null-destination",
        "missing-destination",
        "missing-status",
        "unknown-status",
        "missing-type",
        "null-manifest",
        "byte-order-mark",
    ],
)
def test_a_malformed_manifest_is_a_lost_collection_not_a_crash(
    tmp_path, text: str
) -> None:
    """Harbor's own reader refuses each manifest as unreadable, so it counts as lost
    instead of raising out of ingest or passing as a good copy (reviews on #3359)."""
    from harbor.trial.regrade import RegradeError, read_artifact_manifest

    unit = _manifest(tmp_path / "trial", text)

    with pytest.raises(RegradeError, match="unreadable"):
        read_artifact_manifest(unit)
    assert collection_failed(unit)


@pytest.mark.parametrize(
    ("rows", "task_os", "lost"),
    [
        ([], TaskOS.LINUX, True),
        ([copy_row("ok")], TaskOS.LINUX, True),
        ([convention_row(), copy_row("ok")], TaskOS.LINUX, False),
        ([convention_row("empty")], TaskOS.LINUX, False),
        (
            [convention_row(task_os=TaskOS.WINDOWS), copy_row("ok")],
            TaskOS.WINDOWS,
            False,
        ),
    ],
    ids=[
        "no-rows",
        "app-only",
        "convention-and-app",
        "empty-convention-dir",
        "windows-convention-and-app",
    ],
)
def test_a_manifest_is_lost_exactly_when_harbor_never_collected_its_convention_dir(
    tmp_path, rows: list[dict[str, object]], task_os: TaskOS, lost: bool
) -> None:
    """Harbor's regrade declares the task OS's convention artifacts dir for every task
    and refuses a record with no row for it (`_artifact_coverage_problems`)."""
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.regrade import RegradeTrial, read_artifact_manifest

    unit = _manifest(tmp_path / "trial", json.dumps(rows))
    (unit / str(convention_row(task_os=task_os)["destination"])).mkdir(parents=True)
    harbor = object.__new__(RegradeTrial)
    harbor.agent_env_paths = EnvironmentPaths.for_os(task_os)

    problems = harbor._artifact_coverage_problems(
        source_artifacts_dir=unit / "artifacts",
        source_record_dir=unit,
        entries=read_artifact_manifest(unit),
        declared_artifacts=[],
    )

    assert bool(problems) is lost
    assert collection_failed(unit) is lost


def test_a_failed_copy_counts_by_service_as_harbor_judges_it(tmp_path) -> None:
    """A sidecar's colliding `/app` is `skipped` at main's destination (Harbor's
    collision rule); main's own `failed` row still refuses, a later `ok` clears it."""
    collided = [
        convention_row(),
        copy_row("failed"),
        copy_row("skipped", service="sidecar"),
    ]
    retried = [convention_row(), copy_row("failed"), copy_row("ok")]

    assert collection_failed(_manifest(tmp_path / "collided", json.dumps(collided)))
    assert not collection_failed(_manifest(tmp_path / "retried", json.dumps(retried)))


def test_a_later_ok_at_another_destination_keeps_a_failed_copy(tmp_path) -> None:
    """Harbor judges each declared destination by its own latest row, so an `ok` copy
    of `/app` to a second destination does not clear a failed one at the first."""
    other = {**copy_row("ok"), "destination": "artifacts/app-copy"}
    _manifest(
        tmp_path / "trial", json.dumps([convention_row(), copy_row("failed"), other])
    )
    assert collection_failed(tmp_path / "trial")


def test_a_failed_copy_in_any_step_manifest_is_a_lost_collection(tmp_path) -> None:
    """Harbor writes one manifest per step of a multi-step trial, and a `failed` row
    in any one of them refuses the trial, as one in a single-step trial does."""
    trial = tmp_path / "multi"
    _manifest(trial / "steps" / "solve", json.dumps([convention_row(), copy_row("ok")]))
    _manifest(trial / "steps" / "grade", json.dumps([convention_row(), copy_row("ok")]))
    assert not collection_failed(trial)

    _manifest(
        trial / "steps" / "grade", json.dumps([convention_row(), copy_row("failed")])
    )
    assert collection_failed(trial)


def test_markerless_source_exception_is_not_assumed_safe_to_regrade() -> None:
    """An exception with no phase projection cannot establish agent success."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    assert (
        source_agent_refusal(
            {
                "agent_result": {"completed": True},
                "exception_info": {"exception_type": "AgentAuthenticationError"},
            }
        )
        == "retained source agent outcome is unavailable"
    )


def test_unrecognized_source_failure_marker_is_not_assumed_safe() -> None:
    """A malformed failure projection cannot establish agent success."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    assert (
        source_agent_refusal(
            {
                "agent_result": {"completed": True},
                "_ge_attempt_failure": {"phase": None},
            }
        )
        == "retained source agent outcome is unavailable"
    )


def test_recorded_agent_failure_overrides_a_counted_error_shape() -> None:
    """A failed source is refused even when its raw result contains a reward."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = {
        "finished_at": "2026-11-20T06:00:00Z",
        "agent_result": {"n_input_tokens": 10},
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": 0.5}},
        "_ge_attempt_failure": {"phase": "agent", "code": "agent_environment_error"},
    }
    assert source_agent_refusal(payload) == "source agent failed; rerun the agent"


def test_a_multi_step_counted_error_requires_a_grade() -> None:
    """A counted step error is regradable only when its trial earned a grade."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = {
        "finished_at": "2026-11-20T06:00:00Z",
        "step_results": [
            {
                "step_name": "reviewer",
                "agent_result": {"n_input_tokens": 10},
                "exception_info": {"exception_type": "AgentSafetyRefusalError"},
            }
        ],
        "verifier_result": {"rewards": {"reward": 0.5}},
    }
    assert source_agent_refusal(payload) is None
    payload["verifier_result"] = {"rewards": {}}
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_markerless_agent_step_failure_is_refused() -> None:
    """A retained multi-step source with an agent exception is not regraded."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = {
        "step_results": [
            {
                "step_name": "reviewer",
                "agent_result": {"completed": True},
                "exception_info": {"exception_type": "AgentAuthenticationError"},
            }
        ]
    }
    assert agent_outputs_recorded(payload)
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_markerless_agent_without_model_calls_is_refused() -> None:
    """A finished source with zero calls is not presumed to have succeeded."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-20T06:00:00Z"},
    }
    assert agent_outputs_recorded(payload)
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_verifier_marker_does_not_hide_zero_call_agent() -> None:
    """A verifier exception cannot establish that an agent made model calls."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-20T06:00:00Z"},
        "exception_info": {"exception_type": "VerifierTimeoutError"},
        "_ge_attempt_failure": {"phase": "verifier", "code": "grader_exception"},
    }
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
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


def test_a_step_whose_agent_was_skipped_needs_no_agent_result() -> None:
    """A step whose setup.sh said no agent work ran no agent, so nothing is missing."""
    skipped = {**_step("report", None), "agent_skipped": True}
    payload = {
        "agent_result": None,
        "step_results": [_step("call_01", {"n_input_tokens": 10}), skipped],
    }
    assert agent_outputs_recorded(payload)


def test_a_single_step_trial_reads_the_top_level_agent_result() -> None:
    """A trial without steps keeps today's rule."""
    assert agent_outputs_recorded({"agent_result": {"n_input_tokens": 1}})
    assert not agent_outputs_recorded({"agent_result": None})
    assert not agent_outputs_recorded({"agent_result": None, "step_results": []})


def _payload(*steps: str, kept: bool = True, top: bool = False) -> dict[str, object]:
    """A trial result payload; each step (or the trial, with *top*) keeps a
    container state record when *kept*."""
    if not steps:
        record = {"path": "state", "entries": 1} if kept and top else None
        return {"agent_result": {}, "container_state": record}
    return {
        "agent_result": None,
        "step_results": [
            {
                "step_name": name,
                "container_state": (
                    {"path": f"steps/{name}/state", "entries": 1} if kept else None
                ),
            }
            for name in steps
        ],
    }


def test_a_shared_reviewer_step_regrades_without_a_recorded_container() -> None:
    """Trial 9936ea3f (ge-x632 v4, before 2026-10-15) kept no container records:
    Harbor keeps those shared steps' recorded verdicts, so its own version regrades."""
    assert (
        harbor_regrade_refusal(
            _SHARED_REVIEWERS, _payload("security", "validator", kept=False)
        )
        is None
    )
    assert (
        harbor_regrade_refusal(_SHARED_REVIEWERS, _payload("security", "validator"))
        is None
    )


def test_a_multi_step_task_with_separate_verifiers_is_regradable() -> None:
    """Separate steps grade from artifacts alone and need no container record."""
    assert (
        harbor_regrade_refusal(
            _ALL_SEPARATE, _payload("security", "validator", kept=False)
        )
        is None
    )


def test_a_single_step_task_regrades_in_either_verifier_mode() -> None:
    """A shared single-step trial without its own record keeps its recorded verdict."""
    shared = _SINGLE_STEP.format(mode="shared")
    assert (
        harbor_regrade_refusal(_SINGLE_STEP.format(mode="separate"), _payload()) is None
    )
    assert harbor_regrade_refusal(shared, _payload()) is None
    assert harbor_regrade_refusal(shared, _payload(top=True)) is None


def test_without_a_trial_only_the_task_is_checked() -> None:
    """No recorded trial to read: shared mode alone is no longer a refusal."""
    assert harbor_regrade_refusal(_SHARED_REVIEWERS) is None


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
    assert (
        harbor_regrade_refusal(_ALL_SEPARATE, _payload("security", "validator")) is None
    )
    refusal = harbor_regrade_refusal(
        _ALL_SEPARATE, _payload("security", "tests", "validator")
    )
    assert refusal is not None
    assert "steps" in refusal


def test_a_single_step_record_needs_a_single_step_task() -> None:
    """A trial recorded without steps cannot be regraded by a multi-step version."""
    assert (
        harbor_regrade_refusal(_SINGLE_STEP.format(mode="separate"), _payload()) is None
    )
    assert harbor_regrade_refusal(_ALL_SEPARATE, _payload()) is not None


def test_a_recorded_step_with_no_folder_is_incomplete(tmp_path) -> None:
    """Review: the record names three steps but only two folders shipped."""
    trial = tmp_path / "trial"
    steps = [trial / "steps" / name for name in ("security", "validator")]
    _recorded(trial, steps)
    assert recorded_trial_complete(trial, _payload("security", "validator", kept=False))
    assert not recorded_trial_complete(
        trial, _payload("security", "tests", "validator", kept=False)
    )


def test_a_malformed_stored_record_reads_as_missing() -> None:
    """Review: a record that does not parse reads like no record, so is not refused."""
    payload = {
        "agent_result": None,
        "step_results": [
            {"step_name": name, "container_state": {"entries": "many"}}
            for name in ("security", "validator")
        ],
    }
    assert harbor_regrade_refusal(_SHARED_REVIEWERS, payload) is None


def test_a_named_container_record_must_be_on_disk(tmp_path) -> None:
    """Codex review, PR 978: a result naming a state folder whose manifest was not
    retained is incomplete, so the regrade is refused before it is queued."""
    trial = tmp_path / "trial"
    steps = [trial / "steps" / name for name in ("security", "validator")]
    _recorded(trial, steps)
    payload = {
        "agent_result": None,
        "step_results": [
            {
                "step_name": name,
                "container_state": {"path": f"steps/{name}/state", "entries": 1},
            }
            for name in ("security", "validator")
        ],
    }
    assert not recorded_trial_complete(trial, payload)
    for step in steps:
        (step / "state" / "files").mkdir(parents=True)
        (step / "state" / "manifest.json").write_text('{"format": 1}')
    assert recorded_trial_complete(trial, payload)
    payload["step_results"][0]["container_state"]["path"] = "../outside"
    assert not recorded_trial_complete(trial, payload)


def test_a_record_harbor_refused_to_regrade_carries_that_refusal() -> None:
    """Trial a5f997fa (2026-10-25): Batch's grader phase is itself Harbor's regrade, so
    the record already says why the same version can never grade it."""
    from ge_core.harbor.regrade_policy import (
        HARBOR_COMMIT_KEY,
        recorded_regrade_refusal,
    )

    running = "8b4b2d46b42f9082cd556fb1a95fef857ffee051"
    refused = {
        HARBOR_COMMIT_KEY: running,
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                "Task 'apex-agents-v1.1/world-420-lb-02-d6b33bef' cannot regrade "
                "source trial 'sha256-af1caf8d7200ccf393a320102__dQTrTZZ': "
                "/logs/agent/trajectory.json: collection failed in the source "
                "trial; the record does not contain it"
            ),
        },
    }

    refusal = recorded_regrade_refusal(refused, running)

    assert refusal is not None and refusal.startswith("Harbor already refused")
    assert "/logs/agent/trajectory.json: collection failed" in refusal
    timeout = {"exception_info": {"exception_type": "VerifierTimeoutError"}}
    assert recorded_regrade_refusal(timeout, running) is None
    assert recorded_regrade_refusal({"exception_info": None}, running) is None


def test_a_refusal_binds_only_while_the_harbor_that_recorded_it_runs() -> None:
    """d318e93d's model.patch refusal came from d74ee938, which 8b4b2d46 fixed: a
    record refused by another Harbor, or one ingest never stamped, may regrade again."""
    from ge_core.harbor.regrade_policy import (
        HARBOR_COMMIT_KEY,
        recorded_regrade_refusal,
    )

    info = {
        "exception_type": "RegradeError",
        "exception_message": (
            "Task 'dev-admin/superjson-error-stack-serialization-fork' cannot regrade "
            "source trial 'source': /logs/artifacts/model.patch: skipped in the source "
            "trial (host-path collision); the recorded bytes belong to a different "
            "artifact"
        ),
    }
    fixed = "8b4b2d46b42f9082cd556fb1a95fef857ffee051"
    old = {
        HARBOR_COMMIT_KEY: "d74ee93800000000000000000000000000000000",
        "exception_info": info,
    }

    assert recorded_regrade_refusal(old, fixed) is None
    assert recorded_regrade_refusal({"exception_info": info}, fixed) is None
    assert recorded_regrade_refusal({**old, HARBOR_COMMIT_KEY: fixed}, None) is None


def _one_trial_source(**extra: object) -> dict[str, object]:
    """A source trial's stored shape: zero counters, a finished agent and job usage."""
    return {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {
            "requests": 3,
            "failed_requests": 1,
            "scope": "job",
        },
        **extra,
    }


def test_source_gateway_requests_counts_answered_calls_only() -> None:
    """A refused request reached no model, so only answered calls prove one."""
    from ge_core.harbor.regrade_policy import source_gateway_requests

    payload = _one_trial_source()
    assert source_gateway_requests(payload) == 2
    payload["_ge_gateway_usage"] = {"requests": 4, "scope": "job"}
    assert source_gateway_requests(payload) == 4
    payload["_ge_gateway_usage"] = {"requests": 1, "failed_requests": 3, "scope": "job"}
    assert source_gateway_requests(payload) == 0
    payload["_ge_gateway_usage"] = {"requests": 4, "failed_requests": 0}
    assert source_gateway_requests(payload) is None
    payload["_ge_gateway_usage"] = {"requests": "4", "scope": "job"}
    assert source_gateway_requests(payload) is None


def test_a_zero_counter_agent_with_answered_calls_is_admitted() -> None:
    """Zero recorded usage plus calls the gateway answered admits the source; without
    those calls the same payload stays withheld."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source()
    assert source_agent_refusal(payload, 2) is None
    assert (
        source_agent_refusal(payload, 0)
        == "retained source agent outcome is unavailable"
    )
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_answered_calls_without_a_finished_execution_stay_refused() -> None:
    """A positive count only proves the agent ran when its execution finished."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        agent_execution={}, exception_info={"exception_type": "VerifierTimeoutError"}
    )
    assert (
        source_agent_refusal(payload, 2)
        == "retained source agent outcome is unavailable"
    )


def test_a_markerless_verifier_timeout_with_answered_calls_is_admitted() -> None:
    """A grading-only exception is admitted when answered calls prove the agent ran,
    and refused when they do not."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        exception_info={"exception_type": "VerifierTimeoutError"}
    )
    assert source_agent_refusal(payload, 2) is None
    assert (
        source_agent_refusal(payload, 0)
        == "retained source agent outcome is unavailable"
    )


def test_answered_calls_do_not_admit_a_recorded_agent_failure() -> None:
    """A recorded agent-phase failure is refused whatever the gateway answered."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        _ge_attempt_failure={"phase": "agent", "code": "agent_error"}
    )
    assert source_agent_refusal(payload, 2) == "source agent failed; rerun the agent"


def test_a_step_agent_failure_still_refuses_a_graded_grader_exception() -> None:
    """A top-level grader exception with answered calls does not hide a step's own
    agent failure."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        exception_info={"exception_type": "VerifierTimeoutError"},
        step_results=[
            {
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": "AgentTimeoutError"},
            }
        ],
    )
    assert (
        source_agent_refusal(payload, 2)
        == "retained source agent outcome is unavailable"
    )


def test_a_step_verifier_timeout_with_proof_is_grading_only() -> None:
    """A step's grader exception with answered calls does not withhold the source."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        step_results=[
            {
                "agent_result": {
                    "n_input_tokens": 0,
                    "n_cache_tokens": 0,
                    "n_output_tokens": 0,
                },
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": "VerifierTimeoutError"},
            }
        ]
    )
    assert source_agent_refusal(payload, 2) is None


def test_a_verifier_marker_does_not_hide_a_step_agent_failure() -> None:
    """A verifier marker plus proof still refuses a step's own agent failure."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        _ge_attempt_failure={"phase": "verifier"},
        step_results=[
            {
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": "AgentTimeoutError"},
            }
        ],
    )
    assert (
        source_agent_refusal(payload, 2)
        == "retained source agent outcome is unavailable"
    )


def test_a_finished_multi_step_source_with_answered_calls_is_admitted() -> None:
    """Every step's agent output recorded and execution finished is the multi-step
    proof; answered calls admit it."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    step = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
    }
    payload = _one_trial_source(step_results=[step, {**step}])
    assert source_agent_refusal(payload, 2) is None
    assert (
        source_agent_refusal(payload, 0)
        == "retained source agent outcome is unavailable"
    )


def test_an_agent_shared_quota_error_is_not_grading_only() -> None:
    """ApiUsageLimitError can come from the agent phase, so proof that the agent ran
    does not make it a grading-only exception."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(exception_info={"exception_type": "ApiUsageLimitError"})
    assert (
        source_agent_refusal(payload, 2)
        == "retained source agent outcome is unavailable"
    )


def test_an_unproven_step_timeout_is_refused() -> None:
    """A step's timeout without proof or a recorded call is not grading-only."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        step_results=[
            {
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": "VerifierTimeoutError"},
            }
        ]
    )
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_a_step_whose_agent_never_finished_is_refused() -> None:
    """Recorded tokens do not prove a step whose agent execution never finished."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        step_results=[
            {
                "agent_result": {"n_input_tokens": 10},
                "agent_execution": {},
                "exception_info": {"exception_type": "VerifierTimeoutError"},
            }
        ]
    )
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_a_skipped_agent_steps_timeout_does_not_block_a_grading_retry() -> None:
    """A step Harbor skipped started no agent, so its verifier timeout is grading-only
    even for a zero-call source (the step ran no agent to prove)."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        step_results=[
            {
                "agent_skipped": True,
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {},
                "exception_info": {"exception_type": "VerifierTimeoutError"},
            }
        ]
    )
    # A zero-call source: the fixture's job usage and top-level agent record do not
    # belong to this case.
    payload.pop("_ge_gateway_usage")
    payload["agent_result"] = {"n_input_tokens": 0}
    assert source_agent_refusal(payload) is None


def test_a_steps_grader_timeout_with_job_proof_is_grading_only() -> None:
    """The step-local branch admits a verifier timeout when the job's calls prove the
    source ran, without requiring usage from that step."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        step_results=[
            {
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": "VerifierTimeoutError"},
            }
        ]
    )
    assert source_agent_refusal(payload, 2) is None


def test_a_malformed_step_exception_type_is_refused_not_raised() -> None:
    """A step exception whose type is not a string is unclassified, never a crash."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    payload = _one_trial_source(
        step_results=[
            {
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": ["not", "a", "string"]},
            }
        ]
    )
    assert (
        source_agent_refusal(payload) == "retained source agent outcome is unavailable"
    )


def test_a_lost_collection_needs_recorded_agent_output_and_no_exception(
    tmp_path,
) -> None:
    """`collection_lost` counts a failed or missing manifest only for a trial whose
    agent recorded output and where no unit, top or step, recorded an exception."""
    ran = {"agent_result": {"n_input_tokens": 10}, "exception_info": None}
    raised = {"exception_type": "VerifierTimeoutError"}
    failed = _manifest(
        tmp_path / "failed", json.dumps([convention_row(), copy_row("failed")])
    )
    ok = _manifest(tmp_path / "ok", json.dumps([convention_row(), copy_row("ok")]))
    missing = tmp_path / "missing"
    missing.mkdir()

    assert collection_lost(failed, ran)
    assert collection_lost(missing, ran)
    assert not collection_lost(ok, ran)
    assert not collection_lost(failed, {**ran, "agent_result": None})
    assert not collection_lost(failed, {**ran, "exception_info": raised})
    assert not collection_lost(
        failed, {**ran, "step_results": [{**ran, "exception_info": raised}]}
    )


@pytest.mark.parametrize(
    "exception_type",
    ["JudgeCliStaleError", "JudgeCliCheckFailedError", "AddRewardkitDirError"],
)
def test_verifier_stage_cli_and_rewardkit_errors_admit_regrade_with_proof(
    exception_type: str,
) -> None:
    """Verifier-only setup/judge-CLI exceptions never prove agent failure, so a proved
    single-step or multi-step source trial admits grading-only regrade."""
    from ge_core.harbor.regrade_policy import source_agent_refusal

    single = _one_trial_source(exception_info={"exception_type": exception_type})
    assert source_agent_refusal(single, 2) is None
    assert (
        source_agent_refusal(single) == "retained source agent outcome is unavailable"
    )

    stepped = _one_trial_source(
        step_results=[
            {
                "agent_result": {"n_input_tokens": 0},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "exception_info": {"exception_type": exception_type},
            }
        ]
    )
    assert source_agent_refusal(stepped, 2) is None
    assert (
        source_agent_refusal(stepped) == "retained source agent outcome is unavailable"
    )


def test_collection_failed_refuses_artifact_manifest_over_64_mib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An artifact manifest over 64 MiB is refused as a failed collection."""
    import io
    from typing import Any

    from ge_core.harbor import regrade_policy
    from ge_core.layer_manifest import LayerEntry
    from ge_core.task_tree import LazyFiles, ManifestTree

    prefix = json.dumps([convention_row()]).encode()
    cap = 64 * 1024 * 1024
    total_size = cap + 1
    reads: list[int] = []

    class _OverCapStream(io.RawIOBase):
        """Serve a valid manifest prefix followed by trailing spaces."""

        def __init__(self) -> None:
            """Start streaming from byte zero."""
            self._pos = 0

        def readable(self) -> bool:
            """Report this stream as readable."""
            return True

        def readinto(self, buffer: Any) -> int:
            """Fill *buffer* with prefix bytes then trailing spaces."""
            remaining = total_size - self._pos
            if remaining <= 0:
                return 0
            n = min(len(buffer), remaining)
            out = bytearray(b" " * n)
            if self._pos < len(prefix):
                take = min(n, len(prefix) - self._pos)
                out[:take] = prefix[self._pos : self._pos + take]
            buffer[:n] = out
            self._pos += n
            reads[-1] += n
            return n

    class _Store:
        """Serve the oversized artifact manifest stream."""

        def open_reader(self, digest: str, *, expected_size: int) -> io.RawIOBase:
            """Open a counting stream over the oversized manifest."""
            reads.append(0)
            return _OverCapStream()

    entry = LayerEntry(
        path="artifacts/manifest.json",
        digest="sha256:" + "0" * 64,
        size=total_size,
    )
    tree = ManifestTree(
        (LayerEntry(path="artifacts", directory=True), entry),
        LazyFiles({entry.path: (_Store(), entry)}, max_read=None, budget=0),  # type: ignore[dict-item]
    )

    assert collection_failed(tree.root) is True
    assert reads == []

    local_text = json.dumps([convention_row()])
    local_unit = _manifest(tmp_path / "local", local_text)
    monkeypatch.setattr(regrade_policy, "MAX_INGEST_JSON_BYTES", len(local_text))
    assert collection_failed(local_unit) is False
    monkeypatch.setattr(regrade_policy, "MAX_INGEST_JSON_BYTES", len(local_text) - 1)
    assert collection_failed(local_unit) is True
