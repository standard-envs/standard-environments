"""The credential vault over HTTP (ticket 101; SPEC 5.3c, 8.4j, R14/R24/R27).

The claim under test is one sentence: **a user can store a credential, a run
can use it, and nothing between those two points can read it back.** Most of
what follows is that sentence's contrapositive -- the specific ways a
credential leaks, each closed and each pinned.

Values here are synthetic strings with real *shape*. Nothing reads a token from
this machine, and no test prints one.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import io
import json
import os
import re
import subprocess
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from ge_api.db.tables import (
    CostAttribution,
    GatewaySyncAsk,
    JobGatewayRoute,
    JobSubmission,
    PluginRunGatewayRoute,
    User,
    UserCredential,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialUnusable,
    CredentialValidationUnavailable,
    assert_usable_for_run,
    live_secrets,
    lock_credential_admission_scope,
    register_credential,
    resolve_for_run,
    revoke_credential,
)
from ge_api.testing import as_user
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import Settings
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    env_for,
    subscription_max_concurrency_default,
)
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.models.model_providers import MODEL_PROVIDERS, ModelSurface
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.models.trial import CostMeasurementSource
from ge_core.models.user import Role
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound
from ge_core.run_plugins import JUDGE_ROLE
from ge_core.scrubber import fingerprint


def test_live_secrets_is_part_of_the_explicit_service_api() -> None:
    from ge_api.services import credentials

    assert "live_secrets" in credentials.__all__


SALT = "test-fingerprint-salt"


async def _delete_user_and_saved_key_asks(
    connection: AsyncConnection, user_id: str, credential_ids: list[UUID]
) -> None:
    """Remove the committed test user and the gateway asks its key edits created."""
    await connection.execute(
        sa.delete(GatewaySyncAsk).where(
            GatewaySyncAsk.kind == "saved_key",
            GatewaySyncAsk.subject.in_(
                [str(credential_id) for credential_id in credential_ids]
            ),
        )
    )
    await connection.execute(sa.delete(User).where(User.user_id == user_id))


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
FAKE_CLAUDE_CODE_CREDENTIALS = json.dumps(
    {
        "claudeAiOauth": {
            "accessToken": FAKE_ANTHROPIC_OAUTH,
            "refreshToken": "sk-ant-ort01-" + "Pq4Lr8v" * 8,
            "expiresAt": 1_798_761_600_000,
            "scopes": ["user:inference", "user:profile"],
            "subscriptionType": "max",
        }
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
    settings = api_app.state.services.settings.model_copy(
        update={"cheaperinference_byok_enabled": True}
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, secrets=store, settings=settings
    )
    return store


def _body(**overrides) -> dict:
    return {
        "provider": "anthropic",
        "kind": "oauth_subscription",
        "label": "claude_code_subscription",
        "secret": FAKE_ANTHROPIC_OAUTH,
    } | overrides


async def test_credential_options_are_server_authored_and_include_cheaperinference(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    response = await client.get(
        "/settings/credential-options", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200
    cheaper = next(
        item for item in response.json() if item["provider"] == "cheaperinference"
    )
    assert cheaper == {
        "provider": "cheaperinference",
        "label": "CheaperInference",
        "kinds": ["api_key"],
        "delivery": "litellm_byok",
        "task_secret_env": [],
    }


async def test_credential_options_include_deepseek(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The route reads the provider table generically (460)."""
    response = await client.get(
        "/settings/credential-options", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200
    deepseek = next(item for item in response.json() if item["provider"] == "deepseek")
    assert deepseek == {
        "provider": "deepseek",
        "label": "DeepSeek",
        "kinds": ["api_key"],
        "delivery": "litellm_byok",
        "task_secret_env": [],
    }


async def test_credential_options_include_meta(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Muse Code is an API-key path under its own Meta provider (2390)."""
    response = await client.get(
        "/settings/credential-options", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200
    meta = next(item for item in response.json() if item["provider"] == "meta")
    assert meta == {
        "provider": "meta",
        "label": "Meta",
        "kinds": ["oauth_subscription", "api_key"],
        "delivery": "native",
        "task_secret_env": [],
    }


async def test_cheaperinference_kill_switch_hides_and_refuses_new_custody(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
) -> None:
    enabled_services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        enabled_services,
        settings=enabled_services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )
    try:
        options = await client.get(
            "/settings/credential-options", headers=as_user(users["contributor"])
        )
        refused = await client.post(
            "/settings/credentials",
            json=_body(
                provider="cheaperinference",
                kind="api_key",
                secret="ci-private-key-disabled-A9x_Kd3Qw8Ex2m",
            ),
            headers=as_user(users["contributor"]),
        )
        credentials = await client.get(
            "/settings/credentials", headers=as_user(users["contributor"])
        )
    finally:
        api_app.state.services = enabled_services

    assert options.status_code == 200
    assert all(item["provider"] != "cheaperinference" for item in options.json())
    assert refused.status_code == 409
    assert "not enabled" in refused.json()["detail"]
    assert credentials.status_code == 200
    assert all(row["provider"] != "cheaperinference" for row in credentials.json())


async def test_the_byok_kill_switch_hides_and_refuses_a_deepseek_key(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
) -> None:
    """User-funded gateway routing is one switch for every LITELLM_BYOK row (460)."""
    enabled_services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        enabled_services,
        settings=enabled_services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )
    try:
        options = await client.get(
            "/settings/credential-options", headers=as_user(users["contributor"])
        )
        refused = await client.post(
            "/settings/credentials",
            json=_body(
                provider="deepseek",
                kind="api_key",
                secret="deepseek-private-key-disabled-A9x_Kd3Qw8",
            ),
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.state.services = enabled_services

    assert all(item["provider"] != "deepseek" for item in options.json())
    assert refused.status_code == 409
    assert refused.json()["detail"] == "DeepSeek user-funded routing is not enabled"


async def test_cheaperinference_registration_probes_before_storing(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[CredentialProvider, CredentialKind, str]] = []

    async def validate(provider, kind, secret, store):
        assert store is not None
        seen.append((provider, kind, secret))

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="cheaperinference",
            kind="api_key",
            label=None,
            secret="ci-private-key-for-test",
        ),
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 201, response.text
    assert seen == [
        (
            CredentialProvider.CHEAPERINFERENCE,
            CredentialKind.API_KEY,
            "ci-private-key-for-test",
        )
    ]
    assert response.json()["label"] == "cheaperinference"
    assert "ci-private-key-for-test" not in response.text


async def test_a_deepseek_key_registers_under_provider_deepseek(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[CredentialProvider, CredentialKind, str]] = []

    async def validate(provider, kind, secret, store):
        seen.append((provider, kind, secret))

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="deepseek",
            kind="api_key",
            label=None,
            secret="deepseek-private-key-for-test",
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 201, response.text
    assert response.json()["provider"] == "deepseek"
    assert response.json()["label"] == "deepseek"
    assert seen == [
        (
            CredentialProvider.DEEPSEEK,
            CredentialKind.API_KEY,
            "deepseek-private-key-for-test",
        )
    ]
    assert "deepseek-private-key-for-test" not in response.text


def test_a_deepseek_credential_is_api_key_only() -> None:
    from pydantic import ValidationError

    from ge_api.schemas import UserCredentialCreate

    with pytest.raises(ValidationError, match="deepseek supports API-key credentials"):
        UserCredentialCreate(
            provider=CredentialProvider.DEEPSEEK,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            secret="deepseek-oauth-blob-A9x_Kd3Qw8",
        )


def test_a_pasted_token_is_saved_without_any_whitespace() -> None:
    """A stray newline reaches the provider as a forbidden header character."""
    from ge_api.schemas import UserCredentialCreate, UserCredentialUpdate

    wrapped_by_a_terminal = "\n  sk-ant-api03-A9x_\nKd3Qw8-AAAA\r\n"
    created = UserCredentialCreate(
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret=wrapped_by_a_terminal,
    )
    assert created.secret == "sk-ant-api03-A9x_Kd3Qw8-AAAA"
    assert UserCredentialUpdate(secret=wrapped_by_a_terminal).secret == created.secret


def test_a_pasted_auth_json_keeps_the_whitespace_inside_it() -> None:
    """A sign-in blob is parsed as JSON, so only its ends are tidied."""
    from ge_api.schemas import UserCredentialUpdate

    blob = '{"tokens": {"access_token": "abc def"}}'
    assert UserCredentialUpdate(secret=f"\n {blob}\n").secret == blob


def test_an_imported_secret_loses_the_whitespace_a_paste_would(monkeypatch) -> None:
    """PR 1666: the CLI import writes to the vault without the request schemas, and
    its dedupe fingerprint must see the same clean value registration stores."""
    from ge_api.services import credential_import

    blob = '{\n  "tokens": {"access_token": "a-token"}\n}\n'
    codex = credential_import.Discovered(
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex_auth_json",
        secret=blob,
        source="auth.json",
    )
    monkeypatch.setattr(credential_import, "_discover_claude", lambda: [])
    monkeypatch.setattr(credential_import, "_discover_codex", lambda: [codex])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-A9x_Kd3Qw8-AAAA\n")

    found = {
        item.source: item.secret
        for item in credential_import.discover(include_env=True)
        if isinstance(item, credential_import.Discovered)
    }

    assert found["env:ANTHROPIC_API_KEY"] == "sk-ant-api03-A9x_Kd3Qw8-AAAA"
    assert found["auth.json"] == blob.strip()


def test_import_reads_the_codex_home_the_settings_guide_signs_in_to() -> None:
    """`credentials import` reads the Codex home the Settings guide signs in to, never
    the laptop CLI's `~/.codex`, whose next refresh revokes the copy (ADR-0008)."""
    from ge_api.services import credential_import

    guide_path = "services/api/src/ge_api/docs_seed/settings-credentials.json"
    guide = json.loads((Path(__file__).resolve().parents[3] / guide_path).read_text())
    shown = "\n".join(
        part["text"]
        for block in guide["blocks"]
        if block["type"] == "codeBlock"
        for part in block["content"]
    )
    homes = set(re.findall(r'CODEX_HOME="\$HOME/([^"]+)"', shown))

    assert len(homes) == 1, homes
    assert Path.home() / homes.pop() / "auth.json" == credential_import.CODEX_AUTH_FILE


# Review finding (github-actions) invalid: the importer's tests already lived in this
# module, so moving only #2895's cases would split one flow across two files, and moving
# them all is a refactor for its own PR (Git rule 3).
def _shown(found: Iterable[object]) -> list[tuple[str, str, str]]:
    """Each discovered credential as (kind, secret, source), and each unreadable one as
    ("unreadable", reason, source), so one list compares both."""
    from ge_api.services.credential_import import Discovered, Unreadable

    shown = []
    for item in found:
        if isinstance(item, Unreadable):
            shown.append(("unreadable", item.reason, item.source))
        else:
            assert isinstance(item, Discovered), item
            shown.append((item.kind.value, item.secret, item.source))
    return shown


def test_import_takes_an_api_key_but_no_sign_in_from_the_laptop_codex_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An API key in the laptop CLI's `~/.codex/auth.json` still imports, since no
    refresh revokes it, while that file's sign-in stays out (ADR-0008)."""
    from ge_api.services import credential_import

    shared = tmp_path / "auth.json"
    shared.write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "OPENAI_API_KEY": "sk-proj-laptop-key",
                "tokens": {"access_token": "e30.e30.sig", "refresh_token": "rt"},
            }
        )
    )
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", tmp_path / "none.json")
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", shared)

    found = _shown(credential_import._discover_codex())

    assert found == [("api_key", "sk-proj-laptop-key", str(shared))]


def _default_to_latin_1(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make an unnamed text encoding Latin-1, as a host locale can; it decodes every
    byte, so only a read that names UTF-8 refuses a file that is not UTF-8."""

    def named_or_latin_1(encoding: str | None, stacklevel: int = 2) -> str:
        """The encoding the caller named, else Latin-1."""
        return encoding or "latin-1"

    monkeypatch.setattr(io, "text_encoding", named_or_latin_1)


@pytest.mark.parametrize(
    ("broken", "how"),
    [
        ("platform", "not utf-8"),
        ("platform", "directory"),
        ("platform", "not json"),
        ("laptop", "not utf-8"),
        ("laptop", "not json"),
    ],
)
def test_an_unreadable_codex_file_is_reported_and_the_import_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str, how: str
) -> None:
    """A Codex file that cannot be read, decoded as UTF-8 or parsed is reported with its
    reason on any locale, adds no credential, and the other file still imports."""
    from ge_api.services import credential_import

    files = {name: tmp_path / name / "auth.json" for name in ("platform", "laptop")}
    # The platform file holds a sign-in and a null key, so the importer takes the
    # laptop file's key: a broken laptop file read as Latin-1 would add one.
    sign_in = FAKE_CODEX_AUTH_JSON
    good = {"platform": sign_in, "laptop": '{"OPENAI_API_KEY": "sk-proj-laptop-key"}'}
    for name, path in files.items():
        if name == broken and how == "directory":
            path.mkdir(parents=True)
            continue
        path.parent.mkdir()
        if name == broken:
            path.write_bytes(
                b'{"OPENAI_API_KEY": "\xff"}' if how == "not utf-8" else b"{"
            )
        else:
            path.write_text(good[name])
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", files["platform"])
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", files["laptop"])
    _default_to_latin_1(monkeypatch)

    found = _shown(credential_import._discover_codex())

    reason = {
        "not utf-8": "not UTF-8",
        "directory": "Is a directory",
        "not json": "not valid JSON",
    }[how]
    unreadable = ("unreadable", reason, str(files[broken]))
    if broken == "platform":
        key = ("api_key", "sk-proj-laptop-key", str(files["laptop"]))
        assert found == [unreadable, key]
    else:
        assert found == [
            ("oauth_subscription", sign_in, str(files["platform"])),
            unreadable,
        ]


def test_the_laptop_codex_file_is_read_only_for_a_key_the_platform_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken laptop Codex file goes unreported while the platform file holds the key,
    since the import never needs to read it."""
    from ge_api.services import credential_import

    platform = tmp_path / "platform.json"
    platform.write_text('{"OPENAI_API_KEY": "sk-proj-platform-key"}')
    laptop = tmp_path / "laptop.json"
    laptop.write_bytes(b"\xff")
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", platform)
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", laptop)

    found = _shown(credential_import._discover_codex())

    assert found == [("api_key", "sk-proj-platform-key", str(platform))]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b'{"claudeAiOauth": {"accessToken": "\xff"}}', "not UTF-8"),
        (None, "Is a directory"),
        (b"[]", "not a JSON object"),
        (b"null", "not a JSON object"),
        (b"[" * 100_000, "not valid JSON"),
    ],
    ids=["not utf-8", "directory", "array", "null", "nested too deep"],
)
def test_an_unreadable_claude_file_is_reported_and_the_import_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes | None, reason: str
) -> None:
    """A Claude credentials file that cannot be read, decoded as UTF-8 or parsed as a
    JSON object is reported with its reason on any locale; the Codex key still loads."""
    from ge_api.services import credential_import

    claude = tmp_path / ".credentials.json"
    if content is None:
        claude.mkdir()
    else:
        claude.write_bytes(content)
    codex = tmp_path / "auth.json"
    codex.write_text(json.dumps({"OPENAI_API_KEY": "sk-proj-platform-key"}))

    def no_keychain_entry() -> None:
        """No Claude Code entry in the login keychain, so the file is read."""
        return None

    monkeypatch.setattr(credential_import, "_keychain_blob", no_keychain_entry)
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude)
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", codex)
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", tmp_path / "none.json")
    _default_to_latin_1(monkeypatch)

    found = _shown(credential_import.discover())

    assert found == [
        ("unreadable", reason, str(claude)),
        ("api_key", "sk-proj-platform-key", str(codex)),
    ]


def test_a_claude_keychain_entry_that_is_not_an_object_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A keychain entry holding JSON that is not an object is reported like the file,
    naming the keychain, instead of raising out of the import."""
    from ge_api.services import credential_import

    def array_entry() -> bytes:
        """A keychain entry holding a JSON array."""
        return b"[]"

    monkeypatch.setattr(credential_import, "_keychain_blob", array_entry)
    # The machine's own sign-in file must not stand in for the broken keychain entry.
    missing = tmp_path / ".credentials.json"
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", missing)

    found = _shown(credential_import._discover_claude())

    source = f"keychain:{credential_import.CLAUDE_KEYCHAIN_SERVICE}"
    assert found == [("unreadable", "not a JSON object", source)]


LOCKED_KEYCHAIN = (
    "security: SecKeychainSearchCopyNext: User interaction is not allowed."
)
NO_KEYCHAIN_ENTRY = (
    "security: SecKeychainSearchCopyNext: The specified item could not be found in the "
    "keychain."
)


#: What `security -w` prints for an entry holding a non-ASCII byte: its bytes as hex.
HEX_KEYCHAIN_ENTRY = (
    json.dumps(
        {
            **json.loads(FAKE_CLAUDE_CODE_CREDENTIALS),
            "mcpOAuth": {"café|1a2b": {"serverName": "café"}},
        },
        ensure_ascii=False,
    )
    .encode()
    .hex()
    .encode()
    + b"\n"
)
KEYCHAIN_SIGN_IN = ("oauth_subscription", FAKE_ANTHROPIC_OAUTH, "keychain")
FILE_SIGN_IN = ("oauth_subscription", FAKE_ANTHROPIC_OAUTH, "file")
LOCKED = ("unreadable", LOCKED_KEYCHAIN, "keychain")


@pytest.mark.parametrize(
    ("printed", "error", "status", "saved", "expected"),
    [
        (
            b'{"claudeAiOauth": {"accessToken": "\xff"}}',
            "",
            0,
            "",
            [("unreadable", "not UTF-8", "keychain")],
        ),
        (b"", LOCKED_KEYCHAIN, 36, "", [LOCKED]),
        (b"", LOCKED_KEYCHAIN, 36, FAKE_CLAUDE_CODE_CREDENTIALS, [FILE_SIGN_IN]),
        (b"", LOCKED_KEYCHAIN, 36, "{}", [LOCKED]),
        (b"", NO_KEYCHAIN_ENTRY, 44, "", []),
        (
            FAKE_CLAUDE_CODE_CREDENTIALS.encode(),
            "",
            0,
            FAKE_CLAUDE_CODE_CREDENTIALS,
            [KEYCHAIN_SIGN_IN],
        ),
        (HEX_KEYCHAIN_ENTRY, "", 0, "", [KEYCHAIN_SIGN_IN]),
        (b'{"mcpOAuth": {}}', "", 0, FAKE_CLAUDE_CODE_CREDENTIALS, [FILE_SIGN_IN]),
        (b" \n", "", 0, "", [("unreadable", "not valid JSON", "keychain")]),
    ],
    ids=[
        "not utf-8",
        "locked",
        "locked with file",
        "locked with empty file",
        "no entry",
        "entry over file",
        "printed as hex",
        "entry without sign-in",
        "empty entry",
    ],
)
def test_claude_discovery_reads_the_keychain_entry_then_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    printed: bytes,
    error: str,
    status: int,
    saved: str,
    expected: list[tuple[str, str, str]],
) -> None:
    """The keychain entry's sign-in, as text or hex, is used before the file's; a failed
    lookup is reported unless the file has one, and an entry without one is not."""
    from ge_api.services import credential_import

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "out").write_bytes(printed)
    security = bin_dir / "security"
    security.write_text(
        f'#!/bin/sh\ncat "{bin_dir}/out"\necho "{error}" >&2\nexit {status}\n'
    )
    security.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    claude = tmp_path / ".credentials.json"
    if saved:
        claude.write_text(saved)
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude)
    _default_to_latin_1(monkeypatch)

    found = _shown(credential_import._discover_claude())

    where = {
        "keychain": f"keychain:{credential_import.CLAUDE_KEYCHAIN_SERVICE}",
        "file": str(claude),
    }
    assert found == [(kind, value, where[source]) for kind, value, source in expected]


@pytest.mark.parametrize(
    "expiry", [1e30, float("nan"), -1e20], ids=["far", "nan", "neg"]
)
def test_a_claude_expiry_no_datetime_can_hold_imports_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expiry: float
) -> None:
    """An `expiresAt` no `datetime` can hold leaves the sign-in without an expiry,
    instead of raising out of discovery and stopping every other source's import."""
    from ge_api.services import credential_import

    bundle = json.loads(FAKE_CLAUDE_CODE_CREDENTIALS)
    bundle["claudeAiOauth"]["expiresAt"] = expiry
    claude = tmp_path / ".credentials.json"
    claude.write_text(json.dumps(bundle))
    monkeypatch.setattr(credential_import.shutil, "which", lambda name: None)
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude)

    found = credential_import._discover_claude()

    assert _shown(found) == [("oauth_subscription", FAKE_ANTHROPIC_OAUTH, str(claude))]
    assert [getattr(item, "expires_at", "missing") for item in found] == [None]


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired(["security"], 15),
        PermissionError(13, "Permission denied"),
    ],
    ids=["timeout", "launch"],
)
@pytest.mark.parametrize(
    "saved",
    ["", FAKE_CLAUDE_CODE_CREDENTIALS, "{"],
    ids=["no file", "file", "bad file"],
)
def test_a_keychain_lookup_that_raises_is_reported_unless_the_file_stands_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    saved: str,
) -> None:
    """A `security` run that times out or cannot start is reported with why, beside an
    unreadable credentials file, unless that file yields the sign-in."""
    from ge_api.services import credential_import

    def fail(*args: object, **kwargs: object) -> None:
        """Raise what `subprocess.run` raised for this case."""
        raise error

    monkeypatch.setattr(credential_import.shutil, "which", lambda name: "/bin/x")
    monkeypatch.setattr(credential_import.subprocess, "run", fail)
    claude = tmp_path / ".credentials.json"
    if saved:
        claude.write_text(saved)
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude)

    found = _shown(credential_import._discover_claude())

    keychain = f"keychain:{credential_import.CLAUDE_KEYCHAIN_SERVICE}"
    lookup = ("unreadable", str(error), keychain)
    if saved == FAKE_CLAUDE_CODE_CREDENTIALS:
        assert found == [("oauth_subscription", FAKE_ANTHROPIC_OAUTH, str(claude))]
    elif saved:
        assert found == [lookup, ("unreadable", "not valid JSON", str(claude))]
    else:
        assert found == [lookup]


def test_credentials_import_help_names_the_codex_files_it_reads(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`credentials import --help` names the platform login and the laptop file it
    takes a key from, the paths the import itself reads."""
    from ge_api import cli
    from ge_api.services import credential_import

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["credentials", "import", "--help"])
    shown = " ".join(capsys.readouterr().out.split())

    for path in (credential_import.CODEX_AUTH_FILE, credential_import.CODEX_KEY_FILE):
        assert f"~/{path.relative_to(Path.home())}" in shown, path


def _stub_import_command(
    monkeypatch: pytest.MonkeyPatch, found: list[tuple[str, str]] | None, *flags: str
) -> argparse.Namespace:
    """Point `credentials import` at outcomes of these (provider, kind) pairs, or with
    none at the real discovery and import, with no database or vault, and parse it."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services import credential_import
    from ge_api.services.credential_import import ImportOutcome, ImportReport

    @asynccontextmanager
    async def scope() -> AsyncIterator[None]:
        """Hand the command a session it never reads."""
        yield None

    async def ensure_user(session: object, user_id: str) -> None:
        """Skip the users row the command would create."""

    async def report(*args: object, **kwargs: object) -> ImportReport:
        """Report one imported credential per pair."""
        return ImportReport(
            [
                ImportOutcome(
                    source="s", provider=p, kind=k, label="l", status="imported"
                )
                for p, k in found or []
            ]
        )

    async def register(*args: object, **kwargs: object) -> SimpleNamespace:
        """Save nothing, and hand back the hint a saved credential carries."""
        return SimpleNamespace(hint="h")

    secrets = SimpleNamespace(default_user_id="u", fingerprint_salt="s")
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(secrets=secrets))
    monkeypatch.setattr(cli, "build_secret_store", lambda settings: None)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    if found is None:
        monkeypatch.setattr(credential_import, "register_credential", register)
    else:
        monkeypatch.setattr(cli, "import_credentials", report)
    return cli.build_parser().parse_args(
        ["credentials", "import", "--as-user", "u", *flags]
    )


@pytest.mark.parametrize(
    ("platform_file", "notice", "details", "exit_code"),
    [
        (None, True, [], 0),
        ("{", True, ["not valid JSON"], 2),
        ('{"auth_mode": "chatgpt"}', True, [], 0),
        ('{"OPENAI_API_KEY": "sk-proj-key"}', True, [], 0),
        (FAKE_CODEX_AUTH_JSON, False, [], 0),
    ],
    ids=["missing", "unreadable", "no tokens", "key only", "sign-in"],
)
async def test_credentials_import_names_a_missing_codex_sign_in_beside_other_finds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform_file: str | None,
    notice: bool,
    details: list[str],
    exit_code: int,
) -> None:
    """A run with a Claude credential still says no Codex sign-in came in, naming the
    platform file, whether missing, unreadable (with why) or holding no sign-in."""
    from ge_api import cli
    from ge_api.services import credential_import

    path = tmp_path / ".codex-platform" / "auth.json"
    if platform_file is not None:
        path.parent.mkdir()
        path.write_text(platform_file)
    claude = credential_import.Discovered(
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret=FAKE_ANTHROPIC_OAUTH,
        source="keychain",
    )

    def found_claude() -> list[credential_import.Discovered]:
        """A Claude Code sign-in, so the run has something other than Codex to show."""
        return [claude]

    args = _stub_import_command(monkeypatch, None)
    monkeypatch.setattr(credential_import, "_discover_claude", found_claude)
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", path)
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", tmp_path / "none.json")
    monkeypatch.setattr(cli, "CODEX_AUTH_FILE", path)

    assert await cli._run_credentials_import(args) == exit_code
    out = capsys.readouterr().out
    missing = (
        f"no Codex sign-in found in {path}; unless one is already saved, sign in with "
        "the platform login CONTRIBUTING.md shows"
    )
    notices = [line for line in out.splitlines() if "no Codex sign-in" in line]
    assert notices == ([missing] if notice else [])
    assert [
        line.strip() for line in out.splitlines() if line.startswith(" " * 6)
    ] == details


async def test_a_dry_run_import_still_reports_an_unreadable_file_and_exits_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A `--dry-run` preflight reports a malformed platform file with why, counts it
    as unreadable, not discovered, exits 2, and skips the readable Claude sign-in."""
    from ge_api import cli
    from ge_api.services import credential_import

    path = tmp_path / "auth.json"
    path.write_text("{")
    claude = credential_import.Discovered(
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret=FAKE_ANTHROPIC_OAUTH,
        source="keychain",
    )
    args = _stub_import_command(monkeypatch, None, "--dry-run")
    monkeypatch.setattr(credential_import, "_discover_claude", lambda: [claude])
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", path)
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", tmp_path / "none.json")

    assert await cli._run_credentials_import(args) == 2
    out = capsys.readouterr().out
    rows = sorted(
        line.split()[0] for line in out.splitlines() if line.startswith("  [")
    )
    assert rows == ["[skipped]", "[unreadable]"]
    assert [line.strip() for line in out.splitlines() if line.startswith(" " * 6)] == [
        "not valid JSON"
    ]
    counts = dict(line.split() for line in out.splitlines() if len(line.split()) == 2)
    assert (counts["discovered"], counts.get("unreadable")) == ("1", "1")


async def test_credentials_import_names_every_file_it_looked_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run that finds nothing names each file the import reads, the laptop Codex file
    included, since a key there is imported too."""
    from ge_api import cli

    args = _stub_import_command(monkeypatch, [])
    files = {
        name: tmp_path / name.lower()
        for name in ("CLAUDE_CREDENTIALS_FILE", "CODEX_AUTH_FILE", "CODEX_KEY_FILE")
    }
    for name, path in files.items():
        monkeypatch.setattr(cli, name, path)

    assert await cli._run_credentials_import(args) == 1
    out = capsys.readouterr().out
    for path in files.values():
        assert str(path) in out, path


