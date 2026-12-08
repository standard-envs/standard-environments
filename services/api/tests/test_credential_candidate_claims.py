"""Mocked credential candidate and claim decisions; only synthetic metadata."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID, uuid4

import pytest
from credential_vault_support import Vault, use_roster
from custom_benchmarks_unit_support import Result, Scalars
from selected_reads_support import bound, passes
from sqlalchemy.orm.attributes import set_committed_value

from ge_api.db.tables import (
    JobGatewayRoute,
    JobLogRedactionContext,
    ModelEndpoint,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_api.services import credentials as creds
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

NOW = datetime(2026, 12, 8, tzinfo=UTC)
OWNER = "synthetic-owner"
MATERIAL = "synthetic-fixture-not-a-key"


def credential(**values: Any) -> UserCredential:
    """A non-persisted vault row, containing metadata and an invented reference."""
    base = {
        "credential_id": uuid4(),
        "user_id": OWNER,
        "provider": CredentialProvider.OPENAI,
        "kind": CredentialKind.API_KEY,
        "label": f"fixture-{uuid4()}",
        "secret_ref": f"synthetic:{uuid4()}",
        "fingerprint": "synthetic-digest",
        "hint": "fixture",
        "is_default": False,
        "created_at": NOW,
        "last_used_at": None,
        "expires_at": None,
        "revoked_at": None,
    }
    return UserCredential(**(base | values))


async def test_record_use_updates_loaded_metadata_only_for_given_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful stamp follows the exact selected metadata row in memory."""
    current = credential()
    unrelated = credential()
    session = object()

    async def stamp(session_arg: Any, column: Any, key: Any, moment: datetime) -> bool:
        """A boundary double that only records the requested row and column."""
        assert session_arg is session
        assert column is UserCredential.last_used_at
        assert moment == NOW
        return bound(key) == [current.credential_id]

    stamp_mock = AsyncMock(side_effect=stamp)
    monkeypatch.setattr(creds, "stamp_last_used", stamp_mock)

    await creds.record_credential_use(session, current.credential_id, NOW, current)

    stamp_mock.assert_awaited_once()
    assert current.last_used_at == NOW
    assert unrelated.last_used_at is None


async def test_record_use_skips_loaded_row_when_stamp_did_not_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recent committed timestamp is not overwritten in the loaded metadata."""
    row = credential(last_used_at=NOW - timedelta(seconds=30))
    stamp = AsyncMock(return_value=False)
    monkeypatch.setattr(creds, "stamp_last_used", stamp)
    session = object()

    await creds.record_credential_use(session, row.credential_id, NOW, row)

    assert row.last_used_at == NOW - timedelta(seconds=30)
    args = stamp.await_args.args
    assert args[0] is session and args[1] is UserCredential.last_used_at
    assert bound(args[2]) == [row.credential_id]
    assert args[3] == NOW


def test_empty_requirements_do_not_read_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """No agents means no roster lookup."""
    roster = Mock(return_value=[])
    monkeypatch.setattr(creds, "native_agent_definitions", roster)
    assert creds.credential_requirements_for_agents([]) == []
    roster.assert_not_called()


def test_agent_requirements_share_one_roster_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each requested agent resolves against the same definition snapshot."""
    alpha = SimpleNamespace(name="fixture-alpha")
    beta = SimpleNamespace(name="fixture-beta")
    roster = Mock(return_value=[alpha, beta])
    requirement = (CredentialProvider.OPENAI, frozenset({CredentialKind.API_KEY}))

    def resolve(agent: str, *, definitions: dict[str, Any]) -> Any:
        """Return the requirement associated with the supplied synthetic definition."""
        assert definitions == {alpha.name: alpha, beta.name: beta}
        return requirement if definitions[agent] is alpha else None

    lookup = Mock(side_effect=resolve)
    monkeypatch.setattr(creds, "native_agent_definitions", roster)
    monkeypatch.setattr(creds, "credential_requirement_for_agent", lookup)

    assert creds.credential_requirements_for_agents([beta.name, alpha.name]) == [
        None,
        requirement,
    ]
    roster.assert_called_once_with()
    assert lookup.call_args_list == [
        call(beta.name, definitions={alpha.name: alpha, beta.name: beta}),
        call(alpha.name, definitions={alpha.name: alpha, beta.name: beta}),
    ]


