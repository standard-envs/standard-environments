"""Credential-bearing creator execution uses immutable image and package inputs."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from ge_core.plugins.skill2env._upstream import generator


def test_prepared_runner_uses_inspected_image_identity(tmp_path, monkeypatch):
    """Retagging an image after preparation cannot change credential execution."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    runner = generator.ContainerizedCodexRunner(auth_json=auth, image="operator-image")
    image_id = "sha256:" + "a" * 64
    calls = []

    def command(args, **kwargs):
        """Expose the immutable Docker image ID and a controlled CLI version."""
        calls.append(args)
        output = image_id if "--format" in args else "codex 0.146.0"
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(generator.shutil, "which", lambda name: "/mock/docker")
    monkeypatch.setattr(generator, "_host_command", command)
    monkeypatch.setattr(runner, "_check_command_sandbox", lambda: None)
    try:
        runner.prepare()
        assert runner.image == image_id
        version_calls = [args for args in calls if "--version" in args]
        assert version_calls and all(image_id in args for args in version_calls)
    finally:
        runner.close()


@pytest.mark.parametrize("image_id", ["operator-image", "", "sha256:bad"])
def test_image_identity_failure_precedes_private_home(tmp_path, monkeypatch, image_id):
    """An invalid image inspection cannot allocate credential-bearing CLI state."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    runner = generator.ContainerizedCodexRunner(auth_json=auth, image="operator-image")

    def command(args, **kwargs):
        """Return an invalid identity despite successful Docker process status."""
        return subprocess.CompletedProcess(args, 0, image_id, "")

    monkeypatch.setattr(generator.shutil, "which", lambda name: "/mock/docker")
    monkeypatch.setattr(generator, "_host_command", command)
    monkeypatch.setattr(runner, "_check_command_sandbox", lambda: None)
    try:
        with pytest.raises(generator.GeneratorError):
            runner.prepare()
        assert runner._shared_codex_home is None
    finally:
        runner.close()


def test_default_image_recipe_uses_locked_inputs():
    """The default builder cannot resolve mutable base or npm package contents."""
    root = Path(generator.__file__).parent
    text = (root / "generator.Dockerfile").read_text()
    assert re.search(r"^FROM node:[^\s]+@sha256:[a-f0-9]{64}$", text, re.MULTILINE)
    assert "snapshot.debian.org/archive/debian/" in text
    assert "npm ci" in text and "--ignore-scripts" in text
    lock = json.loads((root / "generator-package-lock.json").read_text())
    packages = {key: value for key, value in lock["packages"].items() if key}
    assert packages
    assert all(
        value.get("integrity", "").startswith("sha512-") for value in packages.values()
    )
    assert all(
        value["version"].startswith(generator.DEFAULT_CODEX_VERSION)
        for value in packages.values()
    )
    platforms = {key for key in packages if "linux" in key}
    assert any("linux-arm64" in key for key in platforms)
    assert any("linux-x64" in key for key in platforms)


def test_debian_snapshot_is_not_older_than_the_base_image():
    """An older snapshot cannot satisfy the base's own packages, so apt-get install fails."""
    text = (Path(generator.__file__).parent / "generator.Dockerfile").read_text()
    built = re.search(r"^# The base image was built (\d{4})-(\d\d)-(\d\d)T", text, re.M)
    assert built, "generator.Dockerfile must record when its base image was built"
    snapshots = re.findall(
        r"snapshot\.debian\.org/archive/[a-z-]+/(\d{8})T\d{6}Z", text
    )
    assert snapshots and all(s >= "".join(built.groups()) for s in snapshots), snapshots
