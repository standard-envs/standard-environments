"""One catalog service over per-provider adapters (ticket 138.A).

Every surface that lists models -- agent roster, judge picker, submit
validation -- reads catalogs from here, in the port's ``ModelCatalog`` shape,
with reasons only from ``CatalogUnavailableReason``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any
from weakref import WeakValueDictionary

import httpx

from ge_core.adapters.provider_http_catalogs import (
    _MAX_CREDENTIAL_CACHE_ENTRIES,
    _SAFETY_CEILING,
    DEFAULT_REFRESH_SECONDS,
    HTTP_CATALOG_ADAPTERS,
    OpenAIModelsCatalog,
)
from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import (
    CODEX_EFFORT_ORDER,
    MODEL_PROVIDERS,
    AccessMode,
    CatalogSource,
    ModelProvider,
    ModelSurface,
)
from ge_core.pinned_clis import child_env, make_home, pinned_cli, sweep_homes
from ge_core.ports.model_gateway import (
    MODEL_LIST_REFRESH_SECONDS,
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCatalogSource,
    ModelCredentialRef,
    ModelGateway,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore

__all__ = [
    "CLI_CATALOG_ADAPTERS",
    "AgyCliCatalog",
    "ClaudeCliCatalog",
    "CodexCliCatalog",
    "CodexModelsCatalog",
    "FrozenProviderCatalog",
    "GatewayCatalogSource",
    "ModelCatalogService",
    "build_model_catalog_service",
    "rank_and_filter_models",
    "unavailable_catalog",
]


def unavailable_catalog(
    provider: ModelProvider, endpoint: str, reason: CatalogUnavailableReason
) -> ModelCatalog:
    """An empty catalog carrying only its reason — the honest absent state."""
    return ModelCatalog(
        provider=provider.credential_provider,
        credential_id=None,
        endpoint=endpoint,
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        observed_at=None,
        fresh_until=None,
        stale_until=None,
        reason=reason,
    )


def _rank(model: CatalogModel, needle: str) -> int:
    """0 exact, 1 prefix, 2 substring -- over id and display name."""
    haystacks = (model.provider_model_id.lower(), model.display_name.lower())
    if any(haystack == needle for haystack in haystacks):
        return 0
    if any(haystack.startswith(needle) for haystack in haystacks):
        return 1
    return 2


def rank_and_filter_models(
    models: Sequence[CatalogModel],
    *,
    query: str | None = None,
    free_only: bool = False,
) -> list[CatalogModel]:
    """Search a retained snapshot (ticket 169): id/display name, exact then
    prefix then substring; ``models`` is expected pre-sorted by id."""
    needle = query.strip().lower() if query else ""
    matched = [
        model
        for model in models
        if (not free_only or model.is_free)
        and (
            not needle
            or needle in model.provider_model_id.lower()
            or needle in model.display_name.lower()
        )
    ]
    if not needle:
        return matched
    return sorted(
        matched, key=lambda model: (_rank(model, needle), model.provider_model_id)
    )


class FrozenProviderCatalog:
    """The provider row's measured enumeration, served as a catalog."""

    def __init__(self, provider: ModelProvider, endpoint: str | None = None) -> None:
        self._provider = provider
        self._endpoint = endpoint or f"{provider.id} (frozen, probed)"

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        del credential, freshness  # a probed record is not credential-scoped
        provider = self._provider
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=None,
            endpoint=self._endpoint,
            freshness=CatalogFreshness.FRESH,
            models=tuple(
                CatalogModel(
                    provider_model_id=model.slug,
                    harbor_model_name=provider.harbor_model_name(model.slug),
                    display_name=model.display_name,
                    efforts=tuple(sorted(model.efforts)),
                )
                for model in provider.frozen_models
            ),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            provider_total=len(provider.frozen_models),
        )


@dataclass
class _CachedCatalog:
    at: float
    catalog: ModelCatalog


class _OutputTooLarge(RuntimeError):
    """A CLI stream or row count past its bound; agy maps it to TOO_LARGE."""


class _SignInRefused(RuntimeError):
    """The CLI refused the seeded sign-in: the caller's credential, not the CLI."""


class _NoHomeRoot(FileNotFoundError):
    """No declared home root was bound, so no CLI may run (never the OS temp dir)."""


