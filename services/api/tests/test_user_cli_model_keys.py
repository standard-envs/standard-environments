"""`user_cli_models` for a direct API-key row: each key of one user keeps its own list,
request and refusal on the one row (T14b), where a CLI row keeps one per kind."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import User, UserCredential
from ge_api.services.model_catalogs import user_listed_catalog
from ge_api.services.user_cli_models import (
    ListingGroup,
    claim_listings,
    drop_listing_group,
    forget_sign_in,
    listing_sign_in,
    read_listing,
    record_listing,
    request_listing,
    request_sign_in_listings,
    request_unlisted_groups,
)
from ge_core.cli_listing import listing_provider_id
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.user import Role

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
KEY = CredentialKind.API_KEY
OPENAI = "openai"
MODELS = [
    {
        "id": "gpt-6.1-sol",
        "harbor_model_name": "openai/gpt-6.1-sol",
        "display_name": "GPT-6.1-Sol",
        "efforts": ["low"],
        "default_effort": "low",
    },
    {
        "id": "gpt-6-astra",
        "harbor_model_name": "openai/gpt-6-astra",
        "display_name": "GPT-6-Astra",
        "efforts": ["low"],
        "default_effort": "low",
    },
]


def _own(user_id: str, key: UUID) -> ListingGroup:
    """The group of the one OpenAI key `key`, which the direct row lists on its own."""
    return ListingGroup(user_id=user_id, harness=OPENAI, kind=KEY, sign_in=key)


async def _user(session: AsyncSession) -> str:
    """Insert a contributor and return its id."""
    session.add(User(user_id="lister", role=Role.CONTRIBUTOR))
    await session.flush()
    return "lister"


async def _key(session: AsyncSession, user_id: str, key: UUID) -> None:
    """Insert `key` as a live OpenAI API key of the user."""
    session.add(
        UserCredential(
            credential_id=key,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
            label=str(key),
            secret_ref=f"file:{key}",
            fingerprint=str(key),
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()


async def _list(
    session: AsyncSession,
    user_id: str,
    key: UUID,
    models: list[dict] | None = None,
    *,
    refused: bool = False,
) -> None:
    """Store `key`'s listing as the sweep does: a good list names its lister, and a
    refusal marks the key unusable."""
    await record_listing(
        session,
        group=_own(user_id, key),
        version="*",
        models=[] if refused else MODELS if models is None else models,
        reason="credential_unusable" if refused else None,
        reported_version=None,
        listed_with=None if refused else key,
        refused=[key] if refused else [],
    )


async def _ask(session: AsyncSession, user_id: str, key: UUID) -> bool:
    """Ask for a listing of the one key `key`."""
    return await request_listing(
        session,
        user_id=user_id,
        harness=OPENAI,
        kind=KEY,
        version="*",
        asked=key,
        sign_in=key,
    )


async def test_two_keys_of_a_direct_row_keep_their_own_lists(session) -> None:
    """Two OpenAI keys list different models: each is stored under its own id, and
    neither listing replaces the other."""
    user_id = await _user(session)
    await _list(session, user_id, A, MODELS)
    await _list(session, user_id, B, MODELS[:1])

    row = await read_listing(session, user_id=user_id, harness=OPENAI)

    assert row is not None
    assert {key: e["models"] for key, e in row.versions["*"].items()} == {
        str(A): MODELS,
        str(B): MODELS[:1],
    }
    assert row.versions["*"][str(B)]["listed_with"] == str(B)


async def test_asking_for_a_direct_key_queues_that_key_alone(session) -> None:
    """Each key has its own request; a repeated ask waits once."""
    user_id = await _user(session)

    asked = [await _ask(session, user_id, key) for key in (A, B, A)]

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert asked == [True, True, False]
    assert [(r["sign_in"], r["asked"]) for r in row.requested] == [
        (str(A), [str(A)]),
        (str(B), [str(B)]),
    ]


async def test_a_claim_of_a_direct_key_lists_it_and_drops_only_its_request(
    session,
) -> None:
    """The claim names the key it lists, and the record of its list leaves the other
    key's request queued."""
    user_id = await _user(session)
    await _ask(session, user_id, A)
    await _ask(session, user_id, B)
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    await record_listing(
        session,
        group=claim,
        version="*",
        models=MODELS,
        reason=None,
        reported_version=None,
        listed_with=claim.sign_in,
    )

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert claim.sign_in == A
    assert [request["sign_in"] for request in row.requested] == [str(B)]
    assert set(row.versions["*"]) == {str(A)}


