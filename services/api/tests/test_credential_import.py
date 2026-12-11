"""Unit tests for synthetic local credential discovery and vault import."""

from __future__ import annotations

import base64
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from ge_api.db.session import _WAKE_KEY
from ge_api.db.tables import UserCredential
from ge_api.services import credential_import
from ge_api.services.credentials import (
    EXPIRY_WARNING_WINDOW,
    CredentialConflict,
    store_credential_display,
)
from ge_cli_core.scrubber import CredentialTooShort, fingerprint
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
    CredentialShapeRejected,
)


def _synthetic_jwt(exp: int) -> str:
    """Build a synthetic unsigned JWT carrying only an expiration claim."""
    header_bytes = b'{"alg":"none","typ":"JWT"}'
    header = base64.urlsafe_b64encode(header_bytes).decode().rstrip("=")
    payload_bytes = json.dumps({"exp": exp}).encode()
    payload = base64.urlsafe_b64encode(payload_bytes).decode().rstrip("=")
    return f"{header}.{payload}.synthetic-sig"


class _FakeSession:
    """Async session fake recording SQL statements, flushes, and wake flags."""

    def __init__(
        self,
        *,
        scalar_results: list[UserCredential | None] | None = None,
        expiring_session_ids: list[object] | None = None,
    ) -> None:
        """Initialize queued query responses and empty recording containers."""
        self.scalar_results = list(scalar_results or [])
        self.expiring_session_ids = list(expiring_session_ids or [])
        self.scalar_statements: list[Select[Any]] = []
        self.executed_statements: list[object] = []
        self.flushed = 0
        self.sync_session = SimpleNamespace(info={})

    async def scalar(self, statement: Select[Any]) -> UserCredential | None:
        """Record a scalar query and return the next queued credential row."""
        self.scalar_statements.append(statement)
        if not self.scalar_results:
            return None
        return self.scalar_results.pop(0)

    async def scalars(self, _statement: object) -> list[object]:
        """Return queued live session identifiers for expiry checks."""
        return list(self.expiring_session_ids)

    async def execute(self, statement: object) -> None:
        """Record update statements emitted when marking expiring sessions."""
        self.executed_statements.append(statement)

    async def flush(self) -> None:
        """Count session flushes issued after backfilling credential metadata."""
        self.flushed += 1


def _fake_session(
    *,
    scalar_results: list[UserCredential | None] | None = None,
    expiring_session_ids: list[object] | None = None,
) -> tuple[AsyncSession, _FakeSession]:
    """Build a fake session typed as AsyncSession alongside its recorder."""
    fake = _FakeSession(
        scalar_results=scalar_results,
        expiring_session_ids=expiring_session_ids,
    )
    return cast(AsyncSession, fake), fake


