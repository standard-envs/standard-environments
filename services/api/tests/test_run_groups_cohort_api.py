"""Run-group cohort contracts: which groups pool together and who may read them."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _finish_with_receipt_evidence,
    _request,
    _request_with_retry,
    _retry_policy,
    create_run_group_attempt_replacement,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptSlot,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _private_benchmark(
    session,
    tasks,
    *,
    owner: str,
    name: str,
    contributor: str | None = None,
    shared_with: str | None = None,
) -> str:
    """Commit a custom benchmark of private `tasks` owned by `owner`, editable by
    `shared_with` when given, and return its id."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=name,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        task.visibility = TaskVisibility.PRIVATE
        if contributor is not None:
            task.contributor_id = contributor
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    if shared_with is not None:
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=shared_with,
                granted_by=owner,
                can_edit=True,
            )
        )
    await session.commit()
    return str(benchmark.benchmark_id)


async def _finished_groups(
    client, session, benchmark_id: str, tasks, submitters, *, key: str
) -> dict[str, str]:
    """Launch and finish one group per submitter on the custom benchmark, and
    return each submitter's group id."""
    groups = {}
    for submitter in submitters:
        body = _request(UUID(benchmark_id), tasks, key=f"{key}-{submitter}")
        body["custom_benchmark_id"] = body.pop("dataset_id")
        launched = await client.post(
            "/run-groups", json=body, headers=as_user(submitter)
        )
        assert launched.status_code == 202, launched.text
        await _finish_with_receipt_evidence(session, launched.json(), tasks)
        groups[submitter] = launched.json()["group_id"]
    return groups


async def test_receipt_eligible_groups_pool_across_attributed_users(
    client, session, users
) -> None:
    """Pool compatible attributed runs while excluding another owner’s private group."""
    dataset_id, tasks = await _benchmark(session, count=1)
    first = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="first-owner"),
        headers=as_user(USER),
    )
    second = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="second-owner"),
        headers=as_user("dev-reviewer"),
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert (
        first.json()["comparison_fingerprint"]
        == second.json()["comparison_fingerprint"]
    )
    await _finish_with_receipt_evidence(session, first.json(), tasks)
    await _finish_with_receipt_evidence(session, second.json(), tasks)

    response = await client.get(
        f"/run-groups/{first.json()['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    expected_members = sorted(
        [
            {
                "group_id": first.json()["group_id"],
                "submitted_by": USER,
                "created_at": first.json()["created_at"],
            },
            {
                "group_id": second.json()["group_id"],
                "submitted_by": "dev-reviewer",
                "created_at": second.json()["created_at"],
            },
        ],
        key=lambda member: (member["created_at"], member["group_id"]),
    )
    assert response.json() == {
        "comparison_fingerprint": first.json()["comparison_fingerprint"],
        "contributor_count": 2,
        "run_count": 2,
        "limit": 50,
        "offset": 0,
        "members": expected_members,
    }
    hidden = await client.get(
        f"/run-groups/{first.json()['group_id']}/cohort",
        headers=as_user("dev-reviewer"),
    )
    assert hidden.status_code == 404
    paged = await client.get(
        f"/run-groups/{first.json()['group_id']}/cohort",
        params={"limit": 1, "offset": 1},
        headers=as_user(USER),
    )
    assert paged.status_code == 200, paged.text
    assert paged.json()["run_count"] == 2
    assert paged.json()["contributor_count"] == 2
    assert paged.json()["limit"] == 1
    assert paged.json()["offset"] == 1
    assert paged.json()["members"] == expected_members[1:]
    private = await session.get(RunGroup, UUID(second.json()["group_id"]))
    private.owner_only = True
    await session.commit()
    for reader in (USER, "dev-admin"):
        restricted = await client.get(
            f"/run-groups/{first.json()['group_id']}/cohort", headers=as_user(reader)
        )
        assert restricted.status_code == 200, restricted.text
        assert restricted.json()["run_count"] == 1
        assert [member["group_id"] for member in restricted.json()["members"]] == [
            first.json()["group_id"]
        ]


