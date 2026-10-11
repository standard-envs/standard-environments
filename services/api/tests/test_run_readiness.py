"""Run readiness on every task read (D1): the launch's own admission rule, read before a
launch; and an owner's re-push moving their live benchmarks to the new version."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from ge_api.db.tables import Task
from ge_api.schemas import RunAdmission
from ge_api.services.bundles import archive_dir
from ge_api.services.run_admission import _generated, run_readiness
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState

OWNER = "dev-contributor"
PINNED = "docker.io/library/python@sha256:" + "b" * 64
GATE = {"nop_reward": 0.0, "oracle_reward": 1.0}
BENCHMARK = {
    "name": "readiness",
    "description": "",
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


def _on_demand(root):
    """The corpus task, building its environment from an approved base."""
    write_bundle(root, name="acme/reviewed-change")
    with (root / "task.toml").open("a") as toml:
        toml.write(
            '\n[metadata.ge]\nimage_policy = "on_demand"\n'
            '[metadata.ge.build_network]\nmode = "none"\n'
            f'[metadata.ge.source_images]\n"python:3.12-slim" = "{PINNED}"\n'
        )
    return root


async def _upload(client, root, *, visibility: str | None = "private") -> dict:
    """Upload *root* as the owner, move it to *visibility*, return the task read."""
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(OWNER),
    )
    assert response.status_code == 201, response.text
    task = response.json()["task"]
    if visibility is not None:
        moved = await client.patch(
            f"/tasks/{task['task_id']}/visibility",
            json={"visibility": visibility},
            headers=as_user(OWNER),
        )
        assert moved.status_code == 200, moved.text
    return task


async def _readiness(client, task_id: str) -> dict:
    """The task's readiness as its detail route reports it."""
    response = await client.get(f"/tasks/{task_id}", headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    return response.json()["run_readiness"]


async def test_an_on_demand_private_version_needs_trust_until_its_author_trusts_it(
    client, users, tmp_path
) -> None:
    """The read says what the launch would refuse, and why, before any launch."""
    task = await _upload(client, _on_demand(tmp_path / "task"))

    before = await _readiness(client, task["task_id"])
    assert before["runnable"] is False
    assert before["admission"] == RunAdmission.NEEDS_TRUST
    assert before["can_trust"] is True and "ge push --trust" in before["reason"]

    trusted = await client.post(
        f"/tasks/{task['task_id']}/trust",
        json={"evidence": GATE},
        headers=as_user(OWNER),
    )
    assert trusted.status_code == 200, trusted.text
    after = await _readiness(client, task["task_id"])
    assert (after["runnable"], after["admission"]) == (True, RunAdmission.TRUSTED)


async def test_a_wider_on_demand_version_needs_review_and_cannot_be_trusted(
    client, users, tmp_path
) -> None:
    """Trust is for the author's private, shared or collaborative rungs only."""
    task = await _upload(client, _on_demand(tmp_path / "task"), visibility=None)
    assert task["visibility"] not in ("private", "shared", "collaborative")

    readiness = await _readiness(client, task["task_id"])
    assert (readiness["runnable"], readiness["admission"]) == (
        False,
        RunAdmission.NEEDS_REVIEW,
    )
    assert readiness["can_trust"] is False


async def test_a_version_on_published_images_reads_runnable_in_every_list(
    client, users, tmp_path
) -> None:
    """No on-demand build: admission passes, so the list and detail both say so."""
    task = await _upload(client, write_bundle(tmp_path / "task"))

    assert (await _readiness(client, task["task_id"]))["admission"] == "image"
    listed = await client.get(
        "/tasks", params={"contributor_id": OWNER}, headers=as_user(OWNER)
    )
    assert listed.status_code == 200, listed.text
    (item,) = [i for i in listed.json()["items"] if i["task_id"] == task["task_id"]]
    assert item["run_readiness"] == {
        "runnable": True,
        "admission": "image",
        "reason": None,
        "can_trust": False,
    }


async def test_a_version_without_a_stored_bundle_is_not_runnable(session) -> None:
    """No archive, nothing to run, whatever the rest of the row says."""
    task = Task(
        task_id=uuid4(),
        digest="sha256:" + "c" * 64,
        archive_digest=None,
        state=ReviewState.ACCEPTED,
    )
    (readiness,) = (await run_readiness(session, [task])).values()
    assert (readiness.runnable, readiness.admission) == (False, RunAdmission.NO_BUNDLE)


def test_a_generated_version_follows_its_receipts() -> None:
    """Validated or freshly created bytes run; a version changed since does not."""
    task = SimpleNamespace(digest="sha256:" + "d" * 64)
    validated = SimpleNamespace(
        digest=task.digest, evidence_digest="sha256:" + "e" * 64, validated_at=1
    )
    created = SimpleNamespace(**{**vars(validated), "validated_at": None})
    changed = SimpleNamespace(**{**vars(validated), "digest": "sha256:" + "f" * 64})
    unreceipted = SimpleNamespace(**{**vars(validated), "evidence_digest": None})

    assert _generated(validated, task).runnable is True
    fresh = _generated(created, task)
    assert fresh.runnable is True and fresh.reason is not None
    stale = _generated(changed, task)
    assert (stale.runnable, stale.admission) == (
        False,
        RunAdmission.NEEDS_REVALIDATION,
    )
    missing = _generated(unreceipted, task)
    assert (missing.runnable, missing.admission) == (
        False,
        RunAdmission.NEEDS_REVALIDATION,
    )


async def test_a_re_push_moves_the_owners_live_benchmarks_to_the_new_version(
    client, users, tmp_path
) -> None:
    """As a saved edit does: a live benchmark follows, an archived one keeps v1."""
    root = write_bundle(tmp_path / "task")
    first = await _upload(client, root)
    live, archived = [
        (
            await client.post(
                "/custom-benchmarks",
                json={**BENCHMARK, "name": name},
                headers=as_user(OWNER),
            )
        ).json()["benchmark_id"]
        for name in ("live", "archived")
    ]
    for benchmark in (live, archived):
        appended = await client.post(
            f"/custom-benchmarks/{benchmark}/tasks/append",
            json={"tasks": [{"task_id": first["task_id"], "digest": first["digest"]}]},
            headers=as_user(OWNER),
        )
        assert appended.status_code == 200, appended.text
    archive = await client.post(
        f"/custom-benchmarks/{archived}/archive", headers=as_user(OWNER)
    )
    assert archive.status_code == 200, archive.text

    (root / "instruction.md").write_text("Do the thing, carefully.\n")
    second = await _upload(client, root)
    assert second["version"] == 2

    async def members(benchmark: str) -> list[str]:
        """The task ids the benchmark holds, in order."""
        page = await client.get(
            f"/custom-benchmarks/{benchmark}/tasks", headers=as_user(OWNER)
        )
        assert page.status_code == 200, page.text
        return [item["task"]["task_id"] for item in page.json()["items"]]

    assert await members(live) == [second["task_id"]]
    assert await members(archived) == [first["task_id"]]


async def test_only_a_push_moves_the_owners_benchmarks(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Imports and publication index through the same function but repoint nothing:
    an import keeps its own benchmark, replaced whole (`replace_owned_tasks`)."""
    from ge_api.services.bundles import ingest_bundle
    from ge_core.ports.identity import Principal, Role

    root = write_bundle(tmp_path / "task")
    first = await _upload(client, root)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    benchmark = created.json()["benchmark_id"]
    appended = await client.post(
        f"/custom-benchmarks/{benchmark}/tasks/append",
        json={"tasks": [{"task_id": first["task_id"], "digest": first["digest"]}]},
        headers=as_user(OWNER),
    )
    assert appended.status_code == 200, appended.text

    (root / "instruction.md").write_text("Do the thing, carefully.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    second = await ingest_bundle(session, bundle_storage, owner, root)
    await session.flush()
    assert second.task.version == 2

    page = await client.get(
        f"/custom-benchmarks/{benchmark}/tasks", headers=as_user(OWNER)
    )
    assert [item["task"]["task_id"] for item in page.json()["items"]] == [
        first["task_id"]
    ]


async def test_a_version_whose_runtime_is_not_indexed_is_not_read_as_an_image(
    session,
) -> None:
    """A missing image policy proves an image run only once the runtime was indexed;
    otherwise only a launch can tell, so the row is blocked and says why."""
    task = Task(
        task_id=uuid4(),
        digest="sha256:" + "c" * 64,
        archive_digest="sha256:" + "a" * 64,
        state=ReviewState.DRAFT,
        runtime_image_policy=None,
    )
    (readiness,) = (await run_readiness(session, [task])).values()
    assert readiness.admission is RunAdmission.UNINDEXED
    assert readiness.runnable is False
    assert readiness.reason is not None

    task.runtime_verifier_environment_mode = "separate"
    task.runtime_has_explicit_steps = False
    task.runtime_image_references = []
    (indexed,) = (await run_readiness(session, [task])).values()
    assert indexed.admission is RunAdmission.IMAGE


async def test_a_version_that_failed_the_schema_check_is_not_offered_trust(
    client, session, users, tmp_path
) -> None:
    """Trust refuses such a version, so the read does not point its author at it."""
    import sqlalchemy as sa

    from ge_api.db.tables import ValidityGateResult

    task = await _upload(client, _on_demand(tmp_path / "task"))
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == task["task_id"])
        .values(schema_valid=False)
    )
    await session.flush()

    readiness = await _readiness(client, task["task_id"])
    assert (readiness["runnable"], readiness["can_trust"]) == (False, False)
    assert "schema check" in readiness["reason"]


async def test_an_accepted_on_demand_version_reads_runnable(
    client, session, users, tmp_path
) -> None:
    """Review acceptance admits a source build, as the launch does."""
    import sqlalchemy as sa

    task = await _upload(client, _on_demand(tmp_path / "task"))
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task["task_id"])
        .values(state=ReviewState.ACCEPTED)
    )
    await session.flush()

    readiness = await _readiness(client, task["task_id"])
    assert (readiness["runnable"], readiness["admission"]) == (
        True,
        RunAdmission.ACCEPTED,
    )


async def test_a_push_carries_the_images_its_new_version_still_names(
    client, session, users, tmp_path
) -> None:
    """A repointed benchmark runs the digests it ran before: the pushed version keeps
    the superseded one's bindings for references it still names."""
    from ge_api.db.tables import EnvironmentImage, TaskEnvironmentImage
    from ge_api.services.sandbox import registry_image_bindings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    root = write_bundle(tmp_path / "task")
    first = await _upload(client, root)
    row = await session.get(Task, first["task_id"])
    assert row is not None and row.runtime_image_references
    kept = row.runtime_image_references[0]
    image = EnvironmentImage(
        reference=kept,
        repository=f"us-docker.pkg.dev/ge/central/{kept.split(':')[0]}",
        registry_host="us-docker.pkg.dev",
        tag="1",
        resolved_digest="sha256:" + "e" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.IMPORTED,
    )
    session.add(image)
    await session.flush()
    session.add(TaskEnvironmentImage(task_id=row.task_id, image_id=image.image_id))
    # A newer digest of the same reference, bound to nothing: an unbound version would
    # fall back to it, so only the inherited binding names the original one.
    session.add(
        EnvironmentImage(
            reference=kept,
            repository=image.repository,
            registry_host="us-docker.pkg.dev",
            tag="2",
            resolved_digest="sha256:" + "f" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.IMPORTED,
        )
    )
    await session.flush()

    (root / "instruction.md").write_text("Do the thing, carefully.\n")
    second = await _upload(client, root)

    mapping, missing, _ = await registry_image_bindings(
        session, [kept], task_id=second["task_id"]
    )
    assert mapping == {kept: f"{image.repository}@sha256:{'e' * 64}"}
    assert missing == []


def test_the_published_schema_requires_readiness_on_every_task_read() -> None:
    """Every task response fills it, so generated clients may rely on it."""
    from ge_api.schemas import TaskDetail, TaskRead

    for model in (TaskRead, TaskDetail):
        schema = model.model_json_schema(mode="serialization")
        assert "run_readiness" in schema["required"]
        assert "anyOf" not in schema["properties"]["run_readiness"]


async def test_another_org_members_push_moves_no_one_elses_benchmark(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A member who supersedes the author's version follows only their own benchmarks,
    and those hold only their own tasks, so the author's benchmark keeps v1."""
    from ge_api.db.tables import OrgMember
    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.private_versions import follow_pushed_version
    from ge_core.ports.identity import Principal, Role

    root = write_bundle(tmp_path / "task", name="acme/widget")
    first = await _upload(client, root)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    benchmark = created.json()["benchmark_id"]
    appended = await client.post(
        f"/custom-benchmarks/{benchmark}/tasks/append",
        json={"tasks": [{"task_id": first["task_id"], "digest": first["digest"]}]},
        headers=as_user(OWNER),
    )
    assert appended.status_code == 200, appended.text
    member = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
    session.add(OrgMember(org="acme", user_id=member.user_id, added_by=OWNER))
    await session.flush()

    (root / "instruction.md").write_text("A member's version.\n")
    second = await ingest_bundle(session, bundle_storage, member, root)
    await follow_pushed_version(session, member, second.task)
    await session.flush()
    assert second.task.version == 2

    page = await client.get(
        f"/custom-benchmarks/{benchmark}/tasks", headers=as_user(OWNER)
    )
    assert [item["task"]["task_id"] for item in page.json()["items"]] == [
        first["task_id"]
    ]
