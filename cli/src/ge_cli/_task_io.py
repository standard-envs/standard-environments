"""Task discovery (`se task ls`) and checkout (`se task pull`) over the SE API."""

from __future__ import annotations

import re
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
    task_uuid, org_name = _parse_task_ref(ref, version=version)
    if task_uuid is None:
        assert org_name is not None
        task_uuid = _resolve_org_name(
            login, client, org_name[0], org_name[1], version=version
        )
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
