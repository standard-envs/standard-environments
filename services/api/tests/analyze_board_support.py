"""The Analyze board is calculated in the commit that scores a run, stored per group,
and read back whole; the page calculates nothing."""

import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    FINISHED,
    OWNER,
    _benchmark,
    _trial,
)
from leaderboard_groups_support import (
    comparison_document,
)
from test_custom_benchmark_leaderboard import _launch
from test_leaderboard_groups import _save, _settings
from test_sync_reads import sync_enabled  # noqa: F401  (the fixture)

from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeGroupStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    Trial,
    TrialMetricValue,
)
from ge_api.services import (
    analyze_parts,
    analyze_stats,
)
from ge_api.services.analyze_rebuild import (
    rebuild_all_marked,
)
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.testing import (
    as_user,
    build_benchmark_boards,
    drain_score_queue,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility

#: Two models over three tasks: model-a ahead on every task.
REWARDS = {"model-a": (1.0, 0.6, 0.2), "model-b": (0.4, 0.4, 0.0)}
#: Three complete run groups, the fewest that give a task correlation matrix.
THREE = {**REWARDS, "model-c": (0.9, 0.1, 0.5)}
#: Four tasks of which model-a and model-b skipped the last: one complete run group.
SAMPLED = {
    "model-a": (1.0, 0.6, 0.2, None),
    "model-b": (0.4, 0.4, 0.0, None),
    "model-c": (0.9, 0.1, 0.5, 1.0),
}


async def _scored(session, rewards=REWARDS):
    """A benchmark whose one launch ran every task once per model, scored; a `None`
    reward is a task that model never ran."""
    benchmark, tasks = await _benchmark(session, len(next(iter(rewards.values()))))
    group = await _launch(session, benchmark, tasks, tasks)
    for model, values in rewards.items():
        for index, (task, reward) in enumerate(zip(tasks, values, strict=True)):
            if reward is None:
                continue
            await _trial(
                session,
                group,
                task,
                model=model,
                reward=reward,
                cost=0.25,
                tokens=(1000, 400, 200),
                finished_at=FINISHED + timedelta(minutes=index),
            )
    return benchmark, tasks, group


async def _boards(session, benchmark):
    """The benchmark's stored board rows as they are now, by group and partition, each
    with its document assembled from its parts; a refresh keeps the row, so a copy."""
    rows = list(
        await session.scalars(
            sa.select(AnalyzeGroupStats)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(AnalyzeGroupStats.group_id, AnalyzeGroupStats.partition_id)
            .execution_options(populate_existing=True)
        )
    )
    documents = await analyze_parts.read_documents(session, [r.board_id for r in rows])
    # The stored page's deferred columns stay unloaded: reading one would load it
    # lazily, which an async session refuses.
    return [
        SimpleNamespace(
            **{
                c.key: getattr(row, c.key)
                for c in sa.inspect(row).mapper.column_attrs
                if c.key not in sa.inspect(row).unloaded
            },
            document=documents.get(row.board_id, {}),
        )
        for row in rows
    ]


async def _read(client, benchmark, group_id=LEGACY_GROUP_ID, user=OWNER):
    """The stored board as the page reads it."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze",
        params={"group_id": str(group_id)},
        headers=as_user(user),
    )


async def _listing(session, task, benchmark_id=None):
    """A second benchmark whose task list holds `task`, created with `benchmark_id`."""
    other = CustomBenchmark(
        **({} if benchmark_id is None else {"benchmark_id": benchmark_id}),
        owner_id=OWNER,
        name=f"listing-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(other)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=other.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return other


def _failing_for(benchmark):
    """`_refresh_group`, failing for `benchmark` alone as its own bad data would."""
    real = analyze_stats._refresh_group

    async def refresh(session, target, *args, **kwargs):
        """Refresh `target`, or fail when it is `benchmark`."""
        if target.benchmark_id == benchmark.benchmark_id:
            raise RuntimeError("statistics failed")
        return await real(session, target, *args, **kwargs)

    return refresh


async def _metric_rows(session, model, key):
    """One model's stored values of one metric, by trial."""
    return list(
        await session.scalars(
            sa.select(TrialMetricValue)
            .join(Trial, Trial.trial_id == TrialMetricValue.trial_id)
            .where(Trial.model_name == model, TrialMetricValue.metric_key == key)
            .order_by(Trial.finished_at)
        )
    )


async def _rebuilt(session, benchmark):
    """The legacy group's board, recalculated from the stored values as they are now."""
    await build_benchmark_boards(session, benchmark)
    [stored] = await _boards(session, benchmark)
    return stored.document


def _key(board, model):
    """The board key of the configuration that ran `model`."""
    return next(c["key"] for c in board["configurations"] if c["model"] == model)


def _copied(row, key, value):
    """A copy of *row*'s stored value under another metric key, as projection stores."""
    columns = [a.key for a in sa.inspect(TrialMetricValue).column_attrs]
    fields = {c: getattr(row, c) for c in columns}
    return TrialMetricValue(**fields | {"metric_key": key, "value": value})


async def _regraded(session):
    """A benchmark whose one run (cost 2, scored 0.5) was regraded; the regrade's own
    trial records 9999 of everything, as the leaderboard usage test's does."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    source, run = await _trial(
        session, group, tasks[0], reward=0.5, tokens=(200, 160, 20), cost=2
    )
    regrade, final = await _trial(
        session,
        group,
        tasks[0],
        reward=0.8,
        tokens=(9999, 9999, 9999),
        cost=9999,
        seconds=9999,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    regrade.retry_of_trial_id = run.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    await drain_score_queue(session)
    return benchmark, final


async def _stored_board(session, document, **fields):
    """Insert a board row with these columns and store *document* as its parts."""
    row = AnalyzeGroupStats(**fields)
    session.add(row)
    await session.flush()
    await analyze_parts.store_parts(session, row.board_id, document)


async def _parts(session, board_id):
    """A stored board's part names and their content hashes."""
    rows = await session.execute(
        sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest).where(
            AnalyzeBoardPart.board_id == board_id
        )
    )
    return dict(rows.tuples().all())


