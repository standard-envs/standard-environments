"""The provider table is the single source every surface derives (138.A)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ge_cli_core.models import job_env
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    AccessMode,
    CatalogSource,
    DeliveryMode,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    ProviderModel,
    ProviderPrice,
    effort_log_field,
    serves_judge,
)
from ge_cli_core.models.model_shapes import OWN_KEY_JUDGE_WRAPPER
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.model_gateway import CatalogFreshness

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


class _InertGateway:
    """Stands in for the openrouter row's `ModelGateway`: 193's `catalog_public`
    fact reaches this even with no credential, so it must answer, not crash."""

    async def list_models(self, credential, freshness):
        from ge_core.adapters.model_catalogs import unavailable_catalog
        from ge_core.ports.model_gateway import CatalogUnavailableReason

        del credential, freshness
        return unavailable_catalog(
            MODEL_PROVIDERS["openrouter"],
            "openrouter (inert test gateway)",
            CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
        )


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
    """Every shape-admitted CLI row offered as a judge has a `job_env` judge shape;
    a run-only CLI row (grok) needs none."""
    shaped = {
        provider.id
        for provider in MODEL_PROVIDERS.values()
        if provider.catalog_source is not CatalogSource.FROZEN_PROBED
        and provider.judge_selector is JudgeSelector.CLI_NAME
        and ModelSurface.JUDGE in provider.surfaces
    }
    assert set(job_env.SHAPED_JUDGE_MODELS) == shaped


def test_claude_live_catalog_aliases_and_full_ids_are_admitted() -> None:
    claude = MODEL_PROVIDERS["claude-code"]

    # Listed per sign-in by the main VM (plan U7), never a frozen list.
    assert claude.catalog_source is CatalogSource.USER_LISTED
    assert claude.admits_model("fable[1m]")
    assert claude.admits_model("claude-fable-5-1")
    assert not claude.admits_model("gpt-5.6-sol")
    assert not claude.admits_model("../../secret")


def test_agy_admits_by_shape_not_a_frozen_list() -> None:
    agy = MODEL_PROVIDERS["agy"]

    assert agy.catalog_source is CatalogSource.USER_LISTED
    assert agy.admits_model("gemini-3.8-flash-high")
    assert agy.admits_model("claude-sonnet-4-6")
    assert not agy.admits_model("../../secret")
    assert not agy.admits_model("Not_A_Slug")


def test_agy_efforts_derive_from_the_slugs_shape_not_a_table() -> None:
    """462: agy is no longer frozen, so its per-slug effort is a row-level
    rule (``effort_for_slug``), not a table looked up by ``efforts_by_slug``."""
    agy = MODEL_PROVIDERS["agy"]
    assert agy.effort_env == "AGY_MODEL_EFFORT"
    assert agy.efforts_by_slug == {}
    assert agy.efforts_for_slug("gemini-3.8-flash-high") == {"high"}
    assert agy.efforts_for_slug("claude-sonnet-4-6") == frozenset()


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


def test_an_agent_effort_kwarg_needs_the_effort_selector() -> None:
    """The agent's Harbor kwarg is one more fact on the provider row (2026-09-14):
    codex carries it, and no row may name a kwarg without its effort selector."""
    with pytest.raises(ValueError, match="agent effort kwarg"):
        _row(effort_agent_kwarg="reasoning_effort")
    codex = MODEL_PROVIDERS["codex"]
    assert codex.effort_agent_kwarg == "reasoning_effort"
    assert codex.effort_env == "CODEX_MODEL_EFFORT"
    assert codex.catalog_option_bindings == (("reasoning_effort", "efforts"),)
    assert MODEL_PROVIDERS["claude-code"].effort_agent_kwarg is None


def test_a_per_slug_effort_rule_needs_the_effort_selector() -> None:
    with pytest.raises(ValueError, match="per-slug effort rule"):
        _row(effort_for_slug=lambda slug: frozenset())


def test_catalog_option_bindings_are_one_fact_with_the_effort_kwarg() -> None:
    """Launch options (2026-09-14): a binding may target only `efforts`, needs the
    vocabulary, and the legacy effort kwarg must be the bound option."""
    with pytest.raises(ValueError, match="catalog efforts or context_windows"):
        _row(catalog_option_bindings=(("reasoning_effort", "models"),))
    with pytest.raises(ValueError, match="needs the provider's effort vocabulary"):
        _row(catalog_option_bindings=(("reasoning_effort", "efforts"),))
    with pytest.raises(ValueError, match="must be the option bound to efforts"):
        _row(
            effort_env="FAKE_EFFORT",
            effort_values=frozenset({"low"}),
            effort_agent_kwarg="reasoning_effort",
        )


# The migration-literal substring alarm that lived here is RETIRED: the
# byte-parity test in services/api/tests/test_migrations.py
# (test_job_env_surface_derives_from_the_provider_table) supersedes it.


# -- acceptance: a provider is one row plus its adapter ----------------------


async def test_adding_a_provider_is_one_row_served_by_both_surfaces() -> None:
    providers = {**MODEL_PROVIDERS, "fakeai": _row()}
    # openrouter's `catalog_public` fact (193) reaches this gateway with no
    # credential; a stub that just answers unavailable proves the rest inert.
    service = build_model_catalog_service(_InertGateway(), providers)

    run = await service.catalogs(ModelSurface.RUN)
    judge = await service.catalogs(ModelSurface.JUDGE)

    assert [model.provider_model_id for model in run["fakeai"].models] == ["fake-1"]
    assert run["fakeai"].freshness is CatalogFreshness.FRESH
    assert judge["fakeai"].models == run["fakeai"].models
    assert [model.harbor_model_name for model in run["fakeai"].models] == [
        "fakeai/fake-1"
    ]
    assert service.provider_for_harness("fakeai-cli") is providers["fakeai"]


def test_codex_lists_every_sign_in_kind_through_its_cli() -> None:
    """Plan U7/KTD9: both codex sign-ins list through the CLI at the picked
    version, replacing the 2026-09-14 rule that only the API key enumerated."""
    from ge_core.models.credential import CredentialKind

    assert MODEL_PROVIDERS["codex"].catalog_credential_kinds == (
        CredentialKind.OAUTH_SUBSCRIPTION,
        CredentialKind.API_KEY,
    )
    assert MODEL_PROVIDERS["codex"].catalog_source is CatalogSource.USER_LISTED


# -- 425: CheaperInference as a judge backend --------------------------------


def test_cheaperinference_is_one_row_served_by_both_surfaces() -> None:
    """425: the row flip that lists CheaperInference in the judge dropdown."""
    row = MODEL_PROVIDERS["cheaperinference"]
    assert row.serves(ModelSurface.RUN) and row.serves(ModelSurface.JUDGE)
    assert row.judge_selector is JudgeSelector.PROVIDER_ROUTE
    assert row.label == "cheaperinference — provider model"
    # The run surface's harbor model name is untouched by the judge wrapper.
    assert row.harbor_model_name("glm-5.3-flash") == "cheaperinference/glm-5.3-flash"
    assert row.admits_model("glm-5.3-flash")


# -- 460: DeepSeek, and the next OpenAI-compatible provider after it ---------


def test_deepseek_is_a_litellm_byok_row_with_a_native_provider_prefix() -> None:
    """Unlike CheaperInference, litellm has a native `deepseek` provider
    (460): its upstream row names it directly rather than wrapping `openai`."""
    row = MODEL_PROVIDERS["deepseek"]
    assert row.delivery is DeliveryMode.LITELLM_BYOK
    assert row.upstream is not None
    assert row.upstream.litellm_provider == "deepseek"
    assert row.judge_route_wrapper == OWN_KEY_JUDGE_WRAPPER
    assert row.upstream.api_base == "https://api.deepseek.com"
    assert row.upstream.catalog_path == "/models"
    assert row.admits_model("deepseek-flash")
    assert row.admits_model("deepseek-v4-pro")
    assert not row.admits_model("DeepSeek-Flash")


def test_deepseek_row_carries_the_published_peak_prices() -> None:
    """The live `/models` ids, priced at peak (the ceiling a spend cap needs)."""
    row = MODEL_PROVIDERS["deepseek"]
    million = Decimal(1_000_000)
    assert {price.slug for price in row.static_prices} == {
        "deepseek-flash",
        "deepseek-v4-pro",
    }
    assert row.price_for_model("deepseek-flash") == (
        Decimal("0.30") / million,
        Decimal("1.20") / million,
    )
    assert row.price_for_model("deepseek-v4-pro") == (
        Decimal("1.32") / million,
        Decimal("3.96") / million,
    )
    assert row.price_for_model("a-model-not-on-the-row") is None


def test_static_prices_reject_a_duplicate_slug() -> None:
    with pytest.raises(ValueError, match="at most once"):
        _row(
            static_prices=(
                ProviderPrice("dup", Decimal(1), Decimal(2), date.today()),
                ProviderPrice("dup", Decimal(3), Decimal(4), date.today()),
            )
        )


async def test_a_frozen_litellm_byok_row_lists_through_the_catalog_service() -> None:
    """The full one-row acceptance runs in the API's jobs tests (460)."""
    fake = _row(
        id="fakeprovider",
        label="fakeprovider — provider model",
        access_mode=AccessMode.API_KEY,
        credential_provider=CredentialProvider.OPENAI,
        credential_kinds=(CredentialKind.API_KEY,),
        catalog_source=CatalogSource.FROZEN_PROBED,
        surfaces=frozenset({ModelSurface.RUN}),
        judge_selector=JudgeSelector.PROVIDER_ROUTE,
        harbor_model_prefix="fakeprovider",
        harness=None,
        frozen_models=(ProviderModel("fake-model-1", "Fake Model One"),),
        admits=None,
        delivery=DeliveryMode.LITELLM_BYOK,
        static_prices=(
            ProviderPrice("fake-model-1", Decimal(1), Decimal(2), date.today()),
        ),
    )
    providers = {**MODEL_PROVIDERS, "fakeprovider": fake}
    service = build_model_catalog_service(_InertGateway(), providers)

    run = await service.catalogs(ModelSurface.RUN)

    assert [m.provider_model_id for m in run["fakeprovider"].models] == ["fake-model-1"]
    assert fake.price_for_model("fake-model-1") == (
        Decimal("0.000001"),
        Decimal("0.000002"),
    )


