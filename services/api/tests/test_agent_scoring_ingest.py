"""STA-345: agent scoring reaches the persisted trial outcome."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor.models.agent.context import AgentContext
from harbor.models.task.id import LocalTaskId
from harbor.models.trial.config import TaskConfig, TrialConfig
from harbor.models.trial.result import (
    AgentInfo,
    ExceptionInfo,
    StepResult,
    TimingInfo,
    TrialResult,
)
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, RunGroupAttemptSlot
from ge_api.services import results
from ge_api.services.job_logs import scrubber_for_materials
from ge_api.services.run_group_retries import _build_frozen_grading_replacement
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.handle import PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.batch_evidence import load_phase_tree
from ge_core.harbor.evidence import EvidenceAuthority, EvidenceReason


@pytest.mark.parametrize(
    ("kind", "usage", "marker", "value"),
    [
        ("ContentPolicyViolationError", 0, "_ge_score_reason", "refusal"),
        ("AgentSafetyRefusalError", 0, "_ge_attempt_outcome", "failed"),
        ("OutputTokenExceededError", 10, "_ge_budget_zero", True),
        ("AgentTimeoutError", 10, "_ge_timeout_zero", True),
    ],
)
async def test_ingest_records_the_agent_scoring_outcome(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    usage: int,
    marker: str,
    value: str | bool,
) -> None:
    """Persist the score reason or zero marker without miscounting other limits."""
    finished = "2026-12-03T12:01:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "exception_info": {"exception_type": kind},
        "agent_execution": {"finished_at": finished},
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "verifier_result": None if usage else {"rewards": {"reward": 0.0}},
        "verifier": {"started_at": "2026-12-03T12:00:00Z"} if usage else None,
    }

    stored, rewards = await _capture_grade(
        monkeypatch, payload, results._TrialEvidence()
    )
    projected = stored["harbor_payload"]
    assert projected[marker] == value
    assert ("_ge_timeout_zero" in projected) == (kind == "AgentTimeoutError")
    assert projected["verifier_result"] == payload["verifier_result"]
    if kind != "AgentSafetyRefusalError":
        assert stored["exception_type"] is None
        assert rewards == [("reward", 0.0, "scored")]


_AT = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
_TIMING = TimingInfo(started_at=_AT, finished_at=_AT)
_TOKENS = AgentContext(n_input_tokens=10, n_cache_tokens=0, n_output_tokens=5)
_JUDGE_REFUSED = {
    "reward": {"status": "errored", "error": "judge refused", "kind": "judge"}
}


def _phase(rewards: dict[str, float] | None, kind: str | None) -> dict[str, Any]:
    """One trial's or step's phases: *rewards* None is a grader with no reward file."""
    return {
        "agent_result": _TOKENS,
        "agent_execution": _TIMING,
        "verifier": _TIMING,
        "verifier_result": None if rewards is None else {"rewards": rewards},
        "exception_info": kind
        and ExceptionInfo(
            exception_type=kind,
            exception_message="stopped",
            exception_traceback="",
            occurred_at=_AT,
        ),
    }


def _harbor_record(
    rewards: dict[str, float] | None,
    kind: str | None,
    steps: list[StepResult] | None = None,
) -> dict[str, Any]:
    """A `result.json` as Harbor dumps it, with the `reward_valid` it computes."""
    return TrialResult(
        task_name="task",
        trial_name="task__1",
        trial_uri="file:///trial",
        task_id=LocalTaskId(path=Path("/task")),
        task_checksum="checksum",
        config=TrialConfig(task=TaskConfig(path=Path("/task"))),
        agent_info=AgentInfo(name="claude-code", version="1.0.0"),
        started_at=_AT,
        finished_at=_AT,
        step_results=steps,
        **_phase(rewards, kind),
    ).model_dump(mode="json")


@pytest.mark.parametrize("rewards", [{}, None], ids=["no-rewards", "no-reward-file"])
@pytest.mark.parametrize(
    ("kind", "marker"),
    [
        ("AgentTimeoutError", "_ge_timeout_zero"),
        ("ContextLengthExceededError", "_ge_budget_zero"),
        ("OutputLengthExceededError", "_ge_budget_zero"),
    ],
)
async def test_ingest_scores_a_spent_budget_with_no_reward_zero(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    marker: str,
    rewards: dict[str, float] | None,
) -> None:
    """STA-1572: Harbor's `reward_valid: false` says nothing where there is no reward.
    A grader that times out after the agent's error leaves the no-reward-file record."""
    payload = _harbor_record(rewards, kind)
    assert payload["reward_valid"] is False

    stored, rows = await _capture_grade(monkeypatch, payload, results._TrialEvidence())

    assert rows == [("reward", 0.0, "scored")]
    assert stored["grade_status"] == "complete"
    assert stored["exception_type"] is None
    assert stored["harbor_payload"][marker] is True


