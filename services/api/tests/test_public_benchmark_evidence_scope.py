"""Behavioral checks for C1 public benchmark evaluation scope (STA-1036..1039)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql.base import PGCompiler

from ge_api.db.tables import AnalyzeGroupStats, JobSubmission, Trial
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import (
    analyze_stats,
    canonical_task_counts,
    custom_benchmark_leaderboard,
    custom_benchmark_run_scores,
    dataset_leaderboard,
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


class _InlineJsonbCompiler(PGCompiler):
    """PostgreSQL compiler that also inlines JSONB values, which SQLAlchemy cannot."""

    def render_literal_value(self, value: Any, type_: sa.types.TypeEngine[Any]) -> str:
        """Render a JSONB value as a quoted `::jsonb` literal; defer for other types."""
        # SQLAlchemy renders a bound None as NULL before this hook is asked (checked on
        # 2.0.52 for literal(), .values() and `== None`). A callable_ bindparam does
        # reach it and gets 'null'::jsonb, wrong for a none_as_null column. The repo has
        # no `callable_=` in services, packages or cli, so no null case is built.
        if isinstance(type_, postgresql.JSONB):
            return "'" + json.dumps(value).replace("'", "''") + "'::jsonb"
        return super().render_literal_value(value, type_)


def _compile(expr: sa.ClauseElement) -> str:
    """Compile a SQLAlchemy expression with inline PostgreSQL literals."""
    return str(
        _InlineJsonbCompiler(
            postgresql.dialect(), expr, compile_kwargs={"literal_binds": True}
        )
    )


def test_compile_inlines_jsonb_values_and_escapes_quotes() -> None:
    """`_compile` writes a JSONB value as a `::jsonb` literal, doubling quotes."""
    sql = _compile(sa.select(sa.cast({"k": "it's"}, postgresql.JSONB)))

    assert """'{"k": "it''s"}'::jsonb""" in sql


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


@pytest.mark.parametrize(
    "audience", ["community", "creator", "campaign", "owner", "reader"]
)
def test_team_grant_filters_rounds_without_dropping_regrade_roots(
    audience: str,
) -> None:
    """Datasets and campaigns require proof. Private benchmarks bypass it."""
    scope = {
        "community": dataset_leaderboard.community_scope(BENCHMARK_ID),
        "creator": dataset_leaderboard.creator_scope(BENCHMARK_ID, OWNER.user_id),
        "campaign": leaderboard_groups.shared_group_scope(BENCHMARK_ID),
        "owner": leaderboard_groups.private_group_scope(
            BENCHMARK_ID, OWNER.user_id, OWNER
        ),
        "reader": leaderboard_groups.reader_group_scope(BENCHMARK_ID),
    }[audience]
    trials = sa.select(Trial.trial_id).join(
        JobSubmission, JobSubmission.job_id == Trial.job_id
    )
    assert "team_public" not in _compile(scope.restrict_lineage(trials))
    root = sa.orm.aliased(JobSubmission)
    rounds = scope.restrict_rounds(trials.join(root, root.job_id == Trial.job_id), root)
    assert rounds.whereclause is not None
    clause = _compile(rounds.whereclause)
    assert "'seats'] IS NULL" in clause and "'team_public'" in clause
    assert "trials.agent_name" in clause and "'team-harness'" in clause
    assert "'lineup_digest'" in clause and "'agent_info'" in clause
    assert "harbor_job_config ? 'start_sh'" in clause
    assert "harbor_job_config['agents'][0]" in clause
    assert "job_team_seats.job_id" in clause
    assert "source_agent_job_id" in clause and "retry_of_trial_id" in clause
    assert "@.agent_result.metadata.team.seats" in clause
    assert "@.step_results[*].agent_result.metadata.team.seats" in clause
    if audience in ("owner", "reader"):
        assert "custom_benchmarks.visibility = 'public'" in clause


def test_solo_admission_follows_regrades_past_the_first_source() -> None:
    """Follow stored source and parent-only links at each hop."""
    from ge_api.services.evaluation_config_lineage import team_job

    for table in (Trial, JobSubmission):
        sql = _compile(sa.select(table.job_id, team_job(table.job_id)))
        assert "WITH RECURSIVE" in sql
        seed, step = sql.split(" UNION ", 1)
        assert f".job_id = {table.__tablename__}.job_id" in seed
        joins, verdict = step.rsplit("WHERE", 1)
        links = joins.split("FROM scoring_jobs", 1)[1].split("WHERE", 1)[0]
        assert "scoring_jobs.retry_of_trial_id" in links
        assert "scoring_jobs.source_agent_job_id" in links
        assert "CYCLE job_id" in joins
        assert "cycled" in verdict and "job_id IS NULL" in verdict


def test_empty_lineup_and_blank_seat_names_do_not_establish_a_team() -> None:
    """SQL must respect Python's JSON truth values and Unicode whitespace."""
    from ge_api.services.reward_rules import reward_agent_name

    clause = _compile(dataset_leaderboard.public_team_score())
    empty_values: tuple[object, ...] = (None, False, 0, "", [], {})
    for empty in empty_values:
        result = {"lineup_digest": empty}
        assert reward_agent_name("codex", result, recorded_team=False) == "codex"
        assert f"CAST('{json.dumps(empty)}' AS JSONB)" in clause
    blank: dict[str, object] = {"metadata": {"team": {"seats": {"\u00a0": {}}}}}
    for retained in (
        {"agent_result": blank},
        {"step_results": [{"step_name": "build", "agent_result": blank}]},
    ):
        assert reward_agent_name("codex", retained, recorded_team=False) == "codex"
    assert clause.count("btrim(team_entry.key,") == 2
    assert "\u00a0" in clause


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
            self.calls = 0

        async def scalars(self, stmt: sa.Select) -> list[Any]:
            """Return no public task for `OLD_V1`, then `NEW_V2` as public member."""
            self.statements.append(_compile(stmt))
            self.calls += 1
            return [] if self.calls == 1 else [_task(NEW_V2, version=2)]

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


