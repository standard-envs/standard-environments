"""Unit tests for publishing finished campaigns with no database: whether each can
publish, its dataset group staged in a savepoint, and the error or retry it leaves."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import EARLIER, Result, Scalars
from selected_reads_support import Reads, asked, bound, passes

from ge_api.db.tables import Campaign, CampaignTask, Trial
from ge_api.services import campaign_reconcile, score_projection
from ge_api.services.campaign_cells import CELL_COLUMNS, NOT_COMPARABLE, lost_carries
from ge_api.services.campaign_reconcile import _NOT_PUBLISHED, _PUBLISH_FAILED
from ge_api.services.evaluation_config import public_evaluation_configuration_digest

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
CODEX = ("codex", "0.50.0", "openai", "gpt-5.5")
CLAUDE = ("claude-code", "2.1.0", "anthropic", "claude-sonnet-5-5")


def campaign(
    status: str = "complete", *, dataset: bool = True, **fields: Any
) -> Campaign:
    """A codex campaign row on a dataset, or on a custom benchmark, as its lifecycle
    leaves it; a complete one carries its completion time."""
    values: dict[str, Any] = {
        "campaign_id": uuid4(),
        "dataset_id": uuid4() if dataset else None,
        "custom_benchmark_id": None if dataset else uuid4(),
        "status": status,
        "task_total": 2,
        "harness": "codex",
        "harness_version": "0.50.0",
        "provider": "openai",
        "model": "gpt-5.5",
        "completed_at": EARLIER if status == "complete" else None,
        "published_at": None,
        "publish_error": None,
    }
    return Campaign(**(values | fields))


def setup(model: tuple[str, str, str, str] = CODEX, **config: Any) -> dict[str, Any]:
    """The evaluated setup a trial of *model* records, with *config* besides."""
    harness, version, provider, name = model
    return {
        "harness": harness,
        "harness_version": version,
        "model_provider": provider,
        "model_name": name,
    } | config


def rerun(ran: Trial, document: dict[str, Any]) -> None:
    """Give *ran* the setup *document*, as a regrade committed meanwhile would."""
    ran.evaluation_config = document
    ran.evaluation_config_digest = public_evaluation_configuration_digest(document)


def tile(owner: Campaign, ran: Trial, *, marked: bool = False) -> CampaignTask:
    """A finished tile of *owner* holding *ran*'s score, marked not comparable when
    *marked*."""
    return CampaignTask(
        campaign_id=owner.campaign_id,
        task_id=uuid4(),
        state="finished",
        contributor_user_id="user-1",
        trial_id=ran.trial_id,
        reward=1.0,
        last_failure=NOT_COMPARABLE if marked else None,
    )


def returned(owner: Campaign) -> CampaignTask:
    """An open tile of *owner* that came back with a score not comparable."""
    return CampaignTask(
        campaign_id=owner.campaign_id,
        task_id=uuid4(),
        state="open",
        return_count=1,
        last_failure=NOT_COMPARABLE,
    )


def _selected(column: Any, cell: CampaignTask, ran: Trial) -> Any:
    """One selected value of a tile joined to its trial: a column, or a key of the
    trial's evaluation config read as text."""
    if column.key == "public_score":
        assert "team_public" in bound(column)
        config = ran.evaluation_config or {}
        return (
            not config.get("agent_options", {}).get("seats")
            or config["judge"]["team_public"]
        )
    if isinstance(column, sa.BinaryExpression):
        config = getattr(ran, str(column.left.key))
        return None if config is None else config.get(column.right.value)
    row = cell if column.table.name == CampaignTask.__tablename__ else ran
    return getattr(row, column.key)


class Savepoint:
    """A savepoint as `begin_nested` returns it: ended once, by its commit or rollback
    or by its session's commit; a rollback drops the writes made inside it."""

    def __init__(self, store: Store) -> None:
        """Open at *store*'s writes so far."""
        self.store, self.start, self.ended = store, len(store.pending), False

    async def commit(self) -> None:
        """Release the savepoint, keeping its writes for the outer commit."""
        self._end("release")

    async def rollback(self) -> None:
        """Roll back to the savepoint, dropping each write made inside it."""
        self._end("rollback to savepoint")
        del self.store.pending[self.start :]

    def _end(self, how: str) -> None:
        """Log how it ended; one already ended raises, as SQLAlchemy's does."""
        if self.ended:
            raise sa.exc.ResourceClosedError("This transaction is closed")
        self.ended = True
        self.store.log.append(how)


