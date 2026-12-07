"""What Harbor's grader-only regrade needs from a recorded trial and its task."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from harbor.constants import MAIN_SERVICE_NAME
from harbor.job import CANCELLED_ERROR_TYPE
from harbor.models.task.config import TaskConfig, TaskOS
from harbor.models.trial.artifact_manifest import ArtifactManifestEntry
from harbor.models.trial.paths import EnvironmentPaths

from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GATEWAY_USAGE_KEY,
    GRADER_EXCEPTION_TYPES,
    USAGE_FIELDS,
    VERIFIER_ONLY_EXCEPTIONS,
    AttemptFailure,
    _amount,
    _recorded_costs,
    classify_agent_phase,
    exception_detail,
    recorded_agent_failure,
    scored_agent_error,
)
from ge_core.harbor.step_agents import agent_skipped, steps_with_agent
from ge_core.retry_policy import REGRADE_ERROR
from ge_core.task_tree import TaskPath

SOURCE_AGENT_OUTCOME_UNKNOWN = "source_agent_outcome_unknown"
SOURCE_AGENT_OUTCOME_UNAVAILABLE = "retained source agent outcome is unavailable"


def source_agent_failure_refusal(failure: AttemptFailure | None) -> str | None:
    """Name the refusal for a resolved source-agent failure."""
    if failure is None:
        return None
    if failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN:
        return SOURCE_AGENT_OUTCOME_UNAVAILABLE
    return "source agent failed; rerun the agent"


#: Grader exceptions no agent phase raises, by Harbor's and SE's error tables: only
#: these may be admitted as grading-only, since a shared type cannot prove its phase.
GRADING_ONLY_TYPES = VERIFIER_ONLY_EXCEPTIONS


def _record_proves_agent(record: Mapping[str, Any]) -> bool:
    """Whether this agent record finished and reached a model: a positive usage count
    or a recorded cost, never an unknown one."""
    execution = record.get("agent_execution")
    if not isinstance(execution, Mapping) or execution.get("finished_at") is None:
        return False
    result = record.get("agent_result")
    if not isinstance(result, Mapping):
        return False
    counts = [result.get(field) for field in USAGE_FIELDS]
    if any(
        isinstance(count, (int, float)) and not isinstance(count, bool) and count > 0
        for count in counts
    ):
        return True
    return any((_amount(cost) or 0) > 0 for cost in _recorded_costs(result))


def source_gateway_requests(payload: Mapping[str, Any]) -> int | None:
    """Model calls the gateway answered for the source job, from its stored job-scoped
    usage: a request the provider refused reached no model."""
    usage = payload.get(GATEWAY_USAGE_KEY)
    if not isinstance(usage, Mapping) or usage.get("scope") != "job":
        return None
    requests, failed = usage.get("requests"), usage.get("failed_requests", 0)
    if isinstance(requests, bool) or not isinstance(requests, int):
        return None
    if isinstance(failed, bool) or not isinstance(failed, int):
        return None
    return max(requests - failed, 0)


def _answered_agent_run(
    payload: Mapping[str, Any], gateway_requests: int | None
) -> bool:
    """Whether the source's agent provably ran: the gateway answered calls, every agent
    output was recorded, and every agent execution finished."""
    if gateway_requests is None or gateway_requests < 1:
        return False
    if not agent_outputs_recorded(payload):
        return False
    steps = payload.get("step_results")
    records = (
        steps_with_agent(steps) if isinstance(steps, list) and steps else [payload]
    )
    if not records:
        return False
    return all(
        isinstance(record, Mapping)
        and isinstance(record.get("agent_execution"), Mapping)
        and record["agent_execution"].get("finished_at") is not None
        for record in records
    )


def _unclassified_exception(info: Any) -> bool:
    """An exception other than Harbor's explicitly grading-only refusal."""
    # A grader exception alone does not prove the retained agent succeeded.
    # Markerless sources stay withheld until source-specific proof exists (#2436).
    if not info:
        return False
    kind = info.get("exception_type") if isinstance(info, Mapping) else None
    return kind != REGRADE_ERROR


