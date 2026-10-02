"""Listing rows, parsers, the per-version CLI store and the listing run (plan U5).
Fake CLIs replay the bodies recorded live on the main VM on 2026-10-01 (U1)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import tarfile
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from ge_core import cli_listing
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.cli_listing import (
    LISTING_ROWS,
    UnsupportedHost,
    install_release,
    list_anthropic_models,
    list_with_cli,
    model_from_json,
    model_to_json,
    parse_codex_models_json,
    parse_tab_separated,
    pinned_signin,
)
from ge_core.models.credential import CredentialKind
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.pinned_clis import DigestMismatch, PinnedCli, pinned_cli
from ge_core.ports.model_gateway import CatalogUnavailableReason

FIXTURES = Path(__file__).parent / "fixtures" / "cli_listing"
CODEX = LISTING_ROWS["codex"]
AGY = LISTING_ROWS["antigravity-cli"]
CLAUDE = LISTING_ROWS["claude-code"]


def _subscription_auth(refresh_token: str = "rt-seeded") -> str:
    """A ChatGPT-mode `auth.json` with the field layout codex writes."""
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": "id",
                "access_token": "at",
                "refresh_token": refresh_token,
                "account_id": "acct-1",
            },
            "last_refresh": "2026-09-30T00:00:00Z",
        }
    )


def _fake_cli(tmp_path: Path, name: str, listing: str, version: str) -> Path:
    """An executable answering `--version` with `version` and anything else with
    the shell snippet `listing`, run with the row's HOME and env."""
    path = tmp_path / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo {shlex.quote(version)}; exit 0; fi\n'
        f"{listing}\n"
    )
    path.chmod(0o755)
    return path


async def _list(
    row,
    binary: Path,
    tmp_path: Path,
    *,
    secret: str | None,
    kind: CredentialKind = CredentialKind.OAUTH_SUBSCRIPTION,
    **limits,
):
    """List."""
    return await list_with_cli(
        row,
        binary=binary,
        provider=MODEL_PROVIDERS[row.provider_id],
        secret=secret,
        kind=kind,
        home_root=tmp_path / "homes",
        **limits,
    )


# -- parsers ----------------------------------------------------------------


def test_the_recorded_codex_account_listing_parses_to_its_listed_models() -> None:
    """The recorded codex account listing parses to its listed models."""
    body = (FIXTURES / "codex-0.159.3-debug-models-account.json").read_bytes()
    models = parse_codex_models_json(body, MODEL_PROVIDERS["codex"])

    slugs = [m.provider_model_id for m in models]
    assert "gpt-6.1-sol" in slugs
    assert len(slugs) == len(set(slugs))
    sol = next(m for m in models if m.provider_model_id == "gpt-6.1-sol")
    assert sol.display_name == "GPT-6.1-Sol"
    assert sol.default_effort == "low"
    assert set(sol.efforts) <= set(MODEL_PROVIDERS["codex"].effort_values)
    raw = json.loads(body)["models"]
    hidden = {m["slug"] for m in raw if m.get("visibility") != "list"}
    assert hidden and not hidden & set(slugs)


def test_the_recorded_agy_listing_parses_in_cli_order() -> None:
    """The recorded agy listing parses in cli order."""
    body = (FIXTURES / "agy-1.2.14-models.tsv").read_bytes()
    models = parse_tab_separated(body, MODEL_PROVIDERS["agy"])

    assert [m.provider_model_id for m in models][:3] == [
        "gemini-3.8-flash-high",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
    ]
    assert models[0].display_name == "Gemini 3.8 Flash (High)"


def test_a_repeated_agy_slug_is_refused() -> None:
    """A repeated agy slug is refused."""
    body = (FIXTURES / "agy-1.2.14-models.tsv").read_bytes()
    first = body.splitlines(keepends=True)[0]

    with pytest.raises(ValueError, match="repeated"):
        parse_tab_separated(body + first, MODEL_PROVIDERS["agy"])


def test_a_stored_model_round_trips() -> None:
    """A stored model round trips."""
    body = (FIXTURES / "codex-0.159.3-debug-models-account.json").read_bytes()
    model = parse_codex_models_json(body, MODEL_PROVIDERS["codex"])[0]

    assert model_from_json(json.loads(json.dumps(model_to_json(model)))) == model


