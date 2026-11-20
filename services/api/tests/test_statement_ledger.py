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


async def test_a_slow_request_groups_statement_shapes_and_the_next_keeps_its_own(
    engine, caplog
):
    """A slow request groups shapes; the next slow request keeps its own counts."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()
    locked = _users_shape("for_update", "nowait")

    async def grouped(scope, receive, send):
        """Three user reads, one lock, and a sleep that crosses one second."""
        async with AsyncSession(engine) as session:
            for _ in range(3):
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "missing-ledger-user")
                )
            await session.execute(
                sa.select(User.user_id)
                .where(User.user_id == "missing-ledger-user")
                .with_for_update(nowait=True)
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await _ok(send)

    async def alone(scope, receive, send):
        """One user read and a sleep, with none of the previous request's locks."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "missing-ledger-user")
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await _ok(send)

    first_messages = await _one_request(grouped)
    second_messages = await _one_request(alone)
    (first_record, first), (second_record, second) = _api_lines(caplog)
    assert first["db_queries"] == 5
    assert second["db_queries"] == 2
    assert first["db_ms"] >= 1000
    assert second["db_ms"] >= 1000
    assert "db_statements" in first
    assert "db_statements" in second
    first_rows = first["db_statements"]
    second_rows = second["db_statements"]
    assert first_rows[0]["shape"] == "unclassified"
    assert first_rows[0]["total_ms"] > max(row["total_ms"] for row in first_rows[1:])
    assert {row["shape"]: row["count"] for row in first_rows} == {
        "unclassified": 1,
        users: 3,
        locked: 1,
    }
    assert {row["shape"]: row["count"] for row in second_rows} == {
        "unclassified": 1,
        users: 1,
    }
    for row in (*first_rows, *second_rows):
        _assert_ledger_row(row)
    for line, rows in ((first, first_rows), (second, second_rows)):
        assert abs(sum(row["total_ms"] for row in rows) - line["db_ms"]) < 1
    _assert_timing_header(first_messages)
    _assert_timing_header(second_messages)
    assert "pg_sleep" not in first_record.message
    assert "pg_sleep" not in second_record.message
    assert "SELECT" not in first_record.message
    assert "SELECT" not in second_record.message


async def test_the_statement_ledger_hides_bind_literal_and_error_text(engine, caplog):
    """A slow request's line has shapes and none of the bind, literal, or error text."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    bind = "ledger-bind-9f3c1a"
    literal = "ledger-literal-9f3c1a"
    error = "ledger-error-9f3c1a"

    async def app(scope, receive, send):
        """Read with a bind and a literal, sleep, then fail a cast of the sentinel."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id, sa.literal(literal)).where(User.user_id == bind)
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
            try:
                await session.execute(
                    sa.text("SELECT CAST('ledger-error-9f3c1a' AS integer)")
                )
            except sa.exc.DBAPIError:
                await session.rollback()
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 3
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = {row["shape"]: row for row in line["db_statements"]}
    assert rows[_users_shape()]["count"] == 1
    assert rows["unclassified"]["count"] == 2
    for row in line["db_statements"]:
        _assert_ledger_row(row)
        assert row.get("sqlstate") != "22P02"
    for secret in (
        bind,
        literal,
        error,
        "22P02",
        "invalid input syntax",
        "SELECT",
        "pg_sleep",
    ):
        assert secret not in record.message


async def test_overlapping_statement_ledgers_stay_separate(engine, caplog):
    """Two requests open together each keep the user reads they started."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def read(count: int) -> None:
        """Read users `count` times, then sleep past the threshold."""

        async def app(scope, receive, send):
            """Run this request's own statements."""
            async with AsyncSession(engine) as session:
                for _ in range(count):
                    await session.execute(
                        sa.select(User.user_id).where(User.user_id == "overlap-user")
                    )
                await session.execute(sa.text("SELECT pg_sleep(1.05)"))
            await _ok(send)

        await _one_request(app)

    await asyncio.gather(read(2), read(5))
    lines = _api_lines(caplog)
    assert len(lines) == 2
    counts = []
    for record, line in lines:
        assert line["db_queries"] in (3, 6)
        assert "db_statements" in line
        assert line["db_ms"] >= 1000
        rows = line["db_statements"]
        assert {row["shape"]: row["count"] for row in rows}[users] in (2, 5)
        assert {row["shape"]: row["count"] for row in rows}["unclassified"] == 1
        for row in rows:
            _assert_ledger_row(row)
        counts.append(next(row["count"] for row in rows if row["shape"] == users))
        assert "SELECT" not in record.message
        assert "pg_sleep" not in record.message
        assert line["db_queries"] == counts[-1] + 1
    assert sorted(counts) == [2, 5]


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


