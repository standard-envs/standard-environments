"""Executable instruction edits work with and without a task root instruction."""

import base64
import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _linked, _listing, _put, committed
from test_plugin_runs_api import ADMIN
from test_prompt_pull_requests_api import FakeWrites, _push
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import STRANGER
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables import PromptWorkspace, PromptWorkspaceDraft, Task, TaskDraft
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.authoring import write_draft_file
from ge_api.services.task_tree import ManifestReadBudget, TaskTreeUnavailable
from ge_api.testing import as_user
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal, Role

FOLDER = "evals/tasks/alpha"
STEPS = ("steps/review/instruction.md", "steps/report/instruction.md")


def _step_instructions(repo, with_root: bool) -> None:
    """Declare two executable steps before the production importer builds bundles."""
    for folder in repo.folders.values():
        if not with_root:
            (folder / "instruction.md").unlink()
        config = folder / "task.toml"
        config.write_text(
            config.read_text()
            + '\n[[steps]]\nname = "review"\n[[steps]]\nname = "report"\n'
        )
        for path in STEPS:
            instruction = folder / path
            instruction.parent.mkdir(parents=True)
            instruction.write_text(f"Original {path}.\n")
    repo.install()


async def _alpha(client, benchmark):
    """Read alpha's persisted workspace state through the production listing API."""
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    return next(task for task in listing.json()["tasks"] if task["folder"] == FOLDER)


@pytest.mark.parametrize("with_root", [False, True])
async def test_bulk_edits_reject_undeclared_roots_before_editing_any_task(
    client, session, users, repo, monkeypatch, with_root
) -> None:
    """A mixed batch cannot edit a root outside executable declarations."""
    folder = repo.folders[FOLDER]
    if not with_root:
        (folder / "instruction.md").unlink()
    config = folder / "task.toml"
    config.write_text(config.read_text() + '\n[[steps]]\nname = "review"\n')
    instruction = folder / STEPS[0]
    instruction.parent.mkdir(parents=True)
    instruction.write_text("Review this executable step.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    listing = (await _listing(client, benchmark)).json()
    alpha, beta = listing["tasks"]
    assert alpha["folder"] == FOLDER
    assert alpha["instruction_paths"] == [f"{FOLDER}/{STEPS[0]}"]
    assert beta["instruction_paths"] == [beta["path"]]
    selected = [beta["task_id"], alpha["task_id"]]
    edited = []
    edit_one = workspace._edit_one

    async def record_edit(*args, **kwargs):
        """Retain the real edit while recording whether batch preflight ran first."""
        edited.append(str(args[-1]))
        return await edit_one(*args, **kwargs)

    monkeypatch.setattr(workspace, "_edit_one", record_edit)
    response = await client.post(
        f"/custom-benchmarks/{benchmark}/prompts/instructions",
        headers=as_user(ADMIN),
        json={"op": "append", "task_ids": selected, "text": "Must not be applied."},
    )
    assert (response.status_code, edited) == (422, []), response.text
    assert f"{FOLDER}/instruction.md" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count(TaskDraft.draft_id)).where(
                TaskDraft.base_task_id.in_([UUID(task_id) for task_id in selected])
            )
        )
    ) == 0
    assert all(
        not task["edited"]
        for task in (await _listing(client, benchmark)).json()["tasks"]
    )


