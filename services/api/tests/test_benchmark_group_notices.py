"""Who hears that a custom benchmark's comparison groups changed (STA-970)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.routers import live as router
from ge_api.services import live_changes
from ge_api.services.live_changes import LiveWakes, notify_comparison_definition
from ge_core.ports.identity import IdentityUnavailable, Principal, Role

BENCHMARK = uuid4()
GROUPS = f"benchmark_groups:{BENCHMARK}"
OWN = f"comparison_definition:{BENCHMARK}:reader"
READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)


def sent(session: Mock) -> list[str]:
    """The subjects of the one notify statement *session* ran last."""
    params = session.execute.await_args.args[0].compile().params.values()
    return next(value for value in params if isinstance(value, list))


async def test_a_group_save_names_the_benchmark_beside_its_recipients() -> None:
    """One notice reaches every reader; the owner's and shares' own notices stay."""
    session = Mock(spec=AsyncSession)
    session.execute.return_value = [(BENCHMARK, "shared")]
    row: Any = SimpleNamespace(benchmark_id=BENCHMARK, owner_id="owner")
    await notify_comparison_definition(session, BENCHMARK, benchmark=row)
    assert sorted(sent(session)) == [
        GROUPS,
        f"comparison_definition:{BENCHMARK}:owner",
        f"comparison_definition:{BENCHMARK}:shared",
    ]


async def test_every_moved_benchmark_is_named() -> None:
    """A version move over several benchmarks tells each one's readers."""
    session = Mock(spec=AsyncSession)
    session.execute.return_value = []
    other = uuid4()
    rows: Any = [
        SimpleNamespace(benchmark_id=key, owner_id="owner")
        for key in (BENCHMARK, other)
    ]
    await notify_comparison_definition(session, benchmarks=rows)
    assert {GROUPS, f"benchmark_groups:{other}"} <= set(sent(session))


async def test_a_share_change_or_dataset_save_names_no_benchmark() -> None:
    """A changed grant is that account's news alone; a dataset keeps its own subject."""
    session = Mock(spec=AsyncSession)
    await notify_comparison_definition(session, BENCHMARK, recipients=("removed",))
    assert sent(session) == [f"comparison_definition:{BENCHMARK}:removed"]
    await notify_comparison_definition(session, BENCHMARK, public=True)
    assert sent(session) == [f"comparison_definition:{BENCHMARK}"]


class Stream:
    """One open stream over the real admission and re-check, with a settable reader."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Serve reads from `readers` and the account from `account`."""
        self.readers: set[str] = {"reader"}
        self.account: Principal | None = READER
        self.reads: list[set[UUID]] = []
        self.wakes = LiveWakes()
        self.authenticate = AsyncMock(side_effect=lambda _headers: self.account)

        async def readable(_db: Any, principal: Principal, ids: set[UUID]) -> set[UUID]:
            """Answer as `benchmark_access` does: an operator, or a named reader."""
            self.reads.append(ids)
            allowed = principal.is_admin or principal.user_id in self.readers
            return ids if allowed else set()

        @asynccontextmanager
        async def factory() -> AsyncIterator[Any]:
            """Supply a session no mocked read uses."""
            yield SimpleNamespace()

        monkeypatch.setitem(live_changes.REST_READS, "benchmark_groups", readable)
        monkeypatch.setattr(router, "live_wakes", self.wakes)
        monkeypatch.setattr(router, "BATCH_SECONDS", 0)
        identity = SimpleNamespace(
            authenticate=self.authenticate,
            principal_for=AsyncMock(side_effect=lambda _user: self.account),
        )
        monkeypatch.setattr(
            router, "get_services", lambda _request: SimpleNamespace(identity=identity)
        )
        self.request: Any = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
            headers={},
            is_disconnected=AsyncMock(return_value=False),
        )

    async def open(self, *subjects: str) -> Any:
        """Open the stream as `account` and return its frames."""
        assert self.account is not None
        response = await router.stream_changes(
            self.request, self.account, s=list(subjects)
        )
        return aiter(response.body_iterator)


async def frame(frames: Any) -> str:
    """The next frame, or a failure when none comes."""
    return await asyncio.wait_for(anext(frames), 0.5)


async def test_a_reader_with_no_share_hears_the_group_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening asks the read rule once, and one change is one frame for the page."""
    stream = Stream(monkeypatch)
    frames = await stream.open(GROUPS, OWN)
    assert await frame(frames) == f'event: ready\ndata: ["{GROUPS}", "{OWN}"]\n\n'
    assert len(stream.reads) == 1
    stream.authenticate.assert_not_awaited()
    stream.wakes.notify(OWN)
    stream.wakes.notify(GROUPS)
    assert await frame(frames) == f'data: ["{GROUPS}", "{OWN}"]\n\n'
    assert len(stream.reads) == 2
    await frames.aclose()


async def test_a_stranger_is_never_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Knowing the id is not enough: the subject is dropped and a change is silent."""
    stream = Stream(monkeypatch)
    stream.readers = set()
    frames = await stream.open(GROUPS, "docs")
    assert await frame(frames) == 'event: ready\ndata: ["docs"]\n\n'
    stream.wakes.notify(GROUPS)
    stream.wakes.notify("docs")
    assert await frame(frames) == 'data: ["docs"]\n\n'
    await frames.aclose()


