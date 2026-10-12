"""An author-scoped version builds on demand without a receipt; trust only records
the local gate's scores, and nothing wider than the author's rungs runs unreviewed."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from ge_api.db.tables import Rfq, RfqSubmission, Task, ValidityGateResult
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, write_bundle

PINNED = "docker.io/library/python@sha256:" + "b" * 64
HELPER = "us-central1-docker.pkg.dev/test-project/ge/egress@sha256:" + "e" * 64
GATE = {"nop_reward": 0.0, "oracle_reward": 1.0}


def on_demand_bundle(root, *, on_demand=True, canary=False):
    """The shared corpus task, building its environment from an approved base."""
    write_bundle(root, name="acme/reviewed-change", canary=canary)
    if on_demand:
        with (root / "task.toml").open("a") as toml:
            toml.write(
                '\n[metadata.ge]\nimage_policy = "on_demand"\n'
                '[metadata.ge.build_network]\nmode = "none"\n'
                f'[metadata.ge.source_images]\n"python:3.12-slim" = "{PINNED}"\n'
            )
    return root


async def upload(client, root, *, visibility="private"):
    """Upload *root* as dev-contributor, move it to *visibility*, return its id."""
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["task"]["task_id"]
    if visibility is not None:
        moved = await client.patch(
            f"/tasks/{task_id}/visibility",
            json={"visibility": visibility},
            headers=as_user("dev-contributor"),
        )
        assert moved.status_code == 200, moved.text
    return task_id


async def trust(client, task_id, evidence=GATE, user="dev-contributor"):
    """POST the trust route as *user*."""
    return await client.post(
        f"/tasks/{task_id}/trust",
        json={"evidence": evidence},
        headers=as_user(user),
    )


async def docker_admission(session, bundle_storage, monkeypatch, task):
    """Resolve the Docker lane for *task* with a pinned egress helper configured."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    settings = Settings(_env_file=None)
    settings.gcpbatch.egress_sidecar_image = HELPER
    return await resolve_sandbox(
        SandboxSelection(provider="docker"),
        settings=settings,
        storage=bundle_storage,
        task=task,
        session=session,
    )


async def test_a_private_version_builds_through_the_isolated_builder_without_trust(
    client, session, users, bundle_storage, tmp_path, monkeypatch
):
    """No receipt needed: the launch checks its bases and builds it like Skill2Env."""
    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    task = await session.get(Task, UUID(task_id))
    environment, kwargs = await docker_admission(
        session, bundle_storage, monkeypatch, task
    )
    assert environment == "docker"
    assert kwargs["source_build_images"] == {"python:3.12-slim": PINNED}


async def test_an_authors_draft_revision_builds_through_the_isolated_builder(
    client, session, users, bundle_storage, tmp_path, monkeypatch
):
    """A draft is always its submitter's own bytes: it builds like their versions."""
    from uuid import uuid4

    from ge_api.services.jobs import DraftRunSubject

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    task = await session.get(Task, UUID(task_id))
    for slot in (None, task.task_id):
        draft = DraftRunSubject(
            task_id=slot,
            draft_id=uuid4(),
            draft_revision_id=uuid4(),
            archive_digest=task.archive_digest,
            digest="sha256:" + "d" * 64,
            org=task.org,
        )
        _, kwargs = await docker_admission(session, bundle_storage, monkeypatch, draft)
        assert kwargs["source_build_images"] == {"python:3.12-slim": PINNED}


async def test_a_version_that_failed_the_schema_check_does_not_build(
    client, session, users, bundle_storage, tmp_path, monkeypatch
):
    """The server's schema check still stands between an author's bytes and a build."""
    from ge_api.services.jobs import JobSubmissionRefused

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    task = await session.get(Task, UUID(task_id))
    gate = await session.get(ValidityGateResult, task.task_id)
    gate.schema_valid = False
    await session.flush()
    with pytest.raises(JobSubmissionRefused, match="accepted task version"):
        await docker_admission(session, bundle_storage, monkeypatch, task)


