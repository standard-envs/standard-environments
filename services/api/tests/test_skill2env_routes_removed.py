"""The retired Skill2Env API serves no route."""

import pytest

from ge_api.testing import as_user


def test_openapi_lists_no_skill2env_path(api_app):
    """The published API schema carries no Skill2Env operation."""
    paths = api_app.openapi()["paths"]
    assert not [path for path in paths if path.startswith("/skill2env")]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/skill2env/config"),
        ("GET", "/skill2env/generations"),
        ("POST", "/skill2env/generations"),
        ("POST", "/skill2env/sources/upload"),
    ],
)
async def test_former_skill2env_routes_answer_not_found(client, users, method, path):
    """An owner calling a former Skill2Env route gets 404, not a conversion."""
    response = await client.request(method, path, headers=as_user("dev-contributor"))
    assert response.status_code == 404, response.text
