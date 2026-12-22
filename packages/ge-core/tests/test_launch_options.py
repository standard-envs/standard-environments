"""Launch options are projected from Harbor's own agent declarations (2026-09-14)."""

from __future__ import annotations

import gc
import os
import sys
import weakref
from types import SimpleNamespace

import pytest

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.launch_options import (
    LAUNCH_OPTION_POLICY,
    LaunchOption,
    LaunchOptionPolicy,
    LaunchOptionRefused,
    _options_model_refuses,
    admit_launch_options,
    declared_launch_options,
    launch_options_for,
    provider_row_for_harness,
    user_facing_launch_options,
)

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the first test reading a LiteLLM-backed Harbor agent.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401


class _FakeAgent:
    """An agent shaped like Harbor's: a pin bump adding a flag needs no edit here."""

    CLI_FLAGS = [
        SimpleNamespace(
            kwarg="verbosity", type="enum", choices=["low", "high"], default="low"
        ),
        SimpleNamespace(kwarg="test_cmd", type="str", choices=None, default=None),
        SimpleNamespace(kwarg="stream", type="bool", choices=None, default=None),
    ]
    ENV_VARS = [
        SimpleNamespace(kwarg="max_turns", type="int", choices=None, default=None),
        SimpleNamespace(kwarg="verbosity", type="str", choices=None, default=None),
    ]


def test_declared_options_follow_the_agent_class_first_name_wins() -> None:
    options = {o.name: o for o in declared_launch_options(_FakeAgent)}

    assert set(options) == {"verbosity", "test_cmd", "stream", "max_turns"}
    assert options["verbosity"] == LaunchOption(
        name="verbosity", kind="enum", choices=("low", "high"), default="low"
    )
    assert options["max_turns"].source == "env_var"


def test_policy_admits_kinds_by_default_and_denies_reviewed_names() -> None:
    options = {o.name: o for o in declared_launch_options(_FakeAgent)}

    assert LAUNCH_OPTION_POLICY.admits(options["verbosity"])
    assert LAUNCH_OPTION_POLICY.admits(options["stream"])
    assert LAUNCH_OPTION_POLICY.admits(options["max_turns"])
    assert not LAUNCH_OPTION_POLICY.admits(options["test_cmd"])
    lenient = LaunchOptionPolicy(allowed_str_names=frozenset({"test_cmd"}))
    assert lenient.admits(options["test_cmd"])


def test_codex_effort_is_an_enum_over_the_provider_vocabulary() -> None:
    """The provider row binds `reasoning_effort` to the catalog's efforts, so the
    option is user-facing although Harbor declares it as a free string."""
    options = {o.name: o for o in user_facing_launch_options("codex")}

    effort = options["reasoning_effort"]
    assert effort.kind == "enum"
    assert effort.catalog_field == "efforts"
    assert set(effort.choices) == MODEL_PROVIDERS["codex"].effort_values
    assert options["reasoning_summary"].kind == "enum"
    assert options["web_search"].choices == ("disabled", "cached", "live")


def test_every_effort_bound_to_a_model_tier_list_is_required() -> None:
    """A run names its level, so no CLI falls back to its own default."""
    agy = {o.name: o for o in launch_options_for("antigravity-cli")}
    codex = {o.name: o for o in launch_options_for("codex")}
    passthrough = {o.name: o for o in launch_options_for("mini-swe-agent")}
    own_list = {o.name: o for o in launch_options_for("claude-code")}

    assert agy["reasoning_effort"].required is True
    assert codex["reasoning_effort"].required is True
    assert passthrough["reasoning_effort"].required is True
    assert own_list["reasoning_effort"].required is True
    assert codex["web_search"].required is False


