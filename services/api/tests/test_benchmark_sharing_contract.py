"""Benchmark share responses expose a stable typed client contract."""

from openapi_contract_support import scoped_openapi

from ge_api.main import create_app


def test_benchmark_share_openapi_contract():
    """Generated clients receive required recipient fields with nullable profiles."""
    document = scoped_openapi(create_app(), "/custom-benchmarks/{benchmark_id}/shares")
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
