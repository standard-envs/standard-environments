"""Classify Harbor exceptions consistently for local and server-side gates."""

from __future__ import annotations

# Review finding shown invalid: the original move only repointed the import;
# its docstrings were unchanged at that time.
from ge_cli_core.gate import GateError

#: Harbor exception type -> our `GateError`. Substring match on the type name,
#: because Harbor names its exceptions and we do not control that list; the
#: catch-all is `HARNESS_ERROR` and it is honest rather than a guess. Ordered:
#: the first match wins, so more specific names come first.
EXCEPTION_CODES: tuple[tuple[str, GateError], ...] = (
    ("RewardFileNotFound", GateError.REWARD_FILE_MISSING),
    ("RewardFileEmpty", GateError.REWARD_FILE_MISSING),
    ("Timeout", GateError.TIMEOUT),
    ("Judge", GateError.JUDGE_UNAVAILABLE),
    ("RateLimit", GateError.JUDGE_UNAVAILABLE),
    ("Overloaded", GateError.JUDGE_UNAVAILABLE),
    ("Image", GateError.IMAGE_UNRESOLVABLE),
    ("Pull", GateError.IMAGE_UNRESOLVABLE),
    ("Build", GateError.IMAGE_UNRESOLVABLE),
    ("Auth", GateError.CREDENTIALS_FAILED),
    ("Credential", GateError.CREDENTIALS_FAILED),
    ("Verifier", GateError.VERIFIER_FAILED),
    ("Artifact", GateError.ARTIFACT_MISSING),
    ("Container", GateError.CONTAINER_CRASHED),
)


def classify_exception(exception_type: str) -> GateError:
    """Map a Harbor exception type name to the code that will be recorded.

    Takes the type *name* rather than the exception, because the server side
    reads it back off a database column and never holds the object.
    """
    lowered = exception_type.lower()
    for fragment, code in EXCEPTION_CODES:
        if fragment.lower() in lowered:
            return code
    return GateError.HARNESS_ERROR


__all__ = ["EXCEPTION_CODES", "GateError", "classify_exception"]
