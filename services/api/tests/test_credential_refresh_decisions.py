"""Mocked credential rotation, preflight and committed-row decisions (K3)."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from credential_vault_support import NOW, Vault, stored_key
from endpoint_reads_support import MemoryStore
from selected_reads_support import selected_rows
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ge_api.db.tables import CredentialRenewal, UserCredential
from ge_api.services import credentials as service
from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
    RefreshedAuth,
    SubscriptionRefresh,
)
from ge_core.models.credential import CredentialKind, CredentialProvider

OWNER = "owner"
PAIR = (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION)
OTHER_PAIR = (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION)
OLD = NOW - timedelta(minutes=10)
FUTURE = NOW + timedelta(days=2)
MATERIAL = "fixture-old-material"
ROTATED = "fixture-new-material"
LEAD = timedelta(hours=1)


def saved(*, ref=None, identifier=None, pair=PAIR, **fields):
    """Use the merged factory for an unpersisted credential metadata row."""
    fields.setdefault("label", f"Fixture {identifier or uuid4()}")
    row = stored_key(*pair, secret_ref=ref or f"file:fixture-{uuid4()}", **fields)
    if identifier is not None:
        row.credential_id = UUID(int=identifier)
    return row


class RefreshVault(Vault):
    """Add only the transaction/lock seams that the K3 tests need."""

    def __init__(self, *rows, bind=None):
        """Keep committed row/query behavior from Vault and record refresh calls."""
        super().__init__(*rows)
        self.bind = bind
        self.log = []
        self.autoflush_off = False
        #: The claims on renewals that refinement jobs' requests committed.
        self.claims = []
        #: The refresh locks this transaction holds now, and what others commit while it
        #: waits for the first.
        self.held = []
        self.meanwhile = []

    @asynccontextmanager
    async def begin_nested(self):
        """A savepoint: going back to it gives up the locks taken since, as Postgres
        does with a transaction's advisory locks."""
        before = list(self.held)

        async def rollback():
            """Go back to the savepoint."""
            self.held = before

        yield SimpleNamespace(rollback=rollback)

    @property
    def no_autoflush(self):
        """Model the session's no-autoflush scope used by preflight reads."""

        @contextmanager
        def scope():
            """Preserve the previous autoflush state across a nested scope."""
            old = self.autoflush_off
            self.autoflush_off = True
            try:
                yield
            finally:
                self.autoflush_off = old

        return scope()

    @property
    def identity_map(self):
        """The actual identity keys this modeled session has already loaded."""
        return {
            sa.orm.util.identity_key(UserCredential, identifier): row
            for identifier, row in self.loaded.items()
        }

    async def execute(self, statement, params=None):
        """Accept the exact refresh lock statement/key or the base scoped update."""
        if isinstance(statement, sa.TextClause):
            assert statement.compare(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")
            )
            assert params is not None and set(params) == {"k"}
            self.log.append(("lock", params["k"]))
            self.held.append(params["k"])
            self.claims += self.meanwhile
            self.meanwhile = []
            return SimpleNamespace(rowcount=0)
        assert params is None
        if isinstance(statement, sa.Select):
            found = selected_rows(statement, self.claims, now=NOW)
            return SimpleNamespace(one_or_none=lambda: found[0] if found else None)
        return await super().execute(statement)

    async def get(self, entity, identifier):
        """Record and answer the identity read through the shared vault."""
        self.log.append(("get", identifier))
        return await super().get(entity, identifier)

    async def refresh(self, row):
        """Reread the stored row, honoring edits queued in the shared helper."""
        self.log.append(("refresh", row.credential_id))
        await super().refresh(row)

    async def scalar(self, statement):
        """Record the actual row-lock and populate-existing request."""
        self.log.append(("select", statement))
        return await super().scalar(statement)

    async def scalars(self, statement):
        """Preflight's projection is executed in the no-autoflush scope."""
        self.log.append(("scalars", statement, self.autoflush_off))
        return await super().scalars(statement)

    async def flush(self):
        """Record the flush over the modeled loaded rows."""
        self.log.append("flush")
        await super().flush()


