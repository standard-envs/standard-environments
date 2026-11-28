"""How each CLI lists the models a sign-in can run at a picked version: a row per
CLI, a parser per output format, a per-version store, one bounded run per listing."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID

import httpx

from ge_core.adapters.provider_http_catalogs import (
    _SAFETY_CEILING,
    http_catalog_adapter,
    normalize_context_windows,
)
from ge_core.models.credential import CredentialKind
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    CatalogSource,
    ModelProvider,
)
from ge_core.pinned_clis import (
    PinnedCli,
    child_env,
    make_home,
    pinned_cli,
    plain_file,
)
from ge_core.ports.model_gateway import (
    CatalogModel,
    CatalogUnavailableReason,
    ModelPrice,
)
from ge_core.ports.secrets import SecretStore

__all__ = [
    "LISTING_ROWS",
    "ListingCause",
    "ListingFormat",
    "ListingKind",
    "ListingResult",
    "ListingRow",
    "baked_binary",
    "baked_version",
    "list_models_api",
    "list_with_cli",
    "listing_provider_id",
    "listing_row",
    "model_from_json",
    "model_to_json",
    "parse_codex_models_json",
    "parse_cursor_models",
    "parse_tab_separated",
    "pinned_signin",
]

TIMEOUT_SECONDS = 30.0
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
#: A sign-in file the CLI leaves past this size is not read back as a rotation.
MAX_SIGNIN_BYTES = 64 * 1024
_TAB_LINE = re.compile(r"^([^\t]+)\t(.+)$")


class ListingKind(StrEnum):
    """Whether a row lists by running its CLI or by asking the provider's API."""

    CLI = "cli"
    #: The provider row's own `/models` adapter (`http_catalog_adapter`), signed in.
    MODELS_API = "models_api"


class ListingFormat(StrEnum):
    """The output grammar a CLI listing prints, each with one parser."""

    CODEX_MODELS_JSON = "codex_models_json"
    TAB_SEPARATED = "tab_separated"
    CURSOR_MODELS = "cursor_models"


