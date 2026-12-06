"""The landing's /benchmarks/ cards: the API writes what a visitor may read to KV.
Every test is a mock; none opens a database."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy.dialects import postgresql

import ge_api.services.site_counts as site_counts_service

RANDOM = UUID("8f0e2c1a-5b7d-4c3e-9a11-2d6f7e8a9b0c")
ALPHA = UUID("11111111-2222-4333-8444-555555555555")
#: What `services/public_benchmarks.py` stores in a `card` part.
CARD = {"name": "RandomBench", "owner": "David Bednarczyk", "task_count": 275}
#: Cloudflare's answer to a real PUT of a key, recorded 2026-11-02 for the counts key.
_PUT_OK: dict[str, Any] = {
    "result": None,
    "errors": [],
    "messages": [],
    "success": True,
}


class _Rows:
    """A result whose rows are fixed."""

    def __init__(self, rows: list[tuple[UUID, Any]]) -> None:
        """Keep the rows."""
        self._rows = rows

    def all(self) -> list[tuple[UUID, Any]]:
        """Every row, as a database returns them."""
        return self._rows


class _Session:
    """A session that answers any select with fixed rows and records the statement."""

    def __init__(self, rows: list[tuple[UUID, Any]], broken: bool = False) -> None:
        """Keep the rows; `broken` makes the read fail."""
        self.rows = rows
        self.broken = broken
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Rows:
        """Record the statement and answer the rows, or raise when `broken`."""
        self.statements.append(statement)
        if self.broken:
            raise RuntimeError("database unavailable")
        return _Rows(self.rows)


def _lending(session: _Session, opened: list[int] | None = None):
    """A sessionmaker stand-in that hands out *session* and counts each opening."""

    @asynccontextmanager
    async def lend():
        """Yield the test's session."""
        if opened is not None:
            opened.append(1)
        yield session

    return lend


class _Kv:
    """Records each card push, or raises when `broken`."""

    def __init__(self, broken: bool = False) -> None:
        """Start with no pushes."""
        self.pushed: list[site_counts_service.SiteBenchmarksOut] = []
        self.counts: list[site_counts_service.SiteCountsOut] = []
        self.broken = broken

    async def put(self, counts: site_counts_service.SiteCountsOut) -> None:
        """Keep the pushed counts."""
        self.counts.append(counts)

    async def put_benchmarks(
        self, cards: site_counts_service.SiteBenchmarksOut
    ) -> None:
        """Keep the pushed cards."""
        if self.broken:
            raise RuntimeError("cloudflare unavailable")
        self.pushed.append(cards)


