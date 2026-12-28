"""Mocked endpoint lifecycle, re-probe and frozen-route decisions."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest
import sqlalchemy as sa
from endpoint_reads_support import MemoryStore
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.services import endpoints
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.self_hosted_probe import ProbeResult, ProbeTarget
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    ServerKind,
    gateway_alias,
)
from ge_core.ports.model_gateway import CatalogUnavailableReason as Reason

NOW = datetime(2026, 12, 8, 9, tzinfo=UTC)
OLD = NOW - timedelta(hours=2)
OWNER = "test-owner"
URL = "https://models.example.invalid"
NEXT_URL = "https://updated.example.invalid"
ENDPOINT_ID = UUID("12345678-0000-4000-8000-000000000002")
SYNTHETIC_KEY = "test-only-material-123456"
TARGET = ProbeTarget(URL, "192.0.2.10")
MODEL = "sh-12345678-alpha-q4-k-m"
JUDGE = "sh-12345678-judge-q4-k-m"


def endpoint_row(**fields):
    """An unpersisted endpoint matching the row shape of a connected server."""
    return ModelEndpoint(
        **(
            dict(
                endpoint_id=ENDPOINT_ID,
                user_id=OWNER,
                label="Test server",
                access=EndpointAccess.PUBLIC_URL,
                public_url=URL,
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
                confirmed_server_kind=ServerKind.UNSLOTH_STUDIO,
                created_at=OLD - timedelta(days=1),
                last_seen_at=OLD,
                last_probe_at=OLD,
                probed_at=OLD,
                models=[],
                anthropic_dialect=False,
                studio_loaded_facts_version=2,
            )
            | fields
        )
    )


def model_row(name="alpha", **fields):
    """A stored model row with a quantized deployment alias."""
    return EndpointModel(
        **(
            dict(
                endpoint_id=ENDPOINT_ID,
                model_id=name,
                display_name=name.title(),
                gateway_alias=gateway_alias(ENDPOINT_ID, name, "Q4_K_M"),
                seen_at=OLD,
                model_format="GGUF",
                quantization="Q4_K_M",
                quantization_unrecognized=False,
                copied_over_budget=False,
            )
            | fields
        )
    )


@pytest.fixture
def clock(monkeypatch):
    """Keep the recorded claim and endpoint timestamps deterministic."""
    mock = Mock(wraps=datetime)
    mock.now.return_value = NOW
    monkeypatch.setattr(endpoints, "datetime", mock)
    return mock


@pytest.fixture
def lifecycle(monkeypatch, clock):
    """Mock row-lock, side-effect and session boundaries for lifecycle calls."""
    session = Mock(spec=AsyncSession)
    store = MemoryStore()
    trace = Mock()
    for name in ("flush", "refresh", "add"):
        trace.attach_mock(getattr(session, name), name)
    patches = {
        name: AsyncMock()
        for name in (
            "_lock",
            "release_slot",
            "lock_secret_registry",
            "_invalidate_studio_lane_facts",
            "sweep_pending_gateway_detaches",
            "sweep_pending_secret_deletions",
        )
    }
    for name, mock in patches.items():
        monkeypatch.setattr(endpoints, name, mock)
        trace.attach_mock(mock, name)
    detach = AsyncMock(wraps=endpoints._detach)
    monkeypatch.setattr(endpoints, "_detach", detach)
    trace.attach_mock(detach, "_detach")
    proxy = SimpleNamespace(delete_model=AsyncMock())
    trace.attach_mock(proxy.delete_model, "delete_model")
    return SimpleNamespace(
        endpoint=endpoint_row(),
        session=session,
        store=store,
        settings=SimpleNamespace(),
        proxy=proxy,
        trace=trace,
        detach=detach,
        **patches,
    )


async def test_create_refuses_invalid_material_before_insert(lifecycle):
    """An invalid synthetic credential is refused before storing or adding a row."""
    f = lifecycle
    with pytest.raises(endpoints.EndpointRefused, match="credential shorter"):
        await endpoints.create_endpoint(
            f.session,
            f.store,
            f.settings,
            user_id=OWNER,
            label="Test",
            access=EndpointAccess.PUBLIC_URL,
            public_url=URL,
            upstream_api_key="x",
        )
    assert f.store.issued == []
    f.session.add.assert_not_called()
    f.session.flush.assert_not_awaited()
    assert f.trace.mock_calls == [
        call.sweep_pending_gateway_detaches(f.session, None, user_id=OWNER),
        call.lock_secret_registry(f.session),
        call.sweep_pending_secret_deletions(f.session, f.store, user_id=OWNER),
    ]


@pytest.mark.parametrize("case", ["absent", "other-owner"])
async def test_read_endpoint_refuses_missing_or_other_owned_row(case):
    """Look up the requested identity and refuse an absent or different owner's row."""
    session = Mock(spec=AsyncSession)
    row = endpoint_row(user_id="other-owner")

    async def select(statement):
        """Return only the row requested by this identity query."""
        assert [d["entity"] for d in statement.column_descriptions] == [ModelEndpoint]
        assert statement.whereclause.compare(ModelEndpoint.endpoint_id == ENDPOINT_ID)
        return None if case == "absent" else row

    session.scalar.side_effect = select
    error = (
        endpoints.EndpointNotFound if case == "absent" else endpoints.EndpointForbidden
    )
    with pytest.raises(error, match=str(ENDPOINT_ID)):
        await endpoints.read_endpoint(session, endpoint_id=ENDPOINT_ID, user_id=OWNER)
    session.scalar.assert_awaited_once()