@pytest.mark.parametrize(
    ("record", "errors", "grade", "expected"),
    [
        (({"reward": 1.0}, "NonZeroAgentExitCodeError"), None, "withheld", []),
        (({}, None), _JUDGE_REFUSED, "errored", [("reward", None, "errored")]),
        (
            ({}, "AgentTimeoutError"),
            _JUDGE_REFUSED,
            "errored",
            [("reward", None, "errored")],
        ),
    ],
    ids=["marked-invalid", "judge-refused", "judge-refused-after-timeout"],
)
async def test_ingest_gives_no_zero_to_a_held_or_refused_grade(
    monkeypatch: pytest.MonkeyPatch,
    record: tuple[dict[str, float], str | None],
    errors: dict[str, Any] | None,
    grade: str,
    expected: list[tuple[str, float | None, str]],
) -> None:
    """A reward marked invalid stays withheld; a refusing judge's run is errored."""
    evidence = results._TrialEvidence(reward_errors=errors)

    stored, rows = await _capture_grade(monkeypatch, _harbor_record(*record), evidence)

    assert (stored["grade_status"], rows) == (grade, expected)


async def test_ingest_gives_a_final_step_out_of_budget_no_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the final-step strategy an earlier step's reward blocks the zero: the run
    fails unscored and keeps that step's row, errored."""
    steps = [
        StepResult(step_name="s1", **_phase({"reward": 1.0}, None)),
        StepResult(step_name="s2", **_phase(None, "AgentTimeoutError")),
    ]

    stored, rows = await _capture_grade(
        monkeypatch, _harbor_record(None, None, steps), results._TrialEvidence()
    )

    assert rows == [("s1/reward", None, "errored")]
    assert stored["grade_status"] == "errored"
    assert stored["harbor_payload"]["_ge_attempt_outcome"] == "failed"


