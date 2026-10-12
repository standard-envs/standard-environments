"""Two views of a trial: the submitter's, and everyone else's.

`trial_visible_to` widened *who* may read a benchmark task's trials. This
decides *what* they read, and the two are deliberately separate decisions --
conflating them is how a visibility change becomes a disclosure change without
anyone writing that down.

**What the public view withholds, and why each one.**

* `trial_uri` is an absolute `file:///` URL into the machine that ran the
  trial. The checked-in fixture reads
  `file:///Users/djb/Projects/datasets/jobs/...`, so the field publishes an
  operator's username and directory layout to every authenticated caller.
* `harbor_payload` is the whole `TrialResult`, which embeds that same URI plus
  `config.trials_dir` and the full agent configuration. The scrubber
  (`ge_core.scrubber`) masks *credentials* by shape; it does not touch paths,
  usernames, or configuration, and was never meant to.
* `submitted_by` names the person who ran it. A benchmark result is a fact
  about a task and an agent; who happened to run it is not part of the result,
  and publishing it turns a leaderboard into an activity feed.

Everything the ruling asks for survives: rewards, cost, token counts, agent and
model identity, timings, the exception type, and the digests that let a client
join the trial back to its task.
"""

from __future__ import annotations

from ge_api.db.tables import Trial
from ge_api.schemas import AttemptFailureRead, TrialRead
from ge_api.services.evaluation_config import retained_reasoning_effort
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)
from ge_core.ports.identity import Principal

#: Set to null in the public view. Named once, here, so the list and detail
#: routes cannot drift apart on what "redacted" means.
REDACTED_FIELDS = ("trial_uri", "submitted_by")


def viewer_owns(trial: Trial, principal: Principal) -> bool:
    """Whether *principal* is reading their own trial (or is an admin).

    Admins get the unredacted view: an admin who cannot see the path a trial
    ran at cannot debug the run, and they already bypass every other read rule
    in `services.visibility`.
    """
    return principal.is_admin or trial.submitted_by == principal.user_id


def trial_read(trial: Trial, principal: Principal) -> TrialRead:
    """One trial, redacted unless the caller owns it.

    Redaction happens here rather than at the query, because the *rows* are
    legitimately visible -- it is three fields on an otherwise public record
    that are not. Filtering them in SQL would mean a second `select()` per
    view and two places to forget.
    """
    read = TrialRead.model_validate(trial)
    _attach_attempt_outcome(read, trial)
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    read.reasoning_effort = retained_reasoning_effort(payload)
    if viewer_owns(trial, principal):
        return read
    for field in REDACTED_FIELDS:
        setattr(read, field, None)
    if read.attempt_failure is not None:
        # The bounded detail may name the operator's own network; the code
        # and phase are enough for a public reader.
        read.attempt_failure = read.attempt_failure.model_copy(update={"message": None})
    read.redacted = True
    return read


def _attach_attempt_outcome(read: TrialRead, trial: Trial) -> None:
    """The platform's attempt classification rides in the payload projection."""
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    if payload.get(SCORE_REASON_KEY) == NO_ANSWER:
        read.score_reason = "no_answer"
    if payload.get(ATTEMPT_OUTCOME_KEY) != "failed":
        return
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    read.attempt_outcome = "failed"
    if isinstance(failure, dict):
        try:
            read.attempt_failure = AttemptFailureRead.model_validate(failure)
        except ValueError:
            read.attempt_failure = None