async def test_an_ordinary_request_omits_the_statement_ledger(engine, caplog):
    """A request under the driver threshold logs no statement ledger."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """Read one user and answer."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "ordinary-user")
            )
        await _ok(send)

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 1
    assert line["db_ms"] < 1000
    assert "db_statements" not in line
    assert "db_statements" not in record.message
    _assert_timing_header(messages)


async def test_an_ordinary_request_keeps_a_raw_interval_and_omits_the_ledger(
    engine, caplog, monkeypatch
):
    """A fast request keeps one raw interval, never projects, and omits the ledger."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    held: dict = {}

    def explode(statement):
        """A short request must not project a shape."""
        raise AssertionError("shape")

    monkeypatch.setattr("ge_api.performance._shape", explode)

    async def app(scope, receive, send):
        """Read one user, record the held interval, and answer."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "ordinary-shape")
            )
            timings = _timings.get()
            assert timings is not None
            held["open"] = len(timings.intervals)
            held["names"] = set(timings.statements)
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 1
    assert line["db_ms"] < 1000
    assert "db_statements" not in line
    assert "db_statements" not in record.message
    assert held["open"] == 1
    assert held["names"] == set()


async def test_two_executions_of_one_select_share_the_cached_statement(engine):
    """Two executions of one select with different binds hold one statement.
    The compiled cache returns that same clause for the shape."""
    left = sa.select(User.user_id).where(User.user_id == "cached-bind-one")
    right = sa.select(User.user_id).where(User.user_id == "cached-bind-two")
    assert left is not right
    held: dict = {}

    async def app(scope, receive, send):
        """Run both binds, then keep the raw intervals."""
        async with AsyncSession(engine) as session:
            await session.execute(left)
            await session.execute(right)
            timings = _timings.get()
            assert timings is not None
            held["queries"] = timings.db_queries
            held["statements"] = [item.statement for item in timings.intervals]
        await _ok(send)

    await _one_request(app)
    assert held["queries"] == 2
    assert len(held["statements"]) == 2
    assert held["statements"][0] is not None
    assert held["statements"][0] is held["statements"][1]


async def test_many_queries_hold_one_tally_per_shape(engine):
    """Finished calls stay raw until the threshold, then one tally per shape."""
    users = _users_shape()
    held: dict = {}
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def mark_inflight(conn, cursor, statement, parameters, context, executemany):
        """Wake the request once the in-flight sleep has opened its interval."""
        if isinstance(statement, str) and "pg_sleep(0.3)" in statement:
            loop.call_soon_threadsafe(started.set)

    async def inflight() -> None:
        """Sleep on a second session so the request session stays free."""
        async with AsyncSession(engine) as session:
            await session.execute(sa.text("SELECT pg_sleep(0.3)"))

    async def app(scope, receive, send):
        """Hold ten raw calls, cross the threshold, then watch one still running."""
        async with AsyncSession(engine) as session:
            for _ in range(6):
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "held-shape")
                )
            for _ in range(4):
                await session.execute(sa.text("SELECT 1"))
            timings = _timings.get()
            assert timings is not None
            held["queries"] = timings.db_queries
            held["open"] = len(timings.intervals)
            held["shapes"] = len(timings.statements)
            held["names"] = set(timings.statements)
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
            held["folded_open"] = len(timings.intervals)
            held["folded_shapes"] = len(timings.statements)
            held["users"] = timings.statements[users].count
            held["plain"] = timings.statements["unclassified"].count
        task = asyncio.create_task(inflight())
        sa.event.listen(engine.sync_engine, "before_cursor_execute", mark_inflight)
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            timings = _timings.get()
            assert timings is not None
            held["running"] = len(timings.intervals)
            held["running_plain"] = timings.statements["unclassified"].count
            await task
            held["done_open"] = len(timings.intervals)
            held["done_plain"] = timings.statements["unclassified"].count
        finally:
            sa.event.remove(engine.sync_engine, "before_cursor_execute", mark_inflight)
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await _ok(send)

    await _one_request(app)
    assert held["queries"] == 10
    assert held["open"] == 10
    assert held["shapes"] == 0
    assert held["names"] == set()
    assert held["folded_open"] == 0
    assert held["folded_shapes"] == 2
    assert held["users"] == 6
    assert held["plain"] == 5
    assert held["running"] == 1
    assert held["running_plain"] == 5
    assert held["done_open"] == 0
    assert held["done_plain"] == 6


