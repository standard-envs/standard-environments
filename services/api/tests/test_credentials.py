"""The credential vault over HTTP (ticket 101; SPEC 5.3c, 8.4j, R14/R24/R27).

The claim under test is one sentence: **a user can store a credential, a run
can use it, and nothing between those two points can read it back.** Most of
what follows is that sentence's contrapositive -- the specific ways a
credential leaks, each closed and each pinned.

Values here are synthetic strings with real *shape*. Nothing reads a token from
this machine, and no test prints one.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CostAttribution, UserCredential
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialUnusable,
    live_secrets,
    register_credential,
    resolve_for_run,
    revoke_credential,
)
from ge_api.testing import as_user
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.ports.secrets import SecretNotFound

SALT = "test-fingerprint-salt"

FAKE_ANTHROPIC_OAUTH = "sk-ant-oat01-" + "A9x_Kd3" * 8
FAKE_ANTHROPIC_KEY = "sk-ant-api03-" + "Zq7Wm2p" * 8
FAKE_CODEX_AUTH_JSON = json.dumps(
    {
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.c2lnbmF0dXJlXw",
            "access_token": (
                "eyJhbGciOiJSUzI1NiJ9.eyJzY29wZSI6ImZha2UifQ.c2lnbmF0dXJlLXR3bw"
            ),
            "refresh_token": "rt_" + "Qw8Ex2m" * 6,
            "account_id": "00000000-0000-4000-8000-000000000000",
        },
        "auth_mode": "chatgpt",
    }
)


@pytest.fixture(autouse=True)
def secret_store(api_app, tmp_path):
    """The store the app and the direct-service tests both use.

    Autouse and installed onto `app.state.services`, so a test that only takes
    `client` still writes into a temp directory rather than into the checkout's
    `.ge-data/secrets`. A suite that leaves credential material in the working
    tree is a suite that has demonstrated the opposite of what it asserts.
    """
    store = LocalFileSecretStore(tmp_path / "secrets")
    api_app.state.services = dataclasses.replace(api_app.state.services, secrets=store)
    return store


def _body(**overrides) -> dict:
    return {
        "provider": "anthropic",
        "kind": "oauth_subscription",
        "label": "claude-code subscription",
        "secret": FAKE_ANTHROPIC_OAUTH,
    } | overrides


# ── the write-only property ────────────────────────────────────────────────


async def test_secret_is_never_returned(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """POST then GET, and no response body contains the secret.

    Asserted against the raw bytes rather than against a parsed field, because
    the failure this guards is a *new* field somebody adds later -- a check on
    `response.json()["secret"]` passes forever while `debug_value` leaks.
    """
    created = await client.post(
        "/settings/credentials", json=_body(), headers=as_user(users["contributor"])
    )
    assert created.status_code == 201, created.text

    listed = await client.get(
        "/settings/credentials", headers=as_user(users["contributor"])
    )
    one = await client.get(
        f"/settings/credentials/{created.json()['credential_id']}",
        headers=as_user(users["contributor"]),
    )

    for response in (created, listed, one):
        assert FAKE_ANTHROPIC_OAUTH not in response.text
        # Not even a usable prefix. The hint stops at 7 characters plus a tail.
        assert FAKE_ANTHROPIC_OAUTH[:20] not in response.text

    payload = created.json()
    assert payload["hint"].startswith("sk-ant-")
    assert payload["fingerprint"]
    assert payload["credential_source"] == CredentialSource.BYO_OAUTH.value
    assert payload["usable"] is True


async def test_short_credential_is_refused(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """422 naming the scrubber, which is the part that teaches anything.

    SPEC 8.4j: Harbor's scrubber string-replaces sensitive values, so a
    credential of `"1"` corrupts every artifact containing that digit. A
    contributor told "invalid credential" retypes the same thing.
    """
    response = await client.post(
        "/settings/credentials",
        json=_body(secret="1"),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"].lower()
    assert "scrubber" in detail
    assert "8 characters" in detail


async def test_a_long_but_uniform_credential_is_refused(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The length floor alone is not enough: `11111111` clears it."""
    response = await client.post(
        "/settings/credentials",
        json=_body(secret="11111111"),
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 422
    assert "scrubber" in response.json()["detail"].lower()


async def test_the_same_credential_twice_is_a_conflict(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Two live rows for one key leaves nobody able to say which a run used."""
    headers = as_user(users["contributor"])
    first = await client.post("/settings/credentials", json=_body(), headers=headers)
    assert first.status_code == 201

    second = await client.post(
        "/settings/credentials", json=_body(label="a second name"), headers=headers
    )

    assert second.status_code == 409
    assert "already registered" in second.json()["detail"]


async def test_re_registering_after_revocation_is_rotation_not_a_conflict(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The unique index is partial on `revoked_at IS NULL` for exactly this."""
    headers = as_user(users["contributor"])
    created = await client.post("/settings/credentials", json=_body(), headers=headers)
    await client.delete(
        f"/settings/credentials/{created.json()['credential_id']}", headers=headers
    )

    again = await client.post("/settings/credentials", json=_body(), headers=headers)

    assert again.status_code == 201


# ── scoping: admin is deliberately not an exception ────────────────────────


async def test_admin_cannot_read_another_users_secret(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """403, not 200-with-fingerprint.

    Everywhere else in this codebase admin implies every capability, and that
    is right: it stops a role list somebody forgot to extend from producing a
    page admins cannot open. This resource is the exception, because a
    contributor's OAuth token is billed to their card and BYO is only something
    a reasonable person opts into if "an admin can read it" is false.
    """
    created = await client.post(
        "/settings/credentials", json=_body(), headers=as_user(users["contributor"])
    )
    credential_id = created.json()["credential_id"]

    read = await client.get(
        f"/settings/credentials/{credential_id}", headers=as_user(users["admin"])
    )
    revoke = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(users["admin"])
    )

    assert read.status_code == 403, read.text
    assert revoke.status_code == 403, revoke.text
    assert "admin does not imply access" in read.json()["detail"]


async def test_the_list_is_scoped_to_the_caller(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    await client.post(
        "/settings/credentials", json=_body(), headers=as_user(users["contributor"])
    )

    theirs = await client.get(
        "/settings/credentials", headers=as_user(users["contributor"])
    )
    admins = await client.get("/settings/credentials", headers=as_user(users["admin"]))

    assert len(theirs.json()) == 1
    assert admins.json() == []


# ── revocation keeps provenance ────────────────────────────────────────────


async def test_revoked_credential_still_joins(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The reason revocation is a timestamp rather than a delete (D14).

    A delivered trajectory has to stay answerable to "how was this produced?"
    long after the token behind it is dead. So the material goes and the row
    stays, and a `cost_attribution` row still resolves the provider and kind.
    """
    from ge_api.db.tables import Trial

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )
    trial_id = uuid4()
    session.add(
        Trial(
            trial_id=trial_id,
            trial_name="t-1",
            task_name="acme/widget",
            agent_name="claude-code",
            harbor_payload={},
        )
    )
    session.add(
        CostAttribution(
            trial_id=trial_id,
            user_id=users["contributor"],
            credential_id=credential.credential_id,
            credential_source=CredentialSource.BYO_OAUTH,
            cost_usd=0.0,
        )
    )
    await session.flush()

    await revoke_credential(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )

    joined = (
        await session.execute(
            sa.select(UserCredential.provider, UserCredential.kind)
            .join(
                CostAttribution,
                CostAttribution.credential_id == UserCredential.credential_id,
            )
            .where(CostAttribution.trial_id == trial_id)
        )
    ).one()

    assert joined.provider is CredentialProvider.ANTHROPIC
    assert joined.kind is CredentialKind.OAUTH_SUBSCRIPTION
    # And the tier the join reports is still ineligible for delivery.
    assert not is_delivery_eligible(CredentialSource.BYO_OAUTH)


async def test_revocation_destroys_the_material(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """A revoked token that still resolves is a revocation nobody performed."""
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="personal key",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    ref = credential.secret_ref

    await revoke_credential(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )

    with pytest.raises(SecretNotFound):
        await secret_store.get(ref)


# ── the consumption path ───────────────────────────────────────────────────


async def test_resolving_for_a_run_produces_harbors_env(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The vault's whole reason to exist: a run gets env, not a string.

    `resolve_for_run` returns a `CredentialMaterial` -- injectable, with an
    `unset` list -- rather than plaintext, so there is no code path from a
    stored credential to a value a caller could log.
    """
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )

    material = await resolve_for_run(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )

    assert material.env["CLAUDE_CODE_OAUTH_TOKEN"] == FAKE_ANTHROPIC_OAUTH
    assert material.env["CLAUDE_FORCE_OAUTH"] == "1"
    assert "ANTHROPIC_API_KEY" in material.unset
    assert material.source is CredentialSource.BYO_OAUTH
    # Resolution is what "in use" means, so the row records it.
    assert credential.last_used_at is not None


async def test_a_codex_blob_resolves_to_the_apex_verifier_contract(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """`CODEX_AUTH_JSON_B64` is declared by tasks that already exist.

    The apex corpus threads it through `[verifier.env]`, so matching that name
    is a contract with 480 bundles rather than a naming preference.
    """
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex auth.json",
        secret=FAKE_CODEX_AUTH_JSON,
        salt=SALT,
    )

    material = await resolve_for_run(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )

    assert "CODEX_AUTH_JSON_B64" in material.env
    assert material.env["CODEX_FORCE_AUTH_JSON"] == "1"
    assert "OPENAI_API_KEY" in material.unset


async def test_an_expired_credential_fails_the_run_by_name(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """SPEC 5.3c never decided refresh, so this fails and says what to do.

    Ticket 101 spec gap 3: subscription tokens expire and the spec is silent on
    whether we refresh, prompt, or fail. Storing `expires_at` and refusing by
    name is the honest version; a silent retry against a dead token is a run
    that fails inside a container with an authentication error.
    """
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="expired subscription",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )

    with pytest.raises(CredentialUnusable) as excinfo:
        await resolve_for_run(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
        )

    assert "expired" in str(excinfo.value)
    assert "refresh is not implemented" in str(excinfo.value)


async def test_an_expired_credential_lists_as_unusable_with_a_reason(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Rendered, not hidden: "why can I not run this?" has to be answerable."""
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    await client.post(
        "/settings/credentials",
        json=_body(expires_at=past),
        headers=as_user(users["contributor"]),
    )

    listed = await client.get(
        "/settings/credentials", headers=as_user(users["contributor"])
    )

    entry = listed.json()[0]
    assert entry["usable"] is False
    assert "expired" in entry["unusable_reason"]


async def test_resolving_someone_elses_credential_is_forbidden(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The run path enforces ownership too, not just the HTTP layer.

    A launcher that took a `credential_id` from a request body and resolved it
    without this check would be a credential-theft endpoint wearing a run
    launcher's clothing.
    """
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="personal key",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )

    with pytest.raises(CredentialForbidden):
        await resolve_for_run(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["lab"],
        )


async def test_live_secrets_feeds_the_artifact_scrubber(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The one function that returns plaintext, and it is named so it greps.

    Ingest has to mask a user's credentials out of trial logs and trajectories,
    which it can only do if it can see them. Revoked credentials are excluded:
    their material is gone, and a lookup that raised would fail an ingest over
    a token that no longer works.
    """
    live = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="live",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    dead = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="dead",
        secret=FAKE_CODEX_AUTH_JSON,
        salt=SALT,
    )
    await revoke_credential(
        session,
        secret_store,
        credential_id=dead.credential_id,
        user_id=users["contributor"],
    )

    secrets = await live_secrets(session, secret_store, user_id=users["contributor"])

    assert secrets == [FAKE_ANTHROPIC_KEY]
    assert live.revoked_at is None


# ── the schema promise ─────────────────────────────────────────────────────


async def test_no_column_could_hold_a_plaintext_secret(session: AsyncSession) -> None:
    """The `\\d user_credentials` acceptance criterion, as a test.

    Checked against the live database rather than the ORM class, because the
    claim is about what a `pg_dump` contains -- and a column added by a
    migration without a mapped attribute would satisfy the ORM version of this
    check while failing the real one.
    """
    columns = {
        row.column_name
        for row in await session.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'user_credentials'"
            )
        )
    }

    assert "secret_ref" in columns
    assert "fingerprint" in columns
    # Every name a plaintext column would plausibly have.
    for forbidden in ("secret", "token", "api_key", "value", "plaintext", "password"):
        assert forbidden not in columns