async def test_ingest_keeps_stored_rows_when_a_replay_has_no_rewards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay with no rewards and no error deletes no stored rows."""
    deletes: list[str] = []

    await _capture_grade(
        monkeypatch,
        _harbor_record(None, None),
        results._TrialEvidence(),
        deletes=deletes,
    )

    assert deletes == []


@pytest.mark.parametrize("held", [True, False], ids=["with-reward", "without"])
@pytest.mark.parametrize("place", ["trial", "verifier", "step", "step verifier"])
def test_a_grade_is_withheld_only_where_a_reward_is_there(
    place: str, held: bool
) -> None:
    """At each place the flag is read, it withholds only a reward that is there."""
    record: dict[str, Any] = {
        "verifier_result": {"rewards": {"reward": 1.0} if held else {}}
    }
    flagged = record["verifier_result"] if "verifier" in place else record
    flagged["reward_valid"] = False

    trial = {"step_results": [record]} if "step" in place else record

    assert results._reward_withheld(trial) is held


@pytest.mark.parametrize(
    ("authority", "reason", "read_sidecars", "earned", "expected"),
    [
        ("batch_attested", None, True, None, 0.0),
        ("invalid", "batch_regrade_agent_elsewhere", True, None, 0.0),
        ("invalid", "batch_task_digest_mismatch", False, None, None),
        ("invalid", "batch_output_digest_mismatch", False, None, None),
        ("invalid", "batch_phase_not_succeeded", False, None, None),
        ("invalid", "batch_source_trial_mismatch", False, None, None),
        ("invalid", "batch_task_digest_mismatch", False, 0.5, 0.5),
    ],
)
async def test_ingest_persists_a_split_budget_zero_only_with_readable_grader_evidence(
    monkeypatch: pytest.MonkeyPatch,
    authority: EvidenceAuthority,
    reason: EvidenceReason | None,
    read_sidecars: bool,
    earned: float | None,
    expected: float | None,
) -> None:
    """A split run's raw grade stands, and a synthetic zero needs checked sidecars."""
    finished = "2026-12-03T12:01:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "verifier": {"started_at": "2026-12-03T12:00:00Z"},
        "verifier_result": None if earned is None else {"rewards": {"reward": earned}},
    }
    evidence = results._TrialEvidence(
        authority=authority,
        reason=reason,
        batch_tree=True,
        reward_details_present=read_sidecars,
        agent_record={
            "finished_at": finished,
            "exception_info": {"exception_type": "OutputTokenExceededError"},
            "agent_execution": {"finished_at": finished},
            "agent_result": {
                "n_input_tokens": 10,
                "n_cache_tokens": 0,
                "n_output_tokens": 0,
            },
        },
    )

    stored, rewards = await _capture_grade(monkeypatch, payload, evidence)

    assert ("_ge_budget_zero" in stored["harbor_payload"]) == (expected == 0.0)
    assert rewards == ([] if expected is None else [("reward", expected, "scored")])


@pytest.mark.parametrize("harness", ["claude-code", "team-harness"])
@pytest.mark.parametrize(
    ("kind", "graded", "own_error", "expected", "failure"),
    [
        ("AgentTimeoutError", {"reward": 0.84}, None, 0.84, None),
        ("AgentTimeoutError", {}, "VerifierTimeoutError", None, "agent"),
        ("NonZeroAgentExitCodeError", {"reward": 0.84}, None, None, "agent"),
    ],
)
async def test_ingest_scores_a_two_vm_grade_carrying_the_agents_copied_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    harness: str,
    kind: str,
    graded: dict[str, float],
    own_error: str | None,
    expected: float | None,
    failure: str | None,
) -> None:
    """STA-1564, from the two phase trees to the stored rows: a counted agent error
    keeps its grade, for one agent or a team, and any other failure stays unscored."""
    fixture = Path(__file__).parents[3] / "packages/ge-core/tests"
    spec = importlib.util.spec_from_file_location(
        "batch_fixture", fixture / "test_gcp_batch_evidence.py"
    )
    assert spec is not None and spec.loader is not None
    batch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(batch)
    tree = batch.Tree(tmp_path)
    finished = "2026-08-28T12:00:00Z"
    batch.grade_after_agent_error(
        tree,
        kind,
        graded,
        own_error=own_error,
        fields={
            "agent_info": {"name": harness, "version": "1.0.0", "model_info": None},
            "agent_execution": {"finished_at": finished},
            "agent_result": {
                "n_input_tokens": 10,
                "n_cache_tokens": 0,
                "n_output_tokens": 5,
            },
        },
    )
    [candidate] = results._read_trial_results(
        tree.grader_out, expected_platform_job_id=tree.job_id
    ).candidates
    assert isinstance(candidate.result, dict)

    stored, rewards = await _capture_grade(
        monkeypatch, candidate.result, candidate.evidence
    )

    attempt = stored["harbor_payload"].get("_ge_attempt_failure")
    assert (attempt and attempt["phase"]) == failure
    assert [value for _, value, status in rewards if status == "scored"] == (
        [] if expected is None else [expected]
    )
    assert (stored["exception_type"] is None) == (failure is None)


