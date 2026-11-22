"""The retired Skill2Env API serves no route."""

from pathlib import Path

import pytest

from ge_api.testing import as_user

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "path",
    [
        "services/api/src/ge_api/plugins/skill2env.py",
        "services/api/src/ge_api/routers/skill2env.py",
        "services/api/src/ge_api/services/skill2env.py",
        "services/api/src/ge_api/skill2env_schemas.py",
    ],
)
def test_removed_skill2env_api_module_is_not_restored(path):
    """The routes, service, plugin and schemas left together and stay deleted."""
    assert not (REPO_ROOT / path).exists()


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
