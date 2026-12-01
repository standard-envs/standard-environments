"""`GET /trials?task_id=&all_versions=true`: one run history across versions."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskRunReturn, Trial, TrialReward
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import CostMeasurementSource

RUNNER = "dev-contributor"
STRANGER = "dev-reviewer"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


async def _task(
    session: AsyncSession,
    *,
    org: str = "acme",
    name: str = "versioned",
    version: int,
    visibility: TaskVisibility,
) -> Task:
    """One task version of `org/name`; everyone reads it only when `benchmark`."""
    task = Task(
        org=org,
        name=name,
        version=version,
        digest="sha256:"
        + hashlib.sha256(f"{org}/{name}@{version}".encode()).hexdigest(),
        contributor_id=RUNNER,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.BENCHMARK_REFERENCE
        if visibility is TaskVisibility.BENCHMARK
        else TaskProvenance.CONTRIBUTED,
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    await session.refresh(task)
    return task


async def _trial(session: AsyncSession, task: Task, *, days_ago: int) -> Trial:
    """A scored trial by RUNNER on *task*, started *days_ago* days before `NOW`."""
    trial = Trial(
        trial_id=uuid4(),
        trial_name=f"{task.name}-v{task.version}",
        trial_uri=None,
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name="claude-code",
        model_name="anthropic/claude-sonnet-5",
        model_provider="anthropic",
        cost_usd=1.0,
        cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        n_input_tokens=10,
        n_output_tokens=5,
        started_at=NOW - timedelta(days=days_ago),
        finished_at=NOW - timedelta(days=days_ago) + timedelta(minutes=2),
        submitted_by=RUNNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=1.0,
            status="scored",
            kind=None,
        )
    )
    await session.flush()
    return trial


async def test_every_readable_version_lists_its_runs_labelled_by_version(
    client, session, users
) -> None:
    """Both public versions' trials come back newest first, each naming its version."""
    v1 = await _task(session, version=1, visibility=TaskVisibility.BENCHMARK)
    v2 = await _task(session, version=2, visibility=TaskVisibility.BENCHMARK)
    old = await _trial(session, v1, days_ago=5)
    new = await _trial(session, v2, days_ago=1)

    page = (
        await client.get(
            f"/trials?task_id={v2.task_id}&all_versions=true", headers=as_user(STRANGER)
        )
    ).json()

    assert [(row["trial_id"], row["task_version"]) for row in page["items"]] == [
        (str(new.trial_id), 2),
        (str(old.trial_id), 1),
    ]
    assert page["total"] == 2


async def test_a_private_version_in_the_family_stays_hidden(
    client, session, users
) -> None:
    """The family join widens which versions are asked, never who may read a trial."""
    v1 = await _task(session, version=1, visibility=TaskVisibility.BENCHMARK)
    v2 = await _task(session, version=2, visibility=TaskVisibility.PRIVATE)
    shown = await _trial(session, v1, days_ago=3)
    await _trial(session, v2, days_ago=1)

    stranger = (
        await client.get(
            f"/trials?task_id={v1.task_id}&all_versions=true", headers=as_user(STRANGER)
        )
    ).json()
    owner = (
        await client.get(
            f"/trials?task_id={v1.task_id}&all_versions=true", headers=as_user(RUNNER)
        )
    ).json()

    assert [row["trial_id"] for row in stranger["items"]] == [str(shown.trial_id)]
    assert stranger["total"] == 1
    assert owner["total"] == 2


async def test_a_task_the_reader_cannot_see_names_no_family(
    client, session, users
) -> None:
    """A hidden id reads nothing, even though its siblings are public."""
    public = await _task(session, version=1, visibility=TaskVisibility.BENCHMARK)
    hidden = await _task(session, version=2, visibility=TaskVisibility.PRIVATE)
    await _trial(session, public, days_ago=2)

    page = (
        await client.get(
            f"/trials?task_id={hidden.task_id}&all_versions=true",
            headers=as_user(STRANGER),
        )
    ).json()

    assert page["items"] == []
    assert page["total"] == 0


async def test_without_all_versions_one_version_is_read(client, session, users) -> None:
    """The default read stays the exact task version it was asked for."""
    v1 = await _task(session, version=1, visibility=TaskVisibility.BENCHMARK)
    v2 = await _task(session, version=2, visibility=TaskVisibility.BENCHMARK)
    await _trial(session, v1, days_ago=5)
    new = await _trial(session, v2, days_ago=1)

    page = (
        await client.get(f"/trials?task_id={v2.task_id}", headers=as_user(STRANGER))
    ).json()

    assert [row["trial_id"] for row in page["items"]] == [str(new.trial_id)]


async def test_a_fork_returned_to_the_parent_joins_its_family(
    client, session, users
) -> None:
    """A returned fork's runs read as the parent's, at the version the return
    recorded, not the parent's latest."""
    parent = await _task(session, version=1, visibility=TaskVisibility.BENCHMARK)
    await _task(session, version=2, visibility=TaskVisibility.BENCHMARK)
    fork = await _task(
        session,
        org="forks",
        name="parent-copy",
        version=7,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            parent_task_id=parent.task_id,
            fork_digest=fork.digest,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
    )
    await session.flush()
    returned = await _trial(session, fork, days_ago=1)

    page = (
        await client.get(
            f"/trials?task_id={parent.task_id}&all_versions=true",
            headers=as_user(STRANGER),
        )
    ).json()

    assert [(row["trial_id"], row["task_version"]) for row in page["items"]] == [
        (str(returned.trial_id), 1)
    ]
