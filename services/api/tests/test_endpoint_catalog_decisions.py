"""Mocked endpoint sweep, alias, lock and catalog decisions (E3)."""

from __future__ import annotations

import socket
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result, Scalars
from endpoint_reads_support import MemoryStore, session_factory
from selected_reads_support import passes
from sqlalchemy.ext.asyncio import AsyncSession
from test_endpoint_lifecycle_decisions import (
    ENDPOINT_ID,
    MODEL,
    NOW,
    OLD,
    OWNER,
    TARGET,
    URL,
    Reason,
    endpoint_row,
    model_row,
)
from test_endpoint_lifecycle_decisions import (
    clock as clock,
)

from ge_api.db.base import text_array
from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    ModelEndpoint,
    PluginRunGatewayRoute,
)
from ge_api.services import endpoints, studio_control
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.self_hosted_probe import ProbeResult
from ge_core.models.self_hosted import EndpointStatus, ServerKind, gateway_alias
from ge_core.ports.model_gateway import CatalogFreshness


def paired(name, *, endpoint_fields=None, model_fields=None):
    """Reuse the E2 row factories with distinct identities for joined reads."""
    endpoint = endpoint_row(endpoint_id=uuid4(), **(endpoint_fields or {}))
    row = model_row(
        name,
        endpoint_id=endpoint.endpoint_id,
        gateway_alias=gateway_alias(endpoint.endpoint_id, name, "Q4_K_M"),
        **(model_fields or {}),
    )
    endpoint.models = [row]
    return row, endpoint


@pytest.mark.parametrize("include_revoked", [False, True])
async def test_list_endpoints_filters_owner_and_revocation_and_orders_by_creation(
    include_revoked,
):
    """List only this user's requested scope, in the recorded creation order."""
    live = endpoint_row(created_at=NOW)
    revoked = endpoint_row(
        endpoint_id=uuid4(),
        created_at=OLD,
        revoked_at=NOW,
        status=EndpointStatus.REVOKED,
    )
    foreign = endpoint_row(endpoint_id=uuid4(), user_id="other-owner", created_at=OLD)
    session = Mock(spec=AsyncSession)

    async def select(statement):
        """Answer the actual single-table predicate using the shared evaluator."""
        assert [item["entity"] for item in statement.column_descriptions] == [
            ModelEndpoint
        ]
        assert len(statement._order_by_clauses) == 1
        assert statement._order_by_clauses[0].compare(
            ModelEndpoint.created_at.__clause_element__()
        )
        return Scalars(
            sorted(
                (row for row in [live, foreign, revoked] if passes(row, statement)),
                key=lambda row: row.created_at,
            )
        )

    session.scalars.side_effect = select
    assert await endpoints.list_endpoints(
        session, user_id=OWNER, include_revoked=include_revoked
    ) == ([revoked, live] if include_revoked else [live])


async def test_aliases_held_reads_only_requested_names_on_unreleased_routes():
    """An old name remains held only when a live job or team seat route names it."""
    session = Mock(spec=AsyncSession)
    team = "sh-12345678-team"
    names = {MODEL, "sh-12345678-alpha", "sh-12345678-released", team}
    routes = [
        (MODEL, "ordinary-judge", None),
        ("ordinary-model", "sh-12345678-alpha", None),
        ("sh-12345678-other", None, None),
        ("sh-12345678-other", "sh-12345678-released", OLD),
    ]
    array = sa.any_(text_array(sorted(names)))
    expected = sa.select(
        JobGatewayRoute.entry_model, JobGatewayRoute.judge_model
    ).where(
        JobGatewayRoute.released_at.is_(None),
        sa.or_(
            JobGatewayRoute.entry_model == array, JobGatewayRoute.judge_model == array
        ),
    )

    async def execute(statement):
        """Match the actual named array and release predicate before projecting rows."""
        assert statement.compare(expected)
        return Result(
            [
                (entry, judge)
                for entry, judge, released in routes
                if released is None and (entry in names or judge in names)
            ]
        )

    async def scalars(statement):
        """Match the seat routes' own array and release predicate the same way."""
        assert statement.compare(
            sa.select(PluginRunGatewayRoute.deployment_alias).where(
                PluginRunGatewayRoute.released_at.is_(None),
                PluginRunGatewayRoute.deployment_alias == array,
            )
        )
        return [team, team]

    session.execute.side_effect = execute
    session.scalars.side_effect = scalars
    held = await endpoints._aliases_held(session, names)
    assert held == {MODEL, "sh-12345678-alpha", team}
    session.execute.assert_awaited_once()
    session.scalars.assert_awaited_once()