@pytest.mark.parametrize("earned", [None, 0.5])
async def test_ingest_does_not_synthesize_zero_after_a_local_verifier_refusal(
    monkeypatch: pytest.MonkeyPatch, earned: float | None
) -> None:
    """Blocked local verifier evidence leaves any recorded grade as written."""
    finished = "2026-12-03T12:01:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "exception_info": {"exception_type": "OutputTokenExceededError"},
        "agent_execution": {"finished_at": finished},
        "agent_result": {
            "n_input_tokens": 10,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "verifier": {"started_at": "2026-12-03T12:00:00Z"},
        "verifier_result": None if earned is None else {"rewards": {"reward": earned}},
    }
    evidence = results._TrialEvidence(
        authority="invalid",
        reason="verifier_resource_bounds_exceeded",
        reward_details_present=False,
    )

    stored, rewards = await _capture_grade(monkeypatch, payload, evidence)

    assert "_ge_budget_zero" not in stored["harbor_payload"]
    assert rewards == ([] if earned is None else [("reward", earned, "scored")])


@pytest.mark.parametrize("agent", ["oracle", "claude-code"])
async def test_ingest_stores_a_non_zero_agent_exit_for_every_agent(
    monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    """Harbor 0.28 records the oracle's non-zero `solve.sh` exit as it does any agent's;
    ingest stores it as the trial's error whatever the verifier scored."""
    finished = "2026-12-05T23:00:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "agent_info": {"name": agent, "version": "1.0.0", "model_info": None},
        "exception_info": {
            "exception_type": "NonZeroAgentExitCodeError",
            "exception_message": "Oracle solution exited with code 3",
        },
        "agent_execution": {"finished_at": finished},
        "agent_result": {"n_input_tokens": None, "n_output_tokens": None},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "verifier": {"started_at": finished},
        "reward_valid": False,
    }

    stored, _ = await _capture_grade(monkeypatch, payload, results._TrialEvidence())

    assert stored["exception_type"] == "NonZeroAgentExitCodeError"


@pytest.mark.parametrize("agent", ["oracle", "claude-code"])
async def test_ingest_fails_a_split_runs_non_zero_agent_exit_for_every_agent(
    monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    """A split run's agent record carrying a non-zero exit fails the attempt, the
    oracle's `solve.sh` exit included, even after the grader scored it."""
    finished = "2026-12-05T23:00:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "verifier": {"started_at": finished},
        "verifier_result": {"rewards": {"reward": 1.0}},
    }
    evidence = results._TrialEvidence(
        authority="batch_attested",
        batch_tree=True,
        reward_details_present=True,
        agent_record={
            "finished_at": finished,
            "agent_info": {"name": agent, "version": "1.0.0", "model_info": None},
            "exception_info": {
                "exception_type": "NonZeroAgentExitCodeError",
                "exception_message": "Oracle solution exited with code 3",
            },
            "agent_execution": {"finished_at": finished},
            "agent_result": {"n_input_tokens": None, "n_output_tokens": None},
        },
    )

    stored, _ = await _capture_grade(monkeypatch, payload, evidence)

    assert stored["harbor_payload"].get("_ge_attempt_outcome") == "failed"


