"""`user_cli_models`: one owned row per user per CLI, holding each listed version's
models per sign-in and the listings still requested (plan U4, KTD1/KTD2)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import User, UserCliModels
from ge_api.services.user_cli_models import (
    claim_listings,
    drop_credential_listings,
    next_listing_delay,
    read_listing,
    record_listing,
    request_listing,
)
from ge_core.models.user import Role

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"]
#: The first two rows of `codex-debug-models-0.159.2.json` as the sweep stores them
#: (`ge_core.cli_listing.model_to_json` over the codex parser's output).
MODELS = [
    {
        "id": "gpt-6.1-sol",
        "harbor_model_name": "openai/gpt-6.1-sol",
        "display_name": "GPT-6.1-Sol",
        "efforts": _EFFORTS,
        "default_effort": "low",
    },
    {
        "id": "gpt-6-astra",
        "harbor_model_name": "openai/gpt-6-astra",
        "display_name": "GPT-6-Astra",
        "efforts": _EFFORTS,
        "default_effort": "medium",
    },
]


async def _user(session: AsyncSession, user_id: str = "lister") -> str:
    """Insert a contributor and return its id."""
    session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
    await session.flush()
    return user_id


async def _record(
    session: AsyncSession,
    *,
    user_id: str,
    credential_id: UUID = A,
    version: str = "0.159.3",
    models: list[dict] | None = None,
    reason: str | None = None,
) -> None:
    """Record a listing for `user_id` with the test defaults."""
    await record_listing(
        session,
        user_id=user_id,
        harness="codex",
        credential_id=credential_id,
        version=version,
        models=MODELS if models is None else models,
        reason=reason,
        reported_version=version,
    )


async def test_two_versions_for_one_sign_in_both_stay_on_the_row(session) -> None:
    """Two versions for one sign-in both stay on the row."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, version="0.159.3")
    await _record(session, user_id=user_id, version="0.157.1", models=MODELS[:1])

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row is not None
    assert set(row.versions) == {"0.159.3", "0.157.1"}
    assert row.versions["0.157.1"][str(A)]["models"] == MODELS[:1]
    assert row.versions["0.159.3"][str(A)]["reported_version"] == "0.159.3"
    assert row.versions["0.159.3"][str(A)]["listed_at"]


async def test_a_new_listing_replaces_that_sign_ins_models_in_place(session) -> None:
    """A new listing replaces that sign-in's models in place."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)
    await _record(session, user_id=user_id, models=MODELS[1:])

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions["0.159.3"][str(A)]["models"] == MODELS[1:]
    count = await session.scalar(sa.select(sa.func.count()).select_from(UserCliModels))
    assert count == 1


async def test_concurrent_writers_for_different_versions_both_land(
    isolated_engine,
) -> None:
    """Each writer locks the row and merges, so neither overwrites the other."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        await _record(setup, user_id=user_id, version="0.150.0")

    first = sessions()
    await first.begin()
    await _record(first, user_id=user_id, version="0.159.3")

    async def second_writer() -> None:
        """Second writer."""
        async with sessions() as session, session.begin():
            await _record(session, user_id=user_id, version="0.157.1")

    blocked = asyncio.create_task(second_writer())
    await asyncio.sleep(0.3)
    assert not blocked.done(), "the second writer must wait for the row lock"
    await first.commit()
    await first.close()
    await asyncio.wait_for(blocked, timeout=10)

    async with sessions() as session:
        row = await read_listing(session, user_id=user_id, harness="codex")
    assert set(row.versions) == {"0.150.0", "0.159.3", "0.157.1"}


async def test_requesting_the_same_pair_twice_stores_one_request(session) -> None:
    """Requesting the same pair twice stores one request."""
    user_id = await _user(session)
    added = await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
    )
    again = await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
    )

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (added, again) == (True, False)
    assert [(r["credential_id"], r["version"]) for r in row.requested] == [
        (str(A), "0.159.3")
    ]
    assert row.requested[0]["attempts"] == 0
    assert row.requested[0]["claimed_until"] is None


