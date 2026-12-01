"""Saving an edited private fork mints its next version with no gate and no review."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from human_reviews_support import DESCRIPTOR
from taxonomy_support import label_task, task_labels

from ge_api.db.tables import (
    CustomBenchmarkTask,
    OrgMember,
    Submission,
    Task,
    TaskTaxonomyTerm,
)
from ge_api.services.bundles import ingest_bundle, parse_bundle
from ge_api.services.human_review_bindings import launch_review_bindings
from ge_api.services.private_versions import follow_pushed_version
from ge_api.services.task_runtime import RUNTIME_INDEX_REVISION
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OWNER = "dev-contributor"
BENCHMARK = {
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


async def _fork(
    session, client, storage, tmp_path: Path, *, into: int = 0, archive: bool = False
) -> dict:
    """An accepted benchmark task forked by the owner, optionally into benchmarks,
    and holding `environment/repo.tar.gz` when *archive*."""
    bundle = write_bundle(tmp_path / "parent")
    if archive:
        (bundle / "environment" / "repo.tar.gz").write_bytes(b"\x1f\x8b-fixture")
    parent = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            bundle,
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    await session.flush()
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(parent.task_id)],
            "new_benchmark": {"name": "first", **BENCHMARK} if into else None,
        },
        headers=as_user(OWNER),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    fork = body["forks"][0]
    benchmarks = [body["benchmark"]["benchmark_id"]] if into else []
    for index in range(1, into):
        created = await client.post(
            "/custom-benchmarks",
            json={"name": f"extra-{index}", **BENCHMARK},
            headers=as_user(OWNER),
        )
        session.add(
            CustomBenchmarkTask(
                benchmark_id=created.json()["benchmark_id"],
                ordinal=0,
                task_id=fork["task_id"],
                task_digest=fork["digest"],
            )
        )
        benchmarks.append(created.json()["benchmark_id"])
    await session.flush()
    return {"task": fork, "benchmarks": benchmarks}


async def _edit(client, task_id: str, content: str, user: str = OWNER) -> dict:
    """Open the task's draft and rewrite its instruction; returns the edited draft."""
    draft = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(user))
    assert draft.status_code == 200, draft.text
    body = draft.json()
    written = await client.put(
        f"/drafts/{body['draft_id']}/files/instruction.md",
        json={
            "content": content,
            "expected_revision_id": body["current"]["revision_id"],
        },
        headers=as_user(user),
    )
    assert written.status_code == 200, written.text
    return written.json()


async def _save(client, draft: dict, user: str = OWNER):
    """POST the draft's current revision as its next private version."""
    return await client.post(
        f"/drafts/{draft['draft_id']}/versions",
        json={"expected_revision_id": draft["current"]["revision_id"]},
        headers=as_user(user),
    )


async def test_saving_mints_the_next_private_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A save mints version n+1, private, with no gate or review."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Do it better.\n")

    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text
    new = await session.get(Task, saved.json()["task_id"])
    old = await session.get(Task, forked["task"]["task_id"])
    assert new is not None and old is not None
    await session.refresh(old)
    assert new.version == old.version + 1
    assert old.superseded_by_task_id == new.task_id
    assert new.visibility is TaskVisibility.PRIVATE
    assert new.forked_from_digest == old.forked_from_digest
    # Edited bytes are unreviewed: docker and gcpbatch run them, while AWS Batch
    # and source builds (accepted tasks only) stay closed until review.
    assert old.state is ReviewState.ACCEPTED
    assert new.state is ReviewState.DRAFT


