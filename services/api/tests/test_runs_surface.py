"""The runs surface: who sees which runs, and what a visible run row says.

Ticket 139-A. Round 2's complaint was that runs disappear -- "I currently cant
see my runs when i exit this screen" -- and that a failed run leaves nothing
behind: "In runs, we should show some type of an error log, or something as
opposed to this". Both are visibility claims, so the visibility matrix is the
body of this file.

**Two axes, tested separately, because they are two decisions.**
`job_visible_to` says which rows come back; `run_read` says what a row that
came back contains. A test suite that only asserted the first would pass
against a projection that published the worker's pid, and one that only
asserted the second would pass against a predicate that showed everyone
everything.

The rulings under test, both from 2026-08-27:

* **Which rows.** Own runs always, at any status, errored included; plus the
  runs of tasks that are themselves public -- `benchmark`, or `listed` and
  accepted. Nothing else. *"anything private by nature shouldnt be included..
  including a users unpublished tasks that he or she is testing and running."*
  An earlier draft of this file pinned the opposite for succeeded runs; those
  two tests now pin the refusal, and each says so where it stands.
* **What a visible row says.** Fully public -- error text and spend included --
  with only the operator's machine (`external_ref`, `env`) held back from a
  non-owner.

The two compose in one direction only: the first decides whether you see the
row at all, and the second applies to a row you already see. Widening either
one is not a licence to widen the other.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from test_dataset_reads_api import _member, _publication

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Dataset,
    DraftRevision,
    DraftRevisionRun,
    Job,
    JobEnv,
    JobSubmission,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
)
from ge_api.routers import runs as runs_router
from ge_api.schemas import TaskRunBatchRequest
from ge_api.services import runs as runs_service
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_api.services.fork_run_returns import return_runs
from ge_api.services.gate import GATE_KIND
from ge_api.services.reward_policy import pick_reward
from ge_api.services.run_visibility import task_graded_counts
from ge_api.services.runs import (
    HARBOR_RUN_KIND,
    config_agents,
    config_reasoning_efforts,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"
#: The stranger. Holds `can_review`, so a leak through the review capability
#: would show up here rather than hiding behind an ordinary viewer.
STRANGER = "dev-reviewer"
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


async def test_a_visitor_sees_only_completed_graded_runs_of_benchmark_tasks(
    client, session, corpus, visitors
) -> None:
    bench_succeeded = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW - timedelta(minutes=30),
    )
    await _stats(session, bench_succeeded, cost_usd=0.9)
    bench_trial = await _trial(
        session,
        job=bench_succeeded,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.5},
    )
    # Both finished and attested, so only visibility separates them.
    for trial in (bench_trial, corpus["succeeded_trial"]):
        trial.finished_at = NOW
        trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()

    response = await client.get("/runs")

    assert response.status_code == 200, response.text
    page = response.json()
    assert _ids(page) == {str(bench_succeeded.job_id)}
    assert page["total"] == 1


@pytest.mark.parametrize(
    "path",
    ["/runs/active", "/tasks", "/settings/credentials", "/run-groups"],
)
async def test_a_visitor_is_refused_everything_outside_the_benchmark_reads(
    client, corpus, visitors, path
) -> None:
    response = await client.get(path)

    assert response.status_code == 401, response.text


async def test_a_visitor_cannot_open_a_trial(client, corpus, visitors) -> None:
    response = await client.get(f"/trials/{corpus['succeeded_trial'].trial_id}")

    assert response.status_code == 401, response.text


async def test_a_bad_credential_is_refused_rather_than_read_as_a_visitor(
    client, corpus, visitors
) -> None:
    response = await client.get("/runs", headers={"Authorization": "Bearer nope"})

    assert response.status_code == 401, response.text


async def test_a_signed_in_readers_runs_are_unchanged_by_the_visitor_route(
    client, corpus, visitors
) -> None:
    page = await _page(client, STRANGER)

    assert str(corpus["bench_failed"].job_id) in _ids(page)


async def test_runs_and_trials_responses_stay_out_of_shared_caches(
    client, corpus
) -> None:
    """R0: per-user bodies carry the private cache boundary (Devin, PR 102)."""
    for url in ("/runs", "/runs/active", "/trials"):
        response = await client.get(url, headers=as_user(RUNNER))
        assert response.status_code == 200, url
        cache = response.headers.get("cache-control", "").casefold()
        assert "private" in cache and "no-store" in cache, url
        assert "x-dev-user" in response.headers.get("vary", "").casefold(), url


async def test_the_owner_sees_every_run_including_the_errored_one(
    client, corpus
) -> None:
    """Round 2 item 1, directly: "make all users runs, even errored visible"."""
    page = await _page(client, RUNNER)
    assert _ids(page) == {
        str(corpus["own_failed"].job_id),
        str(corpus["own_running"].job_id),
        str(corpus["bench_failed"].job_id),
        str(corpus["private_succeeded"].job_id),
    }
    assert page["total"] == 4


async def test_an_errored_run_carries_its_error(client, corpus) -> None:
    """Item 5: "we should show some type of an error log, or something".

    The error is the row's reason for existing. A runs table that lists a
    failure without saying what failed is the state the item describes.
    """
    row = _row(await _page(client, RUNNER), corpus["own_failed"])
    assert row["status"] == "failed"
    assert row["last_error"] == (
        "worker: harbor exited 1 (preflight: REWARDKIT_JUDGE unset)"
    )


async def test_a_stranger_does_not_see_a_private_tasks_unfinished_run(
    client, corpus
) -> None:
    """The direction that did *not* widen.

    Without this, "everyone sees everything" passes every other test here.
    A pending or failed run of a private task is somebody's work in progress.
    """
    page = await _page(client, STRANGER)
    assert str(corpus["own_failed"].job_id) not in _ids(page)
    assert str(corpus["own_running"].job_id) not in _ids(page)


async def test_a_stranger_sees_every_run_of_a_benchmark_task(client, corpus) -> None:
    """Any status, failures included: the corpus is public by construction.

    `trial_visible_to` already publishes a benchmark task's trials. A job list
    that hid the runs those trials came from would disagree with itself.
    """
    page = await _page(client, STRANGER)
    assert str(corpus["bench_failed"].job_id) in _ids(page)
    assert _row(page, corpus["bench_failed"])["last_error"] == "worker: container OOM"


async def test_a_stranger_never_sees_a_succeeded_run_on_a_private_task(
    client, corpus
) -> None:
    """**The ruling that removed public-on-success** (2026-08-27).

    This test asserted the opposite for one commit. The first draft made every
    `succeeded` run readable whatever its task's visibility, reasoning that a
    finished run is a result and results are what a marketplace publishes. The
    principal ruled it out in the case that matters most: *"anything private by
    nature shouldnt be included.. including a users unpublished tasks that he
    or she is testing and running."*

    A contributor iterating on an unpublished task produces successful runs
    constantly, so the old rule published their work in progress, their spend,
    and the fact that they were working on it -- continuously, and as a
    side effect of the work going well.
    """
    page = await _page(client, STRANGER)
    assert str(corpus["private_succeeded"].job_id) not in _ids(page)
    assert page["total"] == 1


async def test_publishing_the_task_is_what_publishes_the_run(
    client, session, users
) -> None:
    """The remaining public class besides `benchmark`: `listed` and accepted.

    The act that publishes a task is the act that publishes its runs. This is
    what makes the ruling actionable rather than merely restrictive: a
    contributor who *wants* their runs seen has a way to get them seen, and it
    is not a side effect of a run happening to succeed.

    `job_visible_to` requires `state = accepted` alongside `listed`, mirroring
    `services.visibility.visible_to`. That clause is defence in depth rather
    than the enforcement: `TASK_VISIBILITY_TRIGGER` refuses to record the
    combination at all, which `test_task_visibility.py`
    ::test_listed_requires_an_accepted_review already pins. Keeping the clause
    anyway, because the predicate is what survives a trigger being relaxed --
    and not re-asserting the refusal here, because a second copy of someone
    else's constraint test drifts from theirs without anyone noticing.
    """
    task = await _task(session, name="listed-task", visibility=TaskVisibility.PRIVATE)
    run = await _run(
        session, task=task, submitted_by=RUNNER, status=RunStatus.SUCCEEDED
    )
    assert str(run.job_id) not in _ids(await _page(client, STRANGER))

    # Both halves, in the order the database permits: review first, listing
    # second. Accepting a review alone does not publish the run either -- R1
    # separated the two axes precisely so that being reviewed stopped meaning
    # being visible.
    task.state = ReviewState.ACCEPTED
    await session.flush()
    assert str(run.job_id) not in _ids(await _page(client, STRANGER))

    task.visibility = TaskVisibility.LISTED
    await session.flush()
    assert str(run.job_id) in _ids(await _page(client, STRANGER))


async def test_the_public_set_is_the_one_the_visibility_ladder_names(
    client, session, users
) -> None:
    """`job_visible_to`'s public class must equal `TaskVisibility.is_public`.

    The predicate restates the two public values rather than importing
    `visible_to`, whose other disjuncts (own, shared) are about reading a task
    and are not what a *job* inherits. A restatement can drift, so this walks
    the ladder and asserts the run surface agrees with the property that names
    the public rungs -- rather than agreeing with a second list of two.

    `rfq_submitted` is walked past: `RFQ_SUBMISSION_TRIGGER` refuses the value
    without an `rfq_submissions` row recording the submission it claims, so the
    state does not exist to test. It is not public either way, and inventing a
    submission row to prove that would be testing the trigger, not this rule.
    """
    task = await _task(
        session,
        name="ladder-task",
        visibility=TaskVisibility.PRIVATE,
        # Accepted throughout, so `listed` reaches its publishable state and
        # every other rung is tested with review state ruled out as the thing
        # doing the hiding.
        state=ReviewState.ACCEPTED,
    )
    run = await _run(
        session, task=task, submitted_by=RUNNER, status=RunStatus.SUCCEEDED
    )
    walked = []
    for visibility in TaskVisibility:
        if visibility is TaskVisibility.RFQ_SUBMITTED:
            continue
        task.visibility = visibility
        await session.flush()
        visible = str(run.job_id) in _ids(await _page(client, STRANGER))
        assert visible is visibility.is_public, visibility
        walked.append(visibility)
    # The skip is one value, not a silently shrinking loop.
    assert len(walked) == len(TaskVisibility) - 1


async def test_the_total_agrees_with_the_rows(client, corpus) -> None:
    """The predicate is in the `WHERE`, so it counts what it returns.

    A count computed without it renders "1-1 of 5" over one row, which tells
    the caller exactly how much they are not being shown -- and pages over rows
    that are then filtered away.
    """
    page = await _page(client, STRANGER)
    assert page["total"] == len(page["items"]) == 1


async def test_an_admin_sees_everything_including_the_gate_job_only_as_a_kind(
    client, corpus
) -> None:
    """Admin bypasses the predicate; the kind filter is not a permission."""
    page = await _page(client, ADMIN)
    assert page["total"] == 4
    assert str(corpus["gate"].job_id) not in _ids(page)


async def test_visibility_follows_the_task_rather_than_snapshotting_it(
    client, session, corpus
) -> None:
    """Demoting a task withdraws its runs in the same act.

    A rule that copied `visibility` onto the job at submit time would pass
    every other test in this file and fail this one.
    """
    page = await _page(client, STRANGER)
    assert str(corpus["bench_failed"].job_id) in _ids(page)

    task: Task = corpus["benchmark_task"]  # type: ignore[assignment]
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert str(corpus["bench_failed"].job_id) not in _ids(await _page(client, STRANGER))


# --------------------------------------------------------------------------
# kind: the platform's own bookkeeping is not somebody's runs
# --------------------------------------------------------------------------


async def test_gate_jobs_are_never_listed(client, corpus) -> None:
    """`job_submissions` is one queue for every kind of work.

    A gate run writes a verdict onto a task; it is not a run the contributor
    asked for, and listing it turns their runs table into the worker's log.
    """
    for who in (RUNNER, STRANGER, ADMIN):
        assert str(corpus["gate"].job_id) not in _ids(await _page(client, who))


async def test_the_kind_exclusion_reaches_the_count_too(client, corpus) -> None:
    """Filtering rows and counting all of them is the classic half-fix."""
    page = await _page(client, RUNNER)
    assert page["total"] == 4
    assert all(item["kind"] == HARBOR_RUN_KIND for item in page["items"])


# --------------------------------------------------------------------------
# what a row says -- fully public, minus the operator's machine
# --------------------------------------------------------------------------


async def test_a_strangers_row_keeps_the_error_and_the_cost(client, corpus) -> None:
    """**The ruling's disclosure half.**

    An earlier draft of this plan withheld `last_error` and `estimated_usd`
    from non-owners by analogy with `trial_projection`. The principal ruled the
    other way: a visible run row is fully public. The analogy was wrong because
    a trial's redacted fields are *paths and identities*, and an error message
    is the result.

    Read off a benchmark task's failed run, because after the visibility ruling
    that is the only kind of row a stranger has. The two rulings pull in
    opposite directions and both are load-bearing: fewer rows are visible, and
    a visible one holds nothing back.
    """
    row = _row(await _page(client, STRANGER), corpus["bench_failed"])
    assert row["redacted"] is True
    assert row["last_error"] == "worker: container OOM"
    assert row["estimated_usd"] == 2.5
    assert row["cost_usd"] == 1.75
    assert row["submitted_by"] == RUNNER
    assert row["agents"] == ["claude-code"]


async def test_a_strangers_row_withholds_the_operators_machine(client, corpus) -> None:
    """`external_ref` is a pid; `env` is the reviewed selector set.

    Neither is a fact about the run's outcome, and both describe the host it
    ran on. This is the narrow reading of "fully public": public about the run.

    The fixture sets both on this row, so the assertion is that they were
    withheld rather than that they were never there.
    """
    row = _row(await _page(client, STRANGER), corpus["bench_failed"])
    assert row["external_ref"] is None
    assert row["env"] == {}
    assert row["refused_env_names"] == []
    assert row["refused_env_count"] == 0
    # And the owner of the same row sees both, so this is redaction rather
    # than an empty record.
    owner = _row(await _page(client, RUNNER), corpus["bench_failed"])
    assert owner["external_ref"] == EXTERNAL_REF
    assert owner["env"] == {"REWARDKIT_JUDGE": "codex"}


async def test_the_owner_keeps_the_external_reference_and_the_selectors(
    client, corpus
) -> None:
    """Redaction is about the reader, not about the record.

    Without this, "withhold from strangers" and "stop returning it at all"
    pass the same test.
    """
    row = _row(await _page(client, RUNNER), corpus["own_failed"])
    assert row["redacted"] is False
    assert row["external_ref"] == EXTERNAL_REF
    assert row["env"] == {"REWARDKIT_JUDGE": "codex"}


async def test_an_admin_reads_a_row_unredacted(client, corpus) -> None:
    """An admin who cannot see a stuck job's pid cannot go and kill it."""
    row = _row(await _page(client, ADMIN), corpus["own_failed"])
    assert row["redacted"] is False
    assert row["external_ref"] == EXTERNAL_REF


async def test_no_row_ever_carries_the_bundle_path(client, corpus) -> None:
    """The strongest form: the worker's filesystem appears under no field name.

    `harbor_job_config.tasks[].path` is an absolute path on the worker host.
    Agent and model are promoted out of that document at read time, and a
    future field that promoted the whole config fails here without anyone
    remembering that it must not.
    """
    for who in (RUNNER, STRANGER, ADMIN):
        page = await _page(client, who)
        for item in page["items"]:
            assert BUNDLE_PATH not in str(item)
            assert "output_dir" not in item


async def test_agent_and_model_are_promoted_out_of_the_config(client, corpus) -> None:
    """They live in JSONB and nowhere else, which is why no table could exist.

    The matrix is one array of `{name, model_name}` pairs, so both lists are
    projections of it -- deduplicated, config order kept.
    """
    row = _row(await _page(client, RUNNER), corpus["own_running"])
    assert row["agents"] == ["codex"]
    assert row["models"] == ["openrouter/gpt-5.4"]


def test_config_agents_survives_every_shape_a_legacy_row_can_hold() -> None:
    """A `TypeError` here would take out the whole page, not one field.

    These rows predate the key, so the tolerance is load-bearing rather than
    defensive habit.
    """
    assert config_agents(None) == ([], [])
    assert config_agents({}) == ([], [])
    assert config_agents({"agents": [{"model_name": "legacy-model"}]}) == (
        [],
        ["legacy-model"],
    )
    assert config_agents({"agents": "claude-code"}) == ([], [])
    assert config_agents({"agents": ["claude-code", {"name": "codex"}]}) == (
        ["codex"],
        [],
    )
    assert config_agents(
        {
            "agents": [
                {"name": "codex", "model_name": "a"},
                {"name": "codex", "model_name": "b"},
            ]
        }
    ) == (["codex"], ["a", "b"])


def test_config_reasoning_efforts_exposes_only_registry_values() -> None:
    assert config_reasoning_efforts(None) == []
    assert config_reasoning_efforts({"agents": "codex"}) == []
    assert config_reasoning_efforts(
        {
            "agents": [
                {"name": "codex", "kwargs": {"reasoning_effort": "xhigh"}},
                {"name": "claude-code", "kwargs": {"reasoning_effort": "max"}},
                {"name": "claude-code"},
                {"name": "codex", "kwargs": {"reasoning_effort": "secret"}},
                {"name": "unknown", "kwargs": {"reasoning_effort": "high"}},
            ]
        }
    ) == ["xhigh", "max", "provider_default", "high"]
    assert config_reasoning_efforts({"agents": [{"name": "opencode"}]}) == [
        "provider_default"
    ]
    assert config_reasoning_efforts(
        {
            "agents": [
                {
                    "name": "antigravity-cli",
                    "kwargs": {"reasoning_effort": "high"},
                }
            ]
        }
    ) == ["high"]


async def test_run_exposes_retained_reasoning_when_evaluation_is_unresolved(
    client, corpus, monkeypatch
) -> None:
    corpus["private_succeeded"].harbor_job_config = {
        **_config(agents=["codex"], models=["openai/gpt-5.4"]),
        "agents": [
            {
                "name": "codex",
                "model_name": "openai/gpt-5.4",
                "kwargs": {"reasoning_effort": "high"},
            }
        ],
    }
    corpus["succeeded_trial"].evaluation_config = None
    corpus["succeeded_trial"].evaluation_config_digest = None
    corpus["succeeded_trial"].evaluation_config_unrecorded = "cli_version_missing"
    corpus["succeeded_trial"].finished_at = NOW
    corpus["succeeded_trial"].harbor_payload = {
        "agent_info": {"name": "codex"},
        "config": {
            "agent": {
                "name": "codex",
                "kwargs": {"reasoning_effort": "xhigh"},
            }
        },
    }

    original_config_reasoning_efforts = runs_service.config_reasoning_efforts

    def fail_config_fallback(config):
        if any(agent.get("name") == "codex" for agent in config.get("agents", [])):
            raise AssertionError("observed reasoning should skip config fallback")
        return original_config_reasoning_efforts(config)

    monkeypatch.setattr(runs_service, "config_reasoning_efforts", fail_config_fallback)

    row = _row(
        await _page(
            client,
            RUNNER,
            f"?status=succeeded&task_id={corpus['private_task'].task_id}",
        ),
        corpus["private_succeeded"],
    )

    assert row["reasoning_efforts"] == ["xhigh"]
    assert row["evaluation_configurations"] == []
    assert row["evaluation_configuration_unresolved_count"] == 1
    assert row["evaluation_configuration_unrecorded"] == [
        {
            "reason": "cli_version_missing",
            "text": "The CLI or its version was not recorded.",
            "count": 1,
        }
    ]


@pytest.mark.parametrize("harness,effort", [("codex", "high"), ("claude-code", "max")])
async def test_run_uses_recorded_trajectory_effort_instead_of_launch_default(
    client, corpus, harness, effort
):
    """Persisted trajectory facts are shown even without a comparable configuration."""
    trial = corpus["succeeded_trial"]
    trial.evaluation_config = None
    trial.evaluation_config_digest = None
    trial.harbor_payload = {
        "agent_info": {"name": harness},
        "config": {"agent": {"kwargs": {}}},
        "_ge_reasoning_efforts": [effort],
    }
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    assert row["reasoning_efforts"] == [effort]


async def test_the_row_names_its_task(client, corpus) -> None:
    """A runs table with no task column is a list of opaque ids."""
    row = _row(await _page(client, RUNNER), corpus["own_failed"])
    assert row["task_id"] == str(corpus["private_task"].task_id)
    assert row["task_org"] == "acme"
    assert row["task_name"] == "private-task"
    assert row["task_title"] == "Private-Task"
    assert row["task_visibility"] == "private"


async def test_ingested_trials_are_listed_as_ids(client, corpus) -> None:
    """Ids, not contents: dereferencing is `trial_visible_to`'s decision.

    Restating that rule here would create a second place for it to be wrong,
    so the row links and `/trials/{id}` decides.
    """
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    assert row["trial_ids"] == [str(corpus["succeeded_trial"].trial_id)]
    assert (
        row["trial_rewards"][str(corpus["succeeded_trial"].trial_id)]
        == row["best_reward"]
    )


async def test_run_names_the_strict_evaluation_configuration(client, corpus) -> None:
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    persisted_digest = corpus["succeeded_trial"].evaluation_config_digest
    public_digest = _public_config_digest(corpus["succeeded_trial"].evaluation_config)
    assert row["evaluation_configurations"] == [
        {
            "digest": public_digest,
            "model_provider": "anthropic",
            "model_name": "claude-sonnet-5",
            "model_quantization": None,
            # A hosted run froze none; the digest above is over a document without it.
            "model_parameters": None,
            "model_load_settings": None,
            "harness": "claude-code",
            "harness_version": "1.2.3",
            "credential_source": "unknown",
            "reasoning_effort": "high",
            "agent_options": {"reasoning_effort": "high"},
            "judge": {
                "backend": "codex",
                "model": "gpt-5.2",
                "effort": "provider_default",
                "model_quantization": None,
                "credential_source": None,
            },
        }
    ]
    assert public_digest != persisted_digest
    assert row["evaluation_configuration_unresolved_count"] == 0


async def test_run_reports_distinct_and_unresolved_authoritative_configurations(
    client, session, corpus
) -> None:
    job = corpus["private_succeeded"]
    task = corpus["private_task"]
    await _trial(
        session,
        job=job,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.7},
    )
    second = await _trial(
        session,
        job=job,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.6},
    )
    second.evaluation_config = {
        **second.evaluation_config,
        "harness_version": "2.0.0",
    }
    second.evaluation_config_digest = _digest("evaluation-config-2")
    private_variant = await _trial(
        session,
        job=job,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.55},
    )
    private_variant.evaluation_config = {
        **private_variant.evaluation_config,
        "environment": {"type": "gcpbatch", "source_build": True},
        "judge": {
            **private_variant.evaluation_config["judge"],
            "credential_provider": "anthropic",
        },
    }
    private_variant.evaluation_config_digest = _digest("private-variant")
    await _trial(
        session,
        job=job,
        task=task,
        submitted_by=RUNNER,
    )
    malformed = await _trial(
        session,
        job=job,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.5},
    )
    malformed.evaluation_config = {
        **malformed.evaluation_config,
        "unexpected_future_field": "not-yet-supported",
    }
    malformed.evaluation_config_digest = _digest("malformed-evaluation-config")
    await session.flush()

    row = _row(await _page(client, RUNNER), job)
    assert len(row["evaluation_configurations"]) == 2
    assert {config["digest"] for config in row["evaluation_configurations"]} == {
        _public_config_digest(corpus["succeeded_trial"].evaluation_config),
        _public_config_digest(second.evaluation_config),
    }
    assert _digest("private-variant") not in {
        config["digest"] for config in row["evaluation_configurations"]
    }
    assert row["evaluation_configuration_unresolved_count"] == 2
    # Neither names a reason: one was never scored, one holds a record that fails
    # validation; the trial read and run group skip both by the same rule (#1777).
    assert row["evaluation_configuration_unrecorded"] == []


async def test_batch_lists_one_graded_run_page_per_task(
    client, session: AsyncSession, corpus
) -> None:
    second = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW + timedelta(minutes=1),
    )
    await _stats(session, second, cost_usd=0.25)
    second_trial = await _trial(
        session,
        job=second,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.75},
    )
    third = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW + timedelta(minutes=2),
    )
    await _stats(session, third, cost_usd=0.5)
    third_trial = await _trial(
        session,
        job=third,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.8},
    )
    restricted_trial = await _trial(
        session,
        job=third,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.1},
    )
    restricted_trial.owner_only = True
    third_stats = await session.get(Job, third.job_id)
    third_stats.n_total_trials = 2
    third_stats.n_completed_trials = 2
    for trial in (
        corpus["succeeded_trial"],
        second_trial,
        third_trial,
        restricted_trial,
    ):
        trial.finished_at = NOW
        trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()

    response = await client.post(
        "/runs/by-tasks",
        headers=as_user(RUNNER),
        json={
            "task_ids": [
                str(corpus["private_task"].task_id),
                str(corpus["benchmark_task"].task_id),
            ],
            "limit": 1,
        },
    )

    assert response.status_code == 200
    pages = {page["task_id"]: page for page in response.json()["tasks"]}
    private_page = pages[str(corpus["private_task"].task_id)]
    benchmark_page = pages[str(corpus["benchmark_task"].task_id)]
    assert private_page["has_more"] is False
    assert [row["job_id"] for row in private_page["items"]] == [
        str(corpus["private_succeeded"].job_id)
    ]
    assert benchmark_page["has_more"] is True
    assert [row["job_id"] for row in benchmark_page["items"]] == [str(third.job_id)]
    assert (
        benchmark_page["items"][0]["evaluation_configurations"][0]["reasoning_effort"]
        == "high"
    )
    public_digest = benchmark_page["items"][0]["evaluation_configurations"][0]["digest"]
    assert public_digest == _public_config_digest(third_trial.evaluation_config)
    assert public_digest != third_trial.evaluation_config_digest
    assert benchmark_page["items"][0]["evaluation_configuration_unresolved_count"] == 0
    assert benchmark_page["items"][0]["trial_rewards"] == {
        str(third_trial.trial_id): 0.8,
        str(restricted_trial.trial_id): 0.1,
    }

    hidden = await client.post(
        "/runs/by-tasks",
        headers=as_user(STRANGER),
        json={"task_ids": [str(corpus["private_task"].task_id)], "limit": 20},
    )
    assert hidden.status_code == 200
    assert hidden.json()["tasks"] == [
        {
            "task_id": str(corpus["private_task"].task_id),
            "items": [],
            "has_more": False,
            "limit": 20,
            "offset": 0,
            "configurations": [],
            "grade_counts": {},
            "scores_updating": False,
            "scores_stale": False,
        }
    ]

    public = await client.post(
        "/runs/by-tasks",
        headers=as_user(STRANGER),
        json={"task_ids": [str(corpus["benchmark_task"].task_id)], "limit": 1},
    )
    stranger_digest = public.json()["tasks"][0]["items"][0][
        "evaluation_configurations"
    ][0]["digest"]
    assert stranger_digest == _public_config_digest(third_trial.evaluation_config)
    assert stranger_digest != third_trial.evaluation_config_digest
    assert public.json()["tasks"][0]["items"][0]["trial_rewards"] == {
        str(third_trial.trial_id): 0.8,
    }


async def test_batch_rejects_an_unbounded_hydration_product(client) -> None:
    response = await client.post(
        "/runs/by-tasks",
        headers=as_user(RUNNER),
        json={"task_ids": [str(uuid4()) for _ in range(126)], "limit": 20},
    )

    assert response.status_code == 422
    assert "must not exceed 2500" in response.text


def test_batch_materializes_completion_checks_before_per_task_limits() -> None:
    statement = runs_service._graded_runs_by_tasks_statement(
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        task_ids=[uuid4(), uuid4()],
        limit=20,
    )

    sql = str(statement.compile(dialect=postgresql.dialect()))

    assert "eligible_runs AS MATERIALIZED" in sql
    assert "FROM eligible_runs" in sql
    assert sql.count("job_submissions.status =") == 1


async def test_batch_serializes_reads_for_one_principal(monkeypatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    active = 0
    maximum_active = 0
    task_id = uuid4()

    async def list_runs(_session, _principal, *, task_ids, limit, offset):
        """Track simultaneous calls with the page request contract."""
        nonlocal calls, active, maximum_active
        assert (task_ids, limit, offset) == ([task_id], 20, 0)
        calls += 1
        active += 1
        maximum_active = max(maximum_active, active)
        entered.set()
        await release.wait()
        active -= 1
        return {task_id: ([], False)}

    monkeypatch.setattr(runs_router, "list_graded_runs_by_tasks", list_runs)
    principal = Principal(user_id=f"runs-batch-{uuid4()}", role=Role.CONTRIBUTOR)
    body = TaskRunBatchRequest(task_ids=[task_id])

    first = asyncio.create_task(
        runs_router.list_graded_runs_by_tasks_route(body, principal, object())
    )
    await entered.wait()
    second = asyncio.create_task(
        runs_router.list_graded_runs_by_tasks_route(body, principal, object())
    )
    await asyncio.sleep(0)
    assert calls == 1

    release.set()
    await asyncio.gather(first, second)
    assert calls == 2
    assert maximum_active == 1


async def test_batch_deadline_includes_slot_wait(monkeypatch) -> None:
    principal = Principal(user_id=f"runs-batch-{uuid4()}", role=Role.CONTRIBUTOR)
    occupied_slot = asyncio.Semaphore(0)
    runs_router._GRADED_RUN_BATCH_PRINCIPAL_SLOTS[principal.user_id] = occupied_slot
    monkeypatch.setattr(runs_router, "_GRADED_RUN_BATCH_DEADLINE_SECONDS", 0.01)

    with pytest.raises(HTTPException) as caught:
        await runs_router.list_graded_runs_by_tasks_route(
            TaskRunBatchRequest(task_ids=[uuid4()]),
            principal,
            object(),
        )

    assert caught.value.status_code == 503
    assert caught.value.headers == {"Retry-After": "1"}


async def test_batch_query_has_a_deadline(monkeypatch) -> None:
    task_id = uuid4()

    async def list_runs(_session, _principal, *, task_ids, limit, offset):
        """Hold the page request beyond the route deadline."""
        await asyncio.sleep(1)

    monkeypatch.setattr(runs_router, "list_graded_runs_by_tasks", list_runs)
    monkeypatch.setattr(runs_router, "_GRADED_RUN_BATCH_DEADLINE_SECONDS", 0.01)

    with pytest.raises(HTTPException) as caught:
        await runs_router.list_graded_runs_by_tasks_route(
            TaskRunBatchRequest(task_ids=[task_id]),
            Principal(user_id=f"runs-batch-{uuid4()}", role=Role.CONTRIBUTOR),
            object(),
        )

    assert caught.value.status_code == 503
    assert caught.value.headers == {"Retry-After": "1"}


async def test_harbor_stats_are_passed_through(client, corpus) -> None:
    """`JobStats` verbatim, and null before ingest rather than zero.

    Zero completed trials and "not ingested yet" are different facts, and a
    column that renders them the same makes a running job look like a failure.
    """
    page = await _page(client, RUNNER)
    ingested = _row(page, corpus["own_failed"])
    assert (ingested["n_total_trials"], ingested["n_errored_trials"]) == (1, 1)
    pending = _row(page, corpus["own_running"])
    assert pending["n_total_trials"] is None
    assert pending["cost_usd"] is None


# --------------------------------------------------------------------------
# filters
# --------------------------------------------------------------------------


async def test_status_filter_repeats(client, corpus) -> None:
    """ "Everything that did not work" is one question, not two requests."""
    page = await _page(client, RUNNER, "?status=failed&status=cancelled")
    assert _ids(page) == {
        str(corpus["own_failed"].job_id),
        str(corpus["bench_failed"].job_id),
    }
    assert page["total"] == 2


async def test_task_id_filter(client, corpus) -> None:
    """How the task page's runs column asks the question (128 item 10)."""
    task_id = corpus["benchmark_task"].task_id
    page = await _page(client, RUNNER, f"?task_id={task_id}")
    assert _ids(page) == {str(corpus["bench_failed"].job_id)}


async def test_agent_filter_matches_the_configured_harness(client, corpus) -> None:
    """Structural containment over the JSONB, not a substring of the document.

    A `LIKE` over the serialized config would match an agent name that appeared
    in a model string or a bundle path.
    """
    page = await _page(client, RUNNER, "?agent=codex")
    assert _ids(page) == {str(corpus["own_running"].job_id)}
    assert (await _page(client, RUNNER, "?agent=nope"))["total"] == 0


async def test_submitted_by_narrows_and_never_widens(client, session, corpus) -> None:
    """The "only mine" checkbox, and the thing it must not become.

    Both directions in one test because they are one property. Pointing it at
    yourself narrows to your rows; pointing it at someone else shows only the
    rows of theirs the predicate already allowed -- it is ANDed onto
    `job_visible_to`, never substituted for it, so a filter parameter cannot
    become an access-control parameter.
    """
    stranger_private = await _task(
        session,
        name="stranger-task",
        visibility=TaskVisibility.PRIVATE,
        contributor_id=STRANGER,
    )
    hidden = await _run(
        session,
        task=stranger_private,
        submitted_by=STRANGER,
        status=RunStatus.SUCCEEDED,
    )

    mine = await _page(client, RUNNER, f"?submitted_by={RUNNER}")
    assert mine["total"] == 4

    theirs = await _page(client, RUNNER, f"?submitted_by={STRANGER}")
    assert theirs["total"] == 0
    assert str(hidden.job_id) not in _ids(theirs)
    # And the owner of that run does see it under the same filter, so the zero
    # above is the predicate refusing rather than the filter mismatching.
    assert str(hidden.job_id) in _ids(
        await _page(client, STRANGER, f"?submitted_by={STRANGER}")
    )


async def test_q_searches_the_task_and_the_agent_matrix(client, corpus) -> None:
    """One box over the four things a human types into it.

    Server-side, and that is the point rather than an implementation detail: a
    client-side filter over a fetched page leaves `total` describing the
    unfiltered set, so the table reports a count for one query beside rows from
    another.
    """
    by_task = await _page(client, RUNNER, "?q=private-task")
    assert by_task["total"] == 3
    assert str(corpus["bench_failed"].job_id) not in _ids(by_task)

    assert (await _page(client, RUNNER, "?q=ACME"))["total"] == 4, "case-insensitive"
    assert (await _page(client, RUNNER, "?q=Private-Task"))["total"] == 3

    by_agent = await _page(client, RUNNER, "?q=codex")
    assert _ids(by_agent) == {str(corpus["own_running"].job_id)}

    by_model = await _page(client, RUNNER, "?q=gpt-5.4")
    assert _ids(by_model) == {str(corpus["own_running"].job_id)}

    assert (await _page(client, RUNNER, "?q=name"))["total"] == 0
    assert (await _page(client, RUNNER, "?q=model_name"))["total"] == 0
    assert (await _page(client, RUNNER, "?q=nothing-matches-this"))["total"] == 0


async def test_q_cannot_reach_the_bundle_path(client, corpus) -> None:
    """The haystack is task identity and the agent matrix, and stops there.

    `harbor_job_config.tasks[].path` is the worker's filesystem. It is not
    projected onto a row, and a search that matched it would let a caller
    confirm a path by binary search even though no response ever prints one.
    """
    assert (await _page(client, RUNNER, f"?q={BUNDLE_PATH}"))["total"] == 0
    assert (await _page(client, RUNNER, "?q=datasets/bundles"))["total"] == 0


async def test_q_tolerates_a_legacy_non_array_agent_shape(
    client, session, corpus
) -> None:
    corpus["own_running"].harbor_job_config = {"agents": "codex"}
    await session.flush()

    assert (await _page(client, RUNNER, "?q=codex"))["total"] == 0


async def test_q_and_the_visibility_predicate_compose(client, corpus) -> None:
    """A search is a filter over what you may see, not a way to look further."""
    page = await _page(client, STRANGER, "?q=private-task")
    assert page["total"] == 0


async def test_active_carries_the_same_table_controls(client, corpus) -> None:
    """`submitted_by` and `q` work on the in-flight view too.

    The same controls sit above both views in the UI, and one that silently
    stops working when the user switches tabs is worse than one that is absent.
    """
    page = (
        await client.get(
            f"/runs/active?submitted_by={RUNNER}&q=codex", headers=as_user(RUNNER)
        )
    ).json()
    assert _ids(page) == {str(corpus["own_running"].job_id)}


async def test_since_filter(client, corpus) -> None:
    page = await _page(client, RUNNER, "?since=2026-08-27T11:52:00Z")
    assert _ids(page) == {
        str(corpus["own_failed"].job_id),
        str(corpus["own_running"].job_id),
    }


async def test_dataset_filter_uses_canonical_membership(
    client, session, corpus
) -> None:
    """`?dataset=` is `dataset_membership_filter`, not a re-implementation.

    Membership pins `(task_id, digest)`, so filtering by dataset cannot return
    a task version the publication did not pin -- and that property is
    inherited here rather than restated.
    """
    dataset = Dataset(
        name="canonical",
        org="acme",
        version="1",
        description="canonical corpus",
        content_hash=_digest("canonical"),
        task_count=1,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name="canonical",
            version="1",
            source_revision_kind="git_commit",
            source_revision_value="0" * 40,
            manifest_digest=_digest("canonical-manifest"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="0.4.1",
            converter_source_commit=None,
            converter_mapping_digest=_digest("canonical-mapping"),
            harbor_version="1.2.3",
            harbor_source_commit=None,
            source_upstream="https://example.invalid/canonical",
            source_digest=_digest("canonical-source"),
            license_expression="Apache-2.0",
            license_source=None,
            notices=[],
            created_by=ADMIN,
        )
    )
    benchmark: Task = corpus["benchmark_task"]  # type: ignore[assignment]
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id="upstream-0",
            harbor_name="harbor/benchmark-task",
            bundle_path="tasks/canonical/0",
            task_id=benchmark.task_id,
            task_digest=benchmark.digest,
            bundle_manifest_digest=_digest("canonical-bundle"),
            step_count=3,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=2,
            dimensions=["reward"],
            app_identities=[],
        )
    )
    await session.flush()

    page = await _page(client, RUNNER, f"?dataset={dataset.dataset_id}")
    assert _ids(page) == {str(corpus["bench_failed"].job_id)}
    # And the row names the benchmark it belongs to, which is what the
    # benchmark -> task -> runs aggregation groups on.
    assert _row(page, corpus["bench_failed"])["dataset_name"] == "canonical"
    assert _row(page, corpus["bench_failed"])["dataset_id"] == str(dataset.dataset_id)

    assert (await _page(client, RUNNER, f"?dataset={uuid4()}"))["total"] == 0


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