async def test_runs_on_a_model_are_read_from_job_and_team_seat_routes():
    """The settings page's count and the load guard both see a team's seats, each table
    read by the job's own id: joined as a plain list, Postgres read them whole."""
    session = Mock(spec=AsyncSession)
    session.scalar = AsyncMock(return_value=2)
    row, endpoint = paired("alpha")
    assert await endpoints._unfinished_runs_on(session, row) == 2
    assert await studio_control._endpoint_in_use(session, endpoint.endpoint_id)
    count, busy = (" ".join(str(c.args[0]).split()) for c in session.scalar.mock_calls)
    for sql in (count, busy):
        assert "JOIN LATERAL" in sql
        assert (
            "FROM plugin_run_gateway_routes "
            "WHERE plugin_run_gateway_routes.run_id = job_submissions.job_id"
        ) in sql
        assert (
            sql.count(
                "FROM job_gateway_routes "
                "WHERE job_gateway_routes.job_id = job_submissions.job_id"
            )
            == 2
        )
    # A team with two agents on the model is one run.
    assert count.startswith("SELECT count(DISTINCT job_submissions.job_id)")


@pytest.mark.parametrize("delete_fails", [False, True])
async def test_rename_with_two_retained_names_restores_old_deployments(delete_fails):
    """If no legacy slot is free, undo the rename and retire the new primary."""
    old_alias, old_legacy = MODEL, "sh-12345678-alpha"
    row = model_row(gateway_alias="sh-12345678-alpha-q8-0", quantization="Q8_0")
    rename = endpoints._Rename(row, old_alias, old_legacy, [old_alias, old_legacy])
    proxy = SimpleNamespace(delete_model=AsyncMock())
    if delete_fails:
        proxy.delete_model.side_effect = LiteLlmProxyError("mock deletion failed")
    await endpoints._track_kept(proxy, rename, [old_alias, old_legacy])
    assert (row.gateway_alias, row.legacy_gateway_alias) == (old_alias, old_legacy)
    proxy.delete_model.assert_awaited_once_with("sh-12345678-alpha-q8-0")


async def test_secret_sweep_retries_only_owned_revoked_rows_with_refs(monkeypatch):
    """Clear successful refs, leave failed refs for retry and count completed rows."""
    store = MemoryStore()
    good_ref, first_ref, fail_ref, other_ref, live_ref = [
        await store.put(f"synthetic-material-{i}") for i in range(5)
    ]
    good = endpoint_row(
        revoked_at=NOW, status=EndpointStatus.REVOKED, upstream_key_secret_ref=good_ref
    )
    partial = endpoint_row(
        endpoint_id=uuid4(),
        revoked_at=NOW,
        status=EndpointStatus.REVOKED,
        access=endpoints.EndpointAccess.RELAY,
        public_url=None,
        connector_secret_ref=first_ref,
        upstream_key_secret_ref=fail_ref,
    )
    empty = endpoint_row(
        endpoint_id=uuid4(), revoked_at=NOW, status=EndpointStatus.REVOKED
    )
    foreign = endpoint_row(
        endpoint_id=uuid4(),
        user_id="other-owner",
        revoked_at=NOW,
        status=EndpointStatus.REVOKED,
        upstream_key_secret_ref=other_ref,
    )
    live = endpoint_row(endpoint_id=uuid4(), upstream_key_secret_ref=live_ref)
    session = Mock(spec=AsyncSession)

    async def select(statement):
        """Apply the requested owner, revoked and pending-ref filters."""
        assert [item["entity"] for item in statement.column_descriptions] == [
            ModelEndpoint
        ]
        assert statement._limit_clause.value == endpoints._SWEEP_BATCH
        return Scalars(
            row
            for row in [good, partial, empty, foreign, live]
            if passes(row, statement)
        )

    session.scalars.side_effect = select
    original = store.delete
    deleted = []

    async def delete(ref):
        """A specific synthetic ref fails deletion while the others are removed."""
        deleted.append(ref)
        if ref == fail_ref:
            raise RuntimeError("mock storage failure")
        await original(ref)

    monkeypatch.setattr(store, "delete", delete)
    assert (
        await endpoints.sweep_pending_secret_deletions(session, store, user_id=OWNER)
        == 1
    )
    assert deleted == [good_ref, first_ref, fail_ref]
    assert good.upstream_key_secret_ref is None
    assert (partial.connector_secret_ref, partial.upstream_key_secret_ref) == (
        None,
        fail_ref,
    )
    assert set(store.held) == {fail_ref, other_ref, live_ref}
    session.flush.assert_awaited_once_with()


