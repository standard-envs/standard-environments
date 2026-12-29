"""Every seat and step of a run keeps its own metrics, read once off the database
session (STA-1839)."""

from __future__ import annotations

import asyncio
import json
import pickle
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql
from test_private_family_trigger_registry import (
    VERSIONS_DIR,
    _load_module,
    _replay_trigger_chain,
)
from test_session_ttft import CODEX, _codex, _stored

from ge_api.db.tables import (
    JobGatewayRoute,
    TrialActorMetricProjection,
    TrialDisplayProjection,
)
from ge_api.services import (
    actor_metrics,
    display_preparation,
    display_purge,
    seat_cost,
    trial_artifacts,
    trial_display,
)
from ge_api.services.actor_metrics import ActorPass
from ge_api.services.retained_agent_metadata import _MAX_RETAINED_STEP_ENTRIES
from ge_api.services.trace_metrics import compact_trajectory
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, StoredTree
from ge_cli_core.scrubber import Scrubber
from ge_core.harbor.team_evidence import parse_team_evidence, step_records
from ge_core.ports.model_gateway import ModelPrice
from ge_core.run_plugins import SEAT_ROLE_PREFIX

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


def _migrate(step: str) -> MagicMock:
    """The migration's *step*, run against a recorder."""
    module = _load_module(VERSIONS_DIR / "20261229_trial_actor_metric_projections.py")
    op = MagicMock()
    with patch.object(module, "op", op):
        getattr(module, step)()
    return op


def _statements(step: str) -> list[str]:
    """The SQL the migration's *step* sends, one space between words."""
    calls = _migrate(step).execute.call_args_list
    return [" ".join(str(call.args[0]).split()) for call in calls]


def _clock(second: int) -> str:
    """An instant of the run, as Harbor and the CLIs write one."""
    return f"2026-12-28T14:{second // 60:02}:{second % 60:02}+00:00"


def _span(start: int, end: int) -> dict[str, str]:
    """A Harbor `TimingInfo`."""
    return {"started_at": _clock(start), "finished_at": _clock(end)}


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
    """A seat's or step's trajectory."""
    agent = {"name": cli, "version": "1", "model_name": model}
    return {"schema_version": "ATIF-v1.7", "agent": agent, "steps": list(turns)}


def _tokens(fresh: int, output: int, read: int = 0) -> dict[str, int]:
    """The hub's disjoint token buckets."""
    return {
        "input": fresh,
        "output": output,
        "cache_read": read,
        "cache_write": 0,
        "cache_write_1h": 0,
    }


def _one_seat(seat: str, trace: Any) -> dict[str, Any]:
    """The files of a team whose one seat left *trace*."""
    return {f"agent/{seat}/trajectory.json": trace}


def _hub_usage(**entry: Any) -> dict[str, Any]:
    """A hub's `usage.json` for one seat, `dev`."""
    counts = {"requests": 3, "unpriced": 0, "usd": 0.2, "tokens": _tokens(100, 10)}
    return {"agent/hub/usage.json": {"agents": {"dev": {**counts, **entry}}}}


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
    _turn(60, (("mcp__github__search", {}),), metrics=_usage(2000, 60, 1000)),
)
DEV_BUILD = _trace(
    "codex",
    "gpt-6-luna",
    _turn(10, (("exec_command", {}),), metrics=_usage(100, 10, cost_usd=0.5)),
    _turn(40, metrics=_usage(300, 30, cost_usd=0.25)),
)
DEV_CHECK = _trace("codex", LISTED, _turn(100, metrics=_usage(700, 7)))


def _payload() -> dict[str, Any]:
    """Harbor's result of a two-step team run."""
    return {
        "step_results": [
            {
                "step_name": "build",
                "agent_execution": _span(0, 80),
                "verifier": _span(81, 90),
                "agent_result": {
                    "n_input_tokens": 3400,
                    "n_cache_tokens": 1400,
                    "n_output_tokens": 140,
                    "cost_usd": 0.78,
                },
            },
            {
                "step_name": "check",
                "agent_execution": _span(95, 125),
                "agent_result": {},
            },
        ]
    }


def _write(root: Path, files: dict[str, Any]) -> None:
    """Save *files* under a trial, JSON unless already bytes."""
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else json.dumps(body).encode())


def _team_files() -> dict[str, Any]:
    """A lead and a developer, each with its own trace, and their hub's logs."""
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
                    "tokens": _tokens(1600, 100, 1400),
                }
            }
        },
    }


class SavedRun:
    """A finished run whose session knows when it is open and what was written."""

    def __init__(self, payload: dict[str, Any], seats: tuple[str, ...] = ()) -> None:
        """Hold one trial with *seats* and nothing prepared yet."""
        self.trial = SimpleNamespace(
            trial_id=uuid4(),
            job_id=uuid4(),
            agent_name="team-harness" if seats else "codex",
            model_name="openrouter/vendor/m-1",
            model_provider=None,
            finished_at=FINISHED,
            artifacts_digest="sha256:" + "0" * 64,
            harbor_payload=payload,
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
        self.rewards: list[Any] = []
        self.stored: list[Any] = []
        self.displays: dict[str, Any] = {}
        #: Pages with a saved playback, whose files can be gone.
        self.kept: list[str] = []
        #: The own-key route of each job, and the models its launch admitted.
        self.job_routes: dict[UUID, Any] = {}
        self.targets: list[Any] = []
        self.fingerprint = "fp"
        self.generation = 1
        self.open = False
        self.actor_rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.cleared: list[str] = []
        self.scrubber: Callable[[str], str] = Scrubber()
        self.added: list[Any] = []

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
            ("trial_rewards", self.rewards),
            ("trial_display_projections", self.kept),
            ("job_model_targets", self.targets),
        ):
            if f"FROM {table}" in sql:
                return Rows(rows)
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
            """The stored rows' fingerprints, or the rows of another table."""
            rows = self._answer(statement)
            if f"SELECT {TABLE}.scrub_fingerprint" in str(statement):
                return [row.scrub_fingerprint for row in rows]
            return rows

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


