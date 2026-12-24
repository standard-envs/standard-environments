"""The launch's model check takes a team seat's pick by the id its list gives it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_api.services import jobs
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.harbor.provider_support import provider_for_harness
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel

KEY = UUID(int=7)
#: The CLI, the credential, the listed id and its Harbor name, one per kind of list.
LISTS = {
    "login": ("codex", "openai", "oauth_subscription", "sol", "openai/sol"),
    "own key": ("cursor-cli", "cursor", "api_key", "composer", "cursor/composer"),
    "google key": ("gemini-cli", "google", "api_key", "gemini-3", "google/gemini-3"),
    "openrouter key": (
        "archipelago-loop",
        "openrouter",
        "api_key",
        "openai/gpt-6",
        "openrouter/openai/gpt-6",
    ),
    "proxy": ("codex", "openai", "api_proxy", "gpt-6-luna", "openai/gpt-6-luna"),
}


@pytest.fixture(params=LISTS.values(), ids=LISTS)
def listed(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """One credential whose list holds one model, and the check of a name against it."""
    cli, provider, kind, model, name = request.param
    credential = SimpleNamespace(
        credential_id=KEY,
        user_id="alice",
        kind=CredentialKind(kind),
        provider=CredentialProvider(provider),
        label="work",
        proxy_url="https://proxy.example.com",
        proxy_models=[model],
        proxy_listed_at=None,
    )
    stored = SimpleNamespace(
        models=(CatalogModel(model, name, model),),
        freshness=CatalogFreshness.FRESH,
        reason=None,
    )
    admission = jobs.ModelAdmission()
    monkeypatch.setattr(admission, "catalog", AsyncMock(return_value=stored))
    for attribute, value in {
        "list_credentials": AsyncMock(return_value=[]),
        "_listed_for_admission": AsyncMock(return_value=stored),
        "enumeration_credential": lambda *_, **__: None,
        "rejected_elsewhere": lambda *_: False,
        "borrowed_catalog": lambda *_: False,
        # What Harbor's roster answers; loading it takes seconds.
        "credential_requirements_for_agents": lambda agents: [
            (credential.provider, frozenset({credential.kind})) for _ in agents
        ],
    }.items():
        monkeypatch.setattr(jobs, attribute, value)
    service = SimpleNamespace(
        provider_for_harness=provider_for_harness,
        providers_for=lambda _surface: tuple(MODEL_PROVIDERS.values()),
        stored_provider_ids=lambda: (),
    )

    async def check(asked: str, **fields: Any) -> dict[str, Any]:
        """Ask the launch's check whether this credential serves *asked*."""
        return await admission(
            AsyncMock(),
            models=[asked],
            selected={CredentialRole.AGENT: credential},  # type: ignore[dict-item]
            catalogs=[],
            service=service,  # type: ignore[arg-type]
            agents=[cli],
            **fields,
        )

    return SimpleNamespace(check=check, model=model, name=name)


async def test_a_listed_id_passes_for_a_team_seat(listed: Any) -> None:
    """The id and the Harbor name are the same row of the list."""
    for asked in (listed.model, listed.name):
        served = await listed.check(asked, by_id=True)
        rows = {m.harbor_model_name for c in served.values() for m in c.models}
        assert rows == {listed.name}


async def test_an_ordinary_launch_still_names_the_harbor_name(listed: Any) -> None:
    """Harbor gets an ordinary launch's name as sent, so its bare id stays refused, also
    after a team seat of the same request passed with it."""
    await listed.check(listed.model, by_id=True)
    with pytest.raises(jobs.JobSubmissionRefused, match="models not allowed"):
        await listed.check(listed.model)
    await listed.check(listed.name)


async def test_a_model_the_list_lacks_is_refused_as_before(listed: Any) -> None:
    """Asking by id changes neither the refusal nor its text."""
    refusals = []
    for fields in ({}, {"by_id": True}):
        with pytest.raises(jobs.JobSubmissionRefused, match="models not allowed") as no:
            await listed.check("other", **fields)
        refusals.append(str(no.value))
    assert refusals[0] == refusals[1]