@pytest.mark.parametrize("nested_in", ["file", "access_token"])
def test_import_reads_a_codex_file_nested_too_deep_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested_in: str
) -> None:
    """A Codex auth.json nested past the parser's limit reports as unreadable, and one
    whose access token's JWT is imports with no expiry, instead of RecursionError."""
    import base64

    from ge_api.services import credential_import

    too_deep = "[" * 100_000
    payload = base64.urlsafe_b64encode(too_deep.encode()).decode().rstrip("=")
    blob = {
        "file": too_deep,
        "access_token": json.dumps({"tokens": {"access_token": f"e30.{payload}.sig"}}),
    }[nested_in]
    auth = tmp_path / "auth.json"
    auth.write_text(blob)
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", auth)
    monkeypatch.setattr(credential_import, "CODEX_KEY_FILE", tmp_path / "none.json")

    found = credential_import._discover_codex()

    if nested_in == "file":
        assert _shown(found) == [("unreadable", "not valid JSON", str(auth))]
    else:
        (sign_in,) = found
        assert isinstance(sign_in, credential_import.Discovered)
        assert (sign_in.kind, sign_in.expires_at) == (
            CredentialKind.OAUTH_SUBSCRIPTION,
            None,
        )


def test_cleaning_a_secret_costs_about_its_own_size() -> None:
    """Codex security, PR 1666: a string per fragment let a crafted value cost 20x."""
    import tracemalloc

    from ge_core.scrubber import without_stray_whitespace

    fragments = 1 << 18
    secret = "ab " * fragments
    tracemalloc.start()
    try:
        cleaned = without_stray_whitespace(secret)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert cleaned == "ab" * fragments
    # One copy from `strip` and one from `translate`; `split` measured 20 times this.
    assert peak < 3 * len(secret)


def test_a_token_loses_every_kind_of_unicode_whitespace() -> None:
    import sys

    from ge_core.scrubber import without_stray_whitespace

    every = "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace())

    assert without_stray_whitespace(f"sk-{every}key") == "sk-key"


DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()


async def test_deepseek_registration_probes_the_rows_live_catalog(
    secret_store: LocalFileSecretStore,
) -> None:
    from ge_api.services.credentials import validate_credential_material

    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await validate_credential_material(
            CredentialProvider.DEEPSEEK,
            CredentialKind.API_KEY,
            "sk-deepseek-live-key",
            secret_store,
            http=http,
        )

    assert str(seen[0].url) == "https://api.deepseek.com/models"
    assert seen[0].headers["authorization"] == "Bearer sk-deepseek-live-key"


async def test_a_deepseek_key_the_provider_rejects_is_unusable(
    secret_store: LocalFileSecretStore,
) -> None:
    from ge_api.services.credentials import validate_credential_material

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(401))
    ) as http:
        with pytest.raises(CredentialUnusable, match="DeepSeek rejected this API key"):
            await validate_credential_material(
                CredentialProvider.DEEPSEEK,
                CredentialKind.API_KEY,
                "sk-deepseek-revoked-key",
                secret_store,
                http=http,
            )


#: Hugging Face's `whoami-v2` answer for a valid fine-grained token, recorded
#: live 2026-10-07 with personal fields redacted; the permissions are as recorded.
HF_WHOAMI_BODY = json.dumps(
    {
        "type": "user",
        "name": "davidbzyk",
        "canPay": True,
        "isPro": True,
        "orgs": [],
        "auth": {
            "type": "access_token",
            "accessToken": {
                "displayName": "general",
                "role": "fineGrained",
                "fineGrained": {
                    "canReadGatedRepos": True,
                    "global": ["discussion.write", "post.write"],
                    "scoped": [
                        {
                            "entity": {"name": "davidbzyk", "type": "user"},
                            "permissions": [
                                "repo.content.read",
                                "repo.write",
                                "inference.serverless.write",
                            ],
                        }
                    ],
                },
            },
        },
    }
)
FAKE_HF_TOKEN = "hf_" + "Tq4Zx9Lm" * 5


async def test_credential_options_include_the_compute_provider(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The vault's provider list reads the compute registry beside the model one."""
    response = await client.get(
        "/settings/credential-options", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200
    huggingface = next(
        item for item in response.json() if item["provider"] == "huggingface"
    )
    assert huggingface == {
        "provider": "huggingface",
        "label": "Hugging Face",
        "kinds": ["api_key"],
        "delivery": "compute",
        "task_secret_env": ["HF_TOKEN"],
    }


async def test_a_task_secret_row_alone_offers_a_runnable_settings_entry(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    """A provider only `TASK_SECRETS` names (Hugging Face with the compute table
    emptied) is still offered in Settings and its kind is runnable."""
    from ge_api.routers import settings as settings_router
    from ge_core.models import compute_providers
    from ge_core.models.credential import usable_kinds_for

    monkeypatch.setattr(settings_router, "COMPUTE_PROVIDERS", {})
    monkeypatch.setattr(
        compute_providers, "compute_credential_kinds", lambda _provider: frozenset()
    )

    response = await client.get(
        "/settings/credential-options", headers=as_user(users["contributor"])
    )

    assert response.status_code == 200
    assert {
        "provider": "huggingface",
        "label": "Hugging Face",
        "kinds": ["api_key"],
        "delivery": "task",
        "task_secret_env": ["HF_TOKEN"],
    } in response.json()
    assert CredentialKind.API_KEY in usable_kinds_for(CredentialProvider.HUGGINGFACE)


async def test_a_huggingface_token_is_checked_against_its_identity_endpoint(
    secret_store: LocalFileSecretStore,
) -> None:
    """Save-time validation makes one bearer call to the identity endpoint."""
    from ge_api.services.credentials import validate_credential_material

    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the request and answer with the recorded identity body."""
        seen.append(request)
        return httpx.Response(200, content=HF_WHOAMI_BODY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await validate_credential_material(
            CredentialProvider.HUGGINGFACE,
            CredentialKind.API_KEY,
            FAKE_HF_TOKEN,
            secret_store,
            http=http,
        )

    assert str(seen[0].url) == "https://huggingface.co/api/whoami-v2"
    assert seen[0].headers["authorization"] == f"Bearer {FAKE_HF_TOKEN}"


async def test_a_huggingface_token_the_provider_rejects_is_unusable(
    secret_store: LocalFileSecretStore,
) -> None:
    """Recorded live: an invalid token answers 401 `Invalid username or password.`"""
    from ge_api.services.credentials import validate_credential_material

    rejected = httpx.Response(401, json={"error": "Invalid username or password."})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: rejected)
    ) as http:
        with pytest.raises(
            CredentialUnusable, match="Hugging Face rejected this token"
        ):
            await validate_credential_material(
                CredentialProvider.HUGGINGFACE,
                CredentialKind.API_KEY,
                FAKE_HF_TOKEN,
                secret_store,
                http=http,
            )


async def test_a_huggingface_outage_is_unavailable_not_a_rejection(
    secret_store: LocalFileSecretStore,
) -> None:
    """A provider 5xx is reported as unavailable, never as a bad token."""
    from ge_api.services.credentials import validate_credential_material

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(503))
    ) as http:
        with pytest.raises(
            CredentialValidationUnavailable,
            match="Hugging Face validation is temporarily unavailable",
        ):
            await validate_credential_material(
                CredentialProvider.HUGGINGFACE,
                CredentialKind.API_KEY,
                FAKE_HF_TOKEN,
                secret_store,
                http=http,
            )


async def test_a_huggingface_token_registers_replaces_and_revokes(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    secret_store: LocalFileSecretStore,
) -> None:
    """R1: the compute credential lives in the same vault as model credentials."""
    checked: list[str] = []

    async def validate(provider, kind, secret, store):
        """Accept the token and record that it was checked."""
        checked.append(secret)

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="huggingface", kind="api_key", label=None, secret=FAKE_HF_TOKEN
        ),
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["label"] == "hugging_face"
    assert body["usable"] is True and body["unusable_reason"] is None
    assert FAKE_HF_TOKEN not in created.text

    rotated = FAKE_HF_TOKEN + "Rotated"
    replaced = await client.patch(
        f"/settings/credentials/{body['credential_id']}",
        json={"secret": rotated},
        headers=headers,
    )
    assert replaced.status_code == 200, replaced.text
    assert checked == [FAKE_HF_TOKEN, rotated]

    revoked = await client.delete(
        f"/settings/credentials/{body['credential_id']}", headers=headers
    )
    assert revoked.status_code in (200, 204), revoked.text
    listed = await client.get("/settings/credentials", headers=headers)
    assert all(item["provider"] != "huggingface" for item in listed.json())


# Review (2026-11-19), shown invalid: these stay beside the route's other registration
# and secret-replace tests and the `_body` helper they share. Moving three would split
# one route's tests across two modules; splitting this module is its own refactor,
# outside this PR's one purpose (Git rule 3).
async def test_registration_calls_the_provider_with_no_transaction_open(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    secret_store: LocalFileSecretStore,
) -> None:
    """Review (PR 2363): POST commits its duplicate check before the provider call, so
    a registration waiting on the user's validation slot holds no pool connection."""
    open_during: list[bool] = []

    async def validate(provider, kind, secret, store):
        """Record whether the request's session had a transaction open."""
        open_during.append(session.in_transaction())

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="huggingface", kind="api_key", label=None, secret=FAKE_HF_TOKEN
        ),
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    assert open_during == [False]


async def test_a_secret_replacement_calls_the_provider_with_no_transaction_open(
    client: httpx.AsyncClient,
    api_app,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    secret_store: LocalFileSecretStore,
) -> None:
    """Review (PR 2363): PATCH with a new secret commits its reads before the provider
    call, as POST does, and the replacement still lands."""
    salt = api_app.state.services.settings.secrets.fingerprint_salt
    credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id=users["contributor"],
        provider=CredentialProvider.HUGGINGFACE,
        kind=CredentialKind.API_KEY,
        label="hf",
        secret=FAKE_HF_TOKEN,
        salt=salt,
    )
    open_during: list[bool] = []

    async def validate(provider, kind, secret, store):
        """Record whether the request's session had a transaction open."""
        open_during.append(session.in_transaction())

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    rotated = FAKE_HF_TOKEN + "Rotated"
    replaced = await client.patch(
        f"/settings/credentials/{credential.credential_id}",
        json={"secret": rotated},
        headers=as_user(users["contributor"]),
    )
    assert replaced.status_code == 200, replaced.text
    assert open_during == [False]
    stored = await session.scalar(
        sa.select(UserCredential.fingerprint).where(
            UserCredential.credential_id == credential.credential_id
        )
    )
    assert stored == fingerprint(rotated, salt=salt)


async def test_a_huggingface_token_the_provider_rejects_is_refused_at_save(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    secret_store: LocalFileSecretStore,
) -> None:
    """A rejected token returns 422 and no row is stored."""

    async def reject(provider, kind, secret, store):
        """Refuse the token as the provider's identity check would."""
        raise CredentialUnusable("Hugging Face rejected this token")

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", reject)
    headers = as_user(users["contributor"])
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="huggingface",
            kind="api_key",
            label=None,
            secret=FAKE_HF_TOKEN + "Revoked",
        ),
        headers=headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Hugging Face rejected this token"
    listed = await client.get("/settings/credentials", headers=headers)
    assert listed.json() == []


async def test_a_rejected_key_sent_twice_asks_the_provider_twice(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    secret_store: LocalFileSecretStore,
) -> None:
    """41: no verdict is kept between requests, so the same rejected key sent twice
    asks the provider twice. Red before: a 15 s in-process cache answered the second."""
    calls: list[str] = []

    async def reject(provider, kind, secret, store):
        """Count the provider call, then refuse as its identity check would."""
        calls.append(secret)
        raise CredentialUnusable("Hugging Face rejected this token")

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", reject)
    secret = FAKE_HF_TOKEN + "Twice"
    body = _body(provider="huggingface", kind="api_key", label=None, secret=secret)
    headers = as_user(users["contributor"])

    first = await client.post("/settings/credentials", json=body, headers=headers)
    second = await client.post("/settings/credentials", json=body, headers=headers)

    assert [first.status_code, second.status_code] == [422, 422]
    assert calls == [secret, secret]


async def test_a_huggingface_subscription_kind_is_refused_without_a_provider_call(
    client: httpx.AsyncClient,
    users: dict[str, str],
    secret_store: LocalFileSecretStore,
) -> None:
    """The row accepts a token only; no request leaves for a kind it lacks."""
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="huggingface",
            kind="oauth_subscription",
            label=None,
            secret=FAKE_HF_TOKEN,
        ),
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 422
    assert "has no oauth_subscription path" in response.json()["detail"]


async def test_cheaperinference_failed_validation_never_stores_material(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    secret_store: LocalFileSecretStore,
    tmp_path: Path,
) -> None:
    raw_key = "ci-private-key-that-must-not-be-stored"

    async def reject(*args, **kwargs):
        raise CredentialUnusable("credential could not be validated by the provider")

    async def must_not_register(*args, **kwargs):
        raise AssertionError("registration ran after validation failed")

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", reject)
    monkeypatch.setattr(
        "ge_api.routers.settings.register_credential", must_not_register
    )
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="cheaperinference",
            kind="api_key",
            label="ci",
            secret=raw_key,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422
    assert raw_key not in response.text
    assert secret_store is not None
    secret_root = tmp_path / "secrets"
    assert not secret_root.exists() or not list(secret_root.iterdir())


async def test_cheaperinference_validation_outage_is_retryable_and_stores_nothing(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    raw_key = "ci-private-key-blocked-by-provider-outage"

    async def unavailable(*args, **kwargs):
        raise CredentialValidationUnavailable(
            "CheaperInference validation is temporarily unavailable"
        )

    async def must_not_register(*args, **kwargs):
        raise AssertionError("registration ran without authoritative validation")

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", unavailable
    )
    monkeypatch.setattr(
        "ge_api.routers.settings.register_credential", must_not_register
    )
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="cheaperinference",
            kind="api_key",
            label="ci",
            secret=raw_key,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 503
    assert "temporarily unavailable" in response.json()["detail"]
    assert raw_key not in response.text
    secret_root = tmp_path / "secrets"
    assert not secret_root.exists() or not list(secret_root.iterdir())