async def test_sub_second_driver_calls_log_their_shape_when_the_total_crosses(
    engine, caplog
):
    """Several sub-second driver calls log their shape once the total crosses."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def app(scope, receive, send):
        """Run three sub-second sleeps whose driver time sums past the threshold."""
        async with AsyncSession(engine) as session:
            for _ in range(3):
                await session.execute(sa.text("SELECT pg_sleep(0.4)"))
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 3
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = line["db_statements"]
    assert len(rows) == 1
    row = rows[0]
    assert row["shape"] == "unclassified"
    assert row["count"] == 3
    assert row["longest_ms"] < 1000
    assert row["total_ms"] >= 1000
    _assert_ledger_row(row)
    assert "pg_sleep" not in record.message
    assert "SELECT" not in record.message


async def test_mapped_statements_keep_the_table_and_the_lock_feature(
    isolated_engine, caplog
):
    """A mapped select, insert, update, and delete name tasks, including a key share."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    author = f"ledger-{uuid4().hex}"
    digest = "sha256:" + uuid4().hex + uuid4().hex
    absent = "0" * 64
    selected = _tasks_shape("select")
    locked = _tasks_shape("select", "for_no_key_update")
    inserted = _tasks_shape("insert")
    updated = _tasks_shape("update")
    deleted = _tasks_shape("delete")

    async with AsyncSession(isolated_engine) as session:
        await session.execute(
            sa.insert(User).values(user_id=author, role=Role.CONTRIBUTOR)
        )
        await session.commit()

    async def app(scope, receive, send):
        """Run one mapped statement of each kind, then cross the ledger threshold."""
        async with AsyncSession(isolated_engine) as session:
            await session.execute(sa.select(Task).where(Task.digest == absent).limit(1))
            await session.execute(
                sa.select(Task)
                .where(Task.digest == absent)
                .with_for_update(key_share=True)
            )
            await session.execute(
                sa.insert(Task).values(
                    org="ledger",
                    name=f"shape-{author}",
                    version=1,
                    digest=digest,
                    title="ledger-shape",
                    contributor_id=author,
                    state=ReviewState.DRAFT,
                    visibility=TaskVisibility.PRIVATE,
                )
            )
            await session.execute(
                sa.update(Task)
                .where(Task.digest == absent)
                .values(title="ledger-shape")
            )
            await session.execute(sa.delete(Task).where(Task.digest == absent))
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 6
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    counts = {row["shape"]: row["count"] for row in line["db_statements"]}
    assert counts == {
        "unclassified": 1,
        selected: 1,
        locked: 1,
        inserted: 1,
        updated: 1,
        deleted: 1,
    }
    for row in line["db_statements"]:
        _assert_ledger_row(row)
    assert digest not in record.message
    assert author not in record.message
    assert "SELECT" not in record.message


