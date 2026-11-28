"""Muse Code's model list from `GET /muse-code/models` (2026-11-28), split from
`test_provider_http_catalogs.py` so that module stops growing per adapter."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from ge_core.adapters.provider_http_catalogs import MuseModelsCatalog
from ge_core.models.credential import CredentialKind
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import CatalogFreshness, CatalogUnavailableReason


class _SecretStore:
    """A vault the tests never read: each lists with the secret it passes in."""

    def __init__(self, secret: str) -> None:
        """Hold *secret* as the stored value."""
        self._secret = secret

    async def get(self, ref: str) -> str:
        """Return the held secret for any reference."""
        return self._secret

    async def put(self, secret: str) -> str:  # pragma: no cover - unused
        """Unused: listing never stores a secret."""
        raise NotImplementedError

    async def delete(self, ref: str) -> None:  # pragma: no cover - unused
        """Unused: listing never deletes a secret."""
        raise NotImplementedError


def _client(handler) -> httpx.AsyncClient:
    """A client whose every request *handler* answers."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


MUSE_MODELS_BODY = (
    Path(__file__).parent / "fixtures" / "meta-muse-code-models-2026-11-28.json"
).read_bytes()


def _muse_sign_in(api_key: str | None = "muse-listing-key") -> str:
    """A `muse login` auth.json whose access token the models endpoint refuses."""
    meta: dict[str, object] = {
        "mechanism": "oauth",
        "access_token": "muse-access-token-the-endpoint-refuses",
        "api_base_url": "https://api.meta.ai/v1",
    }
    if api_key is not None:
        meta["api_key"] = api_key
    return json.dumps({"providers": {"meta": meta}})


async def _muse_list(
    secret: str, kind: CredentialKind, handler
) -> tuple[object, list[httpx.Request]]:
    """List *secret* of *kind* against *handler*, with every request it saw."""
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        """Keep the request, then answer it with *handler*."""
        seen.append(request)
        return handler(request)

    catalog = MuseModelsCatalog(
        MODEL_PROVIDERS["muse"], _SecretStore(secret), transport=_client(recording)
    )
    result = await catalog.list_with_secret(secret, kind, credential_id=uuid4())
    return result, seen


async def test_muse_sign_in_lists_the_cli_s_four_models_with_its_api_key() -> None:
    """The recorded body has ten models; the CLI lists four, and so does the row."""
    result, seen = await _muse_list(
        _muse_sign_in(),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(200, content=MUSE_MODELS_BODY),
    )

    assert [str(r.url) for r in seen] == ["https://api.meta.ai/muse-code/models"]
    assert seen[0].headers["authorization"] == "Bearer muse-listing-key"
    assert seen[0].headers["x-client-id"] == "tbh:exec"
    by_id = {m.provider_model_id: m for m in result.models}
    assert list(by_id) == [
        "muse-ember-1.0",
        "muse-wonder-1.0",
        "muse-spark-1.3",
        "muse-spark-1.2",
    ]
    assert by_id["muse-spark-1.3"].harbor_model_name == "meta/muse-spark-1.3"
    # `max` is listed, but Harbor's `MuseCodeOptions.reasoning_effort` refuses it.
    assert by_id["muse-spark-1.3"].efforts == (
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    )
    assert all(m.default_effort == "high" for m in result.models)
    assert all(m.context_length == 1_007_997 for m in result.models)


async def test_muse_api_key_is_sent_as_its_own_bearer() -> None:
    """A Meta API key lists as it is, with no sign-in file to read it from."""
    result, seen = await _muse_list(
        "meta-api-key",
        CredentialKind.API_KEY,
        lambda request: httpx.Response(200, content=MUSE_MODELS_BODY),
    )

    assert seen[0].headers["authorization"] == "Bearer meta-api-key"
    assert len(result.models) == 4


async def test_muse_sign_in_without_an_api_key_cannot_list() -> None:
    """The models endpoint refuses the access token, so no key means no request."""
    result, seen = await _muse_list(
        _muse_sign_in(api_key=None),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(200, content=MUSE_MODELS_BODY),
    )

    assert seen == []
    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_muse_refused_key_is_credential_unusable() -> None:
    """Meta's 401 for the key reads as an unusable credential with no models."""
    result, _ = await _muse_list(
        _muse_sign_in(),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(
            401, json={"error": {"code": "invalid_api_key"}}
        ),
    )

    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.models == ()


async def test_muse_skips_an_entry_whose_metadata_is_not_an_object() -> None:
    """A malformed entry is skipped, so the rest of Meta's list still lists."""
    body = json.loads(MUSE_MODELS_BODY)
    body["data"].insert(0, {"id": "muse-odd-1.0", "metadata": "not-an-object"})
    result, _ = await _muse_list(
        _muse_sign_in(),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(200, json=body),
    )

    assert result.reason is None
    assert len(result.models) == 4


@pytest.mark.parametrize(
    "body", [{"data": "not-a-list"}, {"models": []}, [], "not-an-object"]
)
async def test_muse_malformed_top_level_body_is_invalid(body: object) -> None:
    """A body with no `data` list reads as an invalid response, not an empty list."""
    result, _ = await _muse_list(
        _muse_sign_in(),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(200, json=body),
    )

    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("field", "value"),
    [("tool_call", False), ("modalities", {"output": ["image"]})],
)
async def test_muse_hides_a_visible_model_the_cli_cannot_run(
    field: str, value: object
) -> None:
    """A visible model that calls no tools or writes no text is still left out."""
    body = json.loads(MUSE_MODELS_BODY)
    shown = next(e for e in body["data"] if e["id"] == "muse-spark-1.2")
    odd = copy.deepcopy(shown)
    odd["id"] = "muse-odd-1.0"
    odd["metadata"]["muse-code"][field] = value
    body["data"].insert(0, odd)
    result, _ = await _muse_list(
        _muse_sign_in(),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(200, json=body),
    )

    assert "muse-odd-1.0" not in {m.provider_model_id for m in result.models}
    assert len(result.models) == 4


async def test_muse_lists_a_long_catalog_without_a_size_cap() -> None:
    """No undated cap (Code rule 12): 4,097 extra hidden entries still list four."""
    body = json.loads(MUSE_MODELS_BODY)
    body["data"].extend({"id": f"muse-hidden-{n}"} for n in range(4097))
    result, _ = await _muse_list(
        _muse_sign_in(),
        CredentialKind.OAUTH_SUBSCRIPTION,
        lambda request: httpx.Response(200, json=body),
    )

    assert result.reason is None
    assert len(result.models) == 4
