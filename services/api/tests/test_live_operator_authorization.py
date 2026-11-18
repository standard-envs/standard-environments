"""Operator subjects follow committed account policy while an SSE stream stays open."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables.identity import ApiKey, Identity, IdentityDeletion, User
from ge_api.routers import live as live_router
from ge_api.services import live_changes
from ge_api.services.api_keys import ApiKeyRepository
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import LIVE_KINDS, LiveWakes
from ge_api.services.user_roles import set_role
from ge_core.adapters.api_key_identity import ApiKeyIdentity
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.oidc_identity import OidcIdentity, workos_provider
from ge_core.config import IdentitySettings
from ge_core.ports.identity import Principal, Role

_OIDC_SETTINGS = IdentitySettings(
    workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
)
_PROVIDER = workos_provider(_OIDC_SETTINGS)

# Reports a hung stream, nothing else: 5.04 s release-to-narrowed under 10-core
# saturation, 2026-11-16.
_HANG_GUARD_S = 30

# LiveWakes' shared timer stays silent past every guard, so each heartbeat frame
# comes from the test's own wake_all().
_QUIET_TIMER_S = 3600


@pytest.fixture(autouse=True)
def _quiet_timer(monkeypatch) -> None:
    """Keep the shared heartbeat timer out of each test unless the test sets its own."""
    monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", _QUIET_TIMER_S)


@cache
def _signing_key():
    """Use one local RSA key for real signed-token verification in this module."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _oidc_identity(principals, *, handler=None, clock=time.monotonic):
    """Configure the real OIDC adapter with local JWKS and a signed operator token."""
    key = _signing_key()
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "operator_key"

    async def jwks(request):
        """Serve only the configured JWKS without making an external request."""
        assert str(request.url) == "https://api.workos.com/sso/jwks/client_test"
        if handler is not None:
            result = await handler(request)
            if result is not None:
                return result
        return httpx.Response(200, json={"keys": [jwk]})

    identity = OidcIdentity(
        _OIDC_SETTINGS, principals, transport=httpx.MockTransport(jwks), clock=clock
    )
    token = jwt.encode(
        {
            "iss": _OIDC_SETTINGS.oidc_issuer,
            "sub": "user_operator",
            "sid": "session_operator",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        },
        key,
        algorithm="RS256",
        headers={"kid": "operator_key"},
    )
    return identity, {"Authorization": f"Bearer {token}"}


async def _revoke(factory, change: str) -> None:
    """Commit the policy mutation separately from the stream's sessions."""
    async with factory() as writer, writer.begin():
        if change == "demoted":
            await set_role(writer, "operator", Role.CONTRIBUTOR)
        elif change == "inactive":
            await writer.execute(
                sa.update(User)
                .where(User.user_id == "operator")
                .values(is_active=False)
            )
        elif change == "deleted":
            await writer.execute(sa.delete(User).where(User.user_id == "operator"))
        elif change == "tombstoned":
            writer.add(
                IdentityDeletion(
                    provider=_PROVIDER,
                    subject="user_operator",
                    event_id="event_deleted",
                    deleted_at=datetime.now(UTC),
                )
            )
        else:
            await set_role(writer, "operator", Role.ADMIN)