@pytest.mark.parametrize("with_root", [False, True])
@pytest.mark.parametrize("reset", ["discard", "save"])
async def test_instruction_saves_and_resets_preserve_other_step_edits(
    client, session, users, repo, with_root, reset
) -> None:
    """Saving and resetting real step-only or root-plus-step bundles preserves peers."""
    _step_instructions(repo, with_root)
    benchmark, _ = await _linked(client, repo, manifest=None)
    alpha = await _alpha(client, benchmark)
    assert alpha["instruction_paths"] == sorted(f"{FOLDER}/{path}" for path in STEPS)
    unchanged = await _put(
        client, benchmark, f"{FOLDER}/{STEPS[0]}", f"Original {STEPS[0]}.\n".encode()
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["edited"] is False
    assert unchanged.json()["draft_id"] is None
    for path in STEPS:
        saved = await _put(client, benchmark, f"{FOLDER}/{path}", b"Edited step.\n")
        assert saved.status_code == 200, saved.text
        assert saved.json()["edited"] is True
    draft_id = saved.json()["draft_id"]
    if with_root:
        root = f"{FOLDER}/instruction.md"
        rejected = await _put(client, benchmark, root, b"Edited root.\n")
        assert rejected.status_code == 422, rejected.text
        assert (
            await client.delete(_files(benchmark, root), headers=as_user(ADMIN))
        ).status_code == 422
    for index, path in enumerate(STEPS):
        if reset == "discard":
            reverted = await client.delete(
                _files(benchmark, f"{FOLDER}/{path}"), headers=as_user(ADMIN)
            )
            assert reverted.status_code == 204, reverted.text
        else:
            reverted = await _put(
                client, benchmark, f"{FOLDER}/{path}", f"Original {path}.\n".encode()
            )
            assert reverted.status_code == 200, reverted.text
            assert reverted.json()["edited"] is (index == 0)
        alpha = await _alpha(client, benchmark)
        assert alpha["edited"] is (index == 0)
        assert alpha["other_changes"] == list(STEPS[index + 1 :])
        for remaining in STEPS[index + 1 :]:
            opened = await client.get(
                _files(benchmark, f"{FOLDER}/{remaining}"), headers=as_user(ADMIN)
            )
            assert opened.status_code == 200, opened.text
            assert opened.text == "Edited step.\n"
        draft_file = await client.get(
            f"/drafts/{draft_id}/files/{path}", headers=as_user(ADMIN)
        )
        assert draft_file.status_code == 200, draft_file.text
        assert draft_file.json()["content"] == f"Original {path}.\n"


async def test_reset_step_prompt_preserves_noninstruction_draft_changes(
    client, session, users, repo
) -> None:
    """Resetting a rootless prompt never hides an independently edited grader."""
    _step_instructions(repo, with_root=False)
    benchmark, _ = await _linked(client, repo, manifest=None)
    path = f"{FOLDER}/{STEPS[0]}"
    saved = await _put(client, benchmark, path, b"Edited step.\n")
    assert saved.status_code == 200, saved.text
    draft_id = saved.json()["draft_id"]
    draft = await client.get(f"/drafts/{draft_id}", headers=as_user(ADMIN))
    assert draft.status_code == 200, draft.text
    grader = await client.put(
        f"/drafts/{draft_id}/files/tests/test.sh",
        headers=as_user(ADMIN),
        json={
            "content": "exit 1\n",
            "expected_revision_id": draft.json()["current"]["revision_id"],
        },
    )
    assert grader.status_code == 200, grader.text
    reset = await client.delete(_files(benchmark, path), headers=as_user(ADMIN))
    assert reset.status_code == 204, reset.text
    alpha = await _alpha(client, benchmark)
    assert alpha["edited"] is True
    assert alpha["draft_id"] == draft_id
    assert alpha["other_changes"] == ["tests/test.sh"]


@pytest.mark.parametrize("with_root", [False, True])
async def test_qa_approves_executable_step_instruction_without_requiring_root(
    client, session, qa, repo, with_root
) -> None:
    """The runtime prepares and approves a real step prompt into the executed draft."""
    _step_instructions(repo, with_root)
    benchmark, _ = await _linked(client, repo, manifest=None)
    path = f"{FOLDER}/{STEPS[0]}"
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={"benchmark_id": benchmark, "context": {"editable_paths": [path]}},
    )
    assert created.status_code == 201, created.text
    row = created.json()
    turn, route, headers, value = await read_selected(client, session, row, path)
    prepared = await client.post(
        route + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Clarify the executed review step",
                "changes": [
                    {
                        "path": path,
                        "base_digest": value["digest"],
                        "content": "Approved step instruction.\n",
                    }
                ],
            },
        },
    )
    assert prepared.status_code == 200, prepared.text
    approved = await client.post(
        f"/task-qa/sessions/{row['session_id']}/proposals/"
        f"{prepared.json()['proposal_id']}/approve",
        headers=as_user(ADMIN),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    alpha = await _alpha(client, benchmark)
    assert alpha["edited"] is True
    assert alpha["other_changes"] == [STEPS[0]]
    draft_file = await client.get(
        f"/drafts/{alpha['draft_id']}/files/{STEPS[0]}", headers=as_user(ADMIN)
    )
    assert draft_file.status_code == 200, draft_file.text
    assert draft_file.json()["content"] == "Approved step instruction.\n"
    reset = await client.delete(_files(benchmark, path), headers=as_user(ADMIN))
    assert reset.status_code == 204, reset.text
    assert (await _alpha(client, benchmark))["edited"] is False


@pytest.mark.parametrize("entry", ["listing", "file"])
async def test_step_only_instruction_edits_rebase_to_new_import(
    client, session, users, repo, entry
) -> None:
    """A new rootless task version receives its existing executable step edit."""
    _step_instructions(repo, with_root=False)
    benchmark, source = await _linked(client, repo, manifest=None)
    path = f"{FOLDER}/{STEPS[0]}"
    saved = await _put(client, benchmark, path, b"Keep this step edit.\n")
    assert saved.status_code == 200, saved.text
    (repo.folders[FOLDER] / STEPS[1]).write_text("New committed report step.\n")
    repo.install(committed(repo))
    imported = await _import(client, source)
    assert imported.status_code == 202, imported.text
    if entry == "file":
        first = await client.get(_files(benchmark, path), headers=as_user(ADMIN))
        assert first.status_code == 200 and first.text == "Keep this step edit.\n"
    alpha = await _alpha(client, benchmark)
    assert alpha["draft_id"] != saved.json()["draft_id"]
    opened = await client.get(_files(benchmark, path), headers=as_user(ADMIN))
    assert opened.status_code == 200, opened.text
    assert opened.text == "Keep this step edit.\n"
    reset = await client.delete(_files(benchmark, path), headers=as_user(ADMIN))
    assert reset.status_code == 204, reset.text
    assert (await _alpha(client, benchmark))["edited"] is False


async def _saved_legacy_instruction(client, session, storage, repo, relative):
    """Retain an old accepted instruction edit beside a current executable step."""
    _step_instructions(repo, with_root=True)
    legacy = repo.folders[FOLDER] / relative
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("Original legacy instruction.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    path = f"{FOLDER}/{relative}"
    fresh = await _put(client, benchmark, path, b"Must not create a legacy edit.\n")
    assert fresh.status_code == 422, fresh.text
    saved = await _put(
        client, benchmark, f"{FOLDER}/{STEPS[0]}", b"Saved active step.\n"
    )
    assert saved.status_code == 200, saved.text
    draft_id = UUID(saved.json()["draft_id"])
    draft = await session.get_one(TaskDraft, draft_id)
    await write_draft_file(
        session,
        storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        draft_id,
        relative,
        "Saved legacy instruction.\n",
        expected_revision=draft.current_revision_id,
    )
    await session.commit()
    return benchmark, path, draft_id


@pytest.mark.parametrize("relative", ["instruction.md", "steps/legacy/instruction.md"])
async def test_saved_legacy_instruction_can_be_inspected_saved_and_discarded(
    client, session, bundle_storage, users, repo, relative
) -> None:
    """Only an existing changed workspace instruction receives legacy access."""
    benchmark, path, _ = await _saved_legacy_instruction(
        client, session, bundle_storage, repo, relative
    )
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    alpha = next(task for task in listing.json()["tasks"] if task["folder"] == FOLDER)
    assert path not in alpha["instruction_paths"]
    assert relative in alpha["other_changes"]
    [legacy] = [file for file in listing.json()["unlisted"] if file["path"] == path]
    assert legacy["edited"] and legacy["digest"]
    assert legacy["size"] == len(b"Saved legacy instruction.\n")
    opened = await client.get(_files(benchmark, path), headers=as_user(ADMIN))
    assert opened.status_code == 200, opened.text
    assert opened.text == "Saved legacy instruction.\n"
    hidden = await client.get(_files(benchmark, path), headers=as_user(STRANGER))
    assert hidden.status_code == 404, hidden.text
    saved = await _put(client, benchmark, path, b"Reviewed legacy instruction.\n")
    assert saved.status_code == 200, saved.text
    opened = await client.get(_files(benchmark, path), headers=as_user(ADMIN))
    assert opened.text == "Reviewed legacy instruction.\n"
    discarded = await client.delete(_files(benchmark, path), headers=as_user(ADMIN))
    assert discarded.status_code == 204, discarded.text
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    assert not any(file["path"] == path for file in listing.json()["unlisted"])
    assert relative not in (await _alpha(client, benchmark))["other_changes"]
    assert (
        await _put(client, benchmark, path, b"Cannot recreate.\n")
    ).status_code == 422
    assert (
        await client.get(_files(benchmark, path), headers=as_user(ADMIN))
    ).status_code == 422
    active = await client.get(
        _files(benchmark, f"{FOLDER}/{STEPS[0]}"), headers=as_user(ADMIN)
    )
    assert active.text == "Saved active step.\n"


@pytest.mark.parametrize("relative", ["instruction.md", "steps/legacy/instruction.md"])
async def test_push_includes_retained_legacy_instruction_bytes(
    client, session, bundle_storage, users, api_app, repo, relative
) -> None:
    """A real workspace push sends every retained instruction edit to GitHub."""
    benchmark, path, _ = await _saved_legacy_instruction(
        client, session, bundle_storage, repo, relative
    )
    writes = FakeWrites()
    writes.install(api_app)
    response = await _push(client, benchmark)
    assert response.status_code == 200, response.text
    assert set(response.json()["files"]) == {path, f"{FOLDER}/{STEPS[0]}"}
    [tree] = writes.sent("POST", "/git/trees")
    assert {entry["path"] for entry in json.loads(tree.content)["tree"]} == {
        path,
        f"{FOLDER}/{STEPS[0]}",
    }
    blobs = {
        base64.b64decode(json.loads(request.content)["content"])
        for request in writes.sent("POST", "/git/blobs")
    }
    assert blobs == {b"Saved legacy instruction.\n", b"Saved active step.\n"}


async def test_rebase_reuses_loaded_base_during_draft_comparison(
    client, session, bundle_storage, users, repo, monkeypatch
) -> None:
    """A real import rebase compares drafts without reading its verified base twice."""
    _step_instructions(repo, with_root=False)
    benchmark, source = await _linked(client, repo, manifest=None)
    saved = await _put(client, benchmark, f"{FOLDER}/{STEPS[0]}", b"Keep this step.\n")
    assert saved.status_code == 200, saved.text
    draft = await session.get_one(TaskDraft, UUID(saved.json()["draft_id"]))
    task = await session.get_one(Task, draft.base_task_id)
    old_digest = task.archive_digest
    (repo.folders[FOLDER] / STEPS[1]).write_text("New committed step.\n")
    repo.install(committed(repo))
    assert (await _import(client, source)).status_code == 202
    original_read, original_compare = (
        bundle_storage.get_prefix,
        workspace.task_draft_changes,
    )
    reads, comparison_reads = [], []

    async def observe(key, limit):
        """Track only real CAS prefix requests made during the comparison phase."""
        reads.append(key)
        return await original_read(key, limit)

    async def compare(*args, **kwargs):
        """Isolate the draft comparison from the rebase's other text reads."""
        offset = len(reads)
        result = await original_compare(*args, **kwargs)
        if args[2] == task.task_id:
            comparison_reads.extend(reads[offset:])
        return result

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    monkeypatch.setattr(workspace, "task_draft_changes", compare)
    listing = await _listing(client, benchmark)
    assert listing.status_code == 200, listing.text
    assert comparison_reads and old_digest not in comparison_reads
    opened = await client.get(
        _files(benchmark, f"{FOLDER}/{STEPS[0]}"), headers=as_user(ADMIN)
    )
    assert opened.text == "Keep this step.\n"


@pytest.mark.parametrize("relative", ["instruction.md", "steps/legacy/instruction.md"])
async def test_rebase_preserves_saved_legacy_instruction_edits_before_refusing(
    client, session, bundle_storage, users, repo, relative
) -> None:
    """An undeclared saved instruction refuses rebase without losing its draft link."""
    _step_instructions(repo, with_root=True)
    legacy = repo.folders[FOLDER] / relative
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("Original legacy instruction.\n")
    repo.install()
    benchmark, source = await _linked(client, repo, manifest=None)
    saved = await _put(
        client, benchmark, f"{FOLDER}/{STEPS[0]}", b"Saved active step.\n"
    )
    assert saved.status_code == 200, saved.text
    draft_id = UUID(saved.json()["draft_id"])
    draft = await session.get_one(TaskDraft, draft_id)
    updated = await write_draft_file(
        session,
        bundle_storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        draft_id,
        relative,
        "Saved legacy instruction.\n",
        expected_revision=draft.current_revision_id,
    )
    row = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark)
        )
    )
    previous_import = row.import_id
    await session.commit()
    (repo.folders[FOLDER] / STEPS[1]).write_text("Updated committed report.\n")
    repo.install(committed(repo))
    imported = await _import(client, source)
    assert imported.status_code == 202, imported.text

    refused = await _listing(client, benchmark)
    assert refused.status_code == 200, refused.text
    assert relative in refused.json()["rebase_conflict"]["message"]
    assert str(draft_id) in refused.json()["rebase_conflict"]["message"]
    await session.refresh(row)
    assert row.import_id == previous_import
    retained = await session.get_one(PromptWorkspaceDraft, (row.workspace_id, FOLDER))
    assert retained.draft_id == draft_id
    await session.refresh(draft)
    assert draft.current_revision_id == updated.current_revision_id
    for path, content in [
        (relative, "Saved legacy instruction.\n"),
        (STEPS[0], "Saved active step.\n"),
    ]:
        opened = await client.get(
            f"/drafts/{draft_id}/files/{path}", headers=as_user(ADMIN)
        )
        assert opened.status_code == 200, opened.text
        assert opened.json()["content"] == content


