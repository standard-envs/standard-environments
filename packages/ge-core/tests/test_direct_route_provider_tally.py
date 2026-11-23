"""1610: which harnesses the direct OpenRouter route runs with no provider tally."""

from __future__ import annotations

import pytest

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    direct_route_records_no_provider,
)


@pytest.mark.parametrize("harness", ["goose", "hermes", "cline-cli", "junie"])
def test_an_installed_cli_the_direct_route_runs_has_no_provider_tally(harness) -> None:
    """These CLIs make their own calls, so nothing in GE counts who served them."""
    assert direct_route_records_no_provider(harness)


@pytest.mark.parametrize("binding", CUSTOM_AGENT_BINDINGS, ids=lambda b: b.name)
def test_a_direct_port_is_never_marked(binding) -> None:
    """A port tallies its own replies into `served_by_calls`, so it stays direct."""
    assert not direct_route_records_no_provider(binding.name)


def test_a_harness_the_direct_route_never_offers_is_not_marked() -> None:
    """terminus-2 takes no OpenRouter key directly and kimi-code cannot be given one."""
    assert not direct_route_records_no_provider("terminus-2")
    assert not direct_route_records_no_provider("kimi-code")
    assert not direct_route_records_no_provider("no-such-harness")


def test_the_marked_set_is_the_nine_the_direct_route_leaves_unrecorded() -> None:
    """The set a user's key reaches unrecorded is these nine, so a drift is seen."""
    marked = {
        h
        for h in PINNED_HARNESS_PROVIDER_SUPPORT
        if direct_route_records_no_provider(h)
    }
    assert marked == {
        "cline-cli",
        "deerflow",
        "goose",
        "grok-build",
        "hermes",
        "junie",
        "kimi-cli",
        "openclaw",
        "trae-agent",
    }