async def _stream(
    isolated_engine,
    monkeypatch,
    role: Role,
    *,
    subjects=None,
    identity=None,
    identity_headers=None,
):
    """Open a real stream with a durable operator and a future registry kind."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed, seed.begin():
        seed.add(User(user_id="operator", role=role))
        await seed.flush()
        seed.add(
            Identity(provider=_PROVIDER, subject="user_operator", user_id="operator")
        )
    if identity is None:
        identity, headers = _oidc_identity(DatabasePrincipalRepository(factory))
    else:
        headers = identity_headers or {"X-Dev-User": "operator"}
    viewer = await identity.authenticate(headers)
    assert viewer is not None
    wakes = LiveWakes()
    monkeypatch.setattr(live_router, "live_wakes", wakes)
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 0)
    monkeypatch.setitem(LIVE_KINDS, "other_operator", "operator")
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/live/stream",
            "headers": [
                (name.lower().encode(), value.encode())
                for name, value in headers.items()
            ],
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    sessionmaker=factory,
                    services=SimpleNamespace(
                        identity=identity, runner=object(), runners={}
                    ),
                )
            ),
        },
        receive=AsyncMock(return_value={"type": "http.request", "body": b""}),
    )
    response = await live_router.stream_changes(
        request, viewer, s=subjects or ["docs", "docs_drafts", "other_operator"]
    )
    return factory, wakes, response.body_iterator


@dataclass
class _Rechecks:
    """The stream's later re-checks, held until `release` is set; `entered` marks one
    started and `narrowed` the subscription cut to an answer."""

    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    narrowed: asyncio.Event = field(default_factory=asyncio.Event)

    # Review finding shown invalid: each test installs the hold after its ready frame
    # and makes one re-check before answer(), so the first events are that re-check's.
    async def answer(self, pending: asyncio.Task[str]) -> None:
        """Release the re-check once it starts; no frame goes out before it narrows."""
        await asyncio.wait_for(self.entered.wait(), timeout=_HANG_GUARD_S)
        assert not pending.done()
        self.release.set()
        await asyncio.wait_for(self.narrowed.wait(), timeout=_HANG_GUARD_S)
        assert not pending.done()


def _rechecks(monkeypatch, wakes: LiveWakes) -> _Rechecks:
    """Hold the open stream's re-checks from here on and mark each narrowing."""
    held = _Rechecks()
    refresh, restrict = live_router.refresh_privileged_subjects, wakes.restrict

    async def gated(*args, **kwargs):
        """Wait for the test's release, then run the real re-check."""
        held.entered.set()
        await held.release.wait()
        return await refresh(*args, **kwargs)

    def marked(stream, subjects):
        """Narrow the subscription, then mark that it happened."""
        restrict(stream, subjects)
        held.narrowed.set()

    monkeypatch.setattr(live_router, "refresh_privileged_subjects", gated)
    monkeypatch.setattr(wakes, "restrict", marked)
    return held


def _account_answered(monkeypatch, identity) -> asyncio.Event:
    """Return an event set once the stream's account lookup on `identity` answers."""
    answered = asyncio.Event()
    lookup = identity.principal_for

    async def marked(*args):
        """Run the real account lookup, then mark that it answered."""
        principal = await lookup(*args)
        answered.set()
        return principal

    monkeypatch.setattr(identity, "principal_for", marked)
    return answered


@pytest.mark.parametrize("change", ["demoted", "inactive", "deleted", "tombstoned"])
async def test_operator_admission_is_fresh_when_ready_is_sent(
    isolated_engine, monkeypatch, change
) -> None:
    """A role changed after request auth cannot appear in the initial ready frame."""
    factory, _wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await _revoke(factory, change)
    try:
        expected = '["docs"]' if change == "demoted" else "[]"
        assert await anext(frames) == f"event: ready\ndata: {expected}\n\n"
    finally:
        await frames.aclose()


async def test_operator_to_operator_role_change_keeps_private_subjects(
    isolated_engine, monkeypatch
) -> None:
    """A Dev promoted to Admin remains authorized for every operator registry kind."""
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    await _revoke(factory, "promoted")
    try:
        wakes.notify("docs_drafts")
        wakes.notify("other_operator")
        assert await anext(frames) == 'data: ["docs_drafts", "other_operator"]\n\n'
    finally:
        await frames.aclose()


