"""Pure confined parser for hosted team-harness hub logs and seat traces."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from ge_cli_core.harbor.safe_read import (
    MAX_INGEST_JSON_BYTES,
    ConfinedReadRefusedError,
    open_confined_bytes,
)
from ge_cli_core.task_layout import STEPS_DIR, is_step_name
from ge_cli_core.team import (
    SEAT_PATH,
    TEAM_HARNESS,
    normalize_member_labels,
    used_reasoning,
    workflow,
)
from ge_core.harbor.harness_releases import bare_version
from ge_core.harbor.step_agents import steps_with_agent
from ge_core.harbor.trajectory_metrics import metric_number, trajectory_metrics
from ge_core.task_tree import ManifestPath, TaskPath

LifecycleStatus = Literal[
    "completed", "unassigned", "startup_failed", "errored", "timed_out", "unknown"
]
#: Whether a seat did any work, `unknown` where the logs cannot rule it out.
ActivityState = Literal["used", "not_used", "unknown"]
_CLEAN_ENDINGS = frozenset({"all finished", "orchestrator finished"})
_TIMEOUT_ENDINGS = frozenset({"timeout", "timed_out"})
_MAX_INT32 = (1 << 31) - 1
#: A seat's states over several steps, the one that decides its trial's first.
_WORST_FIRST: tuple[LifecycleStatus, ...] = (
    "startup_failed",
    "errored",
    "timed_out",
    "unknown",
    "completed",
    "unassigned",
)
#: States of a seat that made no model call.
NEVER_WORKED = frozenset({"unassigned", "startup_failed"})
#: Between the levels of a seat that ran at more than one.
LEVEL_SEPARATOR = ", "


@dataclass(frozen=True, slots=True)
class PlannedSeatSpec:
    """Planned per-seat configuration from a frozen team lineup or workflow."""

    role: str | None = None
    cli: str | None = None
    model: str | None = None
    reasoning: str | None = None
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class TeamMemberEvidence:
    """Normalized per-seat lifecycle, assignment, usage, and trace evidence."""

    seat_name: str
    role: str | None = None
    planned_cli: str | None = None
    planned_model: str | None = None
    planned_reasoning: str | None = None
    observed_cli: str | None = None
    observed_model: str | None = None
    observed_version: str | None = None
    observed_reasoning: str | None = None
    lifecycle_status: LifecycleStatus = "unknown"
    assigned: bool | None = None
    assignment_count: int | None = None
    startup_error: str | None = None
    trajectory_path: str | None = None
    n_steps: int | None = None
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    unpriced_requests: int | None = None
    trace_digest: str | None = None
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    activity_state: ActivityState = "unknown"
    #: The `seat_use` reasons behind the state, joined by commas.
    activity_provenance: str = "no_record"


@dataclass(frozen=True, slots=True)
class TeamUsageSummary:
    """Trial-wide usage: the seats' own tokens added up, and the hub's cost and calls,
    under Harbor semantics."""

    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    unpriced_requests: int | None = None
    requests: int | None = None
    #: The hub priced every call, and no seat that worked is outside its count.
    covers_trial: bool = False
    #: Every seat that worked has a count of its own, with input and output.
    counts_tokens: bool = False
    #: Each of those counts also says how much of the input was cached.
    counts_cached: bool = False
    #: Seats that worked but neither left nor declared a trace.
    untraced_seats: int = 0


@dataclass(frozen=True, slots=True)
class TeamEvidence:
    """All structured per-seat records and hub usage extracted from one trial."""

    members: tuple[TeamMemberEvidence, ...] = ()
    usage: TeamUsageSummary | None = None
    has_artifact_evidence: bool = False


def _text(*values: object) -> str | None:
    """Return the first stripped non-empty string among *values*, else None."""
    return next((s for v in values if isinstance(v, str) and (s := v.strip())), None)


def _effort(seat: Mapping[str, Any]) -> str | None:
    """The effort a seat's own record names, under any key a harness writes it."""
    return _text(*map(seat.get, ("reasoning", "effort", "reasoning_effort")))


def _levels(*named: str | None) -> str | None:
    """Every level that *named* holds, each once, as one seat's column keeps them."""
    levels = (level for text in named if text for level in text.split(LEVEL_SEPARATOR))
    return LEVEL_SEPARATOR.join(dict.fromkeys(levels)) or None


def planned_roster(
    task: bytes, picks: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, PlannedSeatSpec]:
    """Each agent a version's `task.toml` starts, with the fields a launch's *picks*
    changed; empty when the file names no roster."""
    try:
        members = workflow(task).get("members")
    except ValueError:
        return {}
    plan: dict[str, PlannedSeatSpec] = {}
    for authored in members if isinstance(members, list) else ():
        name = _text(authored.get("name")) if isinstance(authored, dict) else None
        if name is None:
            continue
        member = {**authored, **(picks or {}).get(name, {})}
        cli, model = _text(member.get("cli")), _text(member.get("model"))
        if cli is None:
            continue
        effort = _text(used_reasoning({**member, "cli": cli, "model": model}))
        # The name holds the level as written, also one the command has no place for.
        named = _text(member.get("reasoning")) or ""
        model = model and model.replace("{reasoning}", named)
        labels = MappingProxyType(normalize_member_labels(member.get("labels")))
        plan[name] = PlannedSeatSpec(
            _text(member.get("role")), cli, model, effort, labels
        )
    return plan


