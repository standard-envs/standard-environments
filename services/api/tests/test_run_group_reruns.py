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
from run_groups_api_support import _comparison, _versioned_codex_launch
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_group_void_rerun import _api_trial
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


async def test_run_again_replays_the_launch_over_the_benchmark_now(
    client, session, users
) -> None:
    """Run again submits the stored launch as a new group; a subset runs each task's
    current version, so the new round lines up with the old one by `org/name`."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-first",
    )
    # A private save mints the next version and repoints the benchmark to it.
    edited = Task(
        org=forks[0].org,
        name=forks[0].name,
        version=2,
        digest=_digest(f"edited-{uuid4()}"),
        archive_digest=_digest("edited-archive"),
        contributor_id=OWNER,
        title="Edited",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest=forks[0].forked_from_digest,
    )
    session.add(edited)
    await session.flush()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == forks[0].task_id)
        .values(task_id=edited.task_id, task_digest=edited.digest)
    )
    await session.commit()
    await _finish(session, first)

    again = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-again"},
        headers=as_user(OWNER),
    )
    replayed = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-again"},
        headers=as_user(OWNER),
    )

    assert again.status_code == 202, again.text
    second = again.json()
    assert second["group_id"] != first["group_id"]
    assert [child["task_id"] for child in second["children"]] == [str(edited.task_id)]
    assert second["targets"] == first["targets"]
    assert second["n_attempts"] == first["n_attempts"]
    assert replayed.json()["group_id"] == second["group_id"]


async def test_run_again_lands_on_a_session_that_does_not_autoflush(
    client, session, users
) -> None:
    """Production sessions do not flush before a query (`db/session.py`), so the
    rerun marker has to be written before the route reads it back."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "noflush-first")
    await _finish(session, first)
    session.sync_session.autoflush = False

    again = await _rerun(client, first, "noflush-again")
    replayed = await _rerun(client, first, "noflush-again")

    assert again.status_code == 202, again.text
    assert again.json()["group_id"] != first["group_id"]
    assert replayed.json()["group_id"] == again.json()["group_id"]


async def test_run_again_of_a_whole_benchmark_runs_all_of_it(
    client, session, users
) -> None:
    """A group that ran every member runs every member again, added ones included."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-all")
    added = await _member(session, benchmark_id, forks[0])
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-all-again")

    assert again.status_code == 202, again.text
    assert {child["task_id"] for child in again.json()["children"]} == {
        str(forks[0].task_id),
        str(added.task_id),
    }


async def test_run_again_refuses_a_run_from_before_launches_were_kept(
    client, session, users
) -> None:
    """A group with no stored launch cannot be replayed exactly, so it is refused."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-legacy")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = None
    await session.commit()

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-legacy-again"},
        headers=as_user(OWNER),
    )
    hidden = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-stranger"},
        headers=as_user(STRANGER),
    )

    assert refused.status_code == 409, refused.text
    assert "before runs kept their launch" in refused.json()["detail"]
    assert hidden.status_code == 404
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 1


async def test_run_again_refuses_when_none_of_its_tasks_is_left(
    client, session, users
) -> None:
    """A subset whose every task left the benchmark has nothing to run again."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-gone",
    )
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == forks[0].task_id
        )
    )
    await session.commit()
    await _finish(session, first)

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-gone-again"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "none of the tasks this run ran" in refused.json()["detail"]


async def test_run_again_refuses_a_stored_launch_the_form_no_longer_takes(
    client, session, users
) -> None:
    """A launch stored under an older form is refused, never a server error."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-stale")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = {
        **stored.launch_request,
        "run": {**stored.launch_request["run"], "retired_field": True},
    }
    await session.commit()

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "rerun-stale-again"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "no longer fits the launch form" in refused.json()["detail"]


@pytest.mark.parametrize(
    ("field", "stored_value"),
    [
        ("max_spend_per_run_usd", None),
        ("max_spend_per_run_usd", 25.0),
        # 41 production launches stored a forced continuation (2026-11-12).
        ("continue_until_budget", True),
        ("continue_until_budget", False),
    ],
)
async def test_run_again_takes_a_launch_stored_with_a_retired_field(
    client, session, users, field, stored_value
) -> None:
    """Every launch from 2026-10-06 stored `max_spend_per_run_usd` (null unless set),
    and some a forced continuation; the form dropped both, so Run again reads past."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-spend-limit")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = {
        **stored.launch_request,
        "run": {**stored.launch_request["run"], field: stored_value},
    }
    await session.commit()
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-spend-limit-again")

    assert again.status_code == 202, again.text


async def test_a_subset_that_held_every_member_stays_a_subset(
    client, session, users
) -> None:
    """The launch's own selection mode decides: a subset naming every member then
    reruns those tasks only, not a member added since."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(fork.task_id) for fork in forks]},
        "rerun-every-subset",
    )
    await _member(session, benchmark_id, forks[0])
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-every-subset-again")

    assert again.status_code == 202, again.text
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(fork.task_id) for fork in forks
    ]


async def test_a_retried_rerun_replays_before_members_are_read(
    client, session, users
) -> None:
    """A retry under the same key returns the group the first request made, even
    once the tasks it ran have left the benchmark."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-replay",
    )
    await _finish(session, first)
    again = await _rerun(client, first, "rerun-replay-again")
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == forks[0].task_id
        )
    )
    await session.commit()

    retried = await _rerun(client, first, "rerun-replay-again")

    assert retried.status_code == 202, retried.text
    assert retried.json()["group_id"] == again.json()["group_id"]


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


@pytest.mark.parametrize("refusal", ["unsettled", "wrong_version", "revoked_share"])
async def test_a_refused_own_key_rerun_does_not_prepare_pricing(
    client, api_app, session, users, tmp_path, refusal: str
) -> None:
    """A rerun keeps its eligibility refusal without provider I/O."""
    source, task, _, gateway, account_requests = await _own_key_rerun_source(
        client, api_app, session, tmp_path, shared_task=refusal == "revoked_share"
    )
    body = {"idempotency_key": "refused-own-key-rerun", "scope": "all"}
    reason = "this run is still going"
    if refusal == "wrong_version":
        await _fail(session, (await _jobs(source))[task.task_id])
        await _repoint(session, task)
        body["scope"] = "newer_versions"
        body["newer_task_id"] = str(task.task_id)
        reason = "that task's newer version is not offered by this run"
    if refusal == "revoked_share":
        await _finish(session, source)
        await session.execute(
            sa.delete(TaskShare).where(TaskShare.task_id == task.task_id)
        )
        reason = "the exact task selection is not runnable"
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "acme/alpha")
    )
    await session.commit()
    before = len(account_requests)

    refused = await client.post(
        f"/run-groups/{source['group_id']}/rerun", json=body, headers=as_user(OWNER)
    )

    assert refused.status_code == 409, refused.text
    assert reason in refused.json()["detail"]
    assert (len(account_requests), len(gateway.asked)) == (before, 0)
    assert await session.scalar(sa.select(sa.func.count(RunGroup.group_id))) == 1


async def test_an_own_key_rerun_replays_before_refreshing_a_missing_borrowed_price(
    client, api_app, session, users, tmp_path
) -> None:
    """Replaying an accepted own-key rerun keeps its group and quote."""
    source, _, credential, gateway, _ = await _own_key_rerun_source(
        client, api_app, session, tmp_path
    )
    await _finish(session, source)
    again = await _rerun(client, source, "own-key-rerun-replay")
    assert again.status_code == 202, again.text
    rerun = again.json()
    assert rerun["group_id"] != source["group_id"]
    route = await session.get(JobGatewayRoute, UUID(rerun["children"][0]["job_id"]))
    assert route is not None and route.credential_id == credential.credential_id
    assert route.model == "anthropic/claude-haiku-5-5"
    assert gateway.asked == []
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "acme/alpha")
    )
    await session.commit()

    replayed = await _rerun(client, source, "own-key-rerun-replay")

    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["group_id"] == rerun["group_id"]
    assert gateway.asked == []


async def test_a_filling_own_key_campaign_rerun_prices_before_claiming(
    client, api_app, session, users, fake_catalogs, tmp_path
) -> None:
    """A newer campaign tile gets a fresh quote while its rerun is still held."""
    from test_campaigns_api import _campaign_row
    from test_campaigns_custom_api import _community, _newer_ids, _push_fix, _start

    from ge_api.services.campaign_reconcile import reconcile_campaigns
    from ge_worker.store import fail_pending, held_from_admission

    account_requests = []
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    benchmark_id, _, tasks = await _community(client, session, fake_catalogs, count=3)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    public = _catalog(await database_now(session), "anthropic/claude-haiku-5.5")
    await store_platform_catalog(session, "openrouter", public)
    await session.commit()
    gateway = _Gateway(public)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    run = {
        "targets": [
            {"harness": "codex", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
        "sandbox": {"provider": "docker"},
    }
    started = await _start(client, benchmark_id, run, last=0)
    job = await session.scalar(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(
            RunGroupAttemptExecution.group_id == UUID(started["group_id"]),
            held_from_admission(),
        )
    )
    assert job is not None and job.status is RunStatus.PENDING
    await fail_pending(
        session,
        job,
        error="runner image preparation failed",
        failure_reason="runner_image_preparation_failed",
        failure_retryable=False,
    )
    await session.commit()
    await reconcile_campaigns(session)
    fixed = await _push_fix(client, session, tmp_path, tasks[0])
    assert (await _campaign_row(session, started)).status == "filling"
    assert await _newer_ids(client, started["group_id"]) == [str(fixed)]
    gateway.catalog = _catalog(
        await database_now(session), "anthropic/claude-haiku-5.5", price="0.000011"
    )
    before = len(gateway.asked), len(account_requests)
    url = f"/run-groups/{started['group_id']}/rerun"
    body = {"idempotency_key": "held-own-key-rerun", "scope": "newer_versions"}

    with statement_log(session) as statements:
        rerun = await client.post(url, json=body, headers=as_user(OWNER))
    replay = await client.post(url, json=body, headers=as_user(OWNER))

    assert rerun.status_code == replay.status_code == 202, (rerun.text, replay.text)
    assert rerun.json()["group_id"] == replay.json()["group_id"]
    assert (len(gateway.asked), len(account_requests)) == (before[0] + 1, before[1] + 1)
    sql = [statement.lower().lstrip() for statement in statements]
    refresh = next(
        i
        for i, s in enumerate(sql)
        if s.startswith(("insert into platform_catalogs", "update platform_catalogs"))
    )
    claim = next(
        i for i, s in enumerate(sql) if s.startswith("insert into campaign_tasks")
    )
    assert refresh < claim
    [child] = rerun.json()["children"]
    assert child["task_id"] == str(fixed)
    route = await session.get(JobGatewayRoute, UUID(child["job_id"]))
    assert route is not None and route.input_cost_per_token == 0.000011
    assert (await _campaign_row(session, started)).status == "filling"


async def test_a_comparison_rerun_primes_a_later_own_key_sibling_before_locking(
    client, api_app, session, users, tmp_path
) -> None:
    """A later paid sibling refreshes once before the rerun lock and writes; both
    siblings land together and a repeat key returns them without more work."""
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
    public = _catalog(now, "anthropic/claude-haiku-5.5", price="0.000007")
    await store_platform_catalog(session, "openrouter", public)
    events: list[str] = []
    held: list[bool] = []

    class _Watching(_Gateway):
        """Record the public refresh among the real rerun's SQL boundaries."""

        async def list_models(self, credential, freshness):
            """Record the request's transaction state before returning its quote."""
            events.append("public")
            held.append(session.in_transaction())
            return await super().list_models(credential, freshness)

    gateway = _Watching(public)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    created = await client.post(
        "/run-groups/comparisons",
        json={
            "custom_benchmark_id": str(benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": "own-key-compared-source",
            "runs": [
                {"agents": ["nop"], "sandbox": {"provider": "docker"}},
                {
                    "targets": [
                        {
                            "harness": "codex",
                            "provider_model_id": "anthropic/claude-haiku-5-5",
                        }
                    ],
                    "credential_id": str(credential.credential_id),
                    "gateway": "litellm",
                    "harness_versions": {"codex": "0.156.1"},
                    "sandbox": {"provider": "docker"},
                },
            ],
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text
    source = created.json()
    for sibling in source["groups"]:
        await _finish(session, sibling)
    assert gateway.asked == []
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "acme/alpha")
    )
    await session.commit()

    def boundary(connection, cursor, statement, parameters, context, many) -> None:
        """Record the actual rerun advisory lock and group/job insert boundaries."""
        if "pg_advisory_xact_lock" in statement and "run-group-rerun" in str(
            parameters
        ):
            events.append("lock")
        if statement.startswith(
            ("INSERT INTO run_groups", "INSERT INTO job_submissions")
        ):
            events.append("write")

    bind = session.sync_session.get_bind()
    sa.event.listen(bind, "before_cursor_execute", boundary)
    try:
        again = await _rerun(client, source["groups"][1], "own-key-compared-again")
    finally:
        sa.event.remove(bind, "before_cursor_execute", boundary)

    assert again.status_code == 202, again.text
    comparison_id = UUID(again.json()["comparison_id"])
    siblings = list(
        await session.scalars(
            sa.select(RunGroup).where(RunGroup.comparison_id == comparison_id)
        )
    )
    assert len(siblings) == 2
    assert {str(group.group_id) for group in siblings}.isdisjoint(
        group["group_id"] for group in source["groups"]
    )
    assert all(
        group.launch_request["rerun_of"] == source["comparison_id"]
        for group in siblings
    )
    route = await session.get(
        JobGatewayRoute, UUID(again.json()["children"][0]["job_id"])
    )
    assert route is not None and route.credential_id == credential.credential_id
    assert route.input_cost_per_token == 0.000007
    assert len(gateway.asked) == 1 and held == [False]
    assert events.index("public") < events.index("lock") < events.index("write")
    before = await session.scalar(sa.select(sa.func.count()).select_from(RunGroup))

    replayed = await _rerun(client, source["groups"][1], "own-key-compared-again")

    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["group_id"] == again.json()["group_id"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(RunGroup)) == before
    )
    assert len(gateway.asked) == 1