async def test_public_only_stream_does_not_reauthenticate(
    isolated_engine, monkeypatch
) -> None:
    """Admitted public streams survive identity outages at ready, change and resync."""
    _factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.CONTRIBUTOR, subjects=["docs"]
    )
    authenticate = AsyncMock(side_effect=AssertionError("unexpected reauthentication"))
    monkeypatch.setattr(OidcIdentity, "authenticate_for_stream", authenticate)
    principal_for = AsyncMock(side_effect=AssertionError("unexpected principal lookup"))
    monkeypatch.setattr(OidcIdentity, "principal_for", principal_for)
    try:
        assert await anext(frames) == 'event: ready\ndata: ["docs"]\n\n'
        wakes.notify("docs")
        assert await anext(frames) == 'data: ["docs"]\n\n'
        wakes.resync()
        assert await anext(frames) == "event: resync\ndata: {}\n\n"
        wakes.wake_all()
        assert (
            await asyncio.wait_for(anext(frames), timeout=_HANG_GUARD_S)
            == "event: heartbeat\ndata: {}\n\n"
        )
        authenticate.assert_not_awaited()
        principal_for.assert_not_awaited()
    finally:
        await frames.aclose()


async def test_a_heartbeat_on_a_privileged_stream_reads_no_application_state(
    isolated_engine, monkeypatch
) -> None:
    """The keepalive tick only sends a frame: no credential check, no account lookup."""
    _factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    assert await anext(frames) == (
        'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
    )
    authenticate = AsyncMock(side_effect=AssertionError("unexpected reauthentication"))
    monkeypatch.setattr(OidcIdentity, "authenticate_for_stream", authenticate)
    principal_for = AsyncMock(side_effect=AssertionError("unexpected principal lookup"))
    monkeypatch.setattr(OidcIdentity, "principal_for", principal_for)
    try:
        for _ in range(3):
            wakes.wake_all()
            assert (
                await asyncio.wait_for(anext(frames), timeout=_HANG_GUARD_S)
                == "event: heartbeat\ndata: {}\n\n"
            )
        authenticate.assert_not_awaited()
        principal_for.assert_not_awaited()
    finally:
        await frames.aclose()


@pytest.mark.parametrize("change", ["demoted", "tombstoned"])
async def test_rejected_private_notices_preserve_the_existing_heartbeat_deadline(
    isolated_engine, monkeypatch, change
) -> None:
    """Discarded draft events neither emit a frame nor delay the heartbeat."""
    from ge_api.services import live_changes

    monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", 0.4)
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    loop = asyncio.get_running_loop()
    armed = asyncio.Event()
    handles: list[asyncio.TimerHandle] = []
    deadlines: list[float] = []
    ticks: list[int] = []
    timer, wake_all, call_at = wakes._wake_on_timer, wakes.wake_all, loop.call_at

    def scheduled(when, callback, *args, **kwargs):
        """Schedule as the loop does, noting each deadline the shared timer sets."""
        if asyncio.current_task() is wakes._timer:
            deadlines.append(when)
        return call_at(when, callback, *args, **kwargs)

    async def armed_timer() -> None:
        """Start the real shared timer once the test arms it, after setup."""
        await armed.wait()
        await timer()

    def tick() -> None:
        """Count the deadlines the timer set before this wake, quiet it, then wake."""
        ticks.append(len(deadlines))
        monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", _QUIET_TIMER_S)
        wake_all()

    monkeypatch.setattr(loop, "call_at", scheduled)
    monkeypatch.setattr(wakes, "_wake_on_timer", armed_timer)
    monkeypatch.setattr(wakes, "wake_all", tick)
    await anext(frames)
    held = _rechecks(monkeypatch, wakes)
    await _revoke(factory, change)
    pending = asyncio.create_task(anext(frames))
    try:
        armed.set()
        # Taken no later than the timer's start, so each falls due inside its period.
        handles.extend(
            loop.call_later(delay, wakes.notify, "docs_drafts")
            for delay in (0.1, 0.2, 0.3)
        )
        frame = await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
        # One wake, from the one deadline the timer set when it started.
        assert ticks == [1]
        assert frame == "event: heartbeat\ndata: {}\n\n"
        pending = asyncio.create_task(anext(frames))
        await held.answer(pending)
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        for handle in handles:
            handle.cancel()
        await frames.aclose()


