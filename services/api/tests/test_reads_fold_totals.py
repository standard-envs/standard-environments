"""Foldable leaderboard GET paths score owners' stored totals (STA-156), not trials."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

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
    """Every owner asked about holds totals rows, every creator has a fresh state row
    and saved group, and the reader reads every folded trial."""
    owners = AsyncMock(side_effect=lambda session, wanted: set(wanted))
    monkeypatch.setattr(leaderboard_totals, "stored_owners", owners)
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_creators",
        AsyncMock(side_effect=lambda session, wanted, **_: set(wanted)),
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "private_families",
        AsyncMock(side_effect=AssertionError("scanned trials")),
    )
    for name in ("_keeps_creator_rows", "_reads_folded_trials"):
        monkeypatch.setattr(stored_leaderboard, name, AsyncMock(return_value=True))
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


VIEWER = Principal(user_id="viewer-2", role=Role.CONTRIBUTOR)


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
    dataset group log no live read: the caller's fold or live read logs its own."""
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
    assert caplog.messages == [
        f"leaderboard_store_read kind=benchmark owner={benchmark.benchmark_id} "
        "answer=viewer"
    ]


@pytest.mark.parametrize("listed", [True, False])
async def test_a_creator_with_no_saved_group_or_setup_reads_live(
    monkeypatch, caplog, listed
):
    """A creator keeps current rows only while a saved custom group or setup lists them,
    so a preview by one with none, whose old rows no drain rewrites, reads live."""
    dataset_id = uuid4()
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(side_effect=lambda session, wanted: set(wanted)),
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_creators",
        AsyncMock(side_effect=lambda session, wanted, **_: set(wanted)),
    )
    creators = [("dataset", dataset_id, "")]
    if listed:
        creators.append(("dataset", dataset_id, "creator-9"))
    monkeypatch.setattr(
        leaderboard_totals, "with_creators", AsyncMock(return_value=creators)
    )
    monkeypatch.setattr(
        stored_leaderboard, "_reads_folded_trials", AsyncMock(return_value=True)
    )
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)

    evidence = await stored_leaderboard.dataset_read_evidence(
        SimpleNamespace(), dataset_id, "creator-9", OWNER
    )

    if listed:
        _assert_folded(evidence)
        assert caplog.messages == []
    else:
        assert evidence is None
        assert caplog.messages == [
            f"leaderboard_live_read kind=dataset owner={dataset_id} reason=totals"
        ]


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("kind", ["benchmark", "dataset"])
async def test_a_reader_hidden_from_a_folded_trial_reads_live(
    monkeypatch, caplog, kind, readable
):
    """A fold holds its last drain's trials, as a stored page does, so a reader refused
    one of them (made private since) reads live, as the stored page refuses them."""
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(side_effect=lambda session, wanted: set(wanted)),
    )
    trials = [uuid4(), uuid4()]
    session = SimpleNamespace(scalars=AsyncMock(return_value=iter(trials)))
    check = AsyncMock(return_value=readable)
    monkeypatch.setattr(stored_leaderboard, "trial_set_readable", check)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    owner_id = uuid4()

    if kind == "benchmark":
        benchmark = SimpleNamespace(benchmark_id=owner_id, owner_id=OWNER.user_id)
        evidence = await stored_leaderboard.benchmark_read_evidence(
            session, benchmark, OWNER
        )
    else:
        evidence = await stored_leaderboard.dataset_read_evidence(
            session, owner_id, "", OWNER
        )

    check.assert_awaited_once_with(session, OWNER, frozenset(trials))
    asked = str(
        session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    )
    assert "leaderboard_task_totals" in asked and "trial_id" in asked
    if readable:
        _assert_folded(evidence)
        assert caplog.messages == []
    else:
        assert evidence is None
        assert caplog.messages == [
            f"leaderboard_live_read kind={kind} owner={owner_id} reason=viewer"
        ]


async def test_a_setup_read_with_no_reader_reads_live(monkeypatch, caplog, stored):
    """A dataset setup read naming no reader, whom no fold's trials can be checked
    against, reads live, as its stored page answers no such reader."""
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    dataset_id = uuid4()

    evidence = await stored_leaderboard.dataset_read_evidence(
        SimpleNamespace(), dataset_id, "", None
    )

    assert evidence is None
    assert caplog.messages == [
        f"leaderboard_live_read kind=dataset owner={dataset_id} reason=viewer"
    ]


def _gap(monkeypatch, model, stored_page, reader=OWNER, dataset=True):
    """A round-gap read over a mocked store and scorer: its caller, the scorer and the
    owner as logged. The evidence providers are real, over the `stored` fixture."""
    from ge_api.services import round_completion

    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=iter([uuid4()])),
        scalar=AsyncMock(return_value=False),
    )
    scorer = AsyncMock(return_value=object())
    own = reader is OWNER
    context = _setup(
        ModelGroupOwner(uuid4(), OWNER, None, "public")
        if own and dataset
        else ModelGroupOwner(benchmark.benchmark_id, reader, benchmark)
    )
    families = {("org", "family"): str(uuid4())}
    for name, value in (
        ("setup_families", lambda _: families),
        ("_stored_model_page", AsyncMock(return_value=stored_page)),
        ("stored_leaderboard_page", AsyncMock(return_value=stored_page)),
        ("model_group_page", scorer),
        ("benchmark_leaderboard", scorer),
    ):
        monkeypatch.setattr(round_completion, name, value)

    async def read(**live):
        """Read the gap's page, a campaign conversion passing `live=True`."""
        if model:
            return await round_completion._model_gap_page(session, context, **live)
        return await round_completion._gap_page(
            session, reader, benchmark, None, None, **live
        )

    owner = (
        f"kind=dataset owner={context.owner.owner_id}"
        if model and own and dataset
        else f"kind=benchmark owner={benchmark.benchmark_id}"
    )
    return SimpleNamespace(read=read, scorer=scorer, owner=owner, session=session)


def _scored(gap, model):
    """The evidence the gap's scorer was handed."""
    call = gap.scorer.await_args
    return call.args[1].evidence if model else call.kwargs["evidence"]


def _folded(gap, model) -> bool:
    """Whether the gap's scorer was handed evidence read from the stored totals."""
    evidence = _scored(gap, model)
    return evidence is not None and "leaderboard_task_totals" in _sql(evidence)


def _page(**flags):
    """A stored page that does not answer the gap: Building, updating or stale."""
    state = {"building": False, "scores_updating": False, "scores_stale": False}
    return SimpleNamespace(items=[], task_keys=[], **(state | flags))


@pytest.mark.parametrize("model", [False, True])
@pytest.mark.parametrize("page", [None, _page(building=True)])
async def test_a_round_gap_the_store_does_not_answer_scores_the_fold(
    monkeypatch, caplog, stored, model, page
):
    """An unbuilt, definition-marked or refused board with nothing queued or failed on
    its tasks scores the fold, and no live read is logged."""
    from ge_api.services import round_completion

    gap = _gap(monkeypatch, model, page)
    state = AsyncMock(return_value=(False, False))
    monkeypatch.setattr(round_completion, "scores_state", state, raising=False)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)

    assert await gap.read() is gap.scorer.return_value

    _assert_folded(_scored(gap, model))
    (gap.session.scalar if model else state).assert_awaited_once()
    assert caplog.messages == []


async def test_a_standard_round_gap_asks_about_every_slot_a_run_launched(
    monkeypatch, stored
):
    """A saved group still scores a task the benchmark dropped, so a queued score on any
    slot one of its runs launched keeps the gap live."""
    from ge_api.services import round_completion

    gap = _gap(monkeypatch, False, None)
    slot = uuid4()
    gap.session.scalars = AsyncMock(return_value=iter([slot]))
    state = AsyncMock(side_effect=lambda session, ids: (slot in ids, False))
    monkeypatch.setattr(round_completion, "scores_state", state)

    await gap.read()

    assert state.await_args.args[1] == [slot]
    assert not _folded(gap, False)
    asked = gap.session.scalars.await_args.args[0]
    sql = " ".join(str(asked.compile(dialect=postgresql.dialect())).split())
    assert "FROM run_group_tasks JOIN run_groups" in sql
    assert "run_groups.custom_benchmark_id = " in sql
    assert "custom_benchmark_tasks" not in sql


@pytest.mark.parametrize("queued", [True, False])
async def test_a_dataset_round_gap_asks_its_queue_forks_included(
    monkeypatch, stored, queued
):
    """A returned fork's score queues under the fork's own family, which no setup task
    names, so a dataset gap asks about every member family and returned fork."""
    from ge_api.services import round_completion

    gap = _gap(monkeypatch, True, None)
    monkeypatch.setattr(
        round_completion, "scores_state", AsyncMock(return_value=(False, False))
    )
    gap.session.scalar = AsyncMock(return_value=queued)

    await gap.read()

    asked = gap.session.scalar.await_args.args[0]
    sql = " ".join(str(asked.compile(dialect=postgresql.dialect())).split())
    assert "JOIN task_run_returns" in sql and "score_refresh_queue" in sql
    assert _folded(gap, True) is not queued


