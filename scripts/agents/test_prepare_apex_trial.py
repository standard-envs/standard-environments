"""Preparation must preserve source evidence and fail before replacing anything."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import tomlkit
from dirhash import dirhash

SCRIPT = Path(__file__).with_name("prepare_apex_trial.py")
IMAGE = "sha256:" + "a" * 64
GRADER = "example.test/grader@sha256:" + "b" * 64


@pytest.fixture
def source(tmp_path):
    task = tmp_path / "source"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "environment/data.txt").write_text("original world")
    (task / "tests/rubric.toml").write_text('criteria = "unchanged"\n')
    (task / "tests/Dockerfile").write_text("FROM grader:old\nCOPY . /tests/\n")
    (task / "task.toml").write_text("""schema_version = "1.4"
artifacts = ["/tmp/apex_final.tar.gz"]
[task]
name = "apex-accounting/example"
version = "1.0.0"
[metadata]
expected_output = "message_in_console"
[environment]
docker_image = "original:tag"
[environment.healthcheck]
command = "/usr/local/bin/apex-stage"
[verifier]
environment_mode = "separate"
[verifier.environment]
memory_mb = 4096
[[verifier.collect]]
service = "main"
command = "/usr/local/bin/apex-collect"
""")
    with (task / "task.toml").open("a") as stream:
        for name in (
            "code_execution_server",
            "docs_server",
            "filesystem_server",
            "pdf_server",
            "sheets_server",
            "slides_server",
        ):
            stream.write(f'''\n[[environment.mcp_servers]]
name = "{name}"
transport = "stdio"
command = "/usr/local/bin/apex-mcp"
args = ["{name}"]
''')
    (task / "instruction.md").write_text(
        "Solve the task.\n\n"
        "Write your complete answer to `/app/answer.md`. This is the only place "
        "it will be read from, so put everything you want considered there — "
        "the full response, not a summary or a pointer to work elsewhere.\n"
    )
    (task / "tests/test.sh").write_bytes(
        (SCRIPT.parent / "fixtures/apex-prose-test.sh").read_bytes()
    )
    return task


def prepare(source, output, **overrides):
    options = {
        "source": str(source),
        "output": str(output),
        "source-checksum": dirhash(source, "sha256"),
        "native-image": IMAGE,
        "grader-image": GRADER,
    } | overrides
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            *[
                arg
                for key, value in options.items()
                for arg in ([f"--{key}"] if value is True else [f"--{key}", value])
            ],
        ],
        capture_output=True,
        text=True,
    )


def test_prepares_fresh_pinned_task_and_auditable_agent_config(source, tmp_path):
    before = dirhash(source, "sha256")
    output = tmp_path / "prepared"
    result = prepare(source, output)
    assert result.returncode == 0, result.stderr
    task = output / "task"
    config = tomlkit.loads((task / "task.toml").read_text())
    assert config["environment"]["docker_image"] == IMAGE
    assert (
        config["environment"]["healthcheck"]["command"]
        == "/usr/local/bin/ge-apex-bridge-start"
    )
    assert (task / "tests/Dockerfile").read_text().splitlines()[0] == f"FROM {GRADER}"
    assert (task / "tests/rubric.toml").read_bytes() == (
        source / "tests/rubric.toml"
    ).read_bytes()
    agent = json.loads((output / "agent.json").read_text())
    assert agent["kwargs"]["final_answer_path"] == "/app/answer.md"
    assert agent["kwargs"]["mcp_gateway_url"] == "http://127.0.0.1:8010/mcp"
    receipt = json.loads((output / "preparation.json").read_text())
    assert receipt["source_checksum"] == before
    assert receipt["prepared_checksum"] == dirhash(task, "sha256")
    assert (
        receipt["agent_config_sha256"]
        == hashlib.sha256((output / "agent.json").read_bytes()).hexdigest()
    )
    assert receipt["admission_promoted"] is False
    assert dirhash(source, "sha256") == before
    (task / "environment/data.txt").write_text("changed world")
    assert (source / "environment/data.txt").read_text() == "original world"


@pytest.mark.parametrize(
    "option,value",
    [
        ("source-checksum", "0" * 64),
        ("native-image", "mutable:latest"),
        ("grader-image", "mutable:latest"),
    ],
)
def test_rejects_unpinned_or_changed_inputs_without_output(
    source, tmp_path, option, value
):
    output = tmp_path / "prepared"
    result = prepare(source, output, **{option: value})
    assert result.returncode == 1
    assert (
        "source checksum mismatch"
        if option == "source-checksum"
        else "images must be digest-pinned"
    ) in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    "change", ["file_output", "unsupported_mcp", "symlink", "patch_drift"]
)
def test_rejects_unmatched_contract_without_output(source, tmp_path, change):
    if change == "file_output":
        path = source / "task.toml"
        path.write_text(
            path.read_text().replace("message_in_console", "make_new_sheet")
        )
    elif change == "unsupported_mcp":
        path = source / "task.toml"
        path.write_text(
            path.read_text().replace('args = ["docs_server"]', 'args = ["other"]')
        )
    elif change == "symlink":
        (source / "environment/link").symlink_to(source / "environment/data.txt")
    else:
        (source / "instruction.md").write_text("A different output contract.\n")
    output = tmp_path / "prepared"
    before = dirhash(source, "sha256")
    result = prepare(source, output)
    assert result.returncode == 1
    expected = {
        "file_output": "environment contract",
        "unsupported_mcp": "environment contract",
        "symlink": "must not contain symlinks",
        "patch_drift": "patch",
    }[change]
    assert expected in result.stderr
    assert not output.exists()
    assert dirhash(source, "sha256") == before


def test_refuses_overwrite_or_nested_output(source, tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "precious").write_text("keep")
    assert prepare(source, existing).returncode != 0
    assert (existing / "precious").read_text() == "keep"
    assert prepare(source, source / "nested").returncode != 0
    assert not (source / "nested").exists()


def test_repeated_preparation_is_content_deterministic(source, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    assert prepare(source, first).returncode == 0
    assert prepare(source, second).returncode == 0
    assert dirhash(first, "sha256") == dirhash(second, "sha256")


def test_local_grader_id_requires_explicit_prebuild(source, tmp_path):
    output = tmp_path / "prepared"
    result = prepare(source, output, **{"grader-image": "sha256:" + "b" * 64})
    assert result.returncode == 1
    assert "--build-local-verifier" in result.stderr
    assert not output.exists()


def test_failed_local_build_does_not_publish_partial_bundle(
    source, tmp_path, monkeypatch
):
    commands = tmp_path / "bin"
    commands.mkdir()
    docker = commands / "docker"
    docker.write_text("#!/bin/sh\nexit 29\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(commands) + os.pathsep + os.environ["PATH"])
    output = tmp_path / "prepared"
    before = dirhash(source, "sha256")
    result = prepare(
        source,
        output,
        **{
            "grader-image": "sha256:" + "b" * 64,
            "build-local-verifier": True,
        },
    )
    assert result.returncode == 1
    assert "29" in result.stderr
    assert not output.exists()
    assert dirhash(source, "sha256") == before
