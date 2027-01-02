"""Every agent harness resolves to one live profile row (414, intuition 9)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from harbor.models.agent.name import AgentName

from ge_cli_core.native_projection_registry import (
    HARNESS_LIVE_PROFILES,
    HarnessLiveProfile,
    LiveSource,
    incremental_projector_for,
    live_profile_for,
)
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    LiveTier,
    make_stream_ref,
)

# Preload the shared dependency before comparing log names with real Harbor classes.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config  # noqa: F401
    from harbor.agents.factory import AgentFactory


def _every_runnable_harness() -> list[str]:
    """The roster the API launches from: Harbor's factory plus GE's custom agents."""
    names = {name.value for name in AgentName}
    names.update(binding.name for binding in CUSTOM_AGENT_BINDINGS)
    return sorted(names)


def test_every_runnable_harness_has_a_live_profile() -> None:
    missing = [
        name for name in _every_runnable_harness() if live_profile_for(name) is None
    ]
    assert missing == [], f"harnesses without a live profile: {missing}"


def test_no_profile_names_a_harness_that_cannot_run() -> None:
    runnable = set(_every_runnable_harness())
    stale = sorted(set(HARNESS_LIVE_PROFILES) - runnable)
    assert stale == [], f"profiles for harnesses not on the roster: {stale}"


def test_unknown_harness_has_no_profile_and_no_projector() -> None:
    assert live_profile_for("no-such-harness") is None
    assert incremental_projector_for("no-such-harness") is None


@pytest.mark.parametrize(
    ("name", "tier", "source"),
    [
        ("codex", LiveTier.INCREMENTAL, LiveSource.SESSIONS_DIR),
        ("goose", LiveTier.INCREMENTAL, LiveSource.AGENT_TXT),
        ("claude-code", LiveTier.INCREMENTAL, LiveSource.AGENT_TXT),
        ("grok-build", LiveTier.INCREMENTAL, LiveSource.AGENT_TXT),
        ("pi", LiveTier.INCREMENTAL, LiveSource.AGENT_TXT),
        ("antigravity-cli", LiveTier.INCREMENTAL, LiveSource.AGENT_TXT),
        ("qwen-coder", LiveTier.INCREMENTAL, LiveSource.AGENT_TXT),
        ("terminus-2", LiveTier.RAW, LiveSource.NONE),
    ],
)
def test_rows_declare_tier_and_source(name: str, tier: LiveTier, source: LiveSource):
    profile = live_profile_for(name)
    assert profile == HARNESS_LIVE_PROFILES[name]
    assert isinstance(profile, HarnessLiveProfile)
    assert profile.name == name
    assert profile.tier is tier
    assert profile.source is source


def test_incremental_rows_build_projectors_and_raw_rows_do_not() -> None:
    for name, profile in HARNESS_LIVE_PROFILES.items():
        projector = incremental_projector_for(name, next_step_id=3)
        if profile.tier is LiveTier.INCREMENTAL:
            assert projector is not None, name
            assert projector.next_step_id == 3
        else:
            assert projector is None, name


def test_codex_declares_both_its_rollout_and_its_agent_txt_projector() -> None:
    from ge_cli_core.codex_exec_projection import IncrementalCodexExecProjector
    from ge_cli_core.codex_projection import IncrementalCodexProjector
    from ge_cli_core.native_projection_registry import SAME_FILE_PROJECTED_AGENTS

    codex = HARNESS_LIVE_PROFILES["codex"]
    assert codex.projector is IncrementalCodexProjector
    assert codex.text_projector is IncrementalCodexExecProjector
    # `agent/codex.txt` is the fallback when no rollout tree is mounted.
    assert isinstance(incremental_projector_for("codex"), IncrementalCodexExecProjector)
    assert {
        "codex",
        "goose",
        "claude-code",
        "grok-build",
        "pi",
    } <= SAME_FILE_PROJECTED_AGENTS
    assert "terminus-2" not in SAME_FILE_PROJECTED_AGENTS


def test_live_tier_is_one_type_shared_with_the_stream_meta() -> None:
    meta = LiveStreamMeta(
        stream_ref=make_stream_ref(uuid4(), "trial"),
        trial_name="trial",
        agent_name="pi",
        model_name=None,
        state=LiveStreamState.RUNNING,
        last_step_id=0,
        live_tier="raw",
    )
    assert meta.live_tier is LiveTier.RAW
    assert (
        LiveStreamMeta.model_validate_json(meta.model_dump_json()).live_tier
        is LiveTier.RAW
    )
    assert '"live_tier":"raw"' in meta.model_dump_json()


def test_every_agent_txt_harness_projects_through_a_projector() -> None:
    """The ask (414): every agent streams readable steps; raw is only for a
    harness that writes no agent log at all."""
    from ge_cli_core.native_projection_registry import HARNESS_LIVE_PROFILES
    from ge_cli_core.universal_projection import UniversalProjector

    for name, profile in HARNESS_LIVE_PROFILES.items():
        if profile.source is LiveSource.NONE:
            assert profile.tier is LiveTier.RAW, name
            continue
        assert profile.tier is LiveTier.INCREMENTAL, name
        assert profile.agent_txt_projector is not None, name
    shaped_rows = {
        "pi",
        "copilot-cli",
        "cline-cli",
        "kimi-cli",
        "kimi-code",
        "mimo",
        "opencode",
        "opencode-v2",
        "kiro-cli",
        "antigravity-cli",
    }
    for name in shaped_rows:
        projector = incremental_projector_for(name)
        assert (
            isinstance(projector, UniversalProjector) and projector.shape is not None
        ), name
    heuristic = incremental_projector_for("qwen-coder")
    assert isinstance(heuristic, UniversalProjector) and heuristic.shape is None
    assert incremental_projector_for("oracle") is None


@pytest.mark.parametrize(
    ("name", "log_file"),
    [
        ("pi", "pi.txt"),
        ("opencode-v2", "opencode-v2.txt"),
        ("kiro-cli", "kiro-cli.txt"),
        ("cline-cli", "cline.txt"),
        ("qwen-coder", "qwen-code.txt"),
        ("openhands-sdk", "openhands_sdk.txt"),
        ("antigravity-sdk", "antigravity_sdk.txt"),
        ("nemo-agent", "nemo-agent-output.txt"),
        ("mcode", "mcode.jsonl"),
        ("deerflow", "deerflow.jsonl"),
        ("copilot-sdk", "copilot-sdk.jsonl"),
        ("deepseek-harness", "dsh-events.jsonl"),
        ("zcode", "zcode.jsonl"),
    ],
)
def test_rows_name_the_log_file_the_cli_actually_writes(name: str, log_file: str):
    """Seen in retained trials: the file is not always `<agent>.txt`."""
    from ge_cli_core.native_projection_registry import agent_log_name

    assert live_profile_for(name).agent_log_name == log_file
    assert agent_log_name(name) == log_file
    assert agent_log_name("no-such-harness") == "no-such-harness.txt"


@pytest.mark.parametrize(
    ("name", "native"),
    [
        ("codex", "sessions/"),
        ("claude-code", "sessions/"),
        ("grok-build", "sessions/"),
        ("goose", "goose/"),
        ("opencode", "opencode/"),
        ("opencode-v2", "opencode-v2/"),
        ("openhands", "completions/"),
        ("swe-agent", "swe-agent-output/"),
        ("antigravity-cli", "antigravity-conversation.db"),
        ("mini-swe-agent", "mini-swe-agent.trajectory.json"),
        ("trae-agent", "trae-trajectory.json"),
        ("terminus-2", "terminus_2.pane"),
    ],
)
def test_rows_name_the_records_seen_beside_the_atif(name: str, native: str) -> None:
    """Swept from one clean retained trial per harness on 2026-10-30."""
    assert native in live_profile_for(name).native_files


@pytest.mark.parametrize(
    ("name", "files"), [("oracle", ()), ("terminus-2", ("terminus_2.pane",))]
)
def test_a_harness_that_writes_no_log_lists_none(
    name: str, files: tuple[str, ...]
) -> None:
    """A `LiveSource.NONE` row writes no `<name>.txt`, so it is not one of its files."""
    profile = live_profile_for(name)
    assert profile is not None
    assert profile.native_files == files


def test_universal_projectors_name_their_agent() -> None:
    """The API's projected-transcript model requires `agent.name`; a registry
    projector must carry the harness it was built for (gate, 417)."""
    for name in ("antigravity-cli", "trae-agent", "pi"):
        projector = incremental_projector_for(name)
        assert projector is not None
        assert projector.snapshot([]).agent["name"] == name


def test_every_live_log_name_is_the_file_the_harbor_agent_writes() -> None:
    """An agent that declares its output file (`_OUTPUT_FILENAME` or `_EVENTS_FILENAME`)
    is tailed from that file; muse-code, fx, fx-dev, strands and eve once were not."""
    from ge_cli_core.native_projection_registry import agent_log_name
    from ge_core.harbor.launch_options import _agent_class

    wrong = {}
    for name in AgentFactory._AGENT_MAP:
        harness = getattr(name, "value", name)
        agent = _agent_class(harness)
        declared = getattr(agent, "_OUTPUT_FILENAME", None)
        # copilot-sdk's output file holds only stray prints; its session is the events.
        if harness == "copilot-sdk" or not isinstance(declared, str):
            declared = getattr(agent, "_EVENTS_FILENAME", None)
        if isinstance(declared, str) and declared != agent_log_name(harness):
            wrong[harness] = (declared, agent_log_name(harness))
    assert wrong == {}
