"""Live workflow batches: numbering, crash recovery, masking, ends and who may send."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from operator import and_, eq
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from google.api_core.exceptions import Forbidden, NotFound
from google_identity_support import JOB, settings, token, trust_google_key
from pydantic import ValidationError
from selected_reads_support import selected_rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import operators
from sqlalchemy.sql.dml import Insert

from ge_api import deps
from ge_api.db.tables import (
    RefinementJob,
    RefinementRound,
    TraceFolder,
    TraceRun,
    TraceSession,
    WorkflowRunEvent,
    WorkflowRunEventCall,
)
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_api.main import _validation_error_without_echo
from ge_api.routers import internal_refinement, workflows
from ge_api.services import refinement_jobs, run_end_calls, trace_ingest
from ge_api.services.live_changes import readable_subjects
from ge_api.services.refinement_collected import end_collected
from ge_api.services.trace_ingest import (
    BatchRefused,
    RunEnd,
    RunNotFound,
    RunSource,
    SessionBatch,
    WorkflowGone,
    run_folder,
)
from ge_cli_core.codex_session import project_codex_session
from ge_core.config import Settings, StorageBackend, StorageSettings
from ge_core.gcp_batch.objects import GcsNamedObjectStore, LocalNamedObjectStore
from ge_core.live_relay import (
    _BATCH_NAME,
    LiveRelayReader,
    workflow_batch_name,
    workflow_run_prefix,
)
from ge_core.live_trajectory import LiveStepBatch
from ge_core.ports.identity import Principal, Role

WORKFLOW = UUID(int=1)
OWNER = "owner"
KEY = "ge-sk-abc123.secret"
CREDENTIAL = "sk-ant-api03-" + "A1b2C3d4" * 11 + "-abcdefAA"


def _value(part: Any, rows: dict[str, Any]) -> Any:
    """What a column or a bound value of a condition is worth for *rows*."""
    if isinstance(part, sa.BindParameter):
        return part.value
    return getattr(rows[part.table.name], part.name, None)


def _holds(condition: Any, rows: dict[str, Any]) -> bool:
    """Whether a statement's own condition is true of *rows*, one for each table."""
    if condition is None or isinstance(condition, sa.True_):
        return True
    if condition.operator is operators.is_true:
        return bool(_value(condition.element, rows))
    if isinstance(condition, sa.BooleanClauseList) and condition.operator is and_:
        return all(_holds(part, rows) for part in condition.clauses)
    assert condition.operator is eq, f"the fake cannot judge {condition}"
    left, right = _value(condition.left, rows), _value(condition.right, rows)
    return left is not None and left == right


class Database:
    """The rows of some workflows in memory. A select gets what its own joins and
    conditions pick, so one that names the wrong row, or too many, is seen."""

    def __init__(self) -> None:
        """Start with one empty workflow and no open connection."""
        self.work: list[GatewayCallWork] = []
        self.rows: dict[str, list[Any]] = {
            "trace_folders": [TraceFolder(folder_id=WORKFLOW, owner_id=OWNER)],
            "trace_folder_shares": [],
            "refinement_rounds": [],
            "refinement_jobs": [],
            "trace_runs": [],
            "trace_sessions": [],
            "workflow_run_events": [],
            "workflow_run_event_calls": [],
            "gateway_call_work": self.work,
        }
        self.taken_folder: str | None = None
        self.subjects: list[str] = []
        self.uploads: list[int] = []
        self.failing_uploads = 0
        self.open = 0

    @property
    def run(self) -> TraceRun | None:
        """The first run made."""
        return next(iter(self.rows["trace_runs"]), None)

    @property
    def session(self) -> TraceSession | None:
        """The first session made."""
        return next(iter(self.rows["trace_sessions"]), None)

    @asynccontextmanager
    async def __call__(self):
        """Lend a session and count it as open until it is given back."""
        self.open += 1
        try:
            yield self
        finally:
            self.open -= 1

    @asynccontextmanager
    async def begin(self):
        """A transaction: the statements act at once, but a logged call whose workflow
        is gone breaks its foreign key at the end."""
        yield self
        folders = {row.folder_id for row in self.rows["trace_folders"]}
        if any(row.workflow_id not in folders for row in _calls(self)):
            _calls(self).clear()
            raise IntegrityError(None, None, Exception("the workflow is gone"))

    begin_nested = begin

    def add(self, row: GatewayCallWork | WorkflowRunEventCall) -> None:
        """Keep a logged call, or a cleanup request made after the workflow is gone."""
        if isinstance(row, WorkflowRunEventCall):
            _calls(self).append(row)
        else:
            self.work.append(row)

    async def flush(self) -> None:
        """Rows are the live objects, so a flush changes nothing."""

    def _joined(self, source: Any) -> list[dict[str, Any]]:
        """Every combination of rows a FROM clause gives, by table name."""
        if not isinstance(source, sa.Join):
            return [{source.name: row} for row in self.rows[source.name]]
        joined = []
        other: Any = source.right
        for left in self._joined(source.left):
            both = [left | right for right in self._joined(other)]
            matches = [rows for rows in both if _holds(source.onclause, rows)]
            joined += matches or [left | {other.name: None}] * source.isouter
        return joined

    def _select(self, statement: Any) -> list[tuple[Any, ...]]:
        """The rows a select returns: whole objects, or the columns it names."""
        (source,) = statement.get_final_froms()
        found = [
            rows for rows in self._joined(source) if _holds(statement.whereclause, rows)
        ]
        wanted = [
            (each["entity"].__tablename__, each["name"], each["expr"] is each["entity"])
            for each in statement.column_descriptions
        ]
        return [
            tuple(
                rows[table] if whole else getattr(rows[table], name, None)
                for table, name, whole in wanted
            )
            for rows in found
        ]

    async def execute(self, statement: Any) -> Any:
        """Record a notice, or answer a select that expects one row at most."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if "pg_notify" in str(compiled):
            for value in compiled.params.values():
                named = value if isinstance(value, list) else [value]
                self.subjects.extend(
                    one for one in named if isinstance(one, str) and ":" in one
                )
            return None
        found = self._select(statement)
        assert len(found) <= 1, "one_or_none would raise"
        return SimpleNamespace(one_or_none=lambda: found[0] if found else None)

    async def scalar(self, statement: Any) -> Any:
        """Insert a row unless its key is taken, or return a select's first value."""
        if isinstance(statement, Insert):
            return self._insert(statement)
        found = self._select(statement)
        return found[0][0] if found else None

    def _insert(self, statement: Any) -> UUID | None:
        """Keep the row and return its id, or None when a unique key is taken."""
        compiled = statement.compile(dialect=postgresql.dialect())
        values, table = dict(compiled.params), statement.table.name
        kept = self.rows[table]
        if table == "trace_sessions":
            key = ("run_id", "cli", "cli_session_id")
            if any(all(getattr(row, k) == values[k] for k in key) for row in kept):
                return None
            counts = ("last_batch", "step_count", "byte_count", "metered_bytes")
            session = TraceSession(**values, **dict.fromkeys(counts, 0))
            kept.append(session)
            return session.session_id
        if table == "workflow_run_events":
            if any(row.run_id == values["run_id"] for row in kept):
                if "ON CONFLICT (run_id) DO NOTHING" not in str(compiled):
                    raise IntegrityError(None, None, Exception("the key is taken"))
                return None
            event = WorkflowRunEvent(**values)
            kept.append(event)
            return event.event_id
        taken = values["folder"] == self.taken_folder
        for unique in ("name", "folder"):
            key = ("workflow_id", "lane", unique)
            taken |= any(all(getattr(r, k) == values[k] for k in key) for r in kept)
        if taken:
            if "ON CONFLICT DO NOTHING" not in str(compiled):
                raise IntegrityError(None, None, Exception("the key is taken"))
            return None
        run = TraceRun(**values)
        kept.append(run)
        return run.run_id

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each row a select returns."""
        if isinstance(statement, sa.CompoundSelect):
            return [
                row[0]
                for row in selected_rows(
                    statement,
                    self.rows["trace_folders"] + self.rows["trace_folder_shares"],
                )
            ]
        return [found[0] for found in self._select(statement)]


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Database:
    """A workflow with no runs, whose recorded upload volume is kept."""
    database = Database()

    keys: set[UUID] = set()

    async def record(
        _session, _user, _transfer, _subject, n_bytes, *, upload_id: UUID | None = None
    ) -> bool:
        """Keep the bytes of one upload event, unless its key was recorded before or
        the database is to fail it, which the real one reports and does not raise."""
        if database.failing_uploads:
            database.failing_uploads -= 1
            return False
        if upload_id is None or upload_id not in keys:
            database.uploads.append(n_bytes)
        if upload_id is not None:
            keys.add(upload_id)
        return True

    async def folder(session: Database, folder_id: UUID) -> None:
        """Name the runs-list notice without the reader query behind it."""
        session.subjects.append(f"trace_folder:{folder_id}")

    monkeypatch.setattr(trace_ingest, "record_upload", record)
    monkeypatch.setattr("ge_api.services.live_changes.notify_trace_folder", folder)
    return database


@pytest.fixture
def store(tmp_path: Path) -> LocalNamedObjectStore:
    """The local batch store."""
    return LocalNamedObjectStore(tmp_path)


def _batch(number: int, *step_ids: int, text: str = "hi", **more: Any) -> SessionBatch:
    """Batch *number* of the one test session, holding *step_ids*."""
    steps = [{"step_id": i, "source": "agent", "message": text} for i in step_ids]
    return SessionBatch(
        run="r", cli="claude-code", session="s", batch=number, steps=steps, **more
    )


async def _add(
    database: Database, store: Any, batch: SessionBatch, workflow: UUID = WORKFLOW
) -> Any:
    """Send *batch* as a request of 100 bytes."""
    return await trace_ingest.add_batch(
        database,  # type: ignore[arg-type]
        store,
        workflow,
        batch,
        n_bytes=100,
    )


def _events(database: Database) -> list[WorkflowRunEvent]:
    """Every run-ended event kept."""
    return database.rows["workflow_run_events"]


def _calls(database: Database) -> list[WorkflowRunEventCall]:
    """The calls in the workflow's log."""
    return database.rows["workflow_run_event_calls"]


def _live(database: Database) -> str:
    """The reader's prefix for the one run, from its own row."""
    run = database.run
    assert run is not None
    return f"{workflow_run_prefix(OWNER, WORKFLOW, run.lane, run.folder)}live/"


async def _names(store: LocalNamedObjectStore) -> list[str]:
    """Every stored batch's file name."""
    return [name.rsplit("/", 1)[-1] async for name in store.names("")]


def _priced_step(step_id: int, model: str) -> dict[str, Any]:
    """An agent step whose usage the published table can price."""
    return {
        "step_id": step_id,
        "source": "agent",
        "model_name": model,
        "message": "ok",
        "metrics": {
            "prompt_tokens": 1_000_000,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "extra": {"cache_creation_input_tokens": 0},
        },
    }


