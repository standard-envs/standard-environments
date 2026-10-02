"""How each CLI lists the models a sign-in can run at a picked version: a row per
CLI, a parser per output format, a per-version store, one bounded run per listing."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID

import httpx

from ge_core.adapters.provider_http_catalogs import (
    _SAFETY_CEILING,
    AnthropicModelsCatalog,
)
from ge_core.models.credential import CredentialKind
from ge_core.models.model_providers import ModelProvider
from ge_core.pinned_clis import (
    Artifact,
    DigestMismatch,
    Fetch,
    PinnedCli,
    child_env,
    current_platform,
    extract_binary,
    https_fetch,
    is_installed,
    make_home,
    pinned_cli,
    verified_archive,
)
from ge_core.ports.model_gateway import CatalogModel, CatalogUnavailableReason
from ge_core.ports.secrets import SecretStore

__all__ = [
    "LISTING_HOST_PLATFORM",
    "LISTING_ROWS",
    "ListingFormat",
    "ListingKind",
    "ListingResult",
    "ListingRow",
    "UnsupportedHost",
    "install_release",
    "list_anthropic_models",
    "list_with_cli",
    "listing_row",
    "model_from_json",
    "model_to_json",
    "parse_codex_models_json",
    "parse_tab_separated",
    "pinned_signin",
    "store_dir",
]

#: The `current_platform()` a release's recorded listing artifact runs on.
LISTING_HOST_PLATFORM = "linux-x86_64"
TIMEOUT_SECONDS = 30.0
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
#: A store path segment: what release rows admit, and nothing that walks out.
_VERSION_SEGMENT = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}")
_TAB_LINE = re.compile(r"^([^\t]+)\t(.+)$")


class UnsupportedHost(RuntimeError):
    """This host cannot run the release's recorded listing artifact."""


class ListingKind(StrEnum):
    """Whether a row lists by running its CLI or by asking the provider's API."""

    CLI = "cli"
    ANTHROPIC_MODELS_API = "anthropic_models_api"


class ListingFormat(StrEnum):
    """The output grammar a CLI listing prints, each with one parser."""

    CODEX_MODELS_JSON = "codex_models_json"
    TAB_SEPARATED = "tab_separated"


@dataclass(frozen=True, slots=True)
class ListingRow:
    """How one harness lists: run its CLI (`argv` after the binary) in a home
    seeded with the sign-in, or ask its provider's models API."""

    harness: str
    #: The `MODEL_PROVIDERS` row whose slugs, efforts and admission apply.
    provider_id: str
    kind: ListingKind
    #: The store's binary name, which is also the home's name.
    name: str = ""
    argv: tuple[str, ...] = ()
    output: ListingFormat | None = None
    #: Where the CLI reads its sign-in under HOME.
    signin_file: str | None = None
    #: An API key is seeded as `{api_key_field: key}` in the sign-in file.
    api_key_field: str | None = None
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: Text on stderr meaning the CLI refused the seeded sign-in.
    signin_refusal: str | None = None
    #: A subscription run that leaves no such file under HOME listed the bundled
    #: catalog because the sign-in is dead (U1, codex 0.159.3: exit 0, no cache).
    account_marker: str | None = None
    #: The JSON path, inside the sign-in file, whose change means the CLI rotated
    #: the sign-in and the vault copy must be replaced.
    rotation_field: tuple[str, ...] = ()
    #: The `--version` output's prefix before the bare version.
    version_prefix: str = ""
    #: False when one list serves every version (an API, not the CLI, lists).
    per_version: bool = True

    def __post_init__(self) -> None:
        """Refuse a CLI row missing the name, argv or output format it runs with."""
        if self.kind is ListingKind.CLI and (
            not self.name or not self.argv or self.output is None
        ):
            raise ValueError(f"{self.harness}: a CLI row needs a name, argv and output")


def pinned_signin(pinned: PinnedCli | None) -> dict[str, Any]:
    """The home facts `pinned_clis.toml` states for a CLI, so a listing row never
    restates them: its name, env, sign-in path and refusal text."""
    if pinned is None:
        raise LookupError("a listing row names a CLI pinned_clis.toml does not pin")
    return {
        "name": pinned.name,
        "env": pinned.env,
        "signin_file": pinned.signin_file,
        "signin_refusal": pinned.signin_refusal,
    }


