from __future__ import annotations

import asyncio
import functools
import json
import os
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from ge_core.adapters import model_catalogs
from ge_core.adapters.model_catalogs import (
    AgyCliCatalog,
    ClaudeCliCatalog,
    CodexCliCatalog,
    CodexModelsCatalog,
    rank_and_filter_models,
)
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelPrice,
)

#: The real `agy models` output, measured against the principal's account on
#: 2026-09-22 (ticket 462) -- 14 rows, `slug<TAB>display name`.
_AGY_MODELS_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures/agy-models-2026-09-22.tsv"
)


class _CompletedProcess:
    def __init__(
        self, stdout: bytes, stderr: bytes = b"", *, returncode: int = 0
    ) -> None:
        self.returncode: int | None = None
        self._exit_code = returncode
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stdout.feed_eof()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()

    async def wait(self) -> int:
        self.returncode = self._exit_code
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


#: Every CLI home in these tests lives under pytest's basetemp, never the OS default.
_ROOT: list[Path] = []


@pytest.fixture(autouse=True)
def _declared_cli_home_root(tmp_path: Path) -> None:
    """This test's declared CLI home root, as production passes `cli_home_root`."""
    _ROOT[:] = [tmp_path / "cli-homes"]


def _declared_root() -> Path:
    """This test's declared CLI home root."""
    return _ROOT[0]


@functools.cache
def _seeded_ref():
    """The Antigravity credential the recorded-output agy tests list with."""
    return _agy_ref("vault/agy-recorded")


def _seeded_agy() -> AgyCliCatalog:
    """agy with a vault holding `_seeded_ref()`'s token and this test's home root."""
    return AgyCliCatalog(
        MODEL_PROVIDERS["agy"],
        _VaultStore({_seeded_ref().secret_ref: _agy_token("recorded")}),
        home_root=_declared_root(),
    )


async def test_codex_catalog_reports_the_models_default_effort(monkeypatch) -> None:
    payload = {
        "models": [
            {
                "slug": "gpt-5.6-sol",
                "display_name": "GPT-5.6 Sol",
                "visibility": "list",
                "default_reasoning_level": "low",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "ultra"},
                    {"effort": "unbounded"},
                ],
            }
        ]
    }

    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(json.dumps(payload).encode())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await CodexCliCatalog(
        MODEL_PROVIDERS["codex"], home_root=_declared_root()
    ).list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.models[0].default_effort == "low"
    assert catalog.models[0].efforts == ("low", "ultra")


async def test_one_unknown_codex_default_does_not_hide_the_other_models(
    monkeypatch,
) -> None:
    payload = {
        "models": [
            {
                "slug": "gpt-5.6-sol",
                "visibility": "list",
                "default_reasoning_level": "unbounded",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "unbounded"},
                ],
            },
            {
                "slug": "gpt-5.4",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                ],
            },
        ]
    }

    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(json.dumps(payload).encode())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await CodexCliCatalog(
        MODEL_PROVIDERS["codex"], home_root=_declared_root()
    ).list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.freshness is CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "gpt-5.6-sol",
        "gpt-5.4",
    ]
    assert catalog.models[0].efforts == ("low",)
    assert catalog.models[0].default_effort is None
    assert catalog.models[1].default_effort == "medium"


async def test_agy_catalog_parses_the_measured_fixture(monkeypatch) -> None:
    fixture = _AGY_MODELS_FIXTURE.read_bytes()

    async def spawn(*args, **kwargs):
        assert args == ("agy", "models")
        del kwargs
        return _CompletedProcess(fixture, stderr=b"Fetching available models...\n")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.FRESH
    rows = [line.split("\t") for line in fixture.decode().splitlines() if line.strip()]
    assert len(rows) == 14
    assert [model.provider_model_id for model in catalog.models] == [
        slug for slug, _ in rows
    ]
    assert [model.display_name for model in catalog.models] == [
        name for _, name in rows
    ]
    assert [model.harbor_model_name for model in catalog.models] == [
        f"antigravity/{slug}" for slug, _ in rows
    ]
    by_slug = {model.provider_model_id: model for model in catalog.models}
    assert by_slug["gemini-3.8-flash-high"].efforts == ("high",)
    assert by_slug["gemini-3.1-pro-low"].efforts == ("low",)


def test_a_slug_with_no_suffix_has_no_effort_and_gpt_oss_has_exactly_medium(
    monkeypatch,
) -> None:
    from ge_core.models.model_shapes import agy_model_efforts

    assert agy_model_efforts("claude-sonnet-4-6") == frozenset()
    assert agy_model_efforts("claude-opus-4-6-thinking") == frozenset()
    assert agy_model_efforts("gpt-oss-120b-medium") == {"medium"}