async def test_gateway_sweep_rechecks_under_endpoint_lock_before_deleting(
    monkeypatch, clock
):
    """Retry only pending rows, skipping those restored or deleted while waiting."""
    success, good_owner = paired("success", model_fields={"disappeared_at": OLD})
    failed, bad_owner = paired("failed", model_fields={"disappeared_at": OLD})
    restored, restored_owner = paired("restored", model_fields={"disappeared_at": OLD})
    settled, settled_owner = paired("settled", model_fields={"disappeared_at": OLD})
    revoked, revoked_owner = paired(
        "revoked", endpoint_fields={"revoked_at": NOW, "status": EndpointStatus.REVOKED}
    )
    live, live_owner = paired("live")
    foreign, foreign_owner = paired(
        "foreign",
        endpoint_fields={"user_id": "other-owner"},
        model_fields={"disappeared_at": OLD},
    )
    done, done_owner = paired(
        "done", model_fields={"disappeared_at": OLD, "gateway_detached_at": OLD}
    )
    pairs = [
        (success, good_owner),
        (failed, bad_owner),
        (restored, restored_owner),
        (settled, settled_owner),
        (revoked, revoked_owner),
        (live, live_owner),
        (foreign, foreign_owner),
        (done, done_owner),
    ]
    session = Mock(spec=AsyncSession)
    proxy = SimpleNamespace(delete_model=AsyncMock())
    trace = Mock()
    lock = AsyncMock()
    monkeypatch.setattr(endpoints, "_lock", lock)
    for name in ("scalars", "refresh", "flush"):
        trace.attach_mock(getattr(session, name), name)
    trace.attach_mock(lock, "lock")
    trace.attach_mock(proxy.delete_model, "delete")

    async def select(statement):
        """Require the joined pending-row query, then return its matching rows."""
        expected = (
            sa.select(EndpointModel)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .options(sa.orm.selectinload(EndpointModel.endpoint))
            .where(
                ModelEndpoint.user_id == OWNER,
                sa.or_(
                    ModelEndpoint.revoked_at.is_not(None),
                    EndpointModel.disappeared_at.is_not(None),
                ),
                EndpointModel.gateway_detached_at.is_(None),
            )
            .limit(endpoints._SWEEP_BATCH)
        )
        assert statement.compare(expected)
        return Scalars(
            row
            for row, ep in pairs
            if ep.user_id == OWNER
            and (ep.revoked_at is not None or row.disappeared_at is not None)
            and row.gateway_detached_at is None
        )

    async def refresh(row, fields):
        """Reflect two concurrent state changes in the requested locked reread."""
        assert fields == ["disappeared_at", "gateway_detached_at"]
        if row is restored:
            row.disappeared_at = None
        elif row is settled:
            row.gateway_detached_at = NOW

    async def delete(alias):
        """One named deployment remains pending when its deletion fails."""
        if alias == failed.gateway_alias:
            raise LiteLlmProxyError("mock gateway unavailable")

    session.scalars.side_effect = select
    session.refresh.side_effect = refresh
    proxy.delete_model.side_effect = delete
    assert (
        await endpoints.sweep_pending_gateway_detaches(session, proxy, user_id=OWNER)
        == 2
    )
    assert (success.gateway_detached_at, revoked.gateway_detached_at) == (NOW, NOW)
    assert failed.gateway_detached_at is None
    assert restored.disappeared_at is None and restored.gateway_detached_at is None
    assert settled.gateway_detached_at == NOW and done.gateway_detached_at == OLD
    assert foreign.gateway_detached_at is None and live.gateway_detached_at is None
    assert lock.await_args_list == [call(session, ep) for _, ep in pairs[:5]]
    assert proxy.delete_model.await_args_list == [
        call(success.gateway_alias),
        call(failed.gateway_alias),
        call(revoked.gateway_alias),
    ]
    assert [item[0] for item in trace.mock_calls] == [
        "scalars",
        "lock",
        "refresh",
        "delete",
        "lock",
        "refresh",
        "delete",
        "lock",
        "refresh",
        "lock",
        "refresh",
        "lock",
        "refresh",
        "delete",
        "flush",
    ]