def test_cheaperinference_judge_route_wraps_the_harbor_model_name() -> None:
    """litellm has no native `cheaperinference` provider (425, proved live):
    the judge route wraps the harbor model name in `openai/`."""
    row = MODEL_PROVIDERS["cheaperinference"]
    assert row.judge_route_prefix == "openai/cheaperinference"
    assert row.judge_admits is not None
    assert row.judge_admits("openai/cheaperinference/glm-5.3-flash")
    # The judge shape is tighter than `admits`: it requires the wrapper and
    # a nonempty slug, and it refuses a self-hosted-shaped value outright.
    assert not row.judge_admits("openai/sh-deadbeef-qwen2.5-coder")
    assert not row.judge_admits("cheaperinference/glm-5.3-flash")


def test_a_judge_route_wrapper_needs_a_provider_route_judge() -> None:
    with pytest.raises(ValueError, match="provider-route judge"):
        _row(judge_route_wrapper="openai")
    with pytest.raises(ValueError, match="provider-route judge"):
        _row(judge_admits=lambda value: True)


def test_a_provider_route_row_with_no_wrapper_keeps_its_own_prefix() -> None:
    """openrouter and self-hosted are unaffected: no wrapper, same prefix."""
    assert MODEL_PROVIDERS["openrouter"].judge_route_prefix == "openrouter"
    assert MODEL_PROVIDERS["self-hosted"].judge_route_prefix == "openai"
    assert MODEL_PROVIDERS["openrouter"].judge_admits is None
    assert MODEL_PROVIDERS["self-hosted"].judge_admits is None


