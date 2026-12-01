"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import sqlalchemy as sa
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import comparison_document
from run_groups_api_support import USER, _children, _versioned_codex_launch
from skill2env_support import stamp_historical_unapproved_tasks
from test_round_completion_api import (  # noqa: F401 (stored_bundle is a fixture)
    ROUND_DIGEST,
    _held_by_campaign,
    _score,
    _ungraded_trial,
    stored_bundle,
)

from ge_api.db.tables import (
    AnalyzeGroupStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    ScoreRefreshQueue,
    Task,
    TaskShare,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import round_completion
from ge_api.services.analyze_parts import DATA, mark_boards
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

#: A statement only the live group build sends, so a read that ran it was not stored.
LIVE_GROUP_BUILD = "group_filtered_evidence"
#: A table only the stored read touches, so a read without the live build used it.
STORED_PAGE_TABLE = "analyze_group_stats"

#: The digest a 0.156.1 attempt of the same model stores under; the CLI is identity.
NEWER_DIGEST = "sha256:" + "6" * 64
#: The digest the same model's medium-effort attempts store under: a second row.
MEDIUM_DIGEST = "sha256:" + "9" * 64


async def _private_source(client, session, fake_catalogs, *, count: int = 2):
    """A private benchmark over `count` accepted tasks, launched once through
    `POST /run-groups` on codex 0.155.0, whose first task scored."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=count
    )
    body = request(
        "private-round-source",
        run={
            "harness_versions": {"codex": "0.155.0"},
            "agent_options": {"reasoning_effort": "high"},
        },
    )
    benchmark = CustomBenchmark(
        owner_id=USER,
        name=f"private-round-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    tasks = []
    for ordinal, task_id in enumerate(body["selection"]["task_ids"]):
        task = await session.get(Task, UUID(task_id))
        assert task is not None
        tasks.append(task)
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()
    del body["dataset_id"]
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    created = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert created.status_code == 202, created.text
    children = await _children(session, created)
    await _score(session, children[0], harness_version="0.155.0")
    return benchmark, tasks, children, request


def _newer_version(task: Task) -> Task:
    """Version 2 of `task`'s family, with its own bundle, not yet added to a session."""
    return Task(
        org=task.org,
        name=task.name,
        version=2,
        digest="sha256:" + "7" * 64,
        archive_digest="sha256:" + "8" * 64,
        contributor_id=task.contributor_id,
        title=task.title,
        state=task.state,
        provenance=task.provenance,
        visibility=task.visibility,
    )


async def _hide_from_readers(session, task: Task, job_id: UUID) -> None:
    """Make `task` one a share reader cannot see: private, from an unapproved
    skill2env generation, as `task_access.shared_task` hides it."""
    from ge_api.db.tables.skill2env import (
        Skill2EnvGeneration,
        Skill2EnvSource,
        Skill2EnvTaskOrigin,
    )
    from ge_core.models.task import TaskVisibility

    task.visibility = TaskVisibility.PRIVATE
    source = Skill2EnvSource(owner_id=USER, manifest_digest=task.digest, snapshot={})
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job_id,
        source_id=source.source_id,
        owner_id=USER,
        idempotency_key=str(uuid4()),
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
        )
    )
    await stamp_historical_unapproved_tasks(session, task)


def _view_share(benchmark) -> CustomBenchmarkShare:
    """A view-only share of `benchmark` with the reviewer."""
    return CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id="dev-reviewer",
        can_edit=False,
        granted_by=USER,
    )


def _standard_url(benchmark, **params) -> tuple[str, dict]:
    """The private Standard completion route and its row identity."""
    return (
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/completion",
        {"configuration_id": ROUND_DIGEST, "round_number": 1, **params},
    )