def test_the_cards_come_only_from_the_card_part_a_signed_out_visitor_reads() -> None:
    """The select reads the listing id then the value of the card part Zero reads."""
    sql = str(
        site_counts_service.public_cards_select().compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql.startswith(
        "SELECT public_benchmark_parts.listing_id, public_benchmark_parts.value"
    )
    assert "FROM public_benchmark_parts" in sql
    assert "public_benchmark_parts.part = 'card'" in sql
    assert "JOIN" not in sql


async def test_a_stored_card_is_written_with_its_listing_id() -> None:
    """A card part becomes one entry: the listing's id and the card's three fields."""
    out = await site_counts_service.read_site_benchmarks(_Session([(RANDOM, CARD)]))
    assert out.model_dump(mode="json") == {
        "cards": [{"listing_id": str(RANDOM), **CARD}]
    }


async def test_a_card_that_does_not_fit_the_closed_shape_is_never_written(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A part with an extra field or a wrong type stays out of the KV value."""
    rows: list[tuple[UUID, Any]] = [
        (RANDOM, CARD),
        (ALPHA, {**CARD, "name": "Leaky", "reviewer_email": "private@example.com"}),
        (UUID(int=3), {**CARD, "name": "Mistyped", "task_count": "many"}),
        (UUID(int=4), "not a document"),
    ]
    with caplog.at_level(logging.WARNING):
        out = await site_counts_service.read_site_benchmarks(_Session(rows))
    body = out.model_dump_json()
    assert [card.listing_id for card in out.cards] == [RANDOM]
    assert "private@example.com" not in body
    assert "Leaky" not in body
    assert "Mistyped" not in body
    assert caplog.text.count("not a public card") == 3


async def test_no_listed_benchmark_writes_an_empty_list() -> None:
    """Unlisting the last benchmark pushes an empty card list."""
    out = await site_counts_service.read_site_benchmarks(_Session([]))
    assert out.model_dump(mode="json") == {"cards": []}


async def test_the_card_write_is_one_put_of_the_cards_json_to_its_own_key() -> None:
    """The push is one PUT to the namespace's `site-benchmarks` key."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Cloudflare's recorded answer."""
        seen.append(request)
        return httpx.Response(200, json=_PUT_OK)

    kv = site_counts_service.LandingKv(
        "acct", "ns", "kv-test-token", transport=httpx.MockTransport(answer)
    )
    cards = site_counts_service.SiteBenchmarksOut(
        cards=[site_counts_service.BenchmarkCardOut(listing_id=RANDOM, **CARD)]
    )
    await kv.put_benchmarks(cards)
    (request,) = seen
    assert request.method == "PUT"
    assert str(request.url) == (
        "https://api.cloudflare.com/client/v4/accounts/acct"
        "/storage/kv/namespaces/ns/values/site-benchmarks"
    )
    assert request.headers["authorization"] == "Bearer kv-test-token"
    assert json.loads(request.content) == {
        "cards": [{"listing_id": str(RANDOM), **CARD}]
    }


async def test_a_refused_card_write_raises() -> None:
    """A 200 that says `success: false` is a failed push, not a silent one."""

    def refuse(_request: httpx.Request) -> httpx.Response:
        """Cloudflare answering 200 with `success: false`."""
        return httpx.Response(200, json={**_PUT_OK, "success": False})

    kv = site_counts_service.LandingKv(
        "acct", "ns", "kv-test-token", transport=httpx.MockTransport(refuse)
    )
    with pytest.raises(RuntimeError):
        await kv.put_benchmarks(site_counts_service.SiteBenchmarksOut(cards=[]))


async def test_a_pass_pushes_the_cards_it_reads() -> None:
    """The publisher reads the cards in its own session and pushes them once."""
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(
        _lending(_Session([(RANDOM, CARD)])), kv
    )
    await publisher._push_benchmarks()
    assert [[card.listing_id for card in cards.cards] for cards in kv.pushed] == [
        [RANDOM]
    ]


async def test_nothing_is_read_where_no_landing_key_is_configured() -> None:
    """With no KV configured the publisher opens no session for the cards."""
    opened: list[int] = []
    publisher = site_counts_service.SiteCountsPublisher(
        _lending(_Session([(RANDOM, CARD)]), opened), None
    )
    await publisher._push_benchmarks()
    assert opened == []


async def test_a_failed_card_push_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused push keeps the landing's last cards; the next notice pushes again."""
    publisher = site_counts_service.SiteCountsPublisher(
        _lending(_Session([(RANDOM, CARD)])), _Kv(broken=True)
    )
    with caplog.at_level(logging.WARNING):
        await publisher._push_benchmarks()
    assert "could not refresh the site benchmarks" in caplog.text


async def test_a_failed_card_read_pushes_nothing() -> None:
    """When the read fails the landing keeps its last cards, not an empty list."""
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(
        _lending(_Session([], broken=True)), kv
    )
    await publisher._push_benchmarks()
    assert kv.pushed == []


class _PassSession(_Session):
    """A session that also answers the count refresh and accepts the commit."""

    def __init__(
        self,
        rows: list[tuple[UUID, Any]],
        changed: bool,
        harnesses_changed: bool = False,
    ) -> None:
        """Keep the cards' rows and whether the refresh found a count moved."""
        super().__init__(rows)
        self.changed = changed
        self.harnesses_changed = harnesses_changed

    async def scalar(self, statement: Any) -> bool | None:
        """A guarded count update returns the id only when it writes."""
        if "UPDATE site_counts" in str(statement):
            return True if self.harnesses_changed else None
        return self.changed

    async def commit(self) -> None:
        """Accept the commit; this session writes nothing."""


@pytest.mark.parametrize("harnesses_changed", [False, True])
async def test_a_whole_pass_pushes_cards_and_changed_harness_count(
    monkeypatch: pytest.MonkeyPatch,
    harnesses_changed: bool,
) -> None:
    """A catalog-only change pushes counts, even when no task or benchmark moved."""
    counts = site_counts_service.SiteCountsOut(
        benchmarks=1, tasks=2, harnesses=3, updated_at=datetime(2026, 12, 1, tzinfo=UTC)
    )
    rebuilt: list[int] = []

    async def read_counts(_session: Any) -> site_counts_service.SiteCountsOut:
        """The counts row, without a database."""
        return counts

    async def rebuild(_session: Any) -> None:
        """Record the facet rebuild that follows the cards."""
        rebuilt.append(1)

    monkeypatch.setattr(site_counts_service, "read_site_counts", read_counts)
    monkeypatch.setattr(site_counts_service, "rebuild_benchmark_facets", rebuild)
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(
        _lending(
            _PassSession(
                [(RANDOM, CARD)], changed=False, harnesses_changed=harnesses_changed
            )
        ),
        kv,
    )
    await publisher._pass(False)
    assert [[card.listing_id for card in cards.cards] for cards in kv.pushed] == [
        [RANDOM]
    ]
    assert kv.counts == ([counts] if harnesses_changed else [])
    assert rebuilt == [1]
