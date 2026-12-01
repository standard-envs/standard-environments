"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import (
    OWNER,
    _trial,
)
from leaderboard_groups_kept_support import _preview as _group_preview
from leaderboard_groups_kept_support import _settings as _group_settings
from leaderboard_groups_support import (
    comparison_document,
)
from sqlalchemy.orm import undefer

from ge_api.db.tables import AnalyzeGroupStats, LeaderboardModelSettings
from ge_api.testing import (
    as_user,
    build_setup,
    drain_score_queue,
    stored_setup,
)


def _url(benchmark):
    """The independent model-group collection of this benchmark."""
    return f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"


def _group(name="Model A", **changes):
    """An exact model tuple pooling selected versions and harness releases."""
    return {
        "group_id": str(uuid4()),
        "name": name,
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0.0", "2.0.0"], "claude-code": ["1.0.0"]},
        **changes,
    }


async def _settings(client, url, user=OWNER, **params):
    """Read one audience's setup with its current optimistic token."""
    response = await client.get(f"{url}/settings", headers=as_user(user), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _body(settings, groups):
    """Select all offered task families and the requested ordered model rows."""
    return {
        "version": settings["version"],
        "task_ids": [task["task_id"] for task in settings["tasks"]],
        "groups": groups,
    }


@contextmanager
def _locks_taken(session) -> Iterator[list[str]]:
    """Collect each advisory lock's key and where a setup row is locked, in order."""
    engine = session.bind.engine.sync_engine
    taken: list[str] = []

    def record(_connection, _cursor, statement, parameters, _context, _many):
        """Keep an advisory lock's key, or mark the setup row's FOR UPDATE."""
        if "pg_advisory_xact_lock" in statement:
            taken.append(str(parameters))
        elif "leaderboard_model_settings" in statement and "FOR UPDATE" in statement:
            taken.append("setup row")

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield taken
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def _summary(client, url, user=OWNER, **params):
    """Read one audience's saved setup without its editor choices."""
    response = await client.get(f"{url}/summary", headers=as_user(user), params=params)
    assert response.status_code == 200, response.text
    return response.json()


@contextmanager
def _evidence_reads(session) -> Iterator[list[str]]:
    """Collect each statement that reads the group evidence or loads run rows."""
    engine = session.bind.engine.sync_engine
    reads: list[str] = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        """Keep the statements naming the evidence CTE or selecting run history."""
        if "group_evidence" in statement or statement.lstrip().startswith(
            ("SELECT run_groups.", "SELECT run_group_tasks.")
        ):
            reads.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield reads
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def _default(client, url, user=OWNER):
    """Read which audience a leaderboard opens on, or None for Standard."""
    response = await client.get(f"{url}/default", headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()["audience"]


async def _page(client, benchmark, mode):
    """The benchmark's leaderboard page as Standard (`revision`), a saved run group
    (`group`) or a model setup preview (`model`) reads it."""
    if mode == "revision":
        response = await _read(client, benchmark)
        assert response.status_code == 200, response.text
        return response.json()
    if mode == "group":
        settings = await _group_settings(client, benchmark)
        group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
        return await _group_preview(client, benchmark, group)
    url = _url(benchmark)
    settings = await _settings(client, url)
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _stored(client, session, benchmark, kind):
    """The row that stores the benchmark's page: its Standard board (`standard`) or its
    model setup's stored row (`model`), freshly built and unmarked."""
    if kind == "standard":
        await drain_score_queue(session)
        return await session.scalar(
            sa.select(AnalyzeGroupStats)
            .options(undefer(AnalyzeGroupStats.page))
            .execution_options(populate_existing=True)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(AnalyzeGroupStats.is_default.desc())
        )
    url = _url(benchmark)
    settings = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    setup = await _setup_row(session, benchmark)
    await build_setup(session, setup)
    return await stored_setup(session, setup)


async def _setup_row(session, benchmark):
    """The benchmark's saved model setup."""
    return await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )


async def _drop_member(client, benchmark, kept, members):
    """Save the benchmark's member list as just *kept*, as the owner's editor does."""
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={
            "task_ids": [str(kept.task_id)],
            "expected_task_ids": [str(t.task_id) for t in members],
        },
    )
    assert response.status_code == 200, response.text


async def _retried_task(session, benchmark, tasks, *, replacement_reward):
    """One task whose first attempt failed after spending (cost 5, 1000/100 tokens) and
    whose retry (cost 2, 200/20 tokens) is the counted attempt."""
    run = await _launch(session, benchmark, tasks, tasks)
    failed, _ = await _trial(
        session, run, tasks[0], reward=None, failed=True, tokens=(1000, 0, 100), cost=5
    )
    await _trial(
        session,
        run,
        tasks[0],
        reward=replacement_reward,
        tokens=(200, 0, 20),
        cost=2,
        retry_of=failed,
        member=False,
    )
