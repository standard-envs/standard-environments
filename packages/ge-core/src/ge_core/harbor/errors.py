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

from collections.abc import Mapping
from typing import Any

from ge_core.models.task import GateError

#: Harbor's oracle agent, and the error 0.28 records when its `solve.sh` exits non-zero;
#: 0.25 recorded none, so GE lets the verifier's score decide (ruling 2026-12-05).
ORACLE_AGENT = "oracle"
SOLUTION_EXIT_ERROR = "NonZeroAgentExitCodeError"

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


def without_solution_exit(record: Mapping[str, Any]) -> dict[str, Any]:
    """*record* as Harbor 0.25 wrote it: an oracle trial's `solve.sh` exit, on the trial
    or a step, is no recorded exception; any other record is copied unchanged."""
    agent = record.get("agent_info")
    if not isinstance(agent, Mapping) or agent.get("name") != ORACLE_AGENT:
        return dict(record)

    def cleared(item: Mapping[str, Any]) -> dict[str, Any]:
        """*item* without the oracle's exit error, keeping any other exception."""
        info = item.get("exception_info")
        if (
            isinstance(info, Mapping)
            and info.get("exception_type") == SOLUTION_EXIT_ERROR
        ):
            return {**item, "exception_info": None}
        return dict(item)

    result = cleared(record)
    steps = record.get("step_results")
    if isinstance(steps, list):
        result["step_results"] = [
            cleared(step) if isinstance(step, Mapping) else step for step in steps
        ]
    return result


__all__ = [
    "EXCEPTION_CODES",
    "ORACLE_AGENT",
    "SOLUTION_EXIT_ERROR",
    "GateError",
    "classify_exception",
    "without_solution_exit",
]