def test_unavailable_agent_requirement_uses_service_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable roster mapping reaches the caller as a usable service error."""
    definition = SimpleNamespace(name="fixture")
    monkeypatch.setattr(
        creds, "native_agent_definitions", Mock(return_value=[definition])
    )
    error = creds.AgentCredentialMappingUnavailable("synthetic roster unavailable")
    lookup = Mock(side_effect=error)
    monkeypatch.setattr(creds, "credential_requirement_for_agent", lookup)

    with pytest.raises(
        creds.CredentialUnusable, match="synthetic roster unavailable"
    ) as refused:
        creds.credential_requirements_for_agents([definition.name])
    assert refused.value.__cause__ is error
    lookup.assert_called_once_with(
        definition.name, definitions={definition.name: definition}
    )


async def test_preflight_refreshes_only_longer_requests_and_probes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preflight deduplicates input IDs and raises the refresh floor for the request."""
    session, store, http = object(), object(), object()
    trace = Mock()
    refresh, probe = AsyncMock(), AsyncMock()
    trace.attach_mock(refresh, "refresh")
    trace.attach_mock(probe, "probe")
    monkeypatch.setattr(creds, "preflight_refresh", refresh)
    monkeypatch.setattr(creds, "preflight_probe", probe)
    first, second, third = uuid4(), uuid4(), uuid4()
    preflight = creds.CredentialPreflight(
        session, store, user_id=OWNER, enabled=False, http=http, now=NOW
    )

    preflight.cover(120)
    await preflight([first, None, first, second], run_seconds=60)
    await preflight([first, second], run_seconds=60)
    await preflight([first], run_seconds=180)
    await preflight([third], run_seconds=90)

    common = {"user_id": OWNER, "now": NOW, "http": http}
    assert trace.mock_calls == [
        call.refresh(
            session, store, credential_ids=[first, second], run_seconds=120, **common
        ),
        call.probe(
            session, store, credential_ids=[first, second], enabled=False, **common
        ),
        call.refresh(session, store, credential_ids=[first], run_seconds=180, **common),
        call.refresh(session, store, credential_ids=[third], run_seconds=120, **common),
        call.probe(session, store, credential_ids=[third], enabled=False, **common),
    ]


@pytest.mark.parametrize(
    ("provider", "kind", "special"),
    [
        (CredentialProvider.OPENAI, CredentialKind.API_KEY, None),
        (
            CredentialProvider.ANTIGRAVITY,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "reject_wrong_antigravity_token",
        ),
        (
            CredentialProvider.XAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "reject_wrong_grok_session",
        ),
        (
            CredentialProvider.CURSOR,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "reject_wrong_cursor_login",
        ),
        (
            CredentialProvider.META,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "reject_wrong_muse_login",
        ),
    ],
)
def test_material_checks_dispatch_to_the_required_validator(
    monkeypatch: pytest.MonkeyPatch,
    provider: CredentialProvider,
    kind: CredentialKind,
    special: str | None,
) -> None:
    """The shared validation path calls the general and selected provider checks."""
    trace = Mock()
    names = (
        "require_credential_shape",
        "reject_kind_without_a_path",
        "reject_wrong_antigravity_token",
        "reject_wrong_grok_session",
        "reject_wrong_cursor_login",
        "reject_wrong_muse_login",
    )
    for name in names:
        op = Mock()
        trace.attach_mock(op, name)
        monkeypatch.setattr(creds, name, op)

    creds._reject_inadmissible_secret(provider, kind, MATERIAL)

    expected = [
        call.require_credential_shape(MATERIAL),
        call.reject_kind_without_a_path(provider, kind),
    ]
    if special:
        expected.append(getattr(call, special)(MATERIAL))
    assert trace.mock_calls == expected


