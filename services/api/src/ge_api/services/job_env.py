"""Non-secret per-job environment (ticket 101).

Its own module for a boring but load-bearing reason: `jobs.py` already imports
from `gate.py`, so the rule cannot live in either without a cycle -- and it has
to be in exactly one place, because two copies of a safety check is one copy
that eventually stops matching the other.

**What this channel is for.** `REWARDKIT_JUDGE=codex` selects *which* judge
runs. It is a selector, not a secret, and before this there was no per-job
channel for it at all: the runner's `extra_env` existed and nothing populated
it from the queue, so a job could carry a judge credential and still not say
what to use it for.

**What it must never become.** A place to put a credential. The refusal here is
the friendly half, raised where the caller can still fix it; `job_env` also
carries a CHECK constraint refusing the same names, so a raw INSERT that
bypasses the application cannot smuggle a token in either. Two enforcement
points for one rule is right when one of them is the database.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobEnv, JobSubmission
from ge_core.models.credential import PROVIDER_ENV_SURFACE

__all__ = ["JobEnvRefused", "write_job_env"]


class JobEnvRefused(ValueError):
    """A job environment entry that is a credential in disguise.

    A `ValueError` rather than a submission-specific type so both queueing
    verbs can wrap it in their own refusal -- `JobSubmissionRefused` and
    `GateRunRefused` are already what their routes and CLI paths catch, and
    inventing a third would mean touching every handler to say the same thing.
    """


def write_job_env(
    session: AsyncSession, job: JobSubmission, env: dict[str, str] | None
) -> None:
    """Attach *env* to *job*, refusing any name that could carry a credential."""
    for name, value in (env or {}).items():
        if name in PROVIDER_ENV_SURFACE:
            raise JobEnvRefused(
                f"{name} is a credential variable and cannot be set through the "
                "job environment; register it in the vault instead"
            )
        session.add(JobEnv(job_id=job.job_id, name=name, value=value))
