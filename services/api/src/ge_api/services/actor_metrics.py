"""Metrics of each seat and step of a trial, from the files its display pass reads."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
    JobSubmission,
    PluginRunGatewayRoute,
    Trial,
    TrialActorMetricProjection,
    TrialReward,
    TrialTeamMember,
)
from ge_api.services.gateway_ttft import TTFT_METRIC_KEYS, _instant, seat_ttft
from ge_api.services.metric_registry import TrialMetricInput, _seconds, extract_metrics
from ge_api.services.retained_agent_metadata import _MAX_RETAINED_STEP_ENTRIES
from ge_api.services.retained_metrics import canonical_model
from ge_api.services.seat_cost import (
    Route,
    SeatCall,
    SeatCostSummary,
    seat_cost,
    seat_prices,
)
from ge_api.services.session_ttft import (
    member_session_ttft,
    session_ttft,
)
from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    MAX_METRIC_FOLD_BYTES,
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
    result_team_seats,
    seat_recorded_cost,
    seat_tokens,
    step_records,
)
from ge_core.harbor.trajectory_metrics import (
    WRITE_TOTAL_KEYS,
    cost_is_estimated,
    harness_estimate_total,
    metric_number,
    trajectory_metrics,
)
from ge_core.layer_manifest import LayerEntry
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import ModelPrice
from ge_core.run_plugins import SEAT_ROLE_PREFIX
from ge_core.storage_stream import TooLarge

#: Raise the last three digits for a change here; the trace extractor raises the rest.
ACTOR_EXTRACTOR_VERSION = EXTRACTOR_VERSION * 1000 + 1
#: Rows of one insert: asyncpg binds at most 32,767 values, and a row has 32. Review
#: finding (limit bytes) shown invalid: 122 MB peaked at 815 MB in 1 row, 822 in 400.
SAVE_BATCH_ROWS = 500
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
#: Every column of figures but cost and first-token times.
_FIGURES = (*_COUNTS, *_TOKENS, "n_cache_write_tokens", "wall_seconds", "agent_seconds")
#: The largest count each column holds; a trace can state one that would fail the save.
_LARGEST = {
    column.name: 2 ** (63 if isinstance(column.type, sa.BigInteger) else 31) - 1
    for column in TrialActorMetricProjection.__table__.columns
    if isinstance(column.type, sa.Integer)
}
#: The names a response gives the ordinary service tier (Anthropic, OpenAI).
_STANDARD_TIERS = frozenset({"", "standard", "default"})


@dataclass(slots=True)
class _Trace:
    """What is kept of one trajectory once its text is let go: no call, whose model and
    tier are text that nothing counted (6 traces held 48 MiB of it, 2026-12-29)."""

    #: None past the projection limits or the `room`.
    document: dict[str, Any] | None
    usage: dict[str, Any]
    cost: SeatCostSummary


@dataclass(slots=True)
class _Part:
    """One actor's figures in one phase."""

    figures: dict[str, Any]
    document: dict[str, Any] | None
    cost: SeatCostSummary
    #: The session's percentiles, the calls timed and the calls made.
    timing: tuple[tuple[float, ...], int, int] | None = None


