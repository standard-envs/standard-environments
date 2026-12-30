"""Per-credential BYOK model listing with prices (ticket 424).

The roster deliberately embeds only `choices` for a BYOK route to avoid
repeating price objects per agent; this endpoint is the picker's own fetch
for the priced rows, once per credential.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import UserCredential
from ge_api.routers.settings import get_credential_models
from ge_api.services.api_proxy import make_catalog, store_proxy_catalog
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role


class _FakeSecretStore:
    async def put(self, secret: str) -> str:
        del secret
        return "fake-ref"

    async def get(self, ref: str) -> str:
        del ref
        return "ci-test-secret"

    async def delete(self, ref: str) -> None:
        del ref


DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()


async def test_proxy_model_detail_applies_the_requested_harness_filter() -> None:
    """A native-only harness reads its family and an unscoped read keeps both."""
    now = datetime.now(UTC)
    proxy_url = "https://proxy.example.net"
    proxy = UserCredential(
        credential_id=uuid4(),
        user_id="viewer",
        kind=CredentialKind.API_PROXY,
        provider=CredentialProvider.OPENAI,
        proxy_url=proxy_url,
    )
    store_proxy_catalog(
        proxy,
        make_catalog(
            proxy.provider, proxy_url, ["gemini-2.5-pro", "gpt-5"], now, proxy
        ),
    )
    session = AsyncMock()
    session.get.return_value = proxy
    owner = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    catalogs = ModelCatalogService({}, MODEL_PROVIDERS)

    unscoped = await get_credential_models(
        owner, session, catalogs, proxy.credential_id
    )
    scoped = await get_credential_models(
        owner, session, catalogs, proxy.credential_id, proxy_harness="antigravity-cli"
    )
    assert [model.provider_model_id for model in unscoped.items] == [
        "gemini-2.5-pro",
        "gpt-5",
    ]
    assert [model.provider_model_id for model in scoped.items] == ["gemini-2.5-pro"]
    assert scoped.total == 1


def test_a_credential_whose_row_cannot_list_reports_listing_unsupported() -> None:
    """488: a row with no catalog kind for the credential is not a provider
    outage, so the launcher can tell the two apart."""
    from types import SimpleNamespace

    from ge_api.services.model_catalogs import credential_models_catalog
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    # No row lists a Google subscription itself (gemini-cli has no catalog kind).
    credential = SimpleNamespace(
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        credential_id=uuid4(),
    )
    service = ModelCatalogService({}, MODEL_PROVIDERS)

    catalog = asyncio.run(
        credential_models_catalog(None, service, credential)  # type: ignore[arg-type]
    )

    assert catalog.reason is CatalogUnavailableReason.LISTING_UNSUPPORTED


def test_an_openai_api_key_resolves_to_the_direct_openai_row_not_codex() -> None:
    """Codex r1 P2 (PR 423): both rows share `CredentialProvider.OPENAI` and
    accept API keys; the endpoint promises the direct HTTP catalog. Red
    before: first-match iteration returned `codex`."""
    from types import SimpleNamespace

    from ge_api.services.model_catalogs import provider_for_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    service = ModelCatalogService({}, MODEL_PROVIDERS)
    credential = SimpleNamespace(
        provider=CredentialProvider.OPENAI, kind=CredentialKind.API_KEY
    )

    provider = provider_for_credential(service, credential)  # type: ignore[arg-type]

    assert provider is not None
    assert provider.id == "openai"


def test_an_openrouter_api_key_resolves_to_the_openrouter_row() -> None:
    """Ticket 488: the row declared no catalog credential kinds, so every
    OpenRouter key's listing answered `provider_unavailable`."""
    from types import SimpleNamespace

    from ge_api.services.model_catalogs import provider_for_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    service = ModelCatalogService({}, MODEL_PROVIDERS)
    credential = SimpleNamespace(
        provider=CredentialProvider.OPENROUTER, kind=CredentialKind.API_KEY
    )

    provider = provider_for_credential(service, credential)  # type: ignore[arg-type]

    assert provider is not None
    assert provider.id == "openrouter"