async def test_update_rejects_invalid_material_before_label_or_storage(lifecycle):
    """All inputs are checked before writing the label or replacement material."""
    f = lifecycle
    with pytest.raises(endpoints.EndpointRefused, match="credential shorter"):
        await endpoints.update_endpoint(
            f.session,
            f.store,
            f.settings,
            endpoint=f.endpoint,
            label="Changed",
            upstream_api_key="x",
        )
    assert f.endpoint.label == "Test server"
    assert f.endpoint.upstream_key_secret_ref is None
    assert f.store.issued == []
    f.session.flush.assert_not_awaited()
    f._lock.assert_awaited_once_with(f.session, f.endpoint)


async def test_label_and_identical_url_preserve_the_catalog(lifecycle):
    """A harmless edit trims the label without invalidating a successful catalog."""
    f = lifecycle
    model = model_row(judge_certified_at=OLD)
    f.endpoint.models = [model]
    changed, old_ref, reprobe = await endpoints.update_endpoint(
        f.session,
        f.store,
        f.settings,
        endpoint=f.endpoint,
        label="  Friendly label  ",
        public_url=URL,
    )
    assert (changed, old_ref, reprobe) == (f.endpoint, None, False)
    assert f.endpoint.label == "Friendly label"
    assert f.endpoint.last_probe_at == OLD
    assert model.judge_certified_at == OLD
    assert f.trace.mock_calls == [
        call._lock(f.session, f.endpoint),
        call.flush(),
        call.refresh(f.endpoint, ["slot", "models"]),
    ]


@pytest.mark.parametrize("operation", ["replace", "clear", "clear-absent", "url"])
async def test_update_invalidates_only_changed_routing(lifecycle, operation):
    """A changed route resets facts; old material remains for caller cleanup."""
    f = lifecycle
    old_ref = (
        None if operation == "clear-absent" else await f.store.put("test-old-material")
    )
    f.endpoint.upstream_key_secret_ref = old_ref
    model = model_row(judge_certified_at=OLD, declared_quantization="Q4_K_M")
    marked = model_row(
        "marked",
        quantization=None,
        quantization_unrecognized=True,
        rejected_quantization_digest="a" * 64,
    )
    f.endpoint.models = [model, marked]
    options = (
        {"upstream_api_key": SYNTHETIC_KEY}
        if operation == "replace"
        else {"clear_upstream_api_key": True}
        if operation.startswith("clear")
        else {"public_url": NEXT_URL}
    )
    changed, replaced, reprobe = await endpoints.update_endpoint(
        f.session,
        f.store,
        f.settings,
        endpoint=f.endpoint,
        **options,
    )
    assert changed is f.endpoint
    assert replaced == (old_ref if operation in {"clear", "replace"} else None)
    assert reprobe is (operation != "clear-absent")
    if operation == "replace":
        assert changed.upstream_key_secret_ref != old_ref
        assert await f.store.get(changed.upstream_key_secret_ref) == SYNTHETIC_KEY
        f.lock_secret_registry.assert_awaited_once_with(f.session)
    else:
        f.lock_secret_registry.assert_not_awaited()
        assert changed.upstream_key_secret_ref == (
            old_ref if operation == "url" else None
        )
    if old_ref is not None:
        assert await f.store.get(old_ref) == "test-old-material"
    assert f.store.destroyed == []
    assert changed.public_url == (NEXT_URL if operation == "url" else URL)
    if reprobe:
        assert (
            changed.last_probe_at,
            changed.probe_reason,
            changed.confirmed_server_kind,
        ) == (None, "edited; refresh models", None)
        for row in (model, marked):
            assert (
                row.quantization,
                row.model_format,
                row.quantization_unrecognized,
                row.rejected_quantization_digest,
            ) == (None, None, False, None)
        assert model.judge_certified_at is None
        assert (
            model.judge_certification_reason
            == "the endpoint route changed; certify again"
        )
        assert model.declared_quantization == "Q4_K_M"
        f._invalidate_studio_lane_facts.assert_awaited_once_with(f.session, ENDPOINT_ID)
    else:
        assert changed.last_probe_at == OLD
        assert model.judge_certified_at == OLD
        f._invalidate_studio_lane_facts.assert_not_awaited()
    names = [entry[0] for entry in f.trace.mock_calls]
    assert names == (
        ["_lock"]
        + (["lock_secret_registry"] if operation == "replace" else [])
        + (["_invalidate_studio_lane_facts"] if reprobe else [])
        + ["flush", "refresh"]
    )