async def test_vault_projection_reads_committed_requested_column_in_statement_order():
    """A projected value is not an ORM row or an unflushed identity-map value."""
    first = saved(identifier=1, label="First")
    second = saved(identifier=2, label="Second")
    other = saved(identifier=3, label="Other", user_id="other-owner")
    vault = Vault(first, second, other)
    loaded = await vault.get(UserCredential, first.credential_id)
    loaded.label = "Unflushed local edit"
    query = (
        sa.select(UserCredential.label)
        .where(UserCredential.user_id == OWNER)
        .order_by(UserCredential.label.desc())
    )
    assert await vault.scalars(query) == ["Second", "First"]
    ids = sa.select(UserCredential.credential_id).where(UserCredential.label == "First")
    assert await vault.scalar(ids) == first.credential_id
    assert loaded.label == "Unflushed local edit"


@pytest.fixture
def io(monkeypatch):
    """Replace provider and material seams with synthetic local outcomes."""
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(service, "datetime", clock)
    rotated = RefreshedAuth(blob=ROTATED, expires_at=FUTURE, refreshed_at=NOW)
    refresh = AsyncMock(return_value=rotated)
    expiry = Mock(return_value=FUTURE)
    other_refresh = AsyncMock(return_value=rotated)
    other_expiry = Mock(return_value=FUTURE)
    rows = {
        PAIR: SubscriptionRefresh(refresh, expiry, LEAD, covers_run=True),
        OTHER_PAIR: SubscriptionRefresh(
            other_refresh, other_expiry, timedelta(hours=5)
        ),
    }
    monkeypatch.setattr(service, "SUBSCRIPTION_REFRESH", rows)
    display, cleanup, discard = Mock(), Mock(), Mock()
    registry_lock = AsyncMock()
    monkeypatch.setattr(service, "lock_secret_registry", registry_lock)
    monkeypatch.setattr(service, "store_credential_display", display)
    monkeypatch.setattr(service, "request_gateway_cleanup", cleanup)
    monkeypatch.setattr(service, "discard_secret", discard)
    return SimpleNamespace(
        clock=clock,
        rotated=rotated,
        refresh=refresh,
        expiry=expiry,
        other_refresh=other_refresh,
        other_expiry=other_expiry,
        registry_lock=registry_lock,
        display=display,
        cleanup=cleanup,
        discard=discard,
    )


async def with_material(**fields):
    """Create synthetic local material and its matching metadata row."""
    store = MemoryStore()
    ref = await store.put(MATERIAL)
    return store, saved(ref=ref, **fields)


@pytest.mark.parametrize(
    "case", ["unsupported", "revoked", "not-due", "reread-not-due", "missing", "due"]
)
async def test_stage_reads_under_exact_refresh_lock_before_mock_provider(
    io, monkeypatch, case
):
    """Reread the named row, refuse/skip invalid metadata, and stage only due work."""
    store, row = await with_material(
        pair=(CredentialProvider.OPENAI, CredentialKind.API_KEY)
        if case == "unsupported"
        else PAIR,
        expires_at=FUTURE if case == "not-due" else OLD,
        revoked_at=OLD if case == "revoked" else None,
    )
    if case == "missing":
        await store.delete(row.secret_ref)
    vault = RefreshVault(row)
    if case == "reread-not-due":
        vault.edits.append((row.credential_id, {"expires_at": FUTURE}))
    http = object()
    original_get = store.get
    reads = []

    async def get(ref):
        """Read only the captured row's ref after its locked reread."""
        reads.append(ref)
        assert vault.log[:3] == [
            ("lock", f"ge:credential-refresh:{row.credential_id}"),
            ("get", row.credential_id),
            ("refresh", row.credential_id),
        ]
        return await original_get(ref)

    monkeypatch.setattr(store, "get", get)
    kwargs = dict(
        credential_id=row.credential_id, user_id=OWNER, http=http, now=NOW, within=LEAD
    )
    if case in {"unsupported", "revoked", "missing"}:
        reason = {
            "unsupported": "does not support refresh",
            "revoked": "revoked",
            "missing": "material is unavailable",
        }[case]
        with pytest.raises(service.CredentialUnusable, match=reason):
            await service._stage_credential_refresh(vault.session, store, **kwargs)
    else:
        staged = await service._stage_credential_refresh(vault.session, store, **kwargs)
        if case in {"not-due", "reread-not-due"}:
            assert staged is None
            assert vault.loaded[row.credential_id].expires_at == FUTURE
        else:
            assert (
                staged.credential_id,
                staged.user_id,
                staged.source_ref,
                staged.refreshed,
            ) == (
                row.credential_id,
                OWNER,
                row.secret_ref,
                io.rotated,
            )
    assert vault.log == [
        ("lock", f"ge:credential-refresh:{row.credential_id}"),
        ("get", row.credential_id),
        ("refresh", row.credential_id),
    ]
    assert reads == ([row.secret_ref] if case in {"missing", "due"} else [])
    if case == "due":
        io.refresh.assert_awaited_once_with(MATERIAL, http=http, now=NOW)
    else:
        io.refresh.assert_not_awaited()
    io.registry_lock.assert_not_awaited()


