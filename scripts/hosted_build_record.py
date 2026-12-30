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
        if _producer(run, repository, run_id):
            yield artifact, run


def _producer(run: dict[str, Any], repository: str, run_id: int) -> bool:
    """Accept a successful main Build from this repository."""
    return (
        run["path"] == _WORKFLOW
        and run["head_branch"] == "main"
        and run["event"] in ("workflow_run", "workflow_dispatch")
        and run["conclusion"] == "success"
        and run["head_repository"]["full_name"] == repository
        and type(run["id"]) is int
        and run["id"] == run_id
        and type(run["run_attempt"]) is int
    )


def _archive(repository: str, artifact: dict[str, Any], filename: str) -> Any:
    """Verify the digest before reading the one expected JSON file."""
    archive = _api(repository, f"artifacts/{artifact['id']}/zip")
    digest = "sha256:" + hashlib.sha256(archive).hexdigest()
    if artifact["digest"] != digest:
        raise ValueError("Build artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        if files.namelist() != [filename]:
            raise ValueError("unexpected Build archive contents")
        return json.loads(files.read(filename))


def _record(
    repository: str, artifact: dict[str, Any], run: dict[str, Any]
) -> dict[str, Any]:
    """Check the archive and bind a paired record to the producing run attempt."""
    record = _archive(repository, artifact, _FILE)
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


def _ci_matches(run: dict[str, Any], repository: str, sha: str) -> bool:
    """Bind a CI run to a push of the expected main revision."""
    return (
        run["path"] == ".github/workflows/ci.yml"
        and run["name"] == "CI"
        and run["event"] == "push"
        and run["head_branch"] == "main"
        and run["head_sha"] == sha
        and run["head_repository"]["full_name"] == repository
    )


def _ci_passed(
    run: dict[str, Any], repository: str, sha: str, *, private: bool
) -> bool:
    """Verify the public CI result or the private merged marker on this attempt."""
    run_id, attempt = run["id"], run["run_attempt"]
    if type(run_id) is not int or type(attempt) is not int or min(run_id, attempt) < 1:
        raise ValueError("invalid marker run or attempt")
    if private:
        path = f"actions/runs/{run_id}/attempts/{attempt}/jobs"
        pages = json.loads(_read(repository, path, private=True, paginate=True))
        return any(
            job["name"] == "merged"
            and job["head_sha"] == sha
            and job["run_id"] == run_id
            and job["run_attempt"] == attempt
            and job["status"] == "completed"
            and job["conclusion"] == "success"
            for page in pages
            for job in page["jobs"]
        )
    return run["conclusion"] == "success"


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
        if _ci_matches(run, repository, sha)
    )
    run = max(runs, key=lambda candidate: candidate["id"], default=None)
    if run is None or not _ci_passed(run, repository, sha, private=private):
        return None
    return {"repository": repository, "sha": sha, "check_run_id": run["id"]}


def _verified_marker(source: dict[str, Any], repository: str, *, private: bool) -> bool:
    """Recheck the CI marker named by the archive without selecting a moving ref."""
    if not _source_valid(source, repository):
        return False
    marker, sha = source["check_run_id"], source["sha"]
    run = json.loads(
        _read(repository, f"actions/runs/{marker}", private=private, paginate=False)
    )
    return (
        run["id"] == marker
        and _ci_matches(run, repository, sha)
        and _ci_passed(run, repository, sha, private=private)
    )


def _previous_private(repository: str, hosted: str) -> dict[str, Any] | None:
    """Recover a checked revision before the first paired deployment."""
    for artifact, run in _artifacts(repository):
        try:
            pair = _record(repository, artifact, run).get("pair")
        except (ValueError, KeyError, TypeError, zipfile.BadZipFile):
            print("Skipping an invalid Build record.", file=sys.stderr)
            continue
        if pair and _source_valid(pair.get("private"), hosted):
            return pair["private"]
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
    applied = json.loads(os.environ.get("APPLIED_PRIVATE", "null"))
    if applied is not None and not _source_valid(applied, hosted):
        raise ValueError("unexpected applied hosted source")
    if not private:
        print(
            "No successful hosted marker for main, retaining the previous selection.",
            file=sys.stderr,
        )
        private = applied or _previous_private(repository, hosted)
    if private is None:
        return {"private_changed": False, "pair": None}
    run_id = os.environ["GITHUB_RUN_ID"]
    return {
        "private_changed": not applied or private["sha"] != applied["sha"],
        "pair": {
            "release_id": f"{run_id}-{os.environ['GITHUB_RUN_ATTEMPT']}",
            "public": public,
            "private": private,
        },
    }


