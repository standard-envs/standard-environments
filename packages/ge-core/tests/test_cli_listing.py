"""Listing rows, parsers, the per-version CLI store and the listing run (plan U5).
Fake CLIs replay the bodies recorded live on the main VM on 2026-10-01 (U1)."""

from __future__ import annotations

import asyncio
import json
import shlex
import signal
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from process_support import pid_dead

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core import cli_listing
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.cli_listing import (
    LISTING_ROWS,
    ListingCause,
    ListingKind,
    baked_binary,
    baked_version,
    list_models_api,
    list_with_cli,
    listing_row,
    model_from_json,
    model_to_json,
    parse_codex_models_json,
    parse_cursor_models,
    parse_tab_separated,
    pinned_signin,
)
from ge_core.models.credential import CredentialKind
from ge_core.pinned_clis import PinnedCli, pinned_cli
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


def _fake_cli(
    tmp_path: Path, name: str, listing: str, version: str, *, version_exit: int = 0
) -> Path:
    """An executable answering `--version` with `version`, exiting `version_exit`, and
    anything else with the shell snippet `listing`, run with the row's HOME and env."""
    path = tmp_path / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo {shlex.quote(version)}; '
        f"exit {version_exit}; fi\n"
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
    """The recorded agy listing parses in CLI order, one base per tiered model."""
    body = (FIXTURES / "agy-1.2.14-models.tsv").read_bytes()
    models = parse_tab_separated(body, MODEL_PROVIDERS["agy"])

    assert [m.provider_model_id for m in models][:3] == [
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
    ]
    assert models[0].display_name == "Gemini 3.8 Flash"
    assert models[0].efforts == ("high", "medium", "low")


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
        f'test "$AGY_CLI_DISABLE_AUTO_UPDATE" = true || exit 8\n'
        f"cat {shlex.quote(str(tsv))}",
        "1.2.14",
    )

    result = await _list(AGY, binary, tmp_path, secret="tok")

    assert result.reason is None
    assert result.reported_version == "1.2.14"
    assert result.models[0].provider_model_id == "gemini-3.8-flash"
    assert not list((tmp_path / "homes").iterdir()), "the home is removed"


async def test_a_version_probe_that_exits_non_zero_names_no_release(tmp_path) -> None:
    """Review finding (2026-11-18): a `--version` probe that fails names no release, so
    neither the listing nor the start pass keys a list by what it printed."""
    tsv = FIXTURES / "agy-1.2.14-models.tsv"
    binary = _fake_cli(
        tmp_path,
        "agy",
        f"cat {shlex.quote(str(tsv))}",
        "agy: cannot read its config",
        version_exit=2,
    )

    result = await _list(AGY, binary, tmp_path, secret="tok")
    baked = await baked_version(AGY, binary=binary, home_root=tmp_path / "probe")

    assert (result.reason, result.reported_version) == (None, None)
    assert baked is None


async def test_a_version_probe_that_times_out_names_no_release(
    tmp_path, monkeypatch
) -> None:
    """A `--version` timeout returns None cleanly."""
    monkeypatch.setattr(cli_listing, "TIMEOUT_SECONDS", 0.3)
    binary = tmp_path / "bin" / "slow-agy"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\nsleep 5\n")
    binary.chmod(0o755)

    baked = await baked_version(AGY, binary=binary, home_root=tmp_path / "probe")

    assert baked is None


async def test_a_sign_in_refusal_on_stderr_is_credential_unusable(tmp_path) -> None:
    """A sign-in refusal on stderr is credential unusable."""
    stderr = FIXTURES / "agy-1.2.14-models-signed-out.stderr"
    binary = _fake_cli(
        tmp_path, "agy", f"cat {shlex.quote(str(stderr))} >&2; exit 1", "1.2.14"
    )

    result = await _list(AGY, binary, tmp_path, secret="tok")

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert (result.cause, result.exit_status) == (ListingCause.SIGNIN_REFUSED, 1)
    assert result.models == ()