def _identity(model: str, recorded: Any, route: Route | None) -> tuple[str, str]:
    """A call's vendor and model: its actor's own route, the vendor its trace recorded,
    the name's own prefix, then the model family; an unknown family names no vendor."""
    if route is not None and model in (
        getattr(route, "cli_model", None),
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
    route: Route | None,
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
                timestamp=_instant(step.get("timestamp")),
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
    """*resolved* by folder of *under*, in one pass: one for each of 800 took 3 s."""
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


def _read_json(resolved: ResolvedTrialArtifacts, name: str) -> Any:
    """One JSON file of the trial's `agent/hub/`; None when absent or malformed."""
    pattern = re.compile(rf"hub/{re.escape(name)}")
    try:
        for (body,) in agent_files(
            resolved, [""], pattern, ("",), MAX_METRIC_FOLD_BYTES
        ):
            return json.loads(body)
    except (TooLarge, ValueError, RecursionError):
        return None
    return None


def _hub_seats(
    resolved: ResolvedTrialArtifacts, name: str, key: str
) -> dict[str, Mapping[str, Any]]:
    """One of a team hub's logs, by seat. Its `model_calls.json` can list a million
    calls, so STA-1839-C is to stream it."""
    found = mapping(mapping(_read_json(resolved, name)).get(key))
    return {seat: entry for seat, entry in found.items() if isinstance(entry, dict)}


def _cache_writes(
    usage: Mapping[str, Any], buckets: Mapping[str, Any], n_in: int | None, cached: Any
) -> int | None:
    """Cache writes a trace sealed, else its hub's where they fit the seat's input."""
    extra = mapping(usage.get("extra"))
    sealed = next((extra[key] for key in WRITE_TOTAL_KEYS if key in extra), None)
    names = ("cache_write", "cache_write_1h")
    counted = (metric_number(buckets.get(name), count=True) for name in names)
    known = [n for n in counted if n is not None]
    if sealed is not None or not known:
        return sealed
    return int(sum(known)) if (cached or 0) + sum(known) <= (n_in or 0) else None


def _or_harness(cost: SeatCostSummary, usage: Mapping[str, Any]) -> SeatCostSummary:
    """*cost*, else the whole estimate that the CLI sealed in its trace."""
    guess = usage.get("estimated_cost_usd")
    if guess is None or (cost.measured_usd, cost.estimated_usd) != (None, None):
        return cost
    calls = cost.total_calls
    return SeatCostSummary(None, float(guess), float(guess), calls, calls, "harness")


def _own_cost(amount: float, calls: int) -> SeatCostSummary:
    """A complete recorded cost over *calls*, 0 where none was read."""
    return SeatCostSummary(amount, None, amount, calls, calls, "measured")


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


@dataclass(slots=True)
class ActorPass:
    """One trial's seats and steps, filled as its display pass reads each trajectory."""

    trial_id: UUID
    source: str
    steps: dict[str, Mapping[str, Any]]
    members: dict[str, str | None]
    #: By seat; a single agent's under the empty name its steps have.
    routes: dict[str, Route]
    prices: dict[str, ModelPrice]
    #: Masks what the run's own scrubber knows, before anything is kept.
    mask: Callable[[str], str]
    fingerprint: str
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

    def expect(self, path: str) -> bool:
        """Note a seat's or step's listed trajectory, unread until it is observed."""
        if scope := self.scope(path):
            self.traces.setdefault(scope[0], {}).setdefault(scope[1], None)
        return scope is not None

    def observe(
        self,
        path: str,
        document: dict[str, Any],
        sealed: Sequence[dict[str, Any] | None] = (),
    ) -> None:
        """Count and price a trajectory its reader holds, under the totals its file
        *sealed*; past the projection limits or the `room` only those stay. Blocking."""
        if (scope := self.scope(path)) is None:
            return
        step, actor = scope
        # Review finding (other sources' totals are lost) shown invalid: a seat's or a
        # step's path is one file. Only the trial's own path joins several.
        if sealed:
            document = {**document, "final_metrics": sealed[0]}
        usage = trajectory_metrics(document)
        route, whole = self.routes.get(actor), usage.get("total_cost_usd")
        calls = _trace_calls(document, usage, route)
        cost = (
            seat_cost(calls, prices=self.prices, route=route)
            if whole is None
            else _own_cost(whole, sum(c.requests for c in calls))
        )
        trace = _Trace(None, usage, cost)
        self.traces.setdefault(step, {})[actor] = trace
        try:
            compact = scrub_structure(compact_trajectory(document), self.mask)
        except TraceProjectionLimitExceeded:
            return
        size = len(json.dumps(compact))
        if size <= self.room:
            self.room -= size
            trace.document = compact

    def rows(self, resolved: ResolvedTrialArtifacts) -> list[dict[str, Any]]:
        """A row for each step and each seat, never for each seat of each step: a hub
        names its seats itself, so 1,000 of each would ask for a million. Blocking."""
        # As the retained metrics do: 300,000 names in one import took 332 MB
        # (2026-12-29). The save then clears the rows of an earlier import.
        if max(len(self.steps), len(self.members)) > _MAX_RETAINED_STEP_ENTRIES:
            return []
        steps = list(dict.fromkeys([*self.steps, *filter(None, self.traces)]))
        files = _split(resolved, "steps/")
        rows = [self._row(step, "", self._phase(files(step), step)) for step in steps]
        # As `parse_team_evidence`: the trial's own folder is read when no step has a
        # seat. A seat that ran in steps keeps an empty row until STA-1839-C reads it.
        seats = {} if any(map(self._seated, steps)) else self._seats(resolved)
        empty = _Part({}, None, seat_cost([]))
        return rows + [
            self._row("", seat, seats.get(seat, empty))
            for seat in sorted({*self.members, *seats})
        ]

    def _seated(self, step: str) -> bool:
        """Whether a seat left a trajectory in *step*, or its result names seats."""
        named = result_team_seats(self.steps.get(step))
        return bool(named) or any(self.traces.get(step, {}))

    def _seats(self, resolved: ResolvedTrialArtifacts) -> dict[str, _Part]:
        """Each seat with a trace or a hub record in the trial's own folder."""
        files = _split(resolved, "agent/")
        lives = _hub_seats(files("hub"), "lifecycle.json", "seats")
        usage = _hub_seats(files("hub"), "usage.json", "agents")
        traced = {*self.traces.get("", {})}
        # The hub also counts calls it could not name a seat for.
        known = {*traced, *lives, *usage} & {*self.members, *traced}
        return {
            seat: self._seat(
                files(seat), seat, lives.get(seat, {}), usage.get(seat, {})
            )
            for seat in sorted(known)
        }

    def _seat(
        self,
        resolved: ResolvedTrialArtifacts,
        seat: str,
        life: Mapping[str, Any],
        entry: Mapping[str, Any],
    ) -> _Part:
        """One seat over the whole trial, with its hub's *life* and usage *entry*."""
        trace = self.traces.get("", {}).get(seat)
        document = trace.document if trace else None
        usage = trace.usage if trace else {}
        own = tuple(usage.get(key) for key in _TOKENS.values())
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
        cost = trace.cost if trace else seat_cost([])
        sealed = {"usd": usage.get("total_cost_usd")}
        amount, _ = seat_recorded_cost(sealed, summary or TeamUsageSummary())
        asked = (summary.requests if summary else None) or 0
        if amount is None:
            # The hub counts refused calls too, so its count stands only with no trace.
            if not cost.total_calls:
                cost = seat_cost([], total_requests=asked)
                # No call to price: the hub's own sum over those it priced.
                known = summary.cost_usd if summary else None
                unpriced = (summary.unpriced_requests if summary else None) or asked
                if known is not None and asked > unpriced:
                    cost = replace(
                        cost,
                        known_subtotal_usd=known,
                        priced_calls=asked - unpriced,
                        cost_source="measured",
                    )
            cost = _or_harness(cost, usage)
        elif sealed["usd"] is None:
            cost = _own_cost(amount, asked)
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
            member_session_ttft(
                resolved,
                seat,
                told.get("agent") or self.members.get(seat) or "",
                step="",
                model=told.get("model"),
            ),
        )

    def _phase(self, resolved: ResolvedTrialArtifacts, step: str) -> _Part:
        """Harbor's figures over its one agent's trace; a team's step has only those."""
        record = self.steps.get(step, {})
        team = bool(self.members) or self._seated(step)
        trace = None if team else self.traces.get(step, {}).get("")
        document = trace.document if trace else None
        cost, usage = (trace.cost, trace.usage) if trace else (seat_cost([]), {})
        part = _Part(
            _document_figures(document),
            document,
            _or_harness(cost, usage),
        )
        part.figures["n_cache_write_tokens"] = _cache_writes(usage, {}, None, None)
        part.figures |= {column: usage.get(key) for column, key in _TOKENS.items()}
        if not team:
            model = mapping((document or {}).get("trace_metadata")).get("model")
            part.timing = session_ttft(resolved, [step], model, MAX_METRIC_FOLD_BYTES)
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
        # As `copied_harness_estimate_cost`: Harbor copies a CLI's own estimate too, and
        # an amount stays measured where no readable trace says that it is one.
        if (amount := metric_number(result.get("cost_usd"))) is not None:
            if guess is not None and math.isclose(amount, guess, rel_tol=1e-12):
                part.cost = _or_harness(part.cost, {"estimated_cost_usd": guess})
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

    def _row(self, step: str, seat: str, part: _Part) -> dict[str, Any]:
        """One stored row."""
        document = part.document or {"trace_status": "unavailable"}
        metrics = document.setdefault("metrics", {})
        available = document["trace_status"] == "available"
        cost, timing = part.cost, part.timing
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
                max(cost.priced_calls, 1),
                max(cost.total_calls, 1),
            )
        # An amount with no call read says nothing of how many there were.
        counted = cost.total_calls or cost.known_subtotal_usd is None
        row = {
            "trial_id": self.trial_id,
            "phase": step,
            "actor": seat,
            "kind": "seat" if seat else "phase",
            "source_revision": self.source,
            "extractor_version": ACTOR_EXTRACTOR_VERSION,
            "scrub_fingerprint": self.fingerprint,
            "status": "available" if available else "unavailable",
            **{column: part.figures.get(column) for column in _FIGURES},
            **dict(zip(TTFT_COLUMNS, pair, strict=True)),
            "cost_usd": cost.measured_usd,
            "estimated_cost_usd": cost.estimated_usd,
            "cost_source": cost.cost_source,
            "priced_calls": cost.priced_calls if counted else None,
            "total_calls": cost.total_calls if counted else None,
            "score": None,
            "document": document,
        }
        for name, largest in _LARGEST.items():
            if (row[name] or 0) > largest:
                row[name] = None
        return row