async def test_a_union_of_mapped_selects_names_both_tables(engine, caplog):
    """A UNION of two mapped selects is named by both tables."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    union = " ".join(
        ("union", *sorted((Task.__table__.fullname, User.__table__.fullname)))
    )

    async def app(scope, receive, send):
        """Union a user id with a contributor id, then cross the threshold."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.union(
                    sa.select(User.user_id).where(User.user_id == "union-user"),
                    sa.select(Task.contributor_id).where(
                        Task.contributor_id == "union-user"
                    ),
                )
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 2
    assert line["db_ms"] >= 1000
    counts = {row["shape"]: row["count"] for row in line["db_statements"]}
    assert counts == {union: 1, "unclassified": 1}
    for row in line["db_statements"]:
        _assert_ledger_row(row)
    assert "union-user" not in record.message
    assert "SELECT" not in record.message


async def test_a_lock_refusal_records_sqlstate_and_its_timeout(engine, caplog):
    """A refused lock records 55P03. A 300ms lock_timeout records that wait too."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    key = 3232323232323
    advisory = "select pg_advisory_lock"

    async with engine.connect() as holder:
        await holder.execute(sa.text("SELECT pg_advisory_lock(:k)"), {"k": key})
        try:

            async def refused(scope, receive, send):
                """Sleep, then hit the held advisory lock under a short timeout."""
                async with AsyncSession(engine) as session:
                    await session.execute(sa.text("SELECT pg_sleep(1.05)"))
                    await session.execute(sa.text("SET lock_timeout = '200ms'"))
                    try:
                        await session.execute(sa.select(sa.func.pg_advisory_lock(key)))
                    except sa.exc.DBAPIError:
                        await session.rollback()
                await _ok(send)

            await _one_request(refused)
            (refused_record, refused_line) = _api_lines(caplog)[0]
            assert refused_line["db_queries"] == 3
            assert refused_line["db_ms"] >= 1000
            assert "db_statements" in refused_line
            refused_rows = {row["shape"]: row for row in refused_line["db_statements"]}
            assert refused_rows["unclassified"]["count"] == 2
            _assert_ledger_row(refused_rows["unclassified"])
            _assert_ledger_row(refused_rows[advisory], sqlstate="55P03")
            assert refused_rows[advisory]["count"] == 1
            assert "wait_ms" not in refused_record.message
            assert str(key) not in refused_record.message
            assert "SELECT" not in refused_record.message
            assert "pg_sleep" not in refused_record.message
            assert (
                "canceling statement due to lock timeout" not in refused_record.message
            )

            async def timed_out(scope, receive, send):
                """Sleep, then wait on the held lock under a one-shot timeout."""
                async with AsyncSession(engine) as session:
                    await session.execute(sa.text("SELECT pg_sleep(1.05)"))
                    await session.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
                    try:
                        await session.execute(sa.select(sa.func.pg_advisory_lock(key)))
                    except sa.exc.DBAPIError:
                        await session.rollback()
                await _ok(send)

            await _one_request(timed_out)

        finally:
            await holder.execute(sa.text("SELECT pg_advisory_unlock_all()"))

    timed_record, timed_line = _api_lines(caplog)[1]
    assert timed_line["db_queries"] == 3
    assert timed_line["db_ms"] >= 1000
    assert "db_statements" in timed_line
    timed_rows = {row["shape"]: row for row in timed_line["db_statements"]}
    assert timed_rows["unclassified"]["count"] == 2
    assert timed_rows[advisory]["count"] == 1
    _assert_ledger_row(timed_rows["unclassified"])
    _assert_ledger_row(timed_rows[advisory], sqlstate="55P03")
    assert timed_rows[advisory]["longest_ms"] >= 300
    assert timed_rows[advisory]["total_ms"] >= 300
    assert "wait_ms" not in timed_record.message
    assert str(key) not in timed_record.message


async def test_an_uncontended_advisory_lock_records_its_shape(engine, caplog):
    """A successful advisory lock records driver time and no sqlstate."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    key = 4141414141414
    advisory = "select pg_advisory_lock"

    async def app(scope, receive, send):
        """Sleep past the threshold, take an unheld advisory lock, then release it."""
        async with AsyncSession(engine) as session:
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
            try:
                await session.execute(sa.select(sa.func.pg_advisory_lock(key)))
            finally:
                await session.execute(sa.text("SELECT pg_advisory_unlock_all()"))
        await _ok(send)

    await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 3
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = {row["shape"]: row for row in line["db_statements"]}
    assert rows["unclassified"]["count"] == 2
    assert rows[advisory]["count"] == 1
    _assert_ledger_row(rows["unclassified"])
    _assert_ledger_row(rows[advisory])
    assert "wait_ms" not in record.message
    assert str(key) not in record.message
    assert "SELECT" not in record.message
    assert "pg_sleep" not in record.message