@pytest.mark.parametrize("flags", [(True, False), (False, True), (False, False)])
async def test_a_benchmark_setups_gap_asks_about_its_setup_tasks(
    monkeypatch, stored, flags
):
    """A benchmark owner's model gap folds only while its setup's tasks have no queued
    or failed score."""
    from ge_api.services import round_completion

    gap = _gap(monkeypatch, True, None, dataset=False)
    task_id = uuid4()
    families = {("org", "family"): str(task_id)}
    monkeypatch.setattr(round_completion, "setup_families", lambda _: families)
    state = AsyncMock(return_value=flags)
    monkeypatch.setattr(round_completion, "scores_state", state)

    await gap.read()

    assert state.await_args.args[1] == [task_id]
    assert _folded(gap, True) is (flags == (False, False))


@pytest.mark.parametrize("model", [False, True])
async def test_a_gap_read_passes_live_to_its_page_read(monkeypatch, model):
    """`live=True` reaches the page helper, so a conversion cannot score the fold."""
    from ge_api.services import round_completion

    asked = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(
        round_completion, "_model_gap_page" if model else "_gap_page", asked
    )
    group = SimpleNamespace(group_id=uuid4())
    monkeypatch.setattr(
        round_completion,
        "model_group_context",
        AsyncMock(return_value=SimpleNamespace(groups=[group])),
    )
    gap = dict(round_number=1, missing_limit=1, missing_offset=0, live=True)

    with pytest.raises(_Stop):
        if model:
            await round_completion.model_group_round_gap(
                SimpleNamespace(), None, model_group_id=group.group_id, **gap
            )
        else:
            await round_completion.private_round_gap(
                SimpleNamespace(),
                OWNER,
                SimpleNamespace(),
                configuration_id="c",
                group_id=None,
                partition_id=None,
                **gap,
            )

    assert asked.await_args.kwargs["live"] is True


@pytest.mark.parametrize("model", [False, True])
@pytest.mark.parametrize(
    ("page", "queued", "live"),
    [
        (None, (True, False), {}),
        (None, (False, True), {}),
        (_page(scores_updating=True), (False, False), {}),
        (_page(scores_stale=True), (False, False), {}),
        (None, (False, False), {"live": True}),
    ],
)
async def test_a_round_gap_that_may_lag_or_converts_reads_live(
    monkeypatch, caplog, stored, model, page, queued, live
):
    """A queued or failed score, a marked or stale board and a campaign conversion
    score live, logged `leaderboard_live_read reason=round_gap`."""
    from ge_api.services import round_completion

    gap = _gap(monkeypatch, model, page)
    gap.session.scalar = AsyncMock(return_value=any(queued))
    monkeypatch.setattr(
        round_completion,
        "scores_state",
        AsyncMock(return_value=queued),
        raising=False,
    )
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)

    await gap.read(**live)

    assert not _folded(gap, model)
    assert caplog.messages == [f"leaderboard_live_read {gap.owner} reason=round_gap"]


@pytest.mark.parametrize("model", [False, True])
@pytest.mark.parametrize(
    ("queued", "live"), [(False, {}), (True, {}), (False, {"live": True})]
)
async def test_another_readers_round_gap_reads_live_logged_viewer(
    monkeypatch, caplog, stored, model, queued, live
):
    """A benchmark round gap read by someone other than its owner scores live and logs
    `viewer` whatever the board's state: those counts size STA-363."""
    from ge_api.services import round_completion

    gap = _gap(monkeypatch, model, None, VIEWER)
    state = AsyncMock(return_value=(queued, False))
    monkeypatch.setattr(round_completion, "scores_state", state)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)

    await gap.read(**live)

    state.assert_not_awaited()
    assert not _folded(gap, model)
    assert caplog.messages == [f"leaderboard_live_read {gap.owner} reason=viewer"]


