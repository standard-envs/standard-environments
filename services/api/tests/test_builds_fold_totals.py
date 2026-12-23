"""Each run-end board build scores its owner's stored totals (STA-155): a benchmark's,
a dataset's community, or a creator's rows over the community's; reads stay live."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import LeaderboardTaskTotals
from ge_api.services import (
    analyze_stats,
    custom_benchmark_leaderboard,
    dataset_groups,
    leaderboard_groups,
    leaderboard_model_groups,
    leaderboard_model_refresh,
    leaderboard_totals,
)
from ge_api.services.leaderboard_model_groups import ModelGroupOwner
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)


class _Stop(Exception):
    """Ends a build once its builder has the evidence it was handed."""


@pytest.fixture
def folded(monkeypatch) -> AsyncMock:
    """`folded_evidence` answering each owner with a marker naming that owner."""
    mock = AsyncMock(side_effect=lambda session, owner: ("folded", owner))
    monkeypatch.setattr(leaderboard_totals, "folded_evidence", mock)
    return mock


async def test_a_benchmark_group_build_scores_the_benchmarks_totals(
    monkeypatch, folded
):
    """A saved group's build hands the benchmark owner's folded totals to its scorer."""
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        leaderboard_task_ids=None,
        leaderboard_source_group_id=None,
        leaderboard_ignore_task_versions=False,
    )
    group = SimpleNamespace(group_id=uuid4())
    defined = MagicMock(one=lambda: (None, None, False))
    session = SimpleNamespace(execute=AsyncMock(side_effect=[[], defined]))
    listed = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: listed)
    monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [group])
    scorer = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(analyze_stats, "benchmark_leaderboard", scorer)

    with pytest.raises(_Stop):
        await analyze_stats._refresh_group(session, benchmark, OWNER, group)

    assert scorer.await_args.kwargs["evidence"] == (
        "folded",
        ("benchmark", benchmark.benchmark_id, ""),
    )


async def test_a_group_build_adds_failures_only_from_the_runs_its_page_admits(
    monkeypatch, folded
):
    """Each partition's board is built with the runs its own page could count, so a run
    off the group's list or in a sibling partition adds nothing (STA-1518)."""
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id=OWNER.user_id,
        visibility="private",
        archived_at=None,
        leaderboard_task_ids=None,
        leaderboard_source_group_id=None,
        leaderboard_ignore_task_versions=False,
    )
    group = SimpleNamespace(group_id=uuid4(), name="g", legacy=False)
    defined = MagicMock(one=lambda: (None, None, False))
    session = SimpleNamespace(execute=AsyncMock(side_effect=[[], defined]))
    listed = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: listed)
    monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [group])
    monkeypatch.setattr(analyze_stats, "is_live_public", lambda _: False)
    page = SimpleNamespace(
        partition_id="p", items=[], revision=None, admitted_runs=frozenset({"run-1"})
    )
    for name, answer in (
        ("_group_pages", [page]),
        ("_compared_task_ids", []),
        ("read_saved_groups", None),
        ("_named_runs", []),
    ):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value=answer))
    build = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(analyze_stats, "_document", build)

    with pytest.raises(_Stop):
        await analyze_stats._refresh_group(session, benchmark, OWNER, group)

    assert build.await_args.args[1].admitted_runs == {"run-1"}


@pytest.mark.parametrize(("kind", "creator"), [("public", ""), ("custom", "u1")])
async def test_a_dataset_group_build_scores_its_pools_totals(
    monkeypatch, folded, kind, creator
):
    """A public group folds the community's totals, a custom one its creator's."""
    dataset_id = uuid4()
    group = SimpleNamespace(group_id=uuid4(), kind=kind, created_by="u1")
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))
    viewer = Principal(user_id="u1", role=Role.CONTRIBUTOR)
    monkeypatch.setattr(
        analyze_stats.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=viewer),
    )
    scorer = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(analyze_stats, "score_saved_group", scorer)

    with pytest.raises(_Stop):
        await analyze_stats._refresh_dataset_group(session, dataset_id, group, "r1")

    assert scorer.await_args.kwargs["evidence"] == (
        "folded",
        ("dataset", dataset_id, creator),
    )