@pytest.mark.parametrize("changed", [False, True])
async def test_edit_still_current_uses_the_row_after_refresh(lifecycle, changed):
    """A later route edit seen on refresh supersedes the saved routing snapshot."""
    f = lifecycle
    snapshot = (URL, None)

    async def refresh(target, attributes):
        """Simulate a committed URL update returned by the requested fields."""
        assert target is f.endpoint
        assert attributes == ["public_url", "upstream_key_secret_ref"]
        if changed:
            target.public_url = NEXT_URL

    f.session.refresh.side_effect = refresh
    assert (
        await endpoints.edit_still_current(f.session, f.endpoint, snapshot)
        is not changed
    )
    f.session.refresh.assert_awaited_once_with(
        f.endpoint, ["public_url", "upstream_key_secret_ref"]
    )


async def test_detach_removes_each_deployment_and_dates_the_row(lifecycle):
    """Remove primary and retained legacy names before marking detached."""
    f = lifecycle
    row = model_row(legacy_gateway_alias="sh-12345678-alpha")
    await endpoints._detach(f.proxy, row, NOW)
    assert f.proxy.delete_model.await_args_list == [
        call(MODEL),
        call("sh-12345678-alpha"),
    ]
    assert (row.disappeared_at, row.gateway_detached_at) == (NOW, NOW)


@pytest.mark.parametrize("already_detached", [False, True])
async def test_detach_without_gateway_does_not_claim_an_unperformed_delete(
    lifecycle, already_detached
):
    """Without a gateway only an already detached row may be dated again."""
    row = model_row(
        disappeared_at=OLD if already_detached else None,
        gateway_detached_at=OLD if already_detached else None,
    )
    if already_detached:
        await endpoints._detach(None, row, NOW)
        assert (row.disappeared_at, row.gateway_detached_at) == (OLD, NOW)
    else:
        with pytest.raises(
            endpoints.EndpointRefused, match="gateway is not configured"
        ):
            await endpoints._detach(None, row, NOW)
        assert (row.disappeared_at, row.gateway_detached_at) == (None, None)
    lifecycle.proxy.delete_model.assert_not_awaited()


async def test_revoked_endpoint_is_left_alone(lifecycle):
    """Revocation of an already terminal row is idempotent."""
    f = lifecycle
    f.endpoint.status = EndpointStatus.REVOKED
    f.endpoint.revoked_at = OLD
    f.endpoint.models = [model_row()]
    assert (
        await endpoints.revoke_endpoint(f.session, f.store, f.proxy, f.endpoint)
        is f.endpoint
    )
    assert f.endpoint.revoked_at == OLD
    assert f.trace.mock_calls == [call._lock(f.session, f.endpoint)]


async def test_revoke_releases_slot_after_detach_even_if_gateway_unavailable(lifecycle):
    """A configured gateway's error leaves the row for retry, not the endpoint live."""
    f = lifecycle
    detached = model_row("old", disappeared_at=OLD, gateway_detached_at=OLD)
    removed = model_row("removed", legacy_gateway_alias="sh-12345678-removed")
    pending = model_row("pending")
    f.endpoint.models = [detached, removed, pending]
    f.endpoint.access = EndpointAccess.RELAY
    f.endpoint.public_url = None
    f.endpoint.connector_secret_ref = await f.store.put("test-connector-material")
    f.endpoint.relay_lapsed_at = OLD
    ref = await f.store.put("test-old-material")
    f.endpoint.upstream_key_secret_ref = ref

    async def delete(alias):
        """Reject the one selected deployment, not other names."""
        if alias == pending.gateway_alias:
            raise LiteLlmProxyError("mock gateway unavailable")

    f.proxy.delete_model.side_effect = delete
    result = await endpoints.revoke_endpoint(f.session, f.store, f.proxy, f.endpoint)
    assert result is f.endpoint
    assert (result.status, result.revoked_at, result.relay_lapsed_at) == (
        EndpointStatus.REVOKED,
        NOW,
        None,
    )
    assert (detached.disappeared_at, detached.gateway_detached_at) == (OLD, OLD)
    assert (removed.disappeared_at, removed.gateway_detached_at) == (NOW, NOW)
    assert pending.gateway_detached_at is None
    assert f.detach.await_args_list == [
        call(f.proxy, removed, NOW),
        call(f.proxy, pending, NOW),
    ]
    assert f.proxy.delete_model.await_args_list == [
        call(removed.gateway_alias),
        call("sh-12345678-removed"),
        call(pending.gateway_alias),
    ]
    assert f.trace.mock_calls == [
        call._lock(f.session, result),
        call._detach(f.proxy, removed, NOW),
        call.delete_model(removed.gateway_alias),
        call.delete_model("sh-12345678-removed"),
        call._detach(f.proxy, pending, NOW),
        call.delete_model(pending.gateway_alias),
        call.release_slot(f.session, endpoint_id=ENDPOINT_ID),
        call.flush(),
        call.refresh(result, ["slot", "models"]),
    ]
    assert await f.store.get(ref) == "test-old-material"
    assert await f.store.get(result.connector_secret_ref) == "test-connector-material"