async def test_cheaperinference_duplicate_is_refused_before_provider_validation(
    client: httpx.AsyncClient,
    api_app,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "ci-duplicate-private-key-A9x_Kd3Qw8Ex2m"
    await register_credential(
        session,
        api_app.state.services.secrets,
        user_id=users["contributor"],
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="existing_ci",
        secret=secret,
        salt=api_app.state.services.settings.secrets.fingerprint_salt,
    )

    async def must_not_validate(*args, **kwargs):
        raise AssertionError("duplicate detection must precede provider I/O")

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", must_not_validate
    )
    response = await client.post(
        "/settings/credentials",
        json=_body(provider="cheaperinference", kind="api_key", secret=secret),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 409, response.text


async def test_cheaperinference_validation_is_one_per_user_and_process_bounded(
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """41: one user's validations run one at a time and each asks the provider, since
    no verdict is kept; four run at once per process. Red before: 8 asks made 1 call."""
    from ge_api.routers.settings import _validate_registration_material

    calls = 0
    active = 0
    max_active = 0

    async def validate(*args, **kwargs):
        nonlocal calls, active, max_active
        calls += 1
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    common = {
        "provider": CredentialProvider.CHEAPERINFERENCE,
        "kind": CredentialKind.API_KEY,
        "store": api_app.state.services.secrets,
    }
    await asyncio.gather(
        *(
            _validate_registration_material(
                user_id="same-user", secret="same-private-key-A9x_Kd3Qw8Ex2m", **common
            )
            for _ in range(8)
        )
    )
    assert calls == 8
    assert max_active == 1

    max_active = 0
    await asyncio.gather(
        *(
            _validate_registration_material(
                user_id=f"user-{index}",
                secret=f"private-key-{index}-A9x_Kd3Qw8Ex2m",
                **common,
            )
            for index in range(8)
        )
    )
    assert calls == 16
    assert max_active == 4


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


async def test_a_user_can_designate_and_replace_one_default_per_provider_path(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    first = await client.post(
        "/settings/credentials",
        json=_body(label="first"),
        headers=headers,
    )
    second = await client.post(
        "/settings/credentials",
        json=_body(label="second", secret=FAKE_ANTHROPIC_KEY, kind="api_key"),
        headers=headers,
    )
    same_path = await client.post(
        "/settings/credentials",
        json=_body(label="same_path", secret=FAKE_ANTHROPIC_OAUTH + "-second"),
        headers=headers,
    )

    assert first.json()["is_default"] is False
    assert second.json()["is_default"] is False
    designated = await client.put(
        f"/settings/credentials/{first.json()['credential_id']}/default",
        headers=headers,
    )
    other_path = await client.put(
        f"/settings/credentials/{second.json()['credential_id']}/default",
        headers=headers,
    )
    replaced = await client.put(
        f"/settings/credentials/{same_path.json()['credential_id']}/default",
        headers=headers,
    )

    assert designated.status_code == 200, designated.text
    assert other_path.status_code == 200, other_path.text
    assert replaced.status_code == 200, replaced.text
    listed = await client.get("/settings/credentials", headers=headers)
    by_id = {row["credential_id"]: row for row in listed.json()}
    assert by_id[first.json()["credential_id"]]["is_default"] is False
    assert by_id[same_path.json()["credential_id"]]["is_default"] is True
    assert by_id[second.json()["credential_id"]]["is_default"] is True


async def test_a_subscription_credential_carries_the_registry_concurrency_default(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """442: a subscription judge prefills the launcher's cap from its own row."""
    headers = as_user(users["contributor"])
    subscription = await client.post(
        "/settings/credentials", json=_body(label="judge_sub"), headers=headers
    )
    api_key = await client.post(
        "/settings/credentials",
        json=_body(label="judge_key", secret=FAKE_ANTHROPIC_KEY, kind="api_key"),
        headers=headers,
    )
    assert subscription.status_code == 201, subscription.text
    assert api_key.status_code == 201, api_key.text

    listed = await client.get("/settings/credentials", headers=headers)
    by_id = {row["credential_id"]: row for row in listed.json()}
    assert by_id[subscription.json()["credential_id"]][
        "default_max_concurrency"
    ] == subscription_max_concurrency_default(
        CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION
    )
    assert by_id[api_key.json()["credential_id"]]["default_max_concurrency"] is None


async def test_revoking_a_default_clears_it_and_it_cannot_be_redesignated(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post("/settings/credentials", json=_body(), headers=headers)
    path = f"/settings/credentials/{created.json()['credential_id']}"
    designated = await client.put(f"{path}/default", headers=headers)
    assert designated.json()["is_default"] is True

    revoked = await client.delete(path, headers=headers)
    redesignated = await client.put(f"{path}/default", headers=headers)

    assert revoked.json()["is_default"] is False
    assert redesignated.status_code == 409, redesignated.text
    assert "revoked" in redesignated.json()["detail"]


async def _secret_ref(session: AsyncSession, credential_id: str) -> str:
    """The vault ref the credential row names."""
    ref = await session.scalar(
        sa.select(UserCredential.secret_ref).where(
            UserCredential.credential_id == UUID(credential_id)
        )
    )
    assert ref is not None
    return ref


async def test_a_revoke_commits_before_it_destroys_the_secret(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    secret_store: LocalFileSecretStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vault delete that fails after the commit leaves the credential revoked, never
    live without its secret, and asking again destroys the blob."""
    headers = as_user(users["contributor"])
    created = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()
    path = f"/settings/credentials/{created['credential_id']}"
    ref = await _secret_ref(session, created["credential_id"])
    real_delete, asked, open_at_delete = secret_store.delete, [], []

    async def refuse_the_first(secret_ref: str) -> None:
        """Record whether a transaction is open when a delete begins; the first delete
        fails, the rest reach the real store."""
        asked.append(secret_ref)
        open_at_delete.append(session.in_transaction())
        if len(asked) == 1:
            raise OSError("vault unavailable")
        await real_delete(secret_ref)

    monkeypatch.setattr(secret_store, "delete", refuse_the_first)

    first = await client.delete(path, headers=headers)

    assert first.status_code == 200, first.text
    assert first.json()["revoked_at"] is not None
    assert open_at_delete == [False]  # the revoke had committed when the delete began
    assert await secret_store.get(ref)

    again = await client.delete(path, headers=headers)

    assert again.status_code == 200, again.text
    with pytest.raises(SecretNotFound):
        await secret_store.get(ref)


async def test_the_service_revoke_leaves_the_secret_for_the_caller_to_destroy(
    session: AsyncSession, users: dict[str, str], secret_store: LocalFileSecretStore
) -> None:
    """The vault is outside the DB transaction, so a revoke that rolls back must not
    have destroyed the blob: the delete follows the commit, in the caller."""
    credential = await _anthropic_key(session, secret_store, users)
    ref = credential.secret_ref

    await revoke_credential(
        session, credential_id=credential.credential_id, user_id=users["contributor"]
    )

    assert credential.revoked_at is not None
    assert await secret_store.get(ref) == FAKE_ANTHROPIC_KEY


async def test_the_sweep_reaps_material_only_a_revoked_credential_names(
    session: AsyncSession, users: dict[str, str], secret_store: LocalFileSecretStore
) -> None:
    """A delete that failed after the revoke committed leaves the blob behind, and the
    revoked row still names it; that row no longer counts as a reference."""
    from ge_api.services.credentials import collect_orphaned_secrets

    live = await _anthropic_key(session, secret_store, users, label="live")
    revoked = await _anthropic_key(
        session, secret_store, users, secret=FAKE_ANTHROPIC_KEY_2, label="gone"
    )
    await revoke_credential(
        session, credential_id=revoked.credential_id, user_id=users["contributor"]
    )

    swept = await collect_orphaned_secrets(session, secret_store)

    assert swept == [revoked.secret_ref]
    with pytest.raises(SecretNotFound):
        await secret_store.get(revoked.secret_ref)
    assert await secret_store.get(live.secret_ref) == FAKE_ANTHROPIC_KEY


async def test_the_sweep_reaps_material_only_a_released_gateway_route_names(
    session: AsyncSession, users: dict[str, str], secret_store: LocalFileSecretStore
) -> None:
    """The rule covers every row kind that marks its material destroyed: a released
    gateway route no longer keeps its key in the vault."""
    from ge_api.services.credentials import collect_orphaned_secrets

    job_id = uuid4()
    gateway_ref = secret_store.reference_for(f"gateway:https://gateway.test:{job_id}")
    await secret_store.put_at(gateway_ref, "sk-funded-gateway-key")
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"ge-job-{job_id}",
                model="openrouter/openai/gpt-4.1",
                token_id="gateway-token-id",
                secret_ref=gateway_ref,
                released_at=datetime.now(UTC),
            ),
        )
    )
    await session.flush()

    swept = await collect_orphaned_secrets(session, secret_store)

    assert swept == [gateway_ref]


async def test_the_sweep_reaps_both_secrets_only_a_revoked_model_endpoint_names(
    session: AsyncSession, users: dict[str, str], secret_store: LocalFileSecretStore
) -> None:
    """Both retired endpoint refs are swept while another endpoint stays live."""
    from ge_api.db.tables import ModelEndpoint
    from ge_api.services.credentials import collect_orphaned_secrets
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

    revoked_connector_ref = await secret_store.put("revoked endpoint connector")
    revoked_upstream_ref = await secret_store.put("lm-token-revoked")
    live_connector_ref = await secret_store.put("live endpoint connector")
    live_upstream_ref = await secret_store.put("lm-token-live")
    session.add_all(
        [
            ModelEndpoint(
                user_id=users["contributor"],
                label="Revoked endpoint",
                access=EndpointAccess.RELAY,
                connector_secret_ref=revoked_connector_ref,
                upstream_key_secret_ref=revoked_upstream_ref,
                status=EndpointStatus.REVOKED,
                revoked_at=datetime.now(UTC),
            ),
            ModelEndpoint(
                user_id=users["contributor"],
                label="Live endpoint",
                access=EndpointAccess.RELAY,
                connector_secret_ref=live_connector_ref,
                upstream_key_secret_ref=live_upstream_ref,
                status=EndpointStatus.PENDING,
            ),
        ]
    )
    await session.flush()

    swept = await collect_orphaned_secrets(session, secret_store)

    assert set(swept) == {revoked_connector_ref, revoked_upstream_ref}
    with pytest.raises(SecretNotFound):
        await secret_store.get(revoked_connector_ref)
    with pytest.raises(SecretNotFound):
        await secret_store.get(revoked_upstream_ref)
    assert await secret_store.get(live_connector_ref) == "live endpoint connector"
    assert await secret_store.get(live_upstream_ref) == "lm-token-live"


async def test_the_sweep_keeps_a_blob_a_revoked_row_and_a_live_row_both_name(
    session: AsyncSession, users: dict[str, str], secret_store: LocalFileSecretStore
) -> None:
    """Only a retired row's claim is dropped: a live gateway route naming the same
    blob keeps it, so a secret in use is never swept."""
    from ge_api.services.credentials import collect_orphaned_secrets

    credential = await _anthropic_key(session, secret_store, users)
    await revoke_credential(
        session, credential_id=credential.credential_id, user_id=users["contributor"]
    )
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            status=RunStatus.RUNNING,
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"ge-job-{job_id}",
                model="openrouter/openai/gpt-4.1",
                token_id="gateway-token-id",
                secret_ref=credential.secret_ref,
            ),
        )
    )
    await session.flush()

    swept = await collect_orphaned_secrets(session, secret_store)

    assert swept == []
    assert await secret_store.get(credential.secret_ref) == FAKE_ANTHROPIC_KEY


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


async def test_short_cheaperinference_credential_never_reaches_provider_validation(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def must_not_validate(*args, **kwargs):
        raise AssertionError("local shape rejection must precede provider I/O")

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", must_not_validate
    )
    response = await client.post(
        "/settings/credentials",
        json=_body(provider="cheaperinference", kind="api_key", secret="1"),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    assert "scrubber" in response.json()["detail"].lower()


async def test_a_cloud_platform_scoped_google_token_is_accepted_for_antigravity(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The scope-rejection rule was DISPROVEN empirically (2026-08-26): the
    principal's cloud-platform-scoped ~/.gemini/oauth_creds.json was refused
    by the old rule, and `agy models` then authenticated with that exact
    file. agy requests its extra scopes at browser sign-in but does not
    require them on API calls, so cloud-platform is accepted; a token with
    neither cloud-platform nor any agy scope stays refused (next test).
    """
    gemini_style_token = json.dumps(
        {
            "access_token": "placeholder-not-a-real-access-token",
            "refresh_token": "placeholder-not-a-real-refresh-token",
            "scope": (
                "https://www.googleapis.com/auth/cloud-platform "
                "https://www.googleapis.com/auth/userinfo.email openid"
            ),
            "token_type": "Bearer",
        }
    )

    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="antigravity",
            kind="oauth_subscription",
            label="gemini_style_token",
            secret=gemini_style_token,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 201, response.text


async def test_a_google_token_with_no_usable_scope_is_refused_for_antigravity(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Still refused: neither cloud-platform nor any agy sign-in scope means
    no Google API agy talks to will take the token, and registration is the
    only moment a person is present to read why. The secret never echoes."""
    scopeless = json.dumps(
        {
            "access_token": "placeholder-not-a-real-access-token",
            "refresh_token": "placeholder-not-a-real-refresh-token",
            "scope": "openid https://www.googleapis.com/auth/userinfo.email",
            "token_type": "Bearer",
        }
    )

    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="antigravity",
            kind="oauth_subscription",
            label="scopeless",
            secret=scopeless,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "antigravity_login" in detail
    assert "placeholder-not-a-real-refresh-token" not in detail


async def test_a_kind_the_provider_has_no_path_for_is_refused(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """`agy` has no API-key path, so such a row could only ever fail.

    Stored, it would report `unsupported` forever and never be advertised by
    the roster -- a credential that exists only to fail at launch. The refusal
    names the kinds that do work, because "no" without "instead, this" sends
    someone back to guess.
    """
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="antigravity",
            kind="api_key",
            label="wrong_kind",
            secret="sk-not-a-real-antigravity-key-000",
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "no api_key path" in detail
    assert "oauth_subscription" in detail


async def test_an_unresearched_pair_is_still_stored_not_refused(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The other direction, and the one worth protecting.

    Google OAuth has no *verified* mapping because nobody has read the licence
    -- a fact about us, not about Google. SPEC 5.3c stores it and refuses the
    run, so it becomes usable the day somebody does the reading, with no
    re-registration. The refusal above must not generalise into this.
    """
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="google",
            kind="oauth_subscription",
            label="gemini_oauth",
            secret="AIza" + "b7Kq2mZ" * 5,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 201, response.text
    assert response.json()["health"] == "unsupported"
    assert response.json()["usable"] is False


async def test_an_antigravity_token_registers(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The scope set `agy`'s own sign-in requests, read off a live sign-in URL."""
    token = json.dumps(
        {
            "access_token": "placeholder-not-a-real-access-token",
            "refresh_token": "placeholder-not-a-real-refresh-token",
            "scope": (
                "https://www.googleapis.com/auth/cloud-platform "
                "https://www.googleapis.com/auth/userinfo.email "
                "https://www.googleapis.com/auth/userinfo.profile "
                "https://www.googleapis.com/auth/cclog "
                "https://www.googleapis.com/auth/experimentsandconfigs "
                "https://www.googleapis.com/auth/aicode openid"
            ),
            "token_type": "Bearer",
        }
    )

    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="antigravity",
            kind="oauth_subscription",
            label="antigravity_subscription",
            secret=token,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 201, response.text
    assert response.json()["provider"] == "antigravity"
    assert "placeholder-not-a-real-refresh-token" not in response.text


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
        "/settings/credentials", json=_body(label="a_second_name"), headers=headers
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


# ── no per-user registration limit ─────────────────────────────────────────


async def test_registration_has_no_per_user_limit(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """A user can hold more credentials than the retired limit of 20 allowed."""
    headers = as_user(users["contributor"])
    for index in range(25):
        response = await client.post(
            "/settings/credentials",
            json=_body(
                label=f"many_{index}",
                secret=f"sk-ant-oat01-many-{index}-A9x_Kd3Qw8Ex2m",
            ),
            headers=headers,
        )
        assert response.status_code == 201, response.text

    listed = await client.get("/settings/credentials", headers=headers)

    assert listed.status_code == 200, listed.text
    assert len(listed.json()) == 25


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


async def test_an_unnamed_credential_takes_the_providers_display_name(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """No `label` in the body means "OpenRouter", not "" and not a 422.

    The failure this closes is not hypothetical: a production row was found
    named `run-104-apex`, after the debug run whose client happened to send
    that string. Nothing refuses an ad-hoc label -- it is the user's own
    field -- but *omitting* it now produces something a person recognises,
    which removes the reason a client would invent one.
    """
    body = _body()
    del body["label"]

    created = await client.post(
        "/settings/credentials", json=body, headers=as_user(users["contributor"])
    )

    assert created.status_code == 201, created.text
    assert created.json()["label"] == "anthropic"


async def test_rename_changes_the_label_and_nothing_else(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """PATCH the name; fingerprint, hint, and health are untouched.

    Asserted field by field rather than as "the label changed", because the
    risk in a partial update is the field it touches *besides* the one asked
    for -- a rename that quietly re-derived the hint would still pass a check
    that only looked at `label`.
    """
    headers = as_user(users["contributor"])
    created = await client.post("/settings/credentials", json=_body(), headers=headers)
    before = created.json()

    renamed = await client.patch(
        f"/settings/credentials/{before['credential_id']}",
        json={"label": "personal_claude_subscription"},
        headers=headers,
    )

    assert renamed.status_code == 200, renamed.text
    after = renamed.json()
    assert after["label"] == "personal_claude_subscription"
    for field in ("credential_id", "provider", "kind", "fingerprint", "hint", "health"):
        assert after[field] == before[field]
    assert FAKE_ANTHROPIC_OAUTH not in renamed.text

    # And it persisted, rather than living in the response only.
    fetched = await client.get(
        f"/settings/credentials/{before['credential_id']}", headers=headers
    )
    assert fetched.json()["label"] == "personal_claude_subscription"


async def test_admin_cannot_rename_another_users_credential(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """403, for the same reason read and revoke are (see the test above).

    A rename is not a read of the material, but it is a write to somebody
    else's row, and the ownership rule this module runs on has no `is_admin`
    branch anywhere else either.
    """
    created = await client.post(
        "/settings/credentials", json=_body(), headers=as_user(users["contributor"])
    )
    credential_id = created.json()["credential_id"]

    renamed = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"label": "mine_now"},
        headers=as_user(users["admin"]),
    )

    assert renamed.status_code == 403, renamed.text
    assert "admin does not imply access" in renamed.json()["detail"]


async def test_rename_refuses_an_empty_label(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Blank is a 422 here even though it is a default at registration.

    The two are not inconsistent: *omitting* a name asks the server to choose
    one, while *sending* an empty one asks it to store a row with no readable
    identity at all. The second is the state this whole change exists to get
    out of the database.
    """
    headers = as_user(users["contributor"])
    created = await client.post("/settings/credentials", json=_body(), headers=headers)

    renamed = await client.patch(
        f"/settings/credentials/{created.json()['credential_id']}",
        json={"label": ""},
        headers=headers,
    )

    assert renamed.status_code == 422, renamed.text


async def test_two_renames_to_one_name_answer_a_conflict_not_a_500(
    engine, tmp_path
) -> None:
    """The second rename waits for the first, then is refused by name, not the index."""
    from ge_api.services.credentials import CredentialConflict, rename_credential

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"rename-race-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "rename-race")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
    ids = []
    try:
        for secret in (FAKE_ANTHROPIC_KEY, FAKE_OPENROUTER_KEY):
            async with factory() as session:
                credential = await register_credential(
                    session,
                    store,
                    user_id=user_id,
                    provider=(
                        CredentialProvider.ANTHROPIC
                        if secret == FAKE_ANTHROPIC_KEY
                        else CredentialProvider.OPENROUTER
                    ),
                    kind=CredentialKind.API_KEY,
                    secret=secret,
                    salt=SALT,
                )
                await session.commit()
                ids.append(credential.credential_id)

        waiting = asyncio.Event()

        def _mark(_connection, _cursor, statement: str, *_rest) -> None:
            """Note the second rename's first statement that can wait on the first."""
            if "pg_advisory_xact_lock" in statement or statement.startswith(
                "UPDATE user_credentials"
            ):
                waiting.set()

        async def second_rename() -> None:
            """Rename the other key to the same name in its own session."""
            async with factory() as second:
                connection = await second.connection()
                sa.event.listen(
                    connection.sync_connection, "before_cursor_execute", _mark
                )
                await rename_credential(
                    second, credential_id=ids[1], user_id=user_id, label="shared"
                )
                await second.commit()

        async with factory() as first:
            await rename_credential(
                first, credential_id=ids[0], user_id=user_id, label="shared"
            )
            renaming = asyncio.create_task(second_rename())
            await asyncio.wait_for(waiting.wait(), timeout=5)
            await asyncio.sleep(0.1)
            assert not renaming.done()
            await first.commit()
        with pytest.raises(CredentialConflict):
            await renaming
    finally:
        async with engine.begin() as connection:
            await _delete_user_and_saved_key_asks(connection, user_id, ids)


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
        label="claude_code_subscription",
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
            credential_source=CredentialSource.UNKNOWN,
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
            cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        )
    )
    await session.flush()

    await revoke_credential(
        session,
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
    # And the tier the join reports is deliverable (ruling, 2026-08-26): what
    # this test is really about is that the join *resolves* -- a past trial can
    # still be traced to the credential that produced it after revocation.
    assert is_delivery_eligible(CredentialSource.BYO_OAUTH)


async def test_revocation_destroys_the_material(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    secret_store: LocalFileSecretStore,
) -> None:
    """A revoked token that still resolves is a revocation nobody performed."""
    headers = as_user(users["contributor"])
    created = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()
    ref = await _secret_ref(session, created["credential_id"])

    revoked = await client.delete(
        f"/settings/credentials/{created['credential_id']}", headers=headers
    )

    assert revoked.status_code == 200, revoked.text
    with pytest.raises(SecretNotFound):
        await secret_store.get(ref)


async def test_revoking_cheaperinference_requests_active_route_cancellation(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="active_ci",
        secret="ci-active-private-key-A9x_Kd3Qw8Ex2m",
        salt="ci-active-revocation",
    )
    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    alias = login_deployment_alias(credential.credential_id, "openai/gpt-4.1-nano")
    job = JobSubmission(
        job_id=job_id,
        submitted_by=users["contributor"],
        status=RunStatus.RUNNING,
        harbor_job_config={
            "agents": [{"name": "goose", "model_name": f"openai/{model}"}]
        },
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.test",
            key_alias=f"ge-job-{job_id}",
            model=model,
            token_id=f"gateway-token-{job_id}",
            secret_ref=secret_store.reference_for(
                f"gateway:https://gateway.test:{job_id}"
            ),
            funding_route="byo_api_key",
            credential_id=credential.credential_id,
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-4.1-nano",
            deployment_alias=alias,
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )
    session.add(job)
    await session.flush()

    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )
    await session.refresh(job)

    assert credential.revoked_at is not None
    assert job.cancel_requested_at is not None


@pytest.mark.parametrize("case", ["live", "released", "another_login"])
async def test_revoking_a_judge_only_login_cancels_the_job_it_still_funds(
    session: AsyncSession, users: dict[str, str], secret_store, case: str
) -> None:
    """A job with no agent route on the login is asked to cancel only while its live
    judge route spends that login; a released route or another login's does not."""
    owner = users["contributor"]
    judge_login = await register_credential(
        session,
        secret_store,
        user_id=owner,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="judge_login",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    other_login = await register_credential(
        session,
        secret_store,
        user_id=owner,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="other_login",
        secret=FAKE_ANTHROPIC_KEY_2,
        salt=SALT,
    )
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        submitted_by=owner,
        status=RunStatus.RUNNING,
        harbor_job_config={"agents": [{"name": "goose", "model_name": "x/y"}]},
    )
    session.add(job)
    await session.flush()
    spent = other_login if case == "another_login" else judge_login
    session.add(
        PluginRunGatewayRoute(
            run_id=job_id,
            role=JUDGE_ROLE,
            gateway_id="https://gateway.test",
            key_alias=f"ge-job-{JUDGE_ROLE}-{job_id}",
            model="anthropic/claude-opus-5-5",
            cli_model="byok/anthropic/claude-opus-5-5",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            secret_ref=secret_store.reference_for(f"gateway:judge:{job_id}"),
            credential_id=spent.credential_id,
            credential_secret_ref=spent.secret_ref,
            provider=spent.provider,
            upstream_model="anthropic/claude-opus-5-5",
            deployment_alias=login_deployment_alias(
                spent.credential_id, "anthropic/claude-opus-5-5"
            ),
            input_cost_per_token=1e-6,
            output_cost_per_token=5e-6,
            catalog_observed_at=datetime.now(UTC),
            minted_at=datetime.now(UTC),
            released_at=datetime.now(UTC) if case == "released" else None,
        )
    )
    await session.flush()

    await revoke_credential(
        session,
        credential_id=judge_login.credential_id,
        user_id=owner,
    )
    await session.refresh(job)

    assert (job.cancel_requested_at is not None) is (case == "live")


async def test_revocation_waits_for_a_concurrent_route_insert(engine, tmp_path) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # Recover synthetic rows if an interrupted prior run never reached teardown.
    async with engine.begin() as connection:
        stale_jobs = sa.select(JobSubmission.job_id).where(
            JobSubmission.submitted_by.like("route-revoke-race-%")
        )
        await connection.execute(
            sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id.in_(stale_jobs))
        )
        await connection.execute(
            sa.delete(JobSubmission).where(
                JobSubmission.submitted_by.like("route-revoke-race-%")
            )
        )
        await connection.execute(
            sa.delete(User).where(User.user_id.like("route-revoke-race-%"))
        )
    user_id = f"route-revoke-race-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "route-revoke-race")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.CHEAPERINFERENCE,
            kind=CredentialKind.API_KEY,
            secret="ci-concurrent-private-key-A9x_Kd3Qw8Ex2m",
            salt="ci-concurrent-revocation",
        )
        await setup.commit()
        credential_id = credential.credential_id

    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    alias = login_deployment_alias(credential_id, "openai/gpt-4.1-nano")
    try:
        async with factory() as submitter:
            await lock_credential_admission_scope(
                submitter, credential_id=credential_id
            )
            submitter.add(
                JobSubmission(
                    job_id=job_id,
                    submitted_by=user_id,
                    status=RunStatus.PENDING,
                    harbor_job_config={
                        "agents": [{"name": "goose", "model_name": f"openai/{model}"}]
                    },
                    gateway_route=JobGatewayRoute(
                        gateway_id="https://gateway.test",
                        key_alias=f"ge-job-{job_id}",
                        model=model,
                        token_id=f"gateway-token-{job_id}",
                        secret_ref=store.reference_for(
                            f"gateway:https://gateway.test:{job_id}"
                        ),
                        funding_route="byo_api_key",
                        credential_id=credential_id,
                        provider=CredentialProvider.CHEAPERINFERENCE,
                        upstream_model="openai/gpt-4.1-nano",
                        deployment_alias=alias,
                        input_cost_per_token=0.000000085,
                        output_cost_per_token=0.00000034,
                        catalog_endpoint="https://api.cheaperinference.com/v1/models",
                        catalog_observed_at=datetime.now(UTC),
                    ),
                )
            )
            await submitter.flush()

            async def revoke() -> None:
                async with factory() as revoker:
                    await revoke_credential(
                        revoker,
                        credential_id=credential_id,
                        user_id=user_id,
                    )
                    await revoker.commit()

            revocation = asyncio.create_task(revoke())
            await asyncio.sleep(0.1)
            assert not revocation.done()
            await submitter.commit()
            await revocation

        async with factory() as observer:
            job = await observer.get(JobSubmission, job_id)
            credential = await observer.get(UserCredential, credential_id)
            assert job is not None and job.cancel_requested_at is not None
            assert credential is not None and credential.revoked_at is not None
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == job_id)
            )
            await connection.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await _delete_user_and_saved_key_asks(connection, user_id, [credential_id])


async def test_replace_waits_for_a_submission_holding_admission(
    engine, tmp_path
) -> None:
    from ge_api.services.credentials import replace_credential_secret

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"replace-admission-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "replace-admission")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.CHEAPERINFERENCE,
            kind=CredentialKind.API_KEY,
            secret="ci-admission-private-key-A9x_Kd3Qw8Ex2m",
            salt="ci-replace-admission",
        )
        await setup.commit()
        credential_id = credential.credential_id
        admitted_ref = credential.secret_ref

    try:
        async with factory() as submitter:
            await lock_credential_admission_scope(
                submitter, credential_id=credential_id
            )

            async def edit() -> None:
                async with factory() as editor:
                    await replace_credential_secret(
                        editor,
                        store,
                        credential_id=credential_id,
                        user_id=user_id,
                        secret="ci-admission-replacement-B7y_Lm4Rt9Fz",
                        salt="ci-replace-admission",
                    )
                    await editor.commit()

            editing = asyncio.create_task(edit())
            await asyncio.sleep(0.1)
            assert not editing.done()
            row = await submitter.get(UserCredential, credential_id)
            assert row is not None and row.secret_ref == admitted_ref
            await submitter.commit()
            await editing

        async with factory() as observer:
            edited = await observer.get(UserCredential, credential_id)
            assert edited is not None and edited.secret_ref != admitted_ref
    finally:
        async with engine.begin() as connection:
            await _delete_user_and_saved_key_asks(connection, user_id, [credential_id])


async def test_a_launch_reading_across_an_edit_resolves_the_new_secret(
    engine, tmp_path, monkeypatch
) -> None:
    """The edit deletes the replaced blob after it commits; a launch that read
    the row before that must follow the row, not refuse as unregistered."""
    import ge_api.services.credentials as credentials_service
    from ge_api.services.credentials import replace_credential_secret

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"launch-across-edit-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "launch-across-edit")
    replacement = "sk-ant-api03-" + "Nw6_Tz3" * 8
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            secret=FAKE_ANTHROPIC_KEY,
            salt=SALT,
        )
        await setup.commit()
        credential_id = credential.credential_id

    read = credentials_service.read_credential
    edited: list[str] = []

    async def read_then_edit(session, **kwargs):
        row = await read(session, **kwargs)
        if edited:
            return row
        edited.append("once")
        async with factory() as editor:
            _, replaced = await replace_credential_secret(
                editor,
                store,
                credential_id=credential_id,
                user_id=user_id,
                secret=replacement,
                salt=SALT,
            )
            await editor.commit()
        assert replaced is not None
        await store.delete(replaced)
        return row

    monkeypatch.setattr(credentials_service, "read_credential", read_then_edit)
    try:
        async with factory() as launcher:
            material = await resolve_for_run(
                launcher, store, credential_id=credential_id, user_id=user_id
            )
        assert replacement in material.env.values()
    finally:
        async with engine.begin() as connection:
            await _delete_user_and_saved_key_asks(connection, user_id, [credential_id])


async def test_a_launch_follows_back_to_back_edits_to_the_live_secret(
    engine, tmp_path, monkeypatch
) -> None:
    """A second edit can reclaim the first replacement while the launch follows
    it; the launch keeps following until the row's ref holds still."""
    import ge_api.services.credentials as credentials_service
    from ge_api.services.credentials import replace_credential_secret

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"launch-two-edits-{uuid4()}"
    first = "sk-ant-api03-" + "Fa1_Qx8" * 8
    second = "sk-ant-api03-" + "Sb2_Wy9" * 8

    async def edit(secret: str) -> None:
        async with factory() as editor:
            _, replaced = await replace_credential_secret(
                editor,
                store,
                credential_id=credential_id,
                user_id=user_id,
                secret=secret,
                salt=SALT,
            )
            await editor.commit()
        assert replaced is not None
        await LocalFileSecretStore.delete(store, replaced)

    class SecondEditOnFirstRead(LocalFileSecretStore):
        async def get(self, ref: str) -> str:
            if ref == first_ref and not edits:
                edits.append("second")
                await edit(second)
            return await super().get(ref)

    store = SecondEditOnFirstRead(tmp_path / "launch-two-edits")
    edits: list[str] = []
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            secret=FAKE_ANTHROPIC_KEY,
            salt=SALT,
        )
        await setup.commit()
        credential_id = credential.credential_id

    read = credentials_service.read_credential
    first_ref = ""

    async def read_then_edit(session, **kwargs):
        nonlocal first_ref
        row = await read(session, **kwargs)
        if first_ref:
            return row
        first_ref = "pending"
        await edit(first)
        async with factory() as observer:
            edited = await observer.get(UserCredential, credential_id)
            assert edited is not None
            first_ref = edited.secret_ref
        return row

    monkeypatch.setattr(credentials_service, "read_credential", read_then_edit)
    try:
        async with factory() as launcher:
            material = await resolve_for_run(
                launcher, store, credential_id=credential_id, user_id=user_id
            )
        assert edits == ["second"]
        assert second in material.env.values()
    finally:
        async with engine.begin() as connection:
            await _delete_user_and_saved_key_asks(connection, user_id, [credential_id])


async def test_a_launch_following_an_edit_still_refuses_an_expired_bundle(
    engine, tmp_path, monkeypatch
) -> None:
    """Following the row to a replacement must pass the same health gate a launch
    starting after the edit would: an already-expired bundle is refused."""
    import ge_api.services.credentials as credentials_service
    from ge_api.services.credentials import replace_credential_secret

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"launch-expired-edit-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "launch-expired-edit")
    now = int(datetime.now(UTC).timestamp())
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            secret=_codex_auth_json(exp=now + 86_400, refresh_token="rt-live"),
            salt=SALT,
        )
        await setup.commit()
        credential_id = credential.credential_id

    read = credentials_service.read_credential
    edited: list[str] = []

    async def read_then_edit(session, **kwargs):
        row = await read(session, **kwargs)
        if edited:
            return row
        edited.append("once")
        async with factory() as editor:
            _, replaced = await replace_credential_secret(
                editor,
                store,
                credential_id=credential_id,
                user_id=user_id,
                secret=_codex_auth_json(exp=now - 3_600, refresh_token="rt-dead"),
                salt=SALT,
            )
            await editor.commit()
        assert replaced is not None
        await store.delete(replaced)
        return row

    monkeypatch.setattr(credentials_service, "read_credential", read_then_edit)
    try:
        async with factory() as launcher:
            with pytest.raises(CredentialUnusable):
                await resolve_for_run(
                    launcher, store, credential_id=credential_id, user_id=user_id
                )
    finally:
        async with engine.begin() as connection:
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


async def test_concurrent_revoke_refreshes_the_locked_identity_map_row(
    engine, tmp_path
) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"revoke-race-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "revoke-race")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            secret=FAKE_ANTHROPIC_KEY,
            salt="revoke-race",
        )
        await setup.commit()
        credential_id = credential.credential_id

    try:
        async with factory() as stale:
            loaded = await stale.get(UserCredential, credential_id)
            assert loaded is not None and loaded.revoked_at is None
            async with factory() as winner:
                won = await revoke_credential(
                    winner,
                    credential_id=credential_id,
                    user_id=user_id,
                )
                await winner.commit()
                won_at = won.revoked_at

            replay = await revoke_credential(
                stale,
                credential_id=credential_id,
                user_id=user_id,
            )
            assert replay.revoked_at == won_at
    finally:
        async with engine.begin() as connection:
            await _delete_user_and_saved_key_asks(connection, user_id, [credential_id])


@pytest.mark.parametrize(
    ("input_cost", "output_cost"),
    [(None, 0.00000034), (0.000000085, None)],
)
async def test_cheaperinference_route_requires_a_complete_price_snapshot(
    session: AsyncSession,
    users: dict[str, str],
    secret_store,
    input_cost: float | None,
    output_cost: float | None,
) -> None:
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="priced_ci",
        secret="ci-priced-private-key-A9x_Kd3Qw8Ex2m",
        salt="ci-complete-price",
    )
    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    alias = login_deployment_alias(credential.credential_id, "openai/gpt-4.1-nano")
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            status=RunStatus.PENDING,
            harbor_job_config={
                "agents": [{"name": "goose", "model_name": f"openai/{model}"}]
            },
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"ge-job-{job_id}",
                model=model,
                secret_ref=secret_store.reference_for(
                    f"gateway:https://gateway.test:{job_id}"
                ),
                funding_route="byo_api_key",
                credential_id=credential.credential_id,
                provider=CredentialProvider.CHEAPERINFERENCE,
                upstream_model="openai/gpt-4.1-nano",
                deployment_alias=alias,
                input_cost_per_token=input_cost,
                output_cost_per_token=output_cost,
                catalog_endpoint="https://api.cheaperinference.com/v1/models",
                catalog_observed_at=datetime.now(UTC),
            ),
        )
    )

    with pytest.raises(sa.exc.IntegrityError, match="funding_route_coherent"):
        await session.flush()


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
        label="claude_code_subscription",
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
    assert "CLAUDE_FORCE_OAUTH" not in material.env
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
        label="codex_auth_json",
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
    assert "CODEX_FORCE_AUTH_JSON" not in material.env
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
        label="expired_subscription",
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
        label="personal_key",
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


# ── the wiring: a stored credential actually reaches a run ─────────────────
#
# Every test below drives a **production** path. The review found that the
# vault was unreachable — no submission path passed `credential_id` — and that
# the worker tests hid it by setting the column by hand afterwards. A test that
# constructs state the real path never produces proves nothing, so these all
# start at an HTTP request or at `submit_task_job`.


async def _stored_task(session: AsyncSession, users: dict[str, str]):
    from ge_api.db.tables import Task

    task = Task(
        org="acme",
        name="widget",
        version=1,
        digest="sha256:" + "a" * 64,
        archive_digest="sha256:" + "b" * 64,
        contributor_id=users["contributor"],
        title="Widget",
        domain="office",
    )
    session.add(task)
    await session.flush()
    return task


async def test_submitting_a_job_attaches_the_stored_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Register, submit, and the queued row names the credential.

    **This is the test the review said was missing, and the one that decides
    whether this ticket shipped anything.** A contributor registers a
    subscription, submits a `claude-code` run through the API, and the job must
    carry `credential_id` — otherwise the vault is a settings page attached to
    nothing and every run goes out platform-metered regardless.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) is not None
    stored = await session.get(UserCredential, job.credential_for(CredentialRole.AGENT))
    assert stored is not None
    assert stored.user_id == users["contributor"]
    assert stored.provider is CredentialProvider.ANTHROPIC


async def test_a_job_from_a_user_with_no_credential_stays_platform_metered(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The backwards-compatible default, asserted rather than assumed.

    Auto-selection must never invent a credential. A user who has stored
    nothing gets exactly the pre-vault behaviour — which is what lets this land
    without touching any existing caller.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user(users["contributor"]),
    )

    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) is None


async def test_the_agent_decides_which_provider_is_selected(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Two credentials, one agent, no ambiguity: the agent names the provider.

    R24's constraint in practice — a `codex` run must not pick up the Anthropic
    subscription just because it was registered first.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)
    await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["codex"]},
        headers=headers,
    )

    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    stored = await session.get(UserCredential, job.credential_for(CredentialRole.AGENT))
    assert stored is not None
    assert stored.provider is CredentialProvider.OPENAI


async def test_an_ambiguous_selection_is_refused_not_guessed(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Two credentials that both fit, and an agent we cannot place.

    "Newest wins" would silently bill a run to a subscription the submitter did
    not choose, and they would find out from an invoice. 409 naming both, so
    the caller can pass an explicit id.
    """
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)
    await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=headers,
    )

    assert response.status_code == 409, response.text
    assert "more than one stored credential" in response.json()["detail"]


async def test_naming_someone_elses_credential_is_forbidden_at_submit(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The submission path enforces ownership, not just the settings routes."""
    task = await _stored_task(session, users)
    created = await client.post(
        "/settings/credentials", json=_body(), headers=as_user(users["contributor"])
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "credential_id": created.json()["credential_id"],
        },
        headers=as_user(users["lab"]),
    )

    assert response.status_code == 403, response.text