class _EditDuringFetch:
    """A session whose first refresh finds an in-place edit committed while the
    provider was being listed: same id and health, a new key."""

    def __init__(self, new_ref: str) -> None:
        self._new_ref = new_ref
        self.refreshes = 0

    async def refresh(self, credential: Any) -> None:
        self.refreshes += 1
        if self.refreshes == 1:
            credential.secret_ref = self._new_ref


def _edited_credential() -> Any:
    from types import SimpleNamespace

    from ge_core.models.credential import CredentialKind, CredentialProvider

    return SimpleNamespace(
        credential_id=uuid4(),
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        secret_ref="vault:old-key",
    )


def test_a_credential_listing_follows_a_key_edited_mid_fetch(monkeypatch) -> None:
    import ge_api.services.model_catalogs as catalogs
    from ge_core.models.credential import CredentialHealth

    monkeypatch.setattr(
        catalogs, "credential_health", lambda *_a, **_k: CredentialHealth.VALID
    )
    monkeypatch.setattr(
        catalogs,
        "provider_for_credential",
        lambda *_a: MODEL_PROVIDERS["cheaperinference"],
    )

    class _Service:
        """An own-key listing that names the key it was read with."""

        providers = MODEL_PROVIDERS

        def reading(self, _stored_account):
            """This service: the fake lists no stored account."""
            return self

        def reads_stored_account(self, _provider_id):
            """No source of this fake reads a stored account list."""
            return False

        async def own_key_catalog(self, provider_id, *, credential, freshness):
            """The listing for the key the caller passed."""
            return f"listing for {credential.secret_ref}"

    credential = _edited_credential()
    session = _EditDuringFetch("vault:new-key")

    listed = asyncio.run(
        catalogs.credential_models_catalog(session, _Service(), credential)  # type: ignore[arg-type]
    )

    assert listed == "listing for vault:new-key"


@pytest.mark.parametrize(
    ("reads_stored", "expected"),
    [(True, "display_allow_stale"), (False, "admission_fresh")],
)
def test_a_credential_page_reads_a_stored_list_only_where_its_source_has_one(
    monkeypatch, reads_stored: bool, expected: str
) -> None:
    """PR 2552: OpenRouter's gateway source keeps its own cache and reads no stored
    account list, so it keeps the live read; only a stored-list source reads stale."""
    from types import SimpleNamespace

    import ge_api.services.model_catalogs as catalogs
    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.ports.model_gateway import (
        CatalogUnavailableReason,
        FreshnessRequirement,
    )

    monkeypatch.setattr(
        catalogs, "credential_health", lambda *_a, **_k: CredentialHealth.VALID
    )
    asked: list[FreshnessRequirement] = []

    class _Source:
        """A source that records how fresh each account read had to be."""

        has_stored_account = reads_stored

        def reading(self, _stored_account):
            """This source: it binds no stored account."""
            return self

        async def list_account_models(self, credential, freshness):
            """Record the freshness asked and list nothing."""
            asked.append(freshness)
            return catalogs.unavailable_catalog(
                MODEL_PROVIDERS["openrouter"],
                "openrouter",
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
            )

    class _Session:
        """A session whose refresh leaves the credential as it was."""

        async def refresh(self, credential: Any) -> None:
            """No edit lands while the provider is listed."""

    credential = SimpleNamespace(
        credential_id=uuid4(),
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault:key",
    )
    service = ModelCatalogService({"openrouter": _Source()}, MODEL_PROVIDERS)

    asyncio.run(
        catalogs.credential_models_catalog(_Session(), service, credential)  # type: ignore[arg-type]
    )

    assert [f.value for f in asked] == [expected]


def test_a_provider_listing_follows_a_key_edited_mid_fetch(monkeypatch) -> None:
    from types import SimpleNamespace

    import ge_api.services.model_catalogs as catalogs
    from ge_core.models.credential import CredentialHealth

    monkeypatch.setattr(
        catalogs, "credential_health", lambda *_a, **_k: CredentialHealth.VALID
    )
    credential = _edited_credential()

    async def listed_credentials(*_a, **_k):
        return [credential]

    monkeypatch.setattr(catalogs, "list_credentials", listed_credentials)
    monkeypatch.setattr(
        catalogs,
        "credential_scope",
        lambda *_a: SimpleNamespace(
            refs={"cheaperinference": catalogs.credential_ref(credential)},
            held={"cheaperinference": credential},
        ),
    )

    class _Service:
        providers = MODEL_PROVIDERS

        def reading(self, _stored_account):
            """This service: the fake lists no stored account."""
            return self

        def has_platform_key(self, _provider_id):
            return False

        async def catalog(self, provider_id, *, credential, freshness):
            return f"listing for {credential.secret_ref}"

    session = _EditDuringFetch("vault:new-key")

    listed = asyncio.run(
        catalogs.single_provider_catalog(
            session,  # type: ignore[arg-type]
            _Service(),  # type: ignore[arg-type]
            "cheaperinference",
            user_id="dev-contributor",
        )
    )

    assert listed == "listing for vault:new-key"


