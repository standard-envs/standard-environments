"""Bounded retained trajectory and session readers for ingestion metadata."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple, cast

from ge_api.services.evaluation_config import explicit_reasoning_effort
from ge_cli_core.harbor.safe_read import (
    MAX_INGEST_JSON_BYTES,
    open_confined_bytes,
    open_confined_text,
    read_confined_bytes,
    read_confined_text,
)
from ge_cli_core.models.model_providers import effort_log_field
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_cli_core.task_layout import STEPS_DIR, is_step_name
from ge_cli_core.team import SEAT_PATH
from ge_core.harbor.launch_options import provider_row_for_harness
from ge_core.harbor.step_agents import agent_skipped
from ge_core.harbor.team_evidence import (
    is_team_trial_payload,
    result_team_seats,
    step_records,
)
from ge_core.harbor.trajectory_metrics import (
    complete_metrics,
    metric_number,
    metric_sum,
    summarize_trajectories,
    trajectory_metrics,
)
from ge_core.task_tree import ManifestPath, TaskPath

#: One trajectory or session file (it can be a single line) read whole; never a
#: total across files. The measurement is beside `MAX_INGEST_JSON_BYTES`.
_MAX_ATIF_BYTES = MAX_INGEST_JSON_BYTES
_MAX_RETAINED_SESSION_FILES = 1024
_MAX_RETAINED_SESSION_ENTRIES = 4096
_MAX_RETAINED_STEP_ENTRIES = 1024
_RESOLVED_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,199}")


def atif_number(metrics: Mapping[str, Any], field: str) -> float | None:
    """Read a finite nonnegative measurement from one retained metrics mapping."""
    value = metric_number(metrics.get(field))
    return float(value) if value is not None else None


def atif_count(metrics: Mapping[str, Any], field: str) -> int | None:
    """Read a nonnegative count within the database's signed integer range."""
    value = metric_number(metrics.get(field), count=True)
    return value if isinstance(value, int) else None


@dataclass(slots=True)
class _RetainedSessionBudget:
    """Session-object reads remaining across one ingestion's metadata projection."""

    remaining_files: int
    remaining_entries: int = _MAX_RETAINED_SESSION_ENTRIES

    @classmethod
    def create(cls) -> _RetainedSessionBudget:
        """Start one shared ingestion budget from the current reader limits."""
        return cls(_MAX_RETAINED_SESSION_FILES)


class _EffortScan:
    """The levels a harness's session log states, one set per registry field."""

    def __init__(self, harness: str, fields: tuple[tuple[str, tuple[str, ...]], ...]):
        """Hold one value set per registry field for this harness."""
        self.harness = harness
        self.fields = fields
        self.values: list[set[str]] = [set() for _ in fields]

    def read(self, event: Mapping[str, Any]) -> None:
        """Take each field this session line states, if it is a known level."""
        kind = event.get("type")
        for index, (entry_type, path) in enumerate(self.fields):
            if kind != entry_type:
                continue
            value: Any = event
            for key in path:
                value = value.get(key) if isinstance(value, Mapping) else None
            accepted = explicit_reasoning_effort(harness=self.harness, value=value)
            if accepted is not None:
                self.values[index].add(accepted)

    def decided(self) -> set[str]:
        """The first field that states any level decides; its values."""
        return next((values for values in self.values if values), set())


def _effort_scan(harness: object) -> _EffortScan | None:
    """A scan for a harness whose registry row names session-log effort fields."""
    row = provider_row_for_harness(harness) if isinstance(harness, str) else None
    if row is None or not row.effort_log_fields:
        return None
    return _EffortScan(
        str(harness), tuple(effort_log_field(spec) for spec in row.effort_log_fields)
    )


def _step_entries(trial_dir: TaskPath) -> Iterator[TaskPath]:
    """Stream immediate step entries without glob's unbounded sorting."""
    steps = trial_dir / "steps"
    if isinstance(steps, ManifestPath):
        if steps.is_dir():
            yield from steps.iterdir_unordered()
        return
    assert isinstance(steps, Path)
    if steps.is_symlink():
        return
    try:
        with os.scandir(steps) as entries:
            for disk_entry in entries:
                yield steps / disk_entry.name
    except (FileNotFoundError, NotADirectoryError):
        return


