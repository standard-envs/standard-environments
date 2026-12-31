"""Bounded, read-only inventory of accepted historical Harbor CLI evidence.
Candidates come only from the catalog and exact structured verification paths.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from uuid import UUID

from ge_api.services.cli_evidence_policy import numeric_analysis_report
from ge_api.services.dataset_catalog import (
    CatalogPipelineEntry,
    load_catalog_snapshot,
    maintenance_blockers,
    parse_catalog_snapshot,
)
from ge_api.services.results import _read_trial_results, _TrialCandidate, _TrialEvidence
from ge_api.services.trial_policy import timeout_grade_evidence
from ge_cli_core.harbor.reward_errors import normalize_reward_error_kind
from ge_core.harbor.attempt_outcome import (
    AttemptFailure,
    classify_agent_phase,
    classify_agent_record,
    classify_collection_lost,
    classify_grader_attestation,
    classify_grader_refusal,
    classify_step_failures,
    classify_team_checkout_failure,
    classify_verifier_phase,
    graded_agent_error,
    graded_error_scoring_view,
)
from ge_core.harbor.reward_dimensions import collect_reward_dimensions

_MAX_JSON_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class CliAnalysisArtifact:
    source_harbor_job_id: UUID
    source_analysis_trial_id: UUID
    target_trial_name: str
    job_ref: str
    trial_ref: str
    job_digest: str
    trial_digest: str
    report_digest: str
    report: dict[str, Any]
    agent: str
    model: str
    job_payload: dict[str, Any]
    trial_candidate: _TrialCandidate
    source_job_dir: Path
    source_trial_dir: Path
    source_report_path: Path | None = None


@dataclass(frozen=True, slots=True)
class CliTrialArtifact:
    catalog_dataset_id: str
    verification_run_id: str
    source_harbor_job_id: UUID
    source_trial_id: UUID
    trial_name: str
    task_name: str
    source_task_id_hint: str | None
    executed_task_digest: str
    job_ref: str
    trial_ref: str
    job_digest: str
    trial_digest: str
    job_payload: dict[str, Any]
    trial_candidate: _TrialCandidate
    source_job_dir: Path
    source_trial_dir: Path
    analysis: CliAnalysisArtifact


@dataclass(frozen=True, slots=True)
class DatasetRunInventory:
    catalog_dataset_id: str
    verification_run_id: str
    trials: tuple[CliTrialArtifact, ...]
    publication_dataset_id: UUID | None = None
    existing_publication_evidence: bool = False


@dataclass(frozen=True, slots=True)
class DatasetPublicationTarget:
    catalog_dataset_id: str
    publication_dataset_id: UUID


@dataclass(frozen=True, slots=True)
class InventoryIssue:
    dataset_id: str
    code: str
    detail: str
    artifact_ref: str | None = None


class _AnalysisAmbiguousError(ValueError):
    pass


class _ArtifactRefError(ValueError):
    """A validation failure tied to one artifact reference."""

    def __init__(self, message: str, artifact_ref: str | None) -> None:
        """Keep the message plain and remember the reference it belongs to."""
        super().__init__(message)
        self.artifact_ref = artifact_ref


@dataclass(frozen=True, slots=True)
class CliRunInventory:
    datasets: tuple[DatasetRunInventory, ...]
    issues: tuple[InventoryIssue, ...]


def _digest(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _artifact_digest(result_path: Path, lock_path: Path) -> str:
    """Bind both exact trial documents into one stable provenance digest."""
    result = result_path.read_bytes()
    lock = lock_path.read_bytes()
    framed = (
        len(result).to_bytes(8, "big")
        + b"result.json"
        + result
        + len(lock).to_bytes(8, "big")
        + b"lock.json"
        + lock
    )
    return _digest(framed)


def _read_json_object(path: Path) -> tuple[dict[str, Any], bytes]:
    if not path.is_file() or path.stat().st_size > _MAX_JSON_BYTES:
        raise ValueError("JSON artifact is missing or exceeds the size limit")
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("JSON artifact is unreadable") from exc
    if not isinstance(value, dict):
        raise ValueError("JSON artifact is not an object")
    return cast(dict[str, Any], value), raw


def resolve_logical_path(
    root: Path,
    value: str,
    expected_kind: Literal["file", "directory"],
    *,
    twin_root: Path | None = None,
) -> Path:
    """Resolve one relative logical path without permitting root escape, except to
    the same relative path under *twin_root*."""
    logical = PurePosixPath(value)
    if (
        not value
        or logical.is_absolute()
        or any(part in {"", ".", ".."} for part in logical.parts)
    ):
        raise ValueError("artifact reference must be an exact relative path")
    try:
        resolved_root = root.resolve(strict=True)
        resolved = (resolved_root / Path(*logical.parts)).resolve(strict=True)
        # Only the twin root is resolved: a twin path that is itself a link differs.
        twin = twin_root.resolve() / Path(*logical.parts) if twin_root else None
    except (OSError, RuntimeError) as exc:
        raise ValueError("artifact reference cannot be resolved") from exc
    if not resolved.is_relative_to(resolved_root) and resolved != twin:
        raise ValueError("artifact reference escapes its configured root")
    if expected_kind == "file" and not resolved.is_file():
        raise ValueError("artifact reference does not identify a file")
    if expected_kind == "directory" and not resolved.is_dir():
        raise ValueError("artifact reference does not identify a directory")
    return resolved


def _job_directory(
    jobs_root: Path, value: object, *, jobs_twin_root: Path | None = None
) -> tuple[Path, str]:
    """Resolve a jobs/ reference to its directory and its normalized reference."""
    if not isinstance(value, str):
        raise ValueError("job reference is not a string")
    logical = PurePosixPath(value.rstrip("/"))
    if logical.name == "result.json":
        logical = logical.parent
    if not logical.parts or logical.parts[0] != "jobs":
        raise ValueError("job reference must begin with jobs/")
    job_ref = logical.as_posix()
    path = resolve_logical_path(
        jobs_root,
        PurePosixPath(*logical.parts[1:]).as_posix(),
        "directory",
        twin_root=jobs_twin_root,
    )
    return path, job_ref


def _verification_path(catalog_root: Path, entry: CatalogPipelineEntry) -> Path:
    dataset_root = entry.definition.dataset_root.as_posix()
    return resolve_logical_path(
        catalog_root, f"{dataset_root}/verification.json", "file"
    )


def _source_task_hints(run: Mapping[str, Any]) -> dict[str, str]:
    raw_trials = run.get("trials")
    if not isinstance(raw_trials, list):
        return {}
    hints: dict[str, str] = {}
    duplicates: set[str] = set()
    for value in raw_trials:
        if not isinstance(value, Mapping):
            continue
        trial_name = value.get("trial_name")
        task_id = value.get("task_id")
        if not isinstance(trial_name, str) or not isinstance(task_id, str):
            continue
        if trial_name in hints:
            duplicates.add(trial_name)
        hints[trial_name] = task_id
    for trial_name in duplicates:
        hints.pop(trial_name, None)
    return hints


@dataclass(frozen=True, slots=True)
class _TrialSelection:
    selected: frozenset[str]
    excluded: frozenset[str]


def _trial_selection(run: Mapping[str, Any]) -> _TrialSelection | None:
    if "selected_trials" not in run:
        if "excluded_trials" in run:
            raise ValueError("excluded_trials requires selected_trials")
        return None
    raw_selected = run["selected_trials"]
    if (
        not isinstance(raw_selected, list)
        or not raw_selected
        or any(not isinstance(value, str) or not value for value in raw_selected)
        or len(raw_selected) != len(set(raw_selected))
    ):
        raise ValueError("selected_trials must be a non-empty list of unique names")
    selected = frozenset(cast(list[str], raw_selected))

    if "excluded_trials" in run:
        raw_excluded = run["excluded_trials"]
        if (
            not isinstance(raw_excluded, list)
            or any(not isinstance(value, str) or not value for value in raw_excluded)
            or len(raw_excluded) != len(set(raw_excluded))
        ):
            raise ValueError("excluded_trials must be a list of unique names")
        excluded = frozenset(cast(list[str], raw_excluded))
        if selected.intersection(excluded):
            raise ValueError("selected_trials and excluded_trials must be disjoint")
    else:
        excluded = frozenset()
    return _TrialSelection(selected, excluded)


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _candidate_map(
    batch: Any,
    *,
    root: Path,
    included_directories: frozenset[str] | None = None,
    included_task_names: frozenset[str] | None = None,
) -> tuple[dict[str, _TrialCandidate], int]:
    candidates: dict[str, _TrialCandidate] = {}
    unbound = 0
    for candidate in batch.candidates:
        if not isinstance(candidate.result, dict):
            continue
        source_name = (
            candidate.result_path.parent.name
            if candidate.result_path is not None
            else None
        )
        if included_directories is not None and source_name not in included_directories:
            continue
        task_name = candidate.result.get("task_name")
        if included_task_names is not None and task_name not in included_task_names:
            continue
        raw_trial_name = candidate.result.get("trial_name")
        if not isinstance(raw_trial_name, str) or not raw_trial_name:
            continue
        try:
            trial_name = _bound_trial_name(candidate, root=root)
        except ValueError:
            if included_directories is not None:
                raise
            unbound += 1
            continue
        if trial_name in candidates:
            raise ValueError("source job contains duplicate trial names")
        candidates[trial_name] = candidate
    return candidates, unbound


def _bound_trial_name(candidate: _TrialCandidate, *, root: Path) -> str:
    if not isinstance(candidate.result, Mapping):
        raise ValueError("trial result has no trial name")
    trial_name = candidate.result.get("trial_name")
    if not isinstance(trial_name, str) or not trial_name:
        raise ValueError("trial result has no trial name")
    try:
        expected = root / trial_name / "result.json"
        if candidate.result_path != expected or not expected.resolve(
            strict=True
        ).is_relative_to(root.resolve(strict=True)):
            raise ValueError
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("trial result is not bound to its source directory") from exc
    return trial_name


def _assert_unique_trial_identities(
    directory: Path,
    trial_names: frozenset[str],
    selected_trial_names: frozenset[str],
) -> None:
    """Reject UUID reuse without loading excluded trials' auxiliary evidence."""
    trial_ids: set[UUID] = set()
    for trial_name in sorted(trial_names):
        result_path = directory / trial_name / "result.json"
        if result_path.is_symlink():
            if trial_name in selected_trial_names:
                raise ValueError("selected trial result is symlinked")
            continue
        try:
            payload, _raw = _read_json_object(result_path)
        except (OSError, ValueError, RecursionError):
            continue
        trial_id = _uuid(payload.get("id"))
        if trial_id is None:
            continue
        if trial_id in trial_ids:
            raise ValueError("source job contains duplicate trial identities")
        trial_ids.add(trial_id)