async def test_an_expired_credential_is_refused_at_submit_not_at_launch(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Refuse while the caller is still there to be told.

    A run that dies twenty minutes in on a token that aged out looks like a
    task defect and burns a real trial. The submission path checks health, so
    the failure arrives in the response to the request that caused it.
    """
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    created = await client.post(
        "/settings/credentials", json=_body(expires_at=past), headers=headers
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "credential_id": created.json()["credential_id"],
        },
        headers=headers,
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "expired" in detail
    assert "refresh is not implemented" in detail


async def test_the_gate_attaches_only_an_explicit_judge_credential(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """`nop` and `oracle` spend nothing; the rubric's judge does.

    A gate that ran platform-metered while the contributor believed they were
    self-testing is D14 broken in the direction that costs us money.
    """
    from ge_api.services.gate import enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await _stored_task(session, users)
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret=FAKE_CODEX_AUTH_JSON,
        salt=SALT,
    )

    job = await enqueue_gate_run(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        submitted_by=users["contributor"],
        judge_credential_id=credential.credential_id,
    )

    assert job.credential_for(CredentialRole.JUDGE) == credential.credential_id
    assert job.credential_for(CredentialRole.AGENT) is None


# ── health ─────────────────────────────────────────────────────────────────


async def test_health_is_derived_on_every_read_not_stored(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The five states, and why a boolean could not carry them.

    `expiring_soon` is the one that makes the page an instrument: it is the
    difference between warning a contributor and reporting their outage.
    """
    headers = as_user(users["contributor"])
    soon = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    later = (datetime.now(UTC) + timedelta(days=30)).isoformat()

    warning = await client.post(
        "/settings/credentials",
        json=_body(expires_at=soon, label="expiring"),
        headers=headers,
    )
    fine = await client.post(
        "/settings/credentials",
        json=_body(
            expires_at=later, label="fine", secret=FAKE_ANTHROPIC_KEY, kind="api_key"
        ),
        headers=headers,
    )
    undated = await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )

    assert warning.json()["health"] == "expiring_soon"
    assert fine.json()["health"] == "valid"
    assert undated.json()["health"] == "unknown"
    # All three still run. Warning about a token that works must not read as an
    # outage, and refusing every credential we cannot date would refuse every
    # API key.
    for response in (warning, fine, undated):
        assert response.json()["usable"] is True


async def test_an_unsupported_pair_reports_unsupported_not_unknown(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Gemini: stored because a user asserted it, refused because we cannot."""
    response = await client.post(
        "/settings/credentials",
        json=_body(provider="google", label="gemini", secret="AIza" + "b7Kq2mZ" * 5),
        headers=as_user(users["contributor"]),
    )
    assert response.json()["health"] == "unsupported"
    assert response.json()["usable"] is False


# ── no orphaned plaintext ──────────────────────────────────────────────────


async def test_a_losing_duplicate_registration_leaves_no_material(
    session: AsyncSession,
    users: dict[str, str],
    secret_store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unique index is the real arbiter; the read check above it can race.

    `register_credential` calls `store.put` before it flushes, so two writers
    registering the same key both write material and one loses at the index --
    leaving a mode-0600 plaintext file that nothing references and nothing can
    ever reach, because `delete` is only called from `revoke_credential` and
    revocation needs a row.

    The race is reproduced by making the *pre-check* miss once, which is
    exactly what a concurrent writer sees: it read before the other
    transaction committed. Everything after that is the real code path.
    """
    import sqlalchemy.exc

    kwargs = {
        "user_id": users["contributor"],
        "provider": CredentialProvider.ANTHROPIC,
        "kind": CredentialKind.OAUTH_SUBSCRIPTION,
        "secret": FAKE_ANTHROPIC_OAUTH,
        "salt": SALT,
    }
    await register_credential(session, secret_store, label="first", **kwargs)
    files_before = sorted(p.name for p in secret_store._root.iterdir())

    original = session.scalar
    seen = {"n": 0}

    async def _blind_duplicate_check(*args, **kwargs_):
        seen["n"] += 1
        # The duplicate check is the first read.
        if seen["n"] == 1:
            return None  # the duplicate check misses, as a racing writer's does
        return await original(*args, **kwargs_)

    monkeypatch.setattr(session, "scalar", _blind_duplicate_check)

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        await register_credential(session, secret_store, label="racer", **kwargs)

    # The losing writer's material is gone. Before the fix this directory held
    # one more file than the database had rows, permanently.
    assert sorted(p.name for p in secret_store._root.iterdir()) == files_before


# ── the paths the second review found ──────────────────────────────────────


async def test_a_validation_error_does_not_echo_the_secret(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """FastAPI writes this response, and it used to write the secret into it.

    Pydantic attaches `input` to every error, and for a `missing` error `input`
    is the whole parsed body — so a POST missing a required field returned 422
    carrying the token verbatim. Every route we wrote honoured the write-only
    property and the one route the framework wrote for us did not, which is
    exactly the kind of hole a test on well-formed requests never finds.

    The omitted field is `kind`. It used to be `label`, until `label` became
    optional (it now defaults to the provider's display name) — which took the
    trigger away, not the property. Repointing at another required field keeps
    the assertion exactly as strong; deleting the test because its example
    stopped raising would have retired the scrubbing along with it.
    """
    response = await client.post(
        "/settings/credentials",
        # `kind` omitted on purpose.
        json={
            "provider": "anthropic",
            "label": "a_key",
            "secret": FAKE_ANTHROPIC_KEY,
        },
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422
    assert FAKE_ANTHROPIC_KEY not in response.text
    assert FAKE_ANTHROPIC_KEY[:20] not in response.text
    # The parts a client needs to fix its request survive.
    body = response.json()["detail"][0]
    assert body["loc"] == ["body", "kind"]
    assert "input" not in body


async def test_an_unmapped_agent_selects_nothing_rather_than_guessing(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """ "They only have one credential" is a guess about an unknown agent.

    The pinned Harbor class declares `gemini-cli` as Google. Handing it the
    user's single Anthropic OAuth token would attach a credential the agent
    cannot authenticate with, touch `last_used_at`, and write `byo_oauth` to
    `cost_attribution` — wrong in the direction that decides delivery
    eligibility. A mismatched provider must remain platform-metered.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["gemini-cli"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )

    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) is None


async def test_a_spendless_agent_still_gets_the_single_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The fallback's real constituency: the gate's judge.

    `nop` and `oracle` spend nothing themselves, so no agent name can identify
    whose credential the verifier's judge should bill — which is why they are
    the only agents the single-credential fallback serves.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["oracle"]},
        headers=headers,
    )

    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) is not None


async def _store_compute_token(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    label: str | None = None,
    secret: str = FAKE_HF_TOKEN,
) -> str:
    """Store a Hugging Face token without calling Hugging Face; returns its id."""

    async def accept(provider, kind, secret, store):
        """Stand in for the provider's identity check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    created = await client.post(
        "/settings/credentials",
        json=_body(provider="huggingface", kind="api_key", label=label, secret=secret),
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


async def test_a_compute_credential_is_not_a_candidate_for_the_spendless_fallback(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token that starts machines must not make the judge's credential ambiguous."""
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    model = await client.post("/settings/credentials", json=_body(), headers=headers)
    await _store_compute_token(client, headers, monkeypatch)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["oracle"]},
        headers=headers,
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) == UUID(
        model.json()["credential_id"]
    )


async def test_a_lone_compute_credential_is_never_selected_for_a_run(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With only a machine token stored, a spendless run binds no credential."""
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await _store_compute_token(client, headers, monkeypatch)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["oracle"]},
        headers=headers,
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) is None


async def test_naming_a_compute_credential_for_a_run_is_refused(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A machine token named as the agent credential is refused by name."""
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    compute_id = await _store_compute_token(client, headers, monkeypatch)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["oracle"],
            "credential_id": compute_id,
        },
        headers=headers,
    )

    assert response.status_code == 409, response.text
    assert "compute credential" in response.json()["detail"]


async def test_a_compute_credential_is_not_offered_for_a_spendless_agent(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trial analysis asks this for `oracle`; a machine token is not a candidate."""
    from ge_api.services.credentials import (
        candidate_credentials_for_agent,
        runnable_credentials_for_agent,
    )

    headers = as_user(users["contributor"])
    model = await client.post("/settings/credentials", json=_body(), headers=headers)
    await _store_compute_token(client, headers, monkeypatch)
    expected = [UUID(model.json()["credential_id"])]

    _, candidates = await candidate_credentials_for_agent(
        session, user_id=users["contributor"], agent="oracle"
    )
    runnable = await runnable_credentials_for_agent(
        session, user_id=users["contributor"], agent="oracle"
    )

    assert [c.credential_id for c in candidates] == expected
    assert [c.credential_id for c in runnable] == expected


async def test_a_compute_credential_can_be_made_the_default_of_its_path(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vault offers Make default on every usable row, a machine token included."""
    headers = as_user(users["contributor"])
    await _store_compute_token(client, headers, monkeypatch, label="first_token")
    second = await _store_compute_token(
        client,
        headers,
        monkeypatch,
        label="second_token",
        secret=FAKE_HF_TOKEN + "Second",
    )

    response = await client.put(
        f"/settings/credentials/{second}/default", headers=headers
    )

    assert response.status_code == 200, response.text
    assert response.json()["is_default"] is True


async def test_an_unknown_credential_id_is_a_404_not_a_500(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The same code `/settings/credentials/{id}` returns for the same mistake."""
    task = await _stored_task(session, users)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "credential_id": str(uuid4()),
        },
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 404, response.text


async def test_the_gate_refuses_someone_elses_credential(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """Latent today, which is why it belongs here rather than in the first
    route that exposes the parameter and does not know the worker's
    `resolve_for_run` was the only thing standing between it and cross-user
    credential use."""
    from ge_api.services.gate import enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await _stored_task(session, users)
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="theirs",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )

    with pytest.raises(CredentialForbidden):
        await enqueue_gate_run(
            session,
            task,
            meter=NoopCostMeter(MeterSettings()),
            submitted_by=users["lab"],
            credential_id=credential.credential_id,
        )


async def test_the_sweep_deletes_material_no_row_references(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The residue the flush-window fix cannot reach.

    Material is written before the request-scoped commit, so a failure in
    between leaves a file nothing points at and nothing can otherwise delete —
    `delete` is only reachable through `revoke_credential`, which needs a row.
    """
    from ge_api.services.credentials import collect_orphaned_secrets

    kept = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="referenced",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )
    orphan = await secret_store.put(FAKE_ANTHROPIC_KEY)

    reported = await collect_orphaned_secrets(session, secret_store, dry_run=True)
    assert reported == [orphan]
    # A dry run touches nothing.
    assert await secret_store.get(orphan) == FAKE_ANTHROPIC_KEY

    swept = await collect_orphaned_secrets(session, secret_store)

    assert swept == [orphan]
    with pytest.raises(SecretNotFound):
        await secret_store.get(orphan)
    # And the referenced one is untouched — this refuses to delete anything it
    # cannot account for, so a bug that empties the query cannot shred a store.
    assert await secret_store.get(kept.secret_ref) == FAKE_ANTHROPIC_OAUTH


async def test_a_negative_sweep_limit_is_refused_not_read_as_all_but_n(
    session: AsyncSession, secret_store
) -> None:
    """Review: `[:limit]` with -5 swept every orphan but the last five."""
    from ge_api.cli import build_parser
    from ge_api.services.credentials import collect_orphaned_secrets

    orphans = [await secret_store.put(f"orphan-{n}") for n in range(3)]

    with pytest.raises(ValueError, match="zero or more"):
        await collect_orphaned_secrets(session, secret_store, limit=-1)
    with pytest.raises(SystemExit):
        build_parser().parse_args(["credentials", "gc", "--limit", "-1"])
    assert [await secret_store.get(ref) for ref in orphans] == [
        "orphan-0",
        "orphan-1",
        "orphan-2",
    ]


async def test_the_sweep_keeps_material_referenced_by_a_gateway_route(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    from ge_api.services.credentials import collect_orphaned_secrets

    job_id = uuid4()
    gateway_ref = secret_store.reference_for(f"gateway:https://gateway.test:{job_id}")
    await secret_store.put_at(gateway_ref, "sk-funded-gateway-key")
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            status=RunStatus.RUNNING,
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"ge-job-{job_id}",
                model="openrouter/openai/gpt-4.1",
                token_id="gateway-token-id",
                secret_ref=gateway_ref,
            ),
        )
    )
    await session.flush()
    orphan = await secret_store.put(FAKE_ANTHROPIC_KEY)

    swept = await collect_orphaned_secrets(session, secret_store)

    assert swept == [orphan]
    assert await secret_store.get(gateway_ref) == "sk-funded-gateway-key"


def test_no_setting_keeps_a_vault_ref_since_the_worker_key_retired() -> None:
    """OQ4: the Batch worker is impersonated, so a stale key ref keeps nothing alive."""
    from ge_api.services.credentials import settings_secret_refs

    stale = Settings(gcpbatch={"worker_credential_ref": "kms:" + "7a" * 16})

    assert settings_secret_refs(stale) == frozenset()
    assert settings_secret_refs(Settings()) == frozenset()


async def test_gc_spares_material_a_reference_names_under_another_backend(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """After `credentials migrate-store` every row reads `kms:<hex>` while the
    file store (the rollback copy) still holds `file:<hex>`: same secret."""
    from ge_api.services.credentials import collect_orphaned_secrets

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="migrated",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    file_ref = credential.secret_ref
    # The rewrite `migrate_secret_store` performs: new prefix, same hex.
    credential.secret_ref = "kms:" + file_ref.removeprefix("file:")
    await session.flush()

    assert await collect_orphaned_secrets(session, secret_store, dry_run=True) == []
    assert await secret_store.get(file_ref) == FAKE_ANTHROPIC_KEY


async def test_gc_keeps_the_worker_key_named_under_the_other_backend(
    session: AsyncSession, secret_store
) -> None:
    """A worker-key setting still naming the pre-migration backend keeps its key."""
    from ge_api.services.credentials import collect_orphaned_secrets

    worker_ref = await secret_store.put("worker-service-account-key-material")
    stale = "kms:" + worker_ref.removeprefix("file:")

    swept = await collect_orphaned_secrets(session, secret_store, keep={stale})

    assert swept == []
    assert await secret_store.get(worker_ref) == "worker-service-account-key-material"


async def test_gc_deletes_at_most_limit_orphans_per_pass(
    session: AsyncSession, secret_store
) -> None:
    """The registry lock is held while deleting, so one pass is bounded."""
    from ge_api.services.credentials import collect_orphaned_secrets

    values = {await secret_store.put(f"{FAKE_ANTHROPIC_KEY}{n}"): n for n in range(3)}
    orphans = sorted(values)

    first = await collect_orphaned_secrets(session, secret_store, limit=2)

    assert first == orphans[:2]
    assert (
        await secret_store.get(orphans[2])
        == f"{FAKE_ANTHROPIC_KEY}{values[orphans[2]]}"
    )
    assert await collect_orphaned_secrets(session, secret_store, limit=2) == [
        orphans[2]
    ]


@pytest.mark.parametrize("_run", range(2))
async def test_registration_and_gc_serialize_the_reference_registry(
    engine, tmp_path, _run
) -> None:
    class BlockingStore(LocalFileSecretStore):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.material_written = asyncio.Event()
            self.continue_registration = asyncio.Event()

        async def put(self, secret: str) -> str:
            ref = await super().put(secret)
            self.material_written.set()
            await self.continue_registration.wait()
            return ref

    from ge_api.services.credentials import collect_orphaned_secrets

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"gc-race-{uuid4()}"
    store = BlockingStore(tmp_path / f"gc-race-{_run}")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()

    async def register() -> UserCredential:
        async with factory() as isolated:
            credential = await register_credential(
                isolated,
                store,
                user_id=user_id,
                provider=CredentialProvider.ANTHROPIC,
                kind=CredentialKind.API_KEY,
                secret=FAKE_ANTHROPIC_KEY,
                salt=SALT,
            )
            await isolated.commit()
            return credential

    async def sweep() -> list[str]:
        async with factory() as isolated:
            removed = await collect_orphaned_secrets(isolated, store)
            await isolated.commit()
            return removed

    registration = asyncio.create_task(register())
    try:
        await asyncio.wait_for(store.material_written.wait(), timeout=2)
        collection = asyncio.create_task(sweep())
        await asyncio.sleep(0.05)
        assert not collection.done()
        store.continue_registration.set()
        credential, removed = await asyncio.gather(registration, collection)

        assert removed == []
        assert await store.get(credential.secret_ref) == FAKE_ANTHROPIC_KEY
    finally:
        store.continue_registration.set()
        if not registration.done():
            await registration
        async with engine.begin() as connection:
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


@pytest.mark.parametrize("_run", range(2))
async def test_endpoint_registration_and_gc_serialize_the_reference_registry(
    engine, tmp_path, _run
) -> None:
    from ge_api.services.endpoints import create_endpoint
    from ge_core.config import RelaySettings, Settings
    from ge_core.models.self_hosted import EndpointAccess

    class BlockingStore(LocalFileSecretStore):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.material_written = asyncio.Event()
            self.continue_registration = asyncio.Event()

        async def put(self, secret: str) -> str:
            ref = await super().put(secret)
            self.material_written.set()
            await self.continue_registration.wait()
            return ref

    from ge_api.services.credentials import collect_orphaned_secrets

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"endpoint-gc-race-{uuid4()}"
    store = BlockingStore(tmp_path / f"endpoint-gc-race-{_run}")
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    settings = Settings(
        data_dir=tmp_path / "data",
        relay=RelaySettings(
            public_host="relay.example.com", port_range="26000-26001", tls_ca_file=ca
        ),
    )
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()

    async def register() -> tuple[str, str]:
        async with factory() as isolated:
            endpoint, _ = await create_endpoint(
                isolated,
                store,
                settings,
                user_id=user_id,
                label=None,
                access=EndpointAccess.RELAY,
                local_port=1234,
                upstream_api_key="lm-token",
            )
            await isolated.commit()
            assert endpoint.connector_secret_ref and endpoint.upstream_key_secret_ref
            return endpoint.connector_secret_ref, endpoint.upstream_key_secret_ref

    async def sweep() -> list[str]:
        async with factory() as isolated:
            removed = await collect_orphaned_secrets(isolated, store)
            await isolated.commit()
            return removed

    registration = asyncio.create_task(register())
    try:
        await asyncio.wait_for(store.material_written.wait(), timeout=2)
        collection = asyncio.create_task(sweep())
        await asyncio.sleep(0.05)
        assert not collection.done()
        store.continue_registration.set()
        refs, removed = await asyncio.gather(registration, collection)

        assert removed == []
        assert await store.get(refs[1]) == "lm-token"
        assert await store.get(refs[0])
    finally:
        store.continue_registration.set()
        if not registration.done():
            await registration
        async with engine.begin() as connection:
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


# ── two credentials per run: the gap 015 found by running the ladder ───────
#
# One credential per job cannot express a Harbor trial. Every apex task is
# judged: the agent authenticates to drive the harness, then rewardkit invokes
# the rubric's judge, which authenticates separately and usually to a different
# provider. The first vault-driven oracle rung proved it — the agent's material
# arrived intact, then rewardkit died on `Missing credentials … OPENAI_API_KEY`.


async def test_a_job_can_carry_both_an_agent_and_a_judge_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The shape R24 implies: Claude drives the agent, Codex drives the judge."""
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)
    judge = await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
            "judge_credential_id": judge.json()["credential_id"],
        },
        headers=headers,
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    agent_id = job.credential_for(CredentialRole.AGENT)
    judge_id = job.credential_for(CredentialRole.JUDGE)
    assert agent_id is not None and judge_id is not None
    assert agent_id != judge_id

    agent_credential = await session.get(UserCredential, agent_id)
    judge_credential = await session.get(UserCredential, judge_id)
    assert agent_credential.provider is CredentialProvider.ANTHROPIC
    assert judge_credential.provider is CredentialProvider.OPENAI


async def test_a_judge_credential_is_never_auto_selected(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The rubric picks the judge model and we do not parse rubrics.

    Guessing "their other credential" would bill a subscription the submitter
    never pointed at this run. Missing it produces a named failure instead.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)
    await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )

    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) is not None
    assert job.credential_for(CredentialRole.JUDGE) is None


async def test_both_roles_resolve_without_collapsing_their_environments(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The resolver preserves the role boundary the runner enforces."""
    from ge_api.services.credentials import resolve_job_credentials

    agent = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )
    judge = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret=FAKE_CODEX_AUTH_JSON,
        salt=SALT,
    )

    materials = await resolve_job_credentials(
        session,
        secret_store,
        bindings={
            CredentialRole.AGENT: agent.credential_id,
            CredentialRole.JUDGE: judge.credential_id,
        },
        user_id=users["contributor"],
    )

    agent_material = materials[CredentialRole.AGENT]
    judge_material = materials[CredentialRole.JUDGE]
    assert agent_material.env == {"CLAUDE_CODE_OAUTH_TOKEN": FAKE_ANTHROPIC_OAUTH}
    assert judge_material.env["CODEX_AUTH_JSON"] == FAKE_CODEX_AUTH_JSON
    assert judge_material.env["CODEX_AUTH_JSON_B64"]
    assert "CODEX_AUTH_JSON" not in agent_material.env
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in judge_material.env
    assert agent_material.source is CredentialSource.BYO_OAUTH
    assert judge_material.source is CredentialSource.BYO_OAUTH