async def test_concurrent_first_requests_make_one_row(isolated_engine) -> None:
    """Two readers enqueueing for a user with no row yet must not collide."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)

    async def enqueue(credential_id: UUID) -> None:
        """Enqueue."""
        async with sessions() as session, session.begin():
            await request_listing(
                session,
                user_id=user_id,
                harness="codex",
                credential_id=credential_id,
                version="0.159.3",
            )

    await asyncio.gather(enqueue(A), enqueue(B))

    async with sessions() as session:
        rows = list(await session.scalars(sa.select(UserCliModels)))
    assert len(rows) == 1
    assert {r["credential_id"] for r in rows[0].requested} == {str(A), str(B)}


async def test_recording_a_result_drops_only_that_sign_ins_request(session) -> None:
    """One listing of the baked CLI answers every version asked for that sign-in."""
    user_id = await _user(session)
    for credential_id in (A, B):
        await request_listing(
            session,
            user_id=user_id,
            harness="codex",
            credential_id=credential_id,
            version="0.157.1",
        )

    await _record(session, user_id=user_id, credential_id=A, version="0.159.3")

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert [r["credential_id"] for r in row.requested] == [str(B)]


async def test_a_second_version_for_a_queued_sign_in_adds_no_request(session) -> None:
    """Plan revision 2026-10-02: the main VM lists only its baked CLI, so one queued
    request per sign-in covers every version a card picks."""
    user_id = await _user(session)
    first = await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
    )
    second = await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.157.1"
    )

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (first, second) == (True, False)
    assert len(row.requested) == 1


async def test_a_failed_listing_is_recorded_with_its_reason(session) -> None:
    """A failed listing is recorded with its reason."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, models=[], reason="credential_unusable")

    row = await read_listing(session, user_id=user_id, harness="codex")
    entry = row.versions["0.159.3"][str(A)]
    assert entry["models"] == []
    assert entry["reason"] == "credential_unusable"


async def test_a_claim_leases_each_request_once(session) -> None:
    """A claim leases each request once."""
    user_id = await _user(session)
    for credential_id in (A, B):
        await request_listing(
            session,
            user_id=user_id,
            harness="codex",
            credential_id=credential_id,
            version="0.159.3",
        )

    claimed = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    blocked = await claim_listings(session, lease=timedelta(minutes=5), limit=5)
    assert len(claimed) == 1 and blocked == []
    assert claimed[0].user_id == user_id and claimed[0].version == "0.159.3"
    row = await read_listing(session, user_id=user_id, harness="codex")
    first = next(
        r for r in row.requested if r["credential_id"] == str(claimed[0].credential_id)
    )
    assert first["claimed_until"] and first["attempts"] == 1
    assert 0 < await next_listing_delay(session) <= 300
    await _record(session, user_id=user_id, credential_id=claimed[0].credential_id)
    rest = await claim_listings(session, lease=timedelta(minutes=5), limit=5)
    none_left = await claim_listings(session, lease=timedelta(minutes=5), limit=5)

    assert len(rest) == 1
    assert {claimed[0].credential_id, rest[0].credential_id} == {A, B}
    assert none_left == []
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert all(r["claimed_until"] and r["attempts"] == 1 for r in row.requested)


@pytest.mark.parametrize("second_harness", ["codex", "claude-code"])
async def test_a_batch_serves_waiting_principals_before_a_second_listing(
    session, second_harness
) -> None:
    """One principal cannot occupy every slot while another principal waits."""
    attacker = await _user(session, "attacker")
    other = await _user(session, "other")
    for user_id, credential_id, harness in (
        (attacker, A, "codex"),
        (attacker, B, second_harness),
        (other, A, "codex"),
    ):
        await request_listing(
            session,
            user_id=user_id,
            harness=harness,
            credential_id=credential_id,
            version="*" if harness == "claude-code" else "0.159.3",
        )

    claims = await claim_listings(session, lease=timedelta(minutes=5), limit=2)
    assert {claim.user_id for claim in claims} == {attacker, other}
    assert len(claims) == 2


async def test_an_active_lease_fences_other_rows_for_the_same_principal(
    session,
) -> None:
    """Overlapping consumers cannot lease a principal's second CLI listing."""
    user_id = await _user(session)
    for harness, version in (("codex", "0.159.3"), ("claude-code", "*")):
        await request_listing(
            session, user_id=user_id, harness=harness, credential_id=A, version=version
        )
    first = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert len(first) == 1
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=2) == []
    assert 0 < await next_listing_delay(session) <= 300