def source_agent_refusal(
    payload: Mapping[str, Any], gateway_requests: int | None = None
) -> str | None:
    """Refuse recorded agent failures and unclassified source exceptions; the source's
    answered gateway calls prove the agent ran only with finished, recorded outputs."""
    failure = recorded_agent_failure(payload)
    if failure is None:
        marker = payload.get(ATTEMPT_FAILURE_KEY)
        if marker is not None and (
            not isinstance(marker, Mapping) or marker.get("phase") != "verifier"
        ):
            return SOURCE_AGENT_OUTCOME_UNAVAILABLE
        proof = (
            gateway_requests if _answered_agent_run(payload, gateway_requests) else None
        )
        steps = payload.get("step_results")
        # A step's grader exception is grading-only when the agent evidence shows it
        # ran; its agent exception yields only to a grade the trial actually earned.
        step_blocks = False
        for step in steps if isinstance(steps, list) else []:
            # A skipped step started no agent (its setup declared none), so its own
            # exception cannot be an agent-phase failure: the trial is grading-only.
            if agent_skipped(step):
                continue
            info = step.get("exception_info") if isinstance(step, Mapping) else None
            if not _unclassified_exception(info):
                continue
            kind = info.get("exception_type") if isinstance(info, Mapping) else None
            kind = kind if isinstance(kind, str) else None
            # Review finding shown invalid: source_agent_refusal alone could admit
            # a step with no agent_result and another carrying GRADING_ONLY_TYPES;
            # Harbor never writes that (trial.py:812, multi_step.py:204), and
            # callers check agent_outputs_recorded first (jobs.py:2533).
            if kind in GRADING_ONLY_TYPES:
                step_blocks = step_blocks or not (
                    proof is not None or _record_proves_agent(step)
                )
            elif kind in GRADER_EXCEPTION_TYPES:
                # Shared with the agent phase, so it cannot prove the verifier's.
                step_blocks = True
            elif not scored_agent_error(payload):
                step_blocks = True
        if marker is not None and (
            step_blocks
            or classify_agent_phase(
                {**payload, "exception_info": None},
                gateway_requests=proof,
                include_steps=True,
            )
        ):
            return SOURCE_AGENT_OUTCOME_UNAVAILABLE
        if marker is None:
            if (
                payload.get(ATTEMPT_OUTCOME_KEY) != "failed"
                and payload.get("_ge_evidence_authority") != "absent"
                and scored_agent_error(payload)
            ):
                return None
            info = payload.get("exception_info")
            kind = info.get("exception_type") if isinstance(info, Mapping) else None
            kind = kind if isinstance(kind, str) else None
            # A grader exception with the agent proven to have run is grading-only,
            # unless a step recorded its own failure.
            if proof is not None and kind in GRADING_ONLY_TYPES and not step_blocks:
                return None
            if (
                _unclassified_exception(info)
                or step_blocks
                # Stored usage alone cannot prove a zero-counter agent ran; the
                # source-scoped calls above are the proof (#2436).
                or classify_agent_phase(
                    payload, gateway_requests=proof, include_steps=True
                )
                is not None
            ):
                return SOURCE_AGENT_OUTCOME_UNAVAILABLE
        return None
    return source_agent_failure_refusal(failure)


def agent_outputs_recorded(payload: Mapping[str, Any]) -> bool:
    """True when every agent run of the trial recorded a result: each step that ran an
    agent for a multi-step trial (Harbor leaves the top null), else the trial's own."""
    steps = payload.get("step_results")
    if isinstance(steps, list) and steps:
        return all(
            isinstance(step, Mapping) and step.get("agent_result") is not None
            for step in steps_with_agent(steps)
        )
    return payload.get("agent_result") is not None


def recorded_units[P: TaskPath](trial_dir: P) -> dict[str, P]:
    """Where a recorded trial keeps its agent outputs, by step name: each
    `steps/<name>/` of a multi-step trial (none at the top), else "" for the trial."""
    steps = trial_dir / "steps"
    if steps.is_dir():
        return {
            p.name: p
            for p in sorted(steps.iterdir(), key=lambda p: p.name)
            if p.is_dir()
        }
    return {"": trial_dir}


