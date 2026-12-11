"""Task discovery (`se task ls`) and checkout (`se task pull`) over the SE API."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from ge_cli import _push, _task_archive

_VERSIONS_PAGE_LIMIT = 100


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
    if leaf in {"", ".", ".."}:
        raise _push.PushRefused(
            f"cannot derive a safe directory from task name {name!r}"
        )
    return Path(leaf)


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
        items = response.json().get("items") or []
        if not items:
            raise _push.PushRefused(f"no visible task {org}/{name}")
        return str(items[0]["task_id"])

    offset = 0
    while True:
        response = client.get(
            url,
            headers=login.headers,
            params={"limit": _VERSIONS_PAGE_LIMIT, "offset": offset},
        )
        if response.status_code != 200:
            raise _push.PushRefused(
                f"task {org}/{name} refused: {_push._detail(response)}"
            )
        page = response.json()
        items = page.get("items") or []
        total = int(page.get("total") or 0)
        if not items:
            break
        for item in items:
            item_ver = item.get("version")
            if item_ver == version:
                return str(item["task_id"])
            if isinstance(item_ver, int) and item_ver < version:
                raise _push.PushRefused(f"no visible version {version} of {org}/{name}")
        offset += len(items)
        if offset >= total:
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
    detail = response.json()
    qualified = f"{detail['org']}/{detail['name']}"
    target = (
        destination if destination is not None else _safe_leaf_dir(str(detail["name"]))
    )
    if os.path.lexists(os.path.abspath(target)):
        raise _push.PushRefused(
            f"destination already exists: {target}; choose a new path"
        )
    caller = _push.whoami(login, client)
    published = _task_archive.pull_archive(
        login,
        client,
        str(detail["task_id"]),
        target,
        expected_task_name=qualified,
    )
    return PullResult(
        task_id=str(detail["task_id"]),
        qualified_name=qualified,
        version=int(detail["version"]),
        destination=published,
        owned=detail.get("contributor_id") == caller,
    )
