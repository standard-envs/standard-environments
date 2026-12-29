"""Metrics of each seat and step of a trial, from the files its display pass reads."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobSubmission,
    PluginRunGatewayRoute,
    Trial,
    TrialActorMetricProjection,
    TrialReward,
    TrialTeamMember,
)
from ge_api.services.gateway_ttft import TTFT_METRIC_KEYS, seat_ttft
from ge_api.services.metric_registry import TrialMetricInput, _seconds, extract_metrics
from ge_api.services.seat_cost import (
    SeatCall,
    SeatCostSummary,
    seat_cost,
    seat_prices,
)
from ge_api.services.session_ttft import (
    TimedCalls,
    member_session_calls,
    pooled_ttft,
    session_ttft,
)
from ge_api.services.trace_metrics import (
    _COUNT_MAPS,
    EXTRACTOR_VERSION,
    MAX_METRIC_FOLD_BYTES,
    check_projection_limits,
    compact_trajectory,
    measurement,
    step_token_extra,
)
from ge_api.services.trace_outline import mapping, objects
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, agent_files
from ge_cli_core.job_history import artifact_step_name
from ge_cli_core.models.model_providers import PROXY_PROVIDERS
from ge_cli_core.scrubber import scrub, scrub_structure
from ge_cli_core.team import is_seat_trace
from ge_core.adapters.model_catalogs import OPENROUTER_PROVIDER_ID
from ge_core.harbor.team_evidence import (
    TeamUsageSummary,
    parse_usage,
    seat_recorded_cost,
    seat_tokens,
    step_records,
)
from ge_core.harbor.trajectory_metrics import (
    WRITE_TOTAL_KEYS,
    cost_is_estimated,
    harness_estimate_total,
    metric_number,
    metric_sum,
    trajectory_metrics,
)
from ge_core.layer_manifest import LayerEntry
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import ModelPrice
from ge_core.run_plugins import SEAT_ROLE_PREFIX
from ge_core.storage_stream import TooLarge

#: Raise the last three digits for a change here; the trace extractor raises the rest.
ACTOR_EXTRACTOR_VERSION = EXTRACTOR_VERSION * 1000 + 1
#: Columns the score drain owns: a saver's rewrite of them alone is no change.
TTFT_COLUMNS = ("ttft_p50_ms", "ttft_p90_ms", "ttft_source")
#: Each count column and the registry metric that fills it.
_COUNTS = {
    "n_reasoning_tokens": "reasoning_tokens",
    "turns": "turns",
    "llm_calls": "llm_calls",
    "truncated_turns": "truncated_turns",
    "tool_calls": "tool_calls",
    "tool_errors": "tool_errors",
    "skill_calls": "skill_calls",
    "mcp_calls": "mcp_calls",
}
#: Each token column and the sealed total that fills it.
_TOKENS = {
    "n_input_tokens": "total_prompt_tokens",
    "n_cache_tokens": "total_cached_tokens",
    "n_output_tokens": "total_completion_tokens",
}
#: Columns a row over several steps or seats adds up.
_SUMMED = (
    *_COUNTS,
    *_TOKENS,
    "n_cache_write_tokens",
    "wall_seconds",
    "agent_seconds",
)
_HUB_BUCKETS = ("input", "output", "cache_read", "cache_write", "cache_write_1h")
#: The names a response gives the ordinary service tier (Anthropic, OpenAI).
_STANDARD_TIERS = frozenset({"", "standard", "default"})


@dataclass(slots=True)
class _Trace:
    """What is kept of one trajectory once its text is let go."""

    document: dict[str, Any]
    usage: dict[str, Any]
    calls: list[SeatCall]


@dataclass(slots=True)
class _Hub:
    """One team hub's logs, by seat."""

    calls: dict[str, list[SeatCall]] = field(default_factory=dict)
    logged: Counter[str] = field(default_factory=Counter)
    usage: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    seats: dict[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(slots=True)
class _Part:
    """One actor's figures in one phase, before any are added up."""

    figures: dict[str, Any]
    document: dict[str, Any] | None
    cost: SeatCostSummary
    timed: TimedCalls | None = None
    #: Percentiles read whole, for a step whose calls are pooled with no other.
    timing: tuple[tuple[float, ...], int, int] | None = None


def _identity(
    model: str, recorded: Any, route: PluginRunGatewayRoute | None
) -> tuple[str, str]:
    """A call's vendor and model: the seat's own route, the vendor its trace recorded,
    the name's own prefix, then the model family; an unknown family names no vendor."""
    if route is not None and model in (
        route.cli_model,
        route.model,
        route.deployment_alias,
        route.upstream_model,
    ):
        prefix = route.model.partition("/")[0]
        routed = route.provider == OPENROUTER_PROVIDER_ID
        return OPENROUTER_PROVIDER_ID if routed else prefix, route.model
    if isinstance(recorded, str) and recorded in CredentialProvider:
        return recorded, model
    if "/" in model:
        return model.partition("/")[0], model
    for family, (_, prefixes) in PROXY_PROVIDERS.items():
        if model.startswith(prefixes):
            own = family is not CredentialProvider.ANTIGRAVITY
            return (family if own else CredentialProvider.GOOGLE).value, model
    return "", model


def _trace_calls(
    document: Mapping[str, Any],
    usage: Mapping[str, Any],
    route: PluginRunGatewayRoute | None,
) -> list[SeatCall]:
    """One call per agent turn, its cached and written tokens taken out of its input. A
    turn that omits its cached count had none when the others make up the total."""
    named = mapping(document.get("agent")).get("model_name")
    estimated = cost_is_estimated(mapping(document.get("final_metrics")))
    calls = []
    for step in objects(document.get("steps")):
        if (
            not isinstance(step, dict)
            or step.get("source") != "agent"
            or step.get("is_copied_context")
            or step.get("llm_call_count") == 0
        ):
            continue
        metrics = mapping(step.get("metrics"))
        extra = mapping(metrics.get("extra"))
        provider, model = _identity(
            str(step.get("model_name") or named or ""),
            mapping(step.get("extra")).get("provider"),
            route,
        )
        prompt = metric_number(metrics.get("prompt_tokens"), count=True)
        read = metric_number(metrics.get("cached_tokens"), count=True)
        wrote = step_token_extra(step, "cache_write_tokens")
        cached, written = int(read or 0), int(wrote or 0)
        hour = mapping(extra.get("cache_creation")).get("ephemeral_1h_input_tokens")
        hour = min(int(metric_number(hour, count=True) or 0), written)
        fresh = None if prompt is None else int(prompt) - cached - written
        output = metric_number(metrics.get("completion_tokens"), count=True)
        usd = metric_number(metrics.get("cost_usd"))
        tier = str(extra.get("service_tier") or "")
        calls.append(
            SeatCall(
                provider,
                model,
                fresh if fresh is None or fresh >= 0 else None,
                None if output is None else int(output),
                None if read is None else cached,
                None if wrote is None else written - hour,
                hour,
                None if estimated else usd,
                usd if estimated else None,
                tier="standard" if tier in _STANDARD_TIERS else tier,
                requests=int(
                    metric_number(step.get("llm_call_count"), count=True) or 1
                ),
            )
        )
    if usage.get("total_cached_tokens") == sum(c.cache_read or 0 for c in calls):
        return [replace(c, cache_read=c.cache_read or 0) for c in calls]
    return calls


def _split(
    resolved: ResolvedTrialArtifacts, under: str
) -> Callable[[str], ResolvedTrialArtifacts]:
    """*resolved* with only the stored files of one folder in *under*, all listed in one
    pass: a pass for each of 800 steps took 3 s. A local tree is walked by folder."""
    if (tree := resolved.tree) is None:
        return lambda _: resolved
    start = f"{resolved.trial_dir.as_posix()}/{under}"
    found: defaultdict[str, dict[str, LayerEntry]] = defaultdict(dict)
    for path, entry in tree.entries.items():
        if path.startswith(start):
            found[path[len(start) :].partition("/")[0]][path] = entry
    return lambda name: replace(
        resolved, tree=replace(tree, entries=found.get(name, {}))
    )


def _read_json(resolved: ResolvedTrialArtifacts, step: str, name: str) -> Any:
    """One JSON file of a step's `agent/hub/`, or of the trial's own for ""; None when
    absent or malformed."""
    pattern = re.compile(rf"hub/{re.escape(name)}")
    try:
        for (body,) in agent_files(
            resolved, [step], pattern, ("",), MAX_METRIC_FOLD_BYTES
        ):
            return json.loads(body)
    except (TooLarge, ValueError, RecursionError):
        return None
    return None


def _read_hub(
    resolved: ResolvedTrialArtifacts,
    step: str,
    routes: Mapping[str, PluginRunGatewayRoute],
) -> _Hub:
    """Read one hub's logs once. A call's `provider` is the protocol its CLI spoke, so
    the vendor comes from `_identity`."""
    hub = _Hub()
    for target, name, key in (
        (hub.seats, "lifecycle.json", "seats"),
        (hub.usage, "usage.json", "agents"),
    ):
        found = mapping(mapping(_read_json(resolved, step, name)).get(key))
        target.update({k: v for k, v in found.items() if isinstance(v, dict)})
    for row in objects(_read_json(resolved, step, "model_calls.json")):
        seat = row.get("agent") if isinstance(row, dict) else None
        if not isinstance(seat, str) or not seat:
            continue
        hub.logged[seat] += 1
        model, status = row.get("model"), metric_number(row.get("status"))
        # A listing names no model, and a refused call bills nothing.
        if not isinstance(model, str) or not model or (status or 200) >= 400:
            continue
        tokens = row.get("tokens")
        if isinstance(tokens, str):
            try:
                tokens = json.loads(tokens)
            except (ValueError, RecursionError):
                tokens = None
        counts = [
            None if n is None else int(n)
            for n in (
                metric_number(mapping(tokens).get(key), count=True)
                for key in _HUB_BUCKETS
            )
        ]
        fresh, output, read, write, hour = counts
        usd = metric_number(row.get("usd"))
        hub.calls.setdefault(seat, []).append(
            SeatCall(
                *_identity(model, None, routes.get(seat)),
                fresh,
                output,
                read,
                write,
                hour or 0,
                None if usd is None else float(usd),
            )
        )
    return hub


def _cache_writes(
    usage: Mapping[str, Any], buckets: Mapping[str, Any], n_in: int | None, cached: Any
) -> int | None:
    """The cache writes a trace sealed, else those its hub counted, which must fit the
    seat's input; None when neither recorded any."""
    extra = mapping(usage.get("extra"))
    sealed = next((extra[key] for key in WRITE_TOTAL_KEYS if key in extra), None)
    counted = (metric_number(buckets.get(k), count=True) for k in _HUB_BUCKETS[3:])
    known = [n for n in counted if n is not None]
    if sealed is not None or not known:
        return sealed
    return int(sum(known)) if (cached or 0) + sum(known) <= (n_in or 0) else None


def _or_harness(cost: SeatCostSummary, usage: Mapping[str, Any]) -> SeatCostSummary:
    """*cost*, else the whole estimate that the CLI sealed in its trace."""
    guess = usage.get("estimated_cost_usd")
    if guess is None or (cost.measured_usd, cost.estimated_usd) != (None, None):
        return cost
    calls = max(cost.total_calls, 1)
    return SeatCostSummary(None, float(guess), float(guess), calls, calls, "harness")


def _whole(values: Iterable[Any]) -> Any:
    """The sum of *values*, or None when there are none or any is unknown."""
    known = list(values)
    return None if not known or None in known else sum(known)


def _own_cost(amount: float, calls: int) -> SeatCostSummary:
    """A complete recorded cost over *calls*."""
    return SeatCostSummary(amount, None, amount, calls, calls, "measured")


def _add_costs(costs: Sequence[SeatCostSummary]) -> SeatCostSummary:
    """Costs of several parts: a total only when every part has one."""
    totals = [
        c.measured_usd if c.measured_usd is not None else c.estimated_usd for c in costs
    ]
    whole = _whole(totals)
    measured = _whole(c.measured_usd for c in costs)
    known = [c.known_subtotal_usd for c in costs if c.known_subtotal_usd is not None]
    sources = {s for c in costs if c.priced_calls for s in c.cost_source.split("+")}
    subtotal = metric_sum(known)
    return SeatCostSummary(
        measured,
        whole if measured is None else None,
        None if subtotal is None else float(subtotal),
        sum(c.priced_calls for c in costs),
        sum(c.total_calls for c in costs),
        "+".join(sorted(sources)) or "unpriced",
    )


def _document_figures(document: dict[str, Any] | None) -> dict[str, Any]:
    """The count columns and working time that one actor's trace states."""
    if document is None:
        return {}
    harness = mapping(document.get("trace_metadata")).get("agent")
    source = TrialMetricInput(agent_name=harness, trace=document)
    found = extract_metrics(source)
    document["tool_classes"] = dict(source.tool_counts)
    stamps = [t["at"] for t in document.get("trace_steps", ()) if t["at"] is not None]
    return {
        **{
            column: int(found[key].value) if key in found else None
            for column, key in _COUNTS.items()
        },
        "agent_seconds": _seconds({"started_at": stamps[0], "finished_at": stamps[-1]})
        if len(stamps) > 1
        else None,
    }


def _merged_document(named: Mapping[str, dict[str, Any] | None]) -> dict[str, Any]:
    """The traces of several steps or seats as one, each named in `step_metrics`."""
    documents = {name: d for name, d in named.items() if d is not None}
    if not documents:
        return {"trace_status": "unavailable"}
    whole = len(documents) == len(named) and all(
        d["trace_status"] == "available" for d in documents.values()
    )
    metrics: dict[str, dict[str, Any]] = {}
    maps: dict[str, Counter[str]] = {
        f: Counter() for f in (*_COUNT_MAPS, "tool_classes")
    }
    turns: list[dict[str, Any]] = []
    for document in documents.values():
        for key, entry in document["metrics"].items():
            before = metrics.get(key, measurement(None, entry["source"], 0, 0))
            values = [v for v in (before["value"], entry["value"]) if v is not None]
            metrics[key] = measurement(
                sum(values) if values else None,
                entry["source"],
                before["covered"] + entry["covered"],
                before["eligible"] + entry["eligible"],
            )
        for name, counts in maps.items():
            counts.update(document.get(name) or {})
        turns += document.get("trace_steps", ())
    metadata = [d["trace_metadata"] for d in documents.values()]
    return {
        "trace_status": "available" if whole else "unavailable",
        "metrics": metrics,
        **{name: dict(counts) for name, counts in maps.items()},
        "skill_reads": all(d["skill_reads"] for d in documents.values()),
        "trace_metadata": metadata[0]
        if len({m["agent"] for m in metadata}) == 1
        else None,
        "step_metrics": {
            name: {
                key: sum(row[key] for row in document["step_metrics"].values())
                for key in ("turns", "tool_calls")
            }
            for name, document in documents.items()
        },
        "trace_steps": [{**turn, "turn": n} for n, turn in enumerate(turns, 1)],
    }


@dataclass(slots=True)
class ActorPass:
    """One trial's seats and steps, filled as its display pass reads each trajectory."""

    trial_id: UUID
    source: str
    steps: dict[str, Mapping[str, Any]]
    members: dict[str, str | None]
    routes: dict[str, PluginRunGatewayRoute]
    prices: dict[str, ModelPrice]
    #: Masks what the run's own scrubber knows, before anything is kept.
    mask: Callable[[str], str]
    #: Bytes of documents that may still be kept; a trajectory past them is unread.
    #: The documents of 200 seats held 715 MB without it (2026-12-29).
    room: int
    #: By phase, then actor; None for a trajectory that could not be read.
    traces: dict[str, dict[str, _Trace | None]] = field(default_factory=dict)

    @staticmethod
    def scope(path: str) -> tuple[str, str] | None:
        """The phase and actor a trajectory belongs to; None for the trial's own."""
        if step := artifact_step_name(path):
            return step, ""
        if not is_seat_trace(path):
            return None
        *_, seat, _file = parts = path.split("/")
        return (parts[1] if parts[0] == "steps" else ""), seat

    def expect(self, paths: Iterable[str]) -> None:
        """Note each trajectory the trial lists, so one its reader refuses leaves its
        actor's totals incomplete rather than too small."""
        for step, actor in filter(None, map(self.scope, paths)):
            self.traces.setdefault(step, {}).setdefault(actor, None)

    def observe(
        self,
        path: str,
        document: dict[str, Any],
        sealed: Sequence[dict[str, Any] | None] = (),
    ) -> None:
        """Keep the counts of a trajectory its reader holds, under the totals its file
        *sealed*; one past the projection limits or the `room` is unread. Blocking."""
        if (scope := self.scope(path)) is None:
            return
        step, actor = scope
        # Review finding (other sources' totals are lost) shown invalid: a seat's or a
        # step's path is one file. Only the trial's own path joins several.
        if sealed:
            document = {**document, "final_metrics": sealed[0]}
        try:
            compact = scrub_structure(compact_trajectory(document), self.mask)
        except TraceProjectionLimitExceeded:
            return
        size = len(json.dumps(compact))
        if size > self.room:
            return
        self.room -= size
        usage = trajectory_metrics(document)
        calls = _trace_calls(document, usage, self.routes.get(actor))
        self.traces.setdefault(step, {})[actor] = _Trace(compact, usage, calls)

    def rows(self, resolved: ResolvedTrialArtifacts) -> list[dict[str, Any]]:
        """Every row of the trial, reading its hub and session files once. Blocking."""
        steps = list(dict.fromkeys([*self.steps, *filter(None, self.traces)]))
        files = _split(resolved, "steps/")
        # The hub also logs calls it could not name a seat for.
        seats = {*self.members, *chain.from_iterable(self.traces.values())} - {""}
        parts = {step: self._seats(files(step), step, seats) for step in steps}
        # As `parse_team_evidence`: the whole trial's folder when no step holds a seat.
        if not any(parts.values()):
            parts[""] = self._seats(resolved, "", seats)
        rows = [
            self._row(step, seat, part)
            for step, found in parts.items()
            if step
            for seat, part in found.items()
        ]
        rows += [
            self._row(step, "", self._phase(files(step), step, parts[step]))
            for step in steps
        ]
        for seat in sorted({*self.members, *(s for f in parts.values() for s in f)}):
            found = {step: f[seat] for step, f in parts.items() if seat in f}
            part = found[""] if "" in found else self._total(found)
            rows.append(self._row("", seat, part))
        return rows

    def _seats(
        self, resolved: ResolvedTrialArtifacts, step: str, seats: Collection[str]
    ) -> dict[str, _Part]:
        """Each of *seats* with a trace or a hub record in one step, or in the whole
        trial."""
        files = _split(resolved, f"steps/{step}/agent/" if step else "agent/")
        hub = _read_hub(files("hub"), step, self.routes)
        found = {*self.traces.get(step, {}), *hub.calls, *hub.seats, *hub.usage}
        return {
            seat: self._seat(files(seat), step, seat, hub)
            for seat in sorted(found.intersection(seats))
        }

    def _seat(
        self, resolved: ResolvedTrialArtifacts, step: str, seat: str, hub: _Hub
    ) -> _Part:
        """One seat in one step, or in the whole of a trial without steps."""
        trace = self.traces.get(step, {}).get(seat)
        document = trace.document if trace else None
        usage = trace.usage if trace else {}
        own = tuple(usage.get(key) for key in _TOKENS.values())
        entry = hub.usage.get(seat, {})
        summary = parse_usage(entry)
        tokens = (
            seat_tokens(dict(zip(("in", "cache", "out"), own, strict=True)), summary)
            if summary is not None
            else own
        )
        traced = usage if tokens == own else {}
        written = _cache_writes(
            traced, mapping(entry.get("tokens")), tokens[0], tokens[1]
        )
        # The amount its `trial_team_members` row records, else a price for each call.
        calls = hub.calls.get(seat) or (trace.calls if trace else [])
        sealed = {"usd": usage.get("total_cost_usd")}
        amount, _ = seat_recorded_cost(sealed, summary or TeamUsageSummary())
        asked = (summary.requests if summary else None) or 0
        if amount is not None:
            traced_calls = sum(c.requests for c in trace.calls) if trace else 0
            hubs = sealed["usd"] is None
            cost = _own_cost(amount, max(asked if hubs else traced_calls, 1))
        else:
            counted = seat in hub.calls or not calls
            missing = max(asked - hub.logged[seat], 0) if counted else 0
            cost = seat_cost(
                calls,
                prices=self.prices,
                route=self.routes.get(seat),
                total_requests=sum(c.requests for c in calls) + missing,
            )
            if not calls and summary is not None and summary.cost_usd is not None:
                # No call to price: the hub's own sum over those it priced.
                priced = max(missing - (summary.unpriced_requests or missing), 0)
                if priced:
                    cost = replace(
                        cost,
                        known_subtotal_usd=summary.cost_usd,
                        priced_calls=priced,
                        cost_source="measured",
                    )
            cost = _or_harness(cost, usage)
        life = hub.seats.get(seat, {})
        launched = {
            "started_at": life.get("launch_utc"),
            "finished_at": life.get("exit_utc"),
        }
        told = mapping((document or {}).get("trace_metadata"))
        return _Part(
            {
                **_document_figures(document),
                **dict(zip(_TOKENS, tokens, strict=True)),
                "n_cache_write_tokens": written,
                "wall_seconds": _seconds(launched),
            },
            document,
            cost,
            member_session_calls(
                resolved,
                seat,
                told.get("agent") or self.members.get(seat) or "",
                step=step,
                model=told.get("model"),
            ),
        )

    def _phase(
        self, resolved: ResolvedTrialArtifacts, step: str, seats: dict[str, _Part]
    ) -> _Part:
        """One step: its seats added up, or its only agent's trace, under Harbor's own
        usage and times. Seats run several models, so a team's step has no TTFT."""
        record = self.steps.get(step, {})
        trace = self.traces.get(step, {}).get("")
        if seats:
            part = self._total(seats)
        else:
            document = trace.document if trace else None
            calls, usage = (trace.calls, trace.usage) if trace else ([], {})
            whole = usage.get("total_cost_usd")
            part = _Part(
                _document_figures(document),
                document,
                _or_harness(seat_cost(calls, prices=self.prices), usage)
                if whole is None
                else _own_cost(whole, max(sum(c.requests for c in calls), 1)),
            )
            part.figures["n_cache_write_tokens"] = _cache_writes(usage, {}, None, None)
            part.figures |= {column: usage.get(key) for column, key in _TOKENS.items()}
            model = mapping((document or {}).get("trace_metadata")).get("model")
            part.timing = session_ttft(resolved, [step], model, MAX_METRIC_FOLD_BYTES)
        part.timed = None
        result = mapping(record.get("agent_result"))
        for column in _TOKENS:
            if (count := metric_number(result.get(column), count=True)) is not None:
                part.figures[column] = int(count)
        traces = self.traces.get(step, {}).values()
        guess = harness_estimate_total(
            {
                "trajectories": [{"metrics": t.usage if t else {}} for t in traces],
                "total_trajectories": len(traces),
            }
        )
        # As `copied_harness_estimate_cost`: Harbor copies a CLI's own estimate too.
        if (amount := metric_number(result.get("cost_usd"))) is not None and not (
            guess is not None and math.isclose(amount, guess, rel_tol=1e-12)
        ):
            part.cost = _own_cost(float(amount), max(part.cost.total_calls, 1))
        ran, graded = mapping(record.get("agent_execution")), record.get("verifier")
        part.figures["agent_seconds"] = _seconds(ran)
        part.figures["wall_seconds"] = _seconds(
            {
                "started_at": ran.get("started_at"),
                "finished_at": mapping(graded).get("finished_at"),
            }
        )
        return part

    @staticmethod
    def _total(parts: Mapping[str, _Part]) -> _Part:
        """Several steps of a seat, or seats of a step: a sum needs every part, and
        first-token delays are pooled, never averaged."""
        timed = [part.timed for part in parts.values()]
        pooled = None
        if timed and None not in timed:
            pooled = TimedCalls()
            for calls in timed:
                assert calls is not None
                pooled.calls += calls.calls
                pooled.delays.extend(calls.delays)
        return _Part(
            {
                column: _whole(p.figures.get(column) for p in parts.values())
                for column in _SUMMED
            },
            _merged_document({name: p.document for name, p in parts.items()}),
            _add_costs([p.cost for p in parts.values()]),
            pooled,
        )

    def _row(self, step: str, seat: str, part: _Part) -> dict[str, Any]:
        """One stored row; figures stay when a merged document passes the limits."""
        # A copy: a step's document is added up again into its seat's.
        document = dict(part.document or {"trace_status": "unavailable"})
        document["metrics"] = metrics = dict(document.get("metrics", {}))
        available = document["trace_status"] == "available"
        cost, timing = part.cost, part.timing
        if part.timed is not None:
            timing = pooled_ttft([part.timed])
        pair: tuple[Any, ...] = (None, None, None)
        if timing is not None:
            values, timed, calls = timing
            pair = (*values, "session")
            for key, value in zip(TTFT_METRIC_KEYS, values, strict=True):
                metrics[key] = measurement(
                    value, "the CLI's saved session", timed, calls
                )
        if cost.known_subtotal_usd is not None:
            metrics["known_cost_usd"] = measurement(
                cost.known_subtotal_usd,
                cost.cost_source,
                cost.priced_calls,
                cost.total_calls,
            )
        try:
            check_projection_limits(document)
        except TraceProjectionLimitExceeded:
            # The drain falls back to these times once the gateway drops its calls.
            document = {"trace_status": "unavailable", "metrics": metrics}
        return {
            "trial_id": self.trial_id,
            "phase": step,
            "actor": seat,
            "kind": "phase" if not seat else "step_seat" if step else "seat",
            "source_revision": self.source,
            "extractor_version": ACTOR_EXTRACTOR_VERSION,
            "status": "available" if available else "unavailable",
            **{column: part.figures.get(column) for column in _SUMMED},
            **dict(zip(TTFT_COLUMNS, pair, strict=True)),
            "cost_usd": cost.measured_usd,
            "estimated_cost_usd": cost.estimated_usd,
            "cost_source": cost.cost_source,
            "priced_calls": cost.priced_calls,
            "total_calls": cost.total_calls,
            "score": None,
            "document": document,
        }


def _with_roster(source: str, roster: Iterable[tuple[str, str | None]]) -> str:
    """A trial's *source* and the seats read with it, which an import can add to."""
    return hashlib.sha256(json.dumps([source, sorted(roster)]).encode()).hexdigest()


async def current_actor_trials(
    session: AsyncSession, sources: Mapping[UUID, str]
) -> set[UUID]:
    """The trials whose every stored row is of their source, seats and extractor."""
    table, member = TrialActorMetricProjection, TrialTeamMember
    rosters: defaultdict[UUID, list[tuple[str, str | None]]] = defaultdict(list)
    for seat in await session.execute(
        sa.select(member.trial_id, member.seat_name, member.observed_cli).where(
            member.trial_id == sa.any_(uuid_array(sources))
        )
    ):
        rosters[seat.trial_id].append((seat.seat_name, seat.observed_cli))
    versions: dict[UUID, set[tuple[str, int]]] = {}
    for row in await session.execute(
        sa.select(table.trial_id, table.source_revision, table.extractor_version).where(
            table.trial_id == sa.any_(uuid_array(sources))
        )
    ):
        found = versions.setdefault(row.trial_id, set())
        found.add((row.source_revision, row.extractor_version))
    now = {key: _with_roster(source, rosters[key]) for key, source in sources.items()}
    return {
        trial_id
        for trial_id, found in versions.items()
        if found == {(now[trial_id], ACTOR_EXTRACTOR_VERSION)}
    }


async def actor_pass(
    session: AsyncSession,
    trial: Trial,
    job: JobSubmission,
    source: str,
    scrubber: Callable[[str], str],
    room: int,
) -> ActorPass | None:
    """What a trial's seats and steps need from the database, read before its files;
    None when its rows are current, or it has neither and no saved row to clear."""
    table = TrialActorMetricProjection
    members = {
        row.seat_name: row.observed_cli
        for row in await session.execute(
            sa.select(TrialTeamMember.seat_name, TrialTeamMember.observed_cli).where(
                TrialTeamMember.trial_id == trial.trial_id
            )
        )
    }
    steps = step_records(trial.harbor_payload)
    saved = sa.select(sa.exists().where(table.trial_id == trial.trial_id))
    if not members and not steps and not await session.scalar(saved):
        return None
    if await current_actor_trials(session, {trial.trial_id: source}):
        return None
    route = PluginRunGatewayRoute
    # A regrade's seats ran under its source job's routes.
    jobs = [job.job_id, *filter(None, [job.source_agent_job_id])]
    routes = {
        row.role.removeprefix(SEAT_ROLE_PREFIX): row
        for row in await session.scalars(
            sa.select(route).where(
                route.run_id == sa.any_(uuid_array(jobs)),
                route.role.startswith(SEAT_ROLE_PREFIX),
            )
        )
    }
    return ActorPass(
        trial.trial_id,
        _with_roster(source, members.items()),
        steps,
        members,
        routes,
        await seat_prices(session),
        lambda text: scrub(scrubber(text)),
        room,
    )


async def lock_actor_rows(
    session: AsyncSession, trials: Collection[UUID] | sa.Select[tuple[UUID]]
) -> list[tuple[str, str]]:
    """Lock the stored rows of *trials* in the order `refresh_seat_ttft` updates them,
    since any other order deadlocks with it; each row's phase and actor."""
    table = TrialActorMetricProjection
    found = await session.execute(
        sa.select(table.phase, table.actor)
        .where(table.trial_id.in_(trials))
        .order_by(table.trial_id, table.phase, table.actor)
        .with_for_update(key_share=True)
    )
    return [(row.phase, row.actor) for row in found]


async def save_actor_rows(
    session: AsyncSession, trial_id: UUID, rows: Sequence[dict[str, Any]]
) -> None:
    """Replace a trial's rows in one statement, so its boards are marked once. A read
    row outlives files that are gone, and an unchanged one is not written."""
    table = TrialActorMetricProjection
    rewards = {
        row.dimension: row.value
        for row in await session.execute(
            sa.select(TrialReward.dimension, TrialReward.value).where(
                TrialReward.trial_id == trial_id,
                TrialReward.status == "scored",
                TrialReward.dimension.in_(
                    [f"{row['phase']}/reward" for row in rows if row["kind"] == "phase"]
                ),
            )
        )
    }
    # Review finding (a reward written later leaves this stale) shown invalid: each
    # writer of a step's reward changes `harbor_payload` in its commit, which is part of
    # the source revision and queues this pass again (`trial_display_enqueue`).
    for row in rows:
        if row["kind"] == "phase":
            row["score"] = rewards.get(f"{row['phase']}/reward")
    found = {(row["phase"], row["actor"]): row for row in rows}
    gone = [
        (phase, actor)
        for phase, actor in await lock_actor_rows(session, [trial_id])
        if (phase, actor) not in found
        # A seat whose files are gone has no row for a step it was read in before.
        and ((seat := found.get(("", actor))) is None or seat["status"] == "available")
    ]
    if gone:
        await session.execute(
            sa.delete(table).where(
                table.trial_id == trial_id,
                sa.tuple_(table.phase, table.actor).in_(gone),
            )
        )
    if not rows:
        return
    statement = insert(table).values(list(rows))
    keys = {"trial_id", "phase", "actor"}
    names = [c.name for c in table.__table__.columns if c.name not in keys]
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["trial_id", "phase", "actor"],
            set_={name: statement.excluded[name] for name in names},
            # Review finding (a kept row names an older source) shown invalid: that is
            # the source its figures were read from, kept as a saved transcript is.
            where=sa.and_(
                sa.or_(
                    table.status != "available",
                    statement.excluded.status == "available",
                ),
                sa.or_(
                    *(
                        getattr(table, name).is_distinct_from(statement.excluded[name])
                        for name in names
                        if name not in TTFT_COLUMNS
                    )
                ),
            ),
        )
    )