def test_snapshot_visible_requires_public_members_for_unpinned_public_snapshots() -> (
    None
):
    """Unpinned snapshots on a live public benchmark require non-empty public,
    non-unapproved member tasks; private benchmarks keep them unconstrained."""
    public_clause = custom_benchmark_leaderboard._snapshot_visible(OWNER, public=True)
    private_clause = custom_benchmark_leaderboard._snapshot_visible(OWNER, public=False)
    public_sql = _compile(public_clause)
    private_sql = _compile(private_clause)

    assert (
        "jsonb_array_length(benchmark_membership_snapshots.members) > 0" in public_sql
    )
    assert "jsonb_array_elements(benchmark_membership_snapshots.members)" in public_sql
    assert "generated_origin = 'unapproved'" in public_sql
    assert "jsonb_array_elements" not in private_sql
    # The unpinned arm must AND its provenance check with both unpinned branches,
    # rather than leaving `independent_comparison IS true` as a bare top-level OR arm.
    top_arms = [_compile(arm) for arm in public_clause.clauses]
    assert not any(
        arm.strip() == "benchmark_membership_snapshots.independent_comparison IS true"
        for arm in top_arms
    )
    unpinned_arms = [
        arm
        for arm in top_arms
        if "benchmark_membership_snapshots.independent_comparison IS true" in arm
    ]
    assert len(unpinned_arms) == 1
    assert (
        "jsonb_array_elements(benchmark_membership_snapshots.members)"
        in unpinned_arms[0]
    )
    assert "comparison_source_group_ids IS NULL" in unpinned_arms[0]


def _group_arms(principal: Principal | None) -> list[str]:
    """The private snapshot rule's arms that test a run group: a run's reference and a
    comparison's source."""
    clause = custom_benchmark_leaderboard._snapshot_visible(principal, public=False)
    arms = [_compile(arm) for arm in clause.clauses]
    return [arm for arm in arms if "run_groups.owner_only" in arm]


@pytest.mark.parametrize("reader", [STRANGER, OWNER])
def test_private_snapshot_lists_only_through_a_counted_group(
    reader: Principal,
) -> None:
    """A private benchmark's run reference or comparison source lists a snapshot only
    through a group the reader's leaderboard counts: no draft or unapproved one."""
    arms = _group_arms(reader)
    assert len(arms) == 2
    for arm in arms:
        assert "FROM run_group_task_revisions" in arm
        assert "generated_origin = 'unapproved'" in arm
        assert f"custom_benchmark_shares.user_id = '{reader.user_id}'" in arm
        assert f"organization_members.user_id = '{reader.user_id}'" in arm