async def test_run_again_waits_for_every_task_to_finish(client, session, users) -> None:
    """A run with a task still going is refused, so no paid work starts twice."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-running")

    refused = await _rerun(client, first, "rerun-running-again")

    assert refused.status_code == 409, refused.text
    assert "still going" in refused.json()["detail"]


async def test_only_the_submitter_reruns_a_run_with_stored_credentials(
    client, session, users
) -> None:
    """An admin may read another user's run, but its stored credentials are the
    submitter's, so the admin's Run again is refused with the reason."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-credentialed")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    stored.launch_request = {
        **stored.launch_request,
        "run": {**stored.launch_request["run"], "credential_id": str(uuid4())},
    }
    await session.commit()
    await _finish(session, first)

    refused = await _rerun(client, first, "rerun-admin", user=ADMIN)

    assert refused.status_code == 403, refused.text
    assert "only they can run it again" in refused.json()["detail"]


async def test_only_the_submitter_reruns_a_run_given_a_credential_it_did_not_name(
    client, session, users
) -> None:
    """A launch that names no credential may still be given one, recorded on the
    group; that is the submitter's too, so an admin's Run again is refused."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-implicit")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None
    stored.judge_credential_id = uuid4()
    await session.commit()
    await _finish(session, first)

    refused = await _rerun(client, first, "rerun-implicit-admin", user=ADMIN)
    own = await _rerun(client, first, "rerun-implicit-own")

    assert refused.status_code == 403, refused.text
    assert "only they can run it again" in refused.json()["detail"]
    assert own.status_code == 202, own.text


async def test_a_rerun_key_names_one_rerun_of_one_run(client, session, users) -> None:
    """A key replays only the rerun of the run it was sent for: on another run it
    reruns that run, and it never answers with a first launch that used the key."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "shared-key",
    )
    second = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[1].task_id)]},
        "rerun-key-second",
    )
    await _finish(session, first)
    await _finish(session, second)

    of_first = await _rerun(client, first, "shared-key")
    of_second = await _rerun(client, second, "shared-key")
    replayed = await _rerun(client, second, "shared-key")

    assert of_first.status_code == 202 and of_second.status_code == 202
    ids = {first["group_id"], of_first.json()["group_id"], of_second.json()["group_id"]}
    assert len(ids) == 3
    assert [child["task_id"] for child in of_second.json()["children"]] == [
        str(forks[1].task_id)
    ]
    assert replayed.json()["group_id"] == of_second.json()["group_id"]


async def test_a_blank_rerun_key_is_refused(client, session, users) -> None:
    """A key of only whitespace is a validation error, as on every launch form."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-blank")
    await _finish(session, first)

    refused = await _rerun(client, first, " ")

    assert refused.status_code == 422, refused.text
    assert "must not be blank" in refused.text


async def test_run_again_waits_for_the_automatic_retry_decision(
    client, session, users
) -> None:
    """A failed task the scheduler may still replace is not finished: Run again waits
    for its decision, so the replacement and a rerun never both run."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-undecided")
    [job_id] = (await _jobs(first)).values()
    source = await session.get(JobSubmission, job_id)
    assert source is not None
    source.status = source.terminal_status = RunStatus.FAILED
    source.failure_stage, source.failure_reason = "agent", "runner_transport"
    source.failure_retryable = True
    await session.commit()

    undecided = await _rerun(client, first, "rerun-undecided-1")
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == UUID(first["group_id"]))
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    decided = await _rerun(client, first, "rerun-undecided-2")

    assert undecided.status_code == 409, undecided.text
    assert "may yet retry a failed task" in undecided.json()["detail"]
    assert decided.status_code == 202, decided.text


async def test_a_subset_rerun_keeps_one_member_per_task_it_ran(
    client, session, users
) -> None:
    """A benchmark may hold two versions of one name: a subset that ran one of them
    reruns that one, and never widens to the other."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    await _member(session, benchmark_id, forks[0], version=2)
    await session.commit()
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "rerun-one-version",
    )
    await _finish(session, first)

    again = await _rerun(client, first, "rerun-one-version-again")

    assert again.status_code == 202, again.text
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(forks[0].task_id)
    ]


async def test_run_again_waits_for_results_to_be_ingested(
    client, session, users
) -> None:
    """The runner's terminal status lands before the results are read in: until the
    job's own status is final the run is still going and is not rerun."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    group = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-ingesting")
    [job_id] = (await _jobs(group)).values()
    source = await session.get(JobSubmission, job_id)
    assert source is not None
    source.status, source.terminal_status = RunStatus.RUNNING, RunStatus.SUCCEEDED
    await session.commit()

    early = await _rerun(client, group, "rerun-ingesting-again")

    assert early.status_code == 409, early.text
    assert "still going" in early.json()["detail"]


async def test_only_the_submitter_reruns_a_run_of_their_task_drafts(
    client, session, users
) -> None:
    """A launch that ran task drafts ran its submitter's own: an admin's Run again is
    refused with the reason, not by the launch failing later."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "rerun-drafts")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    draft = {"draft_id": str(uuid4()), "expected_revision_id": str(uuid4())}
    stored.launch_request = {
        **stored.launch_request,
        "run": {
            **stored.launch_request["run"],
            "task_drafts": {str(forks[0].task_id): draft},
        },
    }
    await session.commit()
    await _finish(session, first)

    refused = await _rerun(client, first, "rerun-drafts-admin", user=ADMIN)

    assert refused.status_code == 403, refused.text
    assert "task drafts, so only they can run it again" in refused.json()["detail"]


async def test_a_subset_rerun_leaves_out_a_version_that_left_beside_one_it_also_ran(
    client, session, users
) -> None:
    """A subset that ran two versions of one name, one of which has since left, runs
    the one still there once: the version that left has no member to stand for it."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    second = await _member(session, benchmark_id, forks[0], version=2)
    await session.commit()
    first = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id), str(second.task_id)]},
        "rerun-two-versions",
    )
    await _finish(session, first)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == forks[0].task_id
        )
    )
    await session.commit()

    again = await _rerun(client, first, "rerun-two-versions-again")

    assert again.status_code == 202, again.text
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(second.task_id)
    ]