# Review finding shown invalid: the docstring names no ticket because comments and
# docstrings here carry no issue references; the commit history keeps the link.
@pytest.mark.parametrize("closing", ["unpublish", "revoke"])
async def test_a_closed_benchmarks_cohort_keeps_only_groups_the_viewer_reads(
    client, session, users, closing
) -> None:
    """A cohort opened from either account's group holds the viewer's own groups;
    a closed benchmark drops the other account's from it and from the group list."""
    _, tasks = await _benchmark(session, count=1)
    benchmark_id = await _private_benchmark(
        session,
        tasks,
        owner="dev-admin",
        name="Community cohort",
        shared_with=USER if closing == "revoke" else None,
    )
    if closing == "unpublish":
        published = await client.post(
            f"/custom-benchmarks/{benchmark_id}/publish", headers=as_user("dev-admin")
        )
        assert published.status_code == 200, published.text
    groups = await _finished_groups(
        client, session, benchmark_id, tasks, (USER, "dev-admin"), key="cohort"
    )
    mine, theirs = groups[USER], groups["dev-admin"]
    cohort = f"/run-groups/{mine}/cohort"

    shared = await client.get(cohort, headers=as_user(USER))
    assert shared.status_code == 200, shared.text
    assert {member["group_id"] for member in shared.json()["members"]} == {
        mine,
        theirs,
    }
    through_theirs = f"/run-groups/{theirs}/cohort"
    private = await session.get(RunGroup, UUID(mine))
    private.owner_only = True
    await session.commit()
    for opened in (cohort, through_theirs):
        both = await client.get(opened, headers=as_user(USER))
        assert both.status_code == 200, both.text
        assert {member["group_id"] for member in both.json()["members"]} == {
            mine,
            theirs,
        }
    if closing == "unpublish":
        ended = await client.post(
            f"/custom-benchmarks/{benchmark_id}/unpublish", headers=as_user("dev-admin")
        )
    else:
        ended = await client.delete(
            f"/custom-benchmarks/{benchmark_id}/shares/{USER}",
            headers=as_user("dev-admin"),
        )
    assert ended.status_code == (200 if closing == "unpublish" else 204), ended.text
    listed = await client.get(
        "/run-groups",
        params={"custom_benchmark_id": benchmark_id},
        headers=as_user(USER),
    )
    assert listed.status_code == 200, listed.text
    assert [group["group_id"] for group in listed.json()["items"]] == [mine]

    closed = await client.get(cohort, headers=as_user(USER))
    assert closed.status_code == 200, closed.text
    assert [member["group_id"] for member in closed.json()["members"]] == [mine]
    assert closed.json()["run_count"] == 1
    assert closed.json()["contributor_count"] == 1
    gone = await client.get(through_theirs, headers=as_user(USER))
    assert gone.status_code == 404, gone.text


# Review finding shown invalid: load_owned loads any custom benchmark for an admin,
# so an admin is never denied the benchmark itself and there is no denial to show.
async def test_an_admins_custom_benchmark_cohort_keeps_every_group_after_a_revoke(
    client, session, users
) -> None:
    """An admin with no ownership or share still reads every account's groups in
    a private custom benchmark's cohort after another account's share is revoked."""
    _, tasks = await _benchmark(session, count=1)
    benchmark_id = await _private_benchmark(
        session,
        tasks,
        owner=USER,
        name="Private cohort",
        contributor=USER,
        shared_with="dev-reviewer",
    )
    groups = await _finished_groups(
        client, session, benchmark_id, tasks, (USER, "dev-reviewer"), key="admin"
    )
    revoked = await client.delete(
        f"/custom-benchmarks/{benchmark_id}/shares/dev-reviewer",
        headers=as_user(USER),
    )
    assert revoked.status_code == 204, revoked.text

    reviewer = await client.get(
        f"/run-groups/{groups['dev-reviewer']}/cohort",
        headers=as_user("dev-reviewer"),
    )
    assert reviewer.status_code == 200, reviewer.text
    assert [member["group_id"] for member in reviewer.json()["members"]] == [
        groups["dev-reviewer"]
    ]
    admin = await client.get(
        f"/run-groups/{groups[USER]}/cohort", headers=as_user("dev-admin")
    )
    assert admin.status_code == 200, admin.text
    assert {member["group_id"] for member in admin.json()["members"]} == {
        groups[USER],
        groups["dev-reviewer"],
    }