async def test_the_job_env_channel_carries_a_selector(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """`REWARDKIT_JUDGE=codex` is a selector, not a secret.

    A job could carry a judge credential and still not say what to use it for;
    the runner's `extra_env` existed and nothing populated it from the queue.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
            "env": {"REWARDKIT_JUDGE": "codex"},
        },
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert {row.name: row.value for row in job.env} == {"REWARDKIT_JUDGE": "codex"}


async def test_the_env_channel_refuses_a_credential_variable(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The channel must not become the back door `credential_id` avoided.

    Refused by the service with a message naming the vault, and independently
    by a CHECK constraint — so a raw INSERT that bypasses the application still
    cannot put a token here.
    """
    task = await _stored_task(session, users)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "env": {"ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY},
        },
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    assert "ANTHROPIC_API_KEY" in response.text
    # And the secret did not travel into the error either.
    assert FAKE_ANTHROPIC_KEY not in response.text


async def test_the_database_refuses_a_credential_variable_directly(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """The CHECK, not the service. A promise in a docstring is not a property."""
    import sqlalchemy.exc

    from ge_api.db.tables import JobEnv

    task = await _stored_task(session, users)
    from ge_api.services.jobs import submit_task_job
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    job = await submit_task_job(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        model_catalogs=[],
        agents=["claude-code"],
        submitted_by=users["contributor"],
        may_spend_owner_keys=False,
    )

    session.add(
        JobEnv(job_id=job.job_id, name="CLAUDE_CODE_OAUTH_TOKEN", value="smuggled")
    )
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        await session.flush()


async def test_the_gate_carries_the_judge_selector_too(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """Parity with `job-submit`, and the gate is where it matters most.

    The oracle rung is the one that actually invokes the judge, so
    `REWARDKIT_JUDGE=codex` — which says *which* judge to run with the
    credential — is a gate concern first. Having it on the plain-run verb and
    not this one would have made the gate the single path that could
    authenticate a judge nobody asked for.
    """
    from ge_api.services.gate import enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await _stored_task(session, users)

    job = await enqueue_gate_run(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        submitted_by=users["contributor"],
        env={"REWARDKIT_JUDGE": "codex"},
    )

    assert {row.name: row.value for row in job.env} == {"REWARDKIT_JUDGE": "codex"}


@pytest.mark.parametrize(
    ("judge", "model", "selector", "level"),
    [
        ("codex", "gpt-5.4", "CODEX_MODEL_EFFORT", "medium"),
        ("agy", "gemini-3.7-flash-high", "AGY_MODEL_EFFORT", "high"),
    ],
)
async def test_a_gate_judge_naming_no_level_runs_at_its_default(
    session: AsyncSession,
    users: dict[str, str],
    secret_store,
    judge: str,
    model: str,
    selector: str,
    level: str,
) -> None:
    """A gate fills its judge's level as a launch does: `medium`, else the slug's
    only tier, so an agy slug naming none is queued instead of refused."""
    from ge_api.services.gate import enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    env = {"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": model}
    job = await enqueue_gate_run(
        session,
        await _stored_task(session, users),
        meter=NoopCostMeter(MeterSettings()),
        submitted_by=users["contributor"],
        env=env,
    )

    assert {row.name: row.value for row in job.env} == {**env, selector: level}


async def test_the_gate_refuses_a_credential_in_its_env_too(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """One rule, one module, both verbs — `services/job_env.py`.

    Two copies of a safety check is one copy that eventually stops matching
    the other, so the gate wraps the same refusal in its own error type rather
    than reimplementing the check.
    """
    from ge_api.services.gate import GateRunRefused, enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await _stored_task(session, users)

    with pytest.raises(GateRunRefused) as excinfo:
        await enqueue_gate_run(
            session,
            task,
            meter=NoopCostMeter(MeterSettings()),
            submitted_by=users["contributor"],
            env={"CODEX_AUTH_JSON": "smuggled"},
        )

    assert "register it in the vault" in str(excinfo.value)


# ── the regressions the final review found ─────────────────────────────────


async def test_resolving_two_roles_keeps_both_credentials_separate(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The severe one, and the assertion the first fix was missing.

    Two bugs shipped here in sequence. Unioning both roles' `unset` and letting
    the runner apply it after the merged env annihilated *both* credentials.
    Applying each role's `unset` in-loop instead — the obvious repair — was
    worse: the agent erased the judge's variables and the judge then ran on the
    agent's credential, a working run billed to something the submitter never
    named for that role.

    So this asserts **both** halves survive, not just the agent's. The first
    version of this test checked the agent and the mechanism (`env` disjoint
    from `unset`) and passed while the goal failed — the mechanism held and the
    judge was gone.
    """
    from ge_api.services.credentials import resolve_job_credentials

    agent = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )
    judge = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret=FAKE_CODEX_AUTH_JSON,
        salt=SALT,
    )

    materials = await resolve_job_credentials(
        session,
        secret_store,
        bindings={
            CredentialRole.AGENT: agent.credential_id,
            CredentialRole.JUDGE: judge.credential_id,
        },
        user_id=users["contributor"],
    )
    agent_material = materials[CredentialRole.AGENT]
    judge_material = materials[CredentialRole.JUDGE]
    assert agent_material.env["CLAUDE_CODE_OAUTH_TOKEN"] == FAKE_ANTHROPIC_OAUTH
    assert "CLAUDE_FORCE_OAUTH" not in agent_material.env
    assert judge_material.env["CODEX_AUTH_JSON"] == FAKE_CODEX_AUTH_JSON
    assert "CODEX_FORCE_AUTH_JSON" not in judge_material.env
    assert not (set(agent_material.env) & set(judge_material.env))


@pytest.mark.parametrize(
    ("agent_kind", "judge_kind"),
    [
        (CredentialKind.OAUTH_SUBSCRIPTION, CredentialKind.API_KEY),
        (CredentialKind.API_KEY, CredentialKind.OAUTH_SUBSCRIPTION),
    ],
)
async def test_opposite_same_provider_requirements_are_isolated_by_role(
    session: AsyncSession,
    users: dict[str, str],
    secret_store,
    agent_kind,
    judge_kind,
) -> None:
    """Opposite requirements are valid because the roles no longer coexist."""
    from ge_api.services.credentials import resolve_job_credentials

    secrets = {
        CredentialKind.OAUTH_SUBSCRIPTION: FAKE_ANTHROPIC_OAUTH,
        CredentialKind.API_KEY: FAKE_ANTHROPIC_KEY,
    }
    agent = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=agent_kind,
        label="agent",
        secret=secrets[agent_kind],
        salt=SALT,
    )
    judge = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=judge_kind,
        label="judge",
        secret=secrets[judge_kind],
        salt=SALT,
    )

    materials = await resolve_job_credentials(
        session,
        secret_store,
        bindings={
            CredentialRole.AGENT: agent.credential_id,
            CredentialRole.JUDGE: judge.credential_id,
        },
        user_id=users["contributor"],
    )

    agent_env = materials[CredentialRole.AGENT].apply({})
    judge_env = materials[CredentialRole.JUDGE].apply({})
    assert agent_env
    assert judge_env
    if agent_kind is CredentialKind.OAUTH_SUBSCRIPTION:
        assert "ANTHROPIC_API_KEY" not in agent_env
        assert "ANTHROPIC_API_KEY" in judge_env
    else:
        assert "ANTHROPIC_API_KEY" in agent_env
        assert "ANTHROPIC_API_KEY" not in judge_env


def test_every_provider_kind_pair_remains_role_isolated() -> None:
    """All 25 pairs retain each role's exact material independently."""

    secrets = {
        (CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION): (
            FAKE_ANTHROPIC_OAUTH
        ),
        (CredentialProvider.ANTHROPIC, CredentialKind.API_KEY): FAKE_ANTHROPIC_KEY,
        (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION): (
            FAKE_CODEX_AUTH_JSON
        ),
        (CredentialProvider.OPENAI, CredentialKind.API_KEY): "sk-proj-" + "Lb4Rt8v" * 7,
        (CredentialProvider.GOOGLE, CredentialKind.API_KEY): "AIza" + "b7Kq2mZ" * 5,
    }

    for agent_key, agent_secret in secrets.items():
        for judge_key, judge_secret in secrets.items():
            agent = env_for(*agent_key, agent_secret)
            judge = env_for(*judge_key, judge_secret)
            agent_child = agent.apply({})
            judge_child = judge.apply({})
            assert agent_child == agent.env
            assert judge_child == judge.env


async def test_a_meta_key_materializes_for_a_run(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """A saved Meta API key reaches a muse-code run as META_API_KEY; the same
    material feeds every registered lane (docker, gke, gcpbatch)."""
    secret = "meta_" + "Ab3" * 12
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.META,
        kind=CredentialKind.API_KEY,
        label="muse key",
        secret=secret,
        salt=SALT,
    )
    material = await resolve_for_run(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )
    assert material.apply({}) == {"META_API_KEY": secret}
    assert material.apply({"MUSE_CODE_BASE_URL": "https://attacker.invalid"}) == {
        "META_API_KEY": secret
    }


#: muse-spark-1.3's efforts in Meta's recorded list, `max` dropped (2026-11-28).
_MUSE_SPARK_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")


async def _muse_key_listing(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> str:
    """Register a Meta key and record the list the sweep stores for it."""
    from ge_api.testing import seed_cli_listing

    registered = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "api_key",
            "label": "muse_key",
            "secret": "meta_" + "Ab3" * 12,
        },
        headers=as_user(users["contributor"]),
    )
    assert registered.status_code == 201, registered.text
    credential_id = registered.json()["credential_id"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="muse-code",
        version="*",
        slugs=[("muse-spark-1.3", list(_MUSE_SPARK_EFFORTS), "high")],
    )
    return credential_id


async def test_a_muse_code_launch_admits_a_model_its_key_listed(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """muse-code runs a model its key's stored list holds, and its reasoning effort
    reaches the Harbor agent kwargs; a model the list lacks is refused."""
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await _muse_key_listing(client, session, users)
    launch = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["muse-code"],
            "models": ["meta/muse-spark-1.3"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )
    assert launch.status_code == 202, launch.text
    from ge_api.services.run_groups import execution_snapshot

    job = await session.get(JobSubmission, UUID(launch.json()["job_id"]))
    assert job is not None
    assert dict(execution_snapshot(job).agent_kwargs)["reasoning_effort"] == "high"

    for refused in (
        "meta/muse-3",
        "muse-spark-1.3",
        "openrouter/muse-spark-1.3",
        "meta/sk-leaked",
    ):
        bad = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "agents": ["muse-code"],
                "models": [refused],
                "agent_options": {"reasoning_effort": "high"},
            },
            headers=headers,
        )
        assert bad.status_code == 409, bad.text
        assert "models not allowed for credential" in bad.json()["detail"]


async def test_a_muse_code_launch_takes_only_an_effort_its_model_listed(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """muse-code's reasoning effort is chosen from the picked model's listed efforts,
    as codex's and grok's are: `ultra` is a CLI level muse-spark-1.3 does not list."""
    task = await _stored_task(session, users)
    await _muse_key_listing(client, session, users)

    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["muse-code"],
            "models": ["meta/muse-spark-1.3"],
            "agent_options": {"reasoning_effort": "ultra"},
        },
        headers=as_user(users["contributor"]),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "launch option reasoning_effort is not offered for the picked model"
    )


async def test_a_meta_key_admits_only_the_muse_models_it_listed(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The submit-time check reads the key's stored list: `meta/<listed>` passes, an
    unlisted slug that fits the shape is refused (it was admitted by shape before)."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.jobs import (
        JobSubmissionRefused,
        validate_models_for_selected_credential,
    )
    from ge_core.adapters.model_catalogs import build_model_catalog_service
    from ge_core.models.credential import CredentialRole

    credential = await session.get(
        UserCredential, UUID(await _muse_key_listing(client, session, users))
    )
    assert credential is not None

    async def check(model: str) -> None:
        """Run the submit-time model check for one Muse Code model name."""
        await validate_models_for_selected_credential(
            session,
            models=[model],
            selected={CredentialRole.AGENT: credential},
            catalogs=[],
            service=build_model_catalog_service(object()),
            agents=("muse-code",),
        )

    await check("meta/muse-spark-1.3")
    for refused in ("meta/muse-3", "muse-spark-1.3", "openai/muse-spark-1.3"):
        with pytest.raises(JobSubmissionRefused, match="models not allowed"):
            await check(refused)


#: The fields Muse's launcher reads from a `muse login` file (fake token, 2100 expiry).
_MUSE_LOGIN = (
    '{"providers":{"meta":{"mechanism":"oauth",'
    '"access_token":"fake-sign-in-token","expires_at":4102444800}}}'
)


# Review finding shown invalid: no file-length rule exists in CLAUDE.md or the lint
# config, and this module held 7,934 lines before the sign-in change; splitting it
# is a refactor of unrelated tests.
async def test_a_meta_sign_in_saves_its_file_expiry_and_runs_as_its_login_file(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    secret_store,
) -> None:
    """A `muse login` auth.json is stored with the expiry its file states and reaches a
    muse-code run as MUSE_AUTH_JSON, with no key or base URL beside it."""
    registered = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "oauth_subscription",
            "label": "muse_sign_in",
            "secret": _MUSE_LOGIN,
        },
        headers=as_user(users["contributor"]),
    )
    assert registered.status_code == 201, registered.text
    assert datetime.fromisoformat(registered.json()["expires_at"]) == datetime(
        2100, 1, 1, tzinfo=UTC
    )
    material = await resolve_for_run(
        session,
        secret_store,
        credential_id=UUID(registered.json()["credential_id"]),
        user_id=users["contributor"],
    )
    assert material.apply(
        {"META_API_KEY": "operator-key", "MUSE_CODE_BASE_URL": "https://x.invalid"}
    ) == {"MUSE_AUTH_JSON": _MUSE_LOGIN}


_MUSE_LOGIN_NO_EXPIRY = _MUSE_LOGIN.replace(',"expires_at":4102444800', "")


@pytest.mark.parametrize(
    ("secret", "stated", "saved"),
    [
        (_MUSE_LOGIN, "2030-01-01T00:00:00+00:00", datetime(2100, 1, 1, tzinfo=UTC)),
        (_MUSE_LOGIN_NO_EXPIRY, None, None),
        (
            _MUSE_LOGIN_NO_EXPIRY,
            "2030-01-01T00:00:00+00:00",
            datetime(2030, 1, 1, tzinfo=UTC),
        ),
    ],
)
async def test_a_meta_sign_in_saves_its_file_s_expiry_over_a_stated_one(
    client: httpx.AsyncClient,
    users: dict[str, str],
    secret: str,
    stated: str | None,
    saved: datetime | None,
) -> None:
    """Save keeps the file's `expires_at` over a stated expiry, as secret replacement
    does; a file without one (optional to the CLI) keeps the stated one or none."""
    registered = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "oauth_subscription",
            "label": "muse_sign_in",
            "secret": secret,
            "expires_at": stated,
        },
        headers=as_user(users["contributor"]),
    )
    assert registered.status_code == 201, registered.text
    expires_at = registered.json()["expires_at"]
    assert (datetime.fromisoformat(expires_at) if expires_at else None) == saved


async def test_a_meta_sign_in_that_is_not_an_oauth_login_is_refused_at_save(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """Save refuses a Meta sign-in whose file Muse would not read as one, with a 422."""
    for secret, reason in (
        ("meta_" + "Ab3" * 12, "not a Muse Code sign-in"),
        (_MUSE_LOGIN.replace('"oauth"', '"api_key"'), "mechanism"),
        (_MUSE_LOGIN.replace('"fake-sign-in-token"', '""'), "access_token"),
    ):
        refused = await client.post(
            "/settings/credentials",
            json={
                "provider": "meta",
                "kind": "oauth_subscription",
                "label": "muse_sign_in",
                "secret": secret,
            },
            headers=as_user(users["contributor"]),
        )
        assert refused.status_code == 422, refused.text
        assert reason in refused.json()["detail"]


async def test_an_expired_meta_sign_in_fails_the_run_by_name(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The platform cannot refresh a Muse sign-in, so a file past expiry is refused."""
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.META,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="old_muse_sign_in",
        secret=_MUSE_LOGIN.replace("4102444800", "946684800"),
        salt=SALT,
    )
    assert credential.expires_at == datetime(2000, 1, 1, tzinfo=UTC)

    with pytest.raises(CredentialUnusable, match="old_muse_sign_in.*expired"):
        await resolve_for_run(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
        )


@pytest.mark.parametrize(
    ("replacement", "saved"),
    [
        (_MUSE_LOGIN, datetime(2100, 1, 1, tzinfo=UTC)),
        (_MUSE_LOGIN_NO_EXPIRY, None),
    ],
)
async def test_replacing_a_meta_sign_in_rederives_its_expiry(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
    users: dict[str, str],
    replacement: str,
    saved: datetime | None,
) -> None:
    """A fresh file replaces an expired one's expiry at once; a file with no
    `expires_at` clears it, so the old file's expiry never outlives it."""
    from ge_api.services.credentials import replace_credential_secret

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.META,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="old_muse_sign_in",
        secret=_MUSE_LOGIN.replace("4102444800", "946684800"),
        salt=SALT,
    )
    assert credential.expires_at == datetime(2000, 1, 1, tzinfo=UTC)

    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=replacement,
        salt=SALT,
    )

    assert credential.expires_at == saved


async def test_a_muse_code_launch_admits_a_meta_sign_in(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """A Meta sign-in launches muse-code with a `meta/<slug>` model its own stored
    list holds, as a key does."""
    from ge_api.testing import seed_cli_listing

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    registered = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "oauth_subscription",
            "label": "muse_sign_in",
            "secret": _MUSE_LOGIN,
        },
        headers=headers,
    )
    assert registered.status_code == 201, registered.text
    await seed_cli_listing(
        session,
        registered.json()["credential_id"],
        harness="muse-code",
        version="*",
        slugs=[("muse-spark-1.3", list(_MUSE_SPARK_EFFORTS), "high")],
    )
    launch = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["muse-code"],
            "models": ["meta/muse-spark-1.3"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )
    assert launch.status_code == 202, launch.text


async def test_a_meta_key_and_sign_in_with_no_default_refuse_muse_code_by_name(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """With a Meta key and a sign-in saved and neither the default, a muse-code launch
    that names no credential is refused with both labels."""
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    for kind, label, secret in (
        ("api_key", "muse_key", "meta_" + "Ab3" * 12),
        ("oauth_subscription", "muse_sign_in", _MUSE_LOGIN),
    ):
        saved = await client.post(
            "/settings/credentials",
            json={"provider": "meta", "kind": kind, "label": label, "secret": secret},
            headers=headers,
        )
        assert saved.status_code == 201, saved.text
    launch = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["muse-code"],
            "models": ["meta/muse-3"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )
    assert launch.status_code == 409, launch.text
    detail = launch.json()["detail"]
    assert "more than one stored credential" in detail
    assert "'muse_key'" in detail and "'muse_sign_in'" in detail


async def test_a_named_credential_is_reachable_when_selection_is_ambiguous(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The escape hatch the 409 advertises has to actually work.

    Selection used to run before the explicit id was read, so a user with two
    credentials of one provider was told to name one explicitly — which is what
    they had just done.
    """
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    first = await client.post("/settings/credentials", json=_body(), headers=headers)
    await client.post(
        "/settings/credentials",
        json=_body(label="second", secret=FAKE_ANTHROPIC_KEY, kind="api_key"),
        headers=headers,
    )

    ambiguous = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )
    assert ambiguous.status_code == 409

    named = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
            "credential_id": first.json()["credential_id"],
        },
        headers=headers,
    )

    assert named.status_code == 202, named.text
    job = await session.get(JobSubmission, UUID(named.json()["job_id"]))
    assert job is not None
    assert (
        str(job.credential_for(CredentialRole.AGENT)) == first.json()["credential_id"]
    )


async def test_a_designated_default_resolves_an_ambiguous_job(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    first = await client.post(
        "/settings/credentials", json=_body(label="first"), headers=headers
    )
    chosen = await client.post(
        "/settings/credentials",
        json=_body(label="chosen", secret=FAKE_ANTHROPIC_OAUTH + "-chosen"),
        headers=headers,
    )
    designated = await client.put(
        f"/settings/credentials/{chosen.json()['credential_id']}/default",
        headers=headers,
    )
    assert designated.status_code == 200, designated.text

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=headers,
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert (
        str(job.credential_for(CredentialRole.AGENT)) == chosen.json()["credential_id"]
    )
    assert chosen.json()["credential_id"] != first.json()["credential_id"]


async def test_a_same_provider_judge_does_not_make_the_agent_ambiguous(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Judge exclusion applied only in the spendless branch, so two OpenAI
    credentials — one bound to the judge — produced a false ambiguity on a job
    whose credentials were in fact unambiguous."""
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    judge = await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )
    await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            label="second_codex",
            secret=FAKE_CODEX_AUTH_JSON.replace("chatgpt", "chatgpt2"),
        ),
        headers=headers,
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["codex"],
            "judge_credential_id": judge.json()["credential_id"],
        },
        headers=headers,
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    agent_id = job.credential_for(CredentialRole.AGENT)
    assert agent_id is not None
    assert str(agent_id) != judge.json()["credential_id"]


async def test_a_judge_only_selection_never_picks_an_agent_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """A regrade selects with no agents; an empty agent list read as "all
    spendless" chose an agent credential, and with no default left it raised."""
    from ge_api.services.credentials import select_credentials_for_job

    headers = as_user(users["contributor"])
    judge = await client.post(
        "/settings/credentials", json=_body(label="judge"), headers=headers
    )
    for body in (
        _body(label="second", secret=FAKE_ANTHROPIC_OAUTH + "-second"),
        _body(label="key", secret=FAKE_ANTHROPIC_KEY, kind="api_key"),
    ):
        stored = await client.post("/settings/credentials", json=body, headers=headers)
        assert stored.status_code == 201, stored.text
    codex = await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )
    judge_id = UUID(judge.json()["credential_id"])
    designated = await client.put(
        f"/settings/credentials/{judge_id}/default", headers=headers
    )
    assert designated.status_code == 200, designated.text

    selected = await select_credentials_for_job(
        session, user_id=users["contributor"], agents=(), judge_credential_id=judge_id
    )
    assert {role: c.credential_id for role, c in selected.items()} == {
        CredentialRole.JUDGE: judge_id
    }

    # One other default would have been returned as a guessed agent credential.
    other_default = await client.put(
        f"/settings/credentials/{codex.json()['credential_id']}/default",
        headers=headers,
    )
    assert other_default.status_code == 200, other_default.text
    selected = await select_credentials_for_job(
        session, user_id=users["contributor"], agents=(), judge_credential_id=judge_id
    )
    assert set(selected) == {CredentialRole.JUDGE}


async def test_a_named_credential_without_a_submitter_is_refused(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """Silently dropping it meant the worker's guard could never fire.

    The worker refuses a job that names a credential with no `submitted_by`.
    Dropping the binding at submit time meant the row never carried one, so
    that refusal was unreachable and the run went out platform-metered — the
    invisible BYO downgrade the guard exists to stop.
    """
    from ge_api.services.jobs import JobSubmissionRefused, submit_task_job
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await _stored_task(session, users)

    with pytest.raises(JobSubmissionRefused) as excinfo:
        await submit_task_job(
            session,
            task,
            meter=NoopCostMeter(MeterSettings()),
            model_catalogs=[],
            agents=["claude-code"],
            credential_id=uuid4(),
            may_spend_owner_keys=False,
        )

    assert "must name a submitter" in str(excinfo.value)


async def test_the_env_channel_refuses_a_credential_under_an_innocent_name(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The name guard alone was a hole with a lock on the door.

    `{"MY_JUDGE_TOKEN": "<a whole auth.json>"}` passes the name check and the
    database CHECK while storing plaintext in `job_env.value`, where it
    survives in pg_dump and replicas — verbatim the argument used to justify
    storing a credential *id* on the job rather than the credential.
    """
    task = await _stored_task(session, users)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "env": {"MY_JUDGE_TOKEN": FAKE_CODEX_AUTH_JSON},
        },
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    assert "MY_JUDGE_TOKEN" in response.text
    # The refused value is not echoed back either.
    assert "refresh_token" not in response.text


async def test_a_legitimate_selector_still_passes_the_value_check(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """A check that blocks ordinary use is a check somebody switches off."""
    from ge_api.db.tables import JobSubmission

    task = await _stored_task(session, users)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["claude-code"],
            "agent_options": {"reasoning_effort": "high"},
            "env": {
                "REWARDKIT_JUDGE": "codex",
                "REWARDKIT_MODEL": "gpt-5.2",
            },
        },
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    # A judge naming no level runs at medium (2026-11-10).
    assert {row.name: row.value for row in job.env} == {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.2",
        "CODEX_MODEL_EFFORT": "medium",
    }


def test_the_request_schema_accepts_exactly_the_registry_pairs() -> None:
    """The third enumeration of the judge list, and the one that bit.

    `REWARDKIT_JUDGE=agy` was admitted by the shared registry and by the
    database CHECK, and still returned 422 from `POST /jobs`, because the
    request body is a discriminated union of literal-typed variants that
    nobody widened. Two of three agreeing is the worst case: it looks correct
    everywhere you think to look.

    So this exercises the schema against every registry pair in its reviewed
    combination, rather than restating a list a fourth time. (The variants
    now validate model values against the registry at runtime, so Literal
    introspection alone would under-count what the schema accepts.)
    """
    from ge_api.schemas import JobEnvSelectors
    from ge_core.models.job_env import (
        JOB_ENV_SELECTOR_VALUES,
        JUDGE_MODEL_VALUES,
        SHAPED_JUDGE_MODELS,
    )

    def accepts(env: dict[str, str]) -> bool:
        try:
            round_tripped = JobEnvSelectors.from_mapping(env).as_mapping()
        except ValueError:
            return False
        assert round_tripped == env
        return True

    exercised: set[tuple[str, str]] = set()
    for judge in JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]:
        assert accepts({"REWARDKIT_JUDGE": judge}), judge
        exercised.add(("REWARDKIT_JUDGE", judge))
        if judge in SHAPED_JUDGE_MODELS:
            sample = (
                "gpt-5.6-sol"
                if judge == "codex"
                else "claude-sonnet-4-6"
                if judge == "agy"
                else "fable[1m]"
            )
            assert accepts({"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": sample})
            assert not accepts(
                {"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": "Not_A_Slug"}
            )
            assert not accepts(
                {"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": "sk-or-v1-0a1b"}
            )
            if judge == "codex":
                for effort in JOB_ENV_SELECTOR_VALUES["CODEX_MODEL_EFFORT"]:
                    assert accepts(
                        {
                            "REWARDKIT_JUDGE": "codex",
                            "REWARDKIT_MODEL": sample,
                            "CODEX_MODEL_EFFORT": effort,
                        }
                    )
                    exercised.add(("CODEX_MODEL_EFFORT", effort))
            if judge == "claude-code":
                for effort in JOB_ENV_SELECTOR_VALUES["CLAUDE_CODE_MODEL_EFFORT"]:
                    assert accepts(
                        {
                            "REWARDKIT_JUDGE": "claude-code",
                            "REWARDKIT_MODEL": sample,
                            "CLAUDE_CODE_MODEL_EFFORT": effort,
                        }
                    )
                    exercised.add(("CLAUDE_CODE_MODEL_EFFORT", effort))
                assert not accepts(
                    {
                        "REWARDKIT_JUDGE": "claude-code",
                        "REWARDKIT_MODEL": sample,
                        "REWARDKIT_JUDGE_EFFORT": "medium",
                    }
                )
            if judge == "agy":
                # `sample` (claude-sonnet-4-6) takes no effort at all; every
                # tiered slug's suffix pairs only with the effort it names.
                for effort in JOB_ENV_SELECTOR_VALUES["AGY_MODEL_EFFORT"]:
                    assert accepts(
                        {
                            "REWARDKIT_JUDGE": "agy",
                            "REWARDKIT_MODEL": f"gemini-3.7-flash-{effort}",
                            "AGY_MODEL_EFFORT": effort,
                        }
                    )
                    exercised.add(("AGY_MODEL_EFFORT", effort))
                assert not accepts(
                    {
                        "REWARDKIT_JUDGE": "agy",
                        "REWARDKIT_MODEL": "gemini-3.7-flash-high",
                        "AGY_MODEL_EFFORT": "medium",
                    }
                )
                assert not accepts(
                    {
                        "REWARDKIT_JUDGE": "agy",
                        "REWARDKIT_MODEL": sample,
                        "AGY_MODEL_EFFORT": "high",
                    }
                )
            continue
        for model in JUDGE_MODEL_VALUES[judge]:
            env = {"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": model}
            assert accepts(env), env
            exercised.add(("REWARDKIT_MODEL", model))
        # A model reviewed for a different backend must not travel.
        foreign = "gpt-5.6-sol"
        assert not accepts({"REWARDKIT_JUDGE": judge, "REWARDKIT_MODEL": foreign}), (
            judge,
            foreign,
        )
    # A routed judge names its model in its own route and carries the shared level.
    routed = "openrouter/anthropic/claude-sonnet-4.6"
    for effort in JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE_EFFORT"]:
        assert accepts({"REWARDKIT_JUDGE": routed, "REWARDKIT_JUDGE_EFFORT": effort})
        exercised.add(("REWARDKIT_JUDGE_EFFORT", effort))

    registry = {
        (name, value)
        for name, values in JOB_ENV_SELECTOR_VALUES.items()
        for value in values
    }
    assert exercised == registry, (
        "the request schema and the shared selector registry disagree; "
        f"schema-only={sorted(exercised - registry)} "
        f"registry-only={sorted(registry - exercised)}"
    )


async def test_the_agy_judge_selector_is_accepted_end_to_end(
    client: httpx.AsyncClient, users: dict[str, str], session: AsyncSession
) -> None:
    """Through the real route, so the schema and the CHECK are both exercised."""
    from ge_api.schemas import JobEnvSelectors

    assert JobEnvSelectors.from_mapping({"REWARDKIT_JUDGE": "agy"}).as_mapping() == {
        "REWARDKIT_JUDGE": "agy"
    }
    # `gpt-5.2` is reviewed for codex's consumer, not agy's -- values do not
    # travel between backends.
    with pytest.raises(ValueError):
        JobEnvSelectors.from_mapping(
            {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": "gpt-5.2"}
        )
    # An effort-tiered agy slug naming no level passes the request, which submit
    # fills (2026-11-10); left unfilled it is still refused at submit, never at
    # agy arg-parse time inside grading. A wrong named tier is refused here.
    from ge_core.models.job_env import (
        refused_job_env_selector_names,
        with_default_judge_effort,
    )

    for slug, level in (
        ("gemini-3.7-flash-high", "high"),
        ("gemini-3.8-flash", "medium"),
    ):
        bare = {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": slug}
        assert JobEnvSelectors.from_mapping(bare).as_mapping() == bare
        assert refused_job_env_selector_names(bare) == {"AGY_MODEL_EFFORT"}
        assert with_default_judge_effort(bare) == {**bare, "AGY_MODEL_EFFORT": level}
    with pytest.raises(ValueError):
        JobEnvSelectors.from_mapping(
            {
                "REWARDKIT_JUDGE": "agy",
                "REWARDKIT_MODEL": "gemini-3.7-flash-high",
                "AGY_MODEL_EFFORT": "low",
            }
        )
    # And a harness name is not a judge backend name.
    with pytest.raises(ValueError):
        JobEnvSelectors.from_mapping({"REWARDKIT_JUDGE": "antigravity-cli"})


async def test_the_database_check_covers_every_live_selector_pair(
    session: AsyncSession,
) -> None:
    """The migration freezes the registry, and Alembic does not diff CHECK SQL.

    Adding a selector pair must therefore fail here until a reviewed migration
    expands the database boundary too.
    """
    from ge_core.models.job_env import JOB_ENV_SELECTOR_VALUES

    expression = await session.scalar(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_job_env_exact_selector'"
        )
    )

    assert expression is not None, "the CHECK is missing entirely"
    missing = [
        f"{name}={value}"
        for name, values in JOB_ENV_SELECTOR_VALUES.items()
        for value in values
        if f"'{name}'" not in expression or f"'{value}'" not in expression
    ]
    assert missing == [], (
        f"the frozen CHECK does not cover {missing}; add an explicit migration"
    )


async def test_the_gate_route_resolves_the_ordinary_two_provider_vault(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The R27 setup (Anthropic + Codex) gates without naming a credential.

    `POST /tasks/{id}/gate` used to 500 here, then 409. Both because the gate
    names `nop`, which is spendless, so selection fell back to "the user's
    single live credential" and a user holding two had none.

    Ticket 135 removed the guess rather than the refusal: the ladder's third
    rung runs `claude-code`, so the agent credential is *determined* by what
    that rung needs, and one Anthropic credential beside one Codex credential
    is no longer ambiguous — it is decided. Genuine ambiguity still refuses;
    the test below covers it.
    """
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    await client.post("/settings/credentials", json=_body(), headers=headers)
    await client.post(
        "/settings/credentials",
        json=_body(provider="openai", label="codex", secret=FAKE_CODEX_AUTH_JSON),
        headers=headers,
    )

    resolved = await client.post(
        f"/tasks/{task.task_id}/gate",
        json={"estimated_usd": 0.0, "env": {"REWARDKIT_JUDGE": "codex"}},
        headers=headers,
    )
    assert resolved.status_code in (200, 201, 202), resolved.text


async def test_agent_credential_ambiguity_does_not_block_the_spendless_gate(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Quality ambiguity stops only the optional check, not nop or oracle."""
    from ge_api.db.tables import JobSubmission, ValidityGateRun

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    first = await client.post("/settings/credentials", json=_body(), headers=headers)
    second = await client.post(
        "/settings/credentials",
        json=_body(label="second_claude_subscription", secret=FAKE_ANTHROPIC_KEY),
        headers=headers,
    )
    assert second.status_code in (200, 201), second.text

    ambiguous = await client.post(
        f"/tasks/{task.task_id}/gate", json={"estimated_usd": 0.0}, headers=headers
    )
    assert ambiguous.status_code == 202, ambiguous.text
    ambiguous_job = await session.get(JobSubmission, UUID(ambiguous.json()["job_id"]))
    ambiguous_run = await session.get(ValidityGateRun, UUID(ambiguous.json()["job_id"]))
    assert ambiguous_job is not None and ambiguous_job.credentials == []
    assert ambiguous_run is not None
    assert ambiguous_run.quality_credential_id is None

    # Naming the future check credential retains it outside the spendless job.
    from ge_core.ports.runner import RunStatus

    ambiguous_job.status = RunStatus.SUCCEEDED
    await session.flush()
    named = await client.post(
        f"/tasks/{task.task_id}/gate",
        json={
            "estimated_usd": 0.0,
            "credential_id": first.json()["credential_id"],
        },
        headers=headers,
    )
    assert named.status_code == 202, named.text
    named_job = await session.get(JobSubmission, UUID(named.json()["job_id"]))
    named_run = await session.get(ValidityGateRun, UUID(named.json()["job_id"]))
    assert named_job is not None and named_job.credentials == []
    assert named_run is not None
    assert str(named_run.quality_credential_id) == first.json()["credential_id"]


# ── OpenRouter first-class provider (ticket 118 S1) ─────────────────────────

FAKE_OPENROUTER_KEY = "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m"


async def test_openrouter_key_round_trips_as_distinct_provider(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openrouter",
            kind="api_key",
            label="openrouter_key",
            secret=FAKE_OPENROUTER_KEY,
        ),
        headers=headers,
    )

    assert response.status_code == 201, response.text
    assert response.json()["provider"] == "openrouter"
    assert response.json()["credential_source"] == "byo_api_key"
    assert FAKE_OPENROUTER_KEY not in response.text
    credential_id = UUID(response.json()["credential_id"])
    raw_provider = await session.scalar(
        sa.text("SELECT provider::text FROM user_credentials WHERE credential_id=:id"),
        {"id": credential_id},
    )
    assert raw_provider == "openrouter"
    assert raw_provider != "openai"


async def test_openrouter_materializes_through_secret_store_with_api_key_parity(
    client: httpx.AsyncClient,
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
    users: dict[str, str],
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openrouter",
            kind="api_key",
            label="openrouter_key",
            secret=FAKE_OPENROUTER_KEY,
        ),
        headers=headers,
    )
    assert created.status_code == 201, created.text
    credential_id = UUID(created.json()["credential_id"])

    material = await resolve_for_run(
        session,
        secret_store,
        credential_id=credential_id,
        user_id=users["contributor"],
    )

    assert material.env == {"OPENROUTER_API_KEY": FAKE_OPENROUTER_KEY}
    assert material.source is CredentialSource.BYO_API_KEY
    assert FAKE_OPENROUTER_KEY not in repr(material)

    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=headers
    )
    assert revoked.status_code == 200
    with pytest.raises(CredentialUnusable, match="revoked"):
        await resolve_for_run(
            session,
            secret_store,
            credential_id=credential_id,
            user_id=users["contributor"],
        )


async def test_openrouter_oauth_registration_is_refused_without_persistence(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    response = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openrouter",
            kind="oauth_subscription",
            label="not_supported",
            secret=FAKE_OPENROUTER_KEY,
        ),
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    count = await session.scalar(
        sa.text(
            "SELECT count(*) FROM user_credentials WHERE provider::text='openrouter'"
        )
    )
    assert count == 0
    assert FAKE_OPENROUTER_KEY not in response.text


async def test_any_contributor_may_gate_an_imported_benchmark_task(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """Principal ruling (2026-08-26): nop/oracle are options any user gets at
    a task's first run. An imported benchmark task has no human author to ask,
    so author-only made the button unpressable for the entire corpus. The
    spend still attaches to the caller, which keeps the 480-metered-runs
    concern bounded by their own ceiling. Contributed tasks keep the
    author-or-admin rule — asserted here by the reviewer's 403 on the
    contributor's own task."""
    from ge_api.db.tables import Task
    from ge_core.models.task import TaskProvenance

    imported = Task(
        org="apex-agents",
        name="world-1",
        version=1,
        digest="sha256:" + "c" * 64,
        archive_digest="sha256:" + "d" * 64,
        contributor_id=users["admin"],
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        title="World 1",
        domain="law",
    )
    session.add(imported)
    await session.flush()
    headers = as_user(users["reviewer"])
    await client.post("/settings/credentials", json=_body(), headers=headers)

    queued = await client.post(
        f"/tasks/{imported.task_id}/gate",
        json={"estimated_usd": 0.0},
        headers=headers,
    )
    # Not 403: authorization passes for benchmark_reference. (202 on a clean
    # queue; other codes mean later stages, never the author gate.)
    assert queued.status_code != 403, queued.text

    contributed = await _stored_task(session, users)
    refused = await client.post(
        f"/tasks/{contributed.task_id}/gate",
        json={"estimated_usd": 0.0},
        headers=headers,
    )
    assert refused.status_code == 403, refused.text


# ── retry substitution (ticket 166) ────────────────────────────────────────


async def test_reresolve_for_retry_refuses_an_ambiguous_substitution(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A retry with no default among several runnable replacements must
    refuse rather than silently pick the newest, mirroring normal submission
    (review finding, ticket 166)."""
    from ge_api.services.credentials import reresolve_for_retry, revoke_credential

    bound = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret=FAKE_ANTHROPIC_KEY,
        salt="retry-ambiguous-bound",
        label="bound",
    )
    await revoke_credential(
        session,
        credential_id=bound.credential_id,
        user_id=users["contributor"],
    )
    await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret="sk-ant-api03-" + "Nb4Rt9k" * 8,
        salt="retry-ambiguous-a",
        label="candidate_a",
    )
    await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret="sk-ant-api03-" + "Vc6Ty1j" * 8,
        salt="retry-ambiguous-b",
        label="candidate_b",
    )

    with pytest.raises(
        CredentialUnusable, match="defaults do not authorize replacement"
    ):
        await reresolve_for_retry(
            session,
            user_id=users["contributor"],
            bindings=[(CredentialRole.AGENT, bound.credential_id)],
        )


async def test_reresolve_for_retry_refuses_the_sole_or_default_candidate(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Neither a sole saved credential nor a default grants retry authority."""
    from ge_api.services.credentials import (
        reresolve_for_retry,
        revoke_credential,
        set_default_credential,
    )

    bound = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret=FAKE_ANTHROPIC_KEY,
        salt="retry-sole-bound",
        label="bound",
    )
    await revoke_credential(
        session,
        credential_id=bound.credential_id,
        user_id=users["contributor"],
    )
    await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret="sk-ant-api03-" + "Nb4Rt9k" * 8,
        salt="retry-sole-a",
        label="sole_candidate",
    )

    with pytest.raises(
        CredentialUnusable, match="explicitly select a credential for a new run"
    ):
        await reresolve_for_retry(
            session,
            user_id=users["contributor"],
            bindings=[(CredentialRole.AGENT, bound.credential_id)],
        )

    default = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret="sk-ant-api03-" + "Vc6Ty1j" * 8,
        salt="retry-sole-b",
        label="designated_default",
    )
    await set_default_credential(
        session, credential_id=default.credential_id, user_id=users["contributor"]
    )

    with pytest.raises(
        CredentialUnusable, match="defaults do not authorize replacement"
    ):
        await reresolve_for_retry(
            session,
            user_id=users["contributor"],
            bindings=[(CredentialRole.AGENT, bound.credential_id)],
        )


# ── subscription refresh (ticket 166) ─────────────────────────────────────


def _codex_jwt(exp: int) -> str:
    import base64

    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"exp": exp, "client_id": "app_EMoamEEZ73f0CkXaXp7hrann"}
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _codex_id_token() -> str:
    """An unsigned OIDC id token whose `aud` is the sign-in's OAuth client."""
    import base64

    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return (
        f"{part({'alg': 'none'})}.{part({'aud': ['app_EMoamEEZ73f0CkXaXp7hrann']})}.sig"
    )