@pytest.mark.parametrize("with_steps", [False, True])
@pytest.mark.parametrize("operation", ["listing", "read", "save", "discard"])
async def test_undeclared_step_instruction_is_excluded_and_refuses_mutation(
    client, session, users, repo, with_steps, operation
) -> None:
    """A stored step-shaped Markdown file grants no prompt editing permission."""
    if with_steps:
        _step_instructions(repo, with_root=True)
    stray = repo.folders[FOLDER] / "steps/old/instruction.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("Retired instructions.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    path = f"{FOLDER}/steps/old/instruction.md"
    if operation == "listing":
        assert path not in (await _alpha(client, benchmark))["instruction_paths"]
    else:
        if operation == "read":
            response = await client.get(_files(benchmark, path), headers=as_user(ADMIN))
        elif operation == "save":
            response = await _put(client, benchmark, path, b"Must remain unchanged.\n")
        else:
            response = await client.delete(
                _files(benchmark, path), headers=as_user(ADMIN)
            )
        assert response.status_code == 422, response.text
    assert (await _alpha(client, benchmark))["edited"] is False


async def test_rebase_drops_step_whose_declaration_was_removed(
    client, session, users, repo
) -> None:
    """Retaining a retired step file cannot carry its edit onto a new import."""
    _step_instructions(repo, with_root=False)
    benchmark, source = await _linked(client, repo, manifest=None)
    retired = f"{FOLDER}/{STEPS[0]}"
    kept = f"{FOLDER}/{STEPS[1]}"
    for path in (retired, kept):
        saved = await _put(client, benchmark, path, b"Keep only active edits.\n")
        assert saved.status_code == 200, saved.text
    config = repo.folders[FOLDER] / "task.toml"
    config.write_text(config.read_text().replace('[[steps]]\nname = "review"\n', ""))
    repo.install(committed(repo))
    imported = await _import(client, source)
    assert imported.status_code == 202, imported.text
    alpha = await _alpha(client, benchmark)
    assert alpha["instruction_paths"] == [kept]
    assert alpha["other_changes"] == [STEPS[1]]
    opened = await client.get(_files(benchmark, kept), headers=as_user(ADMIN))
    assert opened.status_code == 200, opened.text
    assert opened.text == "Keep only active edits.\n"
    draft = await client.get(
        f"/drafts/{alpha['draft_id']}/files/{STEPS[0]}", headers=as_user(ADMIN)
    )
    assert draft.status_code == 200, draft.text
    assert draft.json()["content"] == f"Original {STEPS[0]}.\n"


