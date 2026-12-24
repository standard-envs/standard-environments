"""Agent-phase outcome from typed Harbor evidence (ticket 166).

A harness that exits 0 after printing a gateway error leaves no exception in
Harbor's result; the only structured trace is a finished agent phase whose
usage counters are all exactly zero. That is a failed attempt, never a score."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from harbor.agents.installed.base import (
    ApiConnectionClosedError,
    ApiInternalServerError,
    ApiOverloadedError,
    ApiResponseStalledError,
)

from ge_cli_core.harbor.reward_errors import (
    InvalidRewardErrors,
    normalize_reward_error_kind,
    parse_reward_errors,
)
from ge_cli_core.harbor.safe_read import (
    MAX_INGEST_JSON_BYTES,
    open_confined_bytes,
    read_confined_bytes,
)
from ge_core.harbor.error_policy import (
    REWARD_VALID_TYPES,
    exhausted_budget,
    refused,
    retry_can_help,
    reward_counts,
)
from ge_core.harbor.evidence import holds_rewards, strip_reserved_fields
from ge_core.harbor.reward_dimensions import collect_reward_dimensions
from ge_core.harbor.step_agents import steps_with_agent
from ge_core.harbor.verifier_details import UNSCORED_KEY
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION
from ge_core.retry_policy import REGRADE_ERROR, retries_automatically
from ge_core.task_tree import TaskPath

#: Payload keys the platform writes; raw copies arriving from Harbor are stripped.
ATTEMPT_OUTCOME_KEY = "_ge_attempt_outcome"
#: The gateway's own counts for the job a trial belongs to, copied into each trial.
GATEWAY_USAGE_KEY = "_ge_gateway_usage"
#: Why a scored attempt scored the way it did, when the verifier said so (166).
SCORE_REASON_KEY = "_ge_score_reason"
NO_ANSWER = "no_answer"
#: The model refused the task and the attempt scored 0; since harbor-patches#99 Harbor
#: records that 0 without running the verifier.
REFUSAL = "refusal"
_NOT_JUDGED_MARKS = ("judge not invoked", "no agent output")
ATTEMPT_FAILURE_KEY = "_ge_attempt_failure"
#: Failure codes this module can prove.
AGENT_NO_MODEL_CALLS = "agent_no_model_calls"
VERIFIER_NOT_SCORED = "verifier_not_scored"
JUDGE_CREDENTIAL_UNUSABLE = "judge_credential_unusable"
JUDGE_MODEL_UNSUPPORTED = "judge_model_unsupported"
ENVIRONMENT_IMAGE_UNAVAILABLE = "environment_image_unavailable"
AGENT_ENVIRONMENT_ERROR = "agent_environment_error"
PROVIDER_UNAVAILABLE = "provider_unavailable"
TASK_IMAGE_BUILD_FAILED = "task_image_build_failed"
TASK_IMAGE_BUILD_SETUP_FAILED = "task_image_build_setup_failed"
#: A regrade Harbor refused: the recorded run lacks an input the verifier declares.
SOURCE_EVIDENCE_INVALID = "source_evidence_invalid"
#: A grader-stage Harbor exception no row above names; its own text says what broke.
GRADER_EXCEPTION = "grader_exception"
#: An agent phase whose trial records a failed artifact copy no grader can replay.
ARTIFACT_COLLECTION_FAILED = "artifact_collection_failed"
#: Team repo checkout failed before grading, so the verifier never saw team work.
VERIFY_CHECKOUT_FAILED = "verify_checkout_failed"
_TEAM_LEDGER_NAME = "sandbox-ledger.jsonl"
_MARK_GRADED_NO_CHECKOUT = (
    "the final verifier ran without main checked out into the workdir "
    "(no verify_checkout)"
)
#: A verifier image build names its context: `tests:`, or `steps/<step>/tests:`.
_TESTS_IMAGE = re.compile(r"(?:steps/[^/]+/)?tests:")
#: The verifier's own verdict line when RewardKit could not grade.
NOT_SCORED_MARK = "[verifier] NOT SCORED"
#: Refusal lines, including unprefixed `NOT SCORED` and `HARD FAIL`.
_NOT_SCORED_LINE = re.compile(
    r"\[[^\]\n]+\] NOT SCORED|HARD FAIL|(?m:^[ \t]*NOT SCORED(?=[:\s]|$))"
)
#: The last line of a Python traceback: `module.SomeError: message`.
_EXCEPTION_LINE = re.compile(r"[\w.]+(?:Error|Exception): ")
_MAX_VERIFIER_STDOUT_BYTES = 256 * 1024
#: Harbor's usage counters; every one must be present and zero to conclude.
USAGE_FIELDS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
#: Detail shown inline to the operator; bounded before it is persisted.
MAX_MESSAGE_CHARS = 500
# Characters `str.split` folds. PostgreSQL `\s` is locale POSIX and misses the rest.
EXCEPTION_MESSAGE_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_ELISION = " … "
_MAX_TRAJECTORY_BYTES = MAX_INGEST_JSON_BYTES

AttemptOutcome = Literal["failed"]


class AttemptFailure(NamedTuple):
    """Structured failure of one attempt: where, what, detail, and retryability."""

    phase: Literal["agent", "verifier"]
    code: str
    message: str | None
    retryable: bool

    def projection(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }


def recorded_agent_failure(payload: Mapping[str, Any]) -> AttemptFailure | None:
    """The platform's stored agent failure, if any."""
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    if not isinstance(failure, Mapping) or failure.get("phase") != "agent":
        return None
    code = failure.get("code")
    message = failure.get("message")
    return AttemptFailure(
        "agent",
        code if isinstance(code, str) and code else AGENT_ENVIRONMENT_ERROR,
        message if isinstance(message, str) else None,
        failure.get("retryable") is True,
    )