async def test_a_refusal_of_one_direct_key_leaves_the_other_keys_list(session) -> None:
    """A key its provider refused is marked in its own entry; the other key's list is
    untouched, and the refused key keeps the list it had."""
    user_id = await _user(session)
    await _list(session, user_id, A)
    await _list(session, user_id, B, MODELS[:1])
    before = (await read_listing(session, user_id=user_id, harness=OPENAI)).versions
    other = before["*"][str(B)]

    await _list(session, user_id, A, refused=True)

    after = (await read_listing(session, user_id=user_id, harness=OPENAI)).versions
    assert after["*"][str(A)]["unusable"] == [str(A)]
    assert after["*"][str(A)]["models"] == MODELS
    assert after["*"][str(B)] == other


async def test_dropping_a_direct_key_keeps_the_others(session) -> None:
    """A key with no live sign-in loses its list and request; the other key's stay."""
    user_id = await _user(session)
    await _key(session, user_id, B)
    await _list(session, user_id, A)
    await _list(session, user_id, B, MODELS[:1])
    await _ask(session, user_id, A)
    await _ask(session, user_id, B)

    await drop_listing_group(
        session, user_id=user_id, harness=OPENAI, kind=KEY, sign_in=A
    )

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert set(row.versions["*"]) == {str(B)}
    assert [request["sign_in"] for request in row.requested] == [str(B)]


async def test_a_live_direct_key_is_not_dropped(session) -> None:
    """The recheck under the row's lock keeps a key that went live after the sweep's
    first look."""
    user_id = await _user(session)
    await _key(session, user_id, A)
    await _list(session, user_id, A)

    await drop_listing_group(
        session, user_id=user_id, harness=OPENAI, kind=KEY, sign_in=A
    )

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert set(row.versions["*"]) == {str(A)}


async def test_revoking_a_direct_key_forgets_only_its_list(session) -> None:
    """A revoked key's list and request go; the user's other key keeps both."""
    user_id = await _user(session)
    await _key(session, user_id, A)
    await _key(session, user_id, B)
    await _list(session, user_id, A)
    await _list(session, user_id, B, MODELS[:1])
    await _ask(session, user_id, A)
    await _ask(session, user_id, B)
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == A)
        .values(revoked_at=datetime.now(UTC))
    )
    await session.flush()

    await forget_sign_in(
        session,
        user_id=user_id,
        credential_id=A,
        provider=CredentialProvider.OPENAI,
        kind=KEY,
    )

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert set(row.versions["*"]) == {str(B)}
    assert [request["sign_in"] for request in row.requested] == [str(B)]


async def test_replacing_a_direct_key_clears_its_refusal_and_keeps_its_list(
    session,
) -> None:
    """A replaced key reads its old list until the listing it queues lands, and is no
    longer marked refused."""
    user_id = await _user(session)
    await _key(session, user_id, A)
    await _list(session, user_id, A)
    await _list(session, user_id, A, refused=True)

    await forget_sign_in(
        session,
        user_id=user_id,
        credential_id=A,
        provider=CredentialProvider.OPENAI,
        kind=KEY,
    )

    entry = (await read_listing(session, user_id=user_id, harness=OPENAI)).versions[
        "*"
    ][str(A)]
    assert (entry["models"], entry["unusable"]) == (MODELS, [])