def test_codex_continuation_options_are_declared_but_hidden() -> None:
    """Codex's continue_* options ship hidden until a 20 h trial proves them."""
    continuation = {
        "continue_budget_sec",
        "continue_max_iterations",
        "continue_min_remaining_sec",
        "continue_remaining_cmd",
    }
    declared = {o.name for o in launch_options_for("codex")}
    user_facing = {o.name for o in user_facing_launch_options("codex")}

    assert continuation <= declared
    assert not continuation & user_facing
    with pytest.raises(LaunchOptionRefused):
        admit_launch_options("codex", {"continue_min_remaining_sec": 1800})


@pytest.mark.parametrize("harness", ["codex", "claude-code", "opencode"])
def test_max_continues_stays_hidden_with_its_prompt(harness: str) -> None:
    """`max_continues` needs the hidden `continue_prompt`, so it is hidden too."""
    assert "max_continues" in {o.name for o in launch_options_for(harness)}
    assert "max_continues" not in {o.name for o in user_facing_launch_options(harness)}
    with pytest.raises(LaunchOptionRefused):
        admit_launch_options(harness, {"max_continues": 3})


def test_a_later_continuation_option_stays_hidden() -> None:
    """A continue_* option a future pin adds is denied without a policy edit."""
    later = LaunchOption(name="continue_via_stop_hook", kind="bool")

    assert not LAUNCH_OPTION_POLICY.admits(later)
    assert LAUNCH_OPTION_POLICY.admits(LaunchOption(name="max_turns", kind="int"))


@pytest.mark.parametrize(
    ("option", "harness"),
    [("skip_install", "claude-code"), ("enable_github_mcp_server", "copilot-cli")],
)
def test_harbor_028s_install_skip_and_github_lookup_stay_hidden(
    option: str, harness: str
) -> None:
    """`skip_install` runs the image's own CLI outside the pinned version, and copilot's
    GitHub MCP server lets an agent look up upstream issues and PRs."""
    from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

    declared = [
        name
        for name in PINNED_HARNESS_PROVIDER_SUPPORT
        if any(o.name == option for o in launch_options_for(name))
    ]

    assert harness in declared
    assert not [
        name
        for name in declared
        if any(o.name == option for o in user_facing_launch_options(name))
    ]


def test_claude_code_options_come_straight_from_harbor() -> None:
    options = {o.name: o for o in user_facing_launch_options("claude-code")}

    # Upstream #3073 dropped "ultracode": Claude Code never accepted it.
    assert "max" in options["reasoning_effort"].choices
    assert "ultracode" not in options["reasoning_effort"].choices
    assert options["reasoning_effort"].catalog_field is None
    assert options["max_turns"].kind == "int"
    assert "allowed_tools" not in options  # denied by name
    assert "max_budget_usd" not in options  # cost limits wait for the meter rule


def test_grok_build_binds_context_window_to_catalog_context_windows(tmp_path) -> None:
    """grok-build binds optional int `context_window` to catalog `context_windows`."""
    import tomllib

    from harbor.agents.installed.grok_build import GrokBuild

    options = {o.name: o for o in user_facing_launch_options("grok-build")}
    window = options["context_window"]
    assert (window.kind, window.source) == ("int", "agent_option")
    assert window.catalog_field == "context_windows"
    assert window.choices == ()
    assert window.default is None
    assert window.required is False
    assert window.gateway_providers == ()

    catalog = {"context_windows": [256_000, 500_000]}
    assert admit_launch_options("grok-build", {}, catalog_choices=catalog) == {}
    assert admit_launch_options(
        "grok-build", {"context_window": 256_000}, catalog_choices=catalog
    ) == {"context_window": 256_000}
    assert admit_launch_options(
        "grok-build", {"context_window": "500000"}, catalog_choices=catalog
    ) == {"context_window": 500_000}
    for refused in (0, True, 300_000):
        with pytest.raises(LaunchOptionRefused):
            admit_launch_options(
                "grok-build", {"context_window": refused}, catalog_choices=catalog
            )
    with pytest.raises(LaunchOptionRefused):
        admit_launch_options(
            "grok-build",
            {"context_window": 256_000},
            catalog_choices={"context_windows": []},
        )
    with pytest.raises(LaunchOptionRefused):
        admit_launch_options(
            "grok-build",
            {"context_window": 256_000},
            catalog_choices=catalog,
            gateway_provider="openrouter",
        )

    admitted = admit_launch_options(
        "grok-build", {"context_window": 500_000}, catalog_choices=catalog
    )
    agent = GrokBuild(logs_dir=tmp_path, model_name="xai/grok-4.7", **admitted)
    assert tomllib.loads(agent._build_config_toml())["model"] == {
        "grok-4.7": {"context_window": 500_000}
    }
    with pytest.raises(ValueError, match="context_window requires model_name"):
        GrokBuild(logs_dir=tmp_path, **admitted)