async def test_gateway_sweep_without_gateway_does_not_read_or_write_rows():
    """No configured gateway means there is nothing this sweep can delete."""
    session = Mock(spec=AsyncSession)
    assert (
        await endpoints.sweep_pending_gateway_detaches(session, None, user_id=OWNER)
        == 0
    )
    session.scalars.assert_not_awaited()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize("hidden_only", [False, True])
async def test_detach_stale_models_keeps_failed_deletion_hidden(clock, hidden_only):
    """Skip already detached rows and, for a hidden-only edit, the visible model."""
    endpoint = endpoint_row()
    visible = model_row("visible")
    hidden = model_row("hidden", disappeared_at=OLD)
    failed = model_row("failed", disappeared_at=OLD if hidden_only else None)
    done = model_row("done", disappeared_at=OLD, gateway_detached_at=OLD)
    endpoint.models = [visible, hidden, failed, done]
    session = Mock(spec=AsyncSession)
    proxy = SimpleNamespace(delete_model=AsyncMock())

    async def delete(alias):
        """Fail only the specified deployment deletion."""
        if alias == failed.gateway_alias:
            raise LiteLlmProxyError("mock gateway unavailable")

    proxy.delete_model.side_effect = delete
    await endpoints.detach_stale_deployments(
        session, proxy, endpoint, hidden_only=hidden_only
    )
    assert (visible.disappeared_at, visible.gateway_detached_at) == (
        (None, None) if hidden_only else (NOW, NOW)
    )
    assert (hidden.disappeared_at, hidden.gateway_detached_at) == (OLD, NOW)
    assert (failed.disappeared_at, failed.gateway_detached_at) == (
        OLD if hidden_only else NOW,
        None,
    )
    assert (done.disappeared_at, done.gateway_detached_at) == (OLD, OLD)
    assert proxy.delete_model.await_args_list == (
        ([] if hidden_only else [call(visible.gateway_alias)])
        + [call(hidden.gateway_alias), call(failed.gateway_alias)]
    )
    session.flush.assert_awaited_once_with()


async def test_detach_without_gateway_marks_model_pending(clock):
    """An edit hides a model even when no configured gateway can remove it."""
    endpoint = endpoint_row(models=[model_row()])
    session = Mock(spec=AsyncSession)
    await endpoints.detach_stale_deployments(session, None, endpoint)
    assert (
        endpoint.models[0].disappeared_at,
        endpoint.models[0].gateway_detached_at,
    ) == (NOW, None)
    session.flush.assert_awaited_once_with()


@pytest.mark.parametrize("mode", ["wait", "try", "busy"])
async def test_lock_requests_exact_endpoint_key_then_refreshes_row(mode):
    """Check the advisory lock intent and refresh order; no actual PostgreSQL lock."""
    endpoint = endpoint_row()
    session = Mock(spec=AsyncSession)
    trace = Mock()
    for name in ("execute", "scalar", "refresh"):
        trace.attach_mock(getattr(session, name), name)
    wait = mode == "wait"
    expected = sa.text(
        "SELECT pg_advisory_xact_lock(hashtext(:key))"
        if wait
        else "SELECT pg_try_advisory_xact_lock(hashtext(:key))"
    )

    async def lock(statement, params):
        """Only the requested endpoint lock is busy or acquired."""
        assert statement.compare(expected)
        assert params == {"key": f"endpoint:{ENDPOINT_ID}"}
        return Result() if wait else mode != "busy"

    session.execute.side_effect = session.scalar.side_effect = lock
    if mode == "busy":
        with pytest.raises(
            endpoints.ProbeSuperseded, match="another refresh holds the endpoint"
        ):
            await endpoints._lock(session, endpoint, wait=False)
        session.refresh.assert_not_awaited()
    else:
        await endpoints._lock(session, endpoint, wait=wait)
        session.refresh.assert_awaited_once_with(
            endpoint,
            [
                "status",
                "revoked_at",
                "last_seen_at",
                "slot",
                "server_kind",
                "confirmed_server_kind",
                "models",
                "label",
                "public_url",
                "upstream_key_secret_ref",
                "last_probe_at",
                "probed_at",
                "probe_reason",
            ],
        )
    assert [item[0] for item in trace.mock_calls] == (
        ["execute" if wait else "scalar"] + ([] if mode == "busy" else ["refresh"])
    )


