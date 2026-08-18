"""The complete user-facing environment selector surface.

Per-job values are inherited by the host-side Harbor process before Harbor
threads them into a task container. That makes an arbitrary environment name
process control, not merely task configuration: ``PATH``, ``LD_PRELOAD``,
``DOCKER_CONFIG`` and many others can change what the trusted launcher runs or
reads. Only selectors with a reviewed host-side consumer belong here.

Adding a task/container environment channel later requires a different
transport. It must not broaden this bootstrap-process allowlist.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = [
    "JOB_ENV_SELECTOR_NAMES",
    "JOB_ENV_SELECTOR_VALUES",
    "is_approved_job_env_selector",
]


#: Exact non-secret values intentionally consumed by the pinned RewardKit
#: verifier. Names alone are not a boundary: accepting arbitrary text under an
#: allowed name would persist opaque credentials in ``job_env`` and then pass
#: them through the host Harbor process. Ticket 102 may expand these sets only
#: with current runtime/registry evidence and matching transport tests.
#:
#: RewardKit 0.1.7's pinned agent registry is ``codex`` and ``claude-code``.
#: The sole approved model is the one exercised through rendered APEX config,
#: Harbor 0.21.0 resolution, and the RewardKit consumer.
JOB_ENV_SELECTOR_VALUES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "REWARDKIT_JUDGE": frozenset({"claude-code", "codex"}),
        "REWARDKIT_MODEL": frozenset({"gpt-5.2"}),
    }
)

JOB_ENV_SELECTOR_NAMES: frozenset[str] = frozenset(JOB_ENV_SELECTOR_VALUES)


def is_approved_job_env_selector(name: str, value: str) -> bool:
    """Whether ``name=value`` is an exact reviewed selector pair."""
    return value in JOB_ENV_SELECTOR_VALUES.get(name, ())