async def test_revoke_refuses_unconfigured_gateway_before_releasing_slot(lifecycle):
    """An unperformed detach leaves a live endpoint and its slot unchanged."""
    f = lifecycle
    f.endpoint.models = [model_row()]
    with pytest.raises(endpoints.EndpointRefused, match="gateway is not configured"):
        await endpoints.revoke_endpoint(f.session, f.store, None, f.endpoint)
    assert (f.endpoint.status, f.endpoint.revoked_at) == (
        EndpointStatus.CONNECTED,
        None,
    )
    assert f.trace.mock_calls == [
        call._lock(f.session, f.endpoint),
        call._detach(None, f.endpoint.models[0], NOW),
        call.flush(),
    ]


@pytest.mark.parametrize(
    "case",
    ["absent", "resolution-error", "empty", "refused", "missing-material", "resolved"],
)
async def test_probe_target_handles_classified_synthetic_inputs(monkeypatch, case):
    """Local resolver/store outcomes; a refused classification reads no material."""
    resolver = SimpleNamespace(resolve=AsyncMock(return_value=["192.0.2.10"]))
    store = MemoryStore()
    ref = (
        "file:missing-test-ref"
        if case == "missing-material"
        else await store.put(SYNTHETIC_KEY)
    )
    get = AsyncMock(wraps=store.get)
    monkeypatch.setattr(store, "get", get)
    classified = Mock(return_value=case != "refused")
    monkeypatch.setattr(endpoints, "address_is_public", classified)
    if case == "resolution-error":
        resolver.resolve.side_effect = OSError("mock resolver unavailable")
    elif case == "empty":
        resolver.resolve.return_value = []
    actual = await endpoints.probe_target_for_url(
        None if case == "absent" else URL,
        EndpointAccess.PUBLIC_URL,
        ref,
        store,
        resolver,
    )
    if case == "resolved":
        assert isinstance(actual, ProbeTarget)
        assert (actual.base_url, actual.resolved_ip, actual.api_key) == (
            URL,
            "192.0.2.10",
            SYNTHETIC_KEY,
        )
    elif case == "missing-material":
        assert actual is Reason.CREDENTIAL_UNUSABLE
    else:
        assert actual is Reason.PROVIDER_UNAVAILABLE
    if case == "absent":
        resolver.resolve.assert_not_awaited()
    else:
        resolver.resolve.assert_awaited_once_with("models.example.invalid")
    if case in {"refused", "missing-material", "resolved"}:
        classified.assert_called_once_with("192.0.2.10")
    else:
        classified.assert_not_called()
    if case in {"missing-material", "resolved"}:
        get.assert_awaited_once_with(ref)
    else:
        get.assert_not_awaited()


@pytest.mark.parametrize("address", ("64:ff9b::10.0.0.1", "::10.0.0.1", "fec0::1"))
async def test_probe_target_refuses_non_public_ipv6_answers(
    monkeypatch, address: str
) -> None:
    """Public-URL probes refuse NAT64, IPv4-compatible, and site-local DNS answers."""
    resolver = SimpleNamespace(resolve=AsyncMock(return_value=[address]))
    store = MemoryStore()
    ref = await store.put(SYNTHETIC_KEY)
    get = AsyncMock(wraps=store.get)
    monkeypatch.setattr(store, "get", get)
    actual = await endpoints.probe_target_for_url(
        URL, EndpointAccess.PUBLIC_URL, ref, store, resolver
    )
    assert actual is Reason.PROVIDER_UNAVAILABLE
    get.assert_not_awaited()