@pytest.mark.parametrize("kind", ["benchmark", "public", "custom"])
async def test_a_setup_build_scores_its_owners_totals(monkeypatch, folded, kind):
    """A benchmark's setup folds the benchmark's totals, a dataset's public setup the
    community's and a custom one its creator's."""
    owner_id = uuid4()
    settings = SimpleNamespace(
        id=uuid4(),
        custom_benchmark_id=owner_id if kind == "benchmark" else None,
        dataset_id=None if kind == "benchmark" else owner_id,
        kind="custom" if kind == "benchmark" else kind,
        created_by="u1",
    )
    benchmark = SimpleNamespace(benchmark_id=owner_id, owner_id=OWNER.user_id)
    session = SimpleNamespace(get=AsyncMock(return_value=benchmark))
    monkeypatch.setattr(
        leaderboard_model_refresh, "read_setup_build_snapshot", AsyncMock()
    )
    monkeypatch.setattr(
        leaderboard_model_groups.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=OWNER),
    )
    monkeypatch.setattr(
        leaderboard_model_groups, "load_owned", AsyncMock(return_value=benchmark)
    )
    context = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(leaderboard_model_groups, "model_group_context", context)

    with pytest.raises(_Stop):
        await leaderboard_model_groups.build_model_group_settings(session, settings)

    expected = {
        "benchmark": ("benchmark", owner_id, ""),
        "public": ("dataset", owner_id, ""),
        "custom": ("dataset", owner_id, "u1"),
    }[kind]
    assert context.await_args.args[2] == ("folded", expected)


def _sql(evidence: sa.CTE, *, inline: bool = True) -> str:
    """*evidence*'s compiled SQL, its values inlined unless *inline* is false."""
    return str(
        sa.select(evidence).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": inline}
        )
    )


@pytest.mark.parametrize(
    "owner", [("benchmark", uuid4(), ""), ("dataset", uuid4(), "u1")]
)
async def test_an_unstored_owner_scope_reads_live(monkeypatch, owner):
    """A benchmark or a dataset community with no totals row folds nothing, so the build
    reads live; a creator over an unstored community never folds their rows alone."""
    asked = AsyncMock(return_value=set())
    monkeypatch.setattr(leaderboard_totals, "stored_owners", asked)

    assert await leaderboard_totals.folded_evidence(SimpleNamespace(), owner) is None
    assert asked.await_args.args[1] == [(owner[0], owner[1], "")]


async def test_a_creator_folds_their_rows_else_the_communitys(monkeypatch):
    """A creator's pool is their row for each family they hold one for, and the
    community's row for every other family, never a missing row read as zero."""
    dataset_id = uuid4()
    owner = ("dataset", dataset_id, "u1")
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("dataset", dataset_id, "")}),
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_creators",
        AsyncMock(return_value={owner}),
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "private_families",
        AsyncMock(side_effect=AssertionError("scanned trials")),
    )

    evidence = await leaderboard_totals.folded_evidence(SimpleNamespace(), owner)

    assert evidence is not None
    sql = " ".join(_sql(evidence).split())
    community = "leaderboard_task_totals.creator = ''"
    assert community in sql and "leaderboard_task_totals.creator = 'u1'" in sql
    assert (
        "NOT (EXISTS (SELECT creator_totals.task_key FROM leaderboard_task_totals AS"
        " creator_totals WHERE creator_totals.owner_kind = 'dataset' AND"
        f" creator_totals.owner_id = '{dataset_id}' AND creator_totals.creator = 'u1'"
        " AND creator_totals.task_key = leaderboard_task_totals.task_key))" in sql
    )
    assert "UNION ALL" in sql


async def test_a_creator_fold_reads_one_state_row_instead_of_scanning_trials(
    monkeypatch,
):
    """A creator fold reads one PK row in `leaderboard_totals_creators` (requiring no
    queued drain for that dataset) and never scans `trial_outcomes` or `trials`."""
    owner = ("dataset", uuid4(), "u1")
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("dataset", owner[1], "")}),
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "private_families",
        AsyncMock(side_effect=AssertionError("scanned trials")),
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=[]))

    assert await leaderboard_totals.folded_evidence(session, owner) is None

    statement = session.execute.await_args.args[0]
    sql = " ".join(
        str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    assert "FROM leaderboard_totals_creators" in sql
    assert f"leaderboard_totals_creators.dataset_id = '{owner[1]}'" in sql
    assert "leaderboard_totals_creators.creator = 'u1'" in sql
    assert "leaderboard_totals_creators.writer_version >=" in sql
    assert "AND NOT ((EXISTS (" in sql
    assert ") OR (EXISTS (" in sql
    assert (
        "canonical_dataset_tasks.dataset_id = leaderboard_totals_creators.dataset_id"
        in sql
    )
    assert (
        "JOIN task_run_returns ON task_run_returns.fork_task_id"
        " = queued_fork_task.task_id" in sql
    )
    assert "failed_at" not in sql
    assert "trial_outcomes" not in sql and "FROM trials" not in sql


async def test_a_creator_whose_private_families_are_unstored_reads_live(monkeypatch):
    """A creator saved after a pass's totals step, whose step failed, or whose dataset
    has a queued drain between drains has no fresh state row and reads live."""
    owner = ("dataset", uuid4(), "u1")
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("dataset", owner[1], "")}),
    )
    checked = AsyncMock(return_value=set())
    monkeypatch.setattr(leaderboard_totals, "stored_creators", checked)

    assert await leaderboard_totals.folded_evidence(SimpleNamespace(), owner) is None
    assert checked.await_args.args[1] == [owner]
    assert checked.await_args.kwargs == {"require_drained": True}