class Store(Reads):
    """Campaigns, tiles and trials answering each read by the filter it binds; an update
    changes the campaigns it names, and the seams' writes last only past a commit."""

    def __init__(
        self,
        campaigns: Iterable[Campaign],
        tiles: Iterable[CampaignTask] = (),
        trials: Iterable[Trial] = (),
    ) -> None:
        """Hold the rows; `before_lock` and `before_update` land a concurrent commit."""
        super().__init__({})
        self.campaigns = {row.campaign_id: row for row in campaigns}
        self.tiles = list(tiles)
        self.trials = {row.trial_id: row for row in trials}
        self.pending: list[Any] = []
        self.saved: list[Any] = []
        self.savepoints: list[Savepoint] = []
        self.before_lock: Callable[[], None] = lambda: None
        self.before_update: Callable[[], None] = lambda: None

    async def get(self, model: type, key: Any, **_options: object) -> Any:
        """The campaign under *key*, read past any stale copy."""
        assert model is Campaign
        return self.campaigns.get(key)

    async def scalar(self, statement: Any) -> Any:
        """The dataset of the campaign the read names, None when there is none."""
        key, _ = asked(statement)
        self.asked[key].append(statement)
        assert key == ("dataset_id",)
        found = [row for row in self.campaigns.values() if passes(row, statement)]
        return found[0].dataset_id if found else None

    async def scalars(self, statement: Any) -> Scalars:
        """The campaigns, or the distinct ids of campaigns or tiles, the read's filter
        passes."""
        key, selected = asked(statement)
        self.asked[key].append(statement)
        if key == ("Campaign",):
            rows = self.campaigns.values()
            return Scalars(row for row in rows if passes(row, statement))
        assert key == ("campaign_id",)
        source: Iterable[Any] = self.campaigns.values()
        if selected[0]["entity"] is CampaignTask:
            source = self.tiles
        ids = (row.campaign_id for row in source if passes(row, statement))
        return Scalars(dict.fromkeys(ids))

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Apply a campaign update to each row its filter passes, or read each tile's
        setup through its trial, as the inner join and DISTINCT do."""
        key, _ = asked(statement)
        self.asked[key].append(statement)
        if key == ("update", "Campaign"):
            self.before_update()
            params = statement.compile().params
            values = {
                name: params[name] for name in params if name in Campaign.__table__.c
            }
            hit = [row for row in self.campaigns.values() if passes(row, statement)]
            for row in hit:
                for name, value in values.items():
                    setattr(row, name, value)
                self.log.append(("update", row.campaign_id, values))
            return Result(rowcount=len(hit))
        rows = [
            tuple(
                _selected(column, cell, self.trials[cell.trial_id])
                for column in statement.selected_columns
            )
            for cell in self.tiles
            if cell.trial_id in self.trials and passes(cell, statement)
        ]
        return Result(dict.fromkeys(rows))

    async def begin_nested(self) -> Savepoint:
        """Open a savepoint at the writes so far."""
        savepoint = Savepoint(self)
        self.savepoints.append(savepoint)
        self.log.append("savepoint")
        return savepoint

    async def commit(self) -> None:
        """Commit to the root: open savepoints end with it and every write is saved."""
        for savepoint in self.savepoints:
            savepoint.ended = True
        self.saved += self.pending
        self.pending.clear()
        await super().commit()


#: Each trial the running test made, by id, so `store` can hold those its tiles name.
_HELD: dict[UUID, Trial] = {}


@pytest.fixture(autouse=True)
def _held() -> Iterator[None]:
    """Forget the trials each test made once it ends."""
    yield
    _HELD.clear()


def store(*campaigns: Campaign, tiles: Iterable[CampaignTask] = ()) -> Store:
    """A store of *campaigns*, and of *tiles* with the trials they hold."""
    tiles = list(tiles)
    trials = {cell.trial_id for cell in tiles if cell.trial_id is not None}
    return Store(campaigns, tiles, [_HELD[trial_id] for trial_id in trials])


def ran(document: dict[str, Any] | None = None) -> Trial:
    """A trial of *document* (codex by default), digested as ingest digests it, that
    `store` can find by its id."""
    document = setup() if document is None else document
    made = Trial(
        trial_id=uuid4(),
        evaluation_config=document,
        evaluation_config_digest=public_evaluation_configuration_digest(document),
    )
    _HELD[made.trial_id] = made
    return made


def finished(
    owner: Campaign, model: tuple[str, str, str, str] = CODEX
) -> list[CampaignTask]:
    """Two finished tiles of *owner*, both on *model*."""
    return [tile(owner, ran(setup(model))) for _ in range(2)]


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The lock and group seams, logged in order with commits; `group` is what staging
    returns, and `stage_error`, when set, what it raises after its write."""
    state = SimpleNamespace(group=uuid4(), stage_error=None)

    async def lock_dataset_groups(session: Store, dataset_id: UUID) -> None:
        """Log the dataset's group lock."""
        session.log.append(("lock groups", dataset_id))

    async def lock_campaigns(
        session: Store, campaigns: Iterable[UUID], *, ending: bool = False
    ) -> None:
        """Land any concurrent commit the lock waits out, then log the lock."""
        session.before_lock()
        session.log.append(("lock", list(campaigns), ending))

    async def publish_campaign_group(
        session: Store, dataset_id: UUID, model: tuple[str, str, str, str]
    ) -> UUID | None:
        """Write the dataset's group for *model*, then raise `stage_error` if set."""
        session.pending.append(("group", dataset_id, model))
        if state.stage_error is not None:
            raise state.stage_error
        return state.group

    async def mark_dataset_boards(
        session: Store, dataset_id: UUID, group_ids: set[UUID] | None = None
    ) -> None:
        """Write the stale marks on the dataset's boards for *group_ids*."""
        session.pending.append(("boards", dataset_id, group_ids))

    for seam in (
        lock_dataset_groups,
        lock_campaigns,
        publish_campaign_group,
        mark_dataset_boards,
    ):
        monkeypatch.setattr(campaign_reconcile, seam.__name__, seam)
    return state


