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

__all__ = ["JOB_ENV_SELECTOR_NAMES"]


#: Non-secret values intentionally consumed by the rewardkit verifier.
#:
#: Repository-wide usage confirms these are the only two user-facing
#: selectors today. Credentials use the platform/vault layers instead.
JOB_ENV_SELECTOR_NAMES: frozenset[str] = frozenset(
    {
        "REWARDKIT_JUDGE",
        "REWARDKIT_MODEL",
    }
)