@pytest.mark.parametrize(
    ("trial_exception", "step2_exception", "verifier_result", "expected_exception"),
    [
        (
            {
                "exception_type": "EgressPolicyFatalError",
                "exception_message": "egress policy failed",
            },
            None,
            None,
            "EgressPolicyFatalError",
        ),
        (
            None,
            {
                "exception_type": "EgressPolicyFatalError",
                "exception_message": "egress policy failed",
            },
            {"rewards": {"reward": 1.0}},
            None,
        ),
    ],
)
async def test_ingest_voids_step_rewards_on_fatal_egress_error(
    monkeypatch: pytest.MonkeyPatch,
    trial_exception: dict[str, str] | None,
    step2_exception: dict[str, str] | None,
    verifier_result: dict[str, Any] | None,
    expected_exception: str | None,
) -> None:
    """EgressPolicyFatalError voids step rewards and deletes old rows on ingest."""
    finished = "2026-12-07T16:00:00Z"
    payload = {
        "id": str(uuid4()),
        "finished_at": finished,
        "agent_info": {"name": "claude-code", "version": "1.0.0", "model_info": None},
        "exception_info": trial_exception,
        "agent_execution": {"finished_at": finished},
        "agent_result": {"n_input_tokens": 100, "n_output_tokens": 50},
        "verifier_result": verifier_result,
        "step_results": [
            {
                "step_name": "step1",
                "agent_execution": {"finished_at": finished},
                "agent_result": {"n_input_tokens": 100, "n_output_tokens": 50},
                "verifier_result": {"rewards": {"reward": 1.0}},
                "exception_info": None,
            },
            {
                "step_name": "step2",
                "agent_execution": {"finished_at": finished},
                "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
                "verifier_result": None,
                "exception_info": step2_exception,
            },
        ],
        "reward_valid": False,
    }

    deletes: list[str] = []
    stored, rewards = await _capture_grade(
        monkeypatch, payload, results._TrialEvidence(), deletes=deletes
    )

    assert stored["exception_type"] == expected_exception
    assert rewards == []
    assert "trial_rewards" in deletes


async def test_ingest_rewards_deletes_prior_rows_on_step_only_fatal_egress() -> None:
    """Step-only EgressPolicyFatalError triggers DELETE of prior TrialReward rows."""
    trial_id = uuid4()
    deletes: list[str] = []
    inserts: list[str] = []

    async def execute(statement: Any) -> Mock:
        if isinstance(statement, sa.Delete) and statement.table.name == "trial_rewards":
            params = statement.compile(dialect=postgresql.dialect()).params
            assert str(params["trial_id_1"]) == str(trial_id)
            deletes.append(statement.table.name)
        if isinstance(statement, sa.Insert) and statement.table.name == "trial_rewards":
            inserts.append(statement.table.name)
        return Mock()

    writer: Any = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    payload = {
        "exception_info": None,
        "verifier_result": {"rewards": {"reward": 1.0}},
        "step_results": [
            {
                "step_name": "step1",
                "verifier_result": {"rewards": {"reward": 1.0}},
                "exception_info": None,
            },
            {
                "step_name": "step2",
                "verifier_result": None,
                "exception_info": {
                    "exception_type": "EgressPolicyFatalError",
                    "exception_message": "egress policy failed",
                },
            },
        ],
    }

    written = await results._ingest_rewards(
        writer, trial_id, payload, reward_errors=None
    )

    assert written == 0
    assert deletes == ["trial_rewards"]
    assert inserts == []


