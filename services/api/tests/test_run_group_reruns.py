"""Run again: a finished run group's stored launch over its source's tasks now."""

from __future__ import annotations

from uuid import UUID


def test_a_run_again_key_is_stored_as_before_and_use_latest_apart() -> None:
    """Keys stored before Use latest version still replay, so Run again binds a key
    exactly as it did (pinned from origin/main); Use latest binds it elsewhere."""
    from ge_api.services.run_group_reruns import _rerun_key

    source = UUID(int=1)

    assert _rerun_key(source, "pinned-key") == (
        "rerun-9d89423bf92eecd080f2b5aa216aea36c8a6a8798946ae43be8c0662678c15b5"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions") != _rerun_key(
        source, "pinned-key"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions")
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions", UUID(int=3))
    )
