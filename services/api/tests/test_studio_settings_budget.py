"""Retained Studio requests are bounded across hidden rows and revoked endpoints."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
    User,
)
from ge_api.services import endpoints
from ge_api.services import studio_control as control
from ge_api.services.endpoints import EndpointRefused
from ge_core.adapters.studio_control import StudioLoadOptions
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind

REQUEST = {
    "context_length": 128000,
    "lanes": 1,
    "gguf_variant": "Q4_K_M",
    "cache_type_kv": None,
    "speculative_type": None,
    "gpu_memory_mode": None,
    "llama_extra_args": [],
}


class DispatchReached(Exception):
    """Stop an accepted save after flush but before any background network task."""


def endpoint(owner):
    """A Studio endpoint with no external credentials or gateway deployments."""
    return ModelEndpoint(
        endpoint_id=uuid4(),
        user_id=owner,
        label="Studio",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://models.example.com",
        server_kind=ServerKind.UNSLOTH_STUDIO,
        status=EndpointStatus.CONNECTED,
        models=[],
    )


def model(server, name, saved=False, hidden=False):
    """Keep hidden settings-bearing rows in the same retained model relationship."""
    row = EndpointModel(
        endpoint_id=server.endpoint_id,
        model_id=name,
        display_name=name,
        gateway_alias=f"sh-{server.endpoint_id.hex[:8]}-{name}",
        seen_at=datetime.now(UTC),
        disappeared_at=datetime.now(UTC) if hidden else None,
        gateway_detached_at=datetime.now(UTC),
        requested_load_options=REQUEST if saved else None,
        context_length=4096,
        quantization="Q4_K_M",
        model_format="gguf",
    )
    server.models.append(row)
    return row


@pytest.fixture
def limits(monkeypatch):
    """Small registry-derived limits exercise both endpoint and owner boundaries."""
    monkeypatch.setattr(control, "MAX_MODELS", 2)
    monkeypatch.setattr(control, "MAX_LIVE_ENDPOINTS", 2)
    dispatch = MagicMock(side_effect=DispatchReached)
    monkeypatch.setattr(control, "_load_transport", dispatch)
    return dispatch


async def save(session, api_app, server, row):
    """Enter the real admission lock and mutation path, stopping before dispatch."""
    return await control.begin_load(
        session,
        MagicMock(),
        api_app.state.services.settings,
        None,
        None,
        None,
        server,
        row.gateway_alias,
        StudioLoadOptions(128000, 1, "Q4_K_M"),
        jobs={},
        sessionmaker=MagicMock(),
    )


async def test_new_request_refused_before_mutation_but_existing_can_update(
    session, users, api_app, limits
):
    """Hidden rows consume quota; replacing existing intent never needs another slot."""
    server = endpoint(users["contributor"])
    existing = model(server, "one", saved=True, hidden=True)
    existing.requested_load_options = {**REQUEST, "context_length": 4096}
    model(server, "two", saved=True, hidden=True)
    fresh = model(server, "fresh")
    session.add(server)
    await session.flush()
    with pytest.raises(EndpointRefused, match="saved Studio settings limit"):
        await save(session, api_app, server, fresh)
    limits.assert_not_called()
    assert fresh.requested_load_options is None
    assert existing.requested_load_options["context_length"] == 4096
    assert server.studio_load_expires_at is None
    existing.disappeared_at = None
    await session.flush()
    with pytest.raises(DispatchReached):
        await save(session, api_app, server, existing)
    assert existing.requested_load_options == REQUEST
    assert server.studio_load_expires_at is not None


async def test_owner_budget_spans_endpoints_but_not_other_owners(
    session, users, api_app, limits
):
    """Aggregate quota counts all owned rows, without charging other owners."""
    for index in range(2):
        full = endpoint(users["contributor"])
        if index == 0:
            full.revoked_at = datetime.now(UTC)
            full.status = EndpointStatus.REVOKED
        model(full, f"a{index}", saved=True, hidden=True)
        model(full, f"b{index}", saved=True, hidden=True)
        session.add(full)
    blocked = endpoint(users["contributor"])
    row = model(blocked, "fresh")
    other = endpoint(users["admin"])
    allowed = model(other, "other")
    session.add_all([blocked, other])
    await session.flush()
    with pytest.raises(EndpointRefused, match="saved Studio settings limit"):
        await save(session, api_app, blocked, row)
    limits.assert_not_called()
    assert row.requested_load_options is None
    with pytest.raises(DispatchReached):
        await save(session, api_app, other, allowed)


async def test_rollback_restores_request_and_reservation(
    session, users, api_app, limits
):
    """A rolled-back accepted save retains neither its request nor its lease."""
    server = endpoint(users["contributor"])
    row = model(server, "fresh")
    session.add(server)
    await session.flush()
    key = server.endpoint_id
    transaction = await session.begin_nested()
    with pytest.raises(DispatchReached):
        await save(session, api_app, server, row)
    await transaction.rollback()
    request, lease = (
        await session.execute(
            sa.select(
                EndpointModel.requested_load_options,
                ModelEndpoint.studio_load_expires_at,
            )
            .join(ModelEndpoint)
            .where(EndpointModel.endpoint_id == key)
        )
    ).one()
    assert request is None and lease is None


async def test_revoke_releases_only_requested_settings_and_not_observed_history(
    session, users, limits, monkeypatch
):
    """Explicit revoke releases quota without rewriting observed or frozen facts."""
    monkeypatch.setattr(control, "MAX_LIVE_ENDPOINTS", 1)
    server = endpoint(users["contributor"])
    rows = [
        model(server, "one", saved=True),
        model(server, "hidden", saved=True, hidden=True),
    ]
    session.add(server)
    await session.flush()
    route = JobGatewayRoute(
        job=JobSubmission(submitted_by=users["contributor"], harbor_job_config={}),
        gateway_id="test",
        key_alias=str(uuid4()),
        model=rows[0].gateway_alias,
        secret_ref=f"test/{uuid4()}",
        model_context_length=128000,
        model_parallel_slots=1,
        model_quantization="Q4_K_M",
        model_load_cache_type_kv="q8_0",
    )
    session.add(route)
    await session.flush()
    frozen = {
        column.name: getattr(route, column.name) for column in route.__table__.columns
    }
    before = sorted(
        (row.model_id, row.gateway_alias, row.context_length, row.disappeared_at)
        for row in rows
    )
    await endpoints.revoke_endpoint(session, MagicMock(), None, server)
    assert server.revoked_at is not None
    assert all(row.requested_load_options is None for row in server.models)
    await session.refresh(route)
    assert {
        column.name: getattr(route, column.name) for column in route.__table__.columns
    } == frozen
    assert (
        sorted(
            (row.model_id, row.gateway_alias, row.context_length, row.disappeared_at)
            for row in server.models
        )
        == before
    )
    replacement = endpoint(users["contributor"])
    fresh = model(replacement, "replacement")
    session.add(replacement)
    await session.flush()
    await control._guard_settings_budget(session, replacement, fresh)


async def test_refused_revoke_keeps_preferences_even_when_partial_work_is_committed(
    session, users, monkeypatch
):
    """Committed partial detach progress cannot clear intent on failed revoke."""
    server = endpoint(users["contributor"])
    row = model(server, "one", saved=True)
    row.gateway_detached_at = None
    session.add(server)
    await session.flush()

    async def refuse(*args):
        """Model the configured-gateway refusal the router commits for retry."""
        raise EndpointRefused("gateway unavailable")

    monkeypatch.setattr(endpoints, "_detach", refuse)
    with pytest.raises(EndpointRefused):
        await endpoints.revoke_endpoint(session, MagicMock(), None, server)
    await session.commit()
    assert row.requested_load_options == REQUEST
    assert server.revoked_at is None


async def test_owner_quota_serializes_concurrent_saves_across_endpoints(
    isolated_engine, api_app, limits, monkeypatch
):
    """The admission lock makes a second endpoint see the first committed request."""
    from ge_core.ports.identity import Role

    monkeypatch.setattr(control, "MAX_LIVE_ENDPOINTS", 1)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="quota-owner", role=Role.ADMIN))
        await seed.flush()
        retained = endpoint("quota-owner")
        model(retained, "retired", saved=True, hidden=True)
        first = endpoint("quota-owner")
        model(first, "first")
        second = endpoint("quota-owner")
        model(second, "second")
        seed.add_all([retained, first, second])
        await seed.commit()
        first_id, second_id = first.endpoint_id, second.endpoint_id
    entered = asyncio.Event()

    async def competing_save():
        """Attempt the final owner slot from another transaction and endpoint."""
        async with factory() as competing:
            server = await competing.scalar(
                sa.select(ModelEndpoint)
                .options(selectinload(ModelEndpoint.models))
                .where(ModelEndpoint.endpoint_id == second_id)
            )
            entered.set()
            with pytest.raises(EndpointRefused, match="saved Studio settings limit"):
                await save(competing, api_app, server, server.models[0])
            assert server.models[0].requested_load_options is None
            assert server.studio_load_expires_at is None

    async with factory() as winning:
        server = await winning.scalar(
            sa.select(ModelEndpoint)
            .options(selectinload(ModelEndpoint.models))
            .where(ModelEndpoint.endpoint_id == first_id)
        )
        with pytest.raises(DispatchReached):
            await save(winning, api_app, server, server.models[0])
        contender = asyncio.create_task(competing_save())
        try:
            await entered.wait()
            done, _ = await asyncio.wait({contender}, timeout=0.05)
            assert not done
            await winning.commit()
            await asyncio.wait_for(contender, timeout=5)
        finally:
            if not contender.done():
                contender.cancel()
                await asyncio.gather(contender, return_exceptions=True)
    assert limits.call_count == 1