async def test_a_deadlock_records_sqlstate_40p01(engine, caplog):
    """Either backend may be the victim; both requests run the ledger.
    The victim records 40P01 and takes both locks once more."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    key_a = 5151515151515
    key_b = 6161616161616
    advisory = "select pg_advisory_xact_lock"
    ready_a = asyncio.Event()
    ready_b = asyncio.Event()

    async def one_side(own, other, mine, theirs):
        """Hold one advisory key, then the other key.
        On 40P01, roll back and take both keys once more."""

        async def app(scope, receive, send):
            """Run that lock sequence inside this request."""
            async with AsyncSession(engine) as session:
                await session.execute(sa.select(sa.func.pg_advisory_xact_lock(own)))
                mine.set()
                await theirs.wait()
                try:
                    await session.execute(
                        sa.select(sa.func.pg_advisory_xact_lock(other))
                    )
                except sa.exc.DBAPIError as exc:
                    assert getattr(exc.orig, "sqlstate", None) == "40P01"
                    await session.rollback()
                    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(own)))
                    await session.execute(
                        sa.select(sa.func.pg_advisory_xact_lock(other))
                    )
            await _ok(send)

        return await _one_request(app)

    # Both sides call this path. Postgres chooses the victim, and the
    # ledger row with 40P01 is that victim, whichever request it was.
    results = await asyncio.gather(
        one_side(key_a, key_b, ready_a, ready_b),
        one_side(key_b, key_a, ready_b, ready_a),
    )
    for messages in results:
        assert messages[0]["status"] == 200
    lines = _api_lines(caplog)
    assert len(lines) == 2
    victims = []
    survivors = []
    for record, line in lines:
        assert "deadlock detected" not in record.message
        assert str(key_a) not in record.message
        assert str(key_b) not in record.message
        assert "SELECT" not in record.message
        assert line["status"] == 200
        assert line["db_ms"] >= 1000
        assert "db_statements" in line
        rows = {row["shape"]: row for row in line["db_statements"]}
        assert set(rows) == {advisory}
        if rows[advisory].get("sqlstate") == "40P01":
            victims.append(rows[advisory])
            _assert_ledger_row(rows[advisory], sqlstate="40P01")
        else:
            survivors.append(rows[advisory])
            _assert_ledger_row(rows[advisory])
    assert len(victims) == 1 and victims[0]["count"] == 4
    assert len(survivors) == 1 and survivors[0]["count"] == 2


async def test_sql_after_the_final_body_cannot_open_the_statement_ledger(
    engine, caplog
):
    """SQL after the final body cannot open a ledger; counters still include it."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def slow() -> None:
        """Sleep after the response body has already been sent."""
        async with AsyncSession(engine) as session:
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))

    async def app(scope, receive, send):
        """Read one user, answer, then let the background sleep run."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "post-body-user")
            )
        await Response(b"ok", background=BackgroundTask(slow))(scope, receive, send)

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 2
    assert line["db_ms"] >= 1000
    assert "db_statements" not in line
    assert "db_statements" not in record.message
    assert "SELECT" not in record.message
    assert "pg_sleep" not in record.message
    _assert_timing_header(messages)
    assert _header_db_ms(messages) < 1000


async def test_sql_after_an_interim_chunk_joins_the_ledger_and_stops_at_the_final_body(
    engine, caplog
):
    """SQL after an interim chunk joins the ledger and stops at the final body."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def app(scope, receive, send):
        """Send one chunk, run SQL, finish the body, then read once more."""
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "interim-user")
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await send({"type": "http.response.body", "body": b"done"})
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "interim-user")
            )

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 3
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = {row["shape"]: row for row in line["db_statements"]}
    assert rows[users]["count"] == 1
    assert rows["unclassified"]["count"] == 1
    assert set(rows) == {users, "unclassified"}
    for row in line["db_statements"]:
        _assert_ledger_row(row)
    assert "SELECT" not in record.message
    assert "pg_sleep" not in record.message
    _assert_timing_header(messages)
    assert _header_db_ms(messages) < 1000
    bodies = [
        message["body"]
        for message in messages
        if message["type"] == "http.response.body"
    ]
    assert bodies == [b"part", b"done"]


