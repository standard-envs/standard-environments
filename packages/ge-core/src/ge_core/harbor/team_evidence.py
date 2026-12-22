"""Pure confined parser for hosted team-harness hub logs and seat traces."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from ge_cli_core.harbor.safe_read import (
    MAX_INGEST_JSON_BYTES,
    ConfinedReadRefusedError,
    open_confined_bytes,
)
from ge_cli_core.team import SEAT_PATH
from ge_core.harbor.harness_releases import bare_version
from ge_core.harbor.trajectory_metrics import metric_number, trajectory_metrics
from ge_core.task_tree import ManifestPath, TaskPath

LifecycleStatus = Literal[
    "completed", "unassigned", "startup_failed", "errored", "timed_out", "unknown"
]
LIFECYCLE_STATUSES: frozenset[str] = frozenset(
    {"completed", "unassigned", "startup_failed", "errored", "timed_out", "unknown"}
)
_CLEAN_ENDINGS = frozenset({"all finished", "orchestrator finished"})
_TIMEOUT_ENDINGS = frozenset({"timeout", "timed_out"})


@dataclass(frozen=True, slots=True)
class PlannedSeatSpec:
    """Planned per-seat configuration from a frozen team lineup or workflow."""

    role: str | None = None
    cli: str | None = None
    model: str | None = None
    reasoning: str | None = None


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


@dataclass(frozen=True, slots=True)
class TeamUsageSummary:
    """Trial-wide usage parsed from `agent/hub/usage.json` under Harbor semantics."""

    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    unpriced_requests: int | None = None
    requests: int | None = None


@dataclass(frozen=True, slots=True)
class TeamEvidence:
    """All structured per-seat records and hub usage extracted from one trial."""

    members: tuple[TeamMemberEvidence, ...] = ()
    usage: TeamUsageSummary | None = None


def _text(*values: object) -> str | None:
    """Return the first stripped non-empty string among *values*, else None."""
    for v in values:
        if isinstance(v, str) and (s := v.strip()):
            return s
    return None


def _count(v: object) -> int | None:
    """Return a non-negative integer count within signed 64-bit bounds, else None."""
    n = metric_number(v, count=True)
    return n if isinstance(n, int) else None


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
    except (OSError, ConfinedReadRefusedError, ValueError, RecursionError):
        return None


def _discover_trajectories(trial_dir: TaskPath) -> dict[str, TaskPath]:
    """Find confined `agent/<seat>/trajectory.json` files without following symlinks."""
    root = trial_dir / "agent"
    if _is_linked(root, trial_dir):
        return {}
    dirs: list[TaskPath]
    if isinstance(root, ManifestPath):
        dirs = (
            [e for e in root.iterdir_unordered() if e.is_dir()] if root.is_dir() else []
        )
    else:
        assert isinstance(root, Path)
        try:
            with os.scandir(root) as it:
                dirs = [
                    root / d.name
                    for d in it
                    if not d.is_symlink() and d.is_dir(follow_symlinks=False)
                ]
        except OSError:
            return {}
    found: dict[str, TaskPath] = {}
    for d in sorted(dirs):
        p = d / "trajectory.json"
        if (
            SEAT_PATH.fullmatch(f"agent/{d.name}/trajectory.json")
            and not (isinstance(p, Path) and p.is_symlink())
            and p.is_file()
        ):
            found[d.name] = p
    return found


def _parse_usage(entry: object) -> TeamUsageSummary | None:
    """Convert one `usage.json` total or agent entry into Harbor token semantics."""
    if not isinstance(entry, Mapping):
        return None
    reqs = _count(entry.get("requests"))
    unpriced = _count(entry.get("unpriced"))
    raw = metric_number(entry.get("usd"))
    usd = float(raw) if raw is not None else None
    # All-unpriced requests with 0 USD mean no priced spend, never $0.00.
    cost = (
        None if reqs and unpriced is not None and unpriced >= reqs and not usd else usd
    )
    tok = entry.get("tokens")
    n_in = n_cache = n_out = None
    if isinstance(tok, Mapping):
        n_cache, n_out = _count(tok.get("cache_read")), _count(tok.get("output"))
        keys = ("input", "cache_read", "cache_write", "cache_write_1h")
        parts = [p for k in keys if (p := _count(tok.get(k))) is not None]
        n_in = _count(sum(parts)) if parts else None
    vals = (n_in, n_cache, n_out, cost, unpriced, reqs)
    return None if all(v is None for v in vals) else TeamUsageSummary(*vals)


def _parse_messages(raw: object) -> tuple[dict[str, int], set[str], bool]:
    """Return `(direct_inbound_counts, senders, present)` from `messages.json`."""
    items = raw.get("messages") if isinstance(raw, Mapping) else raw
    if not isinstance(items, list):
        return {}, set(), False
    inbound: dict[str, int] = {}
    senders: set[str] = set()
    for msg in items:
        if not isinstance(msg, Mapping):
            continue
        if sender := _text(msg.get("from")):
            senders.add(sender)
        if isinstance(to := msg.get("to"), list):
            for rec in to:
                if (seat := _text(rec)) and seat != sender:
                    inbound[seat] = inbound.get(seat, 0) + 1
    return inbound, senders, True


def _classify(
    life: Mapping[str, Any],
    res: Mapping[str, Any],
    *,
    startup_err: str | None,
    ended: str | None,
    active: bool,
) -> LifecycleStatus:
    """Classify one seat's lifecycle status without conflating unassigned and failed."""
    exp = _text(life.get("status"), res.get("status"))
    exp = exp if exp in LIFECYCLE_STATUSES else None
    if startup_err is not None or exp == "startup_failed":
        return "startup_failed"
    if exp == "unassigned":
        return "unassigned"
    if exp == "timed_out":
        return "timed_out"
    raw_exit = life.get("exit") if "exit" in life else res.get("exit")
    code = raw_exit if type(raw_exit) is int else None
    seat_err = _text(life.get("error"), res.get("error"))
    if exp == "errored" or seat_err or (code is not None and code != 0):
        return "errored"
    launched = _text(life.get("launch_utc"))
    if launched is None and code is None and not active:
        return "unassigned"
    if exp == "completed" or code == 0:
        return "completed"
    if launched is not None and code is None:
        if life.get("stop_checked") is True and ended in _CLEAN_ENDINGS:
            return "completed"
        if ended in _TIMEOUT_ENDINGS:
            return "timed_out"
    return "unknown"


