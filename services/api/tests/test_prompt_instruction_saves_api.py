"""Executable instruction edits work with and without a task root instruction."""

from dataclasses import replace

import pytest
from task_qa_api_support import qa as qa  # noqa: F401
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.services.task_tree import ManifestReadBudget, TaskTreeUnavailable
from ge_core.layer_manifest import LayerEntry

STEPS = ("steps/review/instruction.md", "steps/report/instruction.md")


async def test_configuration_cache_remains_bounded_and_verifies_each_entry(
    bundle_storage, monkeypatch
) -> None:
    """Shared config bytes are read once; cached bytes still obey size and caps."""
    data = b'[[steps]]\nname = "review"\n'
    stored = await bundle_storage.put_bytes(data)
    entry = LayerEntry("task.toml", stored.digest, len(data), mode=0o644)
    budget = ManifestReadBudget()
    original = bundle_storage.get_prefix
    reads = []

    async def observe(key, max_bytes):
        """Retain actual configuration transfers through the bounded reader."""
        reads.append((key, max_bytes))
        return await original(key, max_bytes)

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    assert await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
    assert await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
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
    with budget.working_set():
        assert not budget.manifests and not budget.files
        assert (
            await budget.read_file(bundle_storage, entry, max_bytes=len(data)) == data
        )
    assert not budget.files
    assert len(reads) == 2