async def _standard_page(client, benchmark) -> dict:
    """The benchmark's Standard leaderboard as its owner reads it."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        headers=as_user(USER),
    )
    assert response.status_code == 200, response.text
    return response.json()


# Review finding (module length) shown invalid: this repository has no module-length
# rule, and API feature suites live in one module per feature (test_jobs_api.py,
# test_credentials.py). CLAUDE.md Git rule 8 requires this note.
async def _stored_group(client, session, benchmark, **choices) -> str:
    """Save one comparison over the benchmark's tasks, `choices` replacing its fields,
    and store its board as the worker does; the group's id."""
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, harness_versions={"codex": ["0.155.0"]}, **choices
    )
    saved = await _save(client, benchmark, settings, group)
    assert saved.status_code == 200, saved.text
    await rebuild_all_marked(worker_sessions(session))
    return group["group_id"]


async def _unfinished_row(client, benchmark, group_id: str, *, ranked=False) -> dict:
    """The one unranked row of the group's stored page, or when `ranked` the second
    of its two ranked rows; the row has a round left to complete."""
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(USER),
    )
    assert page.status_code == 200, page.text
    assert page.json()["computed_at"] is not None
    rows = page.json()["items" if ranked else "incomplete"]
    assert len(rows) == (2 if ranked else 1)
    return rows[-1]


async def _launch_again(
    client, session, benchmark, request, key: str, effort: str
) -> list:
    """Launch the benchmark once more on codex 0.155.0 at `effort`; its jobs."""
    body = request(
        key,
        run={
            "harness_versions": {"codex": "0.155.0"},
            "agent_options": {"reasoning_effort": effort},
        },
    )
    del body["dataset_id"]
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    created = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert created.status_code == 202, created.text
    return await _children(session, created)


async def _begin_second_round(
    client, session, benchmark, children, request, effort="high", digest=ROUND_DIGEST
) -> None:
    """Finish the row's first round, then score one task of a second launch of it."""
    row = {"harness_version": "0.155.0", "effort": effort, "digest": digest}
    await _score(session, children[1], **row)
    [first, *_] = await _launch_again(
        client, session, benchmark, request, f"private-round-second-{effort}", effort
    )
    await _score(session, first, **row)


async def _add_medium_row(client, session, benchmark, request) -> None:
    """Take the same model at medium effort as far as the first row: round 1 done
    and one task of round 2 scored."""
    children = await _launch_again(
        client, session, benchmark, request, "private-round-medium", "medium"
    )
    await _score(
        session,
        children[0],
        harness_version="0.155.0",
        effort="medium",
        digest=MEDIUM_DIGEST,
    )
    await _begin_second_round(
        client, session, benchmark, children, request, "medium", MEDIUM_DIGEST
    )


def _lab_share(task_id: UUID, user_id: str) -> TaskShare:
    """The lab's share of its task version with `user_id`."""
    return TaskShare(task_id=task_id, user_id=user_id, granted_by="dev-lab")


async def _reversed_group(client, session, fake_catalogs):
    """A stored group saved in descending id order over four members; the benchmark, the
    saved task ids, the id of the one task that ran, and the group's id."""
    benchmark, tasks, *_ = await _private_source(
        client, session, fake_catalogs, count=1
    )
    ids = sorted(uuid4() for _ in range(3))
    for ordinal, task_id in enumerate(ids, start=1):
        task = Task(
            task_id=task_id,
            org="dev-lab",
            name=f"ordered-{ordinal}",
            version=1,
            digest=f"sha256:{ordinal}{'c' * 63}",
            archive_digest=f"sha256:{ordinal}{'d' * 63}",
            contributor_id=USER,
            title="Ordered task",
            visibility=TaskVisibility.SHARED,
        )
        session.add(task)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()
    saved = [str(i) for i in sorted([tasks[0].task_id, *ids], reverse=True)]
    group_id = await _stored_group(client, session, benchmark, task_ids=saved)
    return benchmark, saved, str(tasks[0].task_id), group_id


async def _missing_ids(client, benchmark, group_id: str) -> list[str]:
    """The task ids the round gap of the group's one unranked row lists, in order."""
    row = await _unfinished_row(client, benchmark, group_id)
    gap = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/round-gap",
        params={
            "configuration_id": row["configuration_id"],
            "round_number": 1,
            "group_id": group_id,
        },
        headers=as_user(USER),
    )
    assert gap.status_code == 200, gap.text
    return [task["task_id"] for task in gap.json()["missing_tasks"]]


