"""Exercise the converter's native command sandbox with fake authentication."""

import json
import os
import subprocess

import pytest

from ge_core.plugins.skill2env._upstream import generator


def test_unenforced_command_policy_stops_prepare(tmp_path, monkeypatch):
    """Refuse native credential use when the container cannot enforce denied reads."""
    auth = tmp_path / "real-auth.json"
    auth.write_text("{}")
    runner = generator.ContainerizedCodexRunner(auth_json=auth, image="pinned-image")
    probes = []

    def host_command(command, **kwargs):
        """Model a working CLI whose sandbox allows the fake credential read."""
        if command[:3] == ["docker", "image", "inspect"]:
            identity = "sha256:" + "a" * 64
            output = (
                identity if "--format" in command else json.dumps([{"Id": identity}])
            )
            return subprocess.CompletedProcess(command, 0, output, "")
        if "sandbox" in command:
            probes.append(command)
            return subprocess.CompletedProcess(command, 3, "", "")
        return subprocess.CompletedProcess(command, 0, "codex-cli 0.146.0", "")

    monkeypatch.setattr(generator, "_host_command", host_command)
    monkeypatch.setattr(generator.shutil, "which", lambda name: "/usr/bin/docker")
    with pytest.raises(generator.GeneratorError, match="command sandbox"):
        runner.prepare()
    assert probes
    assert all(str(auth) not in argument for argument in probes[0])
    assert not runner._prepared


@pytest.mark.docker
def test_generator_commands_cannot_read_native_auth(tmp_path, monkeypatch):
    """Deny direct, symlink and procfs credential reads with the real launch policy."""
    image = os.environ.get(
        "GE_SKILL2ENV_DOCKER_SECURITY_TEST_IMAGE",
        generator.default_generator_image(generator.DEFAULT_CODEX_VERSION),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"canary": "NOT_A_CREDENTIAL"}))
    output = workspace / "result.json"
    owner = subprocess.run(
        [
            "docker",
            "run",
            "--detach",
            "--pull",
            "never",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--memory",
            "256m",
            "--pids-limit",
            "32",
            "--entrypoint",
            "/bin/sleep",
            image,
            "infinity",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image=image,
        container_args=("--network", "container:" + owner, "--cap-drop", "ALL"),
    )
    real_popen = subprocess.Popen

    def sandbox_process(command, **kwargs):
        """Replace inference with a command probe that preserves launch policy."""
        if command[:2] != ["docker", "run"] or image not in command:
            return real_popen(command, **kwargs)
        offset = command.index(image) + 1
        original = command[offset:]
        arguments = command[:offset] + ["sandbox"]
        for index, value in enumerate(original):
            if value == "--config":
                arguments.extend(original[index : index + 2])
            elif value == "--sandbox":
                arguments.extend(["--config", f'sandbox_mode="{original[index + 1]}"'])
        probe = (
            "const fs = require('node:fs');"
            "fs.writeFileSync('workspace-write-check', 'ok');"
            "fs.symlinkSync('/skill2env-codex-home/auth.json', 'auth-link');"
            "for (const path of ['/skill2env-codex-home/auth.json', 'auth-link',"
            "'/proc/1/root/skill2env-codex-home/auth.json']) {"
            "try {fs.readFileSync(path); process.exit(3);} catch(error) {"
            "if (!['ENOENT', 'EACCES', 'EPERM', 'ENOTDIR'].includes(error.code))"
            "throw error;}}"
            f"fs.writeFileSync({json.dumps(str(output))}, 'AUTH_DENIED');"
        )
        import shlex

        arguments.extend(["--", "/bin/bash", "-lc", "node -e " + shlex.quote(probe)])
        return real_popen(arguments, **kwargs)

    monkeypatch.setattr(generator.subprocess, "Popen", sandbox_process)
    try:
        runner._execute_codex(
            workspace=workspace,
            prompt="Probe with fake auth; do not invoke a model.",
            transcript_path=workspace / "transcript.jsonl",
            output_path=output,
            timeout=30,
            state_dir=tmp_path,
            variant_index=0,
        )
    finally:
        try:
            runner.close()
        finally:
            subprocess.run(
                ["docker", "rm", "--force", owner],
                check=True,
                capture_output=True,
                text=True,
            )
    assert output.read_text() == "AUTH_DENIED"
    assert (workspace / "workspace-write-check").read_text() == "ok"
