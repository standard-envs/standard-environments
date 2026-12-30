"""Rows of a trial's seats and steps, from its traces, call logs and sessions."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ge_api.services.actor_metrics import (
    _TOKENS,
    ActorPass,
    _cache_writes,
    _document_figures,
    _identity,
    _or_harness,
    _own_cost,
    _Part,
)
from ge_api.services.agent_files import list_agent_files, read_agent_files
from ge_api.services.metric_registry import _seconds
from ge_api.services.retained_agent_metadata import _MAX_RETAINED_STEP_ENTRIES
from ge_api.services.seat_cost import Route, SeatCall, SeatCostSummary, seat_cost
from ge_api.services.session_ttft import SESSION_FILE, pool_calls, seat_session_calls
from ge_api.services.team_hub import logged_calls
from ge_api.services.trace_metrics import (
    _COUNT_MAPS,
    MAX_METRIC_FOLD_BYTES,
    check_projection_limits,
    measurement,
)
from ge_api.services.trace_outline import mapping
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.harbor.provider_support import seat_harnesses
from ge_core.harbor.team_evidence import result_team_seats
from ge_core.harbor.trajectory_metrics import (
    harness_estimate_total,
    metric_number,
    metric_sum,
)
from ge_core.storage_stream import TooLarge

#: The files listed: a hub's logs, of which the calls alone are read, and the sessions
#: of a seat's folder, or of a lone agent's.
_FILES = re.compile(
    rf"hub/(?:lifecycle|usage|model_calls)\.json|(?:[^/]+/)?(?:{SESSION_FILE})"
)
#: What pricing a logged call counts as: 87 us with the bundled list, where 1 KiB of a
#: session takes 76 us (2026-12-29).
READ_CALL_BYTES = 1024
#: Every map of counts that a document keeps.
_MERGED_MAPS = (*_COUNT_MAPS, "tool_classes")


def _hub_call(row: Mapping[str, Any], route: Route | None) -> SeatCall | None:
    """One row of a hub's log; None for one that bills nothing: a listing names no
    model, and a refused call has an error status. Its `provider` is a protocol."""
    # Review finding (count refused calls, or a price passes for all of them) shown
    # invalid: a refused call bills nothing, so the price of the others is the whole.
    model, status = row.get("model"), metric_number(row.get("status"))
    if not isinstance(model, str) or not model or (status or 200) >= 400:
        return None
    tokens = row.get("tokens")
    if isinstance(tokens, str):
        try:
            tokens = json.loads(tokens)
        except (ValueError, RecursionError):
            tokens = None
    names = ("input", "output", "cache_read", "cache_write", "cache_write_1h")
    counts = [metric_number(mapping(tokens).get(name), count=True) for name in names]
    fresh, output, read, write, hour = (None if n is None else int(n) for n in counts)
    own = metric_number(row.get("usd"))
    usd = None if own is None else float(own)
    vendor = _identity(model, None, route)
    return SeatCall(*vendor, fresh, output, read, write, hour or 0, usd)


def _of_calls(cost: SeatCostSummary, total: int) -> SeatCostSummary:
    """*cost* of *total* calls: no whole amount when that is more than it read."""
    if total <= cost.total_calls:
        return cost
    return replace(cost, measured_usd=None, estimated_usd=None, total_calls=total)


def _add_costs(costs: Sequence[SeatCostSummary]) -> SeatCostSummary:
    """Several costs as one: a whole amount only when each has one, and measured only
    when each is."""

    def added(values: list[float | None]) -> float | None:
        """The sum of *values*, or None when one is unknown."""
        known = [value for value in values if value is not None]
        total = metric_sum(known) if len(known) == len(values) else None
        return None if total is None else float(total)

    measured = added([cost.measured_usd for cost in costs])
    whole = added(
        [
            cost.estimated_usd if cost.measured_usd is None else cost.measured_usd
            for cost in costs
        ]
    )
    known = [cost for cost in costs if cost.known_subtotal_usd is not None]
    sources = {source for cost in known for source in cost.cost_source.split("+")}
    return SeatCostSummary(
        measured,
        whole if measured is None else None,
        added([cost.known_subtotal_usd for cost in known]),
        sum(cost.priced_calls for cost in costs),
        sum(cost.total_calls for cost in costs),
        "+".join(sorted(sources)) or "unpriced",
    )


def _total(parts: Collection[_Part]) -> _Part:
    """A seat over its steps, or a step over its seats: each figure needs every part."""
    figures: dict[str, Any] = {}
    for column in dict.fromkeys(name for part in parts for name in part.figures):
        values = [part.figures.get(column) for part in parts]
        known = [value for value in values if value is not None]
        figures[column] = metric_sum(known) if len(known) == len(values) else None
    # A part that made no call has no price to miss, and no first token: but its
    # session can be unread, or hold a call that its trace lacks.
    none, called, timed = seat_cost([]), [], []
    for part in parts:
        if made := part.cost != none or not part.counted:
            called.append(part)
        if made or part.timed is None or part.timed.calls:
            timed.append(part.timed if part.timed and part.timed.calls else None)
    return _Part(
        figures,
        _merged_document([part.document for part in parts]),
        _add_costs([part.cost for part in called]) if called else none,
        bool(parts) and all(part.counted for part in parts),
        timed=pool_calls(timed),
    )


def _merged_document(
    documents: Sequence[dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Several traces as one, without their turns; None when one is missing or together
    they pass the projection limits. A metric that one of them lacks is left out."""
    # Review finding (a partly read trace passes for a whole one): `ActorPass.observe`
    # keeps none that says it is partial.
    found = [document for document in documents if document is not None]
    if not found or len(found) < len(documents):
        return None
    metrics = {}
    for key, first in found[0]["metrics"].items():
        entries = [document["metrics"].get(key) for document in found]
        if None in entries:
            continue
        values = [e["value"] for e in entries if e["value"] is not None]
        metrics[key] = measurement(
            metric_sum(values),
            first["source"],
            sum(entry["covered"] for entry in entries),
            sum(entry["eligible"] for entry in entries),
        )
    maps: dict[str, Counter[str]] = {name: Counter() for name in _MERGED_MAPS}
    for document in found:
        for name, counts in maps.items():
            counts.update(document.get(name) or {})
    # A skill or server that several of them used is one.
    for name, used in (("skills_used", "skills"), ("mcp_servers_used", "mcp_servers")):
        known = all(d["metrics"][name]["value"] is not None for d in found)
        count = len(maps[used]) if known else None
        metrics[name] = measurement(count, covered=int(known))
    told = [document["trace_metadata"] for document in found]
    alike = len({(one["agent"], one["model"]) for one in told}) == 1
    merged = {
        "trace_status": "available",
        "metrics": metrics,
        **{name: dict(counts) for name, counts in maps.items()},
        "skill_reads": all(document["skill_reads"] for document in found),
        "trace_metadata": told[0] if alike else None,
    }
    try:
        check_projection_limits(merged)
    except TraceProjectionLimitExceeded:
        return None
    return merged