def _trajectory_facts(path: TaskPath, root: TaskPath) -> dict[str, Any] | None:
    """Extract bounded identity, step count, metrics, and digest from one seat trace."""
    loaded = _read_json(path, root)
    if loaded is None or not isinstance(loaded[0], Mapping):
        return None
    doc, raw = loaded
    agent = doc.get("agent") if isinstance(doc.get("agent"), Mapping) else {}
    final = doc.get("final_metrics")
    final_map = final if isinstance(final, Mapping) else {}
    n_steps = _count(final_map.get("total_steps"))
    if n_steps is None and isinstance(steps := doc.get("steps"), list):
        n_steps = len(steps)
    m = trajectory_metrics(doc)
    raw_usd = metric_number(m.get("total_cost_usd"))
    return {
        "cli": _text(agent.get("name")),
        "model": _text(agent.get("model_name")),
        "ver": _text(agent.get("version")),
        "steps": n_steps,
        "in": _count(m.get("total_prompt_tokens")),
        "cache": _count(m.get("total_cached_tokens")),
        "out": _count(m.get("total_completion_tokens")),
        "usd": float(raw_usd) if raw_usd is not None else None,
        "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
    }


def _seat_map(raw: object) -> dict[str, Mapping[str, Any]]:
    """Filter a JSON mapping into non-empty seat names mapped to objects."""
    if not isinstance(raw, Mapping):
        return {}
    return {n: e for k, e in raw.items() if (n := _text(k)) and isinstance(e, Mapping)}