def _assert_symlink_free_selected_source_trial(directory: Path) -> None:
    """Keep selected source evidence compatible with regular-tree preservation."""
    if stat.S_ISLNK(directory.lstat().st_mode):
        raise ValueError("selected source trial directory is symlinked")
    for root, directory_names, file_names in os.walk(directory, followlinks=False):
        root_path = Path(root)
        for name in (*directory_names, *file_names):
            child = root_path / name
            if stat.S_ISLNK(child.lstat().st_mode) and not (
                root_path == directory and name == "result.json"
            ):
                raise ValueError(
                    "selected source trial contains a symlinked evidence path"
                )


def _report_core(report: Mapping[str, Any]) -> str:
    """Canonical comparison key for the fields copied into retained sidecars."""
    return json.dumps(
        {"checks": report.get("checks"), "summary": report.get("summary")},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


@dataclass(frozen=True, slots=True)
class _AnalysisIndex:
    directory: Path
    job_ref: str
    job_id: UUID
    job_payload: dict[str, Any]
    job_digest: str
    reports: Mapping[str, tuple[tuple[dict[str, Any], bytes], ...]]
    candidates: Mapping[tuple[str, str], tuple[tuple[str, _TrialCandidate], ...]]
    legacy_targets: frozenset[str]


def _analysis_report_core(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    summary = value.get("summary")
    checks = value.get("checks")
    if not isinstance(summary, str) or not isinstance(checks, Mapping) or not checks:
        return None
    for check in checks.values():
        outcome = check.get("outcome") if isinstance(check, Mapping) else None
        if (
            not isinstance(check, Mapping)
            or not isinstance(outcome, str)
            or outcome not in {"pass", "fail", "not_applicable"}
            or not isinstance(check.get("explanation"), str)
        ):
            return None
    return _report_core(value)


def _assert_symlink_free_analysis_job(
    directory: Path, *, included_directories: frozenset[str] | None = None
) -> None:
    """Keep generic result loading inside the retained analyzer job tree."""
    for root, directory_names, file_names in os.walk(directory, followlinks=False):
        root_path = Path(root)
        if root_path == directory and included_directories is not None:
            directory_names[:] = [
                name for name in directory_names if name in included_directories
            ]
        for name in (*directory_names, *file_names):
            child = root_path / name
            if stat.S_ISLNK(child.lstat().st_mode):
                raise ValueError("analysis job contains a symlinked evidence path")


def _selected_analysis_directories(
    directory: Path,
    selection: _TrialSelection | None,
    trial_ids: set[UUID],
) -> frozenset[str] | None:
    if selection is None:
        return None
    known_trial_names = selection.selected | selection.excluded
    included: set[str] = set()
    for child in directory.iterdir():
        if child.is_symlink():
            raise ValueError("analysis trial directory is symlinked")
        if not child.is_dir() or not (child / "lock.json").exists():
            continue
        result_path = child / "result.json"
        if result_path.is_symlink():
            raise ValueError("analysis trial result is symlinked")
        try:
            payload, _raw = _read_json_object(result_path)
        except (OSError, ValueError) as exc:
            raise ValueError("analysis trial result is unreadable") from exc
        task_name = payload.get("task_name")
        if not isinstance(task_name, str) or not task_name.startswith("analyze-"):
            raise ValueError("analysis trial has no target identity")
        target = task_name.removeprefix("analyze-")
        if target not in known_trial_names:
            raise ValueError("analysis trial targets an unknown source trial")
        trial_id = _uuid(payload.get("id"))
        if target in selection.excluded:
            if trial_id is not None:
                if trial_id in trial_ids:
                    raise ValueError("analysis job contains duplicate trial identities")
                trial_ids.add(trial_id)
            continue
        if trial_id is None:
            raise ValueError("analysis trial has no UUID identity")
        if trial_id in trial_ids:
            raise ValueError("analysis job contains duplicate trial identities")
        trial_ids.add(trial_id)
        trial_name = payload.get("trial_name")
        if not isinstance(trial_name, str) or not trial_name:
            raise ValueError("selected analysis trial has no trial name")
        try:
            expected = directory / trial_name / "result.json"
            if result_path != expected or not expected.resolve(
                strict=True
            ).is_relative_to(directory.resolve(strict=True)):
                raise ValueError
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(
                "selected analysis trial is not bound to its directory"
            ) from exc
        included.add(child.name)
    return frozenset(included)


# Quoting that suppresses expansion: 'EOF', "EOF" or \EOF.
_HEREDOC_OPEN = (
    r"""<<[ \t]*(?:(?P<sq>')|(?P<dq>")|\\)(?P<delimiter>\w+)(?(sq)'|(?(dq)"))"""
)
_WRITE_TARGET = r">[ \t]*/app/analysis\.json"
_ANALYSIS_HEREDOCS = tuple(
    re.compile(
        rf"\A[ \t\n]*cat[ \t]*{head}[ \t]*\n(?P<body>.*)\n(?P=delimiter)\n*\Z",
        re.DOTALL,
    )
    for head in (
        f"{_HEREDOC_OPEN}[ \\t]*{_WRITE_TARGET}",
        f"{_WRITE_TARGET}[ \\t]*{_HEREDOC_OPEN}",
    )
)


def _heredoc_analysis_content(command: object) -> str | None:
    """The exact body a lone quoted-heredoc `cat` writes to the analysis path."""
    if not isinstance(command, str):
        return None
    for pattern in _ANALYSIS_HEREDOCS:
        match = pattern.match(command)
        # The shell ends the heredoc at the first delimiter line, so a greedy body that
        # spans one proves nothing, whatever it parses as.
        if match and match["delimiter"] not in match["body"].split("\n"):
            return match["body"]
    return None


_VIEWED_HEADER = re.compile(
    r"Total Lines: (?P<total>\d{1,9})\nTotal Bytes: (?P<size>\d{1,12})\n"
    r"Showing lines 1 to (?P=total)\n(?:[^\n]*\n)??(?=1: )"
)


def _viewed_analysis_content(
    call: Mapping[str, Any], step: Mapping[str, Any]
) -> str | None:
    """The whole file a `view_file` call of the analysis path returned, if shown."""
    observation = step.get("observation")
    results = observation.get("results") if isinstance(observation, Mapping) else None
    call_id = call.get("tool_call_id")
    if not isinstance(results, list) or not isinstance(call_id, str):
        return None
    for result in results:
        if not isinstance(result, Mapping) or result.get("source_call_id") != call_id:
            continue
        text = result.get("content")
        header = _VIEWED_HEADER.search(text) if isinstance(text, str) else None
        if header is None or not isinstance(text, str):
            return None
        lines = text[header.end() :].split("\n")
        total = int(header["total"])
        if total < 1 or len(lines) < total:
            return None
        body = []
        for number, line in enumerate(lines[:total], start=1):
            prefix = f"{number}: "
            if not line.startswith(prefix):
                return None
            body.append(line[len(prefix) :])
        if any(re.match(r"\d+: ", extra) for extra in lines[total:]):
            return None  # numbered output past line N: not the file it claims to be
        content = "\n".join(body)
        try:
            # A line cut short is not the whole file, so the size must match.
            whole = len(content.encode()) == int(header["size"])
        except (UnicodeEncodeError, ValueError):
            return None
        return content if whole else None
    return None


def _call_exited_zero(call: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    """Whether the step's observation for this call reports the command exited 0."""
    observation = step.get("observation")
    results = observation.get("results") if isinstance(observation, Mapping) else None
    call_id = call.get("tool_call_id")
    if not isinstance(results, list) or not isinstance(call_id, str):
        return False
    return any(
        isinstance(result, Mapping)
        and result.get("source_call_id") == call_id
        and isinstance(result.get("content"), str)
        and "The command exited with code 0." in result["content"]
        for result in results
    )


_ANALYSIS_PATH = r"[\"']?(?:/app/)?analysis\.json[\"']?"
_UNSEEN_WRITE = re.compile(
    rf"\d?>>?\|?\s*{_ANALYSIS_PATH}"
    rf"|\b(?:tee|truncate|rm|shred|unlink|install|ln|mv)\b[^\n;&|]*{_ANALYSIS_PATH}"
    rf"|\bsed\s+-\S*i\b[^\n]*{_ANALYSIS_PATH}"
    rf"|\bcp\b(?![^\n;&|]*(?:\s-t|--target-directory))[^\n;&|]*\s{_ANALYSIS_PATH}(?:\s+\d?>[^\n;&|]*)?\s*(?:#[^\n]*)?(?:$|[;&|\n])"
    r"|\bcp\b[^\n;&|]*\s/app/?\s*(?:#[^\n]*)?(?:$|[;&|\n])"
    rf"|\bof={_ANALYSIS_PATH}"
    r"|open\(\s*[\"'][^\"']*analysis\.json[\"']\s*,\s*[\"'][wax]"
    r"|\.open\(\s*[\"'](?:[wax]|r\+)"
    r"|analysis\.json[\"']?\)?\.(?:write_text|write_bytes|unlink|touch)"
    r"|\bos\.(?:remove|unlink|rename|replace|truncate)\(",
    re.MULTILINE,
)


_READ_ONLY_COMMAND = re.compile(
    r"\A\s*(?:cat|cp|head|tail|wc|ls|stat|jq|grep|less|test|python3?\s+(?:-c|-\s*<<))"
)
_OTHER_MUTATORS = re.compile(
    r"\b(?:sed|perl|awk|mv|rm|tee|sponge|truncate|install|ln|dd|shred)\b"
    r"|\.write\(|\.write_(?:text|bytes)\(|json\.dump\(|\bshutil\b"
    r"|open\((?:[^)]*,)?\s*[\"'](?:[wax]|r\+)|mode\s*=\s*[\"'][wax+]"
)
_EDIT_TOOLS = {
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "replace_file_content": "TargetFile",
    "multi_replace_file_content": "TargetFile",
}


def _may_rewrite_analysis(name: object, arguments: Mapping[str, Any]) -> bool:
    """Whether a call may have changed the file; conservative, whatever its exit."""
    if name in _EDIT_TOOLS:
        return arguments.get(_EDIT_TOOLS[str(name)]) == "/app/analysis.json"
    command = arguments.get("CommandLine" if name == "run_command" else "command")
    if name not in {"run_command", "Bash"} or not isinstance(command, str):
        return False
    if "analysis.json" not in command:
        return False
    if _UNSEEN_WRITE.search(command) is not None:
        return True
    return (
        _READ_ONLY_COMMAND.match(command) is None
        or _OTHER_MUTATORS.search(command) is not None
    )


def _embedded_analysis_cores(path: Path) -> frozenset[str]:
    """Find exact reports the analyzer wrote to its declared output path."""
    try:
        trajectory, _ = _read_json_object(path)
    except (OSError, ValueError):
        return frozenset()
    steps = trajectory.get("steps")
    if not isinstance(steps, list):
        return frozenset()
    cores: set[str] = set()
    for step in steps:
        if not isinstance(step, Mapping) or step.get("source") != "agent":
            continue
        tool_calls = step.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for call in tool_calls:
            if not isinstance(call, Mapping):
                continue
            arguments = call.get("arguments")
            if not isinstance(arguments, Mapping):
                continue
            if _may_rewrite_analysis(call.get("function_name"), arguments):
                cores = set()
            if call.get("function_name") == "write_to_file":
                target = arguments.get("TargetFile")
                content = arguments.get("CodeContent")
            elif call.get("function_name") == "Write":
                target = arguments.get("file_path")
                content = arguments.get("content")
            elif call.get("function_name") == "run_command":
                # A write that did not run to a zero exit proves nothing.
                content = (
                    _heredoc_analysis_content(arguments.get("CommandLine"))
                    if _call_exited_zero(call, step)
                    else None
                )
                target = "/app/analysis.json"
            elif call.get("function_name") == "view_file":
                content = _viewed_analysis_content(call, step)
                target = arguments.get("AbsolutePath")
            else:
                continue
            if target != "/app/analysis.json":
                continue
            if not isinstance(content, str):
                continue
            # Each proven write or read-back replaces the file; so does a command that
            # may write it unseen, which keeps no earlier proof.
            cores = set()
            try:
                decoded = json.loads(content)
            except (json.JSONDecodeError, RecursionError):
                continue
            core = _analysis_report_core(decoded)
            if core is not None:
                cores = {core}
    return frozenset(cores)


def _analysis_index(
    jobs_root: Path,
    value: object,
    *,
    selection: _TrialSelection | None,
    trial_ids: set[UUID],
    jobs_twin_root: Path | None = None,
) -> _AnalysisIndex:
    """Read one analyzer job's identity, reports and trial candidates."""
    directory, job_ref = _job_directory(jobs_root, value, jobs_twin_root=jobs_twin_root)
    included_directories = _selected_analysis_directories(
        directory, selection, trial_ids
    )
    selected_trial_names = selection.selected if selection is not None else None
    known_trial_names = (
        selection.selected | selection.excluded if selection is not None else None
    )
    _assert_symlink_free_analysis_job(
        directory, included_directories=included_directories
    )
    job_payload, job_raw = _read_json_object(directory / "result.json")
    job_id = _uuid(job_payload.get("id"))
    if job_id is None:
        raise ValueError("analysis job has no UUID identity")
    aggregate, aggregate_raw = _read_json_object(directory / "analysis.json")
    raw_results = aggregate.get("results")
    if not isinstance(raw_results, list):
        raise ValueError("analysis aggregate has no results list")
    reports: dict[str, list[tuple[dict[str, Any], bytes]]] = {}
    for value in raw_results:
        if not isinstance(value, dict):
            continue
        target = value.get("trial_name")
        if not isinstance(target, str) or not target:
            continue
        if known_trial_names is not None and target not in known_trial_names:
            raise ValueError("analysis aggregate targets an unknown source trial")
        if selected_trial_names is not None and target not in selected_trial_names:
            continue
        reports.setdefault(target, []).append(
            (cast(dict[str, Any], value), aggregate_raw)
        )

    batch = _read_trial_results(directory, included_directories=included_directories)
    if selection is not None and batch.unreadable:
        raise ValueError("analysis trial result is unreadable")
    candidate_by_target_core: dict[
        tuple[str, str], list[tuple[str, _TrialCandidate]]
    ] = {}
    legacy_targets: set[str] = set()
    report_cores = {
        (target, _report_core(report))
        for target, attempts in reports.items()
        for report, _raw in attempts
    }
    seen_trial_names: set[str] = set()
    for candidate in batch.candidates:
        if not isinstance(candidate.result, Mapping):
            continue
        source_name = (
            candidate.result_path.parent.name
            if candidate.result_path is not None
            else None
        )
        if source_name is None:
            continue
        task_name = candidate.result.get("task_name")
        if not isinstance(task_name, str) or not task_name.startswith("analyze-"):
            continue
        target = task_name.removeprefix("analyze-")
        if not target:
            continue
        if selected_trial_names is not None and target not in selected_trial_names:
            continue
        trial_name = (
            _bound_trial_name(candidate, root=directory)
            if selection is not None
            else None
        )
        if trial_name is not None:
            if trial_name in seen_trial_names:
                raise ValueError("source job contains duplicate trial names")
            seen_trial_names.add(trial_name)
        artifact_paths = (
            directory / source_name / "artifacts/analysis.json",
            directory / source_name / "analysis.json",
        )
        artifact_path = next((path for path in artifact_paths if path.exists()), None)
        if artifact_path is None:
            legacy_targets.add(target)
            cores = _embedded_analysis_cores(
                directory / source_name / "agent/trajectory.json"
            )
        else:
            artifact, _ = _read_json_object(artifact_path)
            cores = frozenset({_report_core(artifact)})
        retained_cores = frozenset(
            core for core in cores if (target, core) in report_cores
        )
        if not retained_cores:
            continue
        if trial_name is None:
            trial_name = _bound_trial_name(candidate, root=directory)
            if trial_name in seen_trial_names:
                raise ValueError("source job contains duplicate trial names")
            seen_trial_names.add(trial_name)
        for core in retained_cores:
            candidate_by_target_core.setdefault((target, core), []).append(
                (trial_name, candidate)
            )
    return _AnalysisIndex(
        directory=directory,
        job_ref=job_ref,
        job_id=job_id,
        job_payload=job_payload,
        job_digest=_digest(job_raw),
        reports={target: tuple(attempts) for target, attempts in reports.items()},
        candidates={
            key: tuple(candidates)
            for key, candidates in candidate_by_target_core.items()
        },
        legacy_targets=frozenset(legacy_targets),
    )


def _analysis_indexes(
    jobs_root: Path,
    run: Mapping[str, Any],
    *,
    selection: _TrialSelection | None,
    jobs_twin_root: Path | None = None,
) -> tuple[_AnalysisIndex, ...]:
    """Read each analyzer job the accepted run names."""
    singular = run.get("analyze_job")
    plural = run.get("analyze_jobs")
    singular_ref = singular if isinstance(singular, str) else None
    if singular is not None and plural is not None:
        raise _ArtifactRefError(
            "accepted run has both analyze_job and analyze_jobs",
            singular_ref,
        )
    if singular is not None:
        values: list[object] = [singular]
    elif isinstance(plural, list) and plural:
        values = list(plural)
    else:
        raise _ArtifactRefError(
            "accepted run has no exact analyzer job reference", None
        )
    if any(not isinstance(value, str) for value in values):
        raise _ArtifactRefError(
            "analyzer job references must be strings",
            singular_ref,
        )
    string_values = cast(list[str], values)
    if len(string_values) != len(set(string_values)):
        seen: set[str] = set()
        for value in string_values:
            if value in seen:
                raise _ArtifactRefError(
                    "analyzer job references must be unique",
                    value,
                )
            seen.add(value)
    trial_ids: set[UUID] = set()
    indexes: list[_AnalysisIndex] = []
    for value in string_values:
        try:
            indexes.append(
                _analysis_index(
                    jobs_root,
                    value,
                    selection=selection,
                    trial_ids=trial_ids,
                    jobs_twin_root=jobs_twin_root,
                )
            )
        except (OSError, ValueError) as exc:
            raise _ArtifactRefError(str(exc), value) from exc
    return tuple(indexes)


def _agent_and_model(payload: Mapping[str, Any]) -> tuple[str, str]:
    agent_info = payload.get("agent_info")
    if not isinstance(agent_info, Mapping):
        return "unknown", "unknown"
    agent = agent_info.get("name")
    model_info = agent_info.get("model_info")
    if not isinstance(model_info, Mapping):
        return str(agent or "unknown"), "unknown"
    name = model_info.get("name")
    provider = model_info.get("provider")
    model = f"{provider}/{name}" if provider and name else str(name or "unknown")
    return str(agent or "unknown"), model


def _analysis_finished_at(candidate: _TrialCandidate) -> tuple[datetime, bool] | None:
    if not isinstance(candidate.result, Mapping):
        return None
    value = candidate.result.get("finished_at")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    was_aware = parsed.tzinfo is not None
    normalized = parsed if was_aware else parsed.replace(tzinfo=UTC)
    return normalized, was_aware


def _newest_non_errored_candidate(
    candidates: tuple[tuple[str, str, _TrialCandidate], ...],
    *,
    existing_publication_evidence: bool = False,
) -> tuple[str, str, _TrialCandidate]:
    """Select the newest usable analyzer, retaining failed-attempt timeout guards."""
    viable: list[tuple[datetime | None, bool | None, str, str, _TrialCandidate]] = []
    for core, trial_name, candidate in candidates:
        if not isinstance(candidate.result, Mapping):
            raise ValueError("analysis trial result is invalid")
        scored_error = _scored_error(candidate.result, candidate.evidence)
        if candidate.result.get("exception_info") and not scored_error:
            continue
        if classify_step_failures(
            candidate.result,
            agent_record=candidate.evidence.agent_record,
            reward_errors=candidate.evidence.reward_errors,
            allow_budget_zero=candidate.evidence.allow_budget_zero,
        ):
            continue
        if scored_error:
            if not timeout_grade_evidence(
                candidate.evidence.authority
            ) or _completed_grade_attempt_failure(candidate, graded_error=True):
                continue
            if existing_publication_evidence:
                try:
                    _validate_completed_grade(candidate)
                except ValueError:
                    continue
        completion = _analysis_finished_at(candidate)
        finished_at, was_aware = completion if completion is not None else (None, None)
        viable.append((finished_at, was_aware, core, trial_name, candidate))
    if not viable:
        raise ValueError("analysis aggregate has no non-errored attempt")
    if len(viable) == 1:
        _, _, core, trial_name, candidate = viable[0]
        return core, trial_name, candidate
    if (
        any(finished_at is None for finished_at, *_ in viable)
        or len({was_aware for _, was_aware, *_ in viable}) != 1
    ):
        raise _AnalysisAmbiguousError(
            "analysis attempts lack an unambiguous completion order"
        )
    latest = max(cast(datetime, finished_at) for finished_at, *_ in viable)
    newest = [attempt for attempt in viable if attempt[0] == latest]
    if len(newest) != 1:
        raise _AnalysisAmbiguousError(
            "analysis attempts lack an unambiguous completion order"
        )
    _, _, core, trial_name, candidate = newest[0]
    return core, trial_name, candidate


def _newest_non_errored_attempt(
    index: _AnalysisIndex,
    attempts: tuple[tuple[dict[str, Any], bytes], ...],
    *,
    source_trial_name: str,
    existing_publication_evidence: bool = False,
) -> tuple[dict[str, Any], bytes, str, str, _TrialCandidate]:
    """Pair the newest eligible analyzer with its exact aggregate report."""
    reports_by_core: dict[str, tuple[dict[str, Any], bytes]] = {}
    candidates: list[tuple[str, str, _TrialCandidate]] = []
    for report, raw in attempts:
        core = _report_core(report)
        reports_by_core.setdefault(core, (report, raw))
    for core in reports_by_core:
        matches = index.candidates.get((source_trial_name, core))
        if matches is None:
            raise ValueError("analysis result does not identify one analyzer trial")
        candidates.extend(
            (core, trial_name, candidate) for trial_name, candidate in matches
        )
    core, trial_name, candidate = _newest_non_errored_candidate(
        tuple(candidates), existing_publication_evidence=existing_publication_evidence
    )
    report, raw = reports_by_core[core]
    return report, raw, core, trial_name, candidate


def _analysis_for_trial(
    indexes: tuple[_AnalysisIndex, ...],
    *,
    source_directory: Path,
    source_trial_name: str,
    existing_publication_evidence: bool = False,
) -> CliAnalysisArtifact:
    """Resolve the selected analyzer under the inventory's evidence requirements."""
    matching_indexes = [
        index for index in indexes if source_trial_name in index.reports
    ]
    if len(matching_indexes) != 1:
        raise ValueError("source trial must appear in exactly one analyzer job")
    index = matching_indexes[0]
    attempts = index.reports.get(source_trial_name)
    if attempts is None:
        raise ValueError("analysis aggregate does not name the source trial")
    sidecar_path = source_directory / source_trial_name / "analysis.json"
    if sidecar_path.is_file():
        report, report_raw = _read_json_object(sidecar_path)
        if report.get("trial_name") != source_trial_name:
            raise LookupError("analysis target differs from its source trial")
        report_core = _report_core(report)
        if not any(
            report_core == _report_core(attempt_report)
            for attempt_report, _ in attempts
        ):
            raise ValueError("retained analysis disagrees with the analyzer job")
        matches = index.candidates.get((source_trial_name, report_core))
        if matches is None:
            if source_trial_name in index.legacy_targets:
                raise ValueError(
                    "legacy analyzer trajectory does not prove the aggregate result"
                )
            raise ValueError("analysis result does not identify one analyzer trial")
        _, analysis_trial_name, candidate = _newest_non_errored_candidate(
            tuple(
                (report_core, trial_name, candidate)
                for trial_name, candidate in matches
            ),
            existing_publication_evidence=existing_publication_evidence,
        )
    else:
        report, report_raw, _, analysis_trial_name, candidate = (
            _newest_non_errored_attempt(
                index,
                attempts,
                source_trial_name=source_trial_name,
                existing_publication_evidence=existing_publication_evidence,
            )
        )
    if not isinstance(candidate.result, dict):
        raise ValueError("analysis trial result is invalid")
    analysis_trial_id = _uuid(candidate.result.get("id"))
    if analysis_trial_id is None:
        raise ValueError("analysis trial has no UUID identity")
    result_path = index.directory / analysis_trial_name / "result.json"
    lock_path = index.directory / analysis_trial_name / "lock.json"
    agent, model = _agent_and_model(candidate.result)
    return CliAnalysisArtifact(
        source_harbor_job_id=index.job_id,
        source_analysis_trial_id=analysis_trial_id,
        target_trial_name=source_trial_name,
        job_ref=index.job_ref,
        trial_ref=f"{index.job_ref}/{analysis_trial_name}",
        job_digest=index.job_digest,
        trial_digest=_artifact_digest(result_path, lock_path),
        report_digest=_digest(report_raw),
        source_report_path=(
            sidecar_path
            if sidecar_path.is_file()
            else index.directory / "analysis.json"
        ),
        report=report,
        agent=agent,
        model=model,
        job_payload=index.job_payload,
        trial_candidate=candidate,
        source_job_dir=index.directory,
        source_trial_dir=index.directory / analysis_trial_name,
    )


def _select_run(
    verification: Mapping[str, Any], selected_run_id: str | None
) -> Mapping[str, Any]:
    raw_runs = verification.get("runs")
    if not isinstance(raw_runs, list):
        raise LookupError("run_evidence_invalid")
    candidates = [
        value
        for value in raw_runs
        if isinstance(value, Mapping)
        and value.get("kind") == "real_agent"
        and isinstance(value.get("run_id"), str)
        and bool(value.get("run_id"))
        and isinstance(value.get("job"), str)
    ]
    if selected_run_id is not None:
        candidates = [
            value for value in candidates if value["run_id"] == selected_run_id
        ]
    if len(candidates) != 1:
        raise LookupError(
            "run_selection_ambiguous" if len(candidates) > 1 else "run_evidence_invalid"
        )
    return candidates[0]


def _inventory_dataset(
    catalog_root: Path,
    jobs_root: Path,
    entry: CatalogPipelineEntry,
    *,
    selected_run_id: str | None,
    publication_dataset_id: UUID | None,
    existing_publication_evidence: bool = False,
    jobs_twin_root: Path | None = None,
) -> tuple[DatasetRunInventory | None, list[InventoryIssue]]:
    """Pair source trials and analyzers using the requested publication policy."""
    dataset_id = entry.definition.catalog_dataset_id
    issues: list[InventoryIssue] = []
    try:
        verification, _ = _read_json_object(_verification_path(catalog_root, entry))
        run = _select_run(verification, selected_run_id)
    except LookupError as exc:
        code = str(exc)
        return None, [InventoryIssue(dataset_id, code, code)]
    except (OSError, ValueError) as exc:
        return None, [InventoryIssue(dataset_id, "run_evidence_invalid", str(exc))]

    run_id = cast(str, run["run_id"])
    try:
        source_directory, job_ref = _job_directory(
            jobs_root, run.get("job"), jobs_twin_root=jobs_twin_root
        )
        job_payload, job_raw = _read_json_object(source_directory / "result.json")
        source_job_id = _uuid(job_payload.get("id"))
        if source_job_id is None:
            raise ValueError("source job has no UUID identity")
        selection = _trial_selection(run)
        source_trial_paths = {
            path.name: path
            for path in source_directory.iterdir()
            if path.is_dir() and (path / "lock.json").is_file()
        }
        source_trial_names = frozenset(source_trial_paths)
        if selection is not None:
            if selection.selected.difference(source_trial_names):
                raise ValueError("selected trial is absent from the source job")
            if selection.excluded.difference(source_trial_names):
                raise ValueError("excluded trial is absent from the source job")
            if selection.selected.union(selection.excluded) != source_trial_names:
                raise ValueError(
                    "selected_trials and excluded_trials must cover the source job"
                )
            for name in sorted(selection.selected):
                _assert_symlink_free_selected_source_trial(source_trial_paths[name])
            _assert_unique_trial_identities(
                source_directory, source_trial_names, selection.selected
            )
        batch = _read_trial_results(
            source_directory,
            included_directories=(
                selection.selected if selection is not None else None
            ),
        )
        candidates, unbound_source_results = _candidate_map(
            batch,
            root=source_directory,
            included_directories=(
                selection.selected if selection is not None else None
            ),
        )
        if selection is not None:
            missing = selection.selected.difference(candidates)
            if missing:
                raise ValueError("selected trial is absent or unreadable")
            candidates = {
                trial_name: candidate
                for trial_name, candidate in candidates.items()
                if trial_name in selection.selected
            }
        analysis_indexes = _analysis_indexes(
            jobs_root,
            run,
            selection=selection,
            jobs_twin_root=jobs_twin_root,
        )
    except (OSError, ValueError) as exc:
        artifact_ref = job_ref if "job_ref" in locals() else None
        if isinstance(exc, _ArtifactRefError) and exc.artifact_ref is not None:
            artifact_ref = exc.artifact_ref
        return None, [
            InventoryIssue(
                dataset_id,
                "run_evidence_invalid",
                str(exc),
                artifact_ref,
            )
        ]

    if batch.unreadable and selection is None:
        issues.append(
            InventoryIssue(
                dataset_id,
                "source_trial_unreadable",
                f"{batch.unreadable} source trial result(s) were unreadable",
                job_ref,
            )
        )
    if unbound_source_results:
        issues.append(
            InventoryIssue(
                dataset_id,
                "source_trial_incomplete",
                f"{unbound_source_results} source trial result(s) were not bound "
                "to their directories",
                job_ref,
            )
        )
    hints = _source_task_hints(run)
    trials: list[CliTrialArtifact] = []
    for trial_name, candidate in sorted(candidates.items()):
        if not isinstance(candidate.result, dict):
            continue
        payload = candidate.result
        source_trial_id = _uuid(payload.get("id"))
        task_name = payload.get("task_name")
        executed_digest = payload.get("_lock_task_digest")
        trial_ref = f"{job_ref}/{trial_name}"
        if (
            source_trial_id is None
            or not isinstance(task_name, str)
            or not task_name
            or not isinstance(executed_digest, str)
        ):
            issues.append(
                InventoryIssue(
                    dataset_id,
                    "source_trial_incomplete",
                    "source trial lacks an id, task name, or lock digest",
                    trial_ref,
                )
            )
            continue
        try:
            analysis = _analysis_for_trial(
                analysis_indexes,
                source_directory=source_directory,
                source_trial_name=trial_name,
                existing_publication_evidence=existing_publication_evidence,
            )
        except _AnalysisAmbiguousError as exc:
            issues.append(
                InventoryIssue(dataset_id, "analysis_ambiguous", str(exc), trial_ref)
            )
            continue
        except LookupError as exc:
            issues.append(
                InventoryIssue(
                    dataset_id, "analysis_target_mismatch", str(exc), trial_ref
                )
            )
            continue
        except (OSError, ValueError) as exc:
            issues.append(
                InventoryIssue(dataset_id, "analysis_invalid", str(exc), trial_ref)
            )
            continue
        result_path = source_directory / trial_name / "result.json"
        lock_path = source_directory / trial_name / "lock.json"
        try:
            trial_digest = _artifact_digest(result_path, lock_path)
        except OSError as exc:
            issues.append(
                InventoryIssue(
                    dataset_id, "source_trial_unreadable", str(exc), trial_ref
                )
            )
            continue
        trials.append(
            CliTrialArtifact(
                catalog_dataset_id=dataset_id,
                verification_run_id=run_id,
                source_harbor_job_id=source_job_id,
                source_trial_id=source_trial_id,
                trial_name=trial_name,
                task_name=task_name,
                source_task_id_hint=hints.get(trial_name),
                executed_task_digest=executed_digest,
                job_ref=job_ref,
                trial_ref=trial_ref,
                job_digest=_digest(job_raw),
                trial_digest=trial_digest,
                job_payload=job_payload,
                trial_candidate=candidate,
                source_job_dir=source_directory,
                source_trial_dir=source_directory / trial_name,
                analysis=analysis,
            )
        )
    return (
        DatasetRunInventory(
            dataset_id,
            run_id,
            tuple(trials),
            publication_dataset_id=publication_dataset_id,
        ),
        issues,
    )


def _scored_error(payload: Mapping[str, Any], evidence: _TrialEvidence | None) -> bool:
    """Whether an agent error counts on its own grade or an admitted budget zero."""
    return graded_agent_error(
        _scored_result(payload, evidence),
        agent_record=evidence.agent_record if evidence else None,
        reward_errors=evidence.reward_errors if evidence else None,
    )


def _scored_result(
    payload: Mapping[str, Any], evidence: _TrialEvidence | None
) -> Mapping[str, Any]:
    """The candidate as ingestion scores it, with any budget zero admitted."""
    if evidence is not None and not evidence.allow_budget_zero:
        return payload
    return graded_error_scoring_view(
        payload,
        agent_record=evidence.agent_record if evidence else None,
        reward_errors=evidence.reward_errors if evidence else None,
    )


def _completed_grade_attempt_failure(
    candidate: _TrialCandidate, *, graded_error: bool
) -> AttemptFailure | None:
    """Share retained agent and grader failure checks for completed grade admission."""
    payload = cast(Mapping[str, Any], candidate.result)
    evidence = candidate.evidence
    return (
        (None if graded_error else classify_agent_record(evidence.agent_record))
        or classify_step_failures(
            payload,
            agent_record=evidence.agent_record,
            reward_errors=evidence.reward_errors,
            allow_budget_zero=evidence.allow_budget_zero,
        )
        or classify_agent_phase(
            evidence.agent_record if evidence.agent_record is not None else payload,
            final_message=evidence.agent_final_message,
            # Explicit admin ingestion binds retained typed ATIF bytes before
            # admitting the same model-call count used by this inventory.
            trajectory_model_calls=evidence.agent_model_calls,
            graded_error=graded_error,
        )
        or classify_verifier_phase(payload, evidence.verifier_stdout)
        or classify_grader_refusal(evidence.reward_details)
        or classify_team_checkout_failure(evidence.team_checkout_failure)
        or classify_collection_lost(evidence.collection_lost)
        or classify_grader_attestation(evidence.reason)
    )


def _validate_completed_grade(candidate: _TrialCandidate) -> None:
    """The explicit repair path accepts sealed, successful graded snapshots only."""
    if not isinstance(candidate.result, Mapping):
        raise ValueError("trial failed or has no result")
    evidence = candidate.evidence
    payload = _scored_result(candidate.result, evidence)
    scored_error = graded_agent_error(
        payload,
        agent_record=evidence.agent_record,
        reward_errors=evidence.reward_errors,
    )
    if payload.get("exception_info") and not scored_error:
        raise ValueError("trial failed or has no result")
    if _analysis_finished_at(candidate) is None:
        raise ValueError("trial has no valid completion timestamp")
    # Review (Gitar, PR 1110): an attestation refusal no longer blocks publication, by
    # the principal's choice (2026-10-19): only a cancelled trial is refused. The stamp
    # stays on the trial and the Grades panel marks invalid evidence, so a curator
    # still sees it; it labels a score, it does not hide one.
    if not timeout_grade_evidence(candidate.evidence.authority):
        raise ValueError("trial evidence is unavailable: the trial was cancelled")
    if _completed_grade_attempt_failure(candidate, graded_error=scored_error):
        raise ValueError("trial is a failed attempt")
    verifier = payload.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    if not isinstance(rewards, Mapping) or not rewards:
        raise ValueError("trial has no graded rewards")
    if "reward" not in rewards:
        raise ValueError("trial lacks the primary reward dimension")
    if any(not isinstance(key, str) or not key for key in rewards):
        raise ValueError("trial reward is not numeric")
    dimensions, _ = collect_reward_dimensions(payload)

    errors = candidate.evidence.reward_errors
    if errors is not None and not isinstance(errors, Mapping):
        raise ValueError("reward error outcomes must be an object")
    for dimension, outcome in (errors or {}).items():
        if not isinstance(dimension, str) or not isinstance(outcome, dict):
            raise ValueError("reward error outcomes must use string object entries")
        error = outcome.get("error")
        attempts = outcome.get("attempts")
        if (
            outcome.get("status") != "errored"
            or not isinstance(error, str)
            or not error.strip()
            or attempts is not None
            and (
                isinstance(attempts, bool)
                or not isinstance(attempts, int)
                or attempts < 0
            )
        ):
            raise ValueError("trial reward error outcome is invalid")
        # Ordinary ingestion ignores only aggregate errors superseded by a
        # scored value for that exact dimension. Other errors remain errored.
        if (
            normalize_reward_error_kind(outcome.get("kind")) != "aggregate"
            or dimension not in dimensions
        ):
            raise ValueError("trial has an errored reward dimension")


def inventory_cli_runs(
    catalog_root: Path,
    jobs_root: Path,
    *,
    dataset_ids: tuple[str, ...] = (),
    run_ids: Mapping[str, str] | None = None,
    publication_targets: tuple[DatasetPublicationTarget, ...] = (),
    existing_publication_evidence: bool = False,
    jobs_twin_root: Path | None = None,
) -> CliRunInventory:
    """Inventory accepted real-run evidence without writing or invoking Git."""
    if dataset_ids and publication_targets:
        raise ValueError("dataset ids and publication targets are mutually exclusive")
    if existing_publication_evidence and (not publication_targets or dataset_ids):
        raise ValueError(
            "existing-publication evidence requires explicit publication targets"
        )
    # Evidence repair does not certify or re-admit the mutable Task source.
    # The importer must still resolve every frozen executed digest against the
    # explicitly pinned canonical publication before writing rows or CAS bytes.
    snapshot = (
        parse_catalog_snapshot((catalog_root / "catalog.json").read_bytes())
        if existing_publication_evidence
        else load_catalog_snapshot(catalog_root)
    )
    requested = set(dataset_ids) or {
        target.catalog_dataset_id for target in publication_targets
    }
    datasets: list[DatasetRunInventory] = []
    issues: list[InventoryIssue] = []
    seen_selectors: set[str] = set()
    seen_run_selectors: set[str] = set()
    run_selector_match_counts = {selector: 0 for selector in run_ids or {}}
    publication_match_counts = {target: 0 for target in publication_targets}
    for entry in snapshot.entries:
        dataset_id = entry.definition.catalog_dataset_id
        dataset_root = entry.definition.dataset_root.as_posix()
        selectors = {dataset_id, dataset_root}
        matched = requested & selectors
        if requested and not matched:
            continue
        seen_selectors.update(matched)
        matching_publications = tuple(
            target
            for target in publication_targets
            if target.catalog_dataset_id in selectors
        )
        for target in matching_publications:
            publication_match_counts[target] += 1
            if publication_match_counts[target] > 1:
                raise ValueError(
                    "publication target selects multiple catalog entries: "
                    f"{target.catalog_dataset_id}"
                )
        if len(matching_publications) > 1:
            raise ValueError(
                f"multiple publication targets select catalog entry {dataset_id}"
            )
        matching_run_selectors = selectors & set(run_ids or {})
        for selector in matching_run_selectors:
            run_selector_match_counts[selector] += 1
            if run_selector_match_counts[selector] > 1:
                raise ValueError(
                    f"run selector selects multiple catalog entries: {selector}"
                )
        seen_run_selectors.update(matching_run_selectors)
        selected_run_ids = {
            (run_ids or {})[selector] for selector in matching_run_selectors
        }
        if len(selected_run_ids) > 1:
            raise ValueError(
                f"multiple run selectors select catalog entry {dataset_id}"
            )
        if existing_publication_evidence and len(selected_run_ids) != 1:
            raise ValueError(
                "existing-publication evidence requires exact run selector: "
                f"{dataset_id}"
            )
        blockers = () if existing_publication_evidence else maintenance_blockers(entry)
        if blockers:
            issues.append(
                InventoryIssue(
                    dataset_id,
                    "dataset_blocked",
                    ", ".join(blockers),
                )
            )
            continue
        selected_publications: tuple[UUID | None, ...] = (
            tuple(target.publication_dataset_id for target in matching_publications)
            if publication_targets
            else (None,)
        )
        for publication_dataset_id in selected_publications:
            dataset, dataset_issues = _inventory_dataset(
                catalog_root,
                jobs_root,
                entry,
                selected_run_id=next(iter(selected_run_ids), None),
                publication_dataset_id=publication_dataset_id,
                existing_publication_evidence=existing_publication_evidence,
                jobs_twin_root=jobs_twin_root,
            )
            if existing_publication_evidence and dataset is not None:
                dataset = replace(dataset, existing_publication_evidence=True)
                if not dataset.trials:
                    dataset_issues.append(
                        InventoryIssue(
                            dataset_id,
                            "publication_evidence_incomplete",
                            "selected run has no paired graded trials",
                        )
                    )
                for trial in dataset.trials:
                    try:
                        _validate_completed_grade(trial.trial_candidate)
                        _validate_completed_grade(trial.analysis.trial_candidate)
                        numeric_analysis_report(trial.analysis.report)
                    except ValueError as exc:
                        dataset_issues.append(
                            InventoryIssue(
                                dataset_id,
                                "publication_evidence_incomplete",
                                str(exc),
                                trial.trial_ref,
                            )
                        )
            issues.extend(dataset_issues)
            if dataset is not None:
                datasets.append(dataset)
    for missing in sorted(requested - seen_selectors):
        issues.append(
            InventoryIssue(
                missing, "dataset_not_found", "dataset is absent from catalog"
            )
        )
    if publication_targets:
        unmatched_publication_targets = [
            target.catalog_dataset_id
            for target, count in publication_match_counts.items()
            if count == 0
        ]
        if unmatched_publication_targets:
            unmatched = ", ".join(sorted(unmatched_publication_targets))
            raise ValueError(
                f"publication target selects no catalog entry: {unmatched}"
            )
        unused_run_selectors = set(run_ids or {}) - seen_run_selectors
        if unused_run_selectors:
            unused = ", ".join(sorted(unused_run_selectors))
            raise ValueError(
                f"run selector does not match a selected publication target: {unused}"
            )
    return CliRunInventory(tuple(datasets), tuple(issues))


__all__ = [
    "CliAnalysisArtifact",
    "CliRunInventory",
    "CliTrialArtifact",
    "DatasetPublicationTarget",
    "DatasetRunInventory",
    "InventoryIssue",
    "inventory_cli_runs",
    "resolve_logical_path",
]