@pytest.mark.parametrize("case", ["absent", "busy", "old", "newer"])
async def test_release_claim_uses_exact_identity_and_only_its_own_timestamp(
    monkeypatch, case
):
    """Leave a missing/busy endpoint alone and do not erase a newer claim."""
    endpoint = endpoint_row(probe_requested_at=NOW if case == "newer" else OLD)
    session = Mock(spec=AsyncSession)
    read, lock = AsyncMock(return_value=endpoint), AsyncMock()
    if case == "absent":
        read.side_effect = endpoints.EndpointNotFound(str(ENDPOINT_ID))
    elif case == "busy":
        lock.side_effect = endpoints.ProbeSuperseded("mock busy row")
    monkeypatch.setattr(endpoints, "read_endpoint", read)
    monkeypatch.setattr(endpoints, "_lock", lock)

    async def execute(statement):
        """Apply the conditional update only when this row passes its filter."""
        expected = (
            sa.update(ModelEndpoint)
            .where(
                ModelEndpoint.endpoint_id == ENDPOINT_ID,
                ModelEndpoint.probe_requested_at == OLD,
            )
            .values(probe_requested_at=None)
        )
        assert statement.compare(expected)
        assert statement.get_execution_options()["synchronize_session"] is False
        matched = passes(endpoint, statement)
        if matched:
            endpoint.probe_requested_at = None
        return Result(rowcount=int(matched))

    session.execute.side_effect = execute
    await endpoints._release_claim(
        session_factory(session), ENDPOINT_ID, OLD, user_id=OWNER
    )
    read.assert_awaited_once_with(session, endpoint_id=ENDPOINT_ID, user_id=OWNER)
    if case == "absent":
        lock.assert_not_awaited()
    else:
        lock.assert_awaited_once_with(session, endpoint, wait=False)
    if case in {"absent", "busy"}:
        session.execute.assert_not_awaited()
        session.commit.assert_not_awaited()
    else:
        session.execute.assert_awaited_once()
        session.commit.assert_awaited_once()
    assert endpoint.probe_requested_at == (
        None if case == "old" else NOW if case == "newer" else OLD
    )


async def test_probe_now_dates_prior_observation_before_mocked_probe(
    monkeypatch, clock
):
    """The returned date and probe arguments reflect the captured endpoint route."""
    endpoint = endpoint_row(upstream_key_secret_ref="file:synthetic-ref")
    settings, store, resolver, transport = object(), MemoryStore(), object(), object()
    observed = ProbeResult(ServerKind.VLLM, (), False)

    async def probe(*args):
        """Advance the clock after the synthetic observation starts."""
        clock.now.return_value = NOW + timedelta(seconds=5)
        return TARGET, observed

    seam = AsyncMock(side_effect=probe)
    monkeypatch.setattr(endpoints, "_probe_at", seam)
    assert await endpoints.probe_now(
        endpoint, settings, store, resolver, transport
    ) == (NOW, TARGET, observed)
    seam.assert_awaited_once_with(
        URL, endpoint.access, "file:synthetic-ref", store, resolver, transport
    )


async def test_resolver_returns_unique_mocked_stream_addresses(monkeypatch):
    """Deduplicate benign local fixture results in order, without real DNS."""
    addresses = ["192.0.2.10", "192.0.2.10", "192.0.2.11"]
    loop = SimpleNamespace(
        getaddrinfo=AsyncMock(
            return_value=[
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    (address, 0),
                )
                for address in addresses
            ]
        )
    )
    monkeypatch.setattr(
        endpoints, "asyncio", SimpleNamespace(get_running_loop=lambda: loop)
    )
    assert await endpoints.Resolver().resolve("models.example.invalid") == (
        "192.0.2.10",
        "192.0.2.11",
    )
    loop.getaddrinfo.assert_awaited_once_with(
        "models.example.invalid",
        None,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )


async def test_register_models_classifies_mock_gateway_outcomes():
    """Keep accepted registrations distinct from refused and timed-out rows."""
    endpoint = endpoint_row()
    good = model_row("good", legacy_gateway_alias="sh-12345678-good")
    refused = model_row("refused")
    uncertain = model_row("uncertain")
    good.sampling = {"temperature": 0.3}
    proxy = SimpleNamespace(add_model=AsyncMock())

    async def register(registration):
        """Respond by the actual registration name, never a canned sequence."""
        if registration.alias == refused.gateway_alias:
            raise LiteLlmProxyError("mock refusal")
        if registration.alias == uncertain.gateway_alias:
            raise TimeoutError("mock timeout")

    proxy.add_model.side_effect = register
    assert await endpoints._register_models(
        proxy, endpoint, TARGET, None, [good, refused, uncertain]
    ) == ([refused], [uncertain])
    sent = [item.args[0] for item in proxy.add_model.await_args_list]
    assert [item.alias for item in sent] == [
        good.gateway_alias,
        good.legacy_gateway_alias,
        refused.gateway_alias,
        uncertain.gateway_alias,
    ]
    assert [item.upstream_model for item in sent] == [
        "openai/good",
        "openai/good",
        "openai/refused",
        "openai/uncertain",
    ]
    assert [item.sampling for item in sent] == [
        {"temperature": 0.3},
        {"temperature": 0.3},
        {},
        {},
    ]
    for item in sent:
        assert (item.api_base, item.api_key, item.user_id, item.endpoint_id) == (
            f"{URL}/v1",
            None,
            OWNER,
            ENDPOINT_ID,
        )


async def test_register_models_propagates_unexpected_mock_gateway_error():
    """An unexpected registration exception must not become a success."""
    proxy = SimpleNamespace(
        add_model=AsyncMock(side_effect=RuntimeError("mock unexpected error"))
    )
    with pytest.raises(RuntimeError, match="mock unexpected error"):
        await endpoints._register_models(
            proxy, endpoint_row(), TARGET, None, [model_row()]
        )
    proxy.add_model.assert_awaited_once()


async def test_declare_refuses_unrecognized_build_without_writes(monkeypatch):
    """An unrecognized build leaves the row and certificate unchanged."""
    row = model_row(judge_certified_at=OLD)
    endpoint = endpoint_row(models=[row])
    session = Mock(spec=AsyncSession)
    lock = AsyncMock()
    monkeypatch.setattr(endpoints, "_lock", lock)
    with pytest.raises(
        endpoints.EndpointRefused, match="not a recognized GGUF quantization"
    ):
        await endpoints.declare_model_quantization(
            session, endpoint, gateway_alias=row.gateway_alias, value="unknown-build"
        )
    assert row.declared_quantization is None and row.judge_certified_at == OLD
    lock.assert_awaited_once_with(session, endpoint)
    session.flush.assert_not_awaited()


async def test_register_sampling_refuses_unavailable_target(monkeypatch):
    """A synthetic unavailable target cannot be sent to gateway registration."""
    proxy, store, settings, resolver = object(), MemoryStore(), object(), object()
    endpoint = endpoint_row()
    row = model_row()
    target = AsyncMock(return_value=Reason.PROVIDER_UNAVAILABLE)
    register = AsyncMock()
    monkeypatch.setattr(endpoints, "_probe_target", target)
    monkeypatch.setattr(endpoints, "_register_models", register)
    with pytest.raises(
        endpoints.EndpointRefused, match="cannot be reached to register sampling"
    ):
        await endpoints._register_sampling(
            proxy, store, settings, endpoint, row, resolver
        )
    target.assert_awaited_once_with(endpoint, store, settings, resolver)
    register.assert_not_awaited()


async def test_empty_alias_request_never_reads_catalog():
    """An empty request does not take sampling locks or read rows."""
    session = Mock(spec=AsyncSession)
    assert await endpoints.owned_alias_facts(session, user_id=OWNER, aliases=[]) == {}
    session.scalars.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("require_live", [True, False])
