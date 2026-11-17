"""A credential's last-used time is written once per window, in SQL, so launches that
share the credential do not queue on its row, yet a revoke in flight holds them."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_credentials import (
    FAKE_ANTHROPIC_KEY,
    FAKE_ANTHROPIC_KEY_2,
    FAKE_HF_TOKEN,
    SALT,
    _codex_auth_json,
    _codex_jwt,
)

from ge_api.db.tables import User, UserCredential
from ge_api.services import credentials
from ge_api.services.credentials import (
    CredentialUnusable,
    claim_credentials_use,
    lock_credential_admission_scope,
    lock_secret_registry,
    record_credential_use,
    register_credential,
    replace_credential_secret,
    resolve_for_run,
    resolve_gateway_api_key,
    resolve_task_secrets,
    revoke_credential,
)
from ge_api.services.last_used import LAST_USED_WINDOW
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role

OWNER = "user-last-used"
ANTHROPIC = (CredentialProvider.ANTHROPIC, FAKE_ANTHROPIC_KEY)
HUGGINGFACE = (CredentialProvider.HUGGINGFACE, FAKE_HF_TOKEN)

Use = Callable[[AsyncSession, LocalFileSecretStore, UUID], Awaitable[object]]


async def _claim(session, store, credential_id, prepared_ref=None) -> str:  # noqa: ANN001
    """Claim as a worker does, from the ref its first transaction read: the stored one
    unless *prepared_ref* says an edit has since replaced it."""
    if prepared_ref is None:
        prepared_ref = await session.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )
    claimed = await claim_credentials_use(
        session, {credential_id: prepared_ref}, store=store
    )
    return claimed.refs()[credential_id]


async def _record(session, store, credential_id) -> None:  # noqa: ANN001
    """Stamp through the worker's launch path."""
    await _claim(session, store, credential_id)


async def _stamp(session, store, credential_id) -> None:  # noqa: ANN001
    """Stamp as a launch that reads the vault itself does."""
    await record_credential_use(session, credential_id)


async def _launch(session, store, credential_id) -> object:  # noqa: ANN001
    """Stamp through a run's credential resolution."""
    return await resolve_for_run(
        session, store, credential_id=credential_id, user_id=OWNER
    )


async def _gateway(session, store, credential_id) -> object:  # noqa: ANN001
    """Stamp through a gateway key's resolution."""
    return await resolve_gateway_api_key(
        session, store, credential_id=credential_id, user_id=OWNER
    )


async def _task_secrets(session, store, credential_id) -> object:  # noqa: ANN001
    """Stamp through a task's saved-secret resolution."""
    return await resolve_task_secrets(session, store, user_id=OWNER, names=["HF_TOKEN"])


SITES: dict[str, tuple[tuple[CredentialProvider, str], Use]] = {
    "worker-launch": (ANTHROPIC, _record),
    "run-launch": (ANTHROPIC, _launch),
    "gateway-key": (ANTHROPIC, _gateway),
    "task-secrets": (HUGGINGFACE, _task_secrets),
}


@pytest.fixture
def store(tmp_path) -> LocalFileSecretStore:
    """A secret store in the test's temp directory."""
    return LocalFileSecretStore(tmp_path / "secrets")


async def _credential(session, store, provider_and_secret) -> UUID:  # noqa: ANN001
    """An API-key credential of OWNER's, its last-used time unset."""
    provider, secret = provider_and_secret
    if await session.get(User, OWNER) is None:
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await session.flush()
    row = await register_credential(
        session,
        store,
        user_id=OWNER,
        provider=provider,
        kind=CredentialKind.API_KEY,
        label="key",
        secret=secret,
        salt=SALT,
    )
    return row.credential_id


async def _set_last_used(session, credential_id, at) -> None:  # noqa: ANN001
    """Write the stored last-used time directly, as an earlier launch left it."""
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == credential_id)
        .values(last_used_at=at)
    )
    await session.flush()
    row = await session.get(UserCredential, credential_id)
    assert row is not None
    await session.refresh(row)