class _FakeProcess:
    """A child with open pipes that ends, closing them, once its group is killed."""

    def __init__(self, pid: int, stdout: bytes | None = None) -> None:
        """Start already exited with `stdout`, or running when `stdout` is None."""
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode: int | None = None
        self._exited = asyncio.Event()
        if stdout is not None:
            self.exit(0, stdout)

    def exit(self, code: int, stdout: bytes = b"") -> None:
        """End the child: flush its output, close both pipes, release `wait`."""
        self.stdout.feed_data(stdout)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = code
        self._exited.set()

    async def wait(self) -> int:
        """Return the exit status once the child has ended."""
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


# Review (2026-12-09), shown invalid: a real group still dies on a timeout, pinned by
# test_a_chatty_run_past_the_timeout_is_killed_and_reaped (a real `sleep` child, both
# pids checked); this test pins the listing's mapping to PROVIDER_TIMEOUT.
async def test_a_run_past_the_timeout_kills_its_process_group(
    tmp_path, monkeypatch
) -> None:
    """A run past the timeout kills its process group and records no exit status."""
    started: list[tuple[int, tuple[str, ...], dict]] = []
    killed: list[tuple[int, int]] = []
    children: dict[int, _FakeProcess] = {}

    async def spawn(*argv, **kwargs):
        """Answer `--version` at once; leave the listing running until it is killed."""
        probe = argv[-1] == "--version"
        child = _FakeProcess(1000 + len(started), b"1.2.14\n" if probe else None)
        started.append((child.pid, argv, kwargs))
        children[child.pid] = child
        return child

    def killpg(pgid: int, sig: int) -> None:
        """Record the group kill and end its leader, as SIGKILL does."""
        killed.append((pgid, sig))
        if children[pgid].returncode is None:
            children[pgid].exit(-sig)

    monkeypatch.setattr(cli_listing.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(cli_listing.os, "killpg", killpg)

    result = await _list(
        AGY, tmp_path / "bin" / "agy", tmp_path, secret="tok", timeout_seconds=0.05
    )

    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT
    assert result.exit_status is None
    listing_pid, listing_argv, listing_kwargs = started[-1]
    assert listing_argv[-1] != "--version"
    assert listing_kwargs["start_new_session"] is True
    assert (listing_pid, signal.SIGKILL) in killed


async def test_a_chatty_run_past_the_timeout_is_killed_and_reaped(tmp_path) -> None:
    """A CLI still writing at the timeout is killed with its child and reaped promptly,
    not left to the 5 s pipe drain and wait bounds."""
    pidfile = tmp_path / "cli.pid"
    childfile = tmp_path / "child.pid"
    script = (
        f"echo $$ > {pidfile}; sleep 30 & echo $! > {childfile}; "
        "while :; do head -c 20000000 /dev/zero; done"
    )
    started = time.monotonic()

    with pytest.raises(TimeoutError):
        await cli_listing._run(
            ["/bin/sh", "-c", script], env={}, cwd=tmp_path, timeout=0.5
        )

    assert time.monotonic() - started < 4
    assert await pid_dead(int(pidfile.read_text()))
    assert await pid_dead(int(childfile.read_text()))


async def test_a_listing_past_the_old_byte_cap_and_model_ceiling_lists_whole(
    tmp_path,
) -> None:
    """No undated cap (Code rule 12): 4,200 models and about 4.3 MB of output, past the
    old 4 MiB read cap and 4,096-model ceiling, all list."""
    line = "gemini-3.%d-flash-high\tGemini %d " + "x" * 1000 + "\n"
    body = "".join(line % (n, n) for n in range(4200))
    assert len(body) > 4 * 1024 * 1024
    listing = tmp_path / "models.tsv"
    listing.write_text(body)
    binary = _fake_cli(tmp_path, "agy", f"cat {shlex.quote(str(listing))}", "1.2.14")

    result = await _list(AGY, binary, tmp_path, secret="tok")

    assert result.reason is None
    assert len(result.models) == 4200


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
    assert (result.cause, result.exit_status) == (ListingCause.ACCOUNT_LIST_FAILED, 0)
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
    # Exit 0 rules out cli_failed, and the registry has no cause for unparseable output.
    assert (result.cause, result.exit_status) == (None, 0)


# -- the baked CLI ---------------------------------------------------------


def test_listing_runs_the_cli_the_image_baked_on_path(tmp_path, monkeypatch) -> None:
    """Plan revision 2026-10-02: no release is installed at listing time; the
    sweep runs the image's own CLI and records the version it reports."""
    binary = _fake_cli(tmp_path, "agy", "true", "1.2.14")
    monkeypatch.setenv("PATH", str(binary.parent))

    assert baked_binary(AGY) == binary
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert baked_binary(AGY) is None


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
        result = await list_models_api(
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
        result = await list_models_api(
            MODEL_PROVIDERS[CLAUDE.provider_id],
            secret="sk-ant-oat01-dead",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            credential_id=uuid4(),
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=http,
        )

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.cause is ListingCause.PROVIDER_REFUSED


def test_each_row_names_its_provider_row_and_a_listable_release() -> None:
    """Each row names its provider row and a listable release."""
    from ge_core.harbor.harness_releases import harness_release

    for harness, row in LISTING_ROWS.items():
        assert row.harness == harness
        provider = MODEL_PROVIDERS[row.provider_id]
        assert (provider.harness or provider.id) == harness
        release = harness_release(harness)
        if row.per_version and release is not None:
            assert release.artifact is not None
    for api_id in (
        "openai",
        "anthropic",
        "google",
        "deepseek",
        "cheaperinference",
        "openrouter",
    ):
        api_row = listing_row(api_id)
        assert api_row is not None
        assert api_row.kind is ListingKind.MODELS_API
        assert api_row.per_version is False
        assert api_row.per_credential is True


def test_a_stored_model_round_trips_price_modalities_and_today_shape() -> None:
    """Priced API models round-trip whole while today's stored shape still loads."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from ge_core.ports.model_gateway import CatalogModel, ModelPrice

    priced = CatalogModel(
        provider_model_id="claude-fable-5.1",
        harbor_model_name="cheaperinference/claude-fable-5.1",
        display_name="claude-fable-5.1",
        context_length=1_000_000,
        input_modalities=("text", "image"),
        output_modalities=("text",),
        supported_parameters=("reasoning_effort",),
        efforts=("low", "high"),
        default_effort="high",
        availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
        provider="cheaperinference",
        vendor="Anthropic",
        price=ModelPrice(
            input_usd_per_token=Decimal("0.000007"),
            output_usd_per_token=Decimal("0.000035"),
            observed_at=datetime(2026, 11, 18, 12, 0, tzinfo=UTC),
            request_usd=Decimal("0"),
            image_usd=Decimal("0.002"),
            web_search_usd=Decimal("0.01"),
            internal_reasoning_usd=Decimal("0.00001"),
            input_cache_read_usd_per_token=Decimal("0.123456789012345678"),
            input_cache_write_usd_per_token=Decimal("0.0000085"),
        ),
    )
    today_shape = {
        "id": "gpt-6.1-sol",
        "harbor_model_name": "openai/gpt-6.1-sol",
        "display_name": "GPT-6.1-Sol",
        "efforts": ["low", "high"],
        "default_effort": "low",
        "context_length": 400_000,
    }

    assert model_from_json(json.loads(json.dumps(model_to_json(priced)))) == priced
    loaded = model_from_json(today_shape)
    assert loaded.provider_model_id == "gpt-6.1-sol"
    assert loaded.price is None
    assert loaded.input_modalities == ()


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


# -- PR 625 review ----------------------------------------------------------


def test_a_codex_model_with_null_reasoning_levels_lists_without_tiers() -> None:
    """PR 625 review: `supported_reasoning_levels: null` raised TypeError past the
    reasons `list_with_cli` maps, so the request only expired."""
    body = json.dumps(
        {
            "models": [
                {
                    "slug": "gpt-5.4-mini",
                    "visibility": "list",
                    "supported_reasoning_levels": None,
                }
            ]
        }
    ).encode()

    (model,) = parse_codex_models_json(body, MODEL_PROVIDERS["codex"])

    assert (model.provider_model_id, model.efforts) == ("gpt-5.4-mini", ())


async def test_a_listing_with_no_admissible_model_is_an_invalid_response(
    tmp_path,
) -> None:
    """PR 625 review: an empty agy listing recorded as a success replaced the last
    good list; as a failure reason, `record_listing` keeps it."""
    binary = _fake_cli(tmp_path, "agy", "true", "1.2.14")

    result = await _list(AGY, binary, tmp_path, secret="token")

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert result.models == ()


async def test_an_unusable_home_root_is_provider_unavailable(tmp_path) -> None:
    """PR 625 review: a home that could not be made raised OSError before the
    run's own handling, so the request only expired."""
    binary = _fake_cli(tmp_path, "agy", "true", "1.2.14")
    (tmp_path / "homes").write_text("a file where the home root should be")

    result = await _list(AGY, binary, tmp_path, secret="token")

    assert result.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE


async def test_malformed_codex_output_without_a_cache_is_an_invalid_response(
    tmp_path,
) -> None:
    """PR 625 review: schema-drift output with no cache was read as a dead sign-in,
    which replaces the last good list; it parses first now."""
    binary = _fake_cli(tmp_path, "codex", "echo not-json", "codex-cli 0.159.3")

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


async def test_deeply_nested_json_is_an_invalid_response(tmp_path) -> None:
    """PR 625 review: nesting past the parser's recursion limit raised RecursionError
    out of `list_with_cli` instead of returning a failed result."""
    nested = "[" * 20_000 + "]" * 20_000
    binary = _fake_cli(tmp_path, "codex", f"echo '{nested}'", "codex-cli 0.159.3")

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


async def test_a_deeply_nested_sign_in_still_returns_a_failed_result(tmp_path) -> None:
    """The rotation check reads a sign-in nested past the parser's recursion limit as
    unparseable, so the listing still returns its failure reason."""
    nested = "[" * 20_000 + "]" * 20_000
    binary = _fake_cli(tmp_path, "codex", "echo not-json", "codex-cli 0.159.3")

    result = await _list(CODEX, binary, tmp_path, secret=nested)

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


def test_a_codex_effort_that_is_not_a_string_is_skipped() -> None:
    """A reasoning level whose `effort` is an array is schema drift, not a tier."""
    body = json.dumps(
        {
            "models": [
                {
                    "slug": "gpt-5.4-mini",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": ["high"]},
                        {"effort": "low"},
                    ],
                }
            ]
        }
    ).encode()

    (model,) = parse_codex_models_json(body, MODEL_PROVIDERS["codex"])

    assert model.efforts == ("low",)


async def test_an_empty_anthropic_listing_is_an_invalid_response(tmp_path) -> None:
    """A 200 with no models is not a list: it reads `invalid_response`, so the
    sign-in's last good Claude list is kept."""
    empty = httpx.Response(200, json={"data": [], "has_more": False})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: empty)
    ) as http:
        result = await list_models_api(
            MODEL_PROVIDERS[CLAUDE.provider_id],
            secret="sk-ant-oat01-test",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            credential_id=uuid4(),
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=http,
        )

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


