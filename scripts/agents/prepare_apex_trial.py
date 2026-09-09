"""Prepare a fresh local APEX prose trial using the sampled Archipelago contract.
An explicit local-verifier build bakes the patched tests; nothing is published.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import tomlkit
from dirhash import dirhash
from harbor.models.task.task import Task

from ge_core.harbor.custom_agents import custom_agent_binding

ROOT = Path(__file__).resolve().parents[2]
PATCHES = ROOT / "docs/spike/benchmark-native-free-20260908"
MCP_CONFIG = Path(__file__).with_name("recipes") / "apex-mcp.json"


def prepare(
    source: Path,
    output: Path,
    source_checksum: str,
    native_image: str,
    grader_image: str,
    build_local_verifier: bool = False,
) -> dict:
    source, output = source.resolve(), output.absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("output already exists; use a fresh directory")
    if output.resolve().is_relative_to(source):
        raise ValueError("output must be outside the source task")
    for value in (native_image, grader_image):
        if not re.fullmatch(
            r"(?:[a-zA-Z0-9][a-zA-Z0-9./:_-]*@)?sha256:[0-9a-f]{64}", value
        ):
            raise ValueError(
                "images must be digest-pinned references or local sha256 IDs"
            )
    if grader_image.startswith("sha256:") and not build_local_verifier:
        raise ValueError(
            "local grader IDs require --build-local-verifier; Compose BuildKit "
            "cannot use a bare image ID in FROM"
        )
    if any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError("source task must not contain symlinks")
    if dirhash(source, "sha256") != source_checksum:
        raise ValueError("source checksum mismatch")
    document = tomlkit.loads((source / "task.toml").read_text())
    environment = document.get("environment", {})
    verifier = document.get("verifier", {})
    expected_servers = [
        {"name": name, "transport": "stdio", **server}
        for name, server in json.loads(MCP_CONFIG.read_text())["mcpServers"].items()
    ]
    if (
        document.get("metadata", {}).get("expected_output") != "message_in_console"
        or environment.get("mcp_servers") != expected_servers
        or environment.get("healthcheck", {}).get("command")
        not in ("/usr/local/bin/apex-stage", "/usr/local/bin/ge-apex-bridge-start")
        or not environment.get("docker_image")
        or verifier.get("environment_mode") != "separate"
        or "docker_image" in verifier.get("environment", {})
        or document.get("artifacts") != ["/tmp/apex_final.tar.gz"]
        or not any(
            hook.get("service") == "main"
            and hook.get("command") == "/usr/local/bin/apex-collect"
            for hook in verifier.get("collect", [])
        )
        or any(
            (source / "environment" / name).exists()
            for name in ("Dockerfile", "docker-compose.yaml", "docker-compose.yml")
        )
    ):
        raise ValueError(
            "source does not match the sampled APEX prose environment contract"
        )
    dockerfile = (source / "tests/Dockerfile").read_text()
    if len(re.findall(r"^FROM .+$", dockerfile, flags=re.MULTILINE)) != 1:
        raise ValueError("expected one verifier base image")
    Task(source)
    with tempfile.TemporaryDirectory(
        prefix=".ge-apex-prepare-", dir=output.parent
    ) as temporary:
        bundle = Path(temporary) / "bundle"
        task = bundle / "task"
        shutil.copytree(source, task)
        if dirhash(task, "sha256") != source_checksum:
            raise ValueError("source changed while copying")
        patch_hashes = {}
        for name in ("required-prose-answer.patch", "console-answer-contract.patch"):
            patch = PATCHES / name
            subprocess.run(
                [
                    "patch",
                    "--batch",
                    "--forward",
                    "--fuzz=0",
                    "--no-backup-if-mismatch",
                    "-p1",
                    "-i",
                    str(patch),
                ],
                cwd=task,
                check=True,
                capture_output=True,
            )
            patch_hashes[name] = hashlib.sha256(patch.read_bytes()).hexdigest()
        environment["docker_image"] = native_image
        environment["healthcheck"]["command"] = "/usr/local/bin/ge-apex-bridge-start"
        (task / "tests/Dockerfile").write_text(
            re.sub(
                r"^FROM .+$",
                f"FROM {grader_image}",
                dockerfile,
                flags=re.MULTILINE,
            )
        )
        verifier_image = None
        if build_local_verifier:
            image_file = bundle / "verifier-image-id"
            subprocess.run(
                [
                    "docker",
                    "build",
                    "--quiet",
                    "--memory",
                    "4g",
                    "--cpu-quota",
                    "200000",
                    "--iidfile",
                    str(image_file),
                    str(task / "tests"),
                ],
                env={**os.environ, "DOCKER_BUILDKIT": "0"},
                check=True,
                capture_output=True,
                timeout=600,
            )
            verifier_image = image_file.read_text().strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", verifier_image):
                raise ValueError("local verifier build returned an invalid image ID")
            verifier["environment"]["docker_image"] = verifier_image
            image_file.unlink()
        (task / "task.toml").write_text(tomlkit.dumps(document))
        Task(task)
        binding = custom_agent_binding("archipelago-loop-truncated-tools")
        if binding is None:
            raise ValueError("Archipelago binding is missing from this GE installation")
        agent = {
            "import_path": binding.import_path,
            "kwargs": {
                "mcp_gateway_url": "http://127.0.0.1:8010/mcp",
                "final_answer_path": "/app/answer.md",
                "tool_call_recovery": True,
                "timeout_sec": 900,
                "agent_config_values": {"max_steps": 45, "llm_response_timeout": 90},
                "orchestrator_extra_args": {"max_tokens": 16384},
            },
        }
        agent_json = json.dumps(agent, indent=2) + "\n"
        receipt = {
            "schema_version": 1,
            "profile": "apex-accounting-console-archipelago-v2",
            "upstream_revision": binding.upstream_revision,
            "source_checksum": source_checksum,
            "prepared_checksum": dirhash(task, "sha256"),
            "native_image": native_image,
            "grader_base_image": grader_image,
            "prebuilt_verifier_image": verifier_image,
            "patches": patch_hashes,
            "agent_config_sha256": hashlib.sha256(agent_json.encode()).hexdigest(),
            "admission_promoted": False,
        }
        (bundle / "agent.json").write_text(agent_json)
        (bundle / "preparation.json").write_text(json.dumps(receipt, indent=2) + "\n")
        # Claim the destination exclusively; never replace even an empty directory.
        output.mkdir()
        for path in bundle.iterdir():
            path.rename(output / path.name)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-checksum", required=True)
    parser.add_argument("--native-image", required=True)
    parser.add_argument("--grader-image", required=True)
    parser.add_argument("--build-local-verifier", action="store_true")
    args = parser.parse_args()
    try:
        receipt = prepare(**vars(args))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Preparation failed: {error}\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
