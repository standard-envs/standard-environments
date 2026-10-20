"""Prompt workspaces (2026-10-11): a repository benchmark's declared prompts, listed at
its imported commit and edited on the platform, in GitHub's 2026-10-10 body shapes."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import tarfile
import threading
import tracemalloc
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmarks_api import BODY as BENCHMARK
from test_repo_imports_api import (
    COMMIT,
    REPO,
    SET_B,
    FakeRepo,
    _import,
    _source,
    task_folder,
    two_sets,
)
from test_repo_imports_api import repo as repo_fixture  # noqa: F401 -- a fixture
from test_repo_sources_api import (
    OWNER,
    PERMISSION,
    STRANGER,
    VALID_MANIFEST,
    recorded,
)

from ge_api.db.tables import (
    CustomBenchmark,
    DraftRevision,
    PromptWorkspace,
    PromptWorkspaceView,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    SkillOverlay,
    Task,
    TaskDraft,
)
from ge_api.services.prompt_workspaces import (
    ArchiveMember,
    WorkspaceRefused,
    overlay_archive,
    template_files,
)
from ge_api.testing import as_user
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.models.task import TaskVisibility
from ge_core.repo_manifest import Prompts

SKILLS = "src/plugin/skills"
ORCHESTRATOR = f"{SKILLS}/review-orchestrator/SKILL.md"
REFERENCE = f"{SKILLS}/review-orchestrator/references/checklist.md"
SECURITY = f"{SKILLS}/review-security/SKILL.md"
TEMPLATE = "scripts/templates/instruction.md.tmpl"
PROMPTS_MANIFEST = (
    VALID_MANIFEST.replace(b'"build/tasks"', b'"evals"')
    + b'[prompts]\nskills = ["src/plugin/skills"]\n'
    + b'files = ["scripts/templates/*.tmpl"]\n'
)
#: The plugin's files as the code-review repo commits them.
PLUGIN_FILES = {
    ORCHESTRATOR: b"---\nname: review-orchestrator\n---\n# Orchestrator\n",
    REFERENCE: b"# Checklist\n- read the diff\n",
    SECURITY: b"---\nname: review-security\n---\n# Security\n",
    TEMPLATE: b"Review {{ repo }} carefully.\n",
    "README.md": b"# plugin\n",
}


@pytest.fixture
def repo(repo_fixture):  # noqa: F811 -- the imported fixture, by name
    """The stand-in repository `test_repo_imports_api` builds, installed on the app."""
    return repo_fixture


def committed(
    repo: FakeRepo, files: dict[str, bytes] | None = None, manifest: bytes | None = None
) -> dict:
    """Routes that add *files* to the repository's tree at `COMMIT` and serve *manifest*
    as its `ge.toml`, for `repo.install(...)` once the folders are imported."""
    base = repo.routes()[f"GET {REPO}/git/trees/{COMMIT}"][1]["tree"]
    entries, routes = list(base), {}
    for path, data in (PLUGIN_FILES if files is None else files).items():
        parts = path.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if not any(entry["path"] == ancestor for entry in entries):
                entries.append(
                    {
                        "path": ancestor,
                        "mode": "040000",
                        "type": "tree",
                        "sha": "t" + ancestor,
                    }
                )
        sha = FakeRepo._blob_sha(data)
        entries.append(
            {
                "path": path,
                "mode": "100644",
                "type": "blob",
                "sha": sha,
                "size": len(data),
            }
        )
        routes[f"GET {REPO}/git/blobs/{sha}"] = (200, data)
    routes[f"GET {REPO}/git/trees/{COMMIT}"] = (
        200,
        {"sha": COMMIT, "tree": entries, "truncated": False},
    )
    routes[f"GET {REPO}/commits/{COMMIT}"] = (200, recorded("commit_head"))
    if manifest is not None:
        routes[f"GET {REPO}/contents/ge.toml"] = (200, manifest)
    return routes


async def _linked(client, repo, *, manifest: bytes | None = PROMPTS_MANIFEST):
    """Import the repository, keep a benchmark on it, and show the plugin's files in
    the tree: (benchmark id, source id)."""
    source_id = await _source(client)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    assert created.status_code == 201, created.text
    benchmark_id = created.json()["benchmark_id"]
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    assert linked.status_code == 200, linked.text
    assert (await _import(client, source_id)).status_code == 202
    repo.install(committed(repo, manifest=manifest))
    return benchmark_id, source_id


async def _listing(client, benchmark_id: str, user: str = OWNER):
    """GET the benchmark's prompt listing as *user*."""
    return await client.get(
        f"/custom-benchmarks/{benchmark_id}/prompts", headers=as_user(user)
    )


async def test_the_listing_names_skill_folders_templates_and_task_instructions(
    client, session, users, repo
) -> None:
    """Declared skill folders list their files, `[prompts].files` globs match the
    template, and every imported task shows its `instruction.md`."""
    benchmark_id, _ = await _linked(client, repo)
    listed = await _listing(client, benchmark_id)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["commit"] == COMMIT
    assert {
        skill["folder"]: [file["path"] for file in skill["files"]]
        for skill in body["skills"]
    } == {
        "review-orchestrator": [ORCHESTRATOR, REFERENCE],
        "review-security": [SECURITY],
    }
    assert [file["path"] for file in body["files"]] == [TEMPLATE]
    assert [(task["folder"], task["path"]) for task in body["tasks"]] == [
        ("evals/tasks/alpha", "evals/tasks/alpha/instruction.md"),
        ("evals/tasks/beta", "evals/tasks/beta/instruction.md"),
    ]
    assert not any(
        file["edited"] for skill in body["skills"] for file in skill["files"]
    )


async def test_a_benchmark_imported_before_eval_sets_still_lists_its_prompts(
    client, session, users, repo
) -> None:
    """Review (eval sets): the Prompts tab of an import the migration left without a
    set names that set from the folders it read, and lists as before."""
    benchmark_id, source_id = await _linked(client, repo)
    for table in (RepoImport, RepoBenchmark):
        await session.execute(
            sa.update(table)
            .where(table.source_id == UUID(source_id))
            .values(manifest_path=None)
        )
    await session.commit()

    listed = await _listing(client, benchmark_id)

    assert listed.status_code == 200, listed.text
    assert [skill["folder"] for skill in listed.json()["skills"]] == [
        "review-orchestrator",
        "review-security",
    ]
    named = await session.scalar(
        sa.select(RepoImport.manifest_path)
        .where(RepoImport.source_id == UUID(source_id))
        .execution_options(populate_existing=True)
    )
    assert named == "ge.toml"


async def test_opening_an_older_import_names_that_import_alone(
    client, session, users, repo
) -> None:
    """Review (PR 945): the Prompts tab reads the sets at its import's commit, which may
    differ from the default branch's, so it names only the import it opens."""
    benchmark_id, source_id = await _linked(client, repo)
    opened = await session.scalar(
        sa.select(RepoImport).where(RepoImport.source_id == UUID(source_id))
    )
    assert opened is not None
    folder = await session.scalar(
        sa.select(RepoImportTask.path).where(
            RepoImportTask.import_id == opened.import_id
        )
    )
    other = RepoImport(
        source_id=UUID(source_id),
        commit_sha="b" * 40,
        gate_evidence="gate.json",
        state="failed",
        created_at=datetime.now(UTC),
    )
    session.add(other)
    await session.flush()
    session.add(
        RepoImportTask(
            import_id=other.import_id, path=folder, tree_sha="t1", state="failed"
        )
    )
    for table in (RepoImport, RepoBenchmark):
        await session.execute(
            sa.update(table)
            .where(table.source_id == UUID(source_id))
            .values(manifest_path=None)
        )
    await session.commit()

    listed = await _listing(client, benchmark_id)

    assert listed.status_code == 200, listed.text
    rows = await session.execute(
        sa.select(RepoImport.import_id, RepoImport.manifest_path)
        .where(RepoImport.source_id == UUID(source_id))
        .execution_options(populate_existing=True)
    )
    assert dict(rows.all()) == {opened.import_id: "ge.toml", other.import_id: None}
    link = await session.scalar(
        sa.select(RepoBenchmark.manifest_path)
        .where(RepoBenchmark.benchmark_id == UUID(benchmark_id))
        .execution_options(populate_existing=True)
    )
    assert link is None


async def test_a_benchmark_lists_the_prompts_of_its_own_eval_set(
    client, session, users, repo
) -> None:
    """A benchmark kept on one of two sets lists its own set's `[prompts]` alone."""
    declared = '[prompts]\nskills = ["packages/plugins/{}/skills"]\n'
    manifests = two_sets(
        repo,
        extra_a=declared.format("alpha").encode(),
        extra_b=declared.format("beta").encode(),
    )
    source_id = await _source(client)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    benchmark_id = created.json()["benchmark_id"]
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id, "manifest_path": SET_B},
        headers=as_user(OWNER),
    )
    assert linked.status_code == 200, linked.text
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    skill = b"---\nname: {}\n---\n"
    files = {
        f"packages/plugins/{name}/skills/{name}-review/SKILL.md": skill
        for name in ("alpha", "beta")
    }
    repo.install({**manifests, **committed(repo, files)})

    listed = await _listing(client, benchmark_id)

    assert listed.status_code == 200, listed.text
    assert [skill["folder"] for skill in listed.json()["skills"]] == ["beta-review"]


async def test_without_a_prompts_table_only_the_instructions_are_listed(
    client, session, users, repo
) -> None:
    """A repository whose manifest is absent, or declares no `[prompts]`, offers each
    task's instruction alone."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    body = (await _listing(client, benchmark_id)).json()
    assert (body["skills"], body["files"]) == ([], [])
    assert len(body["tasks"]) == 2


async def test_a_listing_without_a_root_manifest_reads_the_tree_once(
    client, session, users, repo
) -> None:
    """Review (PR 893): the tree discovery read for a ge.toml is the one listed."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    reads = repo.tree_reads

    assert (await _listing(client, benchmark_id)).status_code == 200

    assert repo.tree_reads - reads == 1