async def test_agy_catalog_contains_the_new_tier_not_the_retired_one(
    monkeypatch,
) -> None:
    """The whole point of ticket 462: the frozen list carried 3.5, not 3.8."""
    fixture = _AGY_MODELS_FIXTURE.read_bytes()

    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(fixture, stderr=b"Fetching available models...\n")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    slugs = {model.provider_model_id for model in catalog.models}
    assert "gemini-3.8-flash-high" in slugs
    assert "gemini-3.5-flash-high" not in slugs


async def test_agy_catalog_reports_a_nonzero_exit_as_unavailable(monkeypatch) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(b"", stderr=b"not authenticated\n", returncode=1)

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.INVALID_RESPONSE


async def test_agy_catalog_reports_a_malformed_line_as_unavailable(monkeypatch) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(b"gemini-3.8-flash-high no tab here\n")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.INVALID_RESPONSE


async def test_agy_catalog_reports_a_missing_binary_as_unavailable(monkeypatch) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        raise FileNotFoundError("agy")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE


async def test_agy_catalog_reports_an_unspawnable_binary_as_unavailable(
    monkeypatch,
) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        raise PermissionError("agy")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE


async def test_agy_catalog_refuses_a_catalog_past_the_row_ceiling(
    monkeypatch,
) -> None:
    flood = b"".join(
        f"claude-a{index}\tflood {index}\n".encode() for index in range(4097)
    )

    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(flood, stderr=b"")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.RESPONSE_TOO_LARGE


async def test_agy_catalog_reports_oversized_output_as_too_large(monkeypatch) -> None:
    flood = b"gemini-3.8-flash-high\t" + b"x" * AgyCliCatalog.MAX_OUTPUT_BYTES + b"\n"

    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(flood, stderr=b"")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.RESPONSE_TOO_LARGE


async def test_agy_catalog_refuses_a_duplicate_slug(monkeypatch) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(b"claude-a\tone\nclaude-a\ttwo\n", stderr=b"")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.INVALID_RESPONSE


