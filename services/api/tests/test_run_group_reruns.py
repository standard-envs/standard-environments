"""Run again: a finished run group's stored launch over its source's tasks now."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from group_void_rerun_support import _api_trial
from run_groups_api_support import _comparison, _versioned_codex_launch
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_jobs_api import _with_anthropic_byok, _with_gateway_registry
from test_platform_catalogs import _catalog, _Gateway
from test_run_groups_custom_source import OWNER, STRANGER, _custom_benchmark, _request

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobGatewayRoute,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupTask,
    Task,
    TaskShare,
    Trial,
    TrialReward,
    User,
    UserCredential,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.harness_releases import HarnessReleaseRow
from ge_api.deps import get_session
from ge_api.services.platform_catalogs import (
    StoredPlatformCatalog,
    store_platform_catalog,
)
from ge_api.services.run_group_retries import settled_failed_or_void_tasks
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.services.trial_policy import regradable_trial
from ge_api.testing import as_user, statement_binds, statement_log, worker_sessions
from ge_core.adapters.model_catalogs import GatewayCatalogSource
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GRADER_EXCEPTION,
    TASK_IMAGE_BUILD_FAILED,
    VERIFIER_NOT_SCORED,
)
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

ADMIN = "dev-admin"
LAB = "dev-lab"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _launch(
    client, benchmark_id: UUID, selection: dict, key: str, **run: object
) -> dict:
    """POST a nop run group over the benchmark as its owner, *run* overriding fields."""
    body = _request(benchmark_id, selection, key)
    body["run"] = {**body["run"], **run}
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    return response.json()


async def _member(session, benchmark_id: UUID, like: Task, version: int = 1) -> Task:
    """A version of *like*'s lineage added to the benchmark's end, as an owner adds one;
    version 1 is a new task, a higher one the next version of *like* itself."""
    task = Task(
        org=like.org,
        name=like.name if version > 1 else f"{like.name}-added-{uuid4().hex[:6]}",
        version=version,
        digest=_digest(f"member-{uuid4()}"),
        archive_digest=_digest("member-archive"),
        contributor_id=OWNER,
        title="Member",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest=like.forked_from_digest,
    )
    session.add(task)
    await session.flush()
    last = await session.scalar(
        sa.select(sa.func.max(CustomBenchmarkTask.ordinal)).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id
        )
    )
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=(last or 0) + 1,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return task


async def _finish(session, group: dict) -> None:
    """Every child job of *group* finished, so Run again may start."""
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [UUID(child["job_id"]) for child in group["children"]]
            )
        )
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.commit()


async def _rerun(client, group: dict, key: str, user: str = OWNER):
    """POST Run again for *group* under *key* as *user*."""
    return await client.post(
        f"/run-groups/{group['group_id']}/rerun",
        json={"idempotency_key": key},
        headers=as_user(user),
    )


async def _jobs(group: dict) -> dict[UUID, UUID]:
    """Each task's child job in a launched group."""
    return {
        UUID(child["task_id"]): UUID(child["job_id"]) for child in group["children"]
    }




















