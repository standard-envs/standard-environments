"""A launch names the level of a model that lists tiers, or it does not run."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from ge_api.services import jobs
from ge_api.services.evaluation_config import reasoning_effort_kwarg
from ge_core.harbor.launch_options import provider_row_for_harness
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition

TIERED_CLIS = ["antigravity-cli", "claude-code", "codex", "grok-build"]
ROUTED = "openrouter/deepseek/deepseek-r3"


@pytest.fixture(autouse=True)
def loaded_harnesses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report the test harnesses as loaded and keep their real option definitions."""
    definitions = []
    for name in (*TIERED_CLIS, "goose", "gemini-cli", "opencode", "mini-swe-agent"):
        provider = provider_row_for_harness(name)
        definitions.append(
            NativeAgentDefinition(
                name,
                provider.credential_provider if provider else None,
                provider.credential_kinds if provider else (),
                ModelCatalogState.RUNTIME_DEFAULT
                if provider
                else ModelCatalogState.UNKNOWN,
            )
        )
    monkeypatch.setattr(jobs, "native_agent_definitions", lambda: tuple(definitions))


def _model(name: str, efforts: list[str]) -> SimpleNamespace:
    """A catalog entry with the fields launch admission reads."""
    return SimpleNamespace(harbor_model_name=name, efforts=efforts, available=True)


class _Catalogs:
    """The catalog service's reads, over the registry's own provider rows."""

    def __init__(self, gateway_models: list[SimpleNamespace] | None = None) -> None:
        self.read: list[str] = []
        self.gateway_models = gateway_models or []
        self.freshness = jobs.CatalogFreshness.FRESH

    def provider_for_harness(self, harness: str) -> Any:
        """The real provider row for this CLI."""
        return provider_row_for_harness(harness)

    def stored_provider_ids(self) -> tuple[str, ...]:
        """No stored list here, so the request's admission asks this double."""
        return ()

    async def catalog(
        self, provider: str, *, credential: Any = None, freshness: Any
    ) -> SimpleNamespace:
        """A gateway catalog in this double's freshness, noting that it was read."""
        self.read.append(provider)
        return SimpleNamespace(freshness=self.freshness, models=self.gateway_models)


def _native(
    agent: str, *, efforts: tuple[str, ...] = ("low", "high"), kwargs: dict[str, Any]
) -> None:
    """Run the native-route refusal for one model on `agent`."""
    row = provider_row_for_harness(agent)
    served = SimpleNamespace(models=[_model("the-model", list(efforts))])
    jobs._refuse_a_tiered_model_without_effort(
        _Catalogs(),  # type: ignore[arg-type]
        {row.id: served} if row is not None else {},  # type: ignore[dict-item]
        [agent],
        ["the-model"],
        kwargs,
    )


@pytest.mark.parametrize("agent", TIERED_CLIS)
def test_a_tiered_model_with_no_level_does_not_run(agent: str) -> None:
    """Every CLI that takes a level is refused without one, not just Antigravity."""
    with pytest.raises(jobs.JobSubmissionRefused, match="needs a reasoning effort"):
        _native(agent, kwargs={})


@pytest.mark.parametrize("agent", TIERED_CLIS)
def test_a_named_level_runs(agent: str) -> None:
    """Naming a level is all the refusal asks for."""
    _native(agent, kwargs={reasoning_effort_kwarg(agent): "high"})


@pytest.mark.parametrize("agent", ["claude-code", "goose", "gemini-cli"])
def test_a_cli_with_its_own_levels_needs_one_for_any_model(agent: str) -> None:
    """A CLI listing its own levels takes one whatever the model's catalog says."""
    with pytest.raises(jobs.JobSubmissionRefused, match="needs a reasoning effort"):
        _native(agent, efforts=(), kwargs={})


@pytest.mark.parametrize(
    ("agents", "models", "advice"),
    [
        (["claude-code"], ["model-a"], "pick one of the levels it lists"),
        (["claude-code"], ["model-a", "model-b"], "split the launch"),
        (["claude-code", "goose"], ["model-a"], "split the launch"),
    ],
)
def test_a_launch_that_cannot_carry_a_level_is_told_to_split(
    agents: list[str], models: list[str], advice: str
) -> None:
    """Launch options fit one agent and one model, so a wider launch cannot name one."""
    served = SimpleNamespace(models=[_model(name, []) for name in models])
    rows = [provider_row_for_harness(agent) for agent in agents]
    by_row = {row.id: served for row in rows if row is not None}
    with pytest.raises(jobs.JobSubmissionRefused, match=advice):
        jobs._refuse_a_tiered_model_without_effort(
            _Catalogs(),
            by_row,
            agents,
            models,
            {},
        )


def test_a_tier_bound_cli_with_a_tierless_model_has_nothing_to_choose() -> None:
    """A model listing no tiers offers no choice when the CLI's levels are its tiers."""
    _native("codex", efforts=(), kwargs={})


def test_a_cli_that_takes_no_level_runs() -> None:
    """A CLI with no reasoning option has nothing to ask for."""
    _native("opencode", efforts=(), kwargs={})