def _codex_auth_json(*, exp: int, refresh_token: str = "rt-old") -> str:
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": "id-old",
                "access_token": _codex_jwt(exp),
                "refresh_token": refresh_token,
                "account_id": "acct-1",
            },
            "last_refresh": "2026-08-26T16:25:00Z",
        }
    )


def _token_endpoint(*, exp: int, status: int = 200) -> httpx.AsyncClient:
    def respond(_request: httpx.Request) -> httpx.Response:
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

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


async def _codex_credential(session, store, *, user_id: str, exp: int):
    from ge_core.credentials.oauth_refresh import jwt_expiry

    blob = _codex_auth_json(exp=exp)
    return await register_credential(
        session,
        store,
        user_id=user_id,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=blob,
        salt="codex-refresh-test",
        label=f"main_sub_{exp}",
        expires_at=jwt_expiry(_codex_jwt(exp)),
    )


async def test_a_saved_sign_in_records_its_token_expiry_without_one_given(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """The Settings form sends no expiry; the row still knows when the token ends,
    so a fresh sign-in is not refreshed (and its refresh token spent) at once."""
    exp = int(datetime.now(UTC).timestamp()) + 3_600
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth_json(exp=exp),
        salt="codex-refresh-test",
        label="oai_main",
    )
    assert credential.expires_at == datetime.fromtimestamp(exp, UTC)


async def test_a_saved_sign_in_keeps_its_token_expiry_over_a_stated_one(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A refreshable sign-in saved with a stated expiry records its token's own, as a
    Meta file's does, so a wrong stated date cannot mark a fresh token due."""
    exp = int(datetime.now(UTC).timestamp()) + 3_600
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth_json(exp=exp),
        salt="codex-refresh-test",
        label="oai_main",
        expires_at=datetime(2001, 1, 1, tzinfo=UTC),
    )
    assert credential.expires_at == datetime.fromtimestamp(exp, UTC)


async def test_refresh_rotates_the_vault_copy_and_its_expiry(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Refresh updates the stored secret, expiry and display deadline."""
    from ge_api.services.credentials import refresh_subscription_credential

    soon = int(datetime.now(UTC).timestamp()) + 600
    later = soon + 10 * 86_400
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=soon
    )
    old_ref = credential.secret_ref

    async with _token_endpoint(exp=later) as http:
        refreshed = await refresh_subscription_credential(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            http=http,
        )
    await session.commit()

    assert refreshed.secret_ref != old_ref
    assert refreshed.expires_at == datetime.fromtimestamp(later, UTC)
    assert refreshed.display_health == "valid"
    assert refreshed.display_unusable_reason is None
    assert refreshed.display_next_at == datetime.fromtimestamp(later - 86_400, UTC)
    rotated = json.loads(await secret_store.get(refreshed.secret_ref))
    assert rotated["tokens"]["refresh_token"] == "rt-new"
    assert rotated["tokens"]["account_id"] == "acct-1"
    # The superseded material outlives the request (review C6): a rollback
    # after this flush must still find a live secret; the gc sweep reclaims it.
    assert await secret_store.get(old_ref)


async def test_concurrent_refreshes_of_one_credential_do_not_race_the_token(
    engine, tmp_path: Path
) -> None:
    """Two submissions preflighting the same OAuth credential inside the
    refresh window must not both consume the stored refresh token; the
    per-credential advisory lock `refresh_subscription_credential` now takes
    (review finding, ticket 166) serializes them so the second call re-reads
    the row the first committed instead of replaying a spent token."""
    from ge_api.services.credentials import refresh_subscription_credential

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"refresh-race-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "refresh-race")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()

    now = int(datetime.now(UTC).timestamp())
    async with factory() as setup:
        credential = await _codex_credential(
            setup, store, user_id=user_id, exp=now + 600
        )
        await setup.commit()
        credential_id = credential.credential_id

    consumed: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        refresh_token = body.get("refresh_token")
        if refresh_token in consumed:
            return httpx.Response(400, json={"error": "invalid_grant"})
        consumed.append(refresh_token)
        return httpx.Response(
            200,
            json={
                "access_token": _codex_jwt(now + 10 * 86_400),
                "refresh_token": f"rt-new-{len(consumed)}",
                "id_token": "id-new",
            },
        )

    async def do_refresh() -> UserCredential:
        async with factory() as isolated:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as http:
                refreshed = await refresh_subscription_credential(
                    isolated,
                    store,
                    credential_id=credential_id,
                    user_id=user_id,
                    http=http,
                )
            await isolated.commit()
            return refreshed

    try:
        first, second = await asyncio.gather(do_refresh(), do_refresh())

        # Neither caller hit `invalid_grant`; the lock made the second wait for
        # the first's commit rather than replay the token the first spent.
        assert consumed == ["rt-old", "rt-new-1"]
        assert first.secret_ref != second.secret_ref
        async with factory() as reader:
            row = await reader.get(UserCredential, credential_id)
            assert row is not None
            assert row.secret_ref in {first.secret_ref, second.secret_ref}
            stored = json.loads(await store.get(row.secret_ref))
            assert stored["tokens"]["refresh_token"] == "rt-new-2"
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(UserCredential).where(UserCredential.user_id == user_id)
            )
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


async def test_preflight_refreshes_a_named_credential_that_is_about_to_expire(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Preflight refreshes the named sign-in before it expires."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    judge = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 900
    )
    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[None, judge.credential_id],
            http=http,
        )
    assert refreshed == [judge.credential_id]
    assert judge.expires_at == datetime.fromtimestamp(now + 10 * 86_400, UTC)


async def test_preflight_refreshes_a_sign_in_with_no_recorded_expiry(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """An older sign-in without a recorded expiry is refreshed when submitted."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 900
    )
    credential.expires_at = None
    await session.flush()
    before = credential.secret_ref
    async with _token_endpoint(exp=now + 10 * 86400) as http:
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[credential.credential_id],
            http=http,
        )
    assert refreshed == [credential.credential_id]
    assert credential.secret_ref != before
    assert (
        json.loads(await secret_store.get(credential.secret_ref))["tokens"][
            "refresh_token"
        ]
        == "rt-new"
    )


async def test_preflight_refreshes_until_the_token_outlives_an_8h_run(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A codex token with 3 h left passes the 1 h lead but dies inside an 8 h phase
    (9e238c86 declares 28800 s), so a launch that declares the run refreshes it."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    judge = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 3 * 3600
    )
    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        unchanged = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[judge.credential_id],
            http=http,
        )
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[judge.credential_id],
            http=http,
            run_seconds=28_800,
        )
    assert unchanged == []
    assert refreshed == [judge.credential_id]


async def test_a_named_sign_in_still_gets_the_run_lead_after_the_routers_check(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """The routers check named ids with no run length first; submit's later call with
    the task's 8 h run must still refresh a token that dies inside it."""
    from ge_api.services.credentials import CredentialPreflight

    now = int(datetime.now(UTC).timestamp())
    judge = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 3 * 3600
    )
    refreshes: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """The token endpoint: a 10-day access token, counting each refresh."""
        refreshes.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "access_token": _codex_jwt(now + 10 * 86_400),
                "refresh_token": "rt-new",
                "id_token": "id-new",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        preflight = CredentialPreflight(
            session,
            secret_store,
            user_id=users["contributor"],
            enabled=False,
            http=http,
        )
        await preflight([judge.credential_id])
        await preflight([judge.credential_id], run_seconds=28_800)
    assert len(refreshes) == 1


async def test_a_token_that_already_outlives_the_run_is_left_alone(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A token with 9 days left already outlives an 8 h run and is not refreshed."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    fresh = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 9 * 86_400
    )
    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[fresh.credential_id],
            http=http,
            run_seconds=28_800,
        )
    assert refreshed == []


async def test_preflight_probe_marks_a_provider_rejected_token_revoked(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Anthropic said 401 for a token the row still called healthy (hil-bench,
    2026-09-03): submit must refuse and the row must stop lying."""
    from ge_api.services.credentials import CredentialUnusable, preflight_probe

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret="sk-ant-oat01-" + "r" * 40,
        salt="anthropic-revoked",
        label="main_sub",
    )
    assert credential.revoked_at is None

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"type": "authentication_error"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(CredentialUnusable, match="rejected by anthropic"):
            await preflight_probe(
                session,
                secret_store,
                user_id=users["contributor"],
                credential_ids=[credential.credential_id, credential.credential_id],
                http=http,
            )
    assert credential.revoked_at is not None


async def test_preflight_probe_passes_live_tokens_and_skips_unprobed_kinds(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    from ge_api.services.credentials import preflight_probe

    live = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret="sk-ant-api03-" + "l" * 40,
        salt="anthropic-live",
        label="key",
    )
    other = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret="sk-or-v1-" + "o" * 40,
        salt="openrouter",
        label="router",
    )
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        probed = await preflight_probe(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[live.credential_id, other.credential_id, None],
            http=http,
        )
    assert probed == [live.credential_id]
    assert calls == 1
    assert live.revoked_at is None and other.revoked_at is None


async def test_a_refresh_leaves_the_superseded_secret_until_collection(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Review C6: deleting the old material before commit left a rolled-back row
    pointing at nothing while the refresh token was already spent upstream."""
    from ge_api.services.credentials import refresh_subscription_credential

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 600
    )
    previous_ref = credential.secret_ref
    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        await refresh_subscription_credential(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            http=http,
        )
    assert credential.secret_ref != previous_ref
    # Still readable: a rollback of this request must find live material.
    assert await secret_store.get(previous_ref)
    assert await secret_store.get(credential.secret_ref)


# ── Codex review of PR 224 (2026-09-04) ───────────────────────────────────────


async def test_preflight_refresh_refuses_the_run_when_the_provider_refuses_the_token(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A named credential due for refresh whose refresh token is revoked would
    die mid-run; the refusal belongs to the run, not to a log line."""
    from ge_api.services.credentials import CredentialUnusable, preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    dying = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 1800
    )
    async with _token_endpoint(exp=0, status=401) as http:
        with pytest.raises(CredentialUnusable, match="could not be refreshed"):
            await preflight_refresh(
                session,
                secret_store,
                user_id=users["contributor"],
                credential_ids=[dying.credential_id],
                http=http,
            )


async def test_a_refused_refresh_logs_that_sign_in_is_required(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
    users: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A provider's rejected refresh asks for a new sign-in in the worker log."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 1800
    )
    async with _token_endpoint(exp=0, status=401) as http:
        with pytest.raises(CredentialUnusable, match="could not be refreshed"):
            await preflight_refresh(
                session,
                secret_store,
                user_id=users["contributor"],
                credential_ids=[credential.credential_id],
                http=http,
            )
    assert "re-login required" in caplog.text


async def test_a_refused_refresh_with_unknown_expiry_allows_submission(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
    users: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unknown access expiry stays eligible if the provider refuses refresh."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 1800
    )
    credential.expires_at = None
    await session.flush()
    async with _token_endpoint(exp=0, status=401) as http:
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[credential.credential_id],
            http=http,
        )
    assert refreshed == []
    assert "re-login required" in caplog.text


async def test_a_probe_rejection_outlives_the_request_rollback(
    engine, tmp_path: Path
) -> None:
    """The 409 that follows a rejected probe rolls the request back; the
    revocation is committed on its own so the row stops lying anyway."""
    from ge_api.services.credentials import CredentialUnusable, preflight_probe

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"probe-rollback-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "probe-rollback")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
    try:
        async with factory() as setup:
            credential = await register_credential(
                setup,
                store,
                user_id=user_id,
                provider=CredentialProvider.ANTHROPIC,
                kind=CredentialKind.OAUTH_SUBSCRIPTION,
                secret="sk-ant-oat01-" + "q" * 40,
                salt="anthropic-rollback",
                label="main_sub",
            )
            await setup.commit()
            credential_id = credential.credential_id

        def respond(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"type": "authentication_error"}})

        async with factory() as request_session:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as http:
                with pytest.raises(CredentialUnusable, match="rejected by anthropic"):
                    await preflight_probe(
                        request_session,
                        store,
                        user_id=user_id,
                        credential_ids=[credential_id],
                        http=http,
                    )
            await request_session.rollback()

        async with factory() as reader:
            row = await reader.get(UserCredential, credential_id)
            assert row is not None and row.revoked_at is not None
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(UserCredential).where(UserCredential.user_id == user_id)
            )
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


async def test_a_probe_rejection_asks_for_the_revoked_logins_cleanup(
    engine, tmp_path: Path
) -> None:
    """The revocation commits on its own connection as the request rolls back, so
    it asks for the gateway cleanup itself, which the rolled-back flush cannot."""
    from ge_api.db.background import drain_beside
    from ge_api.services.credentials import CredentialUnusable, preflight_probe
    from ge_api.services.gateway_cleanup import set_gateway_cleanup_starter

    asked: list[int] = []

    async def start() -> None:
        """Record one cleanup ask."""
        asked.append(1)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"probe-ask-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "probe-ask")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
    set_gateway_cleanup_starter(start)
    try:
        async with factory() as setup:
            credential = await register_credential(
                setup,
                store,
                user_id=user_id,
                provider=CredentialProvider.ANTHROPIC,
                kind=CredentialKind.OAUTH_SUBSCRIPTION,
                secret="sk-ant-oat01-" + "q" * 40,
                salt="anthropic-probe-ask",
                label="main_sub",
            )
            await setup.commit()
            credential_id = credential.credential_id
        await drain_beside()
        asked.clear()

        def respond(_request: httpx.Request) -> httpx.Response:
            """Answer the probe as the provider does when it rejects the login."""
            return httpx.Response(401, json={"error": {"type": "authentication_error"}})

        async with factory() as request_session:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as http:
                with pytest.raises(CredentialUnusable, match="rejected by anthropic"):
                    await preflight_probe(
                        request_session,
                        store,
                        user_id=user_id,
                        credential_ids=[credential_id],
                        http=http,
                    )
            await request_session.rollback()
        await drain_beside()

        assert asked == [1]
    finally:
        set_gateway_cleanup_starter(None)
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(UserCredential).where(UserCredential.user_id == user_id)
            )
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


async def test_the_preflight_gate_probes_the_credential_selection_picked(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submit that names no credential is served by auto-selection; the
    provider probe must run on what selection picked, not only on named ids."""
    from ge_api.routers import jobs as jobs_router
    from ge_api.services import credentials as credentials_module
    from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict

    probed: list[str] = []

    async def reject(provider, kind, secret, *, http):  # noqa: ANN001
        probed.append(provider.value)
        return ProbeResult(ProbeVerdict.REJECTED, "401 authentication_error")

    class Forced(credentials_module.CredentialPreflight):
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            kwargs["enabled"] = True
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(credentials_module, "probe_credential", reject)
    monkeypatch.setattr(jobs_router, "CredentialPreflight", Forced)
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    created = await client.post("/settings/credentials", json=_body(), headers=headers)
    assert created.status_code == 201, created.text

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["oracle"]},
        headers=headers,
    )

    assert response.status_code == 409, response.text
    assert "rejected by anthropic" in response.json()["detail"]
    assert probed == ["anthropic"]


async def test_refresh_now_refuses_a_named_provider_with_nothing_to_refresh(
    client: httpx.AsyncClient, api_app, users: dict[str, str]
) -> None:
    """191: "refresh now" asks the service to clear the named provider, and refuses a
    `USER_LISTED` row, which has no source, cache, stored list or gateway listing."""
    from ge_api.deps import get_model_catalogs

    calls: list[str | None] = []

    class _RecordingCatalogs:
        providers = {"claude-code": object()}

        def clear_cache(self, provider_id: str | None = None) -> tuple[str, ...]:
            """Record the ask; a row with no source has no cache, as in production."""
            calls.append(provider_id)
            return ()

        def stored_provider_ids(self) -> tuple[str, ...]:
            """No provider keeps a stored list, so the refresh stores none."""
            return ()

    api_app.dependency_overrides[get_model_catalogs] = lambda: _RecordingCatalogs()
    try:
        response = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "claude-code"},
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 409, response.text
    assert (
        response.json()["detail"] == "provider 'claude-code' has no refreshable catalog"
    )
    assert calls == ["claude-code"]


