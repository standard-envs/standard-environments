"""Statement shapes recorded for a slow request, never the SQL text."""

import asyncio
import json
import logging
from contextlib import suppress
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.responses import Response

from ge_api.db.tables import Task, User
from ge_api.performance import RequestTimingMiddleware, _project, _timings
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role


def _users_shape(*features: str) -> str:
    """A typed users read, named from the model rather than from SQL text."""
    return " ".join(("select", User.__table__.fullname, *features))


def _tasks_shape(verb: str, *features: str) -> str:
    """A mapped tasks statement, named from the model rather than SQL text."""
    return " ".join((verb, Task.__table__.fullname, *features))


def _api_lines(caplog) -> list[tuple[logging.LogRecord, dict]]:
    """Each `api_request` record and the object it logged."""
    lines = []
    for record in caplog.records:
        if record.name != "uvicorn.error.ge_api.performance":
            continue
        if record.message.startswith("api_request "):
            lines.append(
                (record, json.loads(record.message.removeprefix("api_request ")))
            )
    return lines


def _assert_ledger_row(row: dict, *, sqlstate: str | None = None) -> None:
    """One shape carries the ledger fields and a UTC interval, never a wait."""
    keys = [
        "shape",
        "count",
        "total_ms",
        "longest_ms",
        "started_at",
        "ended_at",
        "backend_pid",
    ]
    if sqlstate is not None:
        keys.append("sqlstate")
    assert set(row) == set(keys)
    assert isinstance(row["count"], int) and row["count"] >= 1
    assert isinstance(row["total_ms"], int | float)
    assert isinstance(row["longest_ms"], int | float)
    assert isinstance(row["backend_pid"], int)
    assert row["started_at"].endswith("Z") and "+00:00" not in row["started_at"]
    assert row["ended_at"].endswith("Z") and "+00:00" not in row["ended_at"]
    assert row["started_at"] <= row["ended_at"]
    assert row["total_ms"] + 0.05 >= row["longest_ms"]
    if sqlstate is None:
        assert "sqlstate" not in row
    else:
        assert row["sqlstate"] == sqlstate


def _assert_timing_header(messages: list[dict]) -> None:
    """Server-Timing stays the five durations and carries no statement text."""
    header = dict(messages[0]["headers"])[b"server-timing"].decode()
    names = [part.split(";dur=")[0] for part in header.split(", ")]
    assert names == ["api", "db", "db_connect", "auth", "queue"]
    assert "db_statements" not in header
    assert "select" not in header


def _header_db_ms(messages: list[dict]) -> float:
    """The db duration captured when response headers were sent."""
    header = dict(messages[0]["headers"])[b"server-timing"].decode()
    for part in header.split(", "):
        name, _, value = part.partition(";dur=")
        if name == "db":
            return float(value)
    raise AssertionError(header)


async def _ok(send) -> None:
    """Close a probe response."""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _one_request(app) -> list[dict]:
    """Run one middleware request and return its response messages."""
    messages: list[dict] = []

    async def receive():
        """Supply an empty request body."""
        return {"type": "http.request", "body": b""}

    async def send(message):
        """Retain the emitted response messages."""
        messages.append(message)

    await RequestTimingMiddleware(app)(
        {
            "type": "http",
            "method": "GET",
            "path": "/probe",
            "query_string": b"",
            "route": SimpleNamespace(path="/probe"),
        },
        receive,
        send,
    )
    return messages








def test_a_multi_row_insert_with_an_expression_is_unclassified() -> None:
    """A multi-row insert with a text, literal, or function value is unclassified.
    A typed multi-row insert of plain values keeps its table."""
    expressed = sa.insert(User).values(
        [
            {"user_id": "a", "display_name": sa.text("now()")},
            {"user_id": "b", "display_name": sa.literal_column("secret")},
            {"user_id": "c", "display_name": sa.func.now()},
        ]
    )
    assert _project(expressed) == "unclassified"
    plain = sa.insert(User).values(
        [
            {"user_id": "a", "role": Role.CONTRIBUTOR},
            {"user_id": "b", "role": Role.CONTRIBUTOR},
        ]
    )
    assert _project(plain) == f"insert {User.__table__.fullname}"




























