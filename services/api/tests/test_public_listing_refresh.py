"""The public listing refresh: which parts a pass builds, holds, keeps and drops."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import public_benchmarks as subject
from ge_api.services.analyze_parts import EVIDENCE
from ge_core.task_taxonomy import TaxonomyAxis

LISTING = UUID(int=1)
BENCHMARK = UUID(int=2)
SETTINGS = UUID(int=3)
BOARD = UUID(int=4)
NOW = datetime(2026, 12, 8, tzinfo=UTC)
FAMILIES = {("acme", "one"), ("acme", "two"), ("acme", "three")}
BYTASK = [f"bytask:{key}:0" for key in subject.MEASURED]
SOURCED = {"leaderboard", "analysis", "measures", *BYTASK}
OTHER_BOARD = UUID(int=9)


class _Built:
    """A built document: the refresh only asks a model for its JSON."""

    def __init__(self, content: dict[str, Any]) -> None:
        """Hold the content the document dumps."""
        self.content = content

    def model_dump(self, mode: str) -> dict[str, Any]:
        """Return the content, as the closed models do for JSON."""
        assert mode == "json"
        return self.content


def _sql(statement: Any) -> str:
    """The statement as PostgreSQL text with its values written in."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _read(name: str, *domains: str) -> SimpleNamespace:
    """A member read carrying domain terms, as the label rows are drawn from."""
    terms = [SimpleNamespace(key=key, primary=True, confidence=0.9) for key in domains]
    return SimpleNamespace(
        qualified_name=f"acme/{name}",
        version=1,
        domains=terms,
        capabilities=[],
        environments=[],
    )


def _member(ordinal: int, name: str) -> SimpleNamespace:
    """A member row with the fields the refresh reads."""
    task = SimpleNamespace(org="acme", name=name, task_id=UUID(int=100 + ordinal))
    return SimpleNamespace(membership=SimpleNamespace(ordinal=ordinal), task=task)


