"""Linear service credential: probe verdicts, lifecycle, scrubbing, and exclusions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from credential_vault_support import Vault, stored_key, use_roster
from fastapi import HTTPException
from test_credential_registration_decisions import Registering
from test_credential_replacement_decisions import LockingVault, _revoking_session

from ge_api.routers import settings as settings_router
from ge_api.services import credentials as credentials_service
from ge_api.services import plugin_runs
from ge_api.services.api_proxy import ProxyUse
from ge_api.services.credentials import (
    CredentialUnusable,
    CredentialValidationUnavailable,
    TaskSecretMissing,
    assert_usable_for_run,
    candidate_credentials_for_agent,
    fingerprint,
    hint,
    login_parts,
    register_credential,
    replace_credential_secret,
    rerun_credential,
    resolve_start_env,
    revoke_credential,
    select_credentials_for_job,
    set_default_credential,
    validate_credential_material,
)
from ge_cli_core.scrubber import scrub
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    CredentialShapeRejected,
    health_of,
)

SALT = "made-up-salt"
LINEAR = CredentialProvider.LINEAR
HF = CredentialProvider.HUGGINGFACE
OPENAI = CredentialProvider.OPENAI
OPENROUTER = CredentialProvider.OPENROUTER
API_KEY = CredentialKind.API_KEY
OAUTH = CredentialKind.OAUTH_SUBSCRIPTION
SECRET_1 = "synthetic-linear-readonly-key-0123456789"
SECRET_2 = "synthetic-linear-rotated-key-9876543210"


@pytest.fixture(autouse=True)
def _roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the pinned roster rather than live Harbor discovery."""
    use_roster(monkeypatch)


@pytest.fixture
def store(tmp_path: Path) -> LocalFileSecretStore:
    """A fresh local file vault for each test."""
    return LocalFileSecretStore(tmp_path / "vault")


def _http_client(
    status: int,
    *,
    body: object | None = None,
    text: str | None = None,
    headers: dict[str, str] | None = None,
    seen: list[httpx.Request] | None = None,
) -> httpx.AsyncClient:
    """Build a mock httpx client returning *status* and *body* or *text*."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Record *request* and return the configured synthetic response."""
        if seen is not None:
            seen.append(request)
        if text is not None:
            return httpx.Response(status, text=text, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


@pytest.mark.anyio
async def test_linear_save_probe_accepts_read_only_viewer_with_raw_header(
    store: LocalFileSecretStore,
) -> None:
    """A read-only Linear key passes validate_credential_material with raw auth."""
    seen: list[httpx.Request] = []
    async with _http_client(
        200, body={"data": {"viewer": {"id": "usr-ro"}}}, seen=seen
    ) as client:
        listed = await validate_credential_material(
            LINEAR, API_KEY, SECRET_1, store, http=client
        )
    assert listed is None
    assert len(seen) == 1
    assert str(seen[0].url) == "https://api.linear.app/graphql"
    assert seen[0].headers["authorization"] == SECRET_1


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403])
async def test_linear_save_probe_maps_401_and_403_to_unusable_without_body(
    store: LocalFileSecretStore, status: int
) -> None:
    """Confirmed 401/403 raises CredentialUnusable without echoing provider body."""
    async with _http_client(
        status, text=f"sensitive upstream error {SECRET_1}"
    ) as client:
        with pytest.raises(
            CredentialUnusable, match="^Linear rejected this API key$"
        ) as exc_info:
            await validate_credential_material(
                LINEAR, API_KEY, SECRET_1, store, http=client
            )
    assert "sensitive upstream error" not in str(exc_info.value)
    assert SECRET_1 not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "kwargs"),
    [
        (200, {"body": {"errors": [{"message": "upstream err"}]}}),
        (
            200,
            {
                "body": {
                    "data": {"viewer": {"id": "usr-1"}},
                    "errors": [{"message": "partial err"}],
                }
            },
        ),
        (200, {"body": {"data": {"viewer": None}}}),
        (200, {"text": "<html>not json</html>"}),
        (302, {"text": "", "headers": {"Location": "https://other.example/steal"}}),
        (429, {"body": {"errors": [{"extensions": {"code": "RATELIMITED"}}]}}),
        (500, {"text": "internal error body"}),
    ],
)
async def test_linear_save_probe_maps_ambiguous_errors_and_redirects_to_unavailable(
    store: LocalFileSecretStore, status: int, kwargs: dict[str, Any]
) -> None:
    """GraphQL errors, partial errors, bad data, redirects, and 429/5xx raise 503."""
    seen: list[httpx.Request] = []
    async with _http_client(status, seen=seen, **kwargs) as client:
        with pytest.raises(
            CredentialValidationUnavailable,
            match="^Linear validation is temporarily unavailable$",
        ) as exc_info:
            await validate_credential_material(
                LINEAR, API_KEY, SECRET_1, store, http=client
            )
    assert len(seen) == 1
    assert "upstream err" not in str(exc_info.value)
    assert "partial err" not in str(exc_info.value)
    assert "internal error body" not in str(exc_info.value)