async def test_admission_binds_the_exact_digest(
    client, session, users, bundle_storage, tmp_path, monkeypatch
):
    """Other bytes under the same task id are never admitted."""
    from ge_api.services.jobs import JobSubmissionRefused

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    task = await session.get(Task, UUID(task_id))
    other = SimpleNamespace(
        task_id=task.task_id,
        digest="sha256:" + "c" * 64,
        archive_digest=task.archive_digest,
        org=task.org,
        state=task.state,
    )
    with pytest.raises(JobSubmissionRefused, match="accepted task version"):
        await docker_admission(session, bundle_storage, monkeypatch, other)


@pytest.mark.parametrize(
    ("case", "detail"),
    [
        ("nop-scored", "nop did not score 0.0"),
        ("no-oracle", "oracle did not score 1.0"),
        ("not-on-demand", "declares no [metadata.ge]"),
        ("schema", "server's schema check"),
        ("benchmark", "runs only after review"),
    ],
)
async def test_trust_refusals_name_the_failed_condition(
    client, session, users, tmp_path, case, detail
):
    """Each precondition refuses with a 409 that says which one failed."""
    evidence = dict(GATE)
    if case == "nop-scored":
        evidence["nop_reward"] = 1.0
    elif case == "no-oracle":
        evidence["oracle_reward"] = None
    root = on_demand_bundle(tmp_path / "b", on_demand=case != "not-on-demand")
    task_id = await upload(client, root, visibility=None)
    task = await session.get(Task, UUID(task_id))
    if case != "benchmark":
        task.visibility = type(task.visibility).PRIVATE
    else:
        task.visibility = type(task.visibility).BENCHMARK
    if case == "schema":
        gate = await session.get(ValidityGateResult, task.task_id)
        gate.schema_valid = False
    await session.flush()
    response = await trust(client, task_id, evidence)
    assert response.status_code == 409, response.text
    assert detail in response.json()["detail"]


async def test_only_the_author_may_trust(client, session, users, tmp_path):
    """A collaborator who can see the version still cannot vouch for its bytes."""
    task_id = await upload(client, on_demand_bundle(tmp_path / "b"), visibility=None)
    task = await session.get(Task, UUID(task_id))
    task.visibility = type(task.visibility).SHARED
    await session.flush()
    granted = await client.post(
        f"/tasks/{task_id}/shares",
        json={"user_id": "dev-dev"},
        headers=as_user("dev-contributor"),
    )
    assert granted.status_code == 201, granted.text
    response = await trust(client, task_id, user="dev-dev")
    assert response.status_code == 409
    assert "author" in response.json()["detail"]


async def test_a_wider_visibility_stops_admission_until_narrowed_again(
    client, session, users, bundle_storage, tmp_path, monkeypatch
):
    """A version builds unreviewed only while the author keeps it private or shared."""
    from ge_api.services.jobs import JobSubmissionRefused

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    task = await session.get(Task, UUID(task_id))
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
    session.add(
        RfqSubmission(
            rfq_id=rfq.rfq_id, contributor_id=task.contributor_id, task_id=task.task_id
        )
    )
    await session.flush()
    task.visibility = type(task.visibility).RFQ_SUBMITTED
    await session.flush()
    with pytest.raises(JobSubmissionRefused, match="accepted task version"):
        await docker_admission(session, bundle_storage, monkeypatch, task)
    task.visibility = type(task.visibility).PRIVATE
    await session.flush()
    _, kwargs = await docker_admission(session, bundle_storage, monkeypatch, task)
    assert kwargs["source_build_images"] == {"python:3.12-slim": PINNED}


