"""A Studio status gives the build as free text; only the reviewed vocabulary stays."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ge_api.db.tables import EndpointModel
from ge_core.adapters.self_hosted_probe import HttpResponse, ProbeTarget
from ge_core.adapters.studio_control import StudioStatus
from ge_core.adapters.studio_control import status as studio_status

MODEL = "unsloth/Qwen3.8-Flash-Next-GGUF"


def _row(quantization: str | None) -> EndpointModel:
    """An unsaved model row holding the given build, unmarked as a stored row is."""
    return EndpointModel(
        endpoint_id=uuid4(),
        model_id=MODEL,
        display_name="m",
        quantization=quantization,
        quantization_unrecognized=False,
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
def test_an_off_vocabulary_or_huge_build_is_stored_as_unknown(variant: str) -> None:
    """A stated build the vocabulary rejects is stored as unknown, as the probe does."""
    row = _row("Q4_K_M")

    row.apply_studio_lane_status(_status(variant))

    assert row.quantization is None


@pytest.mark.parametrize("variant", [None, ""])
def test_an_absent_build_keeps_the_stored_one(variant: str | None) -> None:
    """A status naming no build says nothing about it, so the stored build stands."""
    row = _row("Q4_K_M")

    row.apply_studio_lane_status(_status(variant))

    assert row.quantization == "Q4_K_M"


def test_a_stated_build_the_vocabulary_rejects_voids_the_judge_certification() -> None:
    """The served build is unknown, so a certificate proven on Q4_K_M cannot stand."""
    row = _row("Q4_K_M")
    row.judge_certified_at = datetime.now(UTC)

    row.apply_studio_lane_status(_status("NOT-A-REAL-BUILD"))

    assert row.quantization is None
    assert row.judge_certified_at is None


def test_a_rejected_stated_build_is_not_replaced_by_the_declaration() -> None:
    """A rejected stated build leaves the effective build unknown, whatever was declared
    before, and voids the certificate."""
    row = _row("Q4_K_M")
    row.declared_quantization = "Q4_K_M"
    row.judge_certified_at = datetime.now(UTC)

    row.apply_studio_lane_status(_status("Q9_K_M"))

    assert row.effective_quantization is None
    assert row.judge_certified_at is None


def test_a_recognized_build_after_a_rejected_one_restores_the_effective_build() -> None:
    """The unknown mark lasts only until the server states a recognized build."""
    row = _row("Q4_K_M")
    row.declared_quantization = "Q5_K_M"
    row.apply_studio_lane_status(_status("Q9_K_M"))

    row.apply_studio_lane_status(_status("Q8_0"))

    assert row.effective_quantization == "Q8_0"


def test_an_absent_report_keeps_the_declaration_standing_in() -> None:
    """A status naming no build says nothing, so a declared build still stands in."""
    row = _row(None)
    row.declared_quantization = "Q4_K_M"

    row.apply_studio_lane_status(_status(None))

    assert row.effective_quantization == "Q4_K_M"


def _declared_over_a_rejected_build(rejected: str) -> EndpointModel:
    """A certified row whose server stated `rejected`, then the owner declared."""
    row = _row(None)
    row.apply_studio_lane_status(_status(rejected))
    row.declared_quantization = "Q4_K_M"
    row.quantization_unrecognized = False
    row.judge_certified_at = datetime.now(UTC)
    return row


def test_a_declaration_survives_a_status_that_states_the_same_rejected_build() -> None:
    """The owner declared after seeing this very build, so stating it again changes
    nothing: the declaration stands in and the certificate holds."""
    row = _declared_over_a_rejected_build("Q9_K_M")

    row.apply_studio_lane_status(_status("Q9_K_M"))

    assert row.effective_quantization == "Q4_K_M"
    assert row.judge_certified_at is not None


def test_a_status_stating_another_rejected_build_voids_the_declaration() -> None:
    """A different rejected build is a changed server, so the override, the
    certificate and admission all go."""
    row = _declared_over_a_rejected_build("Q9_K_M")

    row.apply_studio_lane_status(_status("Q9_K_L"))

    assert row.effective_quantization is None
    assert row.quantization_unrecognized is True
    assert row.judge_certified_at is None


def test_a_recognized_build_after_the_override_forgets_the_rejected_one() -> None:
    """Once the server names a good build the old rejection is history, so the same
    rejected text stated later is a new report and marks the row."""
    row = _declared_over_a_rejected_build("Q9_K_M")
    row.apply_studio_lane_status(_status("Q8_0"))

    row.apply_studio_lane_status(_status("Q9_K_M"))

    assert row.effective_quantization is None


@pytest.mark.parametrize("variant", [" ", "\t\n"])
def test_a_blank_variant_is_an_absent_report_that_keeps_the_stored_build(
    variant: str,
) -> None:
    """A status naming only whitespace states nothing, as the API refresh reads it."""
    row = _row("Q4_K_M")

    row.apply_studio_lane_status(_status(variant))

    assert row.quantization == "Q4_K_M"
    assert not row.quantization_unrecognized


def test_a_declared_build_the_status_starts_reporting_keeps_the_certificate() -> None:
    """The effective build is the declared one before and after the server states it."""
    row = _row(None)
    row.declared_quantization = "Q4_K_M"
    row.judge_certified_at = datetime.now(UTC)

    row.apply_studio_lane_status(_status("Q4_K_M"))

    assert row.judge_certified_at is not None


def test_a_mark_flip_on_an_unknown_build_voids_the_certificate() -> None:
    """The effective build is unknown before and after, but the row is now refused, so
    the certificate no longer holds."""
    row = _row(None)
    row.judge_certified_at = datetime.now(UTC)

    row.apply_studio_lane_status(_status("Q9_K_M"))

    assert row.quantization_unrecognized is True
    assert row.judge_certified_at is None


class _StatusServer:
    """A transport answering every request with one Studio status body."""

    def __init__(self, body: dict) -> None:
        """Hold the body to serve."""
        self.body = json.dumps(body).encode()

    async def request(self, method, url, **kwargs) -> HttpResponse:
        """Answer the status call."""
        return HttpResponse(200, self.body)


async def test_a_non_string_live_build_reads_as_rejected_as_in_the_probe() -> None:
    """The worker's status read keeps a truthy non-string `gguf_variant` as stated, so
    it marks the row and voids the certificate, as the API probe does."""
    row = _row("Q4_K_M")
    row.judge_certified_at = datetime.now(UTC)
    target = ProbeTarget("http://10.0.0.9:8888", "10.0.0.9")
    # Review (PR 2997), shown invalid: JSON 0 or false states no build here and in the
    # probe alike, since stated_quantization reads a falsey report as absent like "".
    body = {"model_identifier": MODEL, "is_gguf": True, "gguf_variant": 7}

    live = await studio_status(_StatusServer(body), target)
    row.apply_studio_lane_status(live)

    assert row.quantization_unrecognized is True
    assert row.judge_certified_at is None


def test_a_rejected_build_on_a_known_non_gguf_model_keeps_its_certificate() -> None:
    """A rejected report never refuses an mlx model, so it does not void its
    certificate either, as on the API refresh."""
    row = _row(None)
    row.model_id = "lmstudio-community/Qwen3.8-27B-MLX-4bit"
    row.judge_certified_at = datetime.now(UTC)
    live = _status("4bit")
    live = replace(live, active_model=row.model_id)

    row.apply_studio_lane_status(live)

    assert row.quantization_unrecognized is True
    assert row.judge_certified_at is not None