def _count(v: object) -> int | None:
    """Return a non-negative 64-bit integer count, else None."""
    return n if isinstance(n := metric_number(v, count=True), int) else None


def _int32(v: object) -> int | None:
    """Return a non-negative 32-bit signed integer count, else None."""
    return n if (n := _count(v)) is not None and n <= _MAX_INT32 else None


def _is_linked(path: TaskPath, root: TaskPath) -> bool:
    """Return True when any local segment between *root* and *path* is a symlink."""
    if not isinstance(path, Path) or not isinstance(root, Path):
        return False
    cur = path
    while cur != root and cur.parent != cur:
        if cur.is_symlink():
            return True
        cur = cur.parent
    return cur.is_symlink()


def _read_json(path: TaskPath, root: TaskPath) -> tuple[Any, bytes] | None:
    """Read one bounded confined JSON file and return `(document, raw_bytes)`."""
    if _is_linked(path, root):
        return None
    try:
        if path.stat().st_size > MAX_INGEST_JSON_BYTES:
            return None
        with open_confined_bytes(path, root=root) as stream:
            raw = stream.read(MAX_INGEST_JSON_BYTES + 1)
        if len(raw) > MAX_INGEST_JSON_BYTES:
            return None
        return json.loads(raw.decode("utf-8")), raw
    except (OSError, ConfinedReadRefusedError, ValueError, RecursionError, LookupError):
        return None


def _folders(parent: TaskPath, root: TaskPath) -> list[TaskPath]:
    """List the folders in *parent* by name, without following symlinks."""
    if _is_linked(parent, root):
        return []
    if isinstance(parent, ManifestPath):
        return (
            sorted(e for e in parent.iterdir_unordered() if e.is_dir())
            if parent.is_dir()
            else []
        )
    assert isinstance(parent, Path)
    try:
        with os.scandir(parent) as it:
            return sorted(
                parent / d.name
                for d in it
                if not d.is_symlink() and d.is_dir(follow_symlinks=False)
            )
    except OSError:
        return []


def _discover_trajectories(agent: TaskPath, root: TaskPath) -> dict[str, TaskPath]:
    """Find confined `<seat>/trajectory.json` files in one `agent/` folder."""
    out: dict[str, TaskPath] = {}
    for child in _folders(agent, root):
        p = child / "trajectory.json"
        if (
            SEAT_PATH.fullmatch(f"agent/{child.name}/trajectory.json")
            and not (isinstance(p, Path) and p.is_symlink())
            and p.is_file()
        ):
            out[child.name] = p
    return out


def parse_usage(entry: object) -> TeamUsageSummary | None:
    """Convert one `usage.json` total or agent entry into Harbor token semantics."""
    if not isinstance(entry, Mapping):
        return None
    r_reqs, r_unp = _count(entry.get("requests")), _count(entry.get("unpriced"))
    reqs, unpriced = _int32(r_reqs), _int32(r_unp)
    raw = metric_number(entry.get("usd"))
    usd = float(raw) if raw is not None else None
    # Evaluate all-unpriced on 64-bit counts before int32 DB bounds; never store $0.00.
    cost = None if r_reqs and r_unp is not None and r_unp >= r_reqs and not usd else usd
    tok = entry.get("tokens")
    n_in = n_cache = n_out = None
    if isinstance(tok, Mapping):
        n_cache, n_out = _count(tok.get("cache_read")), _count(tok.get("output"))
        keys = ("input", "cache_read", "cache_write", "cache_write_1h")
        parsed = [_count(tok[k]) for k in keys if k in tok and tok[k] is not None]
        if parsed and all(p is not None for p in parsed):
            n_in = _count(sum(p for p in parsed if p is not None))
    vals = (n_in, n_cache, n_out, cost, unpriced, reqs)
    return None if all(v is None for v in vals) else TeamUsageSummary(*vals)


@dataclass(frozen=True, slots=True)
class MessageLog:
    """Whom one step's `messages.json` names, when there is one."""

    #: How many messages each seat got from another.
    inbound: Mapping[str, int] = field(default_factory=dict)
    senders: Collection[str] = ()
    present: bool = False


def parse_messages(raw: object, seen: int | None) -> tuple[MessageLog, int | None]:
    """A `messages.json` past the message number *seen*, and its last number: each
    step's file repeats the steps before it."""
    items = raw.get("messages") if isinstance(raw, Mapping) else raw
    if not isinstance(items, list):
        return MessageLog(), seen
    inbound: dict[str, int] = {}
    senders: set[str] = set()
    last = seen
    for msg in items:
        if not isinstance(msg, Mapping):
            continue
        if (n := _count(msg.get("n"))) is not None:
            if seen is not None and n <= seen:
                continue
            last = n if last is None else max(last, n)
        if sender := _text(msg.get("from")):
            senders.add(sender)
        if isinstance(to := msg.get("to"), list):
            for rec in to:
                if (seat := _text(rec)) and seat != sender:
                    inbound[seat] = inbound.get(seat, 0) + 1
    return MessageLog(inbound, senders, present=True), last