def test_private_snapshot_rule_for_an_admin_stays_run_evidence() -> None:
    """An admin's evaluation access is everything, so only owner-only groups of other
    accounts stay out of the admin's revision list."""
    arms = _group_arms(ADMIN)
    assert len(arms) == 2
    for arm in arms:
        assert "run_group_task_revisions" not in arm
        assert "generated_origin" not in arm
        assert (
            "run_groups.owner_only IS false OR run_groups.submitted_by = 'admin-1'"
            in arm
        )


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
    """Startup scan finds stale live benchmarks in one set-wise query and logs count."""
    dirty_id = uuid4()
    events: list[tuple[str, UUID | None]] = []

    async def fake_queue(session: Any, benchmark_id: UUID) -> int:
        """Record queued benchmark ids."""
        assert session.info["score_defer_startup"] is True
        events.append(("queue", benchmark_id))
        return 1

    async def fake_mark(_session: object, benchmark_id: UUID) -> None:
        """Record marked benchmark ids."""
        events.append(("mark", benchmark_id))

    async def fake_drain(_sessions: object, *, retry_failed: bool) -> int:
        """Record the per-family drain between queue and mark commits."""
        assert retry_failed
        events.append(("drain", None))
        return 1

    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", fake_queue)
    monkeypatch.setattr(analyze_stats, "mark_publication_scope_boards", fake_mark)
    monkeypatch.setattr(score_projection, "_project_families", fake_drain)
    stale_batches: list[list[UUID]] = [[dirty_id], []]
    scan_sql: list[str] = []
    sessions_opened = 0

    class _Tx:
        """Record a transaction boundary without counting a second session."""

        async def __aenter__(self) -> None:
            """Enter transaction context."""
            events.append(("begin", None))

        async def __aexit__(self, *_args: object) -> None:
            """Exit transaction context."""
            return None

    class _Session:
        """Serve one set-wise scan per startup call and forbid per-benchmark scalars."""

        def __init__(self) -> None:
            """Keep transaction-local state for this session."""
            self.info: dict[str, Any] = {}

        async def __aenter__(self) -> _Session:
            """Enter async session context."""
            nonlocal sessions_opened
            sessions_opened += 1
            return self

        async def __aexit__(self, *_args: object) -> None:
            """Exit async session context."""
            assert "score_defer_startup" not in self.info
            return None

        def begin(self) -> _Tx:
            """Return transaction context manager."""
            return _Tx()

        async def scalars(self, stmt: sa.Select) -> list[UUID]:
            """Record the single set-wise stale-benchmark query and return its ids."""
            scan_sql.append(_compile(stmt))
            return stale_batches.pop(0)

        async def scalar(self, _stmt: sa.Select) -> bool:
            """Fail if the startup scan falls back to per-benchmark scalar queries."""
            raise AssertionError("unexpected per-benchmark scalar query")

    with caplog.at_level("INFO", logger="ge_api.services.score_projection.drain"):
        assert (
            await score_projection.queue_published_nonpublic_benchmarks(
                cast(Any, _Session)
            )
            == 1
        )
        assert sessions_opened == 3
        assert (
            await score_projection.queue_published_nonpublic_benchmarks(
                cast(Any, _Session)
            )
            == 0
        )
        assert sessions_opened == 4
    assert len(scan_sql) == 2
    assert "custom_benchmarks.visibility = 'public'" in scan_sql[0]
    assert "leaderboard_task_totals.root_trial_ids" in scan_sql[0]
    assert "analyze_group_stats" in scan_sql[0]
    assert "analyze_model_stats" in scan_sql[0]
    assert "stored_benchmark_rounds" in scan_sql[0]
    assert "analyze_judge_stats" in scan_sql[0]
    assert "run_group_task_revisions" in scan_sql[0]
    assert "generated_origin = 'unapproved'" in scan_sql[0]
    assert scan_sql[0].rstrip().endswith("ORDER BY stale_pub_benchmarks.benchmark_id")
    assert events == [
        ("begin", None),
        ("queue", dirty_id),
        ("drain", None),
        ("begin", None),
        ("mark", dirty_id),
    ]
    assert task_access.is_live_public(_benchmark()) is True
    messages = [record.getMessage() for record in caplog.records]
    assert "queued published non-public benchmarks benchmarks=1" in messages
    assert "queued published non-public benchmarks benchmarks=0" in messages