def _artifact(repository: str, run_id: int, name: str) -> dict[str, Any] | None:
    """Find the named artifact of this run alone, including across pages."""
    pages = json.loads(
        _read(repository, f"actions/runs/{run_id}/artifacts?name={name}", paginate=True)
    )
    matches = [
        item
        for page in pages
        for item in page["artifacts"]
        if item["name"] == name and item["expired"] is False
    ]
    if not matches:
        return None
    (artifact,) = matches
    if artifact["workflow_run"]["id"] != run_id or type(artifact["id"]) is not int:
        raise ValueError("wrong artifact producer")
    return artifact


def _payload(record: dict[str, Any], hosted: str, run_number: int) -> dict[str, Any]:
    """Project one verified Build onto the fields consumed by Deploy and rollback."""
    pair = record["pair"]
    if not _source_valid(pair["private"], hosted):
        raise ValueError("wrong hosted source")
    commit = pair["public"]["sha"]
    rows = {row["image"]: row for row in record["images"]}
    if len(rows) != len(record["images"]):
        raise ValueError("duplicate release image")
    head = rows["control-plane"]["alembic_head"]
    if not isinstance(head, str) or not head:
        raise ValueError("missing paired migration heads")
    payload = {
        "commit": commit,
        "pair": pair,
        "run_number": run_number,
        "alembic_head": head,
        "zero": "",
    }
    if "sandbox_recipe_tree" in record:
        recipe = record["sandbox_recipe_tree"]
        if not isinstance(recipe, str) or not re.fullmatch(r"[0-9a-f]{40}", recipe):
            raise ValueError("invalid sandbox image recipe tree")
        payload["sandbox_recipe_tree"] = recipe
    private = pair["private"]["sha"]
    for name, hosted_sha in (
        ("runtime", None),
        ("control-plane", private),
        ("plugin-run", None),
        ("web", private),
        ("zero", private),
        # Review finding invalid: the hosted reader stays off until Build records
        # the sidecar digest, so earlier artifacts have no pair.
        ("harbor-egress-sidecar", None),
        ("sandbox-gateway", private),
    ):
        if name in ("zero", "sandbox-gateway") and name not in rows:
            continue
        row = rows[name]
        if hosted_sha and row.get("private_commit") != hosted_sha:
            raise ValueError(f"wrong hosted revision for {name}")
        if row["commit"] != commit or not re.fullmatch(
            rf"[^@\s]+/{name}@sha256:[0-9a-f]{{64}}", row["ref"]
        ):
            raise ValueError(f"invalid release image: {name}")
        key = "sidecar" if name == "harbor-egress-sidecar" else name.replace("-", "_")
        payload[key] = row["ref"]
    payload["billing_job"] = payload["control_plane"]
    return payload


def verified_public_build(
    repository: str, hosted: str, release_id: str
) -> dict[str, Any]:
    """Reconstruct a hosted pair from its checked Build and public CI marker."""
    if not re.fullmatch(r"[1-9][0-9]*-[1-9][0-9]*", release_id):
        raise ValueError("invalid Build release ID")
    run_id, attempt = map(int, release_id.split("-"))
    run = json.loads(_read(repository, f"actions/runs/{run_id}", paginate=False))
    if not _producer(run, repository, run_id) or run["run_attempt"] != attempt:
        raise ValueError("Build release producer or attempt does not match")
    artifact = _artifact(repository, run_id, _NAME)
    if artifact is None:
        raise ValueError("missing or expired Build artifact for sandbox host release")
    record = _record(repository, artifact, run)
    if not record.get("pair"):
        raise ValueError("Build did not produce a hosted pair")
    payload = _payload(record, hosted, run["run_number"])
    if not _verified_marker(payload["pair"]["public"], repository, private=False):
        raise ValueError("public CI marker does not match the Build")
    return payload


def verified_build(repository: str, hosted: str, release_id: str) -> dict[str, Any]:
    """Reconstruct an exact hosted pair from its checked Build and source markers."""
    payload = verified_public_build(repository, hosted, release_id)
    if not _verified_marker(payload["pair"]["private"], hosted, private=True):
        raise ValueError("hosted CI marker does not match the Build")
    return payload


