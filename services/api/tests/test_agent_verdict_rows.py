"""Stored deferred roster verdicts (STA-224): what marks a viewer, how it is written."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from ge_api.db.base import Base
from ge_api.db.tables import (
    AgentVerdict,
    AgentVerdictInputs,
    EndpointModel,
    ModelEndpoint,
    UserCredential,
)
from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services import agents as agents_service
from ge_api.services import endpoints as endpoints_service
from ge_api.services import harness_registry_rows
from ge_api.services.agent_verdict_rows import (
    CREDENTIAL_COLUMNS,
    ENDPOINT_COLUMNS,
    MODEL_COLUMNS,
    SHARED_SOURCES,
    VerdictReads,
    VerdictRow,
    deployment_fingerprint,
    mark_new_deployment,
    rebuild_agent_verdicts,
    rebuild_viewer,
    verdict_changes,
    verdict_deadline,
    verdict_trigger_sql,
    viewer_verdicts,
)
from ge_api.services.endpoints import reprobe_candidate
from ge_api.services.harness_registry_rows import StoredRegistry, admitted_registry
from ge_api.testing import InertOpenRouterGateway
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.config import IdentityBackend
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    _snapshot_digest,
    stale_harness_registry,
)
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
from ge_core.ports.identity import Role

MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261203_agent_verdicts.py"
DEFINITIONS = Path(__file__).parent / "fixtures/native_agent_definitions.json"
NOW = datetime(2026, 12, 3, 18, tzinfo=UTC)
NO_REGISTRY = HarnessRegistryView.unavailable("not built in tests")


def _settings(*, local: bool = False) -> Any:
    """The core settings fields a verdict reads, outside a local dev-header stack."""
    return SimpleNamespace(
        cheaperinference_byok_enabled=True,
        harness_versions_enabled=True,
        is_local_environment=local,
        identity=SimpleNamespace(backend=IdentityBackend.OIDC),
    )


def _reads() -> VerdictReads:
    """Deployment reads with no network: an inert OpenRouter gateway, no registry."""
    return VerdictReads(
        catalogs=build_model_catalog_service(InertOpenRouterGateway()),
        registry=HarnessRegistryView.unavailable("not built in tests"),
        settings=_settings(),
        model_catalogs=(),
        gateway_available=True,
    )


def _credential(provider: CredentialProvider, kind: CredentialKind, age: int) -> Any:
    """A live credential row as the vault stores it."""
    return UserCredential(
        credential_id=uuid4(),
        user_id="viewer",
        provider=provider,
        kind=kind,
        label=f"{provider.value} {kind.value}",
        secret_ref=f"ref-{age}",
        fingerprint="fp",
        hint="…abcd",
        is_default=False,
        created_at=NOW - timedelta(days=age),
        last_used_at=None,
        expires_at=None,
        revoked_at=None,
    )


def _endpoint(
    access: EndpointAccess, probed: timedelta, *, at: datetime = NOW, **overrides: Any
) -> Any:
    """A connected endpoint probed *probed* before *at*, holding one listed model."""
    endpoint = ModelEndpoint(
        **{
            "endpoint_id": uuid4(),
            "user_id": "viewer",
            "label": "box",
            "access": access,
            "status": EndpointStatus.CONNECTED,
            "last_probe_at": at - probed,
            "last_seen_at": at,
            "revoked_at": None,
            **overrides,
        }
    )
    endpoint.models = [
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id="m",
            gateway_alias="self-hosted/m",
            display_name="M",
            disappeared_at=None,
        )
    ]
    return endpoint


def _native_definitions() -> tuple[NativeAgentDefinition, ...]:
    """Every native harness as Harbor discovery listed it on 2026-12-04, without
    its opaque model connection, so the test needs no Harbor import."""
    return tuple(
        NativeAgentDefinition(
            name=row["name"],
            credential_provider=(
                CredentialProvider(row["credential_provider"])
                if row["credential_provider"]
                else None
            ),
            credential_kinds=tuple(CredentialKind(k) for k in row["credential_kinds"]),
            model_catalog_state=ModelCatalogState(row["model_catalog_state"]),
            error=row["error"],
            discovery_fallback=row["discovery_fallback"],
        )
        for row in json.loads(DEFINITIONS.read_text())
    )


class _ReadsOnly:
    """The session surface a deferred roster touches without a database."""

    async def refresh(self, _row: object) -> None:
        """A revocation re-check that finds the row unchanged."""


async def test_every_column_a_deferred_verdict_reads_is_watched(monkeypatch) -> None:
    """A read of a new column must add it to the triggers, or its rows go stale."""
    read: dict[str, set[str]] = {}
    for table in (UserCredential, ModelEndpoint, EndpointModel):
        keys = {column.key for column in sa.inspect(table).column_attrs}
        original = table.__getattribute__

        def recording(self, name, *, _keys=keys, _original=original, _table=table):
            """Note each mapped column the roster reads, then read it."""
            if name in _keys:
                read.setdefault(_table.__tablename__, set()).add(name)
            return _original(self, name)

        monkeypatch.setattr(table, "__getattribute__", recording)
    credentials = [
        _credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 1),
        _credential(CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION, 2),
        _credential(CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, 3),
        _credential(CredentialProvider.OPENAI, CredentialKind.API_KEY, 4),
        _credential(CredentialProvider.CHEAPERINFERENCE, CredentialKind.API_KEY, 5),
    ]
    # `endpoint_catalog` reads the wall clock, so these are live now.
    now = datetime.now(UTC)
    endpoints = [
        _endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=5), at=now),
        _endpoint(EndpointAccess.RELAY, timedelta(hours=2), at=now),
    ]

    async def held_credentials(_session, *, user_id, include_revoked=False):
        """The viewer's live credentials."""
        return credentials

    async def held_endpoints(_session, *, user_id):
        """The viewer's endpoints."""
        return endpoints

    monkeypatch.setattr(agents_service, "list_credentials", held_credentials)
    monkeypatch.setattr(endpoints_service, "list_endpoints", held_endpoints)
    # Definitions and launch options come from Harbor's classes and read no row.
    monkeypatch.setattr(agents_service, "native_agent_definitions", _native_definitions)
    monkeypatch.setattr(agents_service, "user_facing_launch_options", lambda _name: ())

    await viewer_verdicts(
        _ReadsOnly(), _reads(), "viewer", Role.CONTRIBUTOR, endpoints=endpoints
    )

    # Keys never change in place; insert and delete cover them. A relay's heartbeat
    # marks only through the revival trigger.
    unwatched = {
        "user_credentials": read["user_credentials"] - {"credential_id"},
        "model_endpoints": read["model_endpoints"] - {"endpoint_id", "last_seen_at"},
        "endpoint_models": read["endpoint_models"],
    }
    assert unwatched["user_credentials"] <= set(CREDENTIAL_COLUMNS)
    assert unwatched["model_endpoints"] <= set(ENDPOINT_COLUMNS)
    assert unwatched["endpoint_models"] <= set(MODEL_COLUMNS)
    assert "last_used_at" in read["user_credentials"]
    assert "last_probe_at" in read["model_endpoints"]


