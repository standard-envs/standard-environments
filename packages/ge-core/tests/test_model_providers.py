"""The provider table is the single source every surface derives (138.A)."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.models import job_env
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    AccessMode,
    CatalogSource,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    ProviderModel,
)
from ge_core.models.model_shapes import (
    CODEX_JUDGE_MODEL_PATTERN,
    OPENROUTER_JUDGE_ROUTE_PATTERN,
)
from ge_core.ports.model_gateway import CatalogFreshness, ModelGateway

#: The migration whose trigger restates provider membership as SQL literals.
#: The DB-CHECK derivation lane replaces this restatement; until then this
#: file is the loud drift alarm (138.A).
MIGRATION_128 = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20260827_0300_128_codex_catalog_models.py"
)


def _row(**overrides: object) -> ModelProvider:
    base: dict[str, object] = dict(
        id="fakeai",
        label="fakeai — Fake CLI",
        access_mode=AccessMode.SUBSCRIPTION_CLI,
        credential_provider=CredentialProvider.OPENAI,
        credential_kinds=(CredentialKind.OAUTH_SUBSCRIPTION,),
        catalog_source=CatalogSource.FROZEN_PROBED,
        surfaces=frozenset({ModelSurface.RUN, ModelSurface.JUDGE}),
        judge_selector=JudgeSelector.CLI_NAME,
        harbor_model_prefix="fakeai",
        harness="fakeai-cli",
        frozen_models=(ProviderModel("fake-1", "Fake One"),),
    )
    base.update(overrides)
    return ModelProvider(**base)  # type: ignore[arg-type]


# -- derivation parity -------------------------------------------------------


def test_judge_model_values_are_exactly_the_frozen_rows() -> None:
    frozen = {
        provider.id: provider.model_values
        for provider in MODEL_PROVIDERS.values()
        if provider.catalog_source is CatalogSource.FROZEN_PROBED
        and provider.judge_selector is JudgeSelector.CLI_NAME
    }
    assert dict(job_env.JUDGE_MODEL_VALUES) == frozen


def test_shaped_judges_are_exactly_the_shape_admitted_cli_rows() -> None:
    shaped = {
        provider.id
        for provider in MODEL_PROVIDERS.values()
        if provider.catalog_source is not CatalogSource.FROZEN_PROBED
        and provider.judge_selector is JudgeSelector.CLI_NAME
    }
    assert set(job_env.SHAPED_JUDGE_MODELS) == shaped


def test_agy_efforts_derive_from_the_agy_row() -> None:
    agy = MODEL_PROVIDERS["agy"]
    assert dict(job_env.AGY_JUDGE_MODEL_EFFORTS) == dict(agy.efforts_by_slug)
    assert agy.effort_env == "AGY_MODEL_EFFORT"


# -- table invariants --------------------------------------------------------


def test_a_frozen_row_must_carry_its_enumeration_and_no_shape() -> None:
    with pytest.raises(ValueError, match="frozen-probed"):
        _row(frozen_models=())
    with pytest.raises(ValueError, match="frozen-probed"):
        _row(admits=lambda value: True)


def test_an_unfreezable_row_admits_by_shape_only() -> None:
    with pytest.raises(ValueError, match="shape"):
        _row(catalog_source=CatalogSource.LIVE_ENUMERATED, admits=None)


def test_exactly_the_cli_judges_name_a_run_harness() -> None:
    with pytest.raises(ValueError, match="harness"):
        _row(harness=None)
    with pytest.raises(ValueError, match="harness"):
        _row(
            judge_selector=JudgeSelector.PROVIDER_ROUTE,
            catalog_source=CatalogSource.LIVE_ENUMERATED,
            frozen_models=(),
            admits=lambda value: True,
        )


def test_an_effort_selector_needs_measured_efforts() -> None:
    with pytest.raises(ValueError, match="effort"):
        _row(effort_env="FAKE_EFFORT")


# -- migration-literal drift alarm ------------------------------------------


def test_migration_128_trigger_agrees_with_the_provider_table() -> None:
    source = MIGRATION_128.read_text()
    # Adjacent Python string literals split the SQL patterns mid-regex;
    # condensing whitespace and quotes makes the comparison literal again.
    condensed = "".join(source.split()).replace('"', "")
    missing = [
        f"{provider.id}:{model.slug}"
        for provider in MODEL_PROVIDERS.values()
        if provider.catalog_source is CatalogSource.FROZEN_PROBED
        for model in provider.frozen_models
        if model.slug not in source
    ]
    patterns = [
        name
        for name, pattern in (
            ("codex", CODEX_JUDGE_MODEL_PATTERN),
            ("openrouter", OPENROUTER_JUDGE_ROUTE_PATTERN),
        )
        if pattern.strip("^$") not in condensed
    ]
    assert not missing and not patterns, (
        f"provider table drifted from {MIGRATION_128.name}: slugs {missing}, "
        f"patterns {patterns} — update the trigger migration alongside the table"
    )


# -- acceptance: a provider is one row plus its adapter ----------------------


async def test_adding_a_provider_is_one_row_served_by_both_surfaces() -> None:
    providers = {**MODEL_PROVIDERS, "fakeai": _row()}
    # No gateway call can occur: the only API-key row (openrouter) returns
    # CREDENTIAL_UNUSABLE before touching the gateway when no credential binds.
    service = build_model_catalog_service(cast(ModelGateway, object()), providers)

    run = await service.catalogs(ModelSurface.RUN)
    judge = await service.catalogs(ModelSurface.JUDGE)

    assert [model.provider_model_id for model in run["fakeai"].models] == ["fake-1"]
    assert run["fakeai"].freshness is CatalogFreshness.FRESH
    assert judge["fakeai"].models == run["fakeai"].models
    assert [model.harbor_model_name for model in run["fakeai"].models] == [
        "fakeai/fake-1"
    ]
    assert service.provider_for_harness("fakeai-cli") is providers["fakeai"]
