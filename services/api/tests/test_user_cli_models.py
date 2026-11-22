"""`user_cli_models`: one owned row per user per CLI, holding each listed version's
models per credential kind and the listings still requested (plan U4, KTD1/KTD2)."""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import User, UserCliModels, UserCredential
from ge_api.services.user_cli_models import (
    ListingClaim,
    ListingGroup,
    claim_listings,
    drop_listing_group,
    listing_groups,
    next_listing_delay,
    read_listing,
    record_listing,
    renew_listing_lease,
    request_listing,
    request_unlisted_groups,
    unusable_sign_ins,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
#: A user's codex subscriptions and codex API keys are two groups, each with its own
#: list and request on the one codex row.
SUB = CredentialKind.OAUTH_SUBSCRIPTION
KEY = CredentialKind.API_KEY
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
    kind: CredentialKind = SUB,
    sign_in: UUID = A,
    version: str = "0.159.3",
    models: list[dict] | None = None,
    reason: str | None = None,
    claim: ListingClaim | None = None,
) -> None:
    """Record `sign_in`'s listing of the `kind` group as the sweep does: a good list
    names its lister, and a refusal marks the sign-in unusable."""
    await record_listing(
        session,
        group=claim or ListingGroup(user_id=user_id, harness="codex", kind=kind),
        version=version,
        models=MODELS if models is None else models,
        reason=reason,
        reported_version=version,
        listed_with=sign_in if reason is None else None,
        refused=[sign_in] if reason == "credential_unusable" else [],
    )


async def _ask(
    session: AsyncSession,
    *,
    user_id: str,
    kind: CredentialKind = SUB,
    asked: UUID = A,
    harness: str = "codex",
    version: str = "0.159.3",
) -> bool:
    """Ask for a listing of the user's `kind` group through `asked`."""
    return await request_listing(
        session,
        user_id=user_id,
        harness=harness,
        kind=kind,
        version=version,
        asked=asked,
    )


def _asks(row: UserCliModels) -> list[tuple[str, list[str]]]:
    """Each request's group and the sign-ins it was asked through, in queue order."""
    return [(request["kind"], request["asked"]) for request in row.requested]


async def test_two_versions_for_one_group_both_stay_on_the_row(session) -> None:
    """Two versions for one group both stay on the row."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, version="0.159.3")
    await _record(session, user_id=user_id, version="0.157.1", models=MODELS[:1])

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row is not None
    assert set(row.versions) == {"0.159.3", "0.157.1"}
    assert row.versions["0.157.1"]["oauth_subscription"]["models"] == MODELS[:1]
    newest = row.versions["0.159.3"]["oauth_subscription"]
    assert newest["reported_version"] == "0.159.3" and newest["listed_at"]
    assert (newest["listed_with"], newest["unusable"]) == (str(A), [])


async def test_timeout_after_rollback_preserves_the_later_saved_list(
    session, monkeypatch
):
    """A timeout at the redeployed release keeps the list saved during rollback."""
    from ge_api.services import model_catalogs
    from ge_core.models.model_providers import MODEL_PROVIDERS

    user_id = await _user(session)
    credential = UserCredential(
        credential_id=A,
        user_id=user_id,
        provider=CredentialProvider.OPENAI,
        kind=KEY,
        label="first",
        secret_ref="file:first",
        fingerprint="first",
        hint="sk-…",
        is_default=False,
        created_at=datetime.now(UTC),
    )
    session.add(credential)
    await session.flush()
    await _record(
        session,
        user_id=user_id,
        kind=KEY,
        version="2",
        models=[],
        reason="invalid_response",
    )
    await _record(session, user_id=user_id, kind=KEY, version="1")
    await _record(
        session,
        user_id=user_id,
        kind=KEY,
        version="2",
        models=[],
        reason="provider_timeout",
    )

    async def current_release(*_args, **_kwargs):
        """The redeployed CLI is on release 2."""
        return "2"

    monkeypatch.setattr(model_catalogs, "listing_key", current_release)
    catalog = await model_catalogs.user_listed_catalog(
        session, MODEL_PROVIDERS["codex"], credential, version=None
    )
    assert [model.provider_model_id for model in catalog.models] == [
        model["id"] for model in MODELS
    ]
    assert catalog.reason == "provider_timeout"


async def test_a_listing_through_another_sign_in_replaces_the_group_list(
    session,
) -> None:
    """2026-11-17 (Dave): one list per group, so a listing through B replaces the one
    A took, in place, and names B."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)
    await _record(session, user_id=user_id, sign_in=B, models=MODELS[1:])

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert list(row.versions["0.159.3"]) == ["oauth_subscription"]
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert (entry["models"], entry["listed_with"]) == (MODELS[1:], str(B))
    count = await session.scalar(sa.select(sa.func.count()).select_from(UserCliModels))
    assert count == 1


