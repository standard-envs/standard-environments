"""SN-U4: a new task's scaffold is stored from memory, identical to its written tree."""

from __future__ import annotations

import tempfile

import pytest

from ge_api.services.authoring import store_task_scaffold
from ge_api.services.bundles import harbor_content_digest
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.harbor.scaffold import build_task_scaffold, write_task_scaffold


@pytest.mark.parametrize("shared_verifier", [False, True])
async def test_a_scaffold_stored_from_memory_matches_its_written_tree(
    tmp_path, monkeypatch, shared_verifier
) -> None:
    """A scaffold stored from memory matches its written tree."""
    scaffold = build_task_scaffold(
        org="acme",
        name="fresh",
        description="A new task",
        shared_verifier=shared_verifier,
    )
    root = tmp_path / "written"
    write_task_scaffold(scaffold, root)
    expected = await LocalFileStorage(tmp_path / "expected").put_dir_layered(root)
    storage = LocalFileStorage(tmp_path / "cas")

    def refuse(*_a, **_k):
        """Fail the test on any filesystem write."""
        raise AssertionError("storing a scaffold must not create a directory")

    monkeypatch.setattr(tempfile, "mkdtemp", refuse)
    monkeypatch.setattr(tempfile, "TemporaryDirectory", refuse)
    stored, harbor_digest = await store_task_scaffold(storage, scaffold)

    assert stored.digest == expected.digest
    assert harbor_digest == harbor_content_digest(root)
