"""Which roles a refinement job is admitted with, what each is handed to call its model,
and which renewed sign-in is saved."""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from credential_vault_support import ROSTER, stored_key
from fastapi import FastAPI, HTTPException
from google_identity_support import JOB, SERVICE, settings, token, trust_google_key
from refinement_store_support import (
    NOW,
    OWNER,
    Accounting,
    GitHub,
    Store,
    connected_source,
)
from repo_sources_api_support import OLLAMA
from selected_reads_support import passes
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import deps
from ge_api.db.tables import (
    CredentialRenewal,
    PluginRunGatewayRoute,
    PluginSettings,
    RefinementCredentialChoice,
    RefinementJob,
    RefinementJobRole,
    RefinementRound,
    RepoSource,
    TraceFolder,
    UserCredential,
    UserPluginPick,
    WorkflowLaneRepository,
    WorkflowRepository,
)
from ge_api.routers import cli_proxy, internal_refinement
from ge_api.services import (
    credentials,
    gateway_activation,
    jobs,
    plugin_runs,
    refinement_access,
)
from ge_api.services.compute_accounting import compute_accounting_scope
from ge_api.services.gateway_cleanup import CLEANUP_KEY
from ge_api.services.gateway_cleanup_predicates import expired_refinement_route
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.jobs import (
    JobSubmissionRefused,
    OwnKeyCatalogRetryable,
    OwnKeyPrice,
)
from ge_api.services.launch_admission import admission_scope
from ge_api.services.refinement_jobs import JOB_ACCESS
from ge_api.services.refinement_roles import role_refused
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.credentials import oauth_refresh
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.harbor.provider_support import provider_for_harness
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.gateway_route import GatewayRoute, GatewayRuntime
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)
from ge_core.run_plugins import DEFAULT_ROLE, JUDGE_ROLE, role_route_id

WORKFLOW, SOURCE, ROUND, FIRST, SECOND = (UUID(int=n) for n in (1, 2, 11, 12, 13))
KEYS = {FIRST: "first-job-key", SECOND: "second-job-key"}
SIGN_IN = CredentialKind.OAUTH_SUBSCRIPTION
API_KEY = CredentialKind.API_KEY
AGY = CredentialProvider.ANTIGRAVITY
CLAUDE_TOKEN = "sk-ant-oat01-made-up"
SAVED_KEY = "sk-the-owners-own-key"
#: A name its owner gave a credential, which no answer or log line may carry.
LABEL = "Dana's private plan"
CODEX = {"cli": "codex", "model": "gpt-6-luna"}
CLAUDE = {"cli": "claude-code", "model": "claude-opus-5-5"}
ROLES = {"writer": CODEX, "critic": CODEX}
AUTH_FILE = ".codex/auth.json"


def _access_token(name: str, account: str | None, person: str) -> str:
    """An access token as OpenAI writes one, unsigned."""
    auth = {} if account is None else {"chatgpt_account_id": account}
    claims = {
        "client_id": "app_made_up",
        "sub": person,
        "exp": 4_102_444_800,
        "https://api.openai.com/auth": auth,
        "jti": name,
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{body}.sig"


def _login(
    refresh: str,
    account: str | None = "acct-1",
    person: str = "person-1",
    **extra: Any,
) -> str:
    """A codex sign-in file holding this refresh token."""
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "id_token": "id",
                "access_token": _access_token(refresh, account, person),
                "refresh_token": refresh,
                "account_id": account,
            },
            **extra,
        }
    )


class OpenAI:
    """The provider's token endpoint: the tokens it was given, and what it answers."""

    def __init__(self) -> None:
        """Renew any token, for the person who saved the sign-in."""
        self.spent: list[str] = []
        self.account, self.person = "acct-1", "person-1"
        self.replaces = True
        self.fails: Exception | None = None
        #: What another request commits while the provider answers.
        self.meanwhile: Callable[[], None] | None = None
        #: What another request does while the provider answers this one.
        self.during: Callable[[], Awaitable[None]] | None = None

    async def exchange(self, _url: str, *, json_body: Any, **_: Any) -> dict[str, Any]:
        """Spend one refresh token; its replacement is named after it."""
        spent = json_body["refresh_token"]
        assert json_body["client_id"] == "app_made_up"
        self.spent.append(spent)
        if self.meanwhile is not None:
            self.meanwhile()
        if self.during is not None:
            during, self.during = self.during, None
            await during()
        if self.fails is not None:
            raise self.fails
        access = _access_token(f"{spent}-next", self.account, self.person)
        return {"access_token": access} | (
            {"refresh_token": f"{spent}-next"} if self.replaces else {}
        )


class Gateway:
    """The gateway's own side: each key it minted, by the route it serves."""

    gateway_id = "gateway-test"

    def __init__(self) -> None:
        """No key yet."""
        self.minted: list[UUID] = []
        self.lifetimes: list[timedelta] = []

    def secret_ref(self, route_id: UUID) -> str:
        """Where a route's key is kept."""
        return f"gateway-secret:{route_id}"

    async def prepare(self, request: Any) -> GatewayRoute:
        """Mint a new key for one route."""
        self.minted.append(request.job_id)
        self.lifetimes.append(request.lifetime)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            secret_ref=self.secret_ref(request.job_id),
            token_id=f"token-{len(self.minted)}",
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        """The key a route's token names, and the gateway's address."""
        return GatewayRuntime(
            key=f"sk-run-{route.token_id}", base_url="https://gateway.example"
        )


class Lists:
    """Every model list the launch's check reads. Each names a model twice, as its CLI
    takes it and as Harbor does."""

    def __init__(self) -> None:
        """Serve the models these tests ask for."""
        self.ids = (CODEX["model"], CLAUDE["model"])
        #: Why the credential's list cannot be read, and an API key's own list at its
        #: provider, which prices the gateway route.
        self.unread: CatalogUnavailableReason | None = None
        self.own_unread: CatalogUnavailableReason | None = None

    def read(
        self, row: ModelProvider, reader: UUID, unread: CatalogUnavailableReason | None
    ) -> ModelCatalog:
        """The list of *row* as *reader*'s credential reads it."""
        ids = () if unread else self.ids
        return ModelCatalog(
            provider=row.credential_provider,
            credential_id=reader,
            endpoint=f"{row.id} 1.0",
            freshness=CatalogFreshness.UNAVAILABLE
            if unread
            else CatalogFreshness.FRESH,
            models=tuple(CatalogModel(i, row.harbor_model_name(i), i) for i in ids),
            observed_at=NOW,
            fresh_until=None,
            stale_until=None,
            reason=unread,
        )

    async def stored(
        self, _session: Any, row: ModelProvider, credential: UserCredential, **_: Any
    ) -> ModelCatalog:
        """The list the main VM stored for a CLI's sign-in or key."""
        return self.read(row, credential.credential_id, self.unread)

    async def catalog(
        self, provider_id: str, *, credential: Any, **_: Any
    ) -> ModelCatalog:
        """A provider's own list, for a key that runs another vendor's CLI."""
        row = MODEL_PROVIDERS[provider_id]
        return self.read(row, credential.credential_id, self.unread)

    async def own_key_catalog(
        self, provider_id: str, *, credential: Any, **_: Any
    ) -> ModelCatalog:
        """What an API key's provider lists for it."""
        row = MODEL_PROVIDERS[provider_id]
        return self.read(row, credential.credential_id, self.own_unread)

    provider_for_harness = staticmethod(provider_for_harness)

    def providers_for(self, _surface: Any) -> tuple[ModelProvider, ...]:
        """Every provider's row."""
        return tuple(MODEL_PROVIDERS.values())

    def stored_provider_ids(self) -> tuple[str, ...]:
        """No public list is stored."""
        return ()