def _remove_built_home(build: asyncio.Future[Path]) -> None:
    """Remove the home a cancelled call's build thread finished, sign-in included."""
    if not build.cancelled() and build.exception() is None:
        shutil.rmtree(build.result(), ignore_errors=True)


class _CachedCliCatalog:
    """Single-flight caching and isolated-home runs for local CLI catalogs: each
    call gets a home under a declared root, seeded when its row needs a sign-in."""

    TIMEOUT_SECONDS = 15
    CACHE_TTL_SECONDS = MODEL_LIST_REFRESH_SECONDS
    #: Failures cache briefly — no hammering a broken CLI, and no hiding the
    #: catalog for five minutes after recovery (Devin, PR 101).
    FAILURE_TTL_SECONDS = 15
    MAX_OUTPUT_BYTES = 4 * 1024 * 1024
    #: The command, whose first word names its `pinned_clis.toml` row.
    ARGV: tuple[str, ...] = ()
    ENDPOINT = ""

    def __init__(
        self,
        provider: ModelProvider,
        secret_store: SecretStore | None = None,
        *,
        home_root: Path | None = None,
    ) -> None:
        """A CLI list for `provider`; no `home_root` means it never runs the CLI."""
        self._provider = provider
        self._store = secret_store
        self._home_root = home_root
        self._cli = pinned_cli(self.ARGV[0]) if self.ARGV else None
        # Instance state: the app memoizes one service, and a class-level
        # asyncio.Lock binds to its first event loop (Devin, PR 103).
        self._cache: dict[str, _CachedCatalog] = {}
        self._flights: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._generation = 0

    def bind_runtime(
        self, *, secret_store: SecretStore | None, home_root: Path | None
    ) -> None:
        """Give the catalog the vault and the declared home root the service was
        built with; a value already set by the constructor is kept."""
        self._store = self._store or secret_store
        self._home_root = self._home_root or home_root

    def clear_cache(self) -> None:
        """Drop the cache and outdate any enumeration in flight (Devin, PR 262)."""
        self._generation += 1
        self._cache.clear()

    def _unavailable(
        self, reason: CatalogUnavailableReason, credential: ModelCredentialRef | None
    ) -> ModelCatalog:
        """An empty catalog for `reason`, attributed to the credential that asked."""
        return replace(
            unavailable_catalog(self._provider, self.ENDPOINT, reason),
            credential_id=None if credential is None else credential.credential_id,
        )

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """This CLI's catalog; a CLI whose row needs a sign-in lists only with the
        caller's own vault credential, cached per credential and secret ref."""
        del freshness
        seeded = self._cli is not None and self._cli.signin_file is not None
        if seeded and (
            credential is None
            or credential.kind not in self._provider.catalog_credential_kinds
            or self._store is None
        ):
            return self._unavailable(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE, credential
            )
        # The ref, not just the id: an edited credential keeps its id.
        key = (
            f"{credential.credential_id}:{credential.secret_ref}"
            if seeded and credential is not None
            else ""
        )
        flight = self._flights.setdefault(key, asyncio.Lock())
        async with flight:
            cached = self._cache.get(key)
            if cached is not None:
                ttl = (
                    self.CACHE_TTL_SECONDS
                    if cached.catalog.freshness is CatalogFreshness.FRESH
                    else self.FAILURE_TTL_SECONDS
                )
                if time.monotonic() - cached.at < ttl:
                    return cached.catalog
            generation = self._generation
            catalog = await self._fetch(credential if seeded else None)
            # Stamp AFTER the query so the TTL measures result age, not age
            # plus however long the CLI took to answer.
            if generation == self._generation:
                self._cache.pop(key, None)
                self._cache[key] = _CachedCatalog(at=time.monotonic(), catalog=catalog)
                while len(self._cache) > _MAX_CREDENTIAL_CACHE_ENTRIES:
                    self._cache.pop(next(iter(self._cache)))
            return catalog

    async def list_account_models(
        self,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """One credential's own listing (424): the same call, with that credential."""
        return await self.list_models(credential, freshness)

    async def _fetch(self, credential: ModelCredentialRef | None) -> ModelCatalog:
        """Resolve the credential's secret (seeded CLIs only), then enumerate."""
        if credential is None:
            return await self._enumerate(None)
        assert self._store is not None
        try:
            secret = await self._store.get(credential.secret_ref)
        except SecretNotFound:
            return self._unavailable(
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE, credential
            )
        catalog = await self._enumerate(secret)
        return replace(catalog, credential_id=credential.credential_id)

    async def _enumerate(self, secret: str | None) -> ModelCatalog:
        """This CLI's parsed catalog, run with `secret` seeded when given."""
        raise NotImplementedError

    async def _run(self, secret: str | None) -> bytes:
        """Run `ARGV` in a fresh home under the declared root with only allowlisted
        env; the home and every process in its group are gone when this returns."""
        if self._cli is None or self._home_root is None:
            raise _NoHomeRoot(f"{self.ENDPOINT}: no declared CLI home root")
        # make_home runs `security` on macOS; keep that off the event loop.
        build = asyncio.ensure_future(
            asyncio.to_thread(make_home, self._home_root, self._cli, secret)
        )
        try:
            home = await asyncio.shield(build)
        except asyncio.CancelledError:
            build.add_done_callback(_remove_built_home)  # the thread outlives a cancel
            raise
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.ARGV,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env(self._cli, home),
                cwd=home,
                start_new_session=True,
            )
            if proc.stdout is None or proc.stderr is None:
                raise RuntimeError(f"{self.ENDPOINT} pipes were not created")
            tasks = (
                asyncio.create_task(self._read_bounded(proc.stdout)),
                asyncio.create_task(self._read_bounded(proc.stderr)),
                asyncio.create_task(proc.wait()),
            )
            try:
                stdout, stderr, _ = await asyncio.wait_for(
                    asyncio.gather(*tasks), timeout=self.TIMEOUT_SECONDS
                )
            except (Exception, asyncio.CancelledError):
                # A timeout or a cancelled warm-up must not leave the child running
                # (Devin, PR 99; Codex, PR 391): kill, drain, reap, then re-raise.
                await self._reap(proc, tasks, group=True)
                raise
        finally:
            if proc is not None:
                _kill_group(proc)  # a normal exit can leave a detached descendant
            shutil.rmtree(home, ignore_errors=True)
        if proc.returncode != 0:
            refusal = self._cli.signin_refusal
            if secret is not None and refusal and refusal.encode() in stderr:
                raise _SignInRefused(f"{self.ENDPOINT} refused the sign-in")
            # stderr may carry account identifiers; report the class, not text.
            raise RuntimeError(f"{self.ENDPOINT} did not return a usable catalog")
        return stdout

    async def _reap(
        self, proc: Any, tasks: Sequence[asyncio.Task[Any]], *, group: bool = False
    ) -> None:
        """Kill the child (and its session's group when `group`), drain both pipes
        with fresh bounded readers, then reap (Codex, PR 391 r2/r3)."""
        if group:
            _kill_group(proc)  # a descendant can hold the pipes after the leader exits
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        drains = [
            asyncio.create_task(self._drain(stream))
            for stream in (proc.stdout, proc.stderr)
            if stream is not None
        ]
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*drains, return_exceptions=True), timeout=5
            )
        for drain in drains:
            drain.cancel()
        await asyncio.gather(*drains, return_exceptions=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)

    @staticmethod
    async def _drain(stream: asyncio.StreamReader) -> None:
        while await stream.read(64 * 1024):
            pass

    async def _read_bounded(self, stream: asyncio.StreamReader) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while chunk := await stream.read(
            min(64 * 1024, self.MAX_OUTPUT_BYTES - size + 1)
        ):
            chunks.append(chunk)
            size += len(chunk)
            if size > self.MAX_OUTPUT_BYTES:
                raise _OutputTooLarge("CLI output exceeded the size limit")
        return b"".join(chunks)


