"""Review regressions at the generated-task trust and owner-deletion boundaries."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_skill2env_portfolio import generated_task

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.db.tables.skill2env import (
    Skill2EnvShareRequest,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
)
from ge_api.services.owned_run_deletion import preview_owned_deletion
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def owned_trial(session, task, *, purged=False):
    """Create one owner's terminal job and exact-task trial as production writes it."""
    job = JobSubmission(
        submitted_by=task.contributor_id,
        task_id=task.task_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        purged_at=datetime.now(UTC) if purged else None,
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        task_id=task.task_id,
        task_digest=task.digest,
        trial_name="selected",
        task_name=task.qualified_name,
        agent_name="codex",
        submitted_by=task.contributor_id,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return job, trial


async def test_skillhub_query_limit_returns_documented_422(client, users):
    """An overlong catalog query is rejected before invoking the source parser."""
    response = await client.get(
        "/skill2env/skillhub",
        params={"q": "x" * 201},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 422


async def test_configuration_efforts_match_conversion_contract(
    client, users, monkeypatch
):
    """The UI must not offer reasoning efforts rejected by conversion admission."""
    import ge_api.routers.skill2env as routes
    from ge_core.plugins.skill2env.contracts import GenerationOptions

    monkeypatch.setattr(routes, "MAX_UPLOAD_BYTES", 1024)
    response = await client.get("/skill2env/config", headers=as_user("dev-contributor"))
    assert response.status_code == 200
    config = response.json()
    defaults = GenerationOptions()
    assert config["max_upload_bytes"] == 1024
    assert config["default_model"] == defaults.model
    assert config["default_effort"] == defaults.reasoning_effort
    choices = config["reasoning_efforts"]
    assert "xhigh" in choices and "ultra" not in choices
    for effort in choices:
        assert GenerationOptions(reasoning_effort=effort).reasoning_effort == effort


async def test_sharing_refuses_trial_of_purged_owned_run(client, session, users):
    """Deletion tombstones cannot become selectable evidence in a sharing request."""
    task = await generated_task(session, users)
    _, trial = await owned_trial(session, task, purged=True)
    response = await client.post(
        f"/skill2env/tasks/{task.task_id}/sharing-requests",
        headers=as_user(task.contributor_id),
        json={"selected_trial_ids": [str(trial.trial_id)]},
    )
    assert response.status_code == 422, response.text
    assert not await session.scalar(sa.select(Skill2EnvShareRequest.request_id))


async def test_preview_pressure_is_isolated_per_owner(isolated_engine):
    """One owner's previews cannot exhaust another owner's capacity."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import RunPurgePreviewToken, User
    from ge_api.services.run_purge import _consume_preview, _token_sha256
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            User(user_id=owner, role=Role.CONTRIBUTOR)
            for owner in ("dev-contributor", "dev-reviewer")
        )
        await session.flush()
        own = JobSubmission(
            submitted_by="dev-contributor",
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
        )
        other = JobSubmission(
            submitted_by="dev-reviewer",
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
        )
        session.add_all([own, other])
        await session.flush()
        preview = await preview_owned_deletion(session, "dev-reviewer", [other.job_id])
        reviewer_token = _token_sha256(preview["preview_token"])
        await session.commit()
        for _ in range(257):
            await preview_owned_deletion(session, "dev-contributor", [own.job_id])
            await session.commit()
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(RunPurgePreviewToken)
                .where(RunPurgePreviewToken.owner_id == "dev-contributor")
            )
            <= 5
        )
        retained = await session.get(RunPurgePreviewToken, reviewer_token)
        assert retained is not None and retained.owner_id == "dev-reviewer"
        assert retained.job_ids == [other.job_id]
        consumed = await _consume_preview(
            session, preview["preview_token"], owner_id="dev-reviewer"
        )
        assert consumed.job_ids == (other.job_id,)
        assert not await session.scalar(
            sa.select(RunPurgePreviewToken.token_sha256).where(
                RunPurgePreviewToken.token_sha256 == reviewer_token
            )
        )


async def test_direct_bundle_successor_inherits_generated_containment(session, users):
    """A direct successor inherits lineage without a validation receipt."""
    task = await generated_task(session, users)
    successor = Task(
        org=task.org,
        name=task.name,
        version=2,
        digest="sha256:" + "d" * 64,
        title="Edited",
        contributor_id=task.contributor_id,
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(successor)
    await session.flush()
    origin = await session.get(Skill2EnvTaskOrigin, successor.task_id)
    assert origin is not None and origin.source_task_id == task.task_id
    assert origin.validated_at is None and origin.security_approved_at is None


async def test_withdrawal_retry_preserves_first_timestamp(client, session, users):
    """A retry of withdrawal leaves the original audit timestamp unchanged."""
    task = await generated_task(session, users)
    row = Skill2EnvShareRequest(
        owner_id=task.contributor_id,
        task_id=task.task_id,
        digest=task.digest,
        selected_trial_ids=[],
        status="pending",
    )
    session.add(row)
    await session.flush()
    headers = as_user(task.contributor_id)
    first = await client.post(
        f"/skill2env/sharing-requests/{row.request_id}/withdraw", headers=headers
    )
    assert first.status_code == 200
    stamp = row.withdrawn_at
    assert stamp is not None
    second = await client.post(
        f"/skill2env/sharing-requests/{row.request_id}/withdraw", headers=headers
    )
    assert second.status_code == 200
    assert row.withdrawn_at == stamp


@pytest.mark.parametrize(
    "fault",
    [
        "job",
        "request_job",
        "request_owner",
        "snapshot",
        "options",
        "owner",
        "source",
        "revision",
        "duplicate",
        "missing",
        "evidence",
        "later_missing",
        "receipt_job_id",
        "receipt_variant",
        "receipt_archive_digest",
        "receipt_oracle_reward",
        "receipt_nop_reward",
        "receipt_oracle_exceptions",
        "receipt_nop_exceptions",
        "receipt_schema_valid",
        "receipt_quality_check_passed",
    ],
)
async def test_import_refuses_untrusted_candidates_without_portfolio_rows(
    session, users, bundle_dir, bundle_storage, fault
):
    """Receipt failures refuse every candidate before importing tasks."""
    import json

    from test_skill2env_portfolio import conversion_fixture

    from ge_api.services.skill2env import Skill2EnvRefused, complete_generation

    job, generation, request, result, evidence = await conversion_fixture(
        session, users, bundle_dir, bundle_storage
    )
    if fault == "job":
        result.job_id = uuid4()
    elif fault == "request_job":
        job.harbor_job_config = {
            "skill2env": request.model_copy(update={"job_id": uuid4()}).model_dump(
                mode="json"
            )
        }
    elif fault == "request_owner":
        job.harbor_job_config = {
            "skill2env": request.model_copy(
                update={"owner_id": "dev-reviewer"}
            ).model_dump(mode="json")
        }
    elif fault == "snapshot":
        source = await session.get(Skill2EnvSource, generation.source_id)
        source.snapshot = {**source.snapshot, "name": "changed-snapshot"}
    elif fault == "options":
        generation.options = {**generation.options, "model": "changed-model"}
    elif fault == "owner":
        result.owner_id = "dev-reviewer"
    elif fault == "source":
        result.source_bundle_digest = "b" * 64
    elif fault == "revision":
        result.converter_revision = "b" * 40
    elif fault == "duplicate":
        result.candidates.append(result.candidates[0].model_copy())
    elif fault == "missing":
        result.candidates[0].evidence_digest = None
    elif fault == "later_missing":
        result.candidates.append(
            result.candidates[0].model_copy(
                update={"variant": 1, "evidence_digest": None}
            )
        )
    else:
        field = (
            fault.removeprefix("receipt_")
            if fault.startswith("receipt_")
            else "task_digest"
        )
        evidence[field] = {
            "job_id": str(uuid4()),
            "variant": 4,
            "task_digest": "sha256:" + "e" * 64,
            "archive_digest": "sha256:" + "e" * 64,
            "oracle_reward": 0,
            "nop_reward": 1,
            "oracle_exceptions": 1,
            "nop_exceptions": 1,
            "schema_valid": False,
            "quality_check_passed": True,
        }[field]
        obj = await bundle_storage.put_bytes(
            json.dumps(evidence).encode(), content_type="application/json"
        )
        result.candidates[0].evidence_digest = obj.digest
    with pytest.raises(Skill2EnvRefused):
        await complete_generation(session, bundle_storage, job, result)
    assert not await session.scalar(sa.select(Task.task_id))
    assert not await session.scalar(sa.select(Skill2EnvTaskOrigin.task_id))


@pytest.mark.parametrize(
    "fault", [None, "task", "digest", "archive", "frozen", "failed", "infra_failed"]
)
async def test_revalidation_updates_only_the_frozen_owned_version(
    session, users, bundle_dir, bundle_storage, fault
):
    """Revalidation renews only the exact task and archive frozen at admission."""
    from test_skill2env_portfolio import conversion_fixture

    from ge_api.services.skill2env import Skill2EnvRefused, complete_generation

    job, generation, request, result, _ = await conversion_fixture(
        session, users, bundle_dir, bundle_storage
    )
    candidate = result.candidates[0]
    task = await generated_task(session, users)
    task.archive_digest = candidate.archive_digest
    await session.delete(await session.get(Skill2EnvTaskOrigin, task.task_id))
    await session.flush()
    task.digest = candidate.task_digest
    await session.flush()
    origin = Skill2EnvTaskOrigin(
        task_id=task.task_id,
        digest=task.digest,
        generation_id=generation.generation_id,
        source_task_id=None,
    )
    session.add(origin)
    await session.flush()
    request = request.model_copy(
        update={
            "revalidate_task_id": task.task_id,
            "revalidate_task_digest": task.digest,
            "revalidate_archive_digest": task.archive_digest,
        }
    )
    pinned = {
        "task_id": str(task.task_id),
        "digest": task.digest,
        "archive_digest": task.archive_digest,
        "owner_id": task.contributor_id,
        "variant": 0,
    }
    if fault in ("task", "digest", "archive"):
        pinned[
            {"task": "task_id", "digest": "digest", "archive": "archive_digest"}[fault]
        ] = str(uuid4()) if fault == "task" else "sha256:" + "e" * 64
    elif fault == "frozen":
        request = request.model_copy(
            update={"revalidate_task_digest": "sha256:" + "e" * 64}
        )
    job.harbor_job_config = {
        "skill2env": request.model_dump(mode="json"),
        "skill2env_revalidate": pinned,
    }
    if fault in {"failed", "infra_failed"}:
        candidate.status = fault
        candidate.reason_code = (
            "harbor_quality_failed" if fault == "failed" else "storage_unavailable"
        )
        candidate.archive_digest = candidate.task_digest = candidate.evidence_digest = (
            None
        )
        completed = await complete_generation(session, bundle_storage, job, result)
        assert completed.candidates[0].status == fault
        assert generation.candidates[0]["reason_code"] == candidate.reason_code
        assert generation.completed_at is not None and generation.stage == "completed"
        assert origin.validated_at is None and origin.evidence_digest is None
    elif fault:
        with pytest.raises(Skill2EnvRefused):
            await complete_generation(session, bundle_storage, job, result)
        assert origin.validated_at is None
    else:
        imported = await complete_generation(session, bundle_storage, job, result)
        assert imported.candidates[0].task_id == task.task_id
        assert origin.validated_at is not None
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1


@pytest.mark.parametrize(
    "fault", ["invalid", "list", "tokens_list", "short", "account"]
)
async def test_refused_rotation_preserves_selected_vault_material(
    session, users, tmp_path, fault
):
    """Invalid runtime rotations never replace the saved credential."""
    import json

    from test_skill2env_portfolio import credential_rotation_fixture

    from ge_api.services.skill2env import (
        Skill2EnvRefused,
        reconcile_generation_credential,
    )
    from ge_core.models.credential import CredentialShapeRejected
    from ge_core.scrubber import CredentialTooShort

    store, credential, job, original, rotated, _ = await credential_rotation_fixture(
        session, users, tmp_path, False
    )
    before_ref = credential.secret_ref
    if fault == "invalid":
        rotated = "invalid-json-runtime-rotation-with-enough-length"
    elif fault == "list":
        rotated = json.dumps(["runtime-rotation-with-enough-length"])
    elif fault == "tokens_list":
        rotated = json.dumps({"tokens": ["runtime-rotation-with-enough-length"]})
    elif fault == "short":
        rotated = json.dumps(
            {"tokens": {"access_token": "tiny", "refresh_token": "tiny"}}
        )
    else:
        obj = json.loads(rotated)
        obj["tokens"]["account_id"] = "foreign-account"
        rotated = json.dumps(obj)
    with pytest.raises((Skill2EnvRefused, CredentialShapeRejected, CredentialTooShort)):
        await reconcile_generation_credential(session, store, job, original, rotated)
    assert credential.secret_ref == before_ref
    assert await store.get(before_ref) == original


async def test_later_database_failure_retains_earlier_purge_audit(
    session, users, tmp_path, monkeypatch
):
    """Later rollback preserves earlier deletion and its durable audit."""
    import ge_api.services.owned_run_deletion as deletion
    from ge_api.db.tables import RunPurge, RunPurgeJobOutcome, TrialReward

    task = await generated_task(session, users)
    first, _ = await owned_trial(session, task)
    second, _ = await owned_trial(session, task)
    # The purge visits jobs in id order, and the ids are random.
    ids = sorted([first.job_id, second.job_id], key=str)
    deleted_files = []

    async def remove_bucket(job, *args):
        """Record irreversible output deletion before the later database failure."""
        deleted_files.append(job.job_id)
        return 3

    async def no_local(*args):
        """Keep byte accounting deterministic while testing transaction durability."""
        return 11

    execute = session.execute

    async def fail_second_delete(statement, *args, **kwargs):
        """Fail result deletion after the second job's files have gone."""
        if (
            len(deleted_files) == 2
            and isinstance(statement, sa.sql.dml.Delete)
            and statement.table.name == TrialReward.__tablename__
        ):
            raise sa.exc.SQLAlchemyError("injected database failure")
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(deletion, "_purge_bucket", remove_bucket)
    monkeypatch.setattr(deletion, "_purge_local", no_local)
    monkeypatch.setattr(session, "execute", fail_second_delete)
    preview = await deletion.preview_owned_deletion(session, task.contributor_id, ids)
    result = await deletion.delete_owned_runs(
        session,
        task.contributor_id,
        preview["preview_token"],
        live_relay_store=None,
        data_root=tmp_path,
    )
    assert result["deleted_job_ids"] == [ids[0]]
    assert result["failed_job_ids"] == [ids[1]]
    rows = list(
        await session.scalars(
            sa.select(RunPurgeJobOutcome).order_by(RunPurgeJobOutcome.purged.desc())
        )
    )
    assert len(rows) == 2 and rows[0].purged and not rows[1].purged
    assert rows[1].failed_step == "database"
    purge = await session.get(RunPurge, UUID(result["purge_id"]))
    assert purge.bucket_objects_deleted == 6 and purge.local_bytes_freed == 22
    assert (await session.get(JobSubmission, ids[0])).purged_at is not None
    assert (await session.get(JobSubmission, ids[1])).purged_at is None


def enable_conversion(api_app, tmp_path, backend="docker"):
    """Reuse production-shaped estate settings without launching a runner."""
    from test_skill2env_intake_feedback import _configure_gcp

    from ge_core.config import StorageSettings

    services = _configure_gcp(api_app, tmp_path)
    services.settings.skill2env.backend = backend
    if backend == "docker":
        services.settings.storage = StorageSettings(backend="local")


async def test_upload_streams_to_configured_disk_and_cleans_failure(
    client, api_app, session, users, tmp_path, monkeypatch
):
    """HTTP intake hands the parser a bounded disk archive and removes it on refusal."""
    from pathlib import Path

    import ge_core.plugins.skill2env.sources as sources
    from ge_core.plugins.skill2env.contracts import SkillSource

    enable_conversion(api_app, tmp_path)
    paths = []
    yielded = []

    from starlette.requests import Request

    async def forbid_body(self):
        """Reject eager request buffering at the actual ASGI endpoint."""
        raise AssertionError("ZIP intake must consume Request.stream(), not body()")

    monkeypatch.setattr(Request, "body", forbid_body)

    async def preview(storage, archive, *, before_store):
        """Inspect a staged path while returning a valid selectable source snapshot."""
        assert isinstance(archive, Path) and archive.read_bytes() == b"zip-chunks"
        paths.append(archive)
        snapshots = [
            SkillSource(
                source_kind="upload",
                skill_path="demo",
                name="demo",
                manifest_digest="sha256:" + "f" * 64,
                bundle_digest="a" * 64,
                file_count=1,
                size_bytes=10,
            )
        ]
        await before_store(snapshots)
        return snapshots

    async def chunks():
        """Exercise incremental request streaming instead of an eager bytes upload."""
        for chunk in (b"zip-", b"chunks"):
            yielded.append(chunk)
            yield chunk

    monkeypatch.setattr(sources, "preview_upload", preview)
    response = await client.post(
        "/skill2env/sources/upload",
        headers=as_user("dev-contributor"),
        content=chunks(),
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["source_id"]
    assert paths[0].is_relative_to(tmp_path) and not paths[0].exists()

    async def refused(storage, archive, *, before_store):
        """Reject unsafe ZIP input after it was staged without keeping the file."""
        paths.append(archive)
        raise ValueError("invalid ZIP")

    monkeypatch.setattr(sources, "preview_upload", refused)
    response = await client.post(
        "/skill2env/sources/upload",
        headers=as_user("dev-contributor"),
        content=chunks(),
    )
    assert response.status_code == 422 and not paths[-1].exists()
    import ge_api.routers.skill2env as routes

    monkeypatch.setattr(routes, "MAX_UPLOAD_BYTES", 3)
    yielded.clear()
    response = await client.post(
        "/skill2env/sources/upload",
        headers=as_user("dev-contributor"),
        content=chunks(),
    )
    assert response.status_code == 413
    assert yielded == [b"zip-"]
    assert not list(
        (api_app.state.services.settings.bundle_root / "skill2env-intake").glob(
            "upload-*"
        )
    )


@pytest.mark.parametrize("backend", ["gcpbatch", "docker"])
@pytest.mark.parametrize("with_project", [False, True])
async def test_submit_replay_cancel_and_revalidate_owner_boundaries(
    client, api_app, session, users, tmp_path, monkeypatch, backend, with_project
):
    """HTTP admission freezes source and credential with private lifecycle actions."""
    from datetime import timedelta

    from test_skill2env_portfolio import credential_rotation_fixture

    import ge_api.services.credentials as credentials
    from ge_api.db.tables import JobCredential
    from ge_api.db.tables.skill2env import Skill2EnvGeneration

    enable_conversion(api_app, tmp_path, backend)
    task = await generated_task(session, users)
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    parent = await session.get(Skill2EnvGeneration, origin.generation_id)
    _, credential, _, _, _, _ = await credential_rotation_fixture(
        session, users, tmp_path, False
    )
    from ge_api.testing import seed_cli_listing

    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-5", ["low", "medium"])],
    )
    for prior in await session.scalars(sa.select(JobSubmission)):
        prior.status = RunStatus.SUCCEEDED
    credential.expires_at = datetime.now(UTC) + timedelta(days=3)
    refreshed = []

    async def refresh(session, store, *, user_id, credential_ids):
        """Prove preflight refresh is reached only after live catalog validation."""
        refreshed.extend(credential_ids)
        return []

    monkeypatch.setattr(credentials, "preflight_refresh", refresh)
    headers = as_user(task.contributor_id)
    body = {
        "source_id": str(parent.source_id),
        "credential_id": str(credential.credential_id),
        "model": "gpt-5",
        "reasoning_effort": "low",
        "idempotency_key": "request-1",
    }
    if with_project:
        body.update(
            project={
                "repository_url": "https://github.com/theskumar/python-dotenv",
                "commit": "2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6",
                "comparison_commit": "751f8c148222e58aa173c83c4e5e6cfccb2cc124",
            },
            assignment="Review the actual diff and cite actionable defects.",
        )
    invalid = await client.post(
        "/skill2env/generations",
        headers=headers,
        json={**body, "model": "foreign-model"},
    )
    assert invalid.status_code == 409 and not refreshed
    unsupported = await client.post(
        "/skill2env/generations",
        headers=headers,
        json={**body, "reasoning_effort": "max"},
    )
    assert unsupported.status_code == 409 and not refreshed
    submitted = await client.post("/skill2env/generations", headers=headers, json=body)
    assert submitted.status_code == 201, submitted.text
    response = submitted.json()
    assert refreshed == [credential.credential_id]
    blocked = await client.post(
        "/skill2env/generations",
        headers=headers,
        json={**body, "idempotency_key": "another-request"},
    )
    assert blocked.status_code == 409 and refreshed == [credential.credential_id]
    persisted = await session.scalar(
        sa.select(Skill2EnvGeneration).where(
            Skill2EnvGeneration.generation_id == UUID(response["generation_id"])
        )
    )
    if with_project:
        assert persisted.options["project"] == body["project"]
        assert response["options"]["project"] == body["project"]
        changed = await client.post(
            "/skill2env/generations",
            headers=headers,
            json={
                **body,
                "project": {
                    **body["project"],
                    "commit": body["project"]["comparison_commit"],
                },
            },
        )
        assert changed.status_code == 409
    else:
        persisted.options = {
            key: value
            for key, value in persisted.options.items()
            if key not in {"project", "assignment"}
        }
        await session.flush()
    replay = await client.post("/skill2env/generations", headers=headers, json=body)
    assert (
        replay.status_code == 201
        and replay.json()["generation_id"] == response["generation_id"]
    )
    conflict = await client.post(
        "/skill2env/generations",
        headers=headers,
        json={**body, "reasoning_effort": "medium"},
    )
    assert conflict.status_code == 409 and refreshed == [credential.credential_id]
    job = await session.get(JobSubmission, UUID(response["job_id"]))
    assert job.environment == backend
    if with_project:
        assert (
            job.harbor_job_config["skill2env"]["options"]["project"] == body["project"]
        )
        assert (
            job.harbor_job_config["skill2env"]["options"]["assignment"]
            == body["assignment"]
        )
    assert (
        job.harbor_job_config["skill2env"]["source"]
        == (
            await session.get(
                Skill2EnvSource,
                parent.source_id,
            )
        ).snapshot
    )
    assert (
        await session.scalar(
            sa.select(JobCredential.credential_id).where(
                JobCredential.job_id == job.job_id
            )
        )
        == credential.credential_id
    )
    denied = await client.post(
        f"/skill2env/generations/{response['generation_id']}/cancel",
        headers=as_user("dev-reviewer"),
    )
    assert denied.status_code == 404
    cancelled = await client.post(
        f"/skill2env/generations/{response['generation_id']}/cancel", headers=headers
    )
    assert cancelled.status_code == 200 and job.cancel_requested_at is not None
    job.status = RunStatus.CANCELLED
    task.archive_digest = "sha256:" + "d" * 64
    denied = await client.post(
        f"/skill2env/tasks/{task.task_id}/revalidate", headers=as_user("dev-reviewer")
    )
    assert denied.status_code == 404
    validation = await client.post(
        f"/skill2env/tasks/{task.task_id}/revalidate", headers=headers
    )
    assert validation.status_code == 201, validation.text
    vjob = await session.get(JobSubmission, UUID(validation.json()["job_id"]))
    assert vjob.environment == backend
    frozen = vjob.harbor_job_config["skill2env"]
    assert (
        frozen["revalidate_task_id"] == str(task.task_id)
        and frozen["revalidate_task_digest"] == task.digest
        and frozen["revalidate_archive_digest"] == task.archive_digest
    )
    assert vjob.harbor_job_config["skill2env_revalidate"]["archive_digest"] == (
        task.archive_digest
    )
    assert not list(
        await session.scalars(
            sa.select(JobCredential).where(JobCredential.job_id == vjob.job_id)
        )
    )
    blocked = await client.post(
        f"/skill2env/tasks/{task.task_id}/revalidate", headers=headers
    )
    assert blocked.status_code == 409 and refreshed == [credential.credential_id]


@pytest.mark.parametrize("path", ["insert", "link"])
async def test_direct_successor_cannot_publish_without_review(session, users, path):
    """Insertion and superseded links enforce publication review."""
    from sqlalchemy.exc import DBAPIError

    task = await generated_task(session, users)
    with pytest.raises(DBAPIError, match="security approval"):
        async with session.begin_nested():
            successor = Task(
                org=task.org,
                name=task.name if path == "insert" else "unrelated",
                version=2,
                digest="sha256:" + "e" * 64,
                title="Edited",
                contributor_id=task.contributor_id,
                visibility=TaskVisibility.SHARED,
                state=ReviewState.DRAFT,
            )
            session.add(successor)
            await session.flush()
            if path == "link":
                task.superseded_by_task_id = successor.task_id
                await session.flush()
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1


async def test_linked_private_successor_receives_lineage(session, users):
    """A successor inserted under a different name receives containment when linked."""
    task = await generated_task(session, users)
    successor = Task(
        org=task.org,
        name="renamed",
        version=2,
        digest="sha256:" + "e" * 64,
        title="Edited",
        contributor_id=task.contributor_id,
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.DRAFT,
    )
    session.add(successor)
    await session.flush()
    assert await session.get(Skill2EnvTaskOrigin, successor.task_id) is None
    task.superseded_by_task_id = successor.task_id
    await session.flush()
    origin = await session.get(Skill2EnvTaskOrigin, successor.task_id)
    assert origin.source_task_id == task.task_id
    assert origin.validated_at is None and origin.security_approved_at is None


async def test_pending_trial_share_serializes_against_owner_purge(
    isolated_engine, tmp_path, monkeypatch
):
    """Purge rechecks sharing evidence committed while its job lock was blocked."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import ge_api.services.owned_run_deletion as deletion
    from ge_api.db.tables import User
    from ge_api.routers.skill2env import SharingRequest, request_sharing
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        setup.add(
            User(user_id="dev-contributor", role=Role.CONTRIBUTOR, display_name="Owner")
        )
        await setup.flush()
        task = await generated_task(setup, None)
        job, trial = await owned_trial(setup, task)
        task_id, trial_id, job_id = task.task_id, trial.trial_id, job.job_id
        await setup.commit()
        preview = await deletion.preview_owned_deletion(
            setup, "dev-contributor", [job_id]
        )
        await setup.commit()
    touched = []

    async def should_not_delete(*args):
        """Record unexpected output deletion after sharing evidence appears."""
        touched.append(True)
        return 0

    monkeypatch.setattr(deletion, "_purge_bucket", should_not_delete)
    async with factory() as sharing, factory() as purge:
        principal = Principal(
            user_id="dev-contributor", role=Role.CONTRIBUTOR, display_name="Owner"
        )
        request = await request_sharing(
            task_id, SharingRequest(selected_trial_ids=[trial_id]), principal, sharing
        )
        assert request["status"] == "pending"
        sharing_pid = await sharing.scalar(sa.text("SELECT pg_backend_pid()"))
        purge_pid = await purge.scalar(sa.text("SELECT pg_backend_pid()"))
        pending = asyncio.create_task(
            deletion.delete_owned_runs(
                purge,
                "dev-contributor",
                preview["preview_token"],
                live_relay_store=None,
                data_root=tmp_path,
            )
        )
        try:
            async with isolated_engine.connect() as connection:
                observer = await connection.execution_options(
                    isolation_level="AUTOCOMMIT"
                )
                async with asyncio.timeout(5):
                    while not await observer.scalar(
                        sa.text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE pid = :purge_pid AND wait_event_type = 'Lock' "
                            "AND :sharing_pid = ANY(pg_blocking_pids(pid)) "
                            "AND query ILIKE 'SELECT job_submissions.%' "
                            "AND EXISTS (SELECT 1 FROM pg_locks "
                            "WHERE pid = :purge_pid "
                            "AND relation = 'job_submissions'::regclass "
                            "AND mode = 'RowShareLock' AND granted))"
                        ),
                        {"purge_pid": purge_pid, "sharing_pid": sharing_pid},
                    ):
                        assert not pending.done(), "purge never waited for sharing"
                        await asyncio.sleep(0.01)
            await sharing.commit()
            with pytest.raises(ValueError, match="changed"):
                await asyncio.wait_for(pending, timeout=5)
        finally:
            pending.cancel()
            await sharing.rollback()
            await asyncio.gather(pending, return_exceptions=True)
    assert not touched


async def test_later_import_failure_rolls_back_all_candidate_writes(
    session, users, bundle_dir, bundle_storage, monkeypatch
):
    """A later import failure leaves no partial portfolio or drafts."""
    import json

    from test_skill2env_portfolio import conversion_fixture

    import ge_api.services.skill2env as conversion
    from ge_api.db.tables import DraftRevision, TaskDraft

    job, _, _, result, evidence = await conversion_fixture(
        session, users, bundle_dir, bundle_storage
    )
    evidence = {**evidence, "variant": 1}
    stored = await bundle_storage.put_bytes(
        json.dumps(evidence).encode(), content_type="application/json"
    )
    result.candidates.append(
        result.candidates[0].model_copy(
            update={"variant": 1, "evidence_digest": stored.digest}
        )
    )
    mint = conversion.mint_task_from_revision
    calls = 0

    async def fail_later(*args, **kwargs):
        """Fail the second mint after writing the first task and origin."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise conversion.Skill2EnvRefused(
                "injected second candidate import failure"
            )
        return await mint(*args, **kwargs)

    monkeypatch.setattr(conversion, "mint_task_from_revision", fail_later)
    with pytest.raises(conversion.Skill2EnvRefused, match="second candidate"):
        await conversion.complete_generation(session, bundle_storage, job, result)
    for model in (Task, Skill2EnvTaskOrigin, TaskDraft, DraftRevision):
        assert await session.scalar(sa.select(sa.func.count()).select_from(model)) == 0
    assert all(candidate.task_id is None for candidate in result.candidates)


async def test_owner_preview_is_scoped_and_consumed_once_across_sessions(
    isolated_engine, tmp_path, monkeypatch
):
    """An owner token survives a new session and allows one concurrent confirm."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import ge_api.services.owned_run_deletion as deletion
    from ge_api.db.tables import User
    from ge_api.services.run_purge import PreviewExpired, _consume_preview
    from ge_core.ports.identity import Role

    async def no_files(*args):
        """Model asynchronous local deletion without accessing real run files."""
        await asyncio.sleep(0.05)
        return 0

    monkeypatch.setattr(deletion, "_purge_bucket", no_files)
    monkeypatch.setattr(deletion, "_purge_local", no_files)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        setup.add(
            User(user_id="dev-contributor", role=Role.CONTRIBUTOR, display_name="Owner")
        )
        await setup.flush()
        job = JobSubmission(
            submitted_by="dev-contributor",
            kind="harbor_run",
            harbor_job_config={},
            status=RunStatus.SUCCEEDED,
        )
        setup.add(job)
        await setup.flush()
        setup.add(Job(job_id=job.job_id, harbor_payload={}))
        await setup.flush()
        job_id = job.job_id
        preview = await deletion.preview_owned_deletion(
            setup, "dev-contributor", [job_id]
        )
        await setup.commit()
    async with factory() as foreign:
        with pytest.raises(ValueError, match="expired"):
            await deletion.delete_owned_runs(
                foreign,
                "dev-reviewer",
                preview["preview_token"],
                live_relay_store=None,
                data_root=tmp_path,
            )
    async with factory() as admin:
        with pytest.raises(PreviewExpired):
            await _consume_preview(admin, preview["preview_token"])

    async def confirm():
        """Use an independent connection, as another API replica would."""
        async with factory() as session:
            try:
                return await deletion.delete_owned_runs(
                    session,
                    "dev-contributor",
                    preview["preview_token"],
                    live_relay_store=None,
                    data_root=tmp_path,
                )
            except ValueError as exc:
                return str(exc)

    results = await asyncio.gather(confirm(), confirm())
    assert sum(isinstance(result, dict) for result in results) == 1
    assert any(
        isinstance(result, str) and "deletion preview expired" in result
        for result in results
    )
    async with factory() as verify:
        assert (await verify.get(JobSubmission, job_id)).purged_at is not None


def test_skill2env_downgrade_refuses_to_remove_generated_lineage(database_url):
    """Rollback cannot erase a generated task's publication containment."""
    import asyncio

    from alembic import command
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from test_migrations import _alembic_config, temporary_migrated_database
    from test_skill2env_portfolio import generated_task

    from ge_api.db.tables import User
    from ge_core.ports.identity import Role

    with temporary_migrated_database(database_url, purpose="skill2env-rollback") as url:

        async def seed_lineage():
            """Persist the generated task shape used by private portfolio admission."""
            engine = create_async_engine(url)
            try:
                async with async_sessionmaker(engine)() as session:
                    session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
                    await session.flush()
                    await generated_task(session, None)
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(seed_lineage())
        with pytest.raises(
            RuntimeError,
            match="cannot downgrade: Skill2Env records or owner-scoped previews exist",
        ):
            command.downgrade(_alembic_config(url), "3b8d5f2a0c6e")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT count(*) FROM skill2env_task_origins")
                    )
                    == 1
                )
        finally:
            engine.dispose()


