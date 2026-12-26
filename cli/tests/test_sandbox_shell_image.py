"""Contract tests for the owned Ubuntu 26.04 sandbox base image and workflow."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "sandbox_image" / "shell.Dockerfile"
WORKFLOW = ROOT / ".github" / "workflows" / "build-sandbox-shell.yml"
PROXY_ENV_KEEP = (
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
    "JAVA_TOOL_OPTIONS",
    "NODE_USE_ENV_PROXY",
)
BASE_PACKAGES = (
    "ca-certificates",
    "curl",
    "gnupg",
    "git",
    "jq",
    "make",
    "openssh-client",
    "procps",
    "psmisc",
    "ripgrep",
    "rsync",
    "socat",
    "sudo",
    "tini",
    "unzip",
    "build-essential",
    "python3",
    "python3-pip",
    "docker-ce-cli",
    "docker-buildx-plugin",
    "docker-compose-plugin",
)
DROPPED_PACKAGES = ("default-jdk-headless", "clipboard-bridge", "golang-go")
REGISTRY_IMAGE = "ghcr.io/standard-envs/se-sandbox-shell"
SHELL_DIGEST = ROOT / "sandbox_image" / "shell.digest"
DIGEST_LINE = re.compile(rf"^{re.escape(REGISTRY_IMAGE)}@sha256:[0-9a-f]{{64}}$")


def _workflow() -> dict:
    """Parse the sandbox shell build workflow with literal YAML keys."""
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_shell_dockerfile_pins_ubuntu_base_and_drops_sbx() -> None:
    """Every stage uses digest-pinned Ubuntu 26.04 on amd64, never sbx or Arch."""
    text = DOCKERFILE.read_text()
    froms = re.findall(r"^FROM\s+(.+)$", text, re.MULTILINE)
    assert froms, "no FROM instructions found"
    for spec in froms:
        assert re.match(
            r"^--platform=linux/amd64\s+ubuntu:26\.04@sha256:[0-9a-f]{64}(\s+AS\s+\w+)?$",
            spec,
        ), spec
    instructions = "\n".join(
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ).lower()
    assert "docker.io/sbx" not in instructions
    assert "omarchy" not in instructions
    assert "archlinux" not in instructions


def test_shell_dockerfile_defines_agent_sudoers_and_persistent_env() -> None:
    """The image provides UID 1000 agent, proxyconfig sudoers, and all 4 shell hooks."""
    text = DOCKERFILE.read_text()
    assert "userdel -r ubuntu" in text
    assert re.search(
        r"useradd\b[^\n]*-u 1000\b[^\n]*-s /bin/bash\b[^\n]*\bagent\b", text
    )
    assert "usermod -aG sudo,docker agent" in text or re.search(
        r"useradd\b[^\n]*-G sudo,docker\b", text
    )
    assert "/etc/sudoers.d/agent" in text
    assert "agent ALL=(ALL) NOPASSWD:ALL" in text
    assert "/etc/sudoers.d/proxyconfig" in text
    for name in PROXY_ENV_KEEP:
        assert name in text, f"missing proxyconfig env_keep variable: {name}"
    assert "visudo -c" in text
    assert "/etc/sandbox-persistent.sh" in text
    assert "ENV BASH_ENV=/etc/sandbox-persistent.sh" in text
    assert "/etc/profile.d/sandbox-persistent.sh" in text
    assert "/etc/bash.bashrc" in text
    assert "/home/agent/.bashrc" in text
    assert "/home/agent/.bash_profile" in text


def test_shell_dockerfile_sets_runtime_entrypoint_env_and_toolchain() -> None:
    """The image wires tini, workspace, npm prefix, NO_PROXY, and pinned tools."""
    text = DOCKERFILE.read_text()
    assert 'ENTRYPOINT ["tini", "--"]' in text
    assert 'CMD ["bash"]' in text
    assert "WORKDIR /home/agent/workspace" in text
    assert "USER agent" in text
    assert "NPM_CONFIG_PREFIX=/usr/local/share/npm-global" in text
    assert "PATH=/home/agent/.local/bin:/usr/local/share/npm-global/bin:" in text
    assert "NO_PROXY=localhost,127.0.0.1,::1,172.17.0.0/16" in text
    assert "images/web/fetch_node.py" in text
    assert ".nvmrc" in text
    assert re.search(
        r"COPY --from=ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+@sha256:[0-9a-f]{64} "
        r"/uv /uvx /usr/local/bin/",
        text,
    )
    assert "ARG GH_VERSION=" in text
    assert "ARG GH_SHA256=" in text
    for pkg in BASE_PACKAGES:
        assert re.search(rf"\b{re.escape(pkg)}=[^\s\"\\]+", text), (
            f"unpinned or missing package: {pkg}"
        )
    for dropped in DROPPED_PACKAGES:
        assert dropped not in text, f"dropped package present: {dropped}"


def test_build_sandbox_shell_workflow_is_manual_readonly_and_verifies_pull() -> None:
    """Manual-only, read-only workflow pushes amd64 and checks anonymous pull."""
    wf = _workflow()
    assert list(wf["on"].keys()) == ["workflow_dispatch"]
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["cancel-in-progress"] == "false"

    job = wf["jobs"]["build"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "github.actor_id == '130847618'" in job["if"]
    assert job["runs-on"] == ["self-hosted", "beast"]
    assert job["permissions"] == {"contents": "read", "packages": "write"}

    steps = job["steps"]
    for step in steps:
        uses = step.get("uses")
        if uses:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), uses

    build_step = next(step for step in steps if step.get("id") == "build")
    assert build_step["env"]["GHCR_TOKEN"] == "${{ github.token }}"
    build_run = build_step["run"]
    assert "docker login ghcr.io" in build_run
    assert "--password-stdin" in build_run
    assert 'auth_config="$RUNNER_TEMP/' in build_run
    assert "trap 'rm -rf -- \"$auth_config\"' EXIT" in build_run
    assert "org.opencontainers.image.source=" in build_run
    assert "--format '{{.Manifest.Digest}}'" in build_run

    script = "\n".join(step.get("run", "") for step in steps)
    assert REGISTRY_IMAGE in script
    assert "sandbox_image/shell.Dockerfile" in script
    assert "--platform linux/amd64" in script
    assert "--push" in script
    assert "DOCKER_CONFIG=" in script
    assert "docker pull --platform linux/amd64" in script
    assert "shell.digest" in script
    assert "GITHUB_STEP_SUMMARY" in script
    assert "gh pr create" not in script
    assert "git push" not in script

    upload_idx, upload = next(
        (idx, step)
        for idx, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    pull_idx = next(
        idx
        for idx, step in enumerate(steps)
        if "docker pull --platform linux/amd64" in step.get("run", "")
    )
    assert upload_idx < pull_idx
    assert upload["with"]["name"] == "sandbox-shell-digest"
    assert upload["with"]["path"].endswith("shell.digest")


def test_the_committed_shell_digest_is_one_pinned_reference() -> None:
    """The pin the app image ships is one ghcr digest reference."""
    lines = SHELL_DIGEST.read_text().splitlines()
    assert len(lines) == 1
    assert DIGEST_LINE.fullmatch(lines[0])
