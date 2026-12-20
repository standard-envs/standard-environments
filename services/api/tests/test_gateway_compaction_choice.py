"""A card compacts only when switched on, its row has a setting, and the route's
window lands it at 90%; every provider is treated alike."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from ge_api.services.jobs import PlatformGatewayIntent, _with_compaction
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoutePlan,
    gateway_protocol_definition,
)


def _route(window: int | None) -> PlatformGatewayIntent:
    """A gateway route holding *window*, as any provider's launch freezes it."""
    protocol = GatewayProtocol.OPENAI_COMPATIBLE
    model = "openrouter/qwen/qwen3.6-27b"
    return PlatformGatewayIntent(
        lifecycle=object(),  # type: ignore[arg-type]
        plan=GatewayRoutePlan(
            gateway_model=model,
            harbor_model=gateway_protocol_definition(protocol).harbor_model(model),
            protocol=protocol,
        ),
        model_context_length=window,
        # A stale value proves the choice replaces it rather than adding to it.
        compaction=("stale",),
    )


@pytest.mark.parametrize(
    ("choices", "compacts"),
    [
        (None, ()),
        ({}, ()),
        ({"goose": False}, ()),
        ({"goose": True}, ("goose",)),
        # An agent this launch does not run is ignored, not refused.
        ({"swe-agent": True}, ()),
    ],
    ids=["no-choices", "left-out", "off", "on", "not-launched"],
)
def test_only_a_card_switched_on_compacts(
    compacting_goose: str, choices: dict[str, bool] | None, compacts: tuple
) -> None:
    """Off is the default: a card left out or `false` sends no setting."""
    assert _with_compaction(_route(32_768), ["goose"], choices).compaction == compacts


def test_a_route_with_no_window_never_compacts(compacting_goose: str) -> None:
    """Without a window there is no point to compact at, so nothing is sent."""
    assert _with_compaction(_route(None), ["goose"], {"goose": True}).compaction == ()


def test_a_window_outside_the_rows_range_never_compacts(
    give_compaction_setting,
) -> None:
    """A setting whose range the window misses cannot land at 90%, so none is sent."""
    give_compaction_setting(
        "goose", env={"FIXTURE_COMPACT_AT": "{compact_at}"}, least_context=65_536
    )
    route = _route(32_768)
    assert _with_compaction(route, ["goose"], {"goose": True}).compaction == ()
    wide = replace(route, model_context_length=131_072)
    assert _with_compaction(wide, ["goose"], {"goose": True}).compaction == ("goose",)


def test_a_row_with_no_setting_never_compacts() -> None:
    """opencode's row states no compaction setting, so its card has no button."""
    assert (
        _with_compaction(_route(32_768), ["opencode"], {"opencode": True}).compaction
        == ()
    )


def test_a_route_that_does_not_compact_compares_without_its_window() -> None:
    """A re-listed window does not make a non-compacting resubmit a new job."""
    route = replace(
        _route(32_768), lifecycle=SimpleNamespace(gateway_id="gw"), compaction=()
    )
    assert route.identity == replace(route, model_context_length=65_536).identity
    on = replace(route, compaction=("goose",))
    assert on.identity != replace(on, model_context_length=65_536).identity
