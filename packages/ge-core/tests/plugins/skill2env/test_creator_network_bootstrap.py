"""Standalone network startup on hosts without a staged egress helper."""

import json
import subprocess

import pytest

from ge_core.gcp_batch.egress import (
    VM_PLATFORM,
    sidecar_context_path,
    sidecar_local_name,
)
from ge_core.plugins.skill2env._upstream import generator


@pytest.mark.parametrize("cached", [False, True])
def test_creator_stages_missing_trusted_sidecar_once(tmp_path, monkeypatch, cached):
    """Build the trusted helper before cold allocation and reuse it when warm."""
    commands = []
    ready = cached

    def command(args, **kwargs):
        """Model an empty daemon cache and the actual network lifecycle responses."""
        nonlocal ready
        commands.append(args)
        value = ""
        if args[1:3] == ["image", "inspect"]:
            if not ready:
                return subprocess.CompletedProcess(args, 1, "", "No such image")
            value = "sha256:" + "a" * 64
        elif args[1] == "build":
            ready = True
        elif args[1] == "inspect":
            owner = args[-1]
            value = json.dumps(
                {owner.rsplit("-", 1)[0] + "-network": {"IPAddress": "172.18.0.3"}}
            )
        return subprocess.CompletedProcess(args, 0, value, "")

    monkeypatch.setattr(generator, "_host_command", command)
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    runner = generator.ContainerizedCodexRunner(auth_json=auth, image="immutable")
    try:
        flags = runner._creator_network_args()
        assert runner._creator_network_args() == flags
        assert "container:" in flags[flags.index("--network") + 1]
        builds = [args for args in commands if args[1] == "build"]
        assert len(builds) == (0 if cached else 1)
        if not cached:
            context = sidecar_context_path()
            assert builds[0] == [
                "docker",
                "build",
                "--platform",
                VM_PLATFORM,
                "--tag",
                sidecar_local_name(),
                "--file",
                str(context / "Dockerfile"),
                str(context),
            ]
            allocation = next(
                i
                for i, args in enumerate(commands)
                if args[1:3] == ["network", "create"]
            )
            assert commands.index(builds[0]) < allocation
    finally:
        runner.close()


def test_failed_sidecar_bootstrap_allocates_no_network(tmp_path, monkeypatch):
    """A trusted-helper build failure is explicit and leaves no policy namespace."""
    commands = []

    def command(args, **kwargs):
        """Refuse a missing helper and its attempted build."""
        commands.append(args)
        return subprocess.CompletedProcess(args, 1, "", "build unavailable")

    monkeypatch.setattr(generator, "_host_command", command)
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    runner = generator.ContainerizedCodexRunner(auth_json=auth, image="immutable")
    try:
        with pytest.raises(
            generator.GeneratorError, match="build unavailable"
        ) as error:
            runner._creator_network_args()
        assert error.value.code == "creator_network_image_build_failed"
        assert any(args[1] == "build" for args in commands)
        assert not any(args[1:3] == ["network", "create"] for args in commands)
        assert runner._creator_network is None
        assert runner._shared_codex_home is None
    finally:
        runner.close()