@pytest.mark.parametrize("stored", ["missing", "past the window", "within it"])
@pytest.mark.parametrize("site", SITES)
async def test_a_use_stamps_only_when_the_stored_time_is_missing_or_past_the_window(
    session, store, site, stored
) -> None:
    """Every launch path advances a missing or old last-used time, and leaves a recent
    one alone, so the write happens once per window."""
    provider_and_secret, use = SITES[site]
    credential_id = await _credential(session, store, provider_and_secret)
    before = {
        "missing": None,
        "past the window": datetime.now(UTC) - LAST_USED_WINDOW - timedelta(minutes=1),
        "within it": datetime.now(UTC) - LAST_USED_WINDOW / 2,
    }[stored]
    await _set_last_used(session, credential_id, before)

    await use(session, store, credential_id)

    row = await session.get(UserCredential, credential_id)
    assert row is not None
    await session.refresh(row)
    if stored == "within it":
        assert row.last_used_at == before
    else:
        assert row.last_used_at is not None
        assert before is None or row.last_used_at > before
        assert datetime.now(UTC) - row.last_used_at < timedelta(minutes=1)


@pytest.mark.parametrize("site", ["run-launch", "gateway-key", "task-secrets"])
async def test_a_launch_that_stamps_leaves_the_loaded_row_current(
    session, store, site
) -> None:
    """The row a launch loaded shows the new time without a refresh, and is not left
    pending a second write."""
    provider_and_secret, use = SITES[site]
    credential_id = await _credential(session, store, provider_and_secret)
    row = await session.get(UserCredential, credential_id)
    assert row is not None and row.last_used_at is None

    await use(session, store, credential_id)

    assert row.last_used_at is not None
    assert datetime.now(UTC) - row.last_used_at < timedelta(minutes=1)
    assert not session.dirty


async def test_the_window_check_is_one_conditional_statement(session, store) -> None:
    """A stamp is a single UPDATE with the window in its WHERE, never a read first, so
    concurrent stamps cannot both pass a check and both write."""
    credential_id = await _credential(session, store, ANTHROPIC)
    await _set_last_used(session, credential_id, datetime.now(UTC))
    statements: list[str] = []

    def record(conn, cursor, statement, *rest) -> None:  # noqa: ANN001
        """Collect each statement sent to the database."""
        statements.append(statement)

    bind = session.sync_session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        await record_credential_use(session, credential_id)
    finally:
        event.remove(bind, "before_cursor_execute", record)

    assert len(statements) == 1
    assert statements[0].startswith("UPDATE user_credentials")
    assert "last_used_at IS NULL OR" in statements[0]
    assert "last_used_at <" in statements[0]


async def _committed_credential(factory, store, last_used_at) -> UUID:  # noqa: ANN001
    """A committed credential whose last-used time is *last_used_at*."""
    async with factory() as seed, seed.begin():
        credential_id = await _credential(seed, store, ANTHROPIC)
        await _set_last_used(seed, credential_id, last_used_at)
    return credential_id


@pytest.mark.parametrize("stamp", [_stamp, _record])
async def test_a_recent_stamp_does_not_wait_on_the_credentials_row_lock(
    isolated_engine, store, stamp
) -> None:
    """A launch holding the credential's row does not queue another launch whose stamp
    is not due: the write is skipped in SQL, so it never asks for the lock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    recent = datetime.now(UTC) - LAST_USED_WINDOW / 2
    credential_id = await _committed_credential(factory, store, recent)

    async with factory() as holder, holder.begin():
        await holder.execute(
            sa.select(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .with_for_update()
        )
        async with factory() as other, other.begin():
            await other.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            await stamp(other, store, credential_id)

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.last_used_at).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert stored == recent


async def test_a_launch_waits_for_a_revoke_in_flight_then_is_refused(
    isolated_engine, store
) -> None:
    """A launch that reads the vault after its stamp waits for a revoke to commit even
    when its stamp is not due, then refuses, so it never reads a key mid-revoke."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    recent = datetime.now(UTC) - LAST_USED_WINDOW / 2
    credential_id = await _committed_credential(factory, store, recent)

    async def launch() -> None:
        """Claim the credential's use from a second session."""
        async with factory() as other, other.begin():
            await _claim(other, store, credential_id)

    async with factory() as revoker, revoker.begin():
        await revoke_credential(
            revoker, store, credential_id=credential_id, user_id=OWNER
        )
        launching = asyncio.create_task(launch())
        finished, _ = await asyncio.wait({launching}, timeout=0.3)
        assert not finished

    with pytest.raises(CredentialUnusable):
        await launching