@pytest.mark.parametrize("round_ref", ["standard", "model"])
async def test_a_campaign_conversion_reads_its_round_live(monkeypatch, round_ref):
    """The POST that converts a round into a campaign asks both gap reads for live."""
    from ge_api.services import round_completion

    asked = AsyncMock(side_effect=_Stop)
    monkeypatch.setattr(round_completion, "private_round_gap", asked)
    monkeypatch.setattr(round_completion, "model_group_round_gap", asked)
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER.user_id)
    session = SimpleNamespace(scalar=AsyncMock(return_value=benchmark))
    spec = (
        round_completion.CampaignModelGroupRound
        if round_ref == "model"
        else round_completion.CampaignStandardRound
    )
    ref = spec.model_construct(
        model_group_id=uuid4(),
        round_number=1,
        configuration_id="c",
        group_id=None,
        partition_id=None,
    )

    with pytest.raises(_Stop):
        await round_completion.convertible_round(
            session,
            OWNER,
            SimpleNamespace(dataset_id=None, custom_benchmark_id=uuid4()),
            ref,
            page_size=20,
        )

    assert asked.await_args.kwargs["live"] is True


async def test_dataset_completion_round_gap_reads_live_and_logs_it(monkeypatch, caplog):
    """Dataset completion plans from the current community round and logs the read."""
    from ge_api.services import round_completion

    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    session = SimpleNamespace()
    dataset_id = uuid4()
    task_id = uuid4()
    config_digest = "sha256:" + "3" * 64
    progress = _dataset_progress(
        config_digest, [task_id], missing_limit=round_completion.ALL_ROWS
    )
    leaderboard = AsyncMock(
        return_value=SimpleNamespace(nearest_incomplete_round=progress)
    )
    completion = AsyncMock(return_value=object())
    monkeypatch.setattr(
        round_completion,
        "stored_dataset_leaderboard",
        AsyncMock(
            return_value=SimpleNamespace(
                building=True,
                scores_updating=False,
                scores_stale=False,
                stored_at=None,
                nearest_incomplete_round=None,
            )
        ),
    )
    monkeypatch.setattr(round_completion, "dataset_leaderboard", leaderboard)
    monkeypatch.setattr(round_completion, "complete_gap", completion)

    result = await round_completion.round_completion(
        session,
        OWNER,
        dataset_id,
        config_digest=config_digest,
        incomplete_offset=0,
        page_size=20,
        harness_versions_enabled=True,
        storage=object(),
    )

    assert result is completion.return_value
    leaderboard.assert_awaited_once_with(
        session,
        OWNER,
        dataset_id,
        limit=1,
        offset=0,
        incomplete_offset=0,
        missing_limit=round_completion.ALL_ROWS,
        missing_offset=0,
        section="progress",
    )
    assert completion.await_args is not None
    gap = completion.await_args.args[2]
    assert gap.source.dataset_id == dataset_id
    assert gap.missing == [task_id]
    assert caplog.messages == [
        f"leaderboard_live_read kind=dataset owner={dataset_id} reason=round_gap"
    ]


def _dataset_progress(
    config_digest: str,
    task_ids: list[UUID],
    *,
    stored_digest: str | None = None,
    round_number: int = 1,
    task_count: int | None = None,
    covered_task_count: int = 1,
    missing_task_total: int | None = None,
    missing_limit: int = 20,
    missing_offset: int = 0,
):
    """Build a real `DatasetLeaderboardProgressRead` for dataset completion tests."""
    from datetime import UTC, datetime

    from ge_api.schemas import (
        DatasetLeaderboardMissingTaskRead,
        DatasetLeaderboardProgressConfigurationRead,
        DatasetLeaderboardProgressRead,
        DatasetRoundKey,
    )

    configuration = DatasetLeaderboardProgressConfigurationRead(
        digest=config_digest,
        model_provider="openai",
        model_name="gpt-5",
        harness="codex",
        harness_version="0.155.0",
        reasoning_effort="high",
        judges=[],
    )
    configuration._stored_digest = stored_digest or config_digest
    total_missing = len(task_ids) if missing_task_total is None else missing_task_total
    total_tasks = (
        covered_task_count + total_missing if task_count is None else task_count
    )
    return DatasetLeaderboardProgressRead(
        configuration=configuration,
        contributors=[],
        round_number=round_number,
        round_key=DatasetRoundKey(
            config_digest=config_digest,
            round_pool="community",
            round_number=round_number,
        ),
        covered_task_count=covered_task_count,
        older_version_task_count=0,
        task_count=total_tasks,
        latest_completed_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
        score_so_far=0.75,
        missing_task_total=total_missing,
        missing_task_limit=missing_limit,
        missing_task_offset=missing_offset,
        missing_tasks=[
            DatasetLeaderboardMissingTaskRead(
                task_id=tid, name=f"task-{index}", task_version=1
            )
            for index, tid in enumerate(task_ids)
        ],
    )