async def test_a_stranger_reads_no_listing(client, session, users, repo) -> None:
    """Another user's benchmark answers like a missing one."""
    benchmark_id, _ = await _linked(client, repo)
    assert (await _listing(client, benchmark_id)).status_code == 200
    assert (await _listing(client, benchmark_id, STRANGER)).status_code == 404


async def test_a_listing_needs_the_imported_commit_and_the_owners_access(
    client, session, users, repo
) -> None:
    """No import yet, or a GitHub access removed since: 409 saying so, and the tree
    is never read."""
    source_id = await _source(client)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    benchmark_id = created.json()["benchmark_id"]
    await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    early = await _listing(client, benchmark_id)
    assert early.status_code == 409
    assert "import" in early.json()["detail"]

    assert (await _import(client, source_id)).status_code == 202
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {PERMISSION: (200, recorded("collaborator_permission_none"))}
    )
    reads = repo.blob_reads
    removed = await _listing(client, benchmark_id)
    assert removed.status_code == 409
    assert "no longer has access" in removed.json()["detail"]
    assert repo.blob_reads == reads


async def test_a_benchmark_with_no_repository_has_no_prompts(
    client, session, users, repo
) -> None:
    """A benchmark not kept on a repository answers 404."""
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    listed = await _listing(client, created.json()["benchmark_id"])
    assert listed.status_code == 404
    assert "repository" in listed.json()["detail"]


def _files(benchmark_id: str, path: str) -> str:
    """The URL of one prompt file of the benchmark's workspace."""
    return f"/custom-benchmarks/{benchmark_id}/prompts/files/{path}"


async def _put(client, benchmark_id: str, path: str, body: bytes, user: str = OWNER):
    """Save *body* as the workspace's content of *path*, as *user*."""
    return await client.put(
        _files(benchmark_id, path),
        content=body,
        headers={**as_user(user), "content-type": "text/plain"},
    )


async def _get(client, benchmark_id: str, path: str, user: str = OWNER):
    """Read the workspace's content of *path*, as *user*."""
    return await client.get(_files(benchmark_id, path), headers=as_user(user))


async def _discard(client, benchmark_id: str, path: str, user: str = OWNER):
    """Discard the workspace's edit of *path*, as *user*."""
    return await client.delete(_files(benchmark_id, path), headers=as_user(user))


async def _draft_instruction(client, draft_id: str) -> str:
    """The text of `instruction.md` in a draft's current revision."""
    response = await client.get(
        f"/drafts/{draft_id}/files/instruction.md", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    return response.json()["content"]


async def _file(client, benchmark_id: str, path: str) -> dict:
    """The listing's entry for a skill or template file."""
    body = (await _listing(client, benchmark_id)).json()
    files = [f for skill in body["skills"] for f in skill["files"]] + body["files"]
    return next(entry for entry in files if entry["path"] == path)


async def test_an_edit_is_saved_read_back_and_marked_changed(
    client, session, users, repo
) -> None:
    """The edited bytes come back, the listing marks the path, and the committed
    content of the other files still comes from GitHub."""
    benchmark_id, _ = await _linked(client, repo)
    edited = PLUGIN_FILES[ORCHESTRATOR] + b"Always cite the diff line.\n"

    saved = await _put(client, benchmark_id, ORCHESTRATOR, edited)
    assert saved.status_code == 200, saved.text
    assert (saved.json()["path"], saved.json()["edited"]) == (ORCHESTRATOR, True)
    assert (await _get(client, benchmark_id, ORCHESTRATOR)).content == edited
    marked = await _file(client, benchmark_id, ORCHESTRATOR)
    assert (marked["edited"], marked["size"]) == (True, len(edited))
    assert (await _file(client, benchmark_id, SECURITY))["edited"] is False
    untouched = await _get(client, benchmark_id, SECURITY)
    assert untouched.content == PLUGIN_FILES[SECURITY]


async def test_a_discarded_edit_returns_the_committed_content(
    client, session, users, repo
) -> None:
    """Discard clears the mark and the committed blob is read again."""
    benchmark_id, _ = await _linked(client, repo)
    await _put(client, benchmark_id, TEMPLATE, b"Review it badly.\n")

    discarded = await _discard(client, benchmark_id, TEMPLATE)
    assert discarded.status_code == 204, discarded.text
    restored = await _get(client, benchmark_id, TEMPLATE)
    assert restored.content == PLUGIN_FILES[TEMPLATE]
    assert (await _file(client, benchmark_id, TEMPLATE))["edited"] is False


async def test_saving_the_committed_content_is_no_edit(
    client, session, users, repo
) -> None:
    """A file saved back to what the commit holds differs from nothing."""
    benchmark_id, _ = await _linked(client, repo)
    await _put(client, benchmark_id, TEMPLATE, b"Something else.\n")
    assert (await _file(client, benchmark_id, TEMPLATE))["edited"] is True
    await _put(client, benchmark_id, TEMPLATE, PLUGIN_FILES[TEMPLATE])
    assert (await _file(client, benchmark_id, TEMPLATE))["edited"] is False


async def test_a_task_instruction_is_edited_through_its_draft(
    client, session, users, repo
) -> None:
    """Saving an instruction creates the task's draft, a second save resumes it, and
    discarding writes the committed text back and unmarks the task."""
    benchmark_id, _ = await _linked(client, repo)
    path = "evals/tasks/alpha/instruction.md"
    committed_text = (await _get(client, benchmark_id, path)).text

    saved = await _put(client, benchmark_id, path, b"Review the patch.\n")
    assert saved.status_code == 200, saved.text
    draft_id = saved.json()["draft_id"]
    assert draft_id is not None
    tasks = (await _listing(client, benchmark_id)).json()["tasks"]
    alpha = next(task for task in tasks if task["folder"] == "evals/tasks/alpha")
    assert (alpha["edited"], alpha["draft_id"]) == (True, draft_id)
    assert await _draft_instruction(client, draft_id) == "Review the patch.\n"
    assert (await _get(client, benchmark_id, path)).text == "Review the patch.\n"

    again = await _put(client, benchmark_id, path, b"Review the patch twice.\n")
    assert again.json()["draft_id"] == draft_id
    assert await _draft_instruction(client, draft_id) == "Review the patch twice.\n"

    assert (await _discard(client, benchmark_id, path)).status_code == 204
    assert await _draft_instruction(client, draft_id) == committed_text
    tasks = (await _listing(client, benchmark_id)).json()["tasks"]
    assert [task["edited"] for task in tasks] == [False, False]


async def test_edits_survive_an_import_that_moves_members(
    client, session, users, repo
) -> None:
    """Skill edits stay, a skill file changed upstream is marked, and the two moved
    tasks' drafts are made again on the new versions with the edited text."""
    benchmark_id, source_id = await _linked(client, repo)
    await _put(client, benchmark_id, SECURITY, b"# Mine\n")
    await _put(client, benchmark_id, TEMPLATE, b"Mine {{ repo }}.\n")
    before = {}
    for name in ("alpha", "beta"):
        path = f"evals/tasks/{name}/instruction.md"
        saved = await _put(client, benchmark_id, path, f"Edited {name}.\n".encode())
        before[name] = saved.json()["draft_id"]

    for name in ("alpha", "beta"):
        file = repo.folders[f"evals/tasks/{name}"] / "instruction.md"
        file.write_text(file.read_text() + "\nUpstream added a line.\n")
    moved = PLUGIN_FILES | {SECURITY: b"# Security, rewritten upstream\n"}
    repo.install(committed(repo, moved, PROMPTS_MANIFEST))
    assert (await _import(client, source_id)).status_code == 202

    body = (await _listing(client, benchmark_id)).json()
    security = await _file(client, benchmark_id, SECURITY)
    assert (security["edited"], security["changed_upstream"]) == (True, True)
    template = await _file(client, benchmark_id, TEMPLATE)
    assert (template["edited"], template["changed_upstream"]) == (True, False)
    assert (await _get(client, benchmark_id, SECURITY)).content == b"# Mine\n"
    for task in body["tasks"]:
        name = task["folder"].rpartition("/")[2]
        assert task["edited"] is True
        assert task["draft_id"] != before[name]
        assert await _draft_instruction(client, task["draft_id"]) == f"Edited {name}.\n"
        draft = await client.get(f"/drafts/{task['draft_id']}", headers=as_user(OWNER))
        assert draft.json()["base_task_id"] == task["task_id"]


async def test_a_file_read_needs_the_owners_github_access(
    client, session, users, repo
) -> None:
    """With access removed on GitHub, a file read is refused and reads nothing."""
    benchmark_id, _ = await _linked(client, repo)
    await _put(client, benchmark_id, SECURITY, b"# Mine\n")
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {PERMISSION: (200, recorded("collaborator_permission_none"))}
    )
    reads = repo.blob_reads
    for path in (SECURITY, ORCHESTRATOR):
        refused = await _get(client, benchmark_id, path)
        assert refused.status_code == 409
        assert "no longer has access" in refused.json()["detail"]
    assert repo.blob_reads == reads


async def test_a_path_the_listing_does_not_name_is_refused(
    client, session, users, repo
) -> None:
    """Only the declared prompt files can be edited; nothing is stored for others."""
    benchmark_id, _ = await _linked(client, repo)
    for path in (
        "README.md",
        f"{SKILLS}/new-skill/SKILL.md",
        "evals/tasks/gamma/instruction.md",
    ):
        refused = await _put(client, benchmark_id, path, b"x")
        assert refused.status_code == 422, path
    listed = (await _listing(client, benchmark_id)).json()
    assert not any(f["edited"] for s in listed["skills"] for f in s["files"])