async def test_a_claim_returns_the_ref_an_edit_replaced_while_it_waited(
    isolated_engine, store
) -> None:
    """A claim that waited for an edit in flight returns the edit's ref, not the one it
    would have read before waiting, so the launch reads the blob that still exists."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    credential_id = await _committed_credential(
        factory, store, datetime.now(UTC) - LAST_USED_WINDOW / 2
    )
    async with factory() as before:
        old_ref = await before.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )

    async def claim() -> str:
        """Claim the credential's use from a second session."""
        async with factory() as other, other.begin():
            return await _claim(other, store, credential_id, old_ref)

    async with factory() as editor, editor.begin():
        await replace_credential_secret(
            editor,
            store,
            credential_id=credential_id,
            user_id=OWNER,
            secret=FAKE_ANTHROPIC_KEY_2,
            salt=SALT,
        )
        claiming = asyncio.create_task(claim())
        await asyncio.wait({claiming}, timeout=0.3)
    returned = await claiming

    async with factory() as check:
        current = await check.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert returned == current and returned != old_ref


@pytest.mark.parametrize("state", ["revoked", "expired", "gone"])
async def test_a_claim_refuses_a_credential_the_launch_could_not_use_and_stamps_nothing(
    isolated_engine, store, state
) -> None:
    """The claim applies the launch's own health gate after any wait, so an expired or
    vanished credential is refused as a revoked one is, and its use is not stamped."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    before = datetime.now(UTC) - LAST_USED_WINDOW - timedelta(minutes=1)
    credential_id = await _committed_credential(factory, store, before)
    async with factory() as session, session.begin():
        if state == "expired":
            await session.execute(
                sa.update(UserCredential)
                .where(UserCredential.credential_id == credential_id)
                .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
            )
        elif state == "revoked":
            await revoke_credential(
                session, store, credential_id=credential_id, user_id=OWNER
            )
        else:
            await session.execute(
                sa.delete(UserCredential).where(
                    UserCredential.credential_id == credential_id
                )
            )

    async with factory() as other, other.begin():
        with pytest.raises(CredentialUnusable):
            await _claim(other, store, credential_id)

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.last_used_at).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert stored == (None if state == "gone" else before)


async def test_two_launches_do_not_wait_for_each_other(isolated_engine, store) -> None:
    """Launches share the credential's admission scope, so one in flight never queues
    another; only a revoke, an edit or a submission does."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    credential_id = await _committed_credential(
        factory, store, datetime.now(UTC) - LAST_USED_WINDOW / 2
    )

    async with factory() as first, first.begin():
        await _claim(first, store, credential_id)
        async with factory() as second, second.begin():
            await second.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            await _claim(second, store, credential_id)


async def test_a_stamp_that_waited_for_the_lock_does_not_write_over_the_holders(
    isolated_engine, store
) -> None:
    """A due stamp queued behind a launch that stamps first rechecks after the wait and
    writes nothing, so one launch per window writes."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    old = datetime.now(UTC) - LAST_USED_WINDOW - timedelta(minutes=1)
    credential_id = await _committed_credential(factory, store, old)
    holders = datetime.now(UTC) - timedelta(seconds=30)

    async def queued() -> None:
        """Stamp the credential's use from a second session."""
        async with factory() as other, other.begin():
            await record_credential_use(other, credential_id)

    async with factory() as holder, holder.begin():
        await holder.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .values(last_used_at=holders)
        )
        waiting = asyncio.create_task(queued())
        # Time for the stamp to queue on the row; the assertion below holds either way.
        await asyncio.sleep(0.3)
    await waiting

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.last_used_at).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert stored == holders


TOKEN_URL = "https://auth.openai.com/oauth/token"