async def _capture_grade(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    evidence: results._TrialEvidence,
    *,
    deletes: list[str] | None = None,
    scrub: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, float | None, str]]]:
    """Run live ingest through its PostgreSQL reward writes against a mocked session."""

    class GradeCaptured(Exception):
        """Stop before the criterion writes, after the reward insert."""

    stored: dict[str, Any] = {}
    rewards: list[tuple[str, float | None, str]] = []

    async def scalar(statement: Any) -> Any:
        """Capture the trial upsert and return its credential source; the lookup of a
        locked task digest finds no indexed task."""
        if isinstance(statement, sa.TextClause):
            assert "FROM tasks WHERE digest" in statement.text
            return None
        assert isinstance(statement, sa.Insert) and statement.table.name == "trials"
        stored.update(statement.compile(dialect=postgresql.dialect()).params)
        return stored["credential_source"]

    async def execute(statement: Any) -> Mock:
        """Capture reward delete and insert statements, if ingest generates them."""
        if (
            deletes is not None
            and isinstance(statement, sa.Delete)
            and statement.table.name == "trial_rewards"
        ):
            params = statement.compile(dialect=postgresql.dialect()).params
            assert str(params["trial_id_1"]) == payload["id"]
            deletes.append(statement.table.name)
        if isinstance(statement, sa.Insert) and statement.table.name == "trial_rewards":
            params = statement.compile(dialect=postgresql.dialect()).params
            assert str(params["trial_id_m0"]) == payload["id"]
            rewards.append(
                (params["dimension_m0"], params["value_m0"], params["status_m0"])
            )
        return Mock(one_or_none=Mock(return_value=None))

    writer: Any = SimpleNamespace(
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(side_effect=scalar),
        scalars=AsyncMock(return_value=[]),
        get=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())
    monkeypatch.setattr(
        results, "_ingest_criterion_results", AsyncMock(side_effect=GradeCaptured)
    )

    with pytest.raises(GradeCaptured):
        await results.ingest_trial_result(
            writer,
            payload,
            job_id=uuid4(),
            _evidence=evidence,
            **({"scrub": scrub} if scrub is not None else {}),
            _quality_run=None,
            _judge_env={},
            _gateway_quantizations=(None, None),
            _uses_gateway_route=False,
            _agent_route=(None, False),
            _agent_credential_provider=None,
            _judge_credential_source=None,
            _judge_credential_provider=None,
            _judge_credential_exposed=False,
            _judge_isolation_unproven=False,
            _judge_model_exposed=False,
            _job_team_seats=(),
        )

    return stored, rewards


async def _stored_output(tree: Any, bucket_root: Path) -> Any:
    """The grader's output as Batch ingest reads it, from both shipped manifests."""
    bucket = LocalFileStorage(bucket_root)
    phases = []
    for phase in BatchPhase:
        shipped = await bucket.put_dir_layered(tree.job_dir / phase.value)
        phases.append((phase, bucket, shipped.digest))
    handle = (tree.job_dir / "handle.json").read_text()
    root = (await load_phase_tree(tree.job_id, phases, handle)).root
    return root / str(tree.job_id) / "grader" / "jobs" / str(tree.job_id)


def _write_start(
    trial: Path, session_id: str, containers: list[dict[str, Any]]
) -> None:
    """One environment's recorded start, as the Docker environment writes it."""
    trial.joinpath(f".ge-start-{session_id}.json").write_text(
        json.dumps({"containers": containers})
    )


def _batch_tree(tmp_path: Path) -> Any:
    """ge-core's two-machine fixture tree."""
    fixture = Path(__file__).parents[3] / "packages/ge-core/tests"
    spec = importlib.util.spec_from_file_location(
        "batch_fixture", fixture / "test_gcp_batch_evidence.py"
    )
    assert spec is not None and spec.loader is not None
    batch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(batch)
    return batch.Tree(tmp_path)


async def test_a_grading_machine_alone_records_no_start(tmp_path: Path) -> None:
    """STA-1574: with the agent's trial folder gone, the grading machine's restart of
    the task is not shown as the task's own start."""
    tree = _batch_tree(tmp_path)
    grader = tree.grader_out / f"trial-{tree.grader_trial_id.hex[:8]}"
    _write_start(grader, f"{grader.name}__env", [{"service": "world"}])
    shutil.rmtree(tree.agent_out / f"trial-{tree.agent_trial_id.hex[:8]}")
    tree.write_handle()

    read = await asyncio.to_thread(
        results._read_trial_results,
        tree.grader_out,
        expected_platform_job_id=tree.job_id,
    )

    [candidate] = read.candidates
    assert candidate.evidence.start_report is None


