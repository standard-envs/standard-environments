"""Time M4 holds of the run-list lock on the checked-out source: passes with and without
a live change, a held public run's pass, and one-account and publication writes."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.eq15_runs_m4 import _load_sources, _seed

#: Matched samples per measure, as the plan's M4 acceptance runs them.
SAMPLES = 5
#: The plan's acceptance: the changed-pass lock median at most this times the unchanged.
ACCEPT_RATIO = 1.25
#: A pair whose two host loads differ by more than this factor is recorded confounded.
CONFOUNDED_LOAD = 2.0
#: The M4 seed's public runs, in the order one is picked for the held-run pass.
HELD_CASES = ("private", "m9", "purge")


def say(**fields: Any) -> None:
    """Write one machine-readable measurement line."""
    print(json.dumps(fields, default=str), flush=True)


def _spread(values: list[float]) -> dict[str, float | int]:
    """Summarize measured values: count, median (p50), min and max."""
    return {
        "n": len(values),
        "median": round(statistics.median(values), 2),
        "min": round(min(values), 2),
        "max": round(max(values), 2),
    }


class _Transactions:
    """Each transaction on an engine: its statements, the wait for and hold of the
    run-list lock up to its commit's return, and its span from begin."""

    def __init__(self, engine: Any, lock_class: int) -> None:
        """Listen on *engine* and wrap its dialect's commit and rollback."""
        from sqlalchemy import event

        self.lock_class = lock_class
        self.open: dict[int, dict[str, Any]] = {}
        self.done: list[dict[str, Any]] = []
        sync = engine.sync_engine
        event.listen(sync, "begin", self._begin)
        event.listen(sync, "before_cursor_execute", self._sent)
        event.listen(sync, "after_cursor_execute", self._returned)
        dialect = sync.dialect
        commit, rollback = dialect.do_commit, dialect.do_rollback

        def committed(connection: Any) -> None:
            """Commit, then close *connection*'s record at the commit's return."""
            commit(connection)
            self._end(connection, "commit")

        def rolled_back(connection: Any) -> None:
            """Roll back, then close *connection*'s record."""
            rollback(connection)
            self._end(connection, "rollback")

        dialect.do_commit = committed
        dialect.do_rollback = rolled_back

    @staticmethod
    def _record() -> dict[str, Any]:
        """A transaction record begun now."""
        return {"began": time.perf_counter(), "statements": 0, "lock_at": None}

    def _begin(self, conn: Any) -> None:
        """Open a record when a transaction begins on *conn*."""
        self.open[id(conn.connection)] = self._record()

    def _sent(self, conn: Any, _cursor: Any, *_rest: Any) -> None:
        """Note when a statement was sent, opening a record if no begin was seen."""
        record = self.open.setdefault(id(conn.connection), self._record())
        record["sent"] = time.perf_counter()

    def _returned(
        self, conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any
    ) -> None:
        """Count a returned statement and mark the first run-list lock it granted."""
        now = time.perf_counter()
        record = self.open.setdefault(id(conn.connection), self._record())
        record["statements"] += 1
        if record["lock_at"] is None and self._locks(statement, parameters):
            record["lock_at"] = now
            record["lock_wait_ms"] = round((now - record["sent"]) * 1000, 2)

    def _locks(self, statement: str, parameters: Any) -> bool:
        """Whether *statement* takes the run-list lock `(lock_class, 0)`."""
        if "pg_advisory_xact_lock" not in statement:
            return False
        values = parameters.values() if isinstance(parameters, dict) else parameters
        return self.lock_class in tuple(values or ()) or (
            f"({self.lock_class}," in statement
        )

    def _end(self, connection: Any, outcome: str) -> None:
        """Close *connection*'s record now, at its commit's or rollback's return."""
        record = self.open.pop(id(connection), None)
        if record is None:
            return
        now = time.perf_counter()
        lock_at = record["lock_at"]
        self.done.append(
            {
                "outcome": outcome,
                "statements": record["statements"],
                "txn_ms": round((now - record["began"]) * 1000, 2),
                "lock_wait_ms": record.get("lock_wait_ms"),
                "lock_held_ms": (
                    None if lock_at is None else round((now - lock_at) * 1000, 2)
                ),
            }
        )

    def take(self) -> list[dict[str, Any]]:
        """Every record closed since the last take, oldest first."""
        done, self.done = self.done, []
        return done


def _locked(transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The committed transactions that took the run-list lock."""
    return [
        record
        for record in transactions
        if record["outcome"] == "commit" and record["lock_held_ms"] is not None
    ]


def _one_lock(transactions: list[dict[str, Any]], what: str) -> dict[str, Any]:
    """The one committed transaction that took the run-list lock, else stop."""
    locked = _locked(transactions)
    if len(locked) != 1:
        raise AssertionError(f"{what}: {len(locked)} locked commits, expected 1")
    return locked[0]


def _side() -> str:
    """Which source is checked out: the series' pass imports `store_viewer_keys`."""
    from ge_api.services import run_list_rows

    return "series" if hasattr(run_list_rows, "store_viewer_keys") else "branch"


async def _snapshot(factory: Any, target: Any) -> dict[str, Any]:
    """Capture the fixture, database activity and host load before one pass."""
    import sqlalchemy as sa

    from ge_api.db.tables import (
        JobSubmission,
        RunListAsk,
        RunListHold,
        RunListKey,
        RunListRow,
        User,
        ViewerKey,
    )

    async with factory() as session:
        counts = await session.execute(
            sa.select(
                sa.select(sa.func.count()).select_from(User).scalar_subquery(),
                sa.select(sa.func.count()).select_from(RunListRow).scalar_subquery(),
                sa.select(sa.func.count()).select_from(RunListKey).scalar_subquery(),
                sa.select(sa.func.count()).select_from(ViewerKey).scalar_subquery(),
                sa.select(sa.func.count(sa.distinct(ViewerKey.viewer)))
                .select_from(ViewerKey)
                .scalar_subquery(),
                sa.select(sa.func.count()).select_from(RunListAsk).scalar_subquery(),
                sa.select(sa.func.count()).select_from(RunListHold).scalar_subquery(),
                sa.select(sa.func.count())
                .select_from(RunListRow)
                .where(RunListRow.live_check.is_(True))
                .scalar_subquery(),
                sa.select(sa.func.count())
                .select_from(ViewerKey)
                .where(ViewerKey.key == f"live:{target}")
                .scalar_subquery(),
                sa.select(JobSubmission.retry_of_job_id)
                .where(JobSubmission.job_id == target)
                .scalar_subquery(),
            )
        )
        (
            users,
            rows,
            run_keys,
            viewer_key_rows,
            viewers,
            asks,
            holds,
            candidates,
            target_live_key_viewers,
            target_parent,
        ) = counts.one()
        activity = await session.execute(
            sa.text(
                "SELECT count(*) FILTER (WHERE state = 'active'), "
                "count(*) FILTER (WHERE wait_event_type IS NOT NULL) "
                "FROM pg_stat_activity WHERE datname = current_database()"
            )
        )
        active_sessions, waiting_sessions = activity.one()
    return {
        "users": users,
        "run_rows": rows,
        "run_keys": run_keys,
        "viewer_key_rows": viewer_key_rows,
        "viewers_with_keys": viewers,
        "asks": asks,
        "holds": holds,
        "live_candidates": candidates,
        "target_live_key_viewers": target_live_key_viewers,
        "target_retry_parent": target_parent,
        "postgres_active_sessions": active_sessions,
        "postgres_waiting_sessions": waiting_sessions,
        "machine": platform.platform(),
        "cpu_count": os.cpu_count(),
        "load_average_1_5_15m": os.getloadavg(),
    }


async def _drained(factory: Any) -> None:
    """Run the pass until no ask is left, then require no ask and no hold."""
    import sqlalchemy as sa

    from ge_api.db.tables import RunListAsk, RunListHold
    from ge_api.services.run_list_rows import drain_run_asks

    while (await drain_run_asks(factory))[0]:
        pass
    async with factory() as session:
        for table in (RunListAsk, RunListHold):
            left = await session.scalar(sa.select(sa.func.count()).select_from(table))
            if left:
                raise AssertionError(f"{left} {table.__tablename__} left after a pass")


async def _add_viewers(factory: Any, target: int) -> None:
    """Fill the M4 fixture to *target* active contributor accounts with their keys."""
    import sqlalchemy as sa

    from ge_api.db.tables import User
    from ge_api.services.run_visibility import store_viewer_keys
    from ge_core.ports.identity import Role

    async with factory() as session, session.begin():
        current = int(
            await session.scalar(sa.select(sa.func.count()).select_from(User))
        )
        if current > target:
            raise AssertionError(f"M4 seed has {current} users, above target {target}")
        additions = [
            f"eq15-viewer-{index:04d}" for index in range(current + 1, target + 1)
        ]
        session.add_all(
            User(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in additions
        )
        await session.flush()
        await store_viewer_keys(session, additions)
        await session.execute(sa.text("ANALYZE users"))
        await session.execute(sa.text("ANALYZE viewer_keys"))


async def _target(factory: Any) -> tuple[Any, Any]:
    """Choose two M4 runs on different tasks, with no existing lineage."""
    import sqlalchemy as sa

    from ge_api.db.tables import JobSubmission, RunListRow

    async with factory() as session:
        target = (
            await session.execute(
                sa.select(JobSubmission.job_id, JobSubmission.task_id)
                .join(RunListRow, RunListRow.job_id == JobSubmission.job_id)
                .where(
                    JobSubmission.task_id.is_not(None),
                    JobSubmission.retry_of_job_id.is_(None),
                    JobSubmission.source_agent_job_id.is_(None),
                    JobSubmission.retry_of_trial_id.is_(None),
                    RunListRow.live_check.is_(False),
                )
                .order_by(JobSubmission.job_id)
                .limit(1)
            )
        ).one()
        target_id, target_task = target
        parent = (
            await session.execute(
                sa.select(JobSubmission.job_id)
                .where(
                    JobSubmission.task_id.is_not(None),
                    JobSubmission.task_id != target_task,
                    JobSubmission.retry_of_job_id.is_(None),
                    JobSubmission.source_agent_job_id.is_(None),
                    JobSubmission.retry_of_trial_id.is_(None),
                )
                .order_by(JobSubmission.job_id)
                .limit(1)
            )
        ).scalar_one()
    if target_id == parent:
        raise AssertionError("target and retry parent must differ")
    return target_id, parent


async def _set_parent(factory: Any, target: Any, parent: Any | None) -> None:
    """Change the fixture-only lineage edge that adds or removes one live candidate."""
    import sqlalchemy as sa

    from ge_api.db.tables import JobSubmission

    async with factory() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == target)
            .values(retry_of_job_id=parent)
        )
        await session.commit()


