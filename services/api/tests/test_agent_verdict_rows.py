"""Stored deferred roster verdicts (STA-224): what marks a viewer, what a row holds."""

from __future__ import annotations

import importlib.util
import io
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from agent_verdict_support import (
    NOW,
    _credential,
    _endpoint,
    _native_definitions,
    _reads,
)
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from pydantic import BaseModel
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
from ge_api.schemas import AgentRosterRead
from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services import agents as agents_service
from ge_api.services import endpoints as endpoints_service
from ge_api.services.agent_verdict_rows import (
    CATALOG_TIMES,
    CREDENTIAL_COLUMNS,
    ENDPOINT_COLUMNS,
    MODEL_COLUMNS,
    SHARED_SOURCES,
    VerdictRow,
    deployment_fingerprint,
    verdict_changes,
    verdict_deadline,
    verdict_trigger_sql,
    viewer_verdicts,
)
from ge_api.services.endpoints import effective_status, reprobe_candidate
from ge_api.services.relay_slots import RELAY_LIVE
from ge_core.config import IdentityBackend
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    _snapshot_digest,
    stale_harness_registry,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
from ge_core.ports.identity import Role

MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261203_agent_verdicts.py"
NO_REGISTRY = HarnessRegistryView.unavailable("not built in tests")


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
        _ReadsOnly(),
        _reads(),
        "viewer",
        Role.CONTRIBUTOR,
        endpoints=endpoints,
        credentials=await held_credentials(None, user_id="viewer"),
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


async def test_the_roster_builds_from_the_credentials_it_is_handed(monkeypatch) -> None:
    """Given the viewer's credentials, neither context reads the vault again."""

    async def refused(_session, **_options):
        """A second vault read, which the handed credentials make unnecessary."""
        raise AssertionError("the roster read the vault itself")

    monkeypatch.setattr(agents_service, "list_credentials", refused)
    monkeypatch.setattr(agents_service, "native_agent_definitions", _native_definitions)
    monkeypatch.setattr(agents_service, "user_facing_launch_options", lambda _name: ())
    key = _credential(CredentialProvider.OPENROUTER, CredentialKind.API_KEY, 1)

    rows = await viewer_verdicts(
        _ReadsOnly(),
        _reads(),
        "viewer",
        Role.CONTRIBUTOR,
        endpoints=[],
        credentials=[key],
    )

    assert {row.context for row in rows} == {"trial", "plugin"}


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
        object(), reads, "viewer", Role.CONTRIBUTOR, endpoints=[], credentials=[]
    )
    await viewer_verdicts(
        object(), reads, "owner", Role.ADMIN, endpoints=[], credentials=[]
    )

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


async def test_a_stored_row_leaves_out_every_catalog_and_price_time(
    monkeypatch,
) -> None:
    """A list refresh that moves only its time marks no viewer, so the row holds no
    catalog or price time to go stale; its reader takes them from the catalog row."""

    def catalog(at: str) -> dict[str, Any]:
        """A catalog dump stamped *at*, as the roster serialises one."""
        return {
            "state": "gateway_proven",
            "freshness": "fresh",
            "choices": ["openrouter/a"],
            "models": [{"id": "a", "price": {"input": "0.1", "observed_at": at}}],
            "observed_at": at,
            "fresh_until": at,
            "stale_until": at,
        }

    async def roster(_session, **_options):
        """One harness whose catalogs carry the stored list's time."""
        dump = {
            "name": "aider",
            "model_catalog": catalog("2026-12-04T09:00:00Z"),
            "model_routes": [{"funding_route": "platform", "catalog": catalog("x")}],
        }
        return [SimpleNamespace(name="aider", model_dump=lambda **_dump: dump)]

    async def no_models(_session, *, user_id, endpoints):
        """No self-hosted models."""
        return None

    monkeypatch.setattr(rows_service, "list_agent_roster", roster)
    monkeypatch.setattr(rows_service, "endpoint_catalog", no_models)

    (trial, _plugin) = await viewer_verdicts(
        object(), _reads(), "viewer", Role.ADMIN, endpoints=[], credentials=[]
    )

    untimed = {
        "state": "gateway_proven",
        "freshness": "fresh",
        "choices": ["openrouter/a"],
        "models": [{"id": "a", "price": {"input": "0.1"}}],
    }
    assert trial.verdict == {
        "name": "aider",
        "model_catalog": untimed,
        "model_routes": [{"funding_route": "platform", "catalog": untimed}],
    }


