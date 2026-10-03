"""SN-U9: rows name tasks by content; only an execution host turns that into a path."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.bundle import (
    bundle_path,
    resolve_task_path,
    resolve_task_references,
    task_reference,
    task_reference_digest,
    wrapper_reference,
)

DIGEST = "sha256:" + "b" * 64
JOB = "0b8c6a52-4d0e-4f0b-9a37-5d3f6a1e2c44"


def test_both_encodings_decode_to_the_same_digest() -> None:
    """New rows hold `cas:<digest>`; older rows hold the `bundle_path` directory."""
    assert task_reference(DIGEST) == "cas:" + DIGEST
    assert task_reference_digest(task_reference(DIGEST)) == DIGEST
    assert task_reference_digest(bundle_path(Path("/data/bundles"), DIGEST)) == DIGEST
    assert task_reference_digest(str(bundle_path(Path("/b"), DIGEST))) == DIGEST


@pytest.mark.parametrize(
    "value",
    [
        "/corpus/apex-agents/cw134",
        "/bundles/sha256-notahexdigest",
        f"cas:{DIGEST}:{JOB}",  # a job's output, not a task
        "cas:sha256:short",
        f"local:quality-{JOB}",
    ],
)
def test_anything_else_names_no_task_digest(value: str) -> None:
    """Anything else names no task digest."""
    assert task_reference_digest(value) is None


def test_a_reference_resolves_under_the_hosts_own_root(tmp_path: Path) -> None:
    """The same row resolves wherever the local lane keeps its bundles."""
    wrapper = f"quality-{JOB}"
    assert resolve_task_path(task_reference(DIGEST), tmp_path) == bundle_path(
        tmp_path, DIGEST
    )
    assert resolve_task_path(wrapper_reference(wrapper), tmp_path) == tmp_path / wrapper
    legacy = bundle_path(Path("/data/bundles"), DIGEST)
    assert resolve_task_path(str(legacy), tmp_path) == legacy


@pytest.mark.parametrize(
    "value", ["cas:sha256:short", "local:../escape", "local:quality-not-a-uuid"]
)
def test_a_malformed_reference_is_refused_not_resolved(
    value: str, tmp_path: Path
) -> None:
    """A malformed reference is refused not resolved."""
    with pytest.raises(ValueError):
        resolve_task_path(value, tmp_path)


def test_encoders_refuse_what_they_cannot_name() -> None:
    """Encoders refuse what they cannot name."""
    with pytest.raises(ValueError):
        task_reference("/data/bundles/" + DIGEST)
    with pytest.raises(ValueError):
        wrapper_reference("../../etc")


def test_resolving_a_config_rewrites_only_task_paths(tmp_path: Path) -> None:
    """Resolving a config rewrites only task paths."""
    config = {
        "n_attempts": 1,
        "agents": [{"name": "nop"}],
        "tasks": [{"path": task_reference(DIGEST)}, {"path": "/corpus/task"}],
    }

    resolved = resolve_task_references(config, tmp_path)

    assert resolved["tasks"] == [
        {"path": str(bundle_path(tmp_path, DIGEST))},
        {"path": "/corpus/task"},
    ]
    assert resolved["agents"] == config["agents"]
    assert config["tasks"][0] == {"path": task_reference(DIGEST)}
