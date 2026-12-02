"""Prompt workspaces (2026-10-11): a repository benchmark's declared prompts, listed at
its imported commit and edited on the platform, in GitHub's 2026-10-10 body shapes."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import tracemalloc
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmarks_api_support import BODY as BENCHMARK
from prompt_workspace_helpers import (  # noqa: F401 -- shared helpers remain importable
    MARKER,
    ORCHESTRATOR,
    PLUGIN_FILES,
    PROMPTS_MANIFEST,
    REFERENCE,
    SECURITY,
    SKILLS,
    TEMPLATE,
    _files,
    _linked,
    _listing,
    _many_tasks,
    _picks,
    _put,
    as_new_commit,
    committed,
)
from prompt_workspace_helpers import (
    repo as repo,
)
from test_repo_imports_api import (
    COMMIT,
    REPO,
    SET_B,
    _import,
    _source,
    two_sets,
)
from repo_sources_api_support import (
    OWNER,
    PERMISSION,
    STRANGER,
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
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.prompt_workspaces import (
    ArchiveMember,
    WorkspaceRefused,
    overlay_archive,
    template_files,
)
from ge_api.services.skill_refinement import overlay_from_entries
from ge_api.testing import as_user
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, decode_layer_manifest
from ge_core.repo_manifest import Prompts




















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












async def _view(client, benchmark_id: str, body: dict, user: str = OWNER):
    """PUT the caller's ticked prompt files and bulk-edit tasks as *user*."""
    return await client.put(
        f"/custom-benchmarks/{benchmark_id}/prompts/view",
        json=body,
        headers=as_user(user),
    )




async def _share(
    session, benchmark_id: str, *, can_edit: bool, user: str = STRANGER
) -> None:
    """Give *user* a View or Edit grant on the owner's benchmark."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=UUID(benchmark_id),
            user_id=user,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()




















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
