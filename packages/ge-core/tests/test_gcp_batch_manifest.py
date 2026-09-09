"""`manifest_schema_hash()`: the OCI label the runner image bakes at build (187)."""

from __future__ import annotations

from unittest.mock import patch

from ge_core.gcp_batch.manifest import (
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    manifest_schema_hash,
)


def test_the_hash_is_stable_across_calls() -> None:
    assert manifest_schema_hash() == manifest_schema_hash()


def test_the_hash_is_a_short_hex_digest() -> None:
    value = manifest_schema_hash()
    assert len(value) == 16
    int(value, 16)  # raises ValueError if not hex


def test_the_hash_changes_when_a_field_is_added() -> None:
    baseline = manifest_schema_hash()
    schema = PhaseManifest.model_json_schema()
    schema["properties"]["a_new_field_187"] = {"type": "string"}
    with patch.object(PhaseManifest, "model_json_schema", return_value=schema):
        assert manifest_schema_hash() != baseline


def test_the_hash_is_insensitive_to_key_order() -> None:
    """`json.dumps(..., sort_keys=True)` -- dict ordering is not schema drift."""
    forward = PhaseManifest.model_json_schema()
    reversed_schema = dict(reversed(list(forward.items())))
    with patch.object(PhaseManifest, "model_json_schema", return_value=forward):
        forward_hash = manifest_schema_hash()
    with patch.object(PhaseManifest, "model_json_schema", return_value=reversed_schema):
        reversed_hash = manifest_schema_hash()
    assert forward_hash == reversed_hash


def test_the_hash_covers_every_model_crossing_the_runner_boundary() -> None:
    """SecretPayload and PhaseDone are read/written across the VM boundary too;
    a field added to either must change the fingerprint (Codex, PR 252)."""
    baseline = manifest_schema_hash()
    for model in (SecretPayload, PhaseDone):
        schema = model.model_json_schema()
        schema["properties"]["a_new_field_187"] = {"type": "string"}
        with patch.object(model, "model_json_schema", return_value=schema):
            assert manifest_schema_hash() != baseline


def test_the_hash_ignores_field_order_in_required_arrays() -> None:
    """Pydantic emits `required` in field order; reordering fields is not drift
    (CodeRabbit, PR 252)."""
    schema = PhaseManifest.model_json_schema()
    reordered = dict(schema)
    reordered["required"] = list(reversed(schema["required"]))
    with patch.object(PhaseManifest, "model_json_schema", return_value=schema):
        forward = manifest_schema_hash()
    with patch.object(PhaseManifest, "model_json_schema", return_value=reordered):
        assert manifest_schema_hash() == forward


def test_the_hash_moves_with_the_boundary_contract_version() -> None:
    """A validator-only wire change is declared by bumping the version constant,
    which the fingerprint must include (Devin, PR 252)."""
    import ge_core.gcp_batch.manifest as manifest_module

    baseline = manifest_schema_hash()
    with patch.object(manifest_module, "BOUNDARY_CONTRACT_VERSION", 999):
        assert manifest_schema_hash() != baseline


def test_the_hash_covers_the_model_route_the_vm_validates_separately() -> None:
    """`PhaseManifest.model_route` is an untyped dict; the VM validates it with
    `TypeAdapter(ModelRoute)`, so that schema must be in the fingerprint too."""
    import ge_core.gcp_batch.manifest as manifest_module

    baseline = manifest_schema_hash()
    with patch.object(
        manifest_module, "_model_route_schema", return_value={"changed": True}
    ):
        assert manifest_schema_hash() != baseline


def test_the_hash_covers_the_gateway_channel_the_vm_validates_separately() -> None:
    """`PhaseManifest.gateway_channel` (233b) is an untyped dict too; its
    `TypeAdapter(GatewayChannel)` schema must move the fingerprint."""
    import ge_core.gcp_batch.manifest as manifest_module

    baseline = manifest_schema_hash()
    with patch.object(
        manifest_module, "_gateway_channel_schema", return_value={"changed": True}
    ):
        assert manifest_schema_hash() != baseline


def test_the_hash_moved_when_233b_froze_the_gateway_channel() -> None:
    """233b review (Codex, PR 291): a runner image built before the frozen
    channel existed must be refused, so the pre-change hash cannot recur."""
    assert manifest_schema_hash() != "0aaf70d6b85b8355"
    # The exact value keeps moving with main; the pre-233b value is the fixed point.
