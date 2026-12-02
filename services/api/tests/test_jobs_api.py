"""`POST /jobs` -- the lab's front door (ticket 014, SPEC 8.7 item 1).

The service-level behaviour is `services/worker/tests/test_job_submission.py`.
What is defended here is the seam an actual caller meets: who may submit, what a
refusal looks like on the wire, and whether a job is still answerable after the
process that accepted it is gone.

**The refusal is the reason this file exists.** SPEC 5.5 says the pre-flight
ceiling check is the only point at which spend can still be refused, and a
refusal nobody receives is not a refusal. So the 402 test runs the *real*
`NoopCostMeter` -- real arithmetic on a real `SpendCeiling`, only the balance is
configured -- rather than a stub that always says no. A stub would prove the
route catches an exception; this proves the ceiling produces one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from test_platform_catalogs import _catalog

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    UserCredential,
)
from ge_api.deps import get_harness_registry
from ge_api.services.bundles import ingest_bundle
from ge_api.services.credentials import register_credential
from ge_api.services.jobs import (
    JobSubmissionRefused,
    estimate_task_job_usd,
)
from ge_api.services.platform_catalogs import store_platform_catalog
from ge_api.testing import (
    as_user,
    write_bundle,
)
from ge_core.adapters.factory import build_services
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings, Settings
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    installed_source_sha256,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
)
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelPrice,
    ModelTarget,
)


class _PreparedOpenRouterGateway:
    def __init__(self) -> None:
        self.selections = []
        self.finished = []

    async def list_models(self, credential, freshness):  # pragma: no cover
        raise AssertionError("submission must use prepare_run")

    async def prepare_run(
        self, selection, credential, ceiling, *, spent_usd: float = 0.0
    ):
        from decimal import Decimal

        from ge_core.models.credential import CredentialProvider
        from ge_core.ports.model_gateway import (
            GatewayKind,
            ModelPrice,
            ModelRoute,
            ModelRouteTarget,
            ProviderRuntimeRoute,
        )

        self.selections.append(selection)
        observed = datetime.now(UTC)
        price = ModelPrice(
            input_usd_per_token=Decimal("0.000001"),
            output_usd_per_token=Decimal("0.000002"),
            observed_at=observed,
        )
        total = Decimal(selection.attempts * len(selection.targets)) * Decimal("0.3")
        decision = ceiling.check(estimated_usd=float(total), spent_usd=spent_usd)
        if not decision.allowed:
            from ge_core.ports.meter import SpendRefused

            raise SpendRefused(decision)
        return ModelRoute(
            route_id=uuid4(),
            gateway_kind=GatewayKind.DIRECT_OPENROUTER,
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id,
            credential_source=credential.source,
            endpoint="https://openrouter.example/api/v1",
            catalog_observed_at=observed,
            fresh_until=observed + timedelta(minutes=5),
            targets=tuple(
                ModelRouteTarget(
                    ordinal=ordinal,
                    harness=target.harness,
                    provider_model_id=target.provider_model_id,
                    harbor_model_name=f"openrouter/{target.provider_model_id}",
                    price=price,
                )
                for ordinal, target in enumerate(selection.targets)
            ),
            total_estimated_usd=total,
            runtime=ProviderRuntimeRoute(
                api_key_env="OPENROUTER_API_KEY",
                base_url_env="OPENROUTER_BASE_URL",
                base_url="https://openrouter.example/api/v1",
            ),
        )

    async def finish_run(self, route, usage):
        self.finished.append((route, usage))


class _RecordingGatewayRouteLifecycle:
    def __init__(self) -> None:
        self.prepared: list[GatewayRouteRequest] = []

    @property
    def gateway_id(self) -> str:
        return "https://gateway.example"

    def secret_ref(self, job_id: UUID) -> str:
        return f"secret://gateway/{job_id}"

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        self.prepared.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id=f"token-{request.job_id}",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route):  # pragma: no cover - worker concern
        raise AssertionError("the API must not resolve a gateway secret")

    async def release(self, route) -> None:  # pragma: no cover - rollback concern
        raise AssertionError("a successful submission must retain its route")


async def _store_openrouter_list(session) -> None:
    """Store OpenRouter's public list fresh, as the worker leaves it at start, so a
    launch reads its row and never asks the gateway doubles above for the list."""
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "openai/gpt-4.1")
    )


CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
_PRIVATE_KEY_BODY = "g" * 40
_PRIVATE_KEY = (
    f"-----BEGIN PRIVATE KEY-----\n{_PRIVATE_KEY_BODY}\n-----END PRIVATE KEY-----"
)


@pytest.fixture
async def task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


def _with_meter(api_app, tmp_path: Path, *, max_job_usd: float | None) -> None:
    """Point the app at a meter with a real ceiling, and its own data dir.

    `data_dir` moves with it so a submitted job's bundle path is inside the
    test's directory rather than the developer's `~/.ge`.
    """
    settings = Settings(
        data_dir=tmp_path / "data",
        meter=MeterSettings(default_max_job_usd=max_job_usd),
    )
    # `replace` rather than a field-by-field `Services(...)`: the container gains
    # ports over time, and a literal constructor here breaks these tests the day
    # someone adds one, for reasons unrelated to what they assert.
    api_app.state.services = replace(
        build_services(settings),
        storage=api_app.state.services.storage,
        meter=NoopCostMeter(settings.meter),
    )


def _with_gateway_registry(
    api_app, *, smoke_proven: bool, smoke_harness: str = "goose"
) -> None:
    smoke_model = {
        "codex": "openrouter/openai/gpt-4.1",
        "goose": "openrouter/openai/gpt-4.1",
        "claude-code": "openrouter/inclusionai/ling-3.0-flash-fin:free",
        "terminus-2": "openrouter/openai/gpt-4.1",
        "mini-swe-agent": "openrouter/openai/gpt-4.1",
        "swe-agent": "openrouter/openai/gpt-4.1",
    }[smoke_harness]
    rows = tuple(
        HarnessRegistryRow(
            name=support.harness,
            classification=support.routing_class,
            routing_mechanism=support.routing_mechanism,
            accepted_providers=tuple(sorted(support.accepted_providers)),
            model_name_separator=support.model_name_separator,
            credential_channel=support.key_resolution,
            source_sha256=installed_source_sha256(support.harness),
            gateway_protocol=support.gateway_protocol,
            gateway_blocker=support.gateway_blocker,
            gateway_smoke_proven=(smoke_proven and support.harness == smoke_harness),
            gateway_smoke_model=(
                smoke_model
                if smoke_proven and support.harness == smoke_harness
                else None
            ),
        )
        for support in PINNED_HARNESS_PROVIDER_SUPPORT.values()
    )
    view = HarnessRegistryView(
        rows=rows, freshness="fresh", generated_at=datetime.now(UTC)
    )

    async def registry() -> HarnessRegistryView:
        return view

    api_app.dependency_overrides[get_harness_registry] = registry


DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()


ANTHROPIC_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/anthropic-models-2026-10-22.json"
).read_bytes()


async def _with_anthropic_byok(
    api_app,
    session,
    tmp_path: Path,
    *,
    seen: list[httpx.Request],
    listing: httpx.Response | None = None,
) -> UserCredential:
    """An Anthropic key through the real listing adapter over the recorded
    `/v1/models` body; OpenRouter's public catalog prices it (2026-10-22)."""
    from decimal import Decimal

    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import AnthropicModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS

    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _with_gateway_registry(api_app, smoke_proven=True)
    credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="anthropic",
        secret="sk-ant-api03-test-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="jobs-api-anthropic",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        """The recorded Anthropic listing, noting each request."""
        seen.append(request)
        return listing or httpx.Response(200, content=ANTHROPIC_MODELS_BODY)

    class OpenRouterCatalog:
        """OpenRouter's public catalog with one priced Claude model."""

        async def list_models(self, selected, freshness):
            """The fixed catalog this fake answers with."""
            now = datetime.now(UTC)
            return ModelCatalog(
                provider=CredentialProvider.OPENROUTER,
                credential_id=None,
                endpoint="https://openrouter.ai/api/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="anthropic/claude-haiku-5.5",
                        harbor_model_name="openrouter/anthropic/claude-haiku-5.5",
                        display_name="Anthropic: Claude Haiku 5.5",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.0000001"),
                            output_usd_per_token=Decimal("0.0000005"),
                            input_cache_read_usd_per_token=Decimal("0.00000001"),
                            input_cache_write_usd_per_token=Decimal("0.000000125"),
                            observed_at=now,
                        ),
                    ),
                ),
                observed_at=now,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    row = MODEL_PROVIDERS["anthropic"]
    api_app.state.model_catalogs = ModelCatalogService(
        {
            "anthropic": AnthropicModelsCatalog(
                row,
                api_app.state.services.secrets,
                transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            ),
            "openrouter": OpenRouterCatalog(),
        },
        # Production lists claude-code first, the row a key's listing must not take.
        {
            "claude-code": MODEL_PROVIDERS["claude-code"],
            "anthropic": row,
            "openrouter": MODEL_PROVIDERS["openrouter"],
        },
    )
    return credential


