"""Unit checks for the saved leaderboard selection."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.schemas import (
    BenchmarkLeaderboardSettingsWrite,
    BenchmarkLeaderboardTask,
    BenchmarkLeaderboardTaskSource,
)
from ge_api.services import leaderboard_settings as subject
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
)

selected_members = subject.selected_members
FIRST = UUID("00000000-0000-0000-0000-000000000001")
SECOND = UUID("00000000-0000-0000-0000-000000000002")
MISSING = UUID("00000000-0000-0000-0000-000000000003")
GROUP = UUID("00000000-0000-0000-0000-000000000004")
FIRST_DIGEST = "sha256:" + "a" * 64
SECOND_DIGEST = "sha256:" + "b" * 64
NEW_DIGEST = "sha256:" + "c" * 64
SOURCE_VERSION = "sha256:" + "d" * 64
OTHER_VERSION = "sha256:" + "e" * 64


def test_selection_distinguishes_all_none_and_explicit_members() -> None:
    """An empty selection stays empty while None keeps every member."""
    members = {str(FIRST): FIRST_DIGEST, str(SECOND): SECOND_DIGEST}

    assert selected_members(members, None) == members
    assert selected_members(members, []) == {}
    assert selected_members(members, [MISSING, SECOND]) == {str(SECOND): SECOND_DIGEST}
    assert members == {str(FIRST): FIRST_DIGEST, str(SECOND): SECOND_DIGEST}


def _benchmark(**changes: object) -> SimpleNamespace:
    """The saved columns consumed by settings reads and writes."""
    values = {
        "benchmark_id": UUID("00000000-0000-0000-0000-000000000009"),
        "leaderboard_source_group_id": None,
        "leaderboard_task_ids": [FIRST],
        "leaderboard_ignore_task_versions": False,
        "archived_at": None,
    }
    return SimpleNamespace(**(values | changes))


def _tasks() -> list[BenchmarkLeaderboardTask]:
    """Two visible members with different saved versions."""
    return [
        BenchmarkLeaderboardTask(
            task_id=FIRST, task_digest=FIRST_DIGEST, task_name="first"
        ),
        BenchmarkLeaderboardTask(
            task_id=SECOND, task_digest=SECOND_DIGEST, task_name="second"
        ),
    ]


def _source(tasks: list[BenchmarkLeaderboardTask]) -> BenchmarkLeaderboardTaskSource:
    """A run-group source with its saved selection version."""
    return BenchmarkLeaderboardTaskSource(
        group_id=GROUP,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        tasks=tasks,
        task_count=len(tasks),
        version=SOURCE_VERSION,
    )


def test_document_filters_removed_tasks_and_reports_an_unavailable_source() -> None:
    """A vanished source is not silently replaced with current benchmark members."""
    benchmark = _benchmark(leaderboard_task_ids=[FIRST, MISSING])
    visible = subject.settings_document(benchmark, _tasks(), [])
    assert visible.task_ids == [FIRST]
    assert visible.source_unavailable is False
    assert visible.source_group_id is None

    benchmark.leaderboard_source_group_id = GROUP
    missing = subject.settings_document(benchmark, _tasks(), [])
    assert missing.task_ids == []
    assert missing.source_unavailable is True
    assert missing.source_group_id is None
    assert missing.version != visible.version


def test_document_version_tracks_content_not_input_order() -> None:
    """A digest changes with saved content but not member enumeration order."""
    benchmark = _benchmark(leaderboard_task_ids=[FIRST, SECOND])
    tasks = _tasks()
    first = subject.settings_document(benchmark, tasks, [])
    reordered = subject.settings_document(benchmark, list(reversed(tasks)), [])
    changed = subject.settings_document(
        benchmark,
        [tasks[0], tasks[1].model_copy(update={"task_digest": NEW_DIGEST})],
        [],
    )
    assert first.version == reordered.version
    assert first.version != changed.version


@pytest.mark.asyncio
async def test_read_expands_only_the_saved_and_requested_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable saved source is not filled from another group's tasks."""
    other = UUID("00000000-0000-0000-0000-000000000005")
    untouched = UUID("00000000-0000-0000-0000-000000000006")
    benchmark = _benchmark(leaderboard_source_group_id=GROUP)
    rows = [(FIRST, FIRST_DIGEST, "first"), (SECOND, SECOND_DIGEST, "second")]
    monkeypatch.setattr(subject, "fetch_rows", AsyncMock(return_value=rows))
    monkeypatch.setattr(subject, "visible_to", Mock(return_value=sa.true()))
    listed = [
        _source([]),
        _source([]).model_copy(update={"group_id": other}),
        _source([]).model_copy(update={"group_id": untouched}),
    ]
    expanded = _source([_tasks()[1]]).model_copy(
        update={"group_id": other, "version": OTHER_VERSION}
    )
    read_sources = AsyncMock(side_effect=[listed, [], [expanded]])
    monkeypatch.setattr(subject, "task_sources", read_sources)
    session, principal = SimpleNamespace(), SimpleNamespace()

    result = await subject.read_settings(session, benchmark, principal, other)

    assert [entry.task_id for entry in result.tasks] == [FIRST, SECOND]
    assert result.source_unavailable is True
    assert result.task_ids == []
    assert result.run_groups[0].tasks == []
    assert [entry.task_id for entry in result.run_groups[1].tasks] == [SECOND]
    assert result.run_groups[1].version == OTHER_VERSION
    assert result.run_groups[2].tasks == []
    assert read_sources.await_args_list == [
        call(session, benchmark, principal),
        call(session, benchmark, principal, GROUP),
        call(session, benchmark, principal, other),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [[], [FIRST, FIRST], [MISSING]])