async def test_a_subscription_and_an_api_key_keep_separate_lists(session) -> None:
    """2026-11-17 (orchestrator): a group is a user, a listing row and a credential
    kind, so codex keeps a subscription list and an API-key list."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, kind=SUB)
    await _record(session, user_id=user_id, kind=KEY, sign_in=B, models=MODELS[:1])

    groups = (await read_listing(session, user_id=user_id, harness="codex")).versions[
        "0.159.3"
    ]
    assert groups["oauth_subscription"]["models"] == MODELS
    assert (groups["api_key"]["models"], groups["api_key"]["listed_with"]) == (
        MODELS[:1],
        str(B),
    )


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


async def test_asking_twice_through_one_sign_in_stores_one_request(session) -> None:
    """Asking twice through one sign-in stores one request."""
    user_id = await _user(session)
    added = await _ask(session, user_id=user_id)
    again = await _ask(session, user_id=user_id)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (added, again) == (True, False)
    assert [(r["kind"], r["asked"], r["version"]) for r in row.requested] == [
        ("oauth_subscription", [str(A)], "0.159.3")
    ]
    assert row.requested[0]["attempts"] == 0
    assert row.requested[0]["claimed_until"] is None


async def test_a_second_sign_ins_ask_joins_the_groups_waiting_request(session) -> None:
    """2026-11-17 (Dave, "I can have four OpenAI keys. I don't need to query it four
    times"): another sign-in's ask joins the group's waiting request."""
    user_id = await _user(session)
    first = await _ask(session, user_id=user_id, asked=A)
    second = await _ask(session, user_id=user_id, asked=B)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (first, second) == (True, False)
    assert _asks(row) == [("oauth_subscription", [str(A), str(B)])]


async def test_an_ask_while_the_group_lists_waits_for_the_next_sweep(session) -> None:
    """An ask made while a listing holds the group's lease gets its own request, and
    the listing's result leaves it waiting, so the asker is still tried first."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id, asked=A)
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert await _ask(session, user_id=user_id, asked=B)

    await _record(session, user_id=user_id, kind=claim.kind, claim=claim)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert claim.asked == (A,)
    assert _asks(row) == [("oauth_subscription", [str(B)])]
    assert row.requested[0]["claimed_until"] is None


async def test_a_request_an_older_release_queued_per_sign_in_lists_its_group(
    session,
) -> None:
    """During a deploy the old API queues per sign-in: the claim lists each one's
    group, once per kind, and drops one whose sign-in row is gone (2026-11-18)."""
    user_id = await _user(session)
    for sign_in, label in ((A, "first"), (B, "second")):
        session.add(
            UserCredential(
                credential_id=sign_in,
                user_id=user_id,
                provider=CredentialProvider("openai"),
                kind=KEY,
                label=label,
                secret_ref=f"file:{label}",
                fingerprint=label,
                hint="sk-…",
                is_default=False,
                created_at=datetime.now(UTC),
            )
        )
    # As main's `request_listing` wrote them, before a request named a group.
    session.add(
        UserCliModels(
            user_id=user_id,
            harness="codex",
            requested=[
                {
                    "credential_id": str(sign_in),
                    "version": "0.159.3",
                    "requested_at": "2026-11-17T23:00:00+00:00",
                    "claimed_until": None,
                    "attempts": 0,
                }
                for sign_in in (A, B, uuid4())
            ],
        )
    )
    await session.flush()

    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (claim.kind, claim.version, claim.asked) == (KEY, "0.159.3", (A, B))
    assert _asks(row) == [("api_key", [str(A), str(B)])]


async def test_a_request_an_older_release_queued_first_joins_the_groups_own(
    session,
) -> None:
    """Review (2026-11-18): a per-sign-in request queued ahead of its group's own
    request joins that request, so the group is listed once, not twice."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider("openai"),
            kind=KEY,
            label="first",
            secret_ref="file:first",
            fingerprint="first",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    # The old API's request, then the one the start pass adds for the same group.
    session.add(
        UserCliModels(
            user_id=user_id,
            harness="codex",
            requested=[
                {
                    "credential_id": str(A),
                    "version": "0.159.3",
                    "requested_at": "2026-11-17T23:00:00+00:00",
                    "claimed_until": None,
                    "attempts": 0,
                },
                {
                    "kind": "api_key",
                    "asked": [],
                    "version": "0.159.3",
                    "requested_at": "2026-11-17T23:01:00+00:00",
                    "claimed_until": None,
                    "attempts": 0,
                },
            ],
        )
    )
    await session.flush()

    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert claim.asked == (A,)
    assert _asks(row) == [("api_key", [str(A)])]


async def test_concurrent_first_asks_make_one_row_and_one_request(
    isolated_engine,
) -> None:
    """Two sign-ins asking for a user with no row yet must not collide."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)

    async def enqueue(credential_id: UUID) -> None:
        """Ask through `credential_id` in a transaction of its own."""
        async with sessions() as session, session.begin():
            await _ask(session, user_id=user_id, asked=credential_id)

    await asyncio.gather(enqueue(A), enqueue(B))

    async with sessions() as session:
        rows = list(await session.scalars(sa.select(UserCliModels)))
    assert len(rows) == 1
    [request] = rows[0].requested
    assert sorted(request["asked"]) == sorted([str(A), str(B)])


async def test_recording_a_group_drops_only_its_leased_request(session) -> None:
    """One listing of the baked CLI answers the group's leased request whatever version
    it asked; another group's request stays."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id, kind=SUB, asked=A, version="0.157.1")
    await _ask(session, user_id=user_id, kind=KEY, asked=B, version="0.157.1")
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    await _record(
        session, user_id=user_id, kind=claim.kind, version="0.159.3", claim=claim
    )

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert claim.kind is SUB
    assert _asks(row) == [("api_key", [str(B)])]
    await _record(session, user_id=user_id, kind=KEY, version="*")
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert _asks(row) == [("api_key", [str(B)])]
    await _record(session, user_id=user_id, kind=KEY, version="0.157.1")
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert _asks(row) == []


async def test_a_second_version_for_a_queued_group_adds_no_request(session) -> None:
    """Plan revision 2026-10-02: the main VM lists only its baked CLI, so one queued
    request per group covers every version a card picks."""
    user_id = await _user(session)
    first = await _ask(session, user_id=user_id, version="0.159.3")
    second = await _ask(session, user_id=user_id, version="0.157.1")

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (first, second) == (True, False)
    assert len(row.requested) == 1


async def test_a_refused_first_listing_is_recorded_with_its_reason(session) -> None:
    """A group's first listing, refused, records the reason and marks the sign-in."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, models=[], reason="credential_unusable")

    row = await read_listing(session, user_id=user_id, harness="codex")
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert (entry["models"], entry["reason"]) == ([], "credential_unusable")
    assert (entry["listed_with"], entry["unusable"]) == (None, [str(A)])


async def test_a_claim_leases_each_request_once(session) -> None:
    """A claim leases each request once."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id, kind=SUB, asked=A)
    await _ask(session, user_id=user_id, kind=KEY, asked=B)

    claimed = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    blocked = await claim_listings(session, lease=timedelta(minutes=5), limit=5)
    assert len(claimed) == 1 and blocked == []
    assert claimed[0].user_id == user_id and claimed[0].version == "0.159.3"
    row = await read_listing(session, user_id=user_id, harness="codex")
    first = next(r for r in row.requested if r["kind"] == claimed[0].kind.value)
    assert first["claimed_until"] and first["attempts"] == 1
    assert 0 < await next_listing_delay(session) <= 300
    await _record(session, user_id=user_id, kind=claimed[0].kind, claim=claimed[0])
    rest = await claim_listings(session, lease=timedelta(minutes=5), limit=5)
    none_left = await claim_listings(session, lease=timedelta(minutes=5), limit=5)

    assert len(rest) == 1
    assert {(claimed[0].kind, claimed[0].asked), (rest[0].kind, rest[0].asked)} == {
        (SUB, (A,)),
        (KEY, (B,)),
    }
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
    for user_id, kind, harness in (
        (attacker, SUB, "codex"),
        (attacker, KEY, second_harness),
        (other, SUB, "codex"),
    ):
        await _ask(
            session,
            user_id=user_id,
            kind=kind,
            harness=harness,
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
        await _ask(session, user_id=user_id, harness=harness, version=version)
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
        for kind, asked in ((SUB, A), (KEY, B)):
            await _ask(session, user_id=user_id, kind=kind, asked=asked)

    async def claim():
        """Commit one competing claim using an independent database session."""
        async with sessions() as session, session.begin():
            return await claim_listings(session, lease=timedelta(minutes=5), limit=2)

    batches = await asyncio.gather(claim(), claim())
    assert sum(map(len, batches)) == 1
    first = next(batch[0] for batch in batches if batch)
    async with sessions() as session, session.begin():
        assert 0 < await next_listing_delay(session) <= 300
        await _record(session, user_id=user_id, kind=first.kind, claim=first)
    second = await claim()
    assert len(second) == 1 and second[0].kind != first.kind


async def test_claim_rechecks_after_snapshot_precedes_another_commit(
    isolated_engine,
) -> None:
    """A stale candidate snapshot cannot lease a second request after a commit."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    gate_key = 78494321
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        for kind, asked in ((SUB, A), (KEY, B)):
            await _ask(setup, user_id=user_id, kind=kind, asked=asked)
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
        await _ask(session, user_id=user_id)
    claimed = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert [claim.user_id for claim in claimed] == [first]
    await _record(session, user_id=first, claim=claimed[0])
    await _ask(session, user_id=first)

    claimed = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert [claim.user_id for claim in claimed] == [other]


async def test_an_expired_lease_is_retried_then_recorded_failed(session) -> None:
    """An expired lease is retried then recorded failed."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id)
    expired = timedelta(seconds=-1)

    first = await claim_listings(session, lease=expired, limit=5)
    second = await claim_listings(session, lease=expired, limit=5)
    third = await claim_listings(session, lease=expired, limit=5)

    assert [len(first), len(second), third] == [1, 1, []]
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert entry["models"] == []
    assert entry["reason"] == "listing_timed_out"


async def test_a_timed_out_refresh_keeps_the_last_good_list(session) -> None:
    """Review finding (2026-10-02): a refresh whose leases all expired wiped a good
    list, so the launcher showed no models instead of the last known ones."""
    user_id = await _user(session)
    await _record(session, user_id=user_id)
    await _ask(session, user_id=user_id)
    expired = timedelta(seconds=-1)
    for _ in range(3):
        await claim_listings(session, lease=expired, limit=5)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert entry["models"] == MODELS and entry["checked_at"]


@pytest.mark.parametrize(
    "reason",
    [
        "provider_timeout",
        "provider_unavailable",
        "invalid_response",
        "credential_unusable",
    ],
)
async def test_a_failed_relisting_keeps_the_last_good_list(session, reason) -> None:
    """The timed-out-lease finding on its other path: a listing that ran and failed
    keeps the last good list; since 2026-11-17 a refused sign-in keeps it too."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, sign_in=B)

    await _record(session, user_id=user_id, models=[], reason=reason)

    row = await read_listing(session, user_id=user_id, harness="codex")
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert (entry["models"], entry["listed_with"]) == (MODELS, str(B))


async def _fail_by_listing(session: AsyncSession, user_id: str) -> None:
    """A listing of the API-key group at a newer release that ran and failed."""
    await _record(
        session,
        user_id=user_id,
        kind=KEY,
        version="0.160.0",
        models=[],
        reason="provider_timeout",
    )


async def _fail_by_lease(session: AsyncSession, user_id: str) -> None:
    """A listing of the API-key group at a newer release whose two leases expired."""
    await _ask(session, user_id=user_id, kind=KEY, version="0.160.0")
    for _ in range(3):
        await claim_listings(session, lease=timedelta(seconds=-1), limit=5)


@pytest.mark.parametrize(
    "fail", [_fail_by_listing, _fail_by_lease], ids=["failed", "timed out"]
)
async def test_a_failure_that_keeps_an_older_list_counts_as_listed_at_its_release(
    session, fail, monkeypatch
) -> None:
    """A transient failure recovers once at start; an expired try is not duplicated."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
            label="first",
            secret_ref="file:first",
            fingerprint="first",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    # Review (2026-11-18), shown invalid: `kind=KEY` seeds the API-key list both
    # failure helpers act on, and the closing assertion reads that list.
    await _record(session, user_id=user_id, kind=KEY)
    await fail(session, user_id)

    await request_unlisted_groups(session, baked={"codex": "0.160.0"})

    row = await read_listing(session, user_id=user_id, harness="codex")
    if fail is _fail_by_listing:
        assert len(row.requested) == 1
        assert row.requested[0]["version"] == "0.160.0"
        assert await request_unlisted_groups(session, baked={"codex": "0.160.0"}) == 0
        from ge_api.services import model_catalogs
        from ge_api.services.model_catalogs import user_listed_catalog
        from ge_core.models.model_providers import MODEL_PROVIDERS

        async def cataloged_release(*_args, **_kwargs):
            """This fixture has no harness catalog rows."""
            return "0.159.3"

        monkeypatch.setattr(model_catalogs, "listing_key", cataloged_release)
        credential = await session.get(UserCredential, A)
        catalog = await user_listed_catalog(
            session, MODEL_PROVIDERS["codex"], credential, version=None
        )
        assert [model.provider_model_id for model in catalog.models] == [
            model["id"] for model in MODELS
        ]
        assert catalog.reason == "provider_timeout"
    else:
        assert row.requested == []
    assert row.versions["0.159.3"]["api_key"]["models"] == MODELS


# These startup cases share request_unlisted_groups, _user and _record.
# PR #2319 moved a lock case to its established lock-test module.
@pytest.mark.parametrize(
    "sign_ins, expected",
    [((A, B), 1), ((A,), 0)],
    ids=["untried-sign-in", "all-refused"],
)
async def test_start_pass_queues_a_migrated_refusal_only_with_a_live_untried_sign_in(
    session, sign_ins, expected
) -> None:
    """At startup a refusal counts as a try when it names every live sign-in."""
    user_id = await _user(session)
    session.add_all(
        UserCredential(
            credential_id=sign_in,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=SUB,
            label=str(sign_in),
            secret_ref=f"file:{sign_in}",
            fingerprint=str(sign_in),
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
        for sign_in in sign_ins
    )
    await session.flush()
    await _record(
        session, user_id=user_id, sign_in=A, models=[], reason="credential_unusable"
    )

    queued = await request_unlisted_groups(session, baked={"codex": "0.159.3"})
    queued_again = await request_unlisted_groups(session, baked={"codex": "0.159.3"})

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert queued == expected
    assert queued_again == 0
    assert [request["version"] for request in row.requested] == ["0.159.3"] * expected


async def _legacy_grok_list(session: AsyncSession, user_id: str) -> None:
    """Strip the backfill marker, leaving the entry an older release wrote: grok
    models with no `context_windows` key and no tried catalog fields."""
    held = await read_listing(session, user_id=user_id, harness="grok-build")
    held.versions = {
        listed: {
            group: {
                key: value
                for key, value in entry.items()
                if key != "tried_catalog_fields"
            }
            for group, entry in groups.items()
        }
        for listed, groups in held.versions.items()
    }
    await session.flush()


async def test_a_grok_list_predating_context_windows_relists_once(session) -> None:
    """A grok-build `*` list stored before `context_windows` existed is relisted once;
    a relist that stores the key (even `[]`) stops the next start pass re-queuing it."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.XAI,
            kind=SUB,
            label="grok",
            secret_ref="file:A",
            fingerprint="A",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    legacy = [
        {
            "id": "grok-4.7",
            "harbor_model_name": "xai/grok-4.7",
            "display_name": "Grok 4.7",
            "efforts": [],
            "default_effort": None,
        }
    ]
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=legacy,
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    await _legacy_grok_list(session, user_id)

    queued = await request_unlisted_groups(session, baked={"grok-build": "*"})
    assert queued == 1

    # The sweep claims the request and records the relist, which stores the key even
    # when the model lists no sizes; the queued request drops with its claim.
    held = await read_listing(session, user_id=user_id, harness="grok-build")
    held.requested = [
        pending for pending in held.requested if pending.get("kind") != SUB.value
    ]
    await session.flush()
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=[{**legacy[0], "context_windows": []}],
        reason=None,
        reported_version=None,
        listed_with=A,
    )

    queued_again = await request_unlisted_groups(session, baked={"grok-build": "*"})
    assert queued_again == 0


async def test_a_legacy_grok_list_with_a_claimed_relist_queues_no_duplicate(
    session,
) -> None:
    """A legacy grok list already has a claimed relist request; the one-time trigger
    must not append a second request behind the active one."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.XAI,
            kind=SUB,
            label="grok",
            secret_ref="file:A",
            fingerprint="A",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=[
            {
                "id": "grok-4.7",
                "harbor_model_name": "xai/grok-4.7",
                "display_name": "Grok 4.7",
                "efforts": [],
                "default_effort": None,
            }
        ],
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    await _legacy_grok_list(session, user_id)
    row = await read_listing(session, user_id=user_id, harness="grok-build")
    row.requested = [
        {
            "kind": SUB.value,
            "asked": [str(A)],
            "version": "*",
            "requested_at": datetime.now(UTC).isoformat(),
            "claimed_until": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "attempts": 0,
        }
    ]
    await session.flush()

    queued = await request_unlisted_groups(session, baked={"grok-build": "*"})

    row = await read_listing(session, user_id=user_id, harness="grok-build")
    assert queued == 0
    assert len(row.requested) == 1


async def test_a_failed_legacy_grok_relist_backs_off(session) -> None:
    """An exhausted relist keeps its legacy list without queueing another try."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.XAI,
            kind=SUB,
            label="grok",
            secret_ref="file:A",
            fingerprint="A",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    legacy = [
        {
            "id": "grok-4.7",
            "harbor_model_name": "xai/grok-4.7",
            "display_name": "Grok 4.7",
            "efforts": [],
            "default_effort": None,
        }
    ]
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=legacy,
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    await _legacy_grok_list(session, user_id)
    queued = await request_unlisted_groups(session, baked={"grok-build": "*"})
    assert queued == 1

    # The sweep's relist fails: the good list is kept and stamped checked_version.
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=legacy,
        reason="listing_timed_out",
        reported_version=None,
    )
    held = await read_listing(session, user_id=user_id, harness="grok-build")
    held.requested = [
        pending for pending in held.requested if pending.get("kind") != SUB.value
    ]
    await session.flush()

    queued_again = await request_unlisted_groups(session, baked={"grok-build": "*"})
    assert queued_again == 0
    assert held.versions["*"]["oauth_subscription"]["models"] == legacy


async def test_a_legacy_grok_list_failed_before_the_backfill_still_relists_once(
    session,
) -> None:
    """A pre-feature failed relist already stamped `checked_version` at Grok's `*`
    release; that is no try of the backfill, so the start pass queues it once."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.XAI,
            kind=SUB,
            label="grok",
            secret_ref="file:A",
            fingerprint="A",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=[
            {
                "id": "grok-4.7",
                "harbor_model_name": "xai/grok-4.7",
                "display_name": "Grok 4.7",
                "efforts": [],
                "default_effort": None,
            }
        ],
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    # The entry an older release left: a failed relist, with no backfill marker.
    await _legacy_grok_list(session, user_id)
    held = await read_listing(session, user_id=user_id, harness="grok-build")
    entry = {
        **held.versions["*"][SUB.value],
        "checked_version": "*",
        "checked_at": datetime.now(UTC).isoformat(),
    }
    held.versions = {"*": {SUB.value: entry}}
    await session.flush()

    queued = await request_unlisted_groups(session, baked={"grok-build": "*"})

    assert queued == 1


async def test_a_successful_relist_without_the_bound_field_is_not_queued_again(
    session,
) -> None:
    """A relist that succeeds but still returns no `context_windows` counts as tried,
    so the one-time backfill does not follow every successful attempt."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.XAI,
            kind=SUB,
            label="grok",
            secret_ref="file:A",
            fingerprint="A",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    legacy = [
        {
            "id": "grok-4.7",
            "harbor_model_name": "xai/grok-4.7",
            "display_name": "Grok 4.7",
            "efforts": [],
            "default_effort": None,
        }
    ]
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=legacy,
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    await _legacy_grok_list(session, user_id)
    assert await request_unlisted_groups(session, baked={"grok-build": "*"}) == 1

    # The sweep's relist succeeds but the CLI still lists no selectable sizes.
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=legacy,
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    held = await read_listing(session, user_id=user_id, harness="grok-build")
    held.requested = [
        pending for pending in held.requested if pending.get("kind") != SUB.value
    ]
    await session.flush()

    queued_again = await request_unlisted_groups(session, baked={"grok-build": "*"})

    assert queued_again == 0


async def test_an_exhausted_grok_backfill_does_not_run_again_after_a_restart(
    session,
) -> None:
    """Both leases expiring with no result keeps the good list through `_checked`,
    which must count the bound catalog fields as tried so a restart queues nothing."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.XAI,
            kind=SUB,
            label="grok",
            secret_ref="file:A",
            fingerprint="A",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="grok-build", kind=SUB),
        version="*",
        models=[
            {
                "id": "grok-4.7",
                "harbor_model_name": "xai/grok-4.7",
                "display_name": "Grok 4.7",
                "efforts": [],
                "default_effort": None,
            }
        ],
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    await _legacy_grok_list(session, user_id)

    assert await request_unlisted_groups(session, baked={"grok-build": "*"}) == 1
    # Both claims expire with no result, which is the sweep giving up on the group.
    for _ in range(3):
        await claim_listings(session, lease=timedelta(seconds=-1), limit=5)

    queued_again = await request_unlisted_groups(session, baked={"grok-build": "*"})

    assert queued_again == 0


async def test_a_refused_sign_in_is_marked_unusable_until_it_lists_again(
    session,
) -> None:
    """2026-11-17 (orchestrator): a refused sign-in reads its own failure while its
    group keeps the list, until a listing through it succeeds."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, sign_in=B)
    await _record(
        session, user_id=user_id, sign_in=A, models=[], reason="credential_unusable"
    )
    refused = (await read_listing(session, user_id=user_id, harness="codex")).versions[
        "0.159.3"
    ]["oauth_subscription"]

    await _record(session, user_id=user_id, sign_in=A)

    relisted = (await read_listing(session, user_id=user_id, harness="codex")).versions[
        "0.159.3"
    ]["oauth_subscription"]
    assert (refused["listed_with"], refused["unusable"]) == (str(B), [str(A)])
    assert (relisted["listed_with"], relisted["unusable"]) == (str(A), [])


async def test_a_timed_out_listing_brings_back_no_refusal_a_newer_listing_cleared(
    session,
) -> None:
    """Review finding (2026-11-18): two expired leases at an older release stamped that
    list as the newest try with its own refusals, restoring a refusal cleared since."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, sign_in=B)
    await _record(
        session, user_id=user_id, sign_in=A, models=[], reason="credential_unusable"
    )
    await _record(session, user_id=user_id, sign_in=A, version="0.160.0")
    await _ask(session, user_id=user_id, version="0.159.3")
    for _ in range(3):
        await claim_listings(session, lease=timedelta(seconds=-1), limit=5)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    assert unusable_sign_ins(row.versions, SUB.value) == frozenset()


async def test_a_claim_skips_a_row_another_sweep_holds(isolated_engine) -> None:
    """A claim skips a row another sweep holds."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        user_id = await _user(setup)
        await _ask(setup, user_id=user_id)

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
    await _ask(session, user_id=user_id)
    await claim_listings(session, lease=timedelta(minutes=10), limit=1)
    await session.execute(
        sa.update(UserCliModels).values(updated_at=sa.func.now() - timedelta(days=1))
    )
    await _ask(
        session, user_id=other, kind=KEY, asked=B, harness="claude-code", version="*"
    )

    claims = await claim_listings(session, lease=timedelta(minutes=10), limit=1)

    assert [(claim.harness, claim.kind, claim.asked) for claim in claims] == [
        ("claude-code", KEY, (B,))
    ]
    assert claims[0].user_id == other


async def test_a_claim_locks_only_the_rows_it_can_lease(isolated_engine) -> None:
    """PR 624 review: a sweep with `limit=1` leaves other waiting rows free for the
    next sweep and for `request_listing` while its transaction is open."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        users = [await _user(setup, "lister"), await _user(setup, "lister-2")]
        for user_id in users:
            await _ask(setup, user_id=user_id)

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
        await _ask(setup, user_id=user_id)
    async with sessions() as holder:
        assert (
            len(await claim_listings(holder, lease=timedelta(minutes=5), limit=1)) == 1
        )
        async with sessions() as writer, writer.begin():
            async with asyncio.timeout(2):
                assert await _ask(
                    writer, user_id=user_id, asked=B, harness="claude-code", version="*"
                )
        await holder.rollback()


async def test_a_claim_drops_a_request_an_older_release_queued_per_sign_in(
    session,
) -> None:
    """A request queued before the group migration names a sign-in, not a group; a
    claim drops it, and the consumer's start pass queues any group left unlisted."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id, kind=KEY, asked=B)
    row = await read_listing(session, user_id=user_id, harness="codex")
    older = {
        "credential_id": str(A),
        "version": "0.159.3",
        "requested_at": row.requested[0]["requested_at"],
        "claimed_until": None,
        "attempts": 0,
    }
    row.requested = [older, *row.requested]
    await session.flush()

    claims = await claim_listings(session, lease=timedelta(minutes=5), limit=5)

    assert [(claim.kind, claim.asked) for claim in claims] == [(KEY, (B,))]
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert _asks(row) == [("api_key", [str(B)])]


async def test_dropping_a_group_keeps_the_other_kind(session) -> None:
    """Dropping a group, as when its last sign-in goes, keeps the other kind's lists
    and requests."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, kind=SUB, version="0.159.3")
    await _record(session, user_id=user_id, kind=SUB, version="0.157.1")
    await _record(session, user_id=user_id, kind=KEY, sign_in=B, version="0.159.3")
    await _ask(session, user_id=user_id, kind=SUB, version="0.150.0")
    await _ask(session, user_id=user_id, kind=KEY, asked=B)

    await drop_listing_group(session, user_id=user_id, harness="codex", kind=SUB)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions == {"0.159.3": {"api_key": row.versions["0.159.3"]["api_key"]}}
    assert _asks(row) == [("api_key", [str(B)])]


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


async def test_a_record_past_its_lease_leaves_an_ask_made_meanwhile_queued(
    session,
) -> None:
    """Review (2026-11-18): a run past its lease, whose request a second claim took,
    frees no lease when it records, so an ask made meanwhile is not lost."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id, asked=A)
    [stale] = await claim_listings(session, lease=timedelta(seconds=-1), limit=1)
    [held] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert await _ask(session, user_id=user_id, asked=B)

    await _record(session, user_id=user_id, claim=stale)
    later = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await _record(session, user_id=user_id, claim=held)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (later, _asks(row)) == ([], [("oauth_subscription", [str(B)])])
    assert row.requested[0]["claimed_until"] is None


@pytest.mark.parametrize(
    "lease", [timedelta(0), timedelta(hours=1)], ids=["end", "renew"]
)
async def test_a_claim_past_its_lease_leaves_the_next_claims_lease_alone(
    session, lease
) -> None:
    """Review (2026-11-18): ending or renewing a lease acts only on the request its
    claim still holds, so a run past its lease leaves a newer claim's lease alone."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id)
    [stale] = await claim_listings(session, lease=timedelta(seconds=-1), limit=1)
    await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    row = await read_listing(session, user_id=user_id, harness="codex")
    held = copy.deepcopy(row.requested)

    await renew_listing_lease(session, claim=stale, lease=lease)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == held


@pytest.mark.parametrize(
    ("sign_in", "models", "reason"),
    [
        (A, [], "provider_unavailable"),
        (B, [], "credential_unusable"),
        (A, MODELS[:1], None),
    ],
    ids=["a-failure", "a-refusal-of-its-lister", "an-older-list"],
)
async def test_a_claim_past_its_lease_stores_nothing_over_the_next_claims_list(
    session, sign_in, models, reason
) -> None:
    """Review (2026-11-18): once a second claim took the request and stored its list,
    the first claim's late failure, refusal or older list changes none of it."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id)
    [stale] = await claim_listings(session, lease=timedelta(seconds=-1), limit=1)
    [held] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await _record(session, user_id=user_id, sign_in=B, claim=held)
    row = await read_listing(session, user_id=user_id, harness="codex")
    stored = copy.deepcopy(row.versions)

    await _record(
        session,
        user_id=user_id,
        sign_in=sign_in,
        models=models,
        reason=reason,
        claim=stale,
    )

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions == stored


# Review finding declined (PR 2342): this module's length is no defect. No repo rule
# limits a test module's lines, and this case uses the module's own helpers beside the
# cases it extends; a split is its own refactor, not part of a behaviour fix.
async def test_an_older_releases_spent_request_joins_the_groups_waiting_one(
    session,
) -> None:
    """A per-sign-in request whose two leases ran out stays a request of its own,
    then times out over the group's real failure."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
            label=str(A),
            secret_ref=f"file:{A}",
            fingerprint=str(A),
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    session.add(
        UserCliModels(
            user_id=user_id,
            harness="codex",
            requested=[
                {
                    "credential_id": str(A),
                    "version": "0.159.2",
                    "requested_at": "2026-11-17T22:00:00+00:00",
                    "claimed_until": "2026-11-17T22:20:00+00:00",
                    "attempts": 2,
                },
                {
                    "kind": "api_key",
                    "asked": [],
                    "version": "0.159.3",
                    "requested_at": "2026-11-17T23:01:00+00:00",
                    "claimed_until": None,
                    "attempts": 0,
                },
            ],
        )
    )
    await session.flush()

    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await _record(
        session, user_id=user_id, kind=KEY, reason="provider_unavailable", claim=claim
    )
    later = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert (claim.asked, later) == ((A,), [])
    assert len(row.requested) == 1
    assert row.requested[0]["last_failure"] == "provider_unavailable"
    from ge_api.services.user_cli_models import renew_listing_lease

    await renew_listing_lease(session, claim=claim, lease=timedelta(seconds=-1))
    [retry] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await _record(
        session, user_id=user_id, kind=KEY, reason="provider_unavailable", claim=retry
    )
    await renew_listing_lease(session, claim=retry, lease=timedelta(seconds=-1))
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    reasons = {
        version: groups["api_key"]["reason"] for version, groups in row.versions.items()
    }
    assert reasons == {"0.159.3": "provider_unavailable"}


async def test_a_transient_failure_that_keeps_a_good_list_retains_prior_refusals(
    session,
) -> None:
    """A later transient failure for another key keeps both the good list and earlier
    refusals in `unusable` via `_checked`."""
    user_id = await _user(session)
    await _record(session, user_id=user_id, sign_in=B)
    await _record(
        session, user_id=user_id, sign_in=A, models=[], reason="credential_unusable"
    )
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness="codex", kind=SUB),
        version="0.159.3",
        models=[],
        reason="provider_unavailable",
        reported_version=None,
        listed_with=None,
        refused=[],
    )

    row = await read_listing(session, user_id=user_id, harness="codex")
    entry = row.versions["0.159.3"]["oauth_subscription"]
    assert entry["models"] == MODELS
    assert entry["listed_with"] == str(B)
    assert unusable_sign_ins(row.versions, SUB.value) == frozenset({str(A)})


def test_anthropic_listing_groups_follow_harness_lock_order() -> None:
    """A refresh takes the same ordered group locks as revocation and startup."""
    rows = listing_groups(CredentialProvider.ANTHROPIC, KEY)
    assert [row.harness or row.id for row in rows] == ["anthropic", "claude-code"]


async def test_a_direct_list_invalidates_an_older_claim(session) -> None:
    """A late worker cannot overwrite a list stored after its lease was taken."""
    user_id = await _user(session)
    await _ask(session, user_id=user_id, kind=KEY, asked=A)
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await _record(session, user_id=user_id, kind=KEY, sign_in=B, models=MODELS[:1])
    row = await read_listing(session, user_id=user_id, harness="codex")
    direct = copy.deepcopy(row.versions)

    await _record(session, user_id=user_id, kind=KEY, sign_in=A, claim=claim)

    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions == direct
    assert row.requested == []
