"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobEnv,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_api.services.gate import GATE_KIND
from ge_api.services.run_visibility import task_graded_counts
from ge_api.services.runs import (
    HARBOR_RUN_KIND,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"
#: The stranger. Holds `can_review`, so a leak through the review capability
#: would show up here rather than hiding behind an ordinary viewer.
STRANGER = "dev-reviewer"
MEMBER = "dev-lab"
ADMIN = "dev-admin"

#: Shaped like the path a real `harbor_job_config` carries. Nothing may project
#: it onto a row, for anyone -- it is the worker host's filesystem.
BUNDLE_PATH = "/Users/djb/Projects/datasets/bundles/sha256-abc123"
#: A pid, as `external_ref` actually holds one.
EXTERNAL_REF = "48211"

NOW = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _public_config_digest(document: dict) -> str:
    judge = document["judge"]
    return public_evaluation_configuration_digest(
        {
            "model_provider": document["model_provider"],
            "model_name": document["model_name"],
            "model_quantization": document.get("model_quantization"),
            "harness": document["harness"],
            "harness_version": document["harness_version"],
            "reasoning_effort": document["reasoning_effort"],
            "agent_options": document["agent_options"],
            "credential_source": document["credential_source"],
            "judge": {
                "backend": judge["backend"],
                "model": judge["model"],
                "effort": judge["effort"],
                "model_quantization": judge.get("model_quantization"),
                "credential_source": judge.get("credential_source"),
            },
        }
    )


def _config(*, agents: list[str], models: list[str] | None = None) -> dict:
    """A `JobConfig` in the exact shape `services.jobs.task_job_config` writes.

    Including the `tasks[].path` that must never reach a row: asserting the
    absence of a value the fixture does not contain proves nothing.
    """
    entries = (
        [{"name": agent, "model_name": model} for agent in agents for model in models]
        if models
        else [{"name": agent} for agent in agents]
    )
    return {
        "n_attempts": 1,
        "agents": entries,
        "tasks": [{"path": BUNDLE_PATH}],
    }


async def _graded_counts(
    session: AsyncSession, principal: Principal | None, task: Task
) -> tuple[int, int]:
    """The run and trial counts a member row shows *principal* for *task*'s family."""
    counts = await task_graded_counts(session, principal, [task])
    return counts.get((task.org, task.name), (0, 0))


async def _task(
    session: AsyncSession,
    *,
    name: str,
    visibility: TaskVisibility,
    provenance: TaskProvenance = TaskProvenance.CONTRIBUTED,
    contributor_id: str = RUNNER,
    state: ReviewState = ReviewState.DRAFT,
) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=_digest(name),
        contributor_id=contributor_id,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=state,
        provenance=provenance,
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    await session.refresh(task)
    return task


async def _run(
    session: AsyncSession,
    *,
    task: Task | None,
    submitted_by: str,
    status: RunStatus,
    kind: str = HARBOR_RUN_KIND,
    agents: list[str] | None = None,
    models: list[str] | None = None,
    last_error: str | None = None,
    submitted_at: datetime | None = None,
    estimated_usd: float | None = 2.5,
    with_env: bool = False,
) -> JobSubmission:
    job = JobSubmission(
        job_id=uuid4(),
        kind=kind,
        submitted_by=submitted_by,
        task_id=task.task_id if task is not None else None,
        status=status,
        harbor_job_config=_config(agents=agents or ["claude-code"], models=models),
        external_ref=EXTERNAL_REF,
        output_dir="/Users/djb/Projects/datasets/jobs/run",
        last_error=last_error,
        estimated_usd=estimated_usd,
        submitted_at=submitted_at or NOW,
    )
    session.add(job)
    await session.flush()
    if with_env:
        session.add(JobEnv(job_id=job.job_id, name="REWARDKIT_JUDGE", value="codex"))
        await session.flush()
    return job


async def _stats(
    session: AsyncSession, job: JobSubmission, *, cost_usd: float, errored: int = 0
) -> Job:
    stats = Job(
        job_id=job.job_id,
        n_total_trials=1,
        n_completed_trials=1 - errored,
        n_errored_trials=errored,
        cost_usd=cost_usd,
    )
    session.add(stats)
    await session.flush()
    return stats


async def _trial(
    session: AsyncSession,
    *,
    job: JobSubmission,
    task: Task | None,
    submitted_by: str,
    rewards: dict[str, float | None] | None = None,
) -> Trial:
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{job.job_id}",
        task_id=task.task_id if task is not None else None,
        task_name=f"acme/{task.name}" if task is not None else "acme/unindexed",
        task_digest=task.digest if task is not None else None,
        agent_name="claude-code",
        model_name="anthropic/claude-sonnet-5",
        model_provider="anthropic",
        submitted_by=submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    if rewards:
        trial.evaluation_config = {
            "model_provider": "anthropic",
            "model_name": "claude-sonnet-5",
            "harness": "claude-code",
            "harness_version": "1.2.3",
            "credential_source": "unknown",
            "reasoning_effort": "high",
            "agent_options": {"reasoning_effort": "high"},
            "environment": {"type": "docker", "source_build": False},
            "judge": {
                "backend": "codex",
                "model": "gpt-5.2",
                "effort": "provider_default",
                "credential_provider": "openai",
            },
        }
        trial.evaluation_config_digest = _digest("evaluation-config")
    session.add(trial)
    await session.flush()
    for dimension, value in (rewards or {}).items():
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension=dimension,
                value=value,
                status="scored",
                kind=None,
            )
        )
    await session.flush()
    return trial