def _with_roster(source: str, roster: Iterable[tuple[str, str | None]]) -> str:
    """A trial's *source* and the seats read with it, which an import can add to."""
    return hashlib.sha256(json.dumps([source, sorted(roster)]).encode()).hexdigest()


async def current_actor_trials(
    session: AsyncSession, sources: Mapping[UUID, tuple[str, int]]
) -> set[UUID]:
    """The trials, each with its source and count of steps, whose every stored row is of
    their source, seats and extractor; one with too many parts must have no row."""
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
    current = set()
    for trial_id, (source, steps) in sources.items():
        roster = rosters[trial_id]
        wanted = {(_with_roster(source, roster), ACTOR_EXTRACTOR_VERSION)}
        if max(steps, len(roster)) > _MAX_RETAINED_STEP_ENTRIES:
            wanted = set()
        if versions.get(trial_id, set()) == wanted:
            current.add(trial_id)
    return current


async def trials_with_actor_rows(
    session: AsyncSession, trial_ids: Iterable[UUID]
) -> set[UUID]:
    """The trials that have a stored row."""
    table = TrialActorMetricProjection
    found = await session.scalars(
        sa.select(table.trial_id)
        .where(table.trial_id == sa.any_(uuid_array(trial_ids)))
        .distinct()
    )
    return set(found)


