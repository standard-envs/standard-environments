"""Published community scores distinguish absent quality from numeric zero."""

import json
from pathlib import Path

import pytest

from ge_api.main import create_app
from ge_api.settings import ApiSettings


@pytest.mark.parametrize("source", ["runtime", "published"])
def test_public_leaderboard_nullable_score_contract(source, monkeypatch):
    """Both served and committed contracts identify the breaking nullable score."""
    monkeypatch.delenv("GE_API_VERSION", raising=False)
    document = (
        create_app(ApiSettings(_env_file=None)).openapi()
        if source == "runtime"
        else json.loads((Path(__file__).parents[1] / "openapi.json").read_text())
    )

    assert document["info"]["version"] == "0.2.0"
    response = document["paths"]["/datasets/{dataset_id}/leaderboard"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    assert response == {"$ref": "#/components/schemas/DatasetLeaderboardPage"}
    schemas = document["components"]["schemas"]
    assert schemas["DatasetLeaderboardPage"]["properties"]["items"]["items"] == {
        "$ref": "#/components/schemas/DatasetLeaderboardRow"
    }
    row = schemas["DatasetLeaderboardRow"]
    assert "score" in row["required"]
    assert row["properties"]["score"]["anyOf"] == [
        {"type": "number"},
        {"type": "null"},
    ]
    assert row["properties"]["machine_measure_coverage"]["additionalProperties"] == {
        "type": "integer"
    }