def _steps_without_agent(trial_dir: TaskPath) -> set[str]:
    """The steps the trial's `result.json` says started no agent; none if unreadable."""
    path = trial_dir / "result.json"
    try:
        document = json.loads(read_confined_text(path, root=trial_dir))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return set()
    steps = document.get("step_results") if isinstance(document, Mapping) else None
    if not isinstance(steps, list):
        return set()
    names = (step.get("step_name") for step in steps if agent_skipped(step))
    return {name for name in names if isinstance(name, str)}


def _team_result(trial_dir: TaskPath) -> Mapping[str, Any] | None:
    """Read bounded `result.json` once; None unless `team-harness` or explicit seats."""
    path = trial_dir / "result.json"
    if isinstance(path, ManifestPath) and not path.is_file():
        return None
    try:
        raw = read_confined_bytes(path, root=trial_dir, max_bytes=MAX_INGEST_JSON_BYTES)
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError, LookupError):
        return None
    if not isinstance(doc, Mapping):
        return None
    return doc if is_team_trial_payload(doc) else None


def _traced_seats(record: Mapping[str, Any] | None) -> set[str]:
    """The seats that a trial's or a step's own result says left a trace."""
    return {
        k
        for k, e in result_team_seats(record).items()
        if SEAT_PATH.fullmatch(f"agent/{k}/trajectory.json") and e.get("trajectory")
    }


def _team_result_seats(trial_dir: TaskPath) -> tuple[bool, set[str]]:
    """Detect a team trial and the seats its result says left a trace."""
    result = _team_result(trial_dir)
    return result is not None, _traced_seats(result)


def _team_seat_directories(
    trial_dir: TaskPath,
    root: TaskPath,
    step_seats: set[str] | None = None,
    *,
    force_team: bool = False,
) -> list[TaskPath]:
    """Return sorted `agent/<seat>` dirs for expected/present team traces, bounded.
    *step_seats* are the traced seats of the team step whose `agent/` *root* is."""
    rt = root / "trajectory.json"
    if (isinstance(rt, Path) and rt.is_symlink()) or rt.is_file():
        return []
    is_team, names = (
        _team_result_seats(trial_dir) if step_seats is None else (True, step_seats)
    )
    if not (is_team or force_team):
        return []
    for count, entry in enumerate(_session_children(root)):
        if count >= _MAX_RETAINED_STEP_ENTRIES:
            return []
        if not SEAT_PATH.fullmatch(f"agent/{entry.name}/trajectory.json"):
            continue
        if isinstance(entry, Path) and entry.is_symlink():
            if entry.name not in {"hub", "sessions"}:
                names.add(entry.name)
        elif entry.is_dir():
            tr = entry / "trajectory.json"
            if (isinstance(tr, Path) and tr.is_symlink()) or tr.is_file():
                names.add(entry.name)
    return (
        []
        if len(names) > _MAX_RETAINED_STEP_ENTRIES
        else [root / n for n in sorted(names)]
    )


