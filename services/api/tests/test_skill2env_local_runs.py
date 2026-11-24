"""Exact-version admission and durable local generated-task image pins."""

import pytest
from skill2env_support import generated_task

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
@pytest.mark.parametrize(
    "helper_kind", ["pinned", "tagged", "absent", "unreadable", "invalid"]
)
async def test_validated_private_sources_run_locally(
    session, users, bundle_storage, tmp_path, monkeypatch, selection, helper_kind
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
    settings = Settings(_env_file=None)
    from threading import current_thread
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.gcp_batch.registry import ImageResolveError

    helper = "us-central1-docker.pkg.dev/test-project/ge/egress@sha256:" + "e" * 64
    reference = helper if helper_kind == "pinned" else helper.split("@")[0] + ":main"
    if helper_kind == "absent":
        reference = None
    settings.gcpbatch.egress_sidecar_image = reference
    discoveries = []

    def credentials(**kwargs):
        """Credential discovery is off the API event loop and never uses real ADC."""
        assert current_thread().name != "MainThread"
        discoveries.append(kwargs)
        return object(), "test-project"

    resolver = AsyncMock(return_value=helper)
    if helper_kind == "unreadable":
        resolver.side_effect = ImageResolveError("registry unavailable")
    elif helper_kind == "invalid":
        resolver.return_value = helper.split("@")[0] + "@sha256:bad"
    monkeypatch.setattr("google.auth.default", credentials)
    monkeypatch.setattr(
        "ge_core.gcp_batch.registry.RegistryImageResolver",
        lambda **kwargs: SimpleNamespace(digest_for=resolver),
    )
    arguments = dict(settings=settings, storage=bundle_storage, session=session)

    async def resolve():
        """Exercise single launch and fanout with the same configured helper."""
        if selection == "group":
            outcomes = await resolve_run_group_sandboxes(
                SandboxSelection(provider="docker"), tasks=[task] * 50, **arguments
            )
            assert len(outcomes) == 50 and all(
                outcome == outcomes[0] for outcome in outcomes
            )
            return outcomes[0]
        return await resolve_sandbox(
            None if selection == "default" else SandboxSelection(provider="docker"),
            task=task,
            **arguments,
        )

    if helper_kind in {"absent", "unreadable", "invalid"}:
        with pytest.raises(JobSubmissionRefused, match="trusted egress image"):
            await resolve()
        return
    outcome = await resolve()
    if helper_kind == "tagged":
        resolver.assert_awaited_once_with(reference)
        assert len(discoveries) == 1
    else:
        resolver.assert_not_awaited()
        assert not discoveries

    from ge_core.gcp_batch.egress import sidecar_local_name

    assert outcome == (
        "docker",
        {
            "source_build_images": {"alpine:3": pinned},
            "images": {sidecar_local_name(): helper},
        },
    )


async def test_local_source_pins_survive_job_persistence(session, users, tmp_path):
    """A worker recovers the admitted builder pins after reloading the queued job."""
    from ge_api.services.jobs import submit_task_job
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    task = await generated_task(session, users)
    task.archive_digest = "sha256:" + "d" * 64
    from ge_core.gcp_batch.egress import sidecar_local_name

    images = {"alpine:3": "docker.io/library/alpine@sha256:" + "b" * 64}
    frozen = {
        "source_build_images": images,
        "images": {sidecar_local_name(): "registry.example/egress@sha256:" + "e" * 64},
    }
    job = await submit_task_job(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="docker",
        environment_kwargs=frozen,
        may_spend_owner_keys=False,
    )
    await session.refresh(job)
    assert job.environment_kwargs == frozen
    replay = await submit_task_job(
        session,
        task,
        meter=NoopCostMeter(MeterSettings()),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        environment="docker",
        environment_kwargs=frozen,
        may_spend_owner_keys=False,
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


async def test_runtime_receipt_policy_is_shared_by_single_and_grouped_admission(
    session, users, monkeypatch
):
    """Both launch paths consume the existing receipt service's batched verdict."""
    from unittest.mock import AsyncMock

    from ge_api.services import generated_task_receipts
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import _require_generated_validation

    task = await generated_task(session, users)
    receipts = AsyncMock(return_value={(task.task_id, task.digest): False})
    monkeypatch.setattr(generated_task_receipts, "runtime_validated_tasks", receipts)
    for tasks in ([task], [task] * 50):
        with pytest.raises(JobSubmissionRefused, match="revalidation"):
            await _require_generated_validation(session, tasks)
    assert receipts.await_count == 2


@pytest.mark.parametrize(
    "helper", [None, "us-central1-docker.pkg.dev/p/ge/egress:main"]
)
async def test_prebuilt_task_never_resolves_source_helper(
    session, users, bundle_storage, tmp_path, monkeypatch, helper
):
    """Prebuilt local runs remain independent of source-builder bootstrap settings."""
    from contextlib import asynccontextmanager

    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    task = await generated_task(session, users)
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    await session.delete(origin)
    # An ordinary task has no generated_origin mark and no Skill2EnvTaskOrigin row.
    task.generated_origin = None
    await session.flush()
    task.archive_digest = "sha256:" + "d" * 64
    root = tmp_path / "prebuilt"
    root.mkdir()
    image = "registry.example/base@sha256:" + "a" * 64
    (root / "task.toml").write_text(f'[environment]\ndocker_image="{image}"\n')

    @asynccontextmanager
    async def materialised(*args):
        """Expose the ordinary task's pinned prebuilt configuration."""
        yield root

    def credentials(**kwargs):
        """Any bootstrap lookup for this prebuilt task is a regression."""
        raise AssertionError("prebuilt task must not discover ADC")

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("google.auth.default", credentials)
    settings = Settings(_env_file=None)
    settings.gcpbatch.egress_sidecar_image = helper
    assert await resolve_sandbox(
        None, settings=settings, storage=bundle_storage, task=task, session=session
    ) == ("docker", {"images": {image: image}})


async def test_marked_version_without_origin_row_is_refused(
    session, users, bundle_storage
):
    """A generated_origin mark with no origin row is refused, never run as ordinary."""
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    task = await generated_task(session, users)
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    await session.delete(origin)
    await session.flush()
    with pytest.raises(JobSubmissionRefused, match="no valid Skill2Env receipt"):
        await resolve_sandbox(
            None,
            settings=Settings(_env_file=None),
            storage=bundle_storage,
            task=task,
            session=session,
        )