async def test_a_run_names_the_benchmark_pinning_its_version_or_a_newer_one(
    client, session, users
) -> None:
    """A run names the benchmark pinning its task's version or a newer one."""
    dataset = await _publication(session, name="lineage", seed="lineage", task_count=1)
    first = await _member(
        session, dataset, ordinal=0, seed="lineage", contributor_id=RUNNER
    )
    pinned = await _task_version(session, first, 2)
    newer = await _task_version(session, first, 3)
    pin = await session.get(CanonicalDatasetTask, (dataset, 0))
    pin.task_id, pin.task_digest = pinned.task_id, pinned.digest
    # A second publication pins the same version: the lower dataset id is the one named.
    other = await _publication(session, name="second", seed="second", task_count=1)
    session.add(
        CanonicalDatasetTask(
            dataset_id=other,
            ordinal=0,
            source_task_id="upstream-second-0",
            harbor_name="harbor/second-0",
            bundle_path="tasks/second/0",
            task_id=pinned.task_id,
            task_digest=pinned.digest,
            bundle_manifest_digest=_digest("second-bundle"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["reward"],
            app_identities=[],
        )
    )
    lowest = {dataset: "lineage", other: "second"}[min(dataset, other)]
    fork = Task(
        org=RUNNER,
        name=f"{first.name}-fork",
        version=1,
        digest=_digest("lineage-fork"),
        contributor_id=RUNNER,
        title=first.title,
        domain=first.domain,
        state=ReviewState.DRAFT,
        provenance=first.provenance,
        forked_from_digest=pinned.digest,
    )
    fork.visibility = TaskVisibility.PRIVATE
    session.add(fork)
    await session.flush()
    await return_runs(session, Principal(user_id=ADMIN, role=Role.ADMIN), fork.task_id)
    unpinned = await _task(session, name="unpinned", visibility=TaskVisibility.PRIVATE)
    tasks = {
        "older version": first,
        "pinned version": pinned,
        "newer version": newer,
        "returned fork": fork,
        "unpinned": unpinned,
        "no task": None,
    }
    jobs = {
        label: await _run(
            session, task=task, submitted_by=RUNNER, status=RunStatus.RUNNING
        )
        for label, task in tasks.items()
    }

    page = await _page(client, RUNNER)

    assert {label: _row(page, job)["dataset_name"] for label, job in jobs.items()} == {
        "older version": lowest,
        "pinned version": lowest,
        "newer version": None,
        "returned fork": lowest,
        "unpinned": None,
        "no task": None,
    }


def _assert_lateral_probe_per_task(sql: str) -> None:
    """*sql* names each page task's benchmark by a lateral probe, not an IN list."""
    flat = " ".join(sql.split())
    assert "JOIN LATERAL (SELECT DISTINCT ON (ran.task_id, ran.digest)" in flat
    assert "WHERE ran.task_id = page_tasks.task_id" in flat
    assert "page_tasks.task_id IS NOT NULL" in flat
    assert "ran.task_id IN" not in flat


async def test_the_runs_list_probes_the_benchmark_of_each_page_task(session) -> None:
    """`list_runs` reads benchmark membership once per page task, by index."""
    reads: list[str] = []

    def record(conn, cursor, statement, parameters, *_) -> None:  # noqa: ANN001, ANN002
        """Keep each read that names a benchmark."""
        if "canonical_dataset_tasks" in statement and statement.startswith("WITH"):
            reads.append(statement)

    connection = await session.connection()
    sa.event.listen(connection.sync_engine, "before_cursor_execute", record)
    try:
        await runs_service.list_runs(session, None, limit=50, offset=0)
    finally:
        sa.event.remove(connection.sync_engine, "before_cursor_execute", record)

    assert len(reads) == 1
    _assert_lateral_probe_per_task(reads[0])


def test_the_batch_read_probes_the_benchmark_of_each_requested_task() -> None:
    """The by-task graded-runs read shares the per-task probe of the run list."""
    statement = runs_service._graded_runs_by_tasks_statement(
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        task_ids=[uuid4(), uuid4()],
        limit=20,
    )

    _assert_lateral_probe_per_task(str(statement.compile(dialect=postgresql.dialect())))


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


async def test_custom_benchmark_filter_lists_every_run_of_its_members(
    client, session, corpus
) -> None:
    """`?custom_benchmark=` is member-task membership; total agrees."""
    benchmark = await _custom_benchmark(session, RUNNER, corpus["private_task"])

    page = await _page(client, RUNNER, f"?custom_benchmark={benchmark.benchmark_id}")

    assert _ids(page) == {
        str(corpus[key].job_id)
        for key in ("own_failed", "own_running", "private_succeeded")
    }
    assert page["total"] == 3


async def test_a_draft_run_in_a_members_slot_lists_under_that_member(
    client, session, corpus
) -> None:
    """A run-group child running a draft revision carries its member's task id, as
    `run_groups.with_task_drafts` launches it, so both lists show it."""
    task = corpus["private_task"]
    benchmark = await _custom_benchmark(session, RUNNER, task)
    draft_id, revision_id = uuid4(), uuid4()
    session.add_all(
        [
            TaskDraft(
                draft_id=draft_id,
                contributor_id=RUNNER,
                org=task.org,
                name=task.name,
                base_task_id=task.task_id,
                current_revision_id=revision_id,
            ),
            DraftRevision(
                revision_id=revision_id,
                draft_id=draft_id,
                parent_revision_id=None,
                sequence=1,
                manifest_digest=_digest("slot-draft-archive"),
                harbor_digest=_digest("slot-draft"),
                created_by=RUNNER,
            ),
        ]
    )
    await session.flush()
    job = await _run(
        session, task=task, submitted_by=RUNNER, status=RunStatus.SUCCEEDED
    )
    session.add(
        DraftRevisionRun(
            job_id=job.job_id, revision_id=revision_id, digest=_digest("slot-draft")
        )
    )
    await session.flush()

    listed = await _page(client, RUNNER, f"?custom_benchmark={benchmark.benchmark_id}")
    by_task = await _page(client, RUNNER, f"?task_id={task.task_id}")

    assert str(job.job_id) in _ids(listed)
    assert str(job.job_id) in _ids(by_task)


async def test_custom_benchmark_filter_is_owner_only(
    client, session, corpus, visitors
) -> None:
    """Non-owner 404, admin 200, visitor 401."""
    benchmark = await _custom_benchmark(session, RUNNER, corpus["private_task"])
    query = f"/runs?custom_benchmark={benchmark.benchmark_id}"

    assert (await client.get(query, headers=as_user(STRANGER))).status_code == 404
    assert (await client.get(query, headers=as_user(ADMIN))).status_code == 200
    assert (await client.get(query)).status_code == 401


async def test_custom_benchmark_filter_never_widens(client, session, corpus) -> None:
    """Another user's run of a member private task is not the owner's to see."""
    other = await _run(
        session,
        task=corpus["private_task"],
        submitted_by=STRANGER,
        status=RunStatus.SUCCEEDED,
    )
    benchmark = await _custom_benchmark(session, RUNNER, corpus["private_task"])

    page = await _page(client, RUNNER, f"?custom_benchmark={benchmark.benchmark_id}")

    assert str(other.job_id) not in _ids(page)


async def test_custom_benchmark_and_dataset_are_exclusive(
    client, session, corpus
) -> None:
    """One task source per request, as for run groups."""
    benchmark = await _custom_benchmark(session, RUNNER, corpus["private_task"])
    response = await client.get(
        f"/runs?custom_benchmark={benchmark.benchmark_id}&dataset={uuid4()}",
        headers=as_user(RUNNER),
    )
    assert response.status_code == 422


async def test_active_runs_honour_the_custom_benchmark_filter(
    client, session, corpus
) -> None:
    """The in-flight strip narrows to the benchmark's members too."""
    benchmark = await _custom_benchmark(session, RUNNER, corpus["benchmark_task"])
    response = await client.get(
        f"/runs/active?custom_benchmark={benchmark.benchmark_id}",
        headers=as_user(RUNNER),
    )
    assert response.status_code == 200
    assert response.json()["total"] == 0
    stranger = await client.get(
        f"/runs/active?custom_benchmark={benchmark.benchmark_id}",
        headers=as_user(STRANGER),
    )
    assert stranger.status_code == 404


# --------------------------------------------------------------------------
# sorting and paging
# --------------------------------------------------------------------------


def test_reward_sort_uses_one_grouped_summary_instead_of_a_lateral_scan() -> None:
    summary = runs_service.best_reward_summary()
    statement = sa.select(summary.c.best_reward).select_from(summary)
    sql = str(statement.compile(dialect=postgresql.dialect()))

    assert "LATERAL" not in sql
    assert "GROUP BY job_outcomes.job_id" in sql


async def test_default_sort_is_newest_first(client, corpus) -> None:
    page = await _page(client, RUNNER)
    assert page["items"][0]["job_id"] == str(corpus["own_failed"].job_id)
    assert page["items"][-1]["job_id"] == str(corpus["private_succeeded"].job_id)


async def test_sort_direction_reverses_it(client, corpus) -> None:
    page = await _page(client, RUNNER, "?sort=submitted_at&order=asc")
    assert page["items"][0]["job_id"] == str(corpus["private_succeeded"].job_id)


async def test_sort_by_reward_puts_scored_runs_first_and_nulls_last(
    client, corpus
) -> None:
    """Nulls last in both directions, deliberately.

    A run with no reward yet is not the worst-scoring run, and a descending
    leaderboard opening on a page of blanks is the version of this that gets
    filed as a bug.
    """
    page = await _page(client, RUNNER, "?sort=reward&order=desc")
    assert page["items"][0]["job_id"] == str(corpus["private_succeeded"].job_id)
    assert page["items"][0]["best_reward"] == 0.8
    assert [item["best_reward"] for item in page["items"][1:]] == [None, None, None]

    ascending = await _page(client, RUNNER, "?sort=reward&order=asc")
    assert ascending["items"][0]["job_id"] == str(corpus["private_succeeded"].job_id)


async def test_successful_regrade_supersedes_source_trial_in_run_aggregates(
    client, session, corpus
) -> None:
    source = corpus["private_succeeded"]
    source_trial = corpus["succeeded_trial"]
    task = corpus["private_task"]
    replacement = await _run(
        session,
        task=task,
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW + timedelta(minutes=1),
    )
    replacement.retry_of_trial_id = source_trial.trial_id
    await _stats(session, replacement, cost_usd=0.1)
    replacement_trial = await _trial(
        session,
        job=replacement,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.3},
    )
    await session.flush()

    page = await _page(client, RUNNER)
    source_row = _row(page, source)
    replacement_row = _row(page, replacement)

    assert source_row["best_reward"] is None
    assert source_row["trial_ids"] == []
    assert source_row["trial_summaries"] == {}
    assert replacement_row["best_reward"] == 0.3
    assert replacement_row["trial_ids"] == [str(replacement_trial.trial_id)]