def test_self_hosted_and_cheaperinference_judges_ride_the_platform_gateway() -> None:
    """425 layer B: both take no separate judge credential (openrouter does)."""
    assert MODEL_PROVIDERS["self-hosted"].judge_via_platform_gateway is True
    assert MODEL_PROVIDERS["cheaperinference"].judge_via_platform_gateway is True
    assert MODEL_PROVIDERS["openrouter"].judge_via_platform_gateway is False


def test_a_platform_gateway_judge_needs_a_provider_route_judge() -> None:
    with pytest.raises(ValueError, match="provider-route judge"):
        _row(judge_via_platform_gateway=True)


@pytest.mark.parametrize(
    ("model", "effort", "refused"),
    [
        ("gemini-3.8-flash", "high", False),
        ("gemini-3.8-flash", None, True),
        ("gemini-3.8-flash", "max", True),
        ("gpt-oss-120b", "medium", False),
        ("gemini-3.8-flash-low", "low", False),
        ("gemini-3.8-flash-low", "high", True),
        ("claude-sonnet-4-6", None, False),
        ("claude-sonnet-4-6", "high", True),
    ],
)
def test_an_agy_judge_takes_a_base_with_a_tier_or_an_old_slug_with_its_own(
    model: str, effort: str | None, refused: bool
) -> None:
    """Probe 2026-10-02: a base needs `--effort`; an earlier suffixed slug keeps its."""
    env = {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": model}
    if effort is not None:
        env["AGY_MODEL_EFFORT"] = effort

    names = job_env.refused_job_env_selector_names(env)

    assert ("AGY_MODEL_EFFORT" in names) is refused, names


def test_a_tier_suffixed_codex_slug_owes_no_agy_effort() -> None:
    # Codex, PR 470: the agy suffix rule must not reach another judge's model.
    env = {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.2-high"}

    assert "AGY_MODEL_EFFORT" not in job_env.refused_job_env_selector_names(env)


def test_effort_log_fields_are_entry_type_and_dotted_path() -> None:
    """Every row's session-log effort fields parse, and only a run harness has any."""
    for row in MODEL_PROVIDERS.values():
        for spec in row.effort_log_fields:
            entry_type, path = effort_log_field(spec)
            assert entry_type and path
        assert not row.effort_log_fields or row.harness is not None
    assert effort_log_field("api-request:params.output_config.effort") == (
        "api-request",
        ("params", "output_config", "effort"),
    )


@pytest.mark.parametrize("spec", ["effort", "assistant:", ":effort", "a:b..c", "a b:c"])
def test_a_malformed_effort_log_field_is_refused(spec: str) -> None:
    """A row cannot declare a field the reader would silently skip."""
    with pytest.raises(ValueError, match="effort log field"):
        effort_log_field(spec)


def test_only_a_google_key_serves_the_judge_a_task_names_for_itself() -> None:
    """With no judge selector a task's own LiteLLM judge reads a Google key; no
    selector makes a Cursor, Meta or xAI credential judge-capable."""
    google = (CredentialProvider.GOOGLE, CredentialKind.API_KEY)
    assert not serves_judge(*google)
    assert serves_judge(*google, task_default=True)
    for pair in (
        (CredentialProvider.META, CredentialKind.API_KEY),
        (CredentialProvider.CURSOR, CredentialKind.API_KEY),
        (CredentialProvider.CURSOR, CredentialKind.OAUTH_SUBSCRIPTION),
        (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION),
    ):
        assert not serves_judge(*pair)
        assert not serves_judge(*pair, task_default=True)
    assert serves_judge(CredentialProvider.ANTHROPIC, CredentialKind.API_KEY)
