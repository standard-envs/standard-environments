"""Requested Studio settings must match the server before they are applied."""

import pytest

from ge_api.services.studio_control import verify_loaded_settings
from ge_core.adapters.studio_control import (
    StudioControlError,
    StudioLoadOptions,
    StudioStatus,
)


@pytest.mark.parametrize("context", [4096, None])
def test_requested_context_cannot_be_silently_replaced(context: int | None) -> None:
    """A missing or smaller observed window refuses the load."""
    with pytest.raises(StudioControlError, match="128000"):
        verify_loaded_settings(
            "muse",
            StudioLoadOptions(128000, 1, "Q4_K_M"),
            StudioStatus("muse", context, 131072, 1, "Q4_K_M"),
        )


@pytest.mark.parametrize(
    "model,variant,lanes",
    [("other", "Q4_K_M", 1), ("muse", "Q8_0", 1), ("muse", "Q4_K_M", 2)],
)
def test_verification_covers_model_build_and_lanes(
    model: str, variant: str, lanes: int
) -> None:
    """An unrelated successful load cannot satisfy the requested configuration."""
    with pytest.raises(StudioControlError):
        verify_loaded_settings(
            "muse",
            StudioLoadOptions(128000, 1, "Q4_K_M"),
            StudioStatus(model, 128000, 131072, lanes, variant),
        )


def test_matching_settings_are_verified() -> None:
    """The actual 128k MUSE configuration can proceed."""
    verify_loaded_settings(
        "muse",
        StudioLoadOptions(128000, 1, "Q4_K_M"),
        StudioStatus("muse", 128000, 131072, 1, "Q4_K_M"),
    )
