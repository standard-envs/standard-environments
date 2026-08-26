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
    "JOB_ENV_SELECTOR_HELP",
    "JOB_ENV_SELECTOR_NAMES",
    "JOB_ENV_SELECTOR_VALUES",
    "safe_job_env_selectors",
    "is_approved_job_env_selector",
    "refused_job_env_selector_names",
]


#: Exact non-secret values intentionally consumed by the pinned RewardKit
#: verifier. Names alone are not a boundary: accepting arbitrary text under an
#: allowed name would persist opaque credentials in ``job_env`` and then pass
#: them through the host Harbor process. Ticket 102 may expand these sets only
#: with current runtime/registry evidence and matching transport tests.
#:
#: The pinned RewardKit's agent registry is ``codex``, ``claude-code``, and --
#: since the pin moved to the fork commit that carries it -- ``agy``, Google's
#: Antigravity CLI. Each value here is admissible only because
#: ``rewardkit.agents.register_agent`` actually registers a backend under that
#: name in the pinned build; the suite asserts this set against
#: ``known_agents()`` rather than trusting the comment, so a fork rebase that
#: drops the agy patch fails here instead of at grading time.
#:
#: The sole approved model is the one exercised through rendered APEX config,
#: Harbor 0.21.0 resolution, and the RewardKit consumer. ``agy`` gets no model
#: override: its backend reads ``AGY_MODEL_EFFORT`` rather than a model name,
#: and no value of either has been exercised through the pinned transport test,
#: so neither is admitted. A selector without a reviewed consumer is process
#: control wearing configuration's clothing.
JOB_ENV_SELECTOR_VALUES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "REWARDKIT_JUDGE": frozenset({"claude-code", "codex", "agy"}),
        "REWARDKIT_MODEL": frozenset({"gpt-5.2"}),
    }
)

JOB_ENV_SELECTOR_NAMES: frozenset[str] = frozenset(JOB_ENV_SELECTOR_VALUES)

JOB_ENV_SELECTOR_HELP = (
    "Per-job selector, repeatable. Approved values: REWARDKIT_JUDGE="
    "codex|claude-code|agy; REWARDKIT_MODEL=gpt-5.2 requires "
    "REWARDKIT_JUDGE=codex."
)


def is_approved_job_env_selector(name: str, value: str) -> bool:
    """Whether ``name=value`` is an exact reviewed selector pair."""
    return value in JOB_ENV_SELECTOR_VALUES.get(name, ())


def refused_job_env_selector_names(env: Mapping[str, str]) -> frozenset[str]:
    """Return selector names that make the complete mapping unsafe.

    Entry validation alone is insufficient: ``gpt-5.2`` is reviewed only for
    RewardKit's Codex backend. A model override without that backend, or paired
    with ``claude-code``, would reach a different command-line consumer than
    the one exercised by the pinned transport test.

    Only names are returned so callers can explain a refusal without echoing a
    potentially secret value from the untrusted mapping.
    """
    refused = {
        name
        for name, value in env.items()
        if not is_approved_job_env_selector(name, value)
    }
    if "REWARDKIT_MODEL" in env and env.get("REWARDKIT_JUDGE") != "codex":
        refused.add("REWARDKIT_MODEL")
        if "REWARDKIT_JUDGE" in env:
            refused.add("REWARDKIT_JUDGE")
    return frozenset(refused)


def safe_job_env_selectors(env: Mapping[str, str]) -> dict[str, str]:
    """Return the complete mapping only when it is safe to display.

    Historical rows predate the exact registry. Reads must not turn those rows
    into a credential echo merely because the current write path is strict.
    """
    return {} if refused_job_env_selector_names(env) else dict(env)
