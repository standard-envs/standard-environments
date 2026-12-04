"""Stored deferred roster verdicts (STA-224): how a pass rebuilds and writes them."""

from __future__ import annotations

import asyncio
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from agent_verdict_support import (
    NOW,
    _credential,
    _endpoint,
    _native_definitions,
    _reads,
)
from sqlalchemy.dialects import postgresql

from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services import endpoints as endpoints_service
from ge_api.services import harness_registry_rows
from ge_api.services.agent_verdict_rows import (
    VerdictReads,
    VerdictRow,
    agent_verdict_rows,
    mark_new_deployment,
    rebuild_agent_verdicts,
    rebuild_viewer,
)
from ge_api.services.harness_registry_rows import StoredRegistry, admitted_registry
from ge_api.services.worker_wakes import WorkerWakes
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.self_hosted import EndpointAccess


async def test_an_expired_registry_row_is_rebuilt_before_a_verdict_reads_it(
    monkeypatch,
) -> None:
    """The worker reads the registry as the API does, so a day-old row is rebuilt
    and saved instead of feeding verdicts the roster would refuse."""
    built = {"freshness": "fresh", "harnesses": []}
    store = MagicMock()
    store.load = AsyncMock(
        return_value=StoredRegistry(
            {"freshness": "fresh"}, None, NOW - timedelta(days=2)
        )
    )
    store.save = AsyncMock()
    monkeypatch.setattr(
        harness_registry_rows, "registry_identity", lambda _seed: ("key", "digest")
    )
    monkeypatch.setattr(
        harness_registry_rows, "current_harness_registry", lambda _snapshot, **_: None
    )
    monkeypatch.setattr(
        harness_registry_rows, "build_harness_registry", lambda **_: built
    )

    view = await admitted_registry(store, asyncio.Lock(), None)

    store.save.assert_awaited_once_with("key", built, None, attempted_at=ANY)
    assert view.freshness == "fresh"


def _failing_build(monkeypatch) -> None:
    """A registry key whose rebuild is due and fails."""

    def fail(**_options: Any) -> None:
        """The registry build raising."""
        raise RuntimeError("discovery down")

    monkeypatch.setattr(
        harness_registry_rows, "registry_identity", lambda _seed: ("key", "digest")
    )
    monkeypatch.setattr(harness_registry_rows, "build_harness_registry", fail)


async def test_a_failed_build_keeps_the_row_another_process_wrote(monkeypatch) -> None:
    """Another replica saved a good registry during this one's failed build, so
    the failure is not written over it and the winner is served."""
    _failing_build(monkeypatch)
    failed = StoredRegistry(None, "older failure", NOW - timedelta(days=2))
    winner = StoredRegistry({"freshness": "fresh", "harnesses": []}, None, NOW)
    store = MagicMock()
    store.load = AsyncMock(side_effect=[failed, failed, winner])
    store.save = AsyncMock()
    store.save_failure = AsyncMock(return_value=False)

    view = await admitted_registry(store, asyncio.Lock(), None)

    store.save.assert_not_awaited()
    store.save_failure.assert_awaited_once_with(
        "key", None, "RuntimeError: discovery down", attempted_at=ANY, loaded=failed
    )
    assert view.freshness == "fresh"


@pytest.mark.parametrize("had_snapshot", [False, True])
async def test_a_failed_build_saves_its_result_over_the_row_it_loaded(
    monkeypatch, had_snapshot
) -> None:
    """A failure that wins its save is served and stored: the error alone when no
    snapshot was kept, else the kept snapshot marked stale with the error."""
    _failing_build(monkeypatch)
    kept = {"freshness": "fresh", "harnesses": []}
    stored = (
        StoredRegistry(kept, None, NOW - timedelta(days=2)) if had_snapshot else None
    )
    store = MagicMock()
    store.load = AsyncMock(return_value=stored)
    store.save = AsyncMock()
    store.save_failure = AsyncMock(return_value=True)

    view = await admitted_registry(store, asyncio.Lock(), None)

    store.save.assert_not_awaited()
    store.load.assert_awaited()
    assert store.load.await_count == 2
    (key, snapshot, error), options = store.save_failure.await_args
    assert key == "key" and options["loaded"] is stored
    if had_snapshot:
        assert (snapshot["freshness"], error) == ("stale", None)
        assert snapshot["refresh_error"] == "RuntimeError: discovery down"
        assert view.freshness == "stale"
    else:
        assert (snapshot, error) == (None, "RuntimeError: discovery down")
        assert view.freshness == "unavailable"