class _HeldReads:
    """The database under many list requests: notes whose key is read, in order, and
    answers each read only when told to."""

    def __init__(self) -> None:
        """Start with no key read."""
        self.asked: list[str] = []
        self._held: list[asyncio.Event] = []

    def request(self, user_id: str) -> asyncio.Task[Any]:
        """One person's own request for one key's list, on its own session."""
        from types import SimpleNamespace

        from ge_api.routers import settings
        from ge_core.models.credential import CredentialKind, CredentialProvider

        async def get(_model: Any, credential_id: Any) -> Any:
            """The request's first database read, held until `answer`."""
            self.asked.append(user_id)
            held = asyncio.Event()
            self._held.append(held)
            await held.wait()
            return SimpleNamespace(
                credential_id=credential_id,
                user_id=user_id,
                provider=CredentialProvider.GOOGLE,
                kind=CredentialKind.OAUTH_SUBSCRIPTION,
            )

        return asyncio.create_task(
            settings.get_credential_models(
                SimpleNamespace(user_id=user_id),  # type: ignore[arg-type]
                SimpleNamespace(get=get),  # type: ignore[arg-type]
                ModelCatalogService({}, MODEL_PROVIDERS),
                uuid4(),
            )
        )

    async def settle(self) -> None:
        """Let every request run until it waits for a slot or for its read."""
        for _ in range(50):
            await asyncio.sleep(0)

    async def answer(self) -> None:
        """Answer the oldest held read and let the requests run on."""
        self._held.pop(0).set()
        await self.settle()

    async def finish(self, requests: list[asyncio.Task[Any]]) -> None:
        """Answer every read until each request has its list."""
        while self._held:
            await self.answer()
        await asyncio.gather(*requests)


@pytest.fixture
def held_reads(monkeypatch: pytest.MonkeyPatch) -> _HeldReads:
    """Held reads behind the route's own slots, free and new to this test's loop."""
    from ge_api.routers import settings

    size = settings._LISTING_PROCESS_SLOTS._value
    monkeypatch.setattr(settings, "_LISTING_PROCESS_SLOTS", asyncio.Semaphore(size))
    monkeypatch.setattr(settings, "_LISTING_TENANT_SLOTS", {})
    return _HeldReads()


def test_four_of_one_persons_lists_are_read_at_once(held_reads: _HeldReads) -> None:
    """STA-1545: a form with 13 saved keys waited for them one after another; the
    lists still waiting for a slot have made no database read."""

    async def scenario() -> None:
        """Thirteen lists of one person, the first four held at their first read."""
        requests = [held_reads.request("one") for _ in range(13)]
        await held_reads.settle()
        assert len(held_reads.asked) == 4
        await held_reads.answer()
        assert len(held_reads.asked) == 5
        await held_reads.finish(requests)
        assert len(held_reads.asked) == 13

    asyncio.run(scenario())


def test_a_second_persons_list_goes_before_the_firsts_fifth(
    held_reads: _HeldReads,
) -> None:
    """A person's later lists wait at their own slot, not in the process's queue, so
    another person waits for one of them and not for all."""

    async def scenario() -> None:
        """Thirteen lists of one person, then one of another."""
        requests = [held_reads.request("one") for _ in range(13)]
        await held_reads.settle()
        requests.append(held_reads.request("two"))
        await held_reads.settle()
        while "two" not in held_reads.asked:
            await held_reads.answer()
        assert held_reads.asked.count("one") <= 4
        await held_reads.finish(requests)

    asyncio.run(scenario())