async def test_a_gateway_model_with_tiers_needs_a_level() -> None:
    """A gateway route that can pass a level is held to the same rule."""
    catalogs = _Catalogs([_model(ROUTED, ["low", "high"])])
    with pytest.raises(jobs.JobSubmissionRefused, match="needs a reasoning effort"):
        await jobs._refuse_a_gateway_tier_without_effort(
            catalogs,  # type: ignore[arg-type]
            ["mini-swe-agent"],
            ROUTED,
            {},
            session=None,  # type: ignore[arg-type]
            admission=jobs.ModelAdmission(),
        )


async def test_a_gateway_launch_of_several_clis_is_told_to_split() -> None:
    """A gateway launch of several CLIs cannot carry a level either."""
    catalogs = _Catalogs([_model(ROUTED, ["low", "high"])])
    with pytest.raises(jobs.JobSubmissionRefused, match="split the launch"):
        await jobs._refuse_a_gateway_tier_without_effort(
            catalogs,
            ["mini-swe-agent", "claude-code"],
            ROUTED,
            {},
            session=None,  # type: ignore[arg-type]
            admission=jobs.ModelAdmission(),
        )


async def test_a_gateway_launch_naming_a_level_reads_no_catalog() -> None:
    """A launch that names its level needs nothing more from the catalog here."""
    catalogs = _Catalogs([_model(ROUTED, ["low", "high"])])
    await jobs._refuse_a_gateway_tier_without_effort(
        catalogs,  # type: ignore[arg-type]
        ["mini-swe-agent"],
        ROUTED,
        {"reasoning_effort": "high"},
        session=None,  # type: ignore[arg-type]
        admission=jobs.ModelAdmission(),
    )
    assert catalogs.read == []


@pytest.mark.parametrize("agent", ["mini-swe-agent", "claude-code"])
async def test_a_route_that_cannot_pass_a_level_is_not_refused(agent: str) -> None:
    """A provider the CLI cannot send a level to offers nothing to pick."""
    catalogs = _Catalogs([_model("deepseek/deepseek-flash", ["high"])])
    await jobs._refuse_a_gateway_tier_without_effort(
        catalogs,  # type: ignore[arg-type]
        [agent],
        "deepseek/deepseek-flash",
        {},
        session=None,  # type: ignore[arg-type]
        admission=jobs.ModelAdmission(),
    )
    assert catalogs.read == []


async def test_a_stale_gateway_catalog_refuses_nothing() -> None:
    """A catalog that cannot prove the model's tiers does not block a launch."""
    catalogs = _Catalogs([_model(ROUTED, ["low", "high"])])
    catalogs.freshness = jobs.CatalogFreshness.STALE
    await jobs._refuse_a_gateway_tier_without_effort(
        catalogs,  # type: ignore[arg-type]
        ["mini-swe-agent"],
        ROUTED,
        {},
        session=None,  # type: ignore[arg-type]
        admission=jobs.ModelAdmission(),
    )
    assert catalogs.read == ["openrouter"]


async def test_a_gateway_tier_the_cli_cannot_take_is_nothing_to_choose() -> None:
    """Only tiers both the model and the CLI's own list hold are offered."""
    catalogs = _Catalogs([_model(ROUTED, ["none", "minimal"])])
    await jobs._refuse_a_gateway_tier_without_effort(
        catalogs,  # type: ignore[arg-type]
        ["claude-code"],
        ROUTED,
        {},
        session=None,  # type: ignore[arg-type]
        admission=jobs.ModelAdmission(),
    )
    assert catalogs.read == ["openrouter"]


@pytest.mark.parametrize("agent", TIERED_CLIS)
def test_a_launch_keeping_a_rounds_default_names_no_level(agent: str) -> None:
    """A fill of a round recorded at the CLI's default is admitted with no level."""
    jobs._refuse_a_level_beside_a_kept_default([agent], {})


@pytest.mark.parametrize("agent", TIERED_CLIS)
def test_a_level_beside_a_kept_default_is_refused(agent: str) -> None:
    """A level would be stored and miss the default round the launch replays."""
    with pytest.raises(jobs.JobSubmissionRefused, match="names no level"):
        jobs._refuse_a_level_beside_a_kept_default(
            [agent], {reasoning_effort_kwarg(agent): "high"}
        )


async def test_a_gateway_launch_of_three_clis_reads_the_catalog_once() -> None:
    """Admission fetches the provider's list once per launch, not once per CLI."""
    catalogs = _Catalogs([_model(ROUTED, ["low", "high"])])
    catalogs.freshness = jobs.CatalogFreshness.STALE
    await jobs._refuse_a_gateway_tier_without_effort(
        catalogs,  # type: ignore[arg-type]
        ["claude-code", "mini-swe-agent", "codex"],
        ROUTED,
        {},
        session=None,  # type: ignore[arg-type]
        admission=jobs.ModelAdmission(),
    )
    assert catalogs.read == ["openrouter"]
