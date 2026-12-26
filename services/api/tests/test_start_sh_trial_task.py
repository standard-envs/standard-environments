"""STA-1585: the trial of a run a package's own `start.sh` started keeps its task."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_team_ingest_and_rubrics import _MockIngestSession

from ge_api.db.tables import JobSubmission
from ge_api.services import results
from ge_cli_core.team import TEAM_HARNESS
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.batch_evidence import (
    _CANCELLATION_PAYLOAD,
    _CANCELLATION_PREFIX,
    tree_digest,
)
from ge_core.harbor.team_evidence import planned_roster
from ge_core.models.market import CredentialSource

#: The launcher's copy of the task, whose added files give it a digest no task has.
RAN = "sha256:" + "7" * 64
SEATS = ("orchestrator", "agent1")


def _write(path: Path, document: Any) -> None:
    """Write *document* as JSON at *path*, with its folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


def _launcher_run(
    root: Path, job_id: UUID, trial_id: UUID, *, cancelled: bool = False
) -> Path:
    """The shipped tree of a run its launcher finished and graded on one machine."""
    phase = root / str(job_id) / "agent"
    output = phase / "jobs" / str(job_id)
    trial = output / "task__AbC123"
    seats = {
        name: {"cli": "codex", "model": "m", "trajectory": f"{name}/trajectory.json"}
        for name in SEATS
    }
    _write(output / "result.json", {"id": str(uuid4()), "n_total_trials": 1})
    _write(trial / "lock.json", {"schema_version": 2, "task": {"digest": RAN}})
    _write(
        trial / "result.json",
        {
            "id": str(trial_id),
            "task_name": "acme/made-up",
            "trial_name": trial.name,
            "task_id": {"path": "/work/package/task"},
            "agent_info": {"name": TEAM_HARNESS, "version": "1", "model_info": None},
            "agent_result": {"cost_usd": None, "metadata": {"team": {"seats": seats}}},
            "verifier_result": {"rewards": {"reward": 0.5}},
            "verifier_environment_mode": "separate",
            "exception_info": None,
            "config": {"task": {"path": "/work/package/task"}},
            "reward_valid": True,
        },
    )
    launched = {"launch_utc": "2026-12-24T13:21:00Z", "cli": "codex", "model": "m"}
    _write(
        trial / "agent" / "hub" / "lifecycle.json",
        {"seats": dict.fromkeys(SEATS, launched)},
    )
    for name in SEATS:
        _write(
            trial / "agent" / name / "trajectory.json",
            {
                "agent": {"name": "codex", "version": "1", "model_name": "m"},
                "steps": [{"step_id": 1, "source": "agent", "message": "made up"}],
                "final_metrics": {"total_steps": 1},
            },
        )
    state = phase / "evidence" / (".harbor-state-" + "a" * 32)
    _write(state / "child-exit.json", {})
    (state / "hmac.key").write_bytes(b"k")
    if cancelled:
        receipt = f"{_CANCELLATION_PREFIX}{trial_id}.json"
        (state / receipt).write_bytes(_CANCELLATION_PAYLOAD)
    handle = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="r",
        bucket="b",
        phase=BatchPhase.AGENT,
        agent=PhaseRecord(
            state="SUCCEEDED",
            harbor_status="succeeded",
            output_digest=tree_digest(phase),
        ),
        graded_in_place=True,
    )
    (root / str(job_id) / "handle.json").write_text(handle.model_dump_json())
    return output


@pytest.mark.parametrize("named", [True, False], ids=["start-sh", "ordinary"])
async def test_a_trial_the_digest_cannot_place_takes_the_task_its_job_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """The task the job names wins; without one the digest decides, as before."""
    job_id, trial_id, job_task, digest_task = (uuid4() for _ in range(4))
    job = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        submitted_at=datetime(2026, 12, 24, tzinfo=UTC),
        harbor_job_config={},
    )
    session = _MockIngestSession(job_submission=job)
    answer = session.scalar

    async def scalar(statement: Any) -> Any:
        """Answer the lookup of a task by the digest the trial ran."""
        if isinstance(statement, sa.TextClause) and "FROM tasks" in str(statement):
            assert statement.compile().params == {"digest": RAN}
            return digest_task
        return await answer(statement)

    monkeypatch.setattr(session, "scalar", scalar)
    for name in ("_intern_agent", "_intern_model", "notify_leaderboard_pages"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    for name in ("project_retained_job_metrics", "record_trial_serving_providers"):
        monkeypatch.setattr(results, name, AsyncMock())
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )

    summary = await results.ingest_job_result(
        cast(AsyncSession, session),
        job_id,
        {"id": str(uuid4()), "n_total_trials": 1},
        credential_source=CredentialSource.OWNER_KEYS,
        output_dir=_launcher_run(tmp_path, job_id, trial_id),
        resolve_task_by_digest=not named,
        slot_task_id=job_task if named else None,
    )

    assert (summary.n_trials, summary.n_rewards) == (1, 1)
    stored = session.trials[trial_id]
    assert stored["task_id"] == (job_task if named else digest_task)
    assert stored["task_digest"] == RAN
    assert {
        row["seat_name"]: row["trajectory_path"]
        for row in session.team_members[trial_id]
    } == {name: f"agent/{name}/trajectory.json" for name in SEATS}


