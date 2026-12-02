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

import asyncio
import builtins
import dataclasses
import json
import os
import shutil
import tarfile
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from harbor.trial.container_state import write_record
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload
from test_platform_catalogs import _catalog

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    DraftRevisionRun,
    Job,
    JobCredential,
    JobGatewayRoute,
    JobSandboxGpu,
    JobSandboxImage,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
    UserCredential,
)
from ge_api.deps import get_api_config, get_harness_registry
from ge_api.services.authoring import create_or_resume_new_draft
from ge_api.services.bundles import ingest_bundle
from ge_api.services.credentials import register_credential
from ge_api.services.dataset_images import record_registry_image
from ge_api.services.endpoints import SelfHostedAliasFacts
from ge_api.services.gate import GATE_KIND
from ge_api.services.jobs import (
    GRADING_OUTPUTS_UNAVAILABLE,
    JobSubmissionRefused,
    bounded_tree_digest,
    estimate_task_job_usd,
    prepare_grading_retry,
    retry_agent_job,
    retry_grading_job,
    shipped_output_digest,
    shipped_regrade_root,
    submit_task_job,
)
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.platform_catalogs import store_platform_catalog
from ge_api.services.run_outputs import (
    LOCAL_SHIP_PHASE,
    record_shipped,
    ship_run_folder,
)
from ge_api.services.trial_analysis import TRIAL_ANALYZE_KIND
from ge_api.settings import ApiSettings, get_api_settings
from ge_api.testing import (
    allow_only_lanes,
    as_user,
    local_trial_dir,
    ship_local_run,
    write_bundle,
)
from ge_core.adapters.factory import build_services
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import IdentityBackend, MeterSettings, Settings
from ge_core.harbor.batch_evidence import tree_digest
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    installed_source_sha256,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.models.task import TaskVisibility
from ge_core.ports.gateway_route import (
    GatewayProtocol,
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
from ge_core.ports.runner import RunHandle, RunStatus, RuntimeState
from ge_worker.testing import drive, launch_next


class _PreparedOpenRouterGateway:
    def __init__(self) -> None:
        self.selections = []
        self.finished = []

    async def list_models(self, credential, freshness):  # pragma: no cover
        raise AssertionError("submission must use prepare_run")

    async def prepare_run(
        self, selection, credential, ceiling, *, spent_usd: float = 0.0
    ):
        from datetime import timedelta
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


class _ValidatingOpenRouterGateway(_PreparedOpenRouterGateway):
    async def prepare_run(
        self, selection, credential, ceiling, *, spent_usd: float = 0.0
    ):
        if any(
            target.provider_model_id == "missing/model" for target in selection.targets
        ):
            raise ValueError("OpenRouter model is unavailable: missing/model")
        return await super().prepare_run(
            selection, credential, ceiling, spent_usd=spent_usd
        )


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


async def _with_cheaperinference_byok(
    api_app,
    session,
    tmp_path: Path,
    *,
    price_age: timedelta = timedelta(0),
    catalog_calls: list[object] | None = None,
    fail_catalog_after: int | None = None,
    cache_write_usd_per_token: str = "0.00000002",
    request_usd: str | None = None,
) -> UserCredential:
    """One cheaperinference own-key catalog. `request_usd` is its per-request fee."""
    from decimal import Decimal

    from ge_core.adapters.model_catalogs import ModelCatalogService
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
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="cheaperinference",
        secret="ci-test-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="jobs-api-cheaperinference",
    )
    observed = datetime.now(UTC)

    class Catalog:
        async def list_models(self, selected, freshness):
            if catalog_calls is not None:
                catalog_calls.append(selected)
            if (
                fail_catalog_after is not None
                and catalog_calls is not None
                and len(catalog_calls) > fail_catalog_after
            ):
                raise AssertionError("active replay must not refresh the catalog")
            assert selected is not None
            assert selected.credential_id == credential.credential_id
            return ModelCatalog(
                provider=CredentialProvider.CHEAPERINFERENCE,
                credential_id=credential.credential_id,
                endpoint="https://api.cheaperinference.com/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="gpt-4.1-nano",
                        harbor_model_name="cheaperinference/gpt-4.1-nano",
                        display_name="gpt-4.1-nano",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.000000085"),
                            output_usd_per_token=Decimal("0.00000034"),
                            input_cache_read_usd_per_token=Decimal("0.00000001"),
                            input_cache_write_usd_per_token=Decimal(
                                cache_write_usd_per_token
                            ),
                            observed_at=observed - price_age,
                            **(
                                {}
                                if request_usd is None
                                else {"request_usd": Decimal(request_usd)}
                            ),
                        ),
                    ),
                ),
                observed_at=observed,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    api_app.state.model_catalogs = ModelCatalogService(
        {"cheaperinference": Catalog()},
        {"cheaperinference": MODEL_PROVIDERS["cheaperinference"]},
    )
    return credential


DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()


async def _with_deepseek_byok(
    api_app, session, tmp_path: Path, *, seen: list[httpx.Request] | None = None
) -> UserCredential:
    """A DeepSeek key through the real OpenAI-compatible adapter, answering
    with the recorded live `/models` body (460)."""
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog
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
        provider=CredentialProvider.DEEPSEEK,
        kind=CredentialKind.API_KEY,
        label="deepseek",
        secret="sk-deepseek-test-key-A9x_Kd3Qw8Ex2m",
        salt="jobs-api-deepseek",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    row = MODEL_PROVIDERS["deepseek"]
    api_app.state.model_catalogs = ModelCatalogService(
        {
            "deepseek": OpenAICompatibleModelsCatalog(
                row,
                api_app.state.services.secrets,
                transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            )
        },
        {"deepseek": row},
    )
    return credential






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




























def _hosted(api_app) -> None:
    """Outside `local` every identity is real, so the platform key is the owner's."""
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )


def _local_oidc(api_app) -> None:
    """Select local OIDC spend policy with existing authenticated-principal fixtures."""
    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={
            "backend": IdentityBackend.OIDC,
            "workos_client_id": "client_synthetic_spend",
            "oidc_issuer": "https://api.workos.com/user_management/client_synthetic_spend",
        }
    )
    api_app.state.services = replace(
        services,
        settings=services.settings.model_copy(
            update={"environment_name": "local", "identity": identity}
        ),
    )


def _platform_gateway_app(api_app, tmp_path: Path) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=10.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="terminus-2")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    _hosted(api_app)


_PLATFORM_RUN = {
    "targets": [
        {"harness": "terminus-2", "provider_model_id": "deepseek/deepseek-chat"}
    ],
    "gateway": "litellm",
}


















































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










































async def _failed_openrouter_source(client, api_app, session, task, tmp_path):
    _with_meter(api_app, tmp_path, max_job_usd=10)
    api_app.state.services = replace(
        api_app.state.services, model_gateway=_PreparedOpenRouterGateway()
    )
    await _store_openrouter_list(session)
    original = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "original_route_key",
            "secret": "sk-or-v1-original-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m",
        },
        headers=as_user("dev-contributor"),
    )
    assert original.status_code == 201, original.text
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "aider", "provider_model_id": "openai/gpt-4.1"}],
            "credential_id": original.json()["credential_id"],
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()
    return source


























