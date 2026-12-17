"""Behavioral checks for C1 public benchmark evaluation scope (STA-1036..1039)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import AnalyzeGroupStats
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import (
    analyze_stats,
    canonical_task_counts,
    custom_benchmark_leaderboard,
    custom_benchmark_run_scores,
    leaderboard_groups,
    leaderboard_model_groups,
    leaderboard_sources,
    page_keys,
    score_projection,
    task_access,
)
from ge_api.services.benchmark_access import shared_group
from ge_api.services.dataset_leaderboard import eligible_round_trials
from ge_api.services.run_visibility import OPEN_BENCHMARK_KEY, counted_trials
from ge_api.services.visibility import trial_visible_to
from ge_core.ports.identity import Principal, Role

BENCHMARK_ID = UUID("00000000-0000-0000-0000-000000001038")
GROUP_ID = UUID("00000000-0000-0000-0000-000000002038")
SOURCE_GROUP_ID = UUID("00000000-0000-0000-0000-000000002039")
OLD_V1 = UUID("00000000-0000-0000-0000-000000003001")
NEW_V2 = UUID("00000000-0000-0000-0000-000000003002")
TRIAL_1 = UUID("00000000-0000-0000-0000-000000004001")
NOW = datetime(2026, 12, 17, tzinfo=UTC)

OWNER = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin-1", role=Role.ADMIN)
SUBMITTER = Principal(user_id="submitter-1", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger-1", role=Role.CONTRIBUTOR)


def _compile(expr: sa.ClauseElement) -> str:
    """Compile a SQLAlchemy expression with inline PostgreSQL literals."""
    return str(
        expr.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _benchmark(
    *,
    visibility: str = "public",
    archived: bool = False,
    deleting: bool = False,
    source_group_id: UUID | None = None,
) -> Any:
    """Build a minimal benchmark stub matching `CustomBenchmark` columns."""
    return SimpleNamespace(
        benchmark_id=BENCHMARK_ID,
        owner_id=OWNER.user_id,
        visibility=visibility,
        archived_at=NOW if archived else None,
        deletion_started_at=NOW if deleting else None,
        leaderboard_source_group_id=source_group_id,
    )


def _task(task_id: UUID, *, version: int = 1, name: str = "t") -> Any:
    """Build a minimal task stub with family identity and version."""
    return SimpleNamespace(
        task_id=task_id, org="acme", name=name, version=version, digest="a" * 64
    )


@pytest.mark.parametrize("principal", [OWNER, ADMIN, SUBMITTER, STRANGER])
def test_live_public_visible_run_scope_uses_shared_group(principal: Principal) -> None:
    """Every principal shares `shared_group(None)` on a live published benchmark."""
    clauses = leaderboard_groups.visible_run_scope(_benchmark(), principal)
    assert len(clauses) == 2
    assert clauses[1].compare(shared_group(None))


@pytest.mark.parametrize(
    "state",
    [
        {"visibility": "private"},
        {"visibility": "public", "archived": True},
        {"visibility": "public", "deleting": True},
    ],
)
@pytest.mark.parametrize("principal", [OWNER, ADMIN])
def test_non_live_public_visible_run_scope_keeps_principal_access(
    state: dict[str, Any], principal: Principal
) -> None:
    """Private, archived, and deleting benchmarks keep owner/admin run scopes."""
    clauses = leaderboard_groups.visible_run_scope(_benchmark(**state), principal)
    assert len(clauses) == 3
    assert not any(c.compare(shared_group(None)) for c in clauses)


@pytest.mark.parametrize("principal", [OWNER, ADMIN, SUBMITTER, STRANGER])
def test_live_public_source_group_access_uses_shared_group(
    principal: Principal,
) -> None:
    """Source picker uses `shared_group(None)` for everyone when live published."""
    assert leaderboard_sources.source_group_access(_benchmark(), principal).compare(
        shared_group(None)
    )


def test_private_source_group_access_preserves_admin_bypass() -> None:
    """Private benchmarks keep the admin direct `true` branch in source picker."""
    clause = leaderboard_sources.source_group_access(
        _benchmark(visibility="private"), ADMIN
    )
    assert isinstance(clause, sa.sql.elements.True_)


def test_shared_and_private_scopes_enforce_public_lineage_and_keep_3b() -> None:
    """Public scopes guard non-direct trials and keep direct slots."""
    priv_sql = _compile(
        sa.select(
            eligible_round_trials(
                leaderboard_groups.private_group_scope(
                    BENCHMARK_ID, OWNER.user_id, OWNER
                )
            )
        )
    )
    shared_sql = _compile(
        sa.select(
            eligible_round_trials(leaderboard_groups.shared_group_scope(BENCHMARK_ID))
        )
    )
    # STA-1036..1038 + 1039-1: live public owner scope checks public & drafts.
    assert "draft_revision_runs" in priv_sql
    assert "run_group_task_revisions" in priv_sql
    assert "generated_origin = 'unapproved'" in priv_sql
    # STA-1039-2: anchor recursive shared-job lineage to non-direct candidates.
    assert "candidate_outcome" in shared_sql
    assert "candidate_job" in shared_sql
    assert "shared_source_trial" in shared_sql
    assert "candidate_outcome" in priv_sql
    assert "shared_source_trial" in priv_sql
    # STA-1039-3 (3b): `ran_in_slot` stays free of a `public_task` restriction.
    assert "run_group_tasks.task_id = tasks.task_id" not in shared_sql


def test_counted_trials_supports_public_benchmark_audience() -> None:
    """`counted_trials(None, benchmark_id=...)` matches `trial_visible_to` for None."""
    clause = counted_trials(None, benchmark_id=BENCHMARK_ID)
    assert _compile(clause) == _compile(
        trial_visible_to(None, benchmark_id=BENCHMARK_ID)
    )


def test_model_setup_families_aliases_private_v1_on_live_public() -> None:
    """Saved private `v1` UUID resolves to newest visible UUID when live public."""
    new_v3 = uuid4()
    definition = {
        "task_ids": [str(OLD_V1)],
        "task_families": {str(OLD_V1): ["acme", "t"]},
    }
    pub_owner = leaderboard_model_groups.ModelGroupOwner(
        BENCHMARK_ID, OWNER, _benchmark(), "public"
    )
    # `visible_benchmark_group_tasks` orders ascending by `Task.version`; alias must
    # match `_newest_tasks` (`new_v3`), not the first-listed older version (`NEW_V2`).
    pub_ctx = leaderboard_model_groups.ModelGroupContext(
        pub_owner,
        sa.select(1).cte(),
        [_task(NEW_V2, version=2), _task(new_v3, version=3)],
        None,
        [],
        None,
    )
    assert leaderboard_model_groups._families(pub_ctx, definition) == {
        ("acme", "t"): str(new_v3)
    }

    priv_owner = leaderboard_model_groups.ModelGroupOwner(
        BENCHMARK_ID, OWNER, _benchmark(visibility="private"), "public"
    )
    priv_ctx = leaderboard_model_groups.ModelGroupContext(
        priv_owner,
        sa.select(1).cte(),
        [_task(NEW_V2, version=2), _task(new_v3, version=3)],
        None,
        [],
        None,
    )
    assert leaderboard_model_groups._families(priv_ctx, definition) == {
        ("acme", "t"): str(OLD_V1)
    }


async def test_compared_task_ids_aliases_private_v1_on_live_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_compared_task_ids` swaps a non-public UUID for the current member UUID."""
    group = LeaderboardComparisonGroup(group_id=GROUP_ID, name="G1", task_ids=[OLD_V1])
    stored = [
        {"group_id": str(GROUP_ID), "task_families": {str(OLD_V1): ["acme", "t"]}}
    ]
    monkeypatch.setattr(analyze_stats, "_group_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        analyze_stats,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset({("acme", "t")})),
    )

    class _Session:
        """Serve public-task membership and current benchmark member rows."""

        def __init__(self) -> None:
            """Initialize statement capture."""
            self.statements: list[str] = []

        async def scalars(self, stmt: sa.Select) -> list[UUID]:
            """Return no public task for `OLD_V1`."""
            self.statements.append(_compile(stmt))
            return []

        async def execute(self, stmt: sa.Select) -> list[tuple[str, str, UUID]]:
            """Return `NEW_V2` as the current member of `acme/t`."""
            self.statements.append(_compile(stmt))
            return [("acme", "t", NEW_V2)]

    session = _Session()
    result = await analyze_stats._compared_task_ids(
        cast(Any, session), _benchmark(), stored, group
    )
    assert result == [NEW_V2]
    assert any("custom_benchmark_tasks" in sql for sql in session.statements)

    priv_result = await analyze_stats._compared_task_ids(
        cast(Any, _Session()), _benchmark(visibility="private"), stored, group
    )
    assert priv_result == [OLD_V1]