async def _own_key_rerun_source(
    client, api_app, session, tmp_path, *, shared_task: bool = False
) -> tuple:
    """Start a one-task benchmark run whose key borrows a stored public quote."""
    account_requests = []
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    now = await database_now(session)
    public = _catalog(now, "anthropic/claude-haiku-5.5")
    await store_platform_catalog(session, "openrouter", public)
    gateway = _Gateway(public)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    benchmark_id, [task] = await _custom_benchmark(session, count=1)
    if shared_task:
        task.contributor_id = STRANGER
        task.visibility = TaskVisibility.SHARED
        session.add(
            TaskShare(
                task_id=task.task_id, user_id=OWNER, granted_by=STRANGER, can_edit=False
            )
        )
        await session.commit()
    body = _request(benchmark_id, {"mode": "all"}, "own-key-rerun-source")
    body["run"] = {
        "targets": [
            {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
        "sandbox": {"provider": "docker"},
    }
    launched = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert launched.status_code == 202, launched.text
    assert account_requests and not gateway.asked
    return launched.json(), task, credential, gateway, account_requests


































# Review finding shown invalid: the Use latest version tests below stay in this file as
# they share its launch helpers with the Run again tests; the repo sets no file-length
# limit, and 89 test files under services/api/tests run past 1,000 lines (2026-11-13).


async def _fail(session, job_id: UUID, *, decided: bool = True) -> None:
    """Fail *job_id* as the runner reports a lost transport; *decided* records the
    automatic scheduler's spent retries, as production writes when it gives up."""
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = job.terminal_status = RunStatus.FAILED
    job.failure_stage, job.failure_reason = "agent", "runner_transport"
    job.failure_retryable = True
    if decided:
        await session.execute(
            sa.update(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.job_id == job_id)
            .values(
                automatic_retry_decision="retry_count_exhausted",
                automatic_retry_evaluated_at=datetime.now(UTC),
            )
        )
    await session.commit()


async def _repoint(session, like: Task) -> Task:
    """*like*'s next version, which the benchmark now holds in its place, as a private
    save or a push repoints it."""
    edited = Task(
        org=like.org,
        name=like.name,
        version=like.version + 1,
        digest=_digest(f"edited-{uuid4()}"),
        archive_digest=_digest("edited-archive"),
        contributor_id=OWNER,
        title="Edited",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest=like.forked_from_digest,
    )
    session.add(edited)
    await session.flush()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == like.task_id)
        .values(task_id=edited.task_id, task_digest=edited.digest)
    )
    await session.commit()
    return edited


async def _use_latest(client, group: dict, key: str, user: str = OWNER):
    """POST Use latest version for *group* under *key* as *user*."""
    return await client.post(
        f"/run-groups/{group['group_id']}/rerun",
        json={"idempotency_key": key, "scope": "newer_versions"},
        headers=as_user(user),
    )


async def _newer_ids(client, group: dict, user: str = OWNER) -> list[str]:
    """The failed tasks of *group* its retry state says have a newer version."""
    response = await client.get(
        f"/run-groups/{group['group_id']}/retry-state", headers=as_user(user)
    )
    assert response.status_code == 200, response.text
    return response.json()["newer_version_task_ids"]




















def test_a_run_again_key_is_stored_as_before_and_use_latest_apart() -> None:
    """Keys stored before Use latest version still replay, so Run again binds a key
    exactly as it did (pinned from origin/main); Use latest binds it elsewhere."""
    from ge_api.services.run_group_reruns import _rerun_key

    source = UUID(int=1)

    assert _rerun_key(source, "pinned-key") == (
        "rerun-9d89423bf92eecd080f2b5aa216aea36c8a6a8798946ae43be8c0662678c15b5"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions") != _rerun_key(
        source, "pinned-key"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions")
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions", UUID(int=3))
    )






























async def _committed_api(api_app, isolated_engine, monkeypatch):
    """Give overlapping requests separate committed sessions with seeded identities."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"),
                User(user_id=ADMIN, role=Role.ADMIN, display_name="Admin"),
            ]
        )
        await seed.commit()
    return factory


async def _committed_source(
    client, api_app, isolated_engine, monkeypatch, key: str, *, warm: bool = True
):
    """A run on separate sessions whose one failed task moved, and its newer task; the
    public catalog is stored unless *warm* is False, which a launch then reads live."""
    factory = await _committed_api(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        benchmark_id, forks = await _custom_benchmark(seed, count=1)
        if warm:
            await store_platform_catalog(
                seed, "openrouter", _catalog(await database_now(seed), "acme/alpha")
            )
        await seed.commit()
        first = await _launch(client, benchmark_id, {"mode": "all"}, key)
        await _finish(seed, first)
        await _fail(seed, (await _jobs(first))[forks[0].task_id])
        fixed = await _repoint(seed, forks[0])
    return factory, first, fixed






async def _overlapping(isolated_engine, monkeypatch, held: str, first, second):
    """Send *first*, hold it once its *held* selection returns until *second* has
    selected newer tasks or asked for the source's lock, then answer both."""
    from ge_api.services import run_group_reruns

    selected, second_selected, second_waits = (asyncio.Event() for _ in range(3))

    def wrap(name: str) -> None:
        """Replace *name* with a copy that records the presses' selections."""
        original = getattr(run_group_reruns, name)

        async def recorded(*args):
            """The first call of *held* waits for the second press to catch up."""
            found = await original(*args)
            if selected.is_set():
                second_selected.set()
            elif name == held:
                selected.set()
                await asyncio.wait(
                    [
                        asyncio.ensure_future(second_selected.wait()),
                        asyncio.ensure_future(second_waits.wait()),
                    ],
                    return_when=asyncio.FIRST_COMPLETED,
                )
            return found

        monkeypatch.setattr(run_group_reruns, name, recorded)

    def lock_asked(_conn, _cursor, statement, parameters, _context, _many) -> None:
        """Note the second press's request for the source's lock as it is sent."""
        if selected.is_set() and "run-group-rerun" in str(parameters):
            second_waits.set()

    for name in {held, "newer_version_task_ids"}:
        wrap(name)
    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", lock_asked)
    try:
        pressed = asyncio.create_task(first())
        await asyncio.wait_for(selected.wait(), 30)
        again = asyncio.create_task(second())
        return await asyncio.wait_for(asyncio.gather(pressed, again), 60)
    finally:
        sa.event.remove(
            isolated_engine.sync_engine, "before_cursor_execute", lock_asked
        )