async def test_both_contexts_read_the_roster_as_the_router_does(monkeypatch) -> None:
    """Trial then plugin, deferred, each row dumped as `GET /agents` sends it."""
    calls: list[dict[str, Any]] = []
    self_hosted = object()

    async def roster(_session, **kwargs):
        """Two harnesses, each dumping the arguments it was serialised with."""
        calls.append(kwargs)
        return [
            SimpleNamespace(name=name, model_dump=lambda **dump: {"dump": dump})
            for name in ("aider", "codex")
        ]

    async def catalog(_session, *, user_id, endpoints):
        """The viewer's self-hosted models."""
        return self_hosted

    monkeypatch.setattr(rows_service, "list_agent_roster", roster)
    monkeypatch.setattr(rows_service, "endpoint_catalog", catalog)
    reads = _reads()

    built = await viewer_verdicts(
        object(), reads, "viewer", Role.CONTRIBUTOR, endpoints=[]
    )
    await viewer_verdicts(object(), reads, "owner", Role.ADMIN, endpoints=[])

    assert [(call["plugin_picks"], call["user_id"]) for call in calls] == [
        (False, "viewer"),
        (True, "viewer"),
        (False, "owner"),
        (True, "owner"),
    ]
    assert {call["include_models"] for call in calls} == {False}
    assert [call["owner_keys_routes"] for call in calls] == [False, False, True, True]
    assert {id(call["self_hosted_catalog"]) for call in calls} == {id(self_hosted)}
    assert {call["platform_gateway_available"] for call in calls} == {True}
    assert built == [
        VerdictRow(
            "trial", "aider", 0, {"dump": {"mode": "json", "exclude_unset": True}}
        ),
        VerdictRow(
            "trial", "codex", 1, {"dump": {"mode": "json", "exclude_unset": True}}
        ),
        VerdictRow(
            "plugin", "aider", 0, {"dump": {"mode": "json", "exclude_unset": True}}
        ),
        VerdictRow(
            "plugin", "codex", 1, {"dump": {"mode": "json", "exclude_unset": True}}
        ),
    ]