@pytest.mark.parametrize("seconds", [1, 0])
async def test_a_refresh_leaves_a_sign_in_alone_while_a_job_sends_it_back(io, seconds):
    """The job's CLI spent the saved token, so spending it here too could end every
    copy. The refusal is the one for a provider that is down; a claim that ran out
    stops nothing, nor does one on another sign-in."""
    store, row = await with_material(expires_at=OLD)
    vault = RefreshVault(row)
    ends = NOW + timedelta(seconds=seconds)
    vault.claims = [
        CredentialRenewal(credential_id=held, claim_id=uuid4(), ends_at=until)
        for held, until in ((row.credential_id, ends), (uuid4(), FUTURE))
    ]
    refresh = service._stage_credential_refresh(
        vault.session,
        store,
        credential_id=row.credential_id,
        user_id=OWNER,
        http=None,
        now=NOW,
        within=LEAD,
    )
    if seconds:
        with pytest.raises(OAuthRefreshUnavailable, match="under way"):
            await refresh
        io.refresh.assert_not_awaited()
    else:
        assert (await refresh).refreshed == io.rotated


@pytest.mark.parametrize("claimed", ["before", "while it waited", None])
async def test_a_batch_holds_no_lock_on_a_sign_in_that_a_job_sends_back(io, claimed):
    """The job's save waits for that lock with the only token that still works. The
    batch goes on to its next sign-in, whose provider may take longer than the claim
    lasts. With no claim it keeps both, so nobody spends a token it has yet to save."""
    store, row = await with_material(expires_at=OLD, identifier=1)
    other = saved(ref=await store.put(MATERIAL), expires_at=OLD, identifier=2)
    vault = RefreshVault(row, other)
    if claimed:
        claim = CredentialRenewal(
            credential_id=row.credential_id, claim_id=uuid4(), ends_at=FUTURE
        )
        (vault.claims if claimed == "before" else vault.meanwhile).append(claim)
    locks = [service.refresh_lock_key(c.credential_id) for c in (row, other)]
    asked = []

    async def refresh(blob, **_kwargs):
        """The provider, asked while the batch holds these locks."""
        asked.append(list(vault.held))
        return io.rotated

    io.refresh.side_effect = refresh
    done, _ = await service._preflight_refresh_batch(
        vault.session,
        store,
        owners={row.credential_id: OWNER, other.credential_id: OWNER},
        now=NOW,
        http=None,
    )
    assert asked == ([locks[1:]] if claimed else [locks[:1], locks])
    assert list(done) == [c.credential_id for c in (row, other)][bool(claimed) :]


async def test_a_launch_that_need_not_refresh_keeps_no_lock_from_a_job(io):
    """Its transaction goes on, and the job's save would wait for all of it."""
    store, row = await with_material(expires_at=FUTURE)
    vault = RefreshVault(row)
    vault.claims = [
        CredentialRenewal(
            credential_id=row.credential_id, claim_id=uuid4(), ends_at=FUTURE
        )
    ]
    found = await service.refresh_subscription_credential_if_due(
        vault.session,
        store,
        credential_id=row.credential_id,
        user_id=OWNER,
        within=LEAD,
    )
    assert (found, vault.held) == (None, [])
    io.refresh.assert_not_awaited()


