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




