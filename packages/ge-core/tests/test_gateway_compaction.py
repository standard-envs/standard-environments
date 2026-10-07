"""The compaction math and the per-agent setting a registry row states."""

from __future__ import annotations

from dataclasses import replace

import pytest

from ge_core.harbor import provider_support
from ge_core.harbor.compaction import (
    COMPACT_FRACTION,
    CompactionSetting,
    compaction_values,
)


@pytest.mark.parametrize(
    ("context_length", "compact_at", "compact_reserve"),
    [(128_000, 115_200, 12_800), (64_000, 57_600, 6_400)],
)
def test_compaction_values_are_ninety_percent_of_the_window(
    context_length: int, compact_at: int, compact_reserve: int
) -> None:
    """The trigger is the floor of the one fraction; the reserve is the rest."""
    assert COMPACT_FRACTION == 0.9
    assert compaction_values(context_length) == {
        "context_length": context_length,
        "compact_at": compact_at,
        "compact_reserve": compact_reserve,
        "compact_fraction": 0.9,
        "compact_window": compact_at,
    }


@pytest.mark.parametrize(
    ("context_length", "reserve", "ratio", "window"),
    [
        # A fixed reserve below the told window: tell it N plus the reserve.
        (128_000, 33_000, 1.0, 148_200),
        (128_000, 8_000, 1.0, 123_200),
        (64_000, 33_000, 1.0, 90_600),
        # Kimi's two rules: the 50,000 reserve binds here, the 0.85 ratio above
        # C = 314,814, where N / 0.85 is the larger window.
        (128_000, 50_000, 0.85, 165_200),
        (1_000_000, 50_000, 0.85, 1_058_824),
    ],
)
def test_the_told_window_puts_the_agents_own_trigger_on_n(
    context_length: int, reserve: int, ratio: float, window: int
) -> None:
    """An agent that fires `reserve` below, or at `ratio` of, the window it is
    told lands on N when it is told `compact_window`."""
    values = compaction_values(context_length, reserve=reserve, ratio=ratio)

    assert values["compact_window"] == window
    trigger = min(window - reserve, window * ratio)
    assert values["compact_at"] <= trigger < values["compact_at"] + 1


def test_a_setting_fills_env_as_text_and_kwargs_as_numbers() -> None:
    """Env shaped like goose's two variables; kwargs nested like grok-build's
    `grok_config` row entry, with a blank in a key."""
    setting = CompactionSetting(
        env={
            "AGENT_CONTEXT_LIMIT": "{context_length}",
            "AGENT_COMPACT_THRESHOLD": "{compact_fraction}",
            "AGENT_WINDOW": "{compact_window}",
            "AGENT_NOTE": "compact at {compact_at} via {base_url}",
        },
        kwargs={
            "agent_config": {
                "models": {"{gateway_model}": {"limit": "{context_length}"}},
                "compaction": {"reserved": "{compact_reserve}"},
            },
            "summarize_below": "{compact_reserve}",
            "endpoints": ["{base_url}"],
        },
        reserve=33_000,
    )

    env, kwargs = setting.filled(
        128_000, base_url="http://gateway:4000/v1", gateway_model="lab/model"
    )

    assert env == {
        "AGENT_CONTEXT_LIMIT": "128000",
        "AGENT_COMPACT_THRESHOLD": "0.9",
        "AGENT_WINDOW": "148200",
        "AGENT_NOTE": "compact at 115200 via http://gateway:4000/v1",
    }
    assert kwargs == {
        "agent_config": {
            "models": {"lab/model": {"limit": 128_000}},
            "compaction": {"reserved": 12_800},
        },
        "summarize_below": 12_800,
        "endpoints": ["http://gateway:4000/v1"],
    }
    assert type(kwargs["summarize_below"]) is int


def test_a_setting_survives_the_job_config_round_trip() -> None:
    """`as_mapping` is what `task_job_config` freezes; JSON is how it is stored."""
    import json

    setting = CompactionSetting(
        env={"AGENT_WINDOW": "{compact_window}"},
        kwargs={"model_info": {"max_input_tokens": "{compact_window}"}},
        reserve=50_000,
        ratio=0.85,
    )

    frozen = json.loads(json.dumps(setting.as_mapping()))

    assert CompactionSetting.from_mapping(frozen) == setting
    assert hash(CompactionSetting.from_mapping(frozen)) == hash(setting)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"env": {"AGENT_WINDOW": "{compact_windw}"}},
        {"kwargs": {"config": {"limit": "{context}"}}},
        {"env": {"AGENT_WINDOW": "{compact_window}"}, "reserve": -1},
        {"env": {"AGENT_WINDOW": "{compact_window}"}, "ratio": 0},
        {"env": {"AGENT_WINDOW": "{compact_window}"}, "ratio": 1.5},
    ],
)
def test_a_setting_that_cannot_be_filled_is_refused_when_built(fields) -> None:
    """A typo in a row fails at import, not at a launch."""
    with pytest.raises(ValueError):
        CompactionSetting(**fields)


def test_harness_takes_compaction_reads_the_registry_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row with a `compaction` setting takes compaction; a row without one, a
    credentialless agent and an unknown name do not."""
    row = provider_support.PINNED_HARNESS_PROVIDER_SUPPORT["aider"]
    assert row.compaction is None
    assert not provider_support.harness_takes_compaction("aider")
    assert not provider_support.harness_takes_compaction("oracle")
    assert not provider_support.harness_takes_compaction("no-such-agent")
    assert provider_support.compaction_setting_for("no-such-agent") is None

    setting = CompactionSetting(env={"AIDER_WINDOW": "{compact_at}"})
    monkeypatch.setitem(
        provider_support.PINNED_HARNESS_PROVIDER_SUPPORT,
        "aider",
        replace(row, compaction=setting),
    )

    assert provider_support.harness_takes_compaction("aider")
    assert provider_support.compaction_setting_for("aider") == setting
    # The setting is not part of the channel, so the job's shared channel stands.
    assert provider_support.gateway_channel_for("aider") == row.gateway_channel