async def _committed_sign_in(factory, store, exp: int) -> tuple[UUID, str]:  # noqa: ANN001
    """A committed sign-in of OWNER's whose access token ends at *exp*, with its
    credential and ref."""
    async with factory() as seed, seed.begin():
        if await seed.get(User, OWNER) is None:
            seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
            await seed.flush()
        row = await register_credential(
            seed,
            store,
            user_id=OWNER,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label=f"sign-in-{exp}",
            secret=_codex_auth_json(exp=exp),
            salt=SALT,
            expires_at=datetime.fromtimestamp(exp, UTC),
        )
        return row.credential_id, row.secret_ref


async def _sign_in_pair(factory, store, now: int) -> list[tuple[UUID, str]]:  # noqa: ANN001
    """Two sign-ins with ten days left, ordered by id as a claim takes them."""
    return sorted(
        [await _committed_sign_in(factory, store, now + 864_000 + n) for n in range(2)]
    )


async def _edit(factory, store, credential_id: UUID, exp: int) -> str:  # noqa: ANN001
    """Commit an edit giving the credential a sign-in ending at *exp*; the new ref."""
    async with factory() as editor, editor.begin():
        edited, _ = await replace_credential_secret(
            editor,
            store,
            credential_id=credential_id,
            user_id=OWNER,
            secret=_codex_auth_json(exp=exp, refresh_token=f"rt-edited-{exp}"),
            salt=SALT,
        )
        return edited.secret_ref


def _answer_refreshes(  # noqa: ANN202
    monkeypatch,  # noqa: ANN001
    exp: int,
    status: int = 200,
    unavailable: str | None = None,
) -> list[str]:
    """Answer token refreshes with a token ending at *exp*, or *status*, and a 503 for
    the refresh token *unavailable*; URLs asked."""
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """The token endpoint, recording each request."""
        asked.append(str(request.url))
        if unavailable and json.loads(request.content)["refresh_token"] == unavailable:
            return httpx.Response(503, json={"error": "unavailable"})
        if status != 200:
            return httpx.Response(status, json={"error": "invalid_grant"})
        return httpx.Response(
            200,
            json={
                "access_token": _codex_jwt(exp),
                "refresh_token": "rt-new",
                "id_token": "id-new",
            },
        )

    real = credentials._stage_credential_refresh

    async def stage(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """The claim's refresh staging over the recorded endpoint."""
        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport) as http:
            return await real(*args, **{**kwargs, "http": http})

    monkeypatch.setattr(credentials, "_stage_credential_refresh", stage)
    return asked


async def test_a_claim_refreshes_a_sign_in_an_edit_replaced_after_the_launch_read_it(
    isolated_engine, store, monkeypatch
) -> None:
    """An edit committed after the launch read its ref can bring a sign-in with minutes
    left; the claim refreshes it, stamps the use and returns the refreshed ref."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    credential_id, prepared = await _committed_sign_in(factory, store, now + 864_000)
    edited_ref = await _edit(factory, store, credential_id, now + 600)

    asked = _answer_refreshes(monkeypatch, now + 864_000)
    async with factory() as claimer, claimer.begin():
        returned = await _claim(claimer, store, credential_id, prepared)

    async with factory() as check:
        row = await check.get_one(UserCredential, credential_id)
    assert asked == [TOKEN_URL]
    assert returned == row.secret_ref and returned not in {prepared, edited_ref}
    tokens = json.loads(await store.get(returned))["tokens"]
    assert (tokens["refresh_token"], tokens["access_token"]) == (
        "rt-new",
        _codex_jwt(now + 864_000),
    )
    assert row.expires_at == datetime.fromtimestamp(now + 864_000, UTC)
    assert row.last_used_at is not None


async def test_a_refused_refresh_fails_the_claim_and_stamps_nothing(
    isolated_engine, store, monkeypatch
) -> None:
    """A provider that refuses the replaced sign-in's refresh token fails the claim, as
    it fails a launch's first transaction; the edit's ref stays, nothing is stamped."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    credential_id, prepared = await _committed_sign_in(factory, store, now + 864_000)
    edited_ref = await _edit(factory, store, credential_id, now + 600)

    asked = _answer_refreshes(monkeypatch, now + 864_000, status=401)
    with pytest.raises(OAuthRefreshRefused):
        async with factory() as claimer, claimer.begin():
            await _claim(claimer, store, credential_id, prepared)

    async with factory() as check:
        row = await check.get_one(UserCredential, credential_id)
    assert asked == [TOKEN_URL]
    assert (row.secret_ref, row.last_used_at) == (edited_ref, None)