async def test_dataset_completion_uses_settled_stored_board_without_live_scoring_or_log(
    monkeypatch, caplog
):
    """A settled stored board answers a multi-page-sized dataset round in one atomic
    snapshot with exact ordinal task IDs, no live scoring and no `round_gap` log."""
    from datetime import UTC, datetime

    from ge_api.services import round_completion
    from ge_api.services.analyze_stats import ALL_ROWS
    from ge_api.services.dataset_leaderboard import DatasetLeaderboard

    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    dataset_id = uuid4()
    t1, t2, t3 = uuid4(), uuid4(), uuid4()
    digest = "sha256:" + "4" * 64
    progress = _dataset_progress(
        digest, [t1, t2, t3], round_number=2, missing_limit=ALL_ROWS
    )
    stored = AsyncMock(
        return_value=DatasetLeaderboard(
            [],
            0,
            4,
            progress,
            incomplete_round_total=2,
            incomplete_round_offset=1,
            scores_updating=False,
            scores_stale=False,
            building=False,
            stored_at=datetime(2026, 12, 12, 12, 5, tzinfo=UTC),
        )
    )
    live = AsyncMock(side_effect=AssertionError("live scoring must not run"))
    completion = AsyncMock(return_value=object())
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=AssertionError("separate _dataset_queued query must not run")
        )
    )
    monkeypatch.setattr(round_completion, "stored_dataset_leaderboard", stored)
    monkeypatch.setattr(round_completion, "dataset_leaderboard", live)
    monkeypatch.setattr(round_completion, "complete_gap", completion)

    result = await round_completion.round_completion(
        session,
        OWNER,
        dataset_id,
        config_digest=digest,
        incomplete_offset=1,
        page_size=2,
        harness_versions_enabled=True,
        storage=object(),
        round_key=progress.round_key,
    )

    assert result is completion.return_value
    stored.assert_awaited_once_with(
        session,
        dataset_id,
        limit=1,
        offset=0,
        incomplete_offset=1,
        missing_limit=ALL_ROWS,
        missing_offset=0,
        section="progress",
        require_settled_public=True,
    )
    live.assert_not_awaited()
    gap = completion.await_args.args[2]
    assert gap.missing == [t1, t2, t3]
    assert gap.progress.missing_task_total == 3
    assert gap.progress.missing_task_limit == 2
    assert [task.task_id for task in gap.progress.missing_tasks] == [t1, t2]
    assert caplog.messages == []