async def refresh_seat_ttft(session: AsyncSession, trials: Mapping[UUID, UUID]) -> bool:
    """Give each seat of *trials* (trial to job) the gateway's first-token pair while
    its calls are kept, else its session's own; True when any row changed."""
    table = TrialActorMetricProjection
    saved = [table.document["metrics"][key]["value"] for key in TTFT_METRIC_KEYS]
    rows = (
        await session.execute(
            sa.select(
                table.trial_id,
                table.actor,
                *(getattr(table, name) for name in TTFT_COLUMNS),
                *(
                    value.as_float().label(f"session_{key}")
                    for key, value in zip(TTFT_METRIC_KEYS, saved, strict=True)
                ),
            )
            .where(table.trial_id == sa.any_(uuid_array(trials)), table.kind == "seat")
            .order_by(table.trial_id, table.actor)
        )
    ).all()
    if not rows:
        return False
    jobs: Collection[UUID] = {trials[row.trial_id] for row in rows}
    timed = await seat_ttft(session, jobs)
    changed = False
    for row in rows:
        session_pair = tuple(getattr(row, f"session_{key}") for key in TTFT_METRIC_KEYS)
        pair, source = timed.get((row.trial_id, row.actor)), "gateway"
        if pair is None:
            pair, source = session_pair, "session"
        wanted = (*pair, None if None in pair else source)
        if wanted == tuple(getattr(row, name) for name in TTFT_COLUMNS):
            continue
        changed = True
        await session.execute(
            sa.update(table)
            .where(
                table.trial_id == row.trial_id,
                table.phase == "",
                table.actor == row.actor,
            )
            .values(dict(zip(TTFT_COLUMNS, wanted, strict=True)))
        )
    return changed