def test_a_cancelled_zero_token_step_on_an_unpriced_model_costs_nothing() -> None:
    """A reply with every token count zero costs nothing, whatever its model.
    The metrics are what the Pi reader builds from `ZERO_USAGE`."""
    step = {
        "step_id": 1,
        "source": "agent",
        "model_name": "deepseek-flash",
        "message": "",
        "metrics": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "extra": {"cache_creation_input_tokens": 0, "reasoning_tokens": 0},
        },
    }
    assert trace_ingest._step_cost(step) == 0.0


def test_a_zero_step_with_no_cache_write_key_costs_nothing() -> None:
    """A reader that sends no cache-write count still costs nothing at zero."""
    step = {
        "step_id": 1,
        "source": "agent",
        "model_name": "deepseek-flash",
        "message": "",
        "metrics": {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0},
    }
    assert trace_ingest._step_cost(step) == 0.0


def test_a_priced_step_and_a_zero_step_sum() -> None:
    """One priced step plus a cancelled zero-token step keeps the priced sum."""
    priced = _priced_step(1, "claude-sonnet-5-6")
    cancelled = {
        "step_id": 2,
        "source": "agent",
        "model_name": "deepseek-flash",
        "message": "",
        "metrics": {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0},
    }
    assert trace_ingest._price_steps([priced, cancelled]) == pytest.approx(2.0)


def test_tokens_on_an_unpriced_model_stay_unpriced() -> None:
    """Tokens with no known price stay without a price."""
    # j2-light's row names ai21 and the list has no ai21/j2-light row.
    step = _priced_step(1, "j2-light")
    assert trace_ingest._step_cost(step) is None


def test_a_missing_count_on_an_unpriced_model_stays_unpriced() -> None:
    """A missing prompt or completion count stays without a price."""
    step = {
        "step_id": 1,
        "source": "agent",
        "model_name": "deepseek-flash",
        "message": "",
        "metrics": {"completion_tokens": 0, "cached_tokens": 0},
    }
    assert trace_ingest._step_cost(step) is None


def test_a_codex_log_is_priced_by_the_model_of_each_reply() -> None:
    """Its steps, as the CLI's reader makes them, carry all that a price needs; a reply
    cut short, which Codex counts as nothing, costs nothing."""
    records: list[tuple[str, dict[str, Any]]] = [("session_meta", {"id": "lead"})]
    total = 0
    for model in ("gpt-5.4", "gpt-6-sol"):
        usage = {
            "input_tokens": 1000,
            "cached_input_tokens": 200,
            "cache_write_input_tokens": 300 if model == "gpt-6-sol" else 0,
            "output_tokens": 100,
        }
        total += 1100
        said = [{"type": "output_text", "text": "made up"}]
        reply = {"type": "message", "role": "assistant", "content": said}
        info = {"total_token_usage": {"total_tokens": total}, "last_token_usage": usage}
        records += [
            ("turn_context", {"model": model}),
            ("response_item", {"type": "message", "role": "user", "content": said}),
            ("response_item", reply),
            ("token_usage_record", {"model": model, "usage": usage}),
            ("event_msg", {"type": "token_count", "info": info}),
            ("response_item", reply),
            ("event_msg", {"type": "token_count", "info": info}),
        ]
    log = "".join(
        json.dumps({"type": kind, "payload": payload}) + "\n"
        for kind, payload in records
    )
    steps = project_codex_session(log.encode()).steps
    first = 800 * 2.5e-6 + 200 * 0.25e-6 + 100 * 15e-6
    second = 500 * 2e-6 + 200 * 0.2e-6 + 300 * 2.5e-6 + 100 * 10e-6
    assert len(steps) == 6
    assert trace_ingest._price_steps(steps) == pytest.approx(first + second)


@pytest.mark.parametrize("creation", [["writes"], "writes", 5])
def test_a_cache_creation_that_is_not_an_object_has_no_price(creation: Any) -> None:
    """A cache_creation that is present but not an object prices nothing."""
    step = _priced_step(1, "claude-sonnet-5-6")
    step["metrics"]["extra"]["cache_creation_input_tokens"] = 10_000
    step["metrics"]["extra"]["cache_creation"] = creation
    assert trace_ingest._step_cost(step) is None


@pytest.mark.parametrize("creation", [None, "missing"])
def test_a_missing_cache_creation_keeps_the_five_minute_price(creation: Any) -> None:
    """No cache_creation, or a null one, prices the writes at the 5-minute rate."""
    step = _priced_step(1, "claude-sonnet-5-6")
    step["metrics"]["prompt_tokens"] = 10_000
    step["metrics"]["extra"]["cache_creation_input_tokens"] = 10_000
    if creation is None:
        step["metrics"]["extra"]["cache_creation"] = None
    assert trace_ingest._step_cost(step) == pytest.approx(0.025)


@pytest.mark.parametrize(
    "place",
    [
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "cache_creation_input_tokens",
        "ephemeral_1h_input_tokens",
    ],
)
def test_a_usage_count_that_is_a_string_has_no_price(place: str) -> None:
    """A count named as a string is unknown usage, so the step has no price."""
    step = _priced_step(1, "claude-sonnet-5-6")
    if place == "ephemeral_1h_input_tokens":
        step["metrics"]["extra"]["cache_creation"] = {place: "10"}
    elif place == "cache_creation_input_tokens":
        step["metrics"]["extra"][place] = "10"
    else:
        step["metrics"][place] = "10"
    assert trace_ingest._step_cost(step) is None