async def test_publish_refuses_changed_or_revoked_captured_row_before_writes(
    io, monkeypatch
):
    """The staged refresh must still match the committed owner, ID and ref."""
    store, row = await with_material(expires_at=OLD)
    vault = RefreshVault(row)
    staged = service._StagedCredentialRefresh(
        row.credential_id, OWNER, row.secret_ref, io.rotated
    )
    put = AsyncMock(wraps=store.put)
    monkeypatch.setattr(store, "put", put)
    # First simulate an independent committed replacement, then a revoked row.
    for fields in (
        {
            "secret_ref": "file:another-fixture-ref",
            "revoked_at": None,
            "user_id": OWNER,
        },
        {"secret_ref": row.secret_ref, "revoked_at": OLD, "user_id": OWNER},
        {"secret_ref": row.secret_ref, "revoked_at": None, "user_id": "other-owner"},
    ):
        vault.stored[row.credential_id].update(fields)
        with pytest.raises(service.CredentialUnusable, match="changed or was revoked"):
            await service._publish_credential_refresh(vault.session, store, staged)
    put.assert_not_awaited()
    assert vault.locked == []
    io.display.assert_not_called()
    io.discard.assert_not_called()
    io.cleanup.assert_not_called()
    assert vault.log[-1][0] == "select"
    for _, statement in vault.log:
        assert statement._for_update_arg is not None
        assert statement.get_execution_options()["populate_existing"] is True


@pytest.mark.parametrize("wrapper", ["always", "due", "not-due", "rotated"])
async def test_refresh_wrappers_publish_exact_row_and_keep_old_material_for_cleanup(
    io, monkeypatch, wrapper
):
    """Publication changes only the matching row, then queues old-ref cleanup."""
    store, row = await with_material(expires_at=FUTURE if wrapper == "not-due" else OLD)
    foreign = saved(user_id="other-owner")
    vault = RefreshVault(row, foreign)
    http = object()
    old_ref = row.secret_ref
    trace = []
    original_put = store.put

    async def registry(session):
        """Record the registry lock before the matching publication query."""
        assert session is vault.session
        assert vault.locked == []
        trace.append("registry")

    async def put(blob):
        """The selected row must already be locked before writing new material."""
        assert vault.locked == [row.credential_id]
        trace.append("put")
        return await original_put(blob)

    io.registry_lock.side_effect = registry
    monkeypatch.setattr(store, "put", put)
    io.display.side_effect = lambda _row: trace.append("display")
    io.cleanup.side_effect = lambda _session: trace.append("cleanup")
    io.discard.side_effect = lambda _session, _ref: trace.append("discard")
    if wrapper == "rotated":
        result = await service.publish_rotated_sign_in(
            vault.session,
            store,
            credential_id=row.credential_id,
            user_id=OWNER,
            source_ref=old_ref,
            blob=ROTATED,
        )
    elif wrapper == "always":
        result = await service.refresh_subscription_credential(
            vault.session,
            store,
            credential_id=row.credential_id,
            user_id=OWNER,
            http=http,
            now=NOW,
        )
    else:
        result = await service.refresh_subscription_credential_if_due(
            vault.session,
            store,
            credential_id=row.credential_id,
            user_id=OWNER,
            within=LEAD,
            http=http,
        )
    if wrapper == "not-due":
        assert result is None
        assert trace == []
        assert vault.locked == []
        io.refresh.assert_not_awaited()
        return
    assert result.credential_id == row.credential_id and result.secret_ref != old_ref
    assert result.expires_at == FUTURE
    assert await store.get(result.secret_ref) == ROTATED
    assert await store.get(old_ref) == MATERIAL
    assert vault.stored[foreign.credential_id]["secret_ref"] == foreign.secret_ref
    assert trace == ["registry", "put", "display", "cleanup", "discard"]
    assert vault.log[-1] == "flush"
    io.display.assert_called_once_with(result)
    io.cleanup.assert_called_once_with(vault.session)
    io.discard.assert_called_once_with(vault.session, old_ref)
    io.registry_lock.assert_awaited_once_with(vault.session)
    if wrapper == "rotated":
        io.refresh.assert_not_awaited()
        io.expiry.assert_called_once_with(ROTATED)
    else:
        io.refresh.assert_awaited_once()
        assert io.refresh.await_args.args == (MATERIAL,)
        assert io.refresh.await_args.kwargs["http"] is http
        io.expiry.assert_not_called()


