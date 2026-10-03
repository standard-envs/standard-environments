"""Exact-version admission and durable local generated-task image pins."""

import pytest
from test_skill2env_portfolio import generated_task

from ge_api.db.tables.skill2env import Skill2EnvTaskOrigin


async def test_unvalidated_generated_version_cannot_run_on_default_lane(
    session, users, bundle_storage
):
    """An edited generated version needs revalidation before any lane can run it."""
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    task = await generated_task(session, users)
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    origin.validated_at = None
    await session.flush()
    with pytest.raises(JobSubmissionRefused, match="revalidation"):
        await resolve_sandbox(
            None,
            settings=Settings(),
            storage=bundle_storage,
            task=task,
            session=session,
        )


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("fault", ["digest", "validated_at", "evidence_digest"])
async def test_generated_admission_requires_an_exact_complete_receipt(
    session, users, bundle_storage, group, fault
):
    """Both admission paths reject stale bytes and either missing receipt field."""
    from types import SimpleNamespace

    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.config import Settings

    task = await generated_task(session, users)
    subject = task
    if fault == "digest":
        subject = SimpleNamespace(
            task_id=task.task_id,
            digest="sha256:" + "c" * 64,
            archive_digest=task.archive_digest,
            org=task.org,
            state=task.state,
        )
    else:
        origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
        setattr(origin, fault, None)
        await session.flush()
    with pytest.raises(JobSubmissionRefused, match="revalidation"):
        if group:
            await resolve_run_group_sandboxes(
                SandboxSelection(provider="docker"),
                settings=Settings(),
                storage=bundle_storage,
                tasks=[subject],
                session=session,
            )
        else:
            await resolve_sandbox(
                None,
                settings=Settings(),
                storage=bundle_storage,
                task=subject,
                session=session,
            )


@pytest.mark.parametrize("selection", ["default", "docker", "group"])
async def test_validated_private_sources_run_locally(
    session, users, bundle_storage, tmp_path, monkeypatch, selection
):
    """Exact private receipts admit pinned dependencies through the bounded builder."""
    from contextlib import asynccontextmanager

    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.config import Settings

    task = await generated_task(session, users)
    task.archive_digest = "sha256:" + "d" * 64
    await session.flush()
    root = tmp_path / "bundle"
    (root / "environment").mkdir(parents=True)
    pinned = "docker.io/library/alpine@sha256:" + "b" * 64
    (root / "environment/Dockerfile").write_text("FROM alpine:3\n")
    (root / "task.toml").write_text(
        'schema_version="1.3"\n[task]\nname="generated"\n'
        '[metadata.ge]\nimage_policy="on_demand"\n'
        '[metadata.ge.build_network]\nmode="none"\n'
        f'[metadata.ge.source_images]\n"alpine:3"="{pinned}"\n'
    )

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """Expose the persisted task's admission files."""
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    arguments = dict(
        settings=Settings(_env_file=None), storage=bundle_storage, session=session
    )
    if selection == "group":
        outcomes = await resolve_run_group_sandboxes(
            SandboxSelection(provider="docker"), tasks=[task], **arguments
        )
        outcome = outcomes[0]
    else:
        outcome = await resolve_sandbox(
            None if selection == "default" else SandboxSelection(provider="docker"),
            task=task,
            **arguments,
        )
    assert outcome == ("docker", {"source_build_images": {"alpine:3": pinned}})


async def test_local_source_pins_survive_job_persistence(session, users, tmp_path):
    """A worker recovers the admitted builder pins after reloading the queued job."""
    from ge_api.services.jobs import submit_task_job
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await generated_task(session, users)
    task.archive_digest = "sha256:" + "d" * 64
    images = {"alpine:3": "docker.io/library/alpine@sha256:" + "b" * 64}
    job = await submit_task_job(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="docker",
        environment_kwargs={"source_build_images": images},
    )
    await session.refresh(job)
    assert job.environment_kwargs == {"source_build_images": images}
    replay = await submit_task_job(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="docker",
        environment_kwargs={"source_build_images": images},
    )
    assert replay.job_id == job.job_id


async def test_generated_admission_batches_exact_receipts_once(
    session, users, monkeypatch
):
    """A batch reads origins once and validates each subject's exact digest."""
    from sqlalchemy import event

    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    task = await generated_task(session, users)
    task.archive_digest = "sha256:" + "d" * 64
    task.runtime_verifier_environment_mode = "separate"
    task.runtime_has_explicit_steps = False
    task.runtime_image_references = []
    await session.flush()
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    queries = []

    def count_selects(connection, cursor, statement, parameters, context, executemany):
        """Count origin reads without retaining query parameters."""
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement)

    event.listen(session.bind.sync_engine, "before_cursor_execute", count_selects)
    try:
        resolved = await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=Settings(),
            tasks=[task] * 50,
            session=session,
        )
    finally:
        event.remove(session.bind.sync_engine, "before_cursor_execute", count_selects)
    assert resolved == [("gcpbatch", {"project_id": "p", "region": "r"})] * 50
    assert len(queries) == 1
