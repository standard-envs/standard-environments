"""Follow-origin storage, single-chain SQL resolution, and single-UPDATE PUT routes."""

# Review finding shown invalid: this repository has no module-length rule, and API
# feature suites live in one module per feature (for example test_jobs_api.py and
# test_credentials.py).

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from fork_origin_support import (
    ADMIN,
    FORKER,
    NEW_BENCHMARK,
    OWNER,
    _fork_into_benchmark,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_fork_update import _behind, _edit, _save, _update
from test_migrations import _alembic_config
from test_run_groups_api_regrade import _fail, _keep_trial

from ge_api.db.schema_revision import alembic_head
from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroupAttemptSlot,
    RunGroupTask,
    Task,
    Trial,
    User,
)
from ge_api.services.bundles import (
    index_prepared_bundle,
    ingest_bundle,
    prepare_bundle,
)
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

STRANGER = "dev-lab"


async def _ensure_stranger(session) -> None:
    """Create a signed-in non-owner account with no grants."""
    existing = await session.get(User, STRANGER)
    if existing is None:
        session.add(User(user_id=STRANGER, role=Role.LAB, email="stranger@example.com"))
        await session.flush()


async def _run_counts(session, task_id: UUID) -> list[int]:
    """Run rows on *task_id*: group tasks, attempt slots, and trials."""
    return [
        await session.scalar(
            sa.select(sa.func.count()).select_from(table).where(column == task_id)
        )
        for table, column in (
            (RunGroupTask, RunGroupTask.task_id),
            (RunGroupAttemptSlot, RunGroupAttemptSlot.task_id),
            (Trial, Trial.task_id),
        )
    ]