def _writes_signin(text: str) -> str:
    """A fake codex listing that leaves `text` as its `auth.json`."""
    body = FIXTURES / "codex-0.159.3-debug-models-account.json"
    return "\n".join(
        [
            'echo {} > "$HOME/.codex/models_cache.json"',
            f'printf %s {shlex.quote(text)} > "$HOME/.codex/auth.json"',
            f"cat {shlex.quote(str(body))}",
        ]
    )


async def test_a_sign_in_whose_token_is_not_a_string_is_not_a_rotation(
    tmp_path,
) -> None:
    """A refresh token rewritten as an object is drift, never a vault replacement."""
    drifted = json.loads(_subscription_auth())
    drifted["tokens"]["refresh_token"] = {"unexpected": True}
    binary = _fake_cli(
        tmp_path, "codex", _writes_signin(json.dumps(drifted)), "codex-cli 0.159.3"
    )

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is None
    assert result.rotated_signin is None


async def test_an_oversized_sign_in_is_not_read_as_a_rotation(tmp_path) -> None:
    """A sign-in file past the size cap is ignored, never read whole."""
    padded = json.loads(_subscription_auth("rt-new"))
    padded["pad"] = "x" * 200_000
    binary = _fake_cli(
        tmp_path, "codex", _writes_signin(json.dumps(padded)), "codex-cli 0.159.3"
    )

    result = await _list(CODEX, binary, tmp_path, secret=_subscription_auth())

    assert result.reason is None
    assert result.rotated_signin is None