def _agent_directories(
    trial_dir: TaskPath, *, team: bool | None = None
) -> list[TaskPath]:
    """Bound expected step agents before choosing team seat dirs or root fallback."""
    if isinstance(trial_dir, Path) and trial_dir.is_symlink():
        return []
    steps_root = trial_dir / "steps"
    if isinstance(steps_root, Path) and steps_root.is_symlink():
        return []
    try:
        entries = list(islice(_step_entries(trial_dir), _MAX_RETAINED_STEP_ENTRIES + 1))
    except OSError:
        return []
    if len(entries) > _MAX_RETAINED_STEP_ENTRIES:
        return []
    # Keep linked step dirs so complete_metrics sees incomplete coverage and
    # never falls back to root agent/; readers still refuse to traverse them.
    steps = [
        path
        for path in sorted(entries)
        if (isinstance(path, Path) and path.is_symlink()) or path.is_dir()
    ]
    if steps:
        skipped = _steps_without_agent(trial_dir)
        agents = [step / "agent" for step in steps if step.name not in skipped]
        if team is False:
            return agents
        result = _team_result(trial_dir)
        if result is None and team is not True:
            return agents
        records = step_records(result)
        found: list[TaskPath] = []
        for agent in agents:
            seats: list[TaskPath] = []
            # A linked folder stays itself, so its step's coverage is incomplete.
            if not _local_agent_dir_is_linked(agent, boundary=trial_dir):
                traced = _traced_seats(records.get(agent.parent.name))
                seats = _team_seat_directories(trial_dir, agent, traced)
            found += seats or [agent]
        return found
    root = trial_dir / "agent"
    if isinstance(root, Path) and root.is_symlink():
        return [root]
    if not root.is_dir():
        return []
    if team is False:
        return [root]
    team_seats = _team_seat_directories(trial_dir, root, force_team=team is True)
    return team_seats if team_seats else [root]


def _session_children(directory: TaskPath) -> Generator[TaskPath, None, None]:
    """Stream indexed or local children without following local directory symlinks."""
    if isinstance(directory, ManifestPath):
        if directory.is_dir():
            yield from directory.iterdir_unordered()
        return
    assert isinstance(directory, Path)
    if directory.is_symlink():
        return
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                yield directory / entry.name
    except OSError:
        return


def _retained_session_paths(
    agent_dir: TaskPath, budget: _RetainedSessionBudget
) -> Iterator[TaskPath]:
    """Charge every visited session entry against the shared ingestion budget."""
    pending = [_session_children(agent_dir / "sessions")]
    try:
        while pending and budget.remaining_entries:
            child = next(pending[-1], None)
            if child is None:
                pending.pop()
                continue
            budget.remaining_entries -= 1
            if isinstance(child, Path) and child.is_symlink():
                continue
            if child.is_dir():
                pending.append(_session_children(child))
            elif child.name.endswith(".jsonl"):
                yield child
    finally:
        for entries in pending:
            entries.close()


def _trial_boundary(agent_dir: TaskPath) -> TaskPath:
    """Enclosing trial dir for `<trial>/agent`, `<trial>/agent/<seat>`, or step dir."""
    if not isinstance(agent_dir, Path):
        return agent_dir
    if agent_dir.name == "agent" and agent_dir.parent.parent.name == "steps":
        return agent_dir.parent.parent.parent
    if agent_dir.name == "agent":
        return agent_dir.parent
    if agent_dir.parent.name == "agent":
        return _trial_boundary(agent_dir.parent)
    return agent_dir


def _local_agent_dir_is_linked(
    agent_dir: TaskPath, *, boundary: TaskPath | None = None
) -> bool:
    """True when any segment from the trial boundary through *agent_dir* is linked."""
    if not isinstance(agent_dir, Path):
        return False
    root = boundary if isinstance(boundary, Path) else _trial_boundary(agent_dir)
    current = agent_dir
    while True:
        if current.is_symlink():
            return True
        if current == root or current.parent == current:
            return False
        current = current.parent


def _relative_agent_parts(
    trial_dir: TaskPath, agent_dir: TaskPath
) -> tuple[str, ...] | None:
    """Relative path components of *agent_dir* inside *trial_dir*, or None."""
    try:
        return agent_dir.relative_to(trial_dir).parts
    except ValueError:
        return None


def _seat_trace_origin(
    trial_dir: TaskPath, agent_dir: TaskPath
) -> tuple[str, str, str] | None:
    """Return `(seat, origin, rel_path)` only for a seat dir inside *trial_dir*."""
    parts = _relative_agent_parts(trial_dir, agent_dir)
    if parts is None:
        return None
    if len(parts) == 2 and parts[0] == "agent":
        seat = parts[1]
        if SEAT_PATH.fullmatch(f"agent/{seat}/trajectory.json"):
            return seat, seat, f"agent/{seat}/trajectory.json"
        return None
    if (
        len(parts) == 4
        and parts[0] == STEPS_DIR
        and is_step_name(parts[1])
        and parts[2] == "agent"
    ):
        step, seat = parts[1], parts[3]
        if SEAT_PATH.fullmatch(f"agent/{seat}/trajectory.json"):
            return (
                seat,
                f"{step}/{seat}",
                f"{STEPS_DIR}/{step}/agent/{seat}/trajectory.json",
            )
    return None