async def test_saving_moves_every_benchmark_to_the_new_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A save repoints every live benchmark holding the base to the new version."""
    forked = await _fork(session, client, bundle_storage, tmp_path, into=2)
    draft = await _edit(client, forked["task"]["task_id"], "Sharper.\n")
    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text

    members = (
        await session.scalars(
            sa.select(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id.in_(forked["benchmarks"])
            )
        )
    ).all()
    assert len(members) == 2
    assert {str(member.task_id) for member in members} == {saved.json()["task_id"]}
    assert {member.task_digest for member in members} == {saved.json()["digest"]}
    assert {member.ordinal for member in members} == {0}


async def test_a_save_leaves_archived_benchmarks_and_stamps_live_ones(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Archived benchmarks keep the old version; live ones get a new updated_at."""
    forked = await _fork(session, client, bundle_storage, tmp_path, into=2)
    live_id, archived_id = forked["benchmarks"]
    archived = await client.post(
        f"/custom-benchmarks/{archived_id}/archive", headers=as_user(OWNER)
    )
    assert archived.status_code == 200, archived.text
    before = (
        await client.get(f"/custom-benchmarks/{live_id}", headers=as_user(OWNER))
    ).json()["updated_at"]

    draft = await _edit(client, forked["task"]["task_id"], "Sharper.\n")
    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text

    kept = await session.scalar(
        sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == archived_id
        )
    )
    assert str(kept) == forked["task"]["task_id"]
    after = (
        await client.get(f"/custom-benchmarks/{live_id}", headers=as_user(OWNER))
    ).json()["updated_at"]
    assert after > before


