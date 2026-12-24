from __future__ import annotations

import asyncio
import functools
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelSurface
from ge_core.adapters.model_catalogs import (
    ModelCatalogService,
    build_model_catalog_service,
    rank_and_filter_models,
)
from ge_core.cli_listing import LISTING_ROWS
from ge_core.ports.model_gateway import (
    CatalogModel,
    ModelPrice,
)
from ge_core.thread_work import gather_to_end

#: Every CLI home in these tests lives under pytest's basetemp, never the OS default.
_ROOT: list[Path] = []


def _declared_root() -> Path:
    """This test's declared CLI home root."""
    return _ROOT[0]


@functools.cache
def _seeded_ref():
    """The Antigravity credential the recorded-output agy tests list with."""
    return _agy_ref("vault/agy-recorded")


def test_a_slug_with_no_suffix_has_no_effort_and_gpt_oss_has_exactly_medium(
    monkeypatch,
) -> None:
    from ge_cli_core.models.model_shapes import agy_model_efforts

    assert agy_model_efforts("claude-sonnet-4-6") == frozenset()
    assert agy_model_efforts("claude-opus-4-6-thinking") == frozenset()
    assert agy_model_efforts("gpt-oss-120b-medium") == {"medium"}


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


def test_every_provider_model_list_refreshes_on_one_window() -> None:
    """2026-09-30: direct-API and OpenRouter lists refresh on one 5-minute window;
    CLI lists are stored per sign-in and re-listed on request."""
    from datetime import timedelta

    from ge_core.adapters import direct_openrouter_gateway, provider_http_catalogs
    from ge_core.ports.model_gateway import MODEL_LIST_REFRESH_SECONDS

    assert MODEL_LIST_REFRESH_SECONDS == 300
    assert provider_http_catalogs.DEFAULT_REFRESH_SECONDS == MODEL_LIST_REFRESH_SECONDS
    assert (
        timedelta(seconds=MODEL_LIST_REFRESH_SECONDS)
        == direct_openrouter_gateway._FRESH
    )


# --- Per-call CLI homes (parity lane C, 2026-09-30) ---------------------------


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
            if p.is_file()
        },
        "env": dict(kwargs["env"]),
        "kwargs": kwargs,
    }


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


def _alive(pid: int) -> bool:
    """Whether `pid` still names a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_the_service_builds_no_source_for_a_user_listed_row() -> None:
    """Plan U9: no process lists a user-listed provider itself; the main VM's sweep
    writes their lists to `user_cli_models` and readers read the rows."""
    from ge_cli_core.models.model_providers import CatalogSource

    service = build_model_catalog_service(object(), secret_store=object())

    listed = {
        pid
        for pid, row in MODEL_PROVIDERS.items()
        if row.catalog_source is CatalogSource.USER_LISTED
    }
    # The listing rows are a registry apart from the provider flag, so this fails for a
    # flagged provider with no row and for a CLI row whose provider is not flagged.
    assert listed
    assert listed == {
        row.provider_id
        for row in LISTING_ROWS.values()
        if MODEL_PROVIDERS[row.provider_id].harness is not None
    }
    assert not listed & set(service._sources)


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_surfaces_lists_have_all_ended_when_one_fails(cancelled: bool) -> None:
    """STA-1547: the lists share a request's session, so a failure or a cancelled
    request is raised once no read runs on, and it is the first failure by time."""
    ended: list[str] = []

    def source(provider_id: str, steps: int) -> SimpleNamespace:
        """A list that fails after *steps*, or that long after a cancel reaches it."""

        async def list_models(credential, freshness) -> None:
            """Wait, then fail as a statement does."""
            del credential, freshness
            try:
                if cancelled:
                    await asyncio.Event().wait()
            finally:
                for _ in range(steps):
                    await asyncio.sleep(0)
                ended.append(provider_id)
            raise ConnectionError(provider_id)

        return SimpleNamespace(list_models=list_models)

    service = ModelCatalogService(
        {"openrouter": source("openrouter", 5), "deepseek": source("deepseek", 1)},
        {pid: MODEL_PROVIDERS[pid] for pid in ("openrouter", "deepseek")},
    )
    reading = asyncio.create_task(service.catalogs(ModelSurface.RUN))
    if cancelled:
        await asyncio.sleep(0.01)
        reading.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else ConnectionError) as end:
        await reading

    assert ended == ["deepseek", "openrouter"]
    assert cancelled or str(end.value) == "deepseek"


async def test_a_second_cancel_reaches_a_read_still_ending_after_the_first() -> None:
    """A dropped connection may never finish closing; the read that closes it then ends
    at the next cancel, so the wait for it must pass that one on too."""
    steps: list[str] = []

    async def closing() -> None:
        """Wait on a statement, then on a close that nothing answers."""
        for step in ("statement", "close"):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                steps.append(step)
        raise asyncio.CancelledError

    reading = asyncio.create_task(gather_to_end([asyncio.Event().wait(), closing()]))
    for ended in (["statement"], ["statement", "close"]):
        await asyncio.sleep(0.01)
        reading.cancel()
        await asyncio.sleep(0.01)
        assert steps == ended
    assert reading.cancelled()