def _classify(
    life: Mapping[str, Any],
    res: Mapping[str, Any],
    startup_err: str | None,
    ended: str | None,
    active: bool,
    has_hub: bool,
) -> LifecycleStatus:
    """Classify one seat's lifecycle status without conflating unassigned and failed."""
    exp = _text(life.get("status"), res.get("status"))
    if startup_err is not None or exp == "startup_failed":
        return "startup_failed"
    if exp == "unassigned":
        return "unassigned"
    if exp == "timed_out":
        return "timed_out"
    raw_exit = life.get("exit") if "exit" in life else res.get("exit")
    code = raw_exit if type(raw_exit) is int else None
    if (
        exp == "errored"
        or _text(life.get("error"), res.get("error"))
        or code not in (None, 0)
    ):
        return "errored"
    if exp == "completed" or code == 0:
        return "completed"
    launched = _text(life.get("launch_utc"))
    if has_hub and launched is None and code is None and not active:
        return "unassigned"
    if launched is not None and code is None:
        if life.get("stop_checked") is True and ended in _CLEAN_ENDINGS:
            return "completed"
        return "timed_out" if ended in _TIMEOUT_ENDINGS else "unknown"
    return "unknown"


#: Raw launcher exit strings meaning a seat never started a model process.
UNSTARTED_EXITS: tuple[str, ...] = ("not_started", "not_installed")


def is_unstarted_exit(value: object) -> bool:
    """Whether *value* is an unstarted launcher exit string (safe on unhashables)."""
    return isinstance(value, str) and value in UNSTARTED_EXITS


def seat_may_have_worked(
    *,
    cli: str | None,
    status: str,
    assigned: object = None,
    raw_exit: object = None,
) -> bool:
    """Whether a seat may have called a model (not script, unstarted, unassigned)."""
    return (
        cli != "script"
        and status not in NEVER_WORKED
        and not is_unstarted_exit(raw_exit)
        and assigned is not False
    )


def _worked(
    life: Mapping[str, Any], res: Mapping[str, Any], status: LifecycleStatus
) -> bool:
    """Whether a seat may have called a model, by its record alone: a script, a seat
    never started or assigned, and a failed start did not."""
    return seat_may_have_worked(
        cli=_text(life.get("cli"), res.get("cli")),
        status=status,
        assigned=life.get("assigned", res.get("assigned")),
        raw_exit=life.get("exit", res.get("exit")),
    )


def _trajectory_facts(path: TaskPath, root: TaskPath) -> dict[str, Any] | None:
    """Extract bounded identity, step count, metrics, and digest from one seat trace."""
    loaded = _read_json(path, root)
    if loaded is None or not isinstance(loaded[0], Mapping):
        return None
    doc, raw = loaded
    agent = doc.get("agent") if isinstance(doc.get("agent"), Mapping) else {}
    extra = agent.get("extra")
    final = doc.get("final_metrics")
    steps = doc.get("steps")
    n_steps = _int32(final.get("total_steps")) if isinstance(final, Mapping) else None
    n_steps = (
        _int32(len(steps)) if n_steps is None and isinstance(steps, list) else n_steps
    )
    m = trajectory_metrics(doc)
    # An estimate counts as the seat's cost: pages show one as they do a recorded cost.
    raw_usd = metric_number(m.get("total_cost_usd", m.get("estimated_cost_usd")))
    return {
        "cli": _text(agent.get("name")),
        "model": _text(agent.get("model_name")),
        "ver": _text(agent.get("version")),
        "effort": _effort(extra) if isinstance(extra, Mapping) else None,
        "steps": n_steps,
        "in": _count(m.get("total_prompt_tokens")),
        "cache": _count(m.get("total_cached_tokens")),
        "out": _count(m.get("total_completion_tokens")),
        "usd": float(raw_usd) if raw_usd is not None else None,
        "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
    }


def seat_tokens(
    trace: Mapping[str, Any], hub: TeamUsageSummary
) -> tuple[int | None, int | None, int | None]:
    """A seat's input, cached and output tokens from one source: its own trace, as for
    an ordinary trial, or the hub where the trace lacks them or counted nothing."""
    # Review finding shown invalid (PR 4790, count hub calls that no trace has): a
    # seat's own record comes first, as an ordinary trial's does, where the gateway's
    # count only fills a counter left empty or 0 (`results._merge_gateway_usage`).
    own = (trace.get("in"), trace.get("cache"), trace.get("out"))
    # The hub logs 0 for a call that reported no usage, so its 0 is no count.
    n_in, n_out = hub.n_input_tokens or None, hub.n_output_tokens or None
    counted = (n_in, hub.n_cache_tokens if n_in or n_out else None, n_out)
    hub_whole = n_in is not None and n_out is not None
    if None not in (own[0], own[2]) and (any(own) or not hub_whole):
        return own
    return counted if hub_whole or own == (None, None, None) else own