async def test_startup_queue_failure_clears_deferral_and_does_not_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed queue transaction clears its deferral without draining or marking."""
    session = AsyncMock()
    session.info = {}
    session.scalars.return_value = [BENCHMARK_ID]
    session.begin = lambda: session
    session.__aenter__.return_value = session
    queue = AsyncMock(side_effect=RuntimeError("queue failed"))
    drain, mark = AsyncMock(), AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    monkeypatch.setattr(score_projection, "_project_families", drain)
    monkeypatch.setattr(analyze_stats, "mark_publication_scope_boards", mark)

    with pytest.raises(RuntimeError, match="queue failed"):
        await score_projection.queue_published_nonpublic_benchmarks(
            cast(Any, lambda: session)
        )

    assert "score_defer_startup" not in session.info
    drain.assert_not_awaited()
    mark.assert_not_awaited()


async def test_benchmark_leaderboard_revision_list_uses_public_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live public `benchmark_leaderboard` filters advertised revisions publicly."""
    captured: list[str] = []
    digest = "a" * 64

    async def fake_fetch_rows(_session: object, stmt: sa.Select) -> list[Any]:
        """Record the revision-list query SQL and return no extra snapshots."""
        captured.append(_compile(stmt))
        return []

    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "leaderboard_snapshots",
        AsyncMock(return_value=(digest, {digest: {}}, {}, [], False)),
    )
    monkeypatch.setattr(custom_benchmark_leaderboard, "fetch_rows", fake_fetch_rows)
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "scores_state",
        AsyncMock(return_value=(False, False)),
    )
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "_matching_samples",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "order_page",
        AsyncMock(return_value=[]),
    )
    await custom_benchmark_leaderboard.benchmark_leaderboard(
        cast(Any, SimpleNamespace()),
        _benchmark(),
        OWNER,
        revision=None,
        limit=50,
        offset=0,
    )
    assert len(captured) == 1
    assert "owner-1" not in captured[0]
    assert "run_group_task_revisions" in captured[0]


