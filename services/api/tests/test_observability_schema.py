"""Compact trace responses retain typed measurements and explicit missing values."""

from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ge_api import deps
from ge_api.db.tables import TrialMetricProjection
from ge_api.routers import observability
from ge_api.schemas import TraceProjectionRead
from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    compact_trajectory,
    current_projection,
)

TRIAL_ID = UUID("11111111-1111-4111-8111-111111111111")
PROJECTION = {
    "trace_status": "available",
    "trace_steps": [
        {
            "turn": 1,
            "input_tokens": 0,
            "output_tokens": None,
            "cached_tokens": None,
            "cost_usd": None,
        }
    ],
    "trace_metadata": {
        "schema_version": "ATIF-v1.7",
        "agent": "codex",
        "version": None,
        "model": None,
    },
    "metrics": {
        "trace_cost_usd": {
            "value": None,
            "source": "primary ATIF final_metrics.total_cost_usd",
            "covered": 0,
            "eligible": 1,
        }
    },
    "tools": {"exec": 2},
    "inner_tools": {"exec_command": 2},
    "commands": {"rg": 2},
    "step_metrics": {"root": {"turns": 1, "tool_calls": 2}},
}


@pytest.fixture
def wire_app():
    """Mount the actual router without database or storage dependencies."""
    app = FastAPI()
    app.include_router(observability.router)

    def unused_dependency():
        """Service mocks do not consume infrastructure dependencies."""
        return None

    for dependency in (
        deps.get_current_user,
        deps.get_session,
        deps.get_artifact_storage,
        deps.get_original_artifact_storage,
        deps.get_lane_output_storage,
    ):
        app.dependency_overrides[dependency] = unused_dependency
    return app


@pytest.mark.parametrize("projection", [PROJECTION, {"trace_status": "available"}])
# Python recognizes each test's first body string below as its docstring.
def test_snapshot_and_cold_response_preserve_identical_projection(
    wire_app, monkeypatch, projection
):
    """Typed serialization retains explicit nulls and omits absent legacy fields."""
    monkeypatch.setattr(
        observability,
        "indexed_snapshot",
        AsyncMock(
            return_value={
                "group": None,
                "lineage": [],
                "jobs": {},
                "trials": {},
                "tasks": {},
                "projections": {str(TRIAL_ID): projection},
            }
        ),
    )
    monkeypatch.setattr(
        observability.trace_metrics,
        "read_metrics",
        AsyncMock(
            return_value={
                "state": "available",
                "revision": "source-v1",
                "projection": projection,
            }
        ),
    )
    with TestClient(wire_app) as client:
        snapshot = client.get(f"/observability/round/{TRIAL_ID}")
        cold = client.get(f"/observability/trials/{TRIAL_ID}/trace-metrics")
    assert snapshot.status_code == 200, snapshot.text
    assert cold.status_code == 200, cold.text
    assert snapshot.json()["projections"][str(TRIAL_ID)] == projection
    assert cold.json()["projection"] == projection


def test_a_trial_set_answers_with_its_order_and_a_round_with_none(
    wire_app, monkeypatch
):
    """The page reads the order's absence as an API or a target that sends none."""
    empty = dict(group=None, lineage=[], jobs={}, trials={}, tasks={}, projections={})
    monkeypatch.setattr(
        observability,
        "indexed_snapshot",
        AsyncMock(side_effect=[{**empty, "sample_order": [str(TRIAL_ID)]}, empty]),
    )
    with TestClient(wire_app) as client:
        asked = {"trial_ids": [str(TRIAL_ID)]}
        trials = client.post("/observability/trials", json=asked)
        completed = client.get(f"/observability/round/{TRIAL_ID}")
    assert trials.json()["sample_order"] == [str(TRIAL_ID)]
    assert completed.status_code == 200 and "sample_order" not in completed.json()


@pytest.mark.parametrize("state", ["unavailable", "pending"])
def test_absent_projection_stays_absent(wire_app, monkeypatch, state):
    """Cold responses without evidence do not synthesize a projection or counts."""
    response = {"state": state, "revision": "source-v1"}
    monkeypatch.setattr(
        observability.trace_metrics, "read_metrics", AsyncMock(return_value=response)
    )
    with TestClient(wire_app) as client:
        result = client.get(f"/observability/trials/{TRIAL_ID}/trace-metrics")
    assert result.status_code == 200, result.text
    assert result.json() == response