def bounded_message(text: str) -> str:
    """*text* within `MAX_MESSAGE_CHARS`: a cut keeps its start, which names the
    failure, and its end, where Harbor appends the failed command's stderr."""
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    head = MAX_MESSAGE_CHARS // 3
    return text[:head] + _ELISION + text[-(MAX_MESSAGE_CHARS - head - len(_ELISION)) :]


def exception_message(info: object) -> str:
    """The message in Harbor's exception record *info*, whitespace collapsed; empty when
    Harbor recorded none."""
    raw = info.get("exception_message") if isinstance(info, Mapping) else None
    return " ".join(str(raw or "").split())


def exception_detail(kind: str, info: object, prefix: str = "") -> str:
    """*prefix*, then `<kind>: <message>` from Harbor's record *info* (*kind* alone when
    it holds no message), cut by `bounded_message`."""
    message = exception_message(info)
    return bounded_message(prefix + (f"{kind}: {message}" if message else kind))


#: What `exception_detail` wrote after a step's prefix: a kind, maybe an exit code.
# Reviews do not hold: other text may follow the kind (`ApiRateLimitError: x`); Harbor
# refuses ':' in a step name since 2ea3920d4 (2026-10-13), none was seen in stored step
# failures on 2026-12-23, and only an admin's import of an older run could bring one.
_RECORDED_EXCEPTION = re.compile(
    r"(?:step .*?: )?(\w+)"
    r"(?:: (?:Command failed \(exit (\d+)\))?|(?: \(\d+ steps failed\))?$)"
)


def recorded_exception(message: object) -> tuple[str | None, int | None]:
    """The exception kind and the failed command's exit code in a stored failure
    *message*, as `exception_detail` wrote it; None for each it does not name."""
    found = _RECORDED_EXCEPTION.match(message) if isinstance(message, str) else None
    if found is None:
        return None, None
    return found[1], int(found[2]) if found[2] else None


def grading_exception_reason(kind: str | None) -> str:
    """The failure reason for a Harbor exception recorded at the grader stage: refused
    regrade evidence, a verifier that did not score, else the exception itself."""
    if kind == REGRADE_ERROR:
        return SOURCE_EVIDENCE_INVALID
    if kind in GRADER_EXCEPTION_TYPES:
        return VERIFIER_NOT_SCORED
    return GRADER_EXCEPTION


def _amount(value: object) -> float | None:
    """*value* as a finite number, else None: a usage count or cost Harbor recorded."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _recorded_costs(agent_result: Mapping[str, Any]) -> list[object]:
    """Every cost one agent record holds: its total, and each model's own."""
    usage = agent_result.get("model_usage")
    models = usage.values() if isinstance(usage, Mapping) else ()
    return [
        agent_result.get("cost_usd"),
        *(model.get("cost_usd") for model in models if isinstance(model, Mapping)),
    ]


def classify_agent_phase(
    trial_result: Mapping[str, Any],
    *,
    final_message: str | None = None,
    gateway_requests: int | None = None,
    gateway_requests_scope: Literal["agent", "job"] = "agent",
    trajectory_model_calls: int | None = None,
    graded_error: bool = False,
    include_steps: bool = False,
) -> AttemptFailure | None:
    """Prefer gateway/ATIF calls over usage; include_steps checks each agent step.
    Unknown usage or a recorded cost cannot establish an agent failure."""
    info = trial_result.get("exception_info")
    if info and not (
        graded_error
        and isinstance(info, Mapping)
        and info.get("exception_type") in GRADED_AGENT_ERROR_TYPES
    ):
        return None
    # Retained-source checks need step usage even without a graded exception;
    # graded_error separately controls exception and job-wide gateway evidence.
    steps = trial_result.get("step_results")
    records = (
        steps_with_agent(steps)
        if (graded_error or include_steps) and isinstance(steps, list) and steps
        else [trial_result]
    )
    if not records:  # No agent started, so no usage can name an agent failure.
        return None
    provider_refusal = _provider_refusal(info)
    counts: list[Any] = []
    costs: list[Any] = []
    for record in records:
        if not isinstance(record, Mapping):
            return None
        agent_result = record.get("agent_result")
        execution = record.get("agent_execution")
        if not isinstance(agent_result, Mapping) or not isinstance(execution, Mapping):
            return None
        if execution.get("finished_at") is None:
            return None
        provider_refusal |= _provider_refusal(record.get("exception_info"))
        counts.extend(agent_result.get(field) for field in USAGE_FIELDS)
        costs.extend(_recorded_costs(agent_result))
    if graded_error and provider_refusal:
        return None
    if graded_error and gateway_requests_scope == "job" and gateway_requests != 0:
        gateway_requests = None
    if gateway_requests is not None:
        if gateway_requests > 0:
            return None
        return AttemptFailure("agent", AGENT_NO_MODEL_CALLS, final_message, True)
    if trajectory_model_calls is not None and trajectory_model_calls > 0:
        return None
    # A provider bills only a call it answered, so a recorded cost is a model call:
    # Claude Code meters a reply it refused as zero tokens (trial f8adda3f).
    # Review (2026-11-15): a trajectory with no model step never failed an attempt,
    # and no stored trial has an estimated cost (1 of 10,718 is the refusal above).
    if any((_amount(cost) or 0) > 0 for cost in costs):
        return None
    if any(_amount(count) is None for count in counts):
        return None
    if any(count != 0 for count in counts):
        return None
    return AttemptFailure("agent", AGENT_NO_MODEL_CALLS, final_message, True)