@pytest.fixture
async def corpus(session: AsyncSession, users) -> dict[str, object]:
    """The visibility matrix, as rows.

    Every job below is submitted by RUNNER, so every assertion about STRANGER
    is about the *rule* rather than about ownership -- which is the only way to
    tell the new predicate from "own rows only".
    """
    benchmark = await _task(
        session,
        name="benchmark-task",
        visibility=TaskVisibility.BENCHMARK,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    private = await _task(
        session, name="private-task", visibility=TaskVisibility.PRIVATE
    )

    own_failed = await _run(
        session,
        task=private,
        submitted_by=RUNNER,
        status=RunStatus.FAILED,
        last_error="worker: harbor exited 1 (preflight: REWARDKIT_JUDGE unset)",
        submitted_at=NOW,
        with_env=True,
    )
    await _stats(session, own_failed, cost_usd=0.42, errored=1)

    own_running = await _run(
        session,
        task=private,
        submitted_by=RUNNER,
        status=RunStatus.RUNNING,
        agents=["codex"],
        models=["openrouter/gpt-5.4"],
        submitted_at=NOW - timedelta(minutes=5),
    )

    # The one row a stranger may read, so it carries everything the disclosure
    # assertions need: an error, a cost, and env selectors to be withheld.
    bench_failed = await _run(
        session,
        task=benchmark,
        submitted_by=RUNNER,
        status=RunStatus.FAILED,
        last_error="worker: container OOM",
        submitted_at=NOW - timedelta(minutes=10),
        with_env=True,
    )
    await _stats(session, bench_failed, cost_usd=1.75, errored=1)

    private_succeeded = await _run(
        session,
        task=private,
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW - timedelta(minutes=15),
    )
    await _stats(session, private_succeeded, cost_usd=1.75)
    succeeded_trial = await _trial(
        session,
        job=private_succeeded,
        task=private,
        submitted_by=RUNNER,
        rewards={"reward": 0.8, "accuracy": 0.9},
    )

    gate = await _run(
        session,
        task=private,
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        kind=GATE_KIND,
        submitted_at=NOW - timedelta(minutes=20),
    )

    return {
        "benchmark_task": benchmark,
        "private_task": private,
        "own_failed": own_failed,
        "own_running": own_running,
        "bench_failed": bench_failed,
        "private_succeeded": private_succeeded,
        "succeeded_trial": succeeded_trial,
        "gate": gate,
    }


def _ids(page: dict) -> set[str]:
    return {item["job_id"] for item in page["items"]}


def _row(page: dict, job: JobSubmission) -> dict:
    matches = [item for item in page["items"] if item["job_id"] == str(job.job_id)]
    assert matches, f"{job.job_id} not in page"
    return matches[0]


async def _page(client, who: str, query: str = "") -> dict:
    response = await client.get(f"/runs{query}", headers=as_user(who))
    assert response.status_code == 200, response.text
    return response.json()


async def _trial_summaries(client, row: dict, who: str = RUNNER) -> dict:
    """Read the explicitly expanded trial inventory through its bounded endpoint."""
    response = await client.post(
        "/runs/trial-summaries",
        json={"trial_ids": row["trial_ids"]},
        headers=as_user(who),
    )
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------------
# the visibility matrix
# --------------------------------------------------------------------------


@pytest.fixture
def visitors(api_app):
    """No default fixture user, so a request without a credential is a visitor."""
    from dataclasses import replace

    from ge_core.adapters.dev_identity import DevHeaderIdentity
    from ge_core.config import IdentitySettings

    api_app.state.services = replace(
        api_app.state.services,
        identity=DevHeaderIdentity(IdentitySettings(dev_default_user_id=None)),
    )


# --------------------------------------------------------------------------
# kind: the platform's own bookkeeping is not somebody's runs
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# what a row says -- fully public, minus the operator's machine
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# filters
# --------------------------------------------------------------------------


async def _task_version(session: AsyncSession, task: Task, version: int) -> Task:
    """*task*'s family at another *version*, as an import writes it."""
    row = Task(
        org=task.org,
        name=task.name,
        version=version,
        digest=_digest(f"{task.name}@{version}"),
        contributor_id=task.contributor_id,
        title=task.title,
        domain=task.domain,
        state=task.state,
        provenance=task.provenance,
    )
    row.visibility = task.visibility
    session.add(row)
    await session.flush()
    return row


def _assert_lateral_probe_per_task(sql: str) -> None:
    """*sql* names each page task's benchmark by a lateral probe, not an IN list."""
    flat = " ".join(sql.split())
    assert "JOIN LATERAL (SELECT DISTINCT ON (ran.task_id, ran.digest)" in flat
    assert "WHERE ran.task_id = page_tasks.task_id" in flat
    assert "page_tasks.task_id IS NOT NULL" in flat
    assert "ran.task_id IN" not in flat


async def _custom_benchmark(
    session: AsyncSession, owner: str, *tasks: Task
) -> CustomBenchmark:
    """A saved custom benchmark whose members pin each task's exact digest."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"mine-{uuid4().hex[:8]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    session.add_all(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=index,
            task_id=task.task_id,
            task_digest=task.digest,
        )
        for index, task in enumerate(tasks)
    )
    await session.flush()
    return benchmark


# --------------------------------------------------------------------------
# sorting and paging
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# /runs/active
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# item 2: /trials list gains a reward summary
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# the predicate itself, away from HTTP
# --------------------------------------------------------------------------


async def _version(session: AsyncSession, of: Task, *, owner: str) -> Task:
    """A later private version of `of`, as a repository re-import writes it."""
    task = Task(
        org=of.org,
        name=of.name,
        version=of.version + 1,
        digest=_digest(f"{of.name}-v{of.version + 1}-{owner}"),
        contributor_id=owner,
        title=of.title,
        domain=of.domain,
        difficulty=of.difficulty,
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    task.visibility = TaskVisibility.PRIVATE
    session.add(task)
    await session.flush()
    return task


async def _graded(session: AsyncSession, task: Task, *, by: str) -> JobSubmission:
    """A succeeded run on `task` whose one trial finished with a host-attested grade."""
    job = await _run(session, task=task, submitted_by=by, status=RunStatus.SUCCEEDED)
    await _stats(session, job, cost_usd=0.5)
    trial = await _trial(
        session, job=job, task=task, submitted_by=by, rewards={"reward": 0.6}
    )
    trial.finished_at = NOW
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()
    return job
