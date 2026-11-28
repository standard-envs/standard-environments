"""Run-group visibility query-shape scaling, parity, and fail-closed tests."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from run_groups_api_support import _benchmark as _task_set
from test_custom_benchmark_rounds_api import ADMIN, STRANGER
from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
from test_custom_benchmark_rounds_api import _group as _custom_group
from test_group_void_rerun import _api_trial, _slots
from test_run_audience_keys import READER
from test_run_group_visibility import _add_local_regrade, _group_with_local_source

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Org,
    OrgMember,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import run_group_visibility
from ge_api.services.run_group_visibility import (
    _hidden_shared_group_ids,
    trial_data_visible_to_group_list,
)
from ge_api.services.sync_reads import (
    GroupListSelection,
    SyncResource,
    readable_group_lists,
)
from ge_api.services.task_access import visible_to
from ge_api.testing import statement_log
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def test_visible_to_refuses_principal_together_with_benchmark_id(
    session, users
) -> None:
    """R6: combining a signed-in principal with benchmark_id fails closed."""
    benchmark, _tasks = await _custom_benchmark(session, count=1)
    for principal in (
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        Principal(user_id=ADMIN, role=Role.ADMIN),
    ):
        with pytest.raises(ValueError, match="benchmark_id"):
            visible_to(principal, benchmark_id=benchmark.benchmark_id)


async def test_hidden_shared_group_ids_handles_600_shared_groups(
    session, users
) -> None:
    """Shared list visibility handles >565 groups in one statement without exceeding
    asyncpg's 32,767 bind-parameter limit."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    await session.flush()

    now = datetime.now(UTC)
    group_ids = [uuid4() for _ in range(600)]
    job_ids = [uuid4() for _ in range(600)]
    slot_ids = [uuid4() for _ in range(600)]
    hidden_index = 421
    await session.execute(
        sa.insert(RunGroup),
        [
            {
                "group_id": gid,
                "custom_benchmark_id": benchmark.benchmark_id,
                "dataset_manifest_digest": "sha256:" + "0" * 64,
                "submitted_by": USER,
                "idempotency_key": f"scale-600-{i}",
                "request_digest": "sha256:" + "a" * 64,
                "task_set_digest": "sha256:" + "b" * 64,
                "n_attempts": 1,
                "selected_task_count": 1,
                "target_count": 1,
                "retry_max_retries": 0,
                "retry_spend_ceiling_usd": Decimal(0),
                "planned_trial_count": 1,
                "environment": "docker",
                "owner_only": False,
                "created_at": now,
            }
            for i, gid in enumerate(group_ids)
        ],
    )
    await session.execute(
        sa.insert(RunGroupTask),
        [
            {
                "group_id": gid,
                "ordinal": 0,
                "task_id": task.task_id,
                "task_digest": task.digest,
                "archive_digest": task.archive_digest,
            }
            for gid in group_ids
        ],
    )
    await session.execute(
        sa.insert(RunGroupTarget),
        [
            {
                "group_id": gid,
                "ordinal": 0,
                "harness": "codex",
                "model_name": "m",
            }
            for gid in group_ids
        ],
    )
    await session.execute(
        sa.insert(RunGroupSampleOrdinal),
        [
            {
                "group_id": gid,
                "sample_ordinal": 0,
                "n_attempts": 1,
            }
            for gid in group_ids
        ],
    )
    await session.execute(
        sa.insert(RunGroupAttemptSlot),
        [
            {
                "slot_id": sid,
                "group_id": gid,
                "task_id": task.task_id,
                "target_ordinal": 0,
                "sample_ordinal": 0,
            }
            for sid, gid in zip(slot_ids, group_ids, strict=True)
        ],
    )
    await session.execute(
        sa.insert(JobSubmission),
        [
            {
                "job_id": jid,
                "kind": "harbor_run",
                "submitted_by": USER,
                "task_id": task.task_id,
                "status": RunStatus.SUCCEEDED,
                "submitted_at": now,
                "finished_at": now,
                "harbor_job_config": {},
            }
            for jid in job_ids
        ],
    )
    await session.execute(
        sa.insert(RunGroupAttemptExecution),
        [
            {
                "slot_id": sid,
                "group_id": gid,
                "task_id": task.task_id,
                "attempt_number": 0,
                "job_id": jid,
            }
            for sid, gid, jid in zip(slot_ids, group_ids, job_ids, strict=True)
        ],
    )
    await session.execute(
        sa.insert(Job),
        [
            {
                "job_id": jid,
                "n_total_trials": 1,
                "n_completed_trials": 1,
                "harbor_payload": {},
            }
            for jid in job_ids
        ],
    )
    await session.execute(
        sa.insert(Trial),
        [
            {
                "trial_id": uuid4(),
                "job_id": jid,
                "trial_name": f"scale-{i}",
                "task_id": task.task_id,
                "task_name": task.qualified_name,
                "task_digest": task.digest,
                "agent_name": "codex",
                "submitted_by": USER,
                "credential_source": CredentialSource.UNKNOWN,
                "owner_only": i == hidden_index,
                "harbor_payload": {},
            }
            for i, jid in enumerate(job_ids)
        ],
    )
    groups = tuple(
        await session.scalars(
            sa.select(RunGroup).where(RunGroup.group_id.in_(group_ids))
        )
    )
    assert len(groups) == 600

    with statement_log(session) as statements:
        hidden = await _hidden_shared_group_ids(session, groups)

    reads = [s for s in statements if not s.lstrip().upper().startswith("SAVEPOINT")]
    assert len(reads) == 1
    assert hidden == {group_ids[hidden_index]}