def _provider_refusal(info: object) -> bool:
    """A recorded provider policy rejection proves the request reached the model."""
    # Harbor gives provider rejection and call-free safety refusal the same cause;
    # its policy has no request-evidence field, so only the provider type proves a call.
    return (
        isinstance(info, Mapping)
        and info.get("exception_type") == "ContentPolicyViolationError"
    )


_JUDGE_AUTH_MARKS = (
    "401 unauthorized",
    "unauthorized",
    "token is expired",
    "refresh token",
    "access token",
    "could not be refreshed",
    "authentication token",
    "sign in again",
)


#: The provider refused the judge model for this credential; same inputs refuse again.
_JUDGE_MODEL_MARKS = (
    "model is not supported",
    "is not supported when using",
    "model_not_found",
    "does not exist or you do not have access",
    "unsupported model",
)


_IMAGE_PULL_MARKS = (
    "pull access denied",
    "manifest unknown",
    "not found: manifest",
    "repository does not exist",
    "no such image",
)


AGENT_TIMEOUT = "AgentTimeoutError"
#: Harbor's provider errors a retry can clear; `ApiRateLimitError` is not one: 65 of
#: its 68 production failures in Oct-Nov 2026 were quotas that reset hours later.
TRANSIENT_AGENT_EXCEPTIONS: dict[str, str] = {
    error.__name__: PROVIDER_UNAVAILABLE
    for error in (
        ApiInternalServerError,
        ApiOverloadedError,
        ApiConnectionClosedError,
        ApiResponseStalledError,
    )
}

#: Agent errors whose grade counts: Harbor's `reward_valid` rows, so its table is the
#: one rule (principal, 2026-11-14: SE should not recreate Harbor's rules).
GRADED_AGENT_ERROR_TYPES = REWARD_VALID_TYPES

#: SE's task image exceptions and the failure code each names; their retry is
#: SE's row in `error_policy.py`, so each fact is stated once.
_IMAGE_BUILD_FAILURES = {
    "TaskImageBuildSetupError": TASK_IMAGE_BUILD_SETUP_FAILED,
    "TaskImageBuildError": TASK_IMAGE_BUILD_FAILED,
}

#: Grader exceptions a regrade treats as grading-only when the agent's run is
#: proved; `TaskImageBuildSetupError` can also come from the agent's image.
GRADING_ONLY_TYPES = frozenset(
    {
        "AddRewardkitDirError",
        "AddTestsDirError",
        "DownloadVerifierDirError",
        "JudgeCliCheckFailedError",
        "JudgeCliStaleError",
        "RewardFileEmptyError",
        "RewardFileNotFoundError",
        "TaskImageBuildSetupError",
        "VerifierOutputParseError",
        "VerifierTimeoutError",
        "VerifierTransportError",
    }
)

#: Grader-stage exceptions (`GRADING_ONLY_TYPES` plus usage limits and `RegradeError`);
#: hand-listed since Harbor's 0.28 error table names no stage (`test_error_policy.py`).
GRADER_EXCEPTION_TYPES = GRADING_ONLY_TYPES | {
    "ApiUsageLimitError",
    REGRADE_ERROR,
}

#: Marks a synthetic zero caused only by timeouts. The timeout counts read it.
TIMEOUT_ZERO_KEY = "_ge_timeout_zero"
BUDGET_ZERO_KEY = "_ge_budget_zero"


def _recorded_exceptions(
    trial_result: Mapping[str, Any], agent_record: Mapping[str, Any] | None
) -> list[object] | None:
    """Exception types recorded by a finished trial, its agent record and their steps;
    None when the trial is unfinished or a record is malformed."""
    finished_at = trial_result.get("finished_at")
    if isinstance(finished_at, str):
        try:
            finished_at = datetime.fromisoformat(finished_at)
        except ValueError:
            return None
    if not isinstance(finished_at, datetime):
        return None
    kinds: list[object] = []
    for record in (trial_result, agent_record):
        if record is None:
            continue
        # A separate Batch agent record's steps count like the primary record's.
        steps = record.get("step_results", [])
        if steps is None:
            steps = []
        if not isinstance(steps, list) or any(
            not isinstance(step, Mapping) for step in steps
        ):
            return None
        for item in (record, *steps):
            info = item.get("exception_info")
            if not info:
                continue
            if not isinstance(info, Mapping):
                return None
            kinds.append(info.get("exception_type"))
    return kinds


