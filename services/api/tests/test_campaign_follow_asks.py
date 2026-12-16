"""Unit tests for campaign follow asks with no database: following and recounting one
ask, a publish ask per due campaign, a retry that keeps its ask, and the drain."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Scalars
from selected_reads_support import Reads, asked, bound, passes

from ge_api.db.tables import Campaign, CampaignFollowAsk
from ge_api.services import campaign_follow_asks, campaign_reconcile
from ge_api.services.campaigns import FollowScoreCandidates

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
EARLIER = datetime(2026, 12, 1, tzinfo=UTC)


def campaign(status: str = "complete", **fields: Any) -> Campaign:
    """A dataset campaign row in *status*, unpublished unless *fields* say otherwise."""
    values: dict[str, Any] = {
        "campaign_id": uuid4(),
        "dataset_id": uuid4(),
        "status": status,
        "task_total": 2,
        "published_at": None,
    }
    return Campaign(**(values | fields))


def ask(ask_id: int, campaigns: Iterable[Campaign] = (), **fields: Any) -> Any:
    """A committed follow ask for *campaigns*, as a writer inserts it."""
    values: dict[str, Any] = {
        "ask_id": ask_id,
        "job_ids": [],
        "campaign_ids": [row.campaign_id for row in campaigns],
        "family_orgs": [],
        "family_names": [],
        "comparison_configs": [],
    }
    return CampaignFollowAsk(**(values | fields))


class Asks:
    """The committed follow asks and campaigns every session from `factory` reads; a
    session's writes reach them only when its transaction commits."""

    def __init__(
        self,
        asks: Iterable[CampaignFollowAsk] = (),
        campaigns: Iterable[Campaign] = (),
        planned: list[list[str]] | None = None,
    ) -> None:
        """Hold the rows; *planned* is the families an ask read's plan reaches."""
        self.asks = {row.ask_id: row for row in asks}
        self.campaigns = list(campaigns)
        self.planned = planned
        self.next_id = max(self.asks, default=0) + 1
        self.sessions: list[AskSession] = []
        self.log: list[Any] = []

    @property
    def factory(self) -> Any:
        """The store's session maker, called as the worker calls its own."""
        return self._open

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[AskSession]:
        """A new session on the store."""
        session = AskSession(self)
        self.sessions.append(session)
        yield session


class AskSession(Reads):
    """A session on `Asks`: reads answer by the filter and order they bind, deletes and
    inserts wait for the commit, and a flush keys each insert as its identity does."""

    def __init__(self, store: Asks) -> None:
        """Open on *store*, logging into its shared log."""
        super().__init__({})
        self.store = store
        self.log = store.log
        self.deleted: list[Any] = []

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Each ask the filter passes, with the families its plan reaches."""
        key, _ = asked(statement)
        self.asked[key].append(statement)
        assert key[0] == "CampaignFollowAsk"
        found = [row for row in self.store.asks.values() if passes(row, statement)]
        return Result([(row, self.store.planned) for row in found])

    async def scalars(self, statement: Any) -> Scalars:
        """The ids of the asks or campaigns the filter passes, in the read's order."""
        key, selected = asked(statement)
        self.asked[key].append(statement)
        entity = selected[0]["entity"]
        rows = (
            self.store.asks.values()
            if entity is CampaignFollowAsk
            else self.store.campaigns
        )
        (order,) = statement._order_by_clauses
        found = sorted(
            (row for row in rows if passes(row, statement)),
            key=lambda row: getattr(row, order.key),
        )
        return Scalars(getattr(row, key[0]) for row in found)

    async def get(self, model: type, key: Any, **_options: object) -> Any:
        """The committed ask under *key*, or None."""
        assert model is CampaignFollowAsk
        return self.store.asks.get(key)

    async def delete(self, row: Any) -> None:
        """Delete *row* at the commit."""
        self.deleted.append(row)

    async def flush(self) -> None:
        """Key each new ask as its identity column would."""
        for row in self.added:
            if row.ask_id is None:
                row.ask_id = self.store.next_id
                self.store.next_id += 1

    async def commit(self) -> None:
        """Apply the deletes and inserts to the store."""
        await self.flush()
        for row in self.deleted:
            del self.store.asks[row.ask_id]
        for row in self.added:
            self.store.asks[row.ask_id] = row
        self.added.clear()
        self.deleted.clear()
        await super().commit()

    async def rollback(self) -> None:
        """Drop the deletes and inserts."""
        self.added.clear()
        self.deleted.clear()
        await super().rollback()

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AskSession]:
        """A transaction that commits on exit and rolls back what raises through it."""
        try:
            yield self
        except BaseException:
            await self.rollback()
            raise
        await self.commit()