def parse_team_evidence(
    trial_dir: TaskPath | None,
    result_payload: Mapping[str, Any] | None = None,
    *,
    planned_seats: Mapping[str, PlannedSeatSpec] | None = None,
) -> TeamEvidence:
    """Parse hub lifecycle/usage/messages, seat traces, and result metadata."""
    life_doc: Mapping[str, Any] = {}
    usage_doc: Mapping[str, Any] = {}
    inbound: dict[str, int] = {}
    senders: set[str] = set()
    msg_present = False
    trajs: dict[str, TaskPath] = {}
    if trial_dir is not None and not _is_linked(trial_dir, trial_dir):
        hub = trial_dir / "agent" / "hub"
        ld = _read_json(hub / "lifecycle.json", trial_dir)
        life_doc = ld[0] if ld and isinstance(ld[0], Mapping) else {}
        ud = _read_json(hub / "usage.json", trial_dir)
        usage_doc = ud[0] if ud and isinstance(ud[0], Mapping) else {}
        if md := _read_json(hub / "messages.json", trial_dir):
            inbound, senders, msg_present = _parse_messages(md[0])
        trajs = _discover_trajectories(trial_dir)

    ended = _text(life_doc.get("ended"))
    life_seats = _seat_map(life_doc.get("seats"))
    agents_raw = _seat_map(usage_doc.get("agents"))
    usage_map = {s: u for s, e in agents_raw.items() if (u := _parse_usage(e))}
    ar = (
        result_payload.get("agent_result")
        if isinstance(result_payload, Mapping)
        else None
    )
    meta = ar.get("metadata") if isinstance(ar, Mapping) else None
    team = meta.get("team") if isinstance(meta, Mapping) else None
    res_seats = _seat_map(team.get("seats") if isinstance(team, Mapping) else None)
    planned = {n: s for k, s in (planned_seats or {}).items() if (n := _text(k))}
    names = sorted(
        set(planned) | set(life_seats) | set(usage_map) | set(res_seats) | set(trajs)
    )
    members: list[TeamMemberEvidence] = []
    for seat in names:
        plan = planned.get(seat)
        life = life_seats.get(seat, {})
        res = res_seats.get(seat, {})
        u = usage_map.get(seat)
        t = (
            _trajectory_facts(trajs[seat], trial_dir)
            if seat in trajs and trial_dir is not None
            else None
        )
        startup_err = _text(life.get("startup_error"), res.get("startup_error"))
        raw_asgn = life.get("assigned", res.get("assigned"))
        exp_asgn = raw_asgn if isinstance(raw_asgn, bool) else None
        cnt = _count(life.get("assignment_count"))
        if cnt is None:
            cnt = _count(res.get("assignment_count"))
        if cnt is None and msg_present:
            cnt = inbound.get(seat, 0)
        n_steps = (
            t["steps"] if t and t["steps"] is not None else _count(res.get("steps"))
        )
        has_reqs = bool(u and (u.requests or 0) > 0)
        active = bool(
            (cnt or 0) > 0 or seat in senders or (n_steps or 0) > 0 or has_reqs or t
        )
        status = _classify(
            life, res, startup_err=startup_err, ended=ended, active=active
        )
        if exp_asgn is not None:
            assigned: bool | None = exp_asgn
        elif status in ("unassigned", "startup_failed"):
            assigned = False
        else:
            assigned = True if active else (False if msg_present else None)
        if status == "unassigned" and cnt is None:
            cnt = 0
        tf = t or {}
        raw_ver = _text(tf.get("ver"), life.get("version"), res.get("version"))
        obs_ver = bare_version(raw_ver) if raw_ver else None
        obs_ver = obs_ver if obs_ver and len(obs_ver) <= 64 else None
        p_role = plan.role if plan else None
        p_reas = plan.reasoning if plan else None
        members.append(
            TeamMemberEvidence(
                seat_name=seat,
                role=_text(p_role, life.get("role"), res.get("role")),
                planned_cli=plan.cli if plan else None,
                planned_model=plan.model if plan else None,
                planned_reasoning=_text(
                    p_reas,
                    life.get("reasoning"),
                    res.get("reasoning"),
                    res.get("effort"),
                ),
                observed_cli=_text(tf.get("cli"), life.get("cli"), res.get("cli")),
                observed_model=_text(
                    tf.get("model"), life.get("model"), res.get("model")
                ),
                observed_version=obs_ver,
                lifecycle_status=status,
                assigned=assigned,
                assignment_count=cnt,
                startup_error=startup_err,
                trajectory_path=f"agent/{seat}/trajectory.json" if t else None,
                n_steps=n_steps,
                n_input_tokens=u.n_input_tokens if u else tf.get("in"),
                n_cache_tokens=u.n_cache_tokens if u else tf.get("cache"),
                n_output_tokens=u.n_output_tokens if u else tf.get("out"),
                cost_usd=u.cost_usd if u else tf.get("usd"),
                unpriced_requests=u.unpriced_requests if u else None,
                trace_digest=tf.get("digest"),
            )
        )
    return TeamEvidence(
        members=tuple(members), usage=_parse_usage(usage_doc.get("total"))
    )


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
        if cur is None:
            by_seat[seat] = TeamMemberEvidence(
                seat_name=seat,
                role=spec.role,
                planned_cli=spec.cli,
                planned_model=spec.model,
                planned_reasoning=spec.reasoning,
                lifecycle_status="unassigned",
                assigned=False,
                assignment_count=0,
            )
        else:
            by_seat[seat] = replace(
                cur,
                role=spec.role or cur.role,
                planned_cli=spec.cli or cur.planned_cli,
                planned_model=spec.model or cur.planned_model,
                planned_reasoning=spec.reasoning or cur.planned_reasoning,
            )
    return tuple(by_seat[name] for name in sorted(by_seat))
