import hashlib
from pathlib import Path

import pytest

from ge_core.benchmark_agents.handbook import (
    HandbookOpenHandsAgent,
    _CredentialEnvironment,
)
from ge_core.benchmark_agents.vendor import handbook_openhands_agent


def test_handbook_wrapper_keeps_verbatim_upstream():
    source = Path(handbook_openhands_agent.__file__).read_bytes()
    assert (
        hashlib.sha256(source).hexdigest()
        == "cebca3ad804c782bd09bf5a4ecdf7352b192eae66ce5265619edf850e809a347"
    )
    assert issubclass(HandbookOpenHandsAgent, handbook_openhands_agent.OpenHandsAgent)


@pytest.mark.asyncio
async def test_handbook_scoped_credentials_override_host_without_mutation():
    class Environment:
        async def exec(self, command, **kwargs):
            return kwargs

    scoped = _CredentialEnvironment(Environment(), {"OPENAI_API_KEY": "scoped"})
    result = await scoped.exec(
        "echo harmless", env={"OPENAI_API_KEY": "host", "OTHER": "keep"}
    )
    assert result["env"]["OPENAI_API_KEY"] == "scoped"
    assert result["env"]["OTHER"] == "keep"
    assert result["env"]["ANTHROPIC_API_KEY"] == ""