@pytest.fixture(autouse=True)
def _isolate_local_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Redirect every filesystem, keychain, and env source away from host state."""
    monkeypatch.setattr(
        credential_import, "CLAUDE_CREDENTIALS_FILE", tmp_path / "missing-claude.json"
    )
    monkeypatch.setattr(
        credential_import, "CODEX_AUTH_FILE", tmp_path / "missing-codex-platform.json"
    )
    monkeypatch.setattr(
        credential_import, "CODEX_KEY_FILE", tmp_path / "missing-codex-key.json"
    )
    monkeypatch.setattr(credential_import.shutil, "which", lambda _name: None)
    for env_name, _provider in credential_import.ENV_API_KEYS:
        monkeypatch.delenv(env_name, raising=False)


def _seed_import_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, exp_ts: int
) -> str:
    """Populate isolated unreadable, Codex, and env sources; return raw Codex JSON."""
    claude_file = tmp_path / "claude-creds.json"
    claude_file.write_bytes(b"{not-valid-json")
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude_file)

    codex_secret_raw = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {"access_token": _synthetic_jwt(exp_ts)},
            "OPENAI_API_KEY": "synth-openai-short",
        }
    )
    codex_file = tmp_path / "codex-auth.json"
    codex_file.write_text(codex_secret_raw, encoding="utf-8")
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", codex_file)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "synth-anthropic-bad-shape")
    monkeypatch.setenv("GOOGLE_API_KEY", "synth-google-imported-key-012345")
    return codex_secret_raw


@pytest.mark.anyio
async def test_import_credentials_dry_run_skips_writes_and_reports_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Dry run emits skipped/unreadable outcomes without touching store or session."""
    _seed_import_sources(monkeypatch, tmp_path, exp_ts=1_900_000_000)

    async def forbid_register(*_args: object, **_kwargs: object) -> UserCredential:
        """Fail if dry_run attempts to register a discovered credential."""
        raise AssertionError("register_credential must not run during dry_run")

    monkeypatch.setattr(credential_import, "register_credential", forbid_register)
    db_session, session = _fake_session()
    store = AsyncMock()

    dry_report = await credential_import.import_credentials(
        db_session,
        store,
        user_id="owner-1",
        salt="synthetic-salt",
        include_env=True,
        dry_run=True,
    )
    assert dry_report.unreadable == 1
    assert dry_report.imported == 0
    assert dry_report.refused == 0
    assert [o.status for o in dry_report.outcomes] == [
        "unreadable",
        "skipped",
        "skipped",
        "skipped",
        "skipped",
    ]
    assert all(
        o.detail == "dry run" for o in dry_report.outcomes if o.status == "skipped"
    )
    store.put.assert_not_awaited()
    assert session.scalar_statements == []
    assert session.executed_statements == []
    assert session.flushed == 0
    assert session.sync_session.info == {}


