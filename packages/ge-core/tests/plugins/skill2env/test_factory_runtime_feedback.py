"""Verify the factory cannot launch before the worker binds job admission."""

from unittest.mock import AsyncMock

import pytest
from test_runtime import harness as harness

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env.gcp_runner import Skill2EnvGcpRunner
from ge_core.plugins.skill2env.plugin import build_runner


@pytest.mark.parametrize("entry", ["readiness", "submit"])
async def test_configured_hosted_factory_refuses_before_cloud_channels(
    harness, tmp_path, entry
):
    """Configured flags cannot substitute for the worker job reservation."""
    bound, batch, secrets, named, _, spec = harness
    assert bound.settings.skill2env.missing() == []
    assert bound.settings.gcpbatch.missing() == []
    clients = AsyncMock(wraps=bound._clients)
    runner = build_runner(bound.settings, LocalFileStorage(tmp_path / "cas"), clients)
    assert isinstance(runner, Skill2EnvGcpRunner)
    assert runner._admit_phase is None
    with pytest.raises(ValueError, match="shared Batch phase admission"):
        await (runner.ensure_ready() if entry == "readiness" else runner.submit(spec))
    clients.assert_not_awaited()
    assert not batch.requests
    assert not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []
