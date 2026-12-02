"""Bulk instruction preflight authorizes first and verifies bounded working sets."""

import json
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import CustomBenchmarkTask, Task
from ge_api.services import prompt_workspaces as workspace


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
