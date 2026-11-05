"""Bulk instruction preflight authorizes first and verifies bounded working sets."""

import json
from collections import Counter
from time import perf_counter
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _linked
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_imports_api import task_folder
from test_repo_sources_api import OWNER, STRANGER

from ge_api.db.tables import CustomBenchmarkTask, Task, TaskDraft
from ge_api.services import prompt_task_listing
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.task_tree import TaskTreeNotFound, read_visible_task_manifests
from ge_api.testing import as_user, drain_score_queue
from ge_core.bundle import bundle_entries
from ge_core.layer_manifest import digest_bytes
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.secret_scan import MAX_TASK_TOML_BYTES


async def members(session, benchmark):
    """Read exact imported member identities without invoking prompt discovery."""
    return list(
        await session.scalars(
            sa.select(Task)
            .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
            .where(CustomBenchmarkTask.benchmark_id == UUID(benchmark))
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )


async def no_match(client, benchmark, tasks):
    """Exercise the real bulk endpoint without creating unrelated draft work."""
    return await client.post(
        f"/custom-benchmarks/{benchmark}/prompts/instructions",
        headers=as_user(OWNER),
        json={
            "op": "replace",
            "task_ids": [str(task.task_id) for task in tasks],
            "old": "A missing exact sentence for preflight measurement.",
            "new": "Replacement.",
        },
    )


async def test_bulk_preflight_shares_config_bytes_and_root_decisions(
    client, session, engine, users, repo, tmp_path, bundle_storage, monkeypatch
):
    """Each batch verifies a shared 256 KiB config while repeated results stay equal."""
    for index in range(14):
        repo.folders[f"evals/tasks/version{index:02d}"] = task_folder(
            tmp_path / f"version{index:02d}",
            f"version{index:02d}",
            gate=None,
        )
    config = next(iter(repo.folders.values())).joinpath("task.toml").read_bytes()
    config += b"\n#" + b"x" * (MAX_TASK_TOML_BYTES - len(config) - 3) + b"\n"
    assert len(config) == MAX_TASK_TOML_BYTES
    for index, folder in enumerate(repo.folders.values()):
        (folder / "task.toml").write_bytes(config)
        with (folder / "instruction.md").open("a") as instruction:
            instruction.write(f"\nVersion-specific instruction {index}.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    tasks = await members(session, benchmark)
    assert len(tasks) == 16
    # The next request first rebuilds the boards the link marked; count only the route.
    await drain_score_queue(session)
    config_digest = digest_bytes(config)
    original, declared, edit_one = (
        bundle_storage.get_prefix,
        prompt_task_listing._declared_paths,
        workspace._edit_one,
    )
    reads, parses, samples, responses = [], [], [], []
    preflight, queries, started = False, 0, 0.0

    async def read(key, cap):
        """Measure actual preflight transfers through the local CAS reader."""
        raw = await original(key, cap)
        if preflight:
            reads.append((key, len(raw)))
        return raw

    def parse(*args):
        """Count authoritative Harbor declaration parsing without replacing it."""
        if preflight:
            parses.append(1)
        return declared(*args)

    def query(connection, cursor, statement, parameters, context, many):
        """Count direct task authorization queries before the first edit starts."""
        nonlocal queries
        compiled = context.compiled.statement if context.compiled else None
        if (
            preflight
            and isinstance(compiled, sa.sql.Select)
            and any(
                getattr(table, "name", None) == "tasks"
                for table in compiled.get_final_froms()
            )
        ):
            queries += 1

    async def edit(*args, **kwargs):
        """Freeze preflight measurements while retaining the real no-match edit."""
        nonlocal preflight
        if preflight:
            samples.append(
                {
                    "preflight_seconds": perf_counter() - started,
                    "config_reads": Counter(key for key, _ in reads)[config_digest],
                    "config_bytes": sum(
                        size for key, size in reads if key == config_digest
                    ),
                    "parse_calls": len(parses),
                    "authorization_queries": queries,
                }
            )
            preflight = False
        return await edit_one(*args, **kwargs)

    monkeypatch.setattr(bundle_storage, "get_prefix", read)
    monkeypatch.setattr(prompt_task_listing, "_declared_paths", parse)
    monkeypatch.setattr(workspace, "_edit_one", edit)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", query)
    try:
        for _ in range(3):
            reads.clear()
            parses.clear()
            preflight, queries, started = True, 0, perf_counter()
            response = await no_match(client, benchmark, tasks)
            assert response.status_code == 200, response.text
            responses.append(response.json())
            samples[-1]["request_seconds"] = perf_counter() - started
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", query)
    print("BULK_PREFLIGHT_MEASUREMENTS " + json.dumps(samples), flush=True)
    assert responses[0] == responses[1] == responses[2]
    assert all(
        not item["edited"] and item["draft_id"] is None
        for item in responses[0]["items"]
    )
    assert all(sample["config_reads"] == 2 for sample in samples)
    assert all(sample["parse_calls"] == 2 for sample in samples)
    assert all(sample["authorization_queries"] == 1 for sample in samples)


@pytest.mark.parametrize("corrupt", [False, True])
async def test_bulk_preflight_verifies_all_configs_before_complete_no_match_results(
    client, session, users, repo, bundle_storage, monkeypatch, corrupt
):
    """Return every selected outcome, refusing corrupt config bytes before editing."""
    benchmark, _ = await _linked(client, repo, manifest=None)
    tasks = await members(session, benchmark)
    configs = {
        entry.digest
        for task in tasks
        for entry in await bundle_entries(bundle_storage, task.archive_digest)
        if entry.path == "task.toml"
    }
    original, edits, config_reads = bundle_storage.get_prefix, [], []
    edit_one = workspace._edit_one
    preflight = True

    async def read(key, cap):
        """Observe and optionally corrupt actual configuration bytes in preflight."""
        raw = await original(key, cap)
        if preflight and key in configs:
            config_reads.append(key)
            if corrupt:
                return raw + b" "
        return raw

    async def edit(*args, **kwargs):
        """Record whether verified preflight allowed the real edit."""
        nonlocal preflight
        preflight = False
        edits.append(args[-1])
        return await edit_one(*args, **kwargs)

    monkeypatch.setattr(bundle_storage, "get_prefix", read)
    monkeypatch.setattr(workspace, "_edit_one", edit)
    response = await no_match(client, benchmark, tasks)
    assert config_reads
    if corrupt:
        assert response.status_code == 409, response.text
        assert "corrupt" in response.json()["detail"]
        assert set(response.json()) == {"detail"}
        assert edits == []
    else:
        assert response.status_code == 200, response.text
        assert len(edits) == len(tasks)
        items = response.json()["items"]
        assert [item["task_id"] for item in items] == [
            str(task.task_id) for task in tasks
        ]
        assert all(not item["edited"] and item["draft_id"] is None for item in items)
        assert set(config_reads) == configs
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0


async def test_bulk_preflight_authorizes_all_selected_tasks_before_storage(
    client, session, users, repo, bundle_storage, monkeypatch
):
    """A hidden later member cannot cause earlier members' CAS objects to be read."""
    benchmark, _ = await _linked(client, repo, manifest=None)
    tasks = await members(session, benchmark)
    tasks[-1].contributor_id = STRANGER
    tasks[-1].visibility = TaskVisibility.PRIVATE
    await session.commit()
    original, reads = bundle_storage.get_prefix, []

    async def read(key, cap):
        """Record any object request made before complete task authorization."""
        reads.append(key)
        return await original(key, cap)

    monkeypatch.setattr(bundle_storage, "get_prefix", read)
    response = await no_match(client, benchmark, tasks)
    assert response.status_code == 404, response.text
    assert reads == []
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0


async def test_manifest_batch_authorization_accepts_full_bulk_id_count(
    client, session, users, repo, bundle_storage, monkeypatch
):
    """A full-size lookup refuses unknown IDs before storage or bind overflow."""
    benchmark, _ = await _linked(client, repo, manifest=None)
    tasks = await members(session, benchmark)
    task_ids = [tasks[0].task_id, *[uuid4() for _ in range(99999)]]
    reads = []
    original = bundle_storage.get_prefix

    async def read(key, cap):
        """Retain unexpected storage access during an incomplete authorization batch."""
        reads.append(key)
        return await original(key, cap)

    monkeypatch.setattr(bundle_storage, "get_prefix", read)
    with pytest.raises(TaskTreeNotFound):
        await read_visible_task_manifests(
            session,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            task_ids,
        )
    assert reads == []


async def test_bulk_root_cache_preserves_harbor_tree_variants(bundle_storage):
    """Missing roots, directories, modes and default configs keep Harbor's decisions."""
    from ge_api.services.task_tree import ManifestReadBudget
    from ge_core.layer_manifest import LayerEntry

    instruction = await bundle_storage.put_bytes(b"Original root instruction.\n")
    other = await bundle_storage.put_bytes(b"Different version of the root.\n")
    empty = await bundle_storage.put_bytes(b"")
    steps = await bundle_storage.put_bytes(b'[[steps]]\nname = "review"\n')
    regular = LayerEntry(
        "instruction.md", instruction.digest, instruction.size_bytes, mode=0o644
    )
    config = LayerEntry("task.toml", empty.digest, empty.size_bytes, mode=0o644)
    cases = [
        ((config, regular), True),
        (
            (
                config,
                LayerEntry(
                    "instruction.md", other.digest, other.size_bytes, mode=0o644
                ),
            ),
            True,
        ),
        ((config,), False),
        ((config, LayerEntry("instruction.md", directory=True)), False),
        (
            (
                config,
                LayerEntry(
                    "instruction.md",
                    instruction.digest,
                    instruction.size_bytes,
                    mode=0o755,
                ),
            ),
            True,
        ),
        ((regular,), True),
        ((), False),
        ((LayerEntry("instruction.md", directory=True),), False),
        ((LayerEntry("task.toml", directory=True), regular), True),
        (
            (
                LayerEntry("task.toml", steps.digest, steps.size_bytes, mode=0o644),
                regular,
                LayerEntry("steps", directory=True),
                LayerEntry("steps/review", directory=True),
                LayerEntry(
                    "steps/review/instruction.md",
                    other.digest,
                    other.size_bytes,
                    mode=0o644,
                ),
            ),
            False,
        ),
    ]
    task_ids = [uuid4() for _ in cases]
    manifests = {
        task_id: entries for task_id, (entries, _) in zip(task_ids, cases, strict=True)
    }
    roots = await workspace._declared_bulk_roots(
        bundle_storage, manifests, ManifestReadBudget()
    )
    assert [roots[task_id] for task_id in task_ids] == [
        expected for _, expected in cases
    ]
    assert [
        "instruction.md" in await workspace.instruction_paths(bundle_storage, entries)
        for entries, _ in cases
    ] == [expected for _, expected in cases]


async def test_bulk_root_cache_revalidates_changed_config_entry_size(bundle_storage):
    """A shared digest with incompatible entry metadata cannot borrow a cached allow."""
    from dataclasses import replace

    from ge_api.services.task_tree import ManifestReadBudget, TaskTreeUnavailable
    from ge_core.layer_manifest import LayerEntry

    config = await bundle_storage.put_bytes(b"# no declared steps\n")
    instruction = await bundle_storage.put_bytes(b"Root.\n")
    entry = LayerEntry("task.toml", config.digest, config.size_bytes, mode=0o644)
    root = LayerEntry(
        "instruction.md", instruction.digest, instruction.size_bytes, mode=0o644
    )
    manifests = {
        uuid4(): (entry, root),
        uuid4(): (replace(entry, size=entry.size + 1), root),
    }
    with pytest.raises(TaskTreeUnavailable, match="recorded size"):
        await workspace._declared_bulk_roots(
            bundle_storage, manifests, ManifestReadBudget()
        )


async def test_bulk_root_cache_cannot_receive_a_verified_symlink_manifest(
    bundle_storage,
):
    """The verified reader refuses links before declaration caching."""
    from ge_api.services.task_tree import ManifestReadBudget, TaskTreeUnavailable
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    blob = await bundle_storage.put_bytes(b"Root.\n")
    raw = json.loads(
        encode_layer_manifest(
            [LayerEntry("instruction.md", blob.digest, blob.size_bytes, mode=0o644)]
        )
    )
    raw["entries"][0]["mode"] = "120000"
    stored = await bundle_storage.put_bytes(
        json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
    )
    with pytest.raises(TaskTreeUnavailable, match="layer manifest"):
        await ManifestReadBudget().read(bundle_storage, [stored.digest])
