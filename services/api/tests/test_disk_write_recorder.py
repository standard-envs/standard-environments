"""The disk-write recorder counts the app's writes, not an earlier test's cleanup."""

from __future__ import annotations

import gc

from harbor_dataset_test_support import valid_storage

from ge_api.testing import recorded_disk_writes


def test_a_collected_throwaway_store_is_not_an_app_write(tmp_path) -> None:
    """A store's `rmtree` finalizer waiting on garbage fires before recording starts."""
    gc.disable()
    try:
        storage = valid_storage()
        storage.cycle = storage  # type: ignore[attr-defined]
        del storage
        with recorded_disk_writes(tmp_path / "blobs") as writes:
            gc.collect()
    finally:
        gc.enable()

    assert writes == []