@pytest.mark.parametrize(
    "invalid",
    [
        {"trace_status": "unknown"},
        {"trace_metadata": {**PROJECTION["trace_metadata"], "version": 42}},
        {"tools": {"exec": -1}},
        {"step_metrics": {"root": {"turns": "invalid", "tool_calls": 2}}},
        {
            "metrics": {
                "cost": {"value": None, "source": "trace", "covered": -1, "eligible": 1}
            }
        },
        {"trace_steps": [{**PROJECTION["trace_steps"][0], "output_tokens": "invalid"}]},
    ],
)
def test_projection_rejects_malformed_consumed_fields(invalid):
    """Public trace fields cannot silently degrade into arbitrary JSON payloads."""
    document = {**PROJECTION, **invalid}
    with pytest.raises(ValidationError):
        TraceProjectionRead.model_validate(document)
    assert (
        current_projection(
            TrialMetricProjection(
                trial_id=TRIAL_ID,
                source_revision="source-v1",
                extractor_version=EXTRACTOR_VERSION,
                document=document,
            ),
            "source-v1",
        )
        is None
    )


@pytest.mark.parametrize("document", [PROJECTION, {"trace_status": "available"}])
def test_valid_cached_projection_preserves_recorded_fields(document):
    """Cache validation retains nulls and partial payloads without adding counts."""
    cached = TrialMetricProjection(
        trial_id=TRIAL_ID,
        source_revision="source-v1",
        extractor_version=EXTRACTOR_VERSION,
        document=document,
    )
    assert current_projection(cached, "source-v1") == document


@pytest.mark.parametrize(
    ("version", "revision", "change"),
    [
        (9, "r", {}),
        (EXTRACTOR_VERSION + 1, "r", {}),
        (10, "different", {}),
        (10, "r", {"trace_status": "unavailable"}),
        (10, "r", {"tools": {"exec": -1}}),
        (10, "r", {"tools": {"exec": "1"}}),
        (10, "r", {"drop": "commands"}),
        (10, "r", {"drop": "mcp_servers"}),
        (10, "r", {"tools": {"é" * 129: 1}}),
        (10, "r", {"metrics": {}}),
        (10, "r", {"drop": "tools"}),
        (10, "r", {"drop": "trace_steps"}),
    ],
)
def test_older_trace_requires_compatible_complete_evidence(version, revision, change):
    """Opting in cannot turn unsupported, incomplete or malformed traces into hits."""
    document = compact_trajectory({"steps": []})
    del document["skill_reads"]
    if "drop" in change:
        del document[change["drop"]]
    else:
        document.update(change)
    cached = TrialMetricProjection(
        trial_id=TRIAL_ID,
        source_revision=revision,
        extractor_version=version,
        document=document,
    )
    assert current_projection(cached, "r", allow_prior=True) is None


@pytest.mark.parametrize("key", ["tool_calls", "steps"])
@pytest.mark.parametrize("change", [{"value": None}, {"covered": 0}])
def test_a_prior_projection_needs_full_counts(key, change):
    """An available row still needs both counts with full coverage."""
    document = compact_trajectory({"steps": []})
    del document["skill_reads"]
    document["metrics"][key].update(change)
    cached = TrialMetricProjection(
        trial_id=TRIAL_ID, source_revision="r", extractor_version=10, document=document
    )
    assert current_projection(cached, "r", allow_prior=True) is None


@pytest.mark.parametrize("reason", ["files_not_on_host", "projection_limit"])
def test_an_old_refusal_is_not_a_compatible_trace(reason):
    """A refusal from another version must not prevent a fresh read."""
    cached = TrialMetricProjection(
        trial_id=TRIAL_ID,
        source_revision="r",
        extractor_version=10,
        document={"state": "unavailable", "reason": reason},
    )
    assert current_projection(cached, "r", allow_prior=True) is None


def test_openapi_reuses_the_projection_contract(wire_app):
    """Both endpoints reference the same projection and nested field schemas."""
    schemas = wire_app.openapi()["components"]["schemas"]
    reference = {"$ref": "#/components/schemas/TraceProjectionRead"}
    assert (
        schemas["ObservabilitySnapshotRead"]["properties"]["projections"][
            "additionalProperties"
        ]
        == reference
    )
    assert reference in schemas["TraceMetricsRead"]["properties"]["projection"]["anyOf"]
    projection = schemas["TraceProjectionRead"]["properties"]
    assert projection["trace_steps"]["items"]["$ref"].endswith("/TraceTurnRead")
    assert projection["metrics"]["additionalProperties"]["$ref"].endswith(
        "/TraceMeasurementRead"
    )
    assert projection["step_metrics"]["additionalProperties"]["$ref"].endswith(
        "/TraceStepMetricsRead"
    )


def test_projection_limit_reason_survives_response_serialization(wire_app, monkeypatch):
    """Size refusals expose their reason without pretending to have partial metrics."""
    response = {
        "state": "unavailable",
        "revision": "source-v1",
        "reason": "projection_limit",
    }
    monkeypatch.setattr(
        observability.trace_metrics, "read_metrics", AsyncMock(return_value=response)
    )
    with TestClient(wire_app) as client:
        result = client.get(f"/observability/trials/{TRIAL_ID}/trace-metrics")
    assert result.status_code == 200, result.text
    assert result.json() == response