def _kill_group(proc: Any) -> None:
    """SIGKILL the session group a CLI was started in; its id stays valid while any
    member lives, so this reaches descendants after the leader has exited."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


class CodexCliCatalog(_CachedCliCatalog):
    """The pinned codex's catalog via ``codex debug models``, run signed out in an
    empty home, so it prints the version's bundled list on every host."""

    ARGV = ("codex", "debug", "models")
    ENDPOINT = "codex debug models"

    async def _enumerate(self, secret: str | None) -> ModelCatalog:
        """Parse the listed, admitted models and their reasoning tiers."""
        del secret  # codex is never seeded: a refresh would rotate the vault token
        provider = self._provider
        try:
            payload = await self._read()
            listed = payload.get("models", [])
            if not isinstance(listed, list):
                listed = []
            models = tuple(
                CatalogModel(
                    provider_model_id=str(item["slug"]),
                    harbor_model_name=provider.harbor_model_name(str(item["slug"])),
                    display_name=str(item.get("display_name") or item["slug"]),
                    efforts=tuple(
                        str(level["effort"])
                        for level in item.get("supported_reasoning_levels", [])
                        if isinstance(level, dict)
                        and level.get("effort") in provider.effort_values
                    ),
                    default_effort=(
                        str(item["default_reasoning_level"])
                        if item.get("default_reasoning_level") in provider.effort_values
                        and any(
                            isinstance(level, dict)
                            and level.get("effort")
                            == item.get("default_reasoning_level")
                            for level in item.get("supported_reasoning_levels", [])
                        )
                        else None
                    ),
                )
                for item in listed
                # Hidden slugs are internal (codex-auto-review, gpt-reserve), and
                # never offer a slug the submit path must refuse.
                if isinstance(item, dict)
                and item.get("visibility") == "list"
                and provider.admits_model(str(item.get("slug", "")))
            )
        except TimeoutError:  # before OSError, its base class
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.PROVIDER_TIMEOUT
            )
        except OSError:  # absent binary, no declared home root, or an unwritable one
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.PROVIDER_UNAVAILABLE
            )
        except (RuntimeError, json.JSONDecodeError, KeyError, ValueError):
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.INVALID_RESPONSE
            )
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=None,
            endpoint=self.ENDPOINT,
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        )

    async def _read(self) -> dict[str, Any]:
        """The CLI's JSON catalog object."""
        parsed = json.loads(await self._run(None))
        if not isinstance(parsed, dict):
            raise ValueError("codex debug models returned a non-object payload")
        return parsed