# -- the listing run --------------------------------------------------------


async def test_agy_lists_with_the_sign_in_seeded_at_its_path(tmp_path) -> None:
    """Agy lists with the sign in seeded at its path."""
    tsv = FIXTURES / "agy-1.2.14-models.tsv"
    binary = _fake_cli(
        tmp_path,
        "agy",
        f'test "$(cat "$HOME/{AGY.signin_file}")" = "tok" || exit 9\n'
        f'test "$AGY_CLI_DISABLE_AUTO_UPDATE" = 1 || exit 8\n'
        f"cat {shlex.quote(str(tsv))}",
        "1.2.14",
    )

    result = await _list(AGY, binary, tmp_path, secret="tok")

    assert result.reason is None
    assert result.reported_version == "1.2.14"
    assert result.models[0].provider_model_id == "gemini-3.8-flash-high"
    assert not list((tmp_path / "homes").iterdir()), "the home is removed"


async def test_a_sign_in_refusal_on_stderr_is_credential_unusable(tmp_path) -> None:
    """A sign-in refusal on stderr is credential unusable."""
    stderr = FIXTURES / "agy-1.2.14-models-signed-out.stderr"
    binary = _fake_cli(
        tmp_path, "agy", f"cat {shlex.quote(str(stderr))} >&2; exit 1", "1.2.14"
    )

    result = await _list(AGY, binary, tmp_path, secret="tok")

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.models == ()


async def test_a_run_past_the_timeout_kills_its_process_group(tmp_path) -> None:
    """A run past the timeout kills its process group."""
    pidfile = tmp_path / "child.pid"
    binary = _fake_cli(
        tmp_path, "agy", f"sleep 30 & echo $! > {pidfile}; wait", "1.2.14"
    )

    result = await _list(AGY, binary, tmp_path, secret="tok", timeout_seconds=0.5)

    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_output_past_the_cap_is_response_too_large(tmp_path) -> None:
    """Output past the cap is response too large."""
    binary = _fake_cli(tmp_path, "agy", "head -c 5000 /dev/zero", "1.2.14")

    result = await _list(AGY, binary, tmp_path, secret="tok", max_output_bytes=1024)

    assert result.reason is CatalogUnavailableReason.RESPONSE_TOO_LARGE


def _codex_listing(*, rotate: str | None, cache: bool = True) -> str:
    """A fake `codex debug models` that prints the recorded account body and, like
    codex, may write `models_cache.json` and rewrite `auth.json`."""
    body = FIXTURES / "codex-0.159.3-debug-models-account.json"
    lines = []
    if cache:
        lines.append('echo {} > "$HOME/.codex/models_cache.json"')
    if rotate is not None:
        rotated = _subscription_auth(rotate)
        lines.append(f'printf %s {shlex.quote(rotated)} > "$HOME/.codex/auth.json"')
    lines.append(f"cat {shlex.quote(str(body))}")
    return "\n".join(lines)


async def test_a_codex_run_that_rotated_its_sign_in_returns_it(tmp_path) -> None:
    """A codex run that rotated its sign-in returns it."""
    binary = _fake_cli(
        tmp_path, "codex", _codex_listing(rotate="rt-new"), "codex-cli 0.159.3"
    )

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is None
    assert result.reported_version == "0.159.3"
    assert result.rotated_signin is not None
    assert json.loads(result.rotated_signin)["tokens"]["refresh_token"] == "rt-new"


async def test_a_codex_run_that_rotated_then_failed_still_returns_the_sign_in(
    tmp_path,
) -> None:
    """Review finding (2026-10-02): the refreshed token was dropped on failure, so
    the vault kept a refresh token the provider had already invalidated."""
    rotate = _codex_listing(rotate="rt-new").rsplit("\n", 1)[0]
    binary = _fake_cli(tmp_path, "codex", f"{rotate}\nexit 1", "codex-cli 0.159.3")

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert result.rotated_signin is not None
    assert json.loads(result.rotated_signin)["tokens"]["refresh_token"] == "rt-new"