async def _pass(factory: Any, target: Any, transactions: _Transactions) -> dict:
    """Run one store pass under the production run-list advisory lock."""
    import sqlalchemy as sa

    from ge_api.db.tables import RunListAsk, RunListHold
    from ge_api.services import run_list_rows as stored

    transactions.take()
    async with factory() as session, session.begin():
        await session.execute(
            sa.select(sa.func.pg_advisory_xact_lock(stored._LOCK_CLASS, 0))
        )
        written = await stored.store_runs(session, {target})
        await session.execute(
            sa.delete(RunListHold).where(RunListHold.job_id == target)
        )
        await session.execute(sa.delete(RunListAsk).where(RunListAsk.job_id == target))
    held = _one_lock(transactions.take(), "pass")
    return {
        "lock_wait_ms": held["lock_wait_ms"],
        "lock_held_ms": held["lock_held_ms"],
        "statements": held["statements"],
        "rows_written": written,
    }


async def _key_rows(factory: Any, viewer: str) -> tuple[str, frozenset[str]]:
    """A digest of every other account's viewer-key rows, and *viewer*'s own keys."""
    import sqlalchemy as sa

    from ge_api.db.tables import ViewerKey

    async with factory() as session:
        others = await session.scalar(
            sa.text(
                "SELECT md5(coalesce(string_agg(viewer || chr(31) || key, chr(30)"
                " ORDER BY viewer, key), '')) FROM viewer_keys WHERE viewer <> :viewer"
            ).bindparams(viewer=viewer)
        )
        own = await session.scalars(
            sa.select(ViewerKey.key).where(ViewerKey.viewer == viewer)
        )
        return str(others), frozenset(own)


