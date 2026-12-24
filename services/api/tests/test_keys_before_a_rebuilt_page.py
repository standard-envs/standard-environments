"""A rebuild answers the asks of the runs whose covered trials hold no key before it
opens the page's transaction, as a page covering such a trial has no reader key."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import analyze_stats, leaderboard_model_refresh, run_list_rows
from ge_api.services.analyze_rebuild import RebuildPass

OWNER, SETUP, BOARD = UUID(int=1), UUID(int=2), UUID(int=3)
COUNTED, UNCOUNTED = UUID(int=11), UUID(int=12)
RUN, OTHER_RUN, THIRD_RUN = UUID(int=21), UUID(int=22), UUID(int=23)
STAMP = datetime(2026, 12, 1, tzinfo=UTC)


class Rebuild:
    """A rebuild's database: open *asks*, the asked runs' *unkeyed* trials, and in order
    each answered batch, each transaction opened and the page's store."""

    def __init__(
        self, asks: list[tuple[int, UUID]], unkeyed: list[tuple[UUID, UUID]]
    ) -> None:
        """Hold each open ask with its run, and each run's trials that have no key."""
        self.asks, self.unkeyed = asks, unkeyed
        self.steps: list[object] = []
        self.reads: list[sa.Select] = []

    @asynccontextmanager
    async def __call__(self):
        """Open a session, which is this same database."""
        yield self

    @asynccontextmanager
    async def begin(self):
        """Open the transaction a page is stored in."""
        self.steps.append("transaction")
        yield

    async def execute(self, statement: sa.Select) -> MagicMock:
        """The open asks, or the one setup left to build; nothing is left after it."""
        rows: list[object] = []
        if "trial_keys" in str(statement):
            self.reads.append(statement)
            rows = self.unkeyed
        elif "run_list_asks" in str(statement):
            self.reads.append(statement)
            (jobs,) = statement.compile().params.values()
            rows = [ask for ask in self.asks if ask[1] in jobs]
        elif "stored" not in self.steps:
            rows = [(SETUP, STAMP)]
        result = MagicMock()
        result.all.return_value = rows
        result.__iter__.side_effect = lambda: iter(rows)
        return result

    async def scalar(self, _statement: sa.Select) -> SimpleNamespace:
        """The setup being built."""
        return SimpleNamespace(dirty=True, updated_at=STAMP)

    async def scalars(self, _statement: sa.Select) -> list[UUID]:
        """The setup's stored board."""
        return [BOARD]

    async def store(self, _session: object) -> None:
        """Store the page."""
        self.steps.append("stored")

    def cover(self) -> None:
        """Cover a counted trial and one a row carries uncounted, as each build does."""
        sample = SimpleNamespace(trial_id=UNCOUNTED, group_id=UUID(int=31))
        analyze_stats._carried([COUNTED], [SimpleNamespace(evidence=[sample])])


async def _group(database: Rebuild) -> RebuildPass:
    """Rebuild one group's board, the step every benchmark and dataset group takes."""

    async def refresh(_read: object) -> analyze_stats.Computed:
        """Compute the page."""
        database.cover()
        return analyze_stats.Computed(AsyncMock(), database.store)

    owner = ("benchmark", OWNER)
    return await analyze_stats._rebuild_step(
        database, owner, "group", refresh, [BOARD], {}, sa.select(sa.null())
    )


async def _setup(database: Rebuild) -> RebuildPass:
    """Rebuild one owner's marked model setup."""
    return await leaderboard_model_refresh.rebuild_model_group_settings(
        database, "dataset", OWNER
    )


@pytest.fixture
def rebuild(monkeypatch):
    """Make a database whose boards carry no mark and whose runs are only recorded."""

    def make(asks: list[tuple[int, UUID]], unkeyed: list[tuple[UUID, UUID]]) -> Rebuild:
        """Hand both drivers a database holding *asks* and *unkeyed* trials."""
        database = Rebuild(asks, unkeyed)

        async def build(_read: object, _settings: object):
            """Compute the setup's page."""
            database.cover()
            return database.store

        async def answer(_factory: object, asked: list[tuple[int, UUID]]) -> None:
            """Record the asks one commit answers."""
            database.steps.append(asked)

        for module in (analyze_stats, leaderboard_model_refresh):
            monkeypatch.setattr(module, "reading", lambda sessions: sessions)
            monkeypatch.setattr(module, "marks_of", AsyncMock(return_value={}))
            monkeypatch.setattr(module, "scored_changes", AsyncMock(return_value={}))
        monkeypatch.setattr(analyze_stats, "_moved", AsyncMock(return_value=False))
        setups = leaderboard_model_refresh
        monkeypatch.setattr(setups, "build_model_group_settings", build)
        monkeypatch.setattr(setups, "_stamp_built", AsyncMock())
        monkeypatch.setattr(run_list_rows, "_answer", answer)
        return database

    return make


@pytest.mark.parametrize("driver", [_group, _setup])
async def test_a_rebuild_answers_its_unkeyed_runs_before_it_stores_the_page(
    rebuild, driver
) -> None:
    """The keys of a run with a covered trial commit first, counted or not, each ask
    answered once; a run whose unkeyed trial the page does not cover is left alone."""
    asks = [(7, RUN), (8, OTHER_RUN), (9, RUN), (10, THIRD_RUN)]
    unkeyed = [(RUN, COUNTED), (RUN, UNCOUNTED), (THIRD_RUN, UNCOUNTED)]
    database = rebuild(asks, [*unkeyed, (OTHER_RUN, UUID(int=13))])

    assert await driver(database) == RebuildPass()

    answered = [(7, RUN), (9, RUN), (10, THIRD_RUN)]
    assert database.steps == [answered, "transaction", "stored"]
    trials, open_asks = (
        " ".join(str(read.compile(dialect=postgresql.dialect())).split())
        for read in database.reads
    )
    assert trials == (
        "SELECT trials.job_id, trials.trial_id FROM trials WHERE trials.job_id IN "
        "(SELECT run_list_asks.job_id FROM run_list_asks) AND NOT (EXISTS (SELECT * "
        "FROM trial_keys WHERE trial_keys.trial_id = trials.trial_id))"
    )
    assert "WHERE run_list_asks.job_id = ANY (" in open_asks
    assert open_asks.endswith("ORDER BY run_list_asks.ask_id")


@pytest.mark.parametrize("driver", [_group, _setup])
async def test_a_rebuild_whose_trials_hold_their_keys_answers_no_run(
    rebuild, driver
) -> None:
    """The page is stored at once after one read, and no run's lock is taken."""
    database = rebuild([(7, RUN)], [])

    assert await driver(database) == RebuildPass()

    assert len(database.reads) == 1
    assert database.steps == ["transaction", "stored"]


@pytest.mark.parametrize("driver", [_group, _setup])
async def test_a_run_that_cannot_be_answered_leaves_the_page_stored(
    rebuild, driver, monkeypatch
) -> None:
    """A failing run is withheld, as the run pass does it, and the page is stored."""
    database = rebuild([(7, RUN)], [(RUN, COUNTED)])
    withheld = AsyncMock()
    monkeypatch.setattr(
        run_list_rows, "_answer", AsyncMock(side_effect=RuntimeError("bad run"))
    )
    monkeypatch.setattr(run_list_rows, "_withhold", withheld)

    assert await driver(database) == RebuildPass()

    withheld.assert_awaited_once_with(database, [(7, RUN)])
    assert database.steps == ["transaction", "stored"]