async def test_a_body_over_two_mib_is_refused_before_it_is_stored(
    client, session, users, repo
) -> None:
    """The cap is the draft file cap; a refused save leaves no edit."""
    benchmark_id, _ = await _linked(client, repo)
    refused = await _put(client, benchmark_id, SECURITY, b"x" * (3 * 1024 * 1024))
    assert refused.status_code == 413
    assert (await _file(client, benchmark_id, SECURITY))["edited"] is False


async def test_a_strangers_workspace_calls_answer_not_found(
    client, session, users, repo
) -> None:
    """Another user can neither save, read nor discard the owner's edits."""
    benchmark_id, _ = await _linked(client, repo)
    assert (await _put(client, benchmark_id, SECURITY, b"# Mine\n")).status_code == 200
    stranger = (
        await _put(client, benchmark_id, SECURITY, b"x", STRANGER),
        await _get(client, benchmark_id, SECURITY, STRANGER),
        await _discard(client, benchmark_id, SECURITY, STRANGER),
    )
    assert [r.status_code for r in stranger] == [404, 404, 404]


async def _overlays(client, benchmark_id: str, user: str = OWNER):
    """Build the benchmark's committed and edited skill overlays, as *user*."""
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/overlays", headers=as_user(user)
    )


async def _overlay_files(storage, session, overlay_id: str) -> dict[str, bytes]:
    """Every file of a stored overlay, by path, read back from the content store."""
    row = await session.get(SkillOverlay, UUID(overlay_id))
    raw = await storage.get_prefix(row.manifest_digest, 1024 * 1024)
    return {
        entry.path: await storage.get_prefix(entry.digest, entry.size + 1)
        for entry in decode_layer_manifest(raw)
        if not entry.directory
    }


async def _digest(session, overlay_id: str) -> str:
    """The manifest digest a stored overlay is known by."""
    return (await session.get(SkillOverlay, UUID(overlay_id))).manifest_digest


SKILL_PATHS = {
    "review-orchestrator/SKILL.md",
    "review-orchestrator/references/checklist.md",
    "review-security/SKILL.md",
}


async def test_the_overlays_hold_whole_skill_folders_committed_and_edited(
    client, session, bundle_storage, users, repo
) -> None:
    """Both arms carry every skill folder: the committed one as the commit has it, the
    edited one with the owner's file in place and its neighbours byte for byte."""
    benchmark_id, _ = await _linked(client, repo)
    edited = PLUGIN_FILES[ORCHESTRATOR] + b"Cite the diff line.\n"
    await _put(client, benchmark_id, ORCHESTRATOR, edited)

    built = await _overlays(client, benchmark_id)
    assert built.status_code == 200, built.text
    ids = built.json()
    committed = await _overlay_files(
        bundle_storage, session, ids["committed_overlay_id"]
    )
    changed = await _overlay_files(bundle_storage, session, ids["edited_overlay_id"])
    assert set(committed) == set(changed) == SKILL_PATHS
    assert committed["review-orchestrator/SKILL.md"] == PLUGIN_FILES[ORCHESTRATOR]
    assert changed["review-orchestrator/SKILL.md"] == edited
    assert (
        changed["review-orchestrator/references/checklist.md"]
        == (PLUGIN_FILES[REFERENCE])
    )
    assert changed["review-security/SKILL.md"] == PLUGIN_FILES[SECURITY]
    record = await session.get(SkillOverlay, UUID(ids["edited_overlay_id"]))
    assert record.folders == ["review-orchestrator", "review-security"]
    assert await _digest(session, ids["committed_overlay_id"]) != await _digest(
        session, ids["edited_overlay_id"]
    )


async def test_an_unchanged_workspace_builds_the_same_overlays_again(
    client, session, bundle_storage, users, repo
) -> None:
    """Two builds give the same digests, and the committed overlay is reused while the
    base commit stands."""
    benchmark_id, _ = await _linked(client, repo)
    await _put(client, benchmark_id, SECURITY, b"# Mine\n")
    first = (await _overlays(client, benchmark_id)).json()
    second = (await _overlays(client, benchmark_id)).json()
    assert second["committed_overlay_id"] == first["committed_overlay_id"]
    assert await _digest(session, second["edited_overlay_id"]) == await _digest(
        session, first["edited_overlay_id"]
    )


async def test_without_a_skill_edit_both_arms_run_the_committed_skills(
    client, session, bundle_storage, users, repo
) -> None:
    """A template or instruction edit changes no skill, so the edited arm is the
    committed overlay itself."""
    benchmark_id, _ = await _linked(client, repo)
    await _put(client, benchmark_id, TEMPLATE, b"Mine {{ repo }}.\n")
    ids = (await _overlays(client, benchmark_id)).json()
    assert ids["edited_overlay_id"] == ids["committed_overlay_id"]


async def test_a_repository_that_declares_no_skills_has_no_overlays(
    client, session, bundle_storage, users, repo
) -> None:
    """With no `[prompts].skills`, both arms run the image's own skills."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    built = await _overlays(client, benchmark_id)
    assert built.status_code == 200, built.text
    assert built.json() == {"committed_overlay_id": None, "edited_overlay_id": None}


async def test_a_folder_without_a_skill_file_is_not_a_skill_and_blocks_nothing(
    client, session, bundle_storage, users, repo
) -> None:
    """A child folder of a skills root without `SKILL.md` is neither listed nor sent
    as a skill, so the other skills still build."""
    benchmark_id, _ = await _linked(client, repo)
    notes = {f"{SKILLS}/review-tests/notes.md": b"# notes\n"}
    repo.install(committed(repo, PLUGIN_FILES | notes, PROMPTS_MANIFEST))
    built = await _overlays(client, benchmark_id)
    assert built.status_code == 200, built.text
    listed = (await _listing(client, benchmark_id)).json()
    assert "review-tests" not in {skill["folder"] for skill in listed["skills"]}


async def test_a_link_inside_a_skill_folder_is_refused(
    client, session, bundle_storage, users, repo
) -> None:
    """A symlink would be dropped or followed, so the skill would differ."""
    benchmark_id, _ = await _linked(client, repo)
    routes = committed(repo, manifest=PROMPTS_MANIFEST)
    tree = routes[f"GET {REPO}/git/trees/{COMMIT}"][1]["tree"]
    link = f"{SKILLS}/review-security/shared.md"
    tree.append(
        {"path": link, "mode": "120000", "type": "blob", "sha": "a" * 40, "size": 9}
    )
    repo.install(routes)
    refused = await _overlays(client, benchmark_id)
    assert refused.status_code == 422, refused.text
    assert link in refused.json()["detail"]


async def test_overlays_need_the_owners_github_access_and_build_nothing_without_it(
    client, session, bundle_storage, users, repo
) -> None:
    """With access removed, nothing is read from GitHub or stored."""
    benchmark_id, _ = await _linked(client, repo)
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {PERMISSION: (200, recorded("collaborator_permission_none"))}
    )
    reads = repo.blob_reads
    refused = await _overlays(client, benchmark_id)
    assert refused.status_code == 409
    assert "no longer has access" in refused.json()["detail"]
    assert repo.blob_reads == reads
    assert (
        await session.scalar(sa.select(sa.func.count(SkillOverlay.overlay_id)))
    ) == 0


async def test_a_stranger_builds_no_overlays(client, session, users, repo) -> None:
    """Another user's benchmark answers like a missing one."""
    benchmark_id, _ = await _linked(client, repo)
    assert (await _overlays(client, benchmark_id)).status_code == 200
    assert (await _overlays(client, benchmark_id, STRANGER)).status_code == 404


async def test_the_archive_streams_files_without_holding_them_whole() -> None:
    """Eight MiB of a file passes through in pieces; memory stays under a quarter."""
    total, piece = 8 * 1024 * 1024, 64 * 1024

    async def pieces():
        """The file as GitHub streams it."""
        for index in range(total // piece):
            yield bytes([index % 251]) * piece

    member = ArchiveMember("big/SKILL.md", total, 0o644, pieces)
    tracemalloc.start()
    archive = bytearray()
    async for chunk in overlay_archive([member]):
        archive += chunk
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert peak < total // 4
    with tarfile.open(fileobj=io.BytesIO(bytes(archive)), mode="r:gz") as opened:
        [entry] = opened.getmembers()
        assert (entry.name, entry.size, entry.mode) == ("big/SKILL.md", total, 0o644)


async def test_a_file_that_is_not_the_size_its_tree_says_is_refused() -> None:
    """GitHub serving other bytes than the tree lists must not become a skill."""

    async def short():
        """Five bytes of a ten-byte file."""
        yield b"short"

    with pytest.raises(WorkspaceRefused, match="not the 10 bytes"):
        async for _ in overlay_archive([ArchiveMember("a/SKILL.md", 10, 0o644, short)]):
            pass


SENTENCE = "Review with `review-orchestrator`."
MARKER = "Review the diff."


async def _many_tasks(client, repo, tmp_path, *, count: int = 16):
    """Import *count* task folders, the first ten holding `MARKER` in their
    instruction, and keep a benchmark on them: (benchmark id, source id)."""
    folders = {}
    for index in range(count - len(repo.folders)):
        name = f"task{index:02d}"
        folders[f"evals/tasks/{name}"] = task_folder(tmp_path / name, name, gate=None)
    repo.folders.update(folders)
    for index, folder in enumerate(repo.folders.values()):
        text = (folder / "instruction.md").read_text()
        (folder / "instruction.md").write_text(
            text + (f"\n{MARKER}\n" if index < 10 else "\n")
        )
    repo.install()
    return await _linked(client, repo)


async def _bulk(client, benchmark_id: str, body: dict, user: str = OWNER):
    """POST a bulk instruction edit as *user*."""
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/instructions",
        json=body,
        headers=as_user(user),
    )