class _WriteSession:
    """A session noting each statement, as one transaction of the registry store."""

    def __init__(self, written: bool) -> None:
        """Answer the upsert's RETURNING with a row only when *written*."""
        self.statements: list[Any] = []
        self.written = written

    async def __aenter__(self) -> _WriteSession:
        """Open the session."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close the session."""

    def begin(self) -> Any:
        """The transaction, a no-op context."""
        return self

    async def execute(self, statement: Any) -> Any:
        """Note *statement* and answer its RETURNING."""
        self.statements.append(statement)
        result = MagicMock()
        result.scalar_one_or_none.return_value = "key" if self.written else None
        return result


# Review note (PR 3465): no database test here, by CLAUDE.md Tests rule 5 (STA-107).
# The compare-and-set ran against a local Postgres instead: a stale or absent loaded
# row returned False and kept the winner, and the current row returned True and wrote.
@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("loaded", [None, NOW - timedelta(minutes=5)])
async def test_a_failure_is_saved_only_over_the_row_it_loaded(loaded, written) -> None:
    """The upsert names the row this process loaded, or none, so a row another
    process wrote meanwhile is left as it is; the save reports whether it wrote."""
    session = _WriteSession(written=written)
    store = harness_registry_rows.PostgresRegistrySnapshots(lambda: session)
    row = None if loaded is None else StoredRegistry(None, "older failure", loaded)

    wrote = await store.save_failure("key", None, "boom", attempted_at=NOW, loaded=row)

    upsert = _sql(session.statements[0])
    params = _params(session.statements[0])
    assert wrote is written
    assert (params["error"], params["attempted_at"]) == ("boom", NOW)
    if loaded is None:
        assert "ON CONFLICT (source_key) DO NOTHING" in upsert
    else:
        bound = re.search(
            r"WHERE harness_registry_snapshots\.attempted_at = %\((\w+)\)s", upsert
        )
        assert bound is not None
        assert params[bound.group(1)] == loaded


def _registry_read(age: timedelta) -> VerdictReads:
    """Deployment reads with a fresh registry built *age* before the real clock."""
    return replace(
        _reads(),
        registry=HarnessRegistryView(
            rows=(), freshness="fresh", generated_at=datetime.now(UTC) - age
        ),
    )


def _pass_factory(
    pending: list[tuple[str, Any]],
    ran: list[str],
    next_at: datetime | None = None,
    seen: list[Any] | None = None,
) -> Any:
    """Fake sessions noting each statement's kind (and into *seen* the statement),
    answering *pending* viewers and *next_at* as the earliest stored deadline."""

    @asynccontextmanager
    async def factory():
        """One fake session per unit of work."""
        session = MagicMock()

        async def execute(statement):
            """Note the statement and answer the marked viewers."""
            ran.append(statement.__visit_name__)
            if seen is not None:
                seen.append(statement)
            result = MagicMock()
            result.all.return_value = pending
            return result

        session.execute = execute
        session.scalar = AsyncMock(return_value=next_at)
        session.commit = AsyncMock()
        yield session

    return factory


async def test_a_registry_that_expires_during_the_pass_is_read_again(
    monkeypatch,
) -> None:
    """Past its day the roster refuses the registry's routing proof, so a viewer
    reached after that is built from a fresh read, not the pass's old one."""
    _complete_discovery(monkeypatch)
    expired, fresh = _registry_read(timedelta(days=2)), _registry_read(timedelta(0))
    served = iter([expired, expired, fresh])
    built_from: list[VerdictReads] = []

    async def reads():
        """The registry read by the pass, expired until it is read again."""
        return next(served)

    async def rebuild(_session, deployment, _user_id, _version, *, now):
        """Note which read the viewer was built from."""
        built_from.append(deployment)
        return True

    monkeypatch.setattr(rows_service, "rebuild_viewer", rebuild)

    await rebuild_agent_verdicts(_pass_factory([("viewer", uuid4())], []), reads)

    assert len(built_from) == 1 and built_from[0] is fresh


