"""PR 15 proof (never merged): M4 and M9 through the app's own Runs queries, its query
server and `/sync/authorize`, on a production-sized seed; raw lines go to stdout."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.time_board_rebuild import _load_sources

ROOT = Path(__file__).resolve().parents[1]
ZERO = ROOT / "services/zero"
NODE = str(Path.home() / ".local/share/mise/installs/node/24.22.1/bin/node")
OUT = Path.home() / ".cache/eq-15/m4app"
DSN = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_eq_15"
MODELS = int(os.environ.get("GE_EQ15_SEED_MODELS", "45"))
API_PORT, ZERO_PORT, QUERY_PORT = 8143, 4991, 4993
PROVIDER = "oidc:https://api.workos.com/:client_test"
#: One-shot deadline per awaited view; a case missing it fails the proof.
DEADLINE = 120.0
#: The submitter's gap after a hold: n per kind with the pass running, then stopped.
GAP_KINDS, RUNNING, STOPPED = ("private", "owner_only"), 10, 5
GAP_RUNS = [
    f"{when}_{kind}_{i}"
    for when, n in (("running", RUNNING), ("stopped", STOPPED))
    for kind in GAP_KINDS
    for i in range(n)
]
#: The shared seed builds one 330-task model batch at a time.
SEED_BATCH_RUNS = 330
SEED_ANALYZE_TABLES = ("job_submissions", "run_group_attempt_executions", "trials")


def now_ms() -> float:
    """Wall clock in epoch ms, the clock the reader stamps its views with."""
    return time.time() * 1000


def say(**fields: Any) -> None:
    """One raw JSON line of evidence."""
    print(json.dumps(fields, default=str), flush=True)


async def _serve_pass(url: str) -> None:
    """The control worker's `run_list_rows` loop alone, woken by the worker's listener;
    `GE_EQ15_FAIL_CALLS` makes that many `calculate_runs` calls raise first."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.services import run_list_rows as stored
    from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
    from ge_api.services.worker_wakes import LIVE_CHANNEL, QUEUE_CHANNEL, worker_wakes

    failing = int(os.environ.get("GE_EQ15_FAIL_CALLS", "0"))
    calculate = stored.calculate_runs

    async def calls(session: Any, job_ids: Any) -> Any:
        """The real calculation, after the injected failures."""
        nonlocal failing
        if failing > 0:
            failing -= 1
            say(pass_="fail", at=now_ms(), runs=len(job_ids))
            raise RuntimeError("eq15 injected pass failure")
        rows = await calculate(session, job_ids)
        say(pass_="ok", at=now_ms(), runs=len(job_ids))
        return rows

    stored.calculate_runs = calls  # type: ignore[assignment]
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    listener = TaskShareAuthorizationListener(
        url,
        cloud_sql_instance=None,
        cloud_sql_impersonate=None,
        channels={
            LIVE_CHANNEL: worker_wakes.receive,
            QUEUE_CHANNEL: worker_wakes.receive,
        },
        on_reconnect=(worker_wakes.resync,),
        on_disconnect=(worker_wakes.disconnect,),
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await listener.start()
    if listener.connected:
        worker_wakes.resync()
    say(pass_="ready", at=now_ms())
    try:
        await stored.run_list_rows(factory, stop)
    finally:
        await listener.close()
        await engine.dispose()


async def _seed_with_batch_analyze(session: Any, models: int) -> None:
    """Seed the usual fixture, analyzing the recursive CTE tables after each model."""
    import leaderboard_groups_support
    import sqlalchemy as sa

    from scripts.time_score_write import seed_unprojected

    original = leaderboard_groups_support._trial
    inserted = 0

    async def trial(*args: Any, **kwargs: Any) -> Any:
        """Analyze and commit after each model's 330 seeded trials."""
        nonlocal inserted
        result = await original(*args, **kwargs)
        inserted += 1
        if inserted % SEED_BATCH_RUNS == 0:
            for table in SEED_ANALYZE_TABLES:
                await session.execute(sa.text(f"ANALYZE {table}"))
            say(step="seed_batch_analyzed", runs=inserted)
        return result

    leaderboard_groups_support._trial = trial
    try:
        await seed_unprojected(session, models)
    finally:
        leaderboard_groups_support._trial = original
    assert inserted == models * SEED_BATCH_RUNS, inserted


async def _seed(factory: Any) -> dict[str, Any]:
    """The M6 seed plus one run per case; returns the case run ids and table sizes."""
    import sqlalchemy as sa
    from test_custom_benchmark_rounds_api import _benchmark, _group
    from test_custom_benchmark_rounds_api import _trial as _graded_trial

    from ge_api import testing
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.run_list_rows import drain_run_asks
    from ge_api.services.run_visibility import store_viewer_keys
    from ge_core.models.task import TaskVisibility

    async def run(session: Any, visibility: TaskVisibility) -> dict[str, Any]:
        """A graded run of a fresh benchmark's one task, by dev-contributor."""
        benchmark, tasks = await _benchmark(session, 1)
        tasks[0].visibility = visibility
        group = await _group(session, benchmark, tasks)
        job, trial = await _graded_trial(session, group, tasks[0])
        return {"job": job, "trial": trial, "task": tasks[0], "benchmark": benchmark}

    started = time.monotonic()
    async with factory() as session:
        await cast(Any, testing.users).__wrapped__(session)
        await _seed_with_batch_analyze(session, MODELS)
        await session.commit()
        cases = {
            "unshare": await run(session, TaskVisibility.PRIVATE),
            "operator": await run(session, TaskVisibility.PRIVATE),
            **{
                name: await run(session, TaskVisibility.BENCHMARK)
                for name in ("private", "owner_only", "purge", "m9", *GAP_RUNS)
            },
        }
        session.add(
            CustomBenchmarkShare(
                benchmark_id=cases["unshare"]["benchmark"].benchmark_id,
                user_id="dev-reviewer",
                granted_by="dev-contributor",
            )
        )
        await session.commit()
    async with factory() as session:
        await session.execute(sa.text("ANALYZE"))
        await session.commit()
    disabled = await DatabasePrincipalRepository(factory).resolve(PROVIDER, "user_eq15")
    assert disabled is not None
    seeded = time.monotonic()
    while (await drain_run_asks(factory))[0]:
        pass
    async with factory() as session:
        await store_viewer_keys(session)
        await session.commit()
        sizes = {
            table: int(
                await session.scalar(sa.text(f"SELECT count(*) FROM {table}")) or 0
            )
            for table in (
                "run_list_rows",
                "run_list_keys",
                "viewer_keys",
                "run_list_asks",
            )
        }
    say(
        step="seeded",
        sizes=sizes,
        seed_s=round(seeded - started, 1),
        pass_s=round(time.monotonic() - seeded, 1),
    )
    return {"cases": cases, "disabled": disabled.user_id}


class Reader:
    """The Node reader's views, in arrival order, so a wait finds the first match."""

    def __init__(self, process: asyncio.subprocess.Process):
        """Hold the process and start reading its lines."""
        self.process = process
        self.views: list[dict[str, Any]] = []
        self.changed = asyncio.Condition()
        self.task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        """Append each JSON view line and wake every waiter."""
        assert self.process.stdout is not None
        async for line in self.process.stdout:
            text = line.decode().strip()
            if not text.startswith("{"):
                say(reader_said=text)
                continue
            async with self.changed:
                self.views.append(json.loads(text))
                self.changed.notify_all()

    def latest(self, user: str) -> list[str]:
        """The ids of *user*'s newest view."""
        return next(v["ids"] for v in reversed(self.views) if v["user"] == user)

    async def first(
        self, user: str, test: Any, since: int, what: str
    ) -> dict[str, Any]:
        """The first view of *user* at or after index *since* that passes *test*, with
        its index under `n`."""

        def found() -> dict[str, Any] | None:
            """The first matching view with its index, or None while none has come."""
            return next(
                (
                    {**v, "n": n}
                    for n, v in enumerate(self.views[since:], since)
                    if v["user"] == user and test(v["ids"])
                ),
                None,
            )

        async with self.changed:
            try:
                await asyncio.wait_for(self.changed.wait_for(found), DEADLINE)
            except TimeoutError:
                raise AssertionError(f"{what}: no view within {DEADLINE} s") from None
            return cast(dict[str, Any], found())

    async def attach(self, user: str, token: str) -> None:
        """Open *user*'s client with its sync token."""
        assert self.process.stdin is not None
        self.process.stdin.write(f"attach {user} {token}\n".encode())
        await self.process.stdin.drain()


TEES: list[asyncio.Task[None]] = []


async def _spawn(
    name: str, *argv: str, cwd: Path, env: dict[str, str], marker: str = ""
) -> tuple[Any, asyncio.Event]:
    """Start a child in its own process group, teeing its output to `OUT/<name>.log`;
    the event is set by the first line holding *marker*."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    ready = asyncio.Event()

    async def tee() -> None:
        """Copy each line to the log as it arrives."""
        assert process.stdout is not None
        with (OUT / f"{name}.log").open("w") as log:
            async for line in process.stdout:
                text = line.decode(errors="replace")
                log.write(text)
                log.flush()
                if marker and marker in text:
                    ready.set()

    TEES.append(asyncio.create_task(tee()))
    return process, ready


async def _stop(process: Any) -> None:
    """Terminate a child's whole group and wait for it."""
    if process.returncode is None:
        os.killpg(process.pid, signal.SIGTERM)
        await process.wait()


async def _ready(name: str, ready: asyncio.Event) -> None:
    """Wait for a child's marker line under the deadline."""
    try:
        await asyncio.wait_for(ready.wait(), DEADLINE)
    except TimeoutError:
        raise AssertionError(f"{name} never logged its ready line") from None


async def _prove(url: str) -> None:
    """Seed, start the stack, time the six M4 revokes and the M9 failed pass."""
    import asyncpg
    import httpx
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.db.tables import JobSubmission, Task, Trial
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
    from ge_api.services.sync_reads import issue_token
    from ge_api.services.user_roles import set_role
    from ge_api.settings import get_api_settings
    from ge_core.models.task import TaskVisibility
    from ge_core.ports.identity import Role
    from scripts.dev_zero import _bootstrap, upstream_url

    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    seeded = await _seed(factory)
    cases, disabled = seeded["cases"], seeded["disabled"]
    ids = {name: str(case["job"].job_id) for name, case in cases.items()}
    say(step="cases", runs=ids, disabled_user=disabled)
    upstream = upstream_url(url)
    await _bootstrap(upstream)
    database = upstream.rsplit("/", 1)[1]

    secret = secrets.token_urlsafe(32)
    os.environ.update(GE_API_ZERO_ENABLED="true", GE_API_ZERO_SIGNING_SECRET=secret)
    get_api_settings.cache_clear()
    base = {k: v for k, v in os.environ.items() if not k.startswith("ZERO_")}
    api_env = {**base, "GE_API_DATABASE_URL": url, "GE_DATA_DIR": str(OUT / "api-data")}
    replica = OUT / "zero-replica"
    replica.mkdir(parents=True, exist_ok=True)
    for stale in replica.iterdir():
        stale.unlink()
    zero_db = f"postgresql:///{database}"
    zero_env = {
        **base,
        "PGHOST": "127.0.0.1",
        "PGUSER": "ge",
        "PGPASSWORD": "ge",
        "ZERO_APP_ID": "ge_display",
        "ZERO_APP_PUBLICATIONS": "ge_zero_display",
        "ZERO_UPSTREAM_DB": zero_db,
        "ZERO_CVR_DB": zero_db,
        "ZERO_CHANGE_DB": zero_db,
        "ZERO_REPLICA_FILE": str(replica / "replica.db"),
        "ZERO_STORAGE_DB_TMP_DIR": str(replica),
        "SQLITE_TMPDIR": str(replica),
        "TMPDIR": str(replica),
        "ZERO_PORT": str(ZERO_PORT),
        "ZERO_CHANGE_STREAMER_PORT": str(ZERO_PORT + 1),
        "ZERO_NUM_SYNC_WORKERS": "1",
        "ZERO_ENABLE_TELEMETRY": "false",
        "ZERO_ENABLE_CRUD_MUTATIONS": "false",
        # polling-allowed: security ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS M4 revoke
        "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS": "3600",
        # polling-allowed: security ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS M4 revoke
        "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS": "3600",
        "ZERO_QUERY_URL": f"http://127.0.0.1:{QUERY_PORT}/query",
        "ZERO_MUTATE_URL": f"http://127.0.0.1:{QUERY_PORT}/disabled",
        "ZERO_ADMIN_PASSWORD": "eq15-proof-only",
        "ZERO_LOG_LEVEL": "info",
    }
    query_env = {
        **base,
        "GE_ZERO_AUTHORIZE_URL": f"http://127.0.0.1:{API_PORT}/sync/authorize",
        "GE_ZERO_QUERY_PORT": str(QUERY_PORT),
        "ZERO_PORT": str(ZERO_PORT),
    }
    uv = ["uv", "run", "--project", str(ROOT / "services/api")]
    script = str(Path(__file__).resolve())
    children: list[Any] = []
    try:
        api, api_ready = await _spawn(
            "api",
            *uv,
            "uvicorn",
            "ge_api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(API_PORT),
            cwd=OUT,
            env=api_env,
            marker="Application startup complete",
        )
        children.append(api)
        passer, pass_ready = await _spawn(
            "pass",
            *uv,
            "python",
            script,
            "pass",
            url,
            cwd=OUT,
            env=base,
            marker='"ready"',
        )
        children.append(passer)
        for name, argv, env in (
            ("query", ["--experimental-strip-types", "src/server.ts"], query_env),
            (
                "zero-cache",
                ["node_modules/@rocicorp/zero/out/zero/src/cli.js"],
                zero_env,
            ),
        ):
            children.append((await _spawn(name, NODE, *argv, cwd=ZERO, env=env))[0])
        await _ready("api", api_ready)
        await _ready("pass", pass_ready)
        reader_process = await asyncio.create_subprocess_exec(
            NODE,
            "--experimental-strip-types",
            "proof/runs-reader.ts",
            cwd=ZERO,
            env={**base, "GE_EQ15_ZERO_PORT": str(ZERO_PORT)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        children.append(reader_process)
        reader = Reader(reader_process)
        settings = get_api_settings()
        readers = {
            "dev-reviewer": "unshare",
            "dev-dev": "operator",
            "dev-lab": "private",
            disabled: "private",
            "dev-contributor": "m9",
        }
        async with factory() as session:
            for user in readers:
                principal = await DatabasePrincipalRepository.read_principal(
                    session, user
                )
                assert principal is not None
                await reader.attach(
                    user, str(issue_token(principal, settings)["token"])
                )
        for user, case in readers.items():
            view = await reader.first(
                user, lambda got, c=case: ids[c] in got, 0, f"{user} load"
            )
            say(step="loaded", user=user, at=view["at"], rows=len(view["ids"]))
        lab = reader.latest("dev-lab")
        assert all(ids[c] in lab for c in ("private", "owner_only", "purge", "m9")), lab

        async def timed(case: str, user: str, write: Any) -> None:
            """Commit *write*, then time *case*'s run leaving *user*'s open view."""
            since = len(reader.views)
            began = now_ms()
            await write()
            committed = now_ms()
            gone = await reader.first(
                user, lambda got: ids[case] not in got, since, case
            )
            result = {
                "case": case,
                "reader": user,
                "write_ms": round(committed - began, 1),
            }
            result["revoke_to_gone_ms"] = round(gone["at"] - committed, 1)
            say(m4=result)

        def hold(kind: str, name: str) -> Any:
            """The narrowing write of *kind* on run *name*: task private or trial
            owner-only, each leaving the submitter a reader once the pass runs."""
            if kind == "private":
                task = cases[name]["task"].task_id
                return column(Task, task, visibility=TaskVisibility.PRIVATE)
            return column(Trial, cases[name]["trial"].trial_id, owner_only=True)

        async def held(name: str, kind: str) -> dict[str, Any]:
            """Hold run *name*, then wait for it to leave the submitter's view."""
            since = len(reader.views)
            await hold(kind, name)()
            committed = now_ms()
            hidden = await reader.first(
                "dev-contributor", lambda got: ids[name] not in got, since, name
            )
            return {"committed": committed, "hidden": hidden}

        async def back(name: str, hidden: dict[str, Any]) -> dict[str, Any]:
            """The submitter's first view holding run *name* again, after it left."""
            return await reader.first(
                "dev-contributor", lambda got: ids[name] in got, hidden["n"], name
            )

        def spread(values: list[float]) -> dict[str, float]:
            """Median and max in ms."""
            return {
                "n": len(values),
                "median_ms": round(statistics.median(values), 1),
                "max_ms": round(max(values), 1),
            }

        async def commit(change: Any) -> None:
            """Apply *change* to a fresh session and commit it."""
            async with factory() as session:
                await change(session)
                await session.commit()

        def column(table: Any, key: Any, **values: Any) -> Any:
            """A writer setting *values* on one row, as the app's ORM writes do."""

            async def change(session: Any) -> None:
                """Set *values* on the row *key* names in *session*."""
                row = await session.get(table, key)
                for name, value in values.items():
                    setattr(row, name, value)

            return lambda: commit(change)

        async def unshare() -> None:
            """The app's own route, as the benchmark's owner."""
            benchmark = cases["unshare"]["benchmark"].benchmark_id
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{API_PORT}"
            ) as client:
                response = await client.delete(
                    f"/custom-benchmarks/{benchmark}/shares/dev-reviewer",
                    headers={"X-Dev-User": "dev-contributor"},
                )
            assert response.status_code == 204, response.text

        async def demote(session: Any) -> None:
            """Remove dev-dev's operator role."""
            await set_role(session, "dev-dev", Role.CONTRIBUTOR)

        async def delete_identity() -> None:
            """The WorkOS deletion feed's reconcile, with one event for the account."""
            event = DeletionEvent.model_validate(
                {
                    "id": "event_eq15",
                    "event": "user.deleted",
                    "created_at": datetime.now(UTC).isoformat(),
                    "data": {"id": "user_eq15"},
                }
            )

            async def fetch(_cursor: str | None) -> list[DeletionEvent]:
                """The provider's one page of events: the deletion above."""
                return [event]

            assert await IdentityLifecycle(factory, PROVIDER).reconcile(fetch) == 1

        job = {name: case["job"].job_id for name, case in cases.items()}
        await timed("unshare", "dev-reviewer", unshare)
        await timed("private", "dev-lab", hold("private", "private"))
        await timed("operator", "dev-dev", lambda: commit(demote))
        await timed("owner_only", "dev-lab", hold("owner_only", "owner_only"))
        await timed(
            "purge",
            "dev-lab",
            column(JobSubmission, job["purge"], purged_at=datetime.now(UTC)),
        )
        since = len(reader.views)
        began = now_ms()
        await delete_identity()
        committed = now_ms()
        empty = await reader.first(disabled, lambda got: not got, since, "disabled")
        say(
            m4={
                "case": "disabled",
                "reader": disabled,
                "write_ms": round(committed - began, 1),
                "revoke_to_gone_ms": round(empty["at"] - committed, 1),
            }
        )

        # The submitter's gap after a hold, with the pass running.
        for kind in GAP_KINDS:
            gaps = []
            for i in range(RUNNING):
                name = f"running_{kind}_{i}"
                start = await held(name, kind)
                returned = await back(name, start["hidden"])
                gaps.append(returned["at"] - start["hidden"]["at"])
            say(gap={"pass": "running", "kind": kind, **spread(gaps)})
        # The same gap with the pass stopped for 10 s, then restarted.
        await _stop(children[1])
        stopped = {
            f"stopped_{kind}_{i}": kind for kind in GAP_KINDS for i in range(STOPPED)
        }
        starts = {name: await held(name, kind) for name, kind in stopped.items()}
        await asyncio.sleep(10)
        restarted = now_ms()
        children[1], _ = await _spawn(
            "pass-restarted", *uv, "python", script, "pass", url, cwd=OUT, env=base
        )
        returns = {
            name: await back(name, start["hidden"]) for name, start in starts.items()
        }
        for kind in GAP_KINDS:
            mine = [name for name, k in stopped.items() if k == kind]
            say(
                gap={
                    "pass": "stopped 10 s",
                    "kind": kind,
                    "hidden": spread(
                        [returns[n]["at"] - starts[n]["hidden"]["at"] for n in mine]
                    ),
                    "restart_to_back": spread(
                        [returns[n]["at"] - restarted for n in mine]
                    ),
                }
            )

        # M9: the pass is down, then fails, after a hold on a run its submitter reads.
        await _stop(children[1])
        since = len(reader.views)
        await hold("owner_only", "m9")()
        committed = now_ms()
        gone_views = {}
        for user in ("dev-lab", "dev-contributor"):
            gone_views[user] = await reader.first(
                user, lambda got: ids["m9"] not in got, since, f"m9 {user}"
            )
            say(
                m9="hidden",
                user=user,
                after_hold_ms=round(gone_views[user]["at"] - committed, 1),
            )
        await asyncio.sleep(10)
        async with factory() as session:
            asks = await session.scalar(
                sa.text("SELECT count(*) FROM run_list_asks WHERE job_id = :j"),
                {"j": job["m9"]},
            )
        say(
            m9="pass down 10 s",
            lab_has=ids["m9"] in reader.latest("dev-lab"),
            submitter_has=ids["m9"] in reader.latest("dev-contributor"),
            asks_waiting=asks,
        )
        restarted = now_ms()
        children[1], _ = await _spawn(
            "pass-failing",
            *uv,
            "python",
            script,
            "pass",
            url,
            cwd=OUT,
            env={**base, "GE_EQ15_FAIL_CALLS": "3"},
        )
        returned = await back("m9", gone_views["dev-contributor"])
        say(
            m9="back to submitter",
            after_restart_ms=round(returned["at"] - restarted, 1),
            lab_has=ids["m9"] in reader.latest("dev-lab"),
        )
        say(pass_log=(OUT / "pass-failing.log").read_text().splitlines())
    finally:
        for child in reversed(children):
            await _stop(child)
        await engine.dispose()
        connection = await asyncpg.connect(upstream_url(url))
        try:
            await connection.execute(
                "SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots"
                " WHERE database = current_database() AND NOT active"
            )
        finally:
            await connection.close()


def main() -> None:
    """`pass <url>` runs the pass alone; else the proof on a temporary db."""
    _load_sources()
    OUT.mkdir(parents=True, exist_ok=True)
    os.chdir(OUT)
    os.environ["GE_API_CLOUD_SQL_INSTANCE"] = ""
    if sys.argv[1:2] == ["pass"]:
        asyncio.run(_serve_pass(sys.argv[2]))
        return
    from ge_api import testing

    dsn = os.environ.get("GE_API_TEST_DATABASE_URL", DSN)
    with testing.temporary_migrated_database(dsn, purpose="m4app") as url:
        testing.configure_test_database_url(url)
        asyncio.run(_prove(url))


if __name__ == "__main__":
    main()