class App:
    """The routes over stored rows, real saved secrets and a fake gateway."""

    def __init__(self, folder: Path) -> None:
        """An owner's linked workflow, with no job yet and nothing saved."""
        self.secrets = LocalFileSecretStore(folder)
        self.gateway, self.openai, self.github = Gateway(), OpenAI(), GitHub()
        self.lists = Lists()
        self.refreshed: list[tuple[dict[UUID, str], float]] = []
        #: Whether a request held a connection each time its sign-in was made to last.
        self.held: list[bool] = []
        #: Whether the owner's account may still sign in, and as what.
        self.active, self.owner = True, Principal(user_id=OWNER, role=Role.ADMIN)
        #: The lane every job is admitted for, and whether it may push.
        self.lane, self.may_write = "", False
        #: Where a sign-in the owner saves later is kept.
        self.newer = ""
        self.store = Store(
            TraceFolder(folder_id=WORKFLOW, owner_id=OWNER, name="a", created_at=NOW),
            connected_source(SOURCE, OLLAMA),
            WorkflowRepository(
                workflow_id=WORKFLOW, source_id=SOURCE, folder="", linked_at=NOW
            ),
            *(
                WorkflowLaneRepository(
                    workflow_id=WORKFLOW,
                    lane=lane,
                    source_id=SOURCE,
                    folder="",
                    linked_at=NOW,
                )
                for lane in ("a", "b")
            ),
        )

    async def save(
        self,
        provider: CredentialProvider,
        kind: CredentialKind,
        secret: str,
        **row: Any,
    ) -> UserCredential:
        """Save one of the owner's credentials."""
        ref = await self.secrets.put(secret)
        saved = stored_key(provider, kind, secret_ref=ref, label=LABEL, **row)
        self.store.rows.append(saved)
        return saved

    async def codex(self, text: str | None = None, **row: Any) -> UserCredential:
        """The owner's codex sign-in."""
        text = text or _login("rt-1")
        return await self.save(CredentialProvider.OPENAI, SIGN_IN, text, **row)

    async def api_key(self) -> UserCredential:
        """The owner's own API key for codex's provider."""
        return await self.save(
            CredentialProvider.OPENAI, CredentialKind.API_KEY, SAVED_KEY
        )

    def choose(self, credential: UserCredential | None, **where: Any) -> None:
        """Have the owner choose *credential* for the writer's codex, or as told."""
        scope = {"workflow_id": WORKFLOW, "lane": "", "eval_id": None}
        self.store.rows.append(
            RefinementCredentialChoice(
                **scope | {"role": "writer", "cli": "codex"} | where,
                credential_id=credential and credential.credential_id,
            )
        )

    def pick(self, plugin: str, role: str, cli: str, on: UserCredential | None) -> None:
        """Have the owner pick *cli* on *on* for a plugin's role, under Settings."""
        self.store.rows.append(
            UserPluginPick(
                user_id=OWNER,
                plugin=plugin,
                role=role,
                agent=cli,
                model="gpt-6-luna",
                agent_options={},
                credential_id=on and on.credential_id,
            )
        )

    def role(self, name: str = "writer") -> RefinementJobRole:
        """What is stored for the role *name*."""
        (row,) = (r for r in self.store.of(RefinementJobRole) if r.role == name)
        return row

    def job(self) -> RefinementJob:
        """The first job as stored."""
        return self.store.of(RefinementJob)[0]

    async def call(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        key: str | None = KEYS[FIRST],
        account: str = JOB,
    ) -> httpx.Response:
        """Send one request, as the first job unless told otherwise."""
        self.store.expire_all()
        app = FastAPI()
        app.include_router(internal_refinement.router)
        services = SimpleNamespace(
            secrets=self.secrets,
            gateway_route_lifecycle=self.gateway,
            settings=SimpleNamespace(cheaperinference_byok_enabled=True),
        )
        app.dependency_overrides |= {
            deps.get_session: lambda: self.store,
            deps.get_api_config: lambda: settings(),
            deps.get_services: lambda: services,
            deps.get_model_catalogs: lambda: self.lists,
            deps.get_github_app: self.github.app,
        }
        headers = {"authorization": f"Bearer {token(email=account)}"}
        if key is not None:
            headers["x-refinement-job-key"] = key

        async def balance(_session: Any, **_who: Any) -> None:
            """An account that can pay."""

        with admission_scope(balance), compute_accounting_scope(Accounting()):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                return await client.post(
                    f"/internal/refinement/jobs{path}", json=body, headers=headers
                )

    async def admit(self, job: UUID = FIRST, **roles: Any) -> httpx.Response:
        """Admit a job with *roles*, or the two that run codex."""
        asked = {
            "job_id": str(job),
            "round_id": str(ROUND),
            "user_id": OWNER,
            "workflow_id": str(WORKFLOW),
            "lane": self.lane,
            "machine_type": "n2-standard-4",
            "batch_job": f"refinement-{job}",
            "region": "us-east1",
            "disk_gib": 100,
            "external_ip": True,
            "may_write": self.may_write,
            "key_sha256": hashlib.sha256(KEYS[job].encode()).hexdigest(),
            "roles": roles or ROLES,
        }
        return await self.call("", asked, account=SERVICE, key=None)

    async def access(
        self, role: str = "writer", *, job: UUID = FIRST, **changed: Any
    ) -> httpx.Response:
        """Ask for what *role* works with, as its job."""
        body = CODEX | {"run_seconds": 7200} | changed
        return await self.call(f"/{job}/roles/{role}/access", body, key=KEYS[job])

    async def finish(self) -> None:
        """End the first job."""
        assert (await self.call(f"/{FIRST}/finish")).status_code == 204

    async def send_back(self, text: str, role: str = "writer") -> httpx.Response:
        """Hand a sign-in file back for *role*."""
        return await self.call(f"/{FIRST}/roles/{role}/sign-in", {"text": text})


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> App:
    """The routes with the model lists, prices and provider calls answered here; the
    launch's own check reads those lists."""
    trust_google_key(monkeypatch)
    # Harbor's own discovery is slow; it lists a proxy for each CLI beside these kinds.
    agy = replace(ROSTER[0], name="antigravity-cli", credential_provider=AGY)
    roster = [
        replace(row, credential_kinds=(*row.credential_kinds, CredentialKind.API_PROXY))
        for row in (*ROSTER[:2], agy)
    ]
    monkeypatch.setattr(credentials, "native_agent_definitions", lambda: roster)
    built = App(tmp_path)

    async def price(
        _session: Any, _catalogs: Any, _row: Any, credential: Any, **_: Any
    ):
        """A listed model with no known rates."""
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=None,
            output_cost_per_token=None,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint=None,
            catalog_observed_at=NOW,
            model=SimpleNamespace(price=None),
        )

    async def refresh(_session: Any, _store: Any, owners: Any, *, run_seconds: float):
        """Note which sign-ins were made to last, and how long."""
        built.refreshed.append((dict(owners), run_seconds))
        built.held.append(built.store.connected)
        return {}

    monkeypatch.setattr(jobs, "user_listed_catalog", built.lists.stored)
    monkeypatch.setattr(plugin_runs, "admit_own_key_price", price)
    monkeypatch.setattr(plugin_runs, "own_key_request_cost", lambda _price: None)
    monkeypatch.setattr(gateway_activation, "ensure_login_model", AsyncMock())
    monkeypatch.setattr(refinement_access, "refresh_due_sign_ins", refresh)
    monkeypatch.setattr(oauth_refresh, "_exchange", built.openai.exchange)

    async def account(session: Store, user_id: str) -> Principal | None:
        """The owner as this request first read them; None once their account closed."""
        now = built.owner if built.active else None
        return session.loaded.setdefault((Principal, user_id), now)

    monkeypatch.setattr(DatabasePrincipalRepository, "read_principal", account)
    return built