LISTING_ROWS: Mapping[str, ListingRow] = MappingProxyType(
    {
        row.harness: row
        for row in (
            ListingRow(
                harness="codex",
                provider_id="codex",
                kind=ListingKind.CLI,
                name="codex",
                argv=("debug", "models"),
                output=ListingFormat.CODEX_MODELS_JSON,
                signin_file=".codex/auth.json",
                api_key_field="OPENAI_API_KEY",
                account_marker=".codex/models_cache.json",
                rotation_field=("tokens", "refresh_token"),
                version_prefix="codex-cli ",
            ),
            ListingRow(
                harness="antigravity-cli",
                provider_id="agy",
                kind=ListingKind.CLI,
                argv=("models",),
                output=ListingFormat.TAB_SEPARATED,
                **pinned_signin(pinned_cli("agy")),
            ),
            ListingRow(
                harness="claude-code",
                provider_id="claude-code",
                kind=ListingKind.ANTHROPIC_MODELS_API,
                per_version=False,
            ),
        )
    }
)


def listing_row(harness: str) -> ListingRow | None:
    """The listing row for `harness`, or None when it has none."""
    return LISTING_ROWS.get(harness)


@dataclass(frozen=True, slots=True)
class ListingResult:
    """One listing: the models, or the reason there are none."""

    models: tuple[CatalogModel, ...] = ()
    reason: CatalogUnavailableReason | None = None
    #: The bare version the CLI reported, or None for an API listing.
    reported_version: str | None = None
    #: The sign-in file as the CLI left it, when it rotated the vault's copy.
    rotated_signin: str | None = None


# -- stored models ----------------------------------------------------------


def model_to_json(model: CatalogModel) -> dict[str, Any]:
    """`model` as stored in `user_cli_models.versions`."""
    return {
        "id": model.provider_model_id,
        "harbor_model_name": model.harbor_model_name,
        "display_name": model.display_name,
        "efforts": list(model.efforts),
        "default_effort": model.default_effort,
    }


def model_from_json(stored: Mapping[str, Any]) -> CatalogModel:
    """A stored model back as the catalog shape every reader uses."""
    return CatalogModel(
        provider_model_id=str(stored["id"]),
        harbor_model_name=str(stored["harbor_model_name"]),
        display_name=str(stored["display_name"]),
        efforts=tuple(str(e) for e in stored.get("efforts", ())),
        default_effort=stored.get("default_effort"),
    )


# -- parsers ----------------------------------------------------------------


def parse_codex_models_json(
    stdout: bytes, provider: ModelProvider
) -> tuple[CatalogModel, ...]:
    """`codex debug models`: listed, admitted slugs with their reasoning tiers;
    hidden slugs are internal and never offered."""
    payload = json.loads(stdout)
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise ValueError("codex debug models returned no model list")
    models: list[CatalogModel] = []
    for item in payload["models"]:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = str(item.get("slug", ""))
        if not provider.admits_model(slug):
            continue
        levels = [
            level
            for level in item.get("supported_reasoning_levels", [])
            if isinstance(level, dict)
        ]
        efforts = tuple(
            str(level["effort"])
            for level in levels
            if level.get("effort") in provider.effort_values
        )
        default = item.get("default_reasoning_level")
        models.append(
            CatalogModel(
                provider_model_id=slug,
                harbor_model_name=provider.harbor_model_name(slug),
                display_name=str(item.get("display_name") or slug),
                efforts=efforts,
                default_effort=str(default) if default in efforts else None,
            )
        )
        if len(models) > _SAFETY_CEILING:
            raise OverflowError("codex debug models exceeded the catalog ceiling")
    return tuple(models)