@pytest.mark.parametrize(
    "case", ["target-refusal", "target-timeout", "probe-timeout", "success"]
)
async def test_probe_at_translates_mocked_refusals_and_timeouts(monkeypatch, case):
    """The probe seam receives only a resolved target and preserves its observation."""
    store, resolver, transport = MemoryStore(), object(), object()
    target = AsyncMock(return_value=TARGET)
    result = ProbeResult(ServerKind.VLLM, (), True)
    probe = AsyncMock(return_value=result)
    if case == "target-refusal":
        target.return_value = Reason.PROVIDER_UNAVAILABLE
    elif case == "target-timeout":
        target.side_effect = TimeoutError()
    elif case == "probe-timeout":
        probe.side_effect = TimeoutError()
    monkeypatch.setattr(endpoints, "probe_target_for_url", target)
    monkeypatch.setattr(endpoints, "probe_endpoint", probe)
    actual = await endpoints._probe_at(
        URL, EndpointAccess.PUBLIC_URL, None, store, resolver, transport
    )
    target.assert_awaited_once_with(
        URL, EndpointAccess.PUBLIC_URL, None, store, resolver
    )
    if case.startswith("target-"):
        probe.assert_not_awaited()
    else:
        probe.assert_awaited_once_with(TARGET, transport)
    reason = (
        Reason.PROVIDER_UNAVAILABLE
        if case == "target-refusal"
        else Reason.PROVIDER_TIMEOUT
    )
    assert actual == (
        (TARGET, result)
        if case == "success"
        else (reason, ProbeResult(None, (), False, reason))
    )


class ReprobeCase:
    """A re-probe with separate fake claim/merge sessions and an actual local gate."""

    def __init__(self, monkeypatch):
        """Track session lifetimes and assign each I/O result by its call arguments."""
        self.endpoint = endpoint_row()
        self.claim = Mock(spec=AsyncSession)
        self.merge = Mock(spec=AsyncSession)
        self.settings = SimpleNamespace()
        self.store = MemoryStore()
        self.transport, self.resolver, self.proxy = object(), object(), object()
        self.gate = asyncio.Semaphore(1)
        self.trace = Mock()
        self.active = None
        self.opened = 0
        self.mode = "success"
        self.result = ProbeResult(ServerKind.VLLM, (), False)
        self.claim.scalar.side_effect = self.claim_row
        self.read = AsyncMock(side_effect=self.read_row)
        self.lock = AsyncMock()
        self.probe = AsyncMock(side_effect=self.probe_at)
        self.refresh = AsyncMock(side_effect=self.refresh_row)
        self.left = Mock(return_value=10.0)
        self.release = AsyncMock()
        self.leave = AsyncMock()
        for name, mock in (
            ("read_endpoint", self.read),
            ("_lock", self.lock),
            ("_probe_at", self.probe),
            ("refresh_endpoint", self.refresh),
            ("_claim_left", self.left),
            ("_release_claim", self.release),
            ("_leave_for_owner", self.leave),
        ):
            monkeypatch.setattr(endpoints, name, mock)
            self.trace.attach_mock(mock, name)
        self.trace.attach_mock(self.claim.scalar, "claim")
        self.trace.attach_mock(self.claim.commit, "claim_commit")
        self.trace.attach_mock(self.merge.commit, "merge_commit")

    @asynccontextmanager
    async def sessions(self):
        """Open exactly one claim or merge session and record closing it."""
        assert self.active is None
        session = (self.claim, self.merge)[self.opened]
        self.opened += 1
        self.active = session
        self.trace.open(session)
        try:
            yield session
        finally:
            self.active = None
            self.trace.close(session)

    async def read_row(self, session, *, endpoint_id, user_id):
        """Serve only this owner's exact endpoint in the active session."""
        assert endpoint_id == ENDPOINT_ID
        assert user_id == OWNER
        assert session is self.active
        assert self.gate.locked() is (session is self.merge)
        return self.endpoint

    async def claim_row(self, statement):
        """Check the conditional claim statement and apply its simulated update."""
        expected = (
            sa.update(ModelEndpoint)
            .where(
                ModelEndpoint.endpoint_id == ENDPOINT_ID,
                sa.or_(
                    ModelEndpoint.probe_requested_at.is_(None),
                    ModelEndpoint.probe_requested_at <= NOW - endpoints.REPROBE_BACKOFF,
                ),
            )
            .values(probe_requested_at=NOW)
            .returning(ModelEndpoint.endpoint_id)
        )
        assert statement.compare(expected)
        assert statement.get_execution_options()["synchronize_session"] is False
        previous = self.endpoint.probe_requested_at
        if previous is not None and previous > NOW - endpoints.REPROBE_BACKOFF:
            return None
        self.endpoint.probe_requested_at = NOW
        return ENDPOINT_ID

    async def probe_at(self, url, access, ref, store, resolver, transport):
        """Probe outside both database sessions and the gateway merge gate."""
        assert self.active is None
        assert not self.gate.locked()
        assert (url, access, ref, store, resolver, transport) == (
            URL,
            EndpointAccess.PUBLIC_URL,
            None,
            self.store,
            self.resolver,
            self.transport,
        )
        if self.mode == "timeout":
            raise TimeoutError()
        if self.mode == "error":
            raise RuntimeError("mock unexpected probe failure")
        return TARGET, self.result

    async def refresh_row(self, session, store, settings, proxy, endpoint, **options):
        """Merge the prior observation under the gate and simulate its outcome."""
        assert session is self.active is self.merge
        assert self.gate.locked()
        assert (store, settings, proxy, endpoint) == (
            self.store,
            self.settings,
            self.proxy,
            self.endpoint,
        )
        assert options["wait_for_lock"] is False
        assert options["skip_if_fresh"] == endpoints.CATALOG_FRESH
        assert options["reregister_unchanged"] is False
        when, target, observation = options["prior_probe"]
        assert when == NOW
        if self.mode == "timeout":
            assert target is Reason.PROVIDER_TIMEOUT
            assert observation == ProbeResult(None, (), False, Reason.PROVIDER_TIMEOUT)
        else:
            assert (target, observation) == (TARGET, self.result)
        if self.mode == "superseded":
            raise endpoints.ProbeSuperseded("mock newer refresh")
        if self.mode == "gateway":
            endpoint.last_probe_at = NOW
            raise endpoints.GatewayUnconfirmed("mock gateway refusal")
        endpoint.last_probe_at = NOW if observation.ok else None
        endpoint.probe_reason = observation.reason.value if observation.reason else None
        return endpoint, observation

    async def run(self):
        """Run the real re-probe against the two fake session contexts."""
        await endpoints._reprobe(
            self.sessions,
            self.store,
            self.settings,
            self.proxy,
            ENDPOINT_ID,
            user_id=OWNER,
            gate=self.gate,
            transport=self.transport,
            resolver=self.resolver,
        )

    def names(self):
        """Actual observed context and I/O call order."""
        return [entry[0] for entry in self.trace.mock_calls]