async def test_a_later_refresh_failing_keeps_the_rotation_an_earlier_one_spent(
    isolated_engine, store, monkeypatch
) -> None:
    """The first sign-in's refresh spends its single-use token and the second's gets a
    503: the claim still fails and stamps nothing, but the first's new token is
    stored, since the provider will not issue it twice."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, first, now + 600)
    second_edited = await _edit(factory, store, second, now + 601)
    asked = _answer_refreshes(
        monkeypatch, now + 864_000, unavailable=f"rt-edited-{now + 601}"
    )

    async with factory() as claimer, claimer.begin():
        claim = await claim_credentials_use(
            claimer, {first: first_ref, second: second_ref}, store=store
        )
    with pytest.raises(OAuthRefreshUnavailable):
        claim.refs()

    async with factory() as check:
        rows = {
            row.credential_id: row
            for row in await check.scalars(
                sa.select(UserCredential).where(
                    UserCredential.credential_id.in_([first, second])
                )
            )
        }
    assert asked == [TOKEN_URL, TOKEN_URL]
    tokens = json.loads(await store.get(rows[first].secret_ref))["tokens"]
    assert tokens["refresh_token"] == "rt-new"
    assert rows[first].expires_at == datetime.fromtimestamp(now + 864_000, UTC)
    assert rows[second].secret_ref == second_edited
    assert (rows[first].last_used_at, rows[second].last_used_at) == (None, None)


async def test_a_publish_refused_for_a_later_sign_in_keeps_an_earlier_rotation(
    isolated_engine, store, monkeypatch
) -> None:
    """The second sign-in changes between its refresh and its publish, as a runner's
    rotated sign-in can: the claim fails, and the first's rotation is still stored."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, first, now + 600)
    second_edited = await _edit(factory, store, second, now + 601)
    _answer_refreshes(monkeypatch, now + 864_000)
    real = credentials._publish_credential_refresh

    async def publish(session, store, staged):  # noqa: ANN001, ANN202
        """The real publish, refused for the second sign-in as an edit would."""
        if staged.credential_id == second:
            raise CredentialUnusable("credential changed during refresh")
        return await real(session, store, staged)

    monkeypatch.setattr(credentials, "_publish_credential_refresh", publish)

    async with factory() as claimer, claimer.begin():
        claim = await claim_credentials_use(
            claimer, {first: first_ref, second: second_ref}, store=store
        )
    with pytest.raises(CredentialUnusable):
        claim.refs()

    async with factory() as check:
        stored = {
            credential_id: json.loads(await store.get(ref))["tokens"]["refresh_token"]
            for credential_id, ref in await check.execute(
                sa.select(UserCredential.credential_id, UserCredential.secret_ref)
            )
            if credential_id in (first, second)
        }
        second_ref_now = await check.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == second
            )
        )
    assert stored[first] == "rt-new" and second_ref_now == second_edited