async def _task_ids(client, benchmark_id: str) -> list[str]:
    """The listing's task ids, by folder."""
    tasks = (await _listing(client, benchmark_id)).json()["tasks"]
    return [task["task_id"] for task in tasks]


async def test_one_appended_sentence_edits_all_sixteen_instructions(
    client, session, bundle_storage, users, repo, tmp_path
) -> None:
    """Sixteen drafts each gain a second revision whose only change is `instruction.md`,
    and the editor reads the same text from the same draft."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path)
    ids = await _task_ids(client, benchmark_id)
    assert len(ids) == 16

    done = await _bulk(
        client, benchmark_id, {"op": "append", "task_ids": ids, "text": SENTENCE}
    )
    assert done.status_code == 200, done.text
    items = done.json()["items"]
    assert [item["edited"] for item in items] == [True] * 16
    for item in items:
        assert (await _draft_instruction(client, item["draft_id"])).endswith(
            f"\n\n{SENTENCE}\n"
        )
        draft = (
            await client.get(f"/drafts/{item['draft_id']}", headers=as_user(OWNER))
        ).json()
        assert draft["current"]["sequence"] == 2
        assert await _changed_paths(session, bundle_storage, item["draft_id"]) == {
            "instruction.md"
        }
    one = items[0]
    assert (await _get(client, benchmark_id, one["path"])).text.endswith(
        SENTENCE + "\n"
    )
    listed = (await _listing(client, benchmark_id)).json()["tasks"]
    assert [task["edited"] for task in listed] == [True] * 16


async def _changed_paths(session, storage, draft_id: str) -> set[str]:
    """The files whose content differs between a draft's first and current revision."""
    digests = list(
        await session.scalars(
            sa.select(DraftRevision.manifest_digest)
            .where(DraftRevision.draft_id == UUID(draft_id))
            .order_by(DraftRevision.sequence)
        )
    )
    first, last = digests[0], digests[-1]
    trees = []
    for digest in (first, last):
        raw = await storage.get_prefix(digest, 16 * 1024 * 1024)
        trees.append(
            {e.path: (e.digest, e.directory) for e in decode_layer_manifest(raw)}
        )
    before, after = trees
    return {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}


async def test_a_second_bulk_edit_resumes_the_drafts(
    client, session, bundle_storage, users, repo, tmp_path
) -> None:
    """The same tasks get another revision on the same drafts, never a second draft."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path)
    ids = await _task_ids(client, benchmark_id)
    first = await _bulk(
        client, benchmark_id, {"op": "append", "task_ids": ids, "text": SENTENCE}
    )
    again = await _bulk(
        client, benchmark_id, {"op": "append", "task_ids": ids, "text": "Be brief."}
    )
    before = {item["task_id"]: item["draft_id"] for item in first.json()["items"]}
    after = {item["task_id"]: item["draft_id"] for item in again.json()["items"]}
    assert before == after
    drafts = await session.scalar(
        sa.select(sa.func.count(TaskDraft.draft_id)).where(
            TaskDraft.base_task_id.in_([UUID(i) for i in ids])
        )
    )
    assert drafts == 16
    text = await _draft_instruction(client, next(iter(after.values())))
    assert text.endswith(f"{SENTENCE}\n\nBe brief.\n")


async def test_a_replace_edits_the_matching_instructions_and_names_the_rest(
    client, session, users, repo, tmp_path
) -> None:
    """Ten of sixteen instructions hold the text: those become drafts, and the six
    others come back unchanged with a reason and no draft."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path)
    ids = await _task_ids(client, benchmark_id)
    new = f"{MARKER} Use review-orchestrator."

    done = await _bulk(
        client,
        benchmark_id,
        {"op": "replace", "task_ids": ids, "old": MARKER, "new": new},
    )
    assert done.status_code == 200, done.text
    items = done.json()["items"]
    edited = [item for item in items if item["edited"]]
    left = [item for item in items if not item["edited"]]
    assert (len(edited), len(left)) == (10, 6)
    assert all(item["draft_id"] is None and item["reason"] for item in left)
    for item in edited:
        assert new in await _draft_instruction(client, item["draft_id"])
    made = await session.scalar(
        sa.select(sa.func.count(TaskDraft.draft_id)).where(
            TaskDraft.base_task_id.in_([UUID(i) for i in ids])
        )
    )
    assert made == 10

    back = await _bulk(
        client,
        benchmark_id,
        {"op": "replace", "task_ids": ids, "old": new, "new": MARKER},
    )
    assert [item["edited"] for item in back.json()["items"]] == [False] * 16
    listed = (await _listing(client, benchmark_id)).json()["tasks"]
    assert [task["edited"] for task in listed] == [False] * 16


async def test_a_superseded_member_version_refuses_the_whole_edit(
    client, session, users, repo
) -> None:
    """Only the current version of a task can be drafted; nothing is edited."""
    benchmark_id, _ = await _linked(client, repo)
    alpha, beta = await _task_ids(client, benchmark_id)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == UUID(alpha))
        .values(superseded_by_task_id=UUID(beta))
    )
    await session.commit()

    refused = await _bulk(
        client,
        benchmark_id,
        {"op": "append", "task_ids": [beta, alpha], "text": SENTENCE},
    )
    assert refused.status_code == 409, refused.text
    assert "only the current immutable task version is editable" in refused.text
    listed = (await _listing(client, benchmark_id)).json()["tasks"]
    assert [task["edited"] for task in listed] == [False, False]


async def test_a_bulk_edit_names_only_tasks_of_the_benchmark(
    client, session, users, repo
) -> None:
    """A task id outside the imported members is refused and nothing is edited."""
    benchmark_id, _ = await _linked(client, repo)
    alpha, _ = await _task_ids(client, benchmark_id)
    refused = await _bulk(
        client,
        benchmark_id,
        {"op": "append", "task_ids": [alpha, str(UUID(int=7))], "text": SENTENCE},
    )
    assert refused.status_code == 422, refused.text
    listed = (await _listing(client, benchmark_id)).json()["tasks"]
    assert [task["edited"] for task in listed] == [False, False]


async def test_a_strangers_bulk_edit_answers_not_found(
    client, session, users, repo
) -> None:
    """Only the benchmark's owner edits its instructions."""
    benchmark_id, _ = await _linked(client, repo)
    ids = await _task_ids(client, benchmark_id)
    body = {"op": "append", "task_ids": ids, "text": SENTENCE}
    assert (await _bulk(client, benchmark_id, body)).status_code == 200
    assert (await _bulk(client, benchmark_id, body, STRANGER)).status_code == 404


def test_a_hostile_files_glob_finishes_in_linear_time() -> None:
    """`[prompts].files` comes from the repository, so a pattern of stacked `**`
    against a deep path must not backtrack; run apart so a hang can be timed out."""
    script = (
        "from ge_api.services.prompt_workspaces import template_files\n"
        "from ge_core.github_app import TreeEntry\n"
        "from ge_core.repo_manifest import Prompts\n"
        "path = '/'.join(['d'] * 60) + '/y'\n"
        "tree = [TreeEntry(path, '100644', 'blob', '0' * 40, 1)]\n"
        "files = Prompts(files=['/'.join(['**'] * 40) + '/x'])\n"
        "assert template_files(tree, files) == []\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True, timeout=10)


def test_files_globs_keep_their_folder_rules() -> None:
    """`**` spans folders, `*` and `?` stay inside one."""
    tree = [
        TreeEntry(path=path, mode="100644", kind="blob", sha="0" * 40, size=1)
        for path in ("src/a/prompt.md", "src/a/b/prompt.md", "src/prompt.md", "x.md")
    ]
    found = template_files(tree, Prompts(files=["src/**/prompt.md", "?.md"]))
    assert [entry.path for entry in found] == [
        "src/a/b/prompt.md",
        "src/a/prompt.md",
        "src/prompt.md",
        "x.md",
    ]
    assert template_files(tree, Prompts(files=["src/*/prompt.md"])) == [tree[0]]


async def test_a_replace_that_would_pass_the_file_cap_leaves_the_task_alone(
    client, session, bundle_storage, users, repo, tmp_path
) -> None:
    """The edited length is known before replacing, so an edit that would grow an
    instruction past the draft file cap is reported and never built in memory."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=2)
    ids = await _task_ids(client, benchmark_id)
    path = (await _listing(client, benchmark_id)).json()["tasks"][0]["path"]
    assert (await _put(client, benchmark_id, path, b"e" * 100_000)).status_code == 200

    done = await _bulk(
        client,
        benchmark_id,
        {"op": "replace", "task_ids": ids[:1], "old": "e", "new": "e" * 100},
    )

    assert done.status_code == 200, done.text
    [item] = done.json()["items"]
    assert item["edited"] is True  # the earlier PUT already made its draft
    assert "larger than" in item["reason"]
    assert (await _get(client, benchmark_id, path)).text == "e" * 100_000


async def test_a_bulk_edit_holds_an_upload_slot(
    client, users, repo, tmp_path, monkeypatch
) -> None:
    """Each task's bundle is read and rewritten, so a bulk edit takes one of the
    caller's upload slots like the file and overlay routes."""
    from ge_api import deps

    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=2)
    ids = await _task_ids(client, benchmark_id)
    monkeypatch.setitem(deps._uploads_in_flight, OWNER, deps.MAX_UPLOADS_PER_USER)

    busy = await _bulk(
        client, benchmark_id, {"op": "append", "task_ids": ids, "text": SENTENCE}
    )

    assert busy.status_code == 429, busy.text