def test_a_codex_slug_that_is_not_a_string_is_skipped() -> None:
    """A numeric slug is drift, not a model codex can launch."""
    body = json.dumps(
        {
            "models": [
                {"slug": 123, "visibility": "list"},
                {"slug": "gpt-5.4-mini", "visibility": "list"},
            ]
        }
    ).encode()

    models = parse_codex_models_json(body, MODEL_PROVIDERS["codex"])

    assert [m.provider_model_id for m in models] == ["gpt-5.4-mini"]


def test_a_malformed_agy_line_is_refused() -> None:
    """A line without agy's tab separator is refused, never half-parsed."""
    with pytest.raises(ValueError, match="unparseable"):
        parse_tab_separated(
            b"gemini-3.8-flash-high no tab here\n", MODEL_PROVIDERS["agy"]
        )


def test_an_agy_listing_past_the_old_ceiling_lists_whole() -> None:
    """No undated cap (Code rule 12): 4,097 agy lines all list."""
    body = b"".join(f"gemini-3.{n}-flash-high\tG{n}\n".encode() for n in range(4097))

    models = parse_tab_separated(body, MODEL_PROVIDERS["agy"])

    assert len(models) == 4097


def test_a_cursor_listing_past_the_old_ceiling_lists_whole() -> None:
    """No undated cap (Code rule 12): 4,097 cursor lines all list."""
    body = b"".join(f"composer-{n} - Composer {n}\n".encode() for n in range(4097))

    models = parse_cursor_models(body, MODEL_PROVIDERS["cursor"])

    assert len(models) == 4097