@pytest.fixture
def follows(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The follow seams, logged in order; `found` is what the candidate read returns
    and `followed` the campaigns the job follow reports."""
    state: dict[str, Any] = {
        "found": FollowScoreCandidates(set(), {}, set(), set()),
        "followed": set(),
    }

    async def lock_families(session: AskSession, families: Iterable[Any]) -> None:
        """Log the score-family locks."""
        session.log.append(("lock families", set(families)))

    async def project_before_locks(
        session: AskSession, owners: Collection[UUID] = (), *, defer: bool = False
    ) -> tuple[set[UUID], set[tuple[str, str]]]:
        """Log the projection taken before campaign locks."""
        session.log.append("project")
        return set(), set()

    async def read_follow_candidates(
        session: AskSession,
        job_ids: Collection[UUID],
        families: Collection[tuple[str, str]] = (),
        *,
        withdrawing: bool = False,
        unfenced_return: sa.ColumnElement[bool] | None = None,
    ) -> FollowScoreCandidates:
        """Log the candidate read, keeping what its return fence binds."""
        assert unfenced_return is not None
        state["fence"] = bound(sa.select(unfenced_return))
        session.log.append(("candidates", list(job_ids), set(families), withdrawing))
        return state["found"]

    async def follow_jobs(
        session: AskSession,
        job_ids: Collection[UUID],
        extra: Collection[UUID] = (),
        families: Collection[tuple[str, str]] = (),
        *,
        withdrawing: bool = False,
        unfenced_return: sa.ColumnElement[bool] | None = None,
        candidates: FollowScoreCandidates | None = None,
    ) -> set[UUID]:
        """Log the follow and report `followed`."""
        assert candidates is state["found"]
        session.log.append(("follow", list(job_ids), set(families), withdrawing))
        return set(state["followed"])

    async def recount_campaigns(
        session: AskSession,
        campaign_ids: Collection[UUID],
        *,
        settle: bool = True,
        ask_for_publish: bool = True,
        comparison_changed: Collection[UUID] = (),
    ) -> None:
        """Log the recount and whether it asked to publish."""
        session.log.append(("recount", set(campaign_ids), settle, ask_for_publish))

    async def mark_campaign_comparisons(
        session: AskSession,
        *,
        campaigns: Collection[UUID] = (),
        benchmarks: Collection[UUID] = (),
        configs: Collection[str] = (),
        jobs: Collection[UUID] = (),
        withdrawing: bool = False,
    ) -> None:
        """Log the comparison marks."""
        session.log.append(
            ("mark", set(campaigns), list(configs), list(jobs), withdrawing)
        )

    async def refresh_public_rows(session: AskSession, digest: str) -> None:
        """Log the stored dataset rows relabelled for a digest."""
        session.log.append(("relabel", digest))

    for seam in (
        lock_families,
        project_before_locks,
        read_follow_candidates,
        follow_jobs,
        recount_campaigns,
        mark_campaign_comparisons,
        refresh_public_rows,
    ):
        monkeypatch.setattr(campaign_follow_asks, seam.__name__, seam)
    return state


async def finish(store: Asks, ask_id: int) -> list[int]:
    """Finish *ask_id* in one transaction of a new session, as the drain does."""
    async with store.factory() as session, session.begin():
        return await campaign_follow_asks.finish_ask(session, ask_id)


async def test_a_missing_ask_finishes_with_nothing_to_publish(
    follows: dict[str, Any],
) -> None:
    """An ask another drain already finished is gone: nothing is locked or followed."""
    store = Asks([ask(2)])

    assert await finish(store, 1) == []

    assert store.log == ["commit"]
    assert list(store.asks) == [2]


async def test_a_comparison_ask_marks_its_configs_and_is_deleted(
    follows: dict[str, Any],
) -> None:
    """A label-only ask marks the comparisons of its configs, relabels their stored
    dataset rounds and follows no tile."""
    store = Asks([ask(1, comparison_configs=["sha256:" + "a" * 64])])

    assert await finish(store, 1) == []

    assert store.log == [
        ("mark", set(), ["sha256:" + "a" * 64], [], False),
        ("relabel", "sha256:" + "a" * 64),
        "commit",
    ]
    assert store.asks == {}


@pytest.mark.parametrize("withdrawing", [True, False])
async def test_a_follow_ask_follows_then_recounts_without_asking_to_publish(
    follows: dict[str, Any], withdrawing: bool
) -> None:
    """Planned families are locked and projected first; the jobs and families are
    followed, withdrawing only for families, then recounted without a publish ask."""
    asked_for, followed, compared = campaign(), campaign("open"), uuid4()
    job = uuid4()
    families = [("acme", "ledger")] if withdrawing else []
    store = Asks(
        [
            ask(
                1,
                [asked_for],
                job_ids=[job],
                family_orgs=[org for org, _ in families],
                family_names=[name for _, name in families],
            )
        ],
        [asked_for, followed],
        planned=[["acme", "ledger"], ["acme", "ledger-fork"]],
    )
    follows["found"] = FollowScoreCandidates(set(), {}, set(), {compared})
    follows["followed"] = {followed.campaign_id}
    both = {asked_for.campaign_id, followed.campaign_id}

    assert await finish(store, 1) == [1]

    assert store.log == [
        ("lock families", {("acme", "ledger"), ("acme", "ledger-fork")}),
        "project",
        ("candidates", [job], set(families), withdrawing),
        ("follow", [job], set(families), withdrawing),
        ("recount", both, True, False),
        ("mark", both | {compared}, [], [job], withdrawing),
        "commit",
    ]
    (kept,) = store.asks.values()
    assert (kept.job_ids, kept.family_orgs, kept.family_names) == ([], [], [])
    assert kept.campaign_ids == [asked_for.campaign_id]
    # The fence leaves out the families the plan locked, as one org and name array.
    fence = follows["fence"]
    orgs = fence.index(["acme", "acme"])
    assert fence[orgs + 1] == ["ledger", "ledger-fork"]


async def test_an_ask_with_no_due_campaign_is_deleted(
    follows: dict[str, Any],
) -> None:
    """Its campaigns are recounted; with none complete and unpublished the ask goes."""
    running, published = campaign("open"), campaign(published_at=EARLIER)
    store = Asks([ask(1, [running, published])], [running, published])

    assert await finish(store, 1) == []

    ids = {running.campaign_id, published.campaign_id}
    assert store.log == [
        ("lock families", set()),
        "project",
        ("recount", ids, True, False),
        ("mark", ids, [], [], False),
        "commit",
    ]
    assert store.asks == {}


async def test_each_due_campaign_gets_its_own_publish_ask(
    follows: dict[str, Any],
) -> None:
    """The ask keeps the first due campaign by id, and each other one gets a new ask,
    keyed at the flush, so each publishes and retries on its own."""
    due = sorted((campaign() for _ in range(3)), key=lambda row: row.campaign_id)
    running = campaign("open")
    store = Asks([ask(5, [due[2], running, due[0], due[1]])], [*due, running])

    assert await finish(store, 5) == [5, 6, 7]

    assert {key: row.campaign_ids for key, row in store.asks.items()} == {
        5: [due[0].campaign_id],
        6: [due[1].campaign_id],
        7: [due[2].campaign_id],
    }
    assert all(row.job_ids == [] for row in store.asks.values())


@pytest.fixture
def publishes(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The publish calls, each with its session, and the `outcome` each one gives."""
    state = SimpleNamespace(outcome="published", calls=[])

    async def database_now(session: AskSession) -> datetime:
        """The database clock, read on *session*."""
        return NOW

    async def publish_campaign_outcome(
        session: AskSession, campaign_id: UUID, now: datetime
    ) -> str:
        """Record the publish and give the outcome the test chose."""
        state.calls.append((session, campaign_id, now))
        return state.outcome

    monkeypatch.setattr(campaign_follow_asks, "database_now", database_now)
    monkeypatch.setattr(
        campaign_reconcile, "publish_campaign_outcome", publish_campaign_outcome
    )
    return state


@pytest.mark.parametrize(
    ("outcome", "done"), [("published", True), ("finished", True), ("retry", False)]
)
async def test_a_publish_ask_is_kept_only_for_a_retry(
    publishes: SimpleNamespace, outcome: str, done: bool
) -> None:
    """The ask, locked in its own transaction, publishes its campaign on a separate
    session at the database's time, and is deleted unless the publish must retry."""
    owner = campaign()
    store = Asks([ask(3, [owner])])
    publishes.outcome = outcome

    assert await campaign_follow_asks.finish_publish_ask(store.factory, 3) is done

    owner_session, publisher = store.sessions
    assert publishes.calls == [(publisher, owner.campaign_id, NOW)]
    assert publisher is not owner_session
    assert (3 in store.asks) is not done
    assert store.log == ["commit"]


async def test_a_publish_ask_already_gone_is_done(
    publishes: SimpleNamespace,
) -> None:
    """An ask another drain finished publishes nothing."""
    store = Asks([ask(4)])

    assert await campaign_follow_asks.finish_publish_ask(store.factory, 3) is True

    assert publishes.calls == []
    assert list(store.asks) == [4]


@pytest.fixture
def drained(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`finish_ask` and `finish_publish_ask` as the drain calls them: each logs its
    ask, and the test maps an ask to its publish asks, its done flag or an error."""
    state: dict[str, Any] = {"split": {}, "done": {}, "raises": set()}

    async def finish_ask(session: AskSession, ask_id: int) -> list[int]:
        """Log the ask; raise for one in `raises`, else give its publish asks."""
        session.log.append(("finish", ask_id))
        if ("finish", ask_id) in state["raises"]:
            raise RuntimeError(f"follow {ask_id} failed")
        return state["split"].get(ask_id, [])

    async def finish_publish_ask(factory: Any, ask_id: int) -> bool:
        """Log the publish; raise for one in `raises`, else give its done flag."""
        async with factory() as session:
            session.log.append(("publish", ask_id))
        if ("publish", ask_id) in state["raises"]:
            raise RuntimeError(f"publish {ask_id} failed")
        return state["done"].get(ask_id, True)

    monkeypatch.setattr(campaign_follow_asks, "finish_ask", finish_ask)
    monkeypatch.setattr(campaign_follow_asks, "finish_publish_ask", finish_publish_ask)
    return state


async def test_the_drain_finishes_each_ask_past_one_that_fails(
    drained: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Asks are finished in id order, each committed before its publish asks run; a
    failed follow rolls back and is logged, and later asks still run."""
    store = Asks([ask(3), ask(1), ask(2)])
    drained["raises"] = {("finish", 1)}
    drained["split"] = {2: [2, 4]}

    assert await campaign_follow_asks.drain_follow_asks(store.factory) == (True, True)

    assert store.log == [
        ("finish", 1),
        "rollback",
        ("finish", 2),
        "commit",
        ("publish", 2),
        ("publish", 4),
        ("finish", 3),
        "commit",
    ]
    assert "campaign follow ask failed ask=1" in caplog.text


@pytest.mark.parametrize(
    ("raises", "done", "failed"),
    [
        (set(), {}, False),
        (set(), {4: False}, True),
        ({("publish", 2)}, {}, True),
    ],
    ids=["published", "retry", "raised"],
)
async def test_a_publish_retry_or_error_fails_the_pass(
    drained: dict[str, Any],
    raises: set[tuple[str, int]],
    done: dict[int, bool],
    failed: bool,
) -> None:
    """A publish ask kept to retry fails the pass so it runs again; one that raises
    skips its siblings, already committed asks, and the next ask still runs."""
    store = Asks([ask(2), ask(3)])
    drained["raises"], drained["done"], drained["split"] = raises, done, {2: [2, 4]}

    assert await campaign_follow_asks.drain_follow_asks(store.factory) == (True, failed)

    publishes = [entry for entry in store.log if entry[0] == "publish"]
    assert publishes == (
        [("publish", 2)] if raises else [("publish", 2), ("publish", 4)]
    )
    assert ("finish", 3) in store.log


async def test_an_empty_drain_reports_nothing_found(drained: dict[str, Any]) -> None:
    """With no ask stored the drain reports no work and no failure."""
    assert await campaign_follow_asks.drain_follow_asks(Asks().factory) == (
        False,
        False,
    )