def test_row_expiry_uses_pair_reader_or_no_reader(io, monkeypatch):
    """Dispatch expiry reads by the stored provider/kind, using only fake readers."""
    fallback_pair = (CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION)
    fallback = Mock(return_value=OLD)
    monkeypatch.setattr(service, "SIGN_IN_EXPIRY", {fallback_pair: fallback})
    assert service._row_expiry(*PAIR, MATERIAL) == FUTURE
    assert service._row_expiry(*fallback_pair, MATERIAL) == OLD
    assert (
        service._row_expiry(CredentialProvider.OPENAI, CredentialKind.API_KEY, MATERIAL)
        is None
    )
    io.expiry.assert_called_once_with(MATERIAL)
    fallback.assert_called_once_with(MATERIAL)


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "not-staged",
        "refused-known",
        "refused-unknown",
        "unavailable-expired",
        "unavailable-not-expired",
        "unusable-expired",
        "publish-refused",
    ],
)
async def test_batch_stages_in_id_order_then_publishes_and_retains_completed_rotations(
    io, monkeypatch, case
):
    """Stage due rows before publishing; preserve completed rotations and refusal."""
    good = saved(identifier=2, expires_at=OLD, ref="file:good-fixture")
    tested = saved(
        identifier=1,
        label="Test login",
        ref="file:test-fixture",
        expires_at=None
        if case == "refused-unknown"
        else NOW + timedelta(minutes=10)
        if case == "unavailable-not-expired"
        else OLD,
    )
    not_due = saved(identifier=3, expires_at=FUTURE)
    foreign = saved(identifier=4, user_id="other-owner", expires_at=OLD)
    missing = UUID(int=5)
    vault = RefreshVault(good, tested, not_due, foreign)
    store, client = MemoryStore(), object()
    events = []
    due_lead = LEAD + timedelta(minutes=30)

    async def stage(
        session, actual_store, *, credential_id, user_id, http, now, within
    ):
        """Return stage results based on the requested row and expiry window."""
        assert (session, actual_store, user_id, now, within) == (
            vault.session,
            store,
            OWNER,
            NOW,
            due_lead,
        )
        assert http is client
        assert credential_id in {good.credential_id, tested.credential_id}
        events.append(("stage", credential_id))
        if credential_id == tested.credential_id:
            if case.startswith("refused-"):
                raise OAuthRefreshRefused("mock provider refusal")
            if case.startswith("unavailable-"):
                raise OAuthRefreshUnavailable("mock provider unavailable")
            if case == "unusable-expired":
                raise service.CredentialUnusable("mock unavailable material")
            if case == "not-staged":
                return None
        row = {good.credential_id: good, tested.credential_id: tested}[credential_id]
        return service._StagedCredentialRefresh(
            credential_id, OWNER, row.secret_ref, io.rotated
        )

    async def publish(session, actual_store, staged):
        """Publish the given staged row after both stage attempts; simulate refusal."""
        assert (session, actual_store) == (vault.session, store)
        assert events[:2] == [
            ("stage", tested.credential_id),
            ("stage", good.credential_id),
        ]
        events.append(("publish", staged.credential_id))
        if staged.credential_id == tested.credential_id and case == "publish-refused":
            raise service.CredentialUnusable("mock changed row")
        row = await vault.get(UserCredential, staged.credential_id)
        row.secret_ref = f"file:rotated-{staged.credential_id}"
        return row

    monkeypatch.setattr(service, "_stage_credential_refresh", stage)
    monkeypatch.setattr(service, "_publish_credential_refresh", publish)
    result, refusal = await service._preflight_refresh_batch(
        vault.session,
        store,
        owners={
            missing: OWNER,
            not_due.credential_id: OWNER,
            good.credential_id: OWNER,
            foreign.credential_id: OWNER,
            tested.credential_id: OWNER,
        },
        now=NOW,
        http=client,
        run_seconds=1800,
    )
    expected = {good.credential_id: f"file:rotated-{good.credential_id}"}
    if case == "success":
        expected[tested.credential_id] = f"file:rotated-{tested.credential_id}"
    assert result == expected
    assert events == [
        ("stage", tested.credential_id),
        ("stage", good.credential_id),
        *(
            [("publish", tested.credential_id)]
            if case in {"success", "publish-refused"}
            else []
        ),
        ("publish", good.credential_id),
    ]
    if case in {
        "refused-known",
        "unavailable-expired",
        "unusable-expired",
        "publish-refused",
    }:
        assert isinstance(refusal, service.CredentialUnusable)
        message = (
            "could not be refreshed before the run"
            if case == "refused-known"
            else "is expired and could not be refreshed"
            if case.endswith("expired")
            else "mock changed row"
        )
        assert message in str(refusal)
    else:
        assert refusal is None