async def test_a_first_launch_under_a_reruns_key_is_never_answered_as_the_rerun(
    client, session, users
) -> None:
    """A first launch may sit under the key a rerun is stored under: Run again replays
    only a group marked as that source's rerun, and no caller can write the mark."""
    from ge_api.services.run_group_reruns import _rerun_key

    benchmark_id, forks = await _custom_benchmark(session, count=2)
    source = await _launch(
        client,
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[0].task_id)]},
        "source",
    )
    crafted = _request(
        benchmark_id,
        {"mode": "subset", "task_ids": [str(forks[1].task_id)]},
        _rerun_key(UUID(source["group_id"]), "again"),
    )
    unrelated = await client.post("/run-groups", json=crafted, headers=as_user(OWNER))
    marked = await client.post(
        "/run-groups",
        json={**crafted, "idempotency_key": "marked", "rerun_of": source["group_id"]},
        headers=as_user(OWNER),
    )
    await _finish(session, source)

    again = await _rerun(client, source, "again")
    genuine = await _rerun(client, source, "another")
    replayed = await _rerun(client, source, "another")

    assert unrelated.status_code == 202, unrelated.text
    assert marked.status_code == 422
    # The key is taken by a different launch, which is said, never passed off as done.
    assert again.status_code == 409, again.text
    assert genuine.status_code == 202, genuine.text
    assert replayed.json()["group_id"] == genuine.json()["group_id"]
    assert replayed.json()["group_id"] != unrelated.json()["group_id"]


async def test_a_first_launch_with_a_reruns_key_and_launch_is_not_the_rerun_either(
    client, session, users
) -> None:
    """A first launch under a rerun's stored key that also repeats its launch exactly
    is what the submit step would replay; Run again refuses it as a used key (409)."""
    from ge_api.services.run_group_reruns import _rerun_key

    benchmark_id, forks = await _custom_benchmark(session, count=1)
    selection = {"mode": "subset", "task_ids": [str(forks[0].task_id)]}
    source = await _launch(client, benchmark_id, selection, "source")
    twin = await _launch(
        client, benchmark_id, selection, _rerun_key(UUID(source["group_id"]), "again")
    )
    await _finish(session, source)
    await _finish(session, twin)

    again = await _rerun(client, source, "again")
    genuine = await _rerun(client, source, "another")

    assert again.status_code == 409, again.text
    assert "already used for another launch" in again.json()["detail"]
    assert genuine.status_code == 202, genuine.text
    assert genuine.json()["group_id"] not in {source["group_id"], twin["group_id"]}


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


async def test_use_latest_version_reruns_only_failed_tasks_the_benchmark_moved(
    client, session, users
) -> None:
    """A failed task whose benchmark moved to its fix reruns on the fix in a new run
    linked to the old one; a scored, an unmoved and an undecided failure stay out."""
    benchmark_id, forks = await _custom_benchmark(session, count=4)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-first")
    jobs = await _jobs(first)
    await _finish(session, first)
    await _fail(session, jobs[forks[0].task_id])
    await _fail(session, jobs[forks[2].task_id])
    await _fail(session, jobs[forks[3].task_id], decided=False)
    fixed = await _repoint(session, forks[0])
    await _repoint(session, forks[1])  # scored before its fix
    await _repoint(session, forks[3])  # the scheduler may still retry it

    before = await _newer_ids(client, first)
    again = await _use_latest(client, first, "latest-again")
    after = await _newer_ids(client, first)

    assert before == [str(fixed.task_id)]  # two attempts, one task
    assert again.status_code == 202, again.text
    assert again.json()["group_id"] != first["group_id"]
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(fixed.task_id)
    ]
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and stored.launch_request is not None
    assert stored.launch_request["rerun_of"] == first["group_id"]
    assert after == []


async def test_a_trial_gets_no_offer_when_only_another_family_moved(
    client, session, users
) -> None:
    """Another failed family's newer version is not this trial's action."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "trial-other-moved")
    await _finish(session, first)
    jobs = await _jobs(first)
    await _fail(session, jobs[forks[0].task_id])
    await _fail(session, jobs[forks[1].task_id])  # the other family is eligible
    session.add(Job(job_id=jobs[forks[0].task_id], harbor_payload={}, n_total_trials=1))
    trial = _api_trial(jobs[forks[0].task_id], forks[0], 0, void=False)
    session.add(trial)
    await session.commit()
    await _repoint(session, forks[1])  # only the other family moved

    detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))

    assert detail.status_code == 200, detail.text
    assert detail.json()["latest_version_rerun"] is None


async def test_a_submitter_who_cannot_read_the_group_gets_no_trial_rerun_offer(
    client, session, users, monkeypatch
) -> None:
    """The offer exists for the submitter until the group read itself is refused."""
    first, forks = await _lab_run(client, session, count=1)
    job_id = (await _jobs(first))[forks[0].task_id]
    session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
    trial = _api_trial(job_id, forks[0], 0, void=False)
    trial.submitted_by = LAB
    session.add(trial)
    await session.commit()
    fixed = await _repoint(session, forks[0])
    _share_with_lab(session, fixed)
    await session.commit()

    allowed = await client.get(f"/trials/{trial.trial_id}", headers=as_user(LAB))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["latest_version_rerun"] is not None
    owner = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
    assert owner.status_code == 200, owner.text
    assert owner.json()["latest_version_rerun"] is None
    monkeypatch.setattr(
        "ge_api.services.trial_projection.can_read_run_group",
        lambda group, principal: False,
    )
    refused = await client.get(f"/trials/{trial.trial_id}", headers=as_user(LAB))
    assert refused.status_code == 200, refused.text
    assert refused.json()["latest_version_rerun"] is None


async def test_no_agent_output_trial_offers_its_groups_newer_runnable_versions(
    client, session, users
) -> None:
    """The trial page offers the one newer task its own failed family has; the POST
    runs exactly that task, and a stale or unrelated id is refused."""
    benchmark_id, forks = await _custom_benchmark(session, count=3)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "trial-latest")
    await _finish(session, first)
    jobs = await _jobs(first)
    await _fail(session, jobs[forks[0].task_id])
    await _fail(session, jobs[forks[1].task_id])
    session.add(Job(job_id=jobs[forks[0].task_id], harbor_payload={}, n_total_trials=1))
    trial = _api_trial(jobs[forks[0].task_id], forks[0], 0, void=False)
    # The build failure leaves a recorded agent failure, which refuses a regrade
    # on its own; the rerun offer must not depend on that refusal.
    trial.harbor_payload = {
        "_ge_evidence_authority": "batch_attested",
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "phase": "agent",
            "code": "task_image_build_failed",
            "message": "docker buildx failed",
            "retryable": False,
        },
    }
    session.add(trial)
    # The paired case: a recorded agent result in the same eligible group keeps
    # no rerun offer, so removing the no-output gate would fail this assertion.
    session.add(Job(job_id=jobs[forks[1].task_id], harbor_payload={}, n_total_trials=1))
    recorded = _api_trial(jobs[forks[1].task_id], forks[1], 1, void=False)
    recorded.harbor_payload = {
        "agent_result": {"completed": True},
        "_ge_evidence_authority": "batch_attested",
    }
    session.add(recorded)
    await session.commit()
    fixed = await _repoint(session, forks[0])
    await _repoint(session, forks[1])  # another family moved, which this page omits

    detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retry_reason"] == (
        "source agent failed; rerun the agent"
    )
    recorded_detail = await client.get(
        f"/trials/{recorded.trial_id}", headers=as_user(OWNER)
    )
    assert recorded_detail.status_code == 200, recorded_detail.text
    assert recorded_detail.json()["latest_version_rerun"] is None
    offer = detail.json()["latest_version_rerun"]
    assert offer == {
        "group_id": first["group_id"],
        "task_id": str(fixed.task_id),
        "version": 2,
    }

    for target in (str(forks[0].task_id), str(uuid4())):
        refused = await client.post(
            f"/run-groups/{first['group_id']}/rerun",
            json={
                "idempotency_key": f"trial-latest-refused-{target}",
                "scope": "newer_versions",
                "newer_task_id": target,
            },
            headers=as_user(OWNER),
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == (
            "that task's newer version is not offered by this run"
        )
    wrong_scope = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "trial-latest-all", "newer_task_id": offer["task_id"]},
        headers=as_user(OWNER),
    )
    assert wrong_scope.status_code == 409, wrong_scope.text
    assert "filters Use latest version" in wrong_scope.json()["detail"]

    latest = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={
            "idempotency_key": "trial-latest-one",
            "scope": "newer_versions",
            "newer_task_id": offer["task_id"],
        },
        headers=as_user(OWNER),
    )

    assert latest.status_code == 202, latest.text
    assert [child["task_id"] for child in latest.json()["children"]] == [
        offer["task_id"]
    ]
    assert latest.json()["group_id"] != first["group_id"]
    held = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={
            "idempotency_key": "trial-latest-held",
            "scope": "newer_versions",
            "newer_task_id": offer["task_id"],
        },
        headers=as_user(OWNER),
    )
    assert held.status_code == 409, held.text
    after = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
    assert after.json()["latest_version_rerun"] is None


async def test_use_latest_version_replays_its_key_apart_from_run_again(
    client, session, users
) -> None:
    """One key replays one Use latest version, and the same key sent to Run again is
    a second launch, never an answer with the other action's run."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-keys")
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    await _repoint(session, forks[0])

    latest = await _use_latest(client, first, "shared")
    replayed = await _use_latest(client, first, "shared")
    again = await _rerun(client, first, "shared")

    assert latest.status_code == 202, latest.text
    assert replayed.json()["group_id"] == latest.json()["group_id"]
    assert again.status_code == 202, again.text
    assert again.json()["group_id"] not in {
        first["group_id"],
        latest.json()["group_id"],
    }
    assert len(again.json()["children"]) == 2


async def test_use_latest_version_runs_one_launch_at_a_time_in_member_order(
    client, session, users, monkeypatch
) -> None:
    """More moved tasks than one launch holds run in member order, a launch's worth
    per press: the next press runs the rest, since a rerun holds the first."""
    monkeypatch.setattr("ge_api.services.run_group_reruns.RUN_GROUP_SUBSET_LIMIT", 1)
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-batch")
    jobs = await _jobs(first)
    await _finish(session, first)
    await _fail(session, jobs[forks[0].task_id])
    await _fail(session, jobs[forks[1].task_id])
    fixed = [await _repoint(session, fork) for fork in forks]

    moved = await _newer_ids(client, first)
    batch = await _use_latest(client, first, "latest-batch-1")
    left = await _newer_ids(client, first)
    rest = await _use_latest(client, first, "latest-batch-2")

    assert moved == [str(task.task_id) for task in fixed]
    assert left == [str(fixed[1].task_id)]

    assert batch.status_code == 202, batch.text
    assert [child["task_id"] for child in batch.json()["children"]] == [
        str(fixed[0].task_id)
    ]
    assert rest.status_code == 202, rest.text
    assert [child["task_id"] for child in rest.json()["children"]] == [
        str(fixed[1].task_id)
    ]