def _trajectory_name(agent_dir: TaskPath, *, trial_dir: TaskPath | None = None) -> str:
    """The seat, step, or `<step>/<seat>` whose trajectory *agent_dir* holds."""
    if trial_dir is not None:
        if origin := _seat_trace_origin(trial_dir, agent_dir):
            return origin[1]
        parts = _relative_agent_parts(trial_dir, agent_dir)
        if (
            parts is not None
            and len(parts) == 3
            and parts[0] == STEPS_DIR
            and is_step_name(parts[1])
            and parts[2] == "agent"
        ):
            return parts[1]
        return trial_dir.name
    if agent_dir.parent.name != "agent":
        return agent_dir.parent.name
    step = agent_dir.parent.parent
    seat = agent_dir.name
    return f"{step.name}/{seat}" if step.parent.name == "steps" else seat


def _atif_document(agent_dir: TaskPath) -> Mapping[str, Any] | None:
    """Read one bounded retained trajectory without trusting its shape."""
    if _local_agent_dir_is_linked(agent_dir):
        return None
    path = agent_dir / "trajectory.json"
    try:
        if path.stat().st_size > _MAX_ATIF_BYTES:
            return None  # before a stored tree sends any of it
        with open_confined_bytes(path, root=_trial_boundary(agent_dir)) as stream:
            payload = stream.read(_MAX_ATIF_BYTES + 1)
        if len(payload) > _MAX_ATIF_BYTES:
            return None
        document = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return document if isinstance(document, Mapping) else None


def _atif_documents(agents: list[TaskPath]) -> Iterator[Mapping[str, Any] | None]:
    """Parse the retained step trajectories one at a time, as each is asked for."""
    return (_atif_document(agent) for agent in agents)


