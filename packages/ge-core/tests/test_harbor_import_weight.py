"""Roster-side GE modules must not load LiteLLM when imported."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module",
    [
        "ge_core.benchmark_agents.exec_env",
        "ge_core.benchmark_agents.model",
        "ge_core.harbor.provider_support",
    ],
)
def test_importing_a_roster_module_does_not_load_litellm(module: str) -> None:
    """LiteLLM costs over a second and may fetch a price map; calls import it."""
    code = f"import sys, {module}; print('litellm' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"