async def test_use_latest_version_of_a_run_of_task_drafts_runs_the_published_version(
    client, session, users
) -> None:
    """A run that ran a task draft reruns the benchmark's newer version, not the
    draft: the draft names the old task, which this rerun does not select."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-drafts")
    stored = await session.get(RunGroup, UUID(first["group_id"]))
    assert stored is not None and stored.launch_request is not None
    draft = {"draft_id": str(uuid4()), "expected_revision_id": str(uuid4())}
    stored.launch_request = {
        **stored.launch_request,
        "run": {
            **stored.launch_request["run"],
            "task_drafts": {str(forks[0].task_id): draft},
        },
    }
    await session.commit()
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])

    latest = await _use_latest(client, first, "latest-drafts-again")

    assert latest.status_code == 202, latest.text
    assert [child["task_id"] for child in latest.json()["children"]] == [
        str(fixed.task_id)
    ]
    rerun = await session.get(RunGroup, UUID(latest.json()["group_id"]))
    assert rerun is not None and rerun.launch_request is not None
    assert rerun.launch_request["run"]["task_drafts"] == {}


async def test_run_again_holding_the_newer_version_stops_the_offer(
    client, session, users
) -> None:
    """Run again over the benchmark now runs the failed task's newer version, so the
    old run stops offering Use latest version for it."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-run-again")
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])
    offered = await _newer_ids(client, first)

    again = await _rerun(client, first, "latest-run-again-rerun")

    assert offered == [str(fixed.task_id)]
    assert again.status_code == 202, again.text
    assert [child["task_id"] for child in again.json()["children"]] == [
        str(fixed.task_id)
    ]
    assert await _newer_ids(client, first) == []


@pytest.mark.parametrize("ending", ["failed", "cancelled"])
async def test_a_rerun_that_failed_or_was_cancelled_still_holds_the_version(
    client, session, users, ending: str
) -> None:
    """A rerun that failed or was cancelled still holds the newer version, so the old
    run offers it no more and is retried from that rerun instead."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, f"held-{ending}")
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])

    latest = await _use_latest(client, first, f"held-{ending}-press")
    assert latest.status_code == 202, latest.text
    rerun = latest.json()
    if ending == "failed":
        await _fail(session, (await _jobs(rerun))[fixed.task_id])
    else:
        stopped = await client.post(
            f"/run-groups/{rerun['group_id']}/cancel", headers=as_user(OWNER)
        )
        assert stopped.status_code == 202, stopped.text
    offered = await _newer_ids(client, first)
    again = await _use_latest(client, first, f"held-{ending}-again")

    assert offered == []
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == (
        "no failed task of this run has a newer version in its benchmark"
    )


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


async def test_use_latest_version_refuses_a_run_with_nothing_to_move(
    client, session, users
) -> None:
    """A failed task its benchmark still holds as it ran has no newer version, so
    there is nothing to rerun and nothing is launched."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-none")
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])

    refused = await _use_latest(client, first, "latest-none-again")

    assert await _newer_ids(client, first) == []
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "no failed task of this run has a newer version in its benchmark"
    )
    assert (await session.scalar(sa.select(sa.func.count()).select_from(RunGroup))) == 1


async def test_an_admin_reruns_another_users_run_that_bound_nothing_of_theirs(
    client, session, users
) -> None:
    """A run with no stored credential and no task draft is an admin's to run again:
    the rerun is a new group, submitted by the admin."""
    benchmark_id, _forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "admin-rerun")
    await _finish(session, first)

    again = await _rerun(client, first, "admin-rerun-again", user=ADMIN)

    assert again.status_code == 202, again.text
    assert again.json()["group_id"] != first["group_id"]
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and stored.submitted_by == ADMIN


async def test_a_compared_run_offers_no_use_latest_version(
    client, session, users
) -> None:
    """A compared run moves to newer versions with its siblings, so its retry state
    names no newer task and a direct call is still refused."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    siblings = [
        await _launch(client, benchmark_id, {"mode": "all"}, f"latest-compared:{i}")
        for i in range(2)
    ]
    comparison_id = uuid4()
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id.in_([UUID(group["group_id"]) for group in siblings]))
        .values(comparison_id=comparison_id)
    )
    await session.commit()
    first = siblings[0]
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    await _repoint(session, forks[0])

    refused = await _use_latest(client, first, "latest-compared-again")

    assert await _newer_ids(client, first) == []
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "a compared run moves to newer versions with its siblings; use Run again"
    )


async def test_a_submitter_who_lost_edit_access_is_offered_no_newer_version(
    client, session, users
) -> None:
    """A collaborator launched with an Edit grant; once it is only View, a launch on
    the benchmark is refused, so the run names none of its newer members."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    share = CustomBenchmarkShare(
        benchmark_id=benchmark_id, user_id=STRANGER, can_edit=True, granted_by=OWNER
    )
    session.add(share)
    await session.commit()
    launched = await client.post(
        "/run-groups",
        json=_request(benchmark_id, {"mode": "all"}, "latest-collaborator"),
        headers=as_user(STRANGER),
    )
    assert launched.status_code == 202, launched.text
    first = launched.json()
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])
    offered = await _newer_ids(client, first, STRANGER)

    share.can_edit = False
    await session.commit()

    assert offered == [str(fixed.task_id)]
    assert await _newer_ids(client, first, STRANGER) == []


async def test_a_failure_the_run_cancel_let_finish_offers_no_newer_version(
    client, session, users
) -> None:
    """A task already running when its run was cancelled finishes unstamped; the cancel
    stopped it, so it offers no newer version and Use latest version is refused."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-cancelled")
    job_id = (await _jobs(first))[forks[0].task_id]
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    # Launched: harbor_process writes its pid, so the cancel lets it finish.
    job.status = RunStatus.RUNNING
    job.external_ref = "48213"
    await session.commit()
    cancelled = await client.post(
        f"/run-groups/{first['group_id']}/cancel", headers=as_user(OWNER)
    )
    await session.refresh(job)
    await _fail(session, job_id)
    await _repoint(session, forks[0])

    offered = await _newer_ids(client, first)
    refused = await _use_latest(client, first, "latest-cancelled-press")

    assert cancelled.status_code == 202, cancelled.text
    assert job.cancel_requested_at is None
    assert offered == []
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "no failed task of this run has a newer version in its benchmark"
    )


async def test_retry_failed_reads_more_void_slots_than_asyncpg_binds(
    client, session, users
) -> None:
    """Retry failed's newer-version read binds its void slots as one array, so more of
    them than asyncpg's 32767 parameters still find the group's failed slot."""
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "retry-binds")
    [(task_id, job_id)] = (await _jobs(first)).items()
    await _fail(session, job_id)
    group = await session.get(RunGroup, UUID(first["group_id"]))
    task = await session.get(Task, task_id)
    assert group is not None and task is not None
    void_pairs = {uuid4(): uuid4() for _ in range(32_768)}

    settled = await settled_failed_or_void_tasks(session, group, void_pairs)

    # One row per failed slot, and the launch runs both its attempts in that one job.
    assert set(settled) == {(task.org, task.name, task.version)}


async def test_retry_state_and_retry_failed_bind_as_many_parameters_at_any_size(
    client, session, users
) -> None:
    """Retry-state and Retry failed bind each job and slot list as one array, so a group
    of three failed slots binds no more parameters per statement than a group of one."""

    async def binds(count: int, key: str) -> dict[str, int]:
        """The most parameters each statement bound while retry-state and then Retry
        failed ran on a group of *count* failed slots."""
        benchmark_id, _ = await _custom_benchmark(session, count=count)
        group = await _launch(client, benchmark_id, {"mode": "all"}, key)
        for job_id in (await _jobs(group)).values():
            await _fail(session, job_id)
        # The launch runs both attempts of each task in its one job, so two slots each.
        slots = 2 * count
        with statement_binds(session) as bound:
            state = await client.get(
                f"/run-groups/{group['group_id']}/retry-state", headers=as_user(OWNER)
            )
            retried = await client.post(
                f"/run-groups/{group['group_id']}/retry",
                json={"idempotency_key": f"{key}-retry", "max_replacements": slots},
                headers=as_user(OWNER),
            )
        assert state.status_code == 200 and state.json()["retryable_count"] == slots
        assert retried.status_code == 202 and retried.json()["created_count"] == slots
        return bound

    one = await binds(1, "retry-binds-one")
    three = await binds(3, "retry-binds-three")

    # An expanding IN binds one parameter per id, so the larger group would bind more.
    assert {sql: n for sql, n in three.items() if n != one.get(sql)} == {}


async def test_a_reopened_run_offers_a_rerun_that_failed_after_the_reopen(
    client, session, users
) -> None:
    """Retrying a cancelled run reopens it; a rerun that then fails is a failure and is
    offered its newer version, while a failure the cancel stamped before is not."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-reopened")
    for job_id in (await _jobs(first)).values():
        await _fail(session, job_id)
    cancelled = await client.post(
        f"/run-groups/{first['group_id']}/cancel", headers=as_user(OWNER)
    )
    retried = await client.post(
        f"/run-groups/{first['group_id']}/retry",
        json={"idempotency_key": "latest-reopen", "max_replacements": 2},
        headers=as_user(OWNER),
    )
    assert retried.status_code == 202, retried.text
    replacements = [UUID(job_id) for job_id in retried.json()["replacement_job_ids"]]
    [rerun_task] = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.task_id).where(
                RunGroupAttemptExecution.job_id.in_(replacements)
            )
        )
    )
    for replacement in replacements:
        await _fail(session, replacement)
    fixed = {fork.task_id: await _repoint(session, fork) for fork in forks}
    group = await session.get(RunGroup, UUID(first["group_id"]))
    await session.refresh(group)
    [kept] = [
        job_id
        for task_id, job_id in (await _jobs(first)).items()
        if task_id != rerun_task
    ]
    kept_job = await session.get(JobSubmission, kept)
    await session.refresh(kept_job)

    offered = await _newer_ids(client, first)
    latest = await _use_latest(client, first, "latest-reopened-press")

    assert cancelled.status_code == 202, cancelled.text
    assert group is not None and group.cancel_requested_at is None
    assert group.reopened_at is not None
    assert kept_job is not None and kept_job.cancel_requested_at is not None
    assert kept_job.cancel_requested_at <= group.reopened_at
    assert offered == [str(fixed[rerun_task].task_id)]
    assert latest.status_code == 202, latest.text
    assert [child["task_id"] for child in latest.json()["children"]] == offered