async def test_an_unrotated_codex_sign_in_returns_nothing(tmp_path) -> None:
    """An unrotated codex sign in returns nothing."""
    binary = _fake_cli(
        tmp_path, "codex", _codex_listing(rotate=None), "codex-cli 0.159.3"
    )

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is None and result.models
    assert result.rotated_signin is None


async def test_a_codex_subscription_that_wrote_no_cache_is_a_dead_sign_in(
    tmp_path,
) -> None:
    """U1: a dead refresh token exits 0 with the bundled list and no cache file."""
    binary = _fake_cli(
        tmp_path,
        "codex",
        _codex_listing(rotate=None, cache=False),
        "codex-cli 0.159.3",
    )

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.models == ()


async def test_a_codex_api_key_is_seeded_in_auth_json_form(tmp_path) -> None:
    """U1: the key lists as `{"OPENAI_API_KEY": ...}`; the CLI prints the version's
    bundled list for it and writes no cache, which is not a refusal."""
    body = FIXTURES / "codex-0.159.3-debug-models-bundled.json"
    binary = _fake_cli(
        tmp_path,
        "codex",
        'grep -q \'"OPENAI_API_KEY": "sk-test-key"\' "$HOME/.codex/auth.json" '
        f"|| exit 7\ncat {shlex.quote(str(body))}",
        "codex-cli 0.159.3",
    )

    result = await _list(
        CODEX, binary, tmp_path, secret="sk-test-key", kind=CredentialKind.API_KEY
    )

    assert result.reason is None
    assert result.models
    assert result.rotated_signin is None


async def test_a_listing_that_is_not_json_is_an_invalid_response(tmp_path) -> None:
    """A listing that is not JSON is an invalid response."""
    binary = _fake_cli(
        tmp_path,
        "codex",
        'echo {} > "$HOME/.codex/models_cache.json"; echo not-json',
        "codex-cli 0.159.3",
    )

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


# -- the store --------------------------------------------------------------


def _release_archive(tmp_path: Path, member: str, payload: bytes) -> tuple[Path, str]:
    """A gzip tarball holding `payload` at `member`, and its sha512 digest."""
    archive = tmp_path / "release.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return archive, "sha512:" + hashlib.sha512(archive.read_bytes()).hexdigest()


def _copying_fetch(source: Path, calls: list[str]):
    """A fetch that serves `source` for any URL and records each URL in `calls`."""

    def fetch(url: str, dest: Path) -> None:
        """Copy the recorded archive to `dest` and log the URL asked for."""
        calls.append(url)
        dest.write_bytes(source.read_bytes())

    return fetch


@pytest.fixture
def linux_host(monkeypatch):
    """Run the test as if on the linux-x86_64 listing host."""
    monkeypatch.setattr(cli_listing, "current_platform", lambda: "linux-x86_64")


def test_a_verified_release_installs_once_into_its_version_dir(
    tmp_path, linux_host
) -> None:
    """A verified release installs once into its version dir."""
    member = "package/vendor/x86_64-unknown-linux-musl/bin/codex"
    archive, digest = _release_archive(tmp_path, member, b"#!/bin/sh\n")
    artifact = {
        "url": "https://registry.test/codex.tgz",
        "digest": digest,
        "member": member,
    }
    calls: list[str] = []
    fetch = _copying_fetch(archive, calls)

    first = install_release(
        CODEX, version="0.159.3", artifact=artifact, data_dir=tmp_path, fetch=fetch
    )
    again = install_release(
        CODEX, version="0.159.3", artifact=artifact, data_dir=tmp_path, fetch=fetch
    )

    assert first == again == tmp_path / "tools" / "clis" / "codex" / "0.159.3" / "codex"
    assert first.read_bytes() == b"#!/bin/sh\n"
    assert os.access(first, os.X_OK)
    assert calls == ["https://registry.test/codex.tgz"]
    assert not list(first.parent.glob("*.tgz")), "the archive is not kept"