class ListingCause(StrEnum):
    """Which of the five checks that write `credential_unusable` (2026-11-17) wrote
    it, or that the CLI exited non-zero; other reasons carry no cause."""

    #: The CLI exited 0 without writing the account marker, so it printed its
    #: built-in list.
    ACCOUNT_LIST_FAILED = "account_list_failed"
    #: The CLI's stderr contained the row's sign-in or API-key refusal text.
    SIGNIN_REFUSED = "signin_refused"
    #: The provider's models API refused the sign-in (HTTP 401 or 403), or the sign-in
    #: lacks the key that API takes and none was sent (a Muse file with no api_key).
    PROVIDER_REFUSED = "provider_refused"
    #: The refresh before the listing was refused by the token endpoint, or found
    #: the sign-in revoked or replaced while it ran.
    REFRESH_REFUSED = "refresh_refused"
    #: The listing's own read found the sign-in revoked after the sweep chose it, or
    #: the refresh or that read found no secret in the vault at its live `secret_ref`.
    SIGNIN_MISSING = "signin_missing"
    #: The CLI exited non-zero without either of the row's refusal texts.
    CLI_FAILED = "cli_failed"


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
    #: An API key is this environment variable, not a field of the sign-in file.
    api_key_env: str | None = None
    #: An oauth login's access token is this environment variable.
    auth_token_env: str | None = None
    #: The JSON field of the login file that `auth_token_env` carries.
    auth_token_field: str | None = None
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: Text on stderr meaning the CLI refused the seeded sign-in.
    signin_refusal: str | None = None
    #: Text on stderr meaning an API key was refused. Checked with or without a file.
    api_key_refusal: str | None = None
    #: How long one CLI invocation may run. The shared cap is `TIMEOUT_SECONDS`.
    timeout_seconds: float = TIMEOUT_SECONDS
    #: A subscription run that leaves no such file under HOME listed the bundled
    #: catalog because the sign-in is dead (U1, codex 0.159.3: exit 0, no cache).
    #: Reviewed (PR 625): the image bakes each CLI's newest release at build
    #: (`baked_clis.py`, layer 6), so the toml's 0.159.2 pin never runs in production.
    account_marker: str | None = None
    #: The JSON path, inside the sign-in file, whose change means the CLI rotated
    #: the sign-in and the vault copy must be replaced.
    rotation_field: tuple[str, ...] = ()
    #: The JSON path naming the account a sign-in belongs to; a rotation must keep it.
    identity_field: tuple[str, ...] = ()
    #: The `--version` output's prefix before the bare version.
    version_prefix: str = ""
    #: False when one list serves every version (an API, not the CLI, lists).
    per_version: bool = True
    #: True when each key lists on its own, since keys of one provider can see
    #: different models; False when one list serves all of a kind's sign-ins.
    per_credential: bool = False

    def __post_init__(self) -> None:
        """Refuse a CLI row missing what it runs with, or half an auth-token pair."""
        if self.kind is ListingKind.CLI and (
            not self.name or not self.argv or self.output is None
        ):
            raise ValueError(f"{self.harness}: a CLI row needs a name, argv and output")
        if bool(self.auth_token_env) != bool(self.auth_token_field):
            raise ValueError(f"{self.harness}: an auth token needs its env and field")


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
                argv=("debug", "models"),
                output=ListingFormat.CODEX_MODELS_JSON,
                api_key_field="OPENAI_API_KEY",
                account_marker=".codex/models_cache.json",
                rotation_field=("tokens", "refresh_token"),
                identity_field=("tokens", "account_id"),
                version_prefix="codex-cli ",
                **pinned_signin(pinned_cli("codex")),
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
                kind=ListingKind.MODELS_API,
                per_version=False,
            ),
            ListingRow(
                harness="grok-build",
                provider_id="grok",
                kind=ListingKind.MODELS_API,
                per_version=False,
            ),
            ListingRow(
                harness="muse-code",
                provider_id="muse",
                kind=ListingKind.MODELS_API,
                per_version=False,
                per_credential=True,
            ),
            ListingRow(
                harness="cursor-cli",
                provider_id="cursor",
                kind=ListingKind.CLI,
                argv=("models",),
                output=ListingFormat.CURSOR_MODELS,
                api_key_env="CURSOR_API_KEY",
                # Measured 2026-11-17: a fresh home needs CURSOR_AUTH_TOKEN or
                # CURSOR_API_KEY. "Authentication required" is the refusal.
                auth_token_env="CURSOR_AUTH_TOKEN",
                auth_token_field="accessToken",
                api_key_refusal="API key is invalid",
                # 2026-11-17: a fresh-home `agent models` took 31.33s, so the
                # shared 30s cap stored provider_timeout before any models.
                timeout_seconds=90,
                # The account's list, not the binary's: one stored list per sign-in.
                per_version=False,
                **pinned_signin(pinned_cli("cursor")),
            ),
            # Direct API-key groups derive from non-public LIVE_ENUMERATED rows;
            # openrouter is catalog_public and uses the shared platform_catalogs row.
            *(
                ListingRow(
                    harness=provider.id,
                    provider_id=provider.id,
                    kind=ListingKind.MODELS_API,
                    per_version=False,
                    per_credential=True,
                )
                for provider in MODEL_PROVIDERS.values()
                if provider.catalog_source is CatalogSource.LIVE_ENUMERATED
                and provider.catalog_credential_kinds
                and not provider.catalog_public
            ),
        )
    }
)


def listing_provider_id(provider: ModelProvider) -> str:
    """The provider row key used for its shared listing group."""
    return provider.harness or provider.id


def listing_row(harness: str) -> ListingRow | None:
    """The listing row for `harness`, or None when it has none."""
    return LISTING_ROWS.get(harness)


@dataclass(frozen=True, slots=True)
class ListingResult:
    """One listing: the models, or the reason there are none."""

    models: tuple[CatalogModel, ...] = ()
    reason: CatalogUnavailableReason | None = None
    #: Which check wrote `reason`, when more than one check can write it.
    cause: ListingCause | None = None
    #: The listing run's exit status, or None when no CLI run finished.
    exit_status: int | None = None
    #: The bare version the CLI reported, or None for an API listing.
    reported_version: str | None = None
    #: The sign-in file as the CLI left it, when it rotated the vault's copy.
    rotated_signin: str | None = None


# -- stored models ----------------------------------------------------------

_OPTIONAL_PRICE_CHARGES = (
    "request_usd",
    "image_usd",
    "web_search_usd",
    "internal_reasoning_usd",
    "input_cache_read_usd_per_token",
    "input_cache_write_usd_per_token",
)


