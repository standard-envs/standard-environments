"""Read the hosted-image record produced by the most recent eligible Build run."""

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


def _api(repository: str, path: str, *, paginate: bool = False) -> bytes:
    """Read an Actions response, following listing pages only when requested."""
    # Review note (STA-198): no network retry here. The zip read is binary, which the
    # retry helper's variable buffer cannot carry, and a failed read already rebuilds.
    return subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repository}/actions/{path}",
            *(["--paginate", "--slurp"] if paginate else []),
        ],
        check=True,
        capture_output=True,
    ).stdout


def _previous_artifact(repository: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select the newest record from successful official main Build producers."""
    pages = json.loads(_api(repository, f"artifacts?name={_NAME}", paginate=True))
    artifacts = [artifact for page in pages for artifact in page["artifacts"]]
    if any(type(artifact["id"]) is not int for artifact in artifacts):
        raise ValueError("unexpected Build artifact id")
    for artifact in sorted(
        artifacts, key=lambda item: (item["created_at"], item["id"]), reverse=True
    ):
        if artifact["name"] != _NAME or artifact["expired"] is not False:
            continue
        run_id = artifact["workflow_run"]["id"]
        if type(run_id) is not int:
            raise ValueError("unexpected Build producer id")
        run = json.loads(_api(repository, f"runs/{run_id}"))
        if (
            run["path"] == _WORKFLOW
            and run["head_branch"] == "main"
            and run["event"] in ("workflow_run", "workflow_dispatch")
            and run["conclusion"] == "success"
            and run["head_repository"]["full_name"] == repository
            and type(run["id"]) is int
            and run["id"] == run_id
            and type(run["run_attempt"]) is int
        ):
            return artifact, run
    raise ValueError("missing or expired Build artifact")


def previous_build(repository: str) -> list[Any]:
    """Load one immutable record, or rebuild when its evidence cannot be verified."""
    try:
        artifact, run = _previous_artifact(repository)
        archive = _api(repository, f"artifacts/{artifact['id']}/zip")
        digest = "sha256:" + hashlib.sha256(archive).hexdigest()
        if artifact["digest"] != digest:
            raise ValueError("Build artifact digest mismatch")
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            if files.namelist() != [_FILE]:
                raise ValueError("unexpected Build archive contents")
            record = json.loads(files.read(_FILE))
        if (
            not isinstance(record, dict)
            or type(record.get("run_attempt")) is not int
            or record["run_attempt"] != run["run_attempt"]
            or not isinstance(record.get("images"), list)
        ):
            raise ValueError("unexpected Build artifact record or attempt")
        return record["images"]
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