def _clock(monkeypatch, *instants: datetime) -> None:
    """Serve *instants* in turn as the verdict module's clock, then the last again."""
    queue = list(instants)

    class Clock(datetime):
        """A wall clock that answers the queued instants."""

        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            """The next queued instant."""
            return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(rows_service, "datetime", Clock)


async def test_each_viewer_is_built_at_the_instant_its_registry_was_checked(
    monkeypatch,
) -> None:
    """The deadline is measured from the instant the expiry check used, so an expiry
    the build crosses is still stored in `next_at` and re-marks the viewer."""
    _complete_discovery(monkeypatch)
    deployment = replace(
        _reads(),
        registry=HarnessRegistryView(rows=(), freshness="fresh", generated_at=NOW),
    )
    expiry = rows_service.registry_expiry(deployment.registry)
    assert expiry is not None
    second = timedelta(seconds=1)
    _clock(monkeypatch, NOW, expiry - second, expiry + second)
    built: list[tuple[datetime, datetime | None]] = []

    async def reads():
        """The same fresh registry on every read."""
        return deployment

    async def rebuild(_session, read, _user_id, _version, *, now):
        """Note the instant the viewer was built at and its registry's expiry."""
        built.append((now, rows_service.registry_expiry(read.registry)))
        return True

    monkeypatch.setattr(rows_service, "rebuild_viewer", rebuild)

    await rebuild_agent_verdicts(_pass_factory([("viewer", uuid4())], []), reads)

    assert [until is None or now < until for now, until in built] == [True]


@pytest.mark.parametrize(
    ("ahead", "wait"), [(timedelta(minutes=20), 1200.0), (-timedelta(minutes=1), 0.0)]
)
async def test_the_pass_waits_until_the_earliest_stored_deadline(
    monkeypatch, ahead: timedelta, wait: float
) -> None:
    """The worker sleeps until the first viewer's stored `next_at`, and a deadline
    already passed wakes it at once."""
    _complete_discovery(monkeypatch)
    fresh = _registry_read(timedelta(0))
    sessions: list[Any] = []
    factory = _pass_factory([], [], next_at=datetime.now(UTC) + ahead)

    @asynccontextmanager
    async def noting():
        """Keep each fake session so its deadline query can be read back."""
        async with factory() as session:
            sessions.append(session)
            yield session

    async def reads():
        """A fresh registry, so the pass settles."""
        return fresh

    waited = await rebuild_agent_verdicts(noting, reads)

    assert waited is not None and wait - 5 <= waited <= wait
    asked = sessions[-1].scalar.await_args.args[0]
    assert "min(agent_verdict_viewers.next_at)" in str(asked)


async def test_a_failed_registry_build_is_retried_through_the_backoff(
    monkeypatch,
) -> None:
    """The verdicts show the failure as REST does, then the pass fails so the
    worker's backoff reads the registry again instead of settling idle."""
    _complete_discovery(monkeypatch)
    failed = replace(_reads(), registry=HarnessRegistryView.unavailable("OSError"))
    rebuilt: list[str] = []

    async def reads():
        """A registry whose build failed."""
        return failed

    async def rebuild(_session, _deployment, user_id, _version, *, now):
        """Note the viewer rebuilt."""
        rebuilt.append(user_id)
        return True

    monkeypatch.setattr(rows_service, "rebuild_viewer", rebuild)

    with pytest.raises(RuntimeError, match="harness registry is unavailable"):
        await rebuild_agent_verdicts(_pass_factory([("viewer", uuid4())], []), reads)

    assert rebuilt == ["viewer"]


async def test_harbor_discovery_runs_off_the_event_loop(monkeypatch) -> None:
    """A cold discovery imports every agent class, so it runs in a thread and the
    control worker's other consumers keep their loop."""
    on_loop: list[bool] = []
    definitions = _native_definitions()

    def discovered():
        """Note the thread, then answer a degraded discovery to end the pass."""
        on_loop.append(threading.current_thread() is threading.main_thread())
        return (*definitions[1:], replace(definitions[0], discovery_fallback=True))

    monkeypatch.setattr(rows_service, "native_agent_definitions", discovered)

    with pytest.raises(RuntimeError, match="discovery is degraded"):
        await rebuild_agent_verdicts(MagicMock(), AsyncMock())

    assert on_loop == [False]


def _complete_discovery(monkeypatch) -> None:
    """Serve Harbor discovery as complete, with no Harbor import."""
    monkeypatch.setattr(rows_service, "native_agent_definitions", _native_definitions)


async def test_each_marked_version_is_built_from_a_registry_read_after_it(
    monkeypatch,
) -> None:
    """A registry saved after the pass's first read marks viewers its select then
    takes, so the build uses the read made after the select."""
    _complete_discovery(monkeypatch)
    ran: list[str] = []
    built_from: list[VerdictReads] = []
    first, second = _registry_read(timedelta(0)), _registry_read(timedelta(0))
    factory = _pass_factory([("viewer", uuid4())], ran)

    async def reads():
        """The registry as saved before, then after, the select."""
        ran.append("reads")
        return first if ran.count("reads") == 1 else second

    async def rebuild(_session, deployment, _user_id, _version, *, now):
        """Note which read the viewer was built from."""
        built_from.append(deployment)
        return True

    monkeypatch.setattr(rows_service, "rebuild_viewer", rebuild)

    await rebuild_agent_verdicts(factory, reads)

    assert ran == ["update", "reads", "select", "reads"]
    assert len(built_from) == 1 and built_from[0] is second


@pytest.mark.parametrize(
    "degraded",
    [{"error": "ImportError: litellm"}, {"discovery_fallback": True}],
)
async def test_a_degraded_harbor_discovery_reads_no_row(monkeypatch, degraded) -> None:
    """Harbor retries a failed agent import, so the pass fails before any read and
    its backoff retries discovery instead of storing the degraded rows."""
    definitions = _native_definitions()
    monkeypatch.setattr(
        rows_service,
        "native_agent_definitions",
        lambda: (*definitions[1:], replace(definitions[0], **degraded)),
    )
    factory = MagicMock()
    reads = AsyncMock()

    with pytest.raises(RuntimeError, match="discovery is degraded"):
        await rebuild_agent_verdicts(factory, reads)

    factory.assert_not_called()
    reads.assert_not_awaited()


def _statements(session: Any) -> list[Any]:
    """Every statement the fake session ran, in order."""
    return [call.args[0] for call in session.execute.await_args_list]


def _params(statement: Any) -> dict[str, Any]:
    """A statement's bound values as PostgreSQL would receive them."""
    return statement.compile(dialect=postgresql.dialect()).params


def _sql(statement: Any) -> str:
    """A statement as PostgreSQL would receive it."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _rebuild_session(
    role: str | None, held: object, stored: list[tuple], *, account: bool = True
) -> Any:
    """A session answering the role, the account's key-share lock (gone unless
    *account*), the held marker and the stored rows."""

    async def scalar(statement: Any) -> object:
        """Answer each read by the row it selects or locks."""
        sql = _sql(statement)
        if "FOR KEY SHARE" in sql:
            return "viewer" if account else None
        return held if "agent_verdict_viewers" in sql else role

    session = MagicMock()
    session.scalar = AsyncMock(side_effect=scalar)
    result = MagicMock()
    result.all.return_value = stored
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    return session


def _built_rows(monkeypatch, rows: list[VerdictRow]) -> None:
    """Serve *rows* as the viewer's verdicts and an empty vault."""

    async def built(_session, _reads, _user_id, _role, **_options):
        """The rows this rebuild built."""
        return rows

    async def nothing(_session, *, user_id):
        """No credentials or endpoints."""
        return []

    monkeypatch.setattr(rows_service, "viewer_verdicts", built)
    monkeypatch.setattr(rows_service, "list_credentials", nothing)
    monkeypatch.setattr(rows_service, "list_endpoints", nothing)