async def _failed_grading_source(
    client, api_app, session, task, tmp_path, *, suffix: str, prepare=None
):
    """A failed job with a retained trial; *prepare* edits it before it ships."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source.litellm_key = "plaintext-platform-key-must-not-be-replayed"
    trial_name = f"widget__{suffix}"
    trial_dir = local_trial_dir(
        tmp_path / f"grading-source-{suffix}", source, trial_name
    )
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    if prepare is not None:
        prepare(trial_dir)
    # The worker ships the finished folder (457); a regrade reads only that tree.
    await ship_local_run(session, source, api_app.state.services.storage)
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        trial_name=trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        exception_type="VerifierTimeoutError",
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(trial)
    await session.flush()
    return source, trial, trial_dir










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


_SHARED_STEP = (
    '\n[[steps]]\nname = "phase-one"\n[steps.verifier]\nenvironment_mode = "shared"\n'
)
_SEPARATE_STEP = '\n[[steps]]\nname = "phase-one"\n'


async def _reship(api_app, session, trial: Trial) -> None:
    """Ship the trial's job folder again after a test reshaped it, as the worker
    ships a finished run (457): a regrade reads only the shipped tree."""
    source = await session.get(JobSubmission, trial.job_id)
    assert source is not None
    await ship_local_run(session, source, api_app.state.services.storage)


def _as_multi_step_tree(trial_dir: Path) -> None:
    """Move a recorded trial's agent outputs under `steps/phase-one/`, where Harbor
    writes them for a multi-step trial (Nemotron 9936ea3f: no top-level agent/)."""
    step = trial_dir / "steps" / "phase-one"
    step.mkdir(parents=True)
    (trial_dir / "agent").rename(step / "agent")
    (trial_dir / "artifacts").rename(step / "artifacts")


_STEP_PAYLOAD = {
    "agent_result": None,
    "step_results": [{"step_name": "phase-one", "agent_result": {"completed": True}}],
}








































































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


async def _google_key(client, label: str = "google_key") -> str:
    """Store a Google API key for the contributor; returns its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": label,
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


_GOOGLE_NAMED_SELECTOR_REFUSAL = (
    "google credentials can judge only when the job names no judge selector"
)






async def _compute_token(client, monkeypatch, secret_suffix: str) -> str:
    """Store a Hugging Face token without calling Hugging Face; returns its id."""

    async def accept(provider, kind, secret, store):
        """Stand in for the provider's identity check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "huggingface",
            "kind": "api_key",
            "secret": "hf_" + "Tq4Zx9Lm" * 5 + secret_suffix,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


































def _as_the_ec2_lane_wrote_it(source: JobSubmission) -> None:
    """Shape *source* like prod's three ec2 rows (2026-10-03): no GCP estate, a sized
    instance, and an output folder path on the hosted VM's disk, absent here."""
    source.environment = "ec2"
    source.sandbox_project_id = None
    source.sandbox_region = None
    source.sandbox_machine_type = "m7i-flex.xlarge"
    source.sandbox_vcpus = 4
    source.sandbox_memory_mib = 10240
    source.sandbox_disk_gib = 100
    source.output_dir = f"/data/runs/ec2/{source.job_id}/jobs/{source.job_id}"
    source.retained_output_ref = None
















def _replacement_trial(task, job_id, trial_name):
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )










async def _shipped_grading_source(
    client, api_app, session, task, tmp_path, *, suffix: str
):
    """457: a docker source with the real `LocalHarborRunner` folder shape
    (`local_run_folder`), so `ship_run_folder` uploads it as the worker does."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    source.environment = "docker"
    job_dir = tmp_path / f"docker-run-{suffix}" / str(source.job_id)
    output_dir = job_dir / "jobs" / str(source.job_id)
    trial_name = f"widget__{suffix}"
    trial_dir = output_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    output_dir.mkdir(exist_ok=True)
    (output_dir / "result.json").write_text("{}")
    source.output_dir = str(output_dir)
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        trial_name=trial_name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        exception_type="VerifierTimeoutError",
        harbor_payload={"agent_result": {"completed": True}},
        submitted_by="dev-contributor",
    )
    session.add(trial)
    await session.flush()
    return source, trial, job_dir






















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












async def _remote_source_of_shipped_tree(
    client, api_app, session, task, tmp_path, suffix
):
    """A gcpbatch source whose retained output is a real tree in the bucket, so a
    docker regrade can rebuild its trial (the docker run's shipped tree, refiled)."""
    source, trial, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix=suffix
    )
    shipped = shipped_output_digest(source)
    assert shipped is not None
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = f"cas:{shipped}:{source.job_id}"
    source.provider_phases = []
    source.harbor_job_config = {
        **source.harbor_job_config,
        "agents": [{"name": "nop"}],
        "n_attempts": 1,
    }
    await session.flush()
    return source, trial




