def test_grok_build_context_window_minimum_alone() -> None:
    """The options_model `ge=1` minimum refuses `0` with no catalog in hand, so
    the bound's own floor holds when the list is unknown (`catalog_choices=None`)."""
    with pytest.raises(LaunchOptionRefused):
        admit_launch_options("grok-build", {"context_window": 0}, catalog_choices=None)


#: Harnesses that forward a free-string `reasoning_effort` to the model untouched.
_PASSTHROUGH_EFFORT_HARNESSES = (
    "mini-swe-agent",
    "swe-agent",
    "openhands",
    "openhands-sdk",
    "aider",
    "computer-1",
)


@pytest.mark.parametrize("harness", _PASSTHROUGH_EFFORT_HARNESSES)
def test_a_free_string_effort_takes_the_picked_models_tiers(harness: str) -> None:
    """These agents hand `reasoning_effort` to the model as given, so with no
    provider row the option is bound to the picked model's catalog efforts."""
    assert provider_row_for_harness(harness) is None
    effort = {o.name: o for o in user_facing_launch_options(harness)}[
        "reasoning_effort"
    ]

    assert effort.kind == "enum"
    assert effort.catalog_field == "efforts"
    assert effort.choices == ()
    assert {
        "openrouter",
        "deepseek",
        "gradiated",
        "cheaperinference",
        "openai",
        "anthropic",
    } <= set(effort.gateway_providers)


@pytest.mark.parametrize("harness", ["cline-cli", "antigravity-sdk"])
def test_a_free_string_effort_with_its_own_vocabulary_stays_off(harness: str) -> None:
    """cline-cli folds it into `thinking`, antigravity-sdk into four Gemini levels:
    the model's tiers are not their values, so the option stays declared but hidden."""
    assert any(o.name == "reasoning_effort" for o in launch_options_for(harness))
    assert all(
        o.name != "reasoning_effort" for o in user_facing_launch_options(harness)
    )


class _UnreviewedEffortAgent:
    """A row-less agent a later pin adds, declaring a free-string effort."""

    CLI_FLAGS = [
        SimpleNamespace(
            kwarg="reasoning_effort", type="str", choices=None, default=None
        )
    ]

    def __init__(self, reasoning_effort: str | None = None) -> None:
        """Accept the effort kwarg the way a Harbor agent would."""
        self.reasoning_effort = reasoning_effort


def test_an_unreviewed_free_string_effort_stays_off(monkeypatch) -> None:
    """Only harnesses reviewed as pass-through bind to the model's tiers; a new
    agent that might map effort into its own levels keeps it hidden."""
    import ge_core.harbor.launch_options as launch_options

    monkeypatch.setattr(
        launch_options, "_agent_class", lambda harness: _UnreviewedEffortAgent
    )
    harness = "unreviewed-effort-agent"
    assert provider_row_for_harness(harness) is None
    assert any(o.name == "reasoning_effort" for o in launch_options_for(harness))
    assert all(
        o.name != "reasoning_effort" for o in user_facing_launch_options(harness)
    )