async def test_stored_flag_scope_and_ranked_rounds_include_counted_private_slot_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live public freshness keeps counted private direct-slot trial tasks (3b)."""
    header = custom_benchmark_run_scores.HeldRounds(
        benchmark_id=BENCHMARK_ID,
        computed_at=NOW,
        generation=1,
        page_trial_ids=(TRIAL_1,),
        task_ids=(NEW_V2, OLD_V1),
    )
    monkeypatch.setattr(
        custom_benchmark_run_scores,
        "benchmark_owner",
        lambda _bm: SimpleNamespace(definitions=AsyncMock(return_value=[])),
    )

    class _StoredFlagSession:
        """Serve benchmark, visible group, public slots, and counted trial tasks."""

        def __init__(self) -> None:
            """Initialize statement capture."""
            self.statements: list[str] = []

        async def get(self, _model: object, _key: object) -> Any:
            """Return live published benchmark."""
            return _benchmark()

        async def scalar(self, _stmt: sa.Select) -> UUID:
            """Confirm `GROUP_ID` is visible."""
            return GROUP_ID

        async def scalars(self, stmt: sa.Select) -> list[UUID]:
            """Return public slot task, empty boards, and private v1 on trial query."""
            sql = _compile(stmt)
            self.statements.append(sql)
            if "analyze_group_stats" in sql:
                return []
            if "trial_outcomes" in sql:
                return [OLD_V1]
            return [NEW_V2]

    flag_session = _StoredFlagSession()
    tasks, boards = await custom_benchmark_run_scores._stored_flag_scope(
        cast(Any, flag_session), header, OWNER, GROUP_ID
    )
    assert boards == []
    assert set(tasks) == {NEW_V2, OLD_V1}

    seen_scores_tasks: list[list[UUID]] = []

    async def fake_scores_state(
        _session: object, task_ids: list[UUID]
    ) -> tuple[bool, bool]:
        """Record the task ids passed to `scores_state` in `_ranked_rounds`."""
        seen_scores_tasks.append(list(task_ids))
        return False, True

    monkeypatch.setattr(custom_benchmark_run_scores, "scores_state", fake_scores_state)

    class _RankedSession:
        """Serve slot + counted-trial task ids and empty round rows."""

        def __init__(self) -> None:
            """Initialize statement capture."""
            self.scalar_sql: list[str] = []

        async def scalars(self, stmt: sa.Select) -> list[UUID]:
            """Return public slot task on slot query and private v1 on trial query."""
            sql = _compile(stmt)
            self.scalar_sql.append(sql)
            if "trial_outcomes" in sql or "trials" in sql:
                return [OLD_V1]
            return [NEW_V2]

        async def scalar(self, _stmt: sa.Select) -> int:
            """Return zero total rounds for the empty aggregate page."""
            return 0

        async def execute(self, _stmt: sa.Select) -> SimpleNamespace:
            """Return empty aggregate rows for scores and target totals."""
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(all=lambda: []),
                all=lambda: [],
            )

    ranked_session = _RankedSession()
    rounds, _sources, _ungraded = await custom_benchmark_run_scores._ranked_rounds(
        cast(Any, ranked_session),
        _benchmark(),
        OWNER,
        limit=10,
        offset=0,
        group_id=GROUP_ID,
    )
    assert rounds.stale is True
    assert len(seen_scores_tasks) == 1
    assert set(seen_scores_tasks[0]) == {NEW_V2, OLD_V1}


async def test_compared_task_ids_filters_public_task_and_picks_newest_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_compared_task_ids` restricts aliases to `public_task()` and newest version."""
    new_v3 = uuid4()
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
        """Serve no readable `OLD_V1` and two public versions (v2 before v3)."""

        def __init__(self) -> None:
            """Initialize SQL log and call counter."""
            self.statements: list[str] = []
            self.scalar_calls = 0

        async def scalars(self, stmt: sa.Select) -> list[Any]:
            """Return empty readable set first, then public Task rows for alias."""
            self.statements.append(_compile(stmt))
            self.scalar_calls += 1
            if self.scalar_calls == 1:
                return []
            return [_task(NEW_V2, version=2), _task(new_v3, version=3)]

        async def execute(self, stmt: sa.Select) -> list[tuple[str, str, UUID]]:
            """Fallback if unpatched code calls `execute` instead of `scalars`."""
            self.statements.append(_compile(stmt))
            return [("acme", "t", NEW_V2), ("acme", "t", new_v3)]

    session = _Session()
    result = await analyze_stats._compared_task_ids(
        cast(Any, session), _benchmark(), stored, group
    )
    assert result == [new_v3]
    alias_sql = session.statements[1]
    assert "generated_origin = 'unapproved'" in alias_sql


def test_public_benchmark_needs_rebuild_checks_totals_root_trial_ids() -> None:
    """Startup scan includes `LeaderboardTaskTotals.root_trial_ids` in stored trials."""
    sql = _compile(score_projection._nonpublic_published_benchmarks())
    assert "leaderboard_task_totals.root_trial_ids" in sql