def test_a_codex_listing_past_the_old_ceiling_lists_whole() -> None:
    """No undated cap (Code rule 12): 4,097 listed codex models all list."""
    body = json.dumps(
        {"models": [{"slug": f"gpt-5.{n}", "visibility": "list"} for n in range(4097)]}
    ).encode()

    models = parse_codex_models_json(body, MODEL_PROVIDERS["codex"])

    assert len(models) == 4097


async def test_a_missing_binary_reads_provider_unavailable(tmp_path) -> None:
    """No CLI on the host reads `provider_unavailable` and leaves no home."""
    result = await _list(AGY, tmp_path / "no-such-agy", tmp_path, secret="tok")

    assert result.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert not list((tmp_path / "homes").iterdir())


async def test_a_failure_without_the_refusal_reads_invalid_response(tmp_path) -> None:
    """A crash is not the sign-in's fault, so it is not `credential_unusable`."""
    binary = _fake_cli(tmp_path, "agy", "echo boom >&2; exit 3", "1.2.14")

    result = await _list(AGY, binary, tmp_path, secret="tok")

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert (result.cause, result.exit_status) == (ListingCause.CLI_FAILED, 3)


async def test_the_home_is_removed_after_a_timeout(tmp_path) -> None:
    """Ported from the retired in-process catalog: a sign-in never outlives its run."""
    binary = _fake_cli(tmp_path, "agy", "sleep 30", "1.2.14")

    result = await _list(AGY, binary, tmp_path, secret="tok", timeout_seconds=0.5)

    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT
    assert not list((tmp_path / "homes").iterdir())


async def test_a_cancelled_listing_kills_its_group_and_removes_its_home(
    tmp_path,
) -> None:
    """A worker shutdown mid-listing leaves no CLI running and no sign-in on disk."""
    import asyncio

    pidfile = tmp_path / "child.pid"
    binary = _fake_cli(
        tmp_path, "agy", f"sleep 30 & echo $! > {pidfile}; wait", "1.2.14"
    )

    task = asyncio.create_task(_list(AGY, binary, tmp_path, secret="tok"))
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await pid_dead(int(pidfile.read_text()))
    assert not list((tmp_path / "homes").iterdir())