def _finished_graded_agent_error(
    trial_result: Mapping[str, Any], agent_record: Mapping[str, Any] | None
) -> bool:
    """Finished, with at least one exception, and Harbor counts the reward beside every
    one (an exhausted budget or a refusal); any other exception fails the attempt."""
    kinds = _recorded_exceptions(trial_result, agent_record)
    if not kinds:
        return False
    return all(isinstance(kind, str) and reward_counts(kind) for kind in kinds)


def refusal_scored_zero(
    trial_result: Mapping[str, Any], agent_record: Mapping[str, Any] | None = None
) -> bool:
    """Whether the primary reward is 0, every recorded exception's reward counts, and
    one is the agent refusing the task (Harbor's `agent_refused_task` rows)."""
    verifier = trial_result.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    score = (
        rewards.get(PREFERRED_REWARD_DIMENSION)
        if isinstance(rewards, Mapping)
        else None
    )
    if isinstance(score, bool) or not isinstance(score, (int, float)) or score != 0:
        return False
    if not _finished_graded_agent_error(trial_result, agent_record):
        return False
    kinds = _recorded_exceptions(trial_result, agent_record) or []
    return any(isinstance(kind, str) and refused(kind) for kind in kinds)


def graded_agent_error(
    trial_result: Mapping[str, Any],
    *,
    agent_record: Mapping[str, Any] | None = None,
    reward_errors: Mapping[str, Any] | None = None,
) -> bool:
    """An agent error whose reward Harbor counts is non-fatal only after completed,
    successful grading."""
    if not _finished_graded_agent_error(trial_result, agent_record):
        return False
    return _successful_grade(trial_result, reward_errors)


def _successful_grade(
    trial_result: Mapping[str, Any],
    reward_errors: Mapping[str, Any] | None,
    *,
    reward_parent: Mapping[str, Any] | None = None,
) -> bool:
    """The grade a counted agent error keeps: the primary `reward`, finite dimensions,
    and aggregate errors matching its parent namespace (None: no sidecar read)."""
    verifier = trial_result.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    if not isinstance(rewards, Mapping) or PREFERRED_REWARD_DIMENSION not in rewards:
        return False
    try:
        dimensions, _ = collect_reward_dimensions(
            reward_parent
            if reward_errors is not None and reward_parent is not None
            else trial_result
        )
    except ValueError:
        return False
    if reward_errors is None:
        return True
    if not isinstance(reward_errors, Mapping):
        return False
    try:
        # Read the sidecar as ingestion stores it: too deep to sanitise is invalid.
        sanitised = strip_reserved_fields(reward_errors)
        errors = parse_reward_errors(dict(cast(Mapping[str, Any], sanitised)))
    except (InvalidRewardErrors, ValueError, RecursionError):
        return False
    return all(
        normalize_reward_error_kind(outcome.get("kind")) == "aggregate"
        and dimension in dimensions
        for dimension, outcome in errors.items()
    )


def ungraded_agent_error(
    trial_result: Mapping[str, Any],
    *,
    agent_record: Mapping[str, Any] | None = None,
    reward_errors: Mapping[str, Any] | None = None,
) -> bool:
    """An exhausted budget whose verifier ran without writing a reward scores zero."""
    return (
        budget_zero_key(
            trial_result, agent_record=agent_record, reward_errors=reward_errors
        )
        is not None
    )


def budget_zero_key(
    trial_result: Mapping[str, Any],
    *,
    agent_record: Mapping[str, Any] | None = None,
    reward_errors: Mapping[str, Any] | None = None,
) -> str | None:
    """The ingest marker for a valid budget zero, retaining the timeout-only count."""
    kinds = _recorded_exceptions(trial_result, agent_record)
    if (
        not kinds
        or reward_errors
        or any(
            not isinstance(kind, str) or not exhausted_budget(kind) for kind in kinds
        )
    ):
        return None
    steps = trial_result.get("step_results")
    records = [trial_result, *(steps if isinstance(steps, list) else [])]
    # A verifier that never started graded nothing.
    if not any(_verifier_started(record) for record in records):
        return None
    verifier = trial_result.get("verifier_result")
    if verifier is not None and not isinstance(verifier, Mapping):
        return None
    try:
        dimensions, _ = collect_reward_dimensions(trial_result)
    except ValueError:
        return None
    if dimensions or (verifier and verifier.get("rewards")):
        return None
    return (
        TIMEOUT_ZERO_KEY
        if all(kind == AGENT_TIMEOUT for kind in kinds)
        else BUDGET_ZERO_KEY
    )


def _verifier_started(record: Any) -> bool:
    """Harbor's verifier timing on this record shows the verifier ran."""
    timing = record.get("verifier") if isinstance(record, Mapping) else None
    return isinstance(timing, Mapping) and timing.get("started_at") is not None


def zero_reward_view(trial_result: Mapping[str, Any]) -> dict[str, Any]:
    """The trial as graded with a primary reward of 0; the stored payload keeps the
    raw Harbor result, so only scoring reads this view."""
    verifier = trial_result.get("verifier_result")
    graded = dict(verifier) if isinstance(verifier, Mapping) else {}
    graded["rewards"] = {PREFERRED_REWARD_DIMENSION: 0.0}
    return {**trial_result, "verifier_result": graded}