async def test_agy_catalog_reports_a_timeout_as_unavailable(monkeypatch) -> None:
    spawned = asyncio.Event()

    class Process:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            await asyncio.sleep(3600)
            return 0  # pragma: no cover -- the timeout fires first

    process = Process()

    async def spawn(*args, **kwargs):
        del args, kwargs
        spawned.set()
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr(AgyCliCatalog, "TIMEOUT_SECONDS", 0)

    catalog = await _seeded_agy().list_models(
        _seeded_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    await spawned.wait()
    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT


async def test_claude_catalog_reads_every_cli_oauth_model(monkeypatch) -> None:
    payload = [
        {
            "type": "result",
            "result": (
                "Current model: `Fable 5.1`\n"
                "Usage: /model <name>. Available: sonnet, opus, haiku, fable, "
                "best, sonnet[1m], opus[1m], fable[1m], opusplan, default, "
                "or a full model ID."
            ),
        }
    ]

    async def spawn(*args, **kwargs):
        assert args == (
            "claude",
            "--safe-mode",
            "--print",
            "--output-format",
            "json",
            "/model",
        )
        del kwargs
        return _CompletedProcess(json.dumps(payload).encode())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await ClaudeCliCatalog(MODEL_PROVIDERS["claude-code"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "sonnet",
        "opus",
        "haiku",
        "fable",
        "best",
        "sonnet[1m]",
        "opus[1m]",
        "fable[1m]",
        "opusplan",
    ]


@pytest.mark.parametrize("error", [PermissionError("not executable"), OSError("busy")])
async def test_claude_catalog_reports_spawn_os_errors_as_unavailable(
    monkeypatch, error: OSError
) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        raise error

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await ClaudeCliCatalog(MODEL_PROVIDERS["claude-code"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE


async def test_cancelling_claude_catalog_kills_and_reaps_process(monkeypatch) -> None:
    spawned = asyncio.Event()

    class Process:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.killed = False
            self.reaped = False
            self._exited = asyncio.Event()

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self._exited.set()

        async def wait(self) -> int:
            await self._exited.wait()
            self.reaped = True
            return -9

    process = Process()

    async def spawn(*args, **kwargs):
        del args, kwargs
        spawned.set()
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    task = asyncio.create_task(
        ClaudeCliCatalog(MODEL_PROVIDERS["claude-code"]).list_models(
            None, FreshnessRequirement.DISPLAY_ALLOW_STALE
        )
    )
    await spawned.wait()
    await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.killed
    assert process.reaped


@pytest.mark.parametrize("overflowing_stream", ["stdout", "stderr"])
async def test_claude_catalog_bounds_each_output_stream_while_reading(
    monkeypatch, overflowing_stream: str
) -> None:
    class Process:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            getattr(self, overflowing_stream).feed_data(b"12345")
            self.killed = False
            self.reaped = False
            self._exited = asyncio.Event()

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self._exited.set()

        async def wait(self) -> int:
            await self._exited.wait()
            self.reaped = True
            return -9

    process = Process()

    async def spawn(*args, **kwargs):
        del args, kwargs
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr(ClaudeCliCatalog, "MAX_OUTPUT_BYTES", 4)

    catalog = await ClaudeCliCatalog(MODEL_PROVIDERS["claude-code"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert process.killed
    assert process.reaped


async def test_one_unknown_claude_alias_does_not_hide_admitted_models(
    monkeypatch,
) -> None:
    payload = [
        {
            "type": "result",
            "result": (
                "Usage: /model <name>. Available: sonnet, future-model, opus, "
                "or a full model ID."
            ),
        }
    ]

    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(json.dumps(payload).encode())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await ClaudeCliCatalog(MODEL_PROVIDERS["claude-code"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == ["sonnet", "opus"]


_OBSERVED = datetime(2026, 9, 3, tzinfo=UTC)


def _model(
    model_id: str, name: str | None = None, *, price_usd: str | None = "0.000002"
) -> CatalogModel:
    price = (
        ModelPrice(
            input_usd_per_token=Decimal(price_usd),
            output_usd_per_token=Decimal(price_usd),
            observed_at=_OBSERVED,
        )
        if price_usd is not None
        else None
    )
    return CatalogModel(
        provider_model_id=model_id,
        harbor_model_name=f"openrouter/{model_id}",
        display_name=name or model_id,
        price=price,
    )


def test_rank_and_filter_ranks_exact_then_prefix_then_substring() -> None:
    models = [
        _model("acme/ling-flash"),
        _model("acme/flash-ling", "Flash Ling"),
        _model("acme/ling", "Ling"),
    ]

    ranked = rank_and_filter_models(models, query="ling")

    assert [model.provider_model_id for model in ranked] == [
        "acme/ling",
        "acme/flash-ling",
        "acme/ling-flash",
    ]


def test_rank_and_filter_is_case_insensitive_over_id_and_display_name() -> None:
    models = [_model("acme/model-a", "Totally Unrelated")]

    assert rank_and_filter_models(models, query="ACME/MODEL-A")
    assert rank_and_filter_models(models, query="unrelated")
    assert not rank_and_filter_models(models, query="no-match")


def test_rank_and_filter_free_only_keeps_zero_priced_and_drops_the_rest() -> None:
    models = [
        _model("acme/free", price_usd="0"),
        _model("acme/paid", price_usd="0.000002"),
        _model("acme/priceless", price_usd=None),
    ]

    filtered = rank_and_filter_models(models, free_only=True)

    assert [model.provider_model_id for model in filtered] == ["acme/free"]


def test_rank_and_filter_without_a_query_preserves_sorted_order() -> None:
    models = [_model("acme/b"), _model("acme/a"), _model("acme/c")]

    assert [model.provider_model_id for model in rank_and_filter_models(models)] == [
        "acme/b",
        "acme/a",
        "acme/c",
    ]


async def test_cli_refresh_during_an_in_flight_enumeration_forces_a_refetch() -> None:
    """Devin, PR 262: the CLI cache needs the same generation guard as the HTTP one."""
    import asyncio

    from ge_core.adapters.model_catalogs import _CachedCliCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        FreshnessRequirement,
        ModelCatalog,
    )

    release = asyncio.Event()
    calls = 0

    class _Slow(_CachedCliCatalog):
        async def _enumerate(self, secret: str | None) -> ModelCatalog:
            nonlocal calls
            calls += 1
            await release.wait()
            return ModelCatalog(
                provider=self._provider.credential_provider,
                credential_id=None,
                endpoint="fake",
                freshness=CatalogFreshness.FRESH,
                models=(),
                observed_at=None,
                fresh_until=None,
                stale_until=None,
            )

    catalog = _Slow(MODEL_PROVIDERS["codex"])
    first = asyncio.create_task(
        catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.sleep(0)
    catalog.clear_cache()
    release.set()
    await first
    await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert calls == 2


class _SecretStore:
    def __init__(self, secret: str = "sk-oai-live") -> None:
        self._secret = secret

    async def get(self, ref: str) -> str:
        return self._secret

    async def put(self, secret: str) -> str:  # pragma: no cover - unused
        raise NotImplementedError

    async def delete(self, ref: str) -> None:  # pragma: no cover - unused
        raise NotImplementedError


def _openai_key_ref():
    from uuid import uuid4

    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import ModelCredentialRef

    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-admin",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


def _codex_cli(monkeypatch, payload: dict) -> None:
    async def spawn(*args, **kwargs):
        del args, kwargs
        return _CompletedProcess(json.dumps(payload).encode())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)


_CLI_PAYLOAD = {
    "models": [
        {
            "slug": "gpt-6-astra",
            "display_name": "GPT-6 Astra",
            "visibility": "list",
            "default_reasoning_level": "low",
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"}],
        },
        {
            "slug": "gpt-5.5",
            "visibility": "list",
            "default_reasoning_level": "high",
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
        },
    ]
}


async def test_codex_api_catalog_lists_the_api_models_with_cli_tiers(
    monkeypatch,
) -> None:
    """Codex catalog from the OpenAI API (2026-09-14): the key lists the models;
    CLI-measured slugs lead with their tiers, reasoning families without a
    measurement get the vocabulary, other families no tiers; API-only newest first."""
    import httpx

    api = json.dumps(
        {
            "object": "list",
            "data": [
                {"id": "gpt-4.1", "object": "model"},
                {"id": "gpt-5.2", "object": "model"},
                {"id": "text-embedding-3-small", "object": "model"},
                {"id": "gpt-5.5", "object": "model"},
            ],
        }
    ).encode()
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, content=api)

    _codex_cli(monkeypatch, _CLI_PAYLOAD)
    catalog = CodexModelsCatalog(
        MODEL_PROVIDERS["codex"],
        _SecretStore(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        cli_catalog=CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ),
    )

    result = await catalog.list_models(
        _openai_key_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert seen["authorization"] == "Bearer sk-oai-live"
    assert result.freshness is CatalogFreshness.FRESH
    assert result.endpoint == "https://api.openai.com/v1/models"
    by = {model.provider_model_id: model for model in result.models}
    assert list(by) == ["gpt-6-astra", "gpt-5.5", "gpt-5.2", "gpt-4.1"]
    assert (by["gpt-6-astra"].efforts, by["gpt-6-astra"].default_effort) == (
        ("low", "ultra"),
        "low",
    )
    assert (by["gpt-5.5"].efforts, by["gpt-5.5"].default_effort) == (
        ("low", "high"),
        "high",
    )
    assert by["gpt-5.5"].harbor_model_name == "openai/gpt-5.5"
    assert by["gpt-5.2"].efforts == ("low", "medium", "high", "xhigh", "max", "ultra")
    assert by["gpt-5.2"].default_effort is None
    assert by["gpt-4.1"].efforts == ()
    assert result.provider_total == 4


async def test_codex_api_catalog_falls_back_to_the_cli_without_an_api_key(
    monkeypatch,
) -> None:
    """No key on the account: the CLI list is the catalog, endpoint and all."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no key, no API call")

    _codex_cli(monkeypatch, _CLI_PAYLOAD)
    catalog = CodexModelsCatalog(
        MODEL_PROVIDERS["codex"],
        _SecretStore(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        cli_catalog=CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ),
    )

    result = await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert result.freshness is CatalogFreshness.FRESH
    assert result.endpoint == "codex debug models"
    assert [model.provider_model_id for model in result.models] == [
        "gpt-6-astra",
        "gpt-5.5",
    ]


async def test_codex_api_catalog_admits_codex_prefixed_api_models(monkeypatch) -> None:
    """Codex (PR 391): `codex-*` ids are codex models even though the direct
    OpenAI chat catalog excludes them; they list with the reasoning vocabulary."""
    import httpx

    api = json.dumps(
        {"object": "list", "data": [{"id": "codex-mini-latest", "object": "model"}]}
    ).encode()
    _codex_cli(monkeypatch, {"models": []})
    catalog = CodexModelsCatalog(
        MODEL_PROVIDERS["codex"],
        _SecretStore(),
        transport=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=api))
        ),
        cli_catalog=CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ),
    )

    result = await catalog.list_models(
        _openai_key_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert [m.provider_model_id for m in result.models] == ["codex-mini-latest"]
    assert result.models[0].efforts == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    )


async def test_cancelling_codex_catalog_kills_and_reaps_process(monkeypatch) -> None:
    """Codex (PR 391): a cancelled warm-up must not leave the codex CLI running."""
    spawned = asyncio.Event()

    class Process:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.killed = False
            self.reaped = False
            self._exited = asyncio.Event()

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self._exited.set()

        async def wait(self) -> int:
            await self._exited.wait()
            self.reaped = True
            return -9

        async def communicate(
            self,
        ):  # pragma: no cover - the reader must not block here
            await self._exited.wait()
            return b"", b""

    process = Process()

    async def spawn(*args, **kwargs):
        del args, kwargs
        spawned.set()
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    task = asyncio.create_task(
        CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ).list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await spawned.wait()
    await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.killed
    assert process.reaped


def _oauth_ref():
    from uuid import uuid4

    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import ModelCredentialRef

    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-admin",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret_ref="vault/oauth",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_OAUTH,
    )


async def test_codex_api_catalog_ignores_the_operator_key_for_an_oauth_caller(
    monkeypatch,
) -> None:
    """Codex (PR 391 r2): an operator catalog key is not this account's key; an
    OAuth-only caller keeps the CLI list instead of the operator's API models."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("the operator key must not enumerate for this account")

    _codex_cli(monkeypatch, _CLI_PAYLOAD)
    catalog = CodexModelsCatalog(
        MODEL_PROVIDERS["codex"],
        _SecretStore(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        platform_key="sk-operator",
        cli_catalog=CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ),
    )

    result = await catalog.list_models(
        _oauth_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert result.endpoint == "codex debug models"
    assert [m.provider_model_id for m in result.models] == ["gpt-6-astra", "gpt-5.5"]


async def test_codex_api_catalog_keeps_a_rejected_key_unavailable(monkeypatch) -> None:
    """Codex (PR 391 r2): a key `/v1/models` rejects stays CREDENTIAL_UNUSABLE; the
    CLI list must not mask a launch credential that will fail."""
    import httpx

    _codex_cli(monkeypatch, _CLI_PAYLOAD)
    catalog = CodexModelsCatalog(
        MODEL_PROVIDERS["codex"],
        _SecretStore(),
        transport=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(401, content=b"{}"))
        ),
        cli_catalog=CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ),
    )

    result = await catalog.list_models(
        _openai_key_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.models == ()


async def test_codex_composite_never_counts_the_operator_key_as_platform_coverage() -> (
    None
):
    """Codex (PR 391 r3): the operator OpenAI key is another account, so it is not
    codex platform coverage: no credentialless CLI exposure, no startup warm."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service
    from ge_core.models.credential import CredentialProvider

    composite = CodexModelsCatalog(
        MODEL_PROVIDERS["codex"],
        _SecretStore(),
        platform_key="sk-operator",
        cli_catalog=CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ),
    )
    assert composite.has_platform_key is False

    service = build_model_catalog_service(
        object(),
        secret_store=_SecretStore(),
        catalog_keys={CredentialProvider.OPENAI: "sk-operator"},
    )
    assert service.has_platform_key("codex") is False
    assert "codex" not in service.platform_keyed_provider_ids()


async def test_reaping_codex_drains_pipes_the_cancelled_readers_left_full(
    monkeypatch,
) -> None:
    """Codex (PR 391 r3): cancellation kills the readers before `_reap` runs; the
    reaper must drain the pipes itself or `wait()` never sees them disconnect."""
    spawned = asyncio.Event()

    class Process:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.reaped = False

        def kill(self) -> None:
            self.returncode = -9
            # The child dies with unread output still buffered in both pipes.
            self.stdout.feed_data(b"x" * 300_000)
            self.stdout.feed_eof()
            self.stderr.feed_data(b"warn")
            self.stderr.feed_eof()

        async def wait(self) -> int:
            # asyncio resolves exit waiters only once every pipe is disconnected,
            # which for a paused reader means once its buffer has been consumed.
            while not (self.stdout.at_eof() and self.stderr.at_eof()):
                await asyncio.sleep(0.01)
            self.reaped = True
            return -9

    process = Process()

    async def spawn(*args, **kwargs):
        del args, kwargs
        spawned.set()
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    task = asyncio.create_task(
        CodexCliCatalog(
            MODEL_PROVIDERS["codex"], home_root=_declared_root()
        ).list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await spawned.wait()
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.reaped


def test_every_provider_model_list_refreshes_on_one_window() -> None:
    """2026-09-30: direct-API lists were cached 7 days (hiding gpt-6.1) while CLI
    and OpenRouter lists refreshed in 5 minutes; one window now governs all three."""
    from datetime import timedelta

    from ge_core.adapters import direct_openrouter_gateway, provider_http_catalogs
    from ge_core.adapters.model_catalogs import AgyCliCatalog, CodexCliCatalog
    from ge_core.ports.model_gateway import MODEL_LIST_REFRESH_SECONDS

    assert MODEL_LIST_REFRESH_SECONDS == 300
    assert provider_http_catalogs.DEFAULT_REFRESH_SECONDS == MODEL_LIST_REFRESH_SECONDS
    assert CodexCliCatalog.CACHE_TTL_SECONDS == MODEL_LIST_REFRESH_SECONDS
    assert AgyCliCatalog.CACHE_TTL_SECONDS == MODEL_LIST_REFRESH_SECONDS
    assert (
        timedelta(seconds=MODEL_LIST_REFRESH_SECONDS)
        == direct_openrouter_gateway._FRESH
    )


# --- Per-call CLI homes (parity lane C, 2026-09-30) ---------------------------

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
#: agy 1.2.14's stderr with no usable sign-in, recorded from the pinned binary.
_AGY_SIGNIN_STDERR = (
    _FIXTURES / "agy-models-signin-required-1.2.14.stderr"
).read_bytes()
#: `codex debug models` from the pinned 0.159.2 in an empty home: its bundled list.
_CODEX_BUNDLED = (_FIXTURES / "codex-debug-models-0.159.2-bundled.json").read_bytes()


def _agy_token(tag: str) -> str:
    """A vault secret shaped like agy's token file (the blob the vault stores
    verbatim; `reject_wrong_antigravity_token`), with fake values."""
    return json.dumps(
        {
            "token": {
                "access_token": f"fake-access-{tag}",
                "token_type": "Bearer",
                "refresh_token": f"fake-refresh-{tag}",
                "expiry": "2026-09-30T20:00:00Z",
            },
            "auth_method": "fake",
            "id_token": f"fake.id.{tag}",
        }
    )


def _agy_ref(secret_ref: str = "vault/agy-1"):
    """An Antigravity subscription credential ref, as `credential_ref` builds it."""
    from uuid import uuid4

    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
        credential_source_for,
    )
    from ge_core.ports.model_gateway import ModelCredentialRef

    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-admin",
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret_ref=secret_ref,
        health=CredentialHealth.VALID,
        source=credential_source_for(CredentialKind.OAUTH_SUBSCRIPTION),
    )


class _VaultStore:
    """An in-memory vault: known refs resolve, anything else is SecretNotFound."""

    def __init__(self, secrets: dict[str, str]) -> None:
        """Hold `secrets`, keyed by secret ref."""
        self._secrets = secrets

    async def get(self, ref: str) -> str:
        """The secret for `ref`, or `SecretNotFound`."""
        from ge_core.ports.secrets import SecretNotFound

        if ref not in self._secrets:
            raise SecretNotFound(ref)
        return self._secrets[ref]


def _seen_home(kwargs: dict) -> dict:
    """What a spawned CLI would find: its home, the mode, and every file in it."""
    home = Path(kwargs["env"]["HOME"])
    return {
        "home": home,
        "mode": home.stat().st_mode & 0o777,
        "files": {
            str(p.relative_to(home)): (p.read_text(), p.stat().st_mode & 0o777)
            for p in home.rglob("*")
            # agy's macOS home also holds its own throwaway keychain (pinned_clis).
            if p.is_file() and p.relative_to(home).parts[0] != "Library"
        },
        "env": dict(kwargs["env"]),
        "kwargs": kwargs,
    }


async def test_agy_runs_in_a_fresh_0700_home_holding_only_the_callers_token(
    monkeypatch, tmp_path
) -> None:
    """agy sees a 0700 home under the declared root holding only the caller's token."""
    ref, secret = _agy_ref(), _agy_token("one")
    root = tmp_path / "cli-homes"
    seen: list[dict] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        assert args == ("agy", "models")
        seen.append(_seen_home(kwargs))
        return _CompletedProcess(_AGY_MODELS_FIXTURE.read_bytes())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    monkeypatch.setenv("GE_FAKE_SECRET", "never-forwarded")
    monkeypatch.setenv("AGY_AUTH_JSON_PATH", "/somebody/else")

    catalog = await AgyCliCatalog(
        MODEL_PROVIDERS["agy"], _VaultStore({ref.secret_ref: secret}), home_root=root
    ).list_models(ref, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    (call,) = seen
    assert call["home"].parent == root
    assert call["mode"] == 0o700
    assert call["files"] == {
        ".gemini/antigravity-cli/antigravity-oauth-token": (secret, 0o600)
    }
    assert call["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
    assert "GE_FAKE_SECRET" not in call["env"]
    assert "AGY_AUTH_JSON_PATH" not in call["env"]
    assert call["kwargs"]["start_new_session"] is True
    assert not call["home"].exists()
    assert catalog.freshness is CatalogFreshness.FRESH
    assert catalog.credential_id == ref.credential_id


async def test_the_cli_home_is_built_off_the_event_loop(monkeypatch, tmp_path) -> None:
    """make_home runs `security` on macOS, so it must not block the loop thread."""
    ref = _agy_ref()
    loop_thread = threading.get_ident()
    threads: list[int] = []
    real = model_catalogs.make_home

    def make_home(*args, **kwargs):
        """Record the thread, then build the real home."""
        threads.append(threading.get_ident())
        return real(*args, **kwargs)

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        return _CompletedProcess(_AGY_MODELS_FIXTURE.read_bytes())

    monkeypatch.setattr(model_catalogs, "make_home", make_home)
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    await AgyCliCatalog(
        MODEL_PROVIDERS["agy"],
        _VaultStore({ref.secret_ref: _agy_token("one")}),
        home_root=tmp_path / "cli-homes",
    ).list_models(ref, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert threads and threads[0] != loop_thread


async def test_a_cancel_while_the_home_is_built_still_removes_it(
    monkeypatch, tmp_path
) -> None:
    """The build thread outlives a cancel; the home it finishes, token and all, goes."""
    ref = _agy_ref()
    root = tmp_path / "cli-homes"
    started, release = threading.Event(), threading.Event()
    real = model_catalogs.make_home

    def make_home(*args, **kwargs):
        """Block mid-build until the test releases it, then build the real home."""
        started.set()
        release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(model_catalogs, "make_home", make_home)
    task = asyncio.ensure_future(
        AgyCliCatalog(
            MODEL_PROVIDERS["agy"],
            _VaultStore({ref.secret_ref: _agy_token("one")}),
            home_root=root,
        ).list_models(ref, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    for _ in range(200):
        if root.is_dir() and not any(root.iterdir()):
            break
        await asyncio.sleep(0.01)
    assert root.is_dir() and list(root.iterdir()) == []


def _hanging_process():
    """A child that never exits on its own; `kill` is what ends it."""

    class Process:
        """A child that never exits on its own until killed."""

        def __init__(self) -> None:
            """Start alive, unkilled."""
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.killed = False

        def kill(self) -> None:
            """Record the kill and let `wait` return."""
            self.killed = True
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self) -> int:
            """Block until killed, then report the exit code."""
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    return Process()


async def test_agy_home_is_removed_after_a_timeout(monkeypatch, tmp_path) -> None:
    """A timed-out agy is killed and its home, token included, is removed."""
    ref = _agy_ref()
    process = _hanging_process()
    homes: list[Path] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        homes.append(Path(kwargs["env"]["HOME"]))
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr(AgyCliCatalog, "TIMEOUT_SECONDS", 0)

    catalog = await AgyCliCatalog(
        MODEL_PROVIDERS["agy"],
        _VaultStore({ref.secret_ref: _agy_token("one")}),
        home_root=tmp_path / "cli-homes",
    ).list_models(ref, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT
    assert process.killed
    assert homes and not homes[0].exists()


async def test_agy_home_is_removed_when_the_enumeration_is_cancelled(
    monkeypatch, tmp_path
) -> None:
    """A cancelled listing kills agy and removes its home before re-raising."""
    ref = _agy_ref()
    process = _hanging_process()
    spawned = asyncio.Event()
    homes: list[Path] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        homes.append(Path(kwargs["env"]["HOME"]))
        spawned.set()
        return process

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    catalog = AgyCliCatalog(
        MODEL_PROVIDERS["agy"],
        _VaultStore({ref.secret_ref: _agy_token("one")}),
        home_root=tmp_path / "cli-homes",
    )
    task = asyncio.create_task(
        catalog.list_models(ref, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    )
    await spawned.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.killed
    assert not homes[0].exists()


async def test_two_credentials_never_share_an_agy_cache_entry(
    monkeypatch, tmp_path
) -> None:
    """Each credential lists with its own token and caches under its own key."""
    first, second = _agy_ref("vault/agy-1"), _agy_ref("vault/agy-2")
    store = _VaultStore(
        {first.secret_ref: _agy_token("one"), second.secret_ref: _agy_token("two")}
    )
    tokens: list[str] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        (token,) = _seen_home(kwargs)["files"].values()
        tokens.append(json.loads(token[0])["token"]["access_token"])
        return _CompletedProcess(_AGY_MODELS_FIXTURE.read_bytes())

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    catalog = AgyCliCatalog(
        MODEL_PROVIDERS["agy"], store, home_root=tmp_path / "cli-homes"
    )
    fresh = FreshnessRequirement.DISPLAY_ALLOW_STALE

    one = await catalog.list_models(first, fresh)
    two = await catalog.list_models(second, fresh)
    again = await catalog.list_models(first, fresh)

    assert tokens == ["fake-access-one", "fake-access-two"]
    assert (one.credential_id, two.credential_id) == (
        first.credential_id,
        second.credential_id,
    )
    assert again.credential_id == first.credential_id


async def test_agy_without_a_credential_is_unusable_and_never_spawns(
    monkeypatch,
) -> None:
    """No credential means no agy process, never a host login."""

    async def spawn(*args, **kwargs):  # pragma: no cover - must not run
        """Stand in for the spawn; reaching it fails the test."""
        raise AssertionError("no credential, no agy process")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await AgyCliCatalog(MODEL_PROVIDERS["agy"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_agy_with_a_missing_secret_is_unusable(monkeypatch, tmp_path) -> None:
    """A ref whose vault material is gone is unusable, and agy never runs."""

    async def spawn(*args, **kwargs):  # pragma: no cover - must not run
        """Stand in for the spawn; reaching it fails the test."""
        raise AssertionError("no secret, no agy process")

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await AgyCliCatalog(
        MODEL_PROVIDERS["agy"], _VaultStore({}), home_root=tmp_path / "cli-homes"
    ).list_models(_agy_ref(), FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_agy_sign_in_refusal_reads_credential_unusable(
    monkeypatch, tmp_path
) -> None:
    """agy's measured sign-in refusal blames the credential, not the CLI."""
    ref = _agy_ref()

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        return _CompletedProcess(b"", stderr=_AGY_SIGNIN_STDERR, returncode=1)

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await AgyCliCatalog(
        MODEL_PROVIDERS["agy"],
        _VaultStore({ref.secret_ref: _agy_token("one")}),
        home_root=tmp_path / "cli-homes",
    ).list_models(ref, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_codex_lists_from_an_empty_home_without_the_host_login(
    monkeypatch, tmp_path
) -> None:
    """codex runs signed out in an empty home and lists its pinned bundled catalog."""
    root = tmp_path / "cli-homes"
    seen: list[dict] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        assert args == ("codex", "debug", "models")
        seen.append(_seen_home(kwargs))
        return _CompletedProcess(_CODEX_BUNDLED)

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    monkeypatch.setenv("CODEX_HOME", "/Users/somebody/.codex")
    monkeypatch.setenv("GE_FAKE_SECRET", "never-forwarded")

    catalog = await CodexCliCatalog(
        MODEL_PROVIDERS["codex"], home_root=root
    ).list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    (call,) = seen
    assert call["home"].parent == root and call["files"] == {}
    assert "CODEX_HOME" not in call["env"] and "GE_FAKE_SECRET" not in call["env"]
    assert not call["home"].exists()
    assert [model.provider_model_id for model in catalog.models] == [
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-5.5",
    ]


async def test_cli_homes_are_created_under_the_declared_root_only(
    monkeypatch, tmp_path
) -> None:
    """A CLI home never falls back to the OS temp directory."""
    import tempfile

    def no_os_default() -> str:
        """Fail if anything asks the OS for its temp directory."""
        raise AssertionError("a CLI home never falls back to the OS temp directory")

    homes: list[Path] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        homes.append(Path(kwargs["env"]["HOME"]))
        return _CompletedProcess(_CODEX_BUNDLED)

    monkeypatch.setattr(tempfile, "gettempdir", no_os_default)
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    root = tmp_path / "declared"

    await CodexCliCatalog(MODEL_PROVIDERS["codex"], home_root=root).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert [home.parent for home in homes] == [root]


async def test_building_the_service_sweeps_leftover_cli_homes_and_binds_them(
    monkeypatch, tmp_path
) -> None:
    """The builder clears dead processes' homes and binds the root to every CLI list."""
    import os
    import time

    from ge_core.adapters.model_catalogs import build_model_catalog_service

    root = tmp_path / "cli-homes"
    stale, sibling = root / "ge-cli-dead", root / "keep"
    (stale / ".gemini").mkdir(parents=True)
    (stale / ".gemini" / "token").write_text("left by a killed process")
    sibling.mkdir()
    old = time.time() - 3600
    os.utime(stale, (old, old))
    ref = _agy_ref()
    homes: list[Path] = []

    async def spawn(*args, **kwargs):
        """Stand in for `asyncio.create_subprocess_exec`."""
        homes.append(Path(kwargs["env"]["HOME"]))
        if args[0] == "agy":
            return _CompletedProcess(_AGY_MODELS_FIXTURE.read_bytes())
        return _CompletedProcess(_CODEX_BUNDLED)

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    service = build_model_catalog_service(
        object(),
        secret_store=_VaultStore({ref.secret_ref: _agy_token("one")}),
        cli_home_root=root,
    )
    agy = await service.catalog("agy", credential=ref)
    codex = await service.catalog("codex")

    assert not stale.exists() and sibling.exists()
    assert agy.freshness is CatalogFreshness.FRESH
    assert codex.freshness is CatalogFreshness.FRESH
    assert [home.parent for home in homes] == [root, root]


def _alive(pid: int) -> bool:
    """Whether `pid` still names a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize(
    ("script", "timeout"),
    [
        # The leader exits but its child keeps stdout open, so the read times out.
        ('sleep 97 & echo $! > "{pid}"; echo "{{}}"', 1),
        # The leader exits normally and its detached child outlives it.
        ('sleep 97 >/dev/null 2>&1 & echo $! > "{pid}"; echo "{{}}"', 10),
    ],
    ids=["timeout", "normal-exit"],
)
async def test_no_cli_descendant_outlives_its_home(
    monkeypatch, tmp_path, script: str, timeout: int
) -> None:
    """Review finding: the whole process group dies with the call, leader and all."""
    pid_file = tmp_path / "descendant.pid"
    monkeypatch.setattr(CodexCliCatalog, "TIMEOUT_SECONDS", timeout)
    catalog = CodexCliCatalog(
        MODEL_PROVIDERS["codex"], home_root=tmp_path / "cli-homes"
    )
    # Keep codex's pinned row (bound from ARGV when built); run a real tree instead.
    catalog.ARGV = ("/bin/sh", "-c", script.format(pid=pid_file))

    await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    descendant = int(pid_file.read_text())
    for _ in range(50):
        if not _alive(descendant):
            break
        await asyncio.sleep(0.05)
    assert not _alive(descendant)
    assert list((tmp_path / "cli-homes").iterdir()) == []