def test_only_new_or_changed_rows_are_written_and_gone_harnesses_dropped() -> None:
    """An unchanged verdict is never rewritten, so a rebuild sends Zero no row."""
    stored = {
        ("trial", "aider"): (0, {"state": "available"}, False),
        ("trial", "codex"): (1, {"state": "available"}, False),
        ("plugin", "gone"): (0, {"state": "unavailable"}, False),
    }
    built = [
        VerdictRow("trial", "aider", 0, {"state": "available"}),
        VerdictRow("trial", "codex", 1, {"state": "unavailable"}),
        VerdictRow("trial", "goose", 2, {"state": "available"}),
    ]

    upserts, gone = verdict_changes(stored, built)

    assert [row.harness for row in upserts] == ["codex", "goose"]
    assert gone == [("plugin", "gone")]


def test_a_moved_row_is_rewritten_even_with_the_same_verdict() -> None:
    """Roster order is part of what REST sends."""
    upserts, gone = verdict_changes(
        {("trial", "aider"): (1, {"state": "available"}, False)},
        [VerdictRow("trial", "aider", 0, {"state": "available"})],
    )

    assert [row.position for row in upserts] == [0]
    assert gone == []


def test_a_reprobe_flag_change_alone_rewrites_the_row() -> None:
    """The flag is what the reader acts on, so it is written with an unchanged body."""
    upserts, gone = verdict_changes(
        {("trial", "aider"): (0, {"state": "unavailable"}, False)},
        [VerdictRow("trial", "aider", 0, {"state": "unavailable"}, True)],
    )

    assert [row.reprobe_due for row in upserts] == [True]
    assert gone == []


def test_only_a_stale_connected_reasonless_public_endpoint_asks_for_a_reprobe() -> None:
    """The re-probe `reprobe_stale_endpoints` would start: never a relay, a revoked,
    disconnected or failed endpoint, or one probed under 30 minutes ago."""
    now = datetime.now(UTC)
    stale = timedelta(minutes=31)

    assert reprobe_candidate(_endpoint(EndpointAccess.PUBLIC_URL, stale, at=now))
    assert not reprobe_candidate(
        _endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=29), at=now)
    )
    assert not reprobe_candidate(_endpoint(EndpointAccess.RELAY, stale, at=now))
    for overrides in (
        {"revoked_at": now},
        {"status": EndpointStatus.DISCONNECTED},
        {"probe_reason": "the background re-check failed; refresh models"},
    ):
        assert not reprobe_candidate(
            _endpoint(EndpointAccess.PUBLIC_URL, stale, at=now, **overrides)
        )