@pytest.fixture
def reprobe(monkeypatch, clock):
    """A fixed-clock re-probe fixture with no real endpoints or connections."""
    return ReprobeCase(monkeypatch)


@pytest.mark.parametrize("mode", ["success", "timeout", "gateway", "failed-result"])
async def test_reprobe_commits_claim_then_merges_without_connection_during_probe(
    reprobe, mode
):
    """Merge a claimed observation under the gate with success/failure dates."""
    f = reprobe
    f.mode = mode
    if mode == "failed-result":
        f.result = ProbeResult(None, (), False, Reason.PROVIDER_UNAVAILABLE)
    await f.run()
    assert f.read.await_args_list == [
        call(f.claim, endpoint_id=ENDPOINT_ID, user_id=OWNER),
        call(f.merge, endpoint_id=ENDPOINT_ID, user_id=OWNER),
    ]
    f.lock.assert_awaited_once_with(f.claim, f.endpoint, wait=False)
    f.left.assert_called_once_with(NOW)
    assert f.names() == [
        "open",
        "read_endpoint",
        "_lock",
        "claim",
        "claim_commit",
        "close",
        "_claim_left",
        "_probe_at",
        "open",
        "read_endpoint",
        "refresh_endpoint",
        "merge_commit",
        "close",
    ]
    assert (f.active, f.gate.locked()) == (None, False)
    if mode == "success":
        assert (
            f.endpoint.last_probe_at,
            f.endpoint.probe_requested_at,
            f.endpoint.probe_reason,
        ) == (NOW, None, None)
    elif mode == "gateway":
        assert (
            f.endpoint.last_probe_at,
            f.endpoint.probe_requested_at,
            f.endpoint.probe_reason,
        ) == (OLD, NOW, endpoints.GATEWAY_UNCONFIRMED_REASON)
    else:
        assert (f.endpoint.last_probe_at, f.endpoint.probe_requested_at) == (None, NOW)
        assert f.endpoint.probe_reason == (
            Reason.PROVIDER_TIMEOUT.value
            if mode == "timeout"
            else Reason.PROVIDER_UNAVAILABLE.value
        )
    f.release.assert_not_awaited()
    f.leave.assert_not_awaited()


async def test_reprobe_recent_claim_stops_without_opening_merge_session(reprobe):
    """The claim read answers from the current row's timestamp, not a canned value."""
    f = reprobe
    claimed = NOW - timedelta(seconds=1)
    f.endpoint.probe_requested_at = claimed
    await f.run()
    assert f.endpoint.probe_requested_at == claimed
    assert f.names() == ["open", "read_endpoint", "_lock", "claim", "close"]
    f.claim.commit.assert_not_awaited()
    f.probe.assert_not_awaited()
    f.release.assert_not_awaited()


@pytest.mark.parametrize("case", ["no-time", "superseded"])
async def test_reprobe_releases_its_own_claim_after_supersession(reprobe, case):
    """Only this claimed timestamp is released on a budget or merge supersession."""
    f = reprobe
    if case == "no-time":
        f.left.return_value = 0
    else:
        f.mode = "superseded"
    await f.run()
    f.release.assert_awaited_once_with(f.sessions, ENDPOINT_ID, NOW, user_id=OWNER)
    assert f.names()[-1] == "_release_claim"
    assert f.active is None
    f.merge.commit.assert_not_awaited()
    if case == "no-time":
        f.probe.assert_not_awaited()
        f.refresh.assert_not_awaited()
    else:
        f.refresh.assert_awaited_once()
    f.leave.assert_not_awaited()


