"""Each leaderboard GET path that once scored trials live scores its owner's stored
totals (STA-156): the statement it scores reads `leaderboard_task_totals`, no trials."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import (
    custom_benchmark_leaderboard,
    dataset_groups,
    leaderboard_totals,
    stored_leaderboard,
)
from ge_api.services import leaderboard_model_groups as lmg
from ge_api.services.leaderboard_model_groups import (
    ModelGroupContext,
    ModelGroupOwner,
)
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)


class _Stop(Exception):
    """Ends a read once its scorer has the evidence it was handed."""


def _sql(evidence: sa.CTE) -> str:
    """*evidence*'s compiled SQL."""
    return str(sa.select(evidence).compile(dialect=postgresql.dialect()))


@pytest.fixture
def stored(monkeypatch) -> AsyncMock:
    """Every owner asked about holds totals rows, and no creator has a private gap."""
    owners = AsyncMock(side_effect=lambda session, wanted: set(wanted))
    monkeypatch.setattr(leaderboard_totals, "stored_owners", owners)
    monkeypatch.setattr(leaderboard_totals, "_private_gaps", AsyncMock(return_value={}))
    return owners


def _assert_folded_sql(sql: str) -> None:
    """*sql* reads the stored totals and no trial table."""
    assert "leaderboard_task_totals" in sql
    assert "trial_outcomes" not in sql and " trials" not in sql


def _assert_folded(evidence: sa.CTE | None) -> None:
    """*evidence* is a fold of the stored totals and reads no trial table."""
    assert evidence is not None
    _assert_folded_sql(_sql(evidence))


async def test_an_older_revision_scores_the_owners_folded_totals(monkeypatch, stored):
    """A retained older revision, stored nowhere, scores the owner's folded totals."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "stored_leaderboard_page",
        AsyncMock(return_value=None),
    )
    scorer = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(custom_benchmark_leaderboard, "benchmark_leaderboard", scorer)

    with pytest.raises(_Stop):
        await custom_benchmark_leaderboard.read_leaderboard(
            SimpleNamespace(), benchmark, OWNER, revision="older", limit=50, offset=0
        )

    _assert_folded(scorer.await_args.kwargs["evidence"])
    assert scorer.await_args.kwargs["revision"] == "older"


@pytest.mark.parametrize(
    ("reader", "rows", "reason"),
    [("viewer-2", True, "viewer"), (OWNER.user_id, False, "totals")],
)
async def test_a_reader_other_than_the_owner_or_a_rowless_owner_reads_live(
    monkeypatch, caplog, reader, rows, reason
):
    """A non-owner, whose scope may be narrower, and a rowless owner read live."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    owners = AsyncMock(
        side_effect=lambda session, wanted: set(wanted) if rows else set()
    )
    monkeypatch.setattr(leaderboard_totals, "stored_owners", owners)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)

    evidence = await stored_leaderboard.benchmark_read_evidence(
        SimpleNamespace(), benchmark, Principal(user_id=reader, role=Role.CONTRIBUTOR)
    )

    assert evidence is None
    assert caplog.messages == [
        f"leaderboard_live_read kind=benchmark owner={benchmark.benchmark_id}"
        f" reason={reason}"
    ]


@pytest.mark.parametrize("legacy", [True, False])
async def test_a_benchmark_group_preview_scores_the_owners_folded_totals(
    monkeypatch, stored, legacy
):
    """A legacy or Standard group preview scores the owner's folded totals."""
    from ge_api.routers import custom_benchmarks
    from ge_api.services import leaderboard_groups

    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    monkeypatch.setattr(
        custom_benchmarks, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(leaderboard_groups, "read_groups", AsyncMock())
    monkeypatch.setattr(leaderboard_groups, "validate_groups", lambda *_: None)
    scorer = AsyncMock(side_effect=_Stop)
    name = "benchmark_leaderboard" if legacy else "comparison_leaderboard"
    module = custom_benchmarks if legacy else leaderboard_groups
    monkeypatch.setattr(module, name, scorer)

    with pytest.raises(_Stop):
        await custom_benchmarks.comparison_group_operation(
            benchmark.benchmark_id,
            OWNER,
            SimpleNamespace(),
            preview=SimpleNamespace(legacy=legacy),
        )

    _assert_folded(scorer.await_args.kwargs["evidence"])


def _live() -> sa.CTE:
    """A stand-in for the live eligible-attempt CTE, read from the trial outcomes."""
    columns = ("task_id", "config_digest", "task_org", "family_name")
    table = sa.table(
        "trial_outcomes",
        *map(sa.column, columns),
        sa.column("executed_version", sa.Integer),
        sa.column("config", JSONB),
    )
    return sa.select(table).cte("live_evidence")


def _setup(owner: ModelGroupOwner) -> ModelGroupContext:
    """A setup context with one model group over one family, its stored page unread."""
    group = SimpleNamespace(
        group_id=uuid4(), model_dump=lambda mode: {"model_name": "m"}
    )
    return ModelGroupContext(owner, _live(), [], None, [group])  # type: ignore[list-item]


@pytest.mark.parametrize(
    ("kind", "creator"),
    [("benchmark", False), ("public", False), ("custom", True)],
)
@pytest.mark.parametrize("body", [None, "preview"])
async def test_a_setup_read_scores_its_owners_folded_totals(
    monkeypatch, stored, kind, creator, body
):
    """A setup page or preview the store does not answer scores the folded totals: the
    benchmark owner's, a public setup's community rows, a custom one's creator rows."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    owner = ModelGroupOwner(
        uuid4(), OWNER, benchmark if kind == "benchmark" else None, kind
    )
    context = _setup(owner)
    families = {("org", "family"): str(uuid4())}
    monkeypatch.setattr(lmg, "_families", lambda *_: families)
    monkeypatch.setattr(lmg, "_stored_model_page", AsyncMock(return_value=None))
    monkeypatch.setattr(
        lmg, "validate_model_settings", lambda *_: lmg._definition(context)
    )
    scorer = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(lmg, "score_samples", scorer)
    preview = None if body is None else SimpleNamespace(groups=context.groups)

    with pytest.raises(_Stop):
        await lmg.model_group_page(SimpleNamespace(), context, body=preview)

    sql = _sql(scorer.await_args.args[1])
    _assert_folded_sql(sql)
    assert ("creator_totals" in sql) is creator


async def test_a_setup_build_keeps_the_evidence_its_context_carries(monkeypatch):
    """A build or round gap (`use_prepared=False`) scores its context's evidence."""
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    context = _setup(ModelGroupOwner(benchmark.benchmark_id, OWNER, benchmark))
    monkeypatch.setattr(lmg, "_families", lambda *_: {("o", "f"): str(uuid4())})
    folded = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "folded_evidence", folded)
    scorer = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(lmg, "score_samples", scorer)

    with pytest.raises(_Stop):
        await lmg.model_group_page(SimpleNamespace(), context, use_prepared=False)

    assert "trial_outcomes" in _sql(scorer.await_args.args[1])
    folded.assert_not_awaited()