async def test_overlapping_claim_transactions_share_the_principal_lease(
    isolated_engine,
) -> None:
    """Concurrent claimers cannot occupy two slots with one principal's requests."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        user_id = await _user(session)
        for credential_id in (A, B):
            await request_listing(
                session,
                user_id=user_id,
                harness="codex",
                credential_id=credential_id,
                version="0.159.3",
            )

    async def claim():
        """Commit one competing claim using an independent database session."""
        async with sessions() as session, session.begin():
            return await claim_listings(session, lease=timedelta(minutes=5), limit=2)

    batches = await asyncio.gather(claim(), claim())
    assert sum(map(len, batches)) == 1
    first = next(batch[0] for batch in batches if batch)
    async with sessions() as session, session.begin():
        assert 0 < await next_listing_delay(session) <= 300
        await _record(session, user_id=user_id, credential_id=first.credential_id)
    second = await claim()
    assert len(second) == 1 and second[0].credential_id != first.credential_id


async def test_claim_rechecks_after_snapshot_precedes_another_commit(
    isolated_engine,
) -> None:
    """A stale candidate snapshot cannot lease a second request after a commit."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    gate_key = 78494321
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        for credential_id in (A, B):
            await request_listing(
                setup,
                user_id=user_id,
                harness="codex",
                credential_id=credential_id,
                version="0.159.3",
            )
        await setup.execute(
            sa.text(
                "CREATE FUNCTION ge_test_claim_barrier() RETURNS boolean "
                "LANGUAGE plpgsql VOLATILE AS $$ BEGIN "
                "RAISE NOTICE 'ge-cli-snapshot-barrier'; "
                f"PERFORM pg_advisory_xact_lock({gate_key}); RETURN true; END $$"
            )
        )

    async with sessions() as gate, sessions() as delayed:
        await gate.execute(
            sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": gate_key}
        )
        connection = await delayed.connection()
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        reached = asyncio.Event()
        injected = False

        def on_notice(_connection, message):
            """Signal that the server entered the scan before its row lock."""
            if message.message == "ge-cli-snapshot-barrier":
                reached.set()

        def stall_snapshot(
            _connection, _cursor, statement, parameters, _context, _many
        ):
            """Pause the candidate scan after its statement snapshot exists."""
            nonlocal injected
            if (
                not injected
                and "row_number()" in statement
                and "candidate.requested" in statement
            ):
                needle = "WHERE candidate.requested"
                assert needle in statement
                injected = True
                statement = statement.replace(
                    needle, "WHERE ge_test_claim_barrier() AND candidate.requested", 1
                )
            return statement, parameters

        driver.add_log_listener(on_notice)
        sa.event.listen(
            connection.sync_connection,
            "before_cursor_execute",
            stall_snapshot,
            retval=True,
        )
        blocked = asyncio.create_task(
            claim_listings(delayed, lease=timedelta(minutes=5), limit=2)
        )
        try:
            await asyncio.wait_for(reached.wait(), 5)
            assert injected
            async with sessions() as first, first.begin():
                initial = await claim_listings(
                    first, lease=timedelta(minutes=5), limit=2
                )
                assert len(initial) == 1
            await gate.rollback()
            assert await asyncio.wait_for(blocked, 5) == []
        finally:
            await gate.rollback()
            if not blocked.done():
                blocked.cancel()
            await asyncio.gather(blocked, return_exceptions=True)
            sa.event.remove(
                connection.sync_connection, "before_cursor_execute", stall_snapshot
            )
            driver.remove_log_listener(on_notice)
            await delayed.rollback()


async def test_one_slot_serves_an_older_waiter_before_a_requeued_listing(
    session,
) -> None:
    """A fast principal cannot overtake another principal with one worker slot."""
    first = await _user(session, "first")
    other = await _user(session, "other")
    for user_id in (first, other):
        await request_listing(
            session,
            user_id=user_id,
            harness="codex",
            credential_id=A,
            version="0.159.3",
        )
    claimed = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert [claim.user_id for claim in claimed] == [first]
    await _record(session, user_id=first)
    await request_listing(
        session, user_id=first, harness="codex", credential_id=A, version="0.159.3"
    )

    claimed = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert [claim.user_id for claim in claimed] == [other]


async def test_an_expired_lease_is_retried_then_recorded_failed(session) -> None:
    """An expired lease is retried then recorded failed."""
    user_id = await _user(session)
    await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
    )
    expired = timedelta(seconds=-1)

    first = await claim_listings(session, lease=expired, limit=5)
    second = await claim_listings(session, lease=expired, limit=5)
    third = await claim_listings(session, lease=expired, limit=5)

    assert [len(first), len(second), third] == [1, 1, []]
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    entry = row.versions["0.159.3"][str(A)]
    assert entry["models"] == []
    assert entry["reason"] == "listing_timed_out"


async def test_a_timed_out_refresh_keeps_the_last_good_list(session) -> None:
    """Review finding (2026-10-02): a refresh whose leases all expired wiped a good
    list, so the launcher showed no models instead of the last known ones."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)
    await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
    )
    expired = timedelta(seconds=-1)
    for _ in range(3):
        await claim_listings(session, lease=expired, limit=5)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    assert row.versions["0.159.3"][str(A)]["models"] == MODELS


@pytest.mark.parametrize(
    "reason", ["provider_timeout", "provider_unavailable", "invalid_response"]
)
async def test_a_failed_relisting_keeps_the_last_good_list(session, reason) -> None:
    """The timed-out-lease finding on its other path: a listing that ran and failed
    keeps the last good list rather than emptying the launcher."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)

    await _record(session, user_id=user_id, models=[], reason=reason)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions["0.159.3"][str(A)]["models"] == MODELS