async def test_reprobe_unexpected_failure_leaves_owner_reason_and_propagates(reprobe):
    """An unexpected probe error is handed to the owner's recovery path."""
    reprobe.mode = "error"
    with pytest.raises(RuntimeError, match="mock unexpected probe failure"):
        await reprobe.run()
    reprobe.leave.assert_awaited_once_with(reprobe.sessions, ENDPOINT_ID, user_id=OWNER)
    reprobe.release.assert_not_awaited()
    assert reprobe.names()[-1] == "_leave_for_owner"
    assert reprobe.active is None
    reprobe.refresh.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "busy", "fresh", "stale"])
async def test_leave_for_owner_records_reason_only_on_still_due_endpoint(
    monkeypatch, clock, case
):
    """An error reason must not overwrite a row already refreshed or no longer found."""
    session = Mock(spec=AsyncSession)
    row = endpoint_row(last_probe_at=NOW if case == "fresh" else OLD)

    @asynccontextmanager
    async def sessions():
        """Yield the local session once."""
        yield session

    read = AsyncMock(return_value=row)
    lock = AsyncMock()
    if case == "missing":
        read.side_effect = endpoints.EndpointNotFound(str(ENDPOINT_ID))
    elif case == "busy":
        lock.side_effect = endpoints.ProbeSuperseded("mock busy row")
    monkeypatch.setattr(endpoints, "read_endpoint", read)
    monkeypatch.setattr(endpoints, "_lock", lock)
    await endpoints._leave_for_owner(sessions, ENDPOINT_ID, user_id=OWNER)
    read.assert_awaited_once_with(session, endpoint_id=ENDPOINT_ID, user_id=OWNER)
    if case == "missing":
        lock.assert_not_awaited()
    else:
        lock.assert_awaited_once_with(session, row, wait=False)
    if case == "stale":
        assert row.probe_reason == endpoints.REPROBE_FAILED_REASON
        session.commit.assert_awaited_once()
    else:
        assert row.probe_reason is None
        session.commit.assert_not_awaited()


def alias_facts(alias, **fields):
    """An owner's ordinary catalog facts, independent of a running endpoint."""
    return endpoints.SelfHostedAliasFacts(
        **(
            dict(
                alias=alias,
                model_id="alpha" if alias == MODEL else "judge",
                endpoint_id=ENDPOINT_ID,
                endpoint_label="Test server",
                judge_certified=True,
                quantization="Q4_K_M",
                requires_quantization=False,
                parallel_slots=2,
                loaded=True,
                lane_bearing=True,
                context_length=8192,
                sampling={"temperature": 0.3},
                load_settings={"cache_type_kv": "q8_0"},
            )
            | fields
        )
    )


class RouteCase:
    """Query the synthetic owned catalog by the actual alias and freshness arguments."""

    def __init__(self, monkeypatch):
        """Hold the owner's live/unchecked facts and a traced lookup seam."""
        self.session = Mock(spec=AsyncSession)
        self.owned = {alias: alias_facts(alias) for alias in (MODEL, JUDGE)}
        self.live = {MODEL, JUDGE}
        self.read = AsyncMock(side_effect=self.lookup)
        monkeypatch.setattr(endpoints, "owned_alias_facts", self.read)

    async def lookup(
        self, session, *, user_id, aliases, require_live, hold_sampling=False
    ):
        """Return only owned rows whose requested names and live predicate match."""
        assert session is self.session
        assert user_id == OWNER
        return {
            alias: self.owned[alias]
            for alias in aliases
            if alias in self.owned and (not require_live or alias in self.live)
        }

    async def refusal(self, **fields):
        """Check the route with independently chosen snapshot metadata."""
        return await endpoints.self_hosted_route_refusal(
            self.session,
            user_id=OWNER,
            **({"model": MODEL, "judge_model": JUDGE} | fields),
        )


@pytest.fixture
def route(monkeypatch):
    """One model and judge from the test owner's synthetic catalog."""
    return RouteCase(monkeypatch)


async def test_non_self_hosted_route_does_not_read_endpoint_catalog(route):
    """An unrelated route does not need endpoint facts."""
    assert await route.refusal(model="ordinary-model", judge_model=None) is None
    route.read.assert_not_awaited()