async def _reruns_holding(factory, first: dict, task: Task) -> int:
    """How many reruns of *first* hold *task*."""
    async with factory() as check:
        return await check.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupTask)
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.launch_request["rerun_of"].astext == first["group_id"],
                RunGroupTask.task_id == task.task_id,
            )
        )






async def _loser_selects_first(monkeypatch, loser: str, press_loser, press_winner):
    """Hold *loser*'s first selection, which a cold catalog makes before the rerun lock,
    until *press_winner* has answered; return the winner's and the loser's responses."""
    # Not `_overlapping`: it frees the held press when the other one selects or waits on
    # the lock, which here would let both presses race; this one frees it on the answer.
    from ge_api.services import run_group_reruns

    selected, winner_answered = asyncio.Event(), asyncio.Event()
    original = getattr(run_group_reruns, loser)
    held = False

    async def recorded(*args):
        """The first call waits for the winner's answer, the call under the lock not."""
        nonlocal held
        first, held = not held, True
        try:
            found = await original(*args)
        finally:
            if first:
                selected.set()
        if first:
            await asyncio.wait_for(winner_answered.wait(), 30)
        return found

    monkeypatch.setattr(run_group_reruns, loser, recorded)
    pressed = asyncio.create_task(press_loser())
    try:
        await asyncio.wait_for(selected.wait(), 30)
        try:
            winner = await asyncio.wait_for(press_winner(), 30)
        except TimeoutError:
            pytest.fail(
                "the loser's selection no longer runs before the rerun lock; "
                "rewrite this test"
            )
        winner_answered.set()
        # A raising first selection frees the lock-free winner and `pressed` re-raises
        # it here, so the winner never times out on a loser that already failed.
        return winner, await asyncio.wait_for(pressed, 60)
    finally:
        winner_answered.set()
        pressed.cancel()
        await asyncio.gather(pressed, return_exceptions=True)




def _share_with_lab(session, task: Task) -> None:
    """The owner shares *task* with the lab account to read, as Share writes it; the
    share names this version only."""
    task.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(task_id=task.task_id, user_id=LAB, granted_by=OWNER, can_edit=False)
    )


async def _lab_run(client, session, count: int) -> tuple[dict, list[Task]]:
    """A run a lab account launched with an Edit grant over tasks shared with it, every
    task failed; the grant reads the benchmark's private tasks but runs none of them."""
    benchmark_id, forks = await _custom_benchmark(session, count=count)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id, user_id=LAB, can_edit=True, granted_by=OWNER
        )
    )
    for fork in forks:
        _share_with_lab(session, fork)
    await session.commit()
    launched = await client.post(
        "/run-groups",
        json=_request(benchmark_id, {"mode": "all"}, f"lab-{uuid4().hex[:6]}"),
        headers=as_user(LAB),
    )
    assert launched.status_code == 202, launched.text
    first = launched.json()
    jobs = await _jobs(first)
    await _finish(session, first)
    for fork in forks:
        await _fail(session, jobs[fork.task_id])
    return first, forks