def test_a_wrong_digest_installs_nothing(tmp_path, linux_host) -> None:
    """A wrong digest installs nothing."""
    member = "antigravity"
    archive, _ = _release_archive(tmp_path, member, b"#!/bin/sh\n")
    artifact = {
        "url": "https://github.test/agy.tar.gz",
        "digest": "sha512:" + "0" * 128,
        "member": member,
    }

    with pytest.raises(DigestMismatch):
        install_release(
            AGY,
            version="1.2.14",
            artifact=artifact,
            data_dir=tmp_path,
            fetch=_copying_fetch(archive, []),
        )

    assert not (
        tmp_path / "tools" / "clis" / "antigravity-cli" / "1.2.14" / "agy"
    ).exists()


def test_a_host_the_artifact_does_not_run_on_refuses_before_fetching(
    tmp_path, monkeypatch
) -> None:
    """A host the artifact does not run on refuses before fetching."""
    monkeypatch.setattr(cli_listing, "current_platform", lambda: "darwin-arm64")
    calls: list[str] = []

    with pytest.raises(UnsupportedHost):
        install_release(
            AGY,
            version="1.2.14",
            artifact={
                "url": "https://x.test/a",
                "digest": "sha256:" + "a" * 64,
                "member": "antigravity",
            },
            data_dir=tmp_path,
            fetch=_copying_fetch(tmp_path, calls),
        )

    assert calls == []


@pytest.mark.parametrize("version", ["../0.1.0", "0.1.0/x", "", "1.0;id"])
def test_a_version_that_is_not_a_path_segment_is_refused(
    tmp_path, linux_host, version: str
) -> None:
    """A version that is not a path segment is refused."""
    with pytest.raises(ValueError, match="version"):
        install_release(
            AGY,
            version=version,
            artifact={
                "url": "https://x.test/a",
                "digest": "sha256:" + "a" * 64,
                "member": "antigravity",
            },
            data_dir=tmp_path,
            fetch=_copying_fetch(tmp_path, []),
        )


# -- Claude over Anthropic's models API -------------------------------------


async def test_claude_lists_over_the_models_api_with_the_oauth_headers(
    tmp_path,
) -> None:
    """Claude lists over the models api with the oauth headers."""
    body = (FIXTURES / "anthropic-v1-models-oauth-2026-10-01.json").read_bytes()
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Respond."""
        seen.append(request)
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await list_anthropic_models(
            MODEL_PROVIDERS[CLAUDE.provider_id],
            secret="sk-ant-oat01-test",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            credential_id=uuid4(),
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=http,
        )

    assert result.reason is None
    assert "claude-sonnet-5-5" in {m.provider_model_id for m in result.models}
    assert seen[0].headers["authorization"] == "Bearer sk-ant-oat01-test"
    assert seen[0].headers["anthropic-beta"] == "oauth-2025-04-20"
    assert not CLAUDE.per_version


async def test_a_rejected_anthropic_token_is_credential_unusable(tmp_path) -> None:
    """A rejected anthropic token is credential unusable."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(401))
    ) as http:
        result = await list_anthropic_models(
            MODEL_PROVIDERS[CLAUDE.provider_id],
            secret="sk-ant-oat01-dead",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            credential_id=uuid4(),
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=http,
        )

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


def test_each_row_names_its_provider_row_and_a_listable_release() -> None:
    """Each row names its provider row and a listable release."""
    from ge_core.harbor.harness_releases import harness_release

    for harness, row in LISTING_ROWS.items():
        assert row.harness == harness
        assert MODEL_PROVIDERS[row.provider_id].harness == harness
        release = harness_release(harness)
        if row.per_version and release is not None:
            assert release.artifact is not None


def test_agy_lists_with_the_sign_in_its_pinned_row_states() -> None:
    """Review finding (2026-10-02): agy's sign-in path, refusal and env were stated
    twice; the listing row now reads them from `pinned_clis.toml`."""
    row = LISTING_ROWS["antigravity-cli"]
    pinned = pinned_cli("agy")
    assert pinned is not None
    assert (row.name, row.signin_file, row.signin_refusal, dict(row.env)) == (
        pinned.name,
        pinned.signin_file,
        pinned.signin_refusal,
        dict(pinned.env),
    )
    moved = PinnedCli(
        name="agy",
        version="9.9.9",
        artifacts={},
        signin_file=".agy/token",
        signin_refusal="sign in again",
    )
    assert pinned_signin(moved)["signin_file"] == ".agy/token"
    assert pinned_signin(moved)["signin_refusal"] == "sign in again"