async def test_the_listing_names_each_drafts_revision_and_other_changes(
    client, session, bundle_storage, users, repo, tmp_path
) -> None:
    """A launch needs each draft's current revision, and the Edited prompts arm names
    a draft that changes more than its instruction, such as its grader."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=2)
    ids = await _task_ids(client, benchmark_id)
    done = await _bulk(
        client, benchmark_id, {"op": "append", "task_ids": ids, "text": SENTENCE}
    )
    first, second = (item["draft_id"] for item in done.json()["items"])
    draft = (await client.get(f"/drafts/{second}", headers=as_user(OWNER))).json()
    saved = await client.put(
        f"/drafts/{second}/files/tests/test.sh",
        json={
            "content": "exit 1\n",
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text

    tasks = (await _listing(client, benchmark_id)).json()["tasks"]

    by_draft = {task["draft_id"]: task for task in tasks}
    assert by_draft[first]["other_changes"] == []
    assert by_draft[second]["other_changes"] == ["tests/test.sh"]
    assert by_draft[second]["revision_id"] == saved.json()["current"]["revision_id"]
    first_draft = (await client.get(f"/drafts/{first}", headers=as_user(OWNER))).json()
    assert by_draft[first]["revision_id"] == first_draft["current"]["revision_id"]


async def _picks(client, benchmark_id: str, body: dict | None, user: str = OWNER):
    """PUT the benchmark's picked prompts as *user*, or DELETE them with no *body*."""
    url = f"/custom-benchmarks/{benchmark_id}/prompts/picks"
    if body is None:
        return await client.delete(url, headers=as_user(user))
    return await client.put(url, json=body, headers=as_user(user))


async def test_picked_prompts_replace_the_manifest_and_reach_edits_and_overlays(
    client, session, bundle_storage, users, repo
) -> None:
    """A repository with no `[prompts]` lists what the owner picks from its tree: a
    skill folder (one skill) and a file, which save and build like declared ones."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    tree = await client.get(
        f"/custom-benchmarks/{benchmark_id}/prompts/tree", headers=as_user(OWNER)
    )
    assert tree.status_code == 200, tree.text
    entries = {entry["path"]: entry["kind"] for entry in tree.json()["entries"]}
    assert entries[f"{SKILLS}/review-orchestrator"] == "folder"
    assert entries[ORCHESTRATOR] == "file"
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter\n")
    ).status_code == 422

    picked = await _picks(
        client,
        benchmark_id,
        {"skills": [f"{SKILLS}/review-orchestrator"], "files": [TEMPLATE]},
    )
    assert picked.status_code == 200, picked.text

    body = (await _listing(client, benchmark_id)).json()
    assert body["picked"] is True
    assert {s["folder"]: [f["path"] for f in s["files"]] for s in body["skills"]} == {
        "review-orchestrator": [ORCHESTRATOR, REFERENCE]
    }
    assert [file["path"] for file in body["files"]] == [TEMPLATE]
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter\n")
    ).status_code == 200
    overlays = await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/overlays", headers=as_user(OWNER)
    )
    assert overlays.status_code == 200, overlays.text
    ids = overlays.json()
    assert ids["committed_overlay_id"] and ids["edited_overlay_id"]
    assert ids["committed_overlay_id"] != ids["edited_overlay_id"]

    assert (await _picks(client, benchmark_id, None)).status_code == 204
    body = (await _listing(client, benchmark_id)).json()
    assert (body["picked"], body["skills"], body["files"]) == (False, [], [])


async def test_a_pick_must_name_a_path_of_the_imported_tree(
    client, session, users, repo
) -> None:
    """A folder or file the commit lacks is refused, and nothing is stored."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    for body in (
        {"skills": ["src/plugin/nowhere"], "files": []},
        {"skills": [], "files": ["src/missing.md"]},
        {"skills": [ORCHESTRATOR], "files": []},
    ):
        refused = await _picks(client, benchmark_id, body)
        assert refused.status_code == 422, (body, refused.text)
    assert (await _listing(client, benchmark_id)).json()["picked"] is False


async def test_a_stranger_cannot_pick_prompts(client, session, users, repo) -> None:
    """Another user's benchmark answers like a missing one."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    body = {"skills": [f"{SKILLS}/review-orchestrator"], "files": []}
    assert (await _picks(client, benchmark_id, body)).status_code == 200
    assert (await _picks(client, benchmark_id, body, user=STRANGER)).status_code == 404


async def test_a_picked_skill_file_picks_its_skill_folder(
    client, session, users, repo
) -> None:
    """Ticking a skill's `SKILL.md` picks that skill, so its edits run, rather than a
    template that only reaches the pull request; picks stored that way read so too."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    picked = await _picks(client, benchmark_id, {"skills": [], "files": [ORCHESTRATOR]})
    assert picked.status_code == 200, picked.text

    body = (await _listing(client, benchmark_id)).json()
    assert {s["folder"]: [f["path"] for f in s["files"]] for s in body["skills"]} == {
        "review-orchestrator": [ORCHESTRATOR, REFERENCE]
    }
    assert body["files"] == []


async def test_changing_the_picks_rebuilds_the_committed_overlay(
    client, session, users, repo
) -> None:
    """The committed overlay is cached per commit; new picks on the same commit build
    it again from the newly picked skills."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    built = []
    for skills in ([f"{SKILLS}/review-orchestrator"], [f"{SKILLS}/review-security"]):
        picked = await _picks(client, benchmark_id, {"skills": skills, "files": []})
        assert picked.status_code == 200, picked.text
        overlays = await client.post(
            f"/custom-benchmarks/{benchmark_id}/prompts/overlays",
            headers=as_user(OWNER),
        )
        assert overlays.status_code == 200, overlays.text
        built.append(overlays.json()["committed_overlay_id"])
    assert (await _picks(client, benchmark_id, None)).status_code == 204
    overlays = await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/overlays", headers=as_user(OWNER)
    )
    assert overlays.status_code == 200, overlays.text
    built.append(overlays.json()["committed_overlay_id"])

    assert built[0] and built[1] and built[0] != built[1]
    assert built[2] is None


async def test_disconnecting_the_repository_keeps_the_benchmark_workspace(
    client, session, users, repo
) -> None:
    """Deleting a source with a prompt workspace succeeds; the workspace outlives the
    import it was synced to."""
    benchmark_id, source_id = await _linked(client, repo)
    saved = await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter\n")
    assert saved.status_code == 200, saved.text

    deleted = await client.delete(f"/repo-sources/{source_id}", headers=as_user(OWNER))

    assert deleted.status_code == 204, deleted.text
    workspace = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark_id)
        )
    )
    assert workspace is not None and workspace.import_id is None


async def test_an_edit_the_listing_no_longer_shows_is_listed_for_discarding(
    client, session, users, repo
) -> None:
    """An edited file gone from the tree, or no longer picked, is listed as unlisted
    (gone files as changed upstream) so the owner can discard it."""
    benchmark_id, _ = await _linked(client, repo)
    for path in (ORCHESTRATOR, REFERENCE):
        saved = await _put(client, benchmark_id, path, b"# Tighter\n")
        assert saved.status_code == 200, saved.text
    remaining = {k: v for k, v in PLUGIN_FILES.items() if k != REFERENCE}
    repo.install(committed(repo, remaining, PROMPTS_MANIFEST))
    picked = await _picks(
        client, benchmark_id, {"skills": [f"{SKILLS}/review-security"], "files": []}
    )
    assert picked.status_code == 200, picked.text

    body = (await _listing(client, benchmark_id)).json()
    assert [(f["path"], f["changed_upstream"]) for f in body["unlisted"]] == [
        (ORCHESTRATOR, False),
        (REFERENCE, True),
    ]
    discarded = await _discard(client, benchmark_id, REFERENCE)
    assert discarded.status_code == 204, discarded.text
    body = (await _listing(client, benchmark_id)).json()
    assert [f["path"] for f in body["unlisted"]] == [ORCHESTRATOR]


async def test_the_listing_carries_the_configured_roots_not_their_expansion(
    client, session, users, repo
) -> None:
    """A picked folder of skills is listed as its skills but returned as the one root,
    so a client re-saving the picks keeps skills a later import adds under it."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    picks = {"skills": [SKILLS], "files": ["scripts/**/*.tmpl"]}
    assert (await _picks(client, benchmark_id, picks)).status_code == 200

    body = (await _listing(client, benchmark_id)).json()
    assert len(body["skills"]) > 1
    assert body["roots"] == picks


def test_a_repeated_append_leaves_an_instruction_that_already_ends_with_it() -> None:
    """A retried append (its first answer lost) adds nothing the second time."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import AppendInstructions
    from ge_api.services.prompt_workspaces import _edited_text

    edit = AppendInstructions(op="append", task_ids=[uuid4()], text="Use the skill.\n")
    once, reason = _edited_text(edit, "Review the diff.\n")
    assert (once, reason) == ("Review the diff.\n\nUse the skill.\n", "")
    again, reason = _edited_text(edit, once)
    assert (again, reason) == (once, "already ends with that text")


def test_a_replacement_with_the_same_text_is_reported_unchanged() -> None:
    """Replacing a passage with itself edits nothing, so the outcome says why."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import ReplaceInstructions
    from ge_api.services.prompt_workspaces import _edited_text

    edit = ReplaceInstructions(op="replace", task_ids=[uuid4()], old="diff", new="diff")
    text, reason = _edited_text(edit, "Review the diff.\n")
    assert text == "Review the diff.\n"
    assert reason == "the replacement is the same as the text it replaces"