@pytest.mark.parametrize("value", [True, 1, "1.0"])
async def test_oracle_evidence_must_be_the_number_one(client, users, tmp_path, value):
    """A boolean, an int or a string never stands in for an oracle reward of 1.0."""
    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    response = await trust(client, task_id, {"nop_reward": 0.0, "oracle_reward": value})
    assert response.status_code == 409
    assert "oracle did not score 1.0" in response.json()["detail"]


async def test_a_skill2env_generated_version_is_refused_trust(
    client, session, users, tmp_path
):
    """Admission ignores owner trust for generated versions, so trust is refused."""
    from ge_api.db.tables import (
        JobSubmission,
        Skill2EnvGeneration,
        Skill2EnvSource,
        Skill2EnvTaskOrigin,
    )
    from ge_core.plugins.skill2env.contracts import (
        GenerationInput,
        GenerationOptions,
        SkillSource,
    )
    from ge_core.ports.runner import RunStatus

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))
    task = await session.get(Task, UUID(task_id))
    source_model = SkillSource(
        source_kind="upload",
        skill_path="demo",
        name="demo",
        manifest_digest="sha256:" + "f" * 64,
        bundle_digest="a" * 64,
        file_count=1,
        size_bytes=10,
    )
    source = Skill2EnvSource(
        owner_id="dev-contributor",
        manifest_digest=source_model.manifest_digest,
        snapshot=source_model.model_dump(mode="json"),
    )
    session.add(source)
    await session.flush()
    job = JobSubmission(
        submitted_by="dev-contributor",
        kind="skill2env_generate",
        harbor_job_config={},
        status=RunStatus.SUCCEEDED,
    )
    session.add(job)
    await session.flush()
    job.harbor_job_config = {
        "skill2env": GenerationInput(
            job_id=job.job_id, owner_id="dev-contributor", source=source_model
        ).model_dump(mode="json")
    }
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        owner_id="dev-contributor",
        source_id=source.source_id,
        idempotency_key="trust-refusal",
        options=GenerationOptions().model_dump(mode="json"),
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()

    refused = await trust(client, task_id)
    assert refused.status_code == 409
    assert "Skill2Env" in refused.json()["detail"]


@pytest.mark.parametrize("error", ["missing", "corrupt"])
async def test_unreadable_stored_bytes_are_a_named_refusal(
    client, users, tmp_path, monkeypatch, error
):
    """A missing or corrupt stored bundle is a 409 the author can read, not a 500."""
    from contextlib import asynccontextmanager

    from ge_api.services import owner_trust
    from ge_core.bundle import CorruptBundleObject

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))

    @asynccontextmanager
    async def broken(storage, digest):
        """Fail the way the CAS reader does for this case."""
        if error == "missing":
            raise FileNotFoundError(digest)
        raise CorruptBundleObject("environment/Dockerfile", digest)
        yield

    monkeypatch.setattr(owner_trust, "admission_view", broken)
    refused = await trust(client, task_id)
    assert refused.status_code == 409
    assert "stored bundle" in refused.json()["detail"]


async def test_trust_answers_503_when_task_storage_cannot_be_reached(
    client, session, users, tmp_path, monkeypatch, api_app
):
    """Review (PR storage-503): trust opens the same admission view as a launch."""
    from contextlib import asynccontextmanager

    import requests
    from google.auth.exceptions import TransportError

    task_id = await upload(client, on_demand_bundle(tmp_path / "b"))

    @asynccontextmanager
    async def dropped(_storage, _digest):
        """The store's token refresh lost its route."""
        raise TransportError(requests.exceptions.ConnectionError("No route to host"))
        yield  # pragma: no cover - never reached

    monkeypatch.setattr("ge_api.services.owner_trust.admission_view", dropped)
    # Production's store is GCS; the test store answers as it would.
    monkeypatch.setattr(
        api_app.state.services.storage,
        "is_transient",
        lambda error: isinstance(error, TransportError),
    )

    response = await trust(client, task_id)

    assert response.status_code == 503, response.text
    assert "retry in a moment" in response.json()["detail"]
