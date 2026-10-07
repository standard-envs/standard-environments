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
    ("context_length", "compact_at"), [(128_000, 115_200), (64_000, 57_600)]
)
def test_compaction_values_are_ninety_percent_of_the_window(
    context_length: int, compact_at: int
) -> None:
    """The trigger is the floor of the one fraction, and no blank is a context size."""
    assert COMPACT_FRACTION == 0.9
    assert compaction_values(context_length) == {
        "compact_at": compact_at,
        "compact_window": compact_at,
    }


@pytest.mark.parametrize(
    ("context_length", "reserve", "assumed", "expected"),
    [
        # Claude Code: fires 33,000 below its compaction variable.
        (128_000, 33_000, None, {"compact_window": 148_200}),
        # goose: a share of the 128,000 it assumes for a model it does not know.
        (128_000, 0, 128_000, {"compact_share": 0.9}),
        (64_000, 0, 128_000, {"compact_share": 0.45}),
        # terminus-2: free tokens left at N of the 1,000,000 Harbor assumes.
        (128_000, 0, 1_000_000, {"compact_free": 884_800}),
        # grok-build: a whole percent of the 200,000 it assumes, rounded down.
        (128_000, 0, 200_000, {"compact_percent": 57}),
    ],
)
def test_the_agents_own_numbers_put_its_trigger_on_n(
    context_length: int, reserve: int, assumed: int | None, expected: dict
) -> None:
    """A value computed from the agent's reserve or assumed window makes its own
    rule fire at N, with the context length itself never among the values."""
    values = compaction_values(context_length, reserve=reserve, assumed_window=assumed)

    assert expected.items() <= values.items()
    assert context_length not in values.values()


def test_a_setting_fills_env_as_text_and_kwargs_as_numbers() -> None:
    """Env shaped like goose's and Claude Code's variables; kwargs nested like
    Codex's `config` row entry, with a blank in a key."""
    setting = CompactionSetting(
        env={
            "AGENT_COMPACT_THRESHOLD": "{compact_share}",
            "AGENT_COMPACT_WINDOW": "{compact_window}",
            "AGENT_NOTE": "compact at {compact_at} via {base_url}",
        },
        kwargs={
            "agent_config": {
                "models": {"{gateway_model}": {"compact_at": "{compact_at}"}},
            },
            "summarize_below": "{compact_free}",
            "endpoints": ["{base_url}"],
        },
        reserve=33_000,
        assumed_window=128_000,
    )

    env, kwargs = setting.filled(
        128_000, base_url="http://gateway:4000/v1", gateway_model="lab/model"
    )

    assert env == {
        "AGENT_COMPACT_THRESHOLD": "0.9",
        "AGENT_COMPACT_WINDOW": "148200",
        "AGENT_NOTE": "compact at 115200 via http://gateway:4000/v1",
    }
    assert kwargs == {
        "agent_config": {"models": {"lab/model": {"compact_at": 115_200}}},
        "summarize_below": 12_800,
        "endpoints": ["http://gateway:4000/v1"],
    }
    assert type(kwargs["summarize_below"]) is int


def test_a_setting_survives_the_job_config_round_trip() -> None:
    """`as_mapping` is what `task_job_config` freezes; JSON is how it is stored."""
    import json

    setting = CompactionSetting(
        env={"AGENT_COMPACT_WINDOW": "{compact_window}"},
        kwargs={"summarize_below": "{compact_free}"},
        reserve=33_000,
        assumed_window=1_000_000,
        least_context=74_445,
        most_context=185_555,
    )

    frozen = json.loads(json.dumps(setting.as_mapping()))

    assert CompactionSetting.from_mapping(frozen) == setting
    assert hash(CompactionSetting.from_mapping(frozen)) == hash(setting)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"env": {"AGENT_WINDOW": "{compact_windw}"}},
        # A context size is not a blank: the launch never tells an agent one.
        {"kwargs": {"config": {"limit": "{context_length}"}}},
        {"env": {"AGENT_WINDOW": "{compact_window}"}, "reserve": -1},
        {"env": {"AGENT_SHARE": "{compact_share}"}},
        {"env": {"AGENT_SHARE": "{compact_share}"}, "assumed_window": 0},
    ],
)
def test_a_setting_that_cannot_be_filled_is_refused_when_built(fields) -> None:
    """A typo in a row fails at import, not at a launch."""
    with pytest.raises(ValueError):
        CompactionSetting(**fields)


@pytest.mark.parametrize(
    ("context_length", "lands"),
    [
        (74_444, False),
        (74_445, True),
        (128_000, True),
        (185_555, True),
        (185_556, False),
    ],
)
def test_a_setting_lands_only_inside_its_rows_range(
    context_length: int, lands: bool
) -> None:
    """Claude Code's row: below 74,445 its 100,000 floor fires late, above 185,555
    its assumed 200,000 fires early, so outside the range nothing is sent."""
    setting = provider_support.compaction_setting_for("claude-code")
    assert setting is not None

    assert setting.lands(context_length) is lands
    assert provider_support.compaction_lands("claude-code", context_length) is lands
    assert not provider_support.compaction_lands("claude-code", None)
    assert not provider_support.compaction_lands("opencode", context_length)


def test_harness_takes_compaction_reads_the_registry_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row with a `compaction` setting takes compaction; a row without one, a
    credentialless agent and an unknown name do not."""
    row = provider_support.PINNED_HARNESS_PROVIDER_SUPPORT["kimi-code"]
    assert row.compaction is None
    assert not provider_support.harness_takes_compaction("kimi-code")
    assert not provider_support.harness_takes_compaction("oracle")
    assert not provider_support.harness_takes_compaction("no-such-agent")
    assert provider_support.compaction_setting_for("no-such-agent") is None

    setting = CompactionSetting(env={"KIMI_COMPACT_AT": "{compact_at}"})
    monkeypatch.setitem(
        provider_support.PINNED_HARNESS_PROVIDER_SUPPORT,
        "kimi-code",
        replace(row, compaction=setting),
    )

    assert provider_support.harness_takes_compaction("kimi-code")
    assert provider_support.compaction_setting_for("kimi-code") == setting
    # The setting is not part of the channel, so the job's shared channel stands.
    assert provider_support.gateway_channel_for("kimi-code") == row.gateway_channel