async def test_private_package_grade_blocks_publication_until_repair() -> None:
    """A stale finished tile must not let a campaign publish on a private grade."""
    owner = campaign()
    team = setup(
        agent_options={
            "seats": {"lead": {"cli": "claude", "model": "claude-haiku-5-5"}},
            "launcher": "package",
        },
        judge={"team_public": False},
    )
    session = store(owner, tiles=[tile(owner, ran(team)), tile(owner, ran(team))])
    states = await campaign_reconcile._classify(session, [owner.campaign_id])
    assert states[owner.campaign_id] == ("blocked", None)


def test_repair_rechecks_finished_private_package_grades() -> None:
    """Job repair must reconsider a held team grade even without an uncounted mark."""
    stale = sa.and_(*campaign_reconcile._stale_cell_where())
    assert "team_public" in bound(stale)
    assert "trials.trial_id = campaign_tasks.trial_id" in str(stale)


async def test_classify_sorts_each_campaign_by_its_marks_and_setups() -> None:
    """A marked score blocks before a split counts; two models or two digests split a
    campaign, as no trial does; one setup makes it ready with its digest and model."""
    blocked, models, digests, empty, ready = (campaign() for _ in range(5))
    tiles = [
        tile(blocked, ran()),
        tile(blocked, ran(setup(CLAUDE)), marked=True),
        tile(models, ran()),
        tile(models, ran(setup(CLAUDE))),
        tile(digests, ran()),
        tile(digests, ran(setup(reasoning_effort="high"))),
        returned(empty),
        *finished(ready),
        returned(ready),
    ]
    session = store(blocked, models, digests, empty, ready, tiles=tiles)
    ids = [row.campaign_id for row in (blocked, models, digests, empty, ready)]

    states = await campaign_reconcile._classify(session, ids)

    digest = public_evaluation_configuration_digest(setup())
    assert states == {
        blocked.campaign_id: ("blocked", None),
        models.campaign_id: ("split", None),
        digests.campaign_id: ("split", None),
        empty.campaign_id: ("split", None),
        ready.campaign_id: ("ready", (digest, CODEX)),
    }


