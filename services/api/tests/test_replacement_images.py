"""The images a replacement job carries: recomputed, pins kept, holds earned."""

from __future__ import annotations

from datetime import UTC, datetime

from ge_api.db.tables import JobSandboxImage, JobSubmission, Task
from ge_api.db.tables.catalog import EnvironmentImage, TaskEnvironmentImage
from ge_api.services import dataset_images as di
from ge_api.services.jobs import replacement_images
from ge_api.services.sandbox import registry_image_map
from ge_api.services.task_runtime import RUNTIME_INDEX_REVISION
from ge_core.models.catalog import ImageDigestSource, ImageOrigin

REGISTRY = "us-east1-docker.pkg.dev/p/ge"
OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64
# The sopbench pin referral-abuse froze, and the miniforge pin freecad froze.
FREECAD_PIN = "condaforge/miniforge3@sha256:" + "7" * 64


async def _record(session, ref: str, digest: str = OLD) -> None:
    """Register *ref* as `record_registry_image` writes it."""
    name = ref.split(":")[0]
    await di.record_registry_image(session, ref, f"{REGISTRY}/{name}:0.1.0", digest)
    await session.flush()


async def _task(session, refs, policy=None) -> Task:
    """A task whose runtime index holds *refs*, as `bundles.py` writes it."""
    task = Task(
        org="dev-admin",
        name=f"t-{len(refs)}-{policy}",
        version=1,
        digest="sha256:" + "c" * 64,
        contributor_id="dev-admin",
        title="Task",
        runtime_image_references=refs,
        runtime_image_policy=policy,
        runtime_index_revision=RUNTIME_INDEX_REVISION,
    )
    session.add(task)
    await session.flush()
    return task


def _source(task, frozen=(), wait_reason=None) -> JobSubmission:
    """A failed first attempt the way `resolve_run_group_sandboxes` leaves it."""
    return JobSubmission(
        harbor_job_config={},
        submitted_by="dev-admin",
        task_id=task.task_id,
        wait_reason=wait_reason,
        sandbox_images=[
            JobSandboxImage(reference=ref, registry_reference=target)
            for ref, target in frozen
        ],
    )


async def test_a_clone_held_on_a_publish_releases_when_its_images_are_mapped(
    session, users
) -> None:
    """finqa-530-fork: held empty at submit, registered since; no hold, three images."""
    refs = ["finqa-agent:0.1.0", "finqa-grader:0.1.0", "finqa-tools:0.1.0"]
    for ref in refs:
        await _record(session, ref)
    task = await _task(session, refs)
    source = _source(task, wait_reason="image_publish")
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert {i.reference for i in images} == set(refs)
    assert hold == {}


async def test_a_clone_names_images_the_current_index_finds(session, users) -> None:
    """85-python: the 3-ref list frozen at first submit gains the collector's base."""
    frozen_refs = [
        "apex-swe-env:0.1.0",
        "apex-swe-grader:0.1.0",
        "apex-swe-plane-api:0.1.0",
    ]
    for ref in [*frozen_refs, "apex-swe-collector:0.1.0"]:
        await _record(session, ref)
    task = await _task(session, [*frozen_refs, "apex-swe-collector:0.1.0"])
    source = _source(
        task, [(ref, f"{REGISTRY}/{ref.split(':')[0]}@{OLD}") for ref in frozen_refs]
    )
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert len(images) == 4
    assert "apex-swe-collector:0.1.0" in {i.reference for i in images}
    assert hold == {}


async def test_a_clone_keeps_the_digest_it_already_froze(session, users) -> None:
    """Run-group comparability: a re-registered tag does not move a frozen ref."""
    await _record(session, "ds-env:1", NEW)
    task = await _task(session, ["ds-env:1"])
    frozen = f"{REGISTRY}/ds-env@{OLD}"
    source = _source(task, [("ds-env:1", frozen)])
    session.add(source)
    await session.flush()

    images, _ = await replacement_images(session, source)

    assert [i.registry_reference for i in images] == [frozen]


async def test_a_clone_keeps_a_registry_pin_the_index_leaves_out(
    session, users
) -> None:
    """Review of rb-c: the stored index leaves registry-pinned refs out, and admission
    freezes each as itself (`images[pinned] = pinned`); the clone must keep it."""
    await _record(session, "ds-env:1")
    pinned = f"ghcr.io/org/tool@{NEW}"
    task = await _task(session, ["ds-env:1"])
    source = _source(task, [("ds-env:1", f"{REGISTRY}/ds-env@{OLD}"), (pinned, pinned)])
    session.add(source)
    await session.flush()

    images, _ = await replacement_images(session, source)

    assert (pinned, pinned) in {(i.reference, i.registry_reference) for i in images}


async def test_a_clone_keeps_a_frozen_image_a_stale_index_leaves_out(
    session, users
) -> None:
    """Review, PR 1298: admission can freeze a ref the stored index has not learned yet,
    and dropping it would let the retry resolve a moved tag instead of that digest."""
    frozen = f"{REGISTRY}/collector@{OLD}"
    task = await _task(session, [])
    source = _source(task, [("collector:0.1.0", frozen)])
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert [(i.reference, i.registry_reference) for i in images] == [
        ("collector:0.1.0", frozen)
    ]
    assert hold == {}