@pytest.mark.parametrize(
    ("stored", "submitter_offered"),
    [("credential", True), ("drafts", True), ("missing", False)],
)
async def test_use_latest_version_is_offered_only_where_run_again_would_launch(
    client, session, users, stored, submitter_offered
) -> None:
    """Run again refuses a run with no stored launch, and an admin a run that bound its
    submitter's credentials or drafts; retry state offers those callers nothing."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, f"latest-{stored}")
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])
    group = await session.get(RunGroup, UUID(first["group_id"]))
    assert group is not None and group.launch_request is not None
    run = group.launch_request["run"]
    if stored == "credential":
        group.launch_request = {
            **group.launch_request,
            "run": {**run, "credential_id": str(uuid4())},
        }
    elif stored == "drafts":
        draft = {"draft_id": str(uuid4()), "expected_revision_id": str(uuid4())}
        group.launch_request = {
            **group.launch_request,
            "run": {**run, "task_drafts": {str(forks[0].task_id): draft}},
        }
    else:
        group.launch_request = None
    await session.commit()

    admin = await _newer_ids(client, first, ADMIN)
    submitter = await _newer_ids(client, first, OWNER)

    assert admin == []
    assert submitter == ([str(fixed.task_id)] if submitter_offered else [])


async def test_an_archived_benchmark_offers_no_newer_version_and_keeps_its_state(
    client, session, users
) -> None:
    """Archiving refuses new runs on the benchmark, so the run's retry state still
    answers, unchanged but for offering neither Run again nor a newer member."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-archived")
    await _finish(session, first)
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])
    path = f"/run-groups/{first['group_id']}/retry-state"
    before = (await client.get(path, headers=as_user(OWNER))).json()

    archived = await client.post(
        f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(OWNER)
    )
    after = await client.get(path, headers=as_user(OWNER))

    assert archived.status_code == 200, archived.text
    assert before["newer_version_task_ids"] == [str(fixed.task_id)]
    assert before["can_run_again"] is True
    assert after.status_code == 200, after.text
    assert after.json() == {
        **before,
        "can_run_again": False,
        "newer_version_task_ids": [],
    }


@pytest.mark.parametrize(
    "code", [VERIFIER_NOT_SCORED, GRADER_EXCEPTION, TASK_IMAGE_BUILD_FAILED]
)
async def test_use_latest_version_leaves_a_slot_regrade_grades_on_the_fix(
    client, session, users, code: str
) -> None:
    """A failed slot whose agent kept its answer, whatever its grader recorded, or whose
    trial a regrade graded, is Regrade's; one with no agent output, or whose fix adds
    steps, reruns."""
    benchmark_id, forks = await _custom_benchmark(session, count=4)
    # One attempt, so each job ran for one slot, the only shape Regrade grades.
    first = await _launch(
        client, benchmark_id, {"mode": "all"}, "latest-regradable", n_attempts=1
    )
    await _finish(session, first)
    jobs = await _jobs(first)
    trials = []
    for index, fork in enumerate(forks):
        job_id = jobs[fork.task_id]
        await _fail(session, job_id)
        job = await session.get(JobSubmission, job_id)
        job.failure_stage, job.failure_reason = "grader", code
        session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
        trial = _api_trial(job_id, fork, index, void=False)
        trial.harbor_payload = {
            **trial.harbor_payload,
            ATTEMPT_OUTCOME_KEY: "failed",
            ATTEMPT_FAILURE_KEY: {
                "phase": "verifier",
                "code": code,
                "message": "[verifier] NOT SCORED",
                "retryable": True,
            },
            **({"agent_result": {"n_input_tokens": 9}} if index != 1 else {}),
        }
        session.add(trial)
        trials.append(trial)
        if index in (0, 3):  # the worker-local run tree a regrade reads
            job.output_dir = f"/srv/ge/runs/{job_id}/jobs/{job_id}"
            session.add(
                JobProviderPhase(
                    job_id=job_id,
                    phase=LOCAL_SHIP_PHASE,
                    provider=job.environment,
                    external_job_name=str(job_id),
                    output_digest=_digest(f"run-tree-{job_id}"),
                )
            )
            # The launch cached this job's empty phases; the API reads via this session.
            session.expire(job, ["provider_phases"])
    await session.flush()
    # The third slot kept no tree, but a trial-page regrade graded it before that.
    regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=forks[2].task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=trials[2].trial_id,
    )
    session.add(regrade)
    await session.flush()
    session.add(Job(job_id=regrade.job_id, harbor_payload={}, n_total_trials=1))
    graded = _api_trial(regrade.job_id, forks[2], 5, void=False)
    session.add(graded)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=graded.trial_id,
            dimension="reward",
            value=1.0,
            status=RewardStatus.SCORED,
        )
    )
    await session.commit()
    moved = [await _repoint(session, fork) for fork in forks]
    # The ingest's runtime index: the fourth fix declares steps its run never had.
    for task, steps in zip(moved, (False, False, False, True), strict=True):
        task.runtime_has_explicit_steps = steps
    await session.commit()
    rerun = sorted(str(moved[index].task_id) for index in (1, 3))

    offered = await _newer_ids(client, first)
    latest = await _use_latest(client, first, "latest-regradable-again")

    assert sorted(offered) == rerun
    assert latest.status_code == 202, latest.text
    assert sorted(child["task_id"] for child in latest.json()["children"]) == rerun


@pytest.mark.parametrize("refusal", ["recorded_steps", "unknown_index", "refused"])
async def test_use_latest_version_reruns_a_kept_answer_regrade_refuses_on_the_fix(
    client, session, users, refusal: str
) -> None:
    """A kept answer Regrade would refuse on the fix (a record that ran steps, a fix of
    unknown steps, or Harbor's refusal recorded on it) reruns; its twin does not."""
    from ge_api.db.tables.jobs import REPLACE_GRADING
    from ge_core.harbor.pin import running_harbor_commit
    from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY

    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(
        client, benchmark_id, {"mode": "all"}, f"latest-{refusal}", n_attempts=1
    )
    await _finish(session, first)
    jobs = await _jobs(first)
    trials = []
    for index, fork in enumerate(forks):
        job_id = jobs[fork.task_id]
        await _fail(session, job_id)
        job = await session.get(JobSubmission, job_id)
        job.failure_stage, job.failure_reason = "grader", VERIFIER_NOT_SCORED
        session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
        trial = _api_trial(job_id, fork, index, void=False)
        trial.harbor_payload = {
            **trial.harbor_payload,
            ATTEMPT_OUTCOME_KEY: "failed",
            ATTEMPT_FAILURE_KEY: {
                "phase": "verifier",
                "code": VERIFIER_NOT_SCORED,
                "message": "[verifier] NOT SCORED",
                "retryable": True,
            },
            "agent_result": {"n_input_tokens": 9},
        }
        if index == 1 and refusal == "recorded_steps":  # a legacy multi-step record
            trial.harbor_payload["step_results"] = [
                {"step_name": name, "agent_result": {"n_input_tokens": 9}}
                for name in ("build", "check")
            ]
        session.add(trial)
        trials.append(trial)
        job.output_dir = f"/srv/ge/runs/{job_id}/jobs/{job_id}"
        session.add(
            JobProviderPhase(
                job_id=job_id,
                phase=LOCAL_SHIP_PHASE,
                provider=job.environment,
                external_job_name=str(job_id),
                output_digest=_digest(f"run-tree-{job_id}"),
            )
        )
        session.expire(job, ["provider_phases"])
    await session.commit()
    moved = [await _repoint(session, fork) for fork in forks]
    for task in moved:
        task.runtime_has_explicit_steps = False
    if refusal == "unknown_index":
        moved[1].runtime_has_explicit_steps = None  # an ingest that indexed no runtime
    await session.commit()
    if refusal == "refused":
        # The trial page regraded it on the fix and the running Harbor refused it.
        regrade = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=OWNER,
            task_id=moved[1].task_id,
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            estimated_usd=None,
            retry_of_trial_id=trials[1].trial_id,
            grading_purpose=REPLACE_GRADING,
        )
        session.add(regrade)
        await session.flush()
        session.add(Job(job_id=regrade.job_id, harbor_payload={}, n_total_trials=1))
        refused = _api_trial(regrade.job_id, moved[1], 5, void=False)
        refused.exception_type = "RegradeError"
        refused.harbor_payload = {
            HARBOR_COMMIT_KEY: running_harbor_commit(),
            "exception_info": {
                "exception_type": "RegradeError",
                "exception_message": "cannot regrade source trial: steps differ",
            },
        }
        session.add(refused)
        await session.commit()

    offered = await _newer_ids(client, first)

    assert offered == [str(moved[1].task_id)]


@pytest.mark.parametrize("stage", ["agent", None])
async def test_use_latest_version_reruns_an_agent_failure_regrade_does_not_take(
    client, session, users, stage: str | None
) -> None:
    """An agent-stage or stage-less failure is rerun, not regraded, even when its trial
    kept an answer the trial page could grade, so Use latest version offers its fix."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    # One attempt, so its job ran for one slot, as a slot Regrade could take.
    first = await _launch(
        client, benchmark_id, {"mode": "all"}, "latest-agent-fail", n_attempts=1
    )
    await _finish(session, first)
    job_id = (await _jobs(first))[forks[0].task_id]
    await _fail(session, job_id)
    job = await session.get(JobSubmission, job_id)
    job.failure_stage, job.failure_reason = stage, "agent_exit"
    job.output_dir = f"/srv/ge/runs/{job_id}/jobs/{job_id}"
    session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
    trial = _api_trial(job_id, forks[0], 0, void=True)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_result": {"n_input_tokens": 9},
    }
    session.add(trial)
    session.add(
        JobProviderPhase(
            job_id=job_id,
            phase=LOCAL_SHIP_PHASE,
            provider=job.environment,
            external_job_name=str(job_id),
            output_digest=_digest(f"run-tree-{job_id}"),
        )
    )
    await session.commit()
    regradable = await session.scalar(
        sa.select(regradable_trial(Trial)).where(Trial.trial_id == trial.trial_id)
    )
    fixed = await _repoint(session, forks[0])

    offered = await _newer_ids(client, first)

    assert regradable is True  # the trial page would regrade it
    assert offered == [str(fixed.task_id)]


async def test_use_latest_version_reruns_a_void_trial_whose_task_moved(
    client, session, users
) -> None:
    """A void trial of a succeeded job has no score, so a task fix that moved its
    task is offered and run by Use latest version as a failure's is."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-void")
    job_id = (await _jobs(first))[forks[0].task_id]
    await _finish(session, first)
    session.add(
        Job(job_id=job_id, n_total_trials=1, n_completed_trials=1, harbor_payload={})
    )
    session.add(_api_trial(job_id, forks[0], 0, void=True))
    await session.commit()
    fixed = await _repoint(session, forks[0])

    offered = await _newer_ids(client, first)
    latest = await _use_latest(client, first, "latest-void-again")

    assert offered == [str(fixed.task_id)]
    assert latest.status_code == 202, latest.text
    assert [child["task_id"] for child in latest.json()["children"]] == [
        str(fixed.task_id)
    ]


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