async def _gap_both_ways(
    client, session, fake_catalogs, monkeypatch, *, settle=None, ranked=False
):
    """The task ids, then the gap, statements and source page of a stored and a live
    read; `settle` changes the stored row first, `ranked` reads a second ranked row."""
    benchmark, tasks, children, request = await _private_source(
        client, session, fake_catalogs
    )
    if ranked:
        await _begin_second_round(client, session, benchmark, children, request)
        await _add_medium_row(client, session, benchmark, request)
    group_id = await _stored_group(client, session, benchmark)
    row = await _unfinished_row(client, benchmark, group_id, ranked=ranked)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    seen = []
    real = round_completion._row_gap

    async def watch(session, page, *args, **kwargs):
        """Note the page the gap is built from, then build the gap."""
        seen.append(page)
        return await real(session, page, *args, **kwargs)

    monkeypatch.setattr(round_completion, "_row_gap", watch)

    async def gap():
        """The row's round gap as the completion read finds it."""
        return await round_completion.private_round_gap(
            session,
            principal,
            benchmark,
            configuration_id=row["configuration_id"],
            round_number=2 if ranked else 1,
            group_id=UUID(group_id),
            partition_id=None,
            missing_limit=20,
            missing_offset=0,
        )

    boards = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.group_id == UUID(group_id),
    )
    if settle is not None:
        await settle(session, boards)
    with statement_log(session) as stored_statements:
        from_store = await gap()
    with monkeypatch.context() as patch:
        patch.setattr(
            round_completion, "stored_leaderboard_page", AsyncMock(return_value=None)
        )
        with statement_log(session) as live_statements:
            from_live = await gap()
    stored_page, live_page = seen
    return (
        [task.task_id for task in tasks],
        (from_store, stored_statements, stored_page),
        (from_live, live_statements, live_page),
    )


def _times(page) -> list:
    """Each attempt's completion time the page's rows carry."""
    return [e.completion_seconds for r in page.scored_rows for e in r.evidence]


async def _mark_board(session, boards) -> None:
    """Mark the group's board for a rebuild, as a score change does."""
    await mark_boards(session, list(await session.scalars(boards)), DATA)


async def _drop_task_keys(session, boards) -> None:
    """Strip `task_keys` from the stored page, as a page stored before them is."""
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.board_id.in_(boards))
        .values(page=AnalyzeGroupStats.page.op("-")("task_keys"))
    )


async def _fail_score_refresh(session, boards) -> None:
    """Leave a failed score refresh for a task family of the page, as the drain does."""
    covered = await session.scalar(
        sa.select(AnalyzeGroupStats.task_ids).where(
            AnalyzeGroupStats.board_id.in_(boards)
        )
    )
    task = await session.get(Task, covered[0])
    session.add(
        ScoreRefreshQueue(
            task_org=task.org, task_name=task.name, failed_at=sa.func.now()
        )
    )
    await session.flush()


def _model_group(**changes) -> dict:
    """The round's model, admitting two codex releases over task version 1."""
    return {
        "group_id": str(uuid4()),
        "name": "Mini high",
        "model_provider": "openai",
        "model_name": "gpt-5.4-mini",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["0.155.0", "0.156.1"]},
        **changes,
    }


async def _save_model_group(client, base: str, group: dict, **params) -> None:
    """Save one model group over every offered task, as the editor does."""
    settings = await client.get(
        f"{base}/settings", params=params, headers=as_user(USER)
    )
    assert settings.status_code == 200, settings.text
    saved = await client.put(
        f"{base}/settings",
        params=params,
        json={
            "version": settings.json()["version"],
            "task_ids": [task["task_id"] for task in settings.json()["tasks"]],
            "groups": [group],
        },
        headers=as_user(USER),
    )
    assert saved.status_code == 200, saved.text


async def _model_row(client, base: str, **params) -> dict:
    """The one model group row its owner reads."""
    page = await client.get(base, params=params, headers=as_user(USER))
    assert page.status_code == 200, page.text
    [row] = page.json()["items"]
    return row
