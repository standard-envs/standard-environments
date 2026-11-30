"""Reading a build from what a server states: llama.cpp's spellings, the rejected-build
digest, and how the catalog, `/props` and Studio's status each contribute to it."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_self_hosted_probe import LLAMA_CPP_PROPS

from ge_core.adapters import self_hosted_probe
from ge_core.models.quantization import (
    parse_quantization,
    rejection_state,
    stated_quantization,
)


def _openai_row(**fields: Any) -> bytes:
    """An OpenAI-shaped catalog of one model carrying the given `meta` and `quant`."""
    meta = {"ftype": fields["ftype"]} if "ftype" in fields else {}
    row: dict[str, Any] = {"id": "m", "meta": meta}
    if "quant" in fields:
        row["quant"] = fields["quant"]
    return json.dumps({"data": [row]}).encode()


@pytest.mark.parametrize(
    ("fields", "build", "unrecognized"),
    [
        ({"ftype": "Q9_K_M - 9 bpw"}, None, True),
        ({"quant": "Q9_K_M"}, None, True),
        ({"ftype": "Q9_K_M - 9 bpw", "quant": "q4_k_m"}, "Q4_K_M", False),
        ({"ftype": "Q4_K_M - 4.8 bpw"}, "Q4_K_M", False),
        ({"ftype": "all F32"}, "F32", False),
        ({"ftype": "IQ3_S mix - 3.66 bpw"}, "IQ3_M", False),
        ({"ftype": "MXFP4 MoE"}, "MXFP4_MOE", False),
        ({"ftype": "unknown, may not work"}, None, True),
        ({"ftype": "  ", "quant": "  "}, None, False),
        ({"ftype": "", "quant": None}, None, False),
        ({}, None, False),
    ],
)
def test_a_stated_build_the_vocabulary_rejects_is_marked_apart_from_none_stated(
    fields: dict[str, Any], build: str | None, unrecognized: bool
) -> None:
    """A build stated and rejected is told apart from no build stated."""
    (model,) = self_hosted_probe.parse_openai_models(_openai_row(**fields))

    assert model.quantization == build
    assert (model.rejected_quantization_digest is not None) is unrecognized


@pytest.mark.parametrize(
    ("variant", "build", "unrecognized"),
    [("Q9_K_M", None, True), ("ud-iq1_m", "UD-IQ1_M", False), (None, "Q4_K_M", False)],
)
def test_studio_status_states_the_active_build_over_the_catalog(
    variant: str | None, build: str | None, unrecognized: bool
) -> None:
    """The status's build replaces the catalog's; one it does not state leaves it."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(quant="Q4_K_M"))
    status = {"model_identifier": "m", "gguf_variant": variant, "is_gguf": True}

    (model,) = self_hosted_probe._enrich_unsloth_status(
        (listed,), json.dumps(status).encode()
    )

    assert model.quantization == build
    assert (model.rejected_quantization_digest is not None) is unrecognized