async def test_an_own_key_latest_rerun_replays_a_group_created_during_preflight(
    client, api_app, isolated_engine, monkeypatch, tmp_path
) -> None:
    """A same-key replay sees the winner during preflight and skips provider I/O."""
    from ge_api.services import run_group_reruns

    factory = await _committed_api(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        source, task, _, gateway, account_requests = await _own_key_rerun_source(
            client, api_app, seed, tmp_path
        )
        await _fail(seed, (await _jobs(source))[task.task_id])
        fixed = await _repoint(seed, task)
        await store_platform_catalog(
            seed, "openrouter", _catalog(await database_now(seed), "acme/alpha")
        )
        await seed.commit()
    at_preview, winner_finished = asyncio.Event(), asyncio.Event()
    select_newer = run_group_reruns._newer_versions_request

    async def pause_first_preview(*args, **kwargs):
        """Let the second request commit after the first misses its replay lookup."""
        if not at_preview.is_set():
            at_preview.set()
            await winner_finished.wait()
        return await select_newer(*args, **kwargs)

    monkeypatch.setattr(
        run_group_reruns, "_newer_versions_request", pause_first_preview
    )
    async with asyncio.timeout(60):
        async with asyncio.TaskGroup() as requests:
            waiting = requests.create_task(_use_latest(client, source, "shared-key"))
            await at_preview.wait()
            winner = await _use_latest(client, source, "shared-key")
            after_winner = len(account_requests), len(gateway.asked)
            winner_finished.set()
    replay = waiting.result()

    assert winner.status_code == replay.status_code == 202, (winner.text, replay.text)
    assert winner.json()["group_id"] == replay.json()["group_id"]
    assert (len(account_requests), len(gateway.asked)) == after_winner
    assert await _reruns_holding(factory, source, fixed) == 1


async def test_an_own_key_rerun_replays_after_concurrent_benchmark_access_withdrawal(
    client, api_app, isolated_engine, monkeypatch, tmp_path
) -> None:
    """A matching in-flight request replays the winner after access is withdrawn."""
    from ge_api.services import run_group_reruns

    factory = await _committed_api(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        source, task, _, gateway, account_requests = await _own_key_rerun_source(
            client, api_app, seed, tmp_path
        )
        benchmark_id = await seed.scalar(
            sa.select(CustomBenchmarkTask.benchmark_id).where(
                CustomBenchmarkTask.task_id == task.task_id
            )
        )
        benchmark = await seed.get(CustomBenchmark, benchmark_id)
        assert benchmark is not None
        benchmark.owner_id = ADMIN
        share = CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=OWNER,
            can_edit=True,
            granted_by=ADMIN,
        )
        seed.add(share)
        await _finish(seed, source)
        await store_platform_catalog(
            seed, "openrouter", _catalog(await database_now(seed), "acme/alpha")
        )
        await seed.commit()

        at_preview, access_withdrawn = asyncio.Event(), asyncio.Event()
        select_tasks = run_group_reruns.select_tasks

        async def pause_first_selection(*args, **kwargs):
            """Pause after the initial replay lookup and before the real task read."""
            if not at_preview.is_set():
                at_preview.set()
                await access_withdrawn.wait()
            return await select_tasks(*args, **kwargs)

        monkeypatch.setattr(run_group_reruns, "select_tasks", pause_first_selection)
        async with asyncio.timeout(60):
            async with asyncio.TaskGroup() as requests:
                waiting = requests.create_task(_rerun(client, source, "shared-key"))
                await at_preview.wait()
                winner = await _rerun(client, source, "shared-key")
                assert winner.status_code == 202, winner.text
                after_winner = len(account_requests), len(gateway.asked)
                await seed.delete(share)
                await seed.commit()
                access_withdrawn.set()

    replay = waiting.result()
    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == winner.json()["group_id"]
    assert (len(account_requests), len(gateway.asked)) == after_winner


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


async def test_two_presses_under_different_keys_launch_one_rerun(
    client, api_app, isolated_engine, monkeypatch
) -> None:
    """Two tabs pressing Use latest version at once would both select the same newer
    task; the second waits on the first's launch, then finds it held and is refused."""
    factory, first, _fixed = await _committed_source(
        client, api_app, isolated_engine, monkeypatch, "latest-race"
    )

    presses = await _overlapping(
        isolated_engine,
        monkeypatch,
        "newer_version_task_ids",
        lambda: _use_latest(client, first, "tab-1"),
        lambda: _use_latest(client, first, "tab-2"),
    )

    assert sorted(press.status_code for press in presses) == [202, 409]
    [refused] = [press for press in presses if press.status_code == 409]
    assert refused.json()["detail"] == (
        "no failed task of this run has a newer version in its benchmark"
    )
    async with factory() as check:
        reruns = await check.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroup)
            .where(RunGroup.launch_request["rerun_of"].astext == first["group_id"])
        )
    assert reruns == 1


async def test_run_again_and_use_latest_version_at_once_run_the_newer_task_once(
    client, api_app, isolated_engine, monkeypatch
) -> None:
    """Run again selected the newer task but has not stored it yet; a Use latest
    version press waits for its launch, then finds the task held and is refused."""
    factory, first, fixed = await _committed_source(
        client, api_app, isolated_engine, monkeypatch, "rerun-race"
    )

    again, latest = await _overlapping(
        isolated_engine,
        monkeypatch,
        "_rerun_selection",
        lambda: _rerun(client, first, "tab-run-again"),
        lambda: _use_latest(client, first, "tab-latest"),
    )

    assert again.status_code == 202, again.text
    assert latest.status_code == 409, latest.text
    assert latest.json()["detail"] == (
        "no failed task of this run has a newer version in its benchmark"
    )
    assert await _reruns_holding(factory, first, fixed) == 1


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


@pytest.mark.parametrize("winner", ["run_again", "use_latest"])
async def test_a_cold_catalog_overlap_ends_as_pressing_in_turn_would(
    winner, client, api_app, isolated_engine, monkeypatch
) -> None:
    """The press that commits first decides: Use latest first launches the newer task
    twice (Run again reruns the whole source); Run again first refuses Use latest."""
    # The inert gateway lists no models, so the catalog stays cold, the state under
    # test: the selection that matters runs before any refresh, whatever it returns.
    factory, first, fixed = await _committed_source(
        client, api_app, isolated_engine, monkeypatch, f"cold-{winner}", warm=False
    )
    again = partial(_rerun, client, first, "tab-run-again")
    latest = partial(_use_latest, client, first, "tab-latest")
    if winner == "run_again":
        won, lost = await _loser_selects_first(
            monkeypatch, "newer_version_task_ids", latest, again
        )
        assert (won.status_code, lost.status_code) == (202, 409), lost.text
        assert lost.json()["detail"] == (
            "no failed task of this run has a newer version in its benchmark"
        )
        launched = [fixed.task_id]
    else:
        won, lost = await _loser_selects_first(
            monkeypatch, "_rerun_selection", again, latest
        )
        assert (won.status_code, lost.status_code) == (202, 202), lost.text
        launched = [fixed.task_id, fixed.task_id]
    async with factory() as check:
        held = (
            await check.scalars(
                sa.select(RunGroupTask.task_id)
                .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
                .where(RunGroup.launch_request["rerun_of"].astext == first["group_id"])
            )
        ).all()
    assert sorted(held) == sorted(launched)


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


async def test_a_newer_version_the_caller_may_read_but_not_run_is_not_offered(
    client, session, users
) -> None:
    """The owner's next version of a shared fork lands private, so the lab account may
    read it through its grant but not run it: it is not offered and a press refused."""
    first, forks = await _lab_run(client, session, count=1)
    await _repoint(session, forks[0])

    refused = await _use_latest(client, first, "lab-private", user=LAB)

    assert await _newer_ids(client, first, LAB) == []
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "no failed task of this run has a newer version in its benchmark"
    )


async def test_use_latest_version_runs_only_the_moved_tasks_the_caller_may_run(
    client, session, users
) -> None:
    """Of two moved failures, the lab account runs the newer version the owner shared
    with it too and is not offered the one it may only read."""
    first, forks = await _lab_run(client, session, count=2)
    runnable = await _repoint(session, forks[0])
    _share_with_lab(session, runnable)
    await session.commit()
    await _repoint(session, forks[1])

    offered = await _newer_ids(client, first, LAB)
    latest = await _use_latest(client, first, "lab-mixed", user=LAB)

    assert offered == [str(runnable.task_id)]
    assert latest.status_code == 202, latest.text
    assert [child["task_id"] for child in latest.json()["children"]] == [
        str(runnable.task_id)
    ]


async def test_use_latest_version_moves_a_settled_failure_while_the_run_goes_on(
    client, session, users
) -> None:
    """A failure that moved reruns while another task of the run is still going;
    Run again of the same run still waits for every task to finish."""
    benchmark_id, forks = await _custom_benchmark(session, count=2)
    first = await _launch(client, benchmark_id, {"mode": "all"}, "latest-going")
    await _fail(session, (await _jobs(first))[forks[0].task_id])
    fixed = await _repoint(session, forks[0])

    latest = await _use_latest(client, first, "latest-going-again")
    again = await _rerun(client, first, "latest-going-run-again")

    assert latest.status_code == 202, latest.text
    assert [child["task_id"] for child in latest.json()["children"]] == [
        str(fixed.task_id)
    ]
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == (
        "this run is still going, or may yet retry a failed task; run it again "
        "once every task has finished"
    )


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