def test_general_material_refusal_stops_before_provider_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid synthetic fixture stops before provider-specific validation."""
    refusal = creds.CredentialTooShort("synthetic invalid material")
    shape = Mock(side_effect=refusal)
    kind_check = Mock()
    special = Mock()
    monkeypatch.setattr(creds, "require_credential_shape", shape)
    monkeypatch.setattr(creds, "reject_kind_without_a_path", kind_check)
    monkeypatch.setattr(creds, "reject_wrong_cursor_login", special)

    with pytest.raises(creds.CredentialTooShort) as caught:
        creds._reject_inadmissible_secret(
            CredentialProvider.CURSOR, CredentialKind.OAUTH_SUBSCRIPTION, MATERIAL
        )
    assert caught.value is refusal
    shape.assert_called_once_with(MATERIAL)
    kind_check.assert_not_called()
    special.assert_not_called()


def test_admin_key_without_usage_reader_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsupported admin-key kind stops at the metadata rule."""
    monkeypatch.setattr(creds, "require_credential_shape", Mock())
    monkeypatch.setattr(creds, "reject_kind_without_a_path", Mock())
    provider = CredentialProvider.GOOGLE
    assert provider not in creds.ADMIN_KEY_PROVIDERS

    with pytest.raises(
        creds.CredentialShapeRejected, match="admin keys have no usage reader"
    ):
        creds._reject_inadmissible_secret(provider, CredentialKind.ADMIN_KEY, MATERIAL)


def test_refusal_reason_preserves_the_scrubber_reason() -> None:
    """The caller sees the scrubber's own explanation without generic rewording."""
    error = creds.CredentialTooShort("synthetic refusal detail")
    assert creds.refusal_reason(error) == "synthetic refusal detail"


@pytest.mark.parametrize("shared", [False, True])
async def test_admission_scope_requests_the_matching_lock_mode(shared: bool) -> None:
    """The requested advisory lock mode uses only the supplied credential identity."""
    ident = uuid4()
    session = SimpleNamespace(execute=AsyncMock())

    await creds.lock_credential_admission_scope(
        session, credential_id=ident, shared=shared
    )

    session.execute.assert_awaited_once()
    statement, params = session.execute.await_args.args
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    assert f"{function}(" in statement.text
    assert json.loads(params["scope"]) == ["credential-admission", str(ident)]


class CutSession:
    """An in-memory transaction boundary; no actual engine or database access."""

    def __init__(
        self, trace: Mock, credential_id: UUID, ready: list[UUID], *, fail: bool = False
    ) -> None:
        """Record its free-row answer and optionally fail the read."""
        self.trace = trace
        self.credential_id = credential_id
        self.ready = ready
        self.fail = fail
        self.statements: list[Any] = []
        self.reads: list[Any] = []

    async def __aenter__(self) -> CutSession:
        """Open the fake session."""
        self.trace.open_session()
        return self

    async def __aexit__(self, *_: Any) -> None:
        """Close the fake session."""
        self.trace.close_session()

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """A transaction releases on success and rolls back on a raised error."""
        self.trace.begin()
        try:
            yield
        except BaseException:
            self.trace.rollback()
            raise
        else:
            self.trace.commit()

    async def execute(self, statement: Any) -> Result:
        """Record the statement requested, without executing a real statement."""
        self.trace.execute()
        self.statements.append(statement)
        return Result()

    async def scalars(self, statement: Any) -> Scalars:
        """Return the requested free analysis IDs, or fail the mock read."""
        self.trace.scalars()
        self.reads.append(statement)
        assert tuple(statement.selected_columns.keys()) == ("analysis_id",)
        assert [self.credential_id] in bound(statement)
        if self.fail:
            raise RuntimeError("synthetic read failure")
        return Scalars(self.ready)