async def test_a_change_during_the_build_leaves_the_viewer_marked(monkeypatch) -> None:
    """The write waits for the next rebuild, which sees the change."""
    _built_rows(monkeypatch, [VerdictRow("trial", "aider", 0, {"state": "available"})])
    session = _rebuild_session("contributor", uuid4(), [])

    wrote = await rebuild_viewer(session, _reads(), "viewer", uuid4(), now=NOW)

    assert wrote is False
    assert not any(
        isinstance(statement, sa.Insert | sa.Update | sa.Delete)
        for statement in _statements(session)
    )
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_a_held_marker_writes_the_changes_and_clears_it(monkeypatch) -> None:
    """Only the changed row is upserted, the gone one deleted, the marker cleared."""
    _built_rows(
        monkeypatch,
        [
            VerdictRow("trial", "aider", 0, {"state": "available"}),
            VerdictRow("trial", "codex", 1, {"state": "unavailable"}),
        ],
    )
    version = uuid4()
    session = _rebuild_session(
        "contributor",
        version,
        [
            ("trial", "aider", 0, {"state": "available"}, False),
            ("trial", "codex", 1, {"state": "available"}, False),
            ("plugin", "gone", 0, {"state": "available"}, False),
        ],
    )

    wrote = await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    assert wrote is True
    statements = _statements(session)
    inserts = [s for s in statements if isinstance(s, sa.Insert)]
    deletes = [s for s in statements if isinstance(s, sa.Delete)]
    updates = [s for s in statements if isinstance(s, sa.Update)]
    assert len(inserts) == len(deletes) == len(updates) == 1
    assert [v for k, v in _params(inserts[0]).items() if k.startswith("harness")] == [
        "codex"
    ]
    assert [("plugin", "gone")] in _params(deletes[0]).values()
    marker = _params(updates[0])
    assert marker["dirty_version"] is None
    assert marker["next_at"] is None
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("key_expires", "deadline"),
    [(None, timedelta(minutes=20)), (timedelta(minutes=5), timedelta(minutes=5))],
)
async def test_the_viewer_stores_its_first_live_probe_or_key_expiry(
    monkeypatch, key_expires: timedelta | None, deadline: timedelta
) -> None:
    """The cleared marker keeps the moment its verdicts change with no write, so
    the worker rebuilds the viewer then."""
    _built_rows(monkeypatch, [VerdictRow("trial", "aider", 0, {"state": "available"})])
    key = _credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 1)
    key.expires_at = None if key_expires is None else NOW + key_expires
    public = _endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=10))

    async def credentials(_session, *, user_id):
        """The viewer's key."""
        return [key]

    async def endpoints(_session, *, user_id):
        """The viewer's endpoint, probed ten minutes ago."""
        return [public]

    monkeypatch.setattr(rows_service, "list_credentials", credentials)
    monkeypatch.setattr(rows_service, "list_endpoints", endpoints)
    version = uuid4()
    session = _rebuild_session(
        "contributor", version, [("trial", "aider", 0, {"state": "available"}, False)]
    )

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW)

    (marker,) = [s for s in _statements(session) if isinstance(s, sa.Update)]
    assert _params(marker)["next_at"] == NOW + deadline


async def test_a_rebuild_reads_the_vault_once(monkeypatch) -> None:
    """Both contexts and the deadline use the credentials one read returned."""
    reads: list[list[Any]] = []
    handed: list[Any] = []

    async def credentials(_session, *, user_id):
        """The viewer's vault, noting each read."""
        reads.append(
            [_credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 1)]
        )
        return reads[-1]

    async def roster(_session, **options):
        """No harnesses; notes the credentials each context was handed."""
        handed.append(options.get("credentials"))
        return []

    async def catalog(_session, *, user_id, endpoints):
        """No self-hosted models."""
        return None

    async def nothing(_session, *, user_id):
        """No endpoints."""
        return []

    monkeypatch.setattr(rows_service, "list_credentials", credentials)
    monkeypatch.setattr(rows_service, "list_agent_roster", roster)
    monkeypatch.setattr(rows_service, "endpoint_catalog", catalog)
    monkeypatch.setattr(rows_service, "list_endpoints", nothing)
    version = uuid4()

    await rebuild_viewer(
        _rebuild_session("contributor", version, []),
        _reads(),
        "viewer",
        version,
        now=NOW,
    )

    assert len(reads) == 1
    assert len(handed) == 2 and all(given is reads[0] for given in handed)