def seat_recorded_cost(
    trace: Mapping[str, Any], hub: TeamUsageSummary
) -> tuple[float | None, int | None]:
    """A seat's cost and its calls without a price: its own trace's cost, else the hub's
    when it priced every call, since a sum of some calls is not the seat's cost."""
    if (usd := trace.get("usd")) is not None:
        return usd, None
    unpriced = hub.unpriced_requests
    return (hub.cost_usd if unpriced == 0 else None), unpriced


def _added_tokens(
    rows: Sequence[TeamMemberEvidence | TeamUsageSummary],
) -> tuple[int | None, int | None, int | None]:
    """The input, cached and output tokens that *rows* know of, added up."""

    def added(field: str) -> int | None:
        """One count over all rows."""
        known = [n for row in rows if (n := getattr(row, field)) is not None]
        return _count(sum(known)) if known else None

    return added("n_input_tokens"), added("n_cache_tokens"), added("n_output_tokens")


def seat_map(raw: object) -> dict[str, Mapping[str, Any]]:
    """Filter a JSON mapping into non-empty seat names mapped to objects."""
    if not isinstance(raw, Mapping):
        return {}
    return {n: e for k, e in raw.items() if (n := _text(k)) and isinstance(e, Mapping)}


def result_team_seats(
    payload: object, *, raw_keys: bool = False
) -> dict[str, Mapping[str, Any]]:
    """Return `agent_result.metadata.team.seats` when present as a seat mapping."""
    ar = payload.get("agent_result") if isinstance(payload, Mapping) else None
    meta = ar.get("metadata") if isinstance(ar, Mapping) else None
    team = meta.get("team") if isinstance(meta, Mapping) else None
    raw = team.get("seats") if isinstance(team, Mapping) else None
    if raw_keys and isinstance(raw, Mapping):
        return {
            k: e
            for k, e in raw.items()
            if isinstance(k, str) and isinstance(e, Mapping)
        }
    return seat_map(raw)


def step_records(payload: object) -> dict[str, Mapping[str, Any]]:
    """Each step's own result by name, in the order Harbor ran them."""
    steps = payload.get("step_results") if isinstance(payload, Mapping) else None
    return {
        name: step
        for step in (steps if isinstance(steps, list) else ())
        if isinstance(step, Mapping)
        and isinstance(name := step.get("step_name"), str)
        and is_step_name(name)
    }


def has_explicit_team_metadata(payload: object) -> bool:
    """Whether *payload* or any valid step declares explicit `team.seats` records."""
    return bool(result_team_seats(payload)) or any(
        result_team_seats(step) for step in step_records(payload).values()
    )


def is_team_trial_payload(payload: object, *, agent_name: str | None = None) -> bool:
    """True when *payload* or *agent_name* is `team-harness` or declares seats."""
    if agent_name == TEAM_HARNESS:
        return True
    info = payload.get("agent_info") if isinstance(payload, Mapping) else None
    if isinstance(info, Mapping) and info.get("name") == TEAM_HARNESS:
        return True
    return has_explicit_team_metadata(payload)


@dataclass(frozen=True, slots=True)
class SeatActivity:
    """What one step's records say that a seat did in it."""

    status: LifecycleStatus
    active: bool
    assignment_count: int | None
    n_steps: int | None
    startup_error: str | None
    #: Whether its own lifecycle or result record lets it have called a model.
    worked: bool
    #: Whether its total needs this step: it worked, its calls show it, or it has no
    #: record and something else names it.
    counts: bool


@dataclass(slots=True)
class StepRecords:
    """One step's hub logs, result and readable traces, by seat: the one place that
    says what a seat did in it."""

    lifecycle: Mapping[str, Any]
    #: What `usage.json` counted of each seat it names, None for no number.
    usage: Mapping[str, TeamUsageSummary | None]
    result: Mapping[str, Any] | None
    #: The turns of each seat's trace, None where it does not say.
    traced: Mapping[str, int | None]
    #: No default: without it a seat that only wrote or was written to passes for idle.
    messages: MessageLog
    lives: dict[str, Mapping[str, Any]] = field(init=False)
    named: dict[str, Mapping[str, Any]] = field(init=False)

    def __post_init__(self) -> None:
        """Sort each document by seat."""
        self.lives = seat_map(self.lifecycle.get("seats"))
        self.named = result_team_seats(self.result)

    def holds(self, seat: str) -> bool:
        """Whether a hub log or the result has a record of *seat*."""
        return seat in self.lives or seat in self.usage or seat in self.named

    def activity(self, seat: str) -> SeatActivity:
        """What *seat* did in this step."""
        life, res = self.lives.get(seat, {}), self.named.get(seat, {})
        used, log = self.usage.get(seat) or TeamUsageSummary(), self.messages
        cnt = _int32(life.get("assignment_count"))
        cnt = _int32(res.get("assignment_count")) if cnt is None else cnt
        cnt = _int32(log.inbound.get(seat, 0)) if cnt is None and log.present else cnt
        n_steps = self.traced.get(seat)
        n_steps = _int32(res.get("steps")) if n_steps is None else n_steps
        called = seat in self.traced or bool(used.requests)
        active = bool(cnt or seat in log.senders or n_steps or called)
        startup_err = _text(life.get("startup_error"), res.get("startup_error"))
        ended = _text(self.lifecycle.get("ended"))
        has_hub = bool(self.lifecycle or log.present or self.traced)
        status = _classify(life, res, startup_err, ended, active, has_hub)
        recorded = bool(life or res)
        worked = recorded and _worked(life, res, status)
        # The hub can count tokens and no request.
        called = called or bool(used.n_input_tokens or used.n_output_tokens)
        counts = called or worked or (active and not recorded)
        return SeatActivity(status, active, cnt, n_steps, startup_err, worked, counts)


