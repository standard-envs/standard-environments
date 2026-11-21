"""Read the hosted-image record produced by the preceding successful Build run."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

_WORKFLOW = ".github/workflows/build-images.yml"
_NAME = "hosted-image-build"
_FILE = f"{_NAME}.json"


def _api(repository: str, path: str) -> bytes:
    """Read one Actions API response with the job's GitHub credential."""
    return subprocess.run(
        ["gh", "api", f"repos/{repository}/actions/{path}"],
        check=True,
        capture_output=True,
    ).stdout


def previous_build(repository: str) -> list[Any]:
    """Load one immutable record from the official successful Build workflow."""
    try:
        listed = json.loads(
            _api(
                repository,
                "workflows/build-images.yml/runs?"
                "branch=main&event=workflow_run&status=success&per_page=1",
            )
        )
        (run,) = listed["workflow_runs"]
        if (
            run["path"] != _WORKFLOW
            or run["head_branch"] != "main"
            or run["event"] != "workflow_run"
            or run["conclusion"] != "success"
            or run["head_repository"]["full_name"] != repository
            or type(run["id"]) is not int
            or type(run["run_attempt"]) is not int
        ):
            raise ValueError("unexpected Build producer")
        name = f"{_NAME}-{run['run_attempt']}"
        artifacts = json.loads(
            _api(repository, f"runs/{run['id']}/artifacts?name={name}")
        )
        (artifact,) = artifacts["artifacts"]
        if (
            artifact["name"] != name
            or artifact["expired"] is not False
            or artifact["workflow_run"]["id"] != run["id"]
            or type(artifact["id"]) is not int
        ):
            raise ValueError("missing or expired Build artifact")
        archive = _api(repository, f"artifacts/{artifact['id']}/zip")
        digest = "sha256:" + hashlib.sha256(archive).hexdigest()
        if artifact["digest"] != digest:
            raise ValueError("Build artifact digest mismatch")
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            if files.namelist() != [_FILE]:
                raise ValueError("unexpected Build archive contents")
            record = json.loads(files.read(_FILE))
        if not isinstance(record, list):
            raise ValueError("unexpected Build artifact record")
        return record
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        RuntimeError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ) as exc:
        print(
            f"Hosted image record unavailable, building on misses: {exc}",
            file=sys.stderr,
        )
        return []


def main() -> None:
    """Write a verified record or an empty list for the builder."""
    target = Path(sys.argv[1])
    target.write_text(json.dumps(previous_build(os.environ["GITHUB_REPOSITORY"])))


if __name__ == "__main__":
    main()