@pytest.mark.anyio
async def test_linear_proxy_kind_refused_before_discover_proxy(
    store: LocalFileSecretStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct save of linear/api_proxy fails shape check before proxy discovery."""
    called = AsyncMock(side_effect=AssertionError("discover_proxy must not run"))
    monkeypatch.setattr(settings_router, "discover_proxy", called)

    with pytest.raises(CredentialShapeRejected):
        await settings_router._validate_registration_material(
            user_id="owner",
            provider=LINEAR,
            kind=CredentialKind.API_PROXY,
            secret=SECRET_1,
            store=store,
            proxy_url="https://proxy.example",
        )
    called.assert_not_awaited()


@pytest.mark.anyio
async def test_linear_smart_quote_refused_safely_in_add_and_replace_validation(
    store: LocalFileSecretStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Smart-quote secret passes shape floor but fails with 422 on add and replace."""
    smart_quote = "syntheticExample\u201d"
    seen: list[httpx.Request] = []
    async with _http_client(
        200, body={"data": {"viewer": {"id": "usr-1"}}}, seen=seen
    ) as client:
        with pytest.raises(CredentialShapeRejected) as exc_info:
            await validate_credential_material(
                LINEAR, API_KEY, smart_quote, store, http=client
            )
    assert seen == []
    assert smart_quote not in str(exc_info.value)

    # Verify router add and replace validation boundary maps it to HTTP 422.
    with pytest.raises(HTTPException) as add_exc, settings_router._material_refusals():
        await settings_router._validate_registration_material(
            user_id="owner",
            provider=LINEAR,
            kind=API_KEY,
            secret=smart_quote,
            store=store,
        )
    assert add_exc.value.status_code == 422
    assert smart_quote not in str(add_exc.value.detail)

    # Verify direct replace_credential_secret refuses non-header-safe material too.
    existing = stored_key(
        LINEAR, API_KEY, secret_ref=await store.put(SECRET_1), label="linear"
    )
    existing.fingerprint = fingerprint(SECRET_1, salt=SALT)
    existing.hint = hint(SECRET_1)
    vault = LockingVault(existing)
    monkeypatch.setattr(credentials_service, "forget_sign_in", AsyncMock())
    monkeypatch.setattr(credentials_service, "request_sign_in_listings", AsyncMock())
    with pytest.raises(CredentialShapeRejected) as replace_exc:
        await replace_credential_secret(
            vault.session,
            store,
            credential_id=existing.credential_id,
            user_id="owner",
            secret=smart_quote,
            salt=SALT,
        )
    assert smart_quote not in str(replace_exc.value)


@pytest.mark.anyio
async def test_linear_save_replace_revoke_and_exact_value_scrubbing(
    store: LocalFileSecretStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linear key saves, replaces in place, revokes, and is scrubbed from text."""
    monkeypatch.setattr(credentials_service, "forget_sign_in", AsyncMock())
    monkeypatch.setattr(credentials_service, "request_sign_in_listings", AsyncMock())

    reg_vault = Registering()
    created = await register_credential(
        reg_vault.session,
        store,
        user_id="owner",
        provider=LINEAR,
        kind=API_KEY,
        secret=SECRET_1,
        salt=SALT,
    )
    assert created.provider is LINEAR
    assert created.kind is API_KEY
    assert created.label == "linear"
    assert not created.is_default
    assert health_of(created.provider, created.kind, expires_at=None) in RUNNABLE_HEALTH
    assert SECRET_1 not in repr(created)

    # Exact-value scrubbing protects the saved Linear key without any guessed regex.
    scrubbed = scrub(
        f"header={SECRET_1} json={json.dumps(SECRET_1)}",
        secrets=[SECRET_1],
    )
    assert SECRET_1 not in scrubbed

    created.credential_id = uuid4()
    lock_vault = LockingVault(created)
    old_ref = created.secret_ref
    replaced_row, returned_old_ref = await replace_credential_secret(
        lock_vault.session,
        store,
        credential_id=created.credential_id,
        user_id="owner",
        secret=SECRET_2,
        salt=SALT,
    )
    assert returned_old_ref == old_ref
    assert replaced_row.secret_ref != old_ref
    assert replaced_row.fingerprint == fingerprint(SECRET_2, salt=SALT)
    assert replaced_row.hint == hint(SECRET_2)

    revoke_session = _revoking_session(replaced_row, [], monkeypatch)
    revoked = await revoke_credential(
        revoke_session, credential_id=created.credential_id, user_id="owner"
    )
    assert revoked.revoked_at is not None


@pytest.mark.anyio
async def test_set_default_refuses_linear_and_keeps_compute_default_working(
    store: LocalFileSecretStore,
) -> None:
    """set_default_credential and router refuse Linear (409) and allow Hugging Face."""
    linear_row = stored_key(LINEAR, API_KEY, secret_ref=await store.put(SECRET_1))
    hf_row = stored_key(
        HF, API_KEY, secret_ref=await store.put("synthetic-hf-standin-0123456789")
    )
    vault = Vault(linear_row, hf_row)

    with pytest.raises(CredentialUnusable, match="service credential"):
        await set_default_credential(
            vault.session, credential_id=linear_row.credential_id, user_id="owner"
        )
    assert linear_row.is_default is False

    principal = SimpleNamespace(user_id="owner")
    with pytest.raises(HTTPException) as http_exc:
        await settings_router.default_user_credential(
            principal, vault.session, linear_row.credential_id
        )
    assert http_exc.value.status_code == 409

    # Compute credentials keep existing default behavior.
    updated_hf = await set_default_credential(
        vault.session, credential_id=hf_row.credential_id, user_id="owner"
    )
    assert updated_hf.is_default is True


@pytest.mark.anyio
async def test_linear_excluded_from_agent_judge_spendless_rerun_and_start_env(
    store: LocalFileSecretStore,
) -> None:
    """Linear cannot run agents, judges, spendless fallbacks, reruns, or start.sh."""
    linear_row = stored_key(
        LINEAR, API_KEY, label="linear_main", secret_ref=await store.put(SECRET_1)
    )
    hf_row = stored_key(
        HF,
        API_KEY,
        label="hf_main",
        secret_ref=await store.put("synthetic-hf-12345678"),
    )
    openai_row = stored_key(
        OPENAI,
        API_KEY,
        label="openai_main",
        secret_ref=await store.put("synthetic-openai-12345678"),
    )
    revoked_openai = stored_key(
        OPENAI,
        API_KEY,
        label="openai_old",
        secret_ref=await store.put("synthetic-openai-old-1234"),
        revoked_at=linear_row.created_at,
    )

    vault_only_linear = Vault(linear_row)
    for role in (CredentialRole.AGENT, CredentialRole.JUDGE):
        with pytest.raises(CredentialUnusable, match="service credential"):
            await assert_usable_for_run(
                vault_only_linear.session,
                credential_id=linear_row.credential_id,
                user_id="owner",
                role=role,
            )

    # Explicit agent/judge selection refused.
    with pytest.raises(CredentialUnusable, match="service credential"):
        await select_credentials_for_job(
            vault_only_linear.session,
            user_id="owner",
            agents=["oracle"],
            agent_credential_id=linear_row.credential_id,
        )
    with pytest.raises(CredentialUnusable, match="service credential"):
        await select_credentials_for_job(
            vault_only_linear.session,
            user_id="owner",
            agents=["oracle"],
            judge_credential_id=linear_row.credential_id,
        )

    # Spendless auto-selection ignores Linear alone and does not clash with a model key.
    assert (
        await select_credentials_for_job(
            vault_only_linear.session, user_id="owner", agents=["oracle"]
        )
        == {}
    )
    selected_with_model = await select_credentials_for_job(
        Vault(linear_row, openai_row).session, user_id="owner", agents=["oracle"]
    )
    assert {role: row.credential_id for role, row in selected_with_model.items()} == {
        CredentialRole.AGENT: openai_row.credential_id
    }

    # Candidate listing for spendless agent excludes Linear.
    _, candidates = await candidate_credentials_for_agent(
        Vault(linear_row, openai_row).session, user_id="owner", agent="oracle"
    )
    assert [c.credential_id for c in candidates] == [openai_row.credential_id]

    # Rerun fallback for spendless agent skips Linear (returns None instead of Linear).
    replacement = await rerun_credential(
        Vault(revoked_openai, linear_row).session,
        credential_id=revoked_openai.credential_id,
        user_id="owner",
        role=CredentialRole.AGENT,
        spendless=True,
    )
    assert replacement is None

    # start.sh login_parts and resolve_start_env exclude Linear while keeping HF intact.
    assert login_parts(linear_row) == ()
    assert login_parts(hf_row) == ("key",)
    with pytest.raises(TaskSecretMissing, match="service credential"):
        await resolve_start_env(
            vault_only_linear.session,
            store,
            user_id="owner",
            env={
                "LINEAR_API_KEY": {
                    "credential": str(linear_row.credential_id),
                    "part": "key",
                }
            },
            use=ProxyUse(kind="start_sh", subject=str(uuid4()), models=()),
        )


def test_plugin_runs_refuses_linear_without_agent_and_keeps_other_providers() -> None:
    """_check_route refuses Linear with agent=None and keeps compute/model routes."""
    linear_cred = stored_key(LINEAR, API_KEY, secret_ref="file:linear")
    hf_cred = stored_key(HF, API_KEY, secret_ref="file:hf")
    openrouter_cred = stored_key(OPENROUTER, API_KEY, secret_ref="file:openrouter")

    with pytest.raises(plugin_runs.PluginRunRefused) as exc_info:
        plugin_runs._check_route(None, linear_cred, skill_files=())
    assert exc_info.value.code == "route_not_offered"

    with pytest.raises(plugin_runs.PluginRunRefused) as exc_named:
        plugin_runs._check_route("claude-code", linear_cred, skill_files=())
    assert exc_named.value.code == "route_not_offered"

    # Existing behavior preserved for compute and model providers when agent is None.
    plugin_runs._check_route(None, hf_cred, skill_files=())
    plugin_runs._check_route(None, openrouter_cred, skill_files=())

    assert plugin_runs.picks_through_gateway(None, linear_cred) is False
    assert plugin_runs.picks_through_gateway("claude-code", linear_cred) is False
    assert plugin_runs.picks_through_gateway(None, openrouter_cred) is True
    assert plugin_runs.picks_through_gateway(None, hf_cred) is True
