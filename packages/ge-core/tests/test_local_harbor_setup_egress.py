"""Local Harbor setup uses Debian's actual resolver target under allowlist egress."""

import os
import subprocess
import time
from uuid import uuid4

import pytest

from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.harbor.harness_releases import HARNESS_RELEASES


def test_codex_setup_admits_debian_srv_target_only_during_install():
    """APT's Debian CDN resolver target belongs to setup, outside inference hosts."""
    release = HARNESS_RELEASES["codex"]
    assert "debian.map.fastlydns.net" in release.setup_hosts
    assert "debian.map.fastlydns.net" not in release.inference_hosts


@pytest.mark.docker
def test_debian_package_metadata_is_reachable_with_real_setup_allowlist():
    """APT resolves package metadata through real nftables without public egress."""
    owner = "skill2env-setup-probe-" + uuid4().hex
    network, client = owner + "-network", owner + "-client"
    image = os.environ.get("GE_TEST_SOURCE_EGRESS_IMAGE", sidecar_local_name())
    client_image = os.environ.get("GE_TEST_SETUP_CLIENT_IMAGE", "python:3.13-slim")

    def command(*args, check=True, timeout=45):
        """Run bounded Docker commands using only test-owned resource names."""
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    try:
        command("network", "create", network)
        command(
            "run",
            "--detach",
            "--name",
            owner,
            "--network",
            network,
            "--cap-add",
            "NET_ADMIN",
            "--cap-add",
            "NET_RAW",
            "-e",
            "EGRESS_CONTROL_INITIAL_NETWORK_MODE=allowlist",
            "-e",
            "EGRESS_CONTROL_INITIAL_ALLOWED_HOSTS="
            + " ".join(HARNESS_RELEASES["codex"].setup_hosts),
            image,
            "/opt/egress-sidecar/entrypoint.sh",
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = command(
                "exec",
                owner,
                "test",
                "-f",
                "/tmp/harbor-docker-egress-control-sidecar.ready",
                check=False,
            )
            if result.returncode == 0:
                break
            time.sleep(0.1)
        else:
            pytest.fail("trusted egress sidecar did not become ready")
        result = command(
            "run",
            "--rm",
            "--name",
            client,
            "--network",
            "container:" + owner,
            client_image,
            "bash",
            "-lc",
            "apt-get update -o Acquire::Retries=0 -o Acquire::http::Timeout=10 "
            "&& apt-cache show curl nodejs npm ripgrep",
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Failed to fetch" not in result.stderr
        assert "Err:" not in result.stdout
        for package in ("curl", "nodejs", "npm", "ripgrep"):
            assert "Package: " + package + "\n" in result.stdout
    finally:
        command("rm", "--force", client, owner, check=False)
        command("network", "rm", network, check=False)