async def _one_account(
    factory: Any, transactions: _Transactions, viewer: str
) -> list[dict[str, Any]]:
    """Flip *viewer*'s role and time its key write, which must change *viewer*'s rows
    and no other account's, per sample; restore the role after."""
    from ge_api.db.tables import User
    from ge_api.services.run_visibility import store_viewer_keys
    from ge_core.ports.identity import Role

    async def flip(role: Role | None) -> Role:
        """Set *viewer*'s role, or swap contributor and admin when *role* is None."""
        async with factory() as session:
            user = await session.get(User, viewer)
            if user is None:
                raise AssertionError(f"no account {viewer}")
            swapped = Role.ADMIN if user.role == Role.CONTRIBUTOR else Role.CONTRIBUTOR
            user.role = role or swapped
            await session.commit()
            return user.role

    samples = []
    for sample in range(1, SAMPLES + 1):
        role = await flip(None)
        others, own = await _key_rows(factory, viewer)
        load = os.getloadavg()
        transactions.take()
        async with factory() as session:
            await store_viewer_keys(session, [viewer])
            await session.commit()
        held = _one_lock(transactions.take(), "one-account write")
        others_after, own_after = await _key_rows(factory, viewer)
        if others_after != others or own_after == own:
            raise AssertionError(
                f"one-account write: others changed {others_after != others}, "
                f"own unchanged {own_after == own}"
            )
        delta = {"added": len(own_after - own), "removed": len(own - own_after)}
        samples.append({"sample": sample, "role": role, "load": load} | held | delta)
    await flip(Role.CONTRIBUTOR)
    async with factory() as session:
        await store_viewer_keys(session, [viewer])
        await session.commit()
    transactions.take()
    return samples


async def _publication(
    factory: Any, transactions: _Transactions, benchmark_id: Any
) -> list[dict[str, Any]]:
    """Publish then unpublish the M4 benchmark as the admin, timing each request."""
    from test_custom_benchmark_rounds_api import ADMIN

    from ge_api.services.benchmark_publishing import set_published
    from ge_core.ports.identity import Principal, Role

    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    samples = []
    for sample in range(1, SAMPLES + 1):
        for published in (True, False):
            load = os.getloadavg()
            transactions.take()
            async with factory() as session:
                await set_published(session, admin, benchmark_id, published=published)
                await session.commit()
            held = _one_lock(transactions.take(), "publication")
            samples.append(
                {"sample": sample, "published": published, "load": load} | held
            )
    return samples