@dataclass(slots=True)
class PartReader:
    """Makes the parts of one trial's seats and steps from its traces and its files."""

    run: ActorPass
    resolved: ResolvedTrialArtifacts
    #: By step and folder: a seat's, "hub", or "" for a lone agent's.
    files: Mapping[tuple[str, str], list[str]]

    def parts(self, steps: Iterable[str]) -> dict[str, dict[str, _Part]]:
        """Each seat's part in each of *steps*. Every call log is read before any
        session, as it holds costs for the least reading."""
        logs = {step: self._calls(step) for step in steps}
        left = defaultdict(set)
        for step, folder in self.files:
            left[step].add(folder)
        parts = {}
        for step, calls in logs.items():
            seats = {*self.run.traces.get(step, {}), *left[step] - {"hub"}}
            # No log read here tells an idle seat from one that failed and left nothing,
            # so each is held unknown: STA-1839-D reads the hub's record of its seats.
            named = result_team_seats(self.run.steps.get(step))
            seats.update(
                m for m in self.run.members if "hub" in left[step] or m in named
            )
            parts[step] = {
                seat: self._seat(step, seat, calls) for seat in sorted(seats - {""})
            }
        return parts

    def _calls(self, step: str) -> dict[str, SeatCostSummary]:
        """What the calls logged by one step's hub, or the trial's own, cost each seat
        whose trace recorded no amount; none for a log that is not whole."""
        traces = self.run.traces.get(step, {})
        asked = {
            seat
            for seat in {*self.run.members, *traces} - {""}
            if (trace := traces.get(seat)) is None
            or trace.usage.get("total_cost_usd") is None
        }
        log = "hub/model_calls.json"
        if not asked or log not in self.files.get((step, "hub"), ()):
            return {}
        size, budget = MAX_METRIC_FOLD_BYTES, self.run.budget
        read = read_agent_files(self.resolved, step, [log], ("",), size, budget)
        # Review finding (keep the calls read before the budget ran out) shown invalid:
        # a part of the calls would pass for all of them.
        try:
            return self._logged(next(read)[0], asked)
        except (OSError, ValueError, RecursionError):
            return {}

    def _logged(self, log: bytes, asked: Collection[str]) -> dict[str, SeatCostSummary]:
        """What the calls of the *asked* seats cost, added up as each is read: a list of
        a million took 420 MB (2026-12-29)."""
        found: dict[str, SeatCostSummary] = {}
        for row in logged_calls(log):
            seat = row.get("agent")
            if not isinstance(seat, str) or seat not in asked:
                continue
            route = self.run.routes.get(seat)
            cost = found.setdefault(seat, seat_cost([]))
            if (call := _hub_call(row, route)) is not None:
                self.run.budget.take(READ_CALL_BYTES)
                one = seat_cost([call], prices=self.run.prices, route=route)
                found[seat] = _add_costs([cost, one]) if cost.total_calls else one
        return found

    def _seat(
        self, step: str, seat: str, calls: Mapping[str, SeatCostSummary]
    ) -> _Part:
        """One seat in one step, or in the trial's own folder, by its trace, its logged
        *calls* and its sessions."""
        trace = self.run.traces.get(step, {}).get(seat)
        document, usage = (trace.document, trace.usage) if trace else (None, {})
        cost = trace.cost if trace else seat_cost([])
        if seat in calls:
            # The log can miss a call that the seat's trace counted.
            cost = _of_calls(calls[seat], trace.answered if trace else 0)
        # Review finding (a trace that names no CLI hides the roster's) shown invalid:
        # Harbor's trajectory format requires `agent.name`.
        meta = mapping((document or {}).get("trace_metadata"))
        # With no trace a roster has the launcher's word for a CLI, as `claude`.
        launched = seat_harnesses(self.run.members.get(seat) or "")
        return _Part(
            {
                **_document_figures(document),
                **{column: usage.get(key) for column, key in _TOKENS.items()},
                "n_cache_write_tokens": _cache_writes(usage),
            },
            document,
            _or_harness(cost, usage),
            trace is not None or seat in calls,
            seat_session_calls(
                self.resolved,
                step,
                seat,
                self.files.get((step, seat), ()),
                meta.get("agent") or next(iter(launched), ""),
                meta.get("model"),
                self.run.budget,
            ),
        )

    def phase(self, step: str, seats: Mapping[str, _Part]) -> _Part:
        """One step: its seats added up, or its lone agent's trace, under Harbor's own
        tokens, cost and times. Seats run several models, so theirs has no TTFT."""
        record = self.run.steps.get(step, {})
        traces = self.run.traces.get(step, {})
        if team := bool(self.run.members or any(traces) or result_team_seats(record)):
            part = _total([*seats.values()])
            part.timed = None
        else:
            trace = traces.get("")
            document, usage = (trace.document, trace.usage) if trace else (None, {})
            model = mapping((document or {}).get("trace_metadata")).get("model")
            part = _Part(
                {
                    **_document_figures(document),
                    **{column: usage.get(key) for column, key in _TOKENS.items()},
                    "n_cache_write_tokens": _cache_writes(usage),
                },
                document,
                _or_harness(trace.cost if trace else seat_cost([]), usage),
                trace is not None,
                timed=seat_session_calls(
                    self.resolved,
                    step,
                    "",
                    self.files.get((step, ""), ()),
                    self.resolved.agent_name,
                    model,
                    self.run.budget,
                ),
            )
        result = mapping(record.get("agent_result"))
        for column in _TOKENS:
            if (count := metric_number(result.get(column), count=True)) is not None:
                part.figures[column] = int(count)
        usages = [
            {"metrics": trace.usage if trace else {}}
            for seat, trace in traces.items()
            if bool(seat) == team
        ]
        guess = harness_estimate_total(
            {"trajectories": usages, "total_trajectories": len(usages)}
        )
        # As `copied_harness_estimate_cost`: Harbor copies a CLI's own estimate too, and
        # an amount stays measured where no readable trace says that it is one.
        if (amount := metric_number(result.get("cost_usd"))) is not None:
            if guess is not None and math.isclose(amount, guess, rel_tol=1e-12):
                # A price for its calls is no part of what Harbor recorded.
                bare = replace(part.cost, measured_usd=None, estimated_usd=None)
                part.cost = _or_harness(bare, {"estimated_cost_usd": guess})
            else:
                part.cost = _own_cost(float(amount), part.cost.total_calls)
        ran, graded = mapping(record.get("agent_execution")), record.get("verifier")
        part.figures["agent_seconds"] = _seconds(ran)
        part.figures["wall_seconds"] = _seconds(
            {
                "started_at": ran.get("started_at"),
                "finished_at": mapping(graded).get("finished_at"),
            }
        )
        return part


