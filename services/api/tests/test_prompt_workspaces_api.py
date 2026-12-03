"""Prompt workspaces (2026-10-11): a repository benchmark's declared prompts, listed at
its imported commit and edited on the platform, in GitHub's 2026-10-10 body shapes."""

from __future__ import annotations

import io
import tarfile
import tracemalloc
from uuid import UUID

import pytest
import sqlalchemy as sa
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
from repo_sources_api_support import (
    OWNER,
    STRANGER,
)

from ge_api.db.tables import (
    DraftRevision,
    SkillOverlay,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.prompt_workspaces import (
    ArchiveMember,
    WorkspaceRefused,
    overlay_archive,
    template_files,
)
from ge_api.testing import as_user
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.repo_manifest import Prompts


async def _get(client, benchmark_id: str, path: str, user: str = OWNER):
    """Read the workspace's content of *path*, as *user*."""
    return await client.get(_files(benchmark_id, path), headers=as_user(user))


async def _discard(client, benchmark_id: str, path: str, user: str = OWNER):
    """Discard the workspace's edit of *path*, as *user*."""
    return await client.delete(_files(benchmark_id, path), headers=as_user(user))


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


async def _digest(session, overlay_id: str) -> str:
    """The manifest digest a stored overlay is known by."""
    return (await session.get(SkillOverlay, UUID(overlay_id))).manifest_digest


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


def _base(can_edit: bool = True):
    """A benchmark and import identity for the workspace helpers."""
    from types import SimpleNamespace
    from uuid import uuid4

    return SimpleNamespace(
        benchmark=SimpleNamespace(benchmark_id=uuid4()),
        imported=SimpleNamespace(import_id=uuid4()),
        can_edit=can_edit,
    )


async def test_a_view_share_reads_no_workspace_however_it_asks() -> None:
    """Authoring from a View share reads as if none were started: no row is read or
    made, so a share can never create the owner's workspace."""
    from unittest.mock import AsyncMock

    from ge_api.services.prompt_workspaces import _workspace

    for create in (True, False):
        session = AsyncMock()
        assert await _workspace(session, _base(can_edit=False), create=create) is None
        assert session.scalar.await_count == 0
        assert session.execute.await_count == 0


async def test_a_missing_workspace_is_made_once_and_read_again_when_asked() -> None:
    """A create inserts before reading again, so a concurrent insert is the row the
    caller gets; a read never inserts."""
    from unittest.mock import AsyncMock

    from ge_api.services.prompt_workspaces import _workspace

    made = object()
    session = AsyncMock()
    session.scalar.side_effect = [None, made]
    assert await _workspace(session, _base(), create=True) is made
    assert (session.scalar.await_count, session.execute.await_count) == (2, 1)

    read = AsyncMock()
    read.scalar.return_value = None
    assert await _workspace(read, _base(), create=False) is None
    assert read.execute.await_count == 0


async def test_edits_are_indexed_by_path_and_no_workspace_reads_nothing() -> None:
    """A benchmark with no workspace has no edits and reads none; a row's edits are
    keyed by their path."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services.prompt_workspaces import _edited_files

    idle = AsyncMock()
    assert await _edited_files(idle, None) == {}
    assert idle.scalars.await_count == 0

    session = AsyncMock()
    rows = [SimpleNamespace(path="a.md"), SimpleNamespace(path="b.md")]
    session.scalars.return_value = rows
    assert await _edited_files(session, SimpleNamespace(workspace_id="w")) == {
        "a.md": rows[0],
        "b.md": rows[1],
    }


def test_a_tree_file_reports_an_edit_and_a_change_upstream() -> None:
    """An unedited file is the tree's size; an edit brings its own size and digest,
    and is changed upstream only when the tree's blob moved."""
    from uuid import uuid4

    from ge_api.db.tables import PromptWorkspaceFile
    from ge_api.services.prompt_workspaces import _file_read

    def edit(sha: str):
        """An edit made from the tree's blob *sha*."""
        return PromptWorkspaceFile(
            workspace_id=uuid4(),
            path="a.md",
            digest="sha256:" + "e" * 64,
            size_bytes=5,
            base_blob_sha=sha,
        )

    entry = TreeEntry("a.md", "100644", "blob", "1" * 40, 9)
    unedited = _file_read(entry, {})
    assert (unedited.size, unedited.edited, unedited.changed_upstream) == (
        9,
        False,
        False,
    )
    assert unedited.digest is None

    same = _file_read(entry, {"a.md": edit("1" * 40)})
    assert (same.size, same.edited, same.changed_upstream) == (5, True, False)
    assert same.digest == "sha256:" + "e" * 64

    moved = _file_read(entry, {"a.md": edit("2" * 40)})
    assert moved.changed_upstream is True


def test_an_unlisted_edit_is_changed_upstream_only_when_its_file_left_or_moved() -> (
    None
):
    """An edit the listing no longer shows is changed upstream when its path left the
    tree, and when the tree still holds a different blob there."""
    from uuid import uuid4

    from ge_api.db.tables import PromptWorkspaceFile
    from ge_api.services.prompt_workspaces import _unlisted_read

    row = PromptWorkspaceFile(
        workspace_id=uuid4(),
        path="gone.md",
        digest="sha256:" + "e" * 64,
        size_bytes=5,
        base_blob_sha="1" * 40,
    )

    assert _unlisted_read("gone.md", row, None).changed_upstream is True
    same = TreeEntry("gone.md", "100644", "blob", "1" * 40, 5)
    assert _unlisted_read("gone.md", row, same).changed_upstream is False
    moved = TreeEntry("gone.md", "100644", "blob", "2" * 40, 5)
    assert _unlisted_read("gone.md", row, moved).changed_upstream is True


def test_ticks_offer_stable_skill_files_every_instruction_and_each_root() -> None:
    """A tick list takes a skill file only while its blob is current, every task's
    declared instructions, and every skill's root."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import (
        PromptFileRead,
        PromptSkillRead,
        PromptTaskRead,
    )
    from ge_api.services.prompt_workspaces import tick_candidates

    stable = PromptFileRead(path="skills/a/SKILL.md", size=3)
    moved = PromptFileRead(path="skills/a/notes.md", size=4, changed_upstream=True)
    skills = [
        PromptSkillRead(
            folder="a",
            path="skills/a",
            files=[stable, moved, PromptFileRead(path="x", size=5)],
        )
    ]
    tasks = [
        PromptTaskRead(
            task_id=uuid4(),
            name="alpha",
            folder="tasks/alpha",
            path="tasks/alpha",
            instruction_paths=["tasks/alpha/instruction.md"],
        ),
        PromptTaskRead(
            task_id=uuid4(),
            name="beta",
            folder="tasks/beta",
            path="tasks/beta",
            instruction_paths=[
                "tasks/beta/instruction.md",
                "tasks/beta/steps/one/instruction.md",
            ],
        ),
    ]

    assert tick_candidates(skills, tasks) == (
        ["skills/a/SKILL.md", "x"],
        [
            "tasks/alpha/instruction.md",
            "tasks/beta/instruction.md",
            "tasks/beta/steps/one/instruction.md",
        ],
        ["skills/a"],
    )


async def test_a_saved_view_is_read_back_and_an_absent_one_is_unsaved() -> None:
    """A caller with a row reads its own ticks as saved; without one they read an
    unsaved empty view."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.prompt_workspaces import read_view

    empty = AsyncMock()
    empty.get.return_value = None
    unsaved = await read_view(empty, SimpleNamespace(user_id="u"), uuid4())
    assert (unsaved.open_paths, unsaved.selected_task_ids, unsaved.saved) == (
        [],
        [],
        False,
    )

    chosen = uuid4()
    empty.get.return_value = SimpleNamespace(
        open_paths=["a.md"], selected_task_ids=[chosen]
    )
    saved = await read_view(empty, SimpleNamespace(user_id="u"), uuid4())
    assert (saved.open_paths, saved.selected_task_ids, saved.saved) == (
        ["a.md"],
        [chosen],
        True,
    )


def test_forgetting_the_committed_overlay_clears_its_id_commit_and_members() -> None:
    """Picks replace the manifest's prompts, so the cached committed overlay and the
    three fields that identify it are cleared."""
    from uuid import uuid4

    from ge_api.db.tables import PromptWorkspace
    from ge_api.services.prompt_workspaces import _forget_committed_overlay

    workspace = PromptWorkspace(
        workspace_id=uuid4(),
        benchmark_id=uuid4(),
        committed_overlay_id=uuid4(),
        committed_commit="a" * 40,
        committed_members="digest",
    )
    _forget_committed_overlay(workspace)
    assert (
        workspace.committed_overlay_id,
        workspace.committed_commit,
        workspace.committed_members,
    ) == (None, None, None)


def test_a_pull_link_needs_a_number_and_defaults_an_absent_url_or_branch() -> None:
    """A workspace that never pushed has no link; one that pushed reports the number
    and empty text for a URL or branch it did not store."""
    from types import SimpleNamespace

    from ge_api.services.prompt_workspaces import _pull_link

    assert _pull_link(None) is None
    assert _pull_link(SimpleNamespace(pr_number=None)) is None
    link = _pull_link(SimpleNamespace(pr_number=7, pr_url=None, pr_branch=None))
    assert (link.number, link.url, link.branch) == (7, "", "")


async def test_the_stored_blob_id_is_gits_hash_of_the_streamed_bytes(
    monkeypatch,
) -> None:
    """The id a pull request writes is the blob sha of the stored bytes, hashed as
    they stream rather than from their length alone."""
    import hashlib

    from ge_api.services import prompt_workspaces

    async def stored_chunks(storage, digest: str, size: int):
        """The stored object in two chunks."""
        yield b"hel"
        yield b"lo"

    monkeypatch.setattr(prompt_workspaces, "stored_chunks", stored_chunks)
    assert await prompt_workspaces._stored_blob_id(object(), "sha256:x", 5) == (
        hashlib.sha1(b"blob 5\0hello").hexdigest()
    )


def test_a_prompt_file_must_fit_the_draft_cap_exactly() -> None:
    """A file of exactly the cap is saved and one byte more is refused before any
    storage or draft write."""
    from ge_api.services.prompt_discovery import WorkspaceInvalid
    from ge_api.services.prompt_workspaces import MAX_FILE_BYTES, _check_file_size

    _check_file_size(b"a" * MAX_FILE_BYTES)
    with pytest.raises(WorkspaceInvalid, match=f"at most {MAX_FILE_BYTES} bytes"):
        _check_file_size(b"a" * (MAX_FILE_BYTES + 1))


async def test_a_saved_view_returns_the_callers_ticks_as_saved(monkeypatch) -> None:
    """A view save reads the benchmark, locks the caller's own row and returns the
    ticks as saved, so a client can reopen them."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.dialects import postgresql

    from ge_api.prompt_workspace_schemas import PromptViewWrite
    from ge_api.services import prompt_workspaces

    async def nothing(*_args, **_kwargs):
        """Reading the benchmark is exercised by its own tests."""

    locked: list[tuple[str, object]] = []

    async def lock(_session, principal, benchmark):
        """Record whose view the save locks."""
        locked.append((principal.user_id, benchmark))

    monkeypatch.setattr(prompt_workspaces, "load_base", nothing)
    monkeypatch.setattr(prompt_workspaces, "lock_view", lock)
    session = AsyncMock()
    chosen = uuid4()
    benchmark_id = uuid4()
    view = PromptViewWrite(open_paths=["a.md"], selected_task_ids=[chosen])

    saved = await prompt_workspaces.save_view(
        session, SimpleNamespace(user_id="u"), benchmark_id, view
    )

    assert locked == [("u", benchmark_id)]

    assert (saved.open_paths, saved.selected_task_ids, saved.saved) == (
        ["a.md"],
        [chosen],
        True,
    )
    written = (
        session.execute.await_args.args[0].compile(dialect=postgresql.dialect()).params
    )
    assert (written["user_id"], written["benchmark_id"]) == ("u", benchmark_id)
    assert written["open_paths"] == ["a.md"]
    assert written["selected_task_ids"] == [chosen]


def test_a_replacement_of_absent_text_leaves_the_instruction_alone() -> None:
    """A replacement whose old text the instruction does not hold changes nothing
    and says why, rather than silently writing the same file."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import ReplaceInstructions
    from ge_api.services.prompt_workspaces import _edited_text

    edit = ReplaceInstructions(
        op="replace", task_ids=[uuid4()], old="absent", new="present"
    )
    assert _edited_text(edit, "Review the diff.\n") == (
        "Review the diff.\n",
        "the text to replace is not in this instruction",
    )


def test_a_replacement_replaces_every_occurrence() -> None:
    """A held passage is replaced where it appears, so a bulk edit lands everywhere
    the instruction states it."""
    from uuid import uuid4

    from ge_api.prompt_workspace_schemas import ReplaceInstructions
    from ge_api.services.prompt_workspaces import _edited_text

    edit = ReplaceInstructions(
        op="replace", task_ids=[uuid4()], old="diff", new="patch"
    )
    assert _edited_text(edit, "Review the diff, then the diff again.\n") == (
        "Review the patch, then the patch again.\n",
        "",
    )