async def test_a_slow_response_freezes_its_ledger_before_later_sql(engine, caplog):
    """Rows freeze on the final body; a background read cannot join them."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def later() -> None:
        """Read one more user after the body has been sent."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "frozen-user")
            )

    async def app(scope, receive, send):
        """Sleep past the threshold, answer, then read once more in the background."""
        async with AsyncSession(engine) as session:
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "frozen-user")
            )
            await session.execute(
                sa.select(User.user_id).where(User.user_id == "frozen-user")
            )
            await session.execute(sa.text("SELECT pg_sleep(1.05)"))
        await Response(b"ok", background=BackgroundTask(later))(scope, receive, send)

    messages = await _one_request(app)
    (record, line) = _api_lines(caplog)[0]
    assert line["db_queries"] == 4
    assert line["db_ms"] >= 1000
    assert "db_statements" in line
    rows = {row["shape"]: row for row in line["db_statements"]}
    assert rows[users]["count"] == 2
    assert rows["unclassified"]["count"] == 1
    assert set(rows) == {users, "unclassified"}
    for row in line["db_statements"]:
        _assert_ledger_row(row)
    _assert_timing_header(messages)
    assert _header_db_ms(messages) >= 1000
    assert "SELECT" not in record.message
    assert "pg_sleep" not in record.message


async def test_a_detached_task_finds_the_statement_ledger_closed_and_empty(
    engine, caplog
):
    """A task created during the request finds the ledger closed and empty."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    users = _users_shape()

    async def phase(slow: bool) -> dict:
        """Record two calls, detach a third, and return that request's log line."""
        release = asyncio.Event()
        box: dict = {}

        async def later() -> None:
            """Read once more only after the caller releases this task."""
            await release.wait()
            async with AsyncSession(engine) as session:
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "detach-user")
                )
            box["ran"] = True

        async def app(scope, receive, send):
            """Record two driver calls, detach the third read, then finish or abort."""
            async with AsyncSession(engine) as session:
                await session.execute(
                    sa.select(User.user_id).where(User.user_id == "detach-user")
                )
                if slow:
                    await session.execute(sa.text("SELECT pg_sleep(1.05)"))
                else:
                    await session.execute(
                        sa.select(User.user_id).where(User.user_id == "detach-user")
                    )
            box["timings"] = _timings.get()
            box["task"] = asyncio.create_task(later())
            if slow:
                raise RuntimeError("abort-ledger")
            await _ok(send)

        timings = None
        try:
            if slow:
                with pytest.raises(RuntimeError, match="abort-ledger"):
                    await _one_request(app)
            else:
                await _one_request(app)
            timings = box["timings"]
            assert getattr(timings, "ledger_closed", False) is True
            assert timings.statements == {}
        finally:
            release.set()
            task = box.get("task")
            if task is not None:
                await task
        assert box["ran"] is True
        assert timings is not None
        assert timings.statements == {}
        return _api_lines(caplog)[-1][1]

    quiet = await phase(False)
    assert quiet["db_queries"] == 2
    assert quiet["db_ms"] < 1000
    assert "db_statements" not in quiet

    aborted = await phase(True)
    assert aborted["db_queries"] == 2
    assert aborted["db_ms"] >= 1000
    assert "db_statements" in aborted
    counts = {row["shape"]: row["count"] for row in aborted["db_statements"]}
    assert counts[users] == 1
    assert counts["unclassified"] == 1
    for row in aborted["db_statements"]:
        _assert_ledger_row(row)