def graded_error_scoring_view(
    trial_result: Mapping[str, Any],
    *,
    agent_record: Mapping[str, Any] | None = None,
    reward_errors: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """The trial as ingestion scores it: a rewardless graded agent error reads as 0."""
    if ungraded_agent_error(
        trial_result, agent_record=agent_record, reward_errors=reward_errors
    ):
        return zero_reward_view(trial_result)
    return trial_result


def scored_agent_error(
    trial_result: Mapping[str, Any],
    *,
    agent_record: Mapping[str, Any] | None = None,
    reward_errors: Mapping[str, Any] | None = None,
) -> bool:
    """A graded agent error that counts: its own rewards, or a 0 when the verifier left
    none (`graded_error_scoring_view`)."""
    return graded_agent_error(
        graded_error_scoring_view(
            trial_result, agent_record=agent_record, reward_errors=reward_errors
        ),
        agent_record=agent_record,
        reward_errors=reward_errors,
    )


def classify_agent_record(
    agent_record: Mapping[str, Any] | None,
) -> AttemptFailure | None:
    """The agent VM's own trial record raised before or during the run: the attempt
    failed in the agent phase. Pull failures and transient provider errors are named."""
    if not isinstance(agent_record, Mapping):
        return None
    info = agent_record.get("exception_info")
    if not isinstance(info, Mapping):
        return None
    message = exception_message(info)
    kind = str(info.get("exception_type") or "error")
    image_build = _IMAGE_BUILD_FAILURES.get(kind)
    if image_build is not None:
        return AttemptFailure(
            "agent", image_build, bounded_message(message), retry_can_help(kind)
        )
    lowered = message.lower()
    if any(mark in lowered for mark in _IMAGE_PULL_MARKS):
        return AttemptFailure(
            "agent", ENVIRONMENT_IMAGE_UNAVAILABLE, bounded_message(message), False
        )
    # Review (PR 1746) asked if a FAILED Batch phase swaps this for agent_execution.
    # In Oct-Nov 2026 all 141 Batch agent failures naming a Harbor ApiError stored this
    # classifier's code as the job's reason and none fell back, so the code reaches the
    # retry scheduler by the same path the earlier agent_environment_error did.
    code = TRANSIENT_AGENT_EXCEPTIONS.get(kind, AGENT_ENVIRONMENT_ERROR)
    return AttemptFailure(
        "agent", code, exception_detail(kind, info), retry_can_help(kind)
    )


def classify_step_failures(
    trial_result: Mapping[str, Any],
    *,
    agent_record: Mapping[str, Any] | None = None,
    reward_errors: Mapping[str, Any] | None = None,
    grading_only: bool = False,
    allow_budget_zero: bool = True,
) -> AttemptFailure | None:
    """A multi-step trial is a failed attempt when a step raised other than a counted
    agent error or a cancellation; a split run's agent steps are in its agent record."""
    if _cancelled(trial_result.get("exception_info")):
        return None  # the run's cancellation outranks any step's earlier failure
    graded = _successful_grade(trial_result, reward_errors) or (
        allow_budget_zero
        and ungraded_agent_error(
            trial_result, agent_record=agent_record, reward_errors=reward_errors
        )
    )
    failed = [
        (step.get("step_name") or "unnamed", failure)
        for record in (None if grading_only else agent_record, trial_result)
        if record is not None and isinstance(record.get("step_results"), list)
        for step in record["step_results"]
        if isinstance(step, Mapping)
        and (
            failure := _step_failure(
                step,
                reward_parent=record,
                graded=graded,
                grading_only=grading_only,
                reward_errors=reward_errors,
            )
        )
        is not None
    ]
    if not failed:
        return None
    # An agent failure reruns its grading too; a retry helps only if every step's would.
    phase = "agent" if any(f.phase == "agent" for _, f in failed) else "verifier"
    in_phase = [(n, f) for n, f in failed if f.phase == phase]
    manual = [(n, f) for n, f in failed if not retries_automatically(f.code, f.phase)]
    # Graded steps run on past a failed one; one that would fail again keeps it manual.
    name, first = next((s for s in in_phase if s in manual), in_phase[0])
    if manual and (name, first) not in manual:
        # Only a grader step is manual: the agent's generic reason, as before this rule.
        first = first._replace(code=AGENT_ENVIRONMENT_ERROR)
    others = f" ({len(failed)} steps failed)" if len(failed) > 1 else ""
    return first._replace(
        message=f"step {name}: {first.message or ''}{others}",
        retryable=all(f.retryable for _, f in failed),
    )


def _cancelled(info: object) -> bool:
    """A cancellation, as CLI import reads the trial level: its type says cancel."""
    kind = info.get("exception_type") if isinstance(info, Mapping) else None
    return isinstance(kind, str) and "cancel" in kind.lower()


def _step_failure(
    step: Mapping[str, Any],
    *,
    reward_parent: Mapping[str, Any],
    graded: bool,
    grading_only: bool,
    reward_errors: Mapping[str, Any] | None,
) -> AttemptFailure | None:
    """Classify a step error. Counted agent errors keep successful root or step grades,
    or qualify for a rewardless budget zero."""
    info = step.get("exception_info")
    kind = info.get("exception_type") if isinstance(info, Mapping) else None
    counted = isinstance(kind, str) and reward_counts(kind)
    if not isinstance(info, Mapping) or (counted and graded):
        return None
    if counted and _successful_grade(step, reward_errors, reward_parent=reward_parent):
        return None
    if _cancelled(info):
        return None
    image = classify_verifier_phase(step, None)  # grader images are named by path
    if grading_only:
        name = str(kind or "error")
        return image or AttemptFailure(
            "verifier",
            grading_exception_reason(name),
            exception_detail(name, info),
            retry_can_help(name),
        )
    if image is not None or not isinstance(kind, str) or kind.startswith("TaskImage"):
        return image or classify_agent_record(step)
    if kind in GRADER_EXCEPTION_TYPES:
        return AttemptFailure(
            "verifier",
            grading_exception_reason(kind),
            exception_detail(kind, info),
            retry_can_help(kind),
        )
    return classify_agent_record(step)


def classify_verifier_phase(
    trial_result: Mapping[str, Any], verifier_stdout: str | None
) -> AttemptFailure | None:
    """A verifier that reported NOT SCORED graded nothing: the attempt failed in
    the verifier phase. A judge CLI refused for credentials is named as such."""
    info = trial_result.get("exception_info")
    kind = info.get("exception_type") if isinstance(info, Mapping) else None
    image_build = _IMAGE_BUILD_FAILURES.get(kind) if isinstance(kind, str) else None
    if image_build is not None and isinstance(info, Mapping):
        message = str(info.get("exception_message") or "")
        if _TESTS_IMAGE.match(message):
            return AttemptFailure(
                "verifier", image_build, bounded_message(message), retry_can_help(kind)
            )
    if not verifier_stdout or not any(
        _NOT_SCORED_LINE.search(_refusal_text(line))
        for line in verifier_stdout.splitlines()
    ):
        return None
    verifier = trial_result.get("verifier_result")
    if verifier is not None and (
        not isinstance(verifier, Mapping) or holds_rewards(verifier)
    ):
        return None
    return _not_scored_failure(verifier_stdout)


def _not_scored_failure(verifier_stdout: str) -> AttemptFailure:
    """Name why the judge did not score: a bad credential and a refused model
    both fail the same way again, so neither is retryable as submitted."""
    # Review (PR 1299): a grader's own refusal stays retryable. Only a judge CLI's exit
    # line has a known format; these marks in free grader text could be a passing
    # mention of a token, and a regrade under another judge is what clears a refusal.
    lowered = verifier_stdout.lower()
    judge_cli = "agent cli '" in lowered and "exited with code" in lowered
    if judge_cli and any(mark in lowered for mark in _JUDGE_AUTH_MARKS):
        code, retryable = JUDGE_CREDENTIAL_UNUSABLE, False
    elif judge_cli and any(mark in lowered for mark in _JUDGE_MODEL_MARKS):
        code, retryable = JUDGE_MODEL_UNSUPPORTED, False
    else:
        code, retryable = VERIFIER_NOT_SCORED, True
    return AttemptFailure(
        "verifier", code, _verifier_detail(verifier_stdout), retryable
    )


def _trial_exception_kind(exception_info: Mapping[str, Any] | None) -> str | None:
    """The trial's exception type, except an agent's own exit."""
    kind = (
        exception_info.get("exception_type")
        if isinstance(exception_info, Mapping)
        else None
    )
    if not isinstance(kind, str) or not kind.strip() or "Agent" in kind:
        return None
    return kind.strip()


def _grader_retryable(kind: str | None) -> bool:
    """Read Harbor's policy only for grader exceptions; keep `RewardFileNotFoundError`
    retryable on Batch even with no stdout so blank and printed paths agree."""
    if (
        kind is None
        or kind == "RewardFileNotFoundError"
        or kind not in GRADER_EXCEPTION_TYPES
    ):
        return True
    return retry_can_help(kind)


def _last_line_with_exception(
    failure: AttemptFailure, exception_info: Mapping[str, Any] | None
) -> AttemptFailure:
    """Name a grader exception before a last line. A missing reward file does not."""
    kind = _trial_exception_kind(exception_info)
    message = failure.message or ""
    prefix = "grader did not score; its last output:"
    if (
        kind is None
        or kind == "RewardFileNotFoundError"
        or not message.startswith(prefix)
    ):
        return failure
    recorded = exception_message(exception_info)
    body = f"{kind}: {recorded}" if recorded else kind
    last = message.removeprefix(prefix).strip()
    return failure._replace(
        message=bounded_message(
            f"batch grader did not score: {body}; its last output: {last}"
        ),
        retryable=failure.retryable and _grader_retryable(kind),
    )


def classify_grader_attestation(
    reason: str | None,
    *,
    verifier_stdout: str | None = None,
    scored: bool = False,
    exception_info: Mapping[str, Any] | None = None,
) -> AttemptFailure | None:
    """A grader attested incomplete, or an unscored regrade, failed in the verifier
    phase; retained stdout names why, else the trial's own exception."""
    if reason == "batch_regrade_agent_elsewhere":
        if not scored and _printed_lines(verifier_stdout):
            return _not_scored_failure(verifier_stdout or "")
        return None
    if reason != "batch_grader_incomplete":
        return None
    # A last line names a grader exception other than a missing reward
    # file, then the line.

    # Review finding shown invalid: Codex asked to hide this line from public
    # last_error. run_read shows it to strangers by the public-run ruling, and
    # scrubbing still runs before the message is stored.
    if _printed_lines(verifier_stdout):
        return _last_line_with_exception(
            _not_scored_failure(verifier_stdout or ""), exception_info
        )
    kind = _trial_exception_kind(exception_info)
    if kind is not None:
        return AttemptFailure(
            "verifier",
            VERIFIER_NOT_SCORED,
            exception_detail(
                kind.strip(), exception_info, prefix="batch grader did not score: "
            ),
            _grader_retryable(kind),
        )
    return AttemptFailure(
        "verifier", VERIFIER_NOT_SCORED, "batch grader did not score", True
    )


def classify_collection_lost(lost: bool) -> AttemptFailure | None:
    """A lost copy with nothing scored and no earlier cause (*lost*) failed the agent
    phase. Harbor's regrade refuses the trial, so only an operator's Retry reruns it."""
    # Review finding shown invalid: it takes a bool because `regrade_policy` imports
    # this module, so the manifest check cannot run here without an import cycle.
    if not lost:
        return None
    return AttemptFailure(
        "agent",
        ARTIFACT_COLLECTION_FAILED,
        "artifact collection failed in the agent phase (for example a full disk; "
        "see the trial's artifacts manifest)",
        False,
    )


def classify_grader_refusal(
    reward_details: Mapping[str, Any] | None,
) -> AttemptFailure | None:
    """A grader that said its own run did not score (`UNSCORED_KEY` in its details,
    root or step) graded nothing, whatever reward it wrote (1545)."""
    from ge_core.harbor.reward_details import InvalidRewardDetails, detail_leaves

    # Review (1545): only registry converters write `UNSCORED_KEY`. RewardKit's details
    # schema has no such field, and a verifier writing one itself is the grader's own
    # declaration, which this rule honours.
    for detail in (reward_details or {}).values():
        try:
            leaves = detail_leaves(detail)
        except InvalidRewardDetails:
            continue
        for leaf in leaves:
            reason = leaf.get(UNSCORED_KEY)
            if isinstance(reason, str) and reason.strip():
                # No step prefix: a reward key may be a root dimension with `/` or a
                # step with `:` and spaces, so free-form keys cannot name a step.
                message = bounded_message(" ".join(reason.split()))
                return AttemptFailure("verifier", VERIFIER_NOT_SCORED, message, True)
    return None


def collect_team_checkout_failure(trial_dir: TaskPath) -> str | None:
    """Return bounded detail when `sandbox-ledger.jsonl` records a failed pre-verifier
    checkout with no later checkout; absent, unreadable or clean ledgers return None."""
    # Upstream `workdir.seed()` always seeds `refs/heads/main`, so an empty agent
    # submission still passes `checkout_main` and scores 0.0; only checkout faults fail.
    path = trial_dir / _TEAM_LEDGER_NAME
    failure: str | None = None
    try:
        if not path.is_file():
            return None
        with open_confined_bytes(path, root=trial_dir) as handle:
            for raw_line in handle:
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except (json.JSONDecodeError, RecursionError, ValueError):
                    continue
                if not isinstance(row, Mapping):
                    continue
                event = row.get("event")
                if event == "verify_checkout_late" or (
                    event is None and isinstance(row.get("verify_checkout"), Mapping)
                ):
                    failure = None
                elif event == "verify_checkout_failed":
                    err = row.get("error")
                    failure = (
                        " ".join(err.split())
                        if isinstance(err, str) and err.strip()
                        else "team repository checkout failed before grading"
                    )
                elif event == "verifier_without_checkout" and failure is None:
                    workdir = row.get("workdir")
                    where = (
                        f" into {workdir.strip()}"
                        if isinstance(workdir, str) and workdir.strip()
                        else ""
                    )
                    failure = f"verifier ran without main checked out{where}"
                elif (
                    event == "mark_graded"
                    and row.get("status") == "failed"
                    and failure is None
                ):
                    err = row.get("error")
                    if isinstance(err, str) and _MARK_GRADED_NO_CHECKOUT in err:
                        failure = " ".join(err.split())
    except OSError:
        # Review (PR 3817): optional companion readers return None on OSError so
        # a symlink or unreadable file never fails an ordinary non-team trial.
        return None
    return bounded_message(failure) if failure else None


def classify_team_checkout_failure(reason: str | None) -> AttemptFailure | None:
    """A failed pre-verifier team checkout is a verifier error, not 0.0."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    # Review (PR 3817, automatic retry): by design, like verifier_not_scored.
    # Checkout failures always keep a trial (after_trial is provider_unavailable
    # only) and team runs grade in place, so Retry failed reruns them manually.
    return AttemptFailure(
        "verifier",
        VERIFY_CHECKOUT_FAILED,
        bounded_message(" ".join(reason.split())),
        True,
    )


def _printed_lines(stdout: str | None) -> list[str]:
    """Lines that remain after Harbor's box decoration is removed."""
    if not stdout:
        return []
    return [
        line.strip(" \t|+-") for line in stdout.splitlines() if line.strip(" \t|+-")
    ]


def _refusal_text(line: str) -> str:
    """Drop a leading box prefix. A diff marker stays, so it is not a refusal."""
    text = line.lstrip(" \t")
    if text.startswith("|"):
        return text[1:].lstrip(" \t")
    return line.strip()


def _verifier_detail(stdout: str) -> str:
    """The judge's last ERROR line, else the grader's refusal line, else its last
    line named as output rather than as a verdict."""
    lines = _printed_lines(stdout)
    # Review finding shown invalid: on 2026-12-07, 3 stored failures had both
    # an ERROR line and a refusal. Each ERROR line was the judge rejecting its
    # model, which explains `[verifier] NOT SCORED: rewardkit exited 1`. No
    # unrelated ERROR line hid a refusal, so an ERROR line stays first.
    errors = [line for line in lines if "ERROR" in line and "codex_" not in line]
    if not errors:
        errors = [line for line in lines if "ERROR" in line]
    refusals = [
        _refusal_text(line)
        for line in stdout.splitlines()
        if _NOT_SCORED_LINE.search(_refusal_text(line))
    ]
    last = lines[-1] if lines else ""
    if errors:
        chosen = errors[-1]
    elif refusals and _EXCEPTION_LINE.match(last):
        chosen = f"{refusals[0]} {last}"
    elif refusals:
        chosen = refusals[0]
    else:
        quoted = " ".join(last.split())
        chosen = (
            f"grader did not score; its last output: {quoted}"
            if quoted
            else NOT_SCORED_MARK
        )
    return bounded_message(" ".join(chosen.split()) or NOT_SCORED_MARK)


def collect_verifier_stdout(trial_dir: TaskPath) -> str | None:
    """The tail of `verifier/test-stdout.txt` under a trial dir; absent is None."""
    path = trial_dir / "verifier" / "test-stdout.txt"
    try:
        with open_confined_bytes(path, root=trial_dir) as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - _MAX_VERIFIER_STDOUT_BYTES))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def trajectory_final_message(document: Mapping[str, Any]) -> str | None:
    """The last step's text from an ATIF trajectory, bounded. Detail only: the
    classifier never reads it."""
    steps = document.get("steps")
    if not isinstance(steps, list):
        return None
    for step in reversed(steps):
        if not isinstance(step, Mapping):
            continue
        text = step.get("message")
        if text is None:
            text = step.get("content")
        if isinstance(text, str) and text.strip():
            text = " ".join(text.split())
            return text[:MAX_MESSAGE_CHARS]
    return None