@pytest.mark.parametrize(
    "case",
    [
        "building",
        "updating",
        "stale",
        "no_stored_at",
        "partial_coverage",
        "short_window",
        "duplicate_task",
    ],
)
async def test_dataset_completion_falls_back_to_live_when_stored_board_cannot_answer(
    monkeypatch, caplog, case
):
    """An unsettled or inconsistent stored board needs one logged live snapshot."""
    from datetime import UTC, datetime

    from ge_api.services import round_completion
    from ge_api.services.analyze_stats import ALL_ROWS
    from ge_api.services.dataset_leaderboard import DatasetLeaderboard

    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    dataset_id = uuid4()
    t1, t2, t3 = uuid4(), uuid4(), uuid4()
    digest = "sha256:" + "5" * 64
    built_at = datetime(2026, 12, 12, 12, 5, tzinfo=UTC)
    stored_progress = _dataset_progress(digest, [t1, t2, t3], missing_limit=ALL_ROWS)
    if case == "partial_coverage":
        stored_progress = _dataset_progress(
            digest,
            [t1, t2],
            task_count=4,
            covered_task_count=1,
            missing_task_total=2,
            missing_limit=ALL_ROWS,
        )
    elif case == "short_window":
        stored_progress = _dataset_progress(
            digest,
            [t1, t2],
            task_count=4,
            covered_task_count=1,
            missing_task_total=3,
            missing_limit=ALL_ROWS,
        )
    elif case == "duplicate_task":
        stored_progress = _dataset_progress(
            digest,
            [t1, t1, t2],
            task_count=4,
            covered_task_count=1,
            missing_task_total=3,
            missing_limit=ALL_ROWS,
        )
    stored_board = DatasetLeaderboard(
        [],
        0,
        4,
        None if case == "building" else stored_progress,
        scores_updating=case == "updating",
        scores_stale=case == "stale",
        building=case == "building",
        stored_at=None if case == "no_stored_at" else built_at,
    )
    progress = _dataset_progress(digest, [t1, t2, t3], missing_limit=ALL_ROWS)
    live = AsyncMock(return_value=DatasetLeaderboard([], 0, 4, progress))
    completion = AsyncMock(return_value=object())
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=AssertionError("separate _dataset_queued query must not run")
        )
    )
    monkeypatch.setattr(
        round_completion,
        "stored_dataset_leaderboard",
        AsyncMock(return_value=stored_board),
    )
    monkeypatch.setattr(round_completion, "dataset_leaderboard", live)
    monkeypatch.setattr(round_completion, "complete_gap", completion)

    await round_completion.round_completion(
        session,
        OWNER,
        dataset_id,
        config_digest=digest,
        incomplete_offset=0,
        page_size=2,
        harness_versions_enabled=True,
        storage=object(),
    )

    live.assert_awaited_once_with(
        session,
        OWNER,
        dataset_id,
        limit=1,
        offset=0,
        incomplete_offset=0,
        missing_limit=ALL_ROWS,
        missing_offset=0,
        section="progress",
    )
    assert completion.await_args is not None
    gap = completion.await_args.args[2]
    assert gap.missing == [t1, t2, t3]
    assert gap.progress.missing_task_total == 3
    assert gap.progress.missing_task_limit == 2
    assert gap.progress.missing_task_offset == 0
    assert [task.task_id for task in gap.progress.missing_tasks] == [t1, t2]
    assert caplog.messages == [
        f"leaderboard_live_read kind=dataset owner={dataset_id} reason=round_gap"
    ]


@pytest.mark.parametrize("kind", ["absent", "digest_changed", "round_key_changed"])
async def test_dataset_completion_refuses_absent_and_changed_rounds_from_settled_store(
    monkeypatch, caplog, kind
):
    """A settled stored board refuses absent, moved or stale requests with the existing
    messages without falling back to live scoring."""
    from datetime import UTC, datetime

    from ge_api.schemas import DatasetRoundKey
    from ge_api.services import round_completion
    from ge_api.services.analyze_stats import ALL_ROWS
    from ge_api.services.dataset_leaderboard import DatasetLeaderboard

    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    dataset_id = uuid4()
    digest = "sha256:" + "6" * 64
    other_digest = "sha256:" + "7" * 64
    progress = (
        None
        if kind == "absent"
        else _dataset_progress(
            other_digest if kind == "digest_changed" else digest,
            [uuid4()],
            round_number=2,
            missing_limit=ALL_ROWS,
        )
    )
    stored = AsyncMock(
        return_value=DatasetLeaderboard(
            [],
            0,
            2,
            progress,
            stored_at=datetime(2026, 12, 12, 12, 5, tzinfo=UTC),
        )
    )
    live = AsyncMock(side_effect=AssertionError("live scoring must not run"))
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=AssertionError("separate _dataset_queued query must not run")
        )
    )
    monkeypatch.setattr(round_completion, "stored_dataset_leaderboard", stored)
    monkeypatch.setattr(round_completion, "dataset_leaderboard", live)

    asked_key = (
        DatasetRoundKey(config_digest=digest, round_pool="community", round_number=1)
        if kind == "round_key_changed"
        else None
    )
    expected = (
        "complete or no longer offered"
        if kind == "absent"
        else round_completion.ROUNDS_CHANGED
    )
    with pytest.raises(round_completion.RoundCompletionRefused, match=expected):
        await round_completion.round_completion(
            session,
            OWNER,
            dataset_id,
            config_digest=digest,
            incomplete_offset=0,
            page_size=20,
            harness_versions_enabled=True,
            storage=object(),
            round_key=asked_key,
        )

    live.assert_not_awaited()
    assert caplog.messages == []