async def test_an_unusable_sign_in_replaces_its_list(session) -> None:
    """A dead sign-in is news the user needs, so it replaces the last list."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)

    await _record(session, user_id=user_id, models=[], reason="credential_unusable")

    entry = (await read_listing(session, user_id=user_id, harness="codex")).versions[
        "0.159.3"
    ][str(A)]
    assert (entry["models"], entry["reason"]) == ([], "credential_unusable")


async def test_a_claim_skips_a_row_another_sweep_holds(isolated_engine) -> None:
    """A claim skips a row another sweep holds."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        await request_listing(
            setup, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
        )

    holder = sessions()
    await holder.begin()
    await holder.execute(
        sa.select(UserCliModels)
        .where(UserCliModels.user_id == user_id)
        .with_for_update()
    )
    async with sessions() as session, session.begin():
        skipped = await claim_listings(session, lease=timedelta(minutes=5), limit=5)
    await holder.rollback()
    await holder.close()

    assert skipped == []


async def test_leased_oldest_row_does_not_hide_a_ready_row(session) -> None:
    """A leased principal cannot hide another principal's ready row."""
    user_id = await _user(session)
    other = await _user(session, "other")
    await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
    )
    await claim_listings(session, lease=timedelta(minutes=10), limit=1)
    await session.execute(
        sa.update(UserCliModels).values(updated_at=sa.func.now() - timedelta(days=1))
    )
    await request_listing(
        session, user_id=other, harness="claude-code", credential_id=B, version="*"
    )

    claims = await claim_listings(session, lease=timedelta(minutes=10), limit=1)

    assert [(claim.harness, claim.credential_id) for claim in claims] == [
        ("claude-code", B)
    ]
    assert claims[0].user_id == other


async def test_a_claim_locks_only_the_rows_it_can_lease(isolated_engine) -> None:
    """PR 624 review: a sweep with `limit=1` leaves other waiting rows free for the
    next sweep and for `request_listing` while its transaction is open."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        users = [await _user(setup, "lister"), await _user(setup, "lister-2")]
        for user_id in users:
            await request_listing(
                setup,
                user_id=user_id,
                harness="codex",
                credential_id=A,
                version="0.159.3",
            )

    sweep = sessions()
    await sweep.begin()
    claimed = await claim_listings(sweep, lease=timedelta(minutes=5), limit=1)
    async with sessions() as other, other.begin():
        free = list(
            await other.scalars(
                sa.select(UserCliModels.user_id)
                .where(UserCliModels.user_id.in_(users))
                .with_for_update(skip_locked=True)
            )
        )
    await sweep.rollback()
    await sweep.close()

    assert len(claimed) == 1
    assert free == [user for user in users if user != claimed[0].user_id]


async def test_principal_claim_lock_allows_another_cli_row_to_be_inserted(
    isolated_engine,
) -> None:
    """Claim serialization does not block the user foreign-key check for new rows."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        await request_listing(
            setup, user_id=user_id, harness="codex", credential_id=A, version="0.159.3"
        )
    async with sessions() as holder:
        assert (
            len(await claim_listings(holder, lease=timedelta(minutes=5), limit=1)) == 1
        )
        async with sessions() as writer, writer.begin():
            async with asyncio.timeout(2):
                assert await request_listing(
                    writer,
                    user_id=user_id,
                    harness="claude-code",
                    credential_id=B,
                    version="*",
                )
        await holder.rollback()


async def test_dropping_a_credential_keeps_the_other_sign_ins(session) -> None:
    """Dropping a credential keeps the other sign-ins."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, credential_id=A, version="0.159.3")
    await _record(session, user_id=user_id, credential_id=A, version="0.157.1")
    await _record(session, user_id=user_id, credential_id=B, version="0.159.3")
    await request_listing(
        session, user_id=user_id, harness="codex", credential_id=A, version="0.150.0"
    )

    await drop_credential_listings(session, user_id=user_id, credential_id=A)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions == {"0.159.3": {str(B): row.versions["0.159.3"][str(B)]}}
    assert row.requested == []


async def test_deleting_the_user_removes_the_row(isolated_engine) -> None:
    """Deleting the user removes the row."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        await _record(setup, user_id=user_id)

    async with sessions() as session, session.begin():
        await session.execute(sa.delete(User).where(User.user_id == user_id))

    async with sessions() as session:
        assert await read_listing(session, user_id=user_id, harness="codex") is None


@pytest.mark.parametrize(
    ("column", "value"),
    [("versions", "[]"), ("requested", "{}"), ("harness", "")],
)
async def test_the_row_refuses_a_malformed_document(
    session, column: str, value: str
) -> None:
    """The row refuses a malformed document."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)
    if column == "harness":
        statement = sa.text("UPDATE user_cli_models SET harness = :v")
    else:
        statement = sa.text(f"UPDATE user_cli_models SET {column} = CAST(:v AS jsonb)")

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(statement, {"v": value})