def test_a_harness_that_takes_a_providers_key_natively_keeps_its_native_route() -> None:
    """claude-code takes an Anthropic key itself, so the key never becomes an
    own-key gateway route there; goose has no native path and takes one."""
    from ge_api.services.jobs import _own_key_row_for

    model = "anthropic/claude-haiku-5-5"
    assert _own_key_row_for(ModelTarget("claude-code", model)) is None
    row = _own_key_row_for(ModelTarget("goose", model))
    assert row is not None and row.credential_provider is CredentialProvider.ANTHROPIC


def test_nop_has_zero_platform_estimate() -> None:
    assert (
        estimate_task_job_usd(
            agents=["nop"],
            models=None,
            n_attempts=3,
            tokens_per_trial=100_000,
            usd_per_million_tokens=15.0,
        )
        == 0.0
    )


def test_oracle_estimate_accounts_for_its_paid_judge() -> None:
    assert estimate_task_job_usd(
        agents=["oracle"],
        models=None,
        n_attempts=3,
        tokens_per_trial=100_000,
        usd_per_million_tokens=15.0,
    ) == pytest.approx(4.5)


async def _task_version(session, bundle_storage, tmp_path, *, label: str, steps: str):
    """Another version of `acme/widget`, its task.toml extended with *steps*."""
    root = write_bundle(tmp_path / f"bundle-{label}")
    task_toml = root / "task.toml"
    task_toml.write_text(
        task_toml.read_text().replace(
            'description = "Q3 ledger reconciliation"', f'description = "{label}"'
        )
        + steps
    )
    return (await ingest_bundle(session, bundle_storage, CONTRIBUTOR, root)).task


