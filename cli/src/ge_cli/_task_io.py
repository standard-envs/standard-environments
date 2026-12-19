"""Task discovery, checkout, and private forks over the SE API."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from ge_cli import _push, _task_archive

_LS_ITEM_FIELDS = (
    "task_id",
    "org",
    "name",
    "version",
    "visibility",
    "provenance",
)
_DETAIL_FIELDS = ("task_id", "org", "name", "version")
_FORK_FIELDS = (*_DETAIL_FIELDS, "visibility")


def _expect_task_dict(
    item: Any, required: tuple[str, ...], message: str
) -> dict[str, Any]:
    """Validate that *item* is a dict containing all non-None *required* fields."""
    if not isinstance(item, dict) or any(item.get(key) is None for key in required):
        raise _push.PushRefused(message)
    return item


class TaskScope(StrEnum):
    """Visibility scopes accepted by `se task ls`."""

    VISIBLE = "visible"
    MINE = "mine"
    BENCHMARK = "benchmark"


@dataclass(frozen=True)
class PullResult:
    """Resolved metadata and local destination for a completed `se task pull`."""

    task_id: str
    qualified_name: str
    version: int
    destination: Path
    owned: bool


@dataclass(frozen=True)
class ForkDetails:
    """The platform's acknowledgement of a created private fork."""

    task_id: str
    qualified_name: str
    version: int
    visibility: str


@dataclass(frozen=True)
class ForkResult:
    """The created fork and its published local checkout."""

    fork: ForkDetails
    destination: Path


_CHECK_FOR_FORK = "Check My tasks or run `se task ls --scope mine` before trying again."


def _parse_task_ref(
    ref: str, *, version: int | None
) -> tuple[str | None, tuple[str, str] | None]:
    """Parse `<ref>` as either a task UUID or an `org/name` pair."""
    try:
        task_uuid = str(UUID(ref))
    except ValueError:
        task_uuid = None
    if task_uuid is not None:
        if version is not None:
            raise _push.PushRefused("cannot combine a task UUID with --version")
        return task_uuid, None
    if ref.count("/") != 1:
        raise _push.PushRefused(
            f"invalid task reference {ref!r}: pass `org/name` or a task UUID"
        )
    org, _, name = ref.partition("/")
    if (
        not org
        or not name
        or org in {".", ".."}
        or name in {".", ".."}
        or any(ch.isspace() or ch in {"\\", "\x00"} for ch in ref)
    ):
        raise _push.PushRefused(
            f"invalid task reference {ref!r}: pass `org/name` or a task UUID"
        )
    return None, (org, name)


def _safe_leaf_dir(name: str) -> Path:
    """Derive a safe single-leaf directory under cwd from a resolved task name."""
    leaf = re.sub(r"[/\\\x00]+", "-", name).strip()
    msg = (
        f"cannot derive a safe directory from task name {name!r}: "
        "pass an explicit destination"
    )
    try:
        posix = _task_archive.canonical_member_path(
            leaf, is_dir=False, strict_windows_names=True
        )
    except _push.PushRefused as exc:
        raise _push.PushRefused(msg) from exc
    if len(posix.parts) != 1:
        raise _push.PushRefused(msg)
    return Path(posix.parts[0])