def test_codex_lists_with_the_sign_in_its_pinned_row_states() -> None:
    """PR 625 review: codex's binary name and sign-in path were stated twice; the
    listing row now reads them from `pinned_clis.toml`, as agy's does."""
    pinned = pinned_cli("codex")
    assert pinned is not None
    assert (CODEX.name, CODEX.signin_file, dict(CODEX.env)) == (
        pinned.name,
        pinned.signin_file,
        dict(pinned.env),
    )


async def test_grok_lists_over_the_chat_proxy_with_the_session_s_access_token(
    tmp_path,
) -> None:
    """A grok session lists through the same models-API row Claude uses."""
    row = listing_row("grok-build")
    assert row is not None and row.kind is ListingKind.MODELS_API
    body = (FIXTURES.parent / "grok-proxy-models-2026-10-19.json").read_bytes()
    session = json.dumps(
        {
            "https://auth.x.ai::b1a00492": {
                "key": "eyJ.access.sig",
                "refresh_token": "rt",
                "oidc_issuer": "https://auth.x.ai",
                "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
            }
        }
    )
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer with the recorded proxy body."""
        seen.append(request)
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await list_models_api(
            MODEL_PROVIDERS[row.provider_id],
            secret=session,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            credential_id=uuid4(),
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=http,
        )

    assert result.reason is None
    assert seen[0].headers["authorization"] == "Bearer eyJ.access.sig"
    assert "grok-4.7" in {m.provider_model_id for m in result.models}


def test_a_stored_listing_keeps_each_model_s_context_length() -> None:
    """The Grok proxy reports a context window; storing the list must not drop it."""
    from ge_core.cli_listing import model_from_json, model_to_json
    from ge_core.ports.model_gateway import CatalogModel

    model = CatalogModel(
        provider_model_id="grok-4.7",
        harbor_model_name="xai/grok-4.7",
        display_name="Grok 4.7",
        context_length=256_000,
        context_windows=(256_000, 500_000),
    )
    restored = model_from_json(model_to_json(model))
    assert restored.context_length == 256_000
    assert restored.context_windows == (256_000, 500_000)
    legacy = {k: v for k, v in model_to_json(model).items() if k != "context_windows"}
    assert model_from_json(legacy).context_windows == ()


# Captured from `agent models` on 2026-11-16 (header, two ids, the closing tip).
_CURSOR_MODELS = """Available models

auto - Auto (default)
grok-4.7-high-fast - Grok 4.7  High Fast
composer-2.5-fast - Composer 2.5 Fast

Tip: use --model <id> (or /model <id> in interactive mode) to switch.
"""


def test_cursor_models_keep_the_printed_id_and_skip_the_header() -> None:
    """Effort is already in the id, so the harbor name is cursor/<id>."""
    from ge_core.cli_listing import parse_cursor_models

    models = parse_cursor_models(_CURSOR_MODELS.encode(), MODEL_PROVIDERS["cursor"])

    assert [model.provider_model_id for model in models] == [
        "auto",
        "grok-4.7-high-fast",
        "composer-2.5-fast",
    ]
    long_id = "a" + "b" * 80
    assert MODEL_PROVIDERS["cursor"].admits_model(long_id)
    assert models[1].harbor_model_name == "cursor/grok-4.7-high-fast"
    assert models[1].display_name == "Grok 4.7  High Fast"
    assert models[0].efforts == ()


def test_a_repeated_cursor_slug_is_refused() -> None:
    """A repeated id is the whole list being wrong, not a model to skip."""
    from ge_core.cli_listing import parse_cursor_models

    with pytest.raises(ValueError, match="repeated"):
        parse_cursor_models(
            b"Available models\nauto - Auto\nauto - Auto again\n",
            MODEL_PROVIDERS["cursor"],
        )


async def test_the_cursor_row_lists_for_ninety_seconds(tmp_path, monkeypatch) -> None:
    """The Cursor row's list waits 90s; its version probe keeps the shared cap."""
    from ge_core import cli_listing

    row = listing_row("cursor-cli")
    assert row is not None
    seen: list[tuple[str, float]] = []
    real = cli_listing._run

    async def spy(argv, **kwargs):
        """Record each invocation's timeout, then run it."""
        seen.append((argv[1], kwargs["timeout"]))
        return await real(argv, **kwargs)

    monkeypatch.setattr(cli_listing, "_run", spy)
    binary = _fake_cli(
        tmp_path,
        "cursor",
        "printf '%s\\n' 'Available models' 'auto - Auto'\n",
        "2026.11.13-eacade1",
    )

    result = await _list(
        row,
        binary,
        tmp_path,
        secret='{"accessToken":"header.payload.sig"}',
    )

    assert result.reason is None
    assert seen == [("--version", cli_listing.TIMEOUT_SECONDS), ("models", 90)]