_G_DS_VISIBLE = UUID("11111111-1111-1111-1111-000000000001")
_G_DS_WITHHELD = UUID("11111111-1111-1111-1111-000000000002")
_G_DS_GONE = UUID("11111111-1111-1111-1111-000000000003")
_G_DS_OWNER_ONLY = UUID("11111111-1111-1111-1111-000000000004")
_G_PB_VISIBLE = UUID("11111111-1111-1111-1111-000000000005")
_G_PB_ONE_PRIVATE = UUID("11111111-1111-1111-1111-000000000006")
_G_PB_REGRADE_HIDDEN = UUID("11111111-1111-1111-1111-000000000007")
_G_PB_TRIALLESS_PRIVATE = UUID("11111111-1111-1111-1111-000000000008")
_G_PB_TRIALLESS_VISIBLE = UUID("11111111-1111-1111-1111-000000000009")
_G_PUB_VISIBLE = UUID("11111111-1111-1111-1111-00000000000a")
_G_PUB_PRIVATE_TRIAL = UUID("11111111-1111-1111-1111-00000000000b")


async def _seed_fixed_group(
    session,
    group_id: UUID,
    task: Task,
    *,
    dataset_id: UUID | None = None,
    custom_benchmark_id: UUID | None = None,
    submitted_by: str = USER,
    owner_only: bool = False,
    n_attempts: int = 1,
) -> RunGroup:
    """Insert one RunGroup with a fixed literal UUID for parity assertions."""
    group = RunGroup(
        group_id=group_id,
        dataset_id=dataset_id,
        custom_benchmark_id=custom_benchmark_id,
        dataset_manifest_digest="sha256:" + "0" * 64,
        submitted_by=submitted_by,
        idempotency_key=f"parity-{group_id}",
        request_digest="sha256:" + "a" * 64,
        task_set_digest="sha256:" + "b" * 64,
        n_attempts=n_attempts,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=n_attempts,
        environment="docker",
        owner_only=owner_only,
    )
    session.add(group)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    await session.flush()
    return group