def _open(url: str) -> tuple[Any, Any, _Transactions]:
    """An engine on *url*, its session factory and its transaction recorder."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.services import run_list_rows as stored

    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    return engine, factory, _Transactions(engine, stored._LOCK_CLASS)


def _load(state: str) -> dict[str, Any]:
    """The ids the seed step wrote, as UUIDs where they are ids."""
    from uuid import UUID

    saved = json.loads(Path(state).read_text())
    return {
        key: UUID(value) if key != "viewer" else value for key, value in saved.items()
    }


async def _seed_step(url: str, state: str, accounts: int) -> None:
    """Seed M4, fill it to *accounts* and save the ids the later steps measure."""
    import sqlalchemy as sa

    from ge_api.db.tables import CustomBenchmarkTask

    engine, factory, transactions = _open(url)
    try:
        seeded = await _seed(factory)
        target, parent = await _target(factory)
        held = next(
            seeded["cases"][name]
            for name in HELD_CASES
            if seeded["cases"][name]["job"].job_id not in (target, parent)
        )
        async with factory() as session:
            benchmark_id = await session.scalar(
                sa.select(CustomBenchmarkTask.benchmark_id)
                .group_by(CustomBenchmarkTask.benchmark_id)
                .order_by(sa.func.count().desc())
                .limit(1)
            )
        await _add_viewers(factory, accounts)
        await _drained(factory)
        ids = {
            "target": str(target),
            "parent": str(parent),
            "held_job": str(held["job"].job_id),
            "held_task": str(held["task"].task_id),
            "benchmark": str(benchmark_id),
            "viewer": f"eq15-viewer-{accounts:04d}",
        }
        Path(state).write_text(json.dumps(ids))
        transactions.take()
        say(seeded=ids | await _snapshot(factory, target))
    finally:
        await engine.dispose()


async def _grow_step(url: str, state: str, accounts: int) -> None:
    """Fill the seeded fixture to *accounts*, then answer what that asked."""
    ids = _load(state)
    engine, factory, transactions = _open(url)
    try:
        await _add_viewers(factory, accounts)
        await _drained(factory)
        transactions.take()
        say(grown=await _snapshot(factory, ids["target"]))
    finally:
        await engine.dispose()


async def _pairs_step(url: str, state: str) -> None:
    """Five changed and unchanged pass pairs, then the one-account and publication
    writes, each timed from the run-list lock to its commit."""
    ids = _load(state)
    target, parent = ids["target"], ids["parent"]
    engine, factory, transactions = _open(url)
    try:
        await _set_parent(factory, target, None)
        setup = await _snapshot(factory, target)
        say(setup=setup | await _pass(factory, target, transactions))
        users = setup["users"]
        changed: list[float] = []
        unchanged: list[float] = []
        confounded = []
        current = None
        for pair in range(1, SAMPLES + 1):
            current = parent if current is None else None
            await _set_parent(factory, target, current)
            before = await _snapshot(factory, target)
            moved = await _pass(factory, target, transactions)
            after = await _snapshot(factory, target)
            same = await _pass(factory, target, transactions)
            say(run=before | moved | {"pair": pair, "candidate_changed": True})
            say(run=after | same | {"pair": pair, "candidate_changed": False})
            changed.append(moved["lock_held_ms"])
            unchanged.append(same["lock_held_ms"])
            loads = before["load_average_1_5_15m"][0], after["load_average_1_5_15m"][0]
            if max(loads) > CONFOUNDED_LOAD * min(loads):
                confounded.append(pair)
        if current is not None:
            await _set_parent(factory, target, None)
            await _pass(factory, target, transactions)
        ratio = statistics.median(changed) / statistics.median(unchanged)
        say(
            m4_summary={
                "users": users,
                "changed_lock_held_ms": _spread(changed),
                "unchanged_lock_held_ms": _spread(unchanged),
                "ratio_of_medians": round(ratio, 3),
                "within_1_25x": ratio <= ACCEPT_RATIO,
                "confounded_pairs": confounded,
            }
        )
        accounts = await _one_account(factory, transactions, ids["viewer"])
        published = await _publication(factory, transactions, ids["benchmark"])
        await _drained(factory)
        for row in accounts:
            say(one_account=row | {"users": users})
        for row in published:
            say(publication=row | {"users": users})
        say(
            hold_summary={
                "users": users,
                "one_account_lock_held_ms": _spread(
                    [row["lock_held_ms"] for row in accounts]
                ),
                "one_account_statements": _spread(
                    [row["statements"] for row in accounts]
                ),
                **{
                    f"{kind}_{measure}": _spread(
                        [row[measure] for row in published if row["published"] == up]
                    )
                    for kind, up in (("publish", True), ("unpublish", False))
                    for measure in ("lock_held_ms", "statements")
                },
            }
        )
    finally:
        await engine.dispose()


async def _held_step(url: str, state: str, side: str, pair: int) -> None:
    """One pass answering the held public run once its task goes private, timed from
    the run-list lock to its commit; the task is public again after."""
    import sqlalchemy as sa

    from ge_api.db.tables import RunListAsk, RunListHold, Task
    from ge_core.models.task import TaskVisibility

    if _side() != side:
        raise SystemExit(f"asked for the {side} side, but {_side()} is checked out")
    ids = _load(state)
    engine, factory, transactions = _open(url)

    async def visible(visibility: TaskVisibility) -> None:
        """Set the held run's task to *visibility* and commit."""
        async with factory() as session:
            task = await session.get(Task, ids["held_task"])
            if task is None:
                raise AssertionError("the held run's task is gone")
            task.visibility = visibility
            await session.commit()

    async def left(table: Any) -> int:
        """How many of *table*'s rows name the held run."""
        async with factory() as session:
            return int(
                await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(table)
                    .where(table.job_id == ids["held_job"])
                )
                or 0
            )

    try:
        await _drained(factory)
        before = await _snapshot(factory, ids["target"])
        await visible(TaskVisibility.PRIVATE)
        if not await left(RunListHold):
            raise AssertionError("the private task held no run for the pass")
        transactions.take()
        started = time.perf_counter()
        await _drained(factory)
        drain_ms = round((time.perf_counter() - started) * 1000, 2)
        locked = _locked(transactions.take())
        if await left(RunListHold) or await left(RunListAsk) or not locked:
            raise AssertionError("the pass left the held run unanswered")
        await visible(TaskVisibility.BENCHMARK)
        await _drained(factory)
        restored = _locked(transactions.take())
        after = await _snapshot(factory, ids["target"])
        say(
            held={
                "side": side,
                "pair": pair,
                "users": before["users"],
                "lock_commits": len(locked),
                "lock_held_ms": max(record["lock_held_ms"] for record in locked),
                "statements": sum(record["statements"] for record in locked),
                "drain_ms": drain_ms,
                "restore_lock_held_ms": [r["lock_held_ms"] for r in restored],
                "load": before["load_average_1_5_15m"],
                "viewer_key_rows": [
                    before["viewer_key_rows"],
                    after["viewer_key_rows"],
                ],
                "run_keys": [before["run_keys"], after["run_keys"]],
            }
        )
    finally:
        await engine.dispose()