@pytest.mark.parametrize("gone", ["revoked", "expired"])
@pytest.mark.parametrize("scope", ["all", "newer_versions"])
@pytest.mark.parametrize("others", ["sole", "default"])
async def test_a_rerun_judges_on_the_key_the_launcher_picks_once_its_key_was_revoked(
    client, session, users, scope: str, others: str, gone: str
) -> None:
    """A rerun whose judge key was revoked or expired judges on the owner's only key
    of that provider, or their default one, as the launcher picks a judge key."""
    first = await _judged_run_whose_key_left(client, session, gone=gone)
    picked = await _anthropic_key(client, "picked")
    if others == "default":
        await _anthropic_key(client, "passed_over")
        marked = await client.put(
            f"/settings/credentials/{picked}/default", headers=as_user(OWNER)
        )
        assert marked.status_code == 200, marked.text

    again = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "judged-again", "scope": scope},
        headers=as_user(OWNER),
    )

    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and stored.launch_request is not None
    assert stored.launch_request["run"]["judge_credential_id"] == picked
    assert str(stored.judge_credential_id) == picked


@pytest.mark.parametrize("spares", [0, 2])
async def test_a_rerun_whose_judge_key_was_revoked_names_the_settings_fix(
    client, session, users, spares: int
) -> None:
    """With no key to stand in, or several and no default, the refusal says the
    revoked key was the judge's and what to do in Settings."""
    first = await _judged_run_whose_key_left(client, session)
    for spare in range(spares):
        await _anthropic_key(client, f"spare_{spare}")

    refused = await _use_latest(client, first, "judged-refused")

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail.startswith("credential 'yahoo_api' was revoked at"), detail
    assert "this run's judge key" in detail
    assert ("mark one" in detail and "default" in detail) == (spares == 2), detail
    assert ("add one" in detail) == (spares == 0), detail
    assert "Settings" in detail


async def test_a_rerun_keeps_its_judge_key_while_that_key_still_works(
    client, session, users
) -> None:
    """A newer default never moves a rerun off a stored judge key that still works."""
    kept = await _anthropic_key(client, "kept")
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "kept-first")
    body["run"] = {**body["run"], "judge_credential_id": kept}
    created = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert created.status_code == 202, created.text
    first = created.json()
    await _finish(session, first)
    newer = await _anthropic_key(client, "newer_default")
    marked = await client.put(
        f"/settings/credentials/{newer}/default", headers=as_user(OWNER)
    )
    assert marked.status_code == 200, marked.text

    again = await _rerun(client, first, "kept-again")

    assert again.status_code == 202, again.text
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and stored.launch_request is not None
    assert stored.launch_request["run"]["judge_credential_id"] == kept


async def test_a_rerun_keeps_its_agent_key_while_that_key_still_works(
    client, api_app, session, users, tmp_path
) -> None:
    """A newer default never moves a rerun off a stored agent key that still works, in
    its launch request or its gateway route."""
    source, _, credential, _, _ = await _own_key_rerun_source(
        client, api_app, session, tmp_path
    )
    await _finish(session, source)
    newer = await _anthropic_key(client, "newer_default")
    marked = await client.put(
        f"/settings/credentials/{newer}/default", headers=as_user(OWNER)
    )
    assert marked.status_code == 200, marked.text

    again = await _rerun(client, source, "kept-agent-again")

    assert again.status_code == 202, again.text
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and stored.launch_request is not None
    kept = str(credential.credential_id)
    assert stored.launch_request["run"]["credential_id"] == kept
    route = await session.get(
        JobGatewayRoute, UUID(again.json()["children"][0]["job_id"])
    )
    assert route is not None and route.credential_id == credential.credential_id


@pytest.mark.parametrize(
    ("scope", "finished", "reason"),
    [
        ("all", False, "this run is still going"),
        ("newer_versions", True, "no failed task of this run has a newer version"),
    ],
    ids=["still-going", "nothing-moved"],
)
async def test_a_rerun_gives_its_own_refusal_before_a_key_nothing_replaces(
    client, session, users, scope: str, finished: bool, reason: str
) -> None:
    """A rerun that could not start anyway says so first, as the launch did before;
    the key refusal would send the user to Settings for nothing."""
    first = await _judged_run_whose_key_left(
        client, session, finished=finished, moved=False
    )

    refused = await client.post(
        f"/run-groups/{first['group_id']}/rerun",
        json={"idempotency_key": "judged-own-refusal", "scope": scope},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"].startswith(reason), refused.text


async def test_a_retried_rerun_replays_after_its_replacement_key_was_revoked(
    client, session, users
) -> None:
    """A retry of a rerun that started on a replacement key returns that rerun, even
    once the replacement is revoked too and no key could start a new one."""
    first = await _judged_run_whose_key_left(client, session)
    picked = await _anthropic_key(client, "picked")
    again = await _rerun(client, first, "judged-replay")
    assert again.status_code == 202, again.text
    await _key_gone(client, session, picked, "revoked")

    replayed = await _rerun(client, first, "judged-replay")

    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["group_id"] == again.json()["group_id"]


async def test_an_own_key_rerun_replays_after_its_replacement_key_was_revoked(
    client, api_app, session, users, tmp_path
) -> None:
    """A retried own-key rerun that started on a replacement key returns that rerun once
    the replacement is revoked too, with no new quote (review, PR 2846)."""
    source, _, credential, gateway, account_requests = await _own_key_rerun_source(
        client, api_app, session, tmp_path
    )
    await _finish(session, source)
    await _key_gone(client, session, str(credential.credential_id), "revoked")
    spare = await _anthropic_key(client, "spare")
    again = await _rerun(client, source, "own-key-replacement-replay")
    assert again.status_code == 202, again.text
    route = await session.get(
        JobGatewayRoute, UUID(again.json()["children"][0]["job_id"])
    )
    assert route is not None and str(route.credential_id) == spare
    await _key_gone(client, session, spare, "revoked")
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "acme/alpha")
    )
    await session.commit()
    before = len(account_requests)

    replayed = await _rerun(client, source, "own-key-replacement-replay")

    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["group_id"] == again.json()["group_id"]
    assert (len(account_requests), gateway.asked) == (before, [])


async def test_a_compared_rerun_judges_every_sibling_on_the_replacement_key(
    client, session, users, fake_catalogs
) -> None:
    """Each compared run's revoked judge key is replaced on its own, so the whole
    comparison of two codex releases reruns on the owner's only key left."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=1
    )
    judge = await _anthropic_key(client, "yahoo_api")
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "judged-compared",
            *(
                {"harness_versions": {"codex": version}, "judge_credential_id": judge}
                for version in ("0.156.1", "0.155.0")
            ),
        ),
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text
    source = created.json()
    for sibling in source["groups"]:
        await _finish(session, sibling)
    await _key_gone(client, session, judge, "revoked")
    picked = await _anthropic_key(client, "picked")

    again = await _rerun(client, source["groups"][0], "judged-compared-again")

    assert again.status_code == 202, again.text
    session.expire_all()
    siblings = list(
        await session.scalars(
            sa.select(RunGroup).where(
                RunGroup.comparison_id == UUID(again.json()["comparison_id"])
            )
        )
    )
    assert len(siblings) == 2
    assert [
        (
            group.launch_request["run"]["judge_credential_id"],
            str(group.judge_credential_id),
        )
        for group in siblings
    ] == [(picked, picked)] * 2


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


async def test_a_rerun_whose_one_key_ran_agent_and_judge_takes_one_spare_for_both(
    client, api_app, session, users, tmp_path
) -> None:
    """A run that named one Anthropic API key for its agent and its judge reruns on the
    owner's sole spare for both, as its launch took one key twice (review, PR 2846)."""
    source = await _gateway_run_whose_key_left(
        client, api_app, session, tmp_path, judged=True
    )
    spare = await _anthropic_key(client, "spare")

    again = await _rerun(client, source, "one-key-again")

    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and str(stored.judge_credential_id) == spare
    route = await session.get(
        JobGatewayRoute, UUID(again.json()["children"][0]["job_id"])
    )
    assert route is not None and str(route.credential_id) == spare


@pytest.mark.parametrize(("spares", "agent_on"), [(2, "own"), (3, "judge's")])
async def test_a_rerun_whose_two_keys_of_one_kind_left_shares_the_judge_s_only_on_a_tie(
    client, api_app, session, users, tmp_path, spares: int, agent_on: str
) -> None:
    """Agent and judge keys of one kind, both revoked: the agent takes the other spare,
    or the judge's default when the rest tie, as marking would move it (PR 2846)."""
    judge = await _anthropic_key(client, "judge_named")
    source = await _gateway_run_whose_key_left(
        client, api_app, session, tmp_path, judge=judge
    )
    default, *others = [
        await _anthropic_key(client, f"spare_{n}") for n in range(spares)
    ]
    marked = await client.put(
        f"/settings/credentials/{default}/default", headers=as_user(OWNER)
    )
    assert marked.status_code == 200, marked.text

    again = await _rerun(client, source, "two-keys-again")

    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and str(stored.judge_credential_id) == default
    route = await session.get(
        JobGatewayRoute, UUID(again.json()["children"][0]["job_id"])
    )
    assert route is not None
    assert str(route.credential_id) == (others[0] if agent_on == "own" else default)


@pytest.mark.parametrize("others", ["sole", "default"])
async def test_a_gateway_rerun_takes_a_spare_key_of_its_kind_once_its_key_was_revoked(
    client, api_app, session, users, tmp_path, others: str
) -> None:
    """A Codex run on an Anthropic key through LiteLLM reruns on the owner's only other
    Anthropic API key, or their default one (review, PR 2846)."""
    source = await _gateway_run_whose_key_left(client, api_app, session, tmp_path)
    spare = await _anthropic_key(client, "spare")
    if others == "default":
        await _anthropic_key(client, "passed_over")
        marked = await client.put(
            f"/settings/credentials/{spare}/default", headers=as_user(OWNER)
        )
        assert marked.status_code == 200, marked.text

    again = await _rerun(client, source, "gateway-again")

    assert again.status_code == 202, again.text
    route = await session.get(
        JobGatewayRoute, UUID(again.json()["children"][0]["job_id"])
    )
    assert route is not None and str(route.credential_id) == spare