async def _add_group_job(
    session,
    group: RunGroup,
    task: Task,
    *,
    submitted_by: str | None = USER,
    job_config: dict | None = None,
    trial_owner_only: tuple[bool, ...] = (),
) -> tuple[JobSubmission, list[Trial]]:
    """Attach one job and zero or more trials to *group*."""
    now = datetime.now(UTC)
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=submitted_by,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED if trial_owner_only else RunStatus.RUNNING,
        submitted_at=now,
        finished_at=now if trial_owner_only else None,
        harbor_job_config=dict(job_config or {}),
    )
    session.add(job)
    await session.flush()
    if trial_owner_only:
        session.add(
            Job(
                job_id=job.job_id,
                n_total_trials=len(trial_owner_only),
                n_completed_trials=len(trial_owner_only),
                harbor_payload={},
            )
        )
        await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    await _slots(session, group, task, job, max(1, len(trial_owner_only)))
    trials: list[Trial] = []
    for idx, is_owner_only in enumerate(trial_owner_only):
        trial = _api_trial(job.job_id, task, idx, void=False)
        trial.submitted_by = submitted_by
        trial.owner_only = is_owner_only
        session.add(trial)
        trials.append(trial)
    await session.flush()
    return job, trials


async def test_visibility_query_shape_parity_matches_literal_expected_ids(
    session, users
) -> None:
    """Shared audience checks and list sync grants match literal expected IDs across
    public, owner, org-member, benchmark-share, admin, gone-account, owner-only,
    regraded, private-trial, and trial-less fixtures."""
    org_user_id = "parity-org-member"
    session.add(User(user_id=org_user_id, role=Role.CONTRIBUTOR))
    await session.flush()

    dataset_id, ds_tasks = await _task_set(session, count=1)
    ds_task = ds_tasks[0]
    ds_task.visibility = TaskVisibility.BENCHMARK

    priv_bm, priv_tasks = await _custom_benchmark(session, count=1)
    priv_bm.owner_id = USER
    priv_task = priv_tasks[0]
    priv_task.visibility = TaskVisibility.PRIVATE

    pub_bm, pub_tasks = await _custom_benchmark(session, count=1)
    pub_bm.owner_id = USER
    pub_bm.visibility = "public"
    pub_bm.published_at = datetime.now(UTC)
    pub_bm.published_by = ADMIN
    pub_task = pub_tasks[0]
    pub_task.visibility = TaskVisibility.BENCHMARK

    org_name = f"parity-org-{uuid4().hex[:8]}"
    priv_task.org = org_name
    session.add(Org(name=org_name, created_by=USER))
    await session.flush()
    session.add(OrgMember(org=org_name, user_id=org_user_id, added_by=USER))
    session.add(
        CustomBenchmarkShare(
            benchmark_id=priv_bm.benchmark_id,
            user_id=READER,
            can_edit=False,
            granted_by=USER,
        )
    )
    await session.flush()

    g_ds_visible = await _seed_fixed_group(
        session, _G_DS_VISIBLE, ds_task, dataset_id=dataset_id
    )
    await _add_group_job(session, g_ds_visible, ds_task, trial_owner_only=(False,))

    g_ds_withheld = await _seed_fixed_group(
        session, _G_DS_WITHHELD, ds_task, dataset_id=dataset_id
    )
    await _add_group_job(session, g_ds_withheld, ds_task, trial_owner_only=(True,))

    g_ds_gone = await _seed_fixed_group(
        session, _G_DS_GONE, ds_task, dataset_id=dataset_id
    )
    await _add_group_job(
        session,
        g_ds_gone,
        ds_task,
        submitted_by=None,
        job_config={"owner_only": True},
        trial_owner_only=(False,),
    )

    g_ds_owner_only = await _seed_fixed_group(
        session, _G_DS_OWNER_ONLY, ds_task, dataset_id=dataset_id, owner_only=True
    )
    await _add_group_job(session, g_ds_owner_only, ds_task, trial_owner_only=(True,))

    g_pb_visible = await _seed_fixed_group(
        session, _G_PB_VISIBLE, priv_task, custom_benchmark_id=priv_bm.benchmark_id
    )
    await _add_group_job(session, g_pb_visible, priv_task, trial_owner_only=(False,))

    g_pb_one_private = await _seed_fixed_group(
        session,
        _G_PB_ONE_PRIVATE,
        priv_task,
        custom_benchmark_id=priv_bm.benchmark_id,
        n_attempts=2,
    )
    await _add_group_job(
        session, g_pb_one_private, priv_task, trial_owner_only=(False, True)
    )

    g_pb_regrade = await _seed_fixed_group(
        session,
        _G_PB_REGRADE_HIDDEN,
        priv_task,
        custom_benchmark_id=priv_bm.benchmark_id,
    )
    _rj, r_trials = await _add_group_job(
        session, g_pb_regrade, priv_task, trial_owner_only=(False,)
    )
    await _add_local_regrade(session, priv_task, r_trials[0], owner_only=True)

    g_pb_tl_priv = await _seed_fixed_group(
        session,
        _G_PB_TRIALLESS_PRIVATE,
        priv_task,
        custom_benchmark_id=priv_bm.benchmark_id,
    )
    await _add_group_job(
        session, g_pb_tl_priv, priv_task, job_config={"owner_only": True}
    )

    g_pb_tl_vis = await _seed_fixed_group(
        session,
        _G_PB_TRIALLESS_VISIBLE,
        priv_task,
        custom_benchmark_id=priv_bm.benchmark_id,
    )
    await _add_group_job(session, g_pb_tl_vis, priv_task)

    g_pub_vis = await _seed_fixed_group(
        session, _G_PUB_VISIBLE, pub_task, custom_benchmark_id=pub_bm.benchmark_id
    )
    await _add_group_job(session, g_pub_vis, pub_task, trial_owner_only=(False,))

    g_pub_priv = await _seed_fixed_group(
        session, _G_PUB_PRIVATE_TRIAL, pub_task, custom_benchmark_id=pub_bm.benchmark_id
    )
    await _add_group_job(session, g_pub_priv, pub_task, trial_owner_only=(True,))

    all_groups = (
        g_ds_visible,
        g_ds_withheld,
        g_ds_gone,
        g_ds_owner_only,
        g_pb_visible,
        g_pb_one_private,
        g_pb_regrade,
        g_pb_tl_priv,
        g_pb_tl_vis,
        g_pub_vis,
        g_pub_priv,
    )

    # (1) Shared audience check across dataset, private, and public benchmarks.
    assert await _hidden_shared_group_ids(session, all_groups) == {
        _G_DS_WITHHELD,
        _G_DS_GONE,
        _G_PB_ONE_PRIVATE,
        _G_PB_REGRADE_HIDDEN,
        _G_PB_TRIALLESS_PRIVATE,
        _G_PUB_PRIVATE_TRIAL,
    }

    # Public reader (principal=None) visibility across benchmark & dataset groups
    assert (
        await trial_data_visible_to_group_list(session, g_pub_vis, principal=None)
        is True
    )
    assert (
        await trial_data_visible_to_group_list(session, g_pub_priv, principal=None)
        is False
    )
    assert (
        await trial_data_visible_to_group_list(session, g_ds_gone, principal=None)
        is False
    )
    assert (
        await trial_data_visible_to_group_list(session, g_ds_owner_only, principal=None)
        is True
    )

    # (2) readable_group_lists across all three sources in one statement per viewer
    selections = [
        GroupListSelection(dataset_id=dataset_id),
        GroupListSelection(dataset_id=dataset_id, own=True),
        GroupListSelection(custom_benchmark_id=priv_bm.benchmark_id),
        GroupListSelection(custom_benchmark_id=pub_bm.benchmark_id),
    ]

    async def grants(principal: Principal) -> dict[str, set[UUID]]:
        """Collect grants by kind and verify one SQL statement per call."""
        with statement_log(session) as statements:
            resources = await readable_group_lists(session, principal, selections)
        reads = [
            s for s in statements if not s.lstrip().upper().startswith("SAVEPOINT")
        ]
        assert len(reads) == 1, reads
        by_kind: dict[str, set[UUID]] = {
            "run_group_list": set(),
            "own_run_group_list": set(),
            "run_group_withheld": set(),
        }
        for item in resources:
            by_kind[item.kind].add(item.id)
        return by_kind

    owner_grants = await grants(Principal(user_id=USER, role=Role.CONTRIBUTOR))
    assert owner_grants == {
        "run_group_list": {
            _G_DS_VISIBLE,
            _G_DS_WITHHELD,
            _G_DS_GONE,
            _G_DS_OWNER_ONLY,
            _G_PB_VISIBLE,
            _G_PB_ONE_PRIVATE,
            _G_PB_REGRADE_HIDDEN,
            _G_PB_TRIALLESS_PRIVATE,
            _G_PB_TRIALLESS_VISIBLE,
            _G_PUB_VISIBLE,
            _G_PUB_PRIVATE_TRIAL,
        },
        "own_run_group_list": {
            _G_DS_VISIBLE,
            _G_DS_WITHHELD,
            _G_DS_GONE,
            _G_DS_OWNER_ONLY,
        },
        # _G_DS_GONE holds an owner_only gone-account job (submitted_by=None);
        # with the submitter bypass removed, USER's list row is withheld too.
        "run_group_withheld": {_G_DS_GONE},
    }

    org_member_grants = await grants(
        Principal(user_id=org_user_id, role=Role.CONTRIBUTOR)
    )
    assert org_member_grants == {
        "run_group_list": {
            _G_PUB_VISIBLE,
            _G_PUB_PRIVATE_TRIAL,
        },
        "own_run_group_list": set(),
        "run_group_withheld": {
            _G_PUB_PRIVATE_TRIAL,
        },
    }

    grantee_grants = await grants(Principal(user_id=READER, role=Role.CONTRIBUTOR))
    assert grantee_grants == {
        "run_group_list": {
            _G_PB_VISIBLE,
            _G_PB_ONE_PRIVATE,
            _G_PB_REGRADE_HIDDEN,
            _G_PB_TRIALLESS_PRIVATE,
            _G_PB_TRIALLESS_VISIBLE,
            _G_PUB_VISIBLE,
            _G_PUB_PRIVATE_TRIAL,
        },
        "own_run_group_list": set(),
        "run_group_withheld": {
            _G_PB_ONE_PRIVATE,
            _G_PB_REGRADE_HIDDEN,
            _G_PB_TRIALLESS_PRIVATE,
            _G_PUB_PRIVATE_TRIAL,
        },
    }

    admin_grants = await grants(Principal(user_id=ADMIN, role=Role.ADMIN))
    assert admin_grants == {
        "run_group_list": {
            _G_DS_VISIBLE,
            _G_DS_WITHHELD,
            _G_DS_GONE,
            _G_PB_VISIBLE,
            _G_PB_ONE_PRIVATE,
            _G_PB_REGRADE_HIDDEN,
            _G_PB_TRIALLESS_PRIVATE,
            _G_PB_TRIALLESS_VISIBLE,
            _G_PUB_VISIBLE,
            _G_PUB_PRIVATE_TRIAL,
        },
        "own_run_group_list": set(),
        "run_group_withheld": {
            _G_DS_WITHHELD,
            _G_DS_GONE,
            _G_PB_ONE_PRIVATE,
            _G_PB_REGRADE_HIDDEN,
            _G_PB_TRIALLESS_PRIVATE,
            _G_PUB_PRIVATE_TRIAL,
        },
    }