async def _frozen_route(
    session: AsyncSession, trial: Trial, job_id: UUID
) -> JobGatewayRoute | None:
    """The prices frozen with a single agent's job, as `estimate_retained_cost` ranks
    them: its own-key route's, else those of the model its launch admitted."""
    route = await session.get(JobGatewayRoute, job_id)
    if route and None not in (route.input_cost_per_token, route.output_cost_per_token):
        return route
    model = canonical_model(trial.model_name, trial.model_provider)
    for target in await session.scalars(
        sa.select(JobModelTarget)
        .join(JobModelRoute)
        .where(
            JobModelRoute.job_id == job_id,
            JobModelTarget.harness_name == trial.agent_name,
            JobModelTarget.price_observed_at.is_not(None),
        )
    ):
        if canonical_model(target.harbor_model_name) == model:
            return JobGatewayRoute(
                model=target.harbor_model_name,
                upstream_model=target.provider_model_id,
                provider=CredentialProvider.OPENROUTER,
                input_cost_per_token=target.input_usd_per_token,
                output_cost_per_token=target.output_usd_per_token,
                cache_read_input_token_cost=target.input_cache_read_usd_per_token,
                cache_creation_input_token_cost=target.input_cache_write_usd_per_token,
                request_cost=target.request_usd,
            )
    return None


async def actor_pass(
    session: AsyncSession,
    trial: Trial,
    job: JobSubmission,
    source: str,
    scrubber: Callable[[str], str],
    fingerprint: str,
    room: int,
) -> ActorPass | None:
    """What a trial's rows need from the database; None when there is none to write."""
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
    masked = set(
        await session.scalars(
            sa.select(table.scrub_fingerprint).where(table.trial_id == trial.trial_id)
        )
    )
    if not members and not steps and not masked:
        return None
    # The backfill cannot see a new secret: building each trial's scrubber reads the
    # secret store. The transcripts' own check has the same limit.
    if masked <= {fingerprint} and await current_actor_trials(
        session, {trial.trial_id: (source, len(steps))}
    ):
        return None
    route = PluginRunGatewayRoute
    # A regrade's seats ran under its source job's routes. Review finding (both may have
    # one) shown invalid: a job that names a source only grades, so it gets no seats.
    jobs = [job.job_id, *filter(None, [job.source_agent_job_id])]
    routes: dict[str, Route] = {
        row.role.removeprefix(SEAT_ROLE_PREFIX): row
        for row in await session.scalars(
            sa.select(route).where(
                route.run_id == sa.any_(uuid_array(jobs)),
                route.role.startswith(SEAT_ROLE_PREFIX),
            )
        )
    }
    if frozen := await _frozen_route(session, trial, jobs[-1]):
        routes[""] = frozen
    return ActorPass(
        trial.trial_id,
        _with_roster(source, members.items()),
        steps,
        members,
        routes,
        await seat_prices(session),
        lambda text: scrub(scrubber(text)),
        fingerprint,
        room,
    )