async def test_a_sign_in_event_queues_its_own_key_on_the_direct_row(session) -> None:
    """Adding or refreshing a key queues that key's request on the direct row, one per
    key, so the sweep lists each with its own secret."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
        await request_sign_in_listings(
            session,
            user_id=user_id,
            credential_id=key,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
        )

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert [(r["sign_in"], r["asked"]) for r in row.requested] == [
        (str(A), [str(A)]),
        (str(B), [str(B)]),
    ]


async def test_the_start_pass_queues_each_unlisted_direct_key_once(session) -> None:
    """After a deploy, a key with no list is queued on its own and a listed key is
    not; a second pass queues nothing."""
    user_id = await _user(session)
    await _key(session, user_id, A)
    await _key(session, user_id, B)
    await _list(session, user_id, A)

    queued = await request_unlisted_groups(session, baked={OPENAI: "*"})
    again = await request_unlisted_groups(session, baked={OPENAI: "*"})

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert (queued, again) == (1, 0)
    assert [request["sign_in"] for request in row.requested] == [str(B)]


async def test_an_old_kind_only_request_after_start_lists_each_key(session) -> None:
    """An old worker's kind-wide request is not lost after the new start pass."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
        await _list(session, user_id, key)
    assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 0
    other_key = UUID("fbf21303-0000-4000-8000-00000000000c")
    session.add(User(user_id="another-user", role=Role.CONTRIBUTOR))
    await session.flush()
    await _key(session, "another-user", other_key)
    assert await request_listing(
        session, user_id=user_id, harness=OPENAI, kind=KEY, version="*"
    )

    claims = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert len(claims) == 1 and claims[0].sign_in in {A, B}
    assert {request["sign_in"] for request in row.requested} == {str(A), str(B)}


@pytest.mark.parametrize("all_keys", [False, True])
@pytest.mark.parametrize("peer", [False, True])
async def test_a_new_listing_trims_only_its_key_from_an_old_request(
    session, all_keys, peer
) -> None:
    """A completed key leaves an old request only when another key still needs it."""
    user_id = await _user(session)
    for key in (A, B) if peer else (A,):
        await _key(session, user_id, key)
        if all_keys:
            continue
        await request_listing(
            session, user_id=user_id, harness=OPENAI, kind=KEY, version="*", asked=key
        )
    if all_keys:
        await request_listing(
            session, user_id=user_id, harness=OPENAI, kind=KEY, version="*"
        )

    await _list(session, user_id, A)

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert [request["asked"] for request in row.requested] == (
        [[str(B)]] if peer else []
    )
    claims = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    if peer:
        assert len(claims) == 1 and claims[0].sign_in == B
        await record_listing(
            session,
            group=claims[0],
            version="*",
            models=MODELS,
            reason=None,
            reported_version=None,
            listed_with=B,
        )
        claims = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert claims == []


