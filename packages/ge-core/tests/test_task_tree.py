"""`ManifestPath` answers the way `pathlib.Path` does over the same tree."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.layer_manifest import tree_entries
from ge_core.task_tree import ManifestPath, ManifestTree


def _both(tmp_path: Path) -> tuple[Path, ManifestPath]:
    """One small tree on disk and the same tree read from its manifest."""
    root = tmp_path / "tree"
    (root / "verifier").mkdir(parents=True)
    (root / "verifier" / "reward.json").write_text("{}")
    return root, ManifestTree(tuple(tree_entries(root)), {}).root


@pytest.mark.parametrize(
    ("relative", "error"),
    [("steps", FileNotFoundError), ("verifier/reward.json", NotADirectoryError)],
)
def test_iterdir_raises_what_pathlib_raises(
    tmp_path: Path, relative: str, error: type[OSError]
) -> None:
    """A reader that treats a missing directory as empty catches
    `FileNotFoundError`; any other error would read as malformed evidence."""
    disk, stored = _both(tmp_path)
    for root in (disk, stored):
        with pytest.raises(error):
            list((root / relative).iterdir())


class _CountingStorage:
    """A store that counts each object it opens, over a local one."""

    def __init__(self, inner) -> None:
        """Wrap *inner*, recording nothing yet."""
        self.inner = inner
        self.opened: list[str] = []

    def open_reader(self, digest: str, *, expected_size: int):
        """Record the open, then read through *inner*."""
        self.opened.append(digest)
        return self.inner.open_reader(digest, expected_size=expected_size)


async def _lazy(tmp_path: Path, *, max_read: int, budget: int):
    """A stored trial whose files are read lazily, and the store that counts it."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import decode_layer_manifest
    from ge_core.task_tree import LazyFiles

    root = tmp_path / "trial"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "trajectory.json").write_text('{"steps": []}' + " " * 4096)
    (root / "verifier").mkdir()
    (root / "verifier" / "test-stdout.txt").write_text("head\n" * 1000 + "the tail\n")
    store = LocalFileStorage(tmp_path / "bucket")
    stored = await store.put_dir_layered(root)
    entries = decode_layer_manifest(await store.get_bytes(stored.digest))
    counting = _CountingStorage(store)
    sources = {e.path: (counting, e) for e in entries if not e.directory}
    files = LazyFiles(sources, max_read=max_read, budget=budget)  # type: ignore[arg-type]
    return ManifestTree(tuple(entries), files).root, counting


async def test_an_over_cap_file_is_refused_before_any_transfer(tmp_path: Path) -> None:
    """A reader checks size from the manifest and a read past the cap fails
    as an unreadable file would, having opened nothing."""
    from ge_core.task_tree import FileTooLarge

    root, counting = await _lazy(tmp_path, max_read=1024, budget=1 << 20)
    trajectory = root / "agent" / "trajectory.json"

    assert trajectory.stat().st_size > 1024
    with pytest.raises(FileTooLarge):
        trajectory.read_bytes()
    assert counting.opened == []


async def test_a_streamed_over_cap_file_is_refused_before_any_transfer(
    tmp_path: Path,
) -> None:
    """Review (layer 5): `open("rb")` honours the per-file cap too, so a huge
    verifier stdout reads as unreadable instead of pulling the whole object."""
    from ge_core.harbor.attempt_outcome import collect_verifier_stdout
    from ge_core.task_tree import FileTooLarge

    root, counting = await _lazy(tmp_path, max_read=1024, budget=1 << 20)

    with pytest.raises(FileTooLarge):
        (root / "verifier" / "test-stdout.txt").open("rb")
    assert collect_verifier_stdout(root) is None
    assert counting.opened == []


async def test_a_file_is_transferred_once_while_it_fits_the_budget(
    tmp_path: Path,
) -> None:
    """Several readers of one small file cost one transfer."""
    root, counting = await _lazy(tmp_path, max_read=1 << 20, budget=1 << 20)
    trajectory = root / "agent" / "trajectory.json"

    assert trajectory.read_bytes() == trajectory.read_bytes()
    assert len(counting.opened) == 1


async def test_a_tail_read_seeks_to_the_end_then_back(tmp_path: Path) -> None:
    """`collect_verifier_stdout` seeks to the end for the size, then back to
    the tail; a forward-only stream must still answer it, keeping nothing."""
    from ge_core.harbor.attempt_outcome import collect_verifier_stdout

    root, _ = await _lazy(tmp_path, max_read=1 << 20, budget=0)

    assert collect_verifier_stdout(root).endswith("the tail\n")