@pytest.mark.parametrize(("kind", "creator"), [("public", False), ("custom", True)])
async def test_a_dataset_group_page_scores_its_pools_folded_totals(
    monkeypatch, stored, kind, creator
):
    """An unstored dataset group page scores its pool's folded totals: a public group's
    community rows, a custom group's creator rows."""
    row = SimpleNamespace(kind=kind, created_by=OWNER.user_id if creator else None)
    monkeypatch.setattr(dataset_groups, "readable_group", AsyncMock(return_value=row))
    monkeypatch.setattr(
        dataset_groups, "stored_dataset_page", AsyncMock(return_value=None)
    )
    scorer = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(dataset_groups, "score_saved_group", scorer)

    with pytest.raises(_Stop):
        await dataset_groups.dataset_group_page(
            SimpleNamespace(),
            uuid4(),
            uuid4(),
            OWNER,
            partition_id=None,
            limit=50,
            offset=0,
        )

    evidence = scorer.await_args.kwargs["evidence"]
    _assert_folded(evidence)
    assert ("creator_totals" in _sql(evidence)) is creator


@pytest.mark.parametrize(("kind", "creator"), [("public", False), ("custom", True)])
async def test_a_dataset_group_preview_scores_its_pools_folded_totals(
    monkeypatch, stored, kind, creator
):
    """A dataset group preview scores the folded totals of the pool it would read."""
    monkeypatch.setattr(dataset_groups, "read_dataset_groups", AsyncMock())
    monkeypatch.setattr(dataset_groups, "_validate", lambda *_: None)
    monkeypatch.setattr(dataset_groups, "stored_definition", lambda *_: {})
    page = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(dataset_groups, "group_page", page)
    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[]))
    body = SimpleNamespace(kind=kind, group=SimpleNamespace())

    with pytest.raises(_Stop):
        await dataset_groups.preview_dataset_group(
            SimpleNamespace(), uuid4(), OWNER, body
        )

    sql = _sql(page.await_args.args[3].evidence)
    _assert_folded_sql(sql)
    assert ("creator_totals" in sql) is creator


@pytest.mark.parametrize(
    ("kind", "created_by", "creator", "pool"),
    [
        ("public", "creator-9", "viewer-2", ""),
        ("custom", "creator-9", "", "creator-9"),
        ("custom", None, "viewer-2", "viewer-2"),
    ],
)
def test_a_group_reads_its_creators_pool(kind, created_by, creator, pool):
    """A public group reads no one's pool, a saved custom group its creator's even for
    a board reading as no one, and an unsaved one its would-be creator's."""
    row = SimpleNamespace(created_by=created_by) if created_by else None
    assert dataset_groups._pool_creator(row, kind, creator) == pool


async def test_a_stored_read_that_does_not_answer_logs_no_live_read(
    monkeypatch, caplog
):
    """A read naming no group, a viewer a stored page does not serve and an unstored
    dataset group return None quietly: the caller's fold or live read logs its own."""
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    reads = dict(sort=(), offset=0, limit=50)
    monkeypatch.setattr(
        stored_leaderboard, "_flagged_row", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        stored_leaderboard, "_build_pending", AsyncMock(return_value=False)
    )

    unread = [
        await stored_leaderboard.stored_leaderboard_page(
            SimpleNamespace(),
            benchmark,
            OWNER,
            revision=None,
            group_id=None,
            partition_id=None,
            **reads,
        ),
        await stored_leaderboard.answer_from_store(
            SimpleNamespace(),
            SimpleNamespace(),
            False,
            BenchmarkLeaderboardPage,
            ("benchmark", benchmark.benchmark_id),
            (False, False),
            table=None,
            **reads,
        ),
        await stored_leaderboard.stored_dataset_page(
            SimpleNamespace(), uuid4(), uuid4(), OWNER, partition_id=None, **reads
        ),
    ]

    assert unread == [None, None, None]
    assert caplog.messages == []
