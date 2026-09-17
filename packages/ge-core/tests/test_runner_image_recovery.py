"""Build verification and immutable source preparation use real executor boundaries."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from ge_core import runner_image_build as builds
from ge_core.gcp_batch.manifest import manifest_schema_hash
from ge_core.runner_contract import (
    HARBOR_COMMIT_LABEL,
    harbor_commit_ingredient,
    runner_contract_digest,
)


@pytest.mark.parametrize("provider", ["gcpbatch", "awsbatch"])
async def test_published_image_must_match_contract_schema_and_provider(
    monkeypatch, provider
):
    config = {
        "Labels": {
            "ge.runner_contract": runner_contract_digest(),
            "ge.manifest_schema": manifest_schema_hash(),
            HARBOR_COMMIT_LABEL: harbor_commit_ingredient(),
        },
        "Entrypoint": ["python", "-m", builds._RUNNER_ENTRYPOINTS[provider]],
    }

    async def inspect(argv, env, cwd):
        assert argv[:4] == ["docker", "buildx", "imagetools", "inspect"]
        return 0, json.dumps(config), ""

    monkeypatch.setattr(builds, "_run_subprocess", inspect)
    args = (
        "registry/ge/runner@sha256:" + "a" * 64,
        runner_contract_digest(),
        provider,
        {},
        "/tmp",
    )
    assert await builds._verify_pushed_image(*args) is None
    config["Labels"]["ge.manifest_schema"] = "old"
    assert "requested contract" in await builds._verify_pushed_image(*args)
    config["Labels"]["ge.manifest_schema"] = manifest_schema_hash()
    config["Labels"][HARBOR_COMMIT_LABEL] = "f" * 40
    assert "requested contract" in await builds._verify_pushed_image(*args)
    config["Labels"][HARBOR_COMMIT_LABEL] = harbor_commit_ingredient()
    config["Entrypoint"] = ["python", "-m", "wrong.provider"]
    assert "provider entrypoint" in await builds._verify_pushed_image(*args)


async def test_snapshot_excludes_uncommitted_and_untracked_files(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init")
    source = tmp_path / "source.py"
    source.write_text("committed\n")
    git("add", "source.py")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "fixture",
    )
    commit = git("rev-parse", "HEAD")
    source.write_text("in-progress edit\n")
    (tmp_path / "untracked-output").write_text("test artifacts\n")
    async with builds._build_checkout(tmp_path) as snapshot:
        assert (snapshot / "source.py").read_text() == "committed\n"
        assert not (snapshot / "untracked-output").exists()
        result = subprocess.run(
            ["git", "-C", str(snapshot), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        assert result.stdout.strip() == commit
    assert not snapshot.exists()
    assert source.read_text() == "in-progress edit\n"


async def test_aws_build_selects_aws_target_and_pinned_repository(
    monkeypatch, tmp_path
):
    reference = "registry/ge/aws-batch-runner@sha256:" + "a" * 64
    settings = SimpleNamespace(
        awsbatch=SimpleNamespace(
            regions=[SimpleNamespace(enabled=True, runner_image=reference)]
        )
    )
    seen = []

    async def run(argv, env, cwd):
        assert env["DOCKER_HOST"] == "ssh://beast"
        if argv[:4] == ["uv", "run", "python", "-c"]:
            return 0, "c0ffeec0ffeec0ff\n", ""
        seen.append(argv)
        return 0, "pushed registry/ge/aws-batch-runner@sha256:" + "b" * 64, ""

    async def verify(reference, digest, provider, env, cwd):
        assert provider == "awsbatch"
        return None

    monkeypatch.setattr(builds, "_run_subprocess", run)
    monkeypatch.setattr(builds, "_verify_pushed_image", verify)
    result = await builds._build_beast_snapshot(
        "c0ffeec0ffeec0ff", settings, "awsbatch", tmp_path
    )
    assert result.error is None
    assert seen[0][seen[0].index("--provider") + 1] == "awsbatch"
    assert seen[0][seen[0].index("--repository") + 1] == "aws-batch-runner"