@pytest.mark.parametrize("spares", [0, 2])
async def test_a_rerun_whose_agent_key_was_revoked_names_the_kind_to_fix_in_settings(
    client, api_app, session, users, tmp_path, spares: int
) -> None:
    """With no Anthropic API key to stand in, or several and no default, the refusal
    names the agent key, the kind it needs and the Settings fix (review, PR 2846)."""
    source = await _gateway_run_whose_key_left(client, api_app, session, tmp_path)
    for spare in range(spares):
        await _anthropic_key(client, f"spare_{spare}")

    refused = await _rerun(client, source, "gateway-refused")

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert "this run's agent key" in detail, detail
    assert "your other anthropic API keys" in detail, detail
    assert ("mark one" in detail and "default" in detail) == (spares == 2), detail
    assert ("add one" in detail) == (spares == 0), detail
    assert "Settings" in detail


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


@pytest.mark.parametrize("other", ["openai", "none"])
async def test_a_spendless_rerun_takes_any_key_or_none_once_its_key_was_revoked(
    client, session, users, other: str
) -> None:
    """A nop run's revoked agent key is replaced by a key of any provider, or left out
    when the owner has none, as the launcher picks for spendless agents (PR 2846)."""
    named = await _anthropic_key(client, "named")
    first = await _finished_nop_run_on(client, session, named)
    spare = await _openai_key(client, "spare_openai") if other == "openai" else None
    await _key_gone(client, session, named, "revoked")

    assert await _rerun_agent_key(client, session, first) == spare


async def test_a_spendless_rerun_takes_its_own_kind_s_default_over_another_default(
    client, session, users
) -> None:
    """With a default Anthropic API key and a default OpenAI key, a nop run's revoked
    Anthropic API key is replaced by the Anthropic default (review, PR 2846)."""
    named = await _anthropic_key(client, "named")
    first = await _finished_nop_run_on(client, session, named)
    kept = await _anthropic_key(client, "own_kind_default")
    await _anthropic_key(client, "own_kind_other")
    for default in (kept, await _openai_key(client, "openai_default")):
        marked = await client.put(
            f"/settings/credentials/{default}/default", headers=as_user(OWNER)
        )
        assert marked.status_code == 200, marked.text
    await _key_gone(client, session, named, "revoked")

    assert await _rerun_agent_key(client, session, first) == kept


async def test_a_spendless_rerun_whose_other_keys_tie_names_a_fix_that_clears_it(
    client, session, users
) -> None:
    """With a default OpenAI key and a default subscription but no other Anthropic API
    key, the refusal asks for one, and adding it lets the rerun start (PR 2846)."""
    named = await _anthropic_key(client, "named")
    first = await _finished_nop_run_on(client, session, named)
    subscription = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "subscription",
            "secret": "sk-ant-oat01-" + "T1ed_sub" * 7,
        },
        headers=as_user(OWNER),
    )
    assert subscription.status_code == 201, subscription.text
    openai = await _openai_key(client, "openai_default")
    for default in (openai, subscription.json()["credential_id"]):
        marked = await client.put(
            f"/settings/credentials/{default}/default", headers=as_user(OWNER)
        )
        assert marked.status_code == 200, marked.text
    await _key_gone(client, session, named, "revoked")

    refused = await _rerun(client, first, "spendless-tied")

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert "none of your other anthropic API keys can replace it" in detail, detail
    assert "add one in Settings" in detail, detail
    added = await _anthropic_key(client, "added")
    assert await _rerun_agent_key(client, session, first) == added


async def test_a_spendless_rerun_whose_other_keys_have_no_default_says_to_mark_one(
    client, session, users
) -> None:
    """With an OpenAI key and an Anthropic subscription, neither the default, a nop
    run's refusal says to mark one, and marking one starts it (review, PR 2846)."""
    named = await _anthropic_key(client, "named")
    first = await _finished_nop_run_on(client, session, named)
    openai = await _openai_key(client, "openai_other")
    subscription = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "subscription",
            "secret": "sk-ant-oat01-" + "N0def_s" * 8,
        },
        headers=as_user(OWNER),
    )
    assert subscription.status_code == 201, subscription.text
    await _key_gone(client, session, named, "revoked")

    refused = await _rerun(client, first, "spendless-no-default")

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert "several of your other keys could replace it" in detail, detail
    assert "mark one as the default in Settings" in detail, detail
    marked = await client.put(
        f"/settings/credentials/{openai}/default", headers=as_user(OWNER)
    )
    assert marked.status_code == 200, marked.text
    assert await _rerun_agent_key(client, session, first) == openai


async def test_a_spendless_rerun_whose_judge_took_the_default_shares_it_on_a_tie(
    client, session, users
) -> None:
    """A nop run whose OpenAI agent and Anthropic judge keys both left, with only
    Anthropic keys to spare, runs both on their default one (review, PR 2846)."""
    agent = await _openai_key(client, "agent_named")
    judge = await _anthropic_key(client, "judge_named")
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "spendless-judged-first")
    body["run"] = {**body["run"], "credential_id": agent, "judge_credential_id": judge}
    created = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert created.status_code == 202, created.text
    first = created.json()
    await _finish(session, first)
    await _key_gone(client, session, agent, "revoked")
    await _key_gone(client, session, judge, "revoked")
    default, *_ = [await _anthropic_key(client, f"spare_{n}") for n in range(3)]
    marked = await client.put(
        f"/settings/credentials/{default}/default", headers=as_user(OWNER)
    )
    assert marked.status_code == 200, marked.text

    again = await _rerun(client, first, "spendless-judged-again")

    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None
    assert (str(stored.agent_credential_id), str(stored.judge_credential_id)) == (
        default,
        default,
    )


async def test_a_spendless_rerun_whose_other_keys_tie_as_defaults_asks_for_its_own_kind(
    client, session, users
) -> None:
    """The judge's new key breaks no tie between defaults of other kinds, so a nop run
    is refused until a key of its old key's kind is added."""
    agent = await _anthropic_key(client, "agent_named")
    judge = await _anthropic_key(client, "judge_named")
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "spendless-tied-first")
    body["run"] = {**body["run"], "credential_id": agent, "judge_credential_id": judge}
    created = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert created.status_code == 202, created.text
    first = created.json()
    await _finish(session, first)
    await _key_gone(client, session, agent, "revoked")
    await _key_gone(client, session, judge, "revoked")
    google = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": "gemini",
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=as_user(OWNER),
    )
    assert google.status_code == 201, google.text
    spare = await _anthropic_key(client, "spare")
    for key in (
        spare,
        await _openai_key(client, "openai"),
        google.json()["credential_id"],
    ):
        marked = await client.put(
            f"/settings/credentials/{key}/default", headers=as_user(OWNER)
        )
        assert marked.status_code == 200, marked.text

    refused = await _rerun(client, first, "spendless-tied-again")

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"].endswith(
        "it was this run's agent key, and none of your other anthropic API keys can "
        "replace it: add one in Settings, then try again"
    )
    added = await _anthropic_key(client, "added")
    again = await _rerun(client, first, "spendless-tied-added")
    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None
    assert (str(stored.agent_credential_id), str(stored.judge_credential_id)) == (
        added,
        spare,
    )


async def test_a_spendless_rerun_with_only_a_compute_token_left_runs_with_no_key(
    client, session, users, monkeypatch
) -> None:
    """A compute token is never an agent key, so a nop run whose key was revoked, with
    only a Hugging Face token left, reruns with none (review, PR 2846)."""
    named = await _anthropic_key(client, "named")
    first = await _finished_nop_run_on(client, session, named)

    async def accept(provider, kind, secret, store):
        """Stand in for Hugging Face's identity check."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    token = await client.post(
        "/settings/credentials",
        json={
            "provider": "huggingface",
            "kind": "api_key",
            "label": "hf_token",
            "secret": "hf_" + "Cmp7Tok3" * 5,
        },
        headers=as_user(OWNER),
    )
    assert token.status_code == 201, token.text
    await _key_gone(client, session, named, "revoked")

    assert await _rerun_agent_key(client, session, first) is None


async def test_an_api_judge_rerun_takes_a_spare_api_key_over_a_default_subscription(
    client, api_app, session, users, tmp_path
) -> None:
    """An API judge whose key was revoked reruns on the owner's only other API key,
    never their default subscription, which that judge refuses (review, PR 2846)."""
    judge = await _with_anthropic_byok(api_app, session, tmp_path, seen=[])
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = _request(benchmark_id, {"mode": "all"}, "api-judged")
    body["run"] = {
        **body["run"],
        "judge_credential_id": str(judge.credential_id),
        "env": {"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-haiku-5-5"},
    }
    created = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert created.status_code == 202, created.text
    first = created.json()
    await _finish(session, first)
    spare = await _anthropic_key(client, "spare")
    subscription = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "oauth_subscription",
            "label": "subscription",
            "secret": "sk-ant-oat01-" + "R3run_s" * 8,
        },
        headers=as_user(OWNER),
    )
    assert subscription.status_code == 201, subscription.text
    marked = await client.put(
        f"/settings/credentials/{subscription.json()['credential_id']}/default",
        headers=as_user(OWNER),
    )
    assert marked.status_code == 200, marked.text
    await _key_gone(client, session, str(judge.credential_id), "revoked")

    again = await _rerun(client, first, "api-judged-again")

    assert again.status_code == 202, again.text
    session.expire_all()
    stored = await session.get(RunGroup, UUID(again.json()["group_id"]))
    assert stored is not None and str(stored.judge_credential_id) == spare


async def test_a_rerun_that_lost_its_task_says_so_before_a_key_nothing_replaces(
    client, api_app, session, users, tmp_path
) -> None:
    """A run that lost both its task share and its key names the lost task first, as
    the launch did: adding a key would not let it start (review, PR 2846)."""
    source, task, credential, _, _ = await _own_key_rerun_source(
        client, api_app, session, tmp_path, shared_task=True
    )
    await _finish(session, source)
    await session.execute(sa.delete(TaskShare).where(TaskShare.task_id == task.task_id))
    await session.commit()
    await _key_gone(client, session, str(credential.credential_id), "revoked")

    refused = await _rerun(client, source, "lost-task-and-key")

    assert refused.status_code == 409, refused.text
    assert "the exact task selection is not runnable" in refused.json()["detail"]