async def test_ingest_replaces_what_postgres_refuses_in_a_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """STA-1574: a NUL in a container's log, or anywhere in an uploaded part, would
    refuse the trial's row, grade and all."""
    trial = tmp_path / "trial-a"
    trial.mkdir()
    trial.joinpath("result.json").write_text(json.dumps({"id": str(uuid4())}))
    log = ["before\x00after"]
    _write_start(trial, "trial-a__env", [{"service": "world", "log": log}])
    uploaded = {"service": "main", "na\x00me": "lone \udcff half", "log": []}
    _write_start(trial, "uploaded", [uploaded])
    [candidate] = results._read_trial_results(
        tmp_path, expected_platform_job_id=None
    ).candidates
    assert isinstance(candidate.result, dict)
    scrubber, _ = scrubber_for_materials(["made-up-run-key-9f2c41d7"])

    stored, _ = await _capture_grade(
        monkeypatch, candidate.result, candidate.evidence, scrub=scrubber
    )

    world, main = stored["harbor_payload"]["_ge_start"]["containers"]
    assert world["log"] == ["before\ufffdafter"]
    assert (main["na\ufffdme"], main["service"]) == ("lone ? half", "main")


async def test_ingest_drops_a_start_row_that_nests_past_its_walk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """STA-1574: an uploaded part nested past the stack would end the job's ingest."""
    trial = tmp_path / "trial-a"
    trial.mkdir()
    trial.joinpath("result.json").write_text(json.dumps({"id": str(uuid4())}))
    deep = "[" * 2000 + "]" * 2000
    trial.joinpath(".ge-start-trial-a__env.json").write_text(
        f'{{"containers": [{{"service": "world", "log": ["up"]}}, {{"log": {deep}}}], '
        f'"collectors": [{{"error": {deep}}}], "startup": {{"error": {deep}}}}}'
    )
    [candidate] = results._read_trial_results(
        tmp_path, expected_platform_job_id=None
    ).candidates
    assert isinstance(candidate.result, dict)
    scrubber, _ = scrubber_for_materials(["made-up-run-key-9f2c41d7"])

    stored, _ = await _capture_grade(
        monkeypatch, candidate.result, candidate.evidence, scrub=scrubber
    )

    start = stored["harbor_payload"]["_ge_start"]
    assert [row["service"] for row in start["containers"]] == ["world"]
    assert (start["collectors"], start["startup"]) == ([], None)


@pytest.mark.parametrize("machines", ["one", "two", "two-stored"])
async def test_ingest_keeps_the_recorded_start_with_the_run_key_masked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, machines: str
) -> None:
    """STA-1574: the run's scrubber masks a key in a container's log, on one machine and
    on two, from folders or the stored tree Batch reads, and missing files are named."""
    key = "made-up-run-key-9f2c41d7"
    two_vm = machines != "one"
    if two_vm:
        tree = _batch_tree(tmp_path)
        output, job_id = tree.grader_out, tree.job_id
        agent = tree.agent_out / f"trial-{tree.agent_trial_id.hex[:8]}"
        grader = output / f"trial-{tree.grader_trial_id.hex[:8]}"
    else:
        output, job_id = tmp_path, None
        agent = grader = tmp_path / "trial-a"
        agent.joinpath("artifacts").mkdir(parents=True)
        agent.joinpath("result.json").write_text(json.dumps({"id": str(uuid4())}))
    log = [f"login refused for {key}"]
    _write_start(agent, f"{agent.name}__env", [{"service": "world", "log": log}])
    _write_start(grader, "trial-a__verifier__trial", [{"service": "main", "log": []}])
    agent.joinpath("artifacts/manifest.json").write_text(
        json.dumps(
            [
                {"source": "/logs/artifacts", "status": "empty"},
                {"source": "/app/report.md", "status": "absent"},
            ]
        )
    )
    if two_vm:
        tree.write_handle()
    if machines == "two-stored":
        output = await _stored_output(tree, tmp_path / "bucket")
    batch_read = await asyncio.to_thread(
        results._read_trial_results, output, expected_platform_job_id=job_id
    )
    [candidate] = batch_read.candidates
    assert isinstance(candidate.result, dict)
    scrubber, _ = scrubber_for_materials([key])

    stored, _ = await _capture_grade(
        monkeypatch, candidate.result, candidate.evidence, scrub=scrubber
    )

    start = stored["harbor_payload"]["_ge_start"]
    assert key not in json.dumps(start)
    assert start["containers"][0]["log"][0].startswith("login refused for ")
    assert [(row["service"], row["grader"]) for row in start["containers"]] == [
        ("world", False),
        ("main", True),
    ]
    assert start["missing_files"] == ["/app/report.md"]