def trajectory_model_calls(document: Mapping[str, Any]) -> int | None:
    """Count typed ATIF agent steps that name their resolved model."""
    steps = document.get("steps")
    if not isinstance(steps, list):
        return None
    return sum(
        1
        for step in steps
        if isinstance(step, Mapping)
        and step.get("source") == "agent"
        and isinstance(step.get("model_name"), str)
        and bool(step["model_name"].strip())
    )


def _read_bounded_trajectory(
    trial_dir: TaskPath,
) -> tuple[bytes, Mapping[str, Any]] | None:
    """Read and parse `agent/trajectory.json` within `_MAX_TRAJECTORY_BYTES`."""
    path = trial_dir / "agent" / "trajectory.json"
    try:
        payload = read_confined_bytes(
            path, root=trial_dir, max_bytes=_MAX_TRAJECTORY_BYTES
        )
        document = json.loads(payload.decode("utf-8"))
    except (OSError, json.JSONDecodeError, RecursionError, UnicodeDecodeError):
        return None
    if not isinstance(document, Mapping):
        return None
    return payload, document


def collect_agent_final_message(trial_dir: TaskPath) -> str | None:
    """Read bounded `agent/trajectory.json` under a trial directory; absent is None."""
    loaded = _read_bounded_trajectory(trial_dir)
    if loaded is None:
        return None
    _, document = loaded
    return trajectory_final_message(document)


