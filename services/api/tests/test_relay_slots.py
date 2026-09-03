"""Relay port allocation: one live endpoint per port, no two share (ticket 144)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ge_api.db.tables import EndpointModel, ModelEndpoint, RelaySlot
from ge_api.services.relay_slots import (
    RELAY_LIVE,
    RelayExhausted,
    allocate_slot,
    ensure_slots,
    release_slot,
)
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    PortRange,
    gateway_alias,
)

pytestmark = pytest.mark.anyio

RANGE = PortRange(20000, 20003)


def _endpoint(user_id: str) -> ModelEndpoint:
    return ModelEndpoint(
        user_id=user_id,
        label="LM Studio on the desk",
        access=EndpointAccess.RELAY,
        connector_secret_ref=f"file:{uuid4().hex}",
        status=EndpointStatus.PENDING,
    )


async def test_ensure_slots_is_idempotent_over_the_range(session: AsyncSession) -> None:
    assert await ensure_slots(session, RANGE) == 4
    assert await ensure_slots(session, RANGE) == 0
    ports = (
        await session.scalars(sa.select(RelaySlot.port).order_by(RelaySlot.port))
    ).all()
    # Other suites share this database, so assert the rows this range owns.
    assert [p for p in ports if 20000 <= p <= 20003] == [20000, 20001, 20002, 20003]
    assert not [p for p in ports if 20004 <= p <= 20010]


async def test_allocation_hands_out_the_lowest_free_port_then_releases(
    session: AsyncSession, users: dict[str, str]
) -> None:
    first, second = _endpoint(users["contributor"]), _endpoint(users["contributor"])
    session.add_all([first, second])
    await session.flush()

    assert (
        await allocate_slot(session, endpoint_id=first.endpoint_id, port_range=RANGE)
        == 20000
    )
    assert (
        await allocate_slot(session, endpoint_id=second.endpoint_id, port_range=RANGE)
        == 20001
    )

    assert await release_slot(session, endpoint_id=first.endpoint_id) == 20000
    assert await release_slot(session, endpoint_id=first.endpoint_id) is None
    # A just-released port cools down for RELAY_LIVE (its tunnel may still be
    # up); never-used ports go first, then the least recently released.
    third, fourth, fifth = (_endpoint(users["contributor"]) for _ in range(3))
    session.add_all([third, fourth, fifth])
    await session.flush()
    assert (
        await allocate_slot(session, endpoint_id=third.endpoint_id, port_range=RANGE)
        == 20002
    )
    assert (
        await allocate_slot(session, endpoint_id=fourth.endpoint_id, port_range=RANGE)
        == 20003
    )
    with pytest.raises(RelayExhausted, match="cooling down"):
        await allocate_slot(session, endpoint_id=fifth.endpoint_id, port_range=RANGE)
    await session.execute(
        sa.update(RelaySlot)
        .where(RelaySlot.port == 20000)
        .values(released_at=datetime.now(UTC) - RELAY_LIVE - timedelta(seconds=1))
    )
    assert (
        await allocate_slot(session, endpoint_id=fifth.endpoint_id, port_range=RANGE)
        == 20000
    )

    slot = await session.get(RelaySlot, 20001)
    assert slot is not None and slot.endpoint_id == second.endpoint_id
    await session.refresh(second, ["slot"])
    assert second.slot is not None and second.slot.port == 20001


async def test_exhaustion_is_refused_by_name(
    session: AsyncSession, users: dict[str, str]
) -> None:
    for _ in RANGE.ports():
        endpoint = _endpoint(users["contributor"])
        session.add(endpoint)
        await session.flush()
        await allocate_slot(session, endpoint_id=endpoint.endpoint_id, port_range=RANGE)
    extra = _endpoint(users["contributor"])
    session.add(extra)
    await session.flush()
    with pytest.raises(RelayExhausted):
        await allocate_slot(session, endpoint_id=extra.endpoint_id, port_range=RANGE)


async def test_endpoint_row_shape_is_enforced_by_the_database(
    session: AsyncSession, users: dict[str, str]
) -> None:
    broken = ModelEndpoint(
        user_id=users["contributor"],
        label="paste",
        access=EndpointAccess.PUBLIC_URL,
        public_url="http://insecure.example",
        status=EndpointStatus.PENDING,
    )
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(broken)
            await session.flush()

    endpoint = _endpoint(users["contributor"])
    session.add(endpoint)
    await session.flush()
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                EndpointModel(
                    endpoint_id=endpoint.endpoint_id,
                    model_id="qwen/qwen3.8-27b",
                    display_name="Qwen 3.8 27B",
                    gateway_alias="qwen/qwen3.8-27b",
                    seen_at=sa.func.now(),
                )
            )
            await session.flush()

    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id="qwen/qwen3.8-27b",
            display_name="Qwen 3.8 27B",
            gateway_alias=gateway_alias(endpoint.endpoint_id, "qwen/qwen3.8-27b"),
            seen_at=sa.func.now(),
        )
    )
    await session.flush()


async def test_concurrent_allocations_never_share_a_port(
    isolated_engine: AsyncEngine,
) -> None:
    """Twelve registrations racing over separate connections get twelve ports."""
    wide = PortRange(21000, 21011)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        from ge_api.db.tables import User
        from ge_core.ports.identity import Role

        setup.add(User(user_id="racer", role=Role.CONTRIBUTOR, display_name="Racer"))
        await setup.flush()
        endpoints = [_endpoint("racer") for _ in wide.ports()]
        setup.add_all(endpoints)
        await setup.commit()
        ids = [endpoint.endpoint_id for endpoint in endpoints]

    async def race(endpoint_id):
        async with factory() as session, session.begin():
            return await allocate_slot(
                session, endpoint_id=endpoint_id, port_range=wide
            )

    ports = await asyncio.gather(*(race(endpoint_id) for endpoint_id in ids))
    assert sorted(ports) == list(wide.ports())


async def test_deleting_a_relay_owner_frees_the_port(
    isolated_engine: AsyncEngine,
) -> None:
    """The slot row goes with the endpoint; the port is re-rowed free."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        from ge_api.db.tables import User
        from ge_core.ports.identity import Role

        setup.add(User(user_id="leaver", role=Role.CONTRIBUTOR, display_name="L"))
        await setup.flush()
        endpoint = _endpoint("leaver")
        setup.add(endpoint)
        await setup.flush()
        port = await allocate_slot(
            setup, endpoint_id=endpoint.endpoint_id, port_range=RANGE
        )
        await setup.commit()
    async with factory() as session:
        await session.execute(sa.delete(User).where(User.user_id == "leaver"))
        await session.commit()
    async with factory() as session:
        assert await session.get(ModelEndpoint, endpoint.endpoint_id) is None
        assert await session.get(RelaySlot, port) is None
        assert await ensure_slots(session, RANGE) == 1
        slot = await session.get(RelaySlot, port)
        assert (
            slot is not None and slot.endpoint_id is None and slot.assigned_at is None
        )