async def test_an_operator_only_stream_silently_loses_its_last_subject(
    isolated_engine, monkeypatch
) -> None:
    """A revoked last subject cannot expose private timing through closure or resync."""
    factory, wakes, frames = await _stream(
        isolated_engine,
        monkeypatch,
        Role.DEV,
        subjects=["docs_drafts", "other_operator"],
    )
    await anext(frames)
    held = _rechecks(monkeypatch, wakes)
    await _revoke(factory, "demoted")
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        await held.answer(pending)
        assert wakes._by_subject == {}
        wakes.resync()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
            == "event: heartbeat\ndata: {}\n\n"
        )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_dev_header_operator_uses_the_same_effective_role_as_request_auth(
    isolated_engine, monkeypatch
) -> None:
    """Local fixture role simulation keeps its operator grants despite a stored role."""
    identity = DevHeaderIdentity(
        principals={"operator": Principal(user_id="operator", role=Role.ADMIN)}
    )
    _factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.CONTRIBUTOR, identity=identity
    )
    try:
        assert await anext(frames) == (
            'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
        )
        wakes.notify("docs_drafts")
        assert await anext(frames) == 'data: ["docs_drafts"]\n\n'
    finally:
        await frames.aclose()


async def test_promotion_never_adds_an_unadmitted_operator_subject(
    isolated_engine, monkeypatch
) -> None:
    """A later role grant cannot widen the initially admitted subjects."""
    factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.CONTRIBUTOR
    )
    await _revoke(factory, "promoted")
    try:
        assert await anext(frames) == 'event: ready\ndata: ["docs"]\n\n'
        wakes.notify("docs_drafts")
        wakes.notify("other_operator")
        wakes.notify("docs")
        assert await anext(frames) == 'data: ["docs"]\n\n'
    finally:
        await frames.aclose()


@pytest.mark.parametrize("change", ["demoted", "tombstoned"])
@pytest.mark.parametrize(
    "queued", ["private", "public", "resync", "heartbeat", "heartbeat_snapshot"]
)
async def test_revocation_during_a_lookup_keeps_only_authorized_wake_intent(
    isolated_engine, monkeypatch, change, queued
) -> None:
    """A second private notice during account lookup cannot turn into a heartbeat."""
    from ge_api.services import live_changes

    monkeypatch.setattr(live_changes, "HEARTBEAT_SECONDS", 0.4)
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    await _revoke(factory, change)
    entered, release = asyncio.Event(), asyncio.Event()
    original = OidcIdentity._authenticate

    async def blocked(identity, headers):
        """Pause real configured authentication after the first notice was taken."""
        entered.set()
        await release.wait()
        return await original(identity, headers)

    monkeypatch.setattr(OidcIdentity, "_authenticate", blocked)
    pending = asyncio.create_task(anext(frames))
    started = asyncio.get_running_loop().time()
    try:
        wakes.notify("docs_drafts")
        if queued == "heartbeat_snapshot":
            wakes.wake_all()
        await asyncio.wait_for(entered.wait(), timeout=_HANG_GUARD_S)
        wakes.notify("other_operator")
        if queued == "public":
            wakes.notify("docs")
        elif queued == "resync":
            wakes.resync()
        elif queued == "heartbeat":
            wakes.wake_all()
        release.set()
        if change == "demoted" and queued in {"public", "resync"}:
            expected = (
                'data: ["docs"]\n\n'
                if queued == "public"
                else "event: resync\ndata: {}\n\n"
            )
            assert await asyncio.wait_for(pending, timeout=_HANG_GUARD_S) == expected
        elif queued in {"heartbeat", "heartbeat_snapshot"}:
            assert (
                await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
                == "event: heartbeat\ndata: {}\n\n"
            )
            if queued == "heartbeat_snapshot":
                pending = asyncio.create_task(anext(frames))
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
                assert (
                    await asyncio.wait_for(pending, timeout=0.6)
                    == "event: heartbeat\ndata: {}\n\n"
                )
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
            assert (
                await asyncio.wait_for(pending, timeout=0.6)
                == "event: heartbeat\ndata: {}\n\n"
            )
            assert asyncio.get_running_loop().time() - started >= 0.2
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