def _resolve_org_name(
    login: _push.Login,
    client: httpx.Client,
    org: str,
    name: str,
    *,
    version: int | None,
) -> str:
    """Resolve `org/name` (and optional `--version`) via visible version history."""
    url = f"{login.url}/tasks/{quote(org, safe='')}/{quote(name, safe='')}/versions"
    if version is None:
        response = client.get(
            url, headers=login.headers, params={"limit": 1, "offset": 0}
        )
        if response.status_code != 200:
            raise _push.PushRefused(
                f"task {org}/{name} refused: {_push._detail(response)}"
            )
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise _push.PushRefused(
                "platform returned an unexpected task versions response"
            )
        items = payload["items"]
        if not items:
            raise _push.PushRefused(f"no visible task {org}/{name}")
        first = _expect_task_dict(
            items[0],
            ("task_id",),
            "platform returned an unexpected task versions response",
        )
        return str(first["task_id"])

    offset = 0
    while True:
        response = client.get(
            url,
            headers=login.headers,
            params={"offset": offset},
        )
        if response.status_code != 200:
            raise _push.PushRefused(
                f"task {org}/{name} refused: {_push._detail(response)}"
            )
        page = response.json()
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise _push.PushRefused(
                "platform returned an unexpected task versions response"
            )
        items = page["items"]
        raw_total = page.get("total", 0)
        if isinstance(raw_total, bool) or not isinstance(raw_total, int):
            raise _push.PushRefused(
                "platform returned an unexpected task versions response"
            )
        if not items:
            break
        for raw_item in items:
            item = _expect_task_dict(
                raw_item,
                ("task_id", "version"),
                "platform returned an unexpected task versions response",
            )
            item_ver = item["version"]
            if item_ver == version:
                return str(item["task_id"])
            # Versions API sorts newest-first (Task.version.desc()).
            if isinstance(item_ver, int) and item_ver < version:
                raise _push.PushRefused(f"no visible version {version} of {org}/{name}")
        offset += len(items)
        if offset >= raw_total:
            break
    raise _push.PushRefused(f"no visible version {version} of {org}/{name}")


def _resolve_task_id(
    login: _push.Login, client: httpx.Client, ref: str, *, version: int | None
) -> str:
    """Resolve a task reference to its immutable version UUID."""
    task_uuid, org_name = _parse_task_ref(ref, version=version)
    if task_uuid is not None:
        return task_uuid
    assert org_name is not None
    return _resolve_org_name(login, client, *org_name, version=version)