@pytest.mark.parametrize("with_key", [False, True])
async def test_dataset_completion_settled_repeated_digest_optional_round_key(
    monkeypatch, with_key
):
    """Repeated digests at an offset match both with `round_key=None` and with the
    explicit round key on a settled stored board."""
    from datetime import UTC, datetime

    from ge_api.services import round_completion
    from ge_api.services.analyze_stats import ALL_ROWS
    from ge_api.services.dataset_leaderboard import DatasetLeaderboard

    dataset_id = uuid4()
    t1 = uuid4()
    digest = "sha256:" + "8" * 64
    progress = _dataset_progress(digest, [t1], round_number=2, missing_limit=ALL_ROWS)
    stored = AsyncMock(
        return_value=DatasetLeaderboard(
            [],
            0,
            2,
            progress,
            stored_at=datetime(2026, 12, 12, 12, 5, tzinfo=UTC),
        )
    )
    live = AsyncMock(side_effect=AssertionError("live scoring must not run"))
    completion = AsyncMock(return_value=object())
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=AssertionError("separate _dataset_queued query must not run")
        )
    )
    monkeypatch.setattr(round_completion, "stored_dataset_leaderboard", stored)
    monkeypatch.setattr(round_completion, "dataset_leaderboard", live)
    monkeypatch.setattr(round_completion, "complete_gap", completion)

    await round_completion.round_completion(
        session,
        OWNER,
        dataset_id,
        config_digest=digest,
        incomplete_offset=1,
        page_size=20,
        harness_versions_enabled=True,
        storage=object(),
        round_key=progress.round_key if with_key else None,
    )

    assert completion.await_args.args[2].missing == [t1]
    assert completion.await_args.args[2].progress.round_number == 2
    live.assert_not_awaited()


@pytest.mark.parametrize("settled", [True, False])
async def test_convertible_dataset_round_uses_settled_stored_board_or_falls_back_logged(
    monkeypatch, caplog, settled
):
    """Library campaign conversion shares `_round_gap`'s settled stored read and logs
    `round_gap` only when falling back to live."""
    from datetime import UTC, datetime

    from ge_api.services import round_completion
    from ge_api.services.analyze_stats import ALL_ROWS
    from ge_api.services.dataset_leaderboard import DatasetLeaderboard

    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    dataset_id = uuid4()
    missing_task, covered_task, trial_id = uuid4(), uuid4(), uuid4()
    digest = "sha256:" + "9" * 64
    progress = _dataset_progress(digest, [missing_task], missing_limit=ALL_ROWS)
    stored_board = DatasetLeaderboard(
        [],
        0,
        2,
        progress if settled else None,
        building=not settled,
        stored_at=datetime(2026, 12, 12, 12, 5, tzinfo=UTC) if settled else None,
    )
    live_board = DatasetLeaderboard([], 0, 2, progress)
    live = AsyncMock(return_value=live_board)
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=AssertionError("separate _dataset_queued query must not run")
        ),
        execute=AsyncMock(return_value=[(covered_task, trial_id)]),
    )
    monkeypatch.setattr(
        round_completion,
        "stored_dataset_leaderboard",
        AsyncMock(return_value=stored_board),
    )
    monkeypatch.setattr(round_completion, "dataset_leaderboard", live)
    monkeypatch.setattr(
        round_completion, "_unheld", AsyncMock(side_effect=lambda _s, _p, gap: gap)
    )

    ref = round_completion.CampaignDatasetRound(
        kind="dataset",
        config_digest=digest,
        incomplete_offset=0,
        round_key=progress.round_key,
    )
    gap = await round_completion.convertible_round(
        session,
        OWNER,
        round_completion.TaskSource(dataset_id=dataset_id),
        ref,
        page_size=20,
    )

    assert gap.missing == [missing_task]
    assert gap.covered == ((covered_task, trial_id, None),)
    if settled:
        live.assert_not_awaited()
        assert caplog.messages == []
    else:
        live.assert_awaited_once()
        assert caplog.messages == [
            f"leaderboard_live_read kind=dataset owner={dataset_id} reason=round_gap"
        ]