async def test_only_self_hosted_trial_rows_ask_for_a_reprobe(monkeypatch) -> None:
    """A re-probe changes only a verdict that reads the self-hosted catalog: a trial
    row of a harness proven on self-hosted models, with the gateway up."""

    async def roster(_session, **_kwargs):
        """One harness proven on self-hosted models and one not."""
        return [
            SimpleNamespace(
                name=name,
                routing=SimpleNamespace(self_hosted_smoke_proven=proven),
                model_dump=lambda **_dump: {},
            )
            for name, proven in (("aider", True), ("codex", False))
        ]

    async def catalog(_session, *, user_id, endpoints):
        """No self-hosted models: the stale endpoint dropped out."""
        return None

    monkeypatch.setattr(rows_service, "list_agent_roster", roster)
    monkeypatch.setattr(rows_service, "endpoint_catalog", catalog)
    gateway_down = replace(_reads(), gateway_available=False)
    now = datetime.now(UTC)
    stale = [_endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=40), at=now)]
    fresh = [_endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=10), at=now)]

    due = await viewer_verdicts(
        object(), _reads(), "viewer", Role.CONTRIBUTOR, endpoints=stale
    )
    quiet = await viewer_verdicts(
        object(), _reads(), "viewer", Role.CONTRIBUTOR, endpoints=fresh
    )
    unrouted = await viewer_verdicts(
        object(), gateway_down, "viewer", Role.CONTRIBUTOR, endpoints=stale
    )

    assert [(row.context, row.harness) for row in due if row.reprobe_due] == [
        ("trial", "aider")
    ]
    assert not any(row.reprobe_due for row in (*quiet, *unrouted))


def test_the_deadline_is_the_earliest_live_probe_or_key_expiry() -> None:
    """Public probes count 30 minutes, relay probes a day, stale or revoked ones not."""
    public = _endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=10))
    relay = _endpoint(EndpointAccess.RELAY, timedelta(hours=1))
    stale = _endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=40))
    revoked = _endpoint(EndpointAccess.PUBLIC_URL, timedelta(minutes=1), revoked_at=NOW)
    key = _credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 1)
    key.expires_at = NOW + timedelta(minutes=5)
    lapsed = _credential(CredentialProvider.OPENAI, CredentialKind.API_KEY, 2)
    lapsed.expires_at = NOW - timedelta(minutes=5)

    assert verdict_deadline(
        [], [public, relay, stale, revoked], NO_REGISTRY, NOW
    ) == NOW + timedelta(minutes=20)
    assert verdict_deadline(
        [key, lapsed], [public], NO_REGISTRY, NOW
    ) == NOW + timedelta(minutes=5)
    assert verdict_deadline([lapsed], [relay], NO_REGISTRY, NOW) == NOW + timedelta(
        hours=23
    )
    assert verdict_deadline([lapsed], [stale, revoked], NO_REGISTRY, NOW) is None


def test_a_fresh_registry_ends_its_verdicts_when_its_evidence_expires() -> None:
    """The roster refuses routing evidence a day old, so that moment joins the
    deadline; a stale registry, or one already past it, adds nothing."""
    relay = _endpoint(EndpointAccess.RELAY, timedelta(hours=1))

    def registry(freshness: str, age: timedelta) -> HarnessRegistryView:
        """A registry built *age* ago."""
        return HarnessRegistryView(rows=(), freshness=freshness, generated_at=NOW - age)

    fresh = registry("fresh", timedelta(hours=23))
    assert verdict_deadline([], [relay], fresh, NOW) == NOW + timedelta(hours=1)
    assert verdict_deadline([], [], registry("stale", timedelta(hours=23)), NOW) is None
    assert verdict_deadline([], [], registry("fresh", timedelta(hours=25)), NOW) is None


def _registry_snapshot(at: datetime) -> dict[str, Any]:
    """A registry snapshot as `build_harness_registry` writes it at *at*."""
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": at.isoformat().replace("+00:00", "Z"),
        "freshness": "fresh",
        "source": {"harbor": "pinned"},
        "harnesses": [{"name": "aider", "classification": "shared"}],
        "smoke_proofs_digest": None,
    }
    snapshot["digest"] = _snapshot_digest(snapshot)
    return snapshot


def _compared(snapshot: dict[str, Any]) -> dict[str, Any]:
    """*snapshot* without the keys the registry update trigger drops."""
    dropped = next(
        source[4]
        for source in SHARED_SOURCES
        if source[0] == "harness_registry_snapshots"
    )["snapshot"]
    return {key: value for key, value in snapshot.items() if key not in dropped}