def test_a_replacement_is_sized_in_encoded_bytes() -> None:
    """Multibyte replacement text that fits in characters but not in UTF-8 bytes is
    listed unchanged, rather than failing the whole bulk edit at the write."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import ReplaceInstructions
    from ge_api.services.prompt_workspaces import MAX_FILE_BYTES, _edited_text

    current = "a" * (MAX_FILE_BYTES - 10) + "x"
    edit = ReplaceInstructions(op="replace", task_ids=[uuid4()], old="x", new="é" * 10)
    text, reason = _edited_text(edit, current)
    assert text == current
    assert reason == f"the edit would make it larger than {MAX_FILE_BYTES} bytes"


def test_a_child_folder_without_skill_md_is_not_a_skill() -> None:
    """Under a folder of skills, only children holding `SKILL.md` are skills, so an
    unrelated sibling folder cannot sink the overlay build."""
    from ge_api.services.prompt_workspaces import skill_files
    from ge_core.github_app import TreeEntry

    def blob(path: str) -> TreeEntry:
        """A regular file entry at *path*."""
        return TreeEntry(path=path, mode="100644", kind="blob", sha="a" * 40, size=1)

    tree = [blob(f"{SKILLS}/review-a/SKILL.md"), blob(f"{SKILLS}/shared/notes.md")]
    assert list(skill_files(tree, [SKILLS])) == [f"{SKILLS}/review-a"]


def test_an_append_is_sized_in_encoded_bytes() -> None:
    """An append that would carry an instruction past the cap is listed unchanged,
    rather than failing the whole bulk edit at the write."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import AppendInstructions
    from ge_api.services.prompt_workspaces import MAX_FILE_BYTES, _edited_text

    current = "a" * (MAX_FILE_BYTES - 4) + "\n"
    edit = AppendInstructions(op="append", task_ids=[uuid4()], text="é" * 4)
    text, reason = _edited_text(edit, current)
    assert text == current
    assert reason == f"the edit would make it larger than {MAX_FILE_BYTES} bytes"


async def test_step_instruction_uses_the_executed_draft_and_reverts_independently(
    client, session, users, repo
) -> None:
    """Step text reaches the draft bundle; reverting the root preserves step edits."""
    step = repo.folders["evals/tasks/alpha"] / "steps/review/instruction.md"
    step.parent.mkdir(parents=True)
    step.write_text("Read this step carefully.\n")
    repo.install()
    benchmark_id, _ = await _linked(client, repo)
    root = "evals/tasks/alpha/instruction.md"
    path = "evals/tasks/alpha/steps/review/instruction.md"
    alpha = next(
        task
        for task in (await _listing(client, benchmark_id)).json()["tasks"]
        if task["folder"] == "evals/tasks/alpha"
    )
    assert alpha["instruction_paths"] == [root, path]
    assert (
        await _get(client, benchmark_id, path)
    ).text == "Read this step carefully.\n"
    saved = await _put(
        client, benchmark_id, path, b"Output findings.json for this step.\n"
    )
    assert saved.status_code == 200, saved.text
    draft_id = saved.json()["draft_id"]
    from_draft = await client.get(
        f"/drafts/{draft_id}/files/steps/review/instruction.md", headers=as_user(OWNER)
    )
    assert from_draft.json()["content"] == "Output findings.json for this step.\n"
    await _put(client, benchmark_id, root, b"Temporary root prompt.\n")
    await _discard(client, benchmark_id, root)
    listed = (await _listing(client, benchmark_id)).json()
    alpha = next(
        task for task in listed["tasks"] if task["folder"] == "evals/tasks/alpha"
    )
    assert alpha["edited"] is True
    assert "steps/review/instruction.md" in alpha["other_changes"]
    assert (await _discard(client, benchmark_id, path)).status_code == 204
    assert (
        await _get(client, benchmark_id, path)
    ).text == "Read this step carefully.\n"
    assert not next(
        task
        for task in (await _listing(client, benchmark_id)).json()["tasks"]
        if task["folder"] == "evals/tasks/alpha"
    )["edited"]


async def test_listing_exposes_only_executable_bundle_instructions(
    client, session, users, repo
) -> None:
    """The shared listing includes executable steps and excludes other Markdown."""
    folder = repo.folders["evals/tasks/alpha"]
    paths = (
        "steps/review/instruction.md",
        "steps/review/references/instruction.md",
        "notes/instruction.md",
        "steps/review/README.md",
    )
    for path in paths:
        file = folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("Prompt-related text.\n")
    repo.install()
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    listing = (await _listing(client, benchmark_id)).json()
    alpha = next(task for task in listing["tasks"] if task["folder"].endswith("alpha"))
    assert alpha["instruction_paths"] == [
        "evals/tasks/alpha/instruction.md",
        "evals/tasks/alpha/steps/review/instruction.md",
    ]


@pytest.mark.parametrize("failure", ["missing", "legacy", "unreadable", "corrupt"])
async def test_listing_refuses_unavailable_instruction_manifests(
    client, session, users, repo, bundle_storage, monkeypatch, failure
) -> None:
    """Prompt listing refuses unavailable or unverifiable instruction manifests."""
    benchmark_id, _ = await _linked(client, repo)
    listed = (await _listing(client, benchmark_id)).json()
    task = await session.get_one(Task, UUID(listed["tasks"][0]["task_id"]))
    if failure == "missing":
        task.archive_digest = None
    elif failure == "legacy":
        task.archive_digest = (await bundle_storage.put_bytes(b"legacy tarball")).digest
    else:
        original = bundle_storage.get_prefix
        digest = task.archive_digest

        async def unavailable_manifest(key, max_bytes):
            """Fail only this task's manifest read through the real reader."""
            if key == digest:
                if failure == "unreadable":
                    raise OSError("storage unavailable")
                return b"mismatched content"
            return await original(key, max_bytes)

        monkeypatch.setattr(bundle_storage, "get_prefix", unavailable_manifest)
    await session.commit()
    response = await _listing(client, benchmark_id)
    assert response.status_code == 409, response.text
    assert "task" in response.json()["detail"]


async def test_import_drops_removed_step_edits_and_preserves_remaining_prompts(
    client, session, users, repo
) -> None:
    """A removed step cannot block rebasing the surviving instruction edits."""
    folder = repo.folders["evals/tasks/alpha"]
    removed = folder / "steps/removed/instruction.md"
    kept = folder / "steps/kept/instruction.md"
    for path in (removed, kept):
        path.parent.mkdir(parents=True)
        path.write_text("Original step.\n")
    repo.install()
    benchmark_id, source_id = await _linked(client, repo)
    for path in (
        "instruction.md",
        "steps/removed/instruction.md",
        "steps/kept/instruction.md",
    ):
        saved = await _put(
            client,
            benchmark_id,
            f"evals/tasks/alpha/{path}",
            f"Edited {path}.\n".encode(),
        )
        assert saved.status_code == 200, saved.text
    old_draft = saved.json()["draft_id"]
    removed.unlink()
    kept.write_text("Upstream kept step.\n")
    repo.install(committed(repo, manifest=PROMPTS_MANIFEST))
    assert (await _import(client, source_id)).status_code == 202
    listed = await _listing(client, benchmark_id)
    assert listed.status_code == 200, listed.text
    alpha = next(
        task for task in listed.json()["tasks"] if task["folder"] == "evals/tasks/alpha"
    )
    assert alpha["draft_id"] != old_draft
    for path in ("instruction.md", "steps/kept/instruction.md"):
        assert (
            await _get(client, benchmark_id, f"evals/tasks/alpha/{path}")
        ).text == f"Edited {path}.\n"
    missing = await client.get(
        f"/drafts/{alpha['draft_id']}/files/steps/removed/instruction.md",
        headers=as_user(OWNER),
    )
    assert missing.status_code == 404, missing.text
    again = await _listing(client, benchmark_id)
    assert again.status_code == 200
    assert (
        next(
            task
            for task in again.json()["tasks"]
            if task["folder"] == "evals/tasks/alpha"
        )["draft_id"]
        == alpha["draft_id"]
    )


async def test_benchmark_editor_cannot_read_repository_prompts(
    client, session, users, repo
) -> None:
    """Benchmark editing grants no access to the owner's private repository."""
    from ge_api.db.tables import User

    benchmark_id, _ = await _linked(client, repo)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="editor@example.com")
    )
    grant = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "editor@example.com", "can_edit": True},
    )
    assert grant.status_code == 204, grant.text
    assert (await _listing(client, benchmark_id, STRANGER)).status_code == 404


async def _view(client, benchmark_id: str, body: dict, user: str = OWNER):
    """PUT the caller's ticked prompt files and bulk-edit tasks as *user*."""
    return await client.put(
        f"/custom-benchmarks/{benchmark_id}/prompts/view",
        json=body,
        headers=as_user(user),
    )


async def test_the_listing_brings_back_the_callers_ticks_from_any_browser(
    client, session, users, repo
) -> None:
    """2026-10-17: the Prompts tab's ticks live in the database, not one browser's
    storage. The listing starts with skill entrypoints, then returns what was put."""
    benchmark_id, _ = await _linked(client, repo)
    first = (await _listing(client, benchmark_id)).json()
    assert first["view"] == {
        "open_paths": [ORCHESTRATOR, SECURITY],
        "selected_task_ids": [],
        "saved": False,
    }
    beta = first["tasks"][1]["task_id"]

    put = await _view(
        client,
        benchmark_id,
        {"open_paths": [SECURITY, ORCHESTRATOR], "selected_task_ids": [beta]},
    )
    assert put.status_code == 200, put.text
    assert put.json() == {
        "open_paths": [SECURITY, ORCHESTRATOR],
        "selected_task_ids": [beta],
        "saved": True,
    }
    again = (await _listing(client, benchmark_id)).json()["view"]
    assert again == put.json()

    cleared = await _view(
        client, benchmark_id, {"open_paths": [], "selected_task_ids": []}
    )
    assert cleared.status_code == 200, cleared.text
    assert (await _listing(client, benchmark_id)).json()["view"] == {
        "open_paths": [],
        "selected_task_ids": [],
        "saved": True,
    }