def test_a_plugin_card_offers_the_levels_opencodes_pinned_row_lists() -> None:
    """Harbor types OpenCode's variant as any string, so a card reads the row's levels;
    the run form keeps no control, and a harness with its own levels keeps those."""
    from ge_core.harbor.launch_options import plugin_launch_options

    assert "reasoning_effort" not in {
        option.name for option in user_facing_launch_options("opencode")
    }
    (effort,) = [
        option
        for option in plugin_launch_options("opencode")
        if option.name == "reasoning_effort"
    ]
    assert effort.choices == ("low", "medium", "high", "xhigh", "max")
    assert effort.required
    for harness in ("codex", "pi"):
        assert plugin_launch_options(harness) == user_facing_launch_options(harness)


def test_cursor_lists_no_second_effort_control() -> None:
    """`agent models` puts the level in the id, so reasoning_effort stays off."""
    assert provider_row_for_harness("cursor-cli") is not None
    assert any(o.name == "reasoning_effort" for o in launch_options_for("cursor-cli"))
    assert all(
        o.name != "reasoning_effort" for o in user_facing_launch_options("cursor-cli")
    )


def test_other_unbound_free_strings_stay_off_until_probed() -> None:
    """Only a passthrough harness's effort binds to the catalog; opencode's free-string
    `--variant` (`variant` until 0.28 named it `reasoning_effort`) stays hidden."""
    variant = next(
        o for o in launch_options_for("opencode") if o.name == "reasoning_effort"
    )
    assert (variant.kind, variant.catalog_field) == ("str", None)
    assert all(
        o.name != "reasoning_effort" for o in user_facing_launch_options("opencode")
    )


def test_a_passthrough_effort_is_admitted_against_the_picked_models_tiers() -> None:
    """The model's catalog is the only vocabulary; a stored trial's config, read back
    with no catalog in hand, keeps its value."""
    assert admit_launch_options(
        "mini-swe-agent",
        {"reasoning_effort": "high"},
        catalog_choices={"efforts": ["low", "high"]},
        gateway_provider="openrouter",
    ) == {"reasoning_effort": "high"}
    assert admit_launch_options("swe-agent", {"reasoning_effort": "xhigh"}) == {
        "reasoning_effort": "xhigh"
    }
    for values, efforts in (
        ({"reasoning_effort": "max"}, ["low", "high"]),
        ({"reasoning_effort": "high"}, []),
        ({"reasoning_effort": 3}, ["high"]),
    ):
        with pytest.raises(LaunchOptionRefused):
            admit_launch_options(
                "mini-swe-agent",
                values,
                catalog_choices={"efforts": efforts},
                gateway_provider="openrouter",
            )


def test_admission_coerces_kinds_and_refuses_everything_else() -> None:
    assert admit_launch_options("codex", {"reasoning_effort": "xhigh"}) == {
        "reasoning_effort": "xhigh"
    }
    assert admit_launch_options(
        "claude-code", {"max_turns": "12", "reasoning_effort": "max"}
    ) == {"max_turns": 12, "reasoning_effort": "max"}
    assert admit_launch_options("aider", {"stream": "false"}) == {"stream": False}
    with pytest.raises(
        LaunchOptionRefused, match="does not accept launch option test_cmd"
    ):
        admit_launch_options("aider", {"test_cmd": "rm -rf /"})
    with pytest.raises(LaunchOptionRefused, match="does not accept launch option nope"):
        admit_launch_options("codex", {"nope": 1})
    with pytest.raises(LaunchOptionRefused, match="reasoning_effort does not accept"):
        admit_launch_options("codex", {"reasoning_effort": "turbo"})
    with pytest.raises(LaunchOptionRefused, match="max_turns does not accept"):
        admit_launch_options("claude-code", {"max_turns": "twelve"})
    with pytest.raises(LaunchOptionRefused, match="not a pinned Harbor agent"):
        admit_launch_options("not-an-agent", {"x": 1})


