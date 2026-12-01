"""Skill overlays at launch (2026-10-08): the job config injects the folders, the
run is its own configuration, and reads and replays carry the overlay."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    _benchmark,
    _children,
    _comparison,
    _request,
    _retry_policy,
    create_run_group_attempt_replacement,
)

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptSlot,
    RunGroupSummary,
    SkillOverlay,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, evaluation_config
from ge_api.services.jobs import task_job_config
from ge_api.services.run_group_summaries import refresh_group
from ge_api.services.runs import skill_overlay_read
from ge_api.services.skill_overlays import overlay_record
from ge_api.services.skill_overlays import overlay_skills as overlay_skills_for
from ge_api.services.visibility import private_job
from ge_api.testing import as_user, write_bundle
from ge_core.bundle import bundle_path, skill_reference
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OVERLAY = "sha256:" + "d" * 64
OTHER = "sha256:" + "e" * 64
#: Where the gcpbatch runner materialises bundles on its VM (`work / "bundles"`).
VM_BUNDLES = Path("/var/lib/ge-batch/work/bundles")


def _codex_trial(skills: list[str] | None) -> dict:
    """A retained codex trial whose agent config carries *skills* as Harbor recorded
    them: the host paths the lane resolved, never the `cas:` references."""
    agent: dict = {"model_name": "openai/gpt-6-luna"}
    if skills is not None:
        agent["skills"] = skills
    return {
        "agent_info": {
            "name": "codex",
            "version": "0.156.0",
            "model_info": {"provider": "openai", "name": "gpt-6-luna"},
        },
        "config": {"agent": agent},
    }


def _paths(digest: str, *folders: str) -> list[str]:
    """The host paths of *folders* of overlay *digest*."""
    return [str(bundle_path(VM_BUNDLES, digest) / folder) for folder in folders]


def _identity(skills: list[str] | None) -> tuple[dict, str] | None:
    """The trial's configuration document and digest."""
    return evaluation_config(
        _codex_trial(skills), credential_source=CredentialSource.BYO_OAUTH
    )


def test_an_overlay_run_is_its_own_configuration() -> None:
    """The overlay's digest joins the identity, so an edited-prompt run never pools
    with the image's prompts, and the same overlay always lands together."""
    baseline = _identity(None)
    edited = _identity(_paths(OVERLAY, "review-security", "review-tests"))
    again = _identity(_paths(OVERLAY, "review-tests", "review-security"))
    other = _identity(_paths(OTHER, "review-security"))

    assert baseline is not None and edited is not None
    assert "skill_overlay" not in baseline[0]["agent_options"]
    assert edited[0]["agent_options"] == {"skill_overlay": OVERLAY}
    assert edited[1] != baseline[1]
    assert again is not None and again[1] == edited[1]
    assert other is not None and other[1] not in (baseline[1], edited[1])
    assert _identity([]) == baseline


def test_skills_from_anywhere_but_one_overlay_resolve_no_configuration() -> None:
    """A Harbor source string, a bare host folder, or two overlays mixed are not a
    launch the platform made, so the trial stays out of rounds."""
    assert _identity(["org/skills@v1"]) is None
    assert _identity(["/skills/review-security"]) is None
    assert _identity(_paths(OVERLAY, "a") + _paths(OTHER, "b")) is None


RECORD = {
    "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
    "manifest_digest": OVERLAY,
    "folders": ["review-orchestrator", "review-security"],
    "label": "tighter security prompt",
}


def test_the_job_config_injects_every_folder_into_every_agent() -> None:
    """Each agent entry names each folder by content, and the record of which overlay
    ran sits beside them, where Harbor ignores it and reads and retries find it."""
    subject = SimpleNamespace(archive_digest="sha256:" + "a" * 64)

    config = task_job_config(
        subject, agents=["codex", "claude-code"], skill_overlay=RECORD
    )
    plain = task_job_config(subject, agents=["codex"])

    skills = [
        skill_reference(OVERLAY, "review-orchestrator"),
        skill_reference(OVERLAY, "review-security"),
    ]
    assert config["agents"] == [
        {"name": "codex", "skills": skills},
        {"name": "claude-code", "skills": skills},
    ]
    assert config["skill_overlay"] == RECORD
    assert plain["agents"] == [{"name": "codex"}]
    assert "skill_overlay" not in plain


OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


async def _overlay(
    session, owner: str = OWNER, *, owner_only: bool = False
) -> SkillOverlay:
    """A stored overlay shaped as `store_skill_overlay` records one, or as a skill
    refinement records its private one when *owner_only*."""
    row = SkillOverlay(
        owner_only=owner_only,
        owner_id=owner,
        manifest_digest=OVERLAY,
        folders=["review-orchestrator", "review-security"],
        file_count=4,
        unpacked_bytes=83,
        label="tighter security prompt",
    )
    session.add(row)
    await session.commit()
    return row