class AgyCliCatalog(_CachedCliCatalog):
    """The agy account catalog via ``agy models``: one ``slug<TAB>display
    name`` line per model, after a status line the CLI writes to stderr."""

    ARGV = ("agy", "models")
    ENDPOINT = "agy models"
    _LINE = re.compile(r"^([^\t]+)\t(.+)$")

    async def _enumerate(self, secret: str | None) -> ModelCatalog:
        """Parse the models the caller's own sign-in lists."""
        provider = self._provider
        try:
            stdout = await self._read(secret)
            models = tuple(
                CatalogModel(
                    provider_model_id=slug,
                    harbor_model_name=provider.harbor_model_name(slug),
                    display_name=display_name,
                    efforts=tuple(sorted(provider.efforts_for_slug(slug))),
                )
                for slug, display_name in self._parse(stdout)
                if provider.admits_model(slug)
            )
            if not models:
                raise ValueError("agy models returned no admissible model")
        except TimeoutError:  # before OSError, its base class
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.PROVIDER_TIMEOUT
            )
        except OSError:  # absent, unexecutable or otherwise unspawnable binary
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.PROVIDER_UNAVAILABLE
            )
        except _OutputTooLarge:  # before RuntimeError, its base class
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.RESPONSE_TOO_LARGE
            )
        except _SignInRefused:  # before RuntimeError, its base class
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
            )
        except (RuntimeError, ValueError):
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.INVALID_RESPONSE
            )
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=None,
            endpoint=self.ENDPOINT,
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        )

    def _parse(self, stdout: bytes) -> list[tuple[str, str]]:
        """Rows in CLI order; a repeated slug or a count past the shared
        catalog ceiling is a relayed catalog no account has (Codex, PR 470)."""
        rows: list[tuple[str, str]] = []
        seen: set[str] = set()
        for line in stdout.decode().splitlines():
            if not line.strip():
                continue
            match = self._LINE.match(line)
            if match is None:
                raise ValueError("agy models returned an unparseable line")
            if match.group(1) in seen:
                raise ValueError("agy models repeated a slug")
            if len(rows) >= _SAFETY_CEILING:
                raise _OutputTooLarge("agy models exceeded the catalog ceiling")
            seen.add(match.group(1))
            rows.append((match.group(1), match.group(2)))
        return rows

    async def _read(self, secret: str | None) -> bytes:
        """`agy models` stdout, run in a home seeded with `secret`."""
        return await self._run(secret)


