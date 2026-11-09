"""Which of a multi-step trial's recorded steps started an agent."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# The same rule for SQL readers of Harbor's trial payload.
STEPS_WITH_AGENT_JSONPATH = "$.step_results[*] ? (!(@.agent_skipped == true))"


def agent_skipped(step: Any) -> bool:
    """True when Harbor started no agent for this step: `setup.sh` said no work."""
    return isinstance(step, Mapping) and step.get("agent_skipped") is True


def steps_with_agent(steps: Iterable[Any]) -> list[Any]:
    """The step records that started an agent; a malformed one stays for its caller."""
    return [step for step in steps if not agent_skipped(step)]