@pytest.mark.parametrize(
    ("probed", "stored_due", "written"),
    [(31, False, [True]), (29, False, []), (29, True, [False])],
)
async def test_a_stale_public_endpoint_stores_the_reprobe_flag(
    monkeypatch, probed: int, stored_due: bool, written: list[bool]
) -> None:
    """A rebuild at a public probe's deadline stores the re-probe flag on its row; after
    a fresh probe it asks nothing and clears a stored flag, on conflict as well."""
    now = datetime.now(UTC)

    async def roster(_session, *, plugin_picks, **_kwargs):
        """One trial harness proven on self-hosted models; no plugin rows."""
        return (
            []
            if plugin_picks
            else [
                SimpleNamespace(
                    name="aider",
                    routing=SimpleNamespace(self_hosted_smoke_proven=True),
                    model_dump=lambda **_dump: {"state": "unavailable"},
                )
            ]
        )

    async def catalog(_session, *, user_id, endpoints):
        """No self-hosted models listed."""
        return None

    async def endpoints(_session, *, user_id):
        """One public endpoint probed *probed* minutes ago."""
        return [_endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=probed), at=now)]

    async def nothing(_session, *, user_id):
        """No credentials."""
        return []

    monkeypatch.setattr(rows_service, "list_agent_roster", roster)
    monkeypatch.setattr(rows_service, "endpoint_catalog", catalog)
    monkeypatch.setattr(rows_service, "list_credentials", nothing)
    monkeypatch.setattr(rows_service, "list_endpoints", endpoints)
    version = uuid4()
    stored = [("trial", "aider", 0, {"state": "unavailable"}, stored_due)]
    session = _rebuild_session("contributor", version, stored)

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=now) is True

    inserts = [s for s in _statements(session) if isinstance(s, sa.Insert)]
    flags = [
        value
        for insert in inserts
        for key, value in _params(insert).items()
        if key.startswith("reprobe_due")
    ]
    assert flags == written
    for insert in inserts:
        sql = str(insert.compile(dialect=postgresql.dialect()))
        assert "reprobe_due = excluded.reprobe_due" in sql


async def test_a_rebuild_reads_the_viewers_endpoints_once(monkeypatch) -> None:
    """The self-hosted catalog, the re-probe flag and the deadline share one read of
    the viewer's endpoints and their models."""
    now = datetime.now(UTC)
    listed: list[str] = []

    async def endpoints(_session, *, user_id):
        """One live public endpoint, counting each read."""
        listed.append(user_id)
        return [_endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=5), at=now)]

    async def nothing(_session, **_kwargs):
        """No credentials and no roster rows."""
        return []

    monkeypatch.setattr(rows_service, "list_endpoints", endpoints)
    monkeypatch.setattr(endpoints_service, "list_endpoints", endpoints)
    monkeypatch.setattr(rows_service, "list_credentials", nothing)
    monkeypatch.setattr(rows_service, "list_agent_roster", nothing)
    version = uuid4()
    session = _rebuild_session("contributor", version, [])

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=now) is True

    assert listed == ["viewer"]


async def test_a_deleted_account_writes_nothing(monkeypatch) -> None:
    """The cascade already removed its rows; nothing is rebuilt for it."""
    _built_rows(monkeypatch, [])
    session = _rebuild_session(None, None, [])

    assert await rebuild_viewer(session, _reads(), "gone", uuid4(), now=NOW) is False
    assert _statements(session) == []


def _locks(session: Any, table: str, mode: str) -> list[int]:
    """The positions of the session's reads that lock *table* in *mode*."""
    reads = [_sql(call.args[0]) for call in session.scalar.await_args_list]
    return [i for i, sql in enumerate(reads) if f"FROM {table}" in sql and mode in sql]


async def test_the_account_is_locked_before_its_marker(monkeypatch) -> None:
    """An account deletion locks the user row and then its marker; the rebuild takes
    the same order, so the two never deadlock."""
    _built_rows(monkeypatch, [VerdictRow("trial", "aider", 0, {"state": "available"})])
    version = uuid4()
    session = _rebuild_session("contributor", version, [])

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW) is True

    account = _locks(session, "users", "FOR KEY SHARE")
    marker = _locks(session, "agent_verdict_viewers", "FOR UPDATE")
    assert account and marker and account[0] < marker[0]


