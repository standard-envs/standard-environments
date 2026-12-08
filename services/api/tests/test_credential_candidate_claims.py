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
from custom_benchmarks_unit_support import Result, Scalars
from selected_reads_support import bound

from ge_api.db.tables import UserCredential
from ge_api.services import credentials as creds
from ge_core.models.credential import CredentialKind, CredentialProvider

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
