"""Existing deletion APIs retain their public confirmation component identities."""

import pytest

from ge_api.main import create_app


@pytest.mark.parametrize(
    "path,name",
    [
        ("/runs/delete", "DeletionConfirmation"),
        ("/drafts/{draft_id}/delete", "DraftDeletionConfirm"),
        ("/custom-benchmarks/{benchmark_id}/delete", "BenchmarkDeletionConfirm"),
        ("/analyses/{analysis_id}/delete", "DeletionConfirm"),
    ],
)
def test_deletion_confirmation_schema_names(path, name):
    """Generated client imports keep their established names and token constraints."""
    document = create_app().openapi()
    schema = document["paths"][path]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert schema["$ref"] == f"#/components/schemas/{name}"
    component = document["components"]["schemas"][name]
    assert component["properties"]["preview_token"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 100,
        "title": "Preview Token",
    }