def actor_rows(
    actors: ActorPass, resolved: ResolvedTrialArtifacts
) -> list[dict[str, Any]]:
    """Every row of the trial, from its traces and one listing of its call logs and
    sessions. Blocking."""
    # As the retained metrics do: 300,000 names in one import took 332 MB
    # (2026-12-29). The save then clears the rows of an earlier import.
    if max(len(actors.steps), len(actors.members)) > _MAX_RETAINED_STEP_ENTRIES:
        return []
    files: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
    listed: dict[str, list[str]] = {}
    try:
        listed = list_agent_files(resolved, _FILES, actors.budget)
    except TooLarge:
        # A listing cut short hides what a seat left, as too many steps do below.
        actors.paired = False
    for step, names in listed.items():
        seats = {"hub", *actors.members, *actors.traces.get(step, {})} - {""}
        for name in names:
            folder = name.partition("/")[0]
            files[(step, folder if folder in seats else "")].append(name)
    steps = list(dict.fromkeys([*actors.steps, *actors.traces, *(s for s, _ in files)]))
    steps = [step for step in steps if step]
    if len(steps) > _MAX_RETAINED_STEP_ENTRIES:
        # `current_actor_trials` counts the named ones alone.
        steps, actors.paired = list(actors.steps), False
    # `expect` took the room of those that left a trace.
    unnamed = [actors.traces.get(s, {}) for s in steps if s not in actors.steps]
    actors.charge(sum(m not in seats for seats in unnamed for m in actors.members))
    reader = PartReader(actors, resolved, files)
    parts = reader.parts(steps) if actors.paired else {}
    # As `parse_team_evidence`: the trial's own folder is read when no step has a seat.
    stepped = (
        not actors.paired
        or any(parts.values())
        or any(map(result_team_seats, actors.steps.values()))
    )
    whole = {} if stepped else reader.parts([""])[""]
    rows = [
        actors.row(step, seat, part)
        for step, seats in parts.items()
        for seat, part in seats.items()
    ]
    for step in steps:
        rows.append(actors.row(step, "", reader.phase(step, parts.get(step, {}))))
    found = {*whole, *(seat for seats in parts.values() for seat in seats)}
    # Folders of no stored seat are left out past the limit. Were stored ones too,
    # `current_actor_trials`, which sees no folder, would ask again each time.
    if len(found | {*actors.members}) > _MAX_RETAINED_STEP_ENTRIES:
        found = set()
    for seat in sorted(found | {*actors.members}):
        mine = [seats[seat] for seats in parts.values() if seat in seats]
        rows.append(actors.row("", seat, whole.get(seat) or _total(mine)))
    return rows