async def test_owned_alias_facts_scopes_joined_rows_and_locks_snapshot(
    monkeypatch, clock, require_live
):
    """Match both requested alias names and owner, with freshness and lock intent."""
    live, live_ep = paired(
        "live",
        endpoint_fields={"last_probe_at": NOW - timedelta(minutes=5)},
        model_fields={
            "judge_certified_at": OLD,
            "loaded": True,
            "parallel_slots": 2,
            "context_length": 4096,
            "supports_reasoning": True,
            "reasoning_efforts": ["low", "high"],
            "default_reasoning_effort": "low",
        },
    )
    live.legacy_gateway_alias = f"sh-{live_ep.endpoint_id.hex[:8]}-live"
    live.load_settings = {"cache_type_kv": "q8_0"}
    stale, stale_ep = paired("stale")
    disconnected, down_ep = paired(
        "down", endpoint_fields={"status": EndpointStatus.DISCONNECTED}
    )
    hidden, hidden_ep = paired("hidden", model_fields={"disappeared_at": OLD})
    revoked, revoked_ep = paired(
        "revoked", endpoint_fields={"status": EndpointStatus.REVOKED, "revoked_at": NOW}
    )
    foreign, foreign_ep = paired(
        "live",
        endpoint_fields={"user_id": "other-owner", "last_probe_at": NOW},
        model_fields={"reasoning_efforts": ["medium"]},
    )
    unasked, unasked_ep = paired("unasked")
    pairs = [
        (live, live_ep),
        (stale, stale_ep),
        (disconnected, down_ep),
        (hidden, hidden_ep),
        (revoked, revoked_ep),
        (foreign, foreign_ep),
        (unasked, unasked_ep),
    ]
    names = {row.gateway_alias for row, _ in pairs[:-1]} | {live.legacy_gateway_alias}
    wanted = sorted(names)
    named = sa.or_(
        EndpointModel.gateway_alias.in_(wanted),
        EndpointModel.legacy_gateway_alias.in_(wanted),
    )
    session = Mock(spec=AsyncSession)
    trace = Mock()
    trace.attach_mock(session.execute, "execute")
    trace.attach_mock(session.scalars, "scalars")
    hold = AsyncMock()
    trace.attach_mock(hold, "hold")
    monkeypatch.setattr(endpoints, "_hold_sampling", hold)

    def named_owned(row, ep):
        """Match the independently selected owner's named rows."""
        return ep.user_id == OWNER and (
            row.gateway_alias in names or row.legacy_gateway_alias in names
        )

    async def select_ids(statement):
        """The sampling lock follows the same requested aliases and owner."""
        expected = (
            sa.select(EndpointModel.endpoint_id)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(named, ModelEndpoint.user_id == OWNER)
        )
        assert statement.compare(expected)
        return Scalars(ep.endpoint_id for row, ep in pairs if named_owned(row, ep))

    async def execute(statement):
        """Validate the joined predicates and return only the selected rows."""
        expected = (
            sa.select(EndpointModel, ModelEndpoint)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(
                named,
                EndpointModel.disappeared_at.is_(None),
                ModelEndpoint.user_id == OWNER,
                ModelEndpoint.revoked_at.is_(None),
            )
        )
        if require_live:
            expected = expected.where(ModelEndpoint.status == EndpointStatus.CONNECTED)
        assert statement.compare(expected)
        assert statement.get_execution_options()["populate_existing"] is True
        return Result(
            (row, ep)
            for row, ep in pairs
            if named_owned(row, ep)
            and row.disappeared_at is None
            and ep.revoked_at is None
            and (not require_live or ep.status == EndpointStatus.CONNECTED)
        )

    session.scalars.side_effect = select_ids
    session.execute.side_effect = execute
    facts = await endpoints.owned_alias_facts(
        session,
        user_id=OWNER,
        aliases=names,
        require_live=require_live,
        hold_sampling=True,
    )
    expected_names = {live.gateway_alias, live.legacy_gateway_alias}
    if not require_live:
        expected_names |= {stale.gateway_alias, disconnected.gateway_alias}
    assert set(facts) == expected_names
    for name in (live.gateway_alias, live.legacy_gateway_alias):
        item = facts[name]
        assert item.catalog_model is not None
        assert item.catalog_model.provider_model_id == name
        assert item.catalog_model.efforts == ("low", "high")
        assert (item.alias, item.model_id, item.endpoint_id, item.endpoint_label) == (
            name,
            "live",
            live_ep.endpoint_id,
            live_ep.label,
        )
        assert (
            item.quantization,
            item.judge_certified,
            item.requires_quantization,
        ) == ("Q4_K_M", True, False)
        assert (
            item.context_length,
            item.default_reasoning_effort,
            item.supports_reasoning,
        ) == (4096, "low", True)
        assert item.has_lanes and item.worker_loadable
        assert item.load_settings == {"cache_type_kv": "q8_0"}
    hold.assert_awaited_once_with(
        session,
        [ep.endpoint_id for row, ep in pairs if named_owned(row, ep)],
        shared=True,
    )
    assert [item[0] for item in trace.mock_calls] == ["scalars", "hold", "execute"]