class Refresh:
    """Run the real `refresh_listing` over fake reads and record what it hands on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the fake reads and builders; nothing is stored yet."""
        self.members = [_member(1, "one"), _member(2, "two"), _member(51, "three")]
        self.fingerprints = {0: "fp0", 1: "fp1"}
        self.stored: dict[str, str] = {}
        self.items: list[str] = ["row"]
        self.items_error: Exception | None = None
        self.page: Any = SimpleNamespace(
            page={"rows": 1}, page_orders={"asc": [0]}, computed_at=NOW, board_id=BOARD
        )
        self.board_parts = [
            (BOARD, EVIDENCE + "b", "d3"),
            (BOARD, EVIDENCE + "a", "d1"),
            (BOARD, "other:x", "d4"),
            (OTHER_BOARD, EVIDENCE + "c", "d5"),
        ]
        self.reads: list[Any] = []
        self.by_task_parts = list(BYTASK)
        self.going = False
        self.analysis: _Built | None = _Built({"analysis": "built"})
        self.benchmark = SimpleNamespace(name="Bench", owner_id=UUID(int=5))
        self.listing: Any = SimpleNamespace(
            listing_id=LISTING,
            benchmark_id=BENCHMARK,
            settings_id=SETTINGS,
            source_digests={},
            refreshed_at=None,
        )
        self.events: list[tuple[Any, ...]] = []
        self.statements: list[Any] = []
        self.session: Any = SimpleNamespace(
            get=AsyncMock(return_value=self.benchmark),
            scalar=self.scalar,
            execute=self.execute,
            flush=AsyncMock(),
        )
        fakes = {
            "_stored": self.read_stored,
            "_members": self.read_members,
            "_task_documents": self.task_documents,
            "_fingerprints": self.read_fingerprints,
            "_run_chunk": self.run_chunk,
            "_stranger_items": self.stranger_items,
            "page_selection": self.selection,
            "public_sectors": self.sectors,
            "_analysis": self.build_analysis,
            "public_measures": self.read_measures,
            "_measures": self.build_measures,
            "_by_task": self.by_task,
            "_leaderboard": self.build_leaderboard,
            "run_going_on": self.going_on,
            "counted_trials": self.counted,
            "pass_count": self.count,
            "_store": self.store,
            "_store_status": self.store_status,
        }
        for name, fake in fakes.items():
            monkeypatch.setattr(subject, name, fake)

    async def scalar(self, statement: Any) -> Any:
        """Answer `now()`, or the display name of the user the statement filters on."""
        sql = _sql(statement)
        if "now()" in sql:
            return NOW
        return "Owner" if f"user_id = '{self.benchmark.owner_id}'" in sql else None

    async def execute(self, statement: Any) -> Any:
        """Answer the page of the setup filtered on, or that board's evidence."""
        self.statements.append(statement)
        sql = _sql(statement)
        if "analyze_board_parts" in sql:
            prefix = re.search(r"LIKE '(.*?)' \|\|", sql)
            assert prefix, sql
            rows = [
                (part, digest)
                for board, part, digest in self.board_parts
                if f"board_id = '{board}'" in sql and part.startswith(prefix.group(1))
            ]
            ordered = (
                sorted(rows) if "ORDER BY analyze_board_parts.part" in sql else rows
            )
            return SimpleNamespace(tuples=lambda: iter(ordered))
        page = (
            self.page if f"settings_id = '{self.listing.settings_id}'" in sql else None
        )
        return SimpleNamespace(one_or_none=lambda: page)

    async def read_stored(self, _session: Any, listing_id: UUID) -> dict[str, str]:
        """Return the digests stored for the listing asked about, else none."""
        self.events.append(("stored", listing_id))
        return dict(self.stored) if listing_id == self.listing.listing_id else {}

    async def read_members(self, _session: Any, benchmark_id: UUID) -> list[Any]:
        """Return the asked benchmark's members in saved order, or none for another."""
        self.events.append(("members", benchmark_id))
        if benchmark_id != self.listing.benchmark_id:
            return []
        return list(self.members)

    async def task_documents(
        self, _session: Any, chunks: dict[int, list[Any]]
    ) -> tuple[list[subject._Document], list[Any]]:
        """Return one task list per chunk, naming each chunk's ordinals."""
        return [
            subject._Document(
                f"tasks:{number}", {"tasks": [m.membership.ordinal for m in chunk]}
            )
            for number, chunk in chunks.items()
        ], self.reads

    async def read_fingerprints(
        self, _session: Any, _chunks: dict[int, list[Any]]
    ) -> dict[int, str]:
        """Return each chunk's run fingerprint."""
        return self.fingerprints

    async def run_chunk(self, _session: Any, chunk: list[Any]) -> _Built:
        """Build one chunk's run rows, recording which members it was asked for."""
        ordinals = [member.membership.ordinal for member in chunk]
        self.events.append(("run_chunk", ordinals))
        return _Built({"runs": ordinals})

    async def stranger_items(self, _session: Any, _listing: Any) -> list[str]:
        """Return the stranger's leaderboard rows, or the configured failure."""
        self.events.append(("items",))
        if self.items_error is not None:
            raise self.items_error
        return self.items

    async def selection(
        self,
        _session: Any,
        _benchmark: Any,
        settings_id: UUID,
        principal: Any,
        items: Any,
    ) -> str:
        """Record the one stranger selection both sections share."""
        assert principal is subject.STRANGER
        self.events.append(("selection", settings_id, list(items)))
        return "chosen"

    async def sectors(self, *args: Any) -> tuple[str, str]:
        """Record the sector read: rows, labels and the shared selection."""
        assert args[3] is subject.STRANGER
        self.events.append(("sectors", list(args[4]), list(args[5]), args[6]))
        return "sectors", "keys"

    def build_analysis(self, sectors: Any, keys: Any, items: Any) -> _Built | None:
        """Return the configured analysis, or none as a failed sector gate does."""
        assert (sectors, keys) == ("sectors", "keys")
        return self.analysis

    async def read_measures(self, *args: Any) -> tuple[str, str, str, str, str]:
        """Record the measures read, with the rows, measures and shared selection."""
        assert args[3] is subject.STRANGER
        self.events.append(("measures_read", list(args[4]), args[5], args[6]))
        return "configs", "rounds", "keys", "published", "cells"

    def build_measures(self, *args: Any) -> _Built:
        """Return a measures part naming the rows it was built from."""
        assert args[:4] == ("configs", "rounds", "keys", "published")
        return _Built({"measures": list(args[4])})

    def by_task(self, cells: Any, _keys: Any, _published: Any, members: Any) -> Any:
        """Return the configured by-task parts, naming how many members they cover."""
        assert cells == "cells"
        return {
            name: _Built({"key": name.split(":")[1], "members": len(members)})
            for name in self.by_task_parts
        }

    def build_leaderboard(self, items: Any, name: str, task_count: int) -> _Built:
        """Return a leaderboard part naming the rows, benchmark and count."""
        return _Built({"name": name, "task_count": task_count, "items": list(items)})

    async def going_on(self, _session: Any, families: Any, counted: Any) -> bool:
        """Record which families and trials the run check was asked about."""
        self.events.append(("going", set(families), counted))
        return self.going

    def counted(self, principal: Any) -> tuple[str, bool]:
        """Stand in for the trials the stranger counts."""
        return "counted", principal is subject.STRANGER

    def count(self, name: str, value: int) -> None:
        """Record a pass counter."""
        self.events.append(("count", name, value))

    async def store(
        self,
        _session: Any,
        listing_id: UUID,
        documents: list[Any],
        gone: set[str],
        stored: dict[str, str],
    ) -> int:
        """Record what the pass tells the store to write and to drop."""
        self.events.append(("store", listing_id, list(documents), set(gone), stored))
        return 7

    async def store_status(self, _session: Any, listing: Any) -> None:
        """Record the status part's creation."""
        self.events.append(("status", listing.listing_id))

    def board_reads(self) -> list[str]:
        """The SQL of each board-part read the last pass made."""
        texts = [_sql(statement) for statement in self.statements]
        return [text for text in texts if "analyze_board_parts" in text]

    def calls(self, name: str) -> list[tuple[Any, ...]]:
        """The arguments of each recorded event of one kind, in order."""
        return [event[1:] for event in self.events if event[0] == name]

    @property
    def documents(self) -> dict[str, dict[str, Any]]:
        """The last pass's documents by part name."""
        return {d.part: d.content for d in self.calls("store")[-1][1]}

    @property
    def gone(self) -> set[str]:
        """The parts the last pass told the store to drop."""
        return self.calls("store")[-1][2]

    @property
    def digests(self) -> dict[str, str]:
        """A copy of the listing's recorded source digests."""
        return dict(self.listing.source_digests)

    async def run(self) -> int:
        """Run one pass from a clean event log and return what it reports written."""
        self.events = []
        self.statements = []
        return await subject.refresh_listing(self.session, self.listing)

    def settle(self) -> None:
        """Treat the last pass's writes and drops as stored for the next pass."""
        _, documents, gone, _ = self.calls("store")[-1]
        kept = {
            part: digest for part, digest in self.stored.items() if part not in gone
        }
        status = {subject.STATUS: subject._STATUS_DIGEST}
        self.stored = kept | {d.part: d.digest for d in documents} | status

    async def next_pass(self) -> int:
        """Settle the last pass's writes, then run another."""
        self.settle()
        return await self.run()