async def _openai_key(client, label: str = "openai_key") -> str:
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": label,
            "secret": "sk-proj-" + "R7mQ4xZ" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


def _remote_ref(job_id: UUID) -> str:
    # Production shape (`gcp_batch_runner` terminal ingest, PR 244 review):
    # `cas:<TypedAgentPhase.output_digest>:<job_id>`, digest `sha256:<hex>`.
    return f"cas:sha256:{'a' * 64}:{job_id}"


def _admit_on(monkeypatch, admitted: list[str], kwargs: dict[str, object]) -> None:
    """The retry route's lane admission, recording each lane it was asked for."""

    async def admit(selection, **_kwargs):
        """Admit *selection* as `resolve_sandbox` would, with fixed kwargs."""
        admitted.append(selection.provider)
        return selection.provider, dict(kwargs)

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", admit)

    async def ready(*_args, **_kwargs) -> list[str]:
        """The named lane passes its live readiness check."""
        return []

    monkeypatch.setattr(
        "ge_api.routers.trials.remote_lane_reasons", ready, raising=False
    )


async def _listed_codex(
    session, credential_id, *, slugs: list, version: str = "0.159.3"
) -> None:
    """The codex models the main VM listed for this sign-in at `version`."""
    from ge_api.testing import seed_cli_listing

    credential = await session.get(UserCredential, UUID(str(credential_id)))
    await seed_cli_listing(
        session, credential, harness="codex", version=version, slugs=slugs
    )


