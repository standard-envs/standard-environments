"""Lease semantics and the identity seam.

Both are contracts other components are written against before their durable
implementations exist, so the behaviour has to be pinned now: a worker written
against these tests must keep working when Cloud Tasks and a real auth provider
replace the local adapters.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.memory_queue import InMemoryQueue, StaleLease
from ge_core.config import IdentitySettings
from ge_core.ports.identity import Capability, IdentityProvider, Role
from ge_core.ports.queue import JobQueue, QueuedJob, QueuedJobState


def _job(kind: str = "run_trial", **overrides) -> QueuedJob:
    return QueuedJob(job_id=uuid4(), kind=kind, **overrides)


# -- queue ---------------------------------------------------------------


def test_queue_satisfies_the_port() -> None:
    assert isinstance(InMemoryQueue(), JobQueue)


async def test_enqueue_then_dequeue_in_order() -> None:
    queue = InMemoryQueue()
    first, second = _job(), _job()
    await queue.enqueue(first)
    await queue.enqueue(second)

    assert (await queue.dequeue()).job_id == first.job_id
    assert (await queue.dequeue()).job_id == second.job_id
    assert await queue.dequeue() is None


async def test_dequeue_leases_rather_than_removes() -> None:
    """The distinction the whole protocol exists for."""
    queue = InMemoryQueue()
    await queue.enqueue(_job())

    leased = await queue.dequeue()

    assert leased.state is QueuedJobState.LEASED
    assert leased.lease_token is not None
    assert (await queue.get(leased.job_id)).state is QueuedJobState.LEASED


async def test_kinds_filter_what_a_worker_claims() -> None:
    queue = InMemoryQueue()
    await queue.enqueue(_job("ingest_trial"))
    await queue.enqueue(_job("run_trial"))

    claimed = await queue.dequeue(kinds=["run_trial"])

    assert claimed.kind == "run_trial"


async def test_an_expired_lease_returns_the_job() -> None:
    """A worker that dies mid-job must not take the job with it."""
    queue = InMemoryQueue(lease_seconds=0)
    await queue.enqueue(_job())

    abandoned = await queue.dequeue()
    assert abandoned is not None

    recovered = await queue.dequeue()
    assert recovered is not None
    assert recovered.job_id == abandoned.job_id
    assert recovered.attempts == 2  # the crash counts against it


async def test_ack_with_a_stale_lease_is_rejected() -> None:
    """Otherwise a slow worker marks complete what someone else is running."""
    queue = InMemoryQueue(lease_seconds=0)
    await queue.enqueue(_job())
    stale = await queue.dequeue()
    await queue.dequeue()  # reclaimed and re-leased to someone else

    with pytest.raises(StaleLease):
        await queue.ack(stale)


async def test_nack_returns_the_job_until_attempts_run_out() -> None:
    queue = InMemoryQueue()
    await queue.enqueue(_job(max_attempts=2))

    first = await queue.dequeue()
    await queue.nack(first, error="boom")
    assert (await queue.get(first.job_id)).state is QueuedJobState.PENDING

    second = await queue.dequeue()
    await queue.nack(second, error="boom again")

    final = await queue.get(first.job_id)
    assert final.state is QueuedJobState.FAILED
    assert final.last_error == "boom again"


async def test_a_delayed_retry_is_not_immediately_visible() -> None:
    queue = InMemoryQueue()
    await queue.enqueue(_job())
    leased = await queue.dequeue()

    await queue.nack(leased, retry_in_seconds=60)

    assert await queue.dequeue() is None
    assert await queue.pending_count() == 1


async def test_ack_completes_the_job() -> None:
    queue = InMemoryQueue()
    await queue.enqueue(_job())
    leased = await queue.dequeue()

    await queue.ack(leased)

    assert (await queue.get(leased.job_id)).state is QueuedJobState.DONE
    assert await queue.pending_count() == 0


# -- identity ------------------------------------------------------------


def test_identity_satisfies_the_port() -> None:
    assert isinstance(DevHeaderIdentity(), IdentityProvider)


async def test_the_dev_header_selects_a_principal() -> None:
    identity = DevHeaderIdentity()

    principal = await identity.authenticate({"X-Dev-User": "dev-lab"})

    assert principal is not None
    assert principal.role is Role.LAB


async def test_the_header_name_is_configurable() -> None:
    """Route code must never know which header carries identity."""
    identity = DevHeaderIdentity(IdentitySettings(dev_header="X-Whoever"))

    assert await identity.authenticate({"X-Whoever": "dev-admin"}) is not None
    assert (await identity.authenticate({"X-Dev-User": "dev-admin"})).user_id == (
        "dev-contributor"  # falls through to the default, header not recognised
    )


async def test_a_missing_header_falls_back_to_the_default_principal() -> None:
    identity = DevHeaderIdentity()

    principal = await identity.authenticate({})

    assert principal is not None
    assert principal.user_id == "dev-contributor"


async def test_the_default_can_be_switched_off() -> None:
    identity = DevHeaderIdentity(IdentitySettings(dev_default_user_id=None))

    assert await identity.authenticate({}) is None


async def test_an_api_key_authenticates_the_cli_path() -> None:
    identity = DevHeaderIdentity()

    principal = await identity.authenticate({"Authorization": "Bearer ge-sk-dev-admin"})

    assert principal is not None
    assert principal.role is Role.ADMIN


async def test_a_wrong_api_key_fails_rather_than_falling_back() -> None:
    """A presented credential that is wrong is a failure, not an absence."""
    identity = DevHeaderIdentity()

    assert await identity.authenticate({"Authorization": "Bearer nope"}) is None


async def test_principal_for_works_without_a_request() -> None:
    """A queued job resuming after a restart has no headers to read."""
    identity = DevHeaderIdentity()

    assert (await identity.principal_for("dev-reviewer")) is not None
    assert (await identity.principal_for("nobody")) is None


async def test_capabilities_are_separate_from_roles() -> None:
    identity = DevHeaderIdentity()

    contributor = await identity.principal_for("dev-contributor")
    reviewer = await identity.principal_for("dev-reviewer")
    admin = await identity.principal_for("dev-admin")

    assert contributor.role is reviewer.role is Role.CONTRIBUTOR
    assert not contributor.has(Capability.CAN_REVIEW)
    assert reviewer.has(Capability.CAN_REVIEW)
    # Admin holds everything implicitly -- it is us, and enumerating our own
    # grants is bookkeeping with no reader.
    assert admin.has(Capability.CAN_REVIEW)


async def test_a_dev_has_admin_reach_but_is_not_the_owner() -> None:
    identity = DevHeaderIdentity()

    dev = await identity.principal_for("dev-dev")
    admin = await identity.principal_for("dev-admin")

    assert dev.role is Role.DEV
    assert dev.is_admin and not dev.is_owner
    assert dev.has(Capability.CAN_REVIEW)
    assert admin.is_admin and admin.is_owner