@pytest.fixture
def refresh(monkeypatch: pytest.MonkeyPatch) -> Refresh:
    """A refresh over three members in two chunks, with nothing stored."""
    return Refresh(monkeypatch)


@pytest.mark.asyncio
async def test_first_build_stores_every_part_and_records_each_source(
    refresh: Refresh,
) -> None:
    """A listing with nothing stored gets every part and a source for each."""
    # Review finding shown invalid: 7 is no count this pass computes, so this fails
    # unless `refresh_listing` returns what `_store` reported.
    assert await refresh.run() == 7
    assert refresh.documents == {
        "card": {"name": "Bench", "owner": "Owner", "task_count": 3},
        "tasks:0": {"tasks": [1, 2]},
        "tasks:1": {"tasks": [51]},
        "runs:0": {"runs": [1, 2]},
        "runs:1": {"runs": [51]},
        "leaderboard": {"name": "Bench", "task_count": 3, "items": ["row"]},
        "analysis": {"analysis": "built"},
        "measures": {"measures": ["row"]},
        **{name: {"key": name.split(":")[1], "members": 3} for name in BYTASK},
    }
    assert refresh.gone == set()
    digests = refresh.digests
    assert set(digests) == {"runs:0", "runs:1", "shape"} | SOURCED
    assert (digests["runs:0"], digests["runs:1"]) == ("fp0", "fp1")
    assert digests["shape"] == subject._SHAPE_DIGEST
    assert not digests["analysis"].startswith("none:")
    assert not digests["measures"].startswith("none:")
    assert digests[BYTASK[0]] == (
        "a1f8621356a6aa4a202896542f6984c7d3eb228d2f7d83a03ba37473e0ee93b7"
    )
    assert len({digests[name] for name in BYTASK}) == len(BYTASK)
    assert refresh.calls("status") == [(LISTING,)]
    assert refresh.listing.refreshed_at == NOW
    refresh.session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_second_pass_over_unchanged_inputs_rebuilds_no_sourced_part(
    refresh: Refresh,
) -> None:
    """Nothing moved, so only the always-rebuilt card and task lists are handed on."""
    await refresh.run()
    first = refresh.digests
    await refresh.next_pass()
    assert set(refresh.documents) == {"card", "tasks:0", "tasks:1"}
    assert refresh.gone == set()
    assert refresh.digests == first
    assert refresh.calls("run_chunk") == []
    assert refresh.calls("items") == []
    assert refresh.calls("going") == []


