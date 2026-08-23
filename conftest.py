"""Cross-suite isolation for process-wide runtime snapshots."""

import pytest

from ge_core.harbor.provider_liveness import (
    _reset_docker_client_environment_for_testing,
)


@pytest.fixture(autouse=True)
def _reset_process_docker_client_environment():
    _reset_docker_client_environment_for_testing()
    yield
    _reset_docker_client_environment_for_testing()