@pytest.mark.parametrize("role", ["model", "judge"])
@pytest.mark.parametrize("unchecked", [False, True])
async def test_route_reports_missing_or_unchecked_owned_alias(route, role, unchecked):
    """A stale owned row has a refresh reason; a missing row has a missing reason."""
    alias = MODEL if role == "model" else JUDGE
    route.live.remove(alias)
    if not unchecked:
        del route.owned[alias]
    actual = await route.refusal(hold_sampling=True)
    if unchecked:
        assert (
            actual == "Test server has not been checked recently or is disconnected; "
            "refresh the endpoint and try again"
        )
    else:
        assert (
            actual
            == f"self-hosted {role} is no longer served by one of your connected "
            "endpoints"
        )
    assert route.read.await_args_list == [
        call(
            route.session,
            user_id=OWNER,
            aliases={MODEL, JUDGE},
            require_live=True,
            hold_sampling=True,
        ),
        call(route.session, user_id=OWNER, aliases={alias}, require_live=False),
    ]


@pytest.mark.parametrize(
    ("alias", "changes", "expected"),
    [
        (
            MODEL,
            {"requires_quantization": True, "quantization": None},
            "self-hosted GGUF model quantization is unknown",
        ),
        (
            MODEL,
            {"copied_over_budget": True, "load_settings": {}},
            endpoints.OVER_COPIED_BUDGET_REFUSAL,
        ),
        (MODEL, {"loaded": False}, "load the model on Test server before launching"),
        (
            JUDGE,
            {"requires_quantization": True, "quantization": None},
            "self-hosted GGUF judge quantization is unknown",
        ),
        (JUDGE, {"judge_certified": False}, "self-hosted judge model is not certified"),
        (
            JUDGE,
            {"loaded": False},
            "load the judge model on Test server before launching",
        ),
    ],
)
async def test_route_refuses_ineligible_catalog_facts(route, alias, changes, expected):
    """The selected row's actual recorded facts drive the user-facing refusal."""
    route.owned[alias] = replace(route.owned[alias], **changes)
    actual = await route.refusal()
    assert actual is not None and actual.startswith(expected)
    route.read.assert_awaited_once_with(
        route.session,
        user_id=OWNER,
        aliases={MODEL, JUDGE},
        require_live=True,
        hold_sampling=False,
    )


def frozen_route():
    """The stored metadata of a route whose model and judge still agree."""
    return dict(
        require_snapshot_match=True,
        model_quantization="Q4_K_M",
        judge_model_quantization="Q4_K_M",
        model_context_length=8192,
        judge_model_context_length=8192,
        model_sampling={"temperature": 0.3},
        judge_model_sampling={"temperature": 0.3},
        model_load_settings={"cache_type_kv": "q8_0"},
    )


@pytest.mark.parametrize(
    ("changed", "value", "expected"),
    [
        (
            "model_quantization",
            "Q8_0",
            f"self-hosted model {MODEL} quantization changed from Q8_0 to Q4_K_M",
        ),
        (
            "judge_model_quantization",
            "Q8_0",
            f"self-hosted model {JUDGE} quantization changed from Q8_0 to Q4_K_M",
        ),
        (
            "model_context_length",
            4096,
            f"self-hosted model {MODEL} context window changed from 4096 to 8192",
        ),
        (
            "judge_model_context_length",
            4096,
            f"self-hosted judge {JUDGE} context window changed from 4096 to 8192",
        ),
        (
            "model_sampling",
            {"temperature": 0.5},
            f"self-hosted model {MODEL} sampling changed from "
            "temperature 0.5 to temperature 0.3",
        ),
        (
            "judge_model_sampling",
            {"temperature": 0.5},
            f"self-hosted judge {JUDGE} sampling changed from "
            "temperature 0.5 to temperature 0.3",
        ),
        ("model_load_settings", {"cache_type_kv": "f16"}, "changed from f16 to q8_0"),
    ],
)
async def test_route_reports_the_changed_frozen_fact(route, changed, value, expected):
    """Compare independent stored route values against the current catalog."""
    actual = await route.refusal(**(frozen_route() | {changed: value}))
    assert actual is not None
    assert expected in actual and actual.endswith("submit a new run")


@pytest.mark.parametrize(
    "case", ["matching", "unknown-context", "judge-only", "worker-loadable"]
)
async def test_route_accepts_matching_or_not_previously_known_facts(route, case):
    """Ordinary eligible routes have no refusal when their recorded facts agree."""
    options = frozen_route()
    if case == "unknown-context":
        options["model_context_length"] = options["judge_model_context_length"] = None
    elif case == "judge-only":
        options["model"] = "ordinary-model"
    elif case == "worker-loadable":
        route.owned[MODEL] = replace(
            route.owned[MODEL], loaded=False, worker_loadable=True
        )
    assert await route.refusal(**options) is None
    route.read.assert_awaited_once_with(
        route.session,
        user_id=OWNER,
        aliases={JUDGE} if case == "judge-only" else {MODEL, JUDGE},
        require_live=True,
        hold_sampling=False,
    )
