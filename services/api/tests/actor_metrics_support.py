"""Saved runs, traces and hub logs for the tests of actor metrics (STA-1839)."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators
from test_session_ttft import CODEX, _codex

from ge_api.db.tables import (
    JobGatewayRoute,
    TrialDisplayProjection,
)
from ge_api.services import (
    actor_metrics,
    actor_parts,
    seat_cost,
    trial_artifacts,
    trial_display,
)
from ge_api.services.actor_metrics import ActorPass
from ge_api.services.actor_parts import actor_rows
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_cli_core.scrubber import Scrubber
from ge_core.ports.model_gateway import ModelPrice

TABLE = "trial_actor_metric_projections"


FINISHED = datetime(2026, 12, 28, 15, tzinfo=UTC)


#: No bundled price list holds this name, so only the listing below can price it.
LISTED = "deepseek-scratch"


PRICES = {
    f"deepseek/{LISTED}": ModelPrice(
        Decimal("0.000002"),
        Decimal("0.00001"),
        FINISHED,
        input_cache_read_usd_per_token=Decimal("0.000001"),
    )
}


def _clock(second: int) -> str:
    """An instant of the run, as Harbor and the CLIs write one."""
    return f"2026-12-28T14:{second // 60:02}:{second % 60:02}+00:00"


def _turn(second: int, tools: tuple[Any, ...] = (), **fields: Any) -> dict[str, Any]:
    """One agent turn of an ATIF trajectory; *tools* are (name, arguments)."""
    return {
        "source": "agent",
        "timestamp": _clock(second),
        "llm_call_count": 1,
        "tool_calls": [
            {"tool_call_id": f"{second}-{i}", "function_name": n, "arguments": a}
            for i, (n, a) in enumerate(tools)
        ],
        **fields,
    }


def _usage(prompt: int, output: int, cached: int = 0, **fields: Any) -> dict[str, Any]:
    """One turn's token usage, cached tokens inside the prompt's."""
    return {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "cached_tokens": cached,
        **fields,
    }


def _trace(cli: str, model: str, *turns: dict[str, Any]) -> dict[str, Any]:
    """A seat's trajectory."""
    agent = {"name": cli, "version": "1", "model_name": model}
    return {"schema_version": "ATIF-v1.7", "agent": agent, "steps": list(turns)}


def _one_seat(seat: str, trace: Any) -> dict[str, Any]:
    """The files of a team whose one seat left *trace*."""
    return {f"agent/{seat}/trajectory.json": trace}


LEAD = _trace(
    "claude-code",
    "claude-haiku-5-5",
    _turn(
        0,
        (("Read", {}), ("Edit", {}), ("Skill", {"skill": "pdf"})),
        metrics=_usage(1000, 40, 400),
        extra={"stop_reason": "max_tokens"},
        observation={
            "results": [
                {"source_call_id": "0-0", "extra": {}},
                {"source_call_id": "0-1", "extra": {"tool_result_is_error": True}},
                {"source_call_id": "0-2", "extra": {}},
            ]
        },
    ),
    _turn(
        60,
        (("mcp__github__search", {}),),
        metrics=_usage(2000, 60, 1000),
        extra={"stop_reason": "end_turn"},
        observation={"results": [{"source_call_id": "60-0", "extra": {}}]},
    ),
)


DEV_BUILD = _trace(
    "codex",
    "gpt-6-luna",
    _turn(10, (("exec_command", {}),), metrics=_usage(100, 10, cost_usd=0.5)),
    _turn(40, metrics=_usage(300, 30, cost_usd=0.25)),
)


DEV_CHECK = _trace("codex", LISTED, _turn(100, metrics=_usage(700, 7)))


def _hub_call(
    seat: str, model: str, tokens: Any, usd: Any = None, **row: Any
) -> dict[str, Any]:
    """One `model_calls.json` row: `provider` is the wire protocol the CLI spoke and
    `tokens` is JSON text, as on a live team run."""
    return {
        "agent": seat,
        "provider": "openai",
        "model": model,
        "path": "v1/chat/completions",
        "status": 200,
        "tokens": json.dumps(tokens),
        "usd": usd,
        **row,
    }


def _tokens(fresh: int, output: int, read: int = 0) -> dict[str, int]:
    """The hub's disjoint token buckets."""
    return {
        "input": fresh,
        "output": output,
        "cache_read": read,
        "cache_write": 0,
        "cache_write_1h": 0,
    }