async def test_a_new_private_trial_between_drains_never_yields_a_folded_page_missing_it(
    monkeypatch, caplog
):
    """While a new private trial's family (or returned fork) sits queued between drains,
    a creator read falls back to live; once drained, it folds with that trial."""
    dataset_id = uuid4()
    owner = ("dataset", dataset_id, "creator-9")
    new_family = ("org", "new-private")
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("dataset", dataset_id, "")}),
    )
    monkeypatch.setattr(
        stored_leaderboard, "_keeps_creator_rows", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        stored_leaderboard, "_reads_folded_trials", AsyncMock(return_value=True)
    )
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)

    # Between drains: `score_refresh_queue` holds the new family, so the freshness check
    # returns no row and `dataset_read_evidence` refuses to fold (reads live instead).
    between = SimpleNamespace(execute=AsyncMock(return_value=[]))
    assert (
        await stored_leaderboard.dataset_read_evidence(
            between, dataset_id, "creator-9", OWNER
        )
        is None
    )
    sql = " ".join(
        str(
            between.execute.await_args.args[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    direct_arm, returned_arm = sql.split(") OR (EXISTS (", 1)
    assert (
        "AND NOT ((EXISTS (SELECT 1 FROM score_refresh_queue JOIN tasks AS"
        " queued_member_task ON queued_member_task.org = score_refresh_queue.task_org"
        " AND queued_member_task.name = score_refresh_queue.task_name" in direct_arm
    )
    assert (
        "SELECT 1 FROM score_refresh_queue JOIN tasks AS"
        " queued_fork_task ON queued_fork_task.org = score_refresh_queue.task_org"
        " AND queued_fork_task.name = score_refresh_queue.task_name" in returned_arm
    )
    member_join = (
        "canonical_dataset_tasks.dataset_id = leaderboard_totals_creators.dataset_id"
        " AND canonical_dataset_tasks.task_id = queued_member_task.task_id"
    )
    assert member_join in direct_arm and member_join in returned_arm
    assert (
        "JOIN task_run_returns ON task_run_returns.fork_task_id"
        " = queued_fork_task.task_id" in returned_arm
    )
    assert (
        "queued_member_task.org = task_run_returns.parent_org"
        " AND queued_member_task.name = task_run_returns.parent_name" in returned_arm
    )
    assert "failed_at" not in sql
    assert caplog.messages == [
        f"leaderboard_live_read kind=dataset owner={dataset_id} reason=totals"
    ]

    # Drain runs for the new family: `_store_creators` writes the creator's new private
    # family rows and refreshes their state row.
    wrote = AsyncMock()
    monkeypatch.setattr(leaderboard_totals, "store_owner_totals", wrote)
    monkeypatch.setattr(
        leaderboard_totals, "stored_creators", AsyncMock(return_value={owner})
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "private_families",
        AsyncMock(return_value={owner: {new_family}}),
    )
    drain_session = SimpleNamespace(execute=AsyncMock())
    await leaderboard_totals._store_creators(
        drain_session, [owner], {dataset_id: {new_family}}
    )
    assert [call.args[1:] for call in wrote.await_args_list] == [(owner, {new_family})]

    # After drain: queue row is gone, state row matches, and the creator folds.
    caplog.clear()
    after = SimpleNamespace(execute=AsyncMock(return_value=[(dataset_id, "creator-9")]))
    monkeypatch.undo()
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("dataset", dataset_id, "")}),
    )
    monkeypatch.setattr(
        stored_leaderboard, "_keeps_creator_rows", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        stored_leaderboard, "_reads_folded_trials", AsyncMock(return_value=True)
    )
    folded = await stored_leaderboard.dataset_read_evidence(
        after, dataset_id, "creator-9", OWNER
    )
    _assert_folded(folded)
    assert caplog.messages == []


async def test_live_gap_uses_one_snapshot_for_all_missing_tasks(monkeypatch):
    """A later fill cannot move a missing task between preview windows."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import round_completion
    from ge_api.services.dataset_leaderboard import DatasetLeaderboard

    tasks = [uuid4() for _ in range(3)]
    digest = "sha256:" + "7" * 64

    async def read(*args, missing_limit, missing_offset, **kwargs):
        """The first missing task finishes between reads."""
        remaining = tasks[1:] if missing_offset else tasks
        progress = _dataset_progress(
            digest,
            remaining[missing_offset : missing_offset + missing_limit],
            task_count=4,
            covered_task_count=4 - len(remaining),
            missing_task_total=len(remaining),
            missing_limit=missing_limit,
            missing_offset=missing_offset,
        )
        return DatasetLeaderboard([], 0, 4, progress)

    monkeypatch.setattr(round_completion, "dataset_leaderboard", read)
    page, missing = await round_completion._live_round_gap(
        AsyncMock(spec=AsyncSession),
        OWNER,
        uuid4(),
        0,
        1,
        config_digest=digest,
        round_key=None,
    )
    assert missing == tasks
    assert page.missing_task_limit == 1 and page.missing_task_offset == 0
    assert [task.task_id for task in page.missing_tasks] == tasks[:1]