async def test_a_benchmark_folds_only_its_own_scope(monkeypatch):
    """A benchmark owner folds its own rows, which have no creator."""
    owner = ("benchmark", uuid4(), "")
    monkeypatch.setattr(
        leaderboard_totals, "stored_owners", AsyncMock(return_value={owner})
    )

    evidence = await leaderboard_totals.folded_evidence(SimpleNamespace(), owner)

    assert evidence is not None
    sql = " ".join(_sql(evidence).split())
    assert f"leaderboard_task_totals.owner_id = '{owner[1]}'" in sql
    assert "leaderboard_task_totals.creator = ''" in sql and "UNION" not in sql


#: The fold's columns a legacy group hands the scorer under their own names.
SCORED = (
    "round_pool",
    "config_digest",
    "config",
    "reward",
    "solved",
    "trial_id",
    "root_trial_id",
    "order_started_at",
    "root_agent_job_id",
    "root_finished_at",
    "task_id",
    "ran_task_id",
    "task_org",
    "family_name",
    "task_digest",
    "task_name",
    "job_id",
    "judge",
    "sample_rank",
)


def _fold() -> sa.CTE:
    """A fold of the totals table, as a build hands it over."""
    return leaderboard_totals.stored_evidence(LeaderboardTaskTotals.__table__)


async def test_a_legacy_group_matches_the_evidence_it_is_handed():
    """A legacy group's samples come from the folded rows alone: no eligible-trial,
    outcome or trial-table read."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    task = str(uuid4())
    samples = await custom_benchmark_leaderboard._matching_samples(
        SimpleNamespace(),
        benchmark,
        OWNER,
        {task: "sha-1", str(uuid4()): '*["org", "name"]'},
        {str(uuid4()): "Run 1"},
        _fold(),
    )

    assert samples is not None
    sql = _sql(samples, inline=False)
    assert "FROM stored_evidence" in sql
    assert "trial_outcomes" not in sql and " trials" not in sql
    assert "stored_evidence.ran_task_id = CAST(anon_1.key AS UUID)" in sql


async def test_a_legacy_group_scores_each_folded_field_it_matches():
    """An exact member matches the attempt's ran task and digest, a family member its
    ran task's family, both in the chosen pools, and each scored field is the fold's."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    pool = str(uuid4())
    samples = await custom_benchmark_leaderboard._matching_samples(
        SimpleNamespace(),
        benchmark,
        OWNER,
        {str(uuid4()): "sha-1", str(uuid4()): '*["org", "name"]'},
        {pool: "Run 1"},
        _fold(),
    )

    assert samples is not None
    compiled = sa.select(samples).compile(dialect=postgresql.dialect())
    fold, matched = str(compiled).split("leaderboard_samples AS")
    for column in ("round_pool", "config_digest", "config"):
        assert f"leaderboard_task_totals.{column} AS {column}," in fold
    exact, family = matched.split(" UNION ALL ")
    assert (
        "ON stored_evidence.ran_task_id = CAST(anon_1.key AS UUID) AND"
        " stored_evidence.task_digest = anon_1.value" in exact
    )
    assert (
        "JOIN tasks AS tasks_1 ON tasks_1.task_id = stored_evidence.ran_task_id"
        in family
    )
    org = re.search(r"tasks_1\.org = \(anon_2\.value ->> %\((\w+)\)s\)", family)
    name = re.search(r"tasks_1\.name = \(anon_2\.value ->> %\((\w+)\)s\)", family)
    assert org and name
    assert (compiled.params[org[1]], compiled.params[name[1]]) == (0, 1)
    assert compiled.params["round_pool_1"] == [pool]
    for branch in (exact, family):
        assert (
            "WHERE stored_evidence.round_pool IN (__[POSTCOMPILE_round_pool_1])"
            in branch
        )
        for column in SCORED:
            assert f"stored_evidence.{column} AS {column}," in branch
        assert "stored_evidence.config_digest AS config_key" in branch
        assert "stored_evidence.task_id AS executed_task_id" in branch