def _regrade(purpose: str, source: JobSubmission) -> JobSubmission:
    """The job that grades *source*'s agent output: the real frozen retry, which copies
    its submitter, or a grading "author" pressed."""
    if purpose == "frozen-retry":
        slot = RunGroupAttemptSlot(task_id=source.task_id)
        return _build_frozen_grading_replacement(source, slot, ())
    return JobSubmission(
        job_id=uuid4(), submitted_by="author", source_agent_job_id=source.job_id
    )


@pytest.mark.parametrize(
    ("purpose", "runner", "found", "kept"),
    [
        pytest.param("judge", "runner", True, False, id="another-persons-run"),
        pytest.param("judge", "author", True, True, id="own-run"),
        pytest.param("frozen-retry", "runner", True, True, id="frozen-retry"),
        pytest.param("judge", "author", False, False, id="source-job-gone"),
    ],
)
async def test_a_grading_job_keeps_only_its_own_submitters_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    purpose: str,
    runner: str,
    found: bool,
    kept: bool,
) -> None:
    """STA-1574: a grading-only Batch job mounts the source run's trial folder, whose
    log lines can hold that run's key, and its trial is its own submitter's to read."""
    tree = _batch_tree(tmp_path)
    source = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=runner,
        task_id=uuid4(),
        harbor_job_config={},
        retained_output_ref="cas:sha256:" + "9" * 64,
        env=[],
        sandbox_images=[],
        sandbox_gpus=[],
    )
    job = _regrade(purpose, source)
    agent = tree.agent_out / f"trial-{tree.agent_trial_id.hex[:8]}"
    _write_start(agent, f"{agent.name}__env", [{"service": "world", "log": ["a line"]}])
    tree.write_handle(
        regrade_source_job_id=source.job_id,
        agent=PhaseRecord(output_digest="sha256:" + "9" * 64),
    )
    tree.agent_out.rename(tree.agent_out.parent / str(source.job_id))
    read = await asyncio.to_thread(
        results._read_trial_results,
        tree.grader_out,
        expected_platform_job_id=tree.job_id,
    )
    assert read.candidates[0].evidence.start_report is not None

    async def scalar(statement: Any) -> Any:
        """The locked grading job, then the submitter of the job it names as source."""
        if job.job_id in statement.compile().params.values():
            return job
        assert source.job_id in statement.compile().params.values()
        return runner if found else None

    replayed = AsyncMock(return_value="stored")
    monkeypatch.setattr(results, "_receipt_replay_outcome", replayed)

    await results.ingest_job_result(
        SimpleNamespace(scalar=scalar),  # type: ignore[arg-type]
        job.job_id,
        {"id": str(uuid4())},
        submitted_by=job.submitted_by,
        _trial_candidates=read.candidates,
    )

    [candidate] = replayed.await_args.kwargs["candidates"]
    assert (candidate.evidence.start_report is not None) is kept
    assert candidate.result == read.candidates[0].result
    unstarted = {"start_report": None}
    assert replace(candidate.evidence, **unstarted) == replace(
        read.candidates[0].evidence, **unstarted
    )