def test_a_catalog_model_narrows_a_bound_option() -> None:
    assert admit_launch_options(
        "codex",
        {"reasoning_effort": "high"},
        catalog_choices={"efforts": ["low", "high"]},
    ) == {"reasoning_effort": "high"}
    with pytest.raises(LaunchOptionRefused, match="not offered for the picked model"):
        admit_launch_options(
            "codex",
            {"reasoning_effort": "ultra"},
            catalog_choices={"efforts": ["low", "high"]},
        )
    # A present model with no tiers offers none (PR 384 rule).
    with pytest.raises(LaunchOptionRefused, match="not offered for the picked model"):
        admit_launch_options(
            "codex", {"reasoning_effort": "high"}, catalog_choices={"efforts": []}
        )
    # Unbound options ignore catalog narrowing.
    assert admit_launch_options(
        "codex", {"web_search": "live"}, catalog_choices={"efforts": []}
    ) == {"web_search": "live"}


def test_the_runner_admits_only_declared_user_facing_kwargs(tmp_path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    def render(kwargs: dict) -> dict:
        from uuid import uuid4

        from ge_core.ports.runner import JobSpec

        spec = JobSpec(
            job_id=uuid4(),
            harbor_job_config={"agents": [{"name": "codex", "kwargs": kwargs}]},
        )
        return runner._render_config(spec)

    assert render({"reasoning_effort": "xhigh"})["agents"][0]["kwargs"] == {
        "reasoning_effort": "xhigh"
    }
    with pytest.raises(UnsafeModelRoute, match="does not accept launch option"):
        render({"model_name_override": "gpt-99"})
    with pytest.raises(UnsafeModelRoute, match="reasoning_effort does not accept"):
        render({"reasoning_effort": "turbo"})


def test_spelled_scalar_is_the_one_spelling_rule_for_admission_and_digests() -> None:
    """CodeRabbit / Codex (PR 387 r5): one pure rule turns spellings into typed
    values; malformed signs and padded booleans stay strings, never raise."""
    from ge_core.harbor.launch_options import spelled_scalar

    assert spelled_scalar("false") is False
    assert spelled_scalar("TRUE") is True
    assert spelled_scalar(" false ") == " false "
    assert spelled_scalar(" 12 ") == 12
    assert spelled_scalar("-5") == -5
    assert spelled_scalar("--5") == "--5"
    assert spelled_scalar("１２") == "１２"
    assert spelled_scalar(7) == 7 and spelled_scalar(True) is True


def test_int_options_stay_inside_the_policy_range() -> None:
    """Codex security (PR 387 r5): an int option is bounded by the policy so a
    caller cannot stretch a run with an arbitrary `max_turns`."""
    from ge_core.harbor.launch_options import LaunchOptionRefused, admit_launch_options

    assert admit_launch_options("claude-code", {"max_turns": "12"}) == {"max_turns": 12}
    for value in (-1, 10**9, "--5"):
        with pytest.raises(LaunchOptionRefused):
            admit_launch_options("claude-code", {"max_turns": value})


def test_gateway_effort_is_admitted_against_provider_and_harness() -> None:
    """Gateway effort, on any provider's route, is the intersection of the model's
    catalog tiers and the CLI's values."""
    for provider in ("openrouter", "deepseek", "cheaperinference"):
        assert admit_launch_options(
            "codex",
            {"reasoning_effort": "high"},
            catalog_choices={"efforts": ["low", "high"]},
            gateway_provider=provider,
        ) == {"reasoning_effort": "high"}
    for values, provider, efforts in (
        ({"reasoning_effort": "max"}, "openrouter", ["low", "high"]),
        ({"reasoning_effort": "high"}, "openrouter", []),
        ({"reasoning_effort": "max"}, "deepseek", ["low", "high"]),
        ({"web_search": "live"}, "openrouter", ["high"]),
    ):
        with pytest.raises(LaunchOptionRefused):
            admit_launch_options(
                "codex",
                values,
                catalog_choices={"efforts": efforts},
                gateway_provider=provider,
            )


def test_a_dangerously_named_option_is_never_user_facing() -> None:
    """codex's `dangerously_bypass_hook_trust`, new in 0.24, stays hidden."""
    names = {option.name for option in user_facing_launch_options("codex")}

    assert "dangerously_bypass_hook_trust" not in names


def test_a_plain_options_model_field_is_user_facing() -> None:
    """Harbor 0.24 fields an adapter reads itself (pi `max_turns`) are offered too."""
    options = {o.name: o for o in user_facing_launch_options("pi")}

    assert options["max_turns"].kind == "int"
    assert options["max_turns"].source == "agent_option"


def test_a_kwarg_the_compaction_row_fills_stays_platform_owned() -> None:
    """terminus-2's summarization threshold is set by its compaction row, not users."""
    names = {o.name for o in user_facing_launch_options("terminus-2")}

    assert "max_turns" in names
    assert "proactive_summarization_threshold" not in names


def test_harbor_field_bounds_refuse_at_admission() -> None:
    """pi's `max_turns` is `Field(ge=1)` in Harbor: 0 is refused here, not at
    Harbor's preflight."""
    assert admit_launch_options("pi", {"max_turns": 5}) == {"max_turns": 5}
    with pytest.raises(LaunchOptionRefused):
        admit_launch_options("pi", {"max_turns": 0})


def test_a_field_without_bounds_is_admitted_not_crashed() -> None:
    """A plain options_model field carries no metadata; admission validates its
    type and refuses a wrong one instead of raising TypeError."""
    assert admit_launch_options("terminus-2", {"max_turns": 7}) == {"max_turns": 7}
    assert not _options_model_refuses("terminus-2", "max_turns", 7)
    assert _options_model_refuses("terminus-2", "max_turns", "lots")


class _FrameMarker:
    """Weakly referenceable marker held only on a caller frame."""


def _load_fabric_options_from_frame() -> weakref.ref[_FrameMarker]:
    """Import `fabric` through `launch_options_for` with a local on the stack."""
    held = _FrameMarker()
    assert launch_options_for("fabric") is not None
    return weakref.ref(held)


def test_loading_launch_options_selects_local_cost_map_and_frees_caller_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loading an optional-dependency Harbor agent selects LiteLLM's local map and
    clears stored import tracebacks so the caller's stack is freed."""
    from harbor.agents.factory import AgentFactory

    seen_local_map: list[str | None] = []
    real_get = AgentFactory.get_agent_class.__func__

    def record_env(cls: type[AgentFactory], name: object) -> type[object]:
        """Record `LITELLM_LOCAL_MODEL_COST_MAP` while Harbor imports the class."""
        seen_local_map.append(os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP"))
        return real_get(cls, name)

    had_fabric = "harbor.agents.installed.fabric" in sys.modules
    monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    monkeypatch.setitem(sys.modules, "nemo_fabric", None)
    monkeypatch.setattr(AgentFactory, "get_agent_class", classmethod(record_env))
    monkeypatch.delitem(sys.modules, "harbor.agents.installed.fabric", raising=False)
    launch_options_for.cache_clear()
    try:
        freed = _load_fabric_options_from_frame()
        fabric = sys.modules["harbor.agents.installed.fabric"]
        gc.collect()

        assert seen_local_map == ["true"]
        assert freed() is None
        assert fabric._FABRIC_IMPORT_ERROR is not None
        assert fabric._FABRIC_IMPORT_ERROR.__traceback__ is None
        assert any(
            "fabric.py:" in note
            for note in getattr(fabric._FABRIC_IMPORT_ERROR, "__notes__", ())
        )
    finally:
        if not had_fabric:
            sys.modules.pop("harbor.agents.installed.fabric", None)
        launch_options_for.cache_clear()
