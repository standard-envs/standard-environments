"""Metrics of each seat of a trial, from the trajectories its display pass reads."""

from __future__ import annotations

import hashlib
import json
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
    JobSubmission,
    PluginRunGatewayRoute,
    Trial,
    TrialActorMetricProjection,
    TrialTeamMember,
)
from ge_api.services.gateway_ttft import _instant, seat_ttft
from ge_api.services.metric_registry import TrialMetricInput, _seconds, extract_metrics
from ge_api.services.retained_agent_metadata import _MAX_RETAINED_STEP_ENTRIES
from ge_api.services.seat_cost import (
    SeatCall,
    SeatCostSummary,
    seat_cost,
    seat_prices,
)
from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    compact_trajectory,
    measurement,
    step_token_extra,
)
from ge_api.services.trace_outline import mapping, objects
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded
from ge_cli_core.models.model_providers import PROXY_PROVIDERS
from ge_cli_core.scrubber import scrub, scrub_structure
from ge_cli_core.team import is_seat_trace
from ge_core.adapters.model_catalogs import OPENROUTER_PROVIDER_ID
from ge_core.harbor.team_evidence import result_team_seats, step_records
from ge_core.harbor.trajectory_metrics import (
    WRITE_TOTAL_KEYS,
    cost_is_estimated,
    metric_number,
    trajectory_metrics,
)
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import ModelPrice
from ge_core.run_plugins import SEAT_ROLE_PREFIX

#: Raise the last three digits for a change here; the trace extractor raises the rest.
ACTOR_EXTRACTOR_VERSION = EXTRACTOR_VERSION * 1000 + 2
#: Rows of one insert: asyncpg binds at most 32,767 values, and a row has 32. Review
#: finding (limit bytes) shown invalid: 122 MB peaked at 815 MB in 1 row, 822 in 400
#: (2026-12-29).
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
    """One seat's figures."""

    figures: dict[str, Any]
    document: dict[str, Any] | None
    cost: SeatCostSummary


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


#: Max estimated binary jsonb bytes for persisted actor `document` summary so
#: full tuple stays under Postgres ~1,996 B TOAST threshold (2026-12-29: PG 18.7).
MAX_ACTOR_SUMMARY_BYTES = 1400
_SUMMARY_BASE_KEYS = ("trace_status", "skill_reads", "tool_classes")
_BOARD_METRIC_KEYS = frozenset(
    {
        "known_cost_usd",
        "tool_errors",
        "commands_total",
        "skills_used",
        "mcp_servers_used",
    }
)
_SCALAR_DOCUMENT_METRICS: tuple[tuple[str, str], ...] = (
    ("commands_total", "commands"),
    ("skills_used", "skills_used"),
    ("mcp_servers_used", "mcp_servers_used"),
)


def _jsonb_size_bound(value: Any) -> int:
    """Estimate Postgres binary jsonb bytes (4 B JEntry + payload per element)."""
    if isinstance(value, Mapping):
        return 8 + sum(
            4 + len(str(k).encode()) + _jsonb_size_bound(v) for k, v in value.items()
        )
    if isinstance(value, str):
        return 4 + len(value.encode())
    if isinstance(value, bool) or value is None:
        return 4
    return 12