async def test_actor_metrics_extracts_all_seat_and_step_metrics_in_one_pass_off_db_session(  # noqa: E501
    prepare: Callable[..., Any], read: Counter[str], tmp_path: Path
) -> None:
    """A team keeps a row per seat, read with the seat's own CLI, and one per step with
    Harbor's own figures, from one read of every file."""
    _write(tmp_path / "trial", _team_files())
    run = SavedRun(_payload(), seats=("dev", "lead"))
    run.rewards = [
        SimpleNamespace(dimension="build/reward", value=0.5),
        SimpleNamespace(dimension="check/reward", value=1.0),
    ]

    await prepare(run)

    rows = run.actor_rows
    assert {key: row["kind"] for key, row in rows.items()} == {
        ("", "dev"): "seat",
        ("", "lead"): "seat",
        ("build", ""): "phase",
        ("check", ""): "phase",
    }

    lead = rows[("", "lead")]
    counts = ("turns", "llm_calls", "truncated_turns", "tool_calls", "tool_errors")
    assert _picked(lead, *counts, "skill_calls", "mcp_calls") == (2, 2, 1, 4, 1, 1, 1)
    assert lead["document"]["trace_metadata"]["agent"] == "claude-code"
    assert lead["document"]["skills"] == {"pdf": 1}
    assert lead["document"]["mcp_servers"] == {"github": 1}
    classes = lead["document"]["tool_classes"]
    assert (classes["read"], classes["edit"]) == (1, 1)
    tokens = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
    assert _picked(lead, *tokens) == (3000, 1400, 100)
    assert _picked(lead, *COST) == (pytest.approx(0.03), None, 2, 2)
    assert _picked(lead, "wall_seconds", "agent_seconds") == (70, 60)

    dev = rows[("", "dev")]
    assert _picked(dev, "status", *tokens, "turns") == ("available", 400, 0, 40, 2)
    assert _picked(dev, *COST) == (0.75, None, 2, 2)
    ttft = ("ttft_p50_ms", "ttft_p90_ms", "ttft_source")
    assert _picked(dev, *ttft) == (220, 316, "session")
    assert _picked(dev, "wall_seconds", "agent_seconds") == (None, 30)

    build = rows[("build", "")]
    assert _picked(build, *tokens, "cost_usd") == (3400, 1400, 140, 0.78)
    assert _picked(build, "score", "agent_seconds", "wall_seconds") == (0.5, 80, 90)
    assert rows[("check", "")]["score"] == 1.0

    trajectories = {n: c for n, c in read.items() if n.endswith("trajectory.json")}
    assert trajectories == {
        "agent/lead/trajectory.json": 1,
        "agent/dev/trajectory.json": 1,
    }
    assert max(read.values()) == 1, read


@pytest.mark.parametrize("damaged", [False, True])
async def test_seats_that_ran_in_steps_get_no_figures_from_a_part_of_them(
    prepare: Callable[..., Any], tmp_path: Path, damaged: bool
) -> None:
    """Seats' files in steps are not read yet (STA-1839-C), so no figure is shown that
    covers a part only, also when no reader takes those files."""
    files = {
        "agent/dev/trajectory.json": DEV_CHECK,
        "steps/build/agent/trajectory.json": LEAD,
        f"steps/build/agent/{CODEX}": _codex(400),
        **{f"steps/build/{name}": body for name, body in _team_files().items()},
        **_hub_usage(),
    }
    if damaged:
        for seat in ("dev", "lead"):
            files[f"steps/build/agent/{seat}/trajectory.json"] = b"{"
    _write(tmp_path / "trial", files)
    run = SavedRun(_payload(), seats=("dev", "lead"))
    run.trial.agent_name = "codex"
    await prepare(run)
    rows = run.actor_rows
    assert set(rows) == {("", "dev"), ("", "lead"), ("build", ""), ("check", "")}
    assert {row["status"] for row in rows.values()} == {"unavailable"}
    shown = ("turns", "n_input_tokens", *COST, "ttft_p50_ms")
    empty = (None, None, None, None, 0, 0, None)
    assert _picked(rows[("", "dev")], *shown) == empty
    # Harbor's own usage and times of the step, and nothing of its one lead's trace.
    build = rows[("build", "")]
    assert _picked(build, *shown) == (None, 3400, 0.78, None, None, None, None)
    assert build["agent_seconds"] == 80


@pytest.mark.parametrize("evidence", ["declared", "roster"])
async def test_a_team_steps_lead_trace_is_not_shown_as_the_whole_step(
    prepare: Callable[..., Any], tmp_path: Path, evidence: str
) -> None:
    """Seats can leave no trace of their own: the step's result names them, or only the
    trial's roster does, as when the step's hub alone was kept."""
    lead = {"steps/build/agent/trajectory.json": LEAD}
    _write(tmp_path / "trial", {**lead, **_one_seat("dev", DEV_CHECK)})
    result: dict[str, Any] = {}
    if evidence == "declared":
        result = {"metadata": {"team": {"seats": {"dev": {}, "lead": {}}}}}
    record = {"step_name": "build", "agent_result": result}
    seats = ("dev", "lead") if evidence == "roster" else ()
    run = SavedRun({"step_results": [record]}, seats=seats)
    await prepare(run)
    build = run.actor_rows[("build", "")]
    shown = _picked(build, "status", "turns", "n_input_tokens", *COST)
    assert shown == ("unavailable", None, None, None, None, 0, 0)
    # As `parse_team_evidence`: the trial's own folder counts when no step names a seat.
    assert (("", "dev") in run.actor_rows) == (evidence == "roster")