@pytest.mark.parametrize("surface", ["listing", "rfq"])
@pytest.mark.parametrize("operation", ["insert", "update"])
async def test_marketplace_writes_refuse_unapproved_generated_tasks(
    session, users, surface, operation
):
    """Direct inserts and reassignment cannot expose an unapproved generated version."""
    from sqlalchemy.exc import DBAPIError

    from ge_api.db.tables import Listing, Rfq, RfqSubmission
    from ge_core.models.market import LicenseKind

    task = await generated_task(session, users)
    ordinary = Task(
        org="ordinary",
        name="reviewed",
        digest="sha256:" + "c" * 64,
        title="Reviewed",
        contributor_id=task.contributor_id,
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.SHARED,
    )
    session.add(ordinary)
    await session.flush()
    if surface == "listing":
        row = Listing(
            task_id=ordinary.task_id,
            contributor_id=task.contributor_id,
            title="Reviewed",
            price_usd_cents=100,
            license=LicenseKind.NON_EXCLUSIVE,
        )
    else:
        rfq = Rfq(
            lab_id="dev-lab",
            title="Review",
            spec_markdown="Review code",
            target_volume=1,
            price_band_min_usd_cents=0,
            price_band_max_usd_cents=100,
        )
        session.add(rfq)
        await session.flush()
        row = RfqSubmission(
            rfq_id=rfq.rfq_id,
            contributor_id=task.contributor_id,
            task_id=ordinary.task_id,
        )
    if operation == "update":
        session.add(row)
        await session.flush()
    with pytest.raises(DBAPIError, match="security approval"):
        async with session.begin_nested():
            row.task_id = task.task_id
            session.add(row)
            await session.flush()