def seat_use(
    records: StepRecords, seat: str, did: SeatActivity, *, traced: bool, metered: bool
) -> tuple[ActivityState, str]:
    """Whether *seat* did any work in one step, and why. *traced* says it left a trace
    file, readable or not, and *metered* that the hub's call count was read."""
    life, res = records.lives.get(seat, {}), records.named.get(seat, {})
    calls = records.usage.get(seat) or TeamUsageSummary()
    exits = (life.get("exit"), res.get("exit"))
    exited = any(type(code) is int for code in exits)
    launched = _text(life.get("launch_utc")) is not None
    scripted = _text(life.get("cli"), res.get("cli")) == "script"
    work = {
        "requests": calls.requests,
        "tokens": calls.n_input_tokens or calls.n_output_tokens,
        "turns": did.n_steps,
        "sent_message": seat in records.messages.senders,
        "script_ran": scripted and launched and exited,
    }
    if found := [reason for reason, seen in work.items() if seen]:
        return "used", ",".join(found)
    idle = {
        "not_started": any(map(is_unstarted_exit, exits)),
        "startup_failed": did.status == "startup_failed",
        "unassigned": did.status == "unassigned"
        or life.get("assigned", res.get("assigned")) is False,
    }
    # A seat that ran could have called a model or been given work; one that never
    # did needs only the launcher's word and a silent message log.
    ran = launched or (exited and did.status != "startup_failed")
    doubts = {
        "no_lifecycle": not records.lives,
        "unfinished_log": seat not in records.lives
        and _text(records.lifecycle.get("ended")) is None,
        "no_messages": not records.messages.present,
        "trace_without_turns": traced,
        "no_usage": ran and not metered,
        "was_assigned": ran and bool(did.assignment_count),
    }
    # The first is the launcher's own word; a status can follow from it.
    reasons = [reason for reason, seen in idle.items() if seen][:1]
    against = [reason for reason, seen in doubts.items() if seen]
    if reasons and not against:
        return "not_used", ",".join(reasons)
    return "unknown", ",".join([*reasons, *against]) or "no_work_recorded"


def _merged_use(
    rows: Sequence[TeamMemberEvidence], whole: bool
) -> tuple[ActivityState, str]:
    """A seat's use over a trial's steps: any work is use, and only a *whole* record of
    idle steps is none."""
    states = {row.activity_state for row in rows}
    state: ActivityState = (
        "used"
        if "used" in states
        else "not_used"
        if whole and states == {"not_used"}
        else "unknown"
    )
    deciding = [row for row in rows if row.activity_state == state] or rows
    reasons = [r for row in deciding for r in row.activity_provenance.split(",")]
    if state == "unknown" and not whole:
        reasons.append("missing_step")
    return state, ",".join(dict.fromkeys(reasons))


def _first_launch(step: TaskPath, root: TaskPath) -> str:
    """`first_launch` of a step's folder."""
    read = _read_json(step / "agent" / "hub" / "lifecycle.json", root)
    return first_launch(read[0] if read else None)


def first_launch(lifecycle: object) -> str:
    """When a step's first seat started, which orders steps no result names."""
    document = lifecycle if isinstance(lifecycle, Mapping) else {}
    seats = seat_map(document.get("seats")).values()
    return min(
        (at for seat in seats if (at := _text(seat.get("launch_utc")))), default=""
    )


def _total(rows: Sequence[Any], field: str) -> Any:
    """Add up *field*, or None when a step that worked lacks it."""
    values = [
        value
        for row in rows
        if (value := getattr(row, field)) is not None
        or getattr(row, "lifecycle_status", None) not in NEVER_WORKED
    ]
    return None if not values or None in values else sum(values)