async def test_a_steps_estimated_cost_is_not_stored_as_measured(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A one-agent run keeps a row per step only, and the CLI's own price estimate
    stays an estimate though the reader rebuilds a step's totals."""
    guessed = _trace("codex", "m-1", _turn(0, metrics=_usage(10, 1, cost_usd=0.25)))
    guessed["final_metrics"] = {
        "total_cost_usd": 0.25,
        "extra": {"cost_source": "litellm_estimate", "total_reasoning_tokens": 7},
    }
    billed = _trace("codex", "m-1", _turn(5, metrics=_usage(10, 1, cost_usd=0.5)))
    _write(
        tmp_path / "trial",
        {
            "steps/one/agent/trajectory.json": guessed,
            "steps/two/agent/trajectory.json": billed,
        },
    )
    run = SavedRun({"step_results": [{"step_name": "one"}, {"step_name": "two"}]})

    await prepare(run)

    cost = ("kind", "cost_usd", "estimated_cost_usd", "cost_source")
    assert {key: _picked(row, *cost) for key, row in run.actor_rows.items()} == {
        ("one", ""): ("phase", None, 0.25, "harness"),
        ("two", ""): ("phase", 0.5, None, "measured"),
    }
    assert run.actor_rows[("one", "")]["n_reasoning_tokens"] == 7


async def test_a_call_is_priced_by_the_vendor_of_its_model(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A DeepSeek turn pays DeepSeek's listed price in any CLI, and a model of no known
    family leaves the seat without a total."""
    listed = _turn(0, metrics=_usage(700, 7, 200))
    _write(tmp_path / "trial", _one_seat("dev", _trace("claude-code", LISTED, listed)))
    run = SavedRun({}, seats=("dev",))
    await prepare(run)
    # 500 x $2 + 200 x $1 + 7 x $10, each per million.
    price = pytest.approx(0.00127)
    assert _picked(run.actor_rows[("", "dev")], *COST) == (None, price, 1, 1)

    unknown = _turn(9, model_name="mystery-1", metrics=_usage(500, 7))
    trace = _trace("claude-code", LISTED, listed, unknown)
    _write(tmp_path / "trial", _one_seat("dev", trace))
    run = SavedRun({}, seats=("dev",))
    await prepare(run)
    row = run.actor_rows[("", "dev")]
    assert _picked(row, *COST) == (None, None, 1, 2)
    known = row["document"]["metrics"]["known_cost_usd"]
    assert (known["value"], known["covered"], known["eligible"]) == (price, 1, 2)


async def test_a_seats_own_recorded_cost_wins_over_unpriced_hub_calls(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """As its `trial_team_members` row does: Codex seats of a live run recorded a cost
    on every turn while the hub counted each call without one."""
    unpriced = _hub_usage(requests=2, unpriced=2, usd=0)
    _write(tmp_path / "trial", {**_one_seat("dev", DEV_BUILD), **unpriced})
    run = SavedRun({}, seats=("dev", "idle"))
    await prepare(run)
    row = run.actor_rows[("", "dev")]
    assert _picked(row, "cost_usd", "cost_source", "n_input_tokens") == (
        0.75,
        "measured",
        400,
    )
    # A seat that left nothing still has its row, so no backfill asks for it again.
    idle = run.actor_rows[("", "idle")]
    assert _picked(idle, "status", "turns", "cost_usd", "total_calls") == (
        "unavailable",
        None,
        None,
        0,
    )


#: A route whose cached input costs a tenth of fresh input, and each request a cent.
ROUTE = SimpleNamespace(
    role=f"{SEAT_ROLE_PREFIX}dev",
    cli_model="m-1",
    model="openai/m-1",
    deployment_alias="a",
    upstream_model="m-1",
    provider="openai",
    input_cost_per_token=Decimal("0.001"),
    output_cost_per_token=Decimal("0.003"),
    cache_read_input_token_cost=Decimal("0.0001"),
    cache_creation_input_token_cost=None,
    request_cost=Decimal("0.01"),
)
COST = ("cost_usd", "estimated_cost_usd", "priced_calls", "total_calls")


def _sealed(trace: dict[str, Any], **final: Any) -> dict[str, Any]:
    """*trace* with the totals its CLI wrote at the end."""
    return {**trace, "final_metrics": final}


def _unknown_cache(**fields: Any) -> dict[str, Any]:
    """A turn's usage that does not say how much of its prompt was cached."""
    usage = _usage(100, 10, **fields)
    del usage["cached_tokens"]
    return usage


@pytest.mark.parametrize(
    ("files", "folders"),
    [
        (_hub_usage(), ()),
        (_hub_usage(), ("steps/build/verifier",)),
        (_hub_usage(unpriced=1), ()),
        ({"agent/dev/trajectory.json": DEV_BUILD, **_hub_usage()}, ()),
        ({"agent/dev/trajectory.json": DEV_CHECK, **_hub_usage()}, ()),
    ],
    ids=["hub", "hub beside steps", "part priced", "both", "trace unpriced"],
)
def test_a_seats_recorded_figures_are_those_of_its_member_row(
    tmp_path: Path, files: dict[str, Any], folders: tuple[str, ...]
) -> None:
    """Tokens and recorded cost come from the functions `trial_team_members` uses, so
    the two tables agree on every mix of files."""
    _write(tmp_path, files)
    for folder in folders:
        (tmp_path / folder).mkdir(parents=True)
    payload = {"step_results": [{"step_name": "build"}]} if folders else {}
    member = parse_team_evidence(tmp_path, payload).members[0]
    row = _extract(tmp_path, dict(step_records(payload)))[("", "dev")]
    names = ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")
    assert _picked(row, *names) == tuple(getattr(member, name) for name in names)
    assert member.n_input_tokens


def _extract(
    root: Path,
    steps: dict[str, Any] | None = None,
    route: Any = None,
    seats: tuple[str, ...] = ("dev",),
    stored: ResolvedTrialArtifacts | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """The rows of the files under *root*, or of their *stored* tree, read as a display
    pass reads them."""
    artifacts = stored or ResolvedTrialArtifacts(
        uuid4(), root, root, "team-harness" if seats else "codex", tree=None
    )
    routes = {"dev": route} if route else {}
    actors = ActorPass(
        artifacts.trial_id,
        "rev",
        steps or {},
        dict.fromkeys(seats),
        routes,
        PRICES,
        str,
        "fp",
        trial_display.MAX_TRIAL_BYTES,
    )
    for path in sorted(root.rglob("trajectory.json")):
        name = path.relative_to(root).as_posix()
        if actors.scope(name):
            trial_display.extract_playback(artifacts, name, str, actors.observe)
    return {(row["phase"], row["actor"]): row for row in actors.rows(artifacts)}


@pytest.mark.parametrize(
    ("entry", "counted"),
    [
        ({"unpriced": 1}, (None, None, 2, 3, 0.2)),
        ({"unpriced": 3, "usd": 0}, (None, None, 0, 3, None)),
    ],
    ids=["part priced", "none priced"],
)
def test_a_hub_counts_the_calls_of_a_seat_that_left_no_trace(
    tmp_path: Path, entry: dict[str, Any], counted: tuple[Any, ...]
) -> None:
    """Its summary says how many calls there were and what the priced ones cost."""
    _write(tmp_path, _hub_usage(**entry))
    row = _extract(tmp_path)[("", "dev")]
    known = row["document"]["metrics"].get("known_cost_usd", {}).get("value")
    assert (*_picked(row, *COST), known) == counted


def test_a_traced_seat_is_counted_by_its_trace_beside_the_hub(tmp_path: Path) -> None:
    """The hub also counts refused calls, which would hide the price of every turn."""
    trace = _trace("claude-code", LISTED, _turn(0, metrics=_usage(700, 7, 200)))
    hub = _hub_usage(requests=2, unpriced=1)
    _write(tmp_path, {**_one_seat("dev", trace), **hub})
    row = _extract(tmp_path)[("", "dev")]
    assert _picked(row, *COST) == (None, pytest.approx(0.00127), 1, 1)


@pytest.mark.parametrize(
    ("homes", "seats", "passes"),
    [
        (["agent"], [f"dev{n}" for n in range(20)], 2),
        ([f"steps/s{n}/agent" for n in range(20)], [], 2),
    ],
    ids=["seats", "steps"],
)
def test_a_trials_files_are_listed_once_for_all_its_parts(
    homes: list[str], seats: list[str], passes: int
) -> None:
    """Building the rows of 800 steps took 3 s when each step went through all files."""

    class Listed(dict[str, Any]):
        """Stored entries that count how often they are gone through."""

        passes = 0

        def items(self) -> Any:
            """Count one pass over the entries."""
            self.passes += 1
            return super().items()

        def __iter__(self) -> Any:
            """Count one pass over the paths."""
            self.passes += 1
            return super().__iter__()

    folders = [f"{home}/{seat}" for home in homes for seat in seats] or homes
    root = PurePosixPath("job/trial")
    entries = Listed({f"{root}/{folder}/{CODEX}": MagicMock() for folder in folders})
    tree = StoredTree(MagicMock(), entries)
    artifacts = ResolvedTrialArtifacts(
        uuid4(), root, root.parent, "team-harness" if seats else "codex", tree=tree
    )
    members: dict[str, str | None] = dict.fromkeys(seats, "codex")
    steps: dict[str, Any] = {h.split("/")[1]: {} for h in homes if "/" in h}
    actors = ActorPass(uuid4(), "rev", steps, members, {}, {}, str, "fp", 1)
    actors.traces[""] = dict.fromkeys(seats)
    assert len(actors.rows(artifacts)) == 20
    assert entries.passes == passes


async def test_a_stored_trial_gives_the_rows_of_its_local_files(tmp_path: Path) -> None:
    """A shipped run is read from its bucket's tree, its hub and sessions included."""
    root = tmp_path / "trial"
    step = {"trajectory.json": DEV_CHECK, CODEX: _codex(500, model=LISTED)}
    _write(root, _team_files())
    _write(root, {f"steps/build/agent/{name}": body for name, body in step.items()})
    steps = {"build": {"step_name": "build"}}
    for cli, seats in (("team-harness", ("dev", "lead")), ("codex", ())):
        local = _extract(root, steps, seats=seats)
        stored = await _stored(root, cli)
        stored = replace(stored, trial_id=UUID(int=0), team_members_enabled=bool(seats))
        found = await asyncio.to_thread(
            _extract, root, steps, seats=seats, stored=stored
        )
        assert found == {
            key: {**row, "trial_id": stored.trial_id} for key, row in local.items()
        }
        if seats:
            assert found[("", "lead")]["wall_seconds"] == 70
            assert found[("", "dev")]["ttft_p50_ms"] == 220
        else:
            assert found[("build", "")]["ttft_p50_ms"] == 500


async def test_seat_files_beside_a_steps_folder_keep_their_hub_and_session(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """The trial's own `agent/` is read by name, also beside a step's folder."""
    launched = {"launch_utc": _clock(0), "exit_utc": _clock(70)}
    _write(
        tmp_path / "trial",
        {
            "agent/dev/trajectory.json": DEV_CHECK,
            f"agent/dev/{CODEX}": _codex(500, model=LISTED),
            "agent/hub/lifecycle.json": {"seats": {"dev": launched}},
            "steps/build/verifier/reward.txt": b"1",
            **_hub_usage(),
        },
    )
    run = SavedRun({"step_results": [{"step_name": "build"}]}, seats=("dev",))
    await prepare(run)
    row = run.actor_rows[("", "dev")]
    assert _picked(row, "wall_seconds", *COST) == (70, 0.2, None, 3, 3)
    assert _picked(row, "ttft_p50_ms", "ttft_source") == (500, "session")


def test_a_steps_cache_writes_and_copied_estimate_keep_what_its_trace_says(
    tmp_path: Path,
) -> None:
    """Harbor copies the trace's total, which stays an estimate; another is a charge."""
    guess = _sealed(
        _trace("codex", "m-1", _turn(0, metrics=_usage(100, 10))),
        total_prompt_tokens=100,
        total_cost_usd=0.25,
        extra={"cost_source": "litellm_estimate", "total_cache_write_input_tokens": 40},
    )
    _write(
        tmp_path, {f"steps/{s}/agent/trajectory.json": guess for s in ("one", "two")}
    )
    records = {
        "one": {"agent_result": {"cost_usd": 0.25}},
        "two": {"agent_result": {"cost_usd": 0.3}},
    }
    rows = _extract(tmp_path, records, seats=())
    names = ("n_cache_write_tokens", "cost_usd", "estimated_cost_usd", "cost_source")
    assert _picked(rows[("one", "")], *names) == (40, None, 0.25, "harness")
    assert _picked(rows[("two", "")], *names) == (40, 0.3, None, "measured")

    # Harbor adds up a team's seats, whose estimates are still no charge.
    team = {f"steps/one/agent/{seat}/trajectory.json": guess for seat in ("a", "b")}
    _write(tmp_path / "team", team)
    copied = {"one": {"agent_result": {"cost_usd": 0.5}}}
    step = _extract(tmp_path / "team", copied, seats=("a", "b"))[("one", "")]
    assert _picked(step, *names) == (None, None, 0.5, "harness")


@pytest.mark.parametrize(
    ("trace", "expected"),
    [
        # 100 x $0.001 + 10 x $0.003, and a cent for each request.
        (_trace("codex", "m-1", _turn(0, metrics=_usage(100, 10))), (0.14, 1, 1)),
        (_trace("codex", "m-1", _turn(0, metrics=_unknown_cache())), (None, 0, 1)),
        # Codex leaves out a zero, which its own total shows.
        (
            _sealed(
                _trace("codex", "m-1", _turn(0, metrics=_unknown_cache())),
                total_cached_tokens=0,
            ),
            (0.14, 1, 1),
        ),
        # With no price for the turn, the CLI's own total stands, as an estimate.
        (
            _sealed(
                _trace("codex", "m-1", _turn(0, metrics=_unknown_cache())),
                total_cost_usd=0.25,
                extra={"cost_source": "litellm_estimate"},
            ),
            (0.25, 1, 1),
        ),
        (
            _trace("codex", "m-1", _turn(0, metrics=_usage(100, 10), llm_call_count=4)),
            (0.17, 4, 4),
        ),
    ],
    ids=["known", "unknown", "an omitted zero", "a sealed guess", "four requests"],
)
def test_a_turn_is_priced_by_what_it_says_of_its_cache_and_requests(
    tmp_path: Path, trace: dict[str, Any], expected: tuple[Any, ...]
) -> None:
    """As `_token_cost`: a count nobody recorded leaves the price out when it has a rate
    of its own, and a turn of several requests counts and pays for each."""
    _write(tmp_path, {"agent/dev/trajectory.json": trace})
    row = _extract(tmp_path, route=ROUTE)[("", "dev")]
    amount, *calls = expected
    wanted = None if amount is None else pytest.approx(amount)
    assert _picked(row, *COST) == (None, wanted, *calls)


@pytest.mark.parametrize(
    ("trace", "tokens", "written"),
    [
        (DEV_CHECK, {**_tokens(100, 10), "cache_write": 7}, 7),
        (None, {**_tokens(100, 10), "cache_write": 7}, 7),
        (None, {"input": 100, "output": 10, "cache_write": 7}, 7),
        (None, {"input": 100, "output": 10}, None),
        # More than the trace's whole input cannot be part of it.
        (DEV_CHECK, {**_tokens(100, 10), "cache_write": 701}, None),
    ],
    ids=["trace says none", "hub alone", "one bucket", "never recorded", "past input"],
)
def test_cache_writes_come_from_the_hub_only_where_it_counted_them(
    tmp_path: Path, trace: Any, tokens: dict[str, int], written: int | None
) -> None:
    """The hub fills a count the seat's trace left empty; no count is no zero."""
    traced = {"agent/dev/trajectory.json": trace} if trace else {}
    _write(tmp_path, {**traced, **_hub_usage(tokens=tokens)})
    assert _extract(tmp_path)[("", "dev")]["n_cache_write_tokens"] == written


async def test_a_credential_of_the_run_is_masked_in_its_rows(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A run's own secret has no known shape, so only its scrubber finds it, as in the
    transcript; a tool's name can hold it."""
    secret = "plain-words-of-one-run"
    trace = _trace("codex", LISTED, _turn(0, ((f"mcp__{secret}__find", {}),)))
    _write(tmp_path / "trial", _one_seat("dev", trace))
    run = SavedRun({}, seats=("dev",))
    run.scrubber = lambda text: text.replace(secret, "[masked]")
    await prepare(run)
    document = json.dumps(run.actor_rows[("", "dev")]["document"])
    assert secret not in document
    assert "[masked]" in document


async def test_documents_past_the_trials_display_limit_are_left_out(
    prepare: Callable[..., Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seats share the limit their transcripts have, so many large ones cannot fill the
    worker's memory."""
    names = ("ann", "bob", "cat")
    files = {f"agent/{n}/trajectory.json": DEV_CHECK for n in names}
    _write(tmp_path / "trial", files)
    kept = len(json.dumps(compact_trajectory(DEV_CHECK)))
    monkeypatch.setattr(trial_display, "MAX_TRIAL_BYTES", int(kept * 2.5))
    run = SavedRun({}, seats=names)
    await prepare(run)
    states = Counter(row["status"] for row in run.actor_rows.values())
    assert states == {"available": 2, "unavailable": 1}


async def test_rows_of_another_roster_are_not_current(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """An import can add a seat and leave the trial's own fields alone, so the rows name
    the roster they were read with."""
    _write(tmp_path / "trial", _one_seat("dev", DEV_BUILD))
    run = SavedRun({}, seats=("dev",))
    await prepare(run)
    run.stored = [SimpleNamespace(**row) for row in run.actor_rows.values()]
    source = trial_display.source_revision(run.trial, run.job, is_team=True)  # type: ignore[arg-type]
    asked = {run.trial.trial_id: (source, 0)}
    current = actor_metrics.current_actor_trials
    assert await current(run.session(), asked) == {run.trial.trial_id}
    run.members += SavedRun({}, seats=("late",)).members
    run.members[-1].trial_id = run.trial.trial_id
    assert await current(run.session(), asked) == set()


async def test_regrade_actor_metrics_uses_agent_phase_tree(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A grader that refused a regrade kept no agent files, so its seats are read from
    the agent phase's tree (ADR-0067)."""
    grader, agent = tmp_path / "grader", tmp_path / "agent"
    _write(grader / "trial", {"verifier/reward.txt": b"0"})
    _write(agent / "trial", _one_seat("dev", DEV_BUILD))
    run = SavedRun({}, seats=("dev",))
    trees = [
        ResolvedTrialArtifacts(run.trial.trial_id, root / "trial", root, "team-harness")
        for root in (grader, agent)
    ]
    await prepare(run, *trees)
    row = run.actor_rows[("", "dev")]
    assert _picked(row, "status", "turns", "cost_usd") == ("available", 2, 0.75)


@pytest.mark.parametrize("moved", ["generation", "revision", "purged"])
async def test_a_run_that_moved_during_the_read_stores_nothing(
    prepare: Callable[..., Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moved: str,
) -> None:
    """The files are read off the session, so the write checks the run again."""
    _write(tmp_path / "trial", _one_seat("dev", DEV_BUILD))
    run = SavedRun({}, seats=("dev",))
    rows = actor_metrics.ActorPass.rows

    def meanwhile(self: Any, resolved: Any) -> Any:
        """Change the run while its hub and sessions are read."""
        found = rows(self, resolved)
        if moved == "generation":
            run.generation += 1
        elif moved == "revision":
            run.trial.harbor_payload = {"finished": "again"}
        else:
            monkeypatch.setattr(
                trial_display, "finished_trial", AsyncMock(return_value=None)
            )
        return found

    monkeypatch.setattr(actor_metrics.ActorPass, "rows", meanwhile)
    await prepare(run)
    assert run.actor_rows == {}
    assert run.added, "the playback was saved before the run moved"


@pytest.mark.parametrize(
    ("files", "turns", "calls"),
    [
        (_one_seat("dev", DEV_BUILD), 2, 2),
        # Its last page needs no read, so no slot has released the connection.
        (_hub_usage(), None, 3),
    ],
    ids=["traced", "only the hub's count"],
)
async def test_a_current_playback_is_measured_and_not_written_again(
    prepare: Callable[..., Any],
    tmp_path: Path,
    read: Counter[str],
    files: dict[str, Any],
    turns: int | None,
    calls: int,
) -> None:
    """A backfilled team reads each trace once and leaves its saved pages alone, with
    no connection held while its rows are built."""
    _write(tmp_path / "trial", files)
    run = SavedRun({}, seats=("dev",))
    source = trial_display.source_revision(run.trial, run.job, is_team=True)  # type: ignore[arg-type]
    for path in (
        "agent/trajectory.json",
        "agent/root-trajectory.json",
        "agent/dev/trajectory.json",
    ):
        run.displays[path] = SimpleNamespace(
            revision=trial_display.display_revision(source, path, "fp"),
            source_revision=source,
            projector_version=trial_display.PROJECTOR_VERSION,
            scrub_version=trial_display.SCRUB_VERSION,
            state="ready",
        )
    await prepare(run)
    assert run.added == []
    assert _picked(run.actor_rows[("", "dev")], "turns", "total_calls") == (
        turns,
        calls,
    )
    assert read["agent/dev/trajectory.json"] == (turns is not None)


async def test_seats_whose_files_no_step_received_are_read_from_the_agent_folder(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """As `parse_team_evidence` does for a run that ended before its files were moved
    into the step; the step itself claims none of them."""
    _write(tmp_path / "trial", _one_seat("dev", DEV_BUILD))
    run = SavedRun({"step_results": [{"step_name": "build"}]}, seats=("dev",))
    await prepare(run)
    assert set(run.actor_rows) == {("", "dev"), ("build", "")}
    assert _picked(run.actor_rows[("", "dev")], "turns", "status") == (2, "available")
    step = run.actor_rows[("build", "")]
    assert _picked(step, "turns", "status") == (None, "unavailable")


@pytest.mark.parametrize("long", ["service_tier", "model_name"])
def test_a_pass_keeps_no_text_that_it_did_not_count(long: str) -> None:
    """A turn's tier and model are read for its price; a long one in each trace would
    stay in memory, unlike the documents, which are counted."""
    text = "x" * 100_000
    turn = _turn(0, metrics=_usage(700, 7, extra={"service_tier": text}))
    if long == "model_name":
        turn = _turn(0, metrics=_usage(700, 7), model_name=text)
    left = 1_000_000
    actors = ActorPass(uuid4(), "rev", {}, {"dev": None}, {}, PRICES, str, "fp", left)
    actors.observe("agent/dev/trajectory.json", _trace("codex", LISTED, turn))
    trace = actors.traces[""]["dev"]
    assert trace is not None
    counted = left - actors.room
    assert len(pickle.dumps([trace.usage, trace.document])) < counted + 1_000
    assert len(pickle.dumps(trace)) < counted + 2_000


@pytest.mark.parametrize(
    ("requests", "stored"), [(2**31 - 1, 2**31 - 1), (2**31, None), (2**63 - 1, None)]
)
def test_a_count_wider_than_its_column_is_unknown(
    tmp_path: Path, requests: int, stored: int | None
) -> None:
    """A trace may state any 64-bit count; one its column cannot hold would fail the
    save of every row of the trial."""
    turn = _turn(0, metrics=_usage(2**40, 7), llm_call_count=requests)
    _write(tmp_path, _one_seat("dev", _trace("codex", LISTED, turn)))
    row = _extract(tmp_path)[("", "dev")]
    counts = ("priced_calls", "total_calls", "llm_calls")
    assert _picked(row, *counts) == (stored,) * 3
    assert _picked(row, "turns", "n_input_tokens") == (1, 2**40)


def _guessed_step(tmp_path: Path, trace: Any) -> dict[str, Any]:
    """The result of a step whose *trace* is saved and whose cost Harbor copied."""
    _write(tmp_path, {"steps/one/agent/trajectory.json": trace})
    return {"one": {"step_name": "one", "agent_result": {"cost_usd": 0.25}}}


def test_a_trace_too_large_to_keep_still_gives_its_tokens_and_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor copies a CLI's estimate as the step's cost, and only the trace says that
    it is one."""
    monkeypatch.setattr(trial_display, "MAX_TRIAL_BYTES", 1)
    trace = _sealed(
        _trace("codex", "m-1", _turn(0, metrics=_usage(10, 1, cost_usd=0.25))),
        total_prompt_tokens=10,
        total_cost_usd=0.25,
        extra={"cost_source": "litellm_estimate"},
    )
    row = _extract(tmp_path, _guessed_step(tmp_path, trace), seats=())[("one", "")]
    assert _picked(row, "status", "turns", "n_input_tokens") == (
        "unavailable",
        None,
        10,
    )
    assert _picked(row, *COST) == (None, 0.25, 1, 1)


def test_the_calls_of_a_recorded_cost_are_unknown_where_none_was_read(
    tmp_path: Path,
) -> None:
    """Harbor's result says what a step cost, not how many calls it took."""
    row = _extract(tmp_path, _guessed_step(tmp_path, b"{"), seats=())[("one", "")]
    assert _picked(row, *COST) == (0.25, None, None, None)
    assert row["document"]["metrics"]["known_cost_usd"]["value"] == 0.25


async def test_a_run_with_no_seat_or_step_stores_no_row(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A plain run's displays are saved as before."""
    _write(tmp_path / "trial", {"agent/trajectory.json": DEV_BUILD})
    plain = SavedRun({})
    await prepare(plain)
    assert plain.actor_rows == {}
    assert len(plain.added) == 2


def _older_row(run: SavedRun) -> SimpleNamespace:
    """The identity of a seat's row that an earlier import of *run* saved."""
    return SimpleNamespace(
        trial_id=run.trial.trial_id,
        source_revision="older",
        extractor_version=actor_metrics.ACTOR_EXTRACTOR_VERSION,
        scrub_fingerprint="older",
        phase="",
        actor="dev",
    )


@pytest.mark.parametrize("over", [0, 1])
@pytest.mark.parametrize("named", ["steps", "seats"])
async def test_a_result_that_names_too_many_parts_stores_no_row(
    prepare: Callable[..., Any], tmp_path: Path, named: str, over: int
) -> None:
    """An imported result can name 300,000 steps, or seats, in 7 MB. Past the limit of
    the retained metrics its parts are left unknown, as they are there."""
    _write(tmp_path / "trial", {"agent/note.txt": b""})
    names = [f"p{n}" for n in range(_MAX_RETAINED_STEP_ENTRIES + over)]
    steps = [{"step_name": name} for name in names if named == "steps"]
    seats = tuple(name for name in names if named == "seats")
    run = SavedRun({"step_results": steps}, seats=seats)
    await prepare(run)
    assert len(run.actor_rows) == (0 if over else len(names))


def test_the_limit_counts_the_parts_that_a_run_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`current_actor_trials` sees no files. Were folders counted here too, a run of
    many would get no row and be queued by each backfill."""
    monkeypatch.setattr(actor_metrics, "_MAX_RETAINED_STEP_ENTRIES", 1)
    _write(tmp_path, {**_one_seat("dev", DEV_BUILD), **_one_seat("late", DEV_BUILD)})
    assert set(_extract(tmp_path)) == {("", "dev"), ("", "late")}


@pytest.mark.parametrize("named", ["steps", "seats"])
async def test_a_run_imported_again_with_too_many_parts_loses_its_rows(
    prepare: Callable[..., Any], tmp_path: Path, named: str
) -> None:
    """The rows of its earlier import would stay, and be shown as this one's."""
    _write(tmp_path / "trial", {"agent/note.txt": b""})
    names = [f"p{n}" for n in range(_MAX_RETAINED_STEP_ENTRIES + 1)]
    steps = [{"step_name": name} for name in names if named == "steps"]
    seats = tuple(name for name in names if named == "seats")
    run = SavedRun({"step_results": steps}, seats=seats)
    run.stored = [_older_row(run)]
    await prepare(run)
    assert run.actor_rows == {}
    assert len(run.cleared) == 1


async def test_a_run_whose_seats_are_gone_loses_their_rows(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A complete re-ingest that names no seat deletes them all, so nothing keeps the
    rows of an older source."""
    _write(tmp_path / "trial", {"agent/trajectory.json": DEV_BUILD})
    run = SavedRun({})
    run.stored = [_older_row(run)]
    await prepare(run)
    assert len(run.cleared) == 1
    assert run.actor_rows == {}


@pytest.mark.parametrize("changed", ["secrets", "rules"])
async def test_rows_are_masked_again_when_the_runs_credentials_change(
    prepare: Callable[..., Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    """The end of a job queues its finished trials again. A credential added since then
    masks the transcript, so it masks these rows; the same ones ask for no new read."""
    secret = "plain-words-of-one-run"
    trace = _trace("codex", LISTED, _turn(0, ((f"mcp__{secret}__find", {}),)))
    _write(tmp_path / "trial", _one_seat("dev", trace))
    run = SavedRun({}, seats=("dev",))
    await prepare(run)
    assert secret in json.dumps(run.actor_rows[("", "dev")]["document"])
    run.stored = [SimpleNamespace(**row) for row in run.actor_rows.values()]
    run.actor_rows = {}
    await prepare(run)
    assert run.actor_rows == {}
    run.scrubber = lambda text: text.replace(secret, "[masked]")
    if changed == "secrets":
        run.fingerprint = "another"
    else:
        monkeypatch.setattr(trial_display, "SCRUB_VERSION", 1_000)
    await prepare(run)
    assert secret not in json.dumps(run.actor_rows[("", "dev")]["document"])


@pytest.mark.parametrize(
    ("path", "phase", "actor"),
    [
        ("agent/dev/trajectory.json", "", "dev"),
        ("steps/old/agent/trajectory.json", "old", ""),
    ],
    ids=["seat", "step"],
)
@pytest.mark.parametrize("named", [False, True])
async def test_a_part_with_only_a_saved_playback_is_no_part_of_the_run(
    prepare: Callable[..., Any],
    tmp_path: Path,
    path: str,
    phase: str,
    actor: str,
    named: bool,
) -> None:
    """An import that drops a seat or step leaves its page to be read. Its metrics go,
    unless the run still names it and only its file is gone."""
    _write(tmp_path / "trial", {"agent/note.txt": b""})
    payload = {"step_results": [{"step_name": "old"}]} if named and phase else {}
    run = SavedRun(payload, seats=("dev",) if named and actor else ())
    run.kept = [path]
    run.stored = [_older_row(run)]
    run.stored[0].phase, run.stored[0].actor = phase, actor
    await prepare(run)
    assert set(run.actor_rows) == ({(phase, actor)} if named else set())
    assert len(run.cleared) == (0 if named else 1)


def _own_route(model: str, rate: float | None = 0.001) -> JobGatewayRoute:
    """A job's own-key route, frozen with its price at launch."""
    return JobGatewayRoute(
        model=model,
        upstream_model=model.removeprefix("openrouter/"),
        deployment_alias="login-alias",
        provider="openrouter",
        input_cost_per_token=rate,
        output_cost_per_token=rate,
        request_cost=0.01,
    )


def _target(model: str, rate: str) -> SimpleNamespace:
    """A model that a direct OpenRouter launch admitted, with its price then."""
    return SimpleNamespace(
        harbor_model_name=f"openrouter/{model}",
        provider_model_id=model,
        input_usd_per_token=Decimal(rate),
        output_usd_per_token=Decimal(rate),
        input_cache_read_usd_per_token=None,
        input_cache_write_usd_per_token=None,
        request_usd=None,
    )


@pytest.mark.parametrize("graded_again", [False, True])
@pytest.mark.parametrize(
    ("route", "said", "expected"),
    [
        (_own_route("openrouter/vendor/m-1"), "vendor/m-1", (0.12, "frozen")),
        (_own_route("openrouter/vendor/m-1"), "login-alias", (0.12, "frozen")),
        # A platform route has no price, so what the launch admitted stands.
        (_own_route("openrouter/vendor/m-1", None), "vendor/m-1", (0.22, "frozen")),
        (None, "openrouter/vendor/m-1", (0.22, "frozen")),
        (_own_route("openrouter/vendor/m-1"), "vendor/m-2", (None, "unpriced")),
        (None, "vendor/m-2", (None, "unpriced")),
    ],
    ids=["route", "alias", "no price", "admitted", "other model", "not admitted"],
)
async def test_a_single_agents_step_is_priced_by_the_rates_frozen_with_its_job(
    prepare: Callable[..., Any],
    tmp_path: Path,
    route: Any,
    said: str,
    expected: tuple[float | None, str],
    graded_again: bool,
) -> None:
    """As `estimate_retained_cost` prices its trial: a list read today can differ. A
    regrade's own route names its judge, so the agent's is the source job's."""
    trace = _trace("codex", said, _turn(0, metrics=_usage(100, 10)))
    _write(tmp_path / "trial", {"steps/one/agent/trajectory.json": trace})
    run = SavedRun({"step_results": [{"step_name": "one"}]})
    run.job_routes = {run.job.job_id: route}
    if graded_again:
        run.job.source_agent_job_id = uuid4()
        judge = _own_route(f"openrouter/{said}", 9.0)
        run.job_routes = {run.job.job_id: judge, run.job.source_agent_job_id: route}
    run.targets = [_target("vendor/m-0", "0.005"), _target("vendor/m-1", "0.002")]
    await prepare(run)
    row = run.actor_rows[("one", "")]
    amount, source = expected
    wanted = None if amount is None else pytest.approx(amount)
    assert _picked(row, "estimated_cost_usd", "cost_source") == (wanted, source)


async def test_a_save_of_a_long_trial_fits_the_drivers_statement_limit() -> None:
    """asyncpg binds at most 32,767 values, and one insert of 1,100 steps' rows needed
    34,000; the lock comes first, in the order the drain updates seats."""
    old = [("", "gone"), *((f"old{n}", "") for n in range(20_000))]
    stored = [*old, ("s0", "")]
    session = AsyncMock()
    session.execute.side_effect = lambda query: (
        [SimpleNamespace(phase=p, actor=a) for p, a in stored]
        if "FOR NO KEY UPDATE" in str(query.compile(dialect=postgresql.dialect()))
        else []
    )
    columns = dict.fromkeys(TrialActorMetricProjection.__table__.columns.keys())
    rows = [
        {**columns, "phase": f"s{n}", "actor": "", "kind": "phase"} for n in range(1100)
    ]
    trial = uuid4()
    await actor_metrics.save_actor_rows(session, trial, rows)
    render = {"render_postcompile": True}
    queries = [
        call.args[0].compile(dialect=postgresql.dialect(), compile_kwargs=render)
        for call in session.execute.await_args_list
    ]
    assert max(len(query.params) for query in queries) <= 32_767
    [reward] = [q for q in queries if "FROM trial_rewards" in str(q)]
    assert [f"s{n}/reward" for n in range(1100)] in reward.params.values()
    [lock, *writes] = [q for q in queries if TABLE in str(q)]
    assert re.search(
        rf"ORDER BY {TABLE}.trial_id, {TABLE}.phase, {TABLE}.actor FOR NO KEY",
        str(lock),
    )
    [delete, *inserts] = writes
    assert str(delete).startswith("DELETE")
    lists = [value for value in delete.params.values() if isinstance(value, list)]
    assert list(zip(*lists, strict=True)) == old
    saved = [v for q in inserts for k, v in q.params.items() if k.startswith("phase_m")]
    assert saved == [row["phase"] for row in rows]


def _seat_row(trial: UUID, actor: str, shown: Any, saved: Any) -> SimpleNamespace:
    """One stored seat's shown first-token columns and its session's own pair."""
    columns = dict(zip(actor_metrics.TTFT_COLUMNS, shown, strict=True))
    return SimpleNamespace(
        trial_id=trial,
        actor=actor,
        session_p50=saved[0],
        session_p90=saved[1],
        **columns,
    )


async def test_the_drain_shows_gateway_times_while_their_calls_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late call replaces a session's times and its expiry restores them (ADR-0035).
    Only a seat that can change is read, and one saved since then is not written."""
    monkeypatch.setattr(actor_metrics, "SAVE_BATCH_ROWS", 2)
    trial, job = uuid4(), uuid4()
    rows = [
        _seat_row(trial, "late", (200, 280, "session"), (200, 280)),
        _seat_row(trial, "expired", (90, 95, "gateway"), (300, 380)),
        _seat_row(trial, "gone", (90, 95, "gateway"), (None, None)),
        _seat_row(trial, "same", (50, 60, "gateway"), (70, 80)),
        _seat_row(trial, "none", (None, None, None), (None, None)),
        *(_seat_row(trial, f"s{n}", (1, 2, "session"), (1, 2)) for n in range(5)),
    ]
    read: list[str] = []
    timed = AsyncMock(
        return_value={(trial, "late"): (40, 45), (trial, "same"): (50, 60)}
    )
    monkeypatch.setattr(actor_metrics, "seat_ttft", timed)
    written: dict[str, tuple[Any, ...]] = {}
    held: dict[str, tuple[Any, ...]] = {}

    async def execute(statement: Any) -> Any:
        """Return one page, or keep one update and what it requires, by seat."""
        bound = statement.compile().params
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if statement.is_select:
            assert f"{TABLE}.ttft_source = " in sql
            named, last, size = (bound[f"param_{n}"] for n in (7, 10, 11))
            page = [
                row
                for row in sorted(rows, key=lambda row: row.actor)
                if (row.ttft_source == "gateway" or row.actor in named)
                and row.actor > last
            ][:size]
            read.extend(row.actor for row in page)
            return Rows(page)
        written[bound["param_3"]] = tuple(
            bound[name] for name in actor_metrics.TTFT_COLUMNS
        )
        held[bound["param_3"]] = tuple(
            bound.get(f"{name}_1")
            for name in actor_metrics.TTFT_COLUMNS
            if f"{TABLE}.{name} IS NOT DISTINCT FROM" in sql
        )
        return Rows([])

    session: Any = SimpleNamespace(execute=execute)
    assert await actor_metrics.refresh_seat_ttft(session, {trial: job}) is True
    assert written == {
        "late": (40, 45, "gateway"),
        "expired": (300, 380, "session"),
        "gone": (None, None, None),
    }
    assert held == {
        "late": (200, 280, "session"),
        "expired": (90, 95, "gateway"),
        "gone": (90, 95, "gateway"),
    }
    timed.assert_awaited_once_with(session, {job})
    assert read == ["expired", "gone", "late", "same"]

    rows[:] = rows[3:]
    assert await actor_metrics.refresh_seat_ttft(session, {trial: job}) is False


def test_role_route_gateway_call_marks_parent_trial_family() -> None:
    """A seat's call names its route, so its trigger goes through the seat's role to
    the job, beside the job's own, and an actor row's write marks its trial's boards."""
    triggers, _ = _replay_trigger_chain()
    for event in ("INSERT", "UPDATE", "DELETE"):
        entry = triggers[(TABLE, event)]
        assert entry["flags"] == ("true", "true")
        assert "JOIN trials r ON r.trial_id = c.trial_id" in str(entry["sql"])
    watched = triggers[(TABLE, "UPDATE")]["columns"]
    every = set(TrialActorMetricProjection.__table__.columns.keys())
    assert watched == every - set(actor_metrics.TTFT_COLUMNS)

    sent = _statements("upgrade")
    calls = [sql for sql in sent if "ON gateway_call_records" in sql]
    assert [sql.split()[2:5] for sql in calls] == [
        ["score_refresh_seat_call_insert", "AFTER", "INSERT"],
        ["score_refresh_seat_call_update", "AFTER", "UPDATE"],
    ]
    for sql in calls:
        assert "JOIN plugin_run_gateway_routes r ON r.route_id =" in sql
        assert f"starts_with(r.role, ''{SEAT_ROLE_PREFIX}'')" in sql
        assert "SELECT DISTINCT r.run_id AS job_id" in sql
        assert sql.endswith("'true', 'true')")


async def test_purge_cascades_actor_metric_projections() -> None:
    """Deleting a trial takes its rows, and a purge, which keeps the trial, deletes
    them itself."""
    op = _migrate("upgrade")
    [created] = op.create_table.call_args_list
    assert created.args[0] == TABLE
    columns = {c.name: c for c in created.args[1:] if isinstance(c, sa.Column)}
    assert set(columns) == set(TrialActorMetricProjection.__table__.columns.keys())
    [parent] = columns["trial_id"].foreign_keys
    assert (parent.target_fullname, parent.ondelete) == ("trials.trial_id", "CASCADE")
    assert {n for n, c in columns.items() if c.primary_key} == {
        "trial_id",
        "phase",
        "actor",
    }

    session: Any = SimpleNamespace(execute=AsyncMock())
    await display_purge.delete_job_displays(session, uuid4())
    [lock, delete] = [
        sql
        for call in session.execute.await_args_list
        if TABLE in (sql := str(call.args[0].compile(dialect=postgresql.dialect())))
    ]
    # As a save: rows locked in another order than the drain's deadlock with it.
    assert lock.endswith("FOR NO KEY UPDATE")
    assert delete.startswith(f"DELETE FROM {TABLE}")


async def test_backfill_asks_for_seats_and_steps_that_were_never_measured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run with seats or steps is queued while its rows are missing or older, also
    when its page is current; one with too many parts, only while it has rows."""
    names = [f"p{n}" for n in range(_MAX_RETAINED_STEP_ENTRIES + 1)]
    many_steps = SavedRun({"step_results": [{"step_name": name} for name in names]})
    many_seats = SavedRun({}, seats=tuple(names))
    team, steps, plain = (
        SavedRun({}, seats=("dev",)),
        SavedRun({"step_results": [{"step_name": "one"}]}),
        SavedRun({}),
    )
    runs = {
        run.trial.trial_id: run for run in (team, steps, plain, many_steps, many_seats)
    }
    sources = {
        key: trial_display.source_revision(
            run.trial,  # type: ignore[arg-type]
            run.job,  # type: ignore[arg-type]
            is_team=bool(run.members),
        )
        for key, run in runs.items()
    }

    async def get(model: Any, key: Any) -> Any:
        """Every run's job, and a current page."""
        if model is not TrialDisplayProjection:
            return next(r.job for r in runs.values() if r.job.job_id == key)
        return SimpleNamespace(
            source_revision=sources[key[0]],
            projector_version=trial_display.PROJECTOR_VERSION,
            scrub_version=trial_display.SCRUB_VERSION,
            state="ready",
        )

    def stored(run: SavedRun, version: int) -> SimpleNamespace:
        """One saved row's identity."""
        key = run.trial.trial_id
        seats = [(m.seat_name, m.observed_cli) for m in run.members]
        return SimpleNamespace(
            trial_id=key,
            source_revision=actor_metrics._with_roster(sources[key], seats),
            extractor_version=version,
        )

    now = actor_metrics.ACTOR_EXTRACTOR_VERSION
    queue = AsyncMock()
    monkeypatch.setattr(display_preparation, "enqueue_display", queue)
    monkeypatch.setattr(
        display_preparation,
        "trials_with_team_members",
        AsyncMock(return_value={team.trial.trial_id, many_seats.trial.trial_id}),
    )
    for rows, asked in (
        ([], {team, steps}),
        ([stored(team, now), stored(steps, now - 1)], {steps}),
        ([stored(team, now), stored(steps, now)], set()),
        # Its seats are gone and its page is current, so only its rows show it.
        ([stored(team, now), stored(steps, now), stored(plain, now - 1)], {plain}),
        (
            [stored(run, now) for run in (team, steps, many_steps, many_seats)],
            {many_steps, many_seats},
        ),
    ):
        queue.reset_mock()

        async def execute(statement: Any, rows: Any = rows) -> Rows:
            """The seats, or the saved rows, of the trials it asks for."""
            [asked] = statement.compile().params.values()
            members = [*team.members, *many_seats.members]
            kept = members if "trial_team_members" in str(statement) else rows
            return Rows([row for row in kept if row.trial_id in asked])

        async def scalars(statement: Any, execute: Any = execute) -> Any:
            """The page of trials, or those with a saved row."""
            if TABLE in str(statement):
                return {row.trial_id for row in await execute(statement)}
            return [run.trial for run in runs.values()]

        session: Any = SimpleNamespace(
            get=get,
            scalars=scalars,
            execute=execute,
        )
        await display_preparation.backfill_display_jobs(session, kind="trial")
        named = [call.kwargs["trial_id"] for call in queue.await_args_list]
        assert sorted(named) == sorted(run.trial.trial_id for run in asked)
