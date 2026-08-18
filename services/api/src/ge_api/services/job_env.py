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

**What it must never become.** A place to put a credential.

Two checks, because the first one alone was a hole with a lock on the door.
The *name* check refuses credential-bearing names broadly: provider variables,
cloud/GitHub tokens, database URLs, SSH auth sockets, and the same suffixes for
providers we have not catalogued. The database independently refuses the known
LLM provider surface, while the runner repeats this broader check at the final
process boundary so a raw INSERT cannot turn into execution. But
`{"HARMLESS_NAME": "<a whole auth.json>"}` passes a name check while
storing plaintext in `job_env.value`, where it survives in `pg_dump`, in a
replica, and in anything that read the queue for debugging -- which is verbatim
the argument `JobSubmission.credentials` uses to justify storing an id.

So the *value* is checked too, by shape: `ge_core.scrubber`'s provider patterns
are precise enough to catch a real token or an OAuth blob's JWTs and loose
enough to pass every selector anyone would legitimately set. `REWARDKIT_JUDGE`,
`openai/gpt-5-mini`, and a log level all sail through; `sk-ant-...` and an
`auth.json` do not. The value check cannot be a database CHECK -- Postgres has
no access to our pattern set -- so it is the one half that lives only in the
application, and it is the half that would otherwise be trivially bypassed by
renaming a variable.
"""

from __future__ import annotations

from collections.abc import Mapping

from ge_api.db.tables import JobEnv
from ge_core.models.credential import is_sensitive_environment_name
from ge_core.scrubber import credential_shape_in

__all__ = ["JobEnvRefused", "build_job_env"]


class JobEnvRefused(ValueError):
    """A job environment entry that is a credential in disguise.

    A `ValueError` rather than a submission-specific type so both queueing
    verbs can wrap it in their own refusal -- `JobSubmissionRefused` and
    `GateRunRefused` are already what their routes and CLI paths catch, and
    inventing a third would mean touching every handler to say the same thing.
    """


def build_job_env(env: Mapping[str, str] | None) -> list[JobEnv]:
    """Validate *env* and return the rows for it, refusing anything credential-shaped.

    Returns rows rather than adding them, so a caller can hand them to
    `JobSubmission(env=...)` before the insert. That matters more than it
    looks: attaching to the relationship *after* the job has been flushed
    triggers a lazy collection load, which raises `MissingGreenlet` under
    asyncio -- so "validate, then construct" is the shape that is both correct
    and one round trip instead of three.
    """
    rows: list[JobEnv] = []
    for name, value in (env or {}).items():
        shape = credential_shape_in(value)
        if shape is not None:
            # The name says selector and the value says token. Refused by shape
            # rather than by name, because renaming the variable is the whole
            # bypass. The offending value is deliberately not echoed.
            raise JobEnvRefused(
                f"the value of {name} looks like a credential ({shape}) and "
                "cannot be set through the job environment; register it in the "
                "vault instead"
            )
        if is_sensitive_environment_name(name):
            raise JobEnvRefused(
                f"{name} is credential-bearing and cannot be set through the "
                "job environment; register it in the vault instead"
            )
        rows.append(JobEnv(name=name, value=value))
    return rows