def _code(answer: httpx.Response) -> tuple[int, str]:
    """A refusal's status and code."""
    return answer.status_code, answer.json()["detail"]["code"]


async def test_a_sign_in_is_handed_over_as_its_cli_reads_it(app: App) -> None:
    """Codex reads a file, which it may renew; the sign-in is first made to last as
    long as the job may still run."""
    saved = await app.codex()
    await app.admit()
    answer = await app.access()
    assert answer.json() == {
        "model": "gpt-6-luna",
        "env": {},
        "files": {AUTH_FILE: _login("rt-1")},
        "renewable": AUTH_FILE,
    }
    assert answer.headers["cache-control"] == "no-store"
    assert app.refreshed == [({saved.credential_id: OWNER}, 7200)]
    assert app.gateway.minted == []


async def test_a_sign_in_nothing_renews_is_not_taken_back(app: App) -> None:
    """Claude Code takes a token in a variable, and the app cannot renew one."""
    saved = await app.save(CredentialProvider.ANTHROPIC, SIGN_IN, CLAUDE_TOKEN)
    await app.admit(writer=CLAUDE)
    answer = (await app.access(**CLAUDE)).json()
    assert answer["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == CLAUDE_TOKEN
    assert (answer["files"], answer["renewable"]) == ({}, None)
    before = saved.secret_ref
    assert _code(await app.send_back("sk-ant-oat01-other")) == (404, "no_sign_in")
    assert saved.secret_ref == before


async def test_an_api_key_stays_in_the_app_and_a_role_gets_one_key(app: App) -> None:
    """The CLI gets a key of the gateway's. Asking again, as after a lost answer, gives
    the same one, and another role gets its own."""
    await app.api_key()
    await app.admit()
    first = await app.access()
    address = "https://gateway.example/v1"
    assert first.json()["env"] == {
        "OPENAI_BASE_URL": address,
        "OPENAI_API_KEY": "sk-run-token-1",
    }
    config = tomllib.loads(first.json()["files"][".codex/config.toml"])
    assert config["model_providers"]["ge_gateway"]["base_url"] == address
    assert SAVED_KEY not in first.text
    assert (await app.access()).json() == first.json()
    other = await app.access("critic")
    assert other.json()["env"]["OPENAI_API_KEY"] == "sk-run-token-2"
    assert app.gateway.minted == [
        role_route_id(FIRST, f"refinement/{role}") for role in ("writer", "critic")
    ]


@pytest.mark.parametrize("ended", ["finished", "out of time"])
async def test_a_role_on_a_private_proxy_gets_a_grant_that_ends_with_its_job(
    app: App, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """The CLI calls the app's relay with a grant for this job and its one model; the
    proxy's own key stays in the app."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    proxy = await _proxy(app, proxy_url="https://p.ts.net", tailnet_id=uuid4())
    await app.admit()
    answer = await app.access()
    assert (answer.status_code, SAVED_KEY in answer.text) == (200, False)
    relay = f"https://app.example/api/cli-proxy/{proxy.credential_id}/v1"
    assert answer.json()["env"]["OPENAI_BASE_URL"] == relay
    grant = answer.json()["env"]["OPENAI_API_KEY"]
    session = cast(AsyncSession, app.store)
    allowed = await cli_proxy._authorize_grant(session, proxy, SAVED_KEY, grant)
    assert allowed.models == {"gpt-6-luna"}
    if ended == "finished":
        await app.finish()
    else:
        app.job().admitted_at -= JOB_ACCESS
    app.store.expire_all()
    with pytest.raises(HTTPException) as refused:
        await cli_proxy._authorize_grant(session, proxy, SAVED_KEY, grant)
    assert refused.value.status_code == 403


async def test_a_judge_on_a_private_proxy_calls_geminis_own_path(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An eval's Antigravity judge names its model in the address, and its grant opens
    that model only."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.example")
    own = "gemini-4-neon-high"
    judge = {"cli": "antigravity-cli", "model": own}
    proxy = await app.save(
        AGY,
        CredentialKind.API_PROXY,
        SAVED_KEY,
        proxy_models=[own],
        proxy_url="https://p.ts.net",
        tailnet_id=uuid4(),
    )
    await app.admit(writer=judge)
    grant = (await app.access(**judge)).json()["env"]["AGY_LLM_GATEWAY_API_KEY"]
    session = cast(AsyncSession, app.store)

    async def asks(model: str) -> frozenset[str]:
        """What the relay lets the grant call on the path that names *model*."""
        allowed = await cli_proxy._authorize_grant(
            session, proxy, SAVED_KEY, grant, surface="gemini", url_model=model
        )
        return allowed.models

    assert await asks(own) == {own}
    with pytest.raises(HTTPException) as refused:
        await asks("gemini-helium-high")
    assert refused.value.status_code == 403


async def test_a_private_proxy_is_refused_where_the_app_has_no_address(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job hears a code it knows, and not a bare 500."""
    for name in ("GE_WORKER_TASK_QA_API_URL", "GE_API_WEB_ORIGIN"):
        monkeypatch.delenv(name, raising=False)
    await _proxy(app, proxy_url="https://p.ts.net", tailnet_id=uuid4())
    await app.admit()
    assert _code(await app.access()) == (409, "credential_unusable")


async def test_a_role_on_a_public_proxy_calls_it_itself(app: App) -> None:
    """As every other plugin does: the proxy's own address, with the key saved for it.
    The owner chose it over their default."""
    await app.codex(is_default=True)
    app.choose(await _proxy(app, proxy_url="https://proxy.example"))
    await app.admit(writer=CODEX)
    assert (await app.access()).json()["env"] == {
        "OPENAI_BASE_URL": "https://proxy.example/v1",
        "OPENAI_API_KEY": SAVED_KEY,
    }


async def test_a_gateway_that_fails_is_worth_another_ask(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service hears a code and a 503, not a bare 500, and the next ask works."""
    await app.api_key()
    await app.admit()
    down = LiteLlmProxyError("LiteLLM /key/generate was unreachable")
    with monkeypatch.context() as outage:
        outage.setattr(app.gateway, "prepare", AsyncMock(side_effect=down))
        answer = await app.access()
    assert answer.status_code == 503
    assert answer.json()["detail"]["code"] == "gateway_unavailable"
    assert (await app.access()).status_code == 200


async def test_a_late_key_ends_with_the_jobs_access(app: App) -> None:
    """A key asked for days after admission does not live its usual time from then."""
    await app.api_key()
    await app.admit()
    app.job().admitted_at = datetime.now(UTC) - JOB_ACCESS + timedelta(hours=3)
    assert (await app.access()).status_code == 200
    (lifetime,) = app.gateway.lifetimes
    assert timedelta(hours=2, minutes=59) < lifetime <= timedelta(hours=3)


async def test_a_finished_job_loses_its_keys_and_gets_no_other(app: App) -> None:
    """Its own routes are ended for the cleanup to revoke, and no other job's."""
    await app.api_key()
    for job in (FIRST, SECOND):
        await app.admit(job, writer=CODEX)
        await app.access(job=job)
    app.store.sync_session.info.clear()
    await app.finish()
    ended = {r.run_id: r.ended_at for r in app.store.of(PluginRunGatewayRoute)}
    assert ended == {FIRST: NOW, SECOND: None}
    assert app.store.sync_session.info == {CLEANUP_KEY: True}
    assert _code(await app.access()) == (409, "job_ended")
    assert len(app.gateway.minted) == 2


def _late(app: App) -> None:
    """The job's time ran out, and nobody finished it."""
    app.job().admitted_at = datetime.now(UTC) - JOB_ACCESS


def _finished(app: App) -> None:
    """The job was finished."""
    app.job().ended_at = NOW


def _closed(app: App) -> None:
    """The owner's account was closed."""
    app.active = False


def _disconnected(app: App) -> None:
    """The owner disconnected the repository; the foreign key empties the round's."""
    app.store.rows.remove(app.store.of(RepoSource)[0])
    app.store.of(RefinementRound)[0].source_id = None


def _removed(app: App) -> None:
    """The owner removed the credential."""
    app.store.of(UserCredential)[0].revoked_at = NOW


ENDS = [
    (_late, (409, "job_ended")),
    (_finished, (409, "job_ended")),
    (_closed, (403, "user_inactive")),
    (_disconnected, (409, "disconnected")),
    (_removed, (409, "credential_unusable")),
]


@pytest.mark.parametrize(("change", "refusal"), ENDS)
@pytest.mark.parametrize("saves", [App.codex, App.api_key])
@pytest.mark.parametrize("during", [False, True])
async def test_what_ends_a_roles_access(
    app: App, change: Any, refusal: tuple[int, str], saves: Any, during: bool
) -> None:
    """Before the ask, or while it waits for the lock that ending a job takes: no key is
    made and no sign-in goes out."""
    await saves(app)
    await app.admit()
    if during:
        app.store.meanwhile = lambda: change(app)
    else:
        change(app)
    answer = await app.access()
    assert _code(answer) == refusal
    assert app.gateway.minted == []
    assert "rt-1" not in answer.text


async def test_a_deleted_workflow_does_not_end_a_roles_access(app: App) -> None:
    """The job still runs, and only what it would push has nowhere to go."""
    await app.codex()
    await app.admit()
    app.store.rows.remove(app.store.of(TraceFolder)[0])
    app.store.of(RefinementRound)[0].workflow_id = None
    assert (await app.access()).status_code == 200


@pytest.mark.parametrize("path", ["access", "sign-in"])
async def test_only_the_job_itself_is_answered(app: App, path: str) -> None:
    """The service may act for a job elsewhere, but never gets a person's sign-in, and
    another job's key opens nothing."""
    await app.codex()
    await app.admit()
    await app.access()
    access = CODEX | {"run_seconds": 7200}
    body = access if path == "access" else {"text": _login("rt-2")}
    route = f"/{FIRST}/roles/writer/{path}"
    service = await app.call(route, body, account=SERVICE, key=None)
    assert service.status_code == 403
    assert (await app.call(route, body, key=KEYS[SECOND])).status_code == 404
    assert (await app.call(route, body, key=None)).status_code == 404
    assert "rt-" not in service.text
    assert app.openai.spent == []


@pytest.mark.parametrize(
    ("role", "changed", "refusal"),
    [
        ("judge", {}, (404, "role_unknown")),
        ("w" * 60_000, {}, (404, "role_unknown")),
        ("writer", {"model": "gpt-6-sol"}, (409, "role_taken")),
        ("writer", {"cli": "claude-code"}, (409, "role_taken")),
        ("writer", CLAUDE, (409, "role_taken")),
    ],
    ids=["unnamed", "long name", "model", "cli", "both"],
)
async def test_a_job_gets_only_the_roles_it_was_admitted_with(
    app: App, role: str, changed: Any, refusal: tuple[int, str]
) -> None:
    """Whoever holds the job's key cannot open more of the owner's credentials with
    it."""
    await app.api_key()
    await app.save(CredentialProvider.ANTHROPIC, SIGN_IN, CLAUDE_TOKEN)
    await app.admit()
    held = list(app.store.rows)
    assert _code(await app.access(role, **changed)) == refusal
    assert (app.store.rows, app.gateway.minted) == (held, [])


async def test_a_run_longer_than_the_jobs_access_is_no_ask(app: App) -> None:
    """The number reaches a date sum, which a huge one breaks."""
    await app.codex()
    await app.admit()
    longest = int(JOB_ACCESS.total_seconds())
    for seconds, status in ((longest, 200), (longest + 1, 422), (10**30, 422)):
        assert (await app.access(run_seconds=seconds)).status_code == status


async def test_a_job_whose_roles_cannot_run_is_not_admitted(app: App) -> None:
    """Each reason has its own code and names the role; GitHub is not asked, and nothing
    is stored."""

    async def refused(**roles: Any) -> tuple[int, str]:
        """The answer to a job whose second role is the one refused."""
        answer = await app.admit(**roles or {"writer": CODEX})
        assert answer.json()["detail"]["message"].startswith("writer: ")
        assert LABEL not in answer.text
        return _code(answer)

    assert await refused() == (409, "no_credential")
    cursor = CODEX | {"cli": "cursor-cli"}
    assert await refused(writer=cursor) == (409, "cli_not_covered")
    await app.codex()
    await app.codex()
    assert await refused() == (409, "credential_ambiguous")
    await app.save(CredentialProvider.ANTHROPIC, SIGN_IN, CLAUDE_TOKEN)
    assert await refused(critic=CLAUDE, writer=CODEX) == (409, "credential_ambiguous")
    stored = (RefinementRound, RefinementJob, RefinementJobRole, PluginRunGatewayRoute)
    assert [app.store.of(table) for table in stored] == [[], [], [], []]
    assert app.github.asked == []


async def test_a_model_the_credential_does_not_serve_is_refused(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The refusal a launch gives reaches the service as a code, without its words."""
    await app.codex()
    refused = AsyncMock(side_effect=JobSubmissionRefused(f"{LABEL} has no such model"))
    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", refused)
    answer = await app.admit()
    assert _code(answer) == (409, "model_unavailable")
    assert LABEL not in answer.text + caplog.text
    assert (app.store.of(RefinementJob), app.github.asked) == ([], [])


async def test_a_model_list_that_does_not_answer_is_worth_another_ask(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody knows yet whether the key serves the model, so the job is not refused for
    good, and the next ask works."""
    await app.api_key()
    silent = OwnKeyCatalogRetryable("the provider's model list is unreachable")
    with monkeypatch.context() as outage:
        outage.setattr(
            plugin_runs, "admit_own_key_price", AsyncMock(side_effect=silent)
        )
        answer = await app.admit()
    assert _code(answer) == (503, "provider_unavailable")
    assert app.store.of(RefinementJob) == []
    assert (await app.admit()).status_code == 200


@pytest.mark.parametrize("sent", ["the CLI's name", "Harbor's name"])
@pytest.mark.parametrize(
    ("cli", "provider", "kind", "model", "harbors"),
    [
        ("claude-code", "anthropic", SIGN_IN, "opus", "anthropic/opus"),
        ("codex", "openai", SIGN_IN, "sol", "openai/sol"),
        ("antigravity-cli", "antigravity", SIGN_IN, "neon", "antigravity/neon"),
        ("claude-code", "anthropic", API_KEY, "opus", "anthropic/opus"),
        ("codex", "openai", API_KEY, "sol", "openai/sol"),
        ("claude-code", "openai", API_KEY, "sol", "openai/sol"),
        ("codex", "anthropic", API_KEY, "opus", "anthropic/opus"),
        ("claude-code", "openrouter", API_KEY, "a/opus", "openrouter/a/opus"),
        ("codex", "openrouter", API_KEY, "openai/sol", "openrouter/openai/sol"),
    ],
)
async def test_a_role_is_told_the_name_its_cli_takes(
    app: App,
    cli: str,
    provider: str,
    kind: CredentialKind,
    model: str,
    harbors: str,
    sent: str,
) -> None:
    """The service sends a CLI's own name, or for an eval's reviewer Harbor's; either is
    admitted, and the CLI and its gateway key hear the one the CLI takes."""
    app.lists.ids = (model,)
    app.choose(await app.save(CredentialProvider(provider), kind, SAVED_KEY), cli=cli)
    asked = {"cli": cli, "model": model if sent == "the CLI's name" else harbors}
    admitted = await app.admit(writer=asked)
    assert admitted.status_code == 200, admitted.text
    assert (await app.access(**asked)).json()["model"] == model
    routes = app.store.of(PluginRunGatewayRoute)
    served = [(route.cli_model, route.model) for route in routes]
    assert served == ([(model, harbors)] if kind is API_KEY else [])


#: What an unread list answers, by why: asking again helps, unless the provider refused
#: the credential itself.
UNREAD = [
    (CatalogUnavailableReason.LISTING, (503, "models_unread")),
    (CatalogUnavailableReason.PROVIDER_TIMEOUT, (503, "provider_unavailable")),
    (CatalogUnavailableReason.INVALID_RESPONSE, (503, "provider_unavailable")),
    (CatalogUnavailableReason.CREDENTIAL_UNUSABLE, (409, "credential_unusable")),
]


@pytest.mark.parametrize("provider", ["openai", "openrouter"])
@pytest.mark.parametrize(("reason", "refusal"), UNREAD)
async def test_a_list_nobody_could_read_says_nothing_of_the_model(
    app: App,
    provider: str,
    reason: CatalogUnavailableReason,
    refusal: tuple[int, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sign-in saved a moment ago is still being listed: "choose another model" would
    be wrong. Once the list is there, the same ask passes or the model is refused."""
    kind = SIGN_IN if provider == "openai" else API_KEY
    app.choose(await app.save(CredentialProvider(provider), kind, _login("rt-1")))
    app.lists.unread = reason
    answer = await app.admit(writer=CODEX)
    assert _code(answer) == refusal
    assert LABEL not in answer.text + caplog.text
    assert app.store.of(RefinementJob) == []
    app.lists.unread, app.lists.ids = None, ("another",)
    assert _code(await app.admit(writer=CODEX)) == (409, "model_unavailable")
    app.lists.ids = (CODEX["model"],)
    assert (await app.admit(writer=CODEX)).status_code == 200


@pytest.mark.parametrize(("reason", "refusal"), UNREAD)
async def test_an_api_keys_own_list_that_nobody_could_read_answers_alike(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    reason: CatalogUnavailableReason,
    refusal: tuple[int, str],
) -> None:
    """The provider's list for the key is read again to price its gateway route."""
    monkeypatch.setattr(plugin_runs, "admit_own_key_price", jobs.admit_own_key_price)
    await app.api_key()
    app.lists.own_unread = reason
    assert _code(await app.admit()) == refusal
    app.lists.own_unread = None
    assert (await app.admit()).status_code == 200


async def test_a_plugin_runs_pick_still_goes_by_harbors_name(app: App) -> None:
    """Only a refinement's role may be named by its CLI's own name, or have its name
    changed to that one."""
    saved = await app.codex()

    async def admit(model: str) -> plugin_runs.PickedModel:
        """The pick as a plugin run would keep it."""
        picked, _ = await plugin_runs.admit_role(
            app.store,  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
            settings(),
            app.lists,  # type: ignore[arg-type]
            role=DEFAULT_ROLE,
            saved=plugin_runs.PluginPick("codex", model, saved.credential_id),
            credential=saved,
            run_id=FIRST,
        )
        return picked

    with pytest.raises(JobSubmissionRefused, match="models not allowed"):
        await admit("gpt-6-luna")
    name = "openai/gpt-6-luna"
    assert await admit(name) == plugin_runs.PickedModel(name, name, None)


async def test_no_refusal_names_the_credential(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    """The service keeps a refusal's words with the round, where others can read them;
    the launch code's own words for an unusable credential carry its name."""
    await app.codex()
    await app.admit()
    _removed(app)
    answer = await app.access()
    assert _code(answer) == (409, "credential_unusable")
    assert LABEL not in answer.text + caplog.text


async def test_a_role_keeps_the_credential_it_was_admitted_with(app: App) -> None:
    """Whose sign-in a job spends is settled before its machine starts: a new default
    changes nothing, and once that one is removed the role gets no other."""
    first = await app.codex()
    await app.admit()
    await app.codex(_login("rt-other"), is_default=True)
    assert (await app.access()).json()["files"] == {AUTH_FILE: _login("rt-1")}
    first.revoked_at = NOW
    assert _code(await app.access()) == (409, "credential_unusable")


async def test_a_credential_changed_while_github_answers_is_not_used(app: App) -> None:
    """The model was checked with the credential that was the default a moment ago."""
    first = await app.codex(is_default=True)
    second = await app.codex(_login("rt-other"))

    def switch() -> None:
        """The owner makes the other one the default."""
        first.is_default, second.is_default = False, True

    app.github.meanwhile = switch
    assert _code(await app.admit()) == (409, "credential_unusable")
    assert app.store.of(RefinementJob) == []
    assert len(app.github.revoked) == 1


async def test_a_saved_choice_comes_before_the_default(app: App) -> None:
    """The one the owner chose for this role runs, also with no default to go by; the
    role they chose nothing for still takes the default."""
    default, chosen = await app.codex(is_default=True), await app.codex()
    app.choose(chosen)
    assert (await app.admit()).status_code == 200
    assert app.role().credential_id == chosen.credential_id
    assert app.role("critic").credential_id == default.credential_id
    default.is_default = False
    assert (await app.admit(SECOND, writer=CODEX)).status_code == 200


@pytest.mark.parametrize(
    ("lane", "scopes", "wins"),
    [
        ("a", [{}, {"lane": "a"}], 1),
        ("a", [{"lane": "a"}, {}], 0),
        ("b", [{"lane": "a"}, {}], 1),
        ("", [{"lane": "a"}, {}], 1),
        ("a", [{"lane": "a"}, {}, {"eval_id": ROUND}], 2),
        ("a", [{"eval_id": UUID(int=99)}, {"lane": "a"}], 1),
        ("", [{"eval_id": UUID(int=99)}, {}], 1),
        ("", [{"cli": "claude-code"}, {"role": "critic"}, {}], 2),
        ("", [{"workflow_id": UUID(int=98)}, {}], 1),
    ],
    ids=[
        "the lane's over the workflow's",
        "whichever was saved first",
        "another lane's",
        "a round without a lane",
        "the eval's over both",
        "another eval's, beside the lane's",
        "another eval's, beside the workflow's",
        "another CLI's or role's",
        "another workflow's",
    ],
)
async def test_the_nearest_choice_wins(
    app: App, lane: str, scopes: list[dict[str, Any]], wins: int
) -> None:
    """This eval's, then the lane's, then the workflow's, and no one else's."""
    app.lane = lane
    saved = [await app.codex() for _ in scopes]
    for credential, scope in zip(saved, scopes, strict=True):
        app.choose(credential, **scope)
    assert (await app.admit(writer=CODEX)).status_code == 200
    assert app.role().credential_id == saved[wins].credential_id


REFINES, EVALS = ("workflow-refinement", "agent"), ("eval-creator", "builder")


@pytest.mark.parametrize(
    ("chosen", "picks", "may_write", "wins"),
    [
        (True, {REFINES: "codex"}, True, "chosen"),
        (False, {REFINES: "codex"}, True, REFINES),
        (False, {REFINES: "claude-code"}, True, "default"),
        (False, {REFINES: "codex", EVALS: "codex"}, True, REFINES),
        (False, {REFINES: "codex", EVALS: "codex"}, False, EVALS),
        (False, {REFINES: "codex", EVALS: "claude-code"}, False, REFINES),
    ],
    ids=[
        "the workflow's choice over the plugin's pick",
        "the plugin's pick over the default",
        "a pick for another CLI",
        "a refinement's builder",
        "an eval's builder",
        "an eval's builder with no pick of its own",
    ],
)
async def test_a_plugins_pick_comes_after_the_workflows_choice(
    app: App,
    chosen: bool,
    picks: dict[tuple[str, str], str],
    may_write: bool,
    wins: str | tuple[str, str],
) -> None:
    """What the owner picked under Settings, Plugins runs a role that nothing nearer was
    chosen for, before their default. An eval's solver goes with its builder."""
    saved = {name: await app.codex() for name in ("chosen", *picks)}
    saved["default"] = await app.codex(is_default=True)
    if chosen:
        app.choose(saved["chosen"], role="builder")
    for (plugin, role), cli in picks.items():
        app.pick(plugin, role, cli, saved[plugin, role])
    app.may_write = may_write
    roles = ("builder",) if may_write else ("builder", "solver")
    assert (await app.admit(**dict.fromkeys(roles, CODEX))).status_code == 200
    used = {app.role(role).credential_id for role in roles}
    assert used == {saved[wins].credential_id}


@pytest.mark.parametrize(
    ("role", "switches", "refused"),
    [
        (Role.CONTRIBUTOR, {}, {"refinement", "eval"}),
        (Role.CONTRIBUTOR, {"workflow-refinement": "everyone"}, {"eval"}),
        (Role.ADMIN, {}, set()),
        (Role.ADMIN, {"workflow-refinement": "off"}, {"refinement"}),
    ],
    ids=["nobody switched it on", "only refinement is", "an admin", "it is off"],
)
async def test_a_job_starts_only_for_whom_its_plugin_is_switched_on(
    app: App, role: Role, switches: dict[str, str], refused: set[str]
) -> None:
    """The switch under Settings, Plugins says whose workflows are refined, and whose
    evals are built."""
    await app.codex(is_default=True)
    app.owner = Principal(user_id=OWNER, role=role)
    for plugin, launch in switches.items():
        app.store.rows.append(PluginSettings(plugin=plugin, launch=launch))
    turned_away = set()
    for job, kind in ((FIRST, "refinement"), (SECOND, "eval")):
        app.may_write = kind == "refinement"
        answer = await app.admit(job, builder=CODEX)
        if answer.status_code != 200:
            assert _code(answer) == (409, "plugin_off")
            turned_away.add(kind)
    assert turned_away == refused


async def test_a_plugins_pick_that_was_removed_is_never_replaced(app: App) -> None:
    """The refusal says where to pick another; the default is not spent instead."""
    await app.codex(is_default=True)
    app.pick(*REFINES, "codex", None)
    answer = await app.admit(planner=CODEX)
    assert _code(answer) == (409, "choice_removed")
    where = "Workflow refinement, under Settings, Plugins"
    assert where in answer.json()["detail"]["message"]


async def _gone(app: App) -> UserCredential | None:
    """The chosen credential's row was deleted, which empties the choice."""
    return None


async def _taken_back(app: App) -> UserCredential | None:
    """The owner removed it."""
    return await app.codex(revoked_at=NOW)


async def _anothers(app: App) -> UserCredential | None:
    """It is another person's, whom the refusal must not give away."""
    return await app.codex(user_id="someone-else")


async def _expired(app: App) -> UserCredential | None:
    """A key that ended."""
    ended = NOW - timedelta(days=1)
    key = CredentialKind.API_KEY
    return await app.save(CredentialProvider.OPENAI, key, SAVED_KEY, expires_at=ended)


async def _for_another_cli(app: App) -> UserCredential | None:
    """A sign-in codex cannot use."""
    return await app.save(CredentialProvider.ANTHROPIC, SIGN_IN, CLAUDE_TOKEN)


async def _proxy(app: App, **row: Any) -> UserCredential:
    """A CLI proxy that serves codex's model."""
    kind, models = CredentialKind.API_PROXY, ["gpt-6-luna"]
    return await app.save(
        CredentialProvider.OPENAI, kind, SAVED_KEY, proxy_models=models, **row
    )


@pytest.mark.parametrize(
    ("chosen", "code"),
    [
        (_gone, "choice_removed"),
        (_taken_back, "choice_removed"),
        (_anothers, "choice_removed"),
        (_expired, "choice_unusable"),
        (_for_another_cli, "choice_unusable"),
    ],
)
async def test_a_choice_that_cannot_run_is_never_replaced(
    app: App, chosen: Any, code: str
) -> None:
    """The lane's choice is gone, while the workflow's and the default would both run:
    the job is refused before GitHub is asked, and no name is given."""
    app.lane = "a"
    app.choose(await app.codex(is_default=True))
    app.choose(await chosen(app), lane="a")
    answer = await app.admit(writer=CODEX)
    assert _code(answer) == (409, code)
    assert LABEL not in answer.text
    assert (app.store.of(RefinementJob), app.github.asked) == ([], [])


async def test_a_choice_made_while_github_answers_is_not_skipped(app: App) -> None:
    """The model was checked with the credential in use a moment ago."""
    await app.codex(is_default=True)
    second = await app.codex()
    app.github.meanwhile = lambda: app.choose(second)
    assert _code(await app.admit()) == (409, "credential_unusable")
    assert app.store.of(RefinementJob) == []


def _launch_codes(*names: str) -> set[str]:
    """Each code these launch functions, and those of their module they call, refuse
    with."""
    tree = ast.parse(Path(plugin_runs.__file__).read_text())
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    codes, waiting, seen = set(), list(names), set()
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        for call in ast.walk(functions[name]):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                continue
            if call.func.id in functions:
                waiting.append(call.func.id)
            if call.func.id == "PluginRunRefused":
                (code,) = (word.value for word in call.keywords if word.arg == "code")
                codes.add(ast.literal_eval(code))
    return codes


def test_every_launch_refusal_at_admission_has_words_of_its_own() -> None:
    """A code the launch code gains and this table lacks would answer a bare 500."""
    raised = _launch_codes("check_pick_credential", "admit_role")
    assert {"route_not_offered", "gateway_required"} <= raised
    for code in raised:
        assert role_refused(code, "writer").code == code


async def test_no_connection_is_held_for_a_jobs_roles_while_github_answers(
    app: App,
) -> None:
    """Admission reads each role's credential again before it asks GitHub."""
    await app.api_key()
    held = app.github.watch(app.store)
    assert (await app.admit()).status_code == 200
    assert app.github.asked
    assert held == [False] * len(app.github.asked)
    assert {row.role for row in app.store.of(RefinementJobRole)} == set(ROLES)
    assert len(app.store.of(PluginRunGatewayRoute)) == len(ROLES)


async def test_a_job_another_request_stored_first_keeps_its_own_roles(app: App) -> None:
    """Both asks got as far as storing; the one that lost adds no role of its own."""
    await app.codex()
    await app.admit()
    first = [*app.store.of(RefinementJob), *app.store.of(RefinementJobRole)]
    for row in first:
        app.store.rows.remove(row)
    app.store.rivals = first
    assert (await app.admit()).status_code == 200
    assert app.store.of(RefinementJobRole) == first[1:]


async def test_a_returned_sign_in_is_saved_as_its_provider_renews_it(app: App) -> None:
    """An agent could have written the file: the app spends its refresh token at the
    provider and saves that answer, and nothing the file says."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    forged = _login("rt-2", planted="yes", OPENAI_API_KEY="sk-planted")
    assert (await app.send_back(forged)).status_code == 204
    assert app.openai.spent == ["rt-2"]
    kept = json.loads(await app.secrets.get(saved.secret_ref))
    assert set(kept) == {"auth_mode", "tokens", "last_refresh"}
    assert kept["tokens"] == json.loads(_login("rt-2-next"))["tokens"]


async def test_a_renewed_sign_in_comes_back_once_for_each_time_it_was_handed(
    app: App,
) -> None:
    """The app's own renewal ends the job's copy, so the role asks again before its next
    run. One sent after finish counts too, or its owner would be signed out."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    assert (await app.send_back(_login("rt-2"))).status_code == 204
    assert _code(await app.send_back(_login("rt-2"))) == (404, "no_sign_in")
    again = json.loads((await app.access()).json()["files"][AUTH_FILE])
    assert again["tokens"]["refresh_token"] == "rt-2-next"
    await app.finish()
    assert (await app.send_back(_login("rt-3"))).status_code == 204
    kept = json.loads(await app.secrets.get(saved.secret_ref))
    assert kept["tokens"]["refresh_token"] == "rt-3-next"
    assert app.openai.spent == ["rt-2", "rt-3"]


@pytest.mark.parametrize(
    ("text", "openai", "refusal"),
    [
        (_login("rt-2"), {"account": "acct-2"}, "not_a_renewal"),
        (_login("rt-2"), {"person": "person-2"}, "not_a_renewal"),
        (_login("rt-2"), {"account": None}, "not_a_renewal"),
        (_login("rt-2"), {"replaces": False}, "not_a_renewal"),
        (_login("rt-2"), {"fails": OAuthRefreshRefused("401")}, "not_a_renewal"),
        (
            _login("rt-2"),
            {"fails": OAuthRefreshUnavailable("503")},
            "provider_unavailable",
        ),
        (_login(""), {}, "not_a_renewal"),
        ("not json", {}, "not_a_renewal"),
    ],
    ids=[
        "another account",
        "another person of the account",
        "no account",
        "no new token",
        "refused",
        "provider down",
        "no token",
        "garbage",
    ],
)
async def test_what_the_provider_does_not_renew_for_the_owner_is_not_saved(
    app: App, text: str, openai: dict[str, Any], refusal: str
) -> None:
    """The file itself always names the owner's account, which proves nothing."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    vars(app.openai).update(openai)
    before = saved.secret_ref
    status = 503 if refusal == "provider_unavailable" else 409
    assert _code(await app.send_back(text)) == (status, refusal)
    assert saved.secret_ref == before
    assert await app.secrets.get(before) == _login("rt-1")
    # The next ask is judged by itself, and waits for no claim of this one.
    assert _code(await app.send_back(text)) == (status, refusal)


async def test_a_file_the_cli_did_not_renew_is_left_alone(app: App) -> None:
    """Spending its token would end the copy other roles hold, for nothing."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    before = saved.secret_ref
    assert (await app.send_back(_login("rt-1", planted="yes"))).status_code == 204
    assert (saved.secret_ref, app.openai.spent) == (before, [])
    # The one the CLI does renew later is taken at once.
    assert (await app.send_back(_login("rt-2"))).status_code == 204


async def test_a_saved_sign_in_that_names_no_account_is_not_replaced(app: App) -> None:
    """There is nothing to compare the provider's answer with, so it is not asked."""
    await app.codex(_login("rt-1", account=None))
    await app.admit()
    await app.access()
    assert _code(await app.send_back(_login("rt-2"))) == (409, "not_a_renewal")
    assert app.openai.spent == []


def _signed_in_again(app: App) -> None:
    """The owner saved a new sign-in over the one the job holds."""
    app.store.of(UserCredential)[0].secret_ref = app.newer


def _handed_newer(app: App) -> None:
    """And the role asked for access again, so it holds the new one."""
    _signed_in_again(app)
    app.role().secret_ref = app.newer


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (_signed_in_again, (409, "sign_in_replaced")),
        (_removed, (409, "sign_in_replaced")),
        (_closed, (403, "user_inactive")),
        (_late, (409, "job_ended")),
    ],
)
@pytest.mark.parametrize("during", [False, True])
async def test_what_ends_the_way_back_for_a_sign_in(
    app: App, change: Any, refusal: tuple[int, str], during: bool
) -> None:
    """Before it is sent, or while the provider answers: what the owner saved stays."""
    saved = await app.codex()
    app.newer = await app.secrets.put(_login("rt-new"))
    await app.admit()
    await app.access()
    if during:
        app.openai.meanwhile = lambda: app.store.lands(lambda: change(app))
    else:
        change(app)
    held = app.newer if change is _signed_in_again else saved.secret_ref
    assert _code(await app.send_back(_login("rt-2"))) == refusal
    assert saved.secret_ref == held
    assert app.openai.spent == (["rt-2"] if during else [])


def _told_to_wait(response: httpx.Response) -> tuple[tuple[int, str], str | None]:
    """A refusal's code, and the seconds after which to ask again."""
    return _code(response), response.headers.get("retry-after")


BUSY = (409, "sign_in_busy")


async def test_no_connection_is_held_while_the_provider_answers(app: App) -> None:
    """A slow provider would else take the pool away from every other request. A role's
    start gives this request's own back; the renewal all launches share holds one."""
    held: list[bool] = []
    app.openai.meanwhile = lambda: held.append(app.store.connected)
    await app.codex()
    await app.admit()
    assert (await app.access()).status_code == 200
    assert (await app.send_back(_login("rt-2"))).status_code == 204
    assert (app.held, held) == ([False], [False])


async def test_two_that_send_a_sign_in_back_at_once_spend_its_token_once(
    app: App,
) -> None:
    """A token spent twice can end every copy. The second hears how long the first may
    take: the provider's 20 seconds, 30 to get a connection for the answer, and 20 more
    for what comes around them."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    await app.access("critic")
    second: list[Any] = []

    async def also() -> None:
        """The same file for the same role, and for another one on this sign-in."""
        for role in ("writer", "critic"):
            second.append(_told_to_wait(await app.send_back(_login("rt-2"), role)))

    app.openai.during = also
    assert (await app.send_back(_login("rt-2"))).status_code == 204
    assert second == [(BUSY, "70")] * 2
    assert app.openai.spent == ["rt-2"]
    kept = json.loads(await app.secrets.get(saved.secret_ref))
    assert kept["tokens"]["refresh_token"] == "rt-2-next"
    # Once it is saved, asking again is judged by what is saved now.
    assert _code(await app.send_back(_login("rt-2"))) == (404, "no_sign_in")
    again = await app.send_back(_login("rt-2"), "critic")
    assert _code(again) == (409, "sign_in_replaced")


async def test_an_answer_that_took_all_the_time_it_may_is_still_saved(app: App) -> None:
    """The provider took its 20 seconds and the connection its 30, and another ask comes
    before the save has the lock. An answer lost here ends the sign-in for good."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    asked: list[Any] = []

    async def just_before_the_save() -> None:
        """The other ask, at the end of both limits."""
        app.store.now = NOW + timedelta(seconds=50)
        asked.append(await app.send_back(_login("rt-2")))

    app.openai.during = just_before_the_save
    first = await app.send_back(_login("rt-2"))
    assert (app.openai.spent, first.status_code) == (["rt-2"], 204)
    assert _told_to_wait(asked[0]) == (BUSY, "20")
    kept = json.loads(await app.secrets.get(saved.secret_ref))
    assert kept["tokens"]["refresh_token"] == "rt-2-next"


async def test_a_renewal_whose_process_died_holds_the_next_one_off_for_its_time_only(
    app: App,
) -> None:
    """Nothing can tell whether the provider was asked before the process died."""
    await app.codex()
    await app.admit()
    await app.access()
    app.openai.fails = asyncio.CancelledError()  # nothing after it runs either
    with pytest.raises(asyncio.CancelledError):
        await app.send_back(_login("rt-2"))
    app.openai.fails = None
    app.store.now = NOW + timedelta(seconds=68.5)
    assert _told_to_wait(await app.send_back(_login("rt-2"))) == (BUSY, "2")
    app.store.now = NOW + timedelta(seconds=70)
    assert (await app.send_back(_login("rt-2"))).status_code == 204


async def test_an_answer_that_comes_after_its_claim_was_replaced_is_not_saved(
    app: App,
) -> None:
    """A process that stood still past its time finds that another took over."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    before = saved.secret_ref

    async def takes_over() -> None:
        """Another ask, after the first one's time, still under way."""
        app.store.now = NOW + timedelta(seconds=70)
        app.store.lands(
            lambda: setattr(app.store.of(CredentialRenewal)[0], "claim_id", uuid4())
        )
        app.store.of(CredentialRenewal)[0].ends_at = NOW + timedelta(seconds=120)
        await app.store.commit()

    app.openai.during = takes_over
    assert _told_to_wait(await app.send_back(_login("rt-2"))) == (BUSY, "50")
    assert saved.secret_ref == before
    # The other one's claim is not this one's to end.
    assert _told_to_wait(await app.send_back(_login("rt-2"))) == (BUSY, "50")
    assert app.openai.spent == ["rt-2"]


@pytest.mark.parametrize("claimed", [True, False])
async def test_a_slow_read_of_the_saved_sign_in_takes_no_time_from_the_claim(
    app: App, claimed: bool
) -> None:
    """The claim's time is the provider's and the save's. A role that was handed a newer
    sign-in during the read does not have it renewed from the old file."""
    await app.codex()
    app.newer = await app.secrets.put(_login("rt-new"))
    await app.admit()
    await app.access()
    read = app.secrets.get

    async def slow(ref: str) -> str:
        """Ten seconds, in which the role may be handed the owner's newer sign-in."""
        app.store.now += timedelta(seconds=10)
        if not claimed:
            app.store.lands(lambda: _handed_newer(app))
        return await read(ref)

    left: list[timedelta] = []
    app.openai.meanwhile = lambda: left.append(
        app.store.of(CredentialRenewal)[0].ends_at - app.store.now
    )
    app.secrets.get = slow
    answer = await app.send_back(_login("rt-2"))
    if claimed:
        assert (answer.status_code, left) == (204, [timedelta(seconds=70)])
    else:
        assert (_code(answer), app.openai.spent) == ((409, "sign_in_replaced"), [])


async def test_an_answer_whose_claim_is_gone_hears_what_ended_it(app: App) -> None:
    """Another ask took over and saved, so there is nothing left to come back for."""
    await app.codex()
    await app.admit()
    await app.access()

    def saved_by_another() -> None:
        """What the other one's commit leaves."""
        app.store.rows.remove(app.store.of(CredentialRenewal)[0])
        app.store.of(RefinementJobRole)[0].secret_ref = None

    app.openai.meanwhile = lambda: app.store.lands(saved_by_another)
    answer = _told_to_wait(await app.send_back(_login("rt-2")))
    assert answer == ((404, "no_sign_in"), None)


async def test_an_answer_keeps_every_renewal_out_before_it_waits_for_the_job(
    app: App,
) -> None:
    """The job's row can be held past the claim's time. A launch or another ask would
    then spend the old token, and the only one that still works would be lost. The claim
    comes after the lock, as another ask takes them, so the two never wait in a ring."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    app.openai.meanwhile = app.store.taken.clear
    assert (await app.send_back(_login("rt-2"))).status_code == 204
    assert app.store.taken[:3] == [
        f"ge:credential-refresh:{saved.credential_id}",
        "credential_renewals",
        "refinement_jobs",
    ]
    kept = json.loads(await app.secrets.get(saved.secret_ref))
    assert kept["tokens"]["refresh_token"] == "rt-2-next"


async def test_an_answer_that_waited_for_a_launch_does_not_replace_what_it_saved(
    app: App,
) -> None:
    """A launch may renew the sign-in once the claim ran out; its answer came later, so
    it is the one that still works."""
    saved = await app.codex()
    app.newer = await app.secrets.put(_login("rt-launch"))
    await app.admit()
    await app.access()
    app.store.launch_lands = lambda: app.store.lands(lambda: _signed_in_again(app))
    assert _code(await app.send_back(_login("rt-2"))) == (409, "sign_in_replaced")
    assert saved.secret_ref == app.newer


@pytest.mark.parametrize(("claimed", "wait"), [(0, "20"), (9, "9")])
async def test_a_sign_in_that_a_launch_is_renewing_is_not_renewed_again(
    app: App, claimed: int, wait: str
) -> None:
    """A launch holds the lock every refresh takes and writes no claim; the job is told
    to come back once the provider must have answered it, and no request waits for the
    launch with a connection. A claim says better when that is, whoever has the lock."""
    saved = await app.codex()
    await app.admit()
    await app.access()
    app.store.launch_renews = True
    ends = app.store.now + timedelta(seconds=claimed)
    app.store.rows.append(
        CredentialRenewal(
            credential_id=saved.credential_id, claim_id=uuid4(), ends_at=ends
        )
    )
    assert _told_to_wait(await app.send_back(_login("rt-2"))) == (BUSY, wait)
    assert app.openai.spent == []
    assert app.store.tried == [f"ge:credential-refresh:{saved.credential_id}"]


async def test_a_role_without_a_sign_in_can_send_none_back(app: App) -> None:
    """An API key's role, one that never asked, and one the job does not have."""
    await app.api_key()
    await app.admit()
    await app.access()
    for role in ("writer", "critic", "judge"):
        answer = await app.send_back(_login("rt-2"), role)
        assert _code(answer) == (404, "no_sign_in")
    assert app.openai.spent == []


async def test_removing_a_credential_ends_the_keys_jobs_hold_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only refinement jobs' open keys on this credential end here; a judge's, a
    seat's and a plugin's are ended by the runs they belong to."""
    key = stored_key(secret_ref="file:" + "1" * 32)
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = session.scalar.return_value = key
    session.scalars.return_value = []
    session.sync_session = SimpleNamespace(info={})
    for name in (
        "lock_credential_admission_scope",
        "lock_secret_registry",
        "mark_access_looks",
        "forget_sign_in",
    ):
        monkeypatch.setattr(credentials, name, AsyncMock())
    monkeypatch.setattr(credentials, "wake_dispatcher_on_commit", MagicMock())

    await credentials.revoke_credential(
        session, credential_id=key.credential_id, user_id=OWNER
    )

    (ends,) = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Update)
        and call.args[0].entity_description["entity"] is PluginRunGatewayRoute
    ]

    def ended(role: str, credential_id: UUID = key.credential_id, **row: Any) -> bool:
        """Whether the revoke ends this route."""
        route = PluginRunGatewayRoute(
            run_id=uuid4(), role=role, credential_id=credential_id, **row
        )
        return passes(route, ends)

    assert ended("refinement/writer")
    assert not any(map(ended, (DEFAULT_ROLE, JUDGE_ROLE, "seat/a", "refinement")))
    assert not ended("refinement/writer", uuid4())
    assert not ended("refinement/writer", ended_at=NOW)


def test_the_cleanup_ends_the_keys_of_a_job_nobody_finished_in_time() -> None:
    """A job whose machine died leaves its keys open; the pass takes them once the job's
    access is over, and no running job's, no ended key and no plugin run's."""
    late, running = (
        RefinementJob(job_id=uuid4(), admitted_at=NOW - age)
        for age in (JOB_ACCESS, JOB_ACCESS - timedelta(seconds=1))
    )
    read = sa.select(PluginRunGatewayRoute).where(expired_refinement_route())

    def taken(job: RefinementJob, role: str, **values: Any) -> bool:
        """Whether the pass takes this route of *job*."""
        route = PluginRunGatewayRoute(run_id=job.job_id, role=role, **values)
        return passes((route, job), read, now=NOW)

    assert taken(late, "refinement/writer")
    assert not taken(running, "refinement/writer")
    assert not taken(late, "refinement/writer", ended_at=NOW)
    assert not taken(late, "refinement/writer", released_at=NOW)
    assert not taken(late, DEFAULT_ROLE)


async def test_antigravity_refuses_saved_api_key(app: App) -> None:
    """An existing explicit key cannot admit an Antigravity role."""
    cli = "antigravity-cli"
    app.choose(await app.api_key(), cli=cli)
    answer = await app.admit(writer={"cli": cli, "model": "neon"})
    assert _code(answer) == (409, "choice_unusable")
    assert app.store.of(RefinementJob) == []