def test_page_runs_omits_excluded_legacy_source_when_flagged() -> None:
    """`_page_runs` drops `leaderboard_source_group_id` when `include_source=False`."""
    legacy = LeaderboardComparisonGroup(group_id=GROUP_ID, name="Group 1", legacy=True)
    bm = _benchmark(source_group_id=SOURCE_GROUP_ID)
    assert analyze_stats._page_runs(bm, legacy, [GROUP_ID]) == sorted(
        [GROUP_ID, SOURCE_GROUP_ID]
    )
    assert analyze_stats._page_runs(bm, legacy, [GROUP_ID], include_source=False) == [
        GROUP_ID
    ]


async def test_stored_coverage_filters_slot_ids_to_public_task_when_public() -> None:
    """Live public `_stored_coverage` keeps only public slot tasks plus trial tasks."""
    seen_slot_sql: list[str] = []

    class _Session:
        """Capture SQL for run groups, slot tasks, and trial tasks."""

        def __init__(self) -> None:
            """Initialize call counter."""
            self.calls = 0

        async def scalars(self, stmt: sa.Select) -> list[UUID]:
            """Return one group, one public slot task, and one counted trial's task."""
            sql = _compile(stmt)
            self.calls += 1
            if self.calls == 1:
                assert "shared" in sql or "run_group_task_revisions" in sql
                return [GROUP_ID]
            if self.calls == 2:
                seen_slot_sql.append(sql)
                return [NEW_V2]
            return [OLD_V1]

    (
        trials,
        runs,
        tasks,
        page_trials,
    ) = await custom_benchmark_run_scores._stored_coverage(
        cast(Any, _Session()),
        leaderboard_groups.shared_group_scope(BENCHMARK_ID),
        OWNER,
        BENCHMARK_ID,
        graded_ids=[TRIAL_1],
        ungraded_ids=[],
    )
    assert trials == [TRIAL_1]
    assert runs == [GROUP_ID]
    assert page_trials == [TRIAL_1]
    # Keeps `NEW_V2` public slot and `OLD_V1` counted trial task (3b).
    assert tasks == sorted([NEW_V2, OLD_V1])
    assert len(seen_slot_sql) == 1
    assert "custom_benchmark_tasks" in seen_slot_sql[0]
    assert "visibility = 'public'" in seen_slot_sql[0]