@pytest.mark.parametrize("case", ["unchanged ref", "token not due", "not a sign-in"])
async def test_a_claim_refreshes_nothing_the_launch_already_saw_or_need_not_refresh(
    isolated_engine, store, monkeypatch, case
) -> None:
    """The first transaction owns a sign-in it read, so an unchanged ref is not
    refreshed again; a replacement with a day left, or an API key, needs none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    if case == "not a sign-in":
        async with factory() as seed, seed.begin():
            credential_id = await _credential(seed, store, ANTHROPIC)
    else:
        due = now + 600 if case == "unchanged ref" else now + 864_000
        credential_id, _ = await _committed_sign_in(factory, store, due)
    async with factory() as read:
        prepared = await read.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )
    if case == "token not due":
        await _edit(factory, store, credential_id, now + 864_000 + 1)
    elif case == "not a sign-in":
        async with factory() as editor, editor.begin():
            await replace_credential_secret(
                editor,
                store,
                credential_id=credential_id,
                user_id=OWNER,
                secret=FAKE_ANTHROPIC_KEY_2,
                salt=SALT,
            )

    asked = _answer_refreshes(monkeypatch, now + 864_000)
    async with factory() as claimer, claimer.begin():
        returned = await _claim(claimer, store, credential_id, prepared)

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert asked == [] and returned == stored


async def test_a_claim_refuses_every_credential_before_it_calls_a_provider(
    isolated_engine, store, monkeypatch
) -> None:
    """A later credential's refusal comes before any refresh, so an earlier sign-in's
    rotation is not thrown away with the rolled-back claim."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, first, now + 600)
    async with factory() as revoker, revoker.begin():
        await revoke_credential(revoker, store, credential_id=second, user_id=OWNER)
    asked = _answer_refreshes(monkeypatch, now + 864_000)

    with pytest.raises(CredentialUnusable):
        async with factory() as claimer, claimer.begin():
            await claim_credentials_use(
                claimer, {first: first_ref, second: second_ref}, store=store
            )

    assert asked == []


async def test_a_claim_decides_a_refresh_at_its_own_moment(
    isolated_engine, store, monkeypatch
) -> None:
    """The refresh decision uses the claim's moment, as its health gate does: a sign-in
    that is due at that moment but not now is refreshed."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    exp = int(now.timestamp()) + 864_000
    credential_id, prepared = await _committed_sign_in(factory, store, exp)
    await _edit(factory, store, credential_id, exp)
    asked = _answer_refreshes(monkeypatch, exp + 864_000)

    async with factory() as claimer, claimer.begin():
        claimed = await claim_credentials_use(
            claimer,
            {credential_id: prepared},
            store=store,
            moment=datetime.fromtimestamp(exp, UTC) - timedelta(minutes=30),
        )

    assert asked == [TOKEN_URL] and claimed.refs()[credential_id] != prepared


async def test_a_claim_takes_the_registry_before_any_stamp_so_a_holder_cannot_cross_it(
    isolated_engine, store, monkeypatch
) -> None:
    """A claim stamps only after it has the registry, so a registry holder that then
    asks for an earlier credential's row is not left waiting on a stamp: both finish."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, second, now + 600)
    asked = _answer_refreshes(monkeypatch, now + 864_000)
    waiting = asyncio.Event()
    real_lock = credentials.lock_secret_registry

    async def lock_registry(session) -> None:  # noqa: ANN001
        """Say the claim is about to wait for the registry, then take it."""
        waiting.set()
        await real_lock(session)

    async def claim() -> dict[UUID, str]:
        """Claim both sign-ins from a second session."""
        async with factory() as claimer, claimer.begin():
            claim = await claim_credentials_use(
                claimer, {first: first_ref, second: second_ref}, store=store
            )
        return claim.refs()

    async with factory() as holder, holder.begin():
        await lock_secret_registry(holder)
        monkeypatch.setattr(credentials, "lock_secret_registry", lock_registry)
        claiming = asyncio.create_task(claim())
        await asyncio.wait_for(waiting.wait(), 20)
        await holder.execute(
            sa.select(UserCredential)
            .where(UserCredential.credential_id == first)
            .with_for_update()
        )
    claimed = await asyncio.wait_for(claiming, 20)

    async with factory() as check:
        rows = {
            row.credential_id: row
            for row in await check.scalars(sa.select(UserCredential))
        }
    assert asked == [TOKEN_URL]
    assert {key: rows[key].secret_ref for key in rows} == claimed
    assert claimed[first] == first_ref and claimed[second] != second_ref
    assert all(row.last_used_at is not None for row in rows.values())