async def test_a_session_is_priced_per_step_and_blanked_by_one_unpriced(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A user step costs nothing, each agent step adds its own model's price, and one
    unpriced step clears the figure for good."""
    user = _batch(1, 1)
    user.steps[0]["source"] = "user"
    await _add(database, store, user)
    row = database.session
    assert row is not None and row.estimated_cost_usd == 0.0

    await _add(
        database,
        store,
        SessionBatch(
            run="r",
            cli="claude-code",
            session="s",
            batch=2,
            steps=[_priced_step(2, "claude-sonnet-5-6")],
        ),
    )
    assert row.estimated_cost_usd == pytest.approx(2.0)

    await _add(database, store, _batch(3, 3))
    assert row.estimated_cost_usd is None

    await _add(
        database,
        store,
        SessionBatch(
            run="r",
            cli="claude-code",
            session="s",
            batch=4,
            steps=[_priced_step(4, "claude-sonnet-5-6")],
        ),
    )
    assert row.estimated_cost_usd is None


async def test_a_cancelled_reply_keeps_the_session_cost(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A later batch of one zero-token step on an unpriced model adds nothing and
    leaves the earlier priced total in place."""
    await _add(
        database,
        store,
        SessionBatch(
            run="r",
            cli="pi",
            session="s",
            batch=1,
            steps=[_priced_step(1, "claude-sonnet-5-6")],
        ),
    )
    row = database.session
    await _add(
        database,
        store,
        SessionBatch(
            run="r",
            cli="pi",
            session="s",
            batch=2,
            steps=[
                {
                    "step_id": 2,
                    "source": "agent",
                    "model_name": "deepseek-flash",
                    "message": "",
                    "metrics": {
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "cached_tokens": 0,
                    },
                }
            ],
        ),
    )
    assert row is not None and row.estimated_cost_usd == pytest.approx(2.0)


async def test_a_session_with_steps_and_no_figure_stays_empty(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A session that stored batches before it had a figure stays empty after one
    priced batch."""
    await _add(database, store, _batch(1, 1))
    row = database.session
    assert row is not None
    row.estimated_cost_usd = None
    await _add(
        database,
        store,
        SessionBatch(
            run="r",
            cli="claude-code",
            session="s",
            batch=2,
            steps=[_priced_step(2, "claude-sonnet-5-6")],
        ),
    )
    assert row.estimated_cost_usd is None


async def test_a_cache_creation_without_an_hour_count_still_prices(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A cache_creation dict that names no 1-hour writes prices the 5-minute rate."""
    step = _priced_step(1, "claude-sonnet-5-6")
    step["metrics"]["prompt_tokens"] = 10_000
    step["metrics"]["extra"]["cache_creation_input_tokens"] = 10_000
    step["metrics"]["extra"]["cache_creation"] = {"ephemeral_5m_input_tokens": 10_000}
    await _add(
        database,
        store,
        SessionBatch(run="r", cli="claude-code", session="s", batch=1, steps=[step]),
    )
    row = database.session
    # 10,000 tokens at the 5-minute write rate of $2.50 per million.
    assert row is not None and row.estimated_cost_usd == pytest.approx(0.025)


async def test_a_step_with_no_extra_and_no_cached_tokens_prices_its_input(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A missing extra and a missing cached_tokens both count as nothing cached."""
    step = _priced_step(1, "claude-sonnet-5-6")
    del step["metrics"]["extra"]
    del step["metrics"]["cached_tokens"]
    await _add(
        database,
        store,
        SessionBatch(run="r", cli="claude-code", session="s", batch=1, steps=[step]),
    )
    row = database.session
    # 1,000,000 input tokens at $2 per million.
    assert row is not None and row.estimated_cost_usd == pytest.approx(2.0)


async def test_an_extra_that_is_not_a_dict_leaves_the_step_unpriced(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """An extra that is present but not a mapping has no price."""
    step = _priced_step(1, "claude-sonnet-5-6")
    step["metrics"]["extra"] = "notes"
    await _add(
        database,
        store,
        SessionBatch(run="r", cli="claude-code", session="s", batch=1, steps=[step]),
    )
    row = database.session
    assert row is not None and row.estimated_cost_usd is None


async def test_the_projectors_cache_writes_are_priced_at_the_write_rate(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The metrics the shared projector writes are priced at the 5-minute write rate."""
    from ge_cli_core.universal_projection import _metrics

    step = {
        "step_id": 1,
        "source": "agent",
        "model_name": "claude-sonnet-5-6",
        "message": "ok",
        "metrics": _metrics(
            {
                "input_tokens": 0,
                "cache_creation_input_tokens": 10_000,
                "output_tokens": 0,
            }
        ),
    }
    await _add(
        database,
        store,
        SessionBatch(run="r", cli="claude-code", session="s", batch=1, steps=[step]),
    )
    row = database.session
    # 10,000 cache-write tokens at $2.50 per million.
    assert row is not None and row.estimated_cost_usd == pytest.approx(0.025)


async def test_a_batch_whose_prices_overflow_leaves_the_session_empty(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two finite step prices that add past the largest finite float price nothing."""
    monkeypatch.setattr(trace_ingest, "estimate_live_cost", lambda *_a, **_k: 1e308)
    await _add(
        database,
        store,
        SessionBatch(
            run="r",
            cli="claude-code",
            session="s",
            batch=1,
            steps=[
                _priced_step(1, "claude-sonnet-5-6"),
                _priced_step(2, "claude-sonnet-5-6"),
            ],
        ),
    )
    row = database.session
    assert row is not None and row.estimated_cost_usd is None


async def test_a_repeated_batch_adds_its_cost_once(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Sending batch 2 again stores nothing and leaves the cost where it was."""
    step = _priced_step(1, "claude-sonnet-5-6")
    await _add(
        database,
        store,
        SessionBatch(run="r", cli="claude-code", session="s", batch=1, steps=[step]),
    )
    again = await _add(
        database,
        store,
        SessionBatch(run="r", cli="claude-code", session="s", batch=1, steps=[step]),
    )
    row = database.session
    assert again.stored is False
    assert row is not None and row.estimated_cost_usd == pytest.approx(2.0)


def _tool_step(step_id: int, second: int, *, failed: bool) -> dict[str, Any]:
    """An agent step that calls one tool, as Claude Code's session reader makes it."""
    result = {"source_call_id": f"c{step_id}", "content": "out"}
    return {
        "step_id": step_id,
        "timestamp": f"2026-12-30T10:00:{second:02}.000Z",
        "source": "agent",
        "message": "",
        "llm_call_count": 1,
        "tool_calls": [
            {"tool_call_id": f"c{step_id}", "function_name": "Bash", "arguments": {}}
        ],
        "observation": {
            "results": [{**result, "extra": {"tool_result_is_error": failed}}]
        },
        "metrics": {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "cached_tokens": 700,
            "extra": {"cache_creation_input_tokens": 200},
        },
    }


async def test_a_replayed_batch_leaves_the_metrics_as_they_were(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Three batches, the second sent twice, add up to what their steps hold once."""
    for number, failed in ((1, False), (2, True), (2, True), (3, False)):
        step = _tool_step(number, number * 10, failed=failed)
        await _add(
            database,
            store,
            SessionBatch(
                run="r", cli="claude-code", session="s", batch=number, steps=[step]
            ),
        )
    row = database.session
    assert row is not None and row.metrics is not None
    assert row.metrics["last_batch"] == 3
    assert row.metrics["totals"] == {
        "steps": 3,
        "timed_steps": 3,
        "model_calls": 3,
        "usage_calls": 3,
        "cache_write_calls": 3,
        "input_tokens": 3000,
        "cached_input_tokens": 2100,
        "output_tokens": 150,
        "cache_write_input_tokens": 600,
        "net_tokens": 1050,
        "tool_calls": 3,
        "tool_results": 3,
        "tool_errors": 1,
        "waiting_ms": 0,
        "turn_ms": 20_000,
    }


async def test_a_recovered_batch_counts_the_stored_steps(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A retry that holds one step more than the stored object counts what readers
    get, as its step count does."""
    steps = [_tool_step(number, number * 10, failed=True) for number in (1, 2)]
    sent: dict[str, Any] = dict(run="r", cli="claude-code", session="s", batch=1)
    await _add(database, store, SessionBatch(**sent, steps=steps[:1]))
    row = database.session
    assert row is not None
    row.last_batch, row.step_count, row.metrics = 0, 0, None

    await _add(database, store, SessionBatch(**sent, steps=steps))

    assert row.metrics is not None
    assert row.metrics["totals"]["steps"] == row.step_count == 1
    assert row.metrics["totals"]["tool_errors"] == 1


async def test_a_session_older_than_its_metrics_stays_without(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Batches stored before the column existed are never made up for by later ones."""
    await _add(database, store, _batch(1, 1))
    row = database.session
    assert row is not None
    row.metrics = None
    for number in (2, 3):
        await _add(database, store, _batch(number, number))
    assert (row.last_batch, row.metrics) == (3, None)


async def test_a_cost_the_client_sends_wins(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The batch's own estimated cost is stored in place of the priced steps."""
    await _add(database, store, _batch(1, 1, estimated_cost_usd=0.42))
    row = database.session
    assert row is not None and row.estimated_cost_usd == pytest.approx(0.42)


async def test_step_cost_usd_wins_over_estimate_and_bad_values_fall_back(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A finite non-negative step metrics.cost_usd wins; bad values fall back."""
    logged = _priced_step(1, "gemini-4-neon")
    logged["metrics"]["cost_usd"] = 0.37
    await _add(
        database,
        store,
        SessionBatch(run="r", cli="pi", session="s", batch=1, steps=[logged]),
    )
    row = database.session
    assert row is not None and row.estimated_cost_usd == pytest.approx(0.37)

    explicit_zero = _priced_step(2, "gemini-4-neon")
    explicit_zero["metrics"]["cost_usd"] = 0
    assert trace_ingest._step_cost(explicit_zero) == 0.0

    for bad in (-0.1, float("nan"), float("inf"), "0.5", True, 10**400):
        bad_step = _priced_step(3, "claude-sonnet-5-6")
        bad_step["metrics"]["cost_usd"] = bad
        assert trace_ingest._step_cost(bad_step) == pytest.approx(2.0)


async def test_a_crash_before_the_row_takes_steps_from_the_stored_object(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The retry holds a third step the stored object lacks: a row that counted it
    would make the sender skip a step no reader ever gets."""
    await _add(database, store, _batch(1, 1, 2))
    assert database.session is not None
    database.session.last_batch = database.session.step_count = 0
    database.session.byte_count = 0

    receipt = await _add(database, store, _batch(1, 1, 2, 3))

    assert (receipt.stored, receipt.last_batch, receipt.last_step_id) == (False, 1, 2)
    assert database.session.step_count == 2
    assert database.session.byte_count == 100


async def test_batches_read_back_through_the_live_reader(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """An empty first batch, then steps, come back whole and in order."""
    await _add(database, store, _batch(1))
    await _add(database, store, _batch(2, 1, 2))
    receipt = await _add(database, store, _batch(3, 3))

    reader = LiveRelayReader(store, prefix=_live(database))
    steps, reached = await reader.steps(
        str(receipt.session_id), after_sequence=0, after_step=0
    )

    assert [step["step_id"] for step in steps] == [1, 2, 3]
    assert reached == 3


async def test_a_batch_lands_in_its_lane_and_dated_run_folder(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The layout rex-agent-teams saves runs in, which the finished logs join."""
    batch = _batch(1, 1, lane="mac", parent_session="0b0f6f0e-77aa")
    receipt = await _add(database, store, batch)

    assert database.run is not None and database.run.source_url is None
    folder = f"{database.run.started_at:%Y-%m-%d-%H%M%S}-0b0f6f0e"
    assert [name async for name in store.names("")] == [
        f"users/{OWNER}/workflows/{WORKFLOW}/mac/{folder}/live/"
        f"{receipt.session_id}/batches/00000001.jsonl"
    ]


@pytest.mark.parametrize(
    ("lead", "ending"),
    [
        ("0b0f6f0e-77aa-4c1d", "0b0f6f0e"),
        ("lead", "lead"),
        ("../../etc", "00000000"),
        ("0b0f6f0e-77/aa", "00000000"),
        ("séance-1", "00000000"),
        (None, "00000000"),
    ],
)
def test_a_run_folder_is_its_utc_start_and_its_lead_session(
    lead: str | None, ending: str
) -> None:
    """An id that is missing or not plain gives way to the run's own."""
    start = datetime(2026, 12, 23, 1, 2, 3, tzinfo=timezone(timedelta(hours=2)))

    assert run_folder(start, UUID(int=9), lead) == f"2026-12-22-230203-{ending}"


async def test_a_run_whose_folder_is_taken_is_named_by_its_own_id(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two runs one session starts within a second must not share a folder, nor may
    the second be refused for ever."""
    now = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
    monkeypatch.setattr(
        trace_ingest, "datetime", SimpleNamespace(now=lambda _zone: now)
    )
    database.taken_folder = "2026-12-22-010203-s"

    receipt = await _add(database, store, _batch(1, 1))

    assert database.run is not None
    assert database.run.folder == f"2026-12-22-010203-{str(receipt.run_id)[:8]}"


async def test_a_sent_start_dates_the_run_it_makes_and_no_other_batch_moves_it(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A run recorded elsewhere keeps its own date, in its row and its folder."""
    then = datetime(2026, 12, 19, 23, 0, tzinfo=UTC)

    first = await _add(database, store, _batch(1, 1, started_at=then))
    again = await _add(database, store, _batch(1, 1, started_at=then))
    later = await _add(
        database, store, _batch(2, 2, started_at=datetime(2026, 1, 1, tzinfo=UTC))
    )

    assert database.run is not None
    assert database.run.started_at == then
    assert database.run.folder == "2026-12-19-230000-s"
    assert database.run.last_event_at > then
    assert (first.new_run, again.new_run, later.new_run) == (True, False, False)


async def test_two_runs_sent_the_same_start_do_not_share_a_folder(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The same files pushed under two names start alike and lead with one session."""
    then = datetime(2026, 12, 19, 23, 0, tzinfo=UTC)
    steps = [{"step_id": 1, "source": "agent", "message": "hi"}]
    one, two = (
        SessionBatch(
            run=name,
            cli="claude-code",
            session="s",
            batch=1,
            steps=steps,
            started_at=then,
        )
        for name in ("a", "b")
    )

    await _add(database, store, one)
    second = await _add(database, store, two)

    folders = [run.folder for run in database.rows["trace_runs"]]
    assert folders == [
        "2026-12-19-230000-s",
        f"2026-12-19-230000-{str(second.run_id)[:8]}",
    ]


@pytest.mark.parametrize(
    "sent",
    ["2999-01-01T00:00:00Z", "0001-01-01T00:00:00+14:00", "1969-12-31T23:59:59Z"],
)
async def test_a_start_no_run_can_have_had_is_the_servers_clock(
    database: Database,
    store: LocalNamedObjectStore,
    monkeypatch: pytest.MonkeyPatch,
    sent: str,
) -> None:
    """A skewed or broken clock neither tops the run list nor stops the upload."""
    now = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
    monkeypatch.setattr(
        trace_ingest, "datetime", SimpleNamespace(now=lambda _zone: now)
    )

    await _add(database, store, _batch(1, 1, started_at=sent))

    assert database.run is not None
    assert database.run.started_at == now
    assert database.run.folder == "2026-12-22-010203-s"


def test_a_start_without_a_time_zone_is_refused() -> None:
    """A time that names no zone can't be placed among other runs."""
    with pytest.raises(ValidationError, match="started_at"):
        _batch(1, 1, started_at="2026-12-19T23:00:00")


LINK = "https://example.com/sandboxes/7"


async def test_batch_refuses_a_non_web_source_url_before_writing(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A non-web source link cannot create a run or store a batch."""
    with pytest.raises(ValueError, match="source_url must be an http or https link"):
        await trace_ingest.add_batch(
            database,  # type: ignore[arg-type]
            store,
            WORKFLOW,
            _batch(1, 1),
            n_bytes=100,
            source_url="ftp://x",
        )

    assert database.rows["trace_runs"] == []
    assert database.rows["trace_sessions"] == []
    assert [name async for name in store.names("")] == []


async def test_first_batch_saves_its_source_url(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A run made by its first batch keeps the sender's source link."""
    receipt = await trace_ingest.add_batch(
        database,  # type: ignore[arg-type]
        store,
        WORKFLOW,
        _batch(1, 1),
        n_bytes=100,
        source_url=LINK,
    )

    assert database.run is not None
    assert (receipt.run_id, receipt.new_run, database.run.source_url) == (
        database.run.run_id,
        True,
        LINK,
    )


async def test_batches_joining_a_run_keep_its_source_url(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A later session and a later batch cannot replace an existing link."""
    await _start(database)
    other = _batch(1, 1).model_copy(update={"session": "other"})
    receipt = await trace_ingest.add_batch(
        database,  # type: ignore[arg-type]
        store,
        WORKFLOW,
        other,
        n_bytes=100,
        source_url="https://example.com/other",
    )
    next_batch = _batch(2, 2).model_copy(update={"session": "other"})
    await trace_ingest.add_batch(
        database,  # type: ignore[arg-type]
        store,
        WORKFLOW,
        next_batch,
        n_bytes=100,
        source_url="https://example.com/other",
    )

    assert database.run is not None
    assert (receipt.run_id, receipt.new_run, database.run.source_url) == (
        database.run.run_id,
        False,
        LINK,
    )


async def _start(database: Database, **changed: Any) -> None:
    """Start run "r" in lane "default" from `LINK`, *changed*."""
    named = {"run": "r", "lane": "default", "source_url": LINK} | changed
    await trace_ingest.start_run(database, WORKFLOW, **named)  # type: ignore[arg-type]


async def test_a_started_run_has_its_link_and_tells_readers(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is listed, and linked back, before any agent sends a step."""
    now = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
    monkeypatch.setattr(
        trace_ingest, "datetime", SimpleNamespace(now=lambda _zone: now)
    )

    await _start(database, lane="mac")

    run = database.run
    assert run is not None
    assert (run.lane, run.name, run.source_url) == ("mac", "r", LINK)
    assert (run.started_at, run.last_event_at, run.ended_at) == (now, now, None)
    assert run.folder == f"2026-12-22-010203-{str(run.run_id)[:8]}"
    assert database.rows["trace_sessions"] == []
    assert database.subjects == [f"trace_run:{run.run_id}", f"trace_folder:{WORKFLOW}"]


async def test_starting_a_run_that_is_there_leaves_it_and_tells_no_one(
    database: Database,
) -> None:
    """A retried launch makes no second run and moves no link."""
    await _start(database)
    told = list(database.subjects)

    await _start(database, source_url="https://example.com/sandboxes/8")

    (run,) = database.rows["trace_runs"]
    assert run.source_url == LINK
    assert database.subjects == told


async def test_the_first_batch_of_a_started_run_keeps_its_link_folder_and_start(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The agent's steps join the run the server made, in the folder it named."""
    await _start(database)
    (run,) = database.rows["trace_runs"]
    before = (run.folder, run.started_at, run.source_url)

    receipt = await _add(
        database,
        store,
        _batch(1, 1, started_at=datetime(2026, 1, 1, tzinfo=UTC)),
    )

    assert database.rows["trace_runs"] == [run]
    assert (run.folder, run.started_at, run.source_url) == before
    assert (receipt.run_id, receipt.new_run) == (run.run_id, False)
    stored = [name async for name in store.names("")]
    assert stored == [f"{_live(database)}{receipt.session_id}/batches/00000001.jsonl"]


async def test_a_started_run_that_no_agent_reports_in_still_ends_and_is_saved(
    database: Database,
) -> None:
    """A machine whose image sends no steps shows its start and its end."""
    await _start(database)

    ended = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]

    assert database.run is not None and database.run.ended_at == ended.ended_at
    assert [json.loads(ask.subject) for ask in database.work] == [
        [OWNER, str(WORKFLOW), str(ended.run_id)]
    ]
    assert database.uploads == []


@pytest.mark.parametrize(
    "url",
    ["javascript:alert(1)", "ftp://example.com", "HTTPS://example.com", "https:/x", ""],
)
async def test_a_link_the_database_would_refuse_makes_no_run(
    database: Database, url: str
) -> None:
    """The run page shows the link, so only a web address is kept."""
    with pytest.raises(ValueError, match="source_url"):
        await _start(database, source_url=url)

    assert database.rows["trace_runs"] == []


@pytest.mark.parametrize("url", ["http://127.0.0.1:3000/x", None])
async def test_a_plain_http_link_or_none_starts_a_run(
    database: Database, url: str | None
) -> None:
    """A server on the loopback has no certificate, and a link is not required."""
    await _start(database, source_url=url)

    assert database.run is not None and database.run.source_url == url


@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "missing"])
async def test_a_workflow_that_is_gone_starts_no_run(
    database: Database, deleted: bool
) -> None:
    """A deleted workflow keeps its row for a while, with no owner."""
    if deleted:
        database.rows["trace_folders"][0].owner_id = None
    else:
        database.rows["trace_folders"].clear()

    with pytest.raises(WorkflowGone):
        await _start(database)

    assert database.rows["trace_runs"] == []


async def test_a_started_run_has_the_names_its_batches_will_carry(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A batch's lane and run are trimmed, so a run made untrimmed is never found."""
    await _start(database, lane=" default ", run=" r ")

    assert (await _add(database, store, _batch(1, 1))).new_run is False


@pytest.mark.parametrize(
    "names",
    [{"lane": "a/b"}, {"run": " "}, {"lane": "x" * 255, "run": "r" * 2400}],
    ids=["path", "blank", "together-too-long"],
)
async def test_a_name_no_batch_could_carry_starts_no_run(
    database: Database, names: dict[str, str]
) -> None:
    """A lane is a folder of the stored path, and both names share an index row."""
    with pytest.raises(ValueError):
        await _start(database, **names)

    assert database.rows["trace_runs"] == []


async def test_one_run_name_in_two_lanes_is_two_runs(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A batch or an end for one lane must not reach the other lane's run."""
    await _add(database, store, _batch(1, 1, lane="mac"))

    with pytest.raises(BatchRefused) as refused:
        await _add(database, store, _batch(2, 2, lane="server"))
    with pytest.raises(RunNotFound):
        await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    ended = await trace_ingest.end_run(database, WORKFLOW, "r", lane="mac")  # type: ignore[arg-type]

    assert (refused.value.last_batch, refused.value.last_step_id) == (0, 0)
    assert database.run is not None and ended.run_id == database.run.run_id


OTHER_WORKFLOW = UUID(int=2)


@pytest.mark.parametrize(
    ("workflow", "other"),
    [
        (OTHER_WORKFLOW, {}),
        (WORKFLOW, {"lane": "mac"}),
        (WORKFLOW, {"run": "r2"}),
        (WORKFLOW, {"cli": "codex"}),
        (WORKFLOW, {"session": "s2"}),
    ],
    ids=["workflow", "lane", "run", "cli", "session"],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["second", "first"])
async def test_a_session_is_its_workflow_lane_run_cli_and_name(
    database: Database,
    store: LocalNamedObjectStore,
    workflow: UUID,
    other: dict[str, str],
    reverse: bool,
) -> None:
    """Two sessions that differ in one of the five count, and end, on their own,
    whichever of the two the database holds first."""
    folder = TraceFolder(folder_id=OTHER_WORKFLOW, owner_id="stranger")
    database.rows["trace_folders"].insert(0 if reverse else 1, folder)
    pair = [(WORKFLOW, _batch(1, 1)), (workflow, _batch(1, 1).model_copy(update=other))]
    if reverse:
        pair.reverse()
    made = [await _add(database, store, batch, where) for where, batch in pair]
    where, sent = pair[1]
    again = sent.model_copy(update={"batch": 2, "steps": _batch(2, 2).steps})
    await _add(database, store, again, where)

    rows = {row.session_id: row for row in database.rows["trace_sessions"]}
    first, second = (rows[receipt.session_id] for receipt in made)
    assert (first.last_batch, second.last_batch) == (1, 2)

    await trace_ingest.end_run(
        database,  # type: ignore[arg-type]
        where,
        sent.run,
        lane=sent.lane,
        cli=sent.cli,
        cli_session_id=sent.session,
    )
    assert first.ended_at is None and second.ended_at is not None


async def test_ending_a_run_leaves_the_other_runs_sessions_open(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Two runs in one lane, each with a session of the same name."""
    await _add(database, store, _batch(1, 1))
    await _add(database, store, _batch(1, 1).model_copy(update={"run": "r2"}))

    ended = await trace_ingest.end_run(database, WORKFLOW, "r2")  # type: ignore[arg-type]

    runs = {run.run_id: run.ended_at for run in database.rows["trace_runs"]}
    sessions = {s.run_id: s.ended_at for s in database.rows["trace_sessions"]}
    assert [run for run, at in runs.items() if at] == [ended.run_id]
    assert [run for run, at in sessions.items() if at] == [ended.run_id]


async def test_a_run_that_does_not_exist_cannot_be_ended(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A mistyped name must not end the run beside it."""
    await _add(database, store, _batch(1, 1))

    with pytest.raises(RunNotFound):
        await trace_ingest.end_run(database, WORKFLOW, "r2")  # type: ignore[arg-type]

    assert database.run is not None and database.run.ended_at is None


def test_a_sender_that_names_no_lane_uses_the_default_one() -> None:
    """A batch and an end must agree, or the end would miss the run."""
    assert _batch(1).lane == RunEnd(run="r").lane == "default"


@pytest.mark.parametrize(
    "lane", [".", "..", "a/b", "/a", "a\\b", "a\nb", " ", "é" * 128]
)
def test_a_lane_that_is_not_one_folder_is_invalid(lane: str) -> None:
    """A lane is a folder of the stored path, so it may not climb out or nest."""
    with pytest.raises(ValidationError):
        _batch(1, lane=lane)
    with pytest.raises(ValidationError):
        RunEnd(run="r", lane=lane)


async def test_a_repeated_batch_changes_nothing(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A repeat, even one asking to reopen, stores, counts and announces nothing."""
    await _add(database, store, _batch(1, 1))
    await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    database.subjects.clear()

    receipt = await _add(database, store, _batch(1, 1, 2, reopen=True))

    assert (receipt.stored, receipt.last_step_id) == (False, 1)
    assert database.session is not None and database.session.byte_count == 100
    assert database.session.ended_at is not None
    assert database.subjects == []


@pytest.mark.parametrize(
    ("batch", "code"), [(_batch(3, 2), "batch_gap"), (_batch(2, 3), "step_gap")]
)
async def test_a_gap_is_refused_with_the_counters_to_resume_from(
    database: Database, store: LocalNamedObjectStore, batch: SessionBatch, code: str
) -> None:
    """A later batch must not be stored: the reader would pass over the hole."""
    await _add(database, store, _batch(1, 1))

    with pytest.raises(BatchRefused) as refused:
        await _add(database, store, batch)

    held = (refused.value.code, refused.value.last_batch, refused.value.last_step_id)
    assert held == (code, 1, 1)
    assert await _names(store) == ["00000001.jsonl"]


async def test_an_unseen_session_that_skips_ahead_creates_nothing(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Batch 2 of a session the server never saw makes no run and no session."""
    with pytest.raises(BatchRefused) as refused:
        await _add(database, store, _batch(2, 1))

    assert (refused.value.last_batch, refused.value.last_step_id) == (0, 0)
    assert database.run is None and database.session is None


async def test_the_server_masks_what_the_sender_missed(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A credential in a step never reaches the stored bytes."""
    receipt = await _add(database, store, _batch(1, 1, text=f"key {CREDENTIAL} end"))

    prefix = _live(database)
    stored = await store.read(f"{prefix}{receipt.session_id}/batches/00000001.jsonl")
    assert CREDENTIAL.encode() not in stored
    assert LiveStepBatch.model_validate_json(stored).steps[0]["message"] != ""


async def test_no_connection_is_held_during_the_object_write(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow bucket must not drain the database pool every page shares."""
    held: list[int] = []
    write = store.write_new

    async def watched(name: str, data: bytes) -> bool:
        """Note the open connections, then write."""
        held.append(database.open)
        return await write(name, data)

    monkeypatch.setattr(store, "write_new", watched)
    await _add(database, store, _batch(1, 1))

    assert held == [0]


async def test_a_workflow_deleted_during_the_write_leaves_no_object(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deletion has already swept the prefix, so this write cleans up itself."""
    write = store.write_new

    async def deleting(name: str, data: bytes) -> bool:
        """Write, while another request deletes the workflow and its rows."""
        wrote = await write(name, data)
        for rows in database.rows.values():
            rows.clear()
        return wrote

    monkeypatch.setattr(store, "write_new", deleting)
    with pytest.raises(WorkflowGone):
        await _add(database, store, _batch(1, 1))

    assert await _names(store) == []


async def test_a_deleted_workflow_takes_no_batch_and_keeps_those_it_has(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Its rows and objects stay until its removal, for whoever had it."""
    await _add(database, store, _batch(1, 1))
    (folder,) = database.rows["trace_folders"]
    folder.owner_id, folder.former_owner_id = None, OWNER

    with pytest.raises(WorkflowGone):
        await _add(database, store, _batch(2, 2))

    assert await _names(store) == ["00000001.jsonl"]
    assert database.work == []


async def test_late_batch_queues_cleanup_when_the_bucket_refuses_delete(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even after the prefix sweep finished, a failed late delete needs a retry, of the
    run's own folder: a run kept from another workflow goes while its own stays."""
    write = store.write_new

    async def late(name: str, data: bytes) -> bool:
        """Let the workflow disappear before the batch reaches storage."""
        for rows in database.rows.values():
            rows.clear()
        return await write(name, data)

    monkeypatch.setattr(store, "write_new", late)
    monkeypatch.setattr(store, "delete_prefix", AsyncMock(side_effect=Forbidden("no")))
    with pytest.raises(WorkflowGone):
        await _add(database, store, _batch(1, 1))

    assert await _names(store) == ["00000001.jsonl"]
    (request,) = database.work
    assert request.kind == "workflow"
    (name,) = [name async for name in store.names("")]
    lane, folder = name.split("/")[4:6]
    assert json.loads(request.subject) == [OWNER, str(WORKFLOW), lane, folder]


async def test_an_object_swept_with_its_workflow_is_a_deleted_workflow(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a deletion removes a stored batch, so its loss is a 403 and not a 500."""

    async def taken(_name: str, _data: bytes) -> bool:
        """Another sender's object held the name, and is gone before it is read."""
        return False

    monkeypatch.setattr(store, "write_new", taken)
    with pytest.raises(WorkflowGone):
        await _add(database, store, _batch(1, 1))


async def test_a_batch_another_request_recorded_first_is_not_counted_twice(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests with one number: the later one leaves the row as it found it."""
    write = store.write_new

    async def beaten(name: str, data: bytes) -> bool:
        """Write, while the other request moves the row on to the same batch."""
        wrote = await write(name, data)
        assert database.session is not None
        database.session.last_batch = database.session.step_count = 1
        database.session.byte_count = 100
        database.session.metrics = {"last_batch": 1}
        database.subjects.clear()
        return wrote

    monkeypatch.setattr(store, "write_new", beaten)
    receipt = await _add(database, store, _batch(1, 1))

    assert (receipt.stored, receipt.last_batch, receipt.last_step_id) == (False, 1, 1)
    assert database.session is not None and database.session.byte_count == 100
    assert database.session.metrics == {"last_batch": 1}
    assert database.subjects == []


async def test_ending_one_session_leaves_its_run_open(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Other seats may still be sending to the run, and the runs list need not know."""
    await _add(database, store, _batch(1, 1))
    database.subjects.clear()

    await trace_ingest.end_run(
        database,  # type: ignore[arg-type]
        WORKFLOW,
        "r",
        cli="claude-code",
        cli_session_id="s",
    )

    assert database.session is not None and database.session.ended_at is not None
    assert database.run is not None and database.run.ended_at is None
    assert f"trace_folder:{WORKFLOW}" not in database.subjects


@pytest.mark.parametrize("may_read", [True, False])
async def test_a_runs_notice_follows_the_right_to_read_its_workflow(
    monkeypatch: pytest.MonkeyPatch, may_read: bool
) -> None:
    """A run's id alone must not let a stranger hear when its agents work."""
    run_id = UUID(int=7)

    async def readable(_session, _principal, folder_ids: set[UUID]) -> set[UUID]:
        """The folder rule, for a viewer who may or may not read this workflow."""
        return folder_ids & ({WORKFLOW} if may_read else set())

    monkeypatch.setattr("ge_api.services.traces.readable_trace_folders", readable)
    session = AsyncMock()
    session.execute.return_value = [(run_id, WORKFLOW)]
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)

    heard = await readable_subjects(session, viewer, [f"trace_run:{run_id}"])

    assert heard == ({f"trace_run:{run_id}"} if may_read else set())


async def test_ending_twice_keeps_the_first_time_and_records_volume_once(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The second end is a harmless repeat, and wakes nobody."""
    await _add(database, store, _batch(1, 1))
    await _add(database, store, _batch(2, 2))
    database.subjects.clear()

    first = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    told = list(database.subjects)
    second = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]

    assert second.ended_at == first.ended_at
    assert database.uploads == [200]
    assert database.session is not None and database.subjects == told
    assert told == [
        f"trace_run:{first.run_id}",
        f"trace_session:{database.session.session_id}",
        f"trace_folder:{WORKFLOW}",
    ]


async def test_a_done_after_its_cli_closed_writes_the_runs_one_event(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """The CLI's own end comes first and stays plain; the owner's still counts."""
    await _add(database, store, _batch(1, 1))
    closed = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    assert closed.event_id is None and _events(database) == []

    done = await trace_ingest.end_run(database, WORKFLOW, "r", event=True)  # type: ignore[arg-type]

    (event,) = _events(database)
    assert done.event_id == event.event_id
    assert (event.workflow_id, event.run_id) == (WORKFLOW, closed.run_id)
    assert event.ended_at == closed.ended_at < event.at
    assert database.subjects.count("queue:run-end-events") == 1


async def test_a_run_that_goes_on_after_its_event_keeps_that_one(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A repeat says what the first one said, though the run has another end since."""
    await _add(database, store, _batch(1, 1))
    first = await trace_ingest.end_run(database, WORKFLOW, "r", event=True)  # type: ignore[arg-type]
    await _add(database, store, _batch(2, 2, reopen=True))

    again = await trace_ingest.end_run(database, WORKFLOW, "r", event=True)  # type: ignore[arg-type]

    (event,) = _events(database)
    assert first.event_id == again.event_id == event.event_id
    assert event.ended_at == first.ended_at < again.ended_at
    assert database.subjects.count("queue:run-end-events") == 1


@pytest.mark.parametrize("reopen", [True, False], ids=["resumed", "late"])
@pytest.mark.parametrize("named", [{}, {"cli": "claude-code", "cli_session_id": "s"}])
async def test_the_next_end_records_only_the_bytes_since_the_last_one(
    database: Database,
    store: LocalNamedObjectStore,
    named: dict[str, str],
    reopen: bool,
) -> None:
    """A session that sends on after its end, resumed or not, is metered in full."""
    await _add(database, store, _batch(1, 1))
    await trace_ingest.end_run(database, WORKFLOW, "r", **named)  # type: ignore[arg-type]
    await _add(database, store, _batch(2, 2, reopen=reopen))
    await _add(database, store, _batch(3, 3))

    for _ in range(2):
        await trace_ingest.end_run(database, WORKFLOW, "r", **named)  # type: ignore[arg-type]

    assert database.uploads == [100, 200]


async def test_an_end_whose_volume_fails_still_ends_and_the_next_one_records_it(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Of two sessions the first one's event fails: only its bytes are tried again."""
    await _add(database, store, _batch(1, 1))
    other = {"session": "s2"}
    await _add(database, store, _batch(1, 1).model_copy(update=other))
    await _add(database, store, _batch(2, 2).model_copy(update=other))
    database.failing_uploads = 1

    first = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    assert database.uploads == [200]
    assert all(row.ended_at for row in database.rows["trace_sessions"])

    again = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    assert database.uploads == [200, 100]
    assert again.ended_at == first.ended_at


@pytest.mark.parametrize("reopen", [False, True])
async def test_only_a_reopening_batch_clears_the_end(
    database: Database, store: LocalNamedObjectStore, reopen: bool
) -> None:
    """A late batch is kept under an ended run; a resumed session opens it again."""
    await _add(database, store, _batch(1, 1))
    ended = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    database.subjects.clear()

    receipt = await _add(database, store, _batch(2, 2, reopen=reopen))

    assert receipt.stored and database.run is not None and database.session is not None
    assert (receipt.last_batch, receipt.last_step_id) == (2, 2)
    assert database.run.last_event_at >= ended.ended_at
    assert (database.run.ended_at is None) is reopen
    assert (database.session.ended_at is None) is reopen
    assert (f"trace_folder:{WORKFLOW}" in database.subjects) is reopen


@pytest.mark.parametrize(
    "change",
    [
        {"run": " "},
        {"run": "a\x00b"},
        {"seat": "a\nb"},
        {"run": "é" * 1301},
        {"cli": "c" * 1301, "session": "s" * 1300},
        {"lane": "l" * 101, "run": "r" * 2500},
        {"steps": [{"step_id": 1}, {"step_id": 3}]},
        {"steps": [{"message": "no id"}]},
        {"steps": [{"step_id": True}]},
        {"batch": 0},
        {"device": 7},
    ],
)
def test_a_batch_the_database_or_reader_cannot_take_is_invalid(change: dict) -> None:
    """Each would be a 500 the sender retries for ever, or a hole in the stream."""
    good = {"run": "r", "cli": "c", "session": "s", "batch": 1, "steps": []}
    SessionBatch.model_validate(good)
    with pytest.raises(ValidationError):
        SessionBatch.model_validate(good | change)


@pytest.fixture
def client(
    database: Database, store: LocalNamedObjectStore, monkeypatch: pytest.MonkeyPatch
) -> httpx.AsyncClient:
    """The workflow routes, signed in as the owner, whose key opens only WORKFLOW."""
    app = FastAPI()
    app.include_router(workflows.router)
    app.add_exception_handler(RequestValidationError, _validation_error_without_echo)
    app.state.sessionmaker = database
    app.state.services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-")),
        runner=None,
        runners={},
    )

    async def opens(_session, _key, _key_prefix, workflow_id: UUID) -> str | None:
        """The key's mapping: this workflow and no other."""
        return "abc123" if workflow_id == WORKFLOW else None

    async def session():
        """Lend the request its session, open until the answer."""
        async with database() as lent:
            yield lent

    monkeypatch.setattr(workflows, "key_opens_workflow", opens)
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id=OWNER, role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[deps.get_workflow_trace_store] = lambda: store
    app.dependency_overrides[deps.get_session] = session
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://api")


async def test_workflow_connection_check_returns_id_and_name_and_refuses_other_keys(
    client: httpx.AsyncClient, database: Database
) -> None:
    """Only a mapped key may read the name, and a missing folder looks forbidden."""
    other_id = UUID(int=2)
    folders = database.rows["trace_folders"]
    folders[:] = [
        TraceFolder(folder_id=other_id, owner_id=OWNER, name="Other"),
        TraceFolder(folder_id=WORKFLOW, owner_id=OWNER, name="My Research"),
    ]
    headers = {"Authorization": f"Bearer {KEY}"}
    good = await client.get(f"/workflows/{WORKFLOW}", headers=headers)
    other = await client.get(f"/workflows/{other_id}", headers=headers)
    browser = await client.get(f"/workflows/{WORKFLOW}")
    folders.pop()
    gone = await client.get(f"/workflows/{WORKFLOW}", headers=headers)

    assert good.status_code == 200
    assert good.json() == {"workflow_id": str(WORKFLOW), "name": "My Research"}
    assert (other.status_code, browser.status_code, gone.status_code) == (403, 403, 403)
    assert other.json() == browser.json() == gone.json()
    assert other.json() == {"detail": workflows._NOT_THIS_WORKFLOW}


async def test_another_workflows_key_is_refused_before_the_body_is_read(
    client: httpx.AsyncClient, database: Database
) -> None:
    """The refusal costs no parsing, and neither route writes a row."""
    read: list[bytes] = []

    async def body():
        """A body that notes when the route asks for it."""
        read.append(b"{}")
        yield b"{}"

    headers = {"Authorization": f"Bearer {KEY}"}
    other = f"/workflows/{UUID(int=2)}"
    sent = await client.post(f"{other}/batches", content=body(), headers=headers)
    ended = await client.post(f"{other}/end", content=body(), headers=headers)

    assert (sent.status_code, ended.status_code) == (403, 403)
    assert read == [] and database.run is None and _calls(database) == []


async def test_a_signed_in_browser_may_end_but_not_send(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """The End run button works for the owner alone; steps come only from a key."""
    await _add(database, store, _batch(1, 1, lane="mac"))
    batch, end = _batch(2, 2, lane="mac").model_dump(), {"run": "r", "lane": "mac"}

    sent = await client.post(f"/workflows/{WORKFLOW}/batches", json=batch)
    ended = await client.post(f"/workflows/{WORKFLOW}/end", json=end)
    client._transport.app.dependency_overrides[deps.get_current_user] = lambda: (  # type: ignore[attr-defined]
        Principal(user_id="sharee", role=Role.CONTRIBUTOR)
    )
    refused = await client.post(f"/workflows/{WORKFLOW}/end", json=end)

    assert (sent.status_code, ended.status_code, refused.status_code) == (403, 200, 404)


async def test_the_end_route_takes_the_owners_event_and_says_when_there_was_none(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """An owner who forgets `type` reads a null `event_id`; a repeat reads one id."""
    await _add(database, store, _batch(1, 1))
    url, headers = f"/workflows/{WORKFLOW}/end", {"Authorization": f"Bearer {KEY}"}
    event = {"run": "r", "type": "workflow.run.ended", "version": 1}

    plain = await client.post(url, json={"run": "r"}, headers=headers)
    kept = list(_events(database))
    sent = await client.post(url, json=event, headers=headers)
    again = await client.post(url, json=event)

    assert (plain.status_code, plain.json()["event_id"], kept) == (200, None, [])
    (row,) = _events(database)
    assert sent.json()["event_id"] == again.json()["event_id"] == str(row.event_id)
    assert row.se_key_prefix == "abc123"


async def test_null_outcomes_close_only_the_named_session(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """A client serializing an absent report as null can still end a session."""
    batch = _batch(1, 1)
    await _add(database, store, batch)
    body = dict(run=batch.run, cli=batch.cli, session=batch.session, outcomes=None)
    response = await client.post(f"/workflows/{WORKFLOW}/end", json=body)
    assert response.status_code == 200
    assert database.session is not None and database.session.ended_at is not None
    assert database.run is not None and database.run.ended_at is None
    assert database.run.outcomes is None


@pytest.mark.parametrize("event", [True, False])
async def test_outcome_labels_are_masked_before_storage_and_sharing(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    monkeypatch: pytest.MonkeyPatch,
    event: bool,
) -> None:
    """A shared run shows the masked seat and model alongside the original counts."""
    await _add(database, store, _batch(1, 1))
    counts = dict(
        outcome=1, round=2, finding=0, reopen=0, regression=0, mistake=0, wrong=0
    )
    seat = dict(
        counts,
        seat=CREDENTIAL,
        models=["example/model", CREDENTIAL + "/model"],
        pr_rounds=2,
    )
    body = json.loads(_event()) if event else {"run": "r"}
    body["outcomes"] = {"counts": counts, "seats": [seat]}
    path = f"/workflows/{WORKFLOW}"
    sent = await client.post(f"{path}/end", json=body)
    assert sent.status_code == 200
    assert database.run is not None
    client._transport.app.dependency_overrides[deps.get_current_user] = lambda: (  # type: ignore[attr-defined]
        Principal(user_id="sharee", role=Role.CONTRIBUTOR)
    )
    monkeypatch.setattr(
        workflows.trace_reads, "opens_workflow", AsyncMock(return_value=False)
    )
    detail = await client.get(f"{path}/runs/{database.run.run_id}")
    assert detail.status_code == 200
    masked = "[redacted:credential]"
    expected = {
        "counts": counts,
        "seats": [dict(seat, seat=masked, models=["example/model", masked])],
    }
    assert database.run.outcomes == expected
    assert detail.json()["outcomes"] == expected


@pytest.mark.parametrize("event", [True, False])
async def test_first_whole_run_outcomes_survive_retries(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    event: bool,
) -> None:
    """A late report wakes both views once without saving the run twice."""
    await _add(database, store, _batch(1, 1))
    url = f"/workflows/{WORKFLOW}/end"
    counts = dict(
        outcome=2, round=4, finding=1, reopen=0, regression=0, mistake=0, wrong=0
    )
    report = {
        "counts": counts,
        "seats": [dict(counts, seat="dev", models=["m"], pr_rounds=4)],
    }
    body = json.loads(_event()) if event else {"run": "r"}
    closed = await client.post(url, json={"run": "r"})
    saves = list(database.work)
    database.subjects.clear()
    sent = await client.post(
        url,
        json=dict(body, outcomes=report),
        headers={"Authorization": f"Bearer {KEY}"},
    )
    assert sent.status_code == 200
    changed = {"counts": dict(counts, outcome=3), "seats": []}
    again = await client.post(url, json=dict(body, outcomes=changed))
    omitted = await client.post(url, json=body)
    assert sent.json() == again.json() == omitted.json()
    assert sent.json()["ended_at"] == closed.json()["ended_at"]
    assert (sent.json()["event_id"] is not None) is event
    assert database.run is not None and database.run.outcomes == report
    assert database.work == saves
    assert database.subjects.count(f"trace_run:{database.run.run_id}") == 1
    assert database.subjects.count(f"trace_folder:{WORKFLOW}") == 1


async def test_only_valid_whole_run_outcomes_can_close_a_run(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """Reject a session report and invalid counts before closing any session."""
    batch = _batch(1, 1)
    await _add(database, store, batch)
    url = f"/workflows/{WORKFLOW}/end"
    counts = dict(
        outcome=0, round=0, finding=0, reopen=0, regression=0, mistake=0, wrong=0
    )
    report = {"counts": counts, "seats": []}
    body = {"run": "r", "outcomes": report}
    session = dict(body, cli=batch.cli, session=batch.session)
    assert (await client.post(url, json=session)).status_code == 422
    seat = dict(counts, seat="dev", models=["m"], pr_rounds=0)
    for invalid in (
        *(
            dict(report, counts=dict(counts, outcome=bad))
            for bad in (True, -1, "2", 1.5)
        ),
        dict(report, seats=[dict(seat, seat="/home/dev")]),
        dict(report, seats=[dict(seat, models=["$MODEL"])]),
        dict(report, seats=[dict(seat, models=["m\0"])]),
        dict(report, seats=[dict(seat, seat="dev\ud800")]),
        dict(report, seats=[dict(seat, models=["m\udfff"])]),
        dict(report, seats=[dict(seat, pr_rounds=-1)]),
        dict(report, seats=[dict(seat, notes="extra")]),
    ):
        response = await client.post(
            url, content=_event(outcomes=invalid), headers={"Content-Type": _JSON}
        )
        assert (
            response.status_code == 422
            and response.json()["detail"]["code"] == "bad_field"
        )
    assert database.session is not None and database.session.ended_at is None
    assert (await client.post(url, json=body)).status_code == 200
    assert database.run is not None and database.run.outcomes == report


_JSON = "application/json"
_LEAK = "LEAK"


def _event(**changed: Any) -> bytes:
    """The agreed event for run `r`, with fields changed, or left out where `...`."""
    event = {"type": "workflow.run.ended", "version": 1, "run": "r"} | changed
    return json.dumps({k: v for k, v in event.items() if v is not ...}).encode()


@pytest.mark.parametrize(
    ("body", "content_type", "answer", "names_the_run"),
    [
        (_event(type=_LEAK), _JSON, (422, "wrong_type"), True),
        (_event(type=...), _JSON, (422, "wrong_type"), True),
        (_event(type=None, version=..., run=_LEAK), _JSON, (422, "wrong_type"), False),
        (_event(version=2), _JSON, (422, "wrong_version"), True),
        (_event(version=...), _JSON, (422, "wrong_version"), True),
        (_event(version=True), _JSON, (422, "wrong_version"), True),
        (_event(version=1.0), _JSON, (422, "wrong_version"), True),
        (_event(version=_LEAK, run=[_LEAK]), _JSON, (422, "wrong_version"), False),
        (_event(run=...), _JSON, (422, "no_run"), False),
        (_event(run=None), _JSON, (422, "no_run"), False),
        (_event(run=" "), _JSON, (422, "no_run"), False),
        (_event(LEAK=_LEAK), _JSON, (422, "bad_field"), True),
        (_event(cli="codex", session=_LEAK), _JSON, (422, "bad_field"), True),
        (_event(lane=f"{_LEAK}/x"), _JSON, (422, "bad_field"), False),
        (_event(run=[_LEAK]), _JSON, (422, "bad_field"), False),
        (_event()[:-1], _JSON, (422, "not_json"), False),
        (b"[" + _event() + b"]", _JSON, (422, "not_json"), False),
        (b'{"run": "\xff"}', _JSON, (422, "not_json"), False),
        (b"[" * 200_000, _JSON, (422, "not_json"), False),
        (b"", _JSON, (422, "not_json"), False),
        (_event(), "text/plain", (422, "not_json"), False),
        (_event(run=_LEAK), _JSON, (404, "unknown_run"), False),
        (_event(lane=_LEAK), _JSON, (404, "unknown_run"), False),
    ],
    ids=lambda value: str(value)[:60] if isinstance(value, bytes) else "",
)
async def test_a_refused_event_says_why_and_is_logged_without_what_was_sent(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    body: bytes,
    content_type: str,
    answer: tuple[int, str],
    names_the_run: bool,
) -> None:
    """Half an event is a mistake to say, not a plain end to carry out."""
    await _add(database, store, _batch(1, 1))
    database.subjects.clear()
    headers = {"Authorization": f"Bearer {KEY}", "Content-Type": content_type}

    refused = await client.post(
        f"/workflows/{WORKFLOW}/end", content=body, headers=headers
    )

    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"]) == answer
    assert set(detail) == {"code", "message"} and detail["message"]
    (call,) = _calls(database)
    run = database.run
    assert run is not None and run.ended_at is None and _events(database) == []
    assert (call.workflow_id, call.outcome) == (WORKFLOW, answer[1])
    assert call.run_id == (run.run_id if names_the_run else None)
    assert database.subjects == [
        f"refinement:{WORKFLOW}",
        f"__live_refinement_cards__:{json.dumps([OWNER, str(WORKFLOW)])}",
    ]
    kept = [getattr(call, column.name) for column in call.__table__.columns]
    assert _LEAK not in refused.text and _LEAK not in str(kept)


async def test_a_bad_name_is_answered_with_what_a_name_may_be(
    client: httpx.AsyncClient,
) -> None:
    """The sender can put right what the message names, field and rule."""
    headers = {"Authorization": f"Bearer {KEY}", "Content-Type": _JSON}
    said = [
        (
            await client.post(
                f"/workflows/{WORKFLOW}/end", content=body, headers=headers
            )
        ).json()["detail"]["message"]
        for body in (
            _event(lane="a/b"),
            _event(run="r" * (trace_ingest.NAME_MAX_BYTES + 1)),
            _event(lane="l" * 100, run="r" * (trace_ingest.NAME_MAX_BYTES - 50)),
        )
    ]

    limit = f"must be at most {trace_ingest.NAME_MAX_BYTES} bytes"
    assert said == [
        "lane: must be one folder name, not a path",
        f"run: {limit}",
        f"lane and run together {limit}",
    ]


async def test_the_log_tells_a_first_event_from_a_repeat_and_leaves_plain_ends_out(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """The CLI ends a run at each close, and an owner signed in used no key."""
    await _add(database, store, _batch(1, 1))
    url, headers = f"/workflows/{WORKFLOW}/end", {"Authorization": f"Bearer {KEY}"}

    await client.post(url, json={"run": "r"}, headers=headers)
    await client.post(url, json={"run": "gone"}, headers=headers)
    await client.post(url, json={"run": "r", "more": 1}, headers=headers)
    assert _calls(database) == []
    for _ in range(2):
        await client.post(
            url, content=_event(), headers=headers | {"Content-Type": _JSON}
        )
    browser = [
        await client.post(url, content=body, headers={"Content-Type": _JSON})
        for body in (_event(), _event(version=2), b"{")
    ]

    run = database.run
    assert run is not None
    assert [(one.outcome, one.run_id) for one in _calls(database)] == [
        ("accepted", run.run_id),
        ("repeated", run.run_id),
    ]
    assert [one.status_code for one in browser] == [200, 422, 422]
    assert [one.json()["detail"]["code"] for one in browser[1:]] == [
        "wrong_version",
        "not_json",
    ]


async def test_a_plain_end_is_refused_as_it_was_before_there_were_events(
    client: httpx.AsyncClient,
) -> None:
    """The CLI and the page read a list of fields and a sentence, not a code."""
    url, headers = f"/workflows/{WORKFLOW}/end", {"Authorization": f"Bearer {KEY}"}

    field = await client.post(url, json={"run": "r", "more": 1}, headers=headers)
    gone = await client.post(url, json={"run": "r"}, headers=headers)

    assert field.status_code == 422
    assert field.json() == {
        "detail": [
            {
                "type": "extra_forbidden",
                "loc": ["body", "more"],
                "msg": "Extra inputs are not permitted",
            }
        ]
    }
    assert (gone.status_code, gone.json()) == (404, {"detail": "Run not found"})


async def test_a_refusal_whose_workflow_was_deleted_meanwhile_is_still_answered(
    client: httpx.AsyncClient, database: Database
) -> None:
    """The log goes with its workflow, so there is nothing left to write to."""
    database.rows["trace_folders"].clear()
    headers = {"Authorization": f"Bearer {KEY}", "Content-Type": _JSON}

    refused = await client.post(
        f"/workflows/{WORKFLOW}/end", content=_event(version=2), headers=headers
    )

    assert (refused.status_code, _calls(database)) == (422, [])


async def test_no_connection_is_held_while_the_end_is_read(
    client: httpx.AsyncClient, database: Database, store: LocalNamedObjectStore
) -> None:
    """A sender on a slow line keeps no connection from the others."""
    await _add(database, store, _batch(1, 1))
    open_while_read: list[int] = []

    async def body():
        """The event in one piece, noting the open connections."""
        open_while_read.append(database.open)
        yield _event()

    ended = await client.post(
        f"/workflows/{WORKFLOW}/end",
        content=body(),
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": _JSON},
    )

    assert (ended.status_code, open_while_read) == (200, [0])


def test_the_log_takes_every_code_a_call_can_end_with() -> None:
    """A code its table does not know would turn that refusal into a 500."""
    table = WorkflowRunEventCall.__table__
    assert isinstance(table, sa.Table)
    (known,) = [
        str(rule.sqltext)
        for rule in table.constraints
        if isinstance(rule, sa.CheckConstraint)
    ]
    codes = {"accepted", "repeated", *get_args(run_end_calls.RefusalCode)}

    assert set(re.findall(r"'(\w+)'", known)) == codes


async def test_the_batch_route_answers_a_sender_it_can_resume(
    client: httpx.AsyncClient,
) -> None:
    """The stored, gap and malformed answers a sender decides its next step from."""
    url = f"/workflows/{WORKFLOW}/batches"
    headers = {"Authorization": f"Bearer {KEY}"}

    good = await client.post(url, json=_batch(1, 1).model_dump(), headers=headers)
    gap = await client.post(url, json=_batch(5, 2).model_dump(), headers=headers)
    broken = await client.post(url, content=b"\xff{", headers=headers)

    assert good.status_code == 200 and good.json()["stored"] is True
    assert gap.status_code == 409
    detail = gap.json()["detail"]
    assert detail.pop("message")
    assert detail == {"code": "batch_gap", "last_batch": 1, "last_step_id": 1}
    assert broken.status_code == 422


async def test_a_batch_masking_makes_too_large_to_read_is_refused(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader stops for good at an object over its limit, so none is stored."""
    batch = _batch(1, 1)
    size = len(trace_ingest._stored_form(batch, 0)[1])
    url, headers = f"/workflows/{WORKFLOW}/batches", {"Authorization": f"Bearer {KEY}"}

    monkeypatch.setattr(trace_ingest, "MAX_LIVE_STREAM_BYTES", size - 1)
    over = await client.post(url, json=batch.model_dump(), headers=headers)
    held = (database.run, await _names(store))
    monkeypatch.setattr(trace_ingest, "MAX_LIVE_STREAM_BYTES", size)
    fits = await client.post(url, json=batch.model_dump(), headers=headers)

    assert (over.status_code, held) == (413, (None, []))
    assert fits.status_code == 200


@pytest.mark.parametrize("backend", list(StorageBackend))
async def test_the_storage_backend_alone_picks_where_batches_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: StorageBackend
) -> None:
    """A local app with a bucket configured still writes no batch to the cloud, and a
    cloud app writes none to the CAS bucket, which the Batch runner account reads."""
    settings = Settings(
        data_dir=tmp_path,
        storage=StorageSettings(
            backend=backend, bucket="cas", project="p", signing_service_account="signer"
        ),
    )
    opened: list[str] = []

    def cloud(bucket: str, **_options: object) -> LocalNamedObjectStore:
        """Record the bucket a cloud store was asked for."""
        opened.append(bucket)
        return LocalNamedObjectStore(tmp_path / "cloud")

    monkeypatch.setattr(deps, "GcsNamedObjectStore", cloud)

    await deps.build_workflow_trace_store(settings).write_new("a", b"1")

    in_cloud = backend is StorageBackend.GCS
    assert opened == (["p-workflow-traces"] if in_cloud else [])
    assert (tmp_path / "workflow-traces" / "a").exists() is not in_cloud


@pytest.mark.parametrize("outage", [NotFound("no bucket"), Forbidden("no access")])
async def test_a_batch_waits_out_a_missing_or_refused_bucket(
    client: httpx.AsyncClient,
    database: Database,
    store: LocalNamedObjectStore,
    outage: Exception,
) -> None:
    """The sender gets a 503 it retries, the batch goes nowhere else, and the same batch
    is stored once the bucket answers."""
    cloud = MagicMock()
    upload = cloud.bucket.return_value.blob.return_value.upload_from_string
    upload.side_effect = outage
    refused = GcsNamedObjectStore("p-workflow-traces", project="p", client=cloud)
    overrides = client._transport.app.dependency_overrides  # type: ignore[attr-defined]
    url, headers = f"/workflows/{WORKFLOW}/batches", {"Authorization": f"Bearer {KEY}"}

    overrides[deps.get_workflow_trace_store] = lambda: refused
    down = await client.post(url, json=_batch(1, 1).model_dump(), headers=headers)
    assert database.session is not None
    held = (database.session.last_batch, await _names(store))
    overrides[deps.get_workflow_trace_store] = lambda: store
    again = await client.post(url, json=_batch(1, 1).model_dump(), headers=headers)

    assert (down.status_code, held) == (503, (0, []))
    assert "bucket" not in down.text and "access" not in down.text
    cloud.bucket.assert_called_once_with("p-workflow-traces")
    assert (again.status_code, again.json()["stored"]) == (200, True)


def test_a_batch_number_past_eight_digits_is_invalid() -> None:
    """The reader would skip its object, and the session's stream would stop there."""
    last = 99_999_999

    assert _batch(last).batch == last
    with pytest.raises(ValidationError):
        _batch(last + 1)


def test_every_whole_number_a_batch_carries_has_a_maximum() -> None:
    """A new count with none would pass here and fail its column after the store."""
    fields = SessionBatch.model_json_schema()["properties"]
    whole = {
        name: kind.get("maximum")
        for name, field in fields.items()
        for kind in field.get("anyOf", [field])
        if kind.get("type") == "integer"
    }

    assert {"batch", "total_tokens"} <= whole.keys()
    assert [name for name, maximum in whole.items() if maximum is None] == []


def test_the_largest_batch_number_has_a_name_the_reader_takes() -> None:
    """A stored batch the reader skips would stop the session's stream for good."""
    last = SessionBatch.model_json_schema()["properties"]["batch"]["maximum"]
    name = workflow_batch_name(OWNER, WORKFLOW, "mac", "run", UUID(int=2), last)

    assert _BATCH_NAME.fullmatch(name.partition(f"{UUID(int=2)}/")[2])


def test_a_step_id_past_its_column_is_invalid() -> None:
    """Stored first, it would fail the row and leave every retry on that object."""
    last = 2**31 - 1

    assert _batch(1, last).steps[0]["step_id"] == last
    with pytest.raises(ValidationError):
        _batch(1, last, last + 1)


def test_every_float_of_the_live_tables_must_be_finite() -> None:
    """Postgres sorts NaN and Infinity above every number, so `>= 0` alone would store
    them; each float column has a check that is exactly this one."""
    refused = "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)"
    tables: tuple[Any, ...] = (TraceRun.__table__, TraceSession.__table__)
    unguarded = [
        f"{table.name}.{column.name}"
        for table in tables
        for column in table.columns
        if isinstance(column.type, sa.Numeric)
        and f"{column.name} NOT IN {refused}"
        not in [
            str(check.sqltext)
            for check in table.constraints
            if isinstance(check, sa.CheckConstraint)
        ]
    ]
    assert unguarded == []


def test_antigravity_cached_input_is_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A captured Antigravity usage shape prices fresh and cached input separately."""
    from ge_cli_core.antigravity_session import project_antigravity_session
    from ge_core.live import cost

    monkeypatch.setattr(cost, "litellm_module", lambda: SimpleNamespace(model_cost={}))
    data = (
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-22T10:00:00Z",
                "content": "made-up response",
                "model": "claude-sonnet-5-6",
                "input_tokens": 2152,
                "output_tokens": 29,
                "cache_read_tokens": 14314,
            }
        ).encode()
        + b"\n"
    )
    piece = project_antigravity_session(data)
    assert piece.total_tokens == 16495
    assert trace_ingest._step_cost(piece.steps[0]) == pytest.approx(0.0060254)


async def test_run_end_and_late_batches_queue_workflow_run_save(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """Ending a session or repeating a run end asks nothing; ending the run, a late
    batch after it, and a resumed run's second end each queue one save ask."""
    await _add(database, store, _batch(1, 1))
    await trace_ingest.end_run(
        database,  # type: ignore[arg-type]
        WORKFLOW,
        "r",
        cli="claude-code",
        cli_session_id="s",
    )
    assert database.work == []

    for _ in range(2):
        ended = await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    expected = ("workflow", [OWNER, str(WORKFLOW), str(ended.run_id)])
    assert [(ask.kind, json.loads(ask.subject)) for ask in database.work] == [expected]

    # A late batch while the run stays ended queues another save.
    await _add(database, store, _batch(2, 2))
    assert len(database.work) == 2

    # Reopening queues nothing while running; the second end queues another save.
    await _add(database, store, _batch(3, 3, reopen=True))
    assert len(database.work) == 2
    await trace_ingest.end_run(database, WORKFLOW, "r")  # type: ignore[arg-type]
    assert len(database.work) == 3
    assert all((ask.kind, json.loads(ask.subject)) == expected for ask in database.work)


COLLECTING = UUID(int=9)


@pytest.fixture
def refined(database: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """The workflow with a running job, and the app's own collection, turned on."""
    trust_google_key(monkeypatch)
    monkeypatch.setattr(refinement_jobs, "parties_active", AsyncMock(return_value=True))
    folders = database.rows["trace_folders"]
    folders[0].name = "api/tests"
    folders.append(
        TraceFolder(folder_id=COLLECTING, keeps_refinement=True, collecting=True)
    )
    database.rows["refinement_rounds"].append(
        RefinementRound(round_id=WORKFLOW, workflow_id=WORKFLOW, user_id=OWNER)
    )
    database.rows["refinement_jobs"].append(
        RefinementJob(
            job_id=WORKFLOW,
            round_id=WORKFLOW,
            key_sha256=hashlib.sha256(b"job-key").hexdigest(),
            admitted_at=datetime.now(UTC),
        )
    )
    return database


async def _send_as_job(
    database: Database, store: Any, **changed: Any
) -> httpx.Response:
    """The app's answer to one session batch from the job, *changed*."""
    app = FastAPI()
    app.include_router(internal_refinement.router)
    app.state.sessionmaker = database
    app.dependency_overrides[deps.get_workflow_trace_store] = lambda: store
    app.dependency_overrides[deps.get_api_config] = lambda: settings()
    body = _batch(1, 1, seat="builder").model_dump(exclude={"lane", "run", "reopen"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        return await client.post(
            f"/internal/refinement/jobs/{WORKFLOW}/session",
            json=body | {"work": "refinement"} | changed,
            headers={
                "authorization": f"Bearer {token(email=JOB)}",
                "x-refinement-job-key": "job-key",
            },
        )


async def test_a_jobs_sessions_are_collected_while_an_admin_has_it_on(
    refined: Database, store: LocalNamedObjectStore
) -> None:
    """They are a run of the app's own row, in a lane named after the job's workflow,
    which the run remembers. No person's name is on their files."""
    kept = await _send_as_job(refined, store)
    refined.rows["trace_folders"][0].name = "renamed"
    second = await _send_as_job(refined, store, session="helper")
    refined.rows["trace_folders"][1].collecting = False
    off = await _send_as_job(refined, store, session="later")

    assert (kept.status_code, second.status_code, off.status_code) == (200, 200, 204)
    names = [name async for name in store.names("")]
    assert len(names) == 2
    assert all(name.startswith(f"users/app/workflows/{COLLECTING}/") for name in names)
    (run,) = refined.rows["trace_runs"]
    assert (run.workflow_id, run.source_workflow_id) == (COLLECTING, WORKFLOW)
    assert run.lane == f"api-tests {str(WORKFLOW)[:8]}"
    assert [one.seat for one in refined.rows["trace_sessions"]] == ["builder"] * 2


async def test_a_job_that_ends_while_it_sends_its_first_batch_keeps_no_run(
    refined: Database, store: LocalNamedObjectStore
) -> None:
    """Nothing else would end that run, so it would stay open and save no files."""
    refined.rows["refinement_jobs"][0].ended_at = datetime.now(UTC)
    with pytest.raises(WorkflowGone):
        await trace_ingest.add_batch(
            refined,  # type: ignore[arg-type]
            store,
            COLLECTING,
            _batch(1, 1),
            n_bytes=100,
            source=RunSource(WORKFLOW, job_id=WORKFLOW),
        )
    assert refined.rows["trace_runs"] == []


async def test_a_finished_job_ends_the_run_that_was_kept_of_it(
    refined: Database, store: LocalNamedObjectStore
) -> None:
    """Its files are written, and the refinement service hears nothing of it."""
    await _send_as_job(refined, store, work="eval")
    await end_collected(refined, WORKFLOW)  # type: ignore[arg-type]

    (run,) = refined.rows["trace_runs"]
    assert run.ended_at is not None and run.lane.endswith(" evals")
    assert [json.loads(ask.subject) for ask in refined.work] == [
        ["app", str(COLLECTING), str(run.run_id)]
    ]
    assert _events(refined) == []


async def test_recreated_run_avoids_pending_deletion_storage_prefix(
    database: Database, store: LocalNamedObjectStore
) -> None:
    """A recreated run takes a fresh run_id folder when its lead prefix is queued."""
    started = datetime(2026, 12, 28, 1, 0, 0, tzinfo=UTC)
    pending_folder = trace_ingest.run_folder(started, UUID(int=1), "s")
    database.work.append(
        GatewayCallWork(
            work_id=1,
            kind="workflow",
            subject=json.dumps([OWNER, str(WORKFLOW), "mac", pending_folder]),
        )
    )
    batch = _batch(1, 1, lane="mac", started_at=started)
    await trace_ingest.add_batch(
        database,  # type: ignore[arg-type]
        store,
        WORKFLOW,
        batch,
        n_bytes=100,
    )
    (run,) = database.rows["trace_runs"]
    assert run.folder != pending_folder
    assert run.folder == trace_ingest.run_folder(started, run.run_id, None)


async def test_start_run_checks_pending_cleanup_under_files_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """start_run queries TraceFolder.files_owner so keeps_refinement matches 'app'."""
    database = Database()
    database.rows["trace_folders"] = [
        TraceFolder(folder_id=WORKFLOW, owner_id=None, keeps_refinement=True)
    ]
    now = datetime(2026, 12, 28, 2, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        trace_ingest, "datetime", SimpleNamespace(now=lambda _zone: now)
    )
    first_id = UUID("aaaaaaaa-0000-0000-0000-000000000001")
    second_id = UUID("bbbbbbbb-0000-0000-0000-000000000002")
    ids = iter((first_id, second_id))
    monkeypatch.setattr(trace_ingest, "uuid4", lambda: next(ids))
    blocked_folder = trace_ingest.run_folder(now, first_id, None)
    database.work.append(
        GatewayCallWork(
            work_id=2,
            kind="workflow",
            subject=json.dumps(["app", str(WORKFLOW), "mac", blocked_folder]),
        )
    )
    await trace_ingest.start_run(
        database,  # type: ignore[arg-type]
        WORKFLOW,
        "r-app",
        lane="mac",
        source_url=None,
    )
    (run,) = database.rows["trace_runs"]
    assert run.run_id == second_id
    assert run.folder != blocked_folder