def test_a_recognized_active_build_clears_a_rejected_catalog_quant() -> None:
    """The status names the build actually loaded, so a catalog `quant` it replaces
    leaves the model unmarked with no digest."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(quant="Q9_K_M"))
    assert listed.rejected_quantization_digest is not None
    status = {"model_identifier": "m", "gguf_variant": "Q4_K_M", "is_gguf": True}

    (model,) = self_hosted_probe._enrich_unsloth_status(
        (listed,), json.dumps(status).encode()
    )

    assert model.quantization == "Q4_K_M"
    assert model.rejected_quantization_digest is None


@pytest.mark.parametrize(
    ("stated", "build"),
    [("all F32", "F32"), ("(guessed) all F32", "F32"), ("Q4_K_M", "Q4_K_M")],
)
def test_the_spellings_llama_cpp_prints_for_a_build_parse_to_it(
    stated: str, build: str
) -> None:
    """`llama_ftype_name` prints `all F32` for F32 and prefixes `(guessed) ` when the
    type was inferred from the tensors, so the vocabulary reads both as the build."""
    assert parse_quantization(stated) == build


def test_a_rejected_report_is_kept_as_a_fixed_size_digest_of_its_text() -> None:
    """The digest tells a repeated report from a changed one, and stays 64 characters
    whatever size of text the server sends."""
    _, first = stated_quantization(" Q9_K_M ")
    _, same = stated_quantization("Q9_K_M")
    _, other = stated_quantization("Q9_K_L")
    _, huge = stated_quantization("x" * 2_000_000)

    assert first == same != other
    assert len(first) == len(other) == len(huge) == 64


@pytest.mark.parametrize("stated", [None, "", "  ", "Q4_K_M"])
def test_a_report_that_is_blank_or_recognized_has_no_rejected_digest(stated) -> None:
    """Only a stated build the vocabulary rejects has a digest."""
    assert stated_quantization(stated)[1] is None


def test_a_props_folder_build_does_not_clear_a_rejected_catalog_build() -> None:
    """An explicit rejected `ftype` wins over the `/props` folder name, which is only a
    heuristic, so the model stays marked and keeps its digest."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(ftype="Q9_K_M"))
    props = {**LLAMA_CPP_PROPS, "model_alias": "m"}

    (model,) = self_hosted_probe._enrich_llama_cpp(
        (listed,), json.dumps(props).encode()
    )

    assert model.quantization is None
    assert model.rejected_quantization_digest == listed.rejected_quantization_digest
    assert model.rejected_quantization_digest is not None


def test_a_changed_second_rejected_field_changes_the_digest() -> None:
    """With `ftype` and `quant` both rejected the digest covers both, so a changed
    `quant` is a changed report."""
    first = _openai_row(ftype="Q9_K_M", quant="x-one")
    second = _openai_row(ftype="Q9_K_M", quant="x-two")
    (a,) = self_hosted_probe.parse_openai_models(first)
    (b,) = self_hosted_probe.parse_openai_models(second)
    (only,) = self_hosted_probe.parse_openai_models(_openai_row(ftype="Q9_K_M"))

    assert a.rejected_quantization_digest != b.rejected_quantization_digest
    assert a.rejected_quantization_digest != only.rejected_quantization_digest


def test_a_rejected_ftype_is_hashed_whole_so_a_changed_suffix_is_a_changed_report() -> (
    None
):
    """The text after ` - ` is part of what the server stated, so two rejected ftypes
    that differ only there are different reports."""
    (a,) = self_hosted_probe.parse_openai_models(
        _openai_row(ftype="unknown - custom-build-A")
    )
    (b,) = self_hosted_probe.parse_openai_models(
        _openai_row(ftype="unknown - custom-build-B")
    )

    assert a.rejected_quantization_digest is not None
    assert a.rejected_quantization_digest != b.rejected_quantization_digest


@pytest.mark.parametrize(
    ("fields", "from_folder"), [({}, True), ({"quant": "Q4_K_M"}, False)]
)
def test_a_build_is_marked_as_the_folder_s_only_when_nothing_else_stated_one(
    fields: dict[str, Any], from_folder: bool
) -> None:
    """`/props` names a build by its folder; that counts as the server's statement only
    in the catalog, so the flag says when the folder alone supplied it."""
    (listed,) = self_hosted_probe.parse_openai_models(_openai_row(**fields))
    props = {**LLAMA_CPP_PROPS, "model_alias": "m"}

    (model,) = self_hosted_probe._enrich_llama_cpp(
        (listed,), json.dumps(props).encode()
    )

    assert model.quantization_from_folder is from_folder


def test_a_declaration_before_the_first_rejection_does_not_cover_its_repeat() -> None:
    """A declared row that a rejected report first marks stays marked when the same
    text repeats; only a declaration made after the mark is the override."""
    digest = stated_quantization("Q9_K_M - 9 bpw")[1]
    first = rejection_state(None, digest, stored=(False, None), declared="Q4_K_M")
    repeat = rejection_state(None, digest, stored=first, declared="Q4_K_M")

    assert first == (True, digest)
    assert repeat == (True, digest)