async def test_settings_follow_origin_round_trip_and_validation(
    session, client, users
) -> None:
    """Account GET/PUT accepts manual, auto, and null, and refuses invalid values."""
    initial = await client.get("/settings/follow-origin", headers=as_user(FORKER))
    assert initial.status_code == 200, initial.text
    assert initial.json() == {
        "follow_origin": None,
        "effective_follow_origin": "manual",
    }

    saved_auto = await client.put(
        "/settings/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "auto"},
    )
    assert saved_auto.status_code == 200, saved_auto.text
    assert saved_auto.json() == {
        "follow_origin": "auto",
        "effective_follow_origin": "auto",
    }

    read_auto = await client.get("/settings/follow-origin", headers=as_user(FORKER))
    assert read_auto.status_code == 200, read_auto.text
    assert read_auto.json() == {
        "follow_origin": "auto",
        "effective_follow_origin": "auto",
    }

    saved_manual = await client.put(
        "/settings/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert saved_manual.status_code == 200, saved_manual.text
    assert saved_manual.json() == {
        "follow_origin": "manual",
        "effective_follow_origin": "manual",
    }

    cleared = await client.put(
        "/settings/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {
        "follow_origin": None,
        "effective_follow_origin": "manual",
    }

    for invalid in ({"follow_origin": "off"}, {}, {"follow_origin": "auto", "x": 1}):
        bad = await client.put(
            "/settings/follow-origin", headers=as_user(FORKER), json=invalid
        )
        assert bad.status_code == 422, bad.text

    from fastapi import HTTPException

    from ge_api.routers.settings import get_own_follow_origin, put_own_follow_origin
    from ge_api.schemas import FollowOriginWrite

    ghost = Principal(user_id=f"missing-profile-{uuid4()}", role=Role.CONTRIBUTOR)
    with pytest.raises(HTTPException) as get_exc:
        await get_own_follow_origin(ghost, session)
    assert get_exc.value.status_code == 404
    with pytest.raises(HTTPException) as put_exc:
        await put_own_follow_origin(
            ghost, session, FollowOriginWrite(follow_origin="auto")
        )
    assert put_exc.value.status_code == 404


async def test_follow_origin_routes_require_authentication(
    api_app, session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Unauthenticated callers get 401 across settings, benchmark, and fork routes."""
    from dataclasses import replace

    from ge_core.adapters.dev_identity import DevHeaderIdentity
    from ge_core.config import IdentitySettings

    fork_id, bench_id, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    api_app.state.services = replace(
        api_app.state.services,
        identity=DevHeaderIdentity(IdentitySettings(dev_default_user_id=None)),
    )
    for headers in (None, {"Authorization": "Bearer invalid"}):
        get_resp = await client.get("/settings/follow-origin", headers=headers)
        assert get_resp.status_code == 401, get_resp.text
        for path in (
            "/settings/follow-origin",
            f"/custom-benchmarks/{bench_id}/follow-origin",
            f"/forks/{fork_id}/follow-origin",
        ):
            resp = await client.put(
                path, headers=headers, json={"follow_origin": "auto"}
            )
            assert resp.status_code == 401, f"{path}: {resp.status_code} {resp.text}"


async def test_single_chain_sql_resolution_precedence(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """SQL resolution walks task, supplied live member benchmark, owner, then manual."""
    from ge_api.services.follow_origin import (
        resolved_benchmark_follow_origin,
        resolved_follow_origin,
    )

    fork_id, bench_a_id, origin, _ = await _behind(
        session, client, bundle_storage, tmp_path
    )
    fork_uuid = UUID(fork_id)
    bench_a_uuid = UUID(bench_a_id)
    fork_row = await session.get(Task, fork_uuid)
    assert fork_row is not None

    created_b = await client.post(
        "/custom-benchmarks",
        headers=as_user(FORKER),
        json={
            **NEW_BENCHMARK,
            "name": "Second set",
            "tasks": [{"task_id": fork_id, "digest": fork_row.digest}],
        },
    )
    assert created_b.status_code == 201, created_b.text
    bench_b_id = created_b.json()["benchmark_id"]
    bench_b_uuid = UUID(bench_b_id)

    created_c = await client.post(
        "/custom-benchmarks",
        headers=as_user(FORKER),
        json={**NEW_BENCHMARK, "name": "Unrelated set"},
    )
    assert created_c.status_code == 201, created_c.text
    bench_c_id = created_c.json()["benchmark_id"]
    bench_c_uuid = UUID(bench_c_id)

    async def fork_mode(benchmark_uuid: UUID | None = None) -> str:
        """Evaluate `resolved_follow_origin` in Postgres for the fork."""
        mode = await session.scalar(
            sa.select(resolved_follow_origin(benchmark_uuid)).where(
                Task.task_id == fork_uuid
            )
        )
        assert mode is not None
        return mode

    async def bench_mode(benchmark_uuid: UUID) -> str:
        """Evaluate `resolved_benchmark_follow_origin` in Postgres for one benchmark."""
        mode = await session.scalar(
            sa.select(resolved_benchmark_follow_origin()).where(
                CustomBenchmark.benchmark_id == benchmark_uuid
            )
        )
        assert mode is not None
        return mode

    assert await fork_mode() == "manual"
    assert await fork_mode(bench_a_uuid) == "manual"
    assert await bench_mode(bench_a_uuid) == "manual"

    owner_auto = await client.put(
        "/settings/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "auto"},
    )
    assert owner_auto.status_code == 200, owner_auto.text
    assert await fork_mode() == "auto"
    assert await fork_mode(bench_a_uuid) == "auto"
    assert await bench_mode(bench_a_uuid) == "auto"

    bench_a_manual = await client.put(
        f"/custom-benchmarks/{bench_a_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert bench_a_manual.status_code == 200, bench_a_manual.text
    assert bench_a_manual.json() == {
        "follow_origin": "manual",
        "effective_follow_origin": "manual",
    }
    assert await fork_mode() == "auto"
    assert await fork_mode(bench_a_uuid) == "manual"
    assert await fork_mode(bench_b_uuid) == "auto"

    bench_c_manual = await client.put(
        f"/custom-benchmarks/{bench_c_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert bench_c_manual.status_code == 200, bench_c_manual.text
    assert await fork_mode(bench_c_uuid) == "auto"

    fork_auto = await client.put(
        f"/forks/{fork_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "auto"},
    )
    assert fork_auto.status_code == 200, fork_auto.text
    assert fork_auto.json() == {
        "follow_origin": "auto",
        "effective_follow_origin": "auto",
    }
    assert await fork_mode(bench_a_uuid) == "auto"

    fork_cleared = await client.put(
        f"/forks/{fork_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": None},
    )
    assert fork_cleared.status_code == 200, fork_cleared.text
    assert fork_cleared.json() == {
        "follow_origin": None,
        "effective_follow_origin": "auto",
    }
    assert await fork_mode(bench_a_uuid) == "manual"

    archived = await client.post(
        f"/custom-benchmarks/{bench_a_id}/archive", headers=as_user(FORKER)
    )
    assert archived.status_code == 200, archived.text
    assert await fork_mode(bench_a_uuid) == "auto"

    bench_b_manual = await client.put(
        f"/custom-benchmarks/{bench_b_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert bench_b_manual.status_code == 200, bench_b_manual.text
    assert await fork_mode(bench_b_uuid) == "manual"
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == bench_b_uuid)
        .values(deletion_started_at=sa.func.now())
    )
    await session.flush()
    assert await fork_mode(bench_b_uuid) == "auto"


async def test_benchmark_put_null_clears_override_and_inherits_owner_auto(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Clearing a benchmark override stores NULL and inherits the owner's auto mode."""
    from ge_api.services.follow_origin import (
        resolved_benchmark_follow_origin,
        resolved_follow_origin,
    )

    fork_id, bench_id, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    fork_uuid = UUID(fork_id)
    bench_uuid = UUID(bench_id)

    owner_auto = await client.put(
        "/settings/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "auto"},
    )
    assert owner_auto.status_code == 200, owner_auto.text
    assert owner_auto.json() == {
        "follow_origin": "auto",
        "effective_follow_origin": "auto",
    }

    bench_manual = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert bench_manual.status_code == 200, bench_manual.text
    assert bench_manual.json() == {
        "follow_origin": "manual",
        "effective_follow_origin": "manual",
    }
    assert (
        await session.scalar(
            sa.select(CustomBenchmark.follow_origin).where(
                CustomBenchmark.benchmark_id == bench_uuid
            )
        )
        == "manual"
    )

    bench_cleared = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": None},
    )
    assert bench_cleared.status_code == 200, bench_cleared.text
    assert bench_cleared.json() == {
        "follow_origin": None,
        "effective_follow_origin": "auto",
    }
    assert (
        await session.scalar(
            sa.select(CustomBenchmark.follow_origin).where(
                CustomBenchmark.benchmark_id == bench_uuid
            )
        )
        is None
    )
    assert (
        await session.scalar(
            sa.select(resolved_benchmark_follow_origin()).where(
                CustomBenchmark.benchmark_id == bench_uuid
            )
        )
        == "auto"
    )
    assert (
        await session.scalar(
            sa.select(resolved_follow_origin(bench_uuid)).where(
                Task.task_id == fork_uuid
            )
        )
        == "auto"
    )


async def test_put_routes_execute_without_advisory_or_row_locks(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Happy-path PUTs emit no advisory lock and no SELECT FOR UPDATE."""
    fork_id, bench_id, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    session.info["score_projector"] = False
    statements: list[str] = []

    def record(_conn, _cursor, statement: str, *_args) -> None:
        """Collect SQL statements executed during the PUT calls."""
        statements.append(statement)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record)
    try:
        ok_fork = await client.put(
            f"/forks/{fork_id}/follow-origin",
            headers=as_user(FORKER),
            json={"follow_origin": "auto"},
        )
        ok_bench = await client.put(
            f"/custom-benchmarks/{bench_id}/follow-origin",
            headers=as_user(FORKER),
            json={"follow_origin": "auto"},
        )
        ok_user = await client.put(
            "/settings/follow-origin",
            headers=as_user(FORKER),
            json={"follow_origin": "auto"},
        )
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", record)

    assert ok_fork.status_code == 200, ok_fork.text
    assert ok_bench.status_code == 200, ok_bench.text
    assert ok_user.status_code == 200, ok_user.text
    joined_sql = "\n".join(statements).upper()
    assert "PG_ADVISORY" not in joined_sql
    assert "FOR UPDATE" not in joined_sql
    assert "FOR NO KEY UPDATE" not in joined_sql
    assert "FOR KEY SHARE" not in joined_sql
    assert "FOR SHARE" not in joined_sql


async def test_fork_put_separates_invisible_non_owner_and_non_current_refusals(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Fork PUT returns 404 when invisible, 403 for non-owners, and 409 when invalid."""
    await _ensure_stranger(session)
    fork_id, bench_id, origin, _ = await _behind(
        session, client, bundle_storage, tmp_path
    )
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(email="editor@example.com")
    )
    grant = await client.put(
        f"/custom-benchmarks/{bench_id}/shares",
        headers=as_user(FORKER),
        json={"email": "editor@example.com", "can_edit": True},
    )
    assert grant.status_code == 204, grant.text

    stranger_fork = await client.put(
        f"/forks/{fork_id}/follow-origin",
        headers=as_user(STRANGER),
        json={"follow_origin": "manual"},
    )
    assert stranger_fork.status_code == 404, stranger_fork.text

    for non_owner in (ADMIN, OWNER):
        denied_fork = await client.put(
            f"/forks/{fork_id}/follow-origin",
            headers=as_user(non_owner),
            json={"follow_origin": "manual"},
        )
        assert denied_fork.status_code == 403, denied_fork.text

    non_fork = await client.put(
        f"/forks/{origin.task_id}/follow-origin",
        headers=as_user(OWNER),
        json={"follow_origin": "auto"},
    )
    assert non_fork.status_code == 409, non_fork.text

    draft = await _edit(client, fork_id, "instruction.md", "Edited fork v2.\n")
    v2_id = await _save(client, draft)
    assert v2_id != fork_id
    superseded = await client.put(
        f"/forks/{fork_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert superseded.status_code == 409, superseded.text


async def test_benchmark_put_separates_invisible_non_owner_and_lifecycle_refusals(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Benchmark PUT gives 404 when hidden, 403 for non-owners, and 409 on lifecycle."""
    await _ensure_stranger(session)
    _, bench_id, origin, _ = await _behind(session, client, bundle_storage, tmp_path)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(email="editor@example.com")
    )
    grant = await client.put(
        f"/custom-benchmarks/{bench_id}/shares",
        headers=as_user(FORKER),
        json={"email": "editor@example.com", "can_edit": True},
    )
    assert grant.status_code == 204, grant.text

    stranger_bench = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(STRANGER),
        json={"follow_origin": "manual"},
    )
    assert stranger_bench.status_code == 404, stranger_bench.text

    for non_owner in (ADMIN, OWNER):
        denied_bench = await client.put(
            f"/custom-benchmarks/{bench_id}/follow-origin",
            headers=as_user(non_owner),
            json={"follow_origin": "manual"},
        )
        assert denied_bench.status_code == 403, denied_bench.text

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == UUID(bench_id))
        .values(
            visibility="public",
            published_at=sa.func.now(),
            published_by=ADMIN,
        )
    )
    await session.flush()

    published_viewer = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(STRANGER),
        json={"follow_origin": "manual"},
    )
    assert published_viewer.status_code == 403, published_viewer.text

    published_owner = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert published_owner.status_code == 409, published_owner.text

    _, admin_bench_id = await _fork_into_benchmark(
        client, origin, name="Admin published", user=ADMIN
    )
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == UUID(admin_bench_id))
        .values(
            visibility="public",
            published_at=sa.func.now(),
            published_by=ADMIN,
        )
    )
    await session.flush()
    admin_own_published = await client.put(
        f"/custom-benchmarks/{admin_bench_id}/follow-origin",
        headers=as_user(ADMIN),
        json={"follow_origin": "auto"},
    )
    assert admin_own_published.status_code == 200, admin_own_published.text

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == UUID(bench_id))
        .values(
            visibility="private",
            published_at=None,
            published_by=None,
            deletion_started_at=sa.func.now(),
        )
    )
    await session.flush()
    deleting = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert deleting.status_code == 409, deleting.text

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == UUID(bench_id))
        .values(deletion_started_at=None, archived_at=sa.func.now())
    )
    await session.flush()
    archived = await client.put(
        f"/custom-benchmarks/{bench_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert archived.status_code == 409, archived.text


async def test_follow_origin_carries_forward_and_keeps_runs_on_prior_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """apply_update and draft save copy follow_origin forward while runs stay put."""
    fork_id, bench_id, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    set_auto = await client.put(
        f"/forks/{fork_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "auto"},
    )
    assert set_auto.status_code == 200, set_auto.text

    launched = await client.post(
        "/run-groups",
        headers=as_user(FORKER),
        json={
            "custom_benchmark_id": bench_id,
            "selection": {"mode": "all"},
            "idempotency_key": "follow-origin-before-update",
            "run": {
                "agents": ["nop"],
                "n_attempts": 1,
                "sandbox": {"provider": "docker"},
            },
        },
    )
    assert launched.status_code == 202, launched.text
    job = await session.get(
        JobSubmission, UUID(launched.json()["children"][0]["job_id"])
    )
    v1 = await session.get(Task, UUID(fork_id))
    assert job is not None and v1 is not None
    _fail(job, stage="grader", reason="runner_transport")
    await _keep_trial(session, job, v1, tmp_path / "trial", bundle_storage)
    await session.flush()

    before = await _run_counts(session, v1.task_id)
    assert all(before), before

    applied = await _update(client, fork_id)
    assert applied.status_code == 201, applied.text
    v2_id = UUID(applied.json()["task_id"])
    v2 = await session.get(Task, v2_id)
    assert v2 is not None and v2.follow_origin == "auto"
    assert await _run_counts(session, v1.task_id) == before
    assert await _run_counts(session, v2_id) == [0, 0, 0]

    draft = await _edit(client, str(v2_id), "instruction.md", "Draft v3.\n")
    v3_id = UUID(await _save(client, draft))
    v3 = await session.get(Task, v3_id)
    assert v3 is not None and v3.follow_origin == "auto"

    set_manual = await client.put(
        f"/forks/{v3_id}/follow-origin",
        headers=as_user(FORKER),
        json={"follow_origin": "manual"},
    )
    assert set_manual.status_code == 200, set_manual.text
    pushed_root = write_bundle(tmp_path / "pushed-v4", name=f"{v3.org}/{v3.name}")
    (pushed_root / "instruction.md").write_text("Regular fork push v4.\n")
    pushed = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=FORKER, role=Role.CONTRIBUTOR),
            pushed_root,
            layered=True,
        )
    ).task
    assert pushed.version == 4
    assert pushed.forked_from_digest == v3.forked_from_digest
    assert pushed.follow_origin == "manual"


def test_database_check_constraints_and_single_head(migrated_database: str) -> None:
    """DB CHECKs reject invalid modes and non-fork overrides, and schema matches."""
    config = _alembic_config(migrated_database)
    assert isinstance(alembic_head(), str)
    command.check(config)

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    user_id = f"follow-origin-check-{uuid4()}"
    bench_id = uuid4()
    task_id = uuid4()
    parent_digest = "sha256:" + "1" * 64
    fork_id = uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) VALUES (:u, 'contributor'::role)"
                ),
                {"u": user_id},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO custom_benchmarks "
                    "(benchmark_id, owner_id, name, domain_keys, "
                    "capability_keys, taxonomy_version) "
                    "VALUES (:b, :u, :n, '{software_computing}', "
                    "'{coding_software_maintenance}', 'v1')"
                ),
                {"b": bench_id, "u": user_id, "n": f"check-{bench_id}"},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, state, "
                    "provenance, contributor_id, title) "
                    "VALUES (:t, 'check', :n, 1, :d, 'accepted'::review_state, "
                    "'contributed'::task_provenance, :u, 'Origin')"
                ),
                {
                    "t": task_id,
                    "n": f"origin-{task_id}",
                    "d": parent_digest,
                    "u": user_id,
                },
            )
            conn.execute(
                sa.text(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, state, "
                    "provenance, contributor_id, forked_from_digest, title) "
                    "VALUES (:t, 'check', :n, 1, :d, 'accepted'::review_state, "
                    "'contributed'::task_provenance, :u, :p, 'Fork')"
                ),
                {
                    "t": fork_id,
                    "n": f"fork-{fork_id}",
                    "d": "sha256:" + "2" * 64,
                    "u": user_id,
                    "p": parent_digest,
                },
            )

        for statement, params in (
            (
                "UPDATE users SET follow_origin = 'off' WHERE user_id = :u",
                {"u": user_id},
            ),
            (
                "UPDATE custom_benchmarks SET follow_origin = 'off' "
                "WHERE benchmark_id = :b",
                {"b": bench_id},
            ),
            (
                "UPDATE tasks SET follow_origin = 'off' WHERE task_id = :t",
                {"t": fork_id},
            ),
            (
                "UPDATE tasks SET follow_origin = 'auto' WHERE task_id = :t",
                {"t": task_id},
            ),
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
                conn.execute(sa.text(statement), params)

        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE users SET follow_origin = 'auto' WHERE user_id = :u"),
                {"u": user_id},
            )
            conn.execute(
                sa.text(
                    "UPDATE custom_benchmarks SET follow_origin = 'manual' "
                    "WHERE benchmark_id = :b"
                ),
                {"b": bench_id},
            )
            conn.execute(
                sa.text("UPDATE tasks SET follow_origin = 'auto' WHERE task_id = :t"),
                {"t": fork_id},
            )

        command.downgrade(config, "7c41e9a2d5b8")
        command.upgrade(config, "head")
        command.check(config)
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM tasks WHERE task_id IN (:t, :f)"),
                {"t": task_id, "f": fork_id},
            )
            conn.execute(
                sa.text("DELETE FROM custom_benchmarks WHERE benchmark_id = :b"),
                {"b": bench_id},
            )
            conn.execute(
                sa.text("DELETE FROM users WHERE user_id = :u"),
                {"u": user_id},
            )
        engine.dispose()


async def _exercise_concurrent_put(
    api_app,
    factory,
    get_session,
    path: str,
    first_mode: str,
    second_mode: str,
) -> tuple[httpx.Response, httpx.Response]:
    """Send two simultaneous PUTs to *path* so the second commits after the first."""
    call_index = 0
    first_ready = asyncio.Event()
    second_sent = asyncio.Event()
    release_first = asyncio.Event()

    async def _isolated_session() -> AsyncIterator[AsyncSession]:
        """Open one independent DB session per concurrent HTTP request."""
        nonlocal call_index
        call_index += 1
        mine = call_index
        async with factory() as db:
            if mine == 1:
                real_commit = db.commit

                async def _gated_commit() -> None:
                    """Wait until the second PUT dispatches its UPDATE."""
                    first_ready.set()
                    await release_first.wait()
                    await real_commit()

                db.commit = _gated_commit
            elif mine == 2:

                def _on_exec(_state) -> None:
                    """Signal as soon as the second session sends its UPDATE."""
                    second_sent.set()

                sa.event.listen(db.sync_session, "do_orm_execute", _on_exec)
            yield db

    api_app.dependency_overrides[get_session] = _isolated_session
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:

        async def _drive() -> tuple[httpx.Response, httpx.Response]:
            """Run both PUTs concurrently and return both responses."""
            first = asyncio.create_task(
                http.put(path, json={"follow_origin": first_mode})
            )
            await first_ready.wait()
            second = asyncio.create_task(
                http.put(path, json={"follow_origin": second_mode})
            )
            await second_sent.wait()
            release_first.set()
            return await asyncio.gather(first, second)

        return await asyncio.wait_for(_drive(), timeout=10.0)


@pytest.mark.parametrize(
    ("first_mode", "second_mode"), [("auto", "manual"), ("manual", "auto")]
)
async def test_concurrent_puts_both_return_200_and_store_the_last_committed_value(
    engine, api_app, first_mode: str, second_mode: str
) -> None:
    """Two simultaneous PUTs on the same row both answer 200 and keep the second."""
    from ge_api.deps import get_current_user, get_session

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"concurrent-{uuid4()}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    bench_id = uuid4()
    origin_id = uuid4()
    fork_id = uuid4()
    origin_digest = "sha256:" + uuid4().hex + uuid4().hex
    fork_digest = "sha256:" + uuid4().hex + uuid4().hex

    async with factory() as db:
        db.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await db.flush()
        db.add(
            CustomBenchmark(
                benchmark_id=bench_id,
                owner_id=user_id,
                name=f"bench-{bench_id}",
                domain_keys=["software_computing"],
                capability_keys=["coding_software_maintenance"],
                taxonomy_version="v1",
            )
        )
        db.add(
            Task(
                task_id=origin_id,
                org="concurrent",
                name=f"origin-{origin_id}",
                version=1,
                digest=origin_digest,
                state="accepted",
                provenance="contributed",
                contributor_id=user_id,
                title="Origin",
            )
        )
        db.add(
            Task(
                task_id=fork_id,
                org="concurrent",
                name=f"fork-{fork_id}",
                version=1,
                digest=fork_digest,
                forked_from_digest=origin_digest,
                state="accepted",
                provenance="contributed",
                contributor_id=user_id,
                title="Fork",
            )
        )
        await db.commit()

    previous_session = api_app.dependency_overrides.get(get_session)
    previous_user = api_app.dependency_overrides.get(get_current_user)
    api_app.dependency_overrides[get_current_user] = lambda: principal

    try:
        for path, read_stmt in (
            (
                f"/forks/{fork_id}/follow-origin",
                sa.select(Task.follow_origin).where(Task.task_id == fork_id),
            ),
            (
                f"/custom-benchmarks/{bench_id}/follow-origin",
                sa.select(CustomBenchmark.follow_origin).where(
                    CustomBenchmark.benchmark_id == bench_id
                ),
            ),
            (
                "/settings/follow-origin",
                sa.select(User.follow_origin).where(User.user_id == user_id),
            ),
        ):
            res_one, res_two = await _exercise_concurrent_put(
                api_app, factory, get_session, path, first_mode, second_mode
            )
            assert res_one.status_code == 200, res_one.text
            assert res_two.status_code == 200, res_two.text
            assert res_one.json()["follow_origin"] == first_mode
            assert res_two.json()["follow_origin"] == second_mode
            async with factory() as db:
                assert await db.scalar(read_stmt) == second_mode
    finally:
        if previous_session is None:
            api_app.dependency_overrides.pop(get_session, None)
        else:
            api_app.dependency_overrides[get_session] = previous_session
        if previous_user is None:
            api_app.dependency_overrides.pop(get_current_user, None)
        else:
            api_app.dependency_overrides[get_current_user] = previous_user
        async with factory() as db:
            await db.execute(
                sa.delete(Task).where(Task.task_id.in_([fork_id, origin_id]))
            )
            await db.execute(
                sa.delete(CustomBenchmark).where(
                    CustomBenchmark.benchmark_id == bench_id
                )
            )
            await db.execute(sa.delete(User).where(User.user_id == user_id))
            await db.commit()


@pytest.mark.parametrize("put_before_supersede", [True, False])
async def test_concurrent_fork_put_during_bundle_push_preserves_or_refuses(
    engine,
    api_app,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    put_before_supersede: bool,
) -> None:
    """A fork PUT racing a bundle push either lands on v2 (200) or gets 409."""
    from ge_api.deps import get_current_user, get_session
    from ge_api.services import bundles as bundles_mod

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"push-race-{uuid4().hex[:12]}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    org_name = user_id
    fork_slug = f"fork-{uuid4().hex[:8]}"
    origin_digest = "sha256:" + uuid4().hex + uuid4().hex

    v1_root = write_bundle(tmp_path / "v1", name=f"{org_name}/{fork_slug}")
    v2_root = write_bundle(tmp_path / "v2", name=f"{org_name}/{fork_slug}")
    (v2_root / "instruction.md").write_text("Pushed v2 while PUT races.\n")
    prepared_v2 = await prepare_bundle(bundle_storage, v2_root, layered=True)

    async with factory() as db:
        db.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await db.flush()
        v1 = (
            await ingest_bundle(
                db,
                bundle_storage,
                principal,
                v1_root,
                layered=True,
                forked_from_digest=origin_digest,
            )
        ).task
        v1.follow_origin = "auto"
        v1_id = v1.task_id
        await db.commit()

    previous_session = api_app.dependency_overrides.get(get_session)
    previous_user = api_app.dependency_overrides.get(get_current_user)
    api_app.dependency_overrides[get_current_user] = lambda: principal

    async def _http_session() -> AsyncIterator[AsyncSession]:
        """Yield a standalone DB session for the concurrent PUT request."""
        async with factory() as db:
            if not put_before_supersede:
                sa.event.listen(
                    db.sync_session, "do_orm_execute", lambda _s: put_sent.set()
                )
            yield db

    api_app.dependency_overrides[get_session] = _http_session
    push_paused = asyncio.Event()
    resume_push = asyncio.Event()
    put_sent = asyncio.Event()
    v2_id: UUID | None = None

    if put_before_supersede:
        real_resolve = bundles_mod.resolve_taxonomies

        async def _paused_resolve(*args, **kwargs):
            """Pause index_prepared_bundle after SELECT and before supersede."""
            push_paused.set()
            await resume_push.wait()
            return await real_resolve(*args, **kwargs)

        monkeypatch.setattr(bundles_mod, "resolve_taxonomies", _paused_resolve)

    try:
        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:

            async def _run_push() -> Task:
                """Index prepared v2 on its own DB session."""
                async with factory() as push_db:
                    result = await index_prepared_bundle(
                        push_db, principal, prepared_v2
                    )
                    if not put_before_supersede:
                        push_paused.set()
                        await resume_push.wait()
                    await push_db.commit()
                    return result.task

            async def _drive() -> tuple[Task, httpx.Response]:
                """Interleave the push and the concurrent PUT deterministically."""
                push_task = asyncio.create_task(_run_push())
                await push_paused.wait()
                if put_before_supersede:
                    put_res = await http.put(
                        f"/forks/{v1_id}/follow-origin",
                        json={"follow_origin": "manual"},
                    )
                    resume_push.set()
                    minted = await push_task
                    return minted, put_res
                put_task = asyncio.create_task(
                    http.put(
                        f"/forks/{v1_id}/follow-origin",
                        json={"follow_origin": "manual"},
                    )
                )
                await put_sent.wait()
                resume_push.set()
                minted, put_res = await asyncio.gather(push_task, put_task)
                return minted, put_res

            minted_v2, put_response = await asyncio.wait_for(_drive(), timeout=15.0)
            v2_id = minted_v2.task_id

        async with factory() as verify_db:
            stored_v2 = await verify_db.get(Task, v2_id)
            assert stored_v2 is not None
            if put_before_supersede:
                assert put_response.status_code == 200, put_response.text
                assert stored_v2.follow_origin == "manual"
            else:
                assert put_response.status_code == 409, put_response.text
                assert stored_v2.follow_origin == "auto"
    finally:
        if previous_session is None:
            api_app.dependency_overrides.pop(get_session, None)
        else:
            api_app.dependency_overrides[get_session] = previous_session
        if previous_user is None:
            api_app.dependency_overrides.pop(get_current_user, None)
        else:
            api_app.dependency_overrides[get_current_user] = previous_user
        async with factory() as cleanup_db:
            await cleanup_db.execute(
                sa.text("DELETE FROM tasks WHERE contributor_id LIKE 'push-race-%'")
            )
            await cleanup_db.execute(
                sa.text("DELETE FROM orgs WHERE name LIKE 'push-race-%'")
            )
            await cleanup_db.execute(
                sa.text("DELETE FROM users WHERE user_id LIKE 'push-race-%'")
            )
            await cleanup_db.commit()
