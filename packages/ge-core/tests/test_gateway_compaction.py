"""The compaction math and the template fill a registry row's settings go through."""

from __future__ import annotations

from dataclasses import replace

import pytest

from ge_core.harbor import provider_support
from ge_core.harbor.compaction import (
    COMPACT_FRACTION,
    compaction_values,
    fill_compaction,
    names_compaction_blank,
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
    }


def test_fill_puts_the_values_in_and_omits_entries_without_a_window() -> None:
    """Env-shaped templates, as a row's `extra_env` holds them: text in, text around."""
    templates = {
        "AGENT_API_BASE": "{base_url}",
        "AGENT_COMPACT_NOTE": "compact at {compact_at} of {context_length}",
        "AGENT_COMPACT_THRESHOLD": "{compact_fraction}",
    }

    filled = fill_compaction(templates, 128_000, base_url="http://gateway:4000/v1")

    assert filled == {
        "AGENT_API_BASE": "http://gateway:4000/v1",
        "AGENT_COMPACT_NOTE": "compact at 115200 of 128000",
        "AGENT_COMPACT_THRESHOLD": 0.9,
    }
    assert fill_compaction(templates, None, base_url="http://gateway:4000/v1") == {
        "AGENT_API_BASE": "http://gateway:4000/v1"
    }


def test_fill_turns_a_lone_blank_into_a_number_and_omits_it_without_a_window() -> None:
    """Kwargs-shaped templates, nested like grok-build's `grok_config` row entry."""
    templates = {
        "agent_config": {
            "provider": {
                "openai": {
                    "models": {
                        "{gateway_model}": {"limit": {"context": "{context_length}"}}
                    }
                }
            },
            "compaction": {"reserved": "{compact_reserve}"},
        },
        "summarize_below": "{compact_reserve}",
        "thinking": "off",
        "endpoint": ["{base_url}"],
    }
    values = {"base_url": "http://gateway:4000/v1", "gateway_model": "lab/model"}

    filled = fill_compaction(templates, 128_000, **values)

    assert filled == {
        "agent_config": {
            "provider": {
                "openai": {"models": {"lab/model": {"limit": {"context": 128_000}}}}
            },
            "compaction": {"reserved": 12_800},
        },
        "summarize_below": 12_800,
        "thinking": "off",
        "endpoint": ["http://gateway:4000/v1"],
    }
    assert type(filled["summarize_below"]) is int
    assert fill_compaction(templates, None, **values) == {
        "thinking": "off",
        "endpoint": ["http://gateway:4000/v1"],
    }


def test_names_compaction_blank_looks_through_nested_templates() -> None:
    """A blank counts wherever it sits; the route's own blanks do not."""
    assert names_compaction_blank({"a": [{"b": "{compact_at}"}]})
    assert names_compaction_blank("window {context_length}")
    assert not names_compaction_blank({"{gateway_model}": "{base_url}", "n": 3})


def test_harness_takes_compaction_reads_the_registry_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose settings name a blank takes compaction; aider's `{base_url}`
    entry, a credentialless agent and an unknown name do not."""
    row = provider_support.PINNED_HARNESS_PROVIDER_SUPPORT["aider"]
    assert row.gateway_channel is not None
    assert not provider_support.harness_takes_compaction("aider")
    assert not provider_support.harness_takes_compaction("oracle")
    assert not provider_support.harness_takes_compaction("no-such-agent")

    channel = replace(
        row.gateway_channel,
        extra_env={**row.gateway_channel.extra_env, "AIDER_WINDOW": "{compact_at}"},
    )
    monkeypatch.setitem(
        provider_support.PINNED_HARNESS_PROVIDER_SUPPORT,
        "aider",
        replace(row, gateway_channel=channel),
    )

    assert provider_support.harness_takes_compaction("aider")