async def test_near_match_and_ineligible_groups_do_not_enter_a_cohort(
    client, session, users
) -> None:
    """A changed attempt policy or harness keeps a group out of the cohort, and a
    cohort opened from a group whose runs have not finished answers 409."""
    dataset_id, tasks = await _benchmark(session, count=1)
    base_request = _request(dataset_id, tasks, key="base")
    near_request = _request(dataset_id, tasks, key="near-attempt-policy")
    near_run = near_request["run"]
    assert isinstance(near_run, dict)
    near_run["n_attempts"] = 3
    harness_request = _request(dataset_id, tasks, key="near-harness")
    harness_run = harness_request["run"]
    assert isinstance(harness_run, dict)
    harness_run["agents"] = ["oracle"]
    pending_request = _request(dataset_id, tasks, key="pending-same-fingerprint")
    base = await client.post("/run-groups", json=base_request, headers=as_user(USER))
    near = await client.post(
        "/run-groups", json=near_request, headers=as_user("dev-reviewer")
    )
    harness = await client.post(
        "/run-groups", json=harness_request, headers=as_user("dev-reviewer")
    )
    pending = await client.post(
        "/run-groups", json=pending_request, headers=as_user("dev-reviewer")
    )
    assert (
        base.status_code
        == near.status_code
        == harness.status_code
        == pending.status_code
        == 202
    )
    assert (
        base.json()["comparison_fingerprint"]
        == pending.json()["comparison_fingerprint"]
    )
    assert (
        base.json()["comparison_fingerprint"] != near.json()["comparison_fingerprint"]
    )
    assert (
        base.json()["comparison_fingerprint"]
        != harness.json()["comparison_fingerprint"]
    )
    await _finish_with_receipt_evidence(session, base.json(), tasks)
    await _finish_with_receipt_evidence(session, near.json(), tasks)
    await _finish_with_receipt_evidence(session, harness.json(), tasks)

    response = await client.get(
        f"/run-groups/{base.json()['group_id']}/cohort", headers=as_user(USER)
    )
    pending_anchor = await client.get(
        f"/run-groups/{pending.json()['group_id']}/cohort",
        headers=as_user("dev-reviewer"),
    )

    assert response.status_code == 200, response.text
    assert [member["group_id"] for member in response.json()["members"]] == [
        base.json()["group_id"]
    ]
    assert pending_anchor.status_code == 409


async def test_a_group_with_any_attestation_refusal_enters_the_cohort(
    client, session, users
) -> None:
    """An attestation stamp no longer keeps a finished group out of comparisons."""
    dataset_id, tasks = await _benchmark(session, count=1)
    groups = {}
    for key, owner in (
        ("attested", USER),
        ("unproven", "dev-reviewer"),
        ("refused", USER),
    ):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=f"evidence-{key}"),
            headers=as_user(owner),
        )
        assert created.status_code == 202, created.text
        groups[key] = created.json()
    await _finish_with_receipt_evidence(session, groups["attested"], tasks)
    for key, reason in (
        ("unproven", "verifier_isolation_unproven"),
        ("refused", "artifact_hmac_mismatch"),
    ):
        await _finish_with_receipt_evidence(
            session,
            groups[key],
            tasks,
            evidence={
                "_ge_evidence_authority": "invalid",
                "_ge_evidence_reason": reason,
            },
        )

    response = await client.get(
        f"/run-groups/{groups['attested']['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert {member["group_id"] for member in response.json()["members"]} == {
        groups["attested"]["group_id"],
        groups["unproven"]["group_id"],
        groups["refused"]["group_id"],
    }


