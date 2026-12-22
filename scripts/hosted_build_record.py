"""Resolve checked sources and read the previous hosted image record."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_WORKFLOW = ".github/workflows/build-images.yml"
_NAME = "hosted-image-build"
_FILE = f"{_NAME}.json"
_HISTORY_ERRORS = (
    KeyError,
    TypeError,
    ValueError,
    OSError,
    RuntimeError,
    zipfile.BadZipFile,
    subprocess.SubprocessError,
)


def _read(
    repository: str,
    path: str,
    *,
    paginate: bool,
    private: bool = False,
    retry: bool = True,
) -> bytes:
    """Use the reader App only for private API calls and retry only text reads."""
    env = os.environ.copy()
    reader = env.pop("HOSTED_READER_TOKEN", None)
    if private:
        if not reader:
            raise ValueError("missing hosted reader token")
        env["GH_TOKEN"] = reader
    return subprocess.run(
        [
            *([str(Path(__file__).with_name("retry_network.sh"))] if retry else []),
            "gh",
            "api",
            f"repos/{repository}/{path}",
            *(["--paginate", "--slurp"] if paginate else []),
        ],
        check=True,
        capture_output=True,
        env=env,
    ).stdout


def _api(repository: str, path: str, *, paginate: bool = False) -> bytes:
    """Keep cache reads single-shot, including the binary zip (STA-198)."""
    return _read(repository, f"actions/{path}", paginate=paginate, retry=False)


def _artifacts(repository: str) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Yield artifacts and successful main Build producers, newest first."""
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
            yield artifact, run


def _record(
    repository: str, artifact: dict[str, Any], run: dict[str, Any]
) -> dict[str, Any]:
    """Check the archive and bind a paired record to the producing run attempt."""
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
    pair = record.get("pair")
    if pair is not None and (
        not isinstance(pair, dict)
        or pair.get("release_id") != f"{run['id']}-{run['run_attempt']}"
        or not _source_valid(pair.get("public"), repository)
        or pair["public"]["sha"] != run["head_sha"]
    ):
        raise ValueError("unexpected Build pair or attempt")
    return record


def previous_build(repository: str) -> list[Any]:
    """Load one immutable record, or rebuild when its evidence cannot be verified."""
    try:
        candidate = next(_artifacts(repository), None)
        if candidate is None:
            raise ValueError("missing or expired Build artifact")
        return _record(repository, *candidate)["images"]
    except _HISTORY_ERRORS as exc:
        print(
            f"Hosted image record unavailable, building on misses: {exc}",
            file=sys.stderr,
        )
        return []


def _source_valid(source: Any, repository: str) -> bool:
    """Accept only a repository, full SHA and positive CI run ID."""
    return (
        isinstance(source, dict)
        and source.keys() == {"repository", "sha", "check_run_id"}
        and source["repository"] == repository
        and isinstance(source["sha"], str)
        and re.fullmatch("[0-9a-f]{40}", source["sha"]) is not None
        and type(source["check_run_id"]) is int
        and source["check_run_id"] > 0
    )


def _checked(repository: str, sha: str, *, private: bool) -> dict[str, Any] | None:
    """Select the latest exact CI push and check its marker on the same attempt."""
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("invalid main SHA")
    path = f"actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}"
    pages = json.loads(_read(repository, path, private=private, paginate=True))
    runs = (
        run
        for page in pages
        for run in page["workflow_runs"]
        if run["path"] == ".github/workflows/ci.yml"
        and run["name"] == "CI"
        and run["event"] == "push"
        and run["head_branch"] == "main"
        and run["head_sha"] == sha
        and run["head_repository"]["full_name"] == repository
    )
    run = max(runs, key=lambda candidate: candidate["id"], default=None)
    if run is None:
        return None
    run_id, attempt = run["id"], run["run_attempt"]
    if type(run_id) is not int or type(attempt) is not int or min(run_id, attempt) < 1:
        raise ValueError("invalid marker run or attempt")
    if private:
        path = f"actions/runs/{run_id}/attempts/{attempt}/jobs"
        pages = json.loads(_read(repository, path, private=True, paginate=True))
        if not any(
            job["name"] == "merged"
            and job["head_sha"] == sha
            and job["run_id"] == run_id
            and job["run_attempt"] == attempt
            and job["status"] == "completed"
            and job["conclusion"] == "success"
            for page in pages
            for job in page["jobs"]
        ):
            return None
    elif run["conclusion"] != "success":
        return None
    return {"repository": repository, "sha": sha, "check_run_id": run_id}


def _previous_private(
    repository: str, hosted: str, *, current_checked: bool
) -> dict[str, Any] | None:
    """Rebuild the checked tip if previous Build records cannot be read."""
    try:
        for artifact, run in _artifacts(repository):
            try:
                pair = _record(repository, artifact, run).get("pair")
            except (ValueError, KeyError, TypeError, zipfile.BadZipFile):
                print("Skipping an invalid Build record.", file=sys.stderr)
                continue
            if pair and _source_valid(pair.get("private"), hosted):
                return pair["private"]
    except _HISTORY_ERRORS:
        # Review: unreadable history cannot tell a first build from a paired one.
        # Without a checked tip, continuing could drop private code from the images.
        if not current_checked:
            raise
        print("Build history unavailable, building the checked tip.", file=sys.stderr)
    return None


def resolve_pair() -> dict[str, Any]:
    """Pin both sources before checkout, retaining a prior checked private revision."""
    repository = os.environ["GITHUB_REPOSITORY"]
    hosted = os.environ["HOSTED_REPOSITORY"]
    sha = os.environ["HEAD_SHA"]
    check = os.environ.get("PUBLIC_CHECK_ID")
    public = (
        {"repository": repository, "sha": sha, "check_run_id": int(check)}
        if check
        else _checked(repository, sha, private=False)
    )
    if not _source_valid(public, repository):
        raise ValueError("public main has no successful CI push for this SHA")
    ref = json.loads(_read(hosted, "git/ref/heads/main", private=True, paginate=False))
    private = _checked(hosted, ref["object"]["sha"], private=True)
    prior = _previous_private(repository, hosted, current_checked=private is not None)
    if not private:
        print(
            "No successful hosted marker for main, retaining the previous selection.",
            file=sys.stderr,
        )
        private = prior
    if private is None:
        return {"private_changed": False, "pair": None}
    run_id = os.environ["GITHUB_RUN_ID"]
    return {
        "private_changed": not prior or private["sha"] != prior["sha"],
        "pair": {
            "release_id": f"{run_id}-{os.environ['GITHUB_RUN_ATTEMPT']}",
            "public": public,
            "private": private,
        },
    }


def main() -> None:
    """Write the selected pair for admission or the legacy image list for reuse."""
    target = Path(sys.argv[1])
    result = (
        resolve_pair()
        if sys.argv[2:] == ["--resolve"]
        else previous_build(os.environ["GITHUB_REPOSITORY"])
    )
    target.write_text(json.dumps(result))


if __name__ == "__main__":
    main()