async def test_compared_task_ids_filters_legacy_and_drops_unaliased_nonpublic_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy groups filter `task_ids` via `public_task()` on live public benchmarks,
    and saved groups drop unaliased non-public ids rather than keeping them."""
    legacy = LeaderboardComparisonGroup(
        group_id=GROUP_ID, name="Legacy", task_ids=[OLD_V1, NEW_V2], legacy=True
    )
    saved = LeaderboardComparisonGroup(
        group_id=GROUP_ID, name="Saved", task_ids=[OLD_V1, NEW_V2], legacy=False
    )
    stored = [
        {
            "group_id": str(GROUP_ID),
            "task_families": {
                str(OLD_V1): ["acme", "unapproved"],
                str(NEW_V2): ["acme", "approved"],
            },
        }
    ]
    monkeypatch.setattr(analyze_stats, "_group_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        analyze_stats,
        "benchmark_member_families",
        AsyncMock(
            return_value=frozenset({("acme", "unapproved"), ("acme", "approved")})
        ),
    )

    class _Session:
        """Return only `NEW_V2` as public-readable and no public alias for `OLD_V1`."""

        def __init__(self) -> None:
            """Initialize recorded SQL statements."""
            self.statements: list[str] = []

        async def scalars(self, stmt: sa.Select) -> list[Any]:
            """Answer `public_task()` reads with `NEW_V2` only."""
            sql = _compile(stmt)
            self.statements.append(sql)
            if (
                "custom_benchmark_tasks.benchmark_id" in sql
                and "JOIN custom_benchmark_tasks" in sql
            ):
                return [_task(NEW_V2, version=2)]
            return [NEW_V2]

    legacy_session = _Session()
    assert await analyze_stats._compared_task_ids(
        cast(Any, legacy_session), _benchmark(), [], legacy
    ) == [NEW_V2]
    assert len(legacy_session.statements) == 1
    assert "generated_origin = 'unapproved'" in legacy_session.statements[0]

    saved_session = _Session()
    assert await analyze_stats._compared_task_ids(
        cast(Any, saved_session), _benchmark(), stored, saved
    ) == [NEW_V2]

    private_session = _Session()
    assert await analyze_stats._compared_task_ids(
        cast(Any, private_session), _benchmark(visibility="private"), [], legacy
    ) == [OLD_V1, NEW_V2]
    assert private_session.statements == []


async def test_listed_task_ids_filters_public_task_when_live_public() -> None:
    """`_listed_task_ids` restricts members with `public_task()` when live public."""
    captured: list[str] = []

    class _Session:
        """Capture compiled SQL for `_listed_task_ids`."""

        async def scalars(self, stmt: sa.Select) -> list[UUID]:
            """Record SQL and return one task id."""
            captured.append(_compile(stmt))
            return [NEW_V2]

    await analyze_stats._listed_task_ids(cast(Any, _Session()), _benchmark())
    await analyze_stats._listed_task_ids(
        cast(Any, _Session()), _benchmark(visibility="private")
    )
    assert "JOIN tasks" in captured[0]
    assert "generated_origin = 'unapproved'" in captured[0]
    assert "generated_origin" not in captured[1]


async def test_leaderboard_snapshots_filters_members_with_public_task_when_live_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`leaderboard_snapshots` filters `CustomBenchmarkTask` with `public_task()` on
    live published benchmarks so `current` and `task_keys` omit unapproved members."""
    captured: list[str] = []

    async def fake_fetch_rows(_session: object, stmt: sa.Select) -> list[Any]:
        """Record the first `CustomBenchmarkTask` query and return empty rows."""
        captured.append(_compile(stmt))
        return []

    monkeypatch.setattr(custom_benchmark_leaderboard, "fetch_rows", fake_fetch_rows)
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "comparison_members",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "_snapshot_evidence",
        AsyncMock(return_value=({}, {}, {})),
    )

    def _snap_bench(visibility: str = "public") -> Any:
        """Return a benchmark double carrying the legacy settings columns."""
        b = _benchmark(visibility=visibility)
        b.leaderboard_task_ids = None
        b.leaderboard_ignore_task_versions = False
        return b

    await custom_benchmark_leaderboard.leaderboard_snapshots(
        cast(Any, SimpleNamespace()), _snap_bench("public"), None, OWNER
    )
    pub_member_sql = captured[0]
    captured.clear()
    await custom_benchmark_leaderboard.leaderboard_snapshots(
        cast(Any, SimpleNamespace()), _snap_bench("private"), None, OWNER
    )
    priv_member_sql = captured[0]

    assert "JOIN tasks" in pub_member_sql
    assert "generated_origin = 'unapproved'" in pub_member_sql
    assert "generated_origin" not in priv_member_sql