def artifact_manifests[P: TaskPath](trial_dir: P) -> dict[str, P]:
    """Every artifacts manifest a recorded trial holds, by relative path: the trial's
    own and each step's, whichever exist (Harbor writes per step for multi-step)."""
    found: dict[str, P] = {}
    top = trial_dir / "artifacts" / "manifest.json"
    if top.is_file():
        found["artifacts/manifest.json"] = top
    for name, unit in recorded_units(trial_dir).items():
        manifest = unit / "artifacts" / "manifest.json"
        if name and manifest.is_file():
            found[f"steps/{name}/artifacts/manifest.json"] = manifest
    return found


# Harbor's regrade refuses a record with no row for the task OS's convention dir.
# Review finding shown invalid: the trial dir records no OS, so either dir counts.
# Harbor writes the row at the task OS's dir, and a record with only the other OS's
# row still fails at regrade as `batch_grader_incomplete`.
_CONVENTION_ROWS = frozenset(
    (MAIN_SERVICE_NAME, EnvironmentPaths.for_os(task_os).artifacts_dir.as_posix())
    for task_os in TaskOS
)


def collection_failed(trial_dir: TaskPath) -> bool:
    """True when Harbor's regrade would refuse a unit's artifacts: its manifest is
    missing or unreadable, has no convention-dir row, or a copy's latest row failed."""
    # Rows without `provenance` still count: Harbor's regrade reads every row whatever
    # its provenance, so dropping them would no longer predict the refusal.
    for unit in recorded_units(trial_dir).values():
        # Review finding shown invalid: ingest reads this agent-writable file from a
        # stored tree under INGEST_READ_MAX_BYTES, as it already parses the agent's own
        # trajectory.json (_MAX_TRAJECTORY_BYTES); a tighter manifest cap needs a dated
        # incident (CLAUDE.md Code rule 12), and none is recorded.
        try:
            # Decoded to text first, as Harbor's `read_text` reads it, so a byte-order
            # mark is unreadable here too (a UnicodeDecodeError is a ValueError).
            text = (unit / "artifacts" / "manifest.json").read_bytes().decode()
            rows = json.loads(text)
            # Review finding shown invalid: Harbor reads `{}` or `""` as no rows, and
            # its coverage check refuses a record with no convention-dir row, as below.
            if not isinstance(rows, list):
                return True
            # Harbor's regrade reads each row through this model and refuses the whole
            # manifest as unreadable when one fails (pydantic's error is a ValueError).
            entries = [ArtifactManifestEntry.model_validate(row) for row in rows]
        except (OSError, ValueError, RecursionError):
            return True
        collected = {
            (e.service or MAIN_SERVICE_NAME, e.source.rstrip("/")) for e in entries
        }
        if not collected & _CONVENTION_ROWS:
            return True
        # Review finding shown invalid: Harbor's regrade groups rows by service and
        # source, then takes the latest row at each declared destination (regrade.py's
        # `_artifact_coverage_problems`), so a later `ok` at one destination never
        # clears a `failed` one at another destination the task also declares.
        latest = {
            (
                entry.service or MAIN_SERVICE_NAME,
                entry.source.rstrip("/"),
                entry.destination,
            ): entry.status
            for entry in entries
        }
        if "failed" in latest.values():
            return True
    return False


def collection_lost(trial_dir: TaskPath, recorded: Mapping[str, Any]) -> bool:
    """A trial whose agent recorded output with no exception at the top or in any step,
    but whose artifacts Harbor's regrade refuses (`collection_failed`; 3a9217b9)."""
    if not agent_outputs_recorded(recorded):
        return False
    steps = recorded.get("step_results")
    units = [recorded, *(steps if isinstance(steps, list) else [])]
    # Harbor collects from a dead container after a trial's own exception too, and a
    # verifier that raised in the trial keeps that cause.
    if any(isinstance(unit, Mapping) and unit.get("exception_info") for unit in units):
        return False
    # Review finding shown invalid: a missing manifest is lost on every lane, since
    # Harbor's regrade raises RegradeError for any source without a readable
    # artifacts/manifest.json (`read_artifact_manifest`), so only a rerun can score it.
    return collection_failed(trial_dir)