def parse_tab_separated(
    stdout: bytes, provider: ModelProvider
) -> tuple[CatalogModel, ...]:
    """`slug<TAB>display name` lines in CLI order; a repeated slug is a relayed
    catalog no account has, so the whole listing is refused (Codex, PR 470)."""
    models: list[CatalogModel] = []
    seen: set[str] = set()
    for line in stdout.decode().splitlines():
        if not line.strip():
            continue
        match = _TAB_LINE.match(line)
        if match is None:
            raise ValueError("the listing returned an unparseable line")
        slug, display_name = match.groups()
        if slug in seen:
            raise ValueError("the listing repeated a slug")
        if len(seen) >= _SAFETY_CEILING:
            raise OverflowError("the listing exceeded the catalog ceiling")
        seen.add(slug)
        if provider.admits_model(slug):
            models.append(
                CatalogModel(
                    provider_model_id=slug,
                    harbor_model_name=provider.harbor_model_name(slug),
                    display_name=display_name,
                    efforts=tuple(sorted(provider.efforts_for_slug(slug))),
                )
            )
    return tuple(models)


_PARSERS: Mapping[
    ListingFormat, Callable[[bytes, ModelProvider], tuple[CatalogModel, ...]]
] = MappingProxyType(
    {
        ListingFormat.CODEX_MODELS_JSON: parse_codex_models_json,
        ListingFormat.TAB_SEPARATED: parse_tab_separated,
    }
)


# -- the store --------------------------------------------------------------


def store_dir(data_dir: Path, harness: str, version: str) -> Path:
    """Where one release of `harness` lives on the data disk."""
    if not _VERSION_SEGMENT.fullmatch(version):
        raise ValueError(f"{harness}: version {version!r} is not a store path segment")
    return data_dir / "tools" / "clis" / harness / version