@pytest.mark.anyio
async def test_import_credentials_reports_imported_backfill_and_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Import records unreadable, backfilled conflicts, refusals, and imports."""
    salt = "synthetic-salt"
    exp_ts = 1_900_000_000
    frozen_now = datetime(2026, 12, 3, tzinfo=UTC)
    codex_secret_raw = _seed_import_sources(monkeypatch, tmp_path, exp_ts=exp_ts)

    existing_row = UserCredential(
        credential_id=uuid4(),
        user_id="owner-1",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex auth.json (chatgpt)",
        fingerprint=fingerprint(codex_secret_raw, salt=salt),
        secret_ref="vault://synthetic",
        hint="...sig",
        expires_at=None,
    )
    live_session_id = uuid4()
    db_session, session = _fake_session(
        scalar_results=[existing_row], expiring_session_ids=[live_session_id]
    )
    store = AsyncMock()

    async def fake_register(
        _session: object,
        _store: object,
        *,
        provider: CredentialProvider,
        kind: CredentialKind,
        **_kwargs: object,
    ) -> UserCredential:
        """Simulate conflict, refusal, and registration outcomes per candidate."""
        if (
            provider is CredentialProvider.OPENAI
            and kind is CredentialKind.OAUTH_SUBSCRIPTION
        ):
            raise CredentialConflict("already vaulted")
        if provider is CredentialProvider.OPENAI and kind is CredentialKind.API_KEY:
            raise CredentialTooShort("fewer than 12 distinct characters")
        if provider is CredentialProvider.ANTHROPIC:
            raise CredentialShapeRejected("expected Anthropic key prefix")
        return UserCredential(
            credential_id=uuid4(),
            user_id="owner-1",
            provider=provider,
            kind=kind,
            label="imported",
            fingerprint="fp-imported",
            secret_ref="vault://imported",
            hint="...2345",
        )

    monkeypatch.setattr(credential_import, "register_credential", fake_register)
    monkeypatch.setattr(
        credential_import,
        "store_credential_display",
        lambda row: store_credential_display(row, now=frozen_now),
    )

    report = await credential_import.import_credentials(
        db_session,
        store,
        user_id="owner-1",
        salt=salt,
        include_env=True,
        dry_run=False,
    )

    assert [(o.provider, o.status) for o in report.outcomes] == [
        ("anthropic", "unreadable"),
        ("openai", "already-present"),
        ("openai", "refused"),
        ("anthropic", "refused"),
        ("google", "imported"),
    ]
    assert report.unreadable == 1
    assert report.refused == 2
    assert report.imported == 1

    already = report.outcomes[1]
    assert already.detail == "already vaulted; expiry backfilled"
    expected_expiry = datetime.fromtimestamp(exp_ts, tz=UTC)
    assert existing_row.expires_at == expected_expiry
    assert existing_row.display_health is CredentialHealth.VALID
    assert existing_row.display_unusable_reason is None
    assert existing_row.display_next_at == expected_expiry - EXPIRY_WARNING_WINDOW
    assert session.flushed == 1
    assert session.sync_session.info[_WAKE_KEY] is True
    assert len(session.executed_statements) == 1

    compiled_select = session.scalar_statements[0].compile(dialect=postgresql.dialect())
    assert "user_credentials.revoked_at IS NULL" in str(compiled_select)
    assert report.outcomes[2].detail == "fewer than 12 distinct characters"
    assert report.outcomes[3].detail == "expected Anthropic key prefix"
    assert report.outcomes[4].hint == "...2345"


def test_keychain_blob_handles_missing_errors_hex_and_raw_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keychain reader decodes hex bundles, returns raw text, and maps errors."""
    monkeypatch.setattr(credential_import.shutil, "which", lambda _name: None)
    assert credential_import._keychain_blob() is None

    monkeypatch.setattr(
        credential_import.shutil, "which", lambda _name: "/usr/bin/security"
    )
    seen_calls: list[tuple[list[str], bool, int]] = []

    def make_runner(
        outcome: subprocess.CompletedProcess[bytes] | Exception,
    ) -> object:
        """Build a subprocess.run stub recording invocations."""

        def runner(
            argv: list[str], *, capture_output: bool, timeout: int
        ) -> subprocess.CompletedProcess[bytes]:
            """Return configured process result or raise configured exception."""
            seen_calls.append((argv, capture_output, timeout))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return runner

    monkeypatch.setattr(
        credential_import.subprocess,
        "run",
        make_runner(
            subprocess.CompletedProcess([], credential_import.SECURITY_ITEM_NOT_FOUND)
        ),
    )
    assert credential_import._keychain_blob() is None
    assert seen_calls[-1] == (
        [
            "security",
            "find-generic-password",
            "-s",
            credential_import.CLAUDE_KEYCHAIN_SERVICE,
            "-w",
        ],
        True,
        15,
    )

    monkeypatch.setattr(
        credential_import.subprocess,
        "run",
        make_runner(subprocess.SubprocessError()),
    )
    with pytest.raises(ValueError, match="SubprocessError"):
        credential_import._keychain_blob()

    monkeypatch.setattr(
        credential_import.subprocess,
        "run",
        make_runner(
            subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"user canceled\n")
        ),
    )
    with pytest.raises(ValueError, match="user canceled"):
        credential_import._keychain_blob()

    monkeypatch.setattr(
        credential_import.subprocess,
        "run",
        make_runner(subprocess.CompletedProcess([], 2, stdout=b"", stderr=b"")),
    )
    with pytest.raises(ValueError, match="security exited 2"):
        credential_import._keychain_blob()

    payload = b'{"claudeAiOauth":{"accessToken":"synth-hex-token"}}'
    hex_stdout = payload.hex().encode("ascii") + b"\n"
    monkeypatch.setattr(
        credential_import.subprocess,
        "run",
        make_runner(subprocess.CompletedProcess([], 0, stdout=hex_stdout, stderr=b"")),
    )
    assert credential_import._keychain_blob() == payload

    raw_stdout = b"  " + payload + b" "
    monkeypatch.setattr(
        credential_import.subprocess,
        "run",
        make_runner(subprocess.CompletedProcess([], 0, stdout=raw_stdout, stderr=b"")),
    )
    assert credential_import._keychain_blob() == payload