@pytest.mark.parametrize("refused", [False, True])
async def test_committed_refresh_factory_exits_before_due_sign_in_refusal(
    io, monkeypatch, refused
):
    """The helper commits its modeled transaction before returning or refusing."""
    outer, inner = RefreshVault(bind=object()), RefreshVault()
    store, http = MemoryStore(), object()
    identifier = uuid4()
    owners = {identifier: OWNER}
    result = {identifier: "file:synthetic-rotated"}
    refusal = service.CredentialUnusable("mock refusal") if refused else None
    events = []

    @asynccontextmanager
    async def begin():
        """Record the modeled transaction begin and successful exit."""
        events.append("begin")
        yield inner.session
        events.append("commit")

    factory = Mock(return_value=SimpleNamespace(begin=begin))
    monkeypatch.setattr(service, "async_sessionmaker", factory)

    async def batch(session, actual_store, **kwargs):
        """Capture the exact batch input on the independent transaction."""
        assert (session, actual_store) == (inner.session, store)
        assert kwargs == {"owners": owners, "now": NOW, "http": http, "run_seconds": 60}
        events.append("batch")
        return result, refusal

    monkeypatch.setattr(service, "_preflight_refresh_batch", batch)
    if refused:
        with pytest.raises(service.CredentialUnusable, match="mock refusal"):
            await service.refresh_due_sign_ins(
                outer.session, store, owners, now=NOW, http=http, run_seconds=60
            )
    else:
        assert (
            await service.refresh_due_sign_ins(
                outer.session, store, owners, now=NOW, http=http, run_seconds=60
            )
            == result
        )
    factory.assert_called_once_with(
        bind=outer.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    assert events == ["begin", "batch", "commit"]


@pytest.mark.parametrize("case", ["empty", "not-due"])
async def test_preflight_refresh_skips_without_due_named_credentials(
    io, monkeypatch, case
):
    """The due projection filters stored rows; an empty set does no refresh work."""
    row = saved(expires_at=FUTURE)
    vault = RefreshVault(row)
    batch = AsyncMock()
    monkeypatch.setattr(service, "_committed_refresh_batch", batch)
    assert (
        await service.preflight_refresh(
            vault.session,
            MemoryStore(),
            user_id=OWNER,
            credential_ids=[None] if case == "empty" else [row.credential_id],
            now=NOW,
        )
        == []
    )
    if case == "empty":
        assert vault.log == []
    else:
        assert vault.log[0][0] == "scalars" and vault.log[0][2] is True
    batch.assert_not_awaited()


@pytest.mark.parametrize(
    "case", ["engine", "borrowed", "unbound", "busy", "refusal", "error"]
)
async def test_preflight_filters_due_ids_and_releases_engine_admission(
    io, monkeypatch, case
):
    """Only matching due IDs enter the batch; cached rows reread after commit."""
    due = saved(identifier=1, expires_at=NOW + timedelta(hours=2), ref="file:old-due")
    uncached = saved(identifier=2, expires_at=None, ref="file:old-uncached")
    other_provider = saved(
        identifier=3, pair=OTHER_PAIR, expires_at=NOW + timedelta(hours=6)
    )
    foreign = saved(identifier=4, user_id="other-owner", expires_at=OLD)
    revoked = saved(identifier=5, expires_at=OLD, revoked_at=OLD)
    unnamed = saved(identifier=6, expires_at=OLD)
    engine = Mock(spec=AsyncEngine)
    bind = (
        Mock(spec=AsyncConnection, engine=engine)
        if case == "borrowed"
        else None
        if case == "unbound"
        else engine
    )
    vault = RefreshVault(
        due, uncached, other_provider, foreign, revoked, unnamed, bind=bind
    )
    cached = await vault.get(UserCredential, due.credential_id)
    vault.log.clear()
    admitted = {engine} if case == "busy" else set()
    monkeypatch.setattr(service, "_PREFLIGHT_REFRESH_ADMITTED", admitted)
    store, http = MemoryStore(), object()
    refs = {
        due.credential_id: "file:committed-due",
        uncached.credential_id: "file:committed-uncached",
    }
    refusal = (
        service.CredentialUnusable("mock preflight refusal")
        if case == "refusal"
        else None
    )

    async def batch(session, actual_store, owners, **kwargs):
        """Simulate committed replacements without using the caller's identity map."""
        assert (session, actual_store) == (vault.session, store)
        assert owners == {due.credential_id: OWNER, uncached.credential_id: OWNER}
        assert kwargs == {"now": NOW, "http": http, "run_seconds": 7200}
        assert admitted == (set() if bind is None else {engine})
        if case == "error":
            raise RuntimeError("mock transaction error")
        for identifier, ref in refs.items():
            vault.stored[identifier]["secret_ref"] = ref
        return refs, refusal

    committed = AsyncMock(side_effect=batch)
    monkeypatch.setattr(service, "_committed_refresh_batch", committed)
    ids = [
        None,
        due.credential_id,
        uncached.credential_id,
        other_provider.credential_id,
        foreign.credential_id,
        revoked.credential_id,
        due.credential_id,
    ]
    options = dict(
        user_id=OWNER, credential_ids=ids, now=NOW, http=http, run_seconds=7200
    )
    if case == "busy":
        with pytest.raises(service.CredentialUnusable, match="refresh is busy"):
            await service.preflight_refresh(vault.session, store, **options)
        committed.assert_not_awaited()
        assert admitted == {engine}
    elif case == "error":
        with pytest.raises(RuntimeError, match="mock transaction error"):
            await service.preflight_refresh(vault.session, store, **options)
        assert admitted == set()
    else:
        if case == "refusal":
            with pytest.raises(
                service.CredentialUnusable, match="mock preflight refusal"
            ):
                await service.preflight_refresh(vault.session, store, **options)
        else:
            assert await service.preflight_refresh(
                vault.session, store, **options
            ) == list(refs)
        assert cached.secret_ref == refs[due.credential_id]
        assert [entry for entry in vault.log if entry[0] == "refresh"] == [
            ("refresh", due.credential_id)
        ]
        assert uncached.credential_id not in vault.loaded
        assert admitted == set()
    assert vault.log[0][0] == "scalars" and vault.log[0][2] is True


async def test_preflight_probe_disabled_never_reads_material(io, monkeypatch):
    """A disabled probe does not read rows or open a provider client."""
    vault = RefreshVault()
    probe = AsyncMock()
    factory = Mock(side_effect=AssertionError("disabled probe opened a client"))
    monkeypatch.setattr(service, "httpx", SimpleNamespace(AsyncClient=factory))
    monkeypatch.setattr(service, "probe_credential", probe)
    assert (
        await service.preflight_probe(
            vault.session,
            MemoryStore(),
            user_id=OWNER,
            credential_ids=[uuid4()],
            now=NOW,
            enabled=False,
        )
        == []
    )
    assert vault.log == []
    probe.assert_not_awaited()
    factory.assert_not_called()


@pytest.mark.parametrize("provided_client", [False, True])
async def test_preflight_probe_filters_rows_and_uses_mocked_verdicts(
    io, monkeypatch, provided_client
):
    """Deduplicate IDs and report only synthetic accepted/inconclusive probe results."""
    store = MemoryStore()
    rows = []
    for index, state in enumerate(
        ("accepted", "unavailable", "no-probe", "revoked", "missing"), 1
    ):
        ref = (
            await store.put(f"fixture-{state}")
            if state != "missing"
            else "file:missing-fixture"
        )
        rows.append(
            saved(
                identifier=index,
                pair=(CredentialProvider.OPENAI, CredentialKind.API_KEY),
                ref=ref,
                revoked_at=OLD if state == "revoked" else None,
            )
        )
    vault = RefreshVault(*rows)
    client = object()
    entered = []

    class Client:
        """A client context that allocates only the synthetic sentinel."""

        async def __aenter__(self):
            """Expose the created client."""
            entered.append("enter")
            return client

        async def __aexit__(self, *_args):
            """Release the modeled client."""
            entered.append("exit")

    factory = Mock(return_value=Client())
    monkeypatch.setattr(service, "httpx", SimpleNamespace(AsyncClient=factory))

    async def probe(provider, kind, material, *, http):
        """Return the classified verdict for the exact synthetic material."""
        assert (provider, kind, http) == (
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            client,
        )
        return {
            "fixture-accepted": ProbeResult(ProbeVerdict.ACCEPTED, "mock accepted"),
            "fixture-unavailable": ProbeResult(
                ProbeVerdict.UNAVAILABLE, "mock unavailable"
            ),
            "fixture-no-probe": None,
        }[material]

    fake = AsyncMock(side_effect=probe)
    monkeypatch.setattr(service, "probe_credential", fake)
    ids = [None, *(row.credential_id for row in rows), uuid4(), rows[0].credential_id]
    result = await service.preflight_probe(
        vault.session,
        store,
        user_id=OWNER,
        credential_ids=ids,
        now=NOW,
        http=client if provided_client else None,
    )
    assert result == [rows[0].credential_id, rows[1].credential_id]
    assert fake.await_args_list == [
        call(
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            f"fixture-{state}",
            http=client,
        )
        for state in ("accepted", "unavailable", "no-probe")
    ]
    assert entered == ([] if provided_client else ["enter", "exit"])
    assert factory.call_count == (0 if provided_client else 1)
    io.display.assert_not_called()


@pytest.mark.parametrize("case", ["local", "independent", "gone"])
async def test_preflight_rejected_verdict_records_revocation_then_refuses(
    io, monkeypatch, case
):
    """A mocked rejected verdict follows the revocation write result before refusal."""
    store, row = await with_material(
        pair=(CredentialProvider.OPENAI, CredentialKind.API_KEY)
    )
    vault = RefreshVault(row)
    client = object()
    persisted = saved(
        pair=(CredentialProvider.OPENAI, CredentialKind.API_KEY), revoked_at=NOW
    )
    persisted.credential_id = row.credential_id
    persisted.display_health = "revoked"
    persisted.display_unusable_reason = "fixture revoked"
    persisted.display_next_at = None
    persisted.display_generation = 7
    revocation = AsyncMock(
        return_value=(case != "local", persisted if case == "independent" else None)
    )
    probe = AsyncMock(return_value=ProbeResult(ProbeVerdict.REJECTED, "mock rejected"))
    monkeypatch.setattr(service, "_persist_revocation", revocation)
    monkeypatch.setattr(service, "probe_credential", probe)
    with pytest.raises(service.CredentialUnusable, match="was rejected"):
        await service.preflight_probe(
            vault.session,
            store,
            user_id=OWNER,
            credential_ids=[row.credential_id],
            now=NOW,
            http=client,
        )
    revocation.assert_awaited_once_with(vault.session, row.credential_id, NOW)
    probe.assert_awaited_once_with(
        CredentialProvider.OPENAI, CredentialKind.API_KEY, MATERIAL, http=client
    )
    loaded = vault.loaded[row.credential_id]
    if case == "local":
        assert loaded.revoked_at == NOW
        io.display.assert_called_once_with(loaded, now=NOW)
        io.discard.assert_called_once_with(vault.session, row.secret_ref)
    else:
        io.display.assert_not_called()
        io.discard.assert_not_called()
        if case == "independent":
            assert (
                loaded.revoked_at,
                loaded.display_health,
                loaded.display_unusable_reason,
                loaded.display_next_at,
                loaded.display_generation,
            ) == (
                NOW,
                "revoked",
                "fixture revoked",
                None,
                7,
            )
        else:
            assert loaded.revoked_at is None
    assert vault.log[-1] == "flush"