def _build_runs(repository: str, sha: str, selected: str) -> Iterator[dict[str, Any]]:
    """Use the preflight run, or find the built tip for a manual Migrate."""
    if selected:
        run_id = int(selected)
        run = json.loads(_read(repository, f"actions/runs/{run_id}", paginate=False))
        if not _producer(run, repository, run_id) or run["head_sha"] != sha:
            raise ValueError("selected Build no longer matches this release")
        yield run
        return
    path = (
        f"actions/workflows/build-images.yml/runs?head_sha={sha}"
        "&branch=main&status=success&per_page=100"
    )
    pages = json.loads(_read(repository, path, paginate=True))
    for page in pages:
        for run in page["workflow_runs"]:
            if (
                run["head_sha"] == sha
                and run["display_title"] == f"Build images {sha}"
                and _producer(run, repository, run["id"])
            ):
                yield run


def select_release(
    repository: str, hosted: str, sha: str, selected: str
) -> dict[str, Any]:
    """Freeze the selected attempt before Migrate, including a no-migration run."""
    public = {"commit": sha, "release_id": None, "payload": None}
    skipped = False
    for run in _build_runs(repository, sha, selected):
        run_id = run["id"]
        artifact = _artifact(repository, run_id, _NAME)
        if artifact is None:
            # An expired paired record must not turn into a public rebuild.
            path = f"actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs"
            pages = json.loads(_read(repository, path, paginate=True))
            jobs = [
                job for page in pages for job in page["jobs"] if job["name"] == "build"
            ]
            (job,) = jobs
            if job["conclusion"] == "skipped" and not selected:
                # Review 5025847520: match tick and release preflight. A skip
                # leaves an earlier successful Build of this SHA eligible.
                # DEPLOY_PAUSED protects a rollback from re-release.
                skipped = True
                continue
            if job["conclusion"] != "success" or any(
                step["name"] == "Check out the hosted revision"
                and step["conclusion"] == "success"
                for step in job["steps"]
            ):
                raise ValueError("missing selected Build record")
            return public
        record = _record(repository, artifact, run)
        if "pair" not in record:
            return public
        payload = _payload(record, hosted, run["run_number"])
        break
    else:
        if not skipped:
            # Review 5025847536: a dispatch can precede Build. After hosted
            # migrations, check-head in both apply and billing rejects public
            # images whose heads differ. The runbook says to wait for Build.
            return public
        payload = json.loads(
            subprocess.check_output(["infra/main-vm/last-release.sh", "last-payload"])
        )
        if not payload.get("pair"):
            return public
    return {
        "requested_commit": sha,
        "commit": payload["commit"],
        "release_id": payload["pair"]["release_id"],
        "payload": payload,
    }


def migration_release(repository: str, run_id: int, sha: str) -> dict[str, Any] | None:
    """Read the selection of the triggering Migrate, never a later Build."""
    artifact = _artifact(repository, run_id, "hosted-release")
    if artifact is None:
        raise ValueError("missing Migrate release selection")
    choice = _archive(repository, artifact, "hosted-release.json")
    payload = choice["payload"]
    if choice.get("requested_commit", choice["commit"]) != sha or (
        payload is None and choice["release_id"] is not None
    ):
        raise ValueError("wrong Migrate selection")
    if payload is not None and (
        payload["commit"] != choice["commit"]
        or payload["pair"]["public"]["sha"] != choice["commit"]
        or payload["pair"]["release_id"] != choice["release_id"]
    ):
        raise ValueError("wrong Migrate release ID or public commit")
    return payload


def main() -> None:
    """Resolve, reuse, or transfer a release between trusted workflow runs."""
    target = Path(sys.argv[1])
    repository = os.environ["GITHUB_REPOSITORY"]
    result: Any
    match sys.argv[2:]:
        case ["--resolve"]:
            result = resolve_pair()
        case ["--select"]:
            result = select_release(
                repository,
                os.environ["HOSTED_REPOSITORY"],
                os.environ["SHA"],
                os.environ["BUILD_RUN_ID"],
            )
        case ["--migrated", run_id, sha]:
            result = migration_release(repository, int(run_id), sha)
        case ["--verified", release_id]:
            result = verified_build(
                repository, os.environ["HOSTED_REPOSITORY"], release_id
            )
        case []:
            result = previous_build(repository)
        case _:
            raise SystemExit("unknown Build record operation")
    target.write_text(json.dumps(result))


if __name__ == "__main__":
    main()
