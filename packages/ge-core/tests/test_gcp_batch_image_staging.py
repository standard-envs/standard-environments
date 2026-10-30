"""Batch image staging and digest-receipt unit behavior."""

import json
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("tag", ["", ":0.2.0"])
@pytest.mark.parametrize("name", ["env", "org/image"])
def test_stage_images_does_not_tag_a_digest_alias(
    tmp_path: Path, tag: str, name: str
) -> None:
    """A frozen digest alias is consumed through its registry reference."""
    from ge_core.gcp_batch.runner import stage_images

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    digest = "sha256:" + "a" * 64
    remote = f"us-east1-docker.pkg.dev/p/ge/env@{digest}"
    stage_images({f"{name}{tag}@{digest}": remote}, docker=str(fake))
    assert log.read_text().splitlines() == [f"pull --quiet {remote}"]


@pytest.mark.parametrize("tag", ["", ":1"])
def test_stage_images_rejects_a_target_with_no_digest_before_any_pull(
    tmp_path: Path, tag: str
) -> None:
    """Batch checks the whole map before pulling any image."""
    from ge_core.gcp_batch.runner import stage_images
    from ge_core.harbor.local_image_staging import LocalImageUnavailable

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    alias = f"org/image{tag}@sha256:{'a' * 64}"
    remote = f"registry.example/image@sha256:{'b' * 64}"
    with pytest.raises(LocalImageUnavailable, match="digest"):
        stage_images(
            {"a:1": remote, alias: "registry.example/image:1"}, docker=str(fake)
        )
    assert not log.exists()


def test_stage_images_pulls_a_digest_alias_of_another_digest(tmp_path: Path) -> None:
    """freecad: the pinned index stages from the amd64 manifest its row names."""
    from ge_core.gcp_batch.runner import stage_images

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    remote = f"registry.example/image@sha256:{'b' * 64}"
    stage_images({f"org/image@sha256:{'a' * 64}": remote}, docker=str(fake))
    assert log.read_text().splitlines() == [f"pull --quiet {remote}"]


def test_image_digest_receipt_keeps_iterable_and_lock_references(tmp_path, monkeypatch):
    """Iterable staging and lock-discovered references retain their own keys."""
    from ge_core.gcp_batch.runner import image_digests

    (tmp_path / "lock.json").write_text(
        json.dumps({"environment": {"docker_image": "lock-image:1"}})
    )

    def docker_inspect(argv, **kwargs):
        """Return a distinct image ID for each inspected local reference."""
        return subprocess.CompletedProcess(argv, 0, f"id-{argv[-1]}\n", "")

    monkeypatch.setattr("ge_core.gcp_batch.runner.subprocess.run", docker_inspect)
    assert image_digests(tmp_path, iter(["local-image:1"])) == {
        "local-image:1": "id-local-image:1",
        "lock-image:1": "id-lock-image:1",
    }
    assert image_digests(
        tmp_path, {"local-image:1": "registry.example/image@sha256:1"}
    ) == {
        "local-image:1": "id-local-image:1",
        "lock-image:1": "id-lock-image:1",
    }


@pytest.mark.parametrize("lock_key", ["docker_image", "image", "prebuilt_image"])
@pytest.mark.parametrize("tag", ["", ":0.2.0"])
def test_image_digest_receipt_preserves_a_digest_alias_repeated_in_a_lock(
    tmp_path, monkeypatch, lock_key, tag
):
    """A lock repeating the task alias cannot replace its staged lookup target."""
    from ge_core.gcp_batch.runner import image_digests

    digest = "sha256:" + "a" * 64
    alias = f"env{tag}@{digest}"
    remote = f"registry.example/env@{digest}"
    image_id = "sha256:" + "b" * 64
    (tmp_path / "lock.json").write_text(json.dumps({"environment": {lock_key: alias}}))
    inspected = []

    def docker_inspect(argv, **kwargs):
        """Only the staged registry reference exists in the daemon."""
        inspected.append(argv[-1])
        if argv[-1] == remote:
            return subprocess.CompletedProcess(argv, 0, image_id + "\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "no such image")

    monkeypatch.setattr("ge_core.gcp_batch.runner.subprocess.run", docker_inspect)
    assert image_digests(tmp_path, {alias: remote}) == {alias: image_id}
    assert inspected == [remote]
