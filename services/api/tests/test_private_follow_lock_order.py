"""A task push and its old version's grade use the same transaction lock order."""

import ast
import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from custom_benchmark_rounds_api_support import OWNER, _group, _trial
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_api
from ge_api.db.tables import (
    AnalyzeModelStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.deps import get_session
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services import private_versions, score_projection
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role


async def test_bundle_push_and_old_version_grade_complete_without_deadlock(
    isolated_engine, api_app, client, bundle_storage, tmp_path, monkeypatch
):
    """A push and a grade of its prior task version both commit their changes."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    bundle = write_bundle(tmp_path / "race", name=f"race/{uuid4().hex}")
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        old = (
            await ingest_bundle(seed, bundle_storage, principal, bundle, layered=True)
        ).task
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name="Follow order",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.flush()
        seed.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=old.task_id,
                task_digest=old.digest,
            )
        )
        setting = LeaderboardModelSettings(
            custom_benchmark_id=benchmark.benchmark_id,
            kind="benchmark",
            definition={
                "task_ids": [str(old.task_id)],
                "task_families": {str(old.task_id): [old.org, old.name]},
                "follows_members": True,
            },
            dirty=False,
        )
        seed.add(setting)
        await seed.flush()
        model = LeaderboardModelGroupDefinition(
            group_id=uuid4(),
            name="model",
            model_provider="openai",
            model_name="model-a",
            reasoning_effort="high",
            task_version_from=1,
            task_version_to=1,
            harness_versions={"codex": ["1.0.0"]},
        )
        seed.add(
            LeaderboardModelGroup(
                settings_id=setting.id,
                group_id=model.group_id,
                position=0,
                definition=model.model_dump(mode="json"),
            )
        )
        seed.add(
            AnalyzeModelStats(
                settings_id=setting.id,
                benchmark_id=benchmark.benchmark_id,
                board_id=UUID(int=1),
                trial_ids=[],
                run_group_ids=[],
            )
        )
        group = await _group(seed, benchmark, [old])
        _, trial = await _trial(seed, group, old, reward=None)
        trial_id = trial.trial_id
        family = (old.org, old.name)
        await seed.commit()

    (bundle / "instruction.md").write_text("A changed task version for the push.\n")
    payload = archive_dir(bundle)
    grade_has_family = asyncio.Event()
    release_grade = asyncio.Event()
    repointed = asyncio.Event()
    release_push = asyncio.Event()
    push_started = asyncio.Event()
    pusher_pid = []
    deadlocks = []
    original_compute = score_projection.compute_family
    original_repoint = private_versions.repoint_members

    def record_deadlock(context):
        """Record deadlocks even if the existing projection retry catches them."""
        error = context.original_exception
        if getattr(error, "sqlstate", None) == "40P01":
            deadlocks.append(str(error))

    async def paused_compute(session, org, name, jobs=None):
        """Pause the grade after the real projection takes the family lock."""
        if session is grade and (org, name) == family:
            grade_has_family.set()
            await release_grade.wait()
        return await original_compute(session, org, name, jobs)

    async def paused_repoint(*args, **kwargs):
        """Hold the push after its actual marks until the grade tries them."""
        await original_repoint(*args, **kwargs)
        repointed.set()
        await release_push.wait()

    async def request_session():
        """Give the HTTP request its own committing transaction."""
        async with factory() as session:
            pusher_pid.append(await session.scalar(sa.text("SELECT pg_backend_pid()")))
            push_started.set()
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    sa.event.listen(isolated_engine.sync_engine, "handle_error", record_deadlock)
    monkeypatch.setattr(score_projection, "compute_family", paused_compute)
    monkeypatch.setattr(private_versions, "repoint_members", paused_repoint)
    monkeypatch.setitem(api_app.dependency_overrides, get_session, request_session)
    async with factory() as grade, factory() as observer:
        grade_pid = await grade.scalar(sa.text("SELECT pg_backend_pid()"))
        grade.add(
            TrialReward(
                trial_id=trial_id,
                dimension="reward",
                value=0.5,
                status=RewardStatus.SCORED,
            )
        )
        grading = asyncio.create_task(grade.commit())
        pushing = None
        waiting = None
        reached = None
        try:
            await asyncio.wait_for(grade_has_family.wait(), 20)
            pushing = asyncio.create_task(
                client.post(
                    "/bundles",
                    files={"bundle": ("bundle.tar.gz", payload, "application/gzip")},
                    headers=as_user(OWNER),
                )
            )
            await asyncio.wait_for(push_started.wait(), 20)
            waiting = asyncio.create_task(
                _wait_locked(observer, pusher_pid[0], pushing)
            )
            reached = asyncio.create_task(repointed.wait())
            done, _ = await asyncio.wait(
                {waiting, reached}, timeout=20, return_when=asyncio.FIRST_COMPLETED
            )
            assert done, "push neither reached marks nor waited on the family"
            if reached in done:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
                release_grade.set()
                await _wait_locked(observer, grade_pid, grading)
            else:
                await waiting
                release_grade.set()
            release_push.set()
            response, _ = await asyncio.wait_for(asyncio.gather(pushing, grading), 30)
            assert response.status_code == 201, response.text
            assert not deadlocks, deadlocks
            outcome = await observer.scalar(
                sa.select(TrialOutcome)
                .where(TrialOutcome.trial_id == trial_id)
                .execution_options(populate_existing=True)
            )
            assert outcome is not None and outcome.score_reward == 0.5
        finally:
            release_grade.set()
            release_push.set()
            for task in (grading, pushing, waiting, reached):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(
                    task
                    for task in (grading, pushing, waiting, reached)
                    if task is not None
                ),
                return_exceptions=True,
            )
            await grade.rollback()
            await observer.rollback()
            sa.event.remove(
                isolated_engine.sync_engine, "handle_error", record_deadlock
            )


def _callers(name: str) -> set[tuple[str, str]]:
    """Every (file under ge_api, function) whose body calls *name*."""
    root = Path(ge_api.__file__).parent
    found = set()
    for path in root.rglob("*.py"):
        for func in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(func):
                if isinstance(call, ast.Call) and name in (
                    getattr(call.func, "id", None),
                    getattr(call.func, "attr", None),
                ):
                    found.add((str(path.relative_to(root)), func.name))
    return found


def test_every_path_that_repoints_members_enters_a_sealed_boundary():
    """A new caller of the follow path must be given the boundary before it ships."""
    assert _callers("repoint_members") == {
        ("services/private_versions.py", "_follow"),
        ("services/fork_updates.py", "apply_prepared_update"),
    }
    assert _callers("_follow") == {
        ("services/private_versions.py", "follow_pushed_version"),
        ("services/private_versions.py", "save_private_version"),
    }
    assert {path for path, _ in _callers("follow_pushed_version")} == {
        "routers/bundles.py",
        "services/upload_sessions.py",
        "services/repo_imports.py",
    }