async def test_an_account_deleted_during_the_build_writes_nothing(monkeypatch) -> None:
    """Once the deletion commits there is no user row to lock, so the marker is
    never taken and nothing is written."""
    _built_rows(monkeypatch, [VerdictRow("trial", "aider", 0, {"state": "available"})])
    version = uuid4()
    session = _rebuild_session("contributor", version, [], account=False)

    assert await rebuild_viewer(session, _reads(), "viewer", version, now=NOW) is False

    assert _locks(session, "agent_verdict_viewers", "FOR UPDATE") == []
    assert _statements(session) == []
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


def _start_session(stored: str | None) -> Any:
    """A session holding *stored* as the deployment fingerprint."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=stored)
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    return session


def _marker_updates(statements: list[Any]) -> list[str]:
    """The SQL of each statement that re-marks viewer rows."""
    return [
        _sql(statement)
        for statement in statements
        if isinstance(statement, sa.Update)
        and statement.table.name == "agent_verdict_viewers"
    ]


#: The whole condition of a mark of every viewer: the ordered lock over all of them.
EVERY_VIEWER = (
    "agent_verdict_viewers.user_id IN (SELECT agent_verdict_viewers.user_id \n"
    "FROM agent_verdict_viewers ORDER BY agent_verdict_viewers.user_id FOR UPDATE)"
)


def _marks_every_viewer(session: Any) -> bool:
    """Whether a statement re-marked every viewer row, its condition being exactly
    the ordered lock over all of them."""
    return any(
        sql.split(" WHERE ", 1)[-1] == EVERY_VIEWER
        for sql in _marker_updates(_statements(session))
    )


#: How the deployment-wide trigger locks the markers, which every mark repeats.
IN_USER_ORDER = "ORDER BY agent_verdict_viewers.user_id FOR UPDATE"


async def test_a_new_deployment_marks_every_viewer() -> None:
    """Code or settings a verdict reads changed, so every stored row may be wrong."""
    session = _start_session("sha256:old")

    await mark_new_deployment(session, "sha256:new")

    assert _marks_every_viewer(session)
    session.commit.assert_awaited_once()


async def test_the_same_deployment_marks_no_viewer() -> None:
    """A restart of the same build rebuilds nothing."""
    session = _start_session("sha256:same")

    await mark_new_deployment(session, "sha256:same")

    assert not _marker_updates(_statements(session))


async def test_a_build_with_no_known_commit_marks_every_viewer() -> None:
    """With no commit to compare, its start cannot tell its code is the stored one."""
    session = _start_session(None)

    await mark_new_deployment(session, None)

    assert _marks_every_viewer(session)


class _StoredInputs:
    """The stored deployment fingerprint, kept across start passes as their
    statements write and delete it."""

    def __init__(self, stored: str | None) -> None:
        """Begin with *stored* as the fingerprint."""
        self.stored = stored

    def session(self) -> Any:
        """A start-pass session reading and changing the kept fingerprint."""

        async def scalar(_statement: Any) -> str | None:
            """The kept fingerprint."""
            return self.stored

        async def execute(statement: Any) -> None:
            """Apply a write to the inputs row."""
            if getattr(statement, "table", None) is None:
                return
            if statement.table.name != "agent_verdict_inputs":
                return
            if isinstance(statement, sa.Delete):
                self.stored = None
            elif isinstance(statement, sa.Insert):
                self.stored = _params(statement)["fingerprint"]

        session = _start_session(None)
        session.scalar = AsyncMock(side_effect=scalar)
        session.execute = AsyncMock(side_effect=execute)
        return session


async def test_a_new_deployment_locks_the_markers_in_user_id_order() -> None:
    """The start pass marks every viewer while a catalog or registry write may be
    marking them too; both lock in `user_id` order, so they queue, not deadlock."""
    session = _start_session("sha256:old")

    await mark_new_deployment(session, "sha256:new")

    updates = _marker_updates(_statements(session))
    assert updates and all(IN_USER_ORDER in sql for sql in updates)


async def test_the_deadline_mark_locks_the_markers_in_user_id_order(
    monkeypatch,
) -> None:
    """Viewers past their deadline are marked in the trigger's lock order too."""
    _complete_discovery(monkeypatch)
    seen: list[Any] = []

    async def reads():
        """A fresh registry, so the pass ends normally."""
        return _registry_read(timedelta(0))

    await rebuild_agent_verdicts(_pass_factory([], [], seen=seen), reads)

    updates = _marker_updates(seen)
    assert updates and all(IN_USER_ORDER in sql for sql in updates)