def collect_agent_model_call_evidence(
    trial_dir: TaskPath,
) -> tuple[int | None, str | None]:
    """Count typed calls and pin the exact bounded ATIF bytes used for them."""
    loaded = _read_bounded_trajectory(trial_dir)
    if loaded is None:
        return None, None
    payload, document = loaded
    return trajectory_model_calls(document), "sha256:" + hashlib.sha256(
        payload
    ).hexdigest()


def collect_agent_model_calls(trial_dir: Path) -> int | None:
    """Read typed model-call evidence from a bounded ATIF trajectory."""
    return collect_agent_model_call_evidence(trial_dir)[0]


def classify_score_reason(reward_details: Mapping[str, Any] | None) -> str | None:
    """Label a trial only when every detail proves an unjudged zero."""
    if not reward_details:
        return None
    from ge_core.harbor.reward_details import InvalidRewardDetails, detail_leaves

    found = False
    for detail in reward_details.values():
        try:
            items = detail_leaves(detail)
        except InvalidRewardDetails:
            return None
        if not items:
            return None
        for item in items:
            if not isinstance(item, Mapping) or item.get("criteria") != []:
                return None
            score = item.get("score")
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or score != 0
                or not math.isfinite(score)
            ):
                return None
            note = item.get("note")
            if not isinstance(note, str) or not any(
                mark in note.lower() for mark in _NOT_JUDGED_MARKS
            ):
                return None
            found = True
    return NO_ANSWER if found else None