def harbor_cancelled(recorded: Mapping[str, Any]) -> bool:
    """True when Harbor recorded the trial as cancelled, the test its own Job uses
    to count cancelled trials (`_is_cancelled_result`)."""
    raised = recorded.get("exception_info")
    return (
        isinstance(raised, Mapping)
        and raised.get("exception_type") == CANCELLED_ERROR_TYPE
    )


def recorded_state_paths(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Each container state folder a trial's result names, relative to the trial:
    the trial's own and every step's (Harbor's `container_state.path`)."""
    records = [payload.get("container_state")]
    steps = payload.get("step_results")
    if isinstance(steps, list):
        records += [s.get("container_state") for s in steps if isinstance(s, Mapping)]
    return tuple(
        str(r["path"])
        for r in records
        if isinstance(r, Mapping) and isinstance(r.get("path"), str)
    )


def recorded_trial_complete(
    trial_dir: TaskPath, recorded: Mapping[str, Any] | None = None
) -> bool:
    """A recorded trial Harbor's regrade can replay: its config and result, an
    `agent/` folder and artifacts manifest per unit, and each named state manifest."""
    units = recorded_units(trial_dir)
    recorded_steps = recorded_step_names(recorded) if recorded is not None else ()
    if recorded_steps and sorted(units) != sorted(recorded_steps):
        return False
    states = recorded_state_paths(recorded) if recorded is not None else ()
    for state in states:
        parts = PurePosixPath(state).parts
        if not parts or PurePosixPath(state).is_absolute() or ".." in parts:
            return False
        folder = trial_dir
        for part in parts:
            folder = folder / part
        if not (folder / "manifest.json").is_file():
            return False
    return (
        (trial_dir / "config.json").is_file()
        and (trial_dir / "result.json").is_file()
        and bool(units)
        and all(
            (unit / "agent").is_dir()
            and (unit / "artifacts" / "manifest.json").is_file()
            for unit in units.values()
        )
    )


def recorded_step_names(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """The ordered step names a recorded trial ran; empty for a single-step trial."""
    steps = payload.get("step_results")
    if not isinstance(steps, list):
        return ()
    return tuple(
        str(step.get("step_name")) for step in steps if isinstance(step, Mapping)
    )


def harbor_regrade_refusal(
    task_toml: str, recorded: Mapping[str, Any] | None = None
) -> str | None:
    """Why Harbor's regrade cannot grade *recorded* (a trial's result payload) with
    this task, or None: Harbor's same-steps rule. Missing container state is none."""
    try:
        config = TaskConfig.model_validate_toml(task_toml)
    except Exception as exc:  # Harbor raises TOML and validation errors alike
        return f"task.toml is not a valid Harbor task: {exc}"
    if recorded is None:
        return None
    names = [step.name for step in config.steps or []]
    recorded_steps = list(recorded_step_names(recorded))
    if recorded_steps != names:
        return (
            f"task steps {names or 'none'} differ from the recorded trial's "
            f"{recorded_steps or 'none'}; Harbor replays the same ordered steps"
        )
    return None


#: Ingest's stamp of the Harbor commit that wrote a trial's record (platform runs only).
HARBOR_COMMIT_KEY = "_ge_harbor_commit"


def recorded_regrade_refusal(
    payload: Mapping[str, Any], running_commit: str | None
) -> str | None:
    """Harbor's recorded refusal to regrade this record while the Harbor that recorded
    it runs, since only it refuses the record again; None under another or no stamp."""
    info = payload.get("exception_info")
    if not isinstance(info, Mapping) or info.get("exception_type") != REGRADE_ERROR:
        return None
    if running_commit is None or payload.get(HARBOR_COMMIT_KEY) != running_commit:
        return None
    return exception_detail(REGRADE_ERROR, info, "Harbor already refused this record: ")