async def test_a_legacy_group_reports_no_version_from_folded_rows():
    """The private scope numbers every version as one, so a legacy row's evidence names
    none, as live; the fold's executed version would name the version run."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    samples = await custom_benchmark_leaderboard._matching_samples(
        SimpleNamespace(),
        benchmark,
        OWNER,
        {str(uuid4()): "sha-1"},
        {str(uuid4()): "Run 1"},
        _fold(),
    )

    assert samples is not None
    assert "executed_version" not in samples.c
    assert {"task_digest", "task_name", "job_id"} <= set(samples.c.keys())


async def test_a_legacy_group_reads_live_without_evidence():
    """With no evidence handed over, a legacy group reads the stored eligible trials."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    samples = await custom_benchmark_leaderboard._matching_samples(
        SimpleNamespace(),
        benchmark,
        OWNER,
        {str(uuid4()): "sha-1"},
        {str(uuid4()): "Run 1"},
    )

    assert samples is not None
    assert "trial_outcomes" in _sql(samples, inline=False)


async def test_a_legacy_board_hands_its_evidence_to_the_matcher(monkeypatch):
    """`benchmark_leaderboard`'s legacy path passes its evidence to `_matching_samples`,
    else None, so a run-end legacy board scores the fold."""
    pools, given = MagicMock(name="pools"), MagicMock(name="given")
    snapshots = ("d", {"d": {str(uuid4()): "v1"}}, pools, [], False)
    module = custom_benchmark_leaderboard
    monkeypatch.setattr(
        module, "leaderboard_snapshots", AsyncMock(return_value=snapshots)
    )
    monkeypatch.setattr(module, "fetch_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(module, "scores_state", AsyncMock(return_value=(set(), set())))
    matched = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(module, "_matching_samples", matched)

    for evidence in (given, None):
        with pytest.raises(_Stop):
            await module.benchmark_leaderboard(
                SimpleNamespace(),
                SimpleNamespace(
                    benchmark_id=uuid4(),
                    visibility="private",
                    archived_at=None,
                    deletion_started_at=None,
                ),
                OWNER,
                revision=None,
                limit=10,
                offset=0,
                evidence=evidence,
            )
        assert matched.await_args.args[4:] == (pools, evidence)


async def test_a_comparison_group_scores_the_evidence_it_is_handed(monkeypatch):
    """A saved comparison group scores the handed evidence instead of the live read."""
    live, given = MagicMock(name="live"), MagicMock(name="given")
    monkeypatch.setattr(
        leaderboard_groups,
        "benchmark_group_evidence",
        AsyncMock(return_value=(live, [], [])),
    )
    for name in ("visible_benchmark_group_tasks", "benchmark_member_families"):
        monkeypatch.setattr(leaderboard_groups, name, AsyncMock(return_value=[]))
    listed = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(leaderboard_groups, "benchmark_owner", lambda _: listed)
    page = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(leaderboard_groups, "group_page", page)
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
    )

    for evidence, expected in ((given, given), (None, live)):
        with pytest.raises(_Stop):
            await leaderboard_groups.comparison_leaderboard(
                SimpleNamespace(),
                benchmark,
                OWNER,
                MagicMock(),
                None,
                10,
                0,
                evidence=evidence,
            )
        assert page.await_args.args[3].evidence is expected


async def test_a_dataset_group_scores_the_evidence_it_is_handed(monkeypatch):
    """A dataset group scores the handed evidence instead of its scope's live read."""
    given = MagicMock(name="given")
    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[]))
    page = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(dataset_groups, "group_page", page)
    scope = dataset_groups.community_scope(uuid4())

    for evidence in (given, None):
        with pytest.raises(_Stop):
            await dataset_groups._score(
                SimpleNamespace(),
                uuid4(),
                None,
                MagicMock(),
                {},
                scope,
                None,
                10,
                0,
                (),
                evidence,
            )
        handed = page.await_args.args[3].evidence
        assert handed is given if evidence else handed.name == "group_evidence"


async def test_a_setup_context_carries_the_evidence_it_is_handed(monkeypatch):
    """A setup's context carries the handed evidence and builds no live read."""
    given = MagicMock(name="given")
    for name in ("visible_benchmark_group_tasks", "benchmark_member_families"):
        monkeypatch.setattr(leaderboard_model_groups, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(
        leaderboard_model_groups,
        "benchmark_evidence",
        MagicMock(side_effect=AssertionError("read live")),
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=MagicMock(all=lambda: [])))
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
    )
    owner = ModelGroupOwner(benchmark.benchmark_id, OWNER, benchmark)

    context = await leaderboard_model_groups.model_group_context(session, owner, given)

    assert context.evidence is given