async def test_a_group_whose_grade_did_not_complete_stays_out_of_the_cohort(
    client, session, users
) -> None:
    """With the stamp no longer a gate, an errored grade (a Batch grader that did
    not finish) must still keep its group out of comparisons."""
    dataset_id, tasks = await _benchmark(session, count=1)
    groups = {}
    for key in ("graded", "ungraded"):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=f"grade-{key}"),
            headers=as_user(USER),
        )
        assert created.status_code == 202, created.text
        groups[key] = created.json()
    await _finish_with_receipt_evidence(session, groups["graded"], tasks)
    await _finish_with_receipt_evidence(
        session,
        groups["ungraded"],
        tasks,
        evidence={
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "batch_grader_incomplete",
        },
        reward_status=RewardStatus.ERRORED,
    )

    response = await client.get(
        f"/run-groups/{groups['graded']['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert {member["group_id"] for member in response.json()["members"]} == {
        groups["graded"]["group_id"]
    }


async def test_an_unstamped_job_beside_an_attested_one_keeps_its_group_in_the_cohort(
    client, session, users
) -> None:
    """Pins the comparison's handling of a trial with no stamp: it is not a refusal."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="evidence-unstamped"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group = created.json()
    await _finish_with_receipt_evidence(session, group, tasks)
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id == UUID(group["children"][0]["job_id"]))
        .values(harbor_payload={})
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{group['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert [member["group_id"] for member in response.json()["members"]] == [
        group["group_id"]
    ]


async def test_partial_retry_keeps_complete_current_slot_receipts_eligible(
    client, session, users
) -> None:
    """A failed slot retried to a graded replacement keeps its group in the cohort."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="partial-retry-cohort",
            max_retries=1,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group = created.json()
    await _finish_with_receipt_evidence(session, group, tasks)
    source = await session.get(JobSubmission, UUID(group["children"][0]["job_id"]))
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == UUID(group["group_id"]))
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    assert source is not None and slot is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="partial-retry-cohort-slot",
        policy=_retry_policy(1, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, replacement_result.execution.job_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(Job(job_id=replacement.job_id, harbor_payload={}))
    replacement_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=replacement_trial_id,
            job_id=replacement.job_id,
            trial_name=f"receipt-{replacement.job_id}-0",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_evidence_authority": "host_attested"},
            finished_at=datetime.now(UTC),
        )
    )
    # As ingest writes a graded trial: its primary reward, scored.
    session.add(
        TrialReward(
            trial_id=replacement_trial_id,
            dimension="reward",
            value=1.0,
            status=RewardStatus.SCORED,
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{group['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["run_count"] == 1


async def test_a_retried_slots_ungraded_predecessor_does_not_bar_the_cohort(
    client, session, users
) -> None:
    """The source job stays current for its other slots, so the replaced slot's
    errored trial must not keep a fully regraded group out."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="retried-ungraded-cohort",
            max_retries=1,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group = created.json()
    await _finish_with_receipt_evidence(session, group, tasks)
    source = await session.get(JobSubmission, UUID(group["children"][0]["job_id"]))
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == UUID(group["group_id"]))
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    assert source is not None and slot is not None
    # The helper names each trial by its sample ordinal: error the replaced slot's.
    replaced = await session.scalar(
        sa.select(TrialReward)
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .where(Trial.trial_name == f"receipt-{source.job_id}-{slot.sample_ordinal}")
    )
    assert replaced is not None
    replaced.status, replaced.value = RewardStatus.ERRORED, None
    replaced.error, replaced.kind = "verifier failed", "verifier_error"
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retried-ungraded-cohort-slot",
        policy=_retry_policy(1, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, replacement_result.execution.job_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(Job(job_id=replacement.job_id, harbor_payload={}))
    replacement_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=replacement_trial_id,
            job_id=replacement.job_id,
            trial_name=f"receipt-{replacement.job_id}-0",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_evidence_authority": "host_attested"},
            finished_at=datetime.now(UTC),
        )
    )
    # As ingest writes a graded trial: its primary reward, scored.
    session.add(
        TrialReward(
            trial_id=replacement_trial_id,
            dimension="reward",
            value=1.0,
            status=RewardStatus.SCORED,
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{group['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["run_count"] == 1