def _hub_usage(seat: str = "dev", home: str = "agent", **entry: Any) -> dict[str, Any]:
    """A hub's totals of one seat's calls: 3, all priced, unless *entry* differs."""
    totals = {"requests": 3, "unpriced": 0, "usd": 0.2, "tokens": _tokens(500, 30, 90)}
    return {f"{home}/hub/usage.json": {"agents": {seat: {**totals, **entry}}}}


def _write(root: Path, files: dict[str, Any]) -> None:
    """Save *files* under a trial, JSON unless already bytes."""
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else json.dumps(body).encode())


def _team_files() -> dict[str, Any]:
    """A lead and a developer, each with its own trace, and their hub's logs and a
    session."""
    launched = {"launch_utc": _clock(0), "exit_utc": _clock(70)}
    return {
        "agent/lead/trajectory.json": LEAD,
        "agent/dev/trajectory.json": DEV_BUILD,
        f"agent/dev/{CODEX}": _codex(100, 300),
        "agent/hub/lifecycle.json": {"seats": {"lead": launched}},
        "agent/hub/usage.json": {
            "agents": {
                "lead": {
                    "requests": 2,
                    "unpriced": 0,
                    "usd": 0.03,
                    "tokens": {"input": 1600, "output": 100, "cache_read": 1400},
                }
            }
        },
    }


#: Whether a held value passes each comparison that a read makes; any other one fails.
PASSES: dict[Any, Callable[[Any, Any], bool]] = {
    operators.eq: lambda held, asked: (
        held in asked if isinstance(asked, list) else held == asked
    ),
    operators.in_op: lambda held, asked: held in asked,
    operators.contains_op: lambda held, asked: asked in held,
    operators.startswith_op: lambda held, asked: held.startswith(asked),
}


def _matching(statement: Any, rows: list[Any]) -> list[Any]:
    """The *rows* that each condition of *statement* lets through; a row must have every
    column that is asked about."""
    for part in sa.sql.visitors.iterate(statement):
        if not isinstance(part, sa.BinaryExpression):
            continue
        # A lateral read compares with a column of the list that it was given.
        given = getattr(part.right, "table", part.right)
        bound = [
            one.value
            for one in sa.sql.visitors.iterate(given)
            if isinstance(one, sa.BindParameter)
        ]
        name = part.left.name
        if part.operator is operators.is_not:
            rows = [row for row in rows if getattr(row, name) is not None]
        elif bound:
            [asked] = bound
            passes = PASSES[part.operator]
            rows = [row for row in rows if passes(getattr(row, name), asked)]
    return rows


def _strangers() -> dict[str, list[Any]]:
    """Rows of another trial in each table that a pass reads; none may be used."""
    other = {"trial_id": uuid4()}
    seat = {"seat_name": "stranger", "observed_cli": "codex"}
    row = {"phase": "", "actor": "stranger", "scrub_fingerprint": "other"}
    version = {"source_revision": "other", "extractor_version": 0}
    page = {"artifact_path": "agent/stranger/trajectory.json"}
    return {
        TABLE: [SimpleNamespace(**other, **row, **version)],
        "trial_team_members": [SimpleNamespace(**other, **seat)],
        "trial_display_projections": [SimpleNamespace(**other, **page, metadata={})],
        "trial_rewards": [
            SimpleNamespace(**other, dimension=f"{step}/reward", value=0.99)
            for step in ("build", "check")
        ],
    }