@pytest.mark.parametrize("all_keys", [False, True])
async def test_old_kind_refresh_marks_only_its_asked_keys_pending(session, all_keys):
    """An old writer's refresh is visible as pending before the new worker claims it."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
        await _list(session, user_id, key, refused=True)
    await request_listing(
        session,
        user_id=user_id,
        harness=OPENAI,
        kind=KEY,
        version="*",
        asked=None if all_keys else A,
    )
    first = await session.get(UserCredential, A)
    second = await session.get(UserCredential, B)
    first_catalog = await user_listed_catalog(
        session, MODEL_PROVIDERS[OPENAI], first, version=None
    )
    second_catalog = await user_listed_catalog(
        session, MODEL_PROVIDERS[OPENAI], second, version=None
    )
    assert first_catalog.reason == "listing"
    assert second_catalog.reason == ("listing" if all_keys else "credential_unusable")


async def test_legacy_key_request_does_not_merge_into_a_different_key(session):
    """A legacy refresh for B survives a newer per-key request for A."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
    await _ask(session, user_id, A)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    row.requested = [
        *row.requested,
        {
            "credential_id": str(B),
            "version": "*",
            "requested_at": datetime.now(UTC).isoformat(),
            "claimed_until": None,
            "attempts": 0,
        },
    ]
    await session.flush()

    [first] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert first.sign_in == A
    await record_listing(
        session,
        group=first,
        version="*",
        models=MODELS,
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    [second] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert second.sign_in == B


@pytest.mark.parametrize("old_request", ["all", "named", "per_sign_in"])
async def test_start_pass_does_not_duplicate_an_old_pending_request(
    session, old_request
):
    """Old all-key, named-group and per-sign-in requests cover their actual keys."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
    if old_request == "per_sign_in":
        await _ask(session, user_id, A)
        row = await read_listing(session, user_id=user_id, harness=OPENAI)
        row.requested = [
            {
                "credential_id": str(A),
                "version": "*",
                "requested_at": row.requested[0]["requested_at"],
                "claimed_until": None,
                "attempts": 0,
            }
        ]
        await session.flush()
    else:
        assert await request_listing(
            session,
            user_id=user_id,
            harness=OPENAI,
            kind=KEY,
            version="*",
            asked=A if old_request == "named" else None,
        )
    queued = await request_unlisted_groups(session, baked={OPENAI: "*"})
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert queued == (0 if old_request == "all" else 1)
    new_keys = [request["sign_in"] for request in row.requested if "sign_in" in request]
    assert new_keys == ([] if old_request == "all" else [str(B)])


async def test_legacy_key_does_not_narrow_an_old_all_keys_request(session):
    """Combining old asks must not turn a request for all keys into one for B."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
    await request_listing(
        session, user_id=user_id, harness=OPENAI, kind=KEY, version="*"
    )
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    row.requested = [
        *row.requested,
        {
            "credential_id": str(B),
            "version": "*",
            "requested_at": datetime.now(UTC).isoformat(),
            "claimed_until": None,
            "attempts": 0,
        },
    ]
    await session.flush()
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert claim.sign_in in {A, B}
    assert {request["sign_in"] for request in row.requested} == {str(A), str(B)}


async def test_an_old_writer_adds_a_second_key_to_a_new_request(session):
    """A kind-only writer's second ask survives on a per-key request."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
    await _ask(session, user_id, A)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    row.requested = [{**row.requested[0], "asked": [str(A), str(B)]}]
    await session.flush()
    assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 0
    [first] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert first.sign_in == A
    await record_listing(
        session,
        group=first,
        version="*",
        models=MODELS,
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    [second] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert second.sign_in == B


async def test_start_pass_requeues_keys_whose_old_worker_wrote_a_newer_kind_list(
    session,
):
    """An old worker's completed refresh is not lost behind an older per-key list."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
        await _list(session, user_id, key)
    await _ask(session, user_id, A)
    await record_listing(
        session,
        group=ListingGroup(user_id=user_id, harness=OPENAI, kind=KEY),
        version="*",
        models=MODELS[:1],
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    row.requested = []  # The outgoing worker completed its kind-wide claim.
    await session.flush()
    await _list(session, user_id, B)  # B already has a newer per-key result.

    assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 1
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert [request["sign_in"] for request in row.requested] == [str(A)]
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert claim.sign_in == A
    await record_listing(
        session,
        group=claim,
        version="*",
        models=MODELS[:1],
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 0


async def test_a_queued_per_key_refresh_only_marks_its_own_refusal_pending(session):
    """The current request shape changes only the selected refused key to pending."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
        await _list(session, user_id, key, refused=True)
    await _ask(session, user_id, A)
    first = await session.get(UserCredential, A)
    second = await session.get(UserCredential, B)
    a = await user_listed_catalog(session, MODEL_PROVIDERS[OPENAI], first, version=None)
    b = await user_listed_catalog(
        session, MODEL_PROVIDERS[OPENAI], second, version=None
    )
    assert a.reason == "listing"
    assert b.reason == "credential_unusable"


@pytest.mark.parametrize("action", ["revoke", "store"])
@pytest.mark.parametrize("leased", [False, True])
async def test_removing_a_key_preserves_other_keys_in_a_mixed_request(
    session, action, leased
):
    """A legacy writer's extra ask survives its primary key's revoke or store."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
    await _ask(session, user_id, A)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    row.requested = [
        {
            **row.requested[0],
            "asked": [str(A), str(B)],
            "claimed_until": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
            if leased
            else None,
            "attempts": 1 if leased else 0,
        }
    ]
    await session.flush()
    if action == "revoke":
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == A)
            .values(revoked_at=datetime.now(UTC))
        )
        await forget_sign_in(
            session,
            user_id=user_id,
            credential_id=A,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
        )
    else:
        await _list(session, user_id, A)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert len(row.requested) == 1
    [pending] = row.requested
    assert pending["sign_in"] == str(B)
    assert pending["asked"] == [str(B)]
    assert pending["claimed_until"] is None and pending["attempts"] == 0
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    assert claim.sign_in == B


# Review (PR 2594): these retries share the per-key row and credential fixtures;
# the repository has no test-file line limit.
@pytest.mark.parametrize(
    "provider_id", ["anthropic", "cheaperinference", "deepseek", "google", "openai"]
)
@pytest.mark.parametrize("outcome", ["rate_limit", "timeout"])
async def test_a_transient_provider_result_keeps_a_replaced_keys_list(
    session, tmp_path, provider_id, outcome
):
    """Each direct provider keeps the prior key's list after a timeout or 429."""
    import httpx

    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.cli_listing import list_models_api

    user_id = await _user(session)
    provider = MODEL_PROVIDERS[provider_id]
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=provider.credential_provider,
            kind=KEY,
            label="replacement",
            secret_ref="file:replacement",
            fingerprint="replacement",
            hint="test",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    group = ListingGroup(user_id=user_id, harness=provider_id, kind=KEY, sign_in=A)
    old_model = {
        "id": "sample-model",
        "harbor_model_name": f"{provider_id}/sample-model",
        "display_name": "sample-model",
        "efforts": [],
        "default_effort": None,
    }
    await record_listing(
        session,
        group=group,
        version="*",
        models=[old_model],
        reason=None,
        reported_version=None,
        listed_with=A,
    )
    await forget_sign_in(
        session,
        user_id=user_id,
        credential_id=A,
        provider=provider.credential_provider,
        kind=KEY,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a 429 or a genuine HTTP timeout from this provider's adapter."""
        if outcome == "timeout":
            raise httpx.ReadTimeout("test timeout", request=request)
        return httpx.Response(429)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        listed = await list_models_api(
            provider,
            secret="test-api-key",
            kind=KEY,
            credential_id=A,
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=client,
        )
    assert listed.reason == (
        "provider_timeout" if outcome == "timeout" else "provider_rate_limited"
    )
    await record_listing(
        session,
        group=group,
        version="*",
        models=[],
        reason=listed.reason.value,
        reported_version=None,
    )
    row = await read_listing(session, user_id=user_id, harness=provider_id)
    entry = row.versions["*"][str(A)]
    assert entry["models"] == [old_model]
    assert entry["replacement_pending"] is True


async def test_an_oversized_replacement_result_keeps_the_stored_list(session):
    """An oversized replacement response retains the old models and its peer."""
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
        await _list(session, user_id, key, MODELS if key == A else MODELS[:1])
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    peer = row.versions["*"][str(B)].copy()
    await forget_sign_in(
        session,
        user_id=user_id,
        credential_id=A,
        provider=CredentialProvider.OPENAI,
        kind=KEY,
    )
    await _ask(session, user_id, A)
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)

    await record_listing(
        session,
        group=claim,
        version="*",
        models=[],
        reason=CatalogUnavailableReason.RESPONSE_TOO_LARGE.value,
        reported_version=None,
    )

    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    entry = row.versions["*"][str(A)]
    assert entry["models"] == MODELS
    assert entry["replacement_pending"] is True
    assert row.versions["*"][str(B)] == peer
    assert row.requested == []


def test_every_catalog_unavailability_reason_declares_transience():
    """Adding a status requires choosing whether it is a transient failure."""
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    assert all(
        type(vars(reason).get("_transient")) is bool
        and type(vars(reason).get("_retryable")) is bool
        for reason in CatalogUnavailableReason
    )


@pytest.mark.parametrize("old_shape", ["named", "all", "per_sign_in"])
async def test_refresh_does_not_duplicate_an_old_waiting_key(session, old_shape):
    """Refresh joins a waiting old request and each covered key is listed once."""
    user_id = await _user(session)
    await _key(session, user_id, A)
    await _key(session, user_id, B)
    await _ask(session, user_id, A)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    old = row.requested[0]
    if old_shape == "per_sign_in":
        old = {
            "credential_id": str(A),
            "version": "*",
            "requested_at": old["requested_at"],
            "claimed_until": None,
            "attempts": 0,
        }
    else:
        old = {key: value for key, value in old.items() if key != "sign_in"}
        old["asked"] = [] if old_shape == "all" else [str(A), str(B)]
    row.requested = [old]
    await session.flush()
    assert await _ask(session, user_id, A) is False
    claimed = []
    while claims := await claim_listings(session, lease=timedelta(minutes=5), limit=1):
        [claim] = claims
        claimed.append(claim.sign_in)
        await record_listing(
            session,
            group=claim,
            version="*",
            models=MODELS,
            reason=None,
            reported_version=None,
            listed_with=claim.sign_in,
        )
    assert claimed.count(A) == 1
    assert claimed.count(B) == (0 if old_shape == "per_sign_in" else 1)


@pytest.mark.parametrize("already_listed", [False, True])
async def test_exhausted_direct_key_keeps_peer_and_is_not_requeued(
    session, already_listed
):
    """An expired direct-key claim updates its key and leaves its peer untouched."""
    user_id = await _user(session)
    for key in (A, B):
        await _key(session, user_id, key)
    if already_listed:
        await _list(session, user_id, A)
    await _list(session, user_id, B, MODELS[:1])
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    peer = row.versions["*"][str(B)].copy()
    await _ask(session, user_id, A)
    for attempt in (1, 2):
        [claim] = await claim_listings(session, lease=timedelta(seconds=-1), limit=1)
        assert claim.sign_in == A and claim.attempts == attempt
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert row.requested == []
    assert row.versions["*"][str(B)] == peer
    assert "api_key" not in row.versions["*"]
    own = row.versions["*"][str(A)]
    if already_listed:
        assert own["models"] == MODELS and own["checked_at"]
    else:
        assert own["models"] == [] and own["reason"] == "listing_timed_out"
    assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 0


async def test_refresh_queues_key_not_covered_by_old_waiting_request(session):
    """An old request for B does not swallow a new refresh for A."""
    user_id = await _user(session)
    await _key(session, user_id, A)
    await _key(session, user_id, B)
    await _ask(session, user_id, B)
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    row.requested = [
        {key: value for key, value in row.requested[0].items() if key != "sign_in"}
    ]
    await session.flush()
    assert await _ask(session, user_id, A) is True
    claimed = []
    while claims := await claim_listings(session, lease=timedelta(minutes=5), limit=1):
        [claim] = claims
        claimed.append(claim.sign_in)
        await record_listing(
            session,
            group=claim,
            version="*",
            models=MODELS,
            reason=None,
            reported_version=None,
            listed_with=claim.sign_in,
        )
    assert set(claimed) == {A, B}
    assert len(claimed) == 2


@pytest.mark.parametrize(
    "provider_id", ["anthropic", "cheaperinference", "deepseek", "google", "openai"]
)
async def test_every_direct_key_keeps_provider_failure_during_retry_and_giveup(
    session, provider_id
):
    """Every direct key exposes the failure during both claims and after give-up."""
    from ge_api.services.user_cli_models import renew_listing_lease

    provider = MODEL_PROVIDERS[provider_id]
    user_id = await _user(session)
    credential = UserCredential(
        credential_id=A,
        user_id=user_id,
        provider=provider.credential_provider,
        kind=KEY,
        label="retry key",
        secret_ref="file:retry-key",
        fingerprint="retry-key",
        hint="test",
        is_default=False,
        created_at=datetime.now(UTC),
    )
    session.add(credential)
    await session.flush()
    await request_listing(
        session,
        user_id=user_id,
        harness=provider_id,
        kind=KEY,
        version="*",
        asked=A,
        sign_in=A,
    )
    for attempt in (1, 2):
        [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
        assert claim.attempts == attempt
        await record_listing(
            session,
            group=claim,
            version="*",
            models=[],
            reason="provider_unavailable",
            reported_version=None,
        )
        catalog = await user_listed_catalog(session, provider, credential, version=None)
        assert catalog.reason == "provider_unavailable"
        assert catalog.models == ()
        await renew_listing_lease(session, claim=claim, lease=timedelta(seconds=-1))
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
    row = await read_listing(session, user_id=user_id, harness=provider_id)
    assert row.requested == []
    catalog = await user_listed_catalog(session, provider, credential, version=None)
    assert catalog.reason == "provider_unavailable"
    assert catalog.models == ()


@pytest.mark.parametrize(
    ("reason", "retryable"),
    [
        ("credential_unusable", False),
        ("harbor_unavailable", True),
        ("provider_timeout", True),
        ("provider_rate_limited", True),
        ("provider_unavailable", True),
        ("invalid_response", False),
        ("response_too_large", False),
        ("connector_replaced", True),
        ("cache_expired", True),
        ("platform_key_missing", False),
        ("listing_unsupported", False),
        ("platform_key_unusable", False),
        ("listing", False),
        ("listing_timed_out", False),
    ],
)
async def test_status_controls_retry_and_restart_recovery(session, reason, retryable):
    """Only retryable outcomes keep a claim and recover in the startup pass."""
    from ge_api.services.user_cli_models import renew_listing_lease

    user_id = await _user(session)
    await _key(session, user_id, A)
    await _ask(session, user_id, A)
    [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await record_listing(
        session,
        group=claim,
        version="*",
        models=[],
        reason=reason,
        reported_version=None,
        refused=[A] if reason == "credential_unusable" else [],
    )
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert bool(row.requested) is retryable
    if retryable:
        assert row.requested[0]["last_failure"] == reason
        credential = await session.get(UserCredential, A)
        catalog = await user_listed_catalog(
            session, MODEL_PROVIDERS[OPENAI], credential, version=None
        )
        assert catalog.reason == reason
        assert catalog.models == ()
        await renew_listing_lease(session, claim=claim, lease=timedelta(seconds=-1))
        [second] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
        await record_listing(
            session,
            group=second,
            version="*",
            models=[],
            reason=reason,
            reported_version=None,
        )
        await renew_listing_lease(session, claim=second, lease=timedelta(seconds=-1))
        assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
        row = await read_listing(session, user_id=user_id, harness=OPENAI)
        assert row.versions["*"][str(A)]["reason"] == reason
        assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 1
    else:
        assert await request_unlisted_groups(session, baked={OPENAI: "*"}) == 0


async def test_a_crashed_retry_keeps_the_last_failure_with_its_saved_list(session):
    """An expired second claim cannot erase the last returned failure status."""
    from ge_api.services.user_cli_models import renew_listing_lease

    user_id = await _user(session)
    await _key(session, user_id, A)
    await _list(session, user_id, A)
    await _ask(session, user_id, A)
    [first] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
    await record_listing(
        session,
        group=first,
        version="*",
        models=[],
        reason="provider_timeout",
        reported_version=None,
    )
    await renew_listing_lease(session, claim=first, lease=timedelta(seconds=-1))
    [second] = await claim_listings(session, lease=timedelta(seconds=-1), limit=1)
    assert second.attempts == 2
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
    row = await read_listing(session, user_id=user_id, harness=OPENAI)
    assert row.requested == []
    entry = row.versions["*"][str(A)]
    assert entry["models"] == MODELS
    assert entry["checked_reason"] == "provider_timeout"
    credential = await session.get(UserCredential, A)
    catalog = await user_listed_catalog(
        session, MODEL_PROVIDERS[OPENAI], credential, version=None
    )
    assert catalog.reason == "provider_timeout"
    assert [model.provider_model_id for model in catalog.models] == [
        model["id"] for model in MODELS
    ]


async def test_two_meta_sign_ins_keep_their_own_muse_lists(session) -> None:
    """Meta grants models per account, so each Muse sign-in stores and reads back
    its own list; a second sign-in's listing does not replace the first's."""
    user_id = await _user(session)
    muse = MODEL_PROVIDERS["muse"]
    harness = listing_provider_id(muse)
    kind = CredentialKind.OAUTH_SUBSCRIPTION
    granted = [
        {
            "id": slug,
            "harbor_model_name": f"meta/{slug}",
            "display_name": slug,
            "efforts": ["high"],
            "default_effort": "high",
        }
        for slug in ("muse-spark-1.3", "muse-spark-1.2")
    ]
    lists = {A: granted, B: granted[1:]}
    for key, models in lists.items():
        session.add(
            UserCredential(
                credential_id=key,
                user_id=user_id,
                provider=muse.credential_provider,
                kind=kind,
                label=str(key),
                secret_ref=f"file:{key}",
                fingerprint=str(key),
                hint="test",
                is_default=False,
                created_at=datetime.now(UTC),
            )
        )
        await session.flush()
        group = ListingGroup(
            user_id=user_id,
            harness=harness,
            kind=kind,
            sign_in=listing_sign_in(harness, key),
        )
        await record_listing(
            session,
            group=group,
            version="*",
            models=models,
            reason=None,
            reported_version=None,
            listed_with=key,
        )

    for key, models in lists.items():
        credential = await session.get(UserCredential, key)
        catalog = await user_listed_catalog(session, muse, credential, version=None)
        assert [m.provider_model_id for m in catalog.models] == [
            m["id"] for m in models
        ]