def _sorted(document):
    """*document* with its split sections' rows in one order, to compare contents."""
    return {
        **document,
        **{
            section: sorted(
                document[section], key=lambda row: json.dumps(row, sort_keys=True)
            )
            for section in analyze_parts.SPLIT
            if section in document
        },
    }


async def _unrun_member(session, benchmark, ordinal):
    """A private owner version listed at *ordinal* that no configuration ran."""
    task = Task(
        org=OWNER,
        name=f"t-{uuid4().hex[:6]}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="A member nobody ran",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=ordinal,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return task


async def _delete_version(client, task):
    """Delete a task version through its preview, as the owner's page does."""
    path = f"/tasks/{task.task_id}/delete"
    preview = await client.post(f"{path}/preview", headers=as_user(OWNER))
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        path,
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert deleted.status_code == 200, deleted.text


async def _group_naming(client, session, benchmark, task):
    """Save a comparison group over every member, *task* included; returns its id."""
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert str(task.task_id) in group["task_ids"]
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group["group_id"])).status_code == 200
    return group["group_id"]


async def _compares(client, benchmark, group_id, task):
    """Whether saved group *group_id* still compares *task*'s family, as its editor
    reports it."""
    settings = await _settings(client, benchmark)
    group = next(g for g in settings["groups"] if g["group_id"] == group_id)
    named = {t["task_id"]: t["task_name"] for t in settings["tasks"]}
    return task.name in {named.get(str(task_id)) for task_id in group["task_ids"]}


async def _next_version(session, task):
    """The next version of *task*'s family, which *task* now points to."""
    newer = Task(
        org=task.org,
        name=task.name,
        version=task.version + 1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title=task.title,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(newer)
    await session.flush()
    task.superseded_by_task_id = newer.task_id
    await session.flush()
    return newer


async def _nothing(*_args) -> analyze_stats.Computed:
    """A step a test leaves out: nothing to lock and nothing to store."""
    return analyze_stats.Computed(analyze_stats._nothing, analyze_stats._nothing)


@pytest.fixture
def starts(monkeypatch):
    """The (kind, owner) pairs the process asked to rebuild, in order."""
    from ge_api.services import analyze_rebuild

    asked: list[tuple[str, UUID]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    return asked


async def _mark_all(session, benchmark, why="data"):
    """Mark every board of the benchmark and commit, as a job end would."""
    boards = [r.board_id for r in await _boards(session, benchmark)]
    await analyze_parts.mark_boards(session, boards, why)
    await session.flush()
    return boards


def _usage_cell(config: str, task: str, key: str, mean: float) -> dict[str, object]:
    """One `CELLS` row as the board query writes it, from a single trial."""
    return {
        "config": config,
        "task": task,
        "key": key,
        "mean": mean,
        "n": 1,
        "lo": mean,
        "hi": mean,
        "sd": None,
    }