async def test_refresh_now_refuses_an_unknown_provider(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    response = await client.post(
        "/settings/credentials/catalogs/refresh",
        params={"provider": "not-a-real-provider"},
        headers=as_user(users["admin"]),
    )

    assert response.status_code == 404, response.text


async def test_refresh_now_is_admin_only(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """CodeRabbit, PR 262: a contributor could otherwise burn shared quota."""
    response = await client.post(
        "/settings/credentials/catalogs/refresh",
        params={"provider": "claude-code"},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 403, response.text


async def test_refresh_now_reports_only_providers_that_had_a_cache(
    client: httpx.AsyncClient, api_app, users: dict[str, str]
) -> None:
    """Devin + CodeRabbit, PR 262: `cleared` is the acknowledgement, not the request."""
    from ge_api.deps import get_model_catalogs

    class _NothingToClear:
        providers = {"agy": object(), "claude-code": object()}

        def clear_cache(self, provider_id: str | None = None) -> tuple[str, ...]:
            return ("claude-code",) if provider_id is None else ()

        def stored_provider_ids(self) -> tuple[str, ...]:
            """No provider keeps a stored list, so the refresh stores none."""
            return ()

    api_app.dependency_overrides[get_model_catalogs] = lambda: _NothingToClear()
    try:
        named = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "agy"},
            headers=as_user(users["admin"]),
        )
        everything = await client.post(
            "/settings/credentials/catalogs/refresh",
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert named.status_code == 409, named.text
    assert everything.status_code == 200, everything.text
    assert everything.json() == {"cleared": ["claude-code"]}


async def test_rotation_preserves_log_context_but_revocation_prevents_refresh(
    session, secret_store, users
) -> None:
    from ge_api.services.credentials import (
        refresh_subscription_credential,
        revoke_credential,
    )
    from ge_api.services.job_log_redaction import (
        JobLogRedactionUncertified,
        load_job_log_redaction_materials,
        record_job_log_redaction_context,
    )

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 900
    )
    original = await secret_store.get(credential.secret_ref)
    job = JobSubmission(
        job_id=uuid4(), submitted_by=users["contributor"], harbor_job_config={}
    )
    session.add(job)
    await session.flush()
    await record_job_log_redaction_context(
        session,
        secret_store,
        job.job_id,
        [original],
        credential_ids=[credential.credential_id],
    )
    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        await refresh_subscription_credential(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            http=http,
        )
        assert await load_job_log_redaction_materials(
            session, secret_store, job.job_id
        ) == [original]
        await revoke_credential(
            session,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
        )
        with pytest.raises(CredentialUnusable):
            await refresh_subscription_credential(
                session,
                secret_store,
                credential_id=credential.credential_id,
                user_id=users["contributor"],
                http=http,
            )
    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(session, secret_store, job.job_id)


@pytest.mark.parametrize("batch_kind", ["preflight", "preflight-refused"])
async def test_refresh_batches_never_hold_registry_or_row_locks_during_oauth(
    isolated_engine, tmp_path, batch_kind
) -> None:
    from ge_api.services.credentials import (
        preflight_refresh,
        revoke_credential,
    )

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    store = LocalFileSecretStore(tmp_path / "network-locks")
    user_id = "refresh-lock-owner"
    now = int(datetime.now(UTC).timestamp())
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.flush()
        credentials = [
            await _codex_credential(
                setup, store, user_id=user_id, exp=now + 900 + index
            )
            for index in range(2)
        ]
        not_due = await _codex_credential(
            setup, store, user_id=user_id, exp=now + 86400 * 10
        )
        await setup.commit()
    credentials.sort(key=lambda credential: credential.credential_id)
    ids = [credential.credential_id for credential in credentials]
    revoked = credentials[-1]
    calls = 0

    async def respond(_request):
        nonlocal calls
        calls += 1
        async with factory() as observer:
            if batch_kind.startswith("preflight"):
                # This caller already holds its outer lease. A busy refresher
                # must refuse without acquiring another connection or waiting.
                await observer.execute(sa.select(1))
                checkouts = []

                def checked_out(*_args):
                    checkouts.append(True)

                sa.event.listen(isolated_engine.sync_engine, "checkout", checked_out)
                try:
                    with pytest.raises(CredentialUnusable, match="retry.*shortly"):
                        await preflight_refresh(
                            observer,
                            store,
                            user_id=user_id,
                            credential_ids=ids,
                            http=http,
                        )
                    assert (
                        await preflight_refresh(
                            observer,
                            store,
                            user_id=user_id,
                            credential_ids=[not_due.credential_id],
                            http=http,
                        )
                        == []
                    )
                    assert checkouts == []
                finally:
                    sa.event.remove(
                        isolated_engine.sync_engine, "checkout", checked_out
                    )
            assert (
                await observer.scalar(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock("
                        "hashtextextended('ge:secret-reference-registry', 0))"
                    )
                )
                is True
            )
            await observer.execute(
                sa.select(UserCredential.credential_id)
                .where(UserCredential.credential_id.in_(ids))
                .with_for_update(nowait=True)
            )
            await observer.commit()
        if calls == 2 and batch_kind == "preflight-refused":
            return httpx.Response(400, json={"error": "invalid_grant"})
        if calls == 2:
            async with factory() as revoker:
                await revoke_credential(
                    revoker, credential_id=revoked.credential_id, user_id=user_id
                )
                await revoker.commit()
        return httpx.Response(
            200,
            json={
                "access_token": _codex_jwt(now + 86400 * 10),
                "refresh_token": f"rotated-{calls}",
                "id_token": "id-new",
            },
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http,
        factory() as writer,
    ):
        if batch_kind.startswith("preflight"):
            cached = await writer.get(UserCredential, ids[0])
            writer.add(User(user_id="unrelated-refresh-write", role=Role.CONTRIBUTOR))
            refusal = (
                "could not be refreshed"
                if batch_kind == "preflight-refused"
                else "revoked during refresh"
            )
            with pytest.raises(CredentialUnusable, match=refusal):
                await preflight_refresh(
                    writer,
                    store,
                    user_id=user_id,
                    credential_ids=list(reversed(ids)),
                    http=http,
                )
            assert cached.secret_ref != credentials[0].secret_ref
            await writer.rollback()
        await writer.commit()
    assert calls == 2
    async with factory() as reader:
        current = await reader.get(UserCredential, revoked.credential_id)
        assert (current.revoked_at is None) == (batch_kind == "preflight-refused")
        assert current.secret_ref == revoked.secret_ref
        rotated = await reader.get(UserCredential, ids[0])
        assert rotated.secret_ref != credentials[0].secret_ref
        assert "rotated-1" in await store.get(rotated.secret_ref)
        assert await reader.get(User, "unrelated-refresh-write") is None


# ── replace in place (credential Edit) ─────────────────────────────────────


FAKE_ANTHROPIC_KEY_2 = "sk-ant-api03-" + "Vb4Tn8r" * 8


async def _anthropic_key(session, store, users, *, secret=FAKE_ANTHROPIC_KEY, **kw):
    return await register_credential(
        session,
        store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        secret=secret,
        salt=SALT,
        **kw,
    )


async def test_replacing_a_secret_keeps_the_rows_identity(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """The point of Edit: new material, same credential id, default and history."""
    from ge_api.services.credentials import (
        replace_credential_secret,
        set_default_credential,
    )

    credential = await _anthropic_key(session, secret_store, users, label="work_key")
    await set_default_credential(
        session, credential_id=credential.credential_id, user_id=users["contributor"]
    )
    before = {
        column: getattr(credential, column)
        for column in (
            "credential_id",
            "label",
            "is_default",
            "created_at",
            "last_used_at",
        )
    }
    old = (credential.secret_ref, credential.fingerprint, credential.hint)

    replaced, _ = await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=FAKE_ANTHROPIC_KEY_2,
        salt=SALT,
    )

    assert replaced is credential
    assert {column: getattr(replaced, column) for column in before} == before
    assert replaced.is_default is True
    assert replaced.secret_ref != old[0]
    assert replaced.fingerprint != old[1]
    assert replaced.hint != old[2]
    assert await secret_store.get(replaced.secret_ref) == FAKE_ANTHROPIC_KEY_2


async def test_replacing_a_codex_auth_json_rederives_its_expiry(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A fresh auth.json clears "expiring soon" at once, not on the next sweep."""
    from ge_api.services.credentials import replace_credential_secret
    from ge_core.credentials.oauth_refresh import jwt_expiry

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 600
    )
    later = now + 10 * 86_400

    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=_codex_auth_json(exp=later, refresh_token="rt-fresh"),
        salt="codex-refresh-test",
    )

    assert credential.expires_at == jwt_expiry(_codex_jwt(later))


async def test_replacing_a_non_refreshable_secret_clears_its_expiry(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """An expiry recorded for the old key says nothing about the new one."""
    from ge_api.services.credentials import replace_credential_secret

    credential = await _anthropic_key(
        session,
        secret_store,
        users,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )

    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=FAKE_ANTHROPIC_KEY_2,
        salt=SALT,
    )

    assert credential.expires_at is None
    assert credential.display_health == "unknown"
    assert credential.display_unusable_reason is None
    assert credential.display_next_at is None


async def test_a_replaced_secret_stays_readable_until_collection(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A launch that read the old ref before this commits must still find it;
    the orphan sweep reclaims it once no row names it."""
    from ge_api.services.credentials import (
        collect_orphaned_secrets,
        replace_credential_secret,
    )

    credential = await _anthropic_key(session, secret_store, users)
    previous_ref = credential.secret_ref

    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=FAKE_ANTHROPIC_KEY_2,
        salt=SALT,
    )

    assert await secret_store.get(previous_ref) == FAKE_ANTHROPIC_KEY
    swept = await collect_orphaned_secrets(session, secret_store)
    assert swept == [previous_ref]
    assert await secret_store.get(credential.secret_ref) == FAKE_ANTHROPIC_KEY_2


async def test_replacing_with_another_live_credentials_secret_is_a_conflict(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    from ge_api.services.credentials import (
        CredentialConflict,
        replace_credential_secret,
    )

    edited = await _anthropic_key(session, secret_store, users, label="a")
    await _anthropic_key(
        session, secret_store, users, secret=FAKE_ANTHROPIC_KEY_2, label="b"
    )
    before = edited.secret_ref

    with pytest.raises(CredentialConflict, match="'b'"):
        await replace_credential_secret(
            session,
            secret_store,
            credential_id=edited.credential_id,
            user_id=users["contributor"],
            secret=FAKE_ANTHROPIC_KEY_2,
            salt=SALT,
        )

    assert edited.secret_ref == before


async def test_resubmitting_the_current_secret_writes_nothing(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Not a duplicate of itself: the same key back is a no-op, not a refusal."""
    from ge_api.services.credentials import replace_credential_secret

    credential = await _anthropic_key(session, secret_store, users)
    before = credential.secret_ref
    files_before = sorted(p.name for p in secret_store._root.iterdir())

    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )

    assert credential.secret_ref == before
    assert sorted(p.name for p in secret_store._root.iterdir()) == files_before


async def test_a_revoked_credential_cannot_be_replaced(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A conflict, so a revoke that races an edit answers 409 like the router's
    own pre-check does, not a 422."""
    from ge_api.services.credentials import (
        CredentialConflict,
        replace_credential_secret,
    )

    credential = await _anthropic_key(session, secret_store, users)
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )
    files_before = sorted(p.name for p in secret_store._root.iterdir())

    with pytest.raises(CredentialConflict):
        await replace_credential_secret(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            secret=FAKE_ANTHROPIC_KEY_2,
            salt=SALT,
        )

    assert sorted(p.name for p in secret_store._root.iterdir()) == files_before


async def test_a_short_replacement_is_refused_before_storage(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    from ge_api.services.credentials import replace_credential_secret
    from ge_core.scrubber import CredentialTooShort

    credential = await _anthropic_key(session, secret_store, users)
    files_before = sorted(p.name for p in secret_store._root.iterdir())

    with pytest.raises(CredentialTooShort):
        await replace_credential_secret(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            secret="short",
            salt=SALT,
        )

    assert sorted(p.name for p in secret_store._root.iterdir()) == files_before


async def test_an_antigravity_replacement_passes_the_token_check(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Same refusal as registration: agy fails silently on a wrong token."""
    from ge_api.services.credentials import replace_credential_secret
    from ge_core.models.credential import CredentialShapeRejected

    def token(scope: str) -> str:
        return json.dumps(
            {
                "access_token": "placeholder-not-a-real-access-token",
                "refresh_token": "placeholder-not-a-real-refresh-token",
                "scope": scope,
                "token_type": "Bearer",
            }
        )

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=token("https://www.googleapis.com/auth/cloud-platform openid"),
        salt=SALT,
    )

    with pytest.raises(CredentialShapeRejected):
        await replace_credential_secret(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            secret=token("openid https://www.googleapis.com/auth/userinfo.email"),
            salt=SALT,
        )


async def test_another_users_credential_cannot_be_replaced(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    from ge_api.services.credentials import replace_credential_secret

    credential = await _anthropic_key(session, secret_store, users)

    with pytest.raises(CredentialForbidden):
        await replace_credential_secret(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["admin"],
            secret=FAKE_ANTHROPIC_KEY_2,
            salt=SALT,
        )


async def test_a_failed_replace_leaves_no_new_material(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new blob must not outlive a write that did not land."""
    from ge_api.services.credentials import replace_credential_secret

    credential = await _anthropic_key(session, secret_store, users)
    files_before = sorted(p.name for p in secret_store._root.iterdir())

    async def failing_flush(*args, **kwargs):
        raise RuntimeError("flush failed")

    monkeypatch.setattr(session, "flush", failing_flush)
    with pytest.raises(RuntimeError, match="flush failed"):
        await replace_credential_secret(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            secret=FAKE_ANTHROPIC_KEY_2,
            salt=SALT,
        )

    assert sorted(p.name for p in secret_store._root.iterdir()) == files_before


async def test_a_refresh_staged_before_a_replace_does_not_overwrite_it(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """The sweep's publish guard already refuses a ref that moved underneath it."""
    from ge_api.services.credentials import (
        _publish_credential_refresh,
        _stage_credential_refresh,
        replace_credential_secret,
    )

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 600
    )
    async with _token_endpoint(exp=now + 5 * 86_400) as http:
        staged = await _stage_credential_refresh(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            http=http,
            now=None,
        )
    assert staged is not None
    fresh = _codex_auth_json(exp=now + 10 * 86_400, refresh_token="rt-user")
    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        secret=fresh,
        salt="codex-refresh-test",
    )

    with pytest.raises(CredentialUnusable, match="changed or was revoked"):
        await _publish_credential_refresh(session, secret_store, staged)

    assert await secret_store.get(credential.secret_ref) == fresh


async def _accept_probe(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def validate(provider, kind, secret, store):
        seen.append(secret)

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate
    )
    return seen


async def _cheaperinference(client, headers, secret: str) -> dict:
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="cheaperinference", kind="api_key", label="ci", secret=secret
        ),
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()


async def test_patch_replaces_the_label_and_secret_in_one_request(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    before = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()
    new_secret = "sk-ant-oat01-" + "Hy5_Lp9" * 8

    edited = await client.patch(
        f"/settings/credentials/{before['credential_id']}",
        json={"label": "rotated_subscription", "secret": new_secret},
        headers=headers,
    )

    assert edited.status_code == 200, edited.text
    after = edited.json()
    assert after["label"] == "rotated_subscription"
    assert after["credential_id"] == before["credential_id"]
    assert after["fingerprint"] != before["fingerprint"]
    assert after["hint"] != before["hint"]
    assert new_secret not in edited.text


async def test_patch_reclaims_the_replaced_blob_once_the_edit_commits(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
) -> None:
    """A PATCH per rotation must not leave a blob per rotation behind (Codex P2)."""
    headers = as_user(users["contributor"])
    created = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()
    credential_id = UUID(created["credential_id"])
    old_ref = (await session.get(UserCredential, credential_id)).secret_ref
    new_secret = "sk-ant-oat01-" + "Rk4_Wq2" * 8

    edited = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"secret": new_secret},
        headers=headers,
    )

    assert edited.status_code == 200, edited.text
    row = await session.get(UserCredential, credential_id)
    await session.refresh(row)
    assert await secret_store.get(row.secret_ref) == new_secret
    with pytest.raises(SecretNotFound):
        await secret_store.get(old_ref)


async def test_patch_with_a_short_secret_is_the_scrubber_refusal(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    before = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()

    refused = await client.patch(
        f"/settings/credentials/{before['credential_id']}",
        json={"secret": "12345"},
        headers=headers,
    )

    assert refused.status_code == 422, refused.text
    assert "scrubber" in refused.json()["detail"].lower()
    current = await client.get(
        f"/settings/credentials/{before['credential_id']}", headers=headers
    )
    assert current.json()["hint"] == before["hint"]


async def test_patch_probes_a_gateway_key_before_replacing_it(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = as_user(users["contributor"])
    seen = await _accept_probe(monkeypatch)
    before = await _cheaperinference(client, headers, "ci-key-before-probe-A9x_Kd3")

    async def reject(*args, **kwargs):
        raise CredentialUnusable("CheaperInference rejected this API key")

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", reject)
    rejected = await client.patch(
        f"/settings/credentials/{before['credential_id']}",
        json={"secret": "ci-key-the-provider-rejects-Qw8Ex2m"},
        headers=headers,
    )

    async def unavailable(*args, **kwargs):
        raise CredentialValidationUnavailable("validation is temporarily unavailable")

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", unavailable
    )
    outage = await client.patch(
        f"/settings/credentials/{before['credential_id']}",
        json={"secret": "ci-key-during-a-provider-outage-Zq7Wm2p"},
        headers=headers,
    )

    assert seen == ["ci-key-before-probe-A9x_Kd3"]
    assert rejected.status_code == 422, rejected.text
    assert "ci-key-the-provider-rejects" not in rejected.text
    assert outage.status_code == 503, outage.text
    current = await client.get(
        f"/settings/credentials/{before['credential_id']}", headers=headers
    )
    assert current.json()["fingerprint"] == before["fingerprint"]


async def test_patch_refuses_a_gateway_secret_while_byok_is_disabled(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = as_user(users["contributor"])
    seen = await _accept_probe(monkeypatch)
    before = await _cheaperinference(
        client, headers, "ci-key-before-kill-switch-Hy5_Lp9"
    )
    enabled = api_app.state.services
    api_app.state.services = dataclasses.replace(
        enabled,
        settings=enabled.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )
    try:
        refused = await client.patch(
            f"/settings/credentials/{before['credential_id']}",
            json={"secret": "ci-key-after-kill-switch-Vb4Tn8r"},
            headers=headers,
        )
        renamed = await client.patch(
            f"/settings/credentials/{before['credential_id']}",
            json={"label": "still_nameable"},
            headers=headers,
        )
    finally:
        api_app.state.services = enabled

    assert refused.status_code == 409, refused.text
    assert "not enabled" in refused.json()["detail"]
    assert seen == ["ci-key-before-kill-switch-Hy5_Lp9"]
    assert renamed.status_code == 200, renamed.text


async def test_patch_resubmitting_the_stored_secret_skips_replacement_checks(
    client: httpx.AsyncClient,
    api_app,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same key again changes nothing, so neither the rollout switch nor a
    provider probe may refuse it, or the rename sent with it (Codex P2)."""
    headers = as_user(users["contributor"])
    seen = await _accept_probe(monkeypatch)
    secret = "ci-key-resubmitted-unchanged-Qz4_Mw7"
    before = await _cheaperinference(client, headers, secret)
    enabled = api_app.state.services
    api_app.state.services = dataclasses.replace(
        enabled,
        settings=enabled.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )
    try:
        resubmitted = await client.patch(
            f"/settings/credentials/{before['credential_id']}",
            json={"secret": secret, "label": "renamed_alongside"},
            headers=headers,
        )
    finally:
        api_app.state.services = enabled

    assert resubmitted.status_code == 200, resubmitted.text
    assert resubmitted.json()["label"] == "renamed_alongside"
    assert resubmitted.json()["fingerprint"] == before["fingerprint"]
    assert seen == [secret]


async def test_patch_refuses_a_revoked_credential_before_any_provider_call(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = as_user(users["contributor"])
    await _accept_probe(monkeypatch)
    before = await _cheaperinference(client, headers, "ci-key-before-revoke-Kd3Qw8E")
    await client.delete(
        f"/settings/credentials/{before['credential_id']}", headers=headers
    )

    async def must_not_probe(*args, **kwargs):
        raise AssertionError("a revoked credential reached the provider probe")

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", must_not_probe
    )
    refused = await client.patch(
        f"/settings/credentials/{before['credential_id']}",
        json={"secret": "ci-key-after-revoke-Tn8rVb4"},
        headers=headers,
    )

    assert refused.status_code == 409, refused.text


async def test_patch_refuses_another_live_credentials_secret(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    edited = (
        await client.post(
            "/settings/credentials", json=_body(label="a"), headers=headers
        )
    ).json()
    other_secret = "sk-ant-oat01-" + "Mw2pZq7" * 8
    await client.post(
        "/settings/credentials",
        json=_body(label="b", secret=other_secret),
        headers=headers,
    )

    refused = await client.patch(
        f"/settings/credentials/{edited['credential_id']}",
        json={"secret": other_secret},
        headers=headers,
    )

    assert refused.status_code == 409, refused.text
    assert "'b'" in refused.json()["detail"]


async def test_patch_scopes_a_secret_replace_to_the_owner(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    created = (
        await client.post(
            "/settings/credentials", json=_body(), headers=as_user(users["contributor"])
        )
    ).json()
    new_secret = "sk-ant-oat01-" + "Lp9Hy5_" * 8

    foreign = await client.patch(
        f"/settings/credentials/{created['credential_id']}",
        json={"secret": new_secret},
        headers=as_user(users["admin"]),
    )
    missing = await client.patch(
        f"/settings/credentials/{uuid4()}",
        json={"secret": new_secret},
        headers=as_user(users["contributor"]),
    )

    assert foreign.status_code == 403, foreign.text
    assert missing.status_code == 404, missing.text


@pytest.mark.parametrize(
    "body",
    [{}, {"provider": "openai"}, {"label": None}, {"secret": None}],
    ids=["empty", "provider", "null-label", "null-secret"],
)
async def test_patch_refuses_a_body_that_changes_nothing_editable(
    client: httpx.AsyncClient, users: dict[str, str], body: dict
) -> None:
    headers = as_user(users["contributor"])
    created = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()

    refused = await client.patch(
        f"/settings/credentials/{created['credential_id']}", json=body, headers=headers
    )

    assert refused.status_code == 422, refused.text


def test_the_update_contract_publishes_no_null_it_refuses() -> None:
    from ge_api.schemas import UserCredentialUpdate

    fields = UserCredentialUpdate.model_json_schema()["properties"]

    assert fields["label"]["type"] == "string" and "anyOf" not in fields["label"]
    assert fields["secret"]["type"] == "string" and "anyOf" not in fields["secret"]


async def test_patch_answers_409_when_a_revoke_races_the_edit(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The router's unlocked read can see the row live; the service's locked
    re-read sees the revoke, and must answer the same 409."""
    from ge_api.routers import settings as settings_router

    headers = as_user(users["contributor"])
    created = (
        await client.post("/settings/credentials", json=_body(), headers=headers)
    ).json()
    await client.delete(
        f"/settings/credentials/{created['credential_id']}", headers=headers
    )
    real_read = settings_router.read_credential

    async def stale_read(*args, **kwargs):
        from sqlalchemy.orm.attributes import set_committed_value

        credential = await real_read(*args, **kwargs)
        # What a read before the revoke saw; committed, so nothing flushes it back.
        set_committed_value(credential, "revoked_at", None)
        return credential

    monkeypatch.setattr(settings_router, "read_credential", stale_read)
    raced = await client.patch(
        f"/settings/credentials/{created['credential_id']}",
        json={"secret": "sk-ant-oat01-" + "Rc3Race" * 8},
        headers=headers,
    )

    assert raced.status_code == 409, raced.text


async def test_a_task_gate_is_refused_on_a_deployment_without_its_lane(
    client, api_app, session, users
) -> None:
    """Second review P2: a hosted gate queued on docker and hung PENDING."""
    from ge_api.db.tables import JobSubmission
    from ge_api.testing import allow_only_lanes

    task = await _stored_task(session, users)
    allow_only_lanes(api_app, "gcpbatch")
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    response = await client.post(
        f"/tasks/{task.task_id}/gate",
        json={"estimated_usd": 0.0},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


async def _listed(
    session: AsyncSession, credential_id: UUID, reason: str | None = None
) -> None:
    """Record a Codex 0.159.3 listing of `credential_id`'s group, as the sweep does."""
    from ge_api.testing import seed_cli_listing

    await seed_cli_listing(
        session,
        credential_id,
        harness="codex",
        version="0.159.3",
        slugs=[] if reason else ["gpt-6.1-sol"],
        reason=reason,
    )


async def _codex_group(
    session: AsyncSession, *, user_id: str
) -> tuple[dict | None, list[tuple[str, list[str]]]]:
    """The user's Codex subscription list at 0.159.3, and each waiting request's kind
    with the sign-ins it was asked through."""
    from ge_api.services.user_cli_models import read_listing

    row = await read_listing(session, user_id=user_id, harness="codex")
    if row is None:
        return None, []
    entry = row.versions.get("0.159.3", {}).get("oauth_subscription")
    return entry, [(pending["kind"], pending["asked"]) for pending in row.requested]


async def test_revoking_a_sign_in_keeps_its_groups_list_for_the_others(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """2026-11-17: a list is the group's, so revoking one sign-in takes only it out of
    the group; revoking the last one drops the list (plan U4)."""
    now = int(datetime.now(UTC).timestamp())
    user_id = users["contributor"]
    gone = await _codex_credential(
        session, secret_store, user_id=user_id, exp=now + 86_400
    )
    kept = await register_credential(
        session,
        secret_store,
        user_id=user_id,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth_json(exp=now + 86_400, refresh_token="rt-other"),
        salt="codex-refresh-test-other",
        label="second_sub",
    )
    await _listed(session, kept.credential_id)
    await _listed(session, gone.credential_id, reason="credential_unusable")

    await revoke_credential(session, credential_id=gone.credential_id, user_id=user_id)
    shared, _ = await _codex_group(session, user_id=user_id)
    await revoke_credential(session, credential_id=kept.credential_id, user_id=user_id)

    assert shared["models"] and shared["listed_with"] == str(kept.credential_id)
    assert shared["unusable"] == []
    assert await _codex_group(session, user_id=user_id) == (None, [])


async def test_replacing_a_secret_lists_its_group_again_through_it_first(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """2026-11-17: a different login may be refused or see other models, so its group
    is listed again through it first; the shared list serves until that lands."""
    from ge_api.services.credentials import replace_credential_secret

    now = int(datetime.now(UTC).timestamp())
    user_id = users["contributor"]
    credential = await _codex_credential(
        session, secret_store, user_id=user_id, exp=now + 86_400
    )
    await _listed(session, credential.credential_id)
    await _listed(session, credential.credential_id, reason="credential_unusable")

    await replace_credential_secret(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=user_id,
        secret=_codex_auth_json(exp=now + 10 * 86_400, refresh_token="rt-swapped"),
        salt="codex-refresh-test",
    )

    entry, asks = await _codex_group(session, user_id=user_id)
    assert entry["models"] and entry["unusable"] == []
    assert asks == [("oauth_subscription", [str(credential.credential_id)])]


async def test_registering_a_sign_in_lists_its_group_through_it(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """2026-11-17: a sign-in added queues each group it joins, asked through it, so
    it is tried first even though another sign-in listed the group."""
    now = int(datetime.now(UTC).timestamp())
    user_id = users["contributor"]
    first = await _codex_credential(
        session, secret_store, user_id=user_id, exp=now + 86_400
    )
    await _listed(session, first.credential_id)

    added = await register_credential(
        session,
        secret_store,
        user_id=user_id,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth_json(exp=now + 86_400, refresh_token="rt-added"),
        salt="codex-refresh-test-added",
        label="added_sub",
    )

    _, asks = await _codex_group(session, user_id=user_id)
    assert asks == [("oauth_subscription", [str(added.credential_id)])]


async def test_a_platform_refresh_keeps_the_list_and_queues_no_listing(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """2026-11-17 (orchestrator): only a user's replacement relists; a platform refresh
    rotates the same login's tokens, and relisting on it would relist every hour."""
    from ge_api.services.credentials import refresh_subscription_credential

    now = int(datetime.now(UTC).timestamp())
    user_id = users["contributor"]
    credential = await _codex_credential(
        session, secret_store, user_id=user_id, exp=now + 600
    )
    await _listed(session, credential.credential_id)

    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        await refresh_subscription_credential(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=user_id,
            http=http,
        )

    entry, asks = await _codex_group(session, user_id=user_id)
    assert entry["models"] and entry["listed_with"] == str(credential.credential_id)
    assert asks == []


async def test_a_refresh_if_due_leaves_a_fresh_token_alone(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A token not due within the lead is left as it is."""
    from ge_api.services.credentials import refresh_subscription_credential_if_due

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 10 * 86_400
    )
    before = credential.secret_ref

    def must_not_call(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a fresh token must not be refreshed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(must_not_call)) as http:
        refreshed = await refresh_subscription_credential_if_due(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            within=timedelta(hours=1),
            http=http,
        )

    assert refreshed is None
    assert credential.secret_ref == before


async def test_a_refresh_if_due_rotates_an_expiring_token(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A token due within the lead is rotated before the listing uses it."""
    from ge_api.services.credentials import refresh_subscription_credential_if_due

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 600
    )
    before = credential.secret_ref

    async with _token_endpoint(exp=now + 10 * 86_400) as http:
        refreshed = await refresh_subscription_credential_if_due(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            within=timedelta(hours=1),
            http=http,
        )

    assert refreshed is not None and refreshed.secret_ref != before


async def test_a_rotated_sign_in_is_published_with_its_expiry(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A CLI that rotated `auth.json` during a listing hands it back."""
    from ge_api.services.credentials import publish_rotated_sign_in
    from ge_core.credentials.oauth_refresh import jwt_expiry

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 600
    )
    started_from = credential.secret_ref
    rotated = _codex_auth_json(exp=now + 9 * 86_400, refresh_token="rt-cli")

    published = await publish_rotated_sign_in(
        session,
        secret_store,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
        source_ref=started_from,
        blob=rotated,
    )

    assert published.secret_ref != started_from
    assert published.expires_at == jwt_expiry(_codex_jwt(now + 9 * 86_400))
    stored = json.loads(await secret_store.get(published.secret_ref))
    assert stored["tokens"]["refresh_token"] == "rt-cli"


async def test_a_rotation_from_a_superseded_secret_is_refused(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A secret replaced while the listing ran wins; the CLI's copy is stale."""
    from ge_api.services.credentials import publish_rotated_sign_in

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 600
    )

    with pytest.raises(CredentialUnusable):
        await publish_rotated_sign_in(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            source_ref="file:" + "0" * 32,
            blob=_codex_auth_json(exp=now + 86_400, refresh_token="rt-stale"),
        )


def _grok_session(*, refresh_token: str = "rt-old") -> str:
    """A `grok login` session file in grok 1.0.62's shape (probed 2026-10-18)."""
    entry = {
        "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3OTAwMDAwMDB9.sig",
        "auth_mode": "oidc",
        "user_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "team_id": "dd267197-2536-41a4-8d27-4850fa70c302",
        "refresh_token": refresh_token,
        "expires_at": "2026-10-19T05:02:20.040311Z",
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    return json.dumps({"https://auth.x.ai::b1a00492": entry})


def _grok_token_endpoint() -> httpx.AsyncClient:
    """xAI's token endpoint answering a refresh as it did on 2026-10-18."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer a refresh as xAI did on 2026-10-18."""
        assert str(request.url) == "https://auth.x.ai/oauth2/token"
        return httpx.Response(
            200,
            json={
                "access_token": "eyJhbGciOiJSUzI1NiJ9.eyJuZXcifQ.sig",
                "token_type": "Bearer",
                "expires_in": 21600,
                "refresh_token": "rt-new",
                "scope": "openid offline_access grok-cli:access",
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


async def _grok_credential(
    session, store, *, user_id: str, expires_at: datetime, refresh_token: str = "rt-old"
):
    """Register a grok session whose access token expires at `expires_at`."""
    return await register_credential(
        session,
        store,
        user_id=user_id,
        provider=CredentialProvider.XAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_grok_session(refresh_token=refresh_token),
        salt="grok-refresh-test",
        label="grok",
        expires_at=expires_at,
    )


async def test_submit_refreshes_expired_grok_before_its_job_resolves(
    client: httpx.AsyncClient,
    session: AsyncSession,
    secret_store: LocalFileSecretStore,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named expired Grok login rotates at submit and materializes for its job."""
    from ge_api.routers import jobs as jobs_router
    from ge_api.services.credentials import CredentialPreflight, resolve_job_credentials

    credential = await _grok_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    task = await _stored_task(session, users)
    before = credential.secret_ref
    async with _grok_token_endpoint() as http:

        class WithTokenEndpoint(CredentialPreflight):
            """Use the provider's synthetic token endpoint for this submission."""

            def __init__(self, *args, **kwargs) -> None:
                """Supply the test transport to the normal preflight."""
                super().__init__(*args, **(kwargs | {"http": http}))

        monkeypatch.setattr(jobs_router, "CredentialPreflight", WithTokenEndpoint)
        response = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "agents": ["grok-build"],
                "credential_id": str(credential.credential_id),
            },
            headers=as_user(users["contributor"]),
        )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.AGENT) == credential.credential_id
    assert credential.secret_ref != before
    materials = await resolve_job_credentials(
        session,
        secret_store,
        bindings={CredentialRole.AGENT: credential.credential_id},
        user_id=users["contributor"],
    )
    assert "GROK_AUTH_JSON" in materials[CredentialRole.AGENT].env


async def test_preflight_keeps_five_hours_of_grok_token_and_one_of_codex(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """A grok trial gets no refresh token, so a launch refreshes a session with
    under five hours left; Codex keeps its one-hour lead."""
    from ge_api.services.credentials import preflight_refresh

    now = datetime.now(UTC)
    grok = await _grok_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        expires_at=now + timedelta(hours=3),
    )
    codex = await _codex_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        exp=int((now + timedelta(hours=3)).timestamp()),
    )
    async with _grok_token_endpoint() as http:
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[grok.credential_id, codex.credential_id],
            http=http,
        )
    assert refreshed == [grok.credential_id]
    assert grok.expires_at is not None
    assert grok.expires_at > now + timedelta(hours=5, minutes=59)
    rotated = json.loads(await secret_store.get(grok.secret_ref))
    (entry,) = rotated.values()
    assert entry["refresh_token"] == "rt-new"


async def test_a_grok_session_without_a_refresh_token_is_refused_at_upload(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Upload refuses a Grok session without a refresh token."""
    from ge_api.services.credentials import _reject_inadmissible_secret
    from ge_core.models.credential import CredentialShapeRejected

    _reject_inadmissible_secret(
        CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION, _grok_session()
    )
    spent = json.loads(_grok_session())
    for entry in spent.values():
        del entry["refresh_token"]
    with pytest.raises(CredentialShapeRejected, match="refresh token"):
        _reject_inadmissible_secret(
            CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION, json.dumps(spent)
        )


async def test_preflight_never_takes_the_refresh_slot_for_a_codex_token_not_yet_due(
    session: AsyncSession, secret_store: LocalFileSecretStore, users: dict[str, str]
) -> None:
    """Grok's five-hour lead is Grok's: a Codex token with three hours left is not
    due, so a submit naming it never queues behind another refresh."""
    from ge_api.services import credentials as service

    now = datetime.now(UTC)
    codex = await _codex_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        exp=int((now + timedelta(hours=3)).timestamp()),
    )
    engine = (
        session.bind if isinstance(session.bind, AsyncEngine) else session.bind.engine
    )
    service._PREFLIGHT_REFRESH_ADMITTED.add(engine)  # another submit is refreshing
    try:
        refreshed = await service.preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[codex.credential_id],
        )
    finally:
        service._PREFLIGHT_REFRESH_ADMITTED.discard(engine)
    assert refreshed == []


async def _save_hf(session, secret_store, user_id, token=FAKE_HF_TOKEN):
    """One saved Hugging Face token, as `register_credential` writes it."""
    return await register_credential(
        session,
        secret_store,
        user_id=user_id,
        provider=CredentialProvider.HUGGINGFACE,
        kind=CredentialKind.API_KEY,
        secret=token,
        salt=SALT,
    )


async def test_a_task_secret_resolves_from_the_saved_token(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """HF_TOKEN is the user's saved Hugging Face token, and only that variable."""
    from ge_api.services.credentials import resolve_task_secrets

    saved = await _save_hf(session, secret_store, users["contributor"])

    got = await resolve_task_secrets(
        session, secret_store, user_id=users["contributor"], names={"HF_TOKEN"}
    )

    assert got == ({"HF_TOKEN": FAKE_HF_TOKEN}, {saved.credential_id})
    assert await resolve_task_secrets(
        session, secret_store, user_id=users["contributor"], names=set()
    ) == ({}, set())


async def test_a_task_secret_with_no_saved_token_names_the_settings_entry(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """Missing, revoked and ambiguous all refuse, each saying what to do."""
    from ge_api.services.credentials import TaskSecretMissing, resolve_task_secrets

    user = users["contributor"]
    with pytest.raises(TaskSecretMissing, match="HF_TOKEN.*Hugging Face.*Settings"):
        await resolve_task_secrets(
            session, secret_store, user_id=user, names={"HF_TOKEN"}
        )

    first = await _save_hf(session, secret_store, user)
    await revoke_credential(session, credential_id=first.credential_id, user_id=user)
    with pytest.raises(TaskSecretMissing, match="Settings"):
        await resolve_task_secrets(
            session, secret_store, user_id=user, names={"HF_TOKEN"}
        )

    a = await _save_hf(session, secret_store, user, FAKE_HF_TOKEN + "a")
    b = await _save_hf(session, secret_store, user, FAKE_HF_TOKEN + "b")
    a.is_default = b.is_default = False
    await session.flush()
    with pytest.raises(TaskSecretMissing, match="default"):
        await resolve_task_secrets(
            session, secret_store, user_id=user, names={"HF_TOKEN"}
        )


async def test_the_compute_token_is_still_refused_for_agent_and_judge_roles(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """Serving tasks does not make the token an agent or judge credential."""
    row = await _save_hf(session, secret_store, users["contributor"])

    with pytest.raises(CredentialUnusable):
        await resolve_for_run(
            session,
            secret_store,
            credential_id=row.credential_id,
            user_id=users["contributor"],
        )


async def test_submit_saves_the_duration_it_preflights(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """The queued row retains the task's eight-hour budget for a later launch."""
    from ge_api.services.credentials import CredentialPreflight
    from ge_api.services.jobs import submit_task_job
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings
    from ge_core.gcp_batch.shape import DeclaredTask
    from ge_core.harbor.continuation import TaskContinuation

    class RecordingPreflight(CredentialPreflight):
        """Record the duration submit asks the real preflight to cover."""

        def __init__(self) -> None:
            """Start with no recorded run duration."""
            self.seconds = 0.0

        async def __call__(self, credential_ids, *, run_seconds=0.0) -> None:
            """Remember the duration passed at the job boundary."""
            self.seconds = run_seconds

    preflight = RecordingPreflight()
    task = await _stored_task(session, users)
    continuation = TaskContinuation(
        default=False,
        agent_timeout_sec=28800,
        clocks=DeclaredTask(agent_sec=28800, verifier_sec=600),
    )
    job = await submit_task_job(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        model_catalogs=[],
        agents=["nop"],
        submitted_by=users["contributor"],
        task_continuation=continuation,
        credential_preflight=preflight,
        may_spend_owner_keys=False,
    )
    assert job.harbor_job_config["credential_run_seconds"] > 28800 + 600
    assert job.harbor_job_config["credential_run_seconds"] == preflight.seconds


def test_a_launch_declares_agent_verifier_and_staging_time_for_the_judge_lead() -> None:
    """dd51be4e: 20 h agent + 2 h verifier; the judge sign-in is read ~22 h on."""
    from ge_api.services.jobs import _declared_run_seconds
    from ge_core.gcp_batch.shape import DeclaredTask
    from ge_core.harbor.continuation import TaskContinuation

    task = TaskContinuation(
        default=True,
        agent_timeout_sec=72000,
        clocks=DeclaredTask(agent_sec=72000, verifier_sec=7200),
    )
    assert _declared_run_seconds(task) > 72000 + 7200
    assert _declared_run_seconds(None) == 0.0


def test_the_judge_lead_counts_both_phases_as_the_batch_run_limit_does() -> None:
    """One overhead for both: each phase as `shape.phase_seconds` counts it."""
    from ge_api.services.jobs import _declared_run_seconds
    from ge_core.gcp_batch.shape import DeclaredTask, phase_seconds
    from ge_core.harbor.continuation import TaskContinuation

    task = TaskContinuation(
        default=True,
        agent_timeout_sec=72000,
        clocks=DeclaredTask(agent_sec=72000, verifier_sec=7200),
    )
    declared = DeclaredTask(agent_sec=72000, verifier_sec=7200)
    assert _declared_run_seconds(task) == phase_seconds(
        "agent", declared
    ) + phase_seconds("verifier", declared)


def test_the_judge_lead_counts_the_tasks_declared_build_time() -> None:
    """A 1 h declared build runs in both phases, so the lead counts it as Batch does."""
    from ge_api.services.jobs import _declared_run_seconds
    from ge_core.gcp_batch.shape import declared_task, phase_seconds
    from ge_core.harbor.continuation import task_continuation

    raw = {
        "agent": {"timeout_sec": 72000},
        "verifier": {"timeout_sec": 7200},
        "environment": {"build_timeout_sec": 3600},
    }
    clocks = declared_task(raw)
    assert _declared_run_seconds(task_continuation(raw)) == phase_seconds(
        "agent", clocks
    ) + phase_seconds("verifier", clocks)


def test_the_judge_lead_outlives_every_wave_of_attempts() -> None:
    """Admission may run 5 attempts one at a time, after this preflight: five waves."""
    from ge_api.services.jobs import _declared_run_seconds, _lead_waves
    from ge_core.gcp_batch.shape import DeclaredTask
    from ge_core.harbor.continuation import TaskContinuation

    task = TaskContinuation(
        default=True,
        agent_timeout_sec=28800,
        clocks=DeclaredTask(agent_sec=28800, verifier_sec=600),
    )
    waves = _lead_waves(5, (), ["codex"], ["gpt-6.1-terra"])
    assert waves == 5
    assert _lead_waves(1, (), ["codex"], ["gpt-6.1-terra"]) == 1
    assert _declared_run_seconds(task, waves) == 5 * _declared_run_seconds(task)


async def test_the_sweep_keeps_a_live_plugin_runs_gateway_key(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """A plugin run's minted gateway key is named by its route, so the orphan sweep
    leaves it while the run holds it (PR 1614 review)."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute
    from ge_api.services.credentials import collect_orphaned_secrets

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="plugin_key",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    run_key = await secret_store.put("sk-run-key-for-the-plugin")
    analysis_id = uuid4()
    session.add(
        PluginRunGatewayRoute(
            run_id=analysis_id,
            gateway_id="gateway-test",
            key_alias=f"ge-job-{analysis_id}",
            model="anthropic/claude-x",
            cli_model="claude-x",
            protocol="anthropic_compatible",
            secret_ref=run_key,
            credential_id=credential.credential_id,
            credential_secret_ref=credential.secret_ref,
            provider=CredentialProvider.ANTHROPIC,
            upstream_model="anthropic/claude-x",
            deployment_alias="ge-own-test-claude-x",
            input_cost_per_token=1e-6,
            output_cost_per_token=5e-6,
            catalog_observed_at=datetime.now(UTC),
        )
    )
    await session.flush()

    assert await collect_orphaned_secrets(session, secret_store) == []
    assert await secret_store.get(run_key) == "sk-run-key-for-the-plugin"


async def test_the_sweep_keeps_a_released_plugin_runs_key_a_resumed_chat_rewrote(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """A resumed conversation rewrites its route's key at the same ref before its commit
    clears `released_at`, so the sweep never treats a released plugin route as gone."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute
    from ge_api.services.credentials import collect_orphaned_secrets

    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="resumed_key",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    analysis_id = uuid4()
    run_key = secret_store.reference_for(f"gateway:gateway-test:{analysis_id}")
    await secret_store.put_at(run_key, "sk-rewritten-by-the-resume")
    session.add(
        PluginRunGatewayRoute(
            run_id=analysis_id,
            gateway_id="gateway-test",
            key_alias=f"ge-job-{analysis_id}",
            model="anthropic/claude-x",
            cli_model="claude-x",
            protocol="anthropic_compatible",
            secret_ref=run_key,
            credential_id=credential.credential_id,
            credential_secret_ref=credential.secret_ref,
            provider=CredentialProvider.ANTHROPIC,
            upstream_model="anthropic/claude-x",
            deployment_alias="ge-own-test-claude-x",
            input_cost_per_token=1e-6,
            output_cost_per_token=5e-6,
            catalog_observed_at=datetime.now(UTC),
            minted_at=datetime.now(UTC),
            released_at=datetime.now(UTC),
        )
    )
    await session.flush()

    assert await collect_orphaned_secrets(session, secret_store) == []
    assert await secret_store.get(run_key) == "sk-rewritten-by-the-resume"


# Review (2026-11-21), shown invalid: these extend the submit and gate credential tests
# above (`test_a_judge_credential_is_never_auto_selected`) and use this file's
# `_stored_task`, so a split would only separate the judge cases from their siblings.
async def test_a_meta_key_cannot_stand_in_as_another_judges_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """A Meta key runs agents only, so naming it as a judge credential is refused
    at submit, whatever REWARDKIT_JUDGE names (CWE-200)."""
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    agent_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "api_key",
            "label": "muse_agent_key",
            "secret": "meta-key-" + "B7yLd4Rx9Fy3nRx9" * 2,
        },
        headers=headers,
    )
    assert agent_key.status_code == 201, agent_key.text
    judge_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "api_key",
            "label": "muse_judge_key",
            "secret": "meta-key-" + "C8zMe5Sy0Gz4oSy0" * 2,
        },
        headers=headers,
    )
    assert judge_key.status_code == 201, judge_key.text

    refused = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["muse-code"],
            "models": ["meta/muse-3"],
            "agent_options": {"reasoning_effort": "high"},
            "credential_id": agent_key.json()["credential_id"],
            "env": {"REWARDKIT_JUDGE": "claude-code"},
            "judge_credential_id": judge_key.json()["credential_id"],
        },
        headers=headers,
    )

    assert refused.status_code == 409, refused.text
    assert "meta credentials cannot judge this run" in refused.json()["detail"]


@pytest.mark.parametrize(
    ("judge_provider", "judge_secret", "judge_env", "status", "refusal"),
    [
        (
            "meta",
            "meta-key-" + "D9aNf6Tz1Ha5pTz1" * 2,
            {},
            409,
            "meta credentials cannot judge this run",
        ),
        (
            "google",
            "key-" + "Zq7Wm2p" * 6,
            {"REWARDKIT_JUDGE": "claude-code"},
            409,
            "google credentials can judge only when the job names no judge selector; "
            "pick a judge-capable credential or start a new run without "
            "REWARDKIT_JUDGE",
        ),
        ("google", "key-" + "Zq7Wm2p" * 6, {}, 202, ""),
    ],
    ids=["meta_no_selector", "google_named_selector", "google_no_selector"],
)
async def test_a_google_key_judges_only_the_task_default_judge(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    judge_provider: str,
    judge_secret: str,
    judge_env: dict[str, str],
    status: int,
    refusal: str,
) -> None:
    """The task's own judge reads a Google key, so it is accepted when the job names
    no judge selector and refused beside a named one; Meta is refused either way."""
    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    agent_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "meta",
            "kind": "api_key",
            "label": "muse_agent_key",
            "secret": "meta-key-" + "B7yLd4Rx9Fy3nRx9" * 2,
        },
        headers=headers,
    )
    assert agent_key.status_code == 201, agent_key.text
    judge_key = await client.post(
        "/settings/credentials",
        json={
            "provider": judge_provider,
            "kind": "api_key",
            "label": "judge_key",
            "secret": judge_secret,
        },
        headers=headers,
    )
    assert judge_key.status_code == 201, judge_key.text
    from ge_api.testing import seed_cli_listing

    await seed_cli_listing(
        session,
        agent_key.json()["credential_id"],
        harness="muse-code",
        version="*",
        slugs=[("muse-spark-1.3", list(_MUSE_SPARK_EFFORTS), "high")],
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["muse-code"],
            "models": ["meta/muse-spark-1.3"],
            "agent_options": {"reasoning_effort": "high"},
            "credential_id": agent_key.json()["credential_id"],
            "env": judge_env,
            "judge_credential_id": judge_key.json()["credential_id"],
        },
        headers=headers,
    )

    assert response.status_code == status, response.text
    if status == 409:
        assert refusal in response.json()["detail"]
    else:
        job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
        assert job is not None
        assert job.credential_for(CredentialRole.JUDGE) == UUID(
            judge_key.json()["credential_id"]
        )


#: Pairs a registry row stores with no row serving the judge surface; Google's key
#: also judges with no selector (`_TASK_JUDGE_PAIR`), so it is not run-only.
_PAIRS_WITHOUT_JUDGE_SURFACE = sorted(
    {
        (row.credential_provider, kind)
        for row in MODEL_PROVIDERS.values()
        for kind in row.credential_kinds
    }
    - {
        (row.credential_provider, kind)
        for row in MODEL_PROVIDERS.values()
        if row.serves(ModelSurface.JUDGE)
        for kind in row.credential_kinds
    },
    key=lambda pair: (pair[0].value, pair[1].value),
)


#: The login files `agent login` and `grok login` write; every API key is a bare string.
_SIGN_INS = {
    (CredentialProvider.CURSOR, CredentialKind.OAUTH_SUBSCRIPTION): (
        '{"accessToken":"header.payload.signature","refreshToken":"refresh.payload.sig"}'
    ),
    (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION): _grok_session(),
    (CredentialProvider.META, CredentialKind.OAUTH_SUBSCRIPTION): _MUSE_LOGIN,
}


#: The one pair the task's own LiteLLM judge reads, so it judges with no selector.
_TASK_JUDGE_PAIR = (CredentialProvider.GOOGLE, CredentialKind.API_KEY)


async def _register_pair(
    session: AsyncSession,
    secret_store,
    user_id: str,
    pair: tuple[CredentialProvider, CredentialKind],
) -> UserCredential:
    """Store a credential of this provider and kind in the shape production writes."""
    return await register_credential(
        session,
        secret_store,
        user_id=user_id,
        provider=pair[0],
        kind=pair[1],
        label="run_only",
        secret=_SIGN_INS.get(pair, "key-" + "Zq7Wm2p" * 6),
        salt=SALT,
    )


@pytest.mark.parametrize(
    "pair", _PAIRS_WITHOUT_JUDGE_SURFACE, ids=lambda pair: "-".join(map(str, pair))
)
async def test_a_pair_with_no_judge_surface_cannot_judge_beside_a_named_selector(
    session: AsyncSession, users: dict[str, str], secret_store, pair
) -> None:
    """Every provider and kind the registry serves only as an agent route is
    refused in the judge role beside a named judge, and still runs an agent."""
    assert (
        CredentialProvider.META,
        CredentialKind.API_KEY,
    ) in _PAIRS_WITHOUT_JUDGE_SURFACE
    assert _TASK_JUDGE_PAIR in _PAIRS_WITHOUT_JUDGE_SURFACE
    stored = await _register_pair(session, secret_store, users["contributor"], pair)
    refusal = (
        "can judge only when the job names no judge selector; pick a judge-capable "
        "credential or start a new run without REWARDKIT_JUDGE"
        if pair == _TASK_JUDGE_PAIR
        else "cannot judge this run"
    )
    with pytest.raises(CredentialUnusable, match=refusal):
        await assert_usable_for_run(
            session,
            credential_id=stored.credential_id,
            user_id=users["contributor"],
            role=CredentialRole.JUDGE,
        )
    agent = await assert_usable_for_run(
        session, credential_id=stored.credential_id, user_id=users["contributor"]
    )
    assert agent.credential_id == stored.credential_id


@pytest.mark.parametrize(
    "pair",
    [pair for pair in _PAIRS_WITHOUT_JUDGE_SURFACE if pair != _TASK_JUDGE_PAIR],
    ids=lambda pair: "-".join(map(str, pair)),
)
async def test_only_a_google_key_can_judge_with_no_judge_selector(
    session: AsyncSession, users: dict[str, str], secret_store, pair
) -> None:
    """With no judge selector the task's own judge runs, which reads no Cursor, Meta
    or xAI credential, so those stay refused."""
    stored = await _register_pair(session, secret_store, users["contributor"], pair)
    with pytest.raises(CredentialUnusable, match="cannot judge this run"):
        await assert_usable_for_run(
            session,
            credential_id=stored.credential_id,
            user_id=users["contributor"],
            role=CredentialRole.JUDGE,
            task_default_judge=True,
        )


async def test_a_google_key_can_be_the_judge_credential_with_no_judge_selector(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The task's own LiteLLM judge may read a Google key, so the job is not refused."""
    stored = await _register_pair(
        session, secret_store, users["contributor"], _TASK_JUDGE_PAIR
    )
    judge = await assert_usable_for_run(
        session,
        credential_id=stored.credential_id,
        user_id=users["contributor"],
        role=CredentialRole.JUDGE,
        task_default_judge=True,
    )
    assert judge.credential_id == stored.credential_id


@pytest.mark.parametrize(
    ("selector", "with_quality"),
    [(None, False), (None, True), ("claude-code", False), ("claude-code", True)],
    ids=["no_selector", "no_selector_quality", "named", "named_quality"],
)
async def test_the_gate_takes_a_google_judge_key_only_with_no_judge_selector(
    session: AsyncSession, users: dict[str, str], secret_store, selector, with_quality
) -> None:
    """The gate reads its env for the judge's own check and for the quality check's
    judge selection, so each refuses a Google key beside a named selector."""
    from ge_api.services.gate import enqueue_gate_run
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await _stored_task(session, users)
    google = await _register_pair(
        session, secret_store, users["contributor"], _TASK_JUDGE_PAIR
    )
    claude = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude_code_subscription",
        secret=FAKE_ANTHROPIC_OAUTH,
        salt=SALT,
    )
    enqueue = enqueue_gate_run(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        submitted_by=users["contributor"],
        judge_credential_id=google.credential_id,
        quality_credential_id=claude.credential_id if with_quality else None,
        env={"REWARDKIT_JUDGE": selector} if selector else None,
    )

    if selector:
        with pytest.raises(CredentialUnusable, match="can judge only when the job"):
            await enqueue
    else:
        job = await enqueue
        assert job.credential_for(CredentialRole.JUDGE) == google.credential_id


async def test_the_gate_route_keeps_its_quality_check_beside_a_google_judge_key(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    """The route drops the check's credential when the judge key is refused, so a lost
    `task_default_judge` shows as no quality credential."""
    from ge_api.db.tables import ValidityGateRun

    task = await _stored_task(session, users)
    headers = as_user(users["contributor"])
    claude = await client.post("/settings/credentials", json=_body(), headers=headers)
    google = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": "gemini",
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=headers,
    )
    assert google.status_code == 201, google.text

    response = await client.post(
        f"/tasks/{task.task_id}/gate",
        json={
            "estimated_usd": 0.0,
            "credential_id": claude.json()["credential_id"],
            "judge_credential_id": google.json()["credential_id"],
        },
        headers=headers,
    )

    assert response.status_code == 202, response.text
    run = await session.get(ValidityGateRun, UUID(response.json()["job_id"]))
    assert run is not None
    assert str(run.quality_credential_id) == claude.json()["credential_id"]
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    assert job.credential_for(CredentialRole.JUDGE) == UUID(
        google.json()["credential_id"]
    )


async def test_a_judge_capable_key_is_still_usable_as_the_judge_credential(
    session: AsyncSession, users: dict[str, str], secret_store
) -> None:
    """The judge-role check refuses only providers with no judge route."""
    stored = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="judge_capable",
        secret=FAKE_ANTHROPIC_KEY,
        salt=SALT,
    )
    judge = await assert_usable_for_run(
        session,
        credential_id=stored.credential_id,
        user_id=users["contributor"],
        role=CredentialRole.JUDGE,
    )
    assert judge.credential_id == stored.credential_id