async def test_only_an_owned_private_task_saves_without_review(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A shared or someone else's base cannot be saved privately."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    task = await session.get(Task, forked["task"]["task_id"])
    assert task is not None
    task.visibility = TaskVisibility.SHARED
    await session.flush()
    draft = await _edit(client, forked["task"]["task_id"], "Shared edit.\n")
    refused = await _save(client, draft)
    assert refused.status_code == 409
    assert "fork" in refused.json()["detail"]


async def test_a_new_task_draft_saves_as_its_first_private_version(
    session, client, users
) -> None:
    """A draft with no base task mints version 1, private and unreviewed."""
    created = await client.post(
        "/drafts",
        json={"org": OWNER, "name": "brand-new", "description": ""},
        headers=as_user(OWNER),
    )
    assert created.status_code in (200, 201), created.text
    saved = await _save(client, created.json())
    assert saved.status_code == 201, saved.text
    task = await session.get(Task, saved.json()["task_id"])
    assert task is not None
    assert (task.org, task.name, task.version) == (OWNER, "brand-new", 1)
    assert task.visibility is TaskVisibility.PRIVATE
    assert task.contributor_id == OWNER
    assert task.state is ReviewState.DRAFT
    # Nothing on the review path: no submission was opened for the saved revision.
    assert not await session.scalar(
        sa.select(sa.func.count())
        .select_from(Submission)
        .where(Submission.draft_revision_id == task.source_draft_revision_id)
    )

    # The draft now edits that task, so the next save is version 2.
    edited = await _write(client, created.json(), "instruction.md", "v2\n")
    assert edited.status_code == 200, edited.text
    again = await _save(client, edited.json())
    assert again.status_code == 201, again.text
    assert again.json()["version"] == 2


async def test_private_save_retains_task_owned_review_declarations(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A native revision keeps its own review contract and machine role when saved."""
    created = await client.post(
        "/drafts",
        json={"org": OWNER, "name": "review-declarations"},
        headers=as_user(OWNER),
    )
    assert created.status_code in (200, 201), created.text
    draft = created.json()
    opened = await client.get(
        f"/drafts/{draft['draft_id']}/files/task.toml", headers=as_user(OWNER)
    )
    assert opened.status_code == 200, opened.text
    declaration = [
        "\n[metadata.ge]",
        'machine_result_role = "execution_integrity"',
        "[metadata.human_review]",
        *(f"{key} = {json.dumps(value)}" for key, value in DESCRIPTOR.items()),
    ]
    written = await _write(
        client, draft, "task.toml", opened.json()["content"] + "\n".join(declaration)
    )
    assert written.status_code == 200, written.text
    revision = written.json()
    root = tmp_path / "saved-revision"
    await bundle_storage.materialise_dir(revision["current"]["manifest_digest"], root)
    metadata = parse_bundle(root)
    assert metadata.review_metadata == {
        "metadata": {
            "human_review": DESCRIPTOR,
            "ge": {"machine_result_role": "execution_integrity"},
        }
    }

    saved = await _save(client, revision)
    assert saved.status_code == 201, saved.text
    task = await session.get(Task, saved.json()["task_id"])
    assert task is not None
    assert task.source_draft_revision_id == UUID(revision["current"]["revision_id"])
    assert task.runtime_index_revision == metadata.runtime_index_revision
    assert task.runtime_index_revision == RUNTIME_INDEX_REVISION
    assert task.review_metadata == metadata.review_metadata
    bound = (await launch_review_bindings(session, None, [task]))[task.task_id]
    assert bound.machine_result_role == "execution_integrity"
    assert bound.snapshot is not None
    assert bound.snapshot["executed_task_digest"] == task.digest
    assert bound.snapshot["contract"]["descriptor"] == DESCRIPTOR
    assert bound.snapshot["contract"]["origin"] == "task"
    assert bound.snapshot["contract"]["machine_result_role_origin"] == "task"


async def test_a_new_task_draft_refused_by_its_org_is_told_why(
    client, users, monkeypatch
) -> None:
    """Review (#908): a new draft whose org now refuses its author gets the org's
    reason, not a taken name."""
    created = await client.post(
        "/drafts",
        json={"org": OWNER, "name": "left-org", "description": ""},
        headers=as_user(OWNER),
    )
    assert created.status_code in (200, 201), created.text

    async def refused(*_args, **_kwargs) -> str:
        """The org's answer once the author has left it."""
        return "you are no longer a member of this org"

    # Only the mint's own check: the save reports the reason the mint refused with.
    monkeypatch.setattr("ge_api.services.review.org_refusal", refused)
    saved = await _save(client, created.json())
    assert saved.status_code == 409
    assert saved.json()["detail"] == "you are no longer a member of this org"


async def test_a_fork_draft_saves_as_a_private_fork_of_its_parent(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork draft's save keeps the parent lineage; the parent's own archive is
    inherited, so it does not refuse the save."""
    bundle = write_bundle(tmp_path / "parent")
    (bundle / "environment" / "repo.tar.gz").write_bytes(b"\x1f\x8b-fixture")
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            bundle,
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await session.flush()
    forked = await client.post(
        f"/tasks/{parent.task_id}/fork",
        json={"name": "forked-widget"},
        headers=as_user(OWNER),
    )
    assert forked.status_code == 201, forked.text

    saved = await _save(client, forked.json())
    assert saved.status_code == 201, saved.text
    task = await session.get(Task, saved.json()["task_id"])
    assert task is not None
    assert task.forked_from_digest == parent.digest
    assert task.visibility is TaskVisibility.PRIVATE
    assert task.version == 1

    # Review (#920): the fork draft cannot follow the saved task (its lineage is
    # immutable), so a further save points at that task's own Edit instead.
    edited = await _write(client, forked.json(), "instruction.md", "Again.\n")
    assert edited.status_code == 200, edited.text
    again = await _save(client, edited.json())
    assert again.status_code == 409
    assert "edit the saved task" in again.json()["detail"]
    opened = await client.post(f"/tasks/{task.task_id}/drafts", headers=as_user(OWNER))
    assert opened.status_code == 200, opened.text
    assert opened.json()["base_task_id"] == str(task.task_id)


async def test_the_same_draft_saves_again_as_the_next_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """After a save the draft's base moves on, so it saves again as n+2."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Second.\n")
    first = await _save(client, draft)
    assert first.status_code == 201, first.text

    written = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        json={
            "content": "Third.\n",
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )
    assert written.status_code == 200, written.text
    second = await _save(client, written.json())
    assert second.status_code == 201, second.text
    assert second.json()["version"] == first.json()["version"] + 1


async def test_an_unedited_draft_is_refused_as_unchanged(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A draft with no edit is refused as nothing changed."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    opened = await client.post(
        f"/tasks/{forked['task']['task_id']}/drafts", headers=as_user(OWNER)
    )
    assert opened.status_code == 200, opened.text

    unchanged = await _save(client, opened.json())
    assert unchanged.status_code == 409
    assert "nothing changed" in unchanged.json()["detail"]


async def test_a_stale_revision_is_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A save naming a revision that is no longer current is refused (409)."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "One.\n")
    await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        json={
            "content": "Two.\n",
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )
    stale = await _save(client, draft)
    assert stale.status_code == 409


async def test_nobody_else_can_save_it(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Another user cannot save someone's draft (404)."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Mine.\n")
    stranger = await _save(client, draft, user="dev-reviewer")
    assert stranger.status_code == 404


async def test_a_saved_version_keeps_only_the_images_it_still_references(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Image bindings carry over only for references the new version still names."""
    from ge_api.db.tables import EnvironmentImage, TaskEnvironmentImage
    from ge_api.services.sandbox import registry_image_bindings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    forked = await _fork(session, client, bundle_storage, tmp_path)
    fork = await session.get(Task, forked["task"]["task_id"])
    assert fork is not None and fork.runtime_image_references
    kept = fork.runtime_image_references[0]
    for reference in (kept, "acme/dropped:1"):
        image = EnvironmentImage(
            reference=reference,
            repository=f"us-docker.pkg.dev/ge/central/{reference.split(':')[0]}",
            registry_host="us-docker.pkg.dev",
            tag="1",
            resolved_digest="sha256:" + "e" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.IMPORTED,
        )
        session.add(image)
        await session.flush()
        session.add(TaskEnvironmentImage(task_id=fork.task_id, image_id=image.image_id))
    await session.flush()

    draft = await _edit(client, forked["task"]["task_id"], "Keep the images.\n")
    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text
    new_id = saved.json()["task_id"]

    mapping, missing, _ = await registry_image_bindings(
        session, [kept, "acme/dropped:1"], task_id=new_id
    )
    assert kept in mapping
    assert missing == ["acme/dropped:1"]


async def test_a_saved_fork_draft_keeps_its_parents_image_bindings(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Review (#920): a fork draft's save binds the parent's pinned images it still
    names, as a one-step fork does, so it runs the parent's digests."""
    from ge_api.db.tables import EnvironmentImage, TaskEnvironmentImage
    from ge_api.services.sandbox import registry_image_bindings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    assert parent.runtime_image_references
    pinned = parent.runtime_image_references[0]
    image = EnvironmentImage(
        reference=pinned,
        repository=f"us-docker.pkg.dev/ge/central/{pinned.split(':')[0]}",
        registry_host="us-docker.pkg.dev",
        tag="1",
        resolved_digest="sha256:" + "e" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.IMPORTED,
    )
    session.add(image)
    await session.flush()
    session.add(TaskEnvironmentImage(task_id=parent.task_id, image_id=image.image_id))
    await session.flush()
    forked = await client.post(
        f"/tasks/{parent.task_id}/fork",
        json={"name": "pinned-widget"},
        headers=as_user(OWNER),
    )
    assert forked.status_code == 201, forked.text

    saved = await _save(client, forked.json())
    assert saved.status_code == 201, saved.text

    mapping, missing, _ = await registry_image_bindings(
        session, [pinned], task_id=saved.json()["task_id"]
    )
    assert pinned in mapping
    assert missing == []


async def test_a_saved_fork_draft_carries_its_parents_labels(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork draft mints with no base, so the labels come from its parent."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await label_task(session, parent)
    forked = await client.post(
        f"/tasks/{parent.task_id}/fork",
        json={"name": "labelled-widget"},
        headers=as_user(OWNER),
    )
    assert forked.status_code == 201, forked.text

    saved = await _save(client, forked.json())
    assert saved.status_code == 201, saved.text

    assert await task_labels(session, saved.json()["task_id"]) == await task_labels(
        session, parent.task_id
    )
    assert saved.json()["domain"] == "Finance & Accounting"


async def test_saving_an_edit_keeps_a_members_labels(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A save repoints the benchmark, so losing labels here blanks its row again."""
    forked = await _fork(session, client, bundle_storage, tmp_path, into=1)
    task_id = forked["task"]["task_id"]
    await label_task(session, await session.get(Task, task_id))
    draft = await _edit(client, task_id, "Do it better.\n")

    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text

    assert await task_labels(session, saved.json()["task_id"]) == await task_labels(
        session, task_id
    )


async def test_a_pushed_version_keeps_the_pushers_labels(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A push follows the version it superseded as a save does."""
    pusher = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    root = write_bundle(tmp_path / "pushed")
    first = (
        await ingest_bundle(session, bundle_storage, pusher, root, layered=True)
    ).task
    await label_task(session, first)

    (root / "instruction.md").write_text("A pushed version.\n")
    second = (
        await ingest_bundle(session, bundle_storage, pusher, root, layered=True)
    ).task
    await follow_pushed_version(session, pusher, second)

    assert second.version == 2
    assert await task_labels(session, second.task_id) == await task_labels(
        session, first.task_id
    )


async def test_a_push_by_another_org_member_keeps_the_labels(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A member's push moves no benchmark but still supersedes a labelled version."""
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    member = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
    root = write_bundle(tmp_path / "shared", name="acme/widget")
    first = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    await label_task(session, first)
    session.add(OrgMember(org="acme", user_id=member.user_id, added_by=OWNER))
    await session.flush()

    (root / "instruction.md").write_text("A member's version.\n")
    second = (
        await ingest_bundle(session, bundle_storage, member, root, layered=True)
    ).task
    await follow_pushed_version(session, member, second)

    assert second.version == 2
    assert await task_labels(session, second.task_id) == await task_labels(
        session, first.task_id
    )


async def test_a_saved_version_resolves_its_declared_domain(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: the mint stored the extracted candidate object, not the
    registry's label, so any fork declaring a domain could not be saved."""
    term = TaskTaxonomyTerm(
        kind="domain", normalized_key="finance", canonical_label="Finance"
    )
    session.add(term)
    await session.flush()
    forked = await _fork(session, client, bundle_storage, tmp_path)
    opened = await client.post(
        f"/tasks/{forked['task']['task_id']}/drafts", headers=as_user(OWNER)
    )
    draft = opened.json()
    toml = await client.get(
        f"/drafts/{draft['draft_id']}/files/task.toml", headers=as_user(OWNER)
    )
    assert toml.status_code == 200, toml.text
    content = toml.json()["content"]
    declared = f'domain = "{term.normalized_key}"\n'
    content = (
        content.replace("[metadata]\n", "[metadata]\n" + declared, 1)
        if "[metadata]\n" in content
        else content + "\n[metadata]\n" + declared
    )
    written = await client.put(
        f"/drafts/{draft['draft_id']}/files/task.toml",
        json={
            "content": content,
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )
    assert written.status_code == 200, written.text

    saved = await _save(client, written.json())
    assert saved.status_code == 201, saved.text
    new = await session.get(Task, saved.json()["task_id"])
    assert new is not None
    assert new.domain == term.canonical_label


async def test_a_revision_under_review_is_sealed_from_a_private_save(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: saving a submitted revision minted its task first, so
    the reviewer's approval of that same revision could no longer seal it."""
    from uuid import UUID

    from ge_api.db.tables import Submission
    from ge_core.models.review import SubmissionTarget

    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Up for review.\n")
    session.add(
        Submission(
            draft_revision_id=UUID(draft["current"]["revision_id"]),
            contributor_id=OWNER,
            target=SubmissionTarget.REVIEW_ONLY,
            state=ReviewState.SUBMITTED,
        )
    )
    await session.flush()

    sealed = await _save(client, draft)
    assert sealed.status_code == 409, sealed.text
    assert "sealed" in sealed.json()["detail"]


async def test_a_saved_revision_cannot_then_be_submitted_for_review(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: after a private save the draft still points at the
    minted revision, whose review could then never be approved."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Saved, then submitted.\n")
    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text

    submitted = await client.post(
        "/review/submissions",
        json={
            "draft_id": draft["draft_id"],
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )
    # #908 review: only a private base saves, and review refuses private work first,
    # so a draft never reaches the already-minted check; this refusal is what stands.
    assert submitted.status_code == 409, submitted.text
    assert "only a public task" in submitted.text


async def test_a_new_task_draft_cannot_be_submitted_for_review(client, users) -> None:
    """#908: a new task saves privately; review-only review is for public tasks."""
    created = await client.post(
        "/drafts",
        json={"org": OWNER, "name": "never-reviewed", "description": ""},
        headers=as_user(OWNER),
    )
    assert created.status_code in (200, 201), created.text

    submitted = await client.post(
        "/review/submissions",
        json={
            "draft_id": created.json()["draft_id"],
            "expected_revision_id": created.json()["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )

    assert submitted.status_code == 409, submitted.text
    assert "only a public task" in submitted.json()["detail"]


TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2


async def _write(client, draft: dict, path: str, content: str):
    """PUT *content* at *path* in *draft*'s current revision."""
    return await client.put(
        f"/drafts/{draft['draft_id']}/files/{path}",
        json={
            "content": content,
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )


async def test_a_written_file_holding_a_credential_is_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The editor runs the upload credential check on each file it writes; it has
    no `allow` globs, so a finding refuses the write with the reason."""
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Edited.\n")

    named = await _write(client, draft, "tests/.env", "A=1\n")
    shaped = await _write(client, draft, "tests/notes.txt", f"key {TOKEN}\n")

    assert named.status_code == 422, named.text
    assert "tests/.env: credential file name" in named.json()["detail"]
    assert shaped.status_code == 422, shaped.text
    assert "tests/notes.txt: looks like a credential" in (shaped.json()["detail"])


async def test_an_inherited_archive_does_not_block_editing_or_saving(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A file the base version already holds passed its own upload's check, so a
    nested archive it carries never refuses an edit elsewhere or the save."""
    forked = await _fork(session, client, bundle_storage, tmp_path, archive=True)
    draft = await _edit(client, forked["task"]["task_id"], "Edited.\n")

    saved = await _save(client, draft)

    assert saved.status_code == 201, saved.text


async def test_a_save_checks_every_file_its_revision_changed(
    session, client, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Files that reached the draft by any other way than a checked write are
    checked at the save, against the base version's bytes."""
    from ge_api.services import authoring

    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Edited.\n")

    async def unchecked(*_args: object) -> None:
        """A write path that runs no check of its own."""

    with monkeypatch.context() as patched:
        patched.setattr(authoring, "check_written_files", unchecked)
        written = await _write(client, draft, "tests/notes.txt", TOKEN)
    assert written.status_code == 200, written.text

    refused = await _save(client, written.json())

    assert refused.status_code == 422, refused.text
    assert "tests/notes.txt: looks like a credential" in (refused.json()["detail"])


async def test_a_new_task_save_checks_every_file_it_holds(
    client, users, monkeypatch
) -> None:
    """Review (#908): a new task has no base, so the save checks all of its files,
    including one that reached the draft without a checked write."""
    from ge_api.services import authoring

    created = await client.post(
        "/drafts",
        json={"org": OWNER, "name": "leaky", "description": ""},
        headers=as_user(OWNER),
    )
    assert created.status_code in (200, 201), created.text

    async def unchecked(*_args: object) -> None:
        """A write path that runs no check of its own."""

    with monkeypatch.context() as patched:
        patched.setattr(authoring, "check_written_files", unchecked)
        written = await _write(client, created.json(), "tests/notes.txt", TOKEN)
    assert written.status_code == 200, written.text

    refused = await _save(client, written.json())

    assert refused.status_code == 422, refused.text
    assert "tests/notes.txt: looks like a credential" in (refused.json()["detail"])


async def test_a_save_checks_a_replaced_file_at_an_inherited_path(
    session, client, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """New bytes at a path the base holds count as changed, so a credential written
    over an inherited file is refused at the save."""
    from ge_api.services import authoring

    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Edited.\n")
    inherited = "tests/test.sh"

    async def unchecked(*_args: object) -> None:
        """A write path that runs no check of its own."""

    with monkeypatch.context() as patched:
        patched.setattr(authoring, "check_written_files", unchecked)
        written = await _write(client, draft, inherited, f"echo {TOKEN}\n")
    assert written.status_code == 200, written.text

    refused = await _save(client, written.json())

    assert refused.status_code == 422, refused.text
    assert f"{inherited}: looks like a credential" in refused.json()["detail"]


async def test_a_save_scans_its_files_before_taking_the_identity_lock(
    session, client, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """The scan may take its whole time budget, so it runs before the save locks the
    task identity, which pushes and approvals of the same name wait on."""
    from ge_api.services import private_versions

    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Edited.\n")
    order: list[str] = []
    scan, lock = (
        private_versions.check_written_files,
        private_versions.lock_task_identity,
    )

    async def scanned(*args: object) -> None:
        """Note the scan, then run it."""
        order.append("scan")
        await scan(*args)  # type: ignore[arg-type]

    async def locked(*args: object) -> None:
        """Note the lock, then take it."""
        order.append("lock")
        await lock(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(private_versions, "check_written_files", scanned)
    monkeypatch.setattr(private_versions, "lock_task_identity", locked)

    saved = await _save(client, draft)

    assert saved.status_code == 201, saved.text
    assert order == ["scan", "lock"]
