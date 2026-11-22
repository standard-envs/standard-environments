"""Startup recovery uses the newest attempt applicable to the baked CLI release."""

from datetime import UTC, datetime, timedelta

import pytest
from test_user_cli_models import KEY, MODELS, A, B, _ask, _record, _user

from ge_api.db.tables import UserCredential
from ge_api.services.user_cli_models import (
    claim_listings,
    read_listing,
    renew_listing_lease,
    request_unlisted_groups,
)
from ge_core.models.credential import CredentialProvider


async def _live_user(session) -> str:
    """Create a user with a live key in the shared Codex listing group."""
    user_id = await _user(session)
    session.add(
        UserCredential(
            credential_id=A,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=KEY,
            label="versioned listing",
            secret_ref="file:versioned-listing",
            fingerprint="versioned-listing",
            hint="sk-…",
            is_default=False,
            created_at=datetime.now(UTC),
        )
    )
    return user_id


async def test_a_historical_check_cannot_hide_a_newer_retryable_attempt(session):
    """A failed old list cannot stop startup recovering the newer list's timeout."""
    user_id = await _live_user(session)
    await _record(session, user_id=user_id, kind=KEY)
    await _record(
        session,
        user_id=user_id,
        kind=KEY,
        version="0.160.0",
        models=[],
        reason="invalid_response",
    )
    await _record(session, user_id=user_id, kind=KEY, version="0.160.0")
    await _ask(session, user_id=user_id, kind=KEY, version="0.160.0")
    for _ in range(2):
        [claim] = await claim_listings(session, lease=timedelta(minutes=5), limit=1)
        await _record(
            session,
            user_id=user_id,
            kind=KEY,
            version="0.160.0",
            models=[],
            reason="provider_timeout",
            claim=claim,
        )
        await renew_listing_lease(session, claim=claim, lease=timedelta(seconds=-1))
    assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.requested == []
    assert row.versions["0.159.3"][KEY.value]["checked_reason"] == "invalid_response"
    assert row.versions["0.160.0"][KEY.value]["checked_reason"] == "provider_timeout"
    assert row.versions["0.160.0"][KEY.value]["models"] == MODELS

    assert await request_unlisted_groups(session, baked={"codex": "0.160.0"}) == 1
    assert [request["version"] for request in row.requested] == ["0.160.0"]


async def test_a_check_at_another_release_does_not_replace_a_successful_try(session):
    """A newer release's timeout does not make startup retry a listed old release."""
    user_id = await _live_user(session)
    await _record(session, user_id=user_id, kind=KEY, version="0.160.0")
    await _record(
        session,
        user_id=user_id,
        kind=KEY,
        version="0.161.0",
        models=[],
        reason="provider_timeout",
    )
    row = await read_listing(session, user_id=user_id, harness="codex")
    assert row.versions["0.160.0"][KEY.value]["checked_version"] == "0.161.0"
    assert row.versions["0.160.0"][KEY.value]["models"] == MODELS

    assert await request_unlisted_groups(session, baked={"codex": "0.160.0"}) == 0
    assert row.requested == []
    assert await request_unlisted_groups(session, baked={"codex": "0.161.0"}) == 1


@pytest.mark.parametrize("untried_peer", [True, False])
async def test_a_kept_lists_refusal_must_cover_every_live_sign_in(
    session, untried_peer
):
    """A kept list's refusal covers no peer whose claims returned nothing."""
    user_id = await _live_user(session)
    await _record(session, user_id=user_id, kind=KEY)
    await _record(
        session, user_id=user_id, kind=KEY, models=[], reason="credential_unusable"
    )
    if untried_peer:
        session.add(
            UserCredential(
                credential_id=B,
                user_id=user_id,
                provider=CredentialProvider.OPENAI,
                kind=KEY,
                label="untried peer",
                secret_ref="file:untried-peer",
                fingerprint="untried-peer",
                hint="sk-…",
                is_default=False,
                created_at=datetime.now(UTC),
            )
        )
        await _ask(session, user_id=user_id, kind=KEY, asked=B)
        for _ in range(2):
            [claim] = await claim_listings(
                session, lease=timedelta(seconds=-1), limit=1
            )
        assert claim.attempts == 2
        assert await claim_listings(session, lease=timedelta(minutes=5), limit=1) == []
    row = await read_listing(session, user_id=user_id, harness="codex")
    entry = row.versions["0.159.3"][KEY.value]
    assert row.requested == []
    assert entry["models"] == MODELS
    assert entry["reason"] is None
    assert entry["checked_reason"] == "credential_unusable"
    assert entry["unusable"] == [str(A)]

    queued = await request_unlisted_groups(session, baked={"codex": "0.159.3"})
    assert queued == int(untried_peer)