ROSTER = b"""
[[metadata.team.members]]
name = "orchestrator"
role = "lead"
cli = "claude"
model = "claude-opus-5-6"
reasoning = "high"

[[metadata.team.members]]
name = "agent1"
cli = "codex"
model = "gpt-6-luna"
reasoning = "xhigh"
"""


def _roster_job(job_id: UUID, config: dict[str, Any], **columns: Any) -> JobSubmission:
    """A stored job that names its tasks and picks in *config*."""
    return JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        submitted_at=datetime(2026, 12, 25, tzinfo=UTC),
        harbor_job_config=config,
        **columns,
    )


@pytest.fixture
def stored_version(monkeypatch: pytest.MonkeyPatch) -> str:
    """The digest of the one stored version whose `task.toml` holds `ROSTER`."""
    ran = "sha256:" + "1" * 64

    async def read(_storage: Any, digest: str, patterns: Any) -> dict[str, bytes]:
        """That version's task file, and none for any other."""
        assert tuple(patterns) == ("task.toml",)
        if digest == ran:
            return {"task.toml": ROSTER}
        raise FileNotFoundError(digest)

    monkeypatch.setattr(results, "read_bundle_files", read)
    return ran


@pytest.mark.parametrize(
    ("picked", "cancelled", "uploaded"),
    [
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (False, False, True),
    ],
    ids=["authored", "picked", "cancelled", "uploaded"],
)
async def test_a_job_with_no_seat_rows_stores_the_roster_of_the_version_it_ran(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_version: str,
    picked: bool,
    cancelled: bool,
    uploaded: bool,
) -> None:
    """Each agent keeps its version's role, harness, model and effort, or its pick's. An
    uploaded run's import hands the roster over; untrusted files add no more to it."""
    job_id, trial_id = uuid4(), uuid4()
    picks = {"agent1": {"model": "gpt-6.3-astra", "reasoning": "max"}}
    config = {
        "tasks": [] if uploaded else [{"path": f"cas:{stored_version}"}],
        "start_sh": {"members": picks} if picked else {},
    }
    session = _MockIngestSession(job_submission=_roster_job(job_id, config))
    for name in ("_task_trees", "_configured_task_digests"):
        monkeypatch.setattr(results, name, AsyncMock(return_value={}))
    for name in ("_intern_agent", "_intern_model", "notify_leaderboard_pages"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    for name in ("project_retained_job_metrics", "record_trial_serving_providers"):
        monkeypatch.setattr(results, name, AsyncMock())
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )

    await results.ingest_job_result(
        cast(AsyncSession, session),
        job_id,
        {"id": str(uuid4()), "n_total_trials": 1},
        credential_source=CredentialSource.OWNER_KEYS,
        output_dir=_launcher_run(tmp_path, job_id, trial_id, cancelled=cancelled),
        task_storage=None if uploaded else cast(Any, object()),
        resolve_task_by_digest=False,
        slot_task_id=uuid4(),
        _roster=planned_roster(ROSTER) if uploaded else None,
    )

    columns = ("role", "planned_cli", "planned_model", "planned_reasoning")
    assert {
        row["seat_name"]: tuple(row[column] for column in columns)
        for row in session.team_members[trial_id]
    } == {
        "orchestrator": ("lead", "claude", "claude-opus-5-6", "high"),
        "agent1": (None, "codex", "gpt-6.3-astra", "max")
        if picked
        else (None, "codex", "gpt-6-luna", "xhigh"),
    }
    known = {
        (row["observed_cli"], row["assigned"], row["n_steps"])
        for row in session.team_members[trial_id]
    }
    assert known == {(None, None, None) if cancelled else ("codex", True, 1)}


async def test_only_the_one_version_a_run_named_gives_its_roster(
    stored_version: str,
) -> None:
    """A grading takes the run it grades; several tasks or a lost file give no plan."""
    ran, gone = {"path": f"cas:{stored_version}"}, {"path": "cas:sha256:" + "2" * 64}
    ids = {name: uuid4() for name in ("run", "grading", "several", "lost", "none")}
    jobs = [
        _roster_job(ids["run"], {"tasks": [ran]}),
        _roster_job(ids["grading"], {"tasks": [gone]}, source_agent_job_id=ids["run"]),
        _roster_job(ids["several"], {"tasks": [ran, gone]}),
        _roster_job(ids["lost"], {"tasks": [gone]}),
        _roster_job(ids["none"], {}),
    ]
    session = AsyncMock()
    session.get.side_effect = lambda _model, job_id: next(
        (job for job in jobs if job.job_id == job_id), None
    )
    storage = cast(Any, object())
    named = {
        name: set(await results._job_roster(session, job_id, storage))
        for name, job_id in ids.items()
    }
    both = {"orchestrator", "agent1"}
    assert named == {
        "run": both,
        "grading": both,
        "several": set(),
        "lost": set(),
        "none": set(),
    }
    assert await results._job_roster(session, uuid4(), storage) == {}
    # A job that froze its agents needs no version read.
    session.scalars.return_value = [SimpleNamespace(job_id=ids["run"])]
    assert await results._job_roster(session, ids["run"], storage) == {}