class ClaudeCliCatalog(_CachedCliCatalog):
    """The Claude OAuth catalog reported by the CLI's own ``/model`` command."""

    ENDPOINT = "claude /model"
    _AVAILABLE = re.compile(r"Available:\s*(.+?),\s*or a full model ID\.")

    async def _enumerate(self, secret: str | None) -> ModelCatalog:
        """Parse the aliases ``/model`` reports (this class has no pinned row)."""
        del secret
        provider = self._provider
        try:
            payload = await self._read_claude()
            result = next(
                (
                    item.get("result")
                    for item in reversed(payload)
                    if isinstance(item, dict) and isinstance(item.get("result"), str)
                ),
                None,
            )
            match = self._AVAILABLE.search(result or "")
            if match is None:
                raise ValueError("claude /model omitted its available models")
            slugs = tuple(
                slug.strip()
                for slug in match.group(1).split(",")
                if slug.strip() != "default" and provider.admits_model(slug.strip())
            )
            if not slugs:
                raise ValueError("claude /model returned an invalid model alias")
        except OSError:
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.PROVIDER_UNAVAILABLE
            )
        except TimeoutError:
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.PROVIDER_TIMEOUT
            )
        except (RuntimeError, json.JSONDecodeError, ValueError):
            return unavailable_catalog(
                provider, self.ENDPOINT, CatalogUnavailableReason.INVALID_RESPONSE
            )
        models = tuple(
            CatalogModel(
                provider_model_id=slug,
                harbor_model_name=provider.harbor_model_name(slug),
                display_name=slug,
            )
            for slug in slugs
        )
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=None,
            endpoint=self.ENDPOINT,
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        )

    async def _read_claude(self) -> list[Any]:
        proc = await asyncio.create_subprocess_exec(
            "claude",
            "--safe-mode",
            "--print",
            "--output-format",
            "json",
            "/model",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if proc.stdout is None or proc.stderr is None:
            raise RuntimeError("claude /model pipes were not created")
        tasks = (
            asyncio.create_task(self._read_bounded(proc.stdout)),
            asyncio.create_task(self._read_bounded(proc.stderr)),
            asyncio.create_task(proc.wait()),
        )
        try:
            stdout, _, _ = await asyncio.wait_for(
                asyncio.gather(*tasks), timeout=self.TIMEOUT_SECONDS
            )
        except (Exception, asyncio.CancelledError):
            await self._reap(proc, tasks)
            raise
        if proc.returncode != 0:
            raise RuntimeError("claude /model did not return a usable catalog")
        parsed = json.loads(stdout)
        if not isinstance(parsed, list):
            raise ValueError("claude /model returned a non-list payload")
        return parsed


class GatewayCatalogSource:
    """A ``ModelGateway`` served as a catalog source, credential-scoped unless
    the row's own ``catalog_public`` fact says the list endpoint needs none (193)."""

    def __init__(self, provider: ModelProvider, gateway: ModelGateway) -> None:
        self._provider = provider
        self._gateway = gateway

    @property
    def has_platform_key(self) -> bool:
        return self._provider.catalog_public

    def clear_cache(self) -> None:
        clear = getattr(self._gateway, "clear_cache", None)
        if callable(clear):
            clear()

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        if self._provider.catalog_public:
            # 193: one shared anonymous catalog; a caller's key adds nothing.
            return await self._gateway.list_models(None, freshness)
        if credential is None:
            return unavailable_catalog(
                self._provider,
                self._provider.harbor_model_prefix,
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
            )
        return await self._gateway.list_models(credential, freshness)

    async def list_account_models(
        self,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        # 488: the account listing forces the caller's key, public catalog or not.
        return await self._gateway.list_models(credential, freshness)


class ModelCatalogService:
    """Catalogs for every provider row, from that row's adapter."""

    def __init__(
        self,
        sources: Mapping[str, ModelCatalogSource],
        providers: Mapping[str, ModelProvider] = MODEL_PROVIDERS,
    ) -> None:
        self._sources = dict(sources)
        self._providers = dict(providers)

    @property
    def providers(self) -> Mapping[str, ModelProvider]:
        return self._providers

    def providers_for(self, surface: ModelSurface) -> tuple[ModelProvider, ...]:
        return tuple(
            provider
            for provider in self._providers.values()
            if provider.serves(surface)
        )

    def provider_for_harness(self, harness: str) -> ModelProvider | None:
        for provider in self._providers.values():
            if provider.harness == harness and provider.serves(ModelSurface.RUN):
                return provider
        return None

    def has_platform_key(self, provider_id: str) -> bool:
        return bool(getattr(self._sources.get(provider_id), "has_platform_key", False))

    def platform_keyed_provider_ids(self) -> tuple[str, ...]:
        """191: providers whose live catalog the operator's key enumerates."""
        return tuple(pid for pid in self._sources if self.has_platform_key(pid))

    def clear_cache(self, provider_id: str | None = None) -> tuple[str, ...]:
        """ "Refresh now" (191): drop cached catalogs and return the provider ids
        that actually had a cache to drop; sources without one are not listed."""
        if provider_id is None:
            sources = list(self._sources.items())
        elif provider_id in self._sources:
            sources = [(provider_id, self._sources[provider_id])]
        else:
            sources = []
        cleared: list[str] = []
        for pid, source in sources:
            clear = getattr(source, "clear_cache", None)
            if callable(clear):
                clear()
                cleared.append(pid)
        return tuple(cleared)

    async def catalog(
        self,
        provider_id: str,
        *,
        credential: ModelCredentialRef | None = None,
        freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
    ) -> ModelCatalog:
        provider = self._providers.get(provider_id)
        if provider is None:
            raise KeyError(f"no provider row named {provider_id!r}")
        source = self._sources.get(provider_id)
        if source is None:
            return unavailable_catalog(
                provider,
                provider.id,
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
            )
        return await source.list_models(credential, freshness)

    async def account_catalog(
        self,
        provider_id: str,
        *,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement = FreshnessRequirement.ADMISSION_FRESH,
    ) -> ModelCatalog:
        """One credential's own account listing (424): only a source that can
        force the supplied credential over a platform key may answer."""
        provider = self._providers.get(provider_id)
        if provider is None:
            raise KeyError(f"no provider row named {provider_id!r}")
        source = self._sources.get(provider_id)
        list_account = getattr(source, "list_account_models", None)
        if source is None or list_account is None:
            return unavailable_catalog(
                provider,
                provider.id,
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
            )
        result: ModelCatalog = await list_account(credential, freshness)
        return result

    async def catalogs(
        self,
        surface: ModelSurface,
        *,
        credentials: Mapping[str, ModelCredentialRef] | None = None,
        freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
        only: frozenset[str] | None = None,
    ) -> dict[str, ModelCatalog]:
        providers = tuple(
            provider
            for provider in self.providers_for(surface)
            if only is None or provider.id in only
        )
        held = credentials or {}
        results = await asyncio.gather(
            *(
                self.catalog(
                    provider.id,
                    credential=held.get(provider.id),
                    freshness=freshness,
                )
                for provider in providers
            )
        )
        return {
            provider.id: catalog
            for provider, catalog in zip(providers, results, strict=True)
        }


class CodexModelsCatalog(OpenAIModelsCatalog):
    """Codex models from the OpenAI API with the CLI's measured tiers where it
    knows the slug; no API key on the account falls back to the CLI list."""

    _PREFER_SUPPLIED_CREDENTIAL = True
    #: The direct chat filter plus codex's own family (`codex-mini-latest`).
    _CHAT_PREFIXES = (*OpenAIModelsCatalog._CHAT_PREFIXES, "codex-")
    #: `/v1/models` carries no capability field: only these families take a
    #: reasoning effort, so only they get the vocabulary when the CLI has no tiers.
    _REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4", "codex-")

    def __init__(
        self,
        provider: ModelProvider,
        secret_store: SecretStore,
        *,
        refresh_seconds: int = DEFAULT_REFRESH_SECONDS,
        transport: httpx.AsyncClient | None = None,
        platform_key: str | None = None,
        cli_catalog: ModelCatalogSource | None = None,
    ) -> None:
        # The operator OpenAI key is another account: never codex platform
        # coverage, so no credentialless CLI exposure or warm-up (Codex, r3).
        del platform_key
        super().__init__(
            provider,
            secret_store,
            refresh_seconds=refresh_seconds,
            transport=transport,
            platform_key=None,
        )
        self._cli = cli_catalog or CodexCliCatalog(provider)

    def bind_runtime(
        self, *, secret_store: SecretStore | None, home_root: Path | None
    ) -> None:
        """Hand the service's declared CLI home root to the composed CLI list."""
        bind = getattr(self._cli, "bind_runtime", None)
        if callable(bind):
            bind(secret_store=secret_store, home_root=home_root)

    def clear_cache(self) -> None:
        super().clear_cache()
        clear = getattr(self._cli, "clear_cache", None)
        if callable(clear):
            clear()

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        # Only this account's own key enumerates; the operator catalog key is
        # another account and an OAuth-only caller keeps the CLI list (Codex, r2).
        key_supplied = (
            credential is not None
            and credential.kind in self._provider.catalog_credential_kinds
        )
        if not key_supplied:
            return await self._cli.list_models(credential, freshness)
        api = await super().list_models(credential, freshness)
        if api.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE:
            # A rejected key is the caller's problem to see, not to paper over.
            return api
        cli = await self._cli.list_models(credential, freshness)
        if api.freshness is CatalogFreshness.UNAVAILABLE:
            return cli if cli.freshness is CatalogFreshness.FRESH else api
        return self._merge(api, cli)

    def _merge(self, api: ModelCatalog, cli: ModelCatalog) -> ModelCatalog:
        measured = (
            {model.provider_model_id: model for model in cli.models}
            if cli.freshness is CatalogFreshness.FRESH
            else {}
        )
        vocabulary = tuple(
            level
            for level in CODEX_EFFORT_ORDER
            if level in self._provider.effort_values
        )
        # Measured slugs lead in CLI order; the API lists oldest first, so the
        # rest follow newest first.
        listed: list[CatalogModel] = list(measured.values())
        for model in reversed(api.models):
            if model.provider_model_id in measured:
                continue
            reasoning = model.provider_model_id.startswith(self._REASONING_PREFIXES)
            listed.append(replace(model, efforts=vocabulary if reasoning else ()))
        return replace(api, models=tuple(listed), provider_total=len(listed))


#: Live host-CLI enumerators, by provider id. `claude-code` is not here --
#: its catalog is a direct API-key fetch below (ticket 191).
CLI_CATALOG_ADAPTERS: Mapping[str, Callable[[ModelProvider], ModelCatalogSource]] = (
    MappingProxyType({"codex": CodexCliCatalog, "agy": AgyCliCatalog})
)
#: HTTP-backed rows; codex composes the OpenAI list with its CLI tiers (2026-09-14).
DEFAULT_HTTP_CATALOG_ADAPTERS: Mapping[str, Callable[..., ModelCatalogSource]] = (
    MappingProxyType({**HTTP_CATALOG_ADAPTERS, "codex": CodexModelsCatalog})
)


def build_model_catalog_service(
    model_gateway: ModelGateway,
    providers: Mapping[str, ModelProvider] = MODEL_PROVIDERS,
    cli_adapters: Mapping[str, Callable[[ModelProvider], ModelCatalogSource]] = (
        CLI_CATALOG_ADAPTERS
    ),
    *,
    secret_store: SecretStore | None = None,
    http_adapters: Mapping[str, Callable[..., ModelCatalogSource]] = (
        DEFAULT_HTTP_CATALOG_ADAPTERS
    ),
    catalog_refresh_seconds: int = DEFAULT_REFRESH_SECONDS,
    catalog_keys: Mapping[CredentialProvider, str] | None = None,
    cli_home_root: Path | None = None,
) -> ModelCatalogService:
    """One adapter per row: direct provider-key fetch, gateway, live CLI, or the
    frozen enumeration; an `http_adapters` row with no `secret_store` gets none.
    CLI lists run under `cli_home_root` (`Settings.cli_home_root`), none without it."""
    keys = catalog_keys or {}
    if cli_home_root is not None:
        sweep_homes(cli_home_root)
    sources: dict[str, ModelCatalogSource] = {}
    for provider in providers.values():
        http_adapter = http_adapters.get(provider.id)
        if http_adapter is not None and secret_store is not None:
            sources[provider.id] = http_adapter(
                provider,
                secret_store,
                refresh_seconds=catalog_refresh_seconds,
                platform_key=keys.get(provider.credential_provider),
            )
        elif provider.catalog_source is CatalogSource.FROZEN_PROBED:
            sources[provider.id] = FrozenProviderCatalog(provider)
        elif provider.access_mode is AccessMode.API_KEY:
            sources[provider.id] = GatewayCatalogSource(provider, model_gateway)
        else:
            adapter = cli_adapters.get(provider.id)
            if adapter is not None:
                sources[provider.id] = adapter(provider)
        bind = getattr(sources.get(provider.id), "bind_runtime", None)
        if callable(bind):
            bind(secret_store=secret_store, home_root=cli_home_root)
    return ModelCatalogService(sources, providers)