@pytest.mark.asyncio
async def test_unchanged_run_fingerprint_is_not_rebuilt(refresh: Refresh) -> None:
    """Only the chunk whose fingerprint moved has its runs built and recorded again."""
    await refresh.run()
    refresh.fingerprints = {0: "fp0", 1: "moved"}
    await refresh.next_pass()
    assert refresh.calls("run_chunk") == [([51],)]
    assert refresh.documents["runs:1"] == {"runs": [51]}
    assert "runs:0" not in refresh.documents
    assert (refresh.digests["runs:0"], refresh.digests["runs:1"]) == ("fp0", "moved")


MOVES: dict[str, Callable[[Refresh], object]] = {
    "page": lambda r: setattr(r.page, "page", {"rows": 2}),
    "orders": lambda r: setattr(r.page, "page_orders", {"asc": [1]}),
    "name": lambda r: setattr(r.benchmark, "name", "Renamed"),
    "members": lambda r: r.members.append(_member(52, "four")),
    "no page": lambda r: setattr(r, "page", None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("move", MOVES)
async def test_each_input_of_the_leaderboard_source_rebuilds_it(
    refresh: Refresh, move: str
) -> None:
    """A moved page, order, name, member count or missing page rebuilds the board."""
    await refresh.run()
    first = refresh.digests
    MOVES[move](refresh)
    await refresh.next_pass()
    assert "leaderboard" in refresh.documents
    assert refresh.digests["leaderboard"] != first["leaderboard"]
    assert refresh.calls("items") == [()]


@pytest.mark.asyncio
@pytest.mark.parametrize("going", [True, False])
async def test_charts_wait_for_a_run_going_but_the_leaderboard_does_not(
    refresh: Refresh, going: bool
) -> None:
    """A run going holds a moved analysis and measures; the leaderboard follows."""
    await refresh.run()
    first = refresh.digests
    refresh.page.page = {"rows": 2}
    refresh.going = going
    await refresh.next_pass()
    digests = refresh.digests
    assert "leaderboard" in refresh.documents
    assert refresh.calls("going") == [(FAMILIES, ("counted", True))]
    charts = {"analysis", "measures", *BYTASK}
    if going:
        assert not charts & set(refresh.documents)
        assert {name: digests[name] for name in charts} == {n: first[n] for n in charts}
        assert refresh.gone == set()
        assert refresh.calls("count") == [
            ("listing_hold_analysis", 1),
            ("listing_hold_measures", 1),
        ]
        assert refresh.calls("selection") == []
    else:
        assert charts <= set(refresh.documents)
        assert digests["analysis"] != first["analysis"]
        assert digests["measures"] != first["measures"]
        assert refresh.calls("count") == [
            ("listing_hold_analysis", 0),
            ("listing_hold_measures", 0),
        ]
        assert len(refresh.calls("selection")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("going", [True, False])
async def test_a_moved_board_build_holds_only_the_measures(
    refresh: Refresh, going: bool
) -> None:
    """A rebuilt board moves `computed_at`: only the measures part follows, or waits."""
    await refresh.run()
    first = refresh.digests
    refresh.page.computed_at = NOW + timedelta(minutes=1)
    refresh.going = going
    await refresh.next_pass()
    digests = refresh.digests
    assert {"leaderboard", "analysis"} & set(refresh.documents) == set()
    assert digests["leaderboard"] == first["leaderboard"]
    assert digests["analysis"] == first["analysis"]
    assert ("measures" in refresh.documents) is not going
    assert (digests["measures"] == first["measures"]) is going
    assert refresh.calls("count") == [
        ("listing_hold_analysis", 0),
        ("listing_hold_measures", int(going)),
    ]


@pytest.mark.asyncio
async def test_a_first_build_is_never_held_by_a_run_going(refresh: Refresh) -> None:
    """A listing with no source yet builds every part, and asks no run check."""
    refresh.going = True
    await refresh.run()
    assert SOURCED.issubset(refresh.documents)
    assert refresh.calls("going") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [True, False])
async def test_a_listing_on_an_older_shape_rebuilds_during_a_run(
    refresh: Refresh, moved: bool
) -> None:
    """A part under an older shape is built at once, and the shape is recorded."""
    await refresh.run()
    refresh.listing.source_digests["shape"] = "older"
    if moved:
        refresh.page.page = {"rows": 2}
    refresh.going = True
    await refresh.next_pass()
    assert SOURCED.issubset(refresh.documents)
    assert refresh.calls("going") == []
    assert refresh.digests["shape"] == subject._SHAPE_DIGEST


@pytest.mark.asyncio
async def test_a_failed_sector_gate_stores_a_marker_and_no_later_sector_work(
    refresh: Refresh,
) -> None:
    """A gate-failed analysis stores `none:` and the same source is not read again."""
    refresh.analysis = None
    refresh.going = True
    await refresh.run()
    assert len(refresh.calls("sectors")) == 1
    assert "analysis" not in refresh.documents
    marker = refresh.digests["analysis"]
    assert marker.startswith("none:")
    await refresh.next_pass()
    assert refresh.calls("sectors") == []
    assert refresh.calls("going") == []
    assert "analysis" not in refresh.documents
    assert refresh.digests["analysis"] == marker


@pytest.mark.asyncio
async def test_no_leaderboard_rows_store_markers_and_skip_the_stranger_reads(
    refresh: Refresh,
) -> None:
    """A setup with no rows still lists the benchmark, with the charts marked absent."""
    refresh.items = []
    await refresh.run()
    assert refresh.documents["leaderboard"]["items"] == []
    assert not {"analysis", "measures", *BYTASK} & set(refresh.documents)
    assert refresh.digests["analysis"].startswith("none:")
    assert refresh.digests["measures"].startswith("none:")
    assert not [name for name in refresh.digests if name.startswith("bytask:")]
    assert refresh.calls("selection") == []
    assert refresh.calls("sectors") == []
    assert refresh.calls("measures_read") == []
    marked = refresh.digests
    await refresh.next_pass()
    assert refresh.calls("items") == []
    assert set(refresh.documents) == {"card", "tasks:0", "tasks:1"}
    assert refresh.digests == marked


@pytest.mark.asyncio
async def test_both_sections_read_the_one_stranger_selection(refresh: Refresh) -> None:
    """The selection is taken once per pass and handed to both reads."""
    await refresh.run()
    assert refresh.calls("items") == [()]
    assert refresh.calls("selection") == [(SETTINGS, ["row"])]
    assert refresh.calls("sectors") == [(["row"], [], "chosen")]
    assert refresh.calls("measures_read") == [(["row"], subject.MEASURED, "chosen")]


def _drop_unlisted_measure(refresh: Refresh) -> None:
    """Forget one measure's first chunk everywhere, so stored and expected agree."""
    refresh.stored.pop(BYTASK[0])
    refresh.listing.source_digests.pop(BYTASK[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "extra", "unlisted"])
async def test_a_missing_or_extra_by_task_part_rebuilds_measures_during_a_run(
    refresh: Refresh, fault: str
) -> None:
    """A broken by-task set rebuilds measures at once; the analysis still waits."""
    await refresh.run()
    refresh.settle()
    refresh.page.page = {"rows": 2}
    refresh.going = True
    if fault == "missing":
        refresh.stored.pop(BYTASK[0])
    elif fault == "extra":
        refresh.stored["bytask:ghost:0"] = "stale"
    else:
        _drop_unlisted_measure(refresh)
    await refresh.run()
    assert {"measures", *BYTASK} <= set(refresh.documents)
    assert "analysis" not in refresh.documents
    assert ("bytask:ghost:0" in refresh.gone) is (fault == "extra")
    assert "bytask:ghost:0" not in refresh.digests


@pytest.mark.asyncio
async def test_a_removed_chunk_is_dropped_with_its_digest_and_nothing_else(
    refresh: Refresh,
) -> None:
    """Only the parts of a chunk with no member are told to go; the rest stay named."""
    await refresh.run()
    refresh.members = refresh.members[:2]
    await refresh.next_pass()
    assert refresh.gone == {"tasks:1", "runs:1"}
    assert "runs:1" not in refresh.digests
    assert refresh.digests["runs:0"] == "fp0"
    assert {"card", "leaderboard", "status"}.isdisjoint(refresh.gone)
    assert refresh.documents["card"]["task_count"] == 2


@pytest.mark.asyncio
async def test_an_evidence_digest_moves_only_the_analysis(refresh: Refresh) -> None:
    """The board's evidence parts feed the analysis source and no other part's."""
    await refresh.run()
    first = refresh.digests
    refresh.board_parts[1] = (BOARD, EVIDENCE + "a", "d2")
    await refresh.next_pass()
    assert "analysis" in refresh.documents
    assert refresh.digests["analysis"] != first["analysis"]
    assert not {"leaderboard", "measures"} & set(refresh.documents)
    assert refresh.digests["leaderboard"] == first["leaderboard"]
    assert refresh.digests["measures"] == first["measures"]


NOISE: dict[str, Callable[[Refresh], object]] = {
    "another board": lambda r: r.board_parts.__setitem__(
        3, (OTHER_BOARD, EVIDENCE + "c", "moved")
    ),
    "another part": lambda r: r.board_parts.__setitem__(2, (BOARD, "other:x", "moved")),
    "row order": lambda r: r.board_parts.reverse(),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("noise", NOISE)
async def test_only_the_boards_own_evidence_in_part_order_feeds_the_analysis(
    refresh: Refresh, noise: str
) -> None:
    """Another board's part, a non-evidence part and row order move no source."""
    await refresh.run()
    first = refresh.digests
    NOISE[noise](refresh)
    await refresh.next_pass()
    assert set(refresh.documents) == {"card", "tasks:0", "tasks:1"}
    assert refresh.digests == first


@pytest.mark.asyncio
async def test_a_moved_label_reaches_the_sector_read_and_rebuilds_only_the_analysis(
    refresh: Refresh,
) -> None:
    """The members' terms go to the sector read and are part of the analysis source."""
    refresh.reads = [_read("one", "web")]
    await refresh.run()
    labels = refresh.calls("sectors")[0][1]
    assert [(i.task, i.axis, i.term_key, i.is_primary) for i in labels] == [
        ("acme/one", TaxonomyAxis.DOMAIN.value, "web", True)
    ]
    first = refresh.digests
    refresh.reads = [_read("one", "web", "ml")]
    await refresh.next_pass()
    assert set(refresh.documents) == {"card", "tasks:0", "tasks:1", "analysis"}
    assert refresh.digests["analysis"] != first["analysis"]


@pytest.mark.asyncio
@pytest.mark.parametrize("part", ["runs:0", "leaderboard", "analysis", "measures"])
async def test_a_part_no_longer_stored_is_rebuilt_though_its_digest_is_remembered(
    refresh: Refresh, part: str
) -> None:
    """A part that vanished from storage is built again, not trusted from its digest."""
    await refresh.run()
    refresh.settle()
    refresh.stored.pop(part)
    await refresh.run()
    assert part in refresh.documents


@pytest.mark.asyncio
async def test_a_rebuilt_measures_forgets_the_by_task_parts_it_no_longer_builds(
    refresh: Refresh,
) -> None:
    """A by-task part the new measures omit is told to go and its digest is dropped."""
    await refresh.run()
    refresh.settle()
    refresh.by_task_parts = BYTASK[:-1]
    refresh.page.computed_at = NOW + timedelta(minutes=1)
    await refresh.run()
    assert BYTASK[-1] in refresh.gone
    assert BYTASK[-1] not in refresh.digests
    assert set(BYTASK[:-1]) <= set(refresh.documents)


@pytest.mark.asyncio
async def test_evidence_is_read_for_the_stored_board_only(refresh: Refresh) -> None:
    """A page with a board reads that board's evidence parts; one without reads none."""
    await refresh.run()
    reads = refresh.board_reads()
    assert len(reads) == 1 and f"board_id = '{BOARD}'" in reads[0]
    refresh.page.board_id = None
    await refresh.run()
    assert refresh.board_reads() == []
    refresh.page = None
    await refresh.run()
    assert refresh.board_reads() == []


@pytest.mark.asyncio
async def test_a_failing_stranger_read_leaves_the_listing_untouched(
    refresh: Refresh,
) -> None:
    """A benchmark the stranger cannot read raises before anything is stored."""
    await refresh.run()
    before = refresh.digests
    refresh.listing.refreshed_at = None
    refresh.page.page = {"rows": 2}
    refresh.items_error = RuntimeError("not readable")
    refresh.settle()
    with pytest.raises(RuntimeError, match="not readable"):
        await refresh.run()
    assert refresh.calls("store") == []
    assert refresh.digests == before
    assert refresh.listing.refreshed_at is None