class SavedRun:
    """A finished run whose session knows when it is open and what was written."""

    def __init__(self, payload: dict[str, Any], seats: tuple[str, ...] = ()) -> None:
        """Hold one trial with *seats* and nothing prepared yet."""
        self.trial = SimpleNamespace(
            trial_id=uuid4(),
            job_id=uuid4(),
            agent_name="team-harness" if seats else "codex",
            finished_at=FINISHED,
            artifacts_digest="sha256:" + "0" * 64,
            harbor_payload=payload,
            model_name="vendor/m-1",
            model_provider=None,
        )
        self.job = SimpleNamespace(
            job_id=self.trial.job_id,
            status="succeeded",
            source_agent_job_id=None,
            submitted_by=uuid4(),
            output_dir=None,
        )
        self.members = [
            SimpleNamespace(
                trial_id=self.trial.trial_id,
                seat_name=seat,
                observed_cli=None,
                planned_cli=None,
                observed_model=None,
            )
            for seat in seats
        ]
        self.stored: list[Any] = []
        self.displays: dict[str, Any] = {}
        #: Pages with a saved playback, whose files can be gone.
        self.kept: list[Any] = []
        self.fingerprint = "fp"
        self.generation = 1
        self.open = False
        self.actor_rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.cleared: list[str] = []
        self.scrubber: Callable[[str], str] = Scrubber()
        self.added: list[Any] = []
        #: Each job's own-key route, and the models its launch admitted.
        self.job_routes: dict[UUID, Any] = {}
        self.targets: list[Any] = []
        #: The routes of plug-in runs, seats' among them.
        self.seat_routes: list[Any] = []
        self.rewards: list[Any] = []

    def _answer(self, statement: Any) -> Any:
        """Rows for one read, chosen by the table it names; an upsert is kept."""
        self.open = True
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if sql.startswith("INSERT INTO " + TABLE):
            self._keep(statement)
            return Rows([])
        if sql.startswith("DELETE FROM " + TABLE):
            self.cleared.append(sql)
        if not sql.startswith("SELECT"):
            return Rows([])
        for table, rows in (
            (TABLE, self.stored),
            ("trial_team_members", self.members),
            ("trial_display_projections", self.kept),
            ("trial_rewards", self.rewards),
            ("job_model_targets", self.targets),
            ("plugin_run_gateway_routes", self.seat_routes),
        ):
            if f"FROM {table}" in sql:
                strangers = _strangers().get(table, [])
                return Rows(_matching(statement, [*rows, *strangers]))
        return Rows([])

    def _keep(self, statement: Any) -> None:
        """Rebuild each row of a multi-row insert from its bound values."""
        rows: dict[str, dict[str, Any]] = {}
        bound = statement.compile(dialect=postgresql.dialect()).params
        for key, value in bound.items():
            if found := re.fullmatch(r"(\w+?)_m(\d+)", key):
                rows.setdefault(found[2], {})[found[1]] = value
        for row in rows.values():
            self.actor_rows[(row["phase"], row["actor"])] = row

    def session(self) -> Any:
        """The mocked database session."""

        async def scalar(statement: Any) -> Any:
            """The queue generation, whether the trial has seats, or nothing."""
            self.open = True
            sql = str(statement)
            if "display_projection_jobs" in sql:
                return self.generation
            return bool(self.members) if "trial_team_members" in sql else 0

        async def get(model: Any, key: Any, **_: Any) -> Any:
            """A prepared display, when the run has one."""
            self.open = True
            if model is JobGatewayRoute:
                return self.job_routes.get(key)
            if model is not TrialDisplayProjection:
                return None
            return self.displays.get(key[1])

        async def close() -> None:
            """Give the connection back."""
            self.open = False

        async def execute(statement: Any, *_: Any) -> Any:
            """Answer a read or keep a write."""
            return self._answer(statement)

        async def scalars(statement: Any) -> Any:
            """The one column that a read selects of each row, or its whole rows."""
            rows, [asked] = self._answer(statement), statement.column_descriptions
            if asked["expr"] is asked["entity"]:
                return rows
            return [getattr(row, asked["name"]) for row in rows]

        return SimpleNamespace(
            execute=execute,
            scalars=scalars,
            scalar=scalar,
            get=get,
            add=self.added.append,
            flush=AsyncMock(),
            commit=close,
            close=close,
        )


@pytest.fixture(autouse=True)
def no_bundled_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Price calls by `PRICES` alone; loading the bundled list takes 2 s."""
    monkeypatch.setattr(seat_cost, "litellm_module", lambda: None)


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """How often each artifact's content was read; a look at its size is no read."""
    counts: Counter[str] = Counter()
    names: dict[int, str] = {}
    held: list[Any] = []
    open_entry = trial_artifacts._open_entry
    read_exact = trial_artifacts._LocalFile.read_exact

    def named(entry: Any, *args: Any, **kwargs: Any) -> Any:
        """Remember which file an opened handle is."""
        found = open_entry(entry, *args, **kwargs)
        if found is not None:
            held.append(found)
            names[id(found)] = "/".join((*entry.segments, entry.filename))
        return found

    def counted(handle: Any, *args: Any, **kwargs: Any) -> Any:
        """Count one read of the whole file."""
        counts[names[id(handle)]] += 1
        return read_exact(handle, *args, **kwargs)

    monkeypatch.setattr(trial_artifacts, "_open_entry", named)
    monkeypatch.setattr(trial_artifacts._LocalFile, "read_exact", counted)
    return counts


