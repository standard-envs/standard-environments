"""Rows of a trial's seats and steps, from its traces, hub logs and sessions."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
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
    _Trace,
)
from ge_api.services.agent_files import list_agent_files, read_agent_files
from ge_api.services.metric_registry import _seconds
from ge_api.services.retained_agent_metadata import _MAX_RETAINED_STEP_ENTRIES
from ge_api.services.seat_cost import Route, SeatCall, SeatCostSummary, seat_cost
from ge_api.services.session_ttft import SESSION_FILE, pool_calls, seat_session_calls
from ge_api.services.team_hub import HubSeat, hub_seats, hub_usage, logged_calls
from ge_api.services.trace_metrics import (
    _COUNT_MAPS,
    MAX_METRIC_FOLD_BYTES,
    check_projection_limits,
    measurement,
)
from ge_api.services.trace_outline import mapping
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded
from ge_api.services.trial_artifacts import (
    MAX_TRAJECTORY_STRUCTURE,
    ResolvedTrialArtifacts,
    trajectory_structure_budget,
)
from ge_core.harbor.provider_support import seat_harnesses
from ge_core.harbor.team_evidence import (
    MessageLog,
    StepRecords,
    first_launch,
    parse_messages,
    result_team_seats,
    seat_recorded_cost,
    seat_tokens,
)
from ge_core.harbor.trajectory_metrics import (
    harness_estimate_total,
    metric_number,
    metric_sum,
)
from ge_core.storage_stream import TooLarge

#: The hub logs and session files read of a seat's folder, or of a lone agent's.
_FILES = re.compile(
    rf"hub/(?:lifecycle|usage|messages|model_calls)\.json|(?:[^/]+/)?(?:{SESSION_FILE})"
)
#: What pricing a logged call counts as: 87 us with the bundled list, where 1 KiB of a
#: session takes 76 us (2026-12-29).
READ_CALL_BYTES = 1024
#: Every map of counts that a document keeps.
_MERGED_MAPS = (*_COUNT_MAPS, "tool_classes")


@dataclass(slots=True)
class _Hub:
    """One hub's logs, by seat."""

    seats: dict[str, HubSeat] = field(default_factory=dict)
    #: The rows logged for a seat, refused ones too, and what the others cost.
    calls: dict[str, tuple[int, SeatCostSummary]] = field(default_factory=dict)
    #: When its first seat started.
    began: str = ""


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
    """A seat over its steps, or a step over its seats: each figure needs every part
    that worked, and has nothing of one where a seat did not."""
    parts = [part for part in parts if part.worked]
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
        """Each seat's part in each of *steps*. Every hub is read before any session, as
        it holds times and costs for the least reading."""
        hubs = {step: self._hub(step) for step in steps}
        idle = self._idle(hubs)
        return {
            step: {
                seat: self._seat(
                    step, seat, hub, any(told.counts) and seat not in idle[step]
                )
                for seat, told in sorted(hub.seats.items())
            }
            for step, hub in hubs.items()
        }

    def _body(self, step: str, log: str) -> bytes | None:
        """The bytes of one of a hub's logs; None when it cannot be read."""
        size, budget = MAX_METRIC_FOLD_BYTES, self.run.budget
        read = read_agent_files(
            self.resolved, step, [f"hub/{log}.json"], ("",), size, budget
        )
        try:
            return next(read)[0]
        except (OSError, ValueError):
            return None

    def _log(self, step: str, log: str) -> Any:
        """One of a hub's logs decoded, under the limit of a trajectory's structure;
        None when it cannot be."""
        text = self._body(step, log)
        if text is None or (
            trajectory_structure_budget(text, MAX_TRAJECTORY_STRUCTURE) < 0
        ):
            return None
        try:
            return json.loads(text)
        except (ValueError, RecursionError):
            return None

    def _hub(self, step: str) -> _Hub:
        """The logs of one step's hub, or of the trial's own, each cut to the numbers of
        the run's seats before the next is read: 63 MB in one string peaked at 252."""
        traces = self.run.traces.get(step, {})
        wanted = {*self.run.members, *traces} - {""}
        listed = self.files.get((step, "hub"), ())
        usage = self._log(step, "usage") if "hub/usage.json" in listed else {}
        read = [isinstance(usage, dict)]
        counted, written = hub_usage(usage if read[0] else {}, wanted)
        # Both decoded side by side took 783 MB, and one 543 (2026-12-30).
        del usage
        life = self._log(step, "lifecycle") if "hub/lifecycle.json" in listed else {}
        read.append(isinstance(life, dict))
        records = StepRecords(
            life if read[1] else {},
            counted,
            self.run.steps.get(step),
            {seat: None for seat, trace in traces.items() if seat and trace},
            MessageLog(),
        )
        seats = hub_seats(records, written, wanted, "hub/messages.json" in listed)
        hub = _Hub(seats, began=first_launch(life))
        # Each log names seats that the other can lack, so a missing one hides them. One
        # that cannot be read can also show a call of a seat that the other calls idle.
        both = {"hub/lifecycle.json", "hub/usage.json"} <= {*listed}
        for seat in wanted:
            left = seat in traces or (step, seat) in self.files
            hidden = bool(listed) and not both and not records.holds(seat)
            if left or not all(read) or hidden:
                seats[seat] = replace(
                    seats.get(seat, HubSeat()), counts=(True, True, True)
                )
        del life, records
        # A recorded amount needs no price for each call, but can lack their count.
        asked = {
            seat
            for seat in wanted
            if self._recorded(step, seat, hub) is None
            or (
                (used := hub.seats.get(seat, HubSeat()).usage).cost_usd is not None
                and used.requests is None
            )
        }
        if asked and "hub/model_calls.json" in listed:
            # Review finding (keep the calls read before the budget ran out) shown
            # invalid: a part of the calls would pass for all of them.
            try:
                calls = self._body(step, "model_calls") or b""
                hub.calls = self._logged(calls, asked)
            except (ValueError, RecursionError):
                hub.calls = {}
        for seat, (_, cost) in hub.calls.items():
            if cost.total_calls:
                told = seats.get(seat, HubSeat())
                seats[seat] = replace(told, counts=(True, True, True))
        return hub

    def _idle(self, hubs: Mapping[str, _Hub]) -> dict[str, set[str]]:
        """The seats of each step that its message log shows idle, past the messages of
        the step before. It is read only where it can; one that cannot be shows none."""
        steps = [step for step in self.run.steps if step in hubs]
        # As `parse_team_evidence` orders the steps that no result names.
        extra = sorted(step for step in hubs if step and step not in self.run.steps)
        steps += sorted(extra, key=lambda step: hubs[step].began)
        logs = [
            s for s in steps if "hub/messages.json" in self.files.get((s, "hub"), ())
        ]
        found: dict[str, set[str]] = {step: set() for step in hubs}
        seen, last = None, -1
        for at, step in enumerate(logs):
            seats = hubs[step].seats
            if all(len({*told.counts}) == 1 for told in seats.values()):
                continue
            if at - 1 > last:
                _, seen = parse_messages(self._log(logs[at - 1], "messages"), seen)
            log, seen = parse_messages(self._log(step, "messages"), seen)
            last = at
            if log.present:
                found[step] = {
                    s for s, told in seats.items() if not told.worked(s, log)
                }
        return found

    def _logged(
        self, log: bytes, asked: Collection[str]
    ) -> dict[str, tuple[int, SeatCostSummary]]:
        """What the calls of the *asked* seats cost, added up as each is read: a list of
        a million took 420 MB (2026-12-29)."""
        found: dict[str, tuple[int, SeatCostSummary]] = {}
        for row in logged_calls(log):
            seat = row.get("agent")
            if not isinstance(seat, str) or seat not in asked:
                continue
            route = self.run.routes.get(seat)
            rows, cost = found.get(seat, (0, seat_cost([])))
            if (call := _hub_call(row, route)) is not None:
                self.run.budget.take(READ_CALL_BYTES)
                one = seat_cost([call], prices=self.run.prices, route=route)
                cost = _add_costs([cost, one]) if cost.total_calls else one
            found[seat] = rows + 1, cost
        return found

    def _recorded(self, step: str, seat: str, hub: _Hub) -> float | None:
        """The amount that a seat's trace, else its hub, recorded for all its work."""
        trace = self.run.traces.get(step, {}).get(seat)
        sealed = {"usd": trace.usage.get("total_cost_usd") if trace else None}
        usage = hub.seats.get(seat, HubSeat()).usage
        return seat_recorded_cost(sealed, usage)[0]

    def _seat(self, step: str, seat: str, hub: _Hub, worked: bool) -> _Part:
        """One seat in one step, or in the trial's own folder: its trace's figures, and
        its hub's where that has none."""
        trace = self.run.traces.get(step, {}).get(seat)
        told = hub.seats.get(seat, HubSeat())
        document, usage = (trace.document, trace.usage) if trace else (None, {})
        own = {
            short: usage.get(key)
            for short, key in zip(("in", "cache", "out"), _TOKENS.values(), strict=True)
        }
        tokens = seat_tokens(own, told.usage)
        written = _cache_writes(usage) if tokens == tuple(own.values()) else None
        if written is None and (told.written or 0) + (tokens[1] or 0) <= (
            tokens[0] or 0
        ):
            written = told.written
        cost, counted = self._cost(step, seat, trace, hub)
        # Review finding (a trace that names no CLI hides the roster's) shown invalid:
        # Harbor's trajectory format requires `agent.name`.
        meta = mapping((document or {}).get("trace_metadata"))
        # With no trace a roster has the launcher's word for a CLI, as `claude`.
        launched = seat_harnesses(self.run.members.get(seat) or "")
        return _Part(
            {
                **_document_figures(document),
                **dict(zip(_TOKENS, tokens, strict=True)),
                "n_cache_write_tokens": written,
                "wall_seconds": told.wall_seconds,
            },
            document,
            cost,
            counted,
            worked,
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

    def _cost(
        self, step: str, seat: str, trace: _Trace | None, hub: _Hub
    ) -> tuple[SeatCostSummary, bool]:
        """What one seat's calls cost, and whether their count is known: the amount that
        its `trial_team_members` row has, else a price for each logged or traced one."""
        summary = hub.seats.get(seat, HubSeat()).usage
        usage = trace.usage if trace else {}
        asked, amount = summary.requests or 0, self._recorded(step, seat, hub)
        counted = trace is not None or summary.requests is not None
        if trace and usage.get("total_cost_usd") is not None:
            return trace.cost, counted
        if amount is not None:
            if summary.requests is None:
                _, logged = hub.calls.get(seat, (0, seat_cost([])))
                turns = trace.cost.total_calls if trace else 0
                asked = max(logged.total_calls, turns)
            return _own_cost(amount, asked), counted or seat in hub.calls
        if seat in hub.calls:
            rows, cost = hub.calls[seat]
            # The log can miss a call, which its hub or the seat's trace counted.
            made = cost.total_calls + max(asked - rows, 0)
            cost = _of_calls(cost, max(made, trace.answered if trace else 0))
            return _or_harness(cost, usage), True
        if trace and trace.cost.total_calls:
            # The hub counts refused calls too, so its count stands only with no trace.
            return _or_harness(trace.cost, usage), True
        cost = _of_calls(seat_cost([]), asked)
        unpriced = summary.unpriced_requests
        unpriced = asked if unpriced is None else unpriced
        if summary.cost_usd is not None and asked > unpriced:
            # No call to price: the hub's own sum over those it priced.
            cost = replace(
                cost,
                known_subtotal_usd=summary.cost_usd,
                priced_calls=asked - unpriced,
                cost_source="measured",
            )
        return _or_harness(cost, usage), counted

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
    """Every row of the trial, from its traces and one listing of its hub logs and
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
        if part.worked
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
