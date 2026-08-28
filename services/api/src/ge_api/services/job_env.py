"""The two reviewed per-job environment selectors (tickets 101 and 022).

Its own module for a boring but load-bearing reason: `jobs.py` already imports
from `gate.py`, so the rule cannot live in either without a cycle -- and it has
to be in exactly one place, because two copies of a safety check is one copy
that eventually stops matching the other.

**What this channel is for.** `REWARDKIT_JUDGE=codex` selects *which* judge
runs. It is a selector, not a secret, and before this there was no per-job
channel for it at all: the runner's `extra_env` existed and nothing populated
it from the queue, so a job could carry a judge credential and still not say
what to use it for.

**What it must never become.** A general task environment or a place to put a
credential. A value inherited by the host-side Harbor process can control its
executable search, dynamic loader, shell, Docker daemon, proxy, trust store, or
credential-file lookup. That cannot be secured with a list of names somebody
remembered. The shared registry therefore accepts only reviewed name/value
pairs for `REWARDKIT_JUDGE` and `REWARDKIT_MODEL`; the runner repeats it at the
final process boundary so a raw INSERT cannot become host process control.

Values are exact too. Shape detection cannot identify an opaque secret, so an
arbitrary string under an allowed name is still a plaintext side channel. The
shared registry freezes the pinned RewardKit agents and the one model proven by
the real transport seam. A future general task/container environment requires
a separate transport that is not inherited by the Harbor bootstrap process.
"""

from __future__ import annotations

from collections.abc import Mapping

from ge_api.db.tables import JobEnv
from ge_core.models.job_env import (
    JOB_ENV_SELECTOR_NAMES,
    JOB_ENV_SELECTOR_VALUES,
    is_approved_job_env_selector,
    refused_job_env_selector_names,
)

__all__ = ["JobEnvRefused", "build_job_env"]


class JobEnvRefused(ValueError):
    """A job environment entry outside the reviewed selector surface.

    A `ValueError` rather than a submission-specific type so both queueing
    verbs can wrap it in their own refusal -- `JobSubmissionRefused` and
    `GateRunRefused` are already what their routes and CLI paths catch, and
    inventing a third would mean touching every handler to say the same thing.
    """


def build_job_env(env: Mapping[str, str] | None) -> list[JobEnv]:
    """Validate *env* and return rows for the reviewed selectors.

    Returns rows rather than adding them, so a caller can hand them to
    `JobSubmission(env=...)` before the insert. That matters more than it
    looks: attaching to the relationship *after* the job has been flushed
    triggers a lazy collection load, which raises `MissingGreenlet` under
    asyncio -- so "validate, then construct" is the shape that is both correct
    and one round trip instead of three.
    """
    selector_env = env or {}
    refused = refused_job_env_selector_names(selector_env)
    if refused and all(
        is_approved_job_env_selector(name, value)
        for name, value in selector_env.items()
    ):
        names = ", ".join(sorted(refused))
        raise JobEnvRefused(
            "job environment contains an unsupported selector combination: "
            f"{names}; REWARDKIT_MODEL must be a value reviewed for the named "
            "REWARDKIT_JUDGE backend; CODEX_MODEL_EFFORT requires a selected "
            "Codex model, and AGY_MODEL_EFFORT pairs only with "
            "REWARDKIT_JUDGE=agy and that slug's measured effort (required "
            "for effort-tiered agy slugs)"
        )

    rows: list[JobEnv] = []
    for name, value in selector_env.items():
        if name not in JOB_ENV_SELECTOR_NAMES:
            raise JobEnvRefused(
                f"{name} is not a supported non-secret job selector; allowed "
                f"selectors: {', '.join(sorted(JOB_ENV_SELECTOR_NAMES))}; "
                "if it is a credential, register it in the vault instead"
            )
        if not is_approved_job_env_selector(name, value):
            approved = ", ".join(sorted(JOB_ENV_SELECTOR_VALUES[name]))
            raise JobEnvRefused(
                f"the value of {name} is not an approved selector; approved "
                f"values: {approved}; credentials belong in the vault"
            )
        rows.append(JobEnv(name=name, value=value))
    return rows