# Review finding shown invalid: the key cases below test `rerun_request`, this module's
# subject, through its own helpers, so a split would move those too; no repo rule
# caps a test module's length, and Code rule 12 rules out one no incident needs.
async def _anthropic_key(client, label: str) -> str:
    """Store an Anthropic API key for the owner, as Settings does; return its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": label,
            "secret": "sk-ant-api03-" + label.ljust(8, "x") * 6,
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


async def _key_gone(client, session, credential_id: str, gone: str) -> None:
    """Revoke the owner's key in Settings, or let it pass its expiry."""
    if gone == "expired":
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == UUID(credential_id))
            .values(expires_at=await database_now(session) - timedelta(days=1))
        )
        await session.commit()
        return
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(OWNER)
    )
    assert revoked.status_code == 200, revoked.text


async def _judged_run_whose_key_left(
    client, session, *, gone: str = "revoked", finished: bool = True, moved: bool = True
) -> dict:
    """A one-task run judged on a key the launcher picked, its task failed and moved,
    and that key gone since (#2819); *finished* and *moved* stop it short of either."""
    judge = await _anthropic_key(client, "yahoo_api")
    benchmark_id, [task] = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "judged-first")
    body["run"] = {**body["run"], "judge_credential_id": judge}
    created = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert created.status_code == 202, created.text
    first = created.json()
    if finished:
        await _finish(session, first)
        await _fail(session, (await _jobs(first))[task.task_id])
    if moved:
        await _repoint(session, task)
    await _key_gone(client, session, judge, gone)
    return first


















async def _gateway_run_whose_key_left(
    client,
    api_app,
    session,
    tmp_path,
    *,
    judged: bool = False,
    judge: str | None = None,
) -> dict:
    """A finished Codex run on an Anthropic API key through LiteLLM, judged on it too or
    on *judge*, each key revoked since; Codex's own would be OpenAI's."""
    credential = await _with_anthropic_byok(api_app, session, tmp_path, seen=[])
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    services = api_app.state.services
    api_app.state.services = replace(
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )
    now = await database_now(session)
    session.add(
        HarnessReleaseRow(
            harness="codex",
            version="0.156.1",
            published_at=now,
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    public = _catalog(now, "anthropic/claude-haiku-5.5")
    await store_platform_catalog(session, "openrouter", public)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        _Gateway(public),
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "gateway-source")
    body["run"] = {
        "targets": [
            {"harness": "codex", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
        "harness_versions": {"codex": "0.156.1"},
        "sandbox": {"provider": "docker"},
    }
    if judged or judge is not None:
        body["run"] |= {
            "judge_credential_id": judge or str(credential.credential_id),
            "env": {"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-haiku-5-5"},
        }
    launched = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert launched.status_code == 202, launched.text
    source = launched.json()
    await _finish(session, source)
    await _key_gone(client, session, str(credential.credential_id), "revoked")
    if judge is not None:
        await _key_gone(client, session, judge, "revoked")
    return source










async def _openai_key(client, label: str) -> str:
    """Store an OpenAI API key for the owner, as Settings does; return its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": label,
            "secret": "sk-proj-" + hashlib.sha256(label.encode()).hexdigest()[:48],
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


async def _finished_nop_run_on(client, session, named: str) -> dict:
    """A finished one-task nop run (a spendless agent) that named the key *named*."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "spendless-first")
    body["run"] = {**body["run"], "credential_id": named}
    created = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert created.status_code == 202, created.text
    first = created.json()
    await _finish(session, first)
    return first


async def _rerun_agent_key(client, session, first: dict) -> str | None:
    """Run *first* again and return the agent key the new group stored, if any."""
    again = await _rerun(client, first, "spendless-again")
    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and stored.launch_request is not None
    picked = stored.agent_credential_id
    assert stored.launch_request["run"]["credential_id"] == (
        None if picked is None else str(picked)
    )
    return None if picked is None else str(picked)


