def _bounded_metrics(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Copy metric entries with `source` strings bounded to 64 chars."""
    out: dict[str, Any] = {}
    for key, entry in raw.items():
        if isinstance(entry, Mapping):
            out[key] = {
                k: v[:64] if k == "source" and isinstance(v, str) else v
                for k, v in entry.items()
            }
        else:
            out[key] = entry
    return out


def _compact_actor_document(document: dict[str, Any]) -> dict[str, Any]:
    """Guarantee persisted actor `document` fits within `MAX_ACTOR_SUMMARY_BYTES`."""
    summary: dict[str, Any] = {
        key: document[key] for key in _SUMMARY_BASE_KEYS if key in document
    }
    raw_metrics = document.get("metrics")
    if isinstance(raw_metrics, Mapping):
        metrics = _bounded_metrics(raw_metrics)
        summary["metrics"] = metrics
        if _jsonb_size_bound(summary) > MAX_ACTOR_SUMMARY_BYTES:
            summary["metrics"] = {
                k: v for k, v in metrics.items() if k in _BOARD_METRIC_KEYS
            }
    meta = document.get("trace_metadata")
    if isinstance(meta, Mapping):
        bounded_meta = {
            k: v[:128] if isinstance(v, str) else v for k, v in meta.items()
        }
        candidate = {**summary, "trace_metadata": bounded_meta}
        if _jsonb_size_bound(candidate) <= MAX_ACTOR_SUMMARY_BYTES:
            summary = candidate
    for optional in ("skills", "mcp_servers"):
        if optional in document:
            candidate = {**summary, optional: document[optional]}
            if _jsonb_size_bound(candidate) <= MAX_ACTOR_SUMMARY_BYTES:
                summary = candidate
    return summary


def _document_figures(document: dict[str, Any] | None) -> dict[str, Any]:
    """The count columns and working time that one seat's trace states; a count that not
    every part of it recorded is unknown, as on the boards."""
    if document is None:
        return {}
    harness = mapping(document.get("trace_metadata")).get("agent")
    source = TrialMetricInput(agent_name=harness, trace=document)
    found = extract_metrics(source)
    document["tool_classes"] = dict(source.tool_counts)
    if document.get("trace_status") == "available":
        metrics = document.setdefault("metrics", {})
        for metric_key, registry_key in _SCALAR_DOCUMENT_METRICS:
            scalar = found.get(registry_key)
            value = (
                int(scalar.value) if scalar is not None and scalar.complete else None
            )
            metrics[metric_key] = measurement(
                value, covered=1 if value is not None else 0
            )
    stamps = [t["at"] for t in document.get("trace_steps", ()) if t["at"] is not None]
    return {
        **{
            column: int(count.value)
            if (count := found.get(key)) is not None and count.complete
            else None
            for column, key in _COUNTS.items()
        },
        "agent_seconds": _seconds({"started_at": stamps[0], "finished_at": stamps[-1]})
        if len(stamps) > 1
        else None,
    }


@dataclass(slots=True)
class ActorPass:
    """One trial's seats, filled as its display pass reads each trajectory."""

    trial_id: UUID
    source: str
    steps: dict[str, Mapping[str, Any]]
    members: Collection[str]
    routes: dict[str, PluginRunGatewayRoute]
    prices: dict[str, ModelPrice]
    #: Masks what the run's own scrubber knows, before anything is kept.
    mask: Callable[[str], str]
    fingerprint: str
    #: Bytes of documents that may still be kept; a trajectory past them is unread.
    #: The documents of 200 seats held 715 MB without it (2026-12-29).
    room: int
    #: By seat; None for a trajectory that could not be read.
    traces: dict[str, _Trace | None] = field(default_factory=dict)
    #: Whether a seat left a trajectory in a step.
    stepped: bool = False

    def expect(self, path: str) -> bool:
        """Note a seat's listed trajectory, unread until it is observed; False for one
        that is not a seat's over the whole trial."""
        if not is_seat_trace(path):
            return False
        if path.startswith("steps/"):
            self.stepped = True
            return False
        seat = path.split("/")[-2]
        # One folder past the limit is enough for `rows` to leave such ones out.
        if seat not in self.members and len(self.traces) > _MAX_RETAINED_STEP_ENTRIES:
            return False
        self.traces.setdefault(seat, None)
        return True

    def observe(self, path: str, document: dict[str, Any]) -> None:
        """Count and price a seat's trajectory its reader holds; past the projection
        limits or the `room` only its totals and cost stay."""
        usage, seat = trajectory_metrics(document), path.split("/")[-2]
        route, whole = self.routes.get(seat), usage.get("total_cost_usd")
        calls = _trace_calls(document, usage, route)
        cost = (
            seat_cost(calls, prices=self.prices, route=route)
            if whole is None
            else _own_cost(whole, sum(c.requests for c in calls))
        )
        trace = self.traces[seat] = _Trace(None, usage, cost)
        try:
            compact = scrub_structure(compact_trajectory(document), self.mask)
        except TraceProjectionLimitExceeded:
            return
        size = len(json.dumps(compact))
        if size <= self.room:
            self.room -= size
            trace.document = compact

    def rows(self) -> list[dict[str, Any]]:
        """A row for each seat. Blocking, though it opens no file."""
        # As the retained metrics do: 300,000 names in one import took 332 MB
        # (2026-12-29). The save then clears the rows of an earlier import.
        if len(self.members) > _MAX_RETAINED_STEP_ENTRIES:
            return []
        # As `parse_team_evidence`: the trial's own folder is read when no step has a
        # seat. A seat that ran in steps keeps an empty row until STA-1839-C reads it.
        stepped = self.stepped or any(map(result_team_seats, self.steps.values()))
        empty = _Part({}, None, seat_cost([]))
        seats = {*self.members, *({} if stepped else self.traces)}
        # Folders of no stored seat are left out past the limit. Were stored ones too,
        # `current_actor_trials`, which sees no folder, would ask again each time.
        if len(seats) > _MAX_RETAINED_STEP_ENTRIES:
            seats = {*self.members}
        return [
            self._row(seat, empty if stepped else self._seat(seat))
            for seat in sorted(seats)
        ]

    def _seat(self, seat: str) -> _Part:
        """One seat over the whole trial, from its own trace. Its session's first-token
        times and its hub's times, counts and cost come with STA-1839-C."""
        trace = self.traces.get(seat)
        document = trace.document if trace else None
        usage = trace.usage if trace else {}
        extra = mapping(usage.get("extra"))
        figures = {
            **_document_figures(document),
            **{column: usage.get(key) for column, key in _TOKENS.items()},
            "n_cache_write_tokens": next(
                (extra[key] for key in WRITE_TOTAL_KEYS if key in extra), None
            ),
        }
        return _Part(
            figures if trace else {},
            document,
            _or_harness(trace.cost, usage) if trace else seat_cost([]),
        )

    def _row(self, seat: str, part: _Part) -> dict[str, Any]:
        """One stored row."""
        # Review finding (a trace too large to keep is unavailable, with a cost) shown
        # invalid: the status is the document's, so the save keeps an earlier one.
        document = part.document or {"trace_status": "unavailable"}
        metrics = document.setdefault("metrics", {})
        available = document["trace_status"] == "available"
        cost = part.cost
        if cost.known_subtotal_usd is not None:
            metrics["known_cost_usd"] = measurement(
                cost.known_subtotal_usd,
                cost.cost_source,
                max(cost.priced_calls, 1),
                max(cost.total_calls, 1),
            )
        # No trace, or an amount with no call read, does not say how many there were.
        counted = part.figures and (cost.total_calls or cost.known_subtotal_usd is None)
        row = {
            "trial_id": self.trial_id,
            "phase": "",
            "actor": seat,
            "kind": "seat",
            "source_revision": self.source,
            "extractor_version": ACTOR_EXTRACTOR_VERSION,
            "scrub_fingerprint": self.fingerprint,
            "status": "available" if available else "unavailable",
            **{column: part.figures.get(column) for column in _FIGURES},
            **dict.fromkeys(TTFT_COLUMNS),
            "cost_usd": cost.measured_usd,
            "estimated_cost_usd": cost.estimated_usd,
            "cost_source": cost.cost_source,
            "priced_calls": cost.priced_calls if counted else None,
            "total_calls": cost.total_calls if counted else None,
            "score": None,
            "document": _compact_actor_document(document),
        }
        for name, largest in _LARGEST.items():
            if (row[name] or 0) > largest:
                row[name] = None
        return row


def _with_roster(source: str, roster: Iterable[tuple[str, str | None]]) -> str:
    """A trial's *source* and the seats read with it, which an import can add to."""
    return hashlib.sha256(json.dumps([source, sorted(roster)]).encode()).hexdigest()


async def _rosters(
    session: AsyncSession, trial_ids: Iterable[UUID]
) -> defaultdict[UUID, list[tuple[str, str | None]]]:
    """Each trial's seats and their CLIs, cut at the first past the limit: an import can
    name 300,000, and the count is then all that is used."""
    member = TrialTeamMember
    given = sa.func.unnest(uuid_array(trial_ids)).table_valued("trial_id")
    asked = given.render_derived(name="asked")
    seats = (
        sa.select(member.trial_id, member.seat_name, member.observed_cli)
        .where(member.trial_id == asked.c.trial_id)
        .limit(_MAX_RETAINED_STEP_ENTRIES + 1)
        .lateral()
    )
    rosters = defaultdict[UUID, list[tuple[str, str | None]]](list)
    for seat in await session.execute(
        sa.select(seats).join_from(asked, seats, sa.true())
    ):
        rosters[seat.trial_id].append((seat.seat_name, seat.observed_cli))
    return rosters


async def current_actor_trials(
    session: AsyncSession, sources: Mapping[UUID, str]
) -> set[UUID]:
    """The trials, each with its source, whose every stored row is of that source, their
    seats and this extractor; one with too many seats must have no row."""
    table, rosters = TrialActorMetricProjection, await _rosters(session, sources)
    versions: dict[UUID, set[tuple[str, int]]] = {}
    for row in await session.execute(
        sa.select(table.trial_id, table.source_revision, table.extractor_version).where(
            table.trial_id == sa.any_(uuid_array(sources))
        )
    ):
        found = versions.setdefault(row.trial_id, set())
        found.add((row.source_revision, row.extractor_version))
    current = set()
    for trial_id, source in sources.items():
        roster = rosters[trial_id]
        wanted = {(_with_roster(source, roster), ACTOR_EXTRACTOR_VERSION)}
        if len(roster) > _MAX_RETAINED_STEP_ENTRIES:
            wanted = set()
        # Review finding (one seat's row can be missing) shown invalid: a trial's rows
        # are saved in one transaction, and only that save deletes fewer than all.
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
    roster = (await _rosters(session, [trial.trial_id]))[trial.trial_id]
    masked = set(
        await session.scalars(
            sa.select(table.scrub_fingerprint).where(table.trial_id == trial.trial_id)
        )
    )
    if not roster and not masked:
        return None
    # The backfill cannot see a new secret: building each trial's scrubber reads the
    # secret store. The transcripts' own check has the same limit.
    if masked <= {fingerprint} and await current_actor_trials(
        session, {trial.trial_id: source}
    ):
        return None
    route = PluginRunGatewayRoute
    # A regrade's seats ran under its source job's routes. Review finding (both may have
    # one) shown invalid: a job that names a source only grades, so it gets no seats.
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
        _with_roster(source, roster),
        step_records(trial.harbor_payload),
        {seat for seat, _ in roster},
        routes,
        await seat_prices(session),
        lambda text: scrub(scrubber(text)),
        fingerprint,
        room,
    )