async def test_a_row_timeout_stops_a_slow_list(tmp_path) -> None:
    """The list uses the row's timeout, so a short one stops a slow CLI."""
    from dataclasses import replace

    row = listing_row("cursor-cli")
    assert row is not None
    binary = _fake_cli(tmp_path, "cursor", "sleep 2\n", "2026.11.13-eacade1")

    result = await _list(
        replace(row, timeout_seconds=0.2),
        binary,
        tmp_path,
        secret='{"accessToken":"header.payload.sig"}',
    )

    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT


async def test_a_cursor_login_lists_with_its_access_token(tmp_path) -> None:
    """A login's access token is CURSOR_AUTH_TOKEN, not another field of the file."""
    row = listing_row("cursor-cli")
    assert row is not None
    seen = tmp_path / "token"
    binary = _fake_cli(
        tmp_path,
        "cursor",
        f'printf %s "$CURSOR_AUTH_TOKEN" > {shlex.quote(str(seen))}\n'
        'test -z "$CURSOR_API_KEY" || exit 1\n'
        "printf '%s\\n' 'Available models' 'auto - Auto'\n",
        "2026.11.13-eacade1",
    )

    result = await _list(
        row,
        binary,
        tmp_path,
        secret='{"accessToken":"header.payload.sig","refreshToken":"other"}',
    )

    assert result.reason is None
    assert seen.read_text() == "header.payload.sig"
    assert result.models[0].provider_model_id == "auto"


async def test_a_rejected_cursor_api_key_is_an_unusable_credential(tmp_path) -> None:
    """A refused API key is an unusable credential, with no sign-in file seeded."""
    row = listing_row("cursor-cli")
    assert row is not None
    binary = _fake_cli(
        tmp_path,
        "cursor",
        "echo 'The provided API key is invalid.' >&2; exit 1\n",
        "2026.11.13-eacade1",
    )

    result = await _list(
        row,
        binary,
        tmp_path,
        secret="not-a-real-cursor-key",
        kind=CredentialKind.API_KEY,
    )

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_cursor_auth_refusal_is_an_unusable_credential(tmp_path) -> None:
    """A fresh home that cannot sign in is not an unreadable catalog."""
    row = listing_row("cursor-cli")
    assert row is not None
    binary = _fake_cli(
        tmp_path,
        "cursor",
        "echo 'Error: Authentication required.' >&2; exit 1\n",
        "2026.11.13-eacade1",
    )

    result = await _list(
        row,
        binary,
        tmp_path,
        secret='{"accessToken":"header.payload.sig"}',
    )

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


def test_an_unparseable_cursor_line_is_refused() -> None:
    """A line that is not an id is not a model and not a header."""
    from ge_core.cli_listing import parse_cursor_models

    with pytest.raises(ValueError, match="unparseable"):
        parse_cursor_models(
            b"Available models\nnot a model line\n", MODEL_PROVIDERS["cursor"]
        )