async def test_a_clone_stays_held_while_a_named_image_is_unmapped(
    session, users
) -> None:
    """Only a reference nothing maps keeps the image-publish hold."""
    await _record(session, "ds-env:1")
    task = await _task(session, ["ds-env:1", "never-published:1"])
    source = _source(task, wait_reason="image_publish")
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert [i.reference for i in images] == ["ds-env:1"]
    assert hold["wait_reason"] == "image_publish"


async def test_a_clone_of_an_unheld_source_holds_for_an_unpublished_image(
    session, users
) -> None:
    """Codex, PR 1298: a re-index can name an image no publish has reached, on a
    source that was never held; the clone waits for it instead of launching without."""
    await _record(session, "ds-env:1")
    task = await _task(session, ["ds-env:1", "never-published:1"])
    source = _source(task)
    session.add(source)
    await session.flush()

    _, hold = await replacement_images(session, source)

    assert hold["wait_reason"] == "image_publish"


async def test_a_clone_takes_the_digest_its_task_version_bound(session, users) -> None:
    """Codex, PR 1298: as at admission, a version's own binding beats the newest digest,
    which here belongs to a later publish of the same reference."""
    bound = EnvironmentImage(
        reference="ds-env:1",
        repository=f"{REGISTRY}/ds-env",
        tag="1",
        registry_host="us-east1-docker.pkg.dev",
        resolved_digest=OLD,
        resolved_at=datetime(2026, 1, 1, tzinfo=UTC),
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.PLATFORM,
    )
    session.add(bound)
    await session.flush()
    await _record(session, "ds-env:1", NEW)
    task = await _task(session, ["ds-env:1"])
    session.add(TaskEnvironmentImage(task_id=task.task_id, image_id=bound.image_id))
    source = _source(task)
    session.add(source)
    await session.flush()

    images, _ = await replacement_images(session, source)

    assert [i.registry_reference for i in images] == [f"{REGISTRY}/ds-env@{OLD}"]


async def test_a_group_regrade_carries_the_publish_hold(session, users) -> None:
    """Review, PR 1298: the grader branch of a group retry built its job without the
    hold, so an unmapped image launched unresolved instead of waiting for a publish."""
    from types import SimpleNamespace

    from ge_api.services.run_group_retries import _build_frozen_grading_replacement
    from ge_api.services.run_visibility import HARBOR_RUN_KIND

    task = await _task(session, ["never-published:1"])
    source = _source(task, wait_reason="image_publish")
    source.kind = HARBOR_RUN_KIND
    source.retained_output_ref = "cas:sha256:" + "d" * 64
    session.add(source)
    await session.flush()
    await session.refresh(source, ["env", "sandbox_gpus"])
    images, hold = await replacement_images(session, source)

    replacement = _build_frozen_grading_replacement(
        source,
        SimpleNamespace(task_id=task.task_id),
        (),
        images,
        publish_hold=hold,
    )

    assert replacement.wait_reason == "image_publish"


async def test_an_on_demand_task_keeps_its_frozen_rows(session, users) -> None:
    """Source builds carry no registry map: the clone copies what the source froze."""
    task = await _task(session, [], policy="on_demand")
    source = _source(task, [("x:1", f"{REGISTRY}/x@{OLD}")])
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert [i.reference for i in images] == ["x:1"]
    assert hold == {}


async def _freecad_row(session) -> None:
    """The row freecad froze: a pinned name bound to the registry's `:latest` digest."""
    session.add(
        EnvironmentImage(
            reference=FREECAD_PIN,
            repository=f"{REGISTRY}/condaforge/miniforge3",
            tag="latest",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "3" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()


async def test_a_pin_bound_to_another_digest_of_its_image_is_mapped(
    session, users
) -> None:
    """freecad-eb444124c9-fork: row b949ba88 mapped the `7de9...` index to the amd64
    manifest `a3eb...` inside it, one image under two digests."""
    await _freecad_row(session)

    mapping, unmapped = await registry_image_map(session, [FREECAD_PIN])

    target = f"{REGISTRY}/condaforge/miniforge3@sha256:" + "3" * 64
    assert mapping == {FREECAD_PIN: target}
    assert unmapped == []


async def test_a_pin_with_no_row_is_not_unmapped(session, users) -> None:
    """Docker pulls a digest at runtime, so only the tag here waits on a publish."""
    mapping, unmapped = await registry_image_map(session, [FREECAD_PIN, "ds-env:1"])

    assert mapping == {}
    assert unmapped == ["ds-env:1"]


async def test_a_clone_keeps_a_frozen_pin_at_another_digest(session, users) -> None:
    """The row's digest is what the first attempt froze, so the clone runs it too."""
    task = await _task(session, [FREECAD_PIN])
    target = f"{REGISTRY}/condaforge/miniforge3@sha256:" + "3" * 64
    source = _source(task, [(FREECAD_PIN, target)])
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert [i.registry_reference for i in images] == [target]
    assert hold == {}


async def test_a_clone_takes_no_hold_for_a_pin_its_version_bound_unresolved(
    session, users
) -> None:
    """A version linked to a pin no publish resolved still pulls it at runtime."""
    unresolved = EnvironmentImage(
        reference=FREECAD_PIN,
        repository="condaforge/miniforge3",
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.PLATFORM,
    )
    session.add(unresolved)
    await session.flush()
    task = await _task(session, [FREECAD_PIN])
    session.add(
        TaskEnvironmentImage(task_id=task.task_id, image_id=unresolved.image_id)
    )
    source = _source(task)
    session.add(source)
    await session.flush()

    images, hold = await replacement_images(session, source)

    assert images == []
    assert hold == {}