async def test_a_custom_benchmark_campaign_stamps_without_a_group(
    seams: SimpleNamespace,
) -> None:
    """A custom benchmark pools its groups by membership: its campaign takes only its
    own lock, then is stamped with its old error cleared in one commit."""
    owner = campaign(dataset=False, publish_error=_PUBLISH_FAILED)
    session = store(owner, tiles=finished(owner))

    outcome = await campaign_reconcile.publish_campaign_outcome(
        session, owner.campaign_id, NOW
    )

    assert outcome == "published"
    assert (owner.published_at, owner.publish_error) == (NOW, None)
    assert session.log == [("lock", [owner.campaign_id], False), "commit"]
    assert session.saved == []


@pytest.mark.parametrize("changed", [True, False])
async def test_a_dataset_campaign_stages_its_group_before_its_stamp(
    seams: SimpleNamespace, changed: bool
) -> None:
    """The setup read before the campaign lock is saved as the dataset's group in a
    savepoint; its boards are marked only when the group changed."""
    owner = campaign()
    session = store(owner, tiles=finished(owner))
    if not changed:
        seams.group = None
    marks = [("boards", owner.dataset_id, {seams.group})] if changed else []

    outcome = await campaign_reconcile.publish_campaign_outcome(
        session, owner.campaign_id, NOW
    )

    assert outcome == "published"
    assert owner.published_at == NOW
    assert session.log == [
        ("lock groups", owner.dataset_id),
        "savepoint",
        ("lock", [owner.campaign_id], False),
        "release",
        "commit",
    ]
    assert session.saved == [("group", owner.dataset_id, CODEX), *marks]