def _merge_member(
    rows: Sequence[TeamMemberEvidence], whole: bool
) -> TeamMemberEvidence:
    """One seat's row for the whole trial, from its rows in step order; *whole* says
    that every step has one."""

    def last(field: str) -> Any:
        """The latest known value, one from a step with a trace before any other."""
        values = [
            getattr(row, field)
            for row in sorted(rows, key=lambda row: row.trajectory_path is not None)
        ]
        return next((value for value in reversed(values) if value is not None), None)

    assigned = {row.assigned for row in rows}
    merged_labels: dict[str, str] = {}
    for row in rows:
        merged_labels.update(normalize_member_labels(row.labels))
    return TeamMemberEvidence(
        rows[0].seat_name,
        last("role"),
        rows[0].planned_cli,
        rows[0].planned_model,
        rows[0].planned_reasoning,
        last("observed_cli"),
        last("observed_model"),
        last("observed_version"),
        _levels(*(row.observed_reasoning for row in rows)),
        min((row.lifecycle_status for row in rows), key=_WORST_FIRST.index),
        True if True in assigned else None if None in assigned else False,
        _int32(_total(rows, "assignment_count")),
        next((row.startup_error for row in rows if row.startup_error), None),
        last("trajectory_path"),
        _int32(_total(rows, "n_steps")),
        _count(_total(rows, "n_input_tokens")),
        _count(_total(rows, "n_cache_tokens")),
        _count(_total(rows, "n_output_tokens")),
        _total(rows, "cost_usd"),
        _int32(_total(rows, "unpriced_requests")),
        last("trace_digest"),
        MappingProxyType(merged_labels),
        *_merged_use(rows, whole),
    )


def _merge_steps(steps: Sequence[TeamEvidence], expected: int) -> TeamEvidence:
    """One team's evidence for the whole trial, from its steps in order, of the
    *expected* number that ran an agent."""
    seats: dict[str, list[TeamMemberEvidence]] = {}
    for step in steps:
        for member in step.members:
            seats.setdefault(member.seat_name, []).append(member)
    # Review finding shown invalid: no usage file repeats an earlier step's calls.
    # PlainTeam writes none; TeamAgent, which does, closes its hub after one step.
    usage = [step.usage or TeamUsageSummary() for step in steps]
    # A step without usage had no seat that worked, so it has no tokens to miss.
    worked = [step.usage for step in steps if step.usage]
    return TeamEvidence(
        members=tuple(
            _merge_member(seats[seat], len(seats[seat]) >= expected)
            for seat in sorted(seats)
        ),
        usage=TeamUsageSummary(
            *_added_tokens(worked),
            _total(usage, "cost_usd"),
            _int32(_total(usage, "unpriced_requests")),
            _int32(_total(usage, "requests")),
            covers_trial=all(part.covers_trial for part in usage),
            counts_tokens=all(part.counts_tokens for part in worked),
            counts_cached=all(part.counts_cached for part in worked),
            untraced_seats=sum(part.untraced_seats for part in usage),
        )
        if worked
        else None,
        has_artifact_evidence=any(step.has_artifact_evidence for step in steps),
    )


def parse_team_evidence(
    trial_dir: TaskPath | None,
    result_payload: Mapping[str, Any] | None = None,
    *,
    planned_seats: Mapping[str, PlannedSeatSpec] | None = None,
    logged: Mapping[TaskPath, Collection[str]] | None = None,
) -> TeamEvidence:
    """Parse a trial's team files and result metadata, over every step that ran a team;
    *logged* has the levels that each seat folder's own session log states."""
    records = step_records(result_payload)
    # Harbor moves `agent/` into the step's folder when each step ends.
    folders: dict[str, TaskPath] = {}
    launched: dict[str, str] = {}
    if trial_dir is not None:
        folders = {f.name: f for f in _folders(trial_dir / STEPS_DIR, trial_dir)}
        launched = {
            name: _first_launch(folder, trial_dir)
            for name, folder in folders.items()
            if name not in records
        }
    steps: list[TeamEvidence] = []
    seen: int | None = None
    for name in (*records, *sorted(launched, key=launched.__getitem__)):
        record = records.get(name)
        step, seen = _parse_agent_folder(
            trial_dir if name in folders else None,
            f"{STEPS_DIR}/{name}/agent",
            record,
            planned_seats,
            seen,
            logged or {},
        )
        if step.has_artifact_evidence or step.usage or result_team_seats(record):
            steps.append(step)
    if steps:
        # A step with no usable name is in no record, so the count is the result's own.
        listed = (result_payload or {}).get("step_results")
        ran = [
            step
            for step in steps_with_agent(listed if isinstance(listed, list) else ())
            if isinstance(step, Mapping)
            and (step.get("agent_result") or step.get("agent_execution"))
        ]
        return _merge_steps(steps, max(len(ran), len(steps)))
    whole, _ = _parse_agent_folder(
        trial_dir, "agent", result_payload, planned_seats, None, logged or {}
    )
    return whole


@dataclass(frozen=True, slots=True)
class TeamInventorySignals:
    """Raw seat exit values and whether hub or result metadata named any seat."""

    raw_exits: Mapping[str, tuple[object, ...]]
    has_explicit_roster: bool