def _session_metrics(
    agent_dir: TaskPath,
    paths: list[TaskPath] | None = None,
    *,
    session_budget: _RetainedSessionBudget | None = None,
    scan: _EffortScan | None = None,
) -> dict[str, Any]:
    """Read cumulative usage and the logged effort within the shared budget."""
    budget = (
        session_budget
        if session_budget is not None
        else _RetainedSessionBudget.create()
    )
    if _local_agent_dir_is_linked(agent_dir):
        return {}
    if budget.remaining_files <= 0:
        return {}
    if paths is None:
        paths = list(
            islice(
                _retained_session_paths(agent_dir, budget), budget.remaining_files + 1
            )
        )
    if len(paths) > budget.remaining_files:
        budget.remaining_files = 0
        return {}
    budget.remaining_files -= len(paths)
    sessions: dict[str, dict[str, Any]] = {}
    sealed_fields = (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "cache_write_input_tokens",
    )
    sealed_totals: dict[str, int | None] = dict.fromkeys(sealed_fields, 0)
    has_sealed = False

    def _sid_key(raw_id: str) -> str:
        """Hash session id to a fixed 64-byte key to prevent memory amplification."""
        return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()

    def _seal_reset(snapshot: Mapping[str, Any]) -> None:
        """Fold a reset snapshot into O(1) running totals instead of allocating keys."""
        nonlocal has_sealed
        has_sealed = True
        for field in sealed_fields:
            current = sealed_totals[field]
            if current is None:
                continue
            value = atif_count(snapshot, field)
            sealed_totals[field] = None if value is None else current + value

    def _record_session(sid: str, snapshot: dict[str, Any]) -> None:
        """Keep the highest cumulative input total recorded for hashed *sid*."""
        key = _sid_key(sid)
        previous = sessions.get(key)
        if previous is None or (atif_count(snapshot, "input_tokens") or 0) >= (
            atif_count(previous, "input_tokens") or 0
        ):
            sessions[key] = snapshot

    invalid_usage = budget.remaining_entries == 0
    for path in sorted(paths):
        latest: dict[str, Any] | None = None
        session_id = path.name
        had_reset = False
        try:
            if isinstance(path, ManifestPath) and path.stat().st_size > _MAX_ATIF_BYTES:
                invalid_usage = True
                continue
            with open_confined_text(
                path, root=_trial_boundary(agent_dir), encoding="utf-8"
            ) as session:
                if (
                    not isinstance(path, ManifestPath)
                    and os.fstat(session.fileno()).st_size > _MAX_ATIF_BYTES
                ):
                    invalid_usage = True
                    continue
                for line in session:
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        invalid_usage = True
                        continue
                    if scan is not None and isinstance(event, Mapping):
                        scan.read(event)
                    payload = (
                        event.get("payload") if isinstance(event, Mapping) else None
                    )
                    if not isinstance(payload, Mapping):
                        continue
                    if event.get("type") == "session_meta" and isinstance(
                        payload.get("id"), str
                    ):
                        if latest is not None and payload["id"] != session_id:
                            if had_reset:
                                _seal_reset(latest)
                            else:
                                _record_session(session_id, latest)
                            latest = None
                            had_reset = False
                        session_id = payload["id"]
                    info = (
                        payload.get("info")
                        if payload.get("type") == "token_count"
                        else None
                    )
                    usage = (
                        info.get("total_token_usage")
                        if isinstance(info, Mapping)
                        else None
                    )
                    if isinstance(usage, Mapping):
                        if latest is not None:
                            paired = [
                                (new, prev)
                                for field in (
                                    "input_tokens",
                                    "output_tokens",
                                    "total_tokens",
                                )
                                if (new := atif_count(usage, field)) is not None
                                and (prev := atif_count(latest, field)) is not None
                            ]
                            if (
                                paired
                                and all(new <= prev for new, prev in paired)
                                and any(new < prev for new, prev in paired)
                            ):
                                _seal_reset(latest)
                                had_reset = True
                        latest = dict(usage)
        except (OSError, UnicodeDecodeError):
            invalid_usage = True
            continue
        if latest is not None:
            if had_reset:
                _seal_reset(latest)
            else:
                _record_session(session_id, latest)
    if invalid_usage:
        return {}
    totals = ([sealed_totals] if has_sealed else []) + list(sessions.values())
    result: dict[str, Any] = {}
    for output, source in (
        ("total_prompt_tokens", "input_tokens"),
        ("total_cached_tokens", "cached_input_tokens"),
        ("total_completion_tokens", "output_tokens"),
    ):
        values = [atif_count(usage, source) for usage in totals]
        if values and all(value is not None for value in values):
            result[output] = metric_sum(
                [value for value in values if value is not None], count=True
            )
    writes = [atif_count(usage, "cache_write_input_tokens") for usage in totals]
    if writes and all(value is not None for value in writes):
        result["extra"] = {
            "total_cache_write_input_tokens": metric_sum(
                [value for value in writes if value is not None], count=True
            )
        }
    return result


class _RetainedAgents(NamedTuple):
    """What a trial's retained agent folders say, together and folder by folder."""

    summary: dict[str, Any] | None
    #: Every level the trial's agents ran at.
    efforts: tuple[str, ...]
    agent: Mapping[str, Any] | None
    #: The levels each agent folder's own session log states.
    logged: Mapping[TaskPath, tuple[str, ...]]


