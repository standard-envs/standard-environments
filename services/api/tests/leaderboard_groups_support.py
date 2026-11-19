"""Realistic saved-comparison evidence shared by integration and browser checks."""

import string
from copy import deepcopy
from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import FINISHED, _benchmark, _digest, _trial

from ge_api.db.tables import LeaderboardGroup, Task
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_evidence_parts import restore_evidence
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.testing import drain_score_queue


async def seed_comparison_evidence(session, task_count=2):
    """Create four versions, harness variants and distinct reasoning configurations."""
    benchmark, first = await _benchmark(session, task_count)
    benchmark.name = "Saved leaderboard comparison acceptance"
    versions = {1: first}
    for version in (2, 3, 4):
        versions[version] = [
            Task(
                org=t.org,
                name=t.name,
                version=version,
                digest=_digest(f"{t.task_id}-v{version}"),
                archive_digest=_digest(f"archive-{t.task_id}-v{version}"),
                contributor_id=t.contributor_id,
                title=t.title,
            )
            for t in first
        ]
        session.add_all(versions[version])
    await session.flush()
    runs = []
    for index, (version, harness, harness_version, reasoning, reward) in enumerate(
        [
            (1, "codex", "1.0.0", "high", 0.2),
            (2, "codex", "2.0.0", "high", 0.8),
            (2, "claude-code", "1.0.0", "high", 0.6),
            (3, "codex", "2.0.0", "medium", 0.4),
            (4, "codex", "3.0.0", "high", 0.95),
        ]
    ):
        tasks = versions[version]
        group = await _launch(session, benchmark, tasks, tasks)
        runs.append(group)
        for task in tasks:
            _, trial = await _trial(
                session,
                group,
                task,
                reward=reward,
                finished_at=FINISHED + timedelta(days=index),
            )
            trial.evaluation_config = {
                **trial.evaluation_config,
                "harness": harness,
                "harness_version": harness_version,
                "reasoning_effort": reasoning,
            }
            trial.evaluation_config_digest = canonical_run_group_digest(
                {k: v for k, v in trial.evaluation_config.items() if k != "judge"}
            )
    await session.flush()
    return benchmark, versions, runs


def _model_name(index):
    """Configuration *index*'s model: model-a first, as the board tests name them."""
    return f"model-{string.ascii_lowercase[index]}" if index < 26 else f"model-{index}"


#: Tables the score projection reads whole. A test database clears their statistics
#: (#2275); seeding 14,850 runs took 354 s, against 109 s after an ANALYZE (2026-11-19).
EVIDENCE_TABLES = ("job_submissions", "trials", "jobs", "trial_rewards", "tasks")


async def seed_board_evidence(session, configurations, tasks, attempts=1):
    """Score *attempts* trials of each of *configurations* models on each of *tasks* in
    one launch and drain the queue, leaving the boards marked for a rebuild."""
    benchmark, rows = await _benchmark(session, tasks)
    group = await _launch(session, benchmark, rows, rows)
    for config in range(configurations):
        for index, task in enumerate(rows):
            for attempt in range(attempts):
                await _trial(
                    session,
                    group,
                    task,
                    model=_model_name(config),
                    reward=((config * 7 + index * 3 + attempt * 5) % 11) / 10,
                    finished_at=FINISHED + timedelta(minutes=index, seconds=attempt),
                )
    await session.flush()
    # A test database has no planner statistics (#2275); ANALYZE gives the drain the
    # row counts it plans from. It runs for every caller, in the caller's transaction,
    # and blocks only another ANALYZE or DDL on these tables, which no caller issues
    # (review finding shown invalid, 2026-11-19).
    await session.execute(sa.text("ANALYZE " + ", ".join(EVIDENCE_TABLES)))
    await drain_score_queue(session, rebuild=False)
    return benchmark, rows, group


def comparison_document(settings, **overrides):
    """A fixed allowed-value group over every visible task family."""
    return {
        "group_id": str(uuid4()),
        "name": "Group 2",
        "legacy": False,
        "task_ids": [t["task_id"] for t in settings["tasks"]],
        "run_group_ids": None,
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0.0", "2.0.0"], "claude-code": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
        **overrides,
    }


async def store_groups(session, benchmark, definitions):
    """Replace a benchmark's saved groups with *definitions*, in order, as saves do."""
    owner = benchmark_owner(benchmark)
    await session.execute(sa.delete(LeaderboardGroup).where(owner.holds()))
    session.add_all(
        owner.row(UUID(d["group_id"]), i, d) for i, d in enumerate(definitions)
    )
    await session.flush()


async def stored_groups(session, benchmark):
    """A benchmark's saved group definitions, in the editor's order."""
    return await benchmark_owner(benchmark).definitions(session)


async def page_with_evidence(session, stored):
    """Read a copy of a stored page with the evidence its references name."""
    page = deepcopy(stored.page)
    # Review (2026-11-19), shown invalid: tests never run under -O, which would strip
    # every assertion in the suite, so the restore inside this assert always runs.
    assert await restore_evidence(session, stored.board_id, page, stored.page_id)
    return page