async def _launch_request(session):
    """`_request` over a two-task benchmark, with *run* fields merged in."""
    dataset_id, tasks = await _benchmark(session, count=2)

    def request(key: str, run: dict | None = None) -> dict:
        """One group's body; *run* overrides the launch fields."""
        body = _request(dataset_id, tasks, key=key)
        body["run"] = {**body["run"], "n_attempts": 1, **(run or {})}  # type: ignore[dict-item]
        return body

    return request


async def test_a_run_group_launched_with_an_overlay_injects_it_in_every_child(
    client, session, users
) -> None:
    """Every child job's agents name the overlay's folders, and its config records
    the overlay so reads and retries carry it."""
    overlay = await _overlay(session)
    request = await _launch_request(session)

    created = await client.post(
        "/run-groups",
        json=request("overlay", {"skill_overlay_id": str(overlay.overlay_id)}),
        headers=as_user(OWNER),
    )

    assert created.status_code == 202, created.text
    children = await _children(session, created)
    assert len(children) == 2
    for child in children:
        assert child.harbor_job_config["agents"] == [
            {
                "name": "nop",
                "skills": [
                    skill_reference(OVERLAY, "review-orchestrator"),
                    skill_reference(OVERLAY, "review-security"),
                ],
            }
        ]
        assert child.harbor_job_config["skill_overlay"] == overlay_record(overlay)


async def test_an_overlay_the_caller_cannot_read_launches_nothing(
    client, session, users
) -> None:
    """Another user's overlay is not found, as reading it is, and no group is made."""
    overlay = await _overlay(session, owner=STRANGER)
    request = await _launch_request(session)

    refused = await client.post(
        "/run-groups",
        json=request("theirs", {"skill_overlay_id": str(overlay.overlay_id)}),
        headers=as_user(OWNER),
    )

    assert refused.status_code == 404, refused.text
    assert await session.scalar(sa.select(sa.func.count(RunGroup.group_id))) == 0


async def test_a_comparison_runs_the_images_skills_against_an_overlay(
    client, session, users
) -> None:
    """Same releases, different skills: a prompt A/B is a comparison of its own,
    while two siblings with the same skills are still refused."""
    overlay = await _overlay(session)
    request = await _launch_request(session)
    edited = {"skill_overlay_id": str(overlay.overlay_id)}

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "prompts", {}, edited),
        headers=as_user(OWNER),
    )
    same = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request, "prompts-same", {**edited}, {**edited, "n_attempts": 2}
        ),
        headers=as_user(OWNER),
    )

    assert created.status_code == 202, created.text
    base, overlaid = created.json()["groups"]
    (base_child, *_) = [
        await session.get(JobSubmission, UUID(c["job_id"])) for c in base["children"]
    ]
    (overlay_child, *_) = [
        await session.get(JobSubmission, UUID(c["job_id"]))
        for c in overlaid["children"]
    ]
    assert (
        base_child is not None and "skill_overlay" not in base_child.harbor_job_config
    )
    assert overlay_child is not None
    assert overlay_child.harbor_job_config["skill_overlay"]["overlay_id"] == str(
        overlay.overlay_id
    )
    assert same.status_code == 409, same.text
    assert "same harness releases and skills" in same.json()["detail"]