def test_launch_option_kwargs_admit_generic_options_and_the_effort_alias() -> None:
    """Launch options (layer 2): kwargs are admitted against the pinned agent's
    declared options; `model_effort` is an alias for the row's effort kwarg."""
    from ge_api.services.jobs import LaunchOptionAdmission, launch_option_kwargs
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogModel

    codex = MODEL_PROVIDERS["codex"]
    claude = MODEL_PROVIDERS["claude-code"]
    spark = CatalogModel(
        provider_model_id="gpt-5.3-codex-spark",
        harbor_model_name="openai/gpt-5.3-codex-spark",
        display_name="Spark",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
    )
    astra = CatalogModel(
        provider_model_id="gpt-6-astra",
        harbor_model_name="openai/gpt-6-astra",
        display_name="Astra",
        efforts=("low", "medium", "high", "xhigh", "max", "ultra"),
    )
    tierless = CatalogModel(
        provider_model_id="gpt-basic",
        harbor_model_name="openai/gpt-basic",
        display_name="Basic",
    )

    def kwargs(row, agent, options=None, **extra):
        return launch_option_kwargs(
            row, agent=agent, agent_options=options or {}, **extra
        )

    assert kwargs(codex, "codex", catalog_models=[spark]) == {}
    # The alias and the generic key land on the same Harbor kwarg.
    assert kwargs(
        codex, "codex", model_effort="xhigh", catalog_models=[spark, astra]
    ) == {"reasoning_effort": "xhigh"}
    assert kwargs(
        codex,
        "codex",
        {"reasoning_effort": "xhigh", "web_search": "live"},
        catalog_models=[spark],
    ) == {"reasoning_effort": "xhigh", "web_search": "live"}
    # No catalog match (runtime-default model): the row vocabulary is the only rule.
    assert kwargs(codex, "codex", model_effort="ultra") == {"reasoning_effort": "ultra"}
    with pytest.raises(JobSubmissionRefused, match="disagrees with agent_options"):
        kwargs(codex, "codex", {"reasoning_effort": "low"}, model_effort="high")
    # Every fanned-out model must offer a catalog-bound value; no tiers means none.
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(
            codex, "codex", {"reasoning_effort": "ultra"}, catalog_models=[astra, spark]
        )
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(codex, "codex", model_effort="high", catalog_models=[tierless])
    with pytest.raises(JobSubmissionRefused, match="reasoning_effort does not accept"):
        kwargs(codex, "codex", model_effort="turbo")
    with pytest.raises(
        JobSubmissionRefused, match="does not accept launch option test_cmd"
    ):
        kwargs(codex, "codex", {"test_cmd": "make test"})
    with pytest.raises(
        JobSubmissionRefused, match="claude-code does not accept a model"
    ):
        kwargs(claude, "claude-code", model_effort="high")
    with pytest.raises(
        JobSubmissionRefused, match="nop does not accept a model effort"
    ):
        kwargs(None, "nop", model_effort="high")
    # Declared kinds coerce JSON strings; policy-denied names never admit.
    assert kwargs(
        claude, "claude-code", {"max_turns": "12", "reasoning_effort": "max"}
    ) == {"max_turns": 12, "reasoning_effort": "max"}
    assert kwargs(None, "aider", {"cache_prompts": "true"}) == {"cache_prompts": True}
    with pytest.raises(JobSubmissionRefused, match="launch option max_budget_usd"):
        kwargs(claude, "claude-code", {"max_budget_usd": 3})
    # A pass-through effort's only vocabulary is a catalog model's tiers: with none
    # in hand (a native route these agents have no row for), it is refused.
    assert kwargs(
        None, "mini-swe-agent", {"reasoning_effort": "high"}, catalog_models=[spark]
    ) == {"reasoning_effort": "high"}
    for agent in ("mini-swe-agent", "swe-agent", "aider"):
        with pytest.raises(
            JobSubmissionRefused, match="not offered for the picked model"
        ):
            kwargs(None, agent, {"reasoning_effort": "bogus value"})

    grok = MODEL_PROVIDERS["grok"]
    grok_47 = CatalogModel(
        provider_model_id="grok-4.7",
        harbor_model_name="xai/grok-4.7",
        display_name="Grok 4.7",
        context_length=256_000,
        context_windows=(256_000, 500_000),
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
    )
    assert kwargs(grok, "grok-build", catalog_models=[grok_47]) == {}
    assert kwargs(
        grok,
        "grok-build",
        {"reasoning_effort": "high", "context_window": 500_000},
        catalog_models=[grok_47],
    ) == {"reasoning_effort": "high", "context_window": 500_000}
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(
            grok,
            "grok-build",
            {"reasoning_effort": "high", "context_window": 300_000},
            catalog_models=[grok_47],
        )
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(
            grok,
            "grok-build",
            {"context_window": 256_000},
            admission=LaunchOptionAdmission.EXACT_TARGET,
        )
    # A fresh native submission with no picked model is fail-closed.
    with pytest.raises(JobSubmissionRefused, match="not offered for the picked model"):
        kwargs(grok, "grok-build", {"context_window": 256_000})
    # Harbor Checks re-admits a saved native pick, already validated when saved.
    assert kwargs(
        grok,
        "grok-build",
        {"context_window": 256_000},
        admission=LaunchOptionAdmission.SAVED_PICK,
    ) == {"context_window": 256_000}
    # Only the current-catalog admission carries catalog rows.
    with pytest.raises(ValueError, match="only the current-catalog admission"):
        kwargs(
            grok,
            "grok-build",
            {"context_window": 256_000},
            admission=LaunchOptionAdmission.SAVED_PICK,
            catalog_models=[grok_47],
        )
    with pytest.raises(ValueError, match="only the current-catalog admission"):
        kwargs(
            grok,
            "grok-build",
            {"context_window": 256_000},
            admission=LaunchOptionAdmission.EXACT_TARGET,
            catalog_models=[grok_47],
        )