def list_tasks(
    login: _push.Login,
    client: httpx.Client,
    *,
    scope: TaskScope = TaskScope.VISIBLE,
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Fetch one page of visible tasks from `GET /tasks`."""
    params: dict[str, str | int] = {"limit": limit, "offset": offset}
    if query:
        params["q"] = query
    if scope == TaskScope.MINE:
        params["contributor_id"] = _push.whoami(login, client)
    elif scope == TaskScope.BENCHMARK:
        params["visibility"] = "benchmark"
    response = client.get(f"{login.url}/tasks", headers=login.headers, params=params)
    if response.status_code != 200:
        raise _push.PushRefused(f"task list refused: {_push._detail(response)}")
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise _push.PushRefused("platform returned an unexpected task list response")
    for item in payload["items"]:
        _expect_task_dict(
            item, _LS_ITEM_FIELDS, "platform returned an unexpected task list response"
        )
    raw_total = payload.get("total", len(payload["items"]))
    if isinstance(raw_total, bool) or not isinstance(raw_total, int):
        raise _push.PushRefused("platform returned an unexpected task list response")
    return dict(payload)


def pull_task(
    login: _push.Login,
    client: httpx.Client,
    ref: str,
    destination: Path | None = None,
    *,
    version: int | None = None,
) -> PullResult:
    """Resolve `<ref>` to an exact task version and extract its archive safely."""
    task_uuid = _resolve_task_id(login, client, ref, version=version)
    response = client.get(
        f"{login.url}/tasks/{quote(task_uuid, safe='')}", headers=login.headers
    )
    if response.status_code != 200:
        raise _push.PushRefused(f"task {task_uuid} refused: {_push._detail(response)}")
    detail = _expect_task_dict(
        response.json(), _DETAIL_FIELDS, "platform returned an unexpected task response"
    )
    if isinstance(detail["version"], bool) or not isinstance(detail["version"], int):
        raise _push.PushRefused("platform returned an unexpected task response")
    qualified = f"{detail['org']}/{detail['name']}"
    target = (
        destination if destination is not None else _safe_leaf_dir(str(detail["name"]))
    )
    _task_archive.resolve_new_destination(target)
    published = _task_archive.pull_archive(
        login,
        client,
        str(detail["task_id"]),
        target,
        expected_task_name=qualified,
    )
    owned = True
    contributor_id = detail.get("contributor_id")
    if contributor_id is not None:
        try:
            owned = _push.whoami(login, client) == contributor_id
        except (_push.PushRefused, httpx.HTTPError, ValueError):
            owned = True
    return PullResult(
        task_id=str(detail["task_id"]),
        qualified_name=qualified,
        version=int(detail["version"]),
        destination=published,
        owned=owned,
    )


def _raise_fork_refusal(response: httpx.Response) -> None:
    """Describe a refused or unconfirmed fork write using the API detail."""
    detail = _push._detail(response)
    end = "" if detail.endswith((".", "!", "?", "…")) else "."
    if response.is_server_error:
        raise _push.PushRefused(
            f"could not confirm the fork: {detail}{end} {_CHECK_FOR_FORK}"
        )
    hints = {
        404: " Choose a visible version you can run.",
        409: " Choose another version that can be forked.",
    }
    raise _push.PushRefused(
        f"task fork refused: {detail}{end}{hints.get(response.status_code, '')}"
    )


def _fork_recovery(task_id: str, attempted: Path | None) -> str:
    """Suggest a vacant path without requiring Windows shell quoting."""
    command = f"se task pull {task_id}"
    fallback = Path(task_id)
    candidates = (fallback,) if os.name == "nt" else (attempted, fallback)
    for path in candidates:
        if path is None:
            continue
        try:
            _task_archive.resolve_new_destination(path)
        except (ValueError, OSError):
            continue
        return (
            "Download the existing fork with this command\n"
            f"{command} {shlex.quote(str(path))}"
        )
    return f"Choose a vacant path and pass it to `{command}` as the destination."


def fork_task(
    login: _push.Login,
    client: httpx.Client,
    ref: str,
    destination: Path | None = None,
    *,
    version: int | None = None,
    on_created: Callable[[ForkDetails], None] | None = None,
) -> ForkResult:
    """Create one private fork, report its identity, then check out its archive."""
    target = (
        _task_archive.resolve_new_destination(destination)
        if destination is not None
        else None
    )
    source_id = _resolve_task_id(login, client, ref, version=version)
    try:
        response = client.post(
            f"{login.url}/forks",
            headers=login.headers,
            json={"task_ids": [source_id]},
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise _push.PushRefused(
            f"could not confirm the fork: {exc}. {_CHECK_FOR_FORK}"
        ) from exc
    if response.status_code != 201:
        _raise_fork_refusal(response)

    invalid = "platform acknowledged the fork without usable metadata"
    try:
        row = _expect_task_dict(response.json()["forks"][0], _FORK_FIELDS, invalid)
        name = str(row["name"])
        fork = ForkDetails(
            task_id=str(UUID(str(row["task_id"]))),
            qualified_name=f"{row['org']}/{name}",
            version=int(row["version"]),
            visibility=str(row["visibility"]),
        )
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise _push.PushRefused(f"{invalid}. {_CHECK_FOR_FORK}") from exc
    if on_created is not None:
        on_created(fork)

    try:
        if target is None:
            target = Path.cwd() / _safe_leaf_dir(name)
        published = _task_archive.pull_archive(
            login, client, fork.task_id, target, expected_task_name=fork.qualified_name
        )
    except (httpx.HTTPError, ValueError, OSError) as exc:
        raise _push.PushRefused(
            f"fork {fork.qualified_name} v{fork.version} ({fork.task_id}) was created, "
            f"but checkout failed: {exc}\n"
            f"{_fork_recovery(fork.task_id, target)}"
        ) from exc
    return ForkResult(fork=fork, destination=published)