def _price_to_json(price: ModelPrice) -> dict[str, Any]:
    """`price` as JSON strings so JSONB round-trips all 18 fractional digits."""
    row: dict[str, Any] = {
        "input_usd_per_token": str(price.input_usd_per_token),
        "output_usd_per_token": str(price.output_usd_per_token),
        "observed_at": price.observed_at.isoformat(),
    }
    for name in _OPTIONAL_PRICE_CHARGES:
        if (value := getattr(price, name)) is not None:
            row[name] = str(value)
    return row


def _optional_decimal(stored: Mapping[str, Any], key: str) -> Decimal | None:
    """The optional `Decimal` stored at `key`, or `None` when absent."""
    value = stored.get(key)
    return None if value is None else Decimal(str(value))


def _price_from_json(stored: Mapping[str, Any]) -> ModelPrice:
    """A stored price dict back as a `ModelPrice`."""
    return ModelPrice(
        input_usd_per_token=Decimal(str(stored["input_usd_per_token"])),
        output_usd_per_token=Decimal(str(stored["output_usd_per_token"])),
        observed_at=datetime.fromisoformat(str(stored["observed_at"])),
        request_usd=_optional_decimal(stored, "request_usd"),
        image_usd=_optional_decimal(stored, "image_usd"),
        web_search_usd=_optional_decimal(stored, "web_search_usd"),
        internal_reasoning_usd=_optional_decimal(stored, "internal_reasoning_usd"),
        input_cache_read_usd_per_token=_optional_decimal(
            stored, "input_cache_read_usd_per_token"
        ),
        input_cache_write_usd_per_token=_optional_decimal(
            stored, "input_cache_write_usd_per_token"
        ),
    )


def model_to_json(model: CatalogModel) -> dict[str, Any]:
    """`model` as stored in `user_cli_models.versions`; optional API fields appear only
    when set so CLI entries keep their existing shape."""
    row: dict[str, Any] = {
        "id": model.provider_model_id,
        "harbor_model_name": model.harbor_model_name,
        "display_name": model.display_name,
        "efforts": list(model.efforts),
        "default_effort": model.default_effort,
        "context_length": model.context_length,
        "context_windows": list(model.context_windows),
    }
    for name in ("input_modalities", "output_modalities", "supported_parameters"):
        if values := getattr(model, name):
            row[name] = list(values)
    if model.price is not None:
        row["price"] = _price_to_json(model.price)
    if model.availability_reason is not None:
        row["availability_reason"] = model.availability_reason.value
    if model.provider is not None:
        row["provider"] = model.provider
    if model.vendor is not None:
        row["vendor"] = model.vendor
    return row


