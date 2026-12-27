"""Batch image staging and digest-receipt unit behavior."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from ge_core.gcp_batch.runner import _DOCKER_INFO_FORMAT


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
    assert log.read_text().splitlines() == [
        f"info --format {_DOCKER_INFO_FORMAT}",
        f"pull {remote}",
    ]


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
    assert log.read_text().splitlines() == [
        f"info --format {_DOCKER_INFO_FORMAT}",
        f"pull {remote}",
    ]


def test_stage_images_logs_in_before_every_pull(tmp_path: Path) -> None:
    """A registry token lasts an hour, so no pull may reuse one from earlier."""
    from ge_core.gcp_batch.runner import stage_images

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    digest = "sha256:" + "a" * 64
    sidecar = f"us-east1-docker.pkg.dev/p/ge/harbor-egress-sidecar@{digest}"
    base = f"us-east1-docker.pkg.dev/p/ge-source-mirror/library/ubuntu@{digest}"

    def login() -> None:
        """Record the login between the pulls."""
        with log.open("a") as out:
            out.write("login\n")

    stage_images(
        {"harbor-prebuilt:sidecar": sidecar, "ubuntu:22.04": base},
        docker=str(fake),
        login=login,
    )

    assert log.read_text().splitlines() == [
        f"info --format {_DOCKER_INFO_FORMAT}",
        "login",
        f"pull {sidecar}",
        f"tag {sidecar} harbor-prebuilt:sidecar",
        "login",
        f"pull {base}",
        f"tag {base} ubuntu:22.04",
    ]


@pytest.mark.parametrize("broken", ["pull", "tag"])
def test_a_failed_pull_or_tag_stops_staging(tmp_path: Path, broken: str) -> None:
    """A base that Docker refuses must not leave a later image to be staged."""
    from ge_core.gcp_batch.runner import stage_images

    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" != {broken} ]\n')
    fake.chmod(0o755)
    remote = "registry.example/grader@sha256:" + "a" * 64
    with pytest.raises(subprocess.CalledProcessError):
        stage_images({"ge-verifier:1": remote, "other:1": remote}, docker=str(fake))
    expected = [f"info --format {_DOCKER_INFO_FORMAT}", f"pull {remote}"]
    if broken == "tag":
        expected.append(f"tag {remote} ge-verifier:1")
    assert log.read_text().splitlines() == expected


def test_staging_no_images_runs_nothing() -> None:
    """A verifier without a base image needs neither a login nor Docker."""
    from ge_core.gcp_batch.runner import stage_images

    def login() -> None:
        """Fail on a login that no pull needs."""
        pytest.fail("logged in without an image to pull")

    stage_images({}, docker="missing-docker", login=login)


def test_the_runner_logs_in_when_it_stages_not_when_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restoring a big tree can outlast a token taken at the runner's start."""
    from ge_core.gcp_batch import runner

    logins: list[str] = []
    staged: list[int] = []
    monkeypatch.setattr(runner, "_docker_login_artifact_registry", logins.append)
    monkeypatch.setattr(runner, "_load_secret_from_env", lambda _environ: None)
    monkeypatch.setattr(
        "ge_core.gcp_batch.objects.GcsNamedObjectStore", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(runner, "_docker_store_platform", lambda _docker: None)
    monkeypatch.setattr(runner, "_pull", lambda *_a: None)
    monkeypatch.setattr(runner.subprocess, "run", lambda *_a, **_k: None)

    async def fake_run_phase(*, stage, **_kwargs) -> SimpleNamespace:
        """Stage one image the way `run_phase` does, after its restores."""
        staged.append(len(logins))
        stage({"ubuntu:22.04": "registry.example/ubuntu@sha256:" + "a" * 64})
        return SimpleNamespace(phase="grader", status="succeeded", output_digest="")

    monkeypatch.setattr(runner, "run_phase", fake_run_phase)

    code = runner.main(
        [
            "--phase=grader",
            f"--job-id={UUID(int=1)}",
            "--bucket=batch",
            "--project=p",
            f"--work={tmp_path}",
            "--registry-host=registry.example",
        ]
    )

    assert code == 0
    assert staged == [0]
    assert logins == ["registry.example"]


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
