"""Benchmark share responses expose a stable typed client contract."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmarks_api_support import OWNER, STRANGER, _benchmark_with_forks

from ge_api.db.tables import User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.main import create_app
from ge_api.testing import as_user


def test_benchmark_share_openapi_contract():
    """Generated clients receive required recipient fields with nullable profiles."""
    document = create_app().openapi()
    response = document["paths"]["/custom-benchmarks/{benchmark_id}/shares"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    assert response["type"] == "array"
    assert response["items"] == {"$ref": "#/components/schemas/BenchmarkShareRead"}
    component = document["components"]["schemas"]["BenchmarkShareRead"]
    assert set(component["required"]) == {
        "user_id",
        "email",
        "display_name",
        "can_edit",
    }
    fields = component["properties"]
    assert set(fields) == {"user_id", "email", "display_name", "can_edit"}
    assert fields["user_id"]["type"] == "string"
    assert fields["can_edit"]["type"] == "boolean"
    for name in ["email", "display_name"]:
        assert fields[name]["anyOf"] == [{"type": "string"}, {"type": "null"}]