_ANTHROPIC_UNSCOPED_KEY_REFUSAL = (
    b'{"type":"error","error":{"type":"invalid_request_error","message":"This API '
    b"key is not scoped to a workspace, so this request must include the "
    b'anthropic-workspace-id header with the ID of the workspace."}}'
)


def _anthropic_catalog_by_kind(request: httpx.Request) -> httpx.Response:
    """Anthropic's answers as recorded 2026-09-27: an organization-level key is
    refused with 400, and an OAuth subscription token lists its models."""
    if "x-api-key" in request.headers:
        return httpx.Response(400, content=_ANTHROPIC_UNSCOPED_KEY_REFUSAL)
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "type": "model",
                    "id": "claude-sonnet-5",
                    "display_name": "Claude Sonnet 5",
                    "created_at": "2026-08-01T00:00:00Z",
                }
            ],
            "has_more": False,
            "first_id": "claude-sonnet-5",
            "last_id": "claude-sonnet-5",
        },
    )


# -- each sign-in's own stored list (plan U7, KTD2) ---------------------------
# Admission once listed with whichever credential the roster preferred (PRs
# 262/264/391); each sign-in now has its own list, read at the launch's version.


async def _listed(session, credential_id, *, harness: str, slugs: list) -> None:
    """The list the main VM recorded for this sign-in (Claude's is unversioned)."""
    from ge_api.testing import seed_cli_listing

    credential = await session.get(UserCredential, UUID(str(credential_id)))
    version = "*" if harness == "claude-code" else "0.159.3"
    await seed_cli_listing(
        session, credential, harness=harness, version=version, slugs=slugs
    )


async def _launch(client, task, credential_id, *, agent: str, model: str):
    """POST one job for `agent` and `model` on the given sign-in."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": [agent],
            "credential_id": str(credential_id),
            "models": [model],
            **(
                {"agent_options": {"reasoning_effort": "high"}}
                if agent == "claude-code"
                else {}
            ),
        },
        headers=as_user("dev-contributor"),
    )


def test_jobs_never_imports_the_sandbox_service() -> None:
    """Review: sandbox imports jobs, so a jobs -> sandbox edge, even a lazy one,
    is a cycle; the route injects lane admission instead."""
    import ast
    import inspect

    import ge_api.services.jobs as jobs_module

    tree = ast.parse(inspect.getsource(jobs_module))
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "ge_api.services.sandbox" not in imported