async def lock_actor_rows(
    session: AsyncSession, trials: Collection[UUID] | sa.Select[tuple[UUID]]
) -> list[tuple[str, str]]:
    """Lock *trials*' rows in the order of the table's key: any other deadlocks."""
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
    """Give seats the gateway's first-token pair while its calls are kept, else none;
    True on a change."""
    table = TrialActorMetricProjection
    key = (table.trial_id, table.phase, table.actor)
    timed = await seat_ttft(session, set(trials.values()))
    # No other seat can change: reading 204,800 imported ones took 1.8 s and 140 MiB
    # (2026-12-29).
    query = (
        sa.select(
            table.trial_id,
            table.actor,
            *(getattr(table, name) for name in TTFT_COLUMNS),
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
        moved = []
        for row in rows:
            shown = tuple(getattr(row, name) for name in TTFT_COLUMNS)
            pair = timed.get((row.trial_id, row.actor))
            wanted = (None, None, None) if pair is None else (*pair, "gateway")
            if wanted != shown:
                moved.append((row.trial_id, row.actor, *wanted, *shown))
        if moved:
            changed = True
            await _move_ttft(session, moved)
    return changed


async def _move_ttft(session: AsyncSession, moved: Sequence[tuple[Any, ...]]) -> None:
    """Update the first-token columns of seats, each given with its new values and those
    it showed: one statement a seat took 3.2 s for 4,000 (2026-12-29)."""
    table = TrialActorMetricProjection
    # An update that joins takes its rows in any order.
    await lock_actor_rows(session, {trial for trial, *_ in moved})
    pair = [sa.Float(), sa.Float(), sa.Text()]
    kinds: list[Any] = [sa.Uuid(), sa.Text(), *pair, *pair]
    arrays = [
        sa.literal(list(values), sa.ARRAY(kind))
        for values, kind in zip(zip(*moved, strict=True), kinds, strict=True)
    ]
    given = (
        sa.func.unnest(*arrays)
        .table_valued(
            "trial_id",
            "actor",
            *(f"new_{name}" for name in TTFT_COLUMNS),
            *(f"old_{name}" for name in TTFT_COLUMNS),
        )
        .render_derived(name="given")
    )
    await session.execute(
        sa.update(table)
        .where(
            table.trial_id == given.c.trial_id,
            table.phase == "",
            table.actor == given.c.actor,
            # A save since the read stored a newer pair, and its trigger queues this
            # again.
            *(
                getattr(table, name).is_not_distinct_from(given.c[f"old_{name}"])
                for name in TTFT_COLUMNS
            ),
        )
        .values({name: given.c[f"new_{name}"] for name in TTFT_COLUMNS})
        .execution_options(synchronize_session=False)
    )