async def test_sort_by_status(client, corpus) -> None:
    """`run_status` is a Postgres enum, ordered by its declared lifecycle."""
    page = await _page(client, RUNNER, "?sort=status&order=asc")
    assert [item["status"] for item in page["items"]] == [
        "running",
        "succeeded",
        "failed",
        "failed",
    ]


async def test_an_unknown_sort_is_refused_rather_than_ignored(client, corpus) -> None:
    """A closed enum: a column name off the wire never reaches `ORDER BY`."""
    response = await client.get("/runs?sort=cost_usd", headers=as_user(RUNNER))
    assert response.status_code == 422, response.text


async def test_paging_is_stable_across_a_tie(client, corpus) -> None:
    """Every `ORDER BY` ends in `job_id`, so the order is total.

    Ordering by a non-total order makes pagination drop and repeat rows, and
    `status` -- a five-value column over four rows -- is where that shows up.
    """
    seen: list[str] = []
    for offset in range(4):
        page = await _page(client, RUNNER, f"?sort=status&limit=1&offset={offset}")
        assert page["total"] == 4
        seen.extend(item["job_id"] for item in page["items"])
    assert len(set(seen)) == 4


async def test_limit_is_clamped_to_the_configured_maximum(client, corpus) -> None:
    """`max_page_size` is the server's answer, not the client's request."""
    page = await _page(client, RUNNER, "?limit=100000")
    assert page["limit"] == 500


# --------------------------------------------------------------------------
# /runs/active
# --------------------------------------------------------------------------


async def test_active_lists_pending_and_running_only(client, session, corpus) -> None:
    """A queued run is something the user is waiting on, so `pending` is in it.

    An "in flight" strip that shows only `running` looks empty for exactly as
    long as the worker takes to claim the row.
    """
    queued = await _run(
        session,
        task=corpus["private_task"],  # type: ignore[arg-type]
        submitted_by=RUNNER,
        status=RunStatus.PENDING,
        submitted_at=NOW + timedelta(minutes=1),
    )
    response = await client.get("/runs/active", headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    page = response.json()
    assert _ids(page) == {str(queued.job_id), str(corpus["own_running"].job_id)}
    assert page["items"][0]["job_id"] == str(queued.job_id)


async def test_active_uses_the_same_predicate(client, corpus) -> None:
    """A stranger's in-flight view is empty here: nothing running is public.

    Running rows become globally visible only through the benchmark disjunct
    (a benchmark task's run at any status) -- there is no separate activity
    projection, and adding one is a ruling, not an implementation detail.
    """
    page = (await client.get("/runs/active", headers=as_user(STRANGER))).json()
    assert page["total"] == 0


async def test_active_excludes_gate_jobs_too(client, session, corpus) -> None:
    """One kind filter, in the service, so both routes inherit it."""
    await _run(
        session,
        task=corpus["private_task"],  # type: ignore[arg-type]
        submitted_by=RUNNER,
        status=RunStatus.RUNNING,
        kind=GATE_KIND,
    )
    page = (await client.get("/runs/active", headers=as_user(RUNNER))).json()
    assert all(item["kind"] == HARBOR_RUN_KIND for item in page["items"])


async def test_active_can_be_narrowed_to_one_task(client, corpus) -> None:
    task_id = corpus["private_task"].task_id
    page = (
        await client.get(f"/runs/active?task_id={task_id}", headers=as_user(RUNNER))
    ).json()
    assert _ids(page) == {str(corpus["own_running"].job_id)}


# --------------------------------------------------------------------------
# item 2: /trials list gains a reward summary
# --------------------------------------------------------------------------


async def test_the_trials_list_carries_a_reward(client, corpus) -> None:
    """The bug this ticket fixes en route.

    `TrialRead` is built from a `Trial` row and the scores are rows in
    `trial_rewards`, so the task page's reward column had nothing to render and
    its status heuristic read finished rows as still running.
    """
    page = (await client.get("/trials", headers=as_user(RUNNER))).json()
    row = next(
        item
        for item in page["items"]
        if item["trial_id"] == str(corpus["succeeded_trial"].trial_id)
    )
    assert row["reward"] == 0.8
    assert row["reward_dimension"] == "reward"


async def test_the_trial_detail_agrees_with_the_list(client, corpus) -> None:
    """One policy, two call sites, so a click-through cannot change the number."""
    trial_id = corpus["succeeded_trial"].trial_id
    body = (await client.get(f"/trials/{trial_id}", headers=as_user(RUNNER))).json()
    assert (body["reward"], body["reward_dimension"]) == (0.8, "reward")


def test_pick_reward_prefers_the_reward_dimension() -> None:
    """`reward` is rewardkit's name for a one-dimension task's score.

    When it is present it *is* the score; the max across dimensions is the
    fallback so a multi-dimension task shows a number rather than a blank, and
    the dimension travels with the value so the column cannot lie about where
    the number came from.
    """
    assert pick_reward([("accuracy", 0.9), ("reward", 0.4)]) == ("reward", 0.4)
    assert pick_reward([("accuracy", 0.9), ("speed", 0.2)]) == ("accuracy", 0.9)
    assert pick_reward([]) == (None, None)
    # An errored reward row carries a null value. Null is not zero.
    assert pick_reward([("reward", None)]) == (None, None)


# --------------------------------------------------------------------------
# the predicate itself, away from HTTP
# --------------------------------------------------------------------------


async def test_a_run_with_no_task_is_own_only(client, session, users) -> None:
    """`job_submissions.task_id` is nullable, and null inherits no visibility.

    An `EXISTS` matches nothing for a null, which is the safe direction: an
    outer join here would have published every historical run whose task row is
    gone.
    """
    orphan = await _run(
        session, task=None, submitted_by=RUNNER, status=RunStatus.FAILED
    )
    assert str(orphan.job_id) in _ids(await _page(client, RUNNER))
    assert str(orphan.job_id) not in _ids(await _page(client, STRANGER))


async def test_an_orphan_run_that_succeeded_is_still_own_only(
    client, session, users
) -> None:
    """**Flipped by the 2026-08-27 ruling**, and the sharpest case for it.

    This asserted the opposite while `succeeded` was a disjunct of its own:
    that branch never consulted `tasks`, so a run whose task row had been
    deleted became public purely by finishing well. Now that publication is a
    property of the task, a run with no task has nothing to inherit an audience
    from and stays with its submitter -- which is the safe direction and the
    same one `trial_visible_to` takes for a trial with a null `task_id`.
    """
    orphan = await _run(
        session, task=None, submitted_by=RUNNER, status=RunStatus.SUCCEEDED
    )
    assert str(orphan.job_id) in _ids(await _page(client, RUNNER))
    assert str(orphan.job_id) not in _ids(await _page(client, STRANGER))


def test_the_owner_only_field_list_is_stated_once() -> None:
    """`RunOwnerPart` is the one list of fields a non-owner reads in another form; a
    visible row is fully public, so adding a field there decides to publish less."""
    from ge_api.services import runs

    assert not hasattr(runs, "REDACTED_FIELDS")
    assert set(runs.RunOwnerPart.model_fields) == {
        "external_ref",
        "env",
        "refused_env_names",
        "refused_env_count",
        "skill_overlay",
        "model_load_settings",
    }


def test_the_overlay_leaves_the_ownership_decision_to_its_caller() -> None:
    """`run_read` decides who owns a run, so the overlay takes no missing owner part
    to pass a non-owner's read through a second time."""
    from ge_api.schemas import RunRead
    from ge_api.services.runs import run_viewer_overlay

    with pytest.raises(TypeError):
        run_viewer_overlay(RunRead.model_construct(), None)  # type: ignore[arg-type]


async def test_only_the_owner_part_reads_differently_for_the_owner(
    client, session: AsyncSession, users, corpus
) -> None:
    """Each `RunOwnerPart` field reaches a stranger withheld or fingerprinted and the
    owner as written, over two rows: shown and refused selectors never share one."""
    from ge_api.db.tables import JobGatewayRoute
    from ge_api.services.runs import RunOwnerPart

    shown = corpus["bench_failed"]
    shown.harbor_job_config = {
        **shown.harbor_job_config,
        "skill_overlay": {
            "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
            "manifest_digest": "sha256:" + "d" * 64,
            "folders": ["review-security"],
            "label": "unreleased security prompt",
        },
    }
    session.add(
        JobGatewayRoute(
            job_id=shown.job_id,
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{shown.job_id}",
            model="sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66",
            model_load_settings={"llama_extra_args": ("--api-key", "sk-SECRET")},
            protocol="openai_compatible",
            secret_ref=f"secret://gateway/{shown.job_id}",
        )
    )
    refused = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.FAILED,
        with_env=True,
    )
    # Claude Code's effort beside the codex judge: a reviewed pair the mapping refuses.
    session.add(
        JobEnv(job_id=refused.job_id, name="CLAUDE_CODE_MODEL_EFFORT", value="high")
    )
    await session.commit()

    mine, theirs = await _page(client, RUNNER), await _page(client, STRANGER)
    differs = {
        name
        for run in (shown, refused)
        for name, value in _row(mine, run).items()
        if value != _row(theirs, run)[name]
    }
    # Retry permission is asked per viewer, outside the owner part.
    assert differs - {"can_retry_agent"} == set(RunOwnerPart.model_fields) | {
        "redacted"
    }
    # Each field's value, from what this test wrote: the owner's as written.
    judge = {"REWARDKIT_JUDGE": "codex"}
    written = {"llama_extra_args": ["--api-key", "sk-SECRET"]}
    withheld: dict[str, object] = {
        "external_ref": None,
        "env": {},
        "refused_env_names": [],
        "refused_env_count": 0,
        "skill_overlay": None,
        "model_load_settings": {},
    }
    expected = {
        (shown, RUNNER): {
            "external_ref": EXTERNAL_REF,
            "env": judge,
            "refused_env_names": [],
            "refused_env_count": 0,
            "skill_overlay": shown.harbor_job_config["skill_overlay"],
            "model_load_settings": written,
        },
        # A refused pair hides the whole mapping (`safe_job_env_selectors`).
        (refused, RUNNER): {
            "external_ref": EXTERNAL_REF,
            "env": {},
            "refused_env_names": ["CLAUDE_CODE_MODEL_EFFORT"],
            "refused_env_count": 1,
            "skill_overlay": None,
            "model_load_settings": {},
        },
        (shown, STRANGER): withheld,
        (refused, STRANGER): withheld,
    }
    fingerprint = _row(theirs, shown)["model_load_settings"]
    for (run, who), values in expected.items():
        row = _row(mine if who == RUNNER else theirs, run)
        read = {name: row[name] for name in RunOwnerPart.model_fields}
        if (run, who) == (shown, STRANGER):
            read["model_load_settings"] = {}
        assert (read, row["redacted"]) == (values, who != RUNNER), (run.job_id, who)
    # A stranger reads the argument list as one fingerprint, never its text.
    assert set(fingerprint) == {"llama_extra_args"}
    assert isinstance(fingerprint["llama_extra_args"], str)
    assert fingerprint != written and "sk-SECRET" not in str(fingerprint)


