"""API test configuration.

Fixtures are imported from `ge_api.testing` rather than declared here, so the
worker suite gets the identical database, migrations, and user rows. Imported
by name rather than via `pytest_plugins` because that directive is only honored
in a root conftest, and putting it there would load this module for every suite
in the monorepo -- including packages that have nothing to do with the API.
"""

import sys
from contextlib import nullcontext

import pytest

from ge_api.testing import (  # noqa: F401 -- re-exported as fixtures
    _reset_settings_cache,
    anyio_backend,
    bundle_dir,
    bundle_storage,
    launches_admitted,
)


@pytest.fixture(autouse=True)
def _launches_admitted(request: pytest.FixtureRequest) -> None:
    """No API test's mock session answers the payer read (`launches_admitted`)."""
    request.getfixturevalue("launches_admitted")


@pytest.fixture(autouse=True)
def _ready_local_docker(monkeypatch) -> None:
    """No API test reaches the host's Docker daemon; a test of the probe restores
    `run_groups_api_support._REAL_REQUIRE_LOCAL_DOCKER` itself."""

    async def ready() -> None:
        """Report the local Docker lane as reachable."""
        return None

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", ready)


@pytest.fixture(autouse=True)
def _fresh_log_admission(monkeypatch) -> None:
    """A prior test's log read cannot rate-limit this one."""
    jobs = sys.modules.get("ge_api.routers.jobs")
    if jobs is None:
        return

    from ge_api.services.job_logs import LogReadAdmission

    monkeypatch.setattr(jobs, "LOG_READS", LogReadAdmission())


@pytest.fixture
def unpinned(monkeypatch) -> None:
    """The kept job reads without the two statements that pin their plan, so a mocked
    session answers the reads alone."""
    monkeypatch.setattr(
        "ge_api.services.run_group_visibility.plan_as", lambda *_: nullcontext()
    )


@pytest.fixture
def give_compaction_setting(monkeypatch):
    """A function that puts a compaction setting on one registry row, entered the
    way a real row enters one: its `compaction` field, beside the channel."""
    from dataclasses import replace

    from ge_core.harbor import provider_support
    from ge_core.harbor.compaction import CompactionSetting

    def give(harness: str, **fields) -> None:
        """Replace *harness*'s row with one that states a compaction setting."""
        row = provider_support.PINNED_HARNESS_PROVIDER_SUPPORT[harness]
        setting = CompactionSetting(
            **(fields or {"env": {"FIXTURE_COMPACT_AT": "{compact_at}"}})
        )
        monkeypatch.setitem(
            provider_support.PINNED_HARNESS_PROVIDER_SUPPORT,
            harness,
            replace(row, compaction=setting),
        )

    return give


@pytest.fixture
def compacting_goose(give_compaction_setting) -> str:
    """Goose with a compaction setting on its registry row."""
    give_compaction_setting("goose")
    return "goose"