def test_parse_load_and_decode_report_unreadable_variants(tmp_path: Path) -> None:
    """Blob decoders accept JSON dicts and reject arrays, invalid UTF-8, and dirs."""
    with pytest.raises(ValueError, match="not a JSON object"):
        credential_import._parse("[1, 2]")

    with pytest.raises(ValueError, match="not valid JSON"):
        credential_import._parse("{invalid")

    bad_utf8 = tmp_path / "binary.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(ValueError, match="not UTF-8"):
        credential_import._load(bad_utf8)

    directory = tmp_path / "subdir"
    directory.mkdir()
    with pytest.raises(ValueError):
        credential_import._load(directory)

    with pytest.raises(ValueError, match="not UTF-8"):
        credential_import._decode(b"\xff")

    assert credential_import._decode(b'{"ok": 1}') == ('{"ok": 1}', {"ok": 1})


def test_discover_claude_covers_keychain_fallback_and_oauth_shapes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Claude discovery prioritizes keychain, merges errors, and validates OAuth."""
    assert credential_import._claude_sign_in(("{}", {"claudeAiOauth": []}), "x") is None
    assert (
        credential_import._claude_sign_in(
            ("{}", {"claudeAiOauth": {"accessToken": ""}}), "x"
        )
        is None
    )

    exp_ms = 1_800_000_000_000
    monkeypatch.setattr(
        credential_import,
        "_keychain_blob",
        lambda: json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "synth-kc-token",
                    "expiresAt": exp_ms,
                    "subscriptionType": "max",
                }
            }
        ).encode("utf-8"),
    )
    kc_items = credential_import._discover_claude()
    assert len(kc_items) == 1
    assert isinstance(kc_items[0], credential_import.Discovered)
    assert kc_items[0].label == "claude-code (max) subscription"
    assert kc_items[0].source == f"keychain:{credential_import.CLAUDE_KEYCHAIN_SERVICE}"
    assert kc_items[0].expires_at == datetime.fromtimestamp(exp_ms / 1000, tz=UTC)

    no_expiry = credential_import._claude_sign_in(
        ("{}", {"claudeAiOauth": {"accessToken": "synth-no-exp"}}),
        "inline",
    )
    assert no_expiry is not None
    assert no_expiry.expires_at is None

    monkeypatch.setattr(
        credential_import,
        "_keychain_blob",
        lambda: (_ for _ in ()).throw(ValueError("locked keychain")),
    )
    assert credential_import._discover_claude() == [
        credential_import.Unreadable(
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label="claude-code subscription",
            source=f"keychain:{credential_import.CLAUDE_KEYCHAIN_SERVICE}",
            reason="locked keychain",
        )
    ]

    claude_file = tmp_path / "claude-creds.json"
    claude_file.write_text("[123]", encoding="utf-8")
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude_file)
    both_failed = credential_import._discover_claude()
    assert [u.source for u in both_failed] == [
        f"keychain:{credential_import.CLAUDE_KEYCHAIN_SERVICE}",
        str(claude_file),
    ]

    claude_file.write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "synth-file-token",
                    "expiresAt": 10**20,
                }
            }
        ),
        encoding="utf-8",
    )
    rescued = credential_import._discover_claude()
    assert len(rescued) == 1
    assert isinstance(rescued[0], credential_import.Discovered)
    assert rescued[0].label == "claude-code subscription"
    assert rescued[0].source == str(claude_file)
    assert rescued[0].expires_at is None

    monkeypatch.setattr(credential_import, "_keychain_blob", lambda: b"{}")
    fallback_only = credential_import._discover_claude()
    assert len(fallback_only) == 1
    assert isinstance(fallback_only[0], credential_import.Discovered)
    assert fallback_only[0].secret == "synth-file-token"


def test_discover_codex_env_and_whitespace_cleaning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex falls back to laptop key, env deduplicates values, and blanks strip."""
    platform = tmp_path / "platform-auth.json"
    platform.write_text("{corrupt", encoding="utf-8")
    laptop = tmp_path / "laptop-auth.json"
    laptop.write_text(
        json.dumps({"OPENAI_API_KEY": "  synth-laptop-key-with-space  \n"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", platform)
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", laptop)

    monkeypatch.setenv("OPENAI_API_KEY", "synth-duplicate-env-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synth-duplicate-env-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "")

    found = credential_import.discover(include_env=True)
    assert isinstance(found[0], credential_import.Unreadable)
    assert found[0].source == str(platform)

    assert isinstance(found[1], credential_import.Discovered)
    assert found[1].kind is CredentialKind.API_KEY
    assert found[1].source == str(laptop)
    assert found[1].secret == "synth-laptop-key-with-space"

    assert len(found) == 3
    assert isinstance(found[2], credential_import.Discovered)
    assert found[2].source == "env:ANTHROPIC_API_KEY"
    assert found[2].secret == "synth-duplicate-env-key"

    platform.write_text(
        json.dumps({"tokens": {"access_token": "opaque"}, "OPENAI_API_KEY": "synth-p"}),
        encoding="utf-8",
    )
    laptop.write_bytes(b"{should-not-be-read")
    default_only = credential_import.discover(include_env=False)
    assert len(default_only) == 2
    assert all(isinstance(item, credential_import.Discovered) for item in default_only)
    assert default_only[0].label == "codex auth.json (oauth)"
    assert default_only[1].source == str(platform)

    platform.write_text(json.dumps({"OPENAI_API_KEY": ""}), encoding="utf-8")
    laptop.write_text(json.dumps({}), encoding="utf-8")
    assert credential_import._discover_codex() == []


@pytest.mark.anyio
async def test_backfill_expiry_skips_missing_or_known_rows_and_wakes_only_if_needed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Expiry backfill avoids overwrites and sets wake only with expiring sessions."""
    salt = "synthetic-salt"
    no_exp = credential_import.Discovered(
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="no-exp",
        secret="synth-key-without-expiry",
        source="env:OPENAI_API_KEY",
        expires_at=None,
    )
    empty_db, empty_session = _fake_session()
    assert not await credential_import._backfill_expiry(
        empty_db, no_exp, user_id="owner-1", salt=salt
    )
    assert empty_session.scalar_statements == []

    exp = datetime(2031, 5, 1, tzinfo=UTC)
    with_exp = credential_import.Discovered(
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret="synth-codex-blob",
        source=str(tmp_path / "auth.json"),
        expires_at=exp,
    )
    none_db, _none_recorder = _fake_session(scalar_results=[None])
    assert not await credential_import._backfill_expiry(
        none_db, with_exp, user_id="owner-1", salt=salt
    )

    known_exp = datetime(2030, 1, 1, tzinfo=UTC)
    already_set_row = UserCredential(
        credential_id=uuid4(),
        user_id="owner-1",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        fingerprint="fp",
        secret_ref="vault://known",
        hint="...blob",
        expires_at=known_exp,
    )
    known_db, _known_recorder = _fake_session(scalar_results=[already_set_row])
    assert not await credential_import._backfill_expiry(
        known_db,
        with_exp,
        user_id="owner-1",
        salt=salt,
    )
    assert already_set_row.expires_at == known_exp

    unset_row = UserCredential(
        credential_id=uuid4(),
        user_id="owner-1",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        fingerprint="fp",
        secret_ref="vault://unset",
        hint="...blob",
        expires_at=None,
    )
    quiet_db, quiet_session = _fake_session(
        scalar_results=[unset_row], expiring_session_ids=[]
    )
    assert await credential_import._backfill_expiry(
        quiet_db, with_exp, user_id="owner-1", salt=salt
    )
    assert unset_row.expires_at == exp
    assert quiet_session.flushed == 1
    assert _WAKE_KEY not in quiet_session.sync_session.info

    monkeypatch.setenv("GOOGLE_API_KEY", "synth-existing-no-backfill")

    async def conflict_register(*_args: object, **_kwargs: object) -> UserCredential:
        """Raise CredentialConflict for any discovered item."""
        raise CredentialConflict("already vaulted")

    monkeypatch.setattr(credential_import, "register_credential", conflict_register)
    conflict_db, _conflict_recorder = _fake_session()
    conflict_report = await credential_import.import_credentials(
        conflict_db,
        AsyncMock(),
        user_id="owner-1",
        salt=salt,
        include_env=True,
        dry_run=False,
    )
    assert [(o.status, o.detail) for o in conflict_report.outcomes] == [
        ("already-present", "already vaulted")
    ]