@pytest.mark.parametrize("repository", [False, True])
async def test_qa_listing_excludes_undeclared_step_files(
    client, session, qa, repo, repository
) -> None:
    """Repository and My Tasks pickers expose declared steps without retired files."""
    _step_instructions(repo, with_root=False)
    stray = repo.folders[FOLDER] / "steps/retired/instruction.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("Retired instruction.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    task = await _alpha(client, benchmark)
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark if repository else None,
            "context": {"task_ids": [task["task_id"]], "editable_paths": []},
        },
    )
    assert created.status_code == 201, created.text
    response = await client.get(
        f"/task-qa/sessions/{created.json()['session_id']}/prompts",
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    folder = FOLDER if repository else task["task_id"]
    paths = {item["path"] for item in response.json()}
    assert {f"{folder}/{path}" for path in STEPS}.issubset(paths)
    assert f"{folder}/steps/retired/instruction.md" not in paths


async def test_configuration_cache_remains_bounded_and_verifies_each_entry(
    bundle_storage, monkeypatch
) -> None:
    """Shared config bytes are read once; cached bytes still obey size and caps."""
    data = b'[[steps]]\nname = "review"\n'
    stored = await bundle_storage.put_bytes(data)
    entry = LayerEntry("task.toml", stored.digest, len(data), mode=0o644)
    budget = ManifestReadBudget(remaining=len(data) + 1)
    original = bundle_storage.get_prefix
    reads = []

    async def observe(key, max_bytes):
        """Retain actual configuration transfers through the bounded reader."""
        reads.append((key, max_bytes))
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    assert await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
    assert await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
    assert budget.remaining == 1
    assert reads == [(entry.digest, len(data) + 1)]
    with pytest.raises(TaskTreeUnavailable, match="size cap"):
        await budget.read_file(bundle_storage, entry, max_bytes=len(data) - 1)
    with pytest.raises(TaskTreeUnavailable, match="recorded size"):
        await budget.read_file(
            bundle_storage, replace(entry, size=len(data) - 1), max_bytes=len(data)
        )
    with pytest.raises(TaskTreeUnavailable, match="size cap"):
        await budget.read_file(bundle_storage, replace(entry, size=1), max_bytes=1)
    assert len(reads) == 1
    refused = ManifestReadBudget(remaining=len(data))
    with pytest.raises(TaskTreeUnavailable, match="capacity"):
        await refused.read_file(bundle_storage, entry, max_bytes=len(data))
    assert len(reads) == 1
