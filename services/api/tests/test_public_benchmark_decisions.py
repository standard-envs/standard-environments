"""Public listing grouping and incremental publication decisions."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.schemas import RunConfigurationTotalRead
from ge_api.services import public_benchmarks as subject
from ge_api.services.run_totals import TaskRunTotals

TASK = UUID("00000000-0000-0000-0000-000000000001")
OTHER_TASK = UUID("00000000-0000-0000-0000-000000000002")
FIRST = UUID("00000000-0000-0000-0000-000000000011")
SECOND = UUID("00000000-0000-0000-0000-000000000012")
THIRD = UUID("00000000-0000-0000-0000-000000000013")
LISTING = UUID("00000000-0000-0000-0000-000000000020")
CONFIG = "sha256:" + "a" * 64


def _run(job_id: UUID, **changes: object) -> SimpleNamespace:
    """The run fields used to decide grouping and the best loaded trial."""
    values = {
        "job_id": job_id,
        "task_id": TASK,
        "task_version": 1,
        "evaluation_configurations": [SimpleNamespace(digest=CONFIG)],
        "evaluation_configuration_unresolved_count": 0,
        "trial_ids": [],
        "trial_rewards": {},
    }
    return SimpleNamespace(**(values | changes))


def test_runs_group_only_when_task_version_and_configuration_are_proven() -> None:
    """Unknown configurations and different versions retain distinct run rows."""
    first = _run(FIRST)
    second = _run(SECOND)
    unresolved = _run(THIRD, evaluation_configuration_unresolved_count=1)
    different_version = _run(LISTING, task_version=2)
    other_task = _run(OTHER_TASK, task_id=OTHER_TASK)
    total = RunConfigurationTotalRead(
        trial_count=2,
        graded_count=2,
        success_count=0,
        pass_at_k={"1": 0.0},
        task_id=TASK,
        configuration_digest=CONFIG,
        best_trial_id=FIRST,
        best_reward=0.7,
    )

    rows = subject._groups(
        [first, second, unresolved, different_version, other_task],
        TaskRunTotals([total], {}, False, False),
    )

    assert [[run.job_id for run in row.members] for row in rows] == [
        [FIRST, SECOND],
        [THIRD],
        [LISTING],
        [OTHER_TASK],
    ]
    assert [row.total for row in rows] == [total, None, total, None]


def test_best_uses_server_total_or_finite_loaded_reward_with_stable_ties() -> None:
    """A recorded total wins; otherwise equal scores use the smaller trial UUID."""
    first = _run(
        FIRST,
        trial_ids=[THIRD, SECOND],
        trial_rewards={THIRD: float("nan"), SECOND: 0.8},
    )
    second = _run(SECOND, trial_ids=[FIRST], trial_rewards={FIRST: 0.8})
    fallback = subject._RunGroup([first, second], None)
    assert subject._best(fallback) == (FIRST, 0.8)
    assert subject._best(subject._RunGroup([_run(FIRST)], None)) == (None, None)
    server = SimpleNamespace(best_trial_id=THIRD, best_reward=0.4)
    assert subject._best(subject._RunGroup([first, second], server)) == (THIRD, 0.4)


def test_elapsed_requires_both_times_and_never_returns_negative_duration() -> None:
    """Only a completed run with ordered timestamps has a duration."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert (
        subject._elapsed(
            SimpleNamespace(started_at=start, finished_at=start + timedelta(seconds=3))
        )
        == 3
    )
    assert subject._elapsed(SimpleNamespace(started_at=start, finished_at=start)) == 0
    assert (
        subject._elapsed(
            SimpleNamespace(started_at=start, finished_at=start - timedelta(seconds=1))
        )
        is None
    )
    assert subject._elapsed(SimpleNamespace(started_at=None, finished_at=start)) is None


def test_chunks_keep_ordinal_boundaries_when_a_member_is_removed() -> None:
    """Removing one member does not shift later stored chunks."""
    members = [
        SimpleNamespace(membership=SimpleNamespace(ordinal=n)) for n in (1, 49, 50, 103)
    ]
    chunks = subject._chunks(members)
    assert {
        key: [member.membership.ordinal for member in value]
        for key, value in chunks.items()
    } == {0: [1, 49], 1: [50], 2: [103]}
    assert subject._chunks(members[1:])[1] == [members[2]]


def test_schema_shape_drops_metadata_but_keeps_property_names() -> None:
    """A wording change does not change shape, including a field named title."""
    schema = {
        "title": "Public",
        "description": "wording",
        "properties": {
            "title": {"title": "Title", "type": "string"},
            "choice": {
                "anyOf": [{"description": "x", "type": "integer"}, {"type": "null"}]
            },
        },
    }
    assert subject._bare(schema) == {
        "properties": {
            "title": {"type": "string"},
            "choice": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        }
    }


def test_remembered_digests_keep_existing_and_explicitly_absent_parts() -> None:
    """A removed ordinary part is forgotten; an absent marker remains remembered."""
    assert subject._remembered(
        {"kept": "hash-a", "gone": "hash-b", "absent": "none:source"}, {"kept"}
    ) == {"kept": "hash-a", "absent": "none:source"}


@pytest.mark.asyncio
async def test_store_deletes_gone_parts_and_writes_only_changed_documents() -> None:
    """Unchanged documents do not produce an unnecessary replicated write."""
    task = {
        "ordinal": 1,
        "org": "acme",
        "name": "one",
        "version": 1,
        "title": "One",
        "benchmark": None,
        "domain": None,
        "capability": None,
        "graded_trials": 2,
    }
    unchanged = subject._Document("tasks:0", {"tasks": [task]})
    changed = subject._Document("tasks:1", {"tasks": [task | {"ordinal": 51}]})
    created = subject._Document("tasks:2", {"tasks": [task | {"ordinal": 101}]})
    session = SimpleNamespace(execute=AsyncMock())

    written = await subject._store(
        session,
        LISTING,
        [unchanged, changed, created],
        {"tasks:3"},
        {
            "tasks:0": (
                "b66e8e5380f905948c48d57cf52e90b21e8cc106d25b2be4fea0ea6313795799"
            ),
            "tasks:1": "a" * 64,
        },
    )

    assert written == 2
    assert session.execute.await_count == 3
    statements = [item.args[0] for item in session.execute.await_args_list]
    deleted = str(
        statements[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert str(LISTING) in deleted and "tasks:3" in deleted
    params = [
        statement.compile(dialect=postgresql.dialect()).params
        for statement in statements[1:]
    ]
    assert [(item["part"], item["value"]) for item in params] == [
        ("tasks:1", {"tasks": [task | {"ordinal": 51}]}),
        ("tasks:2", {"tasks": [task | {"ordinal": 101}]}),
    ]