def _catalog_service():
    """The catalog service with no fakes: codex reads the sign-in's stored rows."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service

    return build_model_catalog_service(object())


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
















#: The estate a GCP Batch admission names, as `resolve_sandbox` returns it.
_BATCH_KWARGS = {
    "project_id": "general-envs-poc-20260824",
    "region": "us-east1",
    "machine_type": "e2-standard-4",
    "disk_gb": 100,
}


async def _lane_ready(*_args, **_kwargs) -> list[str]:
    """A lane whose readiness has no refusal: for tests about other refusals."""
    return []




















# -- each sign-in's own stored list (plan U7, KTD2) ---------------------------
# Admission once listed with whichever credential the roster preferred (PRs
# 262/264/391); each sign-in now has its own list, read at the launch's version.

_SIGN_INS = {
    ("anthropic", "api_key"): "sk-ant-api03-" + "Q4mZ7pLx" * 8,
    ("anthropic", "oauth_subscription"): "sk-ant-oat01-" + "A9x_Kd3" * 8,
    ("openai", "api_key"): "sk-proj-" + "S1bL1ngK" * 6,
    ("openai", "oauth_subscription"): json.dumps(
        {
            "tokens": {
                "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                "refresh_token": "rt_" + "S1bL1ng" * 6,
            }
        }
    ),
}


async def _register_sign_in(
    client, provider: str, kind: str, label: str, n: int = 0
) -> str:
    """Register one sign-in through Settings; `n` makes its secret distinct."""
    secret = _SIGN_INS[(provider, kind)]
    if n:
        secret = secret.replace("S1bL1ng", f"S{n}bL1ng").replace("A9x_", f"A{n}x_")
        secret = secret.replace("Q4mZ7pLx", f"Q{n}mZ7pLx")
    created = await client.post(
        "/settings/credentials",
        json={"provider": provider, "kind": kind, "label": label, "secret": secret},
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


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










#: agy's token-file shape, stored verbatim by the vault; values are fake.
_AGY_SIGN_IN = json.dumps(
    {
        "token": {
            "access_token": "fake-access",
            "token_type": "Bearer",
            "refresh_token": "fake-refresh",
            "expiry": "2026-09-30T20:00:00Z",
        },
        "auth_method": "fake",
        "id_token": "fake.id.token",
    }
)


async def _agy_sign_in_listing(client, session) -> str:
    """An Antigravity sign-in whose stored list holds one folded base and a Claude
    slug, as `parse_tab_separated` records them (2026-10-02)."""
    from ge_api.testing import seed_cli_listing

    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "antigravity",
            "kind": "oauth_subscription",
            "label": "agy",
            "secret": _AGY_SIGN_IN,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="antigravity-cli",
        version="1.2.14",
        slugs=[("gemini-3.8-flash", ["high", "medium", "low"]), "claude-sonnet-4-6"],
    )
    return credential_id


async def _launch_agy(client, task, credential_id, model: str, **body):
    """POST one agy job for `model` on the given sign-in."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["antigravity-cli"],
            "credential_id": credential_id,
            "models": [model],
            **body,
        },
        headers=as_user("dev-contributor"),
    )






















async def _own_key_group(client, session, credential, *, key: str, **run):
    """Submit a two-task Local Docker group on the submitter's DeepSeek key."""
    from run_groups_api_support import _benchmark

    dataset_id, tasks = await _benchmark(session, count=2)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks],
            },
            "idempotency_key": key,
            "run": {
                "targets": [
                    {"harness": "goose", "provider_model_id": "deepseek/deepseek-flash"}
                ],
                "credential_id": str(credential.credential_id),
                "gateway": "litellm",
                "sandbox": {"provider": "docker"},
                **run,
            },
        },
        headers=as_user("dev-contributor"),
    )
    return response, tasks


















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