def withdraw(stream: Stream) -> None:
    """End a share, or unpublish: the read rule no longer names this account."""
    stream.readers = set()


def demote(stream: Stream) -> None:
    """Take the operator role away from an account with no share."""
    stream.account = READER


def close_account(stream: Stream) -> None:
    """Deactivate the account."""
    stream.account = None


@pytest.mark.parametrize(
    ("role", "end_access"),
    [
        (Role.CONTRIBUTOR, withdraw),
        (Role.ADMIN, demote),
        (Role.CONTRIBUTOR, close_account),
    ],
)
async def test_a_reader_whose_access_ended_hears_nothing(
    monkeypatch: pytest.MonkeyPatch, role: Role, end_access: Any
) -> None:
    """The open stream is asked again at delivery, so the change sends no frame."""
    stream = Stream(monkeypatch)
    stream.account = Principal(user_id="reader", role=role)
    stream.readers = set() if role is Role.ADMIN else {"reader"}
    frames = await stream.open(GROUPS)
    assert await frame(frames) == f'event: ready\ndata: ["{GROUPS}"]\n\n'
    end_access(stream)
    stream.wakes.notify(GROUPS)
    waiting = asyncio.create_task(anext(frames))
    done, _ = await asyncio.wait({waiting}, timeout=0.05)
    assert not done
    stream.wakes.wake_all()
    assert await asyncio.wait_for(waiting, 0.5) == "event: heartbeat\ndata: {}\n\n"
    await frames.aclose()


async def test_other_news_beside_a_refused_change_still_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Losing one benchmark leaves the page's other subjects alone."""
    stream = Stream(monkeypatch)
    frames = await stream.open(GROUPS, OWN, "docs")
    await frame(frames)
    withdraw(stream)
    for subject in (GROUPS, OWN, "docs"):
        stream.wakes.notify(subject)
    assert await frame(frames) == 'data: ["docs"]\n\n'
    assert await frame(frames) == f'data: ["{OWN}"]\n\n'
    await frames.aclose()


async def test_an_identity_outage_holds_only_the_group_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A score, or another benchmark's own notice, does not wait for the check that a
    group change in the same wake needs; that change arrives once identity answers."""
    stream = Stream(monkeypatch)
    monkeypatch.setattr(router, "_AUTH_RETRY_SECONDS", 0.05)
    elsewhere = f"comparison_definition:{uuid4()}:reader"
    frames = await stream.open(GROUPS, OWN, elsewhere, "scores")
    await frame(frames)
    stream.authenticate.side_effect = [IdentityUnavailable("down"), READER]
    for subject in (GROUPS, OWN, elsewhere, "scores"):
        stream.wakes.notify(subject)
    assert await frame(frames) == f'data: ["{elsewhere}", "scores"]\n\n'
    assert stream.authenticate.await_count < 2
    assert await frame(frames) == f'data: ["{GROUPS}", "{OWN}"]\n\n'
    await frames.aclose()


async def test_an_operators_page_gets_scores_during_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator-only subject beside the group change waits too; a score does not."""
    stream = Stream(monkeypatch)
    monkeypatch.setattr(router, "_AUTH_RETRY_SECONDS", 0.05)
    stream.account = operator = Principal(user_id="reader", role=Role.ADMIN)
    stream.readers = set()
    frames = await stream.open(GROUPS, "docs_drafts", "scores")
    assert "event: ready" in await frame(frames)
    stream.authenticate.side_effect = [IdentityUnavailable("down"), operator]
    for subject in (GROUPS, "docs_drafts", "scores"):
        stream.wakes.notify(subject)
    assert await frame(frames) == 'data: ["scores"]\n\n'
    assert await frame(frames) == f'data: ["{GROUPS}", "docs_drafts"]\n\n'
    await frames.aclose()


async def test_unrelated_changes_ask_no_access_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a group change pays for the check, not every score on the page."""
    stream = Stream(monkeypatch)
    frames = await stream.open(GROUPS, "scores")
    await frame(frames)
    stream.wakes.notify("scores")
    assert await frame(frames) == 'data: ["scores"]\n\n'
    assert len(stream.reads) == 1
    stream.authenticate.assert_not_awaited()
    await frames.aclose()