async def test_each_user_keeps_their_own_ticks(client, session, users, repo) -> None:
    """An admin reading the owner's benchmark sees none of the owner's ticks, and their
    own save leaves the owner's untouched; a stranger cannot save ticks at all."""
    benchmark_id, _ = await _linked(client, repo)
    assert (
        await _view(client, benchmark_id, {"open_paths": [SECURITY]})
    ).status_code == 200

    admin = (await _listing(client, benchmark_id, "dev-admin")).json()["view"]
    assert admin == {
        "open_paths": [ORCHESTRATOR, SECURITY],
        "selected_task_ids": [],
        "saved": False,
    }
    saved = await _view(client, benchmark_id, {"open_paths": [TEMPLATE]}, "dev-admin")
    assert saved.status_code == 200, saved.text

    assert (await _listing(client, benchmark_id)).json()["view"]["open_paths"] == [
        SECURITY
    ]
    assert (await _listing(client, benchmark_id, "dev-admin")).json()["view"][
        "open_paths"
    ] == [TEMPLATE]
    refused = await _view(client, benchmark_id, {"open_paths": [SECURITY]}, STRANGER)
    assert refused.status_code == 404


async def test_an_archived_benchmark_still_remembers_ticks(
    client, session, users, repo
) -> None:
    """Archiving makes the prompts read-only; ticking which to read is not an edit."""
    benchmark_id, _ = await _linked(client, repo)
    archived = await client.post(
        f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(OWNER)
    )
    assert archived.status_code == 200, archived.text
    saved = await _view(client, benchmark_id, {"open_paths": [REFERENCE]})
    assert saved.status_code == 200, saved.text
    assert (await _listing(client, benchmark_id)).json()["view"]["open_paths"] == [
        REFERENCE
    ]