def install_release(
    row: ListingRow,
    *,
    version: str,
    artifact: Mapping[str, Any],
    data_dir: Path,
    fetch: Fetch = https_fetch,
) -> Path:
    """`row`'s `version` installed once from its recorded `artifact`, digest-checked;
    a host that cannot run that artifact is refused before anything is fetched."""
    directory = store_dir(data_dir, row.harness, version)
    if current_platform() != LISTING_HOST_PLATFORM:
        raise UnsupportedHost(
            f"{row.harness} {version} lists on {LISTING_HOST_PLATFORM}, "
            f"not {current_platform()}"
        )
    recorded = Artifact(
        url=str(artifact["url"]),
        digest=str(artifact["digest"]),
        member=str(artifact["member"]),
    )
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / row.name
    # Two sweeps on one VM may pick the same version; one installs, one waits.
    with (directory / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if is_installed(binary, recorded):
            return binary
        download = directory / ".download"
        try:
            archive = verified_archive(recorded, download, fetch)
            extract_binary(archive, recorded, binary)
        except DigestMismatch:
            binary.unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(download, ignore_errors=True)
    return binary


# -- the run ----------------------------------------------------------------


class _TooLarge(RuntimeError):
    """A stream past its byte cap."""


@dataclass(frozen=True, slots=True)
class _Exit:
    """A finished bounded run: exit status and the capped stdout and stderr."""

    returncode: int
    stdout: bytes
    stderr: bytes


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the session group the CLI started in, which reaches descendants
    after the leader has exited."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


async def _read_bounded(stream: asyncio.StreamReader, cap: int) -> bytes:
    """All of `stream`, refusing more than `cap` bytes."""
    chunks: list[bytes] = []
    size = 0
    while chunk := await stream.read(min(64 * 1024, cap - size + 1)):
        chunks.append(chunk)
        size += len(chunk)
        if size > cap:
            raise _TooLarge("CLI output exceeded the size limit")
    return b"".join(chunks)


async def _run(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
    cap: int,
) -> _Exit:
    """Run `argv` in its own session; on any exit path the whole group is killed
    and reaped before this returns or raises."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    reads = (
        asyncio.create_task(_read_bounded(proc.stdout, cap)),
        asyncio.create_task(_read_bounded(proc.stderr, cap)),
    )
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await asyncio.gather(*reads)
            await proc.wait()
    finally:
        _kill_group(proc)
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=5)
    assert proc.returncode is not None
    return _Exit(proc.returncode, stdout, stderr)


def _seeded(row: ListingRow, secret: str | None, kind: CredentialKind) -> str | None:
    """The sign-in file's contents for `secret` under `kind`."""
    if secret is None:
        return None
    if kind is CredentialKind.API_KEY and row.api_key_field is not None:
        return json.dumps({row.api_key_field: secret})
    return secret


def _field(text: str, path: Sequence[str]) -> object:
    """The value at `path` in JSON `text`, or None when absent or unparseable."""
    try:
        value: object = json.loads(text)
    except ValueError:
        return None
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _rotated(row: ListingRow, home: Path, seeded: str) -> str | None:
    """The sign-in file as the CLI left it, when its rotation field changed."""
    if not row.rotation_field or row.signin_file is None:
        return None
    path = home / row.signin_file
    if not path.is_file():
        return None
    after = path.read_text(encoding="utf-8")
    before_value = _field(seeded, row.rotation_field)
    after_value = _field(after, row.rotation_field)
    if after_value is None or after_value == before_value:
        return None
    return after


async def list_with_cli(
    row: ListingRow,
    *,
    binary: Path,
    provider: ModelProvider,
    secret: str | None,
    kind: CredentialKind,
    home_root: Path,
    timeout_seconds: float = TIMEOUT_SECONDS,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
) -> ListingResult:
    """List with `binary` in a fresh private home under `home_root`, seeded with
    the sign-in; the home is removed whatever happens. Failures are reasons."""
    seeded = _seeded(row, secret, kind)
    home = make_home(home_root, row, seeded)
    env = child_env(row, home)

    def rotation() -> str | None:
        """The sign-in the CLI rotated during this run, whatever the run's outcome."""
        if seeded is None or kind is not CredentialKind.OAUTH_SUBSCRIPTION:
            return None
        try:
            return _rotated(row, home, seeded)
        except (OSError, UnicodeDecodeError):
            return None

    def failed(reason: CatalogUnavailableReason) -> ListingResult:
        """A failed result that still hands back a sign-in the CLI rotated."""
        return ListingResult(
            reason=reason, reported_version=reported, rotated_signin=rotation()
        )

    reported: str | None = None
    try:
        try:
            version = await _run(
                (str(binary), "--version"),
                env=env,
                cwd=home,
                timeout=timeout_seconds,
                cap=max_output_bytes,
            )
            if version.returncode == 0:
                text = version.stdout.decode(errors="replace").strip()
                reported = text.removeprefix(row.version_prefix).strip() or None
            listed = await _run(
                (str(binary), *row.argv),
                env=env,
                cwd=home,
                timeout=timeout_seconds,
                cap=max_output_bytes,
            )
        except TimeoutError:
            return failed(CatalogUnavailableReason.PROVIDER_TIMEOUT)
        except _TooLarge:
            return failed(CatalogUnavailableReason.RESPONSE_TOO_LARGE)
        except OSError:
            return failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
        if listed.returncode != 0:
            refusal = row.signin_refusal
            if seeded is not None and refusal and refusal.encode() in listed.stderr:
                return failed(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
            # stderr may carry account identifiers; report the class, not text.
            return failed(CatalogUnavailableReason.INVALID_RESPONSE)
        if (
            row.account_marker is not None
            and kind is CredentialKind.OAUTH_SUBSCRIPTION
            and not (home / row.account_marker).is_file()
        ):
            return failed(CatalogUnavailableReason.CREDENTIAL_UNUSABLE)
        assert row.output is not None
        try:
            models = _PARSERS[row.output](listed.stdout, provider)
        except OverflowError:
            return failed(CatalogUnavailableReason.RESPONSE_TOO_LARGE)
        except (ValueError, UnicodeDecodeError, KeyError):
            return failed(CatalogUnavailableReason.INVALID_RESPONSE)
        return ListingResult(
            models=models, reported_version=reported, rotated_signin=rotation()
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def list_anthropic_models(
    provider: ModelProvider,
    *,
    secret: str,
    kind: CredentialKind,
    credential_id: UUID,
    secret_store: SecretStore,
    http: httpx.AsyncClient,
) -> ListingResult:
    """Claude's list from Anthropic's models API with the sign-in, uncached."""
    catalog = await AnthropicModelsCatalog(
        provider, secret_store, transport=http
    ).list_with_secret(secret, kind, credential_id=credential_id)
    return ListingResult(models=catalog.models, reason=catalog.reason)