def _summarize(log: str) -> int:
    """p50 and max of the held-run passes per side and size, each pair's confounding,
    and the M4 verdict; returns 4 when an acceptance target is missed."""
    lines = [json.loads(line) for line in Path(log).read_text().splitlines() if line]
    held = [line["held"] for line in lines if "held" in line]
    missed = 0
    for users in sorted({row["users"] for row in held}):
        rows = [row for row in held if row["users"] == users]
        loads = {(row["pair"], row["side"]): row["load"][0] for row in rows}
        say(
            held_summary={
                "users": users,
                **{
                    f"{side}_{measure}": _spread(
                        [row[measure] for row in rows if row["side"] == side]
                    )
                    for side in ("series", "branch")
                    for measure in ("lock_held_ms", "statements")
                },
                "confounded_pairs": [
                    pair
                    for pair in sorted({row["pair"] for row in rows})
                    if max(loads[pair, "series"], loads[pair, "branch"])
                    > CONFOUNDED_LOAD
                    * min(loads[pair, "series"], loads[pair, "branch"])
                ],
            }
        )
    for line in lines:
        if "m4_summary" in line and not line["m4_summary"]["within_1_25x"]:
            missed += 1
    say(verdict={"m4_sizes_missed": missed})
    return 4 if missed else 0


def main() -> None:
    """Run one step against a ge_test database the caller created and owns."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("seed", "grow", "pairs", "held", "summarize"))
    parser.add_argument("--url", default="")
    parser.add_argument("--state", default="")
    parser.add_argument("--accounts", type=int, default=207)
    parser.add_argument("--side", choices=("series", "branch"), default="branch")
    parser.add_argument("--pair", type=int, default=0)
    parser.add_argument("--log", default="")
    args = parser.parse_args()
    if args.step == "summarize":
        raise SystemExit(_summarize(args.log))
    _load_sources()
    import sqlalchemy as sa

    from ge_api import testing

    database = sa.engine.make_url(args.url).database or ""
    if not database.startswith("ge_test_"):
        raise SystemExit(f"refusing {database!r}: only a ge_test_ database")
    os.environ["GE_API_CLOUD_SQL_INSTANCE"] = ""
    testing.configure_test_database_url(args.url)
    if args.step == "seed":
        testing.migrate_test_database(sa.engine.make_url(args.url))
        asyncio.run(_seed_step(args.url, args.state, args.accounts))
    elif args.step == "grow":
        asyncio.run(_grow_step(args.url, args.state, args.accounts))
    elif args.step == "pairs":
        if _side() != "branch":
            raise SystemExit("pairs times the branch's run-list lock writes only")
        asyncio.run(_pairs_step(args.url, args.state))
    else:
        asyncio.run(_held_step(args.url, args.state, args.side, args.pair))


if __name__ == "__main__":
    main()