def _collect_agent_metadata(
    agents: list[TaskPath],
    documents: Iterable[Mapping[str, Any] | None],
    *,
    session_budget: _RetainedSessionBudget | None = None,
    trial_dir: TaskPath | None = None,
) -> _RetainedAgents:
    """Stream bounded files into usage, effort and agent projections."""
    budget = (
        session_budget
        if session_budget is not None
        else _RetainedSessionBudget.create()
    )
    efforts: set[str] = set()
    logged: dict[TaskPath, tuple[str, ...]] = {}
    projections: list[Mapping[str, Any] | None] = []
    metrics: list[dict[str, Any]] = []
    parsed = iter(documents)
    for path in agents:
        document = next(parsed)
        measured = trajectory_metrics(document)
        agent = document.get("agent") if document is not None else None
        identity = (
            {
                **{
                    field: agent[field]
                    for field, maximum in (
                        ("name", 200),
                        ("version", 64),
                        ("provider", 200),
                    )
                    if isinstance(agent.get(field), str)
                    and 0 < len(agent[field]) <= maximum
                },
                "model_name": _resolved_model_name(agent),
            }
            if isinstance(agent, Mapping)
            else None
        )
        projections.append({"agent": identity} if document is not None else None)
        if isinstance(agent, Mapping):
            extra = agent.get("extra")
            effort = (
                extra.get("reasoning_effort") if isinstance(extra, Mapping) else None
            )
            accepted = explicit_reasoning_effort(
                harness=agent.get("name"), value=effort
            )
            if accepted is not None:
                efforts.add(accepted)
            name = agent.get("name")
            if isinstance(name, str) and (scan := _effort_scan(name)) is not None:
                # Only Codex's session lines carry token totals; the rest add effort.
                # A Harbor trial runs one agent, so no other CLI spends this budget.
                usage = _session_metrics(path, session_budget=budget, scan=scan)
                logged[path] = tuple(sorted(scan.decided()))
                efforts.update(logged[path])
                for field, value in usage.items():
                    if field == "extra":
                        measured["extra"] = {
                            **value,
                            **(
                                measured["extra"]
                                if isinstance(measured.get("extra"), Mapping)
                                else {}
                            ),
                        }
                    elif atif_count(measured, field) is None:
                        measured[field] = value
        metrics.append(measured)
        del document  # one parsed trajectory is held at a time
    if not agents:
        return _RetainedAgents(None, (), None, {})
    summary = summarize_trajectories(projections, metrics)
    summary["trajectories"] = [
        {
            "name": _trajectory_name(path, trial_dir=trial_dir),
            "model_name": agent.get("model_name")
            if isinstance(agent := (projection or {}).get("agent"), Mapping)
            else None,
            **(
                {"model_provider": agent["provider"]}
                if isinstance(agent, Mapping) and isinstance(agent.get("provider"), str)
                else {}
            ),
            "metrics": measured,
        }
        for path, projection, measured in zip(agents, projections, metrics, strict=True)
    ]
    return _RetainedAgents(
        summary,
        tuple(sorted(efforts)),
        _consistent_trajectory_agent(
            [(projection or {}).get("agent") for projection in projections]
        ),
        logged,
    )


def _collect_retained_agent_evidence(
    trial_dir: TaskPath,
    *,
    session_budget: _RetainedSessionBudget | None = None,
    team: bool | None = None,
) -> _RetainedAgents:
    """Enumerate each expected agent once for ingestion's retained projections."""
    agents = _agent_directories(trial_dir, team=team)
    return _collect_agent_metadata(
        agents,
        _atif_documents(agents),
        session_budget=session_budget,
        trial_dir=trial_dir,
    )


def collect_retained_agent_metrics(
    trial_dir: TaskPath, *, team: bool | None = None
) -> dict[str, Any] | None:
    """Collect all expected trajectories with honest per-field coverage."""
    return _collect_retained_agent_evidence(trial_dir, team=team).summary


@dataclass(frozen=True, slots=True)
class TeamTraceCoverage:
    """Retained ATIF metrics together with verified seat-trace origins on disk."""

    metrics: dict[str, Any] | None
    all_seat_traces: bool
    priced_seats: frozenset[str]
    priced_origins: frozenset[str]
    priced_paths: frozenset[str]
    priced_count: int


