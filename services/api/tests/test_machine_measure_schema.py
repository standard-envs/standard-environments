"""Trial and run machine measures share one validated public wire contract."""

from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from ge_api.schemas import RunRead, TrialRead
from ge_api.services.machine_measure_roles import machine_measure_projection

_TRIAL_ID = UUID("00000000-0000-0000-0000-000000000001")
_FIELDS = [
    "source",
    "role",
    "label",
    "value",
    "status",
    "solved",
    "quality_value",
    "context_origin",
]


@pytest.mark.parametrize(
    "model,field", [(TrialRead, "machine_measure"), (RunRead, "trial_machine_measures")]
)
@pytest.mark.parametrize("missing", _FIELDS)
def test_machine_measure_requires_every_projection_field(model, field, missing):
    """A missing field cannot silently become an incomplete public measure."""
    measure = machine_measure_projection(reward=None, status="unscored")
    del measure[missing]
    payload = measure if model is TrialRead else {_TRIAL_ID: measure}
    with pytest.raises(ValidationError):
        TypeAdapter(model.model_fields[field].annotation).validate_python(payload)


@pytest.mark.parametrize(
    "model,field", [(TrialRead, "machine_measure"), (RunRead, "trial_machine_measures")]
)
def test_machine_measure_rejects_roles_outside_the_canonical_contract(model, field):
    """Both public projections enforce the shared machine-result role vocabulary."""
    measure = machine_measure_projection(reward=0.0)
    measure["role"] = "human_preference"
    payload = measure if model is TrialRead else {_TRIAL_ID: measure}
    with pytest.raises(ValidationError):
        TypeAdapter(model.model_fields[field].annotation).validate_python(payload)


@pytest.mark.parametrize(
    "model,field", [(TrialRead, "machine_measure"), (RunRead, "trial_machine_measures")]
)
@pytest.mark.parametrize(
    "role,reward,solved,status,origin",
    [
        ("task_score", None, None, "unscored", "legacy"),
        ("task_score", 0.0, False, "scored", "legacy"),
        ("execution_integrity", 1.0, True, "scored", "captured_group"),
    ],
)
def test_machine_measure_keeps_nullable_legacy_and_captured_values(
    model, field, role, reward, solved, status, origin
):
    """Validation retains complete canonical projections without filling null values."""
    measure = machine_measure_projection(
        reward=reward, role=role, solved=solved, status=status, context_origin=origin
    )
    payload = measure if model is TrialRead else {_TRIAL_ID: measure}
    adapter = TypeAdapter(model.model_fields[field].annotation)
    expected = measure if model is TrialRead else {str(_TRIAL_ID): measure}
    assert (
        adapter.dump_python(adapter.validate_python(payload), mode="json") == expected
    )


def test_machine_measure_preserves_absent_trial_and_empty_run_defaults():
    """Historical trial nulls and empty run measures keep their existing defaults."""
    trial_field = TrialRead.model_fields["machine_measure"]
    run_field = RunRead.model_fields["trial_machine_measures"]
    assert trial_field.get_default() is None
    assert TypeAdapter(trial_field.annotation).validate_python(None) is None
    assert run_field.get_default(call_default_factory=True) == {}
    assert TypeAdapter(run_field.annotation).validate_python({}) == {}