async def lock_actor_rows(
    session: AsyncSession, trials: Collection[UUID] | sa.Select[tuple[UUID]]
) -> list[tuple[str, str]]:
    """Lock *trials*' rows in `refresh_seat_ttft`'s order: any other deadlocks."""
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
    """Replace a trial's rows; a read one outlives its files, an unchanged one stays."""
    table = TrialActorMetricProjection
    phases = [row for row in rows if row["kind"] == "phase"]
    rewards = {
        row.dimension: row.value
        for row in await session.execute(
            sa.select(TrialReward.dimension, TrialReward.value).where(
                TrialReward.trial_id == trial_id,
                TrialReward.status == "scored",
                TrialReward.dimension
                == sa.any_(text_array(f"{row['phase']}/reward" for row in phases)),
            )
        )
    }
    # Review finding (a reward written later leaves this stale) shown invalid: each
    # writer of a step's reward changes `harbor_payload` in its commit, which is part of
    # the source revision and queues this pass again (`trial_display_enqueue`).
    for row in phases:
        row["score"] = rewards.get(f"{row['phase']}/reward")
    found = {(row["phase"], row["actor"]) for row in rows}
    stored = await lock_actor_rows(session, [trial_id])
    gone = [key for key in stored if key not in found]
    if gone:
        await session.execute(
            sa.delete(table).where(
                table.trial_id == trial_id,
                in_arrays(
                    (table.phase, table.actor),
                    text_array(phase for phase, _ in gone),
                    text_array(actor for _, actor in gone),
                ),
            )
        )
    keys = {"trial_id", "phase", "actor"}
    names = [c.name for c in table.__table__.columns if c.name not in keys]
    for start in range(0, len(rows), SAVE_BATCH_ROWS):
        statement = insert(table).values(list(rows[start : start + SAVE_BATCH_ROWS]))
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["trial_id", "phase", "actor"],
                # Review finding (this loses the gateway's first tokens) shown invalid:
                # a write fires the board trigger, so the drain restores them and marks.
                set_={name: statement.excluded[name] for name in names},
                # Review finding (a kept row names an older source) shown invalid: that
                # is the source its figures were read from, as with a saved transcript.
                where=sa.and_(
                    sa.or_(
                        table.status != "available",
                        statement.excluded.status == "available",
                    ),
                    sa.or_(
                        *(
                            getattr(table, name).is_distinct_from(
                                statement.excluded[name]
                            )
                            for name in names
                            if name not in TTFT_COLUMNS
                        )
                    ),
                ),
            )
        )


async def refresh_seat_ttft(session: AsyncSession, trials: Mapping[UUID, UUID]) -> bool:
    """Give seats the gateway's first-token pair, else their own; True on a change."""
    table = TrialActorMetricProjection
    key = (table.trial_id, table.phase, table.actor)
    p50, p90 = (
        table.document["metrics"][name]["value"].as_float() for name in TTFT_METRIC_KEYS
    )
    timed = await seat_ttft(session, set(trials.values()))
    # A save shows the session's pair, so no other seat can change: reading 204,800
    # imported ones took 1.8 s and 140 MiB (2026-12-29).
    query = (
        sa.select(
            table.trial_id,
            table.actor,
            *(getattr(table, name) for name in TTFT_COLUMNS),
            p50.label("session_p50"),
            p90.label("session_p90"),
        )
        .where(
            table.trial_id == sa.any_(uuid_array(trials)),
            table.kind == "seat",
            sa.or_(
                table.ttft_source == "gateway",
                in_arrays(
                    (table.trial_id, table.actor),
                    uuid_array(trial for trial, _ in timed),
                    text_array(actor for _, actor in timed),
                ),
            ),
        )
        .order_by(*key)
        .limit(SAVE_BATCH_ROWS)
    )
    changed, last = False, (UUID(int=0), "", "")
    while rows := (await session.execute(query.where(sa.tuple_(*key) > last))).all():
        last = (rows[-1].trial_id, "", rows[-1].actor)
        for row in rows:
            shown = {name: getattr(row, name) for name in TTFT_COLUMNS}
            pair, source = timed.get((row.trial_id, row.actor)), "gateway"
            if pair is None:
                pair, source = (row.session_p50, row.session_p90), "session"
            wanted = (*pair, None if None in pair else source)
            if wanted == tuple(shown.values()):
                continue
            changed = True
            # A save since the read stored a newer pair, and its trigger queues this
            # again.
            await session.execute(
                sa.update(table)
                .where(
                    sa.tuple_(*key) == (row.trial_id, "", row.actor),
                    *(
                        getattr(table, name).is_not_distinct_from(value)
                        for name, value in shown.items()
                    ),
                )
                .values(dict(zip(TTFT_COLUMNS, wanted, strict=True)))
            )
    return changed