def test_a_registry_rebuild_of_the_same_harnesses_marks_no_viewer() -> None:
    """A daily rebuild or a repeated failed refresh moves only stamps and the
    digest; the refresh that turns the row stale changes what the roster shows."""
    fresh = _registry_snapshot(NOW)
    stale = stale_harness_registry(fresh, "OSError: gone", now=NOW + timedelta(days=1))
    retried = stale_harness_registry(
        stale, "OSError: gone", now=NOW + timedelta(days=1, seconds=30)
    )
    registry = [
        statement
        for statement in verdict_trigger_sql()
        if " ON harness_registry_snapshots " in statement
    ]

    assert _compared(_registry_snapshot(NOW + timedelta(days=1))) == _compared(fresh)
    assert _compared(retried) == _compared(stale)
    assert _compared(stale) != _compared(fresh)
    assert [statement.split()[3] for statement in registry] == [
        "agent_verdict_harness_registry_snapshots_insert",
        "agent_verdict_harness_registry_snapshots_update",
    ]
    assert (
        "WHEN (ROW(OLD.snapshot - ARRAY['generated_at', 'refresh_attempted_at', "
        "'digest'], OLD.error) IS DISTINCT FROM ROW(NEW.snapshot - "
        "ARRAY['generated_at', 'refresh_attempted_at', 'digest'], NEW.error))"
    ) in registry[1]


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


def test_a_heartbeat_marks_only_when_it_revives_a_lapsed_relay() -> None:
    """Reads count a relay lapsed past RELAY_LIVE before `relay_lapses` stores it,
    so the heartbeat ending that gap marks its owner; an ordinary one does not."""
    revival = [s for s in verdict_trigger_sql() if "UPDATE OF last_seen_at" in s]

    assert revival == [
        "CREATE CONSTRAINT TRIGGER agent_verdict_model_endpoints_revival AFTER UPDATE "
        "OF last_seen_at ON model_endpoints DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "WHEN (NEW.last_seen_at > "
        "COALESCE(OLD.last_seen_at, '-infinity') + interval '180 seconds') "
        "EXECUTE FUNCTION agent_verdict_owner_changed()"
    ]


def _registry_read(age: timedelta) -> VerdictReads:
    """Deployment reads with a fresh registry built *age* before the real clock."""
    return replace(
        _reads(),
        registry=HarnessRegistryView(
            rows=(), freshness="fresh", generated_at=datetime.now(UTC) - age
        ),
    )


def _pass_factory(
    pending: list[tuple[str, Any]], ran: list[str], next_at: datetime | None = None
) -> Any:
    """Fake sessions noting each statement's kind, answering *pending* viewers and
    *next_at* as the earliest stored deadline."""

    @asynccontextmanager
    async def factory():
        """One fake session per unit of work."""
        session = MagicMock()

        async def execute(statement):
            """Note the statement and answer the marked viewers."""
            ran.append(statement.__visit_name__)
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


def _rebuild_session(role: str | None, held: object, stored: list[tuple]) -> Any:
    """A session answering the role, the held marker and the stored rows in turn."""
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[role, held])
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


