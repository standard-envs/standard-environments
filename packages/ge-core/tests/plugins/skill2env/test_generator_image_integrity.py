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


def _snapshots_older_than_base(text):
    """Return the Debian snapshots in `text` taken before the base image was built."""
    built = re.search(
        r"^# was built (\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)Z", text, re.M
    )
    assert built, "generator.Dockerfile must record when its base image was built"
    stamp = "{}{}{}T{}{}{}Z".format(*built.groups())
    snapshots = re.findall(
        r"snapshot\.debian\.org/archive/[a-z-]+/(\d{8}T\d{6}Z)", text
    )
    assert snapshots, "generator.Dockerfile must pin a Debian snapshot"
    return [s for s in snapshots if s < stamp]


def test_debian_snapshot_is_not_older_than_the_base_image():
    """A snapshot older than the base cannot install over its packages, so apt fails."""
    text = (Path(generator.__file__).parent / "generator.Dockerfile").read_text()
    assert _snapshots_older_than_base(text) == []


def test_a_same_day_snapshot_taken_before_the_build_is_older():
    """A 00:00 snapshot predates a base built later the same day."""
    text = (
        "# was built 2026-10-21T11:34:33Z; the Debian snapshot must not be older.\n"
        "        -e 's|http://deb.debian.org/debian|"
        "http://snapshot.debian.org/archive/debian/20261021T000000Z|g' \\\n"
    )
    assert _snapshots_older_than_base(text) == ["20261021T000000Z"]


def test_the_recorded_build_time_names_the_base_digest():
    """The build-time note names the FROM digest, so a digest bump must restate it."""
    text = (Path(generator.__file__).parent / "generator.Dockerfile").read_text()
    base = re.search(r"^FROM node:\S+@(sha256:[a-f0-9]{64})$", text, re.M)
    note = re.search(
        r"^# The base image (sha256:[a-f0-9]{64})\n# was built ", text, re.M
    )
    assert base and note and note.group(1) == base.group(1)