async def test_deleting_the_benchmark_takes_its_remembered_ticks(
    client, session, users, repo
) -> None:
    """A delete is a delete: the views go with the benchmark they belong to."""
    benchmark_id, _ = await _linked(client, repo)
    assert (
        await _view(client, benchmark_id, {"open_paths": [SECURITY]})
    ).status_code == 200
    preview = await client.post(
        f"/custom-benchmarks/{benchmark_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        f"/custom-benchmarks/{benchmark_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert deleted.status_code == 200, deleted.text
    assert await session.get(CustomBenchmark, UUID(benchmark_id)) is None
    left = await session.scalar(
        sa.select(sa.func.count()).select_from(PromptWorkspaceView)
    )
    assert left == 0


def test_a_bulk_edit_takes_every_task_a_select_all_ticks() -> None:
    """A select-all past 1,000 tasks validates: the request sets no task count cap."""
    from uuid import uuid4

    from pydantic import TypeAdapter

    from ge_api.prompt_workspace_schemas import InstructionsEdit

    ids = [str(uuid4()) for _ in range(1001)]
    adapter = TypeAdapter(InstructionsEdit)
    replace = adapter.validate_python(
        {"op": "replace", "task_ids": ids, "old": "a", "new": "b"}
    )
    append = adapter.validate_python({"op": "append", "task_ids": ids, "text": "a"})
    assert len(replace.task_ids) == len(append.task_ids) == 1001


def test_a_bulk_edit_never_names_more_tasks_than_a_benchmark_can_hold() -> None:
    """Past the benchmark member limit no list can be real, so it is refused unread."""
    from uuid import uuid4

    from pydantic import TypeAdapter, ValidationError

    from ge_api.custom_benchmark_limits import CUSTOM_BENCHMARK_MEMBER_LIMIT
    from ge_api.prompt_workspace_schemas import InstructionsEdit

    ids = [str(uuid4()) for _ in range(CUSTOM_BENCHMARK_MEMBER_LIMIT + 1)]
    adapter = TypeAdapter(InstructionsEdit)
    with pytest.raises(ValidationError, match="too_long|at most"):
        adapter.validate_python({"op": "append", "task_ids": ids, "text": "a"})
    with pytest.raises(ValidationError, match="too_long|at most"):
        adapter.validate_python(
            {"op": "replace", "task_ids": ids, "old": "a", "new": "b"}
        )


async def test_listing_batches_authorization_and_bounds_manifest_reads(
    client, session, engine, users, repo, tmp_path, bundle_storage, monkeypatch
) -> None:
    """A large listing authorizes once and reads eight immutable manifests at a time."""
    benchmark_id, _ = await _many_tasks(client, repo, tmp_path, count=17)
    tasks = list(await session.scalars(sa.select(Task).order_by(Task.name)))
    tasks[-1].archive_digest = tasks[-2].archive_digest
    await session.commit()
    digests = {task.archive_digest for task in tasks}
    original = bundle_storage.get_prefix
    active = peak = queries = 0
    reads = []
    first_batch = asyncio.Event()

    async def read_manifest(key, max_bytes):
        """Hold the first reads until the bounded batch starts together."""
        nonlocal active, peak
        assert key in digests
        reads.append(key)
        active += 1
        peak = max(peak, active)
        if active == 8:
            first_batch.set()
        try:
            await asyncio.wait_for(first_batch.wait(), timeout=2)
            return await original(key, max_bytes)
        finally:
            active -= 1

    def count_queries(connection, cursor, statement, parameters, context, many):
        """Count direct task lookups and reject SQL during concurrent object reads."""
        nonlocal queries
        assert active == 0
        query = context.compiled.statement if context.compiled else None
        if isinstance(query, sa.sql.Select) and any(
            getattr(item, "name", None) == "tasks" for item in query.get_final_froms()
        ):
            queries += 1

    monkeypatch.setattr(bundle_storage, "get_prefix", read_manifest)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", count_queries)
    try:
        response = await _listing(client, benchmark_id)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", count_queries)
    assert response.status_code == 200, response.text
    assert queries == 1
    assert len(reads) == len(set(reads)) == 16
    assert peak == 8
    assert active == 0
    listed = response.json()["tasks"]
    assert [task["folder"] for task in listed] == sorted(repo.folders)
    assert len(listed) == 17
    assert all(
        task["instruction_paths"] == [f"{task['folder']}/instruction.md"]
        for task in listed
    )


async def test_listing_authorizes_all_tasks_before_reading_manifests(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """An unreadable member refuses the listing before any manifest I/O starts."""
    benchmark_id, _ = await _linked(client, repo)
    task = await session.scalar(sa.select(Task).where(Task.name == "beta"))
    assert task is not None
    task.contributor_id = STRANGER
    task.visibility = TaskVisibility.PRIVATE
    await session.commit()
    original = bundle_storage.get_prefix
    reads = []

    async def record_read(key, max_bytes):
        """Record any manifest I/O attempted before authorization completes."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 404, response.text
    assert reads == []


async def test_listing_member_budget_refuses_before_manifest_io(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """A complete listing refuses excess members, including duplicate manifests."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    tasks = list(await session.scalars(sa.select(Task)))
    tasks[1].archive_digest = tasks[0].archive_digest
    await session.commit()
    original = bundle_storage.get_prefix
    reads = []

    async def record_read(key, max_bytes):
        """Retain every requested manifest read."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    monkeypatch.setattr(limits, "MAX_TASK_MANIFESTS", 1)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 409, response.text
    assert "capacity" in response.json()["detail"]
    assert reads == []
    monkeypatch.setattr(limits, "MAX_TASK_MANIFESTS", 2)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert len(response.json()["tasks"]) == 2
    assert len(reads) == 1


@pytest.mark.parametrize("extra_probe_byte", [0, 1])
async def test_listing_manifest_bytes_are_bounded_before_decoding(
    client, session, users, repo, bundle_storage, monkeypatch, extra_probe_byte
) -> None:
    """The aggregate cap bounds transferred bytes and refuses before excess decode."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services import task_tree

    benchmark_id, _ = await _linked(client, repo)
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    original = bundle_storage.get_prefix
    total = sum([len(await original(key, 16 * 1024 * 1024 + 1)) for key in digests])
    budget = total + extra_probe_byte
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", budget)
    decoded, transferred = [], []
    decode = task_tree._decode_entries

    async def record_read(key, max_bytes):
        """Retain transfer sizes and enforce each reader's aggregate allowance."""
        raw = await original(key, max_bytes)
        transferred.append(len(raw))
        assert sum(transferred) <= budget
        return raw

    def record_decode(raw, digest, subject):
        """Record only payloads admitted to the authoritative decoder."""
        decoded.append(digest)
        return decode(raw, digest, subject)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    monkeypatch.setattr(task_tree, "_decode_entries", record_decode)
    response = await _listing(client, benchmark_id)
    if extra_probe_byte:
        assert response.status_code == 200, response.text
        assert len(response.json()["tasks"]) == len(decoded) == 2
    else:
        assert response.status_code == 409, response.text
        assert "capacity" in response.json()["detail"]
        assert len(decoded) == 1
    assert sum(transferred) <= budget
    assert limits._listings_in_flight == {}


@pytest.mark.parametrize("scope", ["user", "process"])
async def test_listing_admission_refuses_before_source_or_manifest_reads(
    client, users, repo, bundle_storage, monkeypatch, scope
) -> None:
    """User and process admission reject concurrent listing work before any reads."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    held = (
        {OWNER: limits.MAX_LISTINGS_PER_USER}
        if scope == "user"
        else {
            "other-a": limits.MAX_LISTINGS_PER_USER,
            "other-b": limits.MAX_LISTINGS_PER_USER,
        }
    )
    monkeypatch.setattr(limits, "_listings_in_flight", held)
    reads = []
    original = bundle_storage.get_prefix

    async def record_read(key, max_bytes):
        """Record unexpected storage reads after admission refusal."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", record_read)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "30"
    assert reads == []
    held.clear()
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert limits._listings_in_flight == {}


async def test_cancelled_listing_holds_admission_until_manifest_decode_finishes(
    client, users, repo, monkeypatch
) -> None:
    """Cancellation drains running manifest threads before releasing listing slots."""
    from ge_api import prompt_listing_limits as limits
    from ge_api.services import task_tree

    benchmark_id, _ = await _linked(client, repo)
    started, release = threading.Event(), threading.Event()
    decode = task_tree._decode_entries

    def blocked_decode(raw, digest, subject):
        """Retain a real decoder thread until the cancellation assertion finishes."""
        started.set()
        assert release.wait(timeout=5)
        return decode(raw, digest, subject)

    monkeypatch.setattr(task_tree, "_decode_entries", blocked_decode)
    request = asyncio.create_task(_listing(client, benchmark_id))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
        assert limits._listings_in_flight.get(OWNER) == 1
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
        assert limits._listings_in_flight.get(OWNER) == 1
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    assert request.cancelled()
    assert limits._listings_in_flight == {}


@pytest.mark.parametrize(
    ("saved", "open_paths", "skills", "expected"),
    [
        (True, [], [ORCHESTRATOR], []),
        (True, ["stale.md", TEMPLATE], [ORCHESTRATOR], ["stale.md", TEMPLATE]),
        (False, ["stale.md"], [ORCHESTRATOR, REFERENCE], [ORCHESTRATOR]),
        (False, [], [REFERENCE], ["tasks/alpha/instruction.md"]),
    ],
)
def test_effective_prompt_paths_preserves_saved_views_and_initial_defaults(
    saved, open_paths, skills, expected
) -> None:
    """Prompts and QA share defaults while respecting saved empty or stale paths."""
    from ge_api.prompt_workspace_schemas import PromptViewRead
    from ge_api.services.prompt_workspaces import effective_prompt_paths

    view = PromptViewRead(saved=saved, open_paths=open_paths)
    assert (
        effective_prompt_paths(view, skills, ["tasks/alpha/instruction.md"]) == expected
    )


async def test_listing_releases_database_transaction_during_github_reads(
    client, session, users, repo, api_app, monkeypatch
) -> None:
    """Remote source discovery runs after the route releases its transaction."""
    benchmark_id, _ = await _linked(client, repo)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    reads = []

    def observe(request):
        """Record transaction state at every real GitHub transport request."""
        reads.append((request.url.path, session.in_transaction()))
        return original(request)

    monkeypatch.setattr(transport, "handler", observe)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert reads
    assert not any(held for _, held in reads), reads


async def test_listing_reuses_base_and_budgets_draft_revision_manifests(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Edited tasks fetch each base and draft revision once under the same budget."""
    benchmark_id, _ = await _linked(client, repo)
    saved = await _put(
        client, benchmark_id, "evals/tasks/alpha/instruction.md", b"Edited prompt.\n"
    )
    assert saved.status_code == 200, saved.text
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    draft = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
    revision = await session.get_one(DraftRevision, draft.current_revision_id)
    expected = set(digests + [revision.manifest_digest])
    original = bundle_storage.get_prefix
    reads = []

    async def observe(key, max_bytes):
        """Count every manifest prefix and payload read through the real store."""
        reads.append(key)
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert set(reads) == expected
    assert len(reads) == len(expected)
    edited = next(task for task in response.json()["tasks"] if task["edited"])
    assert edited["revision_id"] == str(revision.revision_id)
    assert edited["other_changes"] == []


async def test_listing_draft_revision_cannot_bypass_aggregate_manifest_budget(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Draft revisions consume the remaining aggregate allowance before decoding."""
    from ge_api import prompt_listing_limits as limits

    benchmark_id, _ = await _linked(client, repo)
    saved = await _put(
        client, benchmark_id, "evals/tasks/alpha/instruction.md", b"Edited prompt.\n"
    )
    assert saved.status_code == 200, saved.text
    digests = list(await session.scalars(sa.select(Task.archive_digest)))
    draft = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
    revision = await session.get_one(DraftRevision, draft.current_revision_id)
    original = bundle_storage.get_prefix
    total = sum(
        [
            len(await original(key, 16 * 1024 * 1024 + 1))
            for key in digests + [revision.manifest_digest]
        ]
    )
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", total - 1)
    transferred = []

    async def observe(key, max_bytes):
        """Retain actual transfer sizes for base and draft manifests together."""
        raw = await original(key, max_bytes)
        transferred.append(len(raw))
        return raw

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    response = await _listing(client, benchmark_id)
    assert response.status_code == 409, response.text
    assert "capacity" in response.json()["detail"]
    assert sum(transferred) <= limits.MAX_MANIFEST_READ_BYTES


@pytest.mark.parametrize("legacy_files", [[ORCHESTRATOR, ORCHESTRATOR], None])
async def test_listing_source_identity_matches_normalized_legacy_picks(
    client, session, users, repo, api_app, legacy_files
) -> None:
    """Legacy skill-file picks and absent file arrays share the applied identity."""
    from ge_api.services import prompt_workspaces as workspace
    from ge_core.ports.identity import Principal, Role

    benchmark_id, _ = await _linked(client, repo)
    link = await session.get_one(RepoBenchmark, UUID(benchmark_id))
    session.add(
        PromptWorkspace(
            benchmark_id=UUID(benchmark_id),
            import_id=link.import_id,
            picked_skills=[],
            picked_files=legacy_files,
        )
    )
    await session.commit()
    listing, identity = await workspace.discover_prompts(
        session,
        api_app.state.services.storage,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        UUID(benchmark_id),
        api_app.state.github_app,
    )
    assert identity == await workspace.read_prompt_source_identity(
        session, UUID(benchmark_id)
    )
    assert identity.picked_skills == tuple(listing.roots.skills)
    assert identity.picked_files == tuple(listing.roots.files)


async def test_open_repo_flushes_authorized_rename_without_committing_caller(
    client, session, users, repo, api_app
) -> None:
    """Authorized renames become visible without committing the caller writes."""
    from ge_api.db.tables import RepoSource
    from ge_api.services import prompt_workspaces as workspace
    from ge_core.ports.identity import Principal, Role

    benchmark_id, source_id = await _linked(client, repo)
    source = await session.get_one(RepoSource, UUID(source_id))
    source.full_name = "acme/previous-name"
    await session.commit()
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    base = await workspace.load_base(session, principal, UUID(benchmark_id))
    commits = []

    def record_commit(sync_session):
        """Record commits attempted while opening the caller's repository."""
        commits.append(True)

    sa.event.listen(session.sync_session, "after_commit", record_commit)
    try:
        await workspace.open_repo(session, base, api_app.state.github_app)
        name = await session.scalar(
            sa.select(RepoSource.full_name).where(
                RepoSource.source_id == UUID(source_id)
            )
        )
    finally:
        sa.event.remove(session.sync_session, "after_commit", record_commit)
    assert name == "davidbzyk/Ollama"
    assert commits == []


async def test_listing_unsaved_defaults_include_step_only_task_instructions(
    client, session, users, repo, bundle_storage
) -> None:
    """A task without root instructions defaults to its real executable step prompt."""
    benchmark_id, _ = await _linked(client, repo, manifest=None)
    folder = repo.folders["evals/tasks/alpha"]
    (folder / "instruction.md").unlink()
    step = folder / "steps/review/instruction.md"
    step.parent.mkdir(parents=True)
    step.write_text("Review this step.\n")
    task = await session.scalar(sa.select(Task).where(Task.name == "alpha"))
    task.archive_digest = (await bundle_storage.put_dir_layered(folder)).digest
    await session.commit()
    response = await _listing(client, benchmark_id)
    assert response.status_code == 200, response.text
    assert response.json()["view"]["open_paths"] == [
        "evals/tasks/alpha/steps/review/instruction.md",
        "evals/tasks/beta/instruction.md",
    ]


async def test_phased_listing_revalidates_source_and_preserves_caller_transaction(
    client, session, users, repo, api_app, bundle_storage
) -> None:
    """A changed source refuses prefetched data without committing caller writes."""
    from ge_api.db.tables import RepoSource
    from ge_api.services import prompt_workspaces as workspace
    from ge_core.ports.identity import Principal, Role

    benchmark_id, source_id = await _linked(client, repo)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    prepared = await workspace.prepare_repo_read(session, principal, UUID(benchmark_id))
    assert session.in_transaction()
    await session.commit()
    fetched = await workspace.fetch_repo_read(prepared, api_app.state.github_app)
    assert not session.in_transaction()
    await session.execute(
        sa.update(RepoSource)
        .where(RepoSource.source_id == UUID(source_id))
        .values(github_user_id=1)
    )
    commits = []

    def record_commit(sync_session):
        """Record any unintended commit during stale-source refusal."""
        commits.append(True)

    sa.event.listen(session.sync_session, "after_commit", record_commit)
    try:
        with pytest.raises(WorkspaceRefused, match="source or import changed"):
            await workspace.discover_prompts(
                session,
                bundle_storage,
                principal,
                UUID(benchmark_id),
                api_app.state.github_app,
                prepared=fetched,
            )
    finally:
        sa.event.remove(session.sync_session, "after_commit", record_commit)
    assert commits == []
    assert session.in_transaction()