def collect_team_trace_coverage(
    trial_dir: TaskPath, *, team: bool = True
) -> TeamTraceCoverage | None:
    """Collect team ATIF metrics and priced seat-trace origins without root fallback."""
    agents = _agent_directories(trial_dir, team=team)
    if not agents:
        return None
    read = _collect_agent_metadata(agents, _atif_documents(agents), trial_dir=trial_dir)
    if read.summary is None:
        return None
    all_seats = True
    priced_seats: set[str] = set()
    priced_origins: set[str] = set()
    priced_paths: set[str] = set()
    priced_count = 0
    for agent_dir, entry in zip(
        agents, read.summary.get("trajectories") or (), strict=True
    ):
        origin = _seat_trace_origin(trial_dir, agent_dir)
        is_seat = origin is not None
        all_seats = all_seats and is_seat
        entry_metrics = entry.get("metrics") if isinstance(entry, Mapping) else None
        if (
            origin is not None
            and isinstance(entry_metrics, Mapping)
            and atif_number(entry_metrics, "total_cost_usd") is not None
        ):
            seat, trace_origin, rel_path = origin
            priced_seats.add(seat)
            priced_origins.add(trace_origin)
            priced_paths.add(rel_path)
            priced_count += 1
    return TeamTraceCoverage(
        metrics=complete_metrics(read.summary) or None,
        all_seat_traces=all_seats,
        priced_seats=frozenset(priced_seats),
        priced_origins=frozenset(priced_origins),
        priced_paths=frozenset(priced_paths),
        priced_count=priced_count,
    )


def collect_atif_final_metrics(
    trial_dir: TaskPath, *, team: bool | None = None
) -> dict[str, Any] | None:
    """Sum a metric only when every expected agent trajectory supplies it."""
    summary = collect_retained_agent_metrics(trial_dir, team=team)
    return complete_metrics(summary) or None if summary else None


def collect_reasoning_efforts(trial_dir: TaskPath) -> tuple[str, ...]:
    """Read explicit ATIF effort or Codex turn-context effort, never a default."""
    return _collect_retained_agent_evidence(trial_dir).efforts


def collect_retained_agent_metadata(
    trial_dir: TaskPath, *, session_budget: _RetainedSessionBudget | None = None
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """Read each bounded trajectory once for ingestion's metrics and effort."""
    read = _collect_retained_agent_evidence(trial_dir, session_budget=session_budget)
    summary = read.summary
    return (complete_metrics(summary) or None if summary else None), read.efforts


def _collect_reasoning_efforts(
    agents: list[TaskPath],
    documents: Iterable[Mapping[str, Any] | None],
    *,
    session_budget: _RetainedSessionBudget | None = None,
) -> tuple[str, ...]:
    """Read explicit effort from parsed trajectories and bounded Codex sessions."""
    return _collect_agent_metadata(
        agents, documents, session_budget=session_budget
    ).efforts


def _trajectory_agent(trial_dir: TaskPath) -> Mapping[str, Any] | None:
    """The trajectory's `agent` object, or None when absent, oversized or unreadable."""
    agents = [
        (_atif_document(agent) or {}).get("agent")
        for agent in _agent_directories(trial_dir)
    ]
    return _consistent_trajectory_agent(agents)


def _consistent_trajectory_agent(agents: list[Any]) -> Mapping[str, Any] | None:
    """Return agent identity only when every expected trajectory agrees."""
    if not agents or not all(isinstance(agent, Mapping) for agent in agents):
        return None
    first = cast(Mapping[str, Any], agents[0])
    return (
        first
        if all(
            all(
                cast(Mapping[str, Any], agent).get(field) == first.get(field)
                for field in ("name", "version", "model_name")
            )
            for agent in agents
        )
        else None
    )


def _reported_agent(agent: Mapping[str, Any] | None) -> tuple[str, str] | None:
    """The trajectory's ``(agent.name, agent.version)``; ingest binds the name."""
    if agent is None:
        return None
    name, version = agent.get("name"), agent.get("version")
    if not isinstance(name, str) or not isinstance(version, str) or len(version) > 64:
        return None
    return name, version


def _resolved_model_name(agent: Mapping[str, Any] | None) -> str | None:
    """The CLI's own ``agent.model_name`` from `trajectory.json` (191): the
    model it actually ran, distinct from the requested alias in `ModelInfo`."""
    if agent is None:
        return None
    name = agent.get("model_name")
    if not isinstance(name, str) or not _RESOLVED_MODEL_NAME.fullmatch(name):
        return None
    return name if shape_scrub(name) == name else None