async def test_a_build_back_after_an_unknown_one_marks_every_viewer() -> None:
    """Verdicts built under an unknown build's inputs are not the stored
    fingerprint's, so a later build of that fingerprint rebuilds them."""
    inputs = _StoredInputs("sha256:x")
    await mark_new_deployment(inputs.session(), None)

    back = inputs.session()
    await mark_new_deployment(back, "sha256:x")

    assert _marks_every_viewer(back)


async def test_one_failing_viewer_does_not_hold_back_the_others(monkeypatch) -> None:
    """The pass rebuilds every marked viewer, then raises so the loop backs off."""
    first, second = (("broken", uuid4()), ("fine", uuid4()))
    pending = MagicMock()
    pending.all.return_value = [first, second]
    rebuilt: list[str] = []

    @asynccontextmanager
    async def factory():
        """One fake session per unit of work."""
        session = MagicMock()
        session.execute = AsyncMock(return_value=pending)
        session.scalar = AsyncMock(return_value=None)
        session.commit = AsyncMock()
        yield session

    async def rebuild(_session, _reads, user_id, _version, *, now):
        """A rebuild that fails for one viewer."""
        rebuilt.append(user_id)
        if user_id == "broken":
            raise RuntimeError("provider registry moved")
        return True

    async def reads():
        """This pass's deployment reads."""
        return _reads()

    monkeypatch.setattr(rows_service, "rebuild_viewer", rebuild)
    _complete_discovery(monkeypatch)

    with pytest.raises(RuntimeError, match="1 of 2"):
        await rebuild_agent_verdicts(factory, reads)

    assert rebuilt == ["broken", "fine"]


class _Sessions:
    """A session factory whose sessions stand in for the database."""

    def __call__(self) -> _Sessions:
        """Open a session."""
        return self

    async def __aenter__(self) -> str:
        """The session the loop hands on."""
        return "session"

    async def __aexit__(self, *_exc: object) -> None:
        """Close the session."""


async def test_the_worker_marks_the_deployment_once_and_backs_off_a_failed_pass(
    monkeypatch,
) -> None:
    """The deployment is marked before the first pass; a failed pass rests on the
    first backoff and retries, and a passing one waits until its deadline."""
    events: list[tuple[str, Any]] = []
    stop = asyncio.Event()
    wakes = WorkerWakes()
    wakes.resync()
    outcomes: list[float | Exception] = [RuntimeError("database away"), 42.0]

    async def mark(session, fingerprint):
        """Note the deployment mark."""
        events.append(("mark", (session, fingerprint)))

    async def rebuild(_factory, reads):
        """Fail the first pass and give the second a deadline."""
        events.append(("pass", callable(reads)))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def resting(_stopped, seconds):
        """Note the backoff and retry at once."""
        events.append(("rest", seconds))

    async def waiting(_changed, _stopped, delay):
        """Note the wait and stop the loop."""
        events.append(("wait", delay))
        stop.set()

    async def key(_seed):
        """The registry's key."""
        return "registry-1"

    settings: Any = SimpleNamespace(registry=SimpleNamespace(smoke_proof_seed=None))
    monkeypatch.setattr(rows_service, "worker_wakes", wakes)
    monkeypatch.setattr(rows_service, "deployment_fingerprint", lambda *_: "sha256:x")
    monkeypatch.setattr(rows_service, "registry_key", key)
    monkeypatch.setattr(rows_service, "mark_new_deployment", mark)
    monkeypatch.setattr(rows_service, "rebuild_agent_verdicts", rebuild)
    monkeypatch.setattr(rows_service, "rest", resting)
    monkeypatch.setattr(rows_service, "wait_for_change", waiting)

    await asyncio.wait_for(
        agent_verdict_rows(
            _Sessions(),
            stop,
            catalogs=_reads().catalogs,
            settings=settings,
            model_catalogs=(),
            gateway_available=True,
        ),
        1,
    )

    assert events == [
        ("mark", ("session", "sha256:x")),
        ("pass", True),
        ("rest", rows_service.FIRST_BACKOFF_SECONDS),
        ("pass", True),
        ("wait", 42.0),
    ]