def model_from_json(stored: Mapping[str, Any]) -> CatalogModel:
    """A stored model back as the catalog shape every reader uses."""
    reason = stored.get("availability_reason")
    price = stored.get("price")
    return CatalogModel(
        provider_model_id=str(stored["id"]),
        harbor_model_name=str(stored["harbor_model_name"]),
        display_name=str(stored["display_name"]),
        efforts=tuple(str(e) for e in stored.get("efforts", ())),
        default_effort=stored.get("default_effort"),
        context_length=stored.get("context_length"),
        context_windows=normalize_context_windows(stored.get("context_windows", ())),
        input_modalities=tuple(str(m) for m in stored.get("input_modalities", ())),
        output_modalities=tuple(str(m) for m in stored.get("output_modalities", ())),
        supported_parameters=tuple(
            str(p) for p in stored.get("supported_parameters", ())
        ),
        price=None if price is None else _price_from_json(price),
        availability_reason=(
            None if reason is None else CatalogUnavailableReason(str(reason))
        ),
        provider=stored.get("provider"),
        vendor=stored.get("vendor"),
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
        slug = item.get("slug")
        if not isinstance(slug, str) or not provider.admits_model(slug):
            continue
        raw_levels = item.get("supported_reasoning_levels")
        levels = [
            level
            for level in (raw_levels if isinstance(raw_levels, list) else ())
            if isinstance(level, dict)
        ]
        efforts = tuple(
            str(level["effort"])
            for level in levels
            if isinstance(level.get("effort"), str)
            and level["effort"] in provider.effort_values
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
    """`slug<TAB>display name` lines in CLI order, a tier-suffixed row's slugs folded
    into one base each; a repeated slug is refused whole (Codex, PR 470)."""
    suffix = (
        re.compile(provider.effort_suffix_pattern)
        if provider.effort_suffix_pattern is not None
        else None
    )
    bases: dict[str, tuple[str, list[str]]] = {}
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
        if not provider.admits_model(slug):
            continue
        tier = suffix.search(slug) if suffix is not None else None
        base = slug[: tier.start()] if tier else slug
        if tier:
            # "Gemini 3.8 Flash (High)" names the base "Gemini 3.8 Flash".
            display_name = re.sub(
                rf"\s*\({re.escape(tier.group(1))}\)\s*$", "", display_name, flags=re.I
            )
        tiers = bases.setdefault(base, (display_name, []))[1]
        if tier:
            tiers.append(tier.group(1))
    return tuple(
        CatalogModel(
            provider_model_id=base,
            harbor_model_name=provider.harbor_model_name(base),
            display_name=display_name,
            efforts=(
                tuple(tiers)
                if suffix is not None
                else tuple(sorted(provider.efforts_for_slug(base)))
            ),
        )
        for base, (display_name, tiers) in bases.items()
    )


_CURSOR_LINE = re.compile(r"^(\S+) - (.+)$")


def parse_cursor_models(
    stdout: bytes, provider: ModelProvider
) -> tuple[CatalogModel, ...]:
    """`agent models`: `id - display` lines, header and tip skipped, order kept."""
    models: list[CatalogModel] = []
    seen: set[str] = set()
    for raw in stdout.decode().splitlines():
        line = raw.strip()
        if not line or line == "Available models" or line.startswith("Tip:"):
            continue
        match = _CURSOR_LINE.match(line)
        if match is None:
            raise ValueError("the listing returned an unparseable line")
        slug, display_name = match.groups()
        if slug in seen:
            raise ValueError("the listing repeated a slug")
        # Review (2026-11-17), shown invalid: this is the existing shared
        # catalog ceiling, the same check parse_tab_separated already applies.
        if len(seen) >= _SAFETY_CEILING:
            raise OverflowError("the listing exceeded the catalog ceiling")
        seen.add(slug)
        if not provider.admits_model(slug):
            continue
        models.append(
            CatalogModel(
                provider_model_id=slug,
                harbor_model_name=provider.harbor_model_name(slug),
                display_name=display_name.strip(),
            )
        )
    return tuple(models)


_PARSERS: Mapping[
    ListingFormat, Callable[[bytes, ModelProvider], tuple[CatalogModel, ...]]
] = MappingProxyType(
    {
        ListingFormat.CODEX_MODELS_JSON: parse_codex_models_json,
        ListingFormat.TAB_SEPARATED: parse_tab_separated,
        ListingFormat.CURSOR_MODELS: parse_cursor_models,
    }
)


# -- the baked CLI ---------------------------------------------------------


def baked_binary(row: ListingRow) -> Path | None:
    """The CLI for `row` on `PATH`, or None when this worker host has none."""
    found = shutil.which(row.name)
    return Path(found) if found else None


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


async def _drain(stream: asyncio.StreamReader) -> None:
    """Read `stream` to EOF, discarding it, so a killed CLI's pipe can close."""
    while await stream.read(64 * 1024):
        pass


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
        # A capped reader leaves its pipe paused; drain both so the exit is seen
        drains = [
            asyncio.create_task(_drain(stream)) for stream in (proc.stdout, proc.stderr)
        ]
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*drains, return_exceptions=True), timeout=5
            )
        for drain in drains:
            drain.cancel()
        await asyncio.gather(*drains, return_exceptions=True)
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=5)
    assert proc.returncode is not None
    return _Exit(proc.returncode, stdout, stderr)


def _access_token(
    row: ListingRow, secret: str | None, kind: CredentialKind
) -> tuple[str, str] | None:
    """The env var and access token, when this row lists a login that way."""
    if (
        secret is None
        or kind is not CredentialKind.OAUTH_SUBSCRIPTION
        or not row.auth_token_env
        or not row.auth_token_field
    ):
        return None
    try:
        document = json.loads(secret)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return None
    token = document.get(row.auth_token_field) if isinstance(document, dict) else None
    if not isinstance(token, str) or not token:
        return None
    return row.auth_token_env, token