async def test_set_published_defers_campaign_follow_until_after_publication_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publishing uses `project_then_mark` (`defer=True`) so campaign/comparison
    follows never run before `mark_publication_scope_boards`."""
    from ge_api.services import (
        benchmark_publishing,
        campaign_cells,
        campaign_comparison,
        canonical_task_counts,
        comparison_verdicts,
    )

    events: list[object] = []
    bench = _benchmark(visibility="private")
    bench.published_at = None
    bench.published_by = None

    async def fake_project(
        _session: object,
        owners: object = (),
        *,
        defer: bool = False,
        recounts: object = (),
    ) -> tuple[set[UUID], set[tuple[str, str]]]:
        """Record whether projection deferred campaign following."""
        events.append(("project", list(cast(Any, owners)), defer))
        return {uuid4()}, {("acme", "t")}

    async def fake_mark_scope(_session: object, benchmark_id: UUID) -> None:
        """Record publication-scope board marking."""
        events.append(("mark_scope", benchmark_id))

    async def fake_follow_jobs(
        _session: object, _projected: object, *, families: object = ()
    ) -> None:
        """Record deferred campaign follow after marks."""
        events.append(("follow_jobs", set(cast(Any, families))))

    async def fake_follow_comp(_session: object, _projected: object) -> None:
        """Record deferred comparison follow after campaigns."""
        events.append("follow_comparisons")

    async def fake_mark_camp(_session: object, **_kwargs: object) -> None:
        """Record campaign comparison mark."""
        events.append("mark_campaign_comparisons")

    monkeypatch.setattr(
        benchmark_publishing, "load_owned", AsyncMock(return_value=bench)
    )
    monkeypatch.setattr(benchmark_publishing, "require_live", lambda _b: None)
    monkeypatch.setattr(benchmark_publishing, "require_approved_members", AsyncMock())
    monkeypatch.setattr(benchmark_publishing, "publication_changed", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "lock_benchmark_writes", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", AsyncMock())
    monkeypatch.setattr(score_projection, "project_before_locks", fake_project)
    monkeypatch.setattr(analyze_stats, "mark_publication_scope_boards", fake_mark_scope)
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", fake_follow_jobs)
    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", fake_follow_comp)
    monkeypatch.setattr(
        campaign_comparison, "mark_campaign_comparisons", fake_mark_camp
    )

    session = SimpleNamespace(flush=AsyncMock())
    await benchmark_publishing.set_published(
        cast(Any, session), ADMIN, BENCHMARK_ID, published=True
    )

    assert events == [
        ("project", [BENCHMARK_ID], True),
        ("mark_scope", BENCHMARK_ID),
        ("follow_jobs", {("acme", "t")}),
        "follow_comparisons",
        "mark_campaign_comparisons",
    ]


async def test_mark_publication_scope_boards_uses_definition_and_clears_stored_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publication-scope invalidation marks setups/boards `DEFINITION` (dropping
    Zero page keys and withholding stale pages) and deletes `StoredBenchmarkRounds`."""
    from ge_api.services.analyze_parts import DEFINITION

    setup_marks: list[tuple[str, list[UUID], str]] = []
    board_marks: list[tuple[list[UUID], str]] = []
    executed_sql: list[str] = []
    rebuilds: list[tuple[object, str]] = []
    settings_id, board_id = uuid4(), uuid4()

    async def fake_mark_setups(
        _session: object, kind: str, ids: list[UUID], why: str
    ) -> None:
        """Record setup mark kind and strength."""
        setup_marks.append((kind, list(ids), why))

    async def fake_mark_boards(_session: object, ids: list[UUID], why: str) -> None:
        """Record board mark strength."""
        board_marks.append((list(ids), why))

    monkeypatch.setattr(analyze_stats, "lock_owners", AsyncMock())
    monkeypatch.setattr(analyze_stats, "mark_setups", fake_mark_setups)
    monkeypatch.setattr(analyze_stats, "mark_boards", fake_mark_boards)
    monkeypatch.setattr(
        analyze_stats,
        "request_rebuilds",
        lambda _s, targets, *, cause: rebuilds.append((targets, cause)),
    )

    class _Session:
        """Serve setup/board ids and record executed statements."""

        def __init__(self) -> None:
            """Track scalar call index."""
            self.calls = 0

        async def scalars(self, _stmt: object) -> list[UUID]:
            """Return one setup id then one board id."""
            self.calls += 1
            return [settings_id] if self.calls == 1 else [board_id]

        async def execute(self, stmt: Any) -> None:
            """Record compiled DELETE SQL."""
            executed_sql.append(_compile(stmt))

    await analyze_stats.mark_publication_scope_boards(
        cast(Any, _Session()), BENCHMARK_ID
    )

    assert setup_marks == [("benchmark", [settings_id], DEFINITION)]
    assert board_marks == [([board_id], DEFINITION)]
    assert any("DELETE FROM stored_benchmark_rounds" in sql for sql in executed_sql)
    assert rebuilds == [([("benchmark", BENCHMARK_ID)], "publication")]