async def test_muse_lists_each_sign_in_through_the_muse_code_models_api(
    tmp_path,
) -> None:
    """A `muse login` sign-in lists through its row's models API, as grok's does, with
    the four models the CLI's picker shows; one list serves every version."""
    row = listing_row("muse-code")
    assert row is not None and row.kind is ListingKind.MODELS_API
    assert not row.per_version
    body = (FIXTURES.parent / "meta-muse-code-models-2026-11-28.json").read_bytes()
    sign_in = json.dumps(
        {
            "providers": {
                "meta": {
                    "mechanism": "oauth",
                    "access_token": "muse-access-token",
                    "api_key": "muse-listing-key",
                }
            }
        }
    )
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Keep the request and answer with the recorded body."""
        seen.append(request)
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await list_models_api(
            MODEL_PROVIDERS[row.provider_id],
            secret=sign_in,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            credential_id=uuid4(),
            secret_store=LocalFileSecretStore(tmp_path / "vault"),
            http=http,
        )

    assert str(seen[0].url) == "https://api.meta.ai/muse-code/models"
    assert [m.provider_model_id for m in result.models] == [
        "muse-ember-1.0",
        "muse-wonder-1.0",
        "muse-spark-1.3",
        "muse-spark-1.2",
    ]
    assert result.reason is None


def test_rotated_signin_opens_once_with_nofollow_nonblock_and_refuses_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STA-246: `rotated_signin` reads through one `O_NOFOLLOW | O_NONBLOCK` descriptor
    (never pathname `read_text`), refusing FIFOs and symlink swaps without blocking."""
    import os

    from ge_core.cli_listing import rotated_signin

    home = tmp_path / "home"
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True)
    auth = codex_dir / "auth.json"
    seeded = _subscription_auth("rt-old")
    refreshed = _subscription_auth("rt-new")
    auth.write_text(refreshed, encoding="utf-8")

    def forbid_read_text(self: Path, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Fail if `rotated_signin` opens by pathname after checking."""
        raise AssertionError("rotated_signin must not call Path.read_text")

    monkeypatch.setattr(Path, "read_text", forbid_read_text)
    seen_flags: list[int] = []
    real_open = os.open

    def record_open(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """Record flags used when opening the leaf sign-in file."""
        if str(path) == "auth.json" and "dir_fd" in kwargs:
            seen_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", record_open)
    assert rotated_signin(CODEX, home, seeded) == refreshed
    assert len(seen_flags) == 1
    required = os.O_NOFOLLOW | os.O_NONBLOCK
    assert (seen_flags[0] & required) == required

    decoy_dir = tmp_path / "decoy-dir"
    decoy_dir.mkdir()
    (decoy_dir / "auth.json").write_text(
        _subscription_auth("rt-decoy"), encoding="utf-8"
    )
    moved_dir = tmp_path / "moved-codex"
    swap_leaf_flags: list[int] = []
    swapped: list[bool] = []

    def swap_parent_mid_walk(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """Replace `.codex` with a symlink after its `dir_fd` opens."""
        fd = real_open(path, flags, *args, **kwargs)
        if str(path) == ".codex" and "dir_fd" in kwargs and not swapped:
            codex_dir.rename(moved_dir)
            codex_dir.symlink_to(decoy_dir)
            swapped.append(True)
        elif str(path) == "auth.json" and "dir_fd" in kwargs:
            swap_leaf_flags.append(flags)
        return fd

    monkeypatch.setattr(os, "open", swap_parent_mid_walk)
    assert rotated_signin(CODEX, home, seeded) == refreshed
    assert swapped == [True]
    assert len(swap_leaf_flags) == 1
    assert (swap_leaf_flags[0] & required) == required
    monkeypatch.setattr(os, "open", record_open)
    codex_dir.unlink()
    moved_dir.rename(codex_dir)

    auth.unlink()
    os.mkfifo(auth)
    assert rotated_signin(CODEX, home, seeded) is None

    auth.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text(refreshed, encoding="utf-8")
    auth.symlink_to(outside)
    assert rotated_signin(CODEX, home, seeded) is None

    auth.unlink()
    codex_dir.rmdir()
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "auth.json").write_text(refreshed, encoding="utf-8")
    codex_dir.symlink_to(outside_dir)
    assert rotated_signin(CODEX, home, seeded) is None