@pytest.mark.parametrize("fail", [False, True])
async def test_revocation_cut_records_only_requested_free_rows(
    monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    """A committed revocation's follow-up is bounded to the selected free rows."""
    ident, first, second = uuid4(), uuid4(), uuid4()
    engine = object()
    trace = Mock()
    session = CutSession(trace, ident, [first, second], fail=fail)
    factory = Mock(return_value=session)
    mark = AsyncMock()
    trace.attach_mock(mark, "mark")
    monkeypatch.setattr(creds, "AsyncSession", factory)
    monkeypatch.setattr(creds, "mark_access_looks", mark)

    await creds._cut_runs(engine, ident, NOW)

    factory.assert_called_once_with(engine)
    (select,) = session.reads
    assert select._for_update_arg.skip_locked is True
    assert select._for_update_arg.key_share is True
    assert [ident] in bound(select)
    if fail:
        assert [entry[0] for entry in trace.mock_calls] == [
            "open_session",
            "begin",
            "execute",
            "scalars",
            "rollback",
            "close_session",
        ]
        mark.assert_not_awaited()
        assert len(session.statements) == 1
    else:
        assert [entry[0] for entry in trace.mock_calls] == [
            "open_session",
            "begin",
            "execute",
            "scalars",
            "mark",
            "execute",
            "commit",
            "close_session",
        ]
        _, write = session.statements
        assert [first, second] in bound(write)
        assert [ident] in bound(write)
        assert NOW in bound(write)
        assert mark.await_args.args == (session,)
        assert bound(mark.await_args.kwargs["runs"]) == [[first, second]]


@pytest.mark.parametrize("include_revoked", [False, True], ids=["live", "history"])
async def test_candidate_metadata_matches_agent_requirement(
    monkeypatch, include_revoked
):
    """The roster's provider and kinds select the owner's matching saved metadata."""
    use_roster(monkeypatch)
    api = credential(label="api", created_at=NOW - timedelta(days=2))
    subscription = credential(
        label="subscription",
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        created_at=NOW - timedelta(days=1),
    )
    revoked = credential(label="retired", revoked_at=NOW)
    unrelated = [
        credential(provider=CredentialProvider.ANTHROPIC),
        credential(kind=CredentialKind.ADMIN_KEY),
        credential(user_id="other-fixture-owner"),
    ]
    vault = Vault(api, *unrelated, revoked, subscription)
    requirement, candidates = await creds.candidate_credentials_for_agent(
        vault.session, user_id=OWNER, agent="codex", include_revoked=include_revoked
    )
    assert requirement == (
        CredentialProvider.OPENAI,
        frozenset({CredentialKind.API_KEY, CredentialKind.OAUTH_SUBSCRIPTION}),
    )
    assert [row.credential_id for row in candidates] == [
        row.credential_id
        for row in (
            [revoked, subscription, api] if include_revoked else [subscription, api]
        )
    ]


async def test_candidate_metadata_for_credentialless_agent(monkeypatch):
    """A credentialless harness lists model credentials, not compute accounts."""
    use_roster(monkeypatch)
    api = credential(created_at=NOW - timedelta(days=1))
    google = credential(provider=CredentialProvider.GOOGLE)
    compute = credential(provider=CredentialProvider.HUGGINGFACE)
    vault = Vault(compute, api, google, credential(user_id="other-fixture-owner"))
    requirement, candidates = await creds.candidate_credentials_for_agent(
        vault.session, user_id=OWNER, agent="oracle"
    )
    assert requirement is None
    assert [row.credential_id for row in candidates] == [
        google.credential_id,
        api.credential_id,
    ]


async def test_no_requirement_has_no_candidates(monkeypatch):
    """A classified absent requirement returns no proposed saved keys."""
    vault = Vault(credential())
    classify = Mock(return_value=[None])
    monkeypatch.setattr(creds, "credential_requirements_for_agents", classify)
    assert await creds.candidate_credentials_for_agent(
        vault.session, user_id=OWNER, agent="fixture-agent"
    ) == (None, [])
    classify.assert_called_once_with(["fixture-agent"])
    assert not vault.loaded


async def test_runnable_candidates_exclude_unavailable_metadata(monkeypatch):
    """Only healthy candidates appear as runnable in the list."""
    use_roster(monkeypatch)
    current = credential(label="current")
    expired = credential(label="expired", expires_at=datetime(2000, 1, 1, tzinfo=UTC))
    revoked = credential(label="revoked", revoked_at=NOW)
    other = credential(provider=CredentialProvider.GOOGLE)
    vault = Vault(expired, current, revoked, other)
    result = await creds.runnable_credentials_for_agent(
        vault.session, user_id=OWNER, agent="codex"
    )
    assert [row.credential_id for row in result] == [current.credential_id]


async def test_live_names_excluding_the_edited_row():
    """An edit leaves its own name out of the occupied-name set."""
    kept = credential(label="kept")
    edited = credential(label="edited")
    revoked = credential(label="retired", revoked_at=NOW)
    unrelated = credential(label="other", user_id="other-fixture-owner")
    vault = Vault(kept, edited, revoked, unrelated)
    # Direct-column projections reflect committed data, not a loaded object's edit.
    loaded = await vault.get(UserCredential, kept.credential_id)
    loaded.label = "local draft"
    names = await creds._live_names(vault.session, OWNER, edited.credential_id)
    assert names == {"kept"}


class ClaimVault(Vault):
    """Record claim read and timestamp-write intent on the shared Vault fake."""

    def __init__(self, *rows):
        """Keep one sequence for the requested scope lock, read and write."""
        super().__init__(*rows)
        self.calls = []

    async def scalar(self, statement):
        """Read by the actual predicate and retain the statement's refresh flag."""
        self.calls.append(("read", statement))
        row = await super().scalar(statement)
        if row is not None and statement.get_execution_options().get(
            "populate_existing"
        ):
            for key, value in self.stored[row.credential_id].items():
                set_committed_value(row, key, value)
        return row

    async def execute(self, statement):
        """Apply the actual timestamp update."""
        self.calls.append(("write", statement))
        return await super().execute(statement)


@pytest.mark.parametrize(
    "case",
    ["missing", "revoked", "replaced", "new-stamp", "recent-stamp"],
    ids=["missing", "revoked", "replaced", "new-stamp", "recent-stamp"],
)
async def test_claim_metadata_decisions(monkeypatch, case):
    """A claim locks before reading metadata, refuses stale states and records use."""
    row = credential(label="selected")
    if case == "replaced":
        row.kind = CredentialKind.OAUTH_SUBSCRIPTION
        row.expires_at = NOW - timedelta(seconds=1)
    elif case == "recent-stamp":
        row.last_used_at = NOW - timedelta(seconds=30)
    decoy = credential(label="unrelated")
    vault = ClaimVault(decoy, *([] if case == "missing" else [row]))
    if case == "revoked":
        loaded = await vault.get(UserCredential, row.credential_id)
        assert loaded.revoked_at is None
        vault.stored[row.credential_id]["revoked_at"] = NOW

    async def lock(session, *, credential_id, shared):
        """Record requested scope lock in the same sequence as the selected reads."""
        vault.calls.append(("lock", session, credential_id, shared))

    requested = AsyncMock(side_effect=lock)
    monkeypatch.setattr(creds, "lock_credential_admission_scope", requested)
    original_used = row.last_used_at
    prepared_ref = "synthetic:earlier-metadata" if case == "replaced" else None
    if case in ("missing", "revoked", "replaced"):
        expected = {
            "missing": "is gone",
            "revoked": "was revoked",
            "replaced": "was replaced",
        }[case]
        with pytest.raises(creds.CredentialUnusable, match=expected):
            await creds.claim_credential_use(
                vault.session, row.credential_id, NOW, prepared_ref=prepared_ref
            )
        assert len(vault.calls) == 2
        if case != "missing":
            assert vault.stored[row.credential_id]["last_used_at"] == original_used
    else:
        assert (
            await creds.claim_credential_use(vault.session, row.credential_id, NOW)
            == row.secret_ref
        )
        expected_used = original_used if case == "recent-stamp" else NOW
        assert vault.stored[row.credential_id]["last_used_at"] == expected_used
        assert vault.loaded[row.credential_id].last_used_at == expected_used
        assert [record[0] for record in vault.calls] == ["lock", "read", "write"]
    requested.assert_awaited_once_with(
        vault.session, credential_id=row.credential_id, shared=True
    )
    assert vault.calls[0] == ("lock", vault.session, row.credential_id, True)
    kind, statement = vault.calls[1]
    assert kind == "read"
    assert statement.get_execution_options()["populate_existing"] is True
    assert statement._for_update_arg is None
    assert bound(statement) == [row.credential_id]
    assert vault.stored[decoy.credential_id]["last_used_at"] is None


async def test_rerun_selects_compatible_saved_metadata():
    """A new run can choose the compatible metadata, not unrelated defaults."""
    previous = credential(label="retired", revoked_at=NOW)
    replacement = credential(label="compatible")
    wrong_provider = credential(provider=CredentialProvider.GOOGLE, is_default=True)
    wrong_kind = credential(kind=CredentialKind.OAUTH_SUBSCRIPTION, is_default=True)
    unrelated = credential(user_id="other-fixture-owner", is_default=True)
    vault = Vault(previous, wrong_provider, wrong_kind, unrelated, replacement)
    result = await creds.rerun_credential(
        vault.session,
        credential_id=previous.credential_id,
        user_id=OWNER,
        role=CredentialRole.AGENT,
    )
    assert result == replacement.credential_id


class ReferenceRows(Vault):
    """Use Vault for credential projections and passes for other reference tables."""

    def __init__(self, *rows):
        """Store the regular synthetic ORM rows by their model."""
        super().__init__(*(row for row in rows if isinstance(row, UserCredential)))
        self.other = [row for row in rows if not isinstance(row, UserCredential)]

    async def scalars(self, statement):
        """Project the selected column of each matching row of its table."""
        (column,) = statement.column_descriptions
        model = column["entity"]
        if model is UserCredential:
            return await super().scalars(statement)
        assert column["expr"] is not model
        return [
            getattr(row, column["expr"].key)
            for row in self.other
            if type(row) is model and passes(row, statement)
        ]


def job_route(label, *, retired=False, judge=False):
    """A synthetic job route with its own persisted reference labels."""
    return JobGatewayRoute(
        job_id=uuid4(),
        gateway_id="https://gateway.example.invalid",
        key_alias=f"fixture-{label}",
        model="fixture/model",
        judge_model="fixture/judge" if judge else None,
        protocol="openai_compatible",
        token_id=f"fixture-{label}",
        secret_ref=f"synthetic:job-{label}",
        judge_secret_ref=f"synthetic:judge-{label}" if judge else None,
        created_at=NOW,
        released_at=NOW if retired else None,
        funding_route="platform",
    )


def plugin_route(label, parent, *, minted=True, retired=False):
    """A synthetic plugin route before or after its material was written."""
    return PluginRunGatewayRoute(
        run_id=uuid4(),
        role="agent",
        route_id=uuid4(),
        gateway_id="https://gateway.example.invalid",
        key_alias=f"fixture-{label}",
        model="fixture/model",
        cli_model="fixture/model",
        protocol="openai_compatible",
        token_id=f"fixture-{label}" if minted else None,
        secret_ref=f"synthetic:plugin-{label}",
        credential_id=parent.credential_id,
        credential_secret_ref=parent.secret_ref,
        provider=parent.provider,
        upstream_model="fixture/model",
        deployment_alias="fixture-deployment",
        input_cost_per_token=0.1,
        output_cost_per_token=0.1,
        catalog_observed_at=NOW,
        created_at=NOW,
        minted_at=NOW if minted else None,
        released_at=NOW if retired else None,
    )


def redaction_context(label, *, retired=False):
    """A synthetic capture reference with an optional retirement marker."""
    return JobLogRedactionContext(
        context_id=uuid4(),
        job_id=uuid4(),
        secret_ref=f"synthetic:context-{label}",
        created_at=NOW,
        purged_at=NOW if retired else None,
    )


def endpoint_reference(label, *, retired=False, relay=True):
    """A synthetic endpoint row using the persisted access shape."""
    return ModelEndpoint(
        endpoint_id=uuid4(),
        user_id=OWNER,
        label=label,
        access=EndpointAccess.RELAY if relay else EndpointAccess.PUBLIC_URL,
        public_url=None if relay else "https://models.example.invalid",
        connector_secret_ref=f"synthetic:connector-{label}" if relay else None,
        upstream_key_secret_ref=f"synthetic:upstream-{label}",
        status=EndpointStatus.REVOKED if retired else EndpointStatus.CONNECTED,
        created_at=NOW,
        revoked_at=NOW if retired else None,
    )


async def test_live_reference_inventory_uses_each_owner_projection():
    """The inventory returns only existing live reference metadata, never row copies."""
    saved = credential(secret_ref="synthetic:saved-current")
    retired = credential(secret_ref="synthetic:saved-retired", revoked_at=NOW)
    active_job = job_route("current", judge=True)
    plain_job = job_route("plain")
    old_job = job_route("retired", retired=True, judge=True)
    active_plugin = plugin_route("current", saved)
    active_plugin.credential_secret_ref = "synthetic:historical-copy"
    pending_plugin = plugin_route("pending", saved, minted=False)
    old_plugin = plugin_route("retired", saved, retired=True)
    active_context = redaction_context("current")
    old_context = redaction_context("retired", retired=True)
    relay = endpoint_reference("relay")
    public = endpoint_reference("public", relay=False)
    old_endpoint = endpoint_reference("retired", retired=True)
    vault = ReferenceRows(
        old_context,
        active_context,
        pending_plugin,
        active_plugin,
        old_plugin,
        saved,
        retired,
        old_job,
        plain_job,
        active_job,
        old_endpoint,
        relay,
        public,
    )
    assert await creds._live_secret_refs(vault.session) == {
        "synthetic:saved-current",
        "synthetic:job-current",
        "synthetic:job-plain",
        "synthetic:judge-current",
        "synthetic:plugin-current",
        "synthetic:context-current",
        "synthetic:connector-relay",
        "synthetic:upstream-relay",
        "synthetic:upstream-public",
    }
