"""Why a gate rung could not answer, named once for every caller.

The same reasoning as `scoring.main_score`. The gate runs in two places -- the
CLI runs it against a `harbor run` on a contributor's laptop (SPEC 3.4), the
worker runs it server-side against ingested trials (ticket 010) -- and both have
to turn a Harbor exception into one of 009's `GateError` codes. Two copies of
this table is two taxonomies: the same failure would be `image_unresolvable` on
the server and `harness_error` locally, and SPEC 8.4d's "exclude voids from
metrics by cause" would be counting two different things.

Neither caller can import the other -- `ge-cli` declares no dependency on the
services and `services/api` declares none on `ge-cli` -- so it lives here, which
is also where it belongs: this is an interpretation of Harbor's exception names
rather than of ours.
"""

from __future__ import annotations

# Review finding shown invalid: this module moved by `git mv` (STA-793) with only its
# import repointed, so its docstrings are unchanged lines, not added ones.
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