@pytest.mark.parametrize("visibility", [TaskVisibility.PRIVATE, TaskVisibility.SHARED])
async def test_revision_successor_preserves_generated_lineage(
    session, users, visibility
):
    """A revision of a generated base stays contained even when renamed."""
    from sqlalchemy.exc import DBAPIError

    from ge_api.db.tables import DraftRevision, TaskDraft

    task = await generated_task(session, users)
    revision_id, draft_id = uuid4(), uuid4()
    digest = "sha256:" + "e" * 64
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=task.contributor_id,
        org="renamed",
        name="revision",
        base_task_id=task.task_id,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        sequence=1,
        harbor_digest=digest,
        manifest_digest="sha256:" + "d" * 64,
        created_by=task.contributor_id,
    )
    session.add_all([draft, revision])
    await session.flush()
    successor = Task(
        org=draft.org,
        name=draft.name,
        title="Revision",
        digest=digest,
        archive_digest=revision.manifest_digest,
        source_draft_revision_id=revision_id,
        contributor_id=task.contributor_id,
        visibility=visibility,
        state=ReviewState.DRAFT,
    )
    if visibility is TaskVisibility.SHARED:
        with pytest.raises(DBAPIError, match="security approval"):
            async with session.begin_nested():
                session.add(successor)
                await session.flush()
    else:
        session.add(successor)
        await session.flush()
        origin = await session.get(Skill2EnvTaskOrigin, successor.task_id)
        assert origin.source_task_id == task.task_id
        assert origin.validated_at is None and origin.security_approved_at is None