def test_only_catalog_and_price_reads_carry_the_times_a_row_leaves_out() -> None:
    """Leaving a time out by name is safe only while no other part of the row has
    that name, so a new field named like one fails here first."""
    owners: dict[str, set[str]] = {}

    def walk(model: type[BaseModel]) -> None:
        """Note which read model owns each field named in CATALOG_TIMES."""
        for name, field in model.model_fields.items():
            if name in CATALOG_TIMES:
                owners.setdefault(name, set()).add(model.__name__)
            for arg in _nested(field.annotation):
                if isinstance(arg, type) and issubclass(arg, BaseModel):
                    walk(arg)

    walk(AgentRosterRead)

    assert owners == {
        "observed_at": {"AgentModelCatalogRead", "AgentModelPriceRead"},
        "fresh_until": {"AgentModelCatalogRead"},
        "stale_until": {"AgentModelCatalogRead"},
    }


def _nested(annotation: Any) -> list[Any]:
    """*annotation* and every type argument inside it, at any depth."""
    return [
        annotation,
        *(arg for inner in get_args(annotation) for arg in _nested(inner)),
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
        object(), _reads(), "viewer", Role.CONTRIBUTOR, endpoints=stale, credentials=[]
    )
    quiet = await viewer_verdicts(
        object(), _reads(), "viewer", Role.CONTRIBUTOR, endpoints=fresh, credentials=[]
    )
    unrouted = await viewer_verdicts(
        object(),
        gateway_down,
        "viewer",
        Role.CONTRIBUTOR,
        endpoints=stale,
        credentials=[],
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


def test_reads_and_the_revival_mark_share_the_liveness_cutoff() -> None:
    """At exactly RELAY_LIVE of silence reads still count a relay live and the revival
    mark stays quiet; one microsecond later both count it lapsed."""
    now = datetime.now(UTC)

    def relay(silent: timedelta) -> Any:
        """A connected relay whose last heartbeat was *silent* ago."""
        return _endpoint(
            EndpointAccess.RELAY, timedelta(0), at=now, last_seen_at=now - silent
        )

    assert effective_status(relay(RELAY_LIVE), now) is EndpointStatus.CONNECTED
    past = relay(RELAY_LIVE + timedelta(microseconds=1))
    assert effective_status(past, now) is EndpointStatus.DISCONNECTED
    (revival,) = [s for s in verdict_trigger_sql() if "UPDATE OF last_seen_at" in s]
    assert (
        "(NEW.last_seen_at > COALESCE(OLD.last_seen_at, '-infinity') + interval "
        f"'{int(RELAY_LIVE.total_seconds())} seconds')"
    ) in revival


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


def test_a_local_deployment_leaving_the_dev_header_backend_moves_the_digest(
    monkeypatch,
) -> None:
    """A local deployment lets every viewer spend owner keys only on the dev-header
    backend, so another identity backend there builds other verdicts."""
    monkeypatch.setattr(rows_service, "worker_source_commit", lambda: "commit-1")

    assert _fingerprint(local=True, backend=IdentityBackend.OIDC) != _fingerprint(
        local=True
    )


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


def test_a_role_change_marks_its_account() -> None:
    """The owner-key flag reads `users.role`, so a change of role marks the account."""
    assert (
        "CREATE CONSTRAINT TRIGGER agent_verdict_users_update AFTER UPDATE OF role ON"
        " users DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (ROW(OLD.role) IS"
        " DISTINCT FROM ROW(NEW.role)) EXECUTE FUNCTION agent_verdict_owner_changed()"
    ) in verdict_trigger_sql()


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