async def test_unpublish_marks_definition_and_clears_stored_rounds_before_campaigns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unpublishing routes through `_follow_dropped(..., mark_boards=True)` to apply
    `DEFINITION` marks and clear `StoredBenchmarkRounds` before campaign follow."""
    from ge_api.services import (
        benchmark_publishing,
        campaign_cells,
        canonical_task_counts,
        comparison_verdicts,
        custom_benchmarks,
    )
    from ge_api.services.analyze_parts import DEFINITION

    events: list[object] = []
    bench = _benchmark(visibility="public")
    bench.published_at = None
    bench.published_by = None
    settings_id, board_id = uuid4(), uuid4()

    async def fake_project(
        _session: object, owners: object = (), *, defer: bool = False
    ) -> tuple[set[UUID], set[tuple[str, str]]]:
        """Record deferred projection before owners/marks."""
        events.append(("project", list(cast(Any, owners)), defer))
        return set(), set()

    async def fake_mark_setups(
        _session: object, _kind: str, _ids: list[UUID], why: str
    ) -> None:
        """Record setup mark strength."""
        events.append(("mark_setups", why))

    async def fake_mark_boards(_session: object, _ids: list[UUID], why: str) -> None:
        """Record board mark strength."""
        events.append(("mark_boards", why))

    async def fake_follow_jobs(*_args: object, **_kwargs: object) -> None:
        """Record campaign follow after publication marks."""
        events.append("follow_jobs")

    monkeypatch.setattr(
        benchmark_publishing, "load_owned", AsyncMock(return_value=bench)
    )
    monkeypatch.setattr(benchmark_publishing, "close_listing", AsyncMock())
    monkeypatch.setattr(benchmark_publishing, "close_benchmark_pages", AsyncMock())
    monkeypatch.setattr(benchmark_publishing, "publication_changed", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "lock_benchmark_writes", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", AsyncMock())
    monkeypatch.setattr(score_projection, "project_before_locks", fake_project)
    monkeypatch.setattr("ge_api.services.lock_order.lock_owners", AsyncMock())
    monkeypatch.setattr(analyze_stats, "lock_owners", AsyncMock())
    monkeypatch.setattr(analyze_stats, "mark_setups", fake_mark_setups)
    monkeypatch.setattr(analyze_stats, "mark_boards", fake_mark_boards)
    monkeypatch.setattr(analyze_stats, "request_rebuilds", lambda *_a, **_k: None)
    monkeypatch.setattr(
        custom_benchmarks, "_member_families", AsyncMock(return_value={})
    )
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", fake_follow_jobs)
    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", AsyncMock())

    class _Session:
        """Answer campaign, member, setup and board queries while logging DELETEs."""

        def __init__(self) -> None:
            """Initialize call counter and SQL log."""
            self.calls = 0

        async def flush(self) -> None:
            """No-op flush."""
            return None

        async def scalars(self, _stmt: object) -> list[Any]:
            """Return no live campaigns, no members, one setup, one board."""
            self.calls += 1
            if self.calls == 3:
                return [settings_id]
            if self.calls == 4:
                return [board_id]
            return []

        async def execute(self, stmt: Any) -> None:
            """Record StoredBenchmarkRounds deletion."""
            if "DELETE FROM stored_benchmark_rounds" in _compile(stmt):
                events.append("delete_stored_rounds")

    await benchmark_publishing.set_published(
        cast(Any, _Session()), ADMIN, BENCHMARK_ID, published=False
    )

    assert events == [
        ("project", [BENCHMARK_ID], True),
        ("mark_setups", DEFINITION),
        ("mark_boards", DEFINITION),
        "delete_stored_rounds",
        "follow_jobs",
    ]