def test_run_ids_are_uuids(corpus) -> None:
    """Guards the fixture, not the route: a str id would make `_ids` vacuous."""
    assert isinstance(corpus["own_failed"].job_id, UUID)


async def test_a_live_run_reports_its_sandbox_stage(client, session, users) -> None:
    """A gcpbatch job whose VM is still provisioning is "acquiring_capacity",
    not "running"; a docker job is running the moment it is live (166, 183)."""
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    task = await _task(session, name="stage-task", visibility=TaskVisibility.BENCHMARK)
    acquiring = await _run(
        session, task=task, submitted_by=RUNNER, status=RunStatus.RUNNING
    )
    acquiring.environment = "gcpbatch"
    acquiring.external_ref = GcpBatchHandle(
        job_id=acquiring.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(job_name="ge-x-agent", state="SCHEDULED"),
    ).model_dump_json()
    local = await _run(
        session, task=task, submitted_by=RUNNER, status=RunStatus.RUNNING
    )
    done = await _run(
        session, task=task, submitted_by=RUNNER, status=RunStatus.SUCCEEDED
    )
    await session.commit()

    page = await _page(client, RUNNER)

    assert _row(page, acquiring)["stage"] == "acquiring_capacity"
    assert _row(page, local)["stage"] == "running"
    assert _row(page, done)["stage"] is None


async def test_a_self_hosted_run_reports_its_frozen_quant_and_reasoning(
    client, session: AsyncSession, users
) -> None:

    from ge_api.db.tables import JobGatewayRoute

    task = await _task(
        session, name="self-hosted-run", visibility=TaskVisibility.PRIVATE
    )
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    routes = {
        alias: ("UD-IQ1_M", True, None),
        "openrouter/openai/gpt-4.1": (None, None, None),
    }
    jobs = {}
    for model, (quant, supports, default) in routes.items():
        job = await _run(
            session,
            task=task,
            submitted_by=RUNNER,
            status=RunStatus.SUCCEEDED,
            agents=["opencode"],
            models=[f"openai/{model}" if model == alias else model],
        )
        # The route `PlatformGatewayIntent.route_row` writes at submission.
        session.add(
            JobGatewayRoute(
                job_id=job.job_id,
                gateway_id="https://gateway.example",
                key_alias=f"ge-job-{job.job_id}",
                model=model,
                model_quantization=quant,
                model_supports_reasoning=supports,
                model_default_reasoning_effort=default,
                # Distinct per column, so a swapped column order would show.
                model_sampling=(
                    {"temperature": 0.6, "top_p": 0.95, "top_k": 20}
                    if model == alias
                    else None
                ),
                protocol="openai_compatible",
                secret_ref=f"secret://gateway/{job.job_id}",
            )
        )
        jobs[model] = job
    await session.commit()

    page = await _page(client, RUNNER)
    self_hosted = _row(page, jobs[alias])
    assert self_hosted["model_quantization"] == "UD-IQ1_M"
    assert self_hosted["model_reasoning"] == {"supports": True, "default_effort": None}
    assert self_hosted["model_sampling"] == {
        "temperature": 0.6,
        "top_p": 0.95,
        "top_k": 20,
    }
    platform = _row(page, jobs["openrouter/openai/gpt-4.1"])
    assert platform["model_sampling"] is None
    assert platform["model_quantization"] is None
    assert platform["model_reasoning"] is None


async def test_a_catalog_route_reports_the_providers_default_effort(
    client, session: AsyncSession, users
) -> None:
    """A platform route freezes only its catalog reasoning, no self-hosted fields."""

    from ge_api.db.tables import JobGatewayRoute

    task = await _task(session, name="catalog-run", visibility=TaskVisibility.PRIVATE)
    model = "openrouter/deepseek/deepseek-v4.1-flash-1017"
    job = await _run(
        session,
        task=task,
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        agents=["codex"],
        models=[model],
    )
    # `_with_catalog_reasoning` froze OpenRouter's advertised default at submission.
    session.add(
        JobGatewayRoute(
            job_id=job.job_id,
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{job.job_id}",
            model=model,
            model_supports_reasoning=True,
            model_default_reasoning_effort="high",
            protocol="openai_compatible",
            secret_ref=f"secret://gateway/{job.job_id}",
        )
    )
    await session.commit()

    row = _row(await _page(client, RUNNER), job)
    assert row["model_reasoning"] == {"supports": True, "default_effort": "high"}
    assert row["model_quantization"] is None
    assert row["model_sampling"] is None


async def test_only_a_runs_submitter_reads_its_extra_arguments(
    client, session: AsyncSession, users, corpus
) -> None:
    """The arguments are free text off the submitter's own server; anyone else who
    may see the run reads a fingerprint of them."""

    from ge_api.db.tables import JobGatewayRoute
    from ge_core.models.load_settings import published_load_settings

    job = corpus["bench_failed"]
    load_settings = {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--api-key", "sk-SECRET-VALUE"),
    }
    session.add(
        JobGatewayRoute(
            job_id=job.job_id,
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{job.job_id}",
            model="sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66",
            model_load_settings=load_settings,
            model_parallel_slots=2,
            protocol="openai_compatible",
            secret_ref=f"secret://gateway/{job.job_id}",
        )
    )
    await session.commit()

    own = _row(await _page(client, RUNNER), job)
    response = await client.get("/runs", headers=as_user(STRANGER))
    theirs = _row(response.json(), job)

    assert own["model_load_settings"] == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ["--api-key", "sk-SECRET-VALUE"],
    }
    assert "sk-SECRET-VALUE" not in response.text
    assert theirs["model_load_settings"] == published_load_settings(load_settings)
    assert theirs["model_parallel_slots"] == 2


async def test_only_the_owner_reads_which_skill_overlay_a_run_used(
    client, session, corpus
) -> None:
    """Skill overlays (2026-10-08): an overlay is owner-only, so a stranger who may
    see the run never reads its label, folders or id from the row."""
    run = corpus["bench_failed"]
    run.harbor_job_config = {
        **run.harbor_job_config,
        "skill_overlay": {
            "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
            "manifest_digest": "sha256:" + "d" * 64,
            "folders": ["review-security"],
            "label": "unreleased security prompt",
        },
    }
    await session.flush()

    theirs = _row(await _page(client, STRANGER), run)
    mine = _row(await _page(client, RUNNER), run)

    assert theirs["skill_overlay"] is None
    assert mine["skill_overlay"]["label"] == "unreleased security prompt"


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


async def test_a_task_row_lists_and_counts_the_runs_of_every_version(
    client, session: AsyncSession, corpus
) -> None:
    """A re-import writes a new version; its row still shows the earlier version's
    graded runs, each marked with the version it ran."""
    first = corpus["private_task"]
    corpus["succeeded_trial"].finished_at = NOW
    corpus["succeeded_trial"].harbor_payload = {
        "_ge_evidence_authority": "host_attested"
    }
    second = await _version(session, first, owner=RUNNER)
    latest = await _graded(session, second, by=RUNNER)
    earlier = corpus["private_succeeded"]
    # Review (PR runs-across-versions): another task's graded run never counts here.
    other = await _task(session, name="other-task", visibility=TaskVisibility.PRIVATE)
    await _graded(session, other, by=RUNNER)

    batch = await client.post(
        "/runs/by-tasks",
        headers=as_user(RUNNER),
        json={"task_ids": [str(second.task_id)], "limit": 20},
    )
    across = await _page(client, RUNNER, f"?task_id={second.task_id}&all_versions=true")
    one = await _page(client, RUNNER, f"?task_id={second.task_id}")
    counted, _ = await _graded_counts(
        session, Principal(user_id=RUNNER, role=Role.CONTRIBUTOR), second
    )

    assert batch.status_code == 200, batch.text
    [page] = batch.json()["tasks"]
    assert page["task_id"] == str(second.task_id)
    assert {(row["job_id"], row["task_version"]) for row in page["items"]} == {
        (str(latest.job_id), 2),
        (str(earlier.job_id), 1),
    }
    # Review (PR 845): exact, so another task's run in this list fails the test.
    assert _ids(across) == {
        str(latest.job_id),
        str(earlier.job_id),
        str(corpus["own_failed"].job_id),
        str(corpus["own_running"].job_id),
    }
    assert _ids(one) == {str(latest.job_id)}
    assert counted == 2


async def test_another_persons_private_version_stays_hidden_across_versions(
    client, session: AsyncSession, corpus
) -> None:
    """Runs are read across versions under each run's own visibility, so a
    stranger's private version of a public task never shows its runs."""
    public = corpus["benchmark_task"]
    theirs = await _version(session, public, owner=STRANGER)
    hidden = await _graded(session, theirs, by=STRANGER)

    batch = await client.post(
        "/runs/by-tasks",
        headers=as_user(RUNNER),
        json={"task_ids": [str(public.task_id)], "limit": 20},
    )
    across = await _page(client, RUNNER, f"?task_id={public.task_id}&all_versions=true")
    counted, _ = await _graded_counts(
        session, Principal(user_id=RUNNER, role=Role.CONTRIBUTOR), public
    )

    assert str(hidden.job_id) not in {
        row["job_id"] for row in batch.json()["tasks"][0]["items"]
    }
    assert str(hidden.job_id) not in _ids(across)
    assert counted == 0


async def test_a_hidden_version_id_never_reads_its_familys_runs(
    client, session: AsyncSession, corpus
) -> None:
    """Review (PR 845): another user's private version id must not resolve to the
    public versions' runs, which would name the task it belongs to."""
    public = corpus["benchmark_task"]
    graded = await _graded(session, public, by=RUNNER)
    hidden = await _version(session, public, owner=RUNNER)

    batch = await client.post(
        "/runs/by-tasks",
        headers=as_user(STRANGER),
        json={"task_ids": [str(hidden.task_id)], "limit": 20},
    )
    across = await _page(
        client, STRANGER, f"?task_id={hidden.task_id}&all_versions=true"
    )
    seen = await _page(client, STRANGER, f"?task_id={public.task_id}&all_versions=true")

    assert batch.json()["tasks"][0]["items"] == []
    assert _ids(across) == set()
    assert str(graded.job_id) in _ids(seen)


async def test_asking_for_several_versions_reads_the_family_once(
    client, session: AsyncSession, corpus
) -> None:
    """Review (PR 845): runs are materialized per task family, not once per asked
    version, so many versions of one task cannot multiply the batch's work."""
    first = corpus["private_task"]
    versions = [first]
    for _ in range(3):
        versions.append(await _version(session, versions[-1], owner=RUNNER))
    graded = [await _graded(session, version, by=RUNNER) for version in versions]
    statement = runs_service._graded_runs_by_tasks_statement(
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        task_ids=[version.task_id for version in versions],
        limit=20,
    )
    sql = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )

    # Literal binds drop the VALUES column's uuid type; cast the asked ids back.
    typed = re.sub(r"\('([0-9a-f-]{36})'\)", r"('\1'::uuid)", str(sql))
    plan = await session.scalar(sa.text(f"EXPLAIN (ANALYZE, FORMAT JSON) {typed}"))

    def materialized(node: dict) -> list[int]:
        """Actual rows of each node producing the eligible_runs CTE."""
        own = (
            [node["Actual Rows"]]
            if node.get("Subplan Name") == "CTE eligible_runs"
            else []
        )
        return own + [
            rows for child in node.get("Plans", []) for rows in materialized(child)
        ]

    assert materialized(plan[0]["Plan"]) == [4]
    # Each asked version still gets the whole family, paged under its own id.
    batch = await client.post(
        "/runs/by-tasks",
        headers=as_user(RUNNER),
        json={"task_ids": [str(version.task_id) for version in versions], "limit": 3},
    )
    assert batch.status_code == 200, batch.text
    family = {str(job.job_id) for job in graded}
    pages = {page["task_id"]: page for page in batch.json()["tasks"]}
    assert set(pages) == {str(version.task_id) for version in versions}
    for page in pages.values():
        assert page["has_more"] is True
        assert len(page["items"]) == 3
        assert {row["job_id"] for row in page["items"]} <= family