async def test_a_single_job_takes_an_overlay_as_a_run_group_does(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Parity with run groups: `/jobs` injects the caller's overlay and refuses one
    the caller cannot read."""
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "task"),
        )
    ).task
    mine = await _overlay(session)
    theirs = await _overlay(session, owner=STRANGER)
    body = {"task_id": str(task.task_id), "agents": ["nop"]}

    created = await client.post(
        "/jobs",
        json={**body, "skill_overlay_id": str(mine.overlay_id)},
        headers=as_user(OWNER),
    )
    refused = await client.post(
        "/jobs",
        json={**body, "skill_overlay_id": str(theirs.overlay_id)},
        headers=as_user(OWNER),
    )

    assert created.status_code == 202, created.text
    job = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert job is not None
    assert job.harbor_job_config["skill_overlay"] == overlay_record(mine)
    assert job.harbor_job_config["agents"][0]["skills"] == [
        skill_reference(OVERLAY, "review-orchestrator"),
        skill_reference(OVERLAY, "review-security"),
    ]
    assert refused.status_code == 404, refused.text


async def test_a_retried_child_keeps_the_overlay(client, session, users) -> None:
    """The replacement replays the source's frozen config, overlay and all, so a
    retry runs the same prompts the round is keyed on."""
    overlay = await _overlay(session)
    request = await _launch_request(session)
    created = await client.post(
        "/run-groups",
        json=request("overlay-retry", {"skill_overlay_id": str(overlay.overlay_id)}),
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text
    (source, *_) = await _children(session, created)
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"]),
            RunGroupAttemptSlot.task_id == source.task_id,
        )
        .limit(1)
    )
    assert slot is not None
    source.status = source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True

    retried = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        idempotency_key="overlay-retry-1",
        policy=_retry_policy(1, "0"),
        now=datetime.now(UTC),
    )

    replacement = await session.get(JobSubmission, retried.execution.job_id)
    assert replacement is not None
    assert replacement.harbor_job_config["skill_overlay"] == overlay_record(overlay)
    assert replacement.harbor_job_config["agents"] == source.harbor_job_config["agents"]


@pytest.mark.parametrize("stage", ["agent", "grader"])
async def test_a_retry_of_a_private_overlay_run_stays_private(
    client, session, users, stage
) -> None:
    """Both retry builders, the rerun and the regrade of retained output, keep a
    private overlay's record, so a report over the replacement stays owner-only."""
    overlay = await _overlay(session, owner_only=True)
    request = await _launch_request(session)
    created = await client.post(
        "/run-groups",
        json=request(f"private-{stage}", {"skill_overlay_id": str(overlay.overlay_id)}),
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text
    (source, *_) = await _children(session, created)
    assert private_job(source)
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"]),
            RunGroupAttemptSlot.task_id == source.task_id,
        )
        .limit(1)
    )
    assert slot is not None
    source.status = source.terminal_status = RunStatus.FAILED
    source.failure_stage = stage
    source.failure_retryable = True
    if stage == "grader":
        source.failure_reason = "capacity_unavailable"
        source.retained_output_ref = "cas:" + "a" * 64
    else:
        source.failure_reason = "bundle_unavailable"

    retried = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        idempotency_key=f"private-{stage}-1",
        policy=_retry_policy(1, "0"),
        now=datetime.now(UTC),
    )

    replacement = await session.get(JobSubmission, retried.execution.job_id)
    assert replacement is not None
    # A regrade drops the agents: this is how the two builders are told apart.
    assert ("agents" in replacement.harbor_job_config) is (stage == "agent")
    assert replacement.harbor_job_config["skill_overlay"] == overlay_record(overlay)
    assert private_job(replacement)


async def test_completing_a_round_replays_its_overlay(session, users) -> None:
    """A round keyed on an overlay is filled by runs of that overlay, or the replays
    land in a different configuration and the round never completes."""
    from ge_api.services.round_completion import _replayed_launch

    def job(config_extra: dict) -> SimpleNamespace:
        """A finished nop child as `_replayed_launch` reads it."""
        return SimpleNamespace(
            harbor_job_config={
                "agents": [{"name": "nop", "skills": overlay_skills_for(RECORD)}],
                "n_attempts": 1,
                **config_extra,
            },
            credentials=[],
            env=[],
            gateway_route=None,
            model_route=None,
            environment="docker",
            sandbox_project_id=None,
            sandbox_region=None,
            sandbox_machine_type=None,
            sandbox_provisioning_model=None,
            sandbox_disk_gib=None,
        )

    progress = SimpleNamespace(
        configuration=SimpleNamespace(
            harness="nop",
            harness_version="1.0.0",
            model_name="none",
            reasoning_effort=PROVIDER_DEFAULT,
            agent_options={"skill_overlay": OVERLAY},
        )
    )

    mine = await _overlay(session)
    record = overlay_record(mine)
    replayed = await _replayed_launch(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        job({"skill_overlay": record}),  # type: ignore[arg-type]
        progress.configuration,  # type: ignore[arg-type]
    )

    assert replayed.skill_overlay_id == mine.overlay_id


def test_a_run_read_names_the_overlay_and_ignores_a_malformed_record() -> None:
    """RunRead.skill_overlay mirrors the frozen record; a bad one reads as absent."""
    read = skill_overlay_read({"skill_overlay": RECORD})

    assert read is not None
    assert (read.label, read.folders) == (
        "tighter security prompt",
        ["review-orchestrator", "review-security"],
    )
    assert skill_overlay_read({}) is None
    assert skill_overlay_read({"skill_overlay": {"overlay_id": "x"}}) is None