async def test_write_rejects_empty_duplicate_and_unknown_tasks(
    monkeypatch: pytest.MonkeyPatch, selection: list[UUID]
) -> None:
    """Only a nonempty set of unique tasks from the selected source can save."""
    benchmark = _benchmark()
    current = subject.settings_document(benchmark, _tasks(), [])
    monkeypatch.setattr(subject, "read_settings", AsyncMock(return_value=current))
    retain = AsyncMock()
    monkeypatch.setattr(subject, "retain_benchmark_snapshot", retain)
    session = SimpleNamespace(flush=AsyncMock())
    body = BenchmarkLeaderboardSettingsWrite(
        version=current.version, task_ids=selection
    )

    with pytest.raises(CustomBenchmarkInvalid, match="at least one unique task"):
        await subject.write_settings(session, benchmark, body, SimpleNamespace())
    assert benchmark.leaderboard_task_ids == [FIRST]
    retain.assert_not_awaited()
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_refuses_a_stale_settings_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale save cannot overwrite a later task or settings edit."""
    benchmark = _benchmark()
    current = subject.settings_document(benchmark, _tasks(), [])
    monkeypatch.setattr(subject, "read_settings", AsyncMock(return_value=current))
    session = SimpleNamespace(flush=AsyncMock())
    body = BenchmarkLeaderboardSettingsWrite(version=NEW_DIGEST, task_ids=[SECOND])

    with pytest.raises(CustomBenchmarkConflict, match="reload settings"):
        await subject.write_settings(session, benchmark, body, SimpleNamespace())
    assert benchmark.leaderboard_task_ids == [FIRST]
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_refuses_a_changed_source_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group whose task snapshot changed cannot be saved under an old token."""
    benchmark = _benchmark()
    current = subject.settings_document(benchmark, _tasks(), [_source(_tasks())])
    monkeypatch.setattr(subject, "read_settings", AsyncMock(return_value=current))
    monkeypatch.setattr(subject, "source_group_access", Mock(return_value=sa.true()))
    monkeypatch.setattr(
        subject, "run_group_evidence_allowed", Mock(return_value=sa.true())
    )
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=Mock(return_value=[GROUP]))),
        execute=AsyncMock(),
        flush=AsyncMock(),
    )
    body = BenchmarkLeaderboardSettingsWrite(
        version=current.version,
        task_ids=[FIRST],
        source_group_id=GROUP,
        source_version=OTHER_VERSION,
    )

    with pytest.raises(CustomBenchmarkConflict, match="run-group tasks changed"):
        await subject.write_settings(session, benchmark, body, SimpleNamespace())
    assert benchmark.leaderboard_source_group_id is None
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_refuses_a_source_group_the_benchmark_does_not_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group missing from the readable run groups cannot be chosen as the source."""
    benchmark = _benchmark()
    current = subject.settings_document(benchmark, _tasks(), [])
    monkeypatch.setattr(subject, "read_settings", AsyncMock(return_value=current))
    monkeypatch.setattr(subject, "source_group_access", Mock(return_value=sa.true()))
    monkeypatch.setattr(
        subject, "run_group_evidence_allowed", Mock(return_value=sa.true())
    )
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=Mock(return_value=[]))),
        execute=AsyncMock(),
        flush=AsyncMock(),
    )
    body = BenchmarkLeaderboardSettingsWrite(
        version=current.version,
        task_ids=[FIRST],
        source_group_id=GROUP,
        source_version=SOURCE_VERSION,
    )

    with pytest.raises(CustomBenchmarkInvalid, match="select a visible run group"):
        await subject.write_settings(session, benchmark, body, SimpleNamespace())
    assert benchmark.leaderboard_source_group_id is None
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_retains_prior_and_new_members_before_saving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both exact selections are retained with their own version-matching mode."""
    benchmark = _benchmark()
    current = subject.settings_document(benchmark, _tasks(), [])
    monkeypatch.setattr(subject, "read_settings", AsyncMock(return_value=current))
    compare = AsyncMock(
        side_effect=[{str(FIRST): FIRST_DIGEST}, {str(SECOND): '*["org","second"]'}]
    )
    retain = AsyncMock()
    monkeypatch.setattr(subject, "comparison_members", compare)
    monkeypatch.setattr(subject, "retain_benchmark_snapshot", retain)
    session = SimpleNamespace(flush=AsyncMock())
    body = BenchmarkLeaderboardSettingsWrite(
        version=current.version, task_ids=[SECOND], ignore_task_versions=True
    )

    result = await subject.write_settings(session, benchmark, body, SimpleNamespace())

    assert compare.await_args_list == [
        call(session, {str(FIRST): FIRST_DIGEST}, False),
        call(session, {str(SECOND): SECOND_DIGEST}, True),
    ]
    assert retain.await_args_list == [
        call(
            session,
            benchmark.benchmark_id,
            {str(FIRST): FIRST_DIGEST},
            source_group_id=None,
            independent_comparison=True,
        ),
        call(
            session,
            benchmark.benchmark_id,
            {str(SECOND): '*["org","second"]'},
            source_group_id=None,
            independent_comparison=True,
        ),
    ]
    assert benchmark.leaderboard_task_ids == [SECOND]
    assert benchmark.leaderboard_ignore_task_versions is True
    assert result.task_ids == [SECOND]
    assert result.version != current.version
    session.flush.assert_awaited_once()