def team_inventory_signals(
    trial_dir: TaskPath | None, result_payload: Mapping[str, Any] | None = None
) -> TeamInventorySignals:
    """Read raw seat exits and explicit roster presence without bare traces."""
    exits: dict[str, list[object]] = {}
    has_roster = False

    def record(seats: Mapping[str, Mapping[str, Any]]) -> None:
        """Collect explicit seat-roster presence and every raw exit value per seat."""
        nonlocal has_roster
        if seats:
            has_roster = True
        for name, entry in seats.items():
            if "exit" in entry and entry["exit"] is not None:
                exits.setdefault(name, []).append(entry["exit"])

    def scan_agent_hub(folder: str) -> None:
        """Read confined hub lifecycle and usage seat maps for one agent folder."""
        nonlocal has_roster
        if trial_dir is None or _is_linked(trial_dir, trial_dir):
            return
        hub = trial_dir / folder / "hub"
        ld = _read_json(hub / "lifecycle.json", trial_dir)
        if ld and isinstance(ld[0], Mapping):
            record(seat_map(ld[0].get("seats")))
        ud = _read_json(hub / "usage.json", trial_dir)
        if ud and isinstance(ud[0], Mapping) and seat_map(ud[0].get("agents")):
            has_roster = True

    def scan_payload(payload: Mapping[str, Any] | None) -> None:
        """Scan top-level and stepped `team.seats` on a result mapping."""
        if not isinstance(payload, Mapping):
            return
        record(result_team_seats(payload))
        for step_rec in step_records(payload).values():
            record(result_team_seats(step_rec))

    scan_payload(result_payload)
    if trial_dir is not None and not _is_linked(trial_dir, trial_dir):
        disk_res = _read_json(trial_dir / "result.json", trial_dir)
        if disk_res and isinstance(disk_res[0], Mapping):
            scan_payload(disk_res[0])
        scan_agent_hub("agent")
        for step_dir in _folders(trial_dir / STEPS_DIR, trial_dir):
            scan_agent_hub(f"{STEPS_DIR}/{step_dir.name}/agent")
    return TeamInventorySignals(
        raw_exits={name: tuple(vals) for name, vals in exits.items()},
        has_explicit_roster=has_roster,
    )