async def test_a_run_group_read_names_its_overlay(client, session, users) -> None:
    """The group says which prompts ran, so the runs page tells A from B."""
    overlay = await _overlay(session)
    request = await _launch_request(session)

    created = await client.post(
        "/run-groups",
        json=request("overlay-read", {"skill_overlay_id": str(overlay.overlay_id)}),
        headers=as_user(OWNER),
    )
    plain = await client.post(
        "/run-groups", json=request("plain-read"), headers=as_user(OWNER)
    )

    assert created.json()["skill_overlay"] == {
        "overlay_id": str(overlay.overlay_id),
        "label": "tighter security prompt",
        "folders": ["review-orchestrator", "review-security"],
        "manifest_digest": OVERLAY,
    }
    assert plain.json()["skill_overlay"] is None


async def test_an_overlay_group_is_its_own_comparison_cohort(
    client, session, users
) -> None:
    """The comparison fingerprint keys a cohort; groups that ran other prompts are
    not one cohort, while a plain group keeps the digest it had before overlays."""
    overlay = await _overlay(session)
    request = await _launch_request(session)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request, "cohorts", {}, {"skill_overlay_id": str(overlay.overlay_id)}
        ),
        headers=as_user(OWNER),
    )

    assert created.status_code == 202, created.text
    base, overlaid = created.json()["groups"]
    assert (
        base["comparison_fingerprint"]["digest"]
        != overlaid["comparison_fingerprint"]["digest"]
    )


async def test_completing_another_users_overlay_round_uses_the_callers_copy(
    session, users
) -> None:
    """The source job may be another contributor's; their overlay is not the caller's
    to launch, so the replay takes the caller's own upload of the same content."""
    from ge_api.services.round_completion import (
        RoundCompletionRefused,
        _replayed_launch,
    )

    theirs = await _overlay(session, owner=STRANGER)
    source = SimpleNamespace(
        harbor_job_config={
            "agents": [{"name": "nop", "skills": overlay_skills_for(RECORD)}],
            "n_attempts": 1,
            "skill_overlay": overlay_record(theirs),
        },
        credentials=[],
        env=[],
        gateway_route=None,
        model_route=None,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
        sandbox_disk_gib=None,
    )
    progress = SimpleNamespace(
        configuration=SimpleNamespace(
            harness="nop",
            harness_version="1.0.0",
            model_name="none",
            reasoning_effort=PROVIDER_DEFAULT,
            agent_options={"skill_overlay": OVERLAY},
        )
    )
    caller = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)

    with pytest.raises(RoundCompletionRefused, match="se skills push"):
        await _replayed_launch(session, caller, source, progress.configuration)  # type: ignore[arg-type]
    mine = await _overlay(session)
    replayed = await _replayed_launch(session, caller, source, progress.configuration)  # type: ignore[arg-type]

    assert replayed.skill_overlay_id == mine.overlay_id


async def test_a_comparison_of_two_uploads_of_the_same_skills_is_refused(
    client, session, users
) -> None:
    """Two uploads of one folder are two ids with one digest, and a launch injects by
    digest, so comparing them would run the same prompts twice."""
    first = await _overlay(session)
    second = await _overlay(session)
    request = await _launch_request(session)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "same-skills",
            {"skill_overlay_id": str(first.overlay_id)},
            {"skill_overlay_id": str(second.overlay_id)},
        ),
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "same harness releases and skills" in refused.json()["detail"]


async def test_refresh_group_persists_skill_overlay_in_detail_and_gates_reads(
    client, session, users
) -> None:
    """Worker summary refresh resolves `group_skill_overlay` in SQL into `detail`
    only, leaving `summary` clean and hiding `skill_overlay` on non-owner reads."""
    overlay = await _overlay(session)
    request = await _launch_request(session)

    created = await client.post(
        "/run-groups",
        json=request(
            "overlay-summary-sql",
            {"agents": ["nop", "oracle"], "skill_overlay_id": str(overlay.overlay_id)},
        ),
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])

    assert await refresh_group(session, group_id) is True
    await session.flush()
    stored = await session.get(RunGroupSummary, group_id)
    assert stored is not None
    assert "skill_overlay" not in stored.summary
    assert stored.detail["skill_overlay"] == overlay_record(overlay)

    owner_read = await client.get(f"/run-groups/{group_id}", headers=as_user(OWNER))
    admin_read = await client.get(
        f"/run-groups/{group_id}", headers=as_user("dev-admin")
    )
    assert owner_read.status_code == 200
    assert owner_read.json()["skill_overlay"] == overlay_record(overlay)
    assert admin_read.status_code == 200
    assert admin_read.json()["skill_overlay"] == overlay_record(overlay)

    group_row = await session.get_one(RunGroup, group_id)
    group_row.owner_only = True
    await session.flush()
    private_admin_read = await client.get(
        f"/run-groups/{group_id}", headers=as_user("dev-admin")
    )
    assert private_admin_read.status_code == 404
