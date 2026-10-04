"""Exercise Git's real private-fork URL rewriting used by production frozen setup."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("suffix", ["", ".git"])
def test_frozen_harbor_urls_use_the_vm_read_only_identity(tmp_path, suffix):
    """uv.lock and controller bundles spell the same fork with different suffixes."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    content = script.read_text().split("cat >\"${config}/gitconfig\" <<'EOF'\n", 1)[1]
    config = tmp_path / "gitconfig"
    config.write_text(content.split("\nEOF", 1)[0] + "\n")
    result = subprocess.run(
        [
            "git",
            "ls-remote",
            "--get-url",
            "https://github.com/davidbzyk/harbor-patches" + suffix,
        ],
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert (
        result.stdout.strip()
        == "git@ge-runner-harbor:davidbzyk/harbor-patches" + suffix
    )