@pytest.mark.parametrize("over", [False, True])
def test_alias_facts_omits_unavailable_copied_settings(monkeypatch, over):
    """The route's copied fact projection respects the synthetic budget verdict."""
    row = model_row(reasoning_efforts=["low"], default_reasoning_effort="low")
    row.load_settings = {"cache_type_kv": "q8_0"}
    verdict = Mock(return_value=over)
    monkeypatch.setattr(endpoints, "over_copied_budget", verdict)
    result = endpoints._alias_facts(row.gateway_alias, row, endpoint_row())
    verdict.assert_called_once_with(
        row.load_settings, row.reasoning_style, ["low"], "low"
    )
    assert result.copied_over_budget is over
    assert (result.load_settings, result.default_reasoning_effort) == (
        ({}, None) if over else ({"cache_type_kv": "q8_0"}, "low")
    )


@pytest.mark.parametrize("judge_only", [False, True])
async def test_catalog_excludes_unavailable_rows_and_uses_oldest_contributing_probe(
    clock, judge_only
):
    """Only live reproducible listed models contribute to the catalog and date."""
    certified, current = paired(
        "certified",
        endpoint_fields={"last_probe_at": NOW - timedelta(minutes=5)},
        model_fields={
            "judge_certified_at": OLD,
            "context_length": 4096,
            "supports_tools": True,
            "supports_vision": False,
            "supports_reasoning": True,
            "reasoning_efforts": ["low", "high"],
            "default_reasoning_effort": "high",
        },
    )
    uncertified, older = paired(
        "uncertified", endpoint_fields={"last_probe_at": NOW - timedelta(minutes=10)}
    )
    hidden, hidden_ep = paired(
        "hidden",
        endpoint_fields={"last_probe_at": NOW - timedelta(minutes=20)},
        model_fields={"disappeared_at": OLD},
    )
    unknown, unknown_ep = paired(
        "unknown",
        endpoint_fields={"last_probe_at": NOW - timedelta(minutes=25)},
        model_fields={"quantization": None},
    )
    stale, stale_ep = paired("stale")
    session = Mock(spec=AsyncSession)
    result = await endpoints.endpoint_catalog(
        session,
        user_id=OWNER,
        judge_only=judge_only,
        endpoints=[stale_ep, hidden_ep, current, older, unknown_ep],
    )
    assert [item.provider_model_id for item in result.models] == sorted(
        [certified.gateway_alias] + ([] if judge_only else [uncertified.gateway_alias])
    )
    item = next(
        item
        for item in result.models
        if item.provider_model_id == certified.gateway_alias
    )
    assert item.harbor_model_name == f"openai/{certified.gateway_alias}"
    assert item.provider == "self_hosted"
    assert (
        item.display_name,
        item.context_length,
        item.efforts,
        item.default_effort,
    ) == ("Certified · Q4_K_M · Test server", 4096, ("low", "high"), "high")
    assert item.supported_parameters == ("tools", "reasoning")
    expected_date = current.last_probe_at if judge_only else older.last_probe_at
    assert (result.observed_at, result.fresh_until, result.stale_until) == (
        expected_date,
        expected_date + endpoints.CATALOG_FRESH,
        expected_date + endpoints.CATALOG_STALE,
    )
    assert result.freshness is CatalogFreshness.FRESH
    assert result.provider_total == len(result.models)
    session.scalars.assert_not_awaited()