async def test_a_failed_group_rolls_back_and_retries_with_its_error(
    seams: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """A group write that raises is rolled back to its savepoint: the campaign stays
    unstamped with the failure shown, and its ask retries."""
    owner = campaign()
    session = store(owner, tiles=finished(owner))
    seams.stage_error = RuntimeError("group save failed")

    outcome = await campaign_reconcile.publish_campaign_outcome(
        session, owner.campaign_id, NOW
    )

    assert outcome == "retry"
    assert (owner.published_at, owner.publish_error) == (None, _PUBLISH_FAILED)
    assert session.log == [
        ("lock groups", owner.dataset_id),
        "savepoint",
        "rollback to savepoint",
        ("lock", [owner.campaign_id], False),
        "commit",
    ]
    assert session.saved == []
    assert f"campaign {owner.campaign_id} failed to publish" in caplog.text


@pytest.mark.parametrize("staged", [True, False], ids=["setup moved", "unblocked"])
async def test_a_setup_that_moves_before_the_lock_retries_without_its_group(
    seams: SimpleNamespace, staged: bool
) -> None:
    """A regrade that moves the setup or clears the only mark before the campaign lock
    leaves no group staged for what it reads: the ask retries and keeps its error."""
    owner = campaign(publish_error=_PUBLISH_FAILED)
    tiles = finished(owner)
    if not staged:
        tiles[0].last_failure = NOT_COMPARABLE
    session = store(owner, tiles=tiles)

    def regrade() -> None:
        """Commit the regrade the campaign lock waits out."""
        if staged:
            for held in session.trials.values():
                rerun(held, setup(CLAUDE))
        tiles[0].last_failure = None

    session.before_lock = regrade

    outcome = await campaign_reconcile.publish_campaign_outcome(
        session, owner.campaign_id, NOW
    )

    assert outcome == "retry"
    assert (owner.published_at, owner.publish_error) == (None, _PUBLISH_FAILED)
    held = [("lock", [owner.campaign_id], False)]
    assert session.log == [
        ("lock groups", owner.dataset_id),
        *(["savepoint", *held, "rollback to savepoint"] if staged else held),
        "commit",
    ]
    assert session.saved == []


@pytest.mark.parametrize(
    ("models", "marked_at_lock", "error"),
    [
        ((CODEX, CODEX), False, None),
        ((CODEX, CLAUDE), False, _NOT_PUBLISHED),
        ((CODEX, CODEX), True, None),
    ],
    ids=["blocked", "split", "blocked at the lock"],
)
async def test_a_campaign_that_cannot_publish_records_why_and_finishes(
    seams: SimpleNamespace,
    models: tuple[tuple[str, str, str, str], ...],
    marked_at_lock: bool,
    error: str | None,
) -> None:
    """A marked score clears the error, since the board counts marks itself; a split
    shows that it ran under two setups; a group staged before is rolled back."""
    owner = campaign(publish_error="an earlier error")
    tiles = [tile(owner, ran(setup(model))) for model in models]
    if models[0] == models[1] and not marked_at_lock:
        tiles[0].last_failure = NOT_COMPARABLE
    session = store(owner, tiles=tiles)

    def mark() -> None:
        """Commit the mark the campaign lock waits out."""
        if marked_at_lock:
            tiles[0].last_failure = NOT_COMPARABLE

    session.before_lock = mark

    outcome = await campaign_reconcile.publish_campaign_outcome(
        session, owner.campaign_id, NOW
    )

    assert outcome == "finished"
    assert (owner.published_at, owner.publish_error) == (None, error)
    assert ("rollback to savepoint" in session.log) is marked_at_lock
    assert session.log[-1] == "commit"
    assert session.saved == []


@pytest.mark.parametrize("case", ["missing", "running", "published"])
async def test_an_ineligible_campaign_is_finished_unchanged(
    seams: SimpleNamespace, case: str
) -> None:
    """A deleted, unfinished or already published campaign is left as it is, and its
    ask is finished."""
    owner = campaign(
        "open" if case == "running" else "complete",
        published_at=EARLIER if case == "published" else None,
        publish_error="kept",
    )
    session = store(*([] if case == "missing" else [owner]), tiles=finished(owner))

    outcome = await campaign_reconcile.publish_campaign_outcome(
        session, owner.campaign_id, NOW
    )

    assert outcome == "finished"
    stamped = EARLIER if case == "published" else None
    assert (owner.published_at, owner.publish_error) == (stamped, "kept")
    assert session.saved == []


async def test_publish_campaign_is_true_only_for_the_call_that_stamps(
    seams: SimpleNamespace,
) -> None:
    """A second publisher rereads the stamp under the lock and reports nothing done."""
    owner = campaign(dataset=False)
    session = store(owner, tiles=finished(owner))

    first = await campaign_reconcile.publish_campaign(session, owner.campaign_id, NOW)
    later = NOW + timedelta(minutes=1)
    second = await campaign_reconcile.publish_campaign(
        session, owner.campaign_id, later
    )

    assert (first, second) == (True, False)
    assert owner.published_at == NOW


async def test_publish_writes_only_changed_errors_and_counts_its_stamps(
    seams: SimpleNamespace,
) -> None:
    """Each due campaign that cannot publish has its error written in its own commit
    only when the text changes; each ready one is published and counted."""
    split, unchanged, cleared, ready, library = (
        campaign(dataset=False),
        campaign(dataset=False, publish_error=_NOT_PUBLISHED),
        campaign(dataset=False, publish_error=_PUBLISH_FAILED),
        campaign(dataset=False),
        campaign(),
    )
    running = campaign("open")
    stamped = campaign(published_at=EARLIER)
    tiles = [
        tile(split, ran()),
        tile(split, ran(setup(CLAUDE))),
        tile(unchanged, ran()),
        tile(unchanged, ran(setup(CLAUDE))),
        tile(cleared, ran(), marked=True),
        *finished(ready),
        *finished(library),
        *finished(running),
        *finished(stamped),
    ]
    session = store(
        split, unchanged, cleared, ready, library, running, stamped, tiles=tiles
    )

    assert await campaign_reconcile._publish(session, NOW) == 2

    assert session.log == [
        ("update", split.campaign_id, {"publish_error": _NOT_PUBLISHED}),
        "commit",
        ("update", cleared.campaign_id, {"publish_error": None}),
        "commit",
        ("lock", [ready.campaign_id], False),
        "commit",
        ("lock groups", library.dataset_id),
        "savepoint",
        ("lock", [library.campaign_id], False),
        "release",
        "commit",
    ]
    assert (ready.published_at, library.published_at) == (NOW, NOW)
    assert (running.published_at, stamped.published_at) == (None, EARLIER)
    assert unchanged.publish_error == _NOT_PUBLISHED


async def test_publish_writes_no_error_onto_a_campaign_stamped_since_its_read(
    seams: SimpleNamespace,
) -> None:
    """A campaign another publisher stamped after the batched read keeps no error."""
    split = campaign(dataset=False)
    tiles = [tile(split, ran()), tile(split, ran(setup(CLAUDE)))]
    session = store(split, tiles=tiles)

    def stamp() -> None:
        """Commit the other publisher's stamp the error write waits out."""
        split.published_at = NOW

    session.before_update = stamp

    assert await campaign_reconcile._publish(session, NOW) == 0

    assert split.publish_error is None
    assert session.log == ["commit"]


async def test_publish_with_nothing_due_publishes_nothing(
    seams: SimpleNamespace,
) -> None:
    """With no complete unpublished campaign, nothing is classified or written."""
    running, stamped = campaign("open"), campaign(published_at=EARLIER)
    session = store(running, stamped, tiles=finished(running))

    assert await campaign_reconcile._publish(session, NOW) == 0

    assert list(session.asked) == [("Campaign",)]
    assert session.log == []


CELL_READ = asked(sa.select(*CELL_COLUMNS))[0]
CARRY_READ = asked(lost_carries())[0]


@pytest.mark.parametrize("found", [0, 2])
async def test_repair_cells_recomputes_only_the_cells_it_read(
    monkeypatch: pytest.MonkeyPatch, found: int
) -> None:
    """Stale cells are recomputed together and their campaigns returned; with none the
    recompute is not asked."""
    owner = uuid4()
    cells = [
        (owner, uuid4(), uuid4(), "running", uuid4(), None, None, None, None, 1)
        for _ in range(found)
    ]
    session = Reads({CELL_READ: [cells]})
    asked_for: list[Any] = []

    async def recompute_cells(
        session: Any, rows: list[Any]
    ) -> tuple[set[UUID], set[tuple[UUID, UUID]]]:
        """Record the cells asked for and report their campaign."""
        asked_for.append(rows)
        return {row[0] for row in rows}, set()

    monkeypatch.setattr(campaign_reconcile, "recompute_cells", recompute_cells)

    repaired = await campaign_reconcile._repair_cells(session)

    assert repaired == ({owner} if found else set())
    assert asked_for == ([cells] if found else [])


@pytest.mark.parametrize("found", [0, 2])
async def test_refollow_carried_follows_only_the_carries_it_read(
    monkeypatch: pytest.MonkeyPatch, found: int
) -> None:
    """Lost carries are followed together at the pass's time and their campaigns
    returned; with none the follow is not asked."""
    owner = uuid4()
    rows = [(owner, uuid4(), *(None for _ in CARRY_READ[2:])) for _ in range(found)]
    session = Reads({CARRY_READ: [rows]})
    asked_for: list[Any] = []

    async def follow_carried(
        session: Any, carried: list[Any], now: datetime
    ) -> tuple[set[UUID], set[tuple[UUID, UUID]], dict[Any, Any]]:
        """Record the carries and time asked for and report their campaign."""
        asked_for.append((carried, now))
        return {row[0] for row in carried}, set(), {}

    monkeypatch.setattr(campaign_reconcile, "follow_carried", follow_carried)

    refollowed = await campaign_reconcile._refollow_carried(session, NOW)

    assert refollowed == ({owner} if found else set())
    assert asked_for == ([(rows, NOW)] if found else [])


@pytest.fixture
def sweep(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The reconcile pass's steps, logged in order with commits; each set is what that
    step reports, and `published` what publishing returns."""
    found = SimpleNamespace(
        restored=set(), repaired=set(), freed=set(), refollowed=set(), adopted=set()
    )

    async def database_now(session: Store) -> datetime:
        """The database clock."""
        return NOW

    async def project_before_locks(
        session: Store, owners: Collection[UUID] = (), *, defer: bool = False
    ) -> tuple[set[UUID], set[tuple[str, str]]]:
        """Log the projection taken before campaign locks."""
        session.log.append("project")
        return set(), set()

    async def hold_campaigns(
        session: Store,
        campaign_ids: Collection[UUID] | None = None,
        *,
        any_status: bool = False,
    ) -> sa.ColumnElement[bool]:
        """Log the key share on every live campaign."""
        session.log.append(("hold", campaign_ids))
        return sa.true()

    async def readopt_open_returned(
        session: Store, now: datetime, campaign_ids: Collection[UUID] | None = None
    ) -> set[UUID]:
        """Report the campaigns whose own-group returns were restored."""
        return found.restored

    async def recount_campaigns(
        session: Store,
        campaign_ids: Collection[UUID],
        *,
        settle: bool = True,
        ask_for_publish: bool = True,
        comparison_changed: Collection[UUID] = (),
    ) -> None:
        """Log the recount and what it was told."""
        session.log.append(
            ("recount", set(campaign_ids), settle, set(comparison_changed))
        )

    async def expire_due_campaigns(
        session: Store, now: datetime, *, settle: bool = True
    ) -> None:
        """Log the expiry and whether it settled."""
        session.log.append(("expire", now, settle))

    async def adopt_scored(
        session: Store,
        campaign_ids: Collection[UUID] | None = None,
        *,
        starting: Any = None,
        skip_locked: bool = False,
        ordinals: Collection[int] | None = None,
    ) -> set[UUID]:
        """Report the campaigns an outside score was carried onto."""
        return found.adopted

    async def repair(session: Store) -> set[UUID]:
        """Report the campaigns whose stale cells were repaired."""
        return found.repaired

    async def free(session: Store, now: datetime) -> set[UUID]:
        """Report the campaigns whose abandoned carries were reopened."""
        return found.freed

    async def refollow(session: Store, now: datetime) -> set[UUID]:
        """Report the campaigns whose lost carries were followed."""
        return found.refollowed

    async def publish(session: Store, now: datetime) -> int:
        """Log the publish step."""
        session.log.append(("publish", now))
        return 1

    for name, seam in [
        ("database_now", database_now),
        ("hold_campaigns", hold_campaigns),
        ("readopt_open_returned", readopt_open_returned),
        ("recount_campaigns", recount_campaigns),
        ("expire_due_campaigns", expire_due_campaigns),
        ("adopt_scored", adopt_scored),
        ("_repair_cells", repair),
        ("_free_abandoned", free),
        ("_refollow_carried", refollow),
        ("_publish", publish),
    ]:
        monkeypatch.setattr(campaign_reconcile, name, seam)
    monkeypatch.setattr(score_projection, "project_before_locks", project_before_locks)
    return found


async def test_a_restore_is_recounted_unsettled_before_the_first_commit(
    sweep: SimpleNamespace,
) -> None:
    """Restored campaigns recount without settling and commit before expiry; the
    later recount covers live campaigns and repaired ones, never one still starting."""
    restored, live, repaired = campaign("open"), campaign("filling"), campaign()
    starting, idle = campaign("starting"), campaign()
    sweep.restored = {restored.campaign_id}
    sweep.repaired = {repaired.campaign_id, starting.campaign_id}
    sweep.freed = {repaired.campaign_id}
    session = store(restored, live, repaired, starting, idle)

    assert await campaign_reconcile.reconcile_campaigns(session) == 1

    assert session.log == [
        "project",
        ("hold", None),
        ("recount", {restored.campaign_id}, False, set()),
        "commit",
        ("expire", NOW, False),
        "project",
        ("hold", None),
        (
            "recount",
            {restored.campaign_id, live.campaign_id, repaired.campaign_id},
            True,
            {repaired.campaign_id},
        ),
        "commit",
        ("publish", NOW),
    ]
