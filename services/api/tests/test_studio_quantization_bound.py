"""A Studio status gives the build as free text; only the reviewed vocabulary stays."""

from uuid import uuid4

import pytest

from ge_api.db.tables import EndpointModel
from ge_core.adapters.studio_control import StudioStatus

MODEL = "unsloth/Qwen3.8-Flash-Next-GGUF"


def _row(quantization: str | None) -> EndpointModel:
    """An unsaved model row holding the given build."""
    return EndpointModel(
        endpoint_id=uuid4(), model_id=MODEL, display_name="m", quantization=quantization
    )


def _status(variant: str | None) -> StudioStatus:
    """A Studio status reporting only the active model and its GGUF variant."""
    return StudioStatus(
        active_model=MODEL,
        context_length=None,
        native_context_length=None,
        parallel_slots=None,
        gguf_variant=variant,
    )


def test_a_build_in_the_reviewed_vocabulary_is_stored_as_the_probe_stores_it() -> None:
    """Codex security review (2026-11-28): the build is copied onto every route."""
    row = _row("Q4_K_M")

    row.apply_studio_lane_status(_status("ud-iq1_m"))

    assert row.quantization == "UD-IQ1_M"


@pytest.mark.parametrize("variant", ["x" * 1_500_000, "not-a-build", "Q4_K_M\n" + "z"])
def test_an_off_vocabulary_or_huge_build_is_not_stored(variant: str) -> None:
    """The stored build stands; the report is read as no build, as for an empty one."""
    row = _row("Q4_K_M")

    row.apply_studio_lane_status(_status(variant))

    assert row.quantization == "Q4_K_M"