@pytest.mark.parametrize("change", ["revoked", "expired"])
@pytest.mark.parametrize("when", ["ready", "change", "resync"])
async def test_original_operator_key_is_reauthenticated_before_private_frames(
    isolated_engine, monkeypatch, change, when
) -> None:
    """A real operator key losing validity silently loses its original subscriptions."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed, seed.begin():
        seed.add(User(user_id="operator", role=Role.ADMIN))
        await seed.flush()
        seed.add(
            Identity(provider=_PROVIDER, subject="user_operator", user_id="operator")
        )
    principals = DatabasePrincipalRepository(factory)
    keys = ApiKeyRepository(factory, principals)
    key = await keys.issue("operator")
    identity = ApiKeyIdentity(
        OidcIdentity(
            IdentitySettings(
                workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
            ),
            principals,
        ),
        keys,
        "ge-sk-",
    )
    headers = {"Authorization": f"Bearer {key}"}
    viewer = await identity.authenticate(headers)
    assert viewer is not None and viewer.is_admin
    wakes = LiveWakes()
    monkeypatch.setattr(live_router, "live_wakes", wakes)
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 0)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/live/stream",
            "headers": [
                (name.lower().encode(), value.encode())
                for name, value in headers.items()
            ],
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    sessionmaker=factory,
                    services=SimpleNamespace(
                        identity=identity, runner=object(), runners={}
                    ),
                )
            ),
        },
        receive=AsyncMock(return_value={"type": "http.request", "body": b""}),
    )
    response = await live_router.stream_changes(
        request, viewer, s=["docs", "docs_drafts"]
    )
    frames = aiter(response.body_iterator)
    assert isinstance(frames, AsyncGenerator)
    if when != "ready":
        assert await anext(frames) == 'event: ready\ndata: ["docs", "docs_drafts"]\n\n'
    prefix = key.removeprefix("ge-sk-").partition(".")[0]
    async with factory() as writer, writer.begin():
        await writer.execute(
            sa.update(ApiKey)
            .where(ApiKey.prefix == prefix)
            .values(
                **{
                    "revoked_at" if change == "revoked" else "expires_at": datetime.now(
                        UTC
                    )
                }
            )
        )
    unchanged = await principals.principal_for("operator")
    assert unchanged is not None and unchanged.role is Role.ADMIN
    pending = None
    try:
        if when == "ready":
            assert await anext(frames) == "event: ready\ndata: []\n\n"
        else:
            held = _rechecks(monkeypatch, wakes)
            pending = asyncio.create_task(anext(frames))
            if when == "resync":
                answered = _account_answered(monkeypatch, identity)
                wakes.resync()
                # The account check answers first, while every subject is still open.
                await asyncio.wait_for(answered.wait(), timeout=_HANG_GUARD_S)
            else:
                wakes.notify("docs_drafts")
            await held.answer(pending)
            assert wakes._by_subject == {}
            wakes.notify("docs")
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
            wakes.wake_all()
            assert (
                await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
                == "event: heartbeat\ndata: {}\n\n"
            )
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


@pytest.mark.parametrize("expired", [False, True])
async def test_configured_oidc_stream_rechecks_the_original_token_expiry(
    isolated_engine, monkeypatch, expired
) -> None:
    """Real signed-token verification rejects expiry with no external network access."""
    _factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.ADMIN)
    await anext(frames)
    if expired:
        monkeypatch.setattr(
            jwt.api_jwt,
            "datetime",
            SimpleNamespace(now=lambda tz: datetime.now(tz) + timedelta(hours=1)),
        )
    held = _rechecks(monkeypatch, wakes)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        if expired:
            await held.answer(pending)
            wakes.wake_all()
            assert (
                await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
                == "event: heartbeat\ndata: {}\n\n"
            )
        else:
            held.release.set()
            assert (
                await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
                == 'data: ["docs_drafts"]\n\n'
            )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_reauthentication_cannot_transfer_a_stream_to_another_account(
    isolated_engine, monkeypatch
) -> None:
    """A configured identity's changed mapping cannot authorize the original stream."""
    identities = {"operator": Principal(user_id="operator", role=Role.ADMIN)}
    identity = DevHeaderIdentity(principals=identities)
    _factory, wakes, frames = await _stream(
        isolated_engine, monkeypatch, Role.CONTRIBUTOR, identity=identity
    )
    await anext(frames)
    held = _rechecks(monkeypatch, wakes)
    identities["operator"] = Principal(user_id="another_account", role=Role.ADMIN)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        await held.answer(pending)
        assert wakes._by_subject == {}
        wakes.notify("docs")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(pending, timeout=_HANG_GUARD_S)
            == "event: heartbeat\ndata: {}\n\n"
        )
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_slow_jwks_refresh_does_not_delay_heartbeat_or_public_notice(
    isolated_engine, monkeypatch
) -> None:
    """A private lookup cannot delay the scheduled heartbeat or public changes."""
    entered, release = asyncio.Event(), asyncio.Event()
    slow = False

    async def jwks(_request):
        """Hold the real configured JWKS refresh until the heartbeat was sent."""
        if slow:
            entered.set()
            await release.wait()
        return None

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    identity, headers = _oidc_identity(
        DatabasePrincipalRepository(factory), handler=jwks
    )
    _, wakes, frames = await _stream(
        isolated_engine,
        monkeypatch,
        Role.DEV,
        identity=identity,
        identity_headers=headers,
    )
    assert (
        await anext(frames)
        == 'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
    )
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 1)
    identity._expires_at = identity._refresh_after = 0
    slow = True
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        await asyncio.wait_for(entered.wait(), 5)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(asyncio.shield(pending), 0.5)
            == "event: heartbeat\ndata: {}\n\n"
        )
        pending = asyncio.create_task(anext(frames))
        wakes.notify("docs")
        assert (
            await asyncio.wait_for(asyncio.shield(pending), 0.5) == 'data: ["docs"]\n\n'
        )
        pending = asyncio.create_task(anext(frames))
        wakes.wake_all()
        assert (
            await asyncio.wait_for(asyncio.shield(pending), 0.5)
            == "event: heartbeat\ndata: {}\n\n"
        )
        pending = asyncio.create_task(anext(frames))
        release.set()
        assert await asyncio.wait_for(pending, 5) == 'data: ["docs_drafts"]\n\n'
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_simultaneous_account_loss_discards_verified_private_wake(
    isolated_engine, monkeypatch
) -> None:
    """An account loss wins even when a credential check completes together."""
    _, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    auth_entered, account_entered, release = (asyncio.Event() for _ in range(3))
    original = OidcIdentity.authenticate_for_stream

    async def held_authenticate(identity, headers):
        """Return the previous valid credential result after both lookups start."""
        result = await original(identity, headers)
        auth_entered.set()
        await release.wait()
        return result

    async def lost_account(_identity, _user_id):
        """Return the account loss at the same time as credential verification."""
        account_entered.set()
        await release.wait()
        return None

    monkeypatch.setattr(OidcIdentity, "authenticate_for_stream", held_authenticate)
    monkeypatch.setattr(OidcIdentity, "principal_for", lost_account)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs")
        wakes.notify("docs_drafts")
        await asyncio.wait_for(auth_entered.wait(), 5)
        await asyncio.wait_for(account_entered.wait(), 5)
        release.set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(pending), 0.1)
        wakes.wake_all()
        assert await asyncio.wait_for(pending, 2) == "event: heartbeat\ndata: {}\n\n"
        assert wakes._by_subject == {}
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_private_notice_is_rechecked_after_public_batch(
    isolated_engine, monkeypatch
) -> None:
    """Demotion during a batch cannot reuse an earlier credential check."""
    factory, wakes, frames = await _stream(isolated_engine, monkeypatch, Role.DEV)
    await anext(frames)
    monkeypatch.setattr(live_router, "BATCH_SECONDS", 0.4)
    entered, release, verified = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = OidcIdentity.authenticate_for_stream
    calls = 0

    async def held_authenticate(identity, headers):
        """Delay the first verification and record subsequent rechecks."""
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        result = await original(identity, headers)
        if calls == 1:
            verified.set()
        return result

    monkeypatch.setattr(OidcIdentity, "authenticate_for_stream", held_authenticate)
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        await asyncio.wait_for(entered.wait(), 5)
        wakes.notify("docs")
        assert await asyncio.wait_for(pending, 2) == 'data: ["docs"]\n\n'
        pending = asyncio.create_task(anext(frames))
        release.set()
        await asyncio.wait_for(verified.wait(), 5)
        await _revoke(factory, "demoted")
        await asyncio.sleep(0.6)
        wakes.wake_all()
        assert await asyncio.wait_for(pending, 2) == "event: heartbeat\ndata: {}\n\n"
        assert calls >= 2
        assert "docs_drafts" not in wakes._by_subject
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_slow_initial_verification_admits_only_public_until_confirmed(
    isolated_engine, monkeypatch
) -> None:
    """Initial credential verification cannot stall public readiness or heartbeats."""
    entered, release = asyncio.Event(), asyncio.Event()
    slow = False

    async def jwks(_request):
        """Hold discovery after the request's initial authentication."""
        if slow:
            entered.set()
            await release.wait()
        return None

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    identity, headers = _oidc_identity(
        DatabasePrincipalRepository(factory), handler=jwks
    )
    _, wakes, frames = await _stream(
        isolated_engine,
        monkeypatch,
        Role.DEV,
        identity=identity,
        identity_headers=headers,
    )
    identity._expires_at = identity._refresh_after = 0
    slow = True
    pending = asyncio.create_task(anext(frames))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        wakes.wake_all()
        assert (
            await asyncio.wait_for(pending, 0.5) == 'event: ready\ndata: ["docs"]\n\n'
        )
        assert (
            await asyncio.wait_for(anext(frames), 0.5)
            == "event: heartbeat\ndata: {}\n\n"
        )
        release.set()
        assert await asyncio.wait_for(anext(frames), 5) == (
            'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
        )
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()