def _parse_agent_folder(
    trial_dir: TaskPath | None,
    folder: str,
    result_payload: Mapping[str, Any] | None,
    planned_seats: Mapping[str, PlannedSeatSpec] | None,
    seen: int | None,
    logged: Mapping[TaskPath, Collection[str]],
) -> tuple[TeamEvidence, int | None]:
    """Parse one `agent/` folder's hub lifecycle/usage/messages and seat traces with
    its own result metadata, and return the last message number read."""
    life_doc: Mapping[str, Any] = {}
    usage_doc: Mapping[str, Any] = {}
    messages = MessageLog()
    trajs: dict[str, TaskPath] = {}
    if trial_dir is not None and not _is_linked(trial_dir, trial_dir):
        agent = trial_dir / folder
        hub = agent / "hub"
        ld = _read_json(hub / "lifecycle.json", trial_dir)
        ud = _read_json(hub / "usage.json", trial_dir)
        life_doc = ld[0] if ld and isinstance(ld[0], Mapping) else {}
        usage_doc = ud[0] if ud and isinstance(ud[0], Mapping) else {}
        if md := _read_json(hub / "messages.json", trial_dir):
            messages, seen = parse_messages(md[0], seen)
        trajs = _discover_trajectories(agent, trial_dir)
    traj_facts = {
        seat: facts
        for seat, path in trajs.items()
        if trial_dir is not None and (facts := _trajectory_facts(path, trial_dir))
    }
    turns = {seat: facts["steps"] for seat, facts in traj_facts.items()}
    usage = {s: parse_usage(e) for s, e in seat_map(usage_doc.get("agents")).items()}
    records = StepRecords(life_doc, usage, result_payload, turns, messages)
    usage_map = {seat: used for seat, used in usage.items() if used}
    life_seats, res_seats = records.lives, records.named
    planned = {n: s for k, s in (planned_seats or {}).items() if (n := _text(k))}
    members: list[TeamMemberEvidence] = []
    worked: set[str] = set()
    for seat in sorted({*planned, *life_seats, *usage_map, *res_seats, *traj_facts}):
        plan = planned.get(seat) or PlannedSeatSpec()
        life = life_seats.get(seat, {})
        res = res_seats.get(seat, {})
        us = usage_map.get(seat) or TeamUsageSummary()
        t = traj_facts.get(seat)
        raw_asgn = life.get("assigned", res.get("assigned"))
        did = records.activity(seat)
        status, active, cnt = did.status, did.active, did.assignment_count
        if did.worked:
            worked.add(seat)
        if isinstance(raw_asgn, bool):
            assigned: bool | None = raw_asgn
        elif status == "unassigned" or (status == "startup_failed" and not active):
            assigned = False
        else:
            assigned = True if active else (False if messages.present else None)
        cnt = 0 if status == "unassigned" and cnt is None else cnt
        tf = t or {}
        cost, unpriced = seat_recorded_cost(tf, us)
        use = seat_use(
            records, seat, did, traced=seat in trajs, metered="agents" in usage_doc
        )
        raw_ver = _text(tf.get("ver"), life.get("version"), res.get("version"))
        obs_ver = v if raw_ver and len(v := bare_version(raw_ver)) <= 64 else None
        # The CLI's own word, then what its launcher passed on. A log needs its trace,
        # which names the CLI that the log is read by.
        said = LEVEL_SEPARATOR.join(logged.get(trajs[seat].parent, ())) if t else None
        labels = MappingProxyType(
            {
                **normalize_member_labels(res.get("labels")),
                **normalize_member_labels(life.get("labels")),
                **normalize_member_labels(plan.labels),
            }
        )
        members.append(
            TeamMemberEvidence(
                seat,
                _text(plan.role, life.get("role"), res.get("role")),
                plan.cli,
                plan.model,
                plan.reasoning,
                _text(tf.get("cli"), life.get("cli"), res.get("cli")),
                _text(tf.get("model"), life.get("model"), res.get("model")),
                obs_ver,
                tf.get("effort") or said or _effort(life) or _effort(res),
                status,
                assigned,
                cnt,
                did.startup_error,
                f"{folder}/{seat}/trajectory.json" if t else None,
                did.n_steps,
                *seat_tokens(tf, us),
                cost,
                unpriced,
                tf.get("digest"),
                labels,
                *use,
            )
        )
    total_usage = parse_usage(usage_doc.get("total"))
    # The hub counts a call it refused for want of a seat's token under `(unknown)`.
    called = {
        seat
        for seat, usage in usage_map.items()
        if usage.requests and SEAT_PATH.fullmatch(f"agent/{seat}/trajectory.json")
    }
    declared = {seat for seat, res in res_seats.items() if res.get("trajectory")}
    untraced = (called | worked) - trajs.keys() - declared
    with_tokens = {
        m.seat_name for m in members if m.n_input_tokens or m.n_output_tokens
    }
    counted = called | worked | trajs.keys() | with_tokens
    if total_usage is None and counted:
        total_usage = TeamUsageSummary()
    if total_usage is not None:
        every_seat = bool(total_usage.requests and called) and (
            worked | trajs.keys() <= called
        )
        rows = [member for member in members if member.seat_name in counted]
        # A trace nothing could read may belong to a seat that has no row.
        counts_tokens = 0 < len(rows) == len(counted) and all(
            None not in (row.n_input_tokens, row.n_output_tokens) for row in rows
        )
        # Review finding shown invalid: the hub's total is no fallback without rows. It
        # adds up the same file's `agents`, so it has no tokens where they have none.
        n_in, n_cache, n_out = _added_tokens(rows)
        total_usage = replace(
            total_usage,
            n_input_tokens=n_in,
            n_cache_tokens=n_cache,
            n_output_tokens=n_out,
            covers_trial=every_seat
            and total_usage.cost_usd is not None
            and total_usage.unpriced_requests == 0,
            counts_tokens=counts_tokens,
            counts_cached=counts_tokens
            and all(row.n_cache_tokens is not None for row in rows),
            untraced_seats=len(untraced),
        )
    has_artifact_evidence = bool(
        life_seats or usage_map or messages.present or traj_facts
    )
    return TeamEvidence(
        members=tuple(members),
        usage=total_usage,
        has_artifact_evidence=has_artifact_evidence,
    ), seen


def merge_team_member_evidence(
    observed: Sequence[TeamMemberEvidence],
    *,
    planned_seats: Mapping[str, PlannedSeatSpec] | None = None,
    result_payload: Mapping[str, Any] | None = None,
) -> tuple[TeamMemberEvidence, ...]:
    """Merge observed seat records with frozen planned seats, adding unassigned ones."""
    if not observed and result_payload is not None:
        return parse_team_evidence(
            None, result_payload, planned_seats=planned_seats
        ).members
    by_seat = {m.seat_name: m for m in observed}
    for raw_name, spec in (planned_seats or {}).items():
        if (seat := _text(raw_name)) is None:
            continue
        cur = by_seat.get(seat)
        planned_labels = normalize_member_labels(spec.labels)
        by_seat[seat] = (
            TeamMemberEvidence(
                seat,
                spec.role,
                spec.cli,
                spec.model,
                spec.reasoning,
                lifecycle_status="unassigned",
                assigned=False,
                assignment_count=0,
                labels=MappingProxyType(planned_labels),
            )
            if cur is None
            else replace(
                cur,
                role=spec.role or cur.role,
                planned_cli=spec.cli or cur.planned_cli,
                planned_model=spec.model or cur.planned_model,
                planned_reasoning=spec.reasoning or cur.planned_reasoning,
                labels=MappingProxyType(
                    {**normalize_member_labels(cur.labels), **planned_labels}
                ),
            )
        )
    return tuple(by_seat[name] for name in sorted(by_seat))