@pytest.fixture
def prepare(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., Any]:
    """Prepare one saved run's displays from the files in `tmp_path/trial`."""

    async def run(saved: SavedRun, *trees: ResolvedTrialArtifacts) -> None:
        """Save *saved*'s displays from its own tree, then its agent phase's when named;
        no slot may be waited for in a session."""
        located = trees or (
            ResolvedTrialArtifacts(
                saved.trial.trial_id,
                tmp_path / "trial",
                tmp_path,
                saved.trial.agent_name,
                team_members_enabled=bool(saved.members),
            ),
            None,
        )
        slot = trial_display.run_in_projection_slot

        async def outside_session(work: Callable[[], Any]) -> Any:
            """The real slot, refused while a connection is held."""
            assert not saved.open, "a projection slot was awaited in a session"
            return await slot(work)

        async def loaded(*_: Any, **__: Any) -> Any:
            """The finished trial and its job."""
            saved.open = True
            return saved.trial, saved.job

        for name, value in {
            "finished_trial": loaded,
            "run_in_projection_slot": outside_session,
            "locate_trial_artifacts": AsyncMock(side_effect=located),
            "build_run_scrubber_with_fingerprint": AsyncMock(
                return_value=(saved.scrubber, saved.fingerprint)
            ),
        }.items():
            monkeypatch.setattr(trial_display, name, value)
        await trial_display.save_trial_display(
            saved.session(), saved.trial.trial_id, AsyncMock()
        )

    async def listed(_: Any) -> dict[str, ModelPrice]:
        """The advertised prices, with no bundled list to load."""
        return PRICES

    monkeypatch.setattr(actor_metrics, "seat_prices", listed)
    return run


def _picked(row: dict[str, Any], *names: str) -> tuple[Any, ...]:
    """Some of a row's columns, in order."""
    return tuple(row[name] for name in names)


COST = ("cost_usd", "estimated_cost_usd", "priced_calls", "total_calls")


def _sealed(trace: dict[str, Any], **final: Any) -> dict[str, Any]:
    """*trace* with the totals its CLI wrote at the end."""
    return {**trace, "final_metrics": final}


def _extract(
    root: Path,
    steps: dict[str, Any] | None = None,
    route: Any = None,
    seats: tuple[str, ...] | dict[str, str] = ("dev",),
    stored: ResolvedTrialArtifacts | None = None,
    room: int | None = None,
    unread: int | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """The rows of the files under *root*, or of their *stored* tree, read as a display
    pass reads them with *room* to keep and *unread* bytes to read."""
    artifacts = stored or ResolvedTrialArtifacts(
        uuid4(), root, root, "team-harness" if seats else "codex", tree=None
    )
    routes = {"dev": route} if route else {}
    actors = ActorPass(
        artifacts.trial_id,
        "rev",
        steps or {},
        {**(seats if isinstance(seats, dict) else dict.fromkeys(seats))},
        routes,
        PRICES,
        str,
        "fp",
        trial_display.MAX_TRIAL_BYTES if room is None else room,
    )
    if unread is not None:
        actors.budget.left = unread
    for path in sorted(root.rglob("trajectory.json")):
        name = path.relative_to(root).as_posix()
        if actors.expect(name):
            trial_display.extract_playback(artifacts, name, str, actors.observe)
    return {(row["phase"], row["actor"]): row for row in actor_rows(actors, artifacts)}


def _steps(*names: str) -> dict[str, Any]:
    """The records of steps that Harbor ran, by name."""
    return {name: {"step_name": name} for name in names}


def _limit(monkeypatch: pytest.MonkeyPatch, most: int) -> None:
    """Keep at most *most* seats and steps, where they are noted and where stored."""
    for module in (actor_metrics, actor_parts):
        monkeypatch.setattr(module, "_MAX_RETAINED_STEP_ENTRIES", most)