def _seeded(row: ListingRow, secret: str | None, kind: CredentialKind) -> str | None:
    """The sign-in file's contents for `secret` under `kind`."""
    if secret is None:
        return None
    if kind is CredentialKind.API_KEY and row.api_key_env:
        return None
    if kind is CredentialKind.API_KEY and row.api_key_field is not None:
        # Reviewed (PR 625): with a key codex prints its bundled list, unchecked; the
        # principal keeps keys listing through the CLI beside subscriptions
        # (2026-10-02), and a dead key surfaces at launch, not here.
        return json.dumps({row.api_key_field: secret})
    return secret


def _field(text: str, path: Sequence[str]) -> object:
    """The value at `path` in JSON `text`, or None when absent or unparseable."""
    try:
        value: object = json.loads(text)
    except (ValueError, RecursionError):
        return None
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def rotated_signin(row: ListingRow, home: Path, seeded: str) -> str | None:
    """The sign-in file as the CLI left it in *home*, when it is a rotation of
    *seeded* (`rotation_of`); a link, an oversized or an unreadable file is None."""
    if not row.rotation_field or row.signin_file is None:
        return None
    path = home / row.signin_file
    try:
        if not plain_file(home, path) or path.lstat().st_size > MAX_SIGNIN_BYTES:
            return None
        return rotation_of(row, seeded, path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None  # an unreadable handback is no rotation


def rotation_of(row: ListingRow, seeded: str, after: str) -> str | None:
    """*after* when it rotates *seeded*: a new non-empty token at the row's rotation
    field, for the same account when the row names one; None otherwise."""
    if not row.rotation_field or len(after.encode()) > MAX_SIGNIN_BYTES:
        return None
    before_value = _field(seeded, row.rotation_field)
    after_value = _field(after, row.rotation_field)
    # Only a new non-empty token string may replace the vault copy
    if (
        not isinstance(after_value, str)
        or not after_value
        or after_value == before_value
    ):
        return None
    # Review note: the account field is the file's own claim, not a verified identity.
    # A plugin's agent that could forge it already holds the real refresh token (an
    # accepted exposure), so a forged file adds no reach; at worst the owner signs in
    # again. Size cap and a new refresh token keep listing's own rule.
    # Review (PR 827), shown invalid: the changed- and missing-account cases are tested,
    # test_plugin_exec's test_a_sign_in_without_a_new_refresh_token_is_not_handed_back.
    if row.identity_field:
        account = _field(seeded, row.identity_field)
        if not account or _field(after, row.identity_field) != account:
            return None
    return after


async def _version(
    row: ListingRow,
    binary: Path,
    *,
    env: dict[str, str],
    home: Path,
    timeout: float,
    cap: int,
) -> str | None:
    """What `binary --version` reports less the row's prefix, the key a listing is
    stored under; None when the probe exits non-zero or prints nothing."""
    version = await _run(
        (str(binary), "--version"), env=env, cwd=home, timeout=timeout, cap=cap
    )
    if version.returncode != 0:
        return None
    text = version.stdout.decode(errors="replace").strip()
    return text.removeprefix(row.version_prefix).strip() or None


async def baked_version(
    row: ListingRow, *, binary: Path, home_root: Path
) -> str | None:
    """The version `binary` reports from an empty private home under `home_root`,
    the key its listing is stored under; None when the probe fails."""
    try:
        home = make_home(home_root, row)
    except OSError:
        return None
    try:
        return await _version(
            row,
            binary,
            env=child_env(row, home),
            home=home,
            timeout=TIMEOUT_SECONDS,
            cap=MAX_OUTPUT_BYTES,
        )
    except (TimeoutError, _TooLarge, OSError):
        return None
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def list_with_cli(
    row: ListingRow,
    *,
    binary: Path,
    provider: ModelProvider,
    secret: str | None,
    kind: CredentialKind,
    home_root: Path,
    timeout_seconds: float | None = None,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
) -> ListingResult:
    """List with `binary` in a fresh private home under `home_root`, seeded with
    the sign-in; the home is removed whatever happens. Failures are reasons."""
    seeded = _seeded(row, secret, kind)
    # A caller-supplied cap covers both calls. Otherwise `--version` keeps the
    # shared cap and only the list uses the row's, so a hang is not two of them.
    version_timeout = TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    timeout = row.timeout_seconds if timeout_seconds is None else timeout_seconds
    try:
        home = make_home(home_root, row, seeded)
    except OSError:
        return ListingResult(reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
    env = child_env(row, home)
    if secret and kind is CredentialKind.API_KEY and row.api_key_env:
        env[row.api_key_env] = secret
    # The platform does not refresh a Cursor access token; the user signs in again.
    if carried := _access_token(row, secret, kind):
        env[carried[0]] = carried[1]

    def rotation() -> str | None:
        """The sign-in the CLI rotated during this run, whatever the run's outcome."""
        if seeded is None or kind is not CredentialKind.OAUTH_SUBSCRIPTION:
            return None
        return rotated_signin(row, home, seeded)

    def failed(
        reason: CatalogUnavailableReason, cause: ListingCause | None = None
    ) -> ListingResult:
        """A failed result that still hands back a sign-in the CLI rotated."""
        return ListingResult(
            reason=reason,
            cause=cause,
            exit_status=exit_status,
            reported_version=reported,
            rotated_signin=rotation(),
        )

    reported: str | None = None
    exit_status: int | None = None
    try:
        try:
            reported = await _version(
                row,
                binary,
                env=env,
                home=home,
                timeout=version_timeout,
                cap=max_output_bytes,
            )
            listed = await _run(
                (str(binary), *row.argv),
                env=env,
                cwd=home,
                timeout=timeout,
                cap=max_output_bytes,
            )
        except TimeoutError:
            return failed(CatalogUnavailableReason.PROVIDER_TIMEOUT)
        except _TooLarge:
            return failed(CatalogUnavailableReason.RESPONSE_TOO_LARGE)
        except OSError:
            return failed(CatalogUnavailableReason.PROVIDER_UNAVAILABLE)
        exit_status = listed.returncode
        if listed.returncode != 0:
            # stderr may carry account identifiers; report the class, not text.
            blob = listed.stderr
            sign_in = row.signin_refusal
            api_key = row.api_key_refusal
            if (seeded is not None and sign_in and sign_in.encode() in blob) or (
                api_key and api_key.encode() in blob
            ):
                return failed(
                    CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                    ListingCause.SIGNIN_REFUSED,
                )
            return failed(
                CatalogUnavailableReason.INVALID_RESPONSE, ListingCause.CLI_FAILED
            )
        assert row.output is not None
        try:
            models = _PARSERS[row.output](listed.stdout, provider)
        except OverflowError:
            return failed(CatalogUnavailableReason.RESPONSE_TOO_LARGE)
        except (ValueError, UnicodeDecodeError, KeyError, RecursionError):
            return failed(CatalogUnavailableReason.INVALID_RESPONSE)
        if (
            row.account_marker is not None
            and kind is CredentialKind.OAUTH_SUBSCRIPTION
            and not (home / row.account_marker).is_file()
        ):
            return failed(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                ListingCause.ACCOUNT_LIST_FAILED,
            )
        if not models:
            return failed(CatalogUnavailableReason.INVALID_RESPONSE)
        return ListingResult(
            models=models,
            exit_status=exit_status,
            reported_version=reported,
            rotated_signin=rotation(),
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)


async def list_models_api(
    provider: ModelProvider,
    *,
    secret: str,
    kind: CredentialKind,
    credential_id: UUID,
    secret_store: SecretStore,
    http: httpx.AsyncClient,
) -> ListingResult:
    """The row's list from its provider's models API with the sign-in, uncached."""
    adapter = http_catalog_adapter(provider)
    if adapter is None:
        return ListingResult(reason=CatalogUnavailableReason.LISTING_UNSUPPORTED)
    catalog = await adapter(provider, secret_store, transport=http).list_with_secret(
        secret, kind, credential_id=credential_id
    )
    if not catalog.models and catalog.reason is None:
        # An empty 200 would otherwise overwrite the sign-in's last good list
        return ListingResult(reason=CatalogUnavailableReason.INVALID_RESPONSE)
    # Review (2026-11-18), shown invalid: credential_unusable here is a 401 or 403, a
    # grok session `grok_session_entry` cannot parse, which register and replace have
    # refused since grok sign-ins began (#1080), or a Muse sign-in with no api_key
    # (no request sent); the secret is passed in, so no vault read can miss.
    refused = catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    return ListingResult(
        models=catalog.models,
        reason=catalog.reason,
        cause=ListingCause.PROVIDER_REFUSED if refused else None,
    )