async def test_run_cost_falls_back_to_retained_trial_total(client, corpus, session):
    """A missing job total does not hide a measured trial cost."""
    from ge_core.models.trial import CostMeasurementSource

    job = corpus["private_succeeded"]
    stats = await session.get(Job, job.job_id)
    stats.cost_usd = None
    trial = corpus["succeeded_trial"]
    trial.cost_usd = 0.73
    trial.cost_measurement_source = CostMeasurementSource.ATIF_FINAL_METRICS
    row = _row(await _page(client, RUNNER), job)
    assert row["cost_usd"] == 0.73


async def test_run_does_not_present_partial_trial_cost_as_total(
    client, corpus, session
):
    """An unindexed sibling prevents one known trial cost becoming the job total."""
    from ge_core.models.trial import CostMeasurementSource

    job = corpus["private_succeeded"]
    stats = await session.get(Job, job.job_id)
    stats.cost_usd = None
    stats.n_total_trials = 2
    trial = corpus["succeeded_trial"]
    trial.cost_usd = 0.73
    trial.cost_measurement_source = CostMeasurementSource.ATIF_FINAL_METRICS
    row = _row(await _page(client, RUNNER), job)
    assert row["cost_usd"] is None


@pytest.mark.parametrize(
    ("source", "cost", "expected"),
    [
        ("harbor_context", 0.0, None),
        ("model_gateway_snapshot", 0.0, None),
        ("atif_final_metrics", 0.0, 0.0),
        ("harbor_context", 0.3, 0.3),
        ("model_gateway_snapshot", 0.3, 0.3),
    ],
)
async def test_run_trial_cost_fallback_requires_measured_zero(
    client, corpus, session, source, cost, expected
):
    """Default zero counters stay unknown while explicit free ATIF totals survive."""
    job = corpus["private_succeeded"]
    stats = await session.get(Job, job.job_id)
    stats.cost_usd = None
    trial = corpus["succeeded_trial"]
    trial.cost_usd = cost
    trial.cost_measurement_source = source
    row = _row(await _page(client, RUNNER), job)
    assert row["cost_usd"] == expected
    summary = (await _trial_summaries(client, row))[str(trial.trial_id)]
    assert summary["cost_usd"] == expected


async def test_superseded_attempt_keeps_its_measured_spend(client, session, corpus):
    """A replacement changes result authority without erasing the original bill."""
    source = corpus["private_succeeded"]
    source_trial = corpus["succeeded_trial"]
    source_stats = await session.get(Job, source.job_id)
    source_stats.cost_usd = None
    source_trial.cost_usd = 0.7
    source_trial.cost_measurement_source = "atif_final_metrics"
    task = corpus["private_task"]
    replacement = await _run(
        session,
        task=task,
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW + timedelta(minutes=1),
    )
    replacement.retry_of_trial_id = source_trial.trial_id
    await _stats(session, replacement, cost_usd=None)
    replacement_trial = await _trial(
        session,
        job=replacement,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.3},
    )
    replacement_trial.cost_usd = 0.2
    replacement_trial.cost_measurement_source = "atif_final_metrics"
    await session.flush()
    page = await _page(client, RUNNER)
    source_row = _row(page, source)
    assert source_row["cost_usd"] == 0.7
    assert source_row["best_reward"] is None
    assert source_row["trial_ids"] == []
    assert source_row["trial_summaries"] == {}
    assert _row(page, replacement)["cost_usd"] == 0.2


@pytest.mark.parametrize("storage", ["trial", "job"])
async def test_superseded_run_keeps_retained_usage_without_restoring_grade_authority(
    client, session, corpus, storage
):
    """A replacement changes grade authority, never the original execution's usage."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    source = corpus["private_succeeded"]
    original = corpus["succeeded_trial"]
    task = corpus["private_task"]
    summary = summarize_trajectories(
        [{}] * 8,
        [
            {
                "total_prompt_tokens": 10,
                "total_cached_tokens": 0,
                "total_completion_tokens": 1,
            }
        ]
        * 6
        + [{}, {}],
    )
    summary.update(
        estimated_cost_usd=0.5,
        estimated_trajectories=6,
        pricing_basis="Recorded fixture price snapshot",
    )
    stats = await session.get(Job, source.job_id)
    stats.cost_usd = None
    if storage == "trial":
        original.harbor_payload = {"_ge_retained_metrics": summary}
    else:
        stats.harbor_payload = {"_ge_retained_metrics": summary}
    replacement = await _run(
        session,
        task=task,
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW + timedelta(minutes=1),
    )
    replacement.retry_of_trial_id = original.trial_id
    await _stats(session, replacement, cost_usd=0.1)
    replacement_trial = await _trial(
        session,
        job=replacement,
        task=task,
        submitted_by=RUNNER,
        rewards={"reward": 0.3},
    )
    await session.flush()

    page = await _page(client, RUNNER)
    source_row = _row(page, source)
    replacement_row = _row(page, replacement)
    assert source_row["best_reward"] is None
    assert source_row["trial_ids"] == []
    assert source_row["trial_summaries"] == {}
    assert source_row["evaluation_configurations"] == []
    assert replacement_row["best_reward"] == 0.3
    assert replacement_row["trial_ids"] == [str(replacement_trial.trial_id)]
    retained = source_row["retained_metrics"]
    assert retained is not None
    assert retained["known_prompt_tokens"] == 60
    assert retained["prompt_tokens_covered_trajectories"] == 6
    assert retained["total_trajectories"] == 8
    assert retained["estimated_cost_usd"] == 0.5
    assert retained["estimated_trajectories"] == 6
    assert source_row["cost_usd"] is None


@pytest.mark.parametrize("missing", ["receipt", "projection"])
async def test_run_keeps_known_usage_when_sibling_inventory_is_missing(
    client, session, corpus, missing
):
    """Missing sibling receipts or metadata leave known usage visible and partial."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    source = corpus["private_succeeded"]
    stats = await session.get(Job, source.job_id)
    stats.n_total_trials = 2
    stats.cost_usd = None
    summary = summarize_trajectories(
        [{}], [{"total_prompt_tokens": 10, "total_completion_tokens": 2}]
    )
    summary.update(estimated_cost_usd=0.1, estimated_trajectories=1)
    corpus["succeeded_trial"].harbor_payload = {"_ge_retained_metrics": summary}
    if missing == "projection":
        await _trial(
            session, job=source, task=corpus["private_task"], submitted_by=RUNNER
        )
    row = _row(await _page(client, RUNNER), source)
    retained = row["retained_metrics"]
    assert retained is not None
    assert retained["known_prompt_tokens"] == 10
    assert retained["total_trajectories"] == 1
    assert retained["estimated_cost_usd"] == 0.1
    assert retained.get("missing_trajectory_inventory") is True
    assert row["cost_usd"] is None
    assert row["best_reward"] == 0.8


async def test_run_prefers_job_scoped_retained_receipt_without_allocating_trials(
    client, session, corpus
):
    """A recorded job aggregate keeps its scope and leaves per-trial usage partial."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    source = corpus["private_succeeded"]
    trial = corpus["succeeded_trial"]
    summary = summarize_trajectories(
        [{}] * 8, [{"total_prompt_tokens": 10}] * 6 + [{}, {}]
    )
    trial.harbor_payload = {"_ge_retained_metrics": summary}
    stats = await session.get(Job, source.job_id)
    stats.cost_usd = 1.5
    stats.harbor_payload = {
        "_ge_retained_metrics": {
            **summary,
            "recorded_cost_scope": "job",
            "known_cost_usd": 1.5,
            "cost_usd_covered_trajectories": 8,
        }
    }
    row = _row(await _page(client, RUNNER), source)
    assert row["cost_usd"] == 1.5
    assert row["retained_metrics"].get("recorded_cost_scope") == "job"
    assert row["retained_metrics"]["known_cost_usd"] == 1.5
    assert row["retained_metrics"]["known_prompt_tokens"] == 60
    assert row["retained_metrics"]["prompt_tokens_covered_trajectories"] == 6
    assert trial.cost_usd is None
    assert trial.n_input_tokens is None
    assert row["best_reward"] == 0.8


async def test_run_keeps_each_trials_own_score(client, session, corpus) -> None:
    """A zero-scoring round must not inherit the run's best reward."""
    trial = await _trial(
        session,
        job=corpus["private_succeeded"],
        task=corpus["private_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.0},
    )
    await session.flush()
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    assert row["best_reward"] > 0
    assert row["trial_rewards"][str(trial.trial_id)] == 0.0
    assert len(row["trial_rewards"]) == 2


async def test_run_hides_restricted_trial_scores(
    client, session, corpus, api_app, monkeypatch
) -> None:
    """Public run access does not expose an owner-only trial's individual score."""
    trial = await _trial(
        session,
        job=corpus["bench_failed"],
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.25},
    )
    trial.owner_only = True
    readable = await _trial(
        session,
        job=corpus["bench_failed"],
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.75},
    )
    corpus["bench_failed"].status = RunStatus.SUCCEEDED
    stats = await session.get(Job, corpus["bench_failed"].job_id)
    stats.n_total_trials = stats.n_completed_trials = 2
    stats.n_errored_trials = 0
    for retained in (trial, readable):
        retained.finished_at = NOW
        retained.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()
    from ge_api.deps import get_optional_user

    def anonymous_user() -> None:
        """Bypass the dev fixture's default identity for this anonymous request."""
        return None

    with monkeypatch.context() as patch:
        patch.setitem(api_app.dependency_overrides, get_optional_user, anonymous_user)
        anonymous = await client.get("/runs")
    assert anonymous.status_code == 200
    assert _row(anonymous.json(), corpus["bench_failed"])["trial_rewards"] == {
        str(readable.trial_id): 0.75,
    }
    stranger = _row(await _page(client, STRANGER), corpus["bench_failed"])
    assert str(trial.trial_id) in stranger["trial_ids"]
    assert str(trial.trial_id) not in stranger["trial_rewards"]
    stranger_summaries = await _trial_summaries(client, stranger, STRANGER)
    assert str(trial.trial_id) not in stranger_summaries
    assert str(readable.trial_id) in stranger_summaries
    _, visible_count = await _graded_counts(
        session,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        corpus["benchmark_task"],
    )
    assert visible_count == 1
    _, anonymous_count = await _graded_counts(session, None, corpus["benchmark_task"])
    assert anonymous_count == 1
    owner = _row(await _page(client, RUNNER), corpus["bench_failed"])
    assert owner["trial_rewards"][str(trial.trial_id)] == 0.25


async def test_trial_scores_bind_large_inventory_as_one_array() -> None:
    """Large histories must not consume one PostgreSQL bind per retained trial."""
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services.runs import trial_reward_summaries

    result = MagicMock()
    result.all.return_value = []
    session = AsyncMock()
    session.execute.return_value = result
    await trial_reward_summaries(session, [uuid4() for _ in range(33000)])
    statement = session.execute.call_args.args[0]
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
    )
    assert len(compiled.params) == 1