def test_unused_skill2env_schema_roundtrip_removes_all_guards(database_url):
    """An unused schema can roll back without leaving publication functions behind."""
    from alembic import command
    from test_migrations import _alembic_config, temporary_migrated_database

    with temporary_migrated_database(
        database_url, purpose="skill2env-roundtrip"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "3b8d5f2a0c6e")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.connect() as connection:
                assert not connection.scalar(
                    sa.text(
                        "SELECT EXISTS(SELECT 1 FROM pg_proc WHERE proname IN "
                        "('guard_skill2env_task', 'guard_skill2env_exposure'))"
                    )
                )
        finally:
            engine.dispose()
        command.upgrade(config, "head")


@pytest.mark.parametrize("fault", ["request_job", "request_owner", "generation_owner"])
async def test_prepare_refuses_crossed_conversion_identities(
    session, users, bundle_dir, bundle_storage, fault
):
    """Recovery refuses mismatched identities before changing durable stage."""
    from test_skill2env_portfolio import conversion_fixture

    from ge_api.services.skill2env import Skill2EnvRefused, prepare_generation

    job, generation, request, _, _ = await conversion_fixture(
        session, users, bundle_dir, bundle_storage
    )
    if fault == "generation_owner":
        generation.owner_id = "dev-reviewer"
    else:
        request = request.model_copy(
            update={
                "job_id" if fault == "request_job" else "owner_id": uuid4()
                if fault == "request_job"
                else "dev-reviewer"
            }
        )
        job.harbor_job_config = {"skill2env": request.model_dump(mode="json")}
    before = generation.stage
    with pytest.raises(Skill2EnvRefused, match="identity mismatch"):
        await prepare_generation(session, bundle_storage, job)
    assert generation.stage == before