async def test_transient_jwks_outage_recovers_private_and_preserves_public(
    isolated_engine, monkeypatch
) -> None:
    """A JWKS outage withholds private frames but keeps public delivery and retries."""
    failed = asyncio.Event()
    outage = False
    now = [100.0]

    async def jwks(_request):
        """Make a real configured key discovery fail until the service recovers."""
        if outage:
            failed.set()
            return httpx.Response(503)
        return None

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    oidc, headers = _oidc_identity(
        DatabasePrincipalRepository(factory), handler=jwks, clock=lambda: now[0]
    )
    identity = ApiKeyIdentity(oidc, AsyncMock(), "ge-sk-")
    monkeypatch.setattr(live_router, "_AUTH_RETRY_SECONDS", 0.05, raising=False)
    _, wakes, frames = await _stream(
        isolated_engine,
        monkeypatch,
        Role.DEV,
        identity=identity,
        identity_headers=headers,
    )
    assert (
        await anext(frames)
        == 'event: ready\ndata: ["docs", "docs_drafts", "other_operator"]\n\n'
    )
    oidc._expires_at = oidc._refresh_after = 0
    outage = True
    pending = asyncio.create_task(anext(frames))
    try:
        wakes.notify("docs_drafts")
        await asyncio.wait_for(failed.wait(), 5)
        wakes.notify("docs")
        assert (
            await asyncio.wait_for(asyncio.shield(pending), 0.5) == 'data: ["docs"]\n\n'
        )
        pending = asyncio.create_task(anext(frames))
        outage = False
        now[0] += 31
        assert await asyncio.wait_for(pending, 1) == 'data: ["docs_drafts"]\n\n'
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await frames.aclose()