async def test_a_claim_takes_rows_in_id_order_so_a_row_holder_cannot_cross_it(
    isolated_engine, store, monkeypatch
) -> None:
    """A claim that refreshes a later credential stamps the earlier one first, so a
    holder of the earlier row that then asks for the later one is not left waiting."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, second, now + 600)
    asked = _answer_refreshes(monkeypatch, now + 864_000)
    stamping = asyncio.Event()
    real_use = credentials.record_credential_use

    async def record_use(session, credential_id, *args) -> None:  # noqa: ANN001, ANN002
        """Say the claim is about to stamp the earlier credential, then stamp it."""
        if credential_id == first:
            stamping.set()
        await real_use(session, credential_id, *args)

    async def claim() -> dict[UUID, str]:
        """Claim both sign-ins from a second session."""
        async with factory() as claimer, claimer.begin():
            claim = await claim_credentials_use(
                claimer, {first: first_ref, second: second_ref}, store=store
            )
        return claim.refs()

    def row(credential_id: UUID):  # noqa: ANN202
        """A locking read of one credential's row."""
        return (
            sa.select(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .with_for_update()
        )

    async with factory() as holder, holder.begin():
        await holder.execute(row(first))
        monkeypatch.setattr(credentials, "record_credential_use", record_use)
        claiming = asyncio.create_task(claim())
        await asyncio.wait_for(stamping.wait(), 20)
        await holder.execute(row(second))
    claimed = await asyncio.wait_for(claiming, 20)

    assert asked == [TOKEN_URL]
    assert claimed[first] == first_ref and claimed[second] != second_ref


async def test_a_claim_waiting_for_a_later_admission_scope_holds_no_registry_lock(
    isolated_engine, store, monkeypatch
) -> None:
    """An edit that holds a later credential's admission scope and then asks for the
    registry is not left waiting on a claim that refreshed an earlier credential."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, first, now + 600)
    asked = _answer_refreshes(monkeypatch, now + 864_000)
    waiting = asyncio.Event()
    real_scope = credentials.lock_credential_admission_scope

    async def lock_scope(session, *, credential_id, shared=False) -> None:  # noqa: ANN001
        """Say the claim is about to wait for the later credential's scope."""
        if shared and credential_id == second:
            waiting.set()
        await real_scope(session, credential_id=credential_id, shared=shared)

    async def claim() -> dict[UUID, str]:
        """Claim both sign-ins from a second session."""
        async with factory() as claimer, claimer.begin():
            claim = await claim_credentials_use(
                claimer, {first: first_ref, second: second_ref}, store=store
            )
        return claim.refs()

    async with factory() as editor, editor.begin():
        await lock_credential_admission_scope(editor, credential_id=second)
        monkeypatch.setattr(credentials, "lock_credential_admission_scope", lock_scope)
        claiming = asyncio.create_task(claim())
        await asyncio.wait_for(waiting.wait(), 20)
        edited, _ = await replace_credential_secret(
            editor,
            store,
            credential_id=second,
            user_id=OWNER,
            secret=_codex_auth_json(exp=now + 864_000 + 2, refresh_token="rt-later"),
            salt=SALT,
        )
        edited_ref = edited.secret_ref
    claimed = await asyncio.wait_for(claiming, 20)

    assert asked == [TOKEN_URL]
    assert claimed[second] == edited_ref
    assert claimed[first] not in {first_ref, edited_ref}


async def test_two_claims_of_one_replaced_sign_in_refresh_it_once(
    isolated_engine, store, monkeypatch
) -> None:
    """Claims that cross on one replaced sign-in take its refresh lock in turn: the
    second finds the token fresh, so the provider is asked once and both get its ref."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = int(datetime.now(UTC).timestamp())
    (first, first_ref), (second, second_ref) = await _sign_in_pair(factory, store, now)
    await _edit(factory, store, second, now + 600)
    asked = _answer_refreshes(monkeypatch, now + 864_000)

    async def claim() -> dict[UUID, str]:
        """Claim both sign-ins from its own session."""
        async with factory() as claimer, claimer.begin():
            claim = await claim_credentials_use(
                claimer, {first: first_ref, second: second_ref}, store=store
            )
        return claim.refs()

    one, other = await asyncio.wait_for(asyncio.gather(claim(), claim()), 30)

    assert asked == [TOKEN_URL] and one == other
    assert one[second] != second_ref