async def test_visible_benchmark_group_tasks_uses_public_task_when_live_public() -> (
    None
):
    """Task picker queries `public_task()` instead of `visible_to(OWNER)`."""
    captured: list[str] = []

    class _Session:
        """Capture the task picker statement."""

        async def execute(self, stmt: sa.Select) -> SimpleNamespace:
            """Return an empty result while recording compiled SQL."""
            captured.append(_compile(stmt))
            return SimpleNamespace(all=lambda: [])

    await leaderboard_groups.visible_benchmark_group_tasks(
        cast(Any, _Session()), _benchmark(), OWNER
    )
    assert len(captured) == 1
    assert "custom_benchmark_tasks" in captured[0]
    assert "owner-1" not in captured[0]


def test_snapshot_visible_excludes_owner_only_when_public() -> None:
    """Public snapshot visibility omits `owner_comparison` and `submitted_by`."""
    sql = _compile(custom_benchmark_leaderboard._snapshot_visible(OWNER, public=True))
    assert "owner-1" not in sql
    assert "run_group_task_revisions" in sql


def test_page_keys_benchmark_keys_allows_third_party_private_runs_when_public() -> None:
    """`bench:open` key bypasses `~_owner_sees()` when `public_benchmark()` holds."""
    arms = page_keys._benchmark_keys(AnalyzeGroupStats)
    open_sql = _compile(
        next(arm for arm in arms if f"'{OPEN_BENCHMARK_KEY}'" in _compile(arm))
    )
    # Allow live published rows even when another user owns a hidden run.
    assert "cardinality(users.permissions) > 0" in open_sql
    assert (
        "custom_benchmarks.visibility = 'public' AND "
        "custom_benchmarks.archived_at IS NULL AND "
        "custom_benchmarks.deletion_started_at IS NULL OR NOT (EXISTS"
    ) in open_sql


async def test_queue_published_nonpublic_benchmarks_queues_only_affected(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Startup helper queues only affected benchmarks and logs the count (0 too)."""
    clean_id = uuid4()
    dirty_id = uuid4()
    queued: list[UUID] = []
    marked: list[UUID] = []

    async def fake_queue(_session: object, benchmark_id: UUID) -> int:
        """Record queued benchmark ids."""
        queued.append(benchmark_id)
        return 1

    async def fake_mark(_session: object, benchmark_id: UUID) -> None:
        """Record marked benchmark ids."""
        marked.append(benchmark_id)

    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", fake_queue)
    monkeypatch.setattr(analyze_stats, "mark_publication_scope_boards", fake_mark)
    benchmarks = [clean_id, dirty_id]

    class _Session:
        """Return live published benchmarks where only `dirty_id` has stale rows."""

        async def __aenter__(self) -> _Session:
            """Enter async session context."""
            return self

        async def __aexit__(self, *_args: object) -> None:
            """Exit async session context."""
            return None

        def begin(self) -> _Session:
            """Enter transaction context."""
            return self

        async def scalars(self, _stmt: sa.Select) -> list[UUID]:
            """Return current list of live published benchmarks."""
            return list(benchmarks)

        async def scalar(self, stmt: sa.Select) -> bool:
            """Return True only when the query targets `dirty_id`."""
            sql = _compile(stmt)
            return str(dirty_id) in sql

    with caplog.at_level("INFO", logger="ge_api.services.score_projection.drain"):
        assert (
            await score_projection.queue_published_nonpublic_benchmarks(
                cast(Any, _Session)
            )
            == 1
        )
        benchmarks = [clean_id]
        assert (
            await score_projection.queue_published_nonpublic_benchmarks(
                cast(Any, _Session)
            )
            == 0
        )
    assert queued == [dirty_id]
    assert marked == [dirty_id]
    assert task_access.is_live_public(_benchmark()) is True
    messages = [record.getMessage() for record in caplog.records]
    assert "queued published non-public benchmarks benchmarks=1" in messages
    assert "queued published non-public benchmarks benchmarks=0" in messages