def _start_session(stored: str | None) -> Any:
    """A session holding *stored* as the deployment fingerprint."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=stored)
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    return session


def _marks_every_viewer(session: Any) -> bool:
    """Whether a statement re-marked every viewer row."""
    return any(
        isinstance(statement, sa.Update)
        and statement.table.name == "agent_verdict_viewers"
        and statement.whereclause is None
        for statement in _statements(session)
    )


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

    assert not _marks_every_viewer(session)


async def test_a_build_with_no_known_commit_marks_every_viewer() -> None:
    """With no commit to compare, its start cannot tell its code is the stored one."""
    session = _start_session(None)

    await mark_new_deployment(session, None)

    assert _marks_every_viewer(session)


def _fingerprint(**changes: Any) -> str | None:
    """The deployment digest over one set of read inputs, with *changes* applied."""
    facts: dict[str, Any] = {
        "byok": False,
        "versions": False,
        "local": False,
        "backend": IdentityBackend.DEV_HEADER,
        "gateway": True,
        "providers": ["openrouter"],
        "catalog": {"provider": "openai", "models": ["a"]},
        "registry": "registry-1",
    } | changes
    settings: Any = SimpleNamespace(
        cheaperinference_byok_enabled=facts["byok"],
        harness_versions_enabled=facts["versions"],
        is_local_environment=facts["local"],
        identity=SimpleNamespace(backend=facts["backend"]),
    )
    catalogs: Any = SimpleNamespace(providers=set(facts["providers"]))
    model_catalogs: Any = [SimpleNamespace(model_dump=lambda **_: facts["catalog"])]
    return deployment_fingerprint(
        settings, catalogs, model_catalogs, facts["gateway"], facts["registry"]
    )


@pytest.mark.parametrize(
    "change",
    [
        {"byok": True},
        {"versions": True},
        {"local": True},
        {"gateway": False},
        {"providers": ["openrouter", "openai"]},
        {"catalog": {"provider": "openai", "models": ["a", "b"]}},
        {"registry": "registry-2"},
    ],
)
def test_the_deployment_fingerprint_moves_with_each_input_a_verdict_reads(
    monkeypatch, change: dict[str, Any]
) -> None:
    """The same inputs give the same digest, and changing any one input moves it."""
    monkeypatch.setattr(rows_service, "worker_source_commit", lambda: "commit-1")
    base = _fingerprint()

    assert base is not None and base == _fingerprint()
    assert _fingerprint(**change) != base


def test_the_deployment_fingerprint_needs_a_commit_and_a_registry_key(
    monkeypatch,
) -> None:
    """Another commit moves the digest; an unknown commit or registry key gives None."""
    monkeypatch.setattr(rows_service, "worker_source_commit", lambda: "commit-1")
    first = _fingerprint()
    monkeypatch.setattr(rows_service, "worker_source_commit", lambda: "commit-2")

    assert _fingerprint() not in (first, None)
    assert _fingerprint(registry=None) is None
    monkeypatch.setattr(rows_service, "worker_source_commit", lambda: None)
    assert _fingerprint() is None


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


def test_the_migration_installs_the_triggers_this_module_states() -> None:
    """Migration 20261203_agent_verdicts.py runs these statements, then seeds every
    account; a later migration replacing them moves this comparison to that one."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    # Review (#3419, "never exercised by PostgreSQL"), shown invalid: Tests rule 5
    # bars database tests (STA-107); every trigger ran by hand on scratch Postgres
    # (`ge_test_sta224`, upgrade/downgrade/re-upgrade), as the PR body records.
    migration.op = MagicMock()

    migration.upgrade()

    ran = [call.args[0] for call in migration.op.execute.call_args_list]
    stated = list(verdict_trigger_sql())
    assert ran[: len(stated)] == stated
    assert ran[len(stated) :] == [migration.SEED]


def test_the_migration_names_its_checks_as_the_tables_declare_them() -> None:
    """The naming convention prefixes a plain name again, so a check the migration
    names in full must be `op.f`, or prod's names differ from the ORM's for good."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    rendered = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "output_buffer": rendered,
            "target_metadata": Base.metadata,
        },
    )
    migration.op = Operations(context)

    migration.upgrade()

    declared = "".join(
        str(CreateTable(table.__table__).compile(dialect=postgresql.dialect()))
        for table in (AgentVerdict, AgentVerdictInputs)
    )
    checks = re.compile(r"CONSTRAINT (ck_\w+) CHECK")
    assert set(checks.findall(declared)) == {
        "ck_agent_verdicts_context_known",
        "ck_agent_verdict_inputs_one_row",
    }
    assert set(checks.findall(rendered.getvalue())) == set(checks.findall(declared))


def test_every_mark_runs_at_commit_and_the_shared_mark_locks_in_order() -> None:
    """A mark inside a write held the viewer's row across that write's gateway calls,
    and two deployment-wide marks taking rows in no set order could deadlock."""
    statements = verdict_trigger_sql()
    triggers = [s for s in statements if not s.startswith("CREATE FUNCTION")]
    (shared,) = [s for s in statements if "agent_verdict_shared_changed() RETURNS" in s]

    assert len(triggers) == 14
    assert all(
        trigger.startswith("CREATE CONSTRAINT TRIGGER ")
        and " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW " in trigger
        for trigger in triggers
    )
    assert (
        "WHERE user_id IN (\n        SELECT user_id FROM agent_verdict_viewers "
        "ORDER BY user_id FOR UPDATE\n    );"
    ) in shared