async def test_hidden_shared_group_ids_fails_closed_on_null_or_missing_access(
    session, users, monkeypatch
) -> None:
    """A NULL or missing trial/job access answer counts as hidden in (1)."""
    group, _task, _job, _source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    tl_group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _add_group_job(session, tl_group, tasks[0])

    assert await _hidden_shared_group_ids(session, (group, tl_group)) == set()

    with monkeypatch.context() as mp:
        mp.setattr(
            run_group_visibility,
            "trial_visible_to",
            lambda _principal, *, benchmark_id=None: sa.cast(sa.null(), sa.Boolean),
        )
        assert await _hidden_shared_group_ids(session, (group,)) == {group.group_id}

    with monkeypatch.context() as mp:
        mp.setattr(
            run_group_visibility,
            "_job_visible",
            lambda _principal, *, benchmark_id=None: sa.cast(sa.null(), sa.Boolean),
        )
        assert await _hidden_shared_group_ids(session, (tl_group,)) == {
            tl_group.group_id
        }

    with monkeypatch.context() as mp:
        mp.setattr(run_group_visibility, "_audience_buckets", lambda _groups: [])
        assert await _hidden_shared_group_ids(session, (group, tl_group)) == {
            group.group_id,
            tl_group.group_id,
        }


async def test_readable_group_lists_fails_closed_on_null_or_missing_access(
    session, users, monkeypatch
) -> None:
    """A NULL trial, trial-less job, or row access answer counts as withheld in (2)."""
    from ge_api.services import sync_reads

    group, _task, _job, _source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    tl_group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _add_group_job(session, tl_group, tasks[0])

    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    selections = [
        GroupListSelection(custom_benchmark_id=group.custom_benchmark_id),
        GroupListSelection(custom_benchmark_id=benchmark.benchmark_id),
    ]
    baseline = await readable_group_lists(session, reader, selections)
    assert {r.id for r in baseline if r.kind == "run_group_withheld"} == set()

    with monkeypatch.context() as mp:
        mp.setattr(
            run_group_visibility,
            "trial_visible_to",
            lambda _principal, *, benchmark_id=None: sa.cast(sa.null(), sa.Boolean),
        )
        # A NULL plain check falls through to the full one, which answers NULL too.
        mp.setattr(
            run_group_visibility,
            "trial_plainly_visible_to",
            lambda _principal: sa.cast(sa.null(), sa.Boolean),
        )
        with_null_trial = await readable_group_lists(session, reader, selections)
        assert (
            SyncResource(kind="run_group_withheld", id=group.group_id)
            in with_null_trial
        )

    with monkeypatch.context() as mp:
        mp.setattr(
            run_group_visibility,
            "_job_visible",
            lambda _principal, *, benchmark_id=None: sa.cast(sa.null(), sa.Boolean),
        )
        with_null_job = await readable_group_lists(session, reader, selections)
        assert (
            SyncResource(kind="run_group_withheld", id=tl_group.group_id)
            in with_null_job
        )

    with monkeypatch.context() as mp:
        mp.setattr(
            sync_reads,
            "group_list_trial_data_query",
            lambda _principal, _sources: sa.select(
                sa.literal(group.group_id, sa.Uuid),
                sa.literal(group.custom_benchmark_id, sa.Uuid),
                sa.literal(False),
                sa.cast(sa.null(), sa.Boolean),
            ),
        )
        with_null_answer = await readable_group_lists(session, reader, selections)
        assert (
            SyncResource(kind="run_group_withheld", id=group.group_id)
            in with_null_answer
        )


async def test_readable_group_lists_skips_lineage_for_plainly_visible_trials(
    session, users, monkeypatch
) -> None:
    """A trial the plain check admits never evaluates the full predicate, whose
    shared-run lineage per trial held Zero's authorize for minutes."""
    group, _task, _job, _source, _voids = await _group_with_local_source(
        session, rewards=(0.99,), void_count=0
    )
    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    selections = [GroupListSelection(custom_benchmark_id=group.custom_benchmark_id)]
    # Division by zero on any real row: the read fails if this predicate is evaluated.
    monkeypatch.setattr(
        run_group_visibility,
        "trial_visible_to",
        lambda _principal, *, benchmark_id=None: (
            (sa.literal(1) / sa.cast(Trial.trial_id.is_(None), sa.Integer)) == 1
        ),
    )
    allowed = await readable_group_lists(session, reader, selections)
    assert SyncResource(kind="run_group_list", id=group.group_id) in allowed
    assert SyncResource(kind="run_group_withheld", id=group.group_id) not in allowed