async def test_run_trial_summaries_keep_individual_metrics(
    client, session, corpus
) -> None:
    """Trial rows retain their own evidence rather than borrowing the job total."""
    trial = corpus["succeeded_trial"]
    trial.started_at = NOW
    trial.finished_at = NOW + timedelta(seconds=12)
    trial.agent_version = "1.2.3"
    trial.cost_usd = 0.5
    trial.cost_measurement_source = "harbor_context"
    trial.harbor_payload = {
        "_ge_retained_metrics": {
            "total_trajectories": 1,
            "observed_trajectories": 1,
            "known_prompt_tokens": 10,
            "prompt_tokens_covered_trajectories": 1,
            "known_completion_tokens": 4,
            "completion_tokens_covered_trajectories": 1,
        }
    }
    await session.flush()
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    summary = (await _trial_summaries(client, row))[str(trial.trial_id)]
    assert summary["retained_metrics"]["known_prompt_tokens"] == 10
    assert summary["retained_metrics"]["known_completion_tokens"] == 4
    assert summary["cost_usd"] == 0.5
    assert summary["agent"] == trial.agent_name
    assert summary["agent_version"] == "1.2.3"
    assert summary["model"] == trial.model_name
    assert summary["started_at"] == NOW.isoformat().replace("+00:00", "Z")
    assert summary["finished_at"] == (NOW + timedelta(seconds=12)).isoformat().replace(
        "+00:00", "Z"
    )


async def test_task_trial_count_distinguishes_five_trials_from_one_job(
    client, session, corpus
) -> None:
    """Task history counts visible authoritative graded trials independently of jobs."""
    job = corpus["private_succeeded"]
    trials = [corpus["succeeded_trial"]]
    for index in range(4):
        trials.append(
            await _trial(
                session,
                job=job,
                task=corpus["private_task"],
                submitted_by=RUNNER,
                rewards={"reward": index / 4},
            )
        )
    for trial in trials:
        trial.finished_at = NOW
        trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    stats = await session.get(Job, job.job_id)
    stats.n_total_trials = stats.n_completed_trials = 5
    await session.flush()
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    assert await _graded_counts(session, principal, corpus["private_task"]) == (1, 5)
    page = await client.post(
        "/runs/by-tasks",
        headers=as_user(RUNNER),
        json={"task_ids": [str(corpus["private_task"].task_id)]},
    )
    [run] = page.json()["tasks"][0]["items"]
    assert run["trial_summaries"] == {}
    assert run["trial_summaries_deferred"] is True
    assert len(await _trial_summaries(client, run)) == 5
    assert len(run["trial_ids"]) == 5
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=RUNNER,
        name="Trial counts",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    task = corpus["private_task"]
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    members = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks", headers=as_user(RUNNER)
    )
    assert members.status_code == 200, members.text
    assert members.json()["items"][0]["run_count"] == 1
    assert members.json()["items"][0]["graded_trial_count"] == 5


async def test_trial_summary_keeps_promoted_tokens_when_inventory_is_absent(
    client, session, corpus
) -> None:
    """Keep historical counters without inventing trajectory coverage."""
    trial = corpus["succeeded_trial"]
    trial.n_input_tokens = 100
    trial.n_cache_tokens = 30
    trial.n_output_tokens = 20
    trial.harbor_payload = {}
    await session.flush()
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    summary = (await _trial_summaries(client, row))[str(trial.trial_id)]
    assert summary["n_input_tokens"] == 100
    assert summary["n_cache_tokens"] == 30
    assert summary["n_output_tokens"] == 20
    assert summary["retained_metrics"] is None


async def test_run_keeps_promoted_job_tokens_without_trial_allocation(
    client, session, corpus
) -> None:
    """Historical job usage stays aggregate and does not become a child's usage."""
    job = corpus["private_succeeded"]
    stats = await session.get(Job, job.job_id)
    stats.n_input_tokens = 100
    stats.n_cache_tokens = 30
    stats.n_output_tokens = 20
    await session.flush()
    row = _row(await _page(client, RUNNER), job)
    assert (row["n_input_tokens"], row["n_cache_tokens"], row["n_output_tokens"]) == (
        100,
        30,
        20,
    )
    summary = (await _trial_summaries(client, row))[
        str(corpus["succeeded_trial"].trial_id)
    ]
    assert summary["n_input_tokens"] is None
    assert summary["n_output_tokens"] is None


@pytest.mark.parametrize(
    "evidence,expected",
    [
        ("retained", ["xhigh"]),
        ("configured", ["high"]),
        ("kwargs", ["medium"]),
        ("default", ["provider_default"]),
        ("invalid", []),
    ],
)
async def test_trial_summary_reasoning_prefers_retained_evidence(
    client, session, corpus, evidence, expected
) -> None:
    """Trial reasoning follows retained, evaluated and validated-kwargs evidence."""
    trial = corpus["succeeded_trial"]
    payload = {}
    if evidence == "retained":
        payload = {"_ge_reasoning_efforts": ["xhigh", "unvalidated", "xhigh"]}
    elif evidence != "configured":
        trial.evaluation_config = None
        trial.evaluation_config_digest = None
        if evidence in {"kwargs", "invalid"}:
            payload = {
                "config": {
                    "agent": {
                        "kwargs": {
                            "reasoning_effort": "medium"
                            if evidence == "kwargs"
                            else "unvalidated"
                        }
                    }
                }
            }
    trial.harbor_payload = payload
    await session.flush()
    row = _row(await _page(client, RUNNER), corpus["private_succeeded"])
    summary = (await _trial_summaries(client, row))[str(trial.trial_id)]
    assert summary["reasoning_efforts"] == expected
    assert summary["cost_usd"] is None


async def test_trial_count_excludes_a_superseded_sibling_in_a_still_graded_job(
    session, corpus
) -> None:
    """A job with another authoritative trial keeps only that sibling in its count."""
    task = corpus["private_task"]
    original = await _graded(session, task, by=RUNNER)
    replaced = await session.scalar(
        sa.select(Trial).where(Trial.job_id == original.job_id)
    )
    sibling = await _trial(
        session, job=original, task=task, submitted_by=RUNNER, rewards={"reward": 0}
    )
    sibling.finished_at = NOW
    sibling.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    stats = await session.get(Job, original.job_id)
    stats.n_total_trials = stats.n_completed_trials = 2
    replacement = await _graded(session, task, by=RUNNER)
    replacement.retry_of_trial_id = replaced.trial_id
    await session.flush()
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    assert await _graded_counts(session, principal, task) == (2, 2)


@pytest.mark.parametrize("older_public", [False, True])
async def test_trial_count_uses_each_versions_visibility(session, users, older_public):
    """Both pinned versions count trials by the visibility of the task each ran."""
    older = await _task(
        session,
        name="mixed-visibility-history",
        visibility=TaskVisibility.BENCHMARK if older_public else TaskVisibility.PRIVATE,
        provenance=TaskProvenance.BENCHMARK_REFERENCE
        if older_public
        else TaskProvenance.CONTRIBUTED,
    )
    newer = await _version(session, older, owner=RUNNER)
    if not older_public:
        newer.provenance = TaskProvenance.BENCHMARK_REFERENCE
    newer.visibility = (
        TaskVisibility.PRIVATE if older_public else TaskVisibility.BENCHMARK
    )
    await _graded(session, older, by=RUNNER)
    await _graded(session, newer, by=RUNNER)
    for principal, expected in [
        (None, 1),
        (Principal(user_id=STRANGER, role=Role.CONTRIBUTOR), 1),
        (Principal(user_id=RUNNER, role=Role.CONTRIBUTOR), 2),
    ]:
        for version in (older, newer):
            _, trials = await _graded_counts(session, principal, version)
            assert trials == expected


async def test_run_lists_defer_trial_details_and_batch_bounds_them(client, corpus):
    """Ordinary lists retain inventory while detail reads have a strict input bound."""
    source = corpus["private_succeeded"]
    row = _row(await _page(client, RUNNER), source)
    assert row["trial_ids"]
    assert row["trial_summaries"] == {}
    assert row["trial_summaries_deferred"] is True
    response = await client.post(
        "/runs/trial-summaries",
        json={"trial_ids": row["trial_ids"]},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 200, response.text
    assert set(response.json()) == set(row["trial_ids"])
    oversized = await client.post(
        "/runs/trial-summaries",
        json={"trial_ids": [str(uuid4()) for _ in range(101)]},
        headers=as_user(RUNNER),
    )
    assert oversized.status_code == 422


async def test_trial_detail_batch_checks_job_visibility_and_authority(
    client, session, corpus, api_app, monkeypatch
):
    """Knowing an ID does not bypass job access or expose a superseded trial."""
    private = corpus["private_succeeded"]
    row = _row(await _page(client, RUNNER), private)
    assert await _trial_summaries(client, row, STRANGER) == {}
    replacement = await _graded(session, corpus["private_task"], by=RUNNER)
    replacement.retry_of_trial_id = corpus["succeeded_trial"].trial_id
    await session.flush()
    assert await _trial_summaries(client, row) == {}
    public = await _graded(session, corpus["benchmark_task"], by=RUNNER)
    public_row = _row(await _page(client, RUNNER), public)
    from ge_api.deps import get_optional_user

    def anonymous_user():
        """Read the batch as a visitor rather than the development default viewer."""
        return None

    with monkeypatch.context() as patch:
        patch.setitem(api_app.dependency_overrides, get_optional_user, anonymous_user)
        response = await client.post(
            "/runs/trial-summaries", json={"trial_ids": public_row["trial_ids"]}
        )
    assert response.status_code == 200, response.text
    assert set(response.json()) == set(public_row["trial_ids"])


async def test_large_trial_inventory_stays_deferred_and_details_stay_bounded(
    client, session, corpus
):
    """A 5000-trial job keeps every ID without adding 5000 per-trial projections."""
    job = corpus["private_succeeded"]
    task = corpus["private_task"]
    await session.execute(
        sa.insert(Trial),
        [
            {
                "trial_id": uuid4(),
                "job_id": job.job_id,
                "trial_name": f"large-history-{index}",
                "task_id": task.task_id,
                "task_name": f"{task.org}/{task.name}",
                "agent_name": "codex",
                "model_name": "openai/gpt-6.1",
                "model_provider": "openai",
                "submitted_by": RUNNER,
                "credential_source": CredentialSource.UNKNOWN,
                "harbor_payload": {},
            }
            for index in range(4999)
        ],
    )
    row = _row(await _page(client, RUNNER), job)
    assert len(row["trial_ids"]) == 5000
    assert row["trial_summaries"] == {}
    assert row["trial_summaries_deferred"] is True
    response = await client.post(
        "/runs/trial-summaries",
        json={"trial_ids": row["trial_ids"][:100]},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 200, response.text
    assert len(response.json()) == 100


#: Every viewer's `/runs` rows as the code before the read split served them, ids and
#: times masked by `_normalized`; a change to any field of any row fails here.
PAYLOADS = Path(__file__).parent / "fixtures" / "run_read_payloads.json"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})?")


def _numbered(text: str) -> str:
    """*text* with each distinct id replaced by its order of first use."""
    ids: dict[str, str] = {}
    return _UUID.sub(lambda m: ids.setdefault(m.group(), f"<id{len(ids)}>"), text)


def _normalized(page: dict) -> list[str]:
    """Each row as canonical JSON with its ids numbered and times masked, sorted, so
    rows compare whatever ids and tie order a corpus run drew."""
    return sorted(
        _numbered(_TIME.sub("<time>", json.dumps(item, sort_keys=True)))
        for item in page["items"]
    )


async def test_every_viewer_reads_each_whole_row_as_before_the_read_split(
    client, session, corpus, visitors
) -> None:
    """A visitor, a member, the submitter and an admin each read every field of every
    row exactly as `run_read` served it before its public and owner parts split."""
    shown = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW - timedelta(minutes=30),
    )
    await _stats(session, shown, cost_usd=0.9)
    trial = await _trial(
        session,
        job=shown,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.5},
    )
    trial.finished_at = NOW
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()

    visitor = await client.get("/runs")
    assert visitor.status_code == 200, visitor.text
    pages = {
        "visitor": visitor.json(),
        **{who: await _page(client, who) for who in (STRANGER, RUNNER, ADMIN)},
    }

    read = {who: _normalized(page) for who, page in pages.items()}
    assert all(read.values()), "every viewer reads at least one row"
    assert read == json.loads(PAYLOADS.read_text())
