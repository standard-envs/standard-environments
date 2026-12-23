"""Download a completed workflow run through its saved manifest."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

import httpx

from ge_cli import _push
from ge_cli._task_archive import (
    _ArchivePathIndex,
    _publish_no_clobber,
    canonical_member_path,
)
from ge_cli._workflow_state import workflow_headers
from ge_cli_core.team import linked_path


class _SavedAgain(Exception):
    """A named file changed or disappeared while its manifest was read."""


def _private_mkdir(path: Path) -> None:
    """Create missing directories privately without changing existing ones."""
    if not path.parent.exists():
        _private_mkdir(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)


def _private_file(path: Path) -> BinaryIO:
    """Create a new private file for the downloaded bytes."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _request(client: httpx.Client, url: str, key: str) -> httpx.Response:
    """Read the current saved run manifest or describe a server refusal."""
    response = client.get(f"{url}/run.json", headers=workflow_headers(key))
    if response.status_code != 200:
        if response.status_code == 402:
            raise _push.PushRefused(_push.archive_error_detail(response))
        if response.status_code == 409:
            try:
                body = response.json()
                detail = body.get("detail") if isinstance(body, dict) else None
            except ValueError:
                detail = None
            if isinstance(detail, str) and detail in {
                "run has not ended",
                "run not saved",
            }:
                raise _push.PushRefused(detail)
            raise _push.PushRefused("run has not ended or is not saved")
        raise _push.PushRefused(f"cannot read saved run (HTTP {response.status_code})")
    return response


def _manifest(raw: bytes) -> tuple[str, str, list[tuple[str, str]]]:
    """Validate the destination and each named ATIF file and digest."""
    try:
        doc: Any = json.loads(raw)
        lane, folder, seats = doc["lane"], doc["folder"], doc["seats"]
        if (
            not isinstance(lane, str)
            or not isinstance(folder, str)
            or not isinstance(seats, list)
        ):
            raise ValueError
        if (
            len(canonical_member_path(lane, is_dir=True).parts) != 1
            or len(canonical_member_path(folder, is_dir=True).parts) != 1
        ):
            raise ValueError
        index = _ArchivePathIndex()
        files: list[tuple[str, str]] = []
        for seat in seats:
            for entry in seat["sessions"]:
                path, digest = entry["atif"], entry["sha256"]
                if not isinstance(path, str) or not isinstance(digest, str):
                    raise ValueError
                name = canonical_member_path(path, is_dir=False)
                if (
                    len(name.parts) != 3
                    or name.parts[0] != "atif"
                    or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest)
                ):
                    raise ValueError
                index.record(name, is_dir=False)
                files.append((path, digest))
        return lane, folder, files
    except (KeyError, TypeError, ValueError) as exc:
        raise _push.PushRefused("invalid saved run manifest") from exc


def _download(
    client: httpx.Client,
    url: str,
    key: str,
    staging: Path,
    files: list[tuple[str, str]],
) -> None:
    """Stream each named file and check the digest before publication."""
    for name, expected in files:
        target = staging / name
        _private_mkdir(target.parent)
        digest = hashlib.sha256()
        with client.stream(
            "GET", f"{url}/{quote(name, safe='/')}", headers=workflow_headers(key)
        ) as response:
            if response.status_code == 402:
                raise _push.PushRefused(_push.archive_error_detail(response))
            if response.status_code == 404:
                raise _SavedAgain
            if response.status_code != 200:
                raise _push.PushRefused(
                    f"cannot read saved file (HTTP {response.status_code})"
                )
            with _private_file(target) as output:
                for chunk in response.iter_bytes():
                    output.write(chunk)
                    digest.update(chunk)
        if digest.hexdigest() != expected:
            raise _SavedAgain


def pull_run(url: str, key: str, root: Path) -> Path:
    """Publish a verified run folder, retrying one changed save."""
    with _push.client() as client:
        for attempt in range(2):
            raw = _request(client, url, key).content
            lane, folder, files = _manifest(raw)
            _private_mkdir(root)
            if linked_path(root, lane):
                raise _push.PushRefused(f"destination lane is a symlink: {root / lane}")
            parent = root / lane
            _private_mkdir(parent)
            destination = parent / folder
            if destination.exists() or destination.is_symlink():
                raise _push.PushRefused(
                    f"{destination} already exists; move it away first"
                )
            with tempfile.TemporaryDirectory(
                prefix=".workflow-", dir=parent
            ) as temporary:
                staging = Path(temporary) / "run"
                _private_mkdir(staging)
                try:
                    _download(client, url, key, staging, files)
                except _SavedAgain as exc:
                    if attempt:
                        raise _push.PushRefused("run is being saved again") from exc
                    continue
                with _private_file(staging / "run.json") as output:
                    output.write(raw)
                try:
                    _publish_no_clobber(staging, destination, destination)
                except _push.PushRefused as exc:
                    raise _push.PushRefused(
                        f"{destination} already exists; move it away first"
                    ) from exc
                return destination
    raise AssertionError("unreachable")
