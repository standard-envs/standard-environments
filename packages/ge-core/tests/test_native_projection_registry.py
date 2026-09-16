"""Every agent harness resolves to one live profile row (414, intuition 9)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from harbor.models.agent.name import AgentName

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    LiveTier,
    make_stream_ref,
)
from ge_core.native_projection_registry import (
    HARNESS_LIVE_PROFILES,
    HarnessLiveProfile,
    LiveSource,
    incremental_projector_for,
    live_profile_for,
)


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
        ("pi", LiveTier.RAW, LiveSource.AGENT_TXT),
        ("antigravity-cli", LiveTier.RAW, LiveSource.AGENT_TXT),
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
    from ge_core.codex_exec_projection import IncrementalCodexExecProjector
    from ge_core.codex_projection import IncrementalCodexProjector
    from ge_core.native_projection_registry import SAME_FILE_PROJECTED_AGENTS

    codex = HARNESS_LIVE_PROFILES["codex"]
    assert codex.projector is IncrementalCodexProjector
    assert codex.text_projector is IncrementalCodexExecProjector
    # `agent/codex.txt` is the fallback when no rollout tree is mounted.
    assert isinstance(incremental_projector_for("codex"), IncrementalCodexExecProjector)
    assert {"codex", "goose", "claude-code", "grok-build"} == SAME_FILE_PROJECTED_AGENTS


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
