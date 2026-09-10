"""Cross-suite isolation for process-wide and destructive test resources."""

import os

# litellm's DEV-mode import runs load_dotenv(), which from a worktree reaches the
# parent checkout's .env; only Settings may read .env (see ge_worker.live_cost).
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "true")
import re

import pytest

from ge_api.testing import (
    recreate_worker_database,
    test_database_url,
    worker_database_url,
)
from ge_core.harbor.provider_liveness import (
    _reset_docker_client_environment_for_testing,
)

_WORKER_SUFFIX_ENV = "GE_TEST_WORKER_SUFFIX"


def pytest_configure(config: pytest.Config) -> None:
    """Give every xdist worker a stable suffix for non-fixture resources."""
    del config
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker or worker == "master":
        os.environ.pop(_WORKER_SUFFIX_ENV, None)
        return
    if re.fullmatch(r"gw\d+", worker) is None:
        raise pytest.UsageError(f"unsafe xdist worker identity: {worker!r}")
    os.environ[_WORKER_SUFFIX_ENV] = f"_{worker}"
    database_url = worker_database_url(test_database_url(), worker)
    recreate_worker_database(database_url, worker)


@pytest.fixture(autouse=True)
def _reset_process_docker_client_environment():
    _reset_docker_client_environment_for_testing()
    yield
    _reset_docker_client_environment_for_testing()


@pytest.fixture(autouse=True)
def _isolate_implicit_dotenv(request, monkeypatch):
    """Hermetic tests opt into fixture dotenv files; live gates keep operator config."""
    if any(
        request.node.get_closest_marker(m)
        for m in ("docker", "harbor", "apex", "gcs", "live")
    ):
        return
    from ge_api.settings import ApiSettings
    from ge_core.config import Settings
    from ge_worker.settings import WorkerSettings

    for settings in (Settings, ApiSettings, WorkerSettings):
        monkeypatch.setitem(settings.model_config, "env_file", None)
