"""Repository imports (stage 3a): committed eval tasks read into private versions and a
benchmark, from trees and blobs in the shape GitHub answered on 2026-10-10."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from owner_trust_support import GATE, PINNED
from repo_sources_api_support import (
    OWNER,
    _add,
    _connect,
    recorded,
)

from ge_api.services import repo_imports
from ge_api.services.repo_imports import (
    _retryable,
)
from ge_api.testing import as_user, write_bundle
from ge_core.github_app import TreeEntry

REPO = "/repos/davidbzyk/Ollama"
ADMIN = "dev-admin"
LAB = "dev-lab"
COMMIT = recorded("commit_head")["sha"]


def task_folder(root: Path, name: str, *, gate: dict | None = GATE) -> Path:
    """An on-demand task folder named *name*, with its gate result unless None."""
    write_bundle(root, name=f"acme/{name}", canary=False)
    with (root / "task.toml").open("a") as toml:
        toml.write(
            '\n[metadata.ge]\nimage_policy = "on_demand"\n'
            '[metadata.ge.build_network]\nmode = "none"\n'
            f'[metadata.ge.source_images]\n"python:3.12-slim" = "{PINNED}"\n'
        )
    if gate is not None:
        (root / "gate.json").write_text(json.dumps(gate))
    return root


class FakeRepo:
    """GitHub's tree and blob routes for folders at `COMMIT`, counting blob reads."""

    def __init__(self, folders: dict[str, Path]) -> None:
        """Serve *folders* (repository path to local folder)."""
        self.folders = folders
        self.blob_reads = 0
        self.tree_reads = 0

    @staticmethod
    def _blob_sha(data: bytes) -> str:
        """Git's object id for a blob."""
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    def _entry(self, path: str, file: Path | None) -> dict:
        """One entry as GitHub lists it: blobs carry a size, trees do not."""
        if file is None:
            return {"path": path, "mode": "040000", "type": "tree", "sha": "t" + path}
        if file.is_symlink():
            target = str(file.readlink()).encode()
            return {
                "path": path,
                "mode": "120000",
                "type": "blob",
                "sha": self._blob_sha(target),
                "size": len(target),
            }
        data = file.read_bytes()
        return {
            "path": path,
            "mode": "100755" if file.stat().st_mode & 0o100 else "100644",
            "type": "blob",
            "sha": self._blob_sha(data),
            "size": len(data),
        }

    def _listing(self, local: Path) -> list[dict]:
        """A folder's recursive entries, relative to it."""
        return [
            self._entry(
                item.relative_to(local).as_posix(),
                item if item.is_file() or item.is_symlink() else None,
            )
            for item in sorted(local.rglob("*"))
        ]

    def tree_sha(self, path: str) -> str:
        """The folder's tree sha, which moves when any of its files does."""
        digest = hashlib.sha1()
        for item in self._listing(self.folders[path]):
            digest.update(f"{item['path']} {item['sha']}\n".encode())
        return digest.hexdigest()

    def routes(self) -> dict:
        """Every route the import reads, in the recorded body shape."""
        commit_tree: list[dict] = []
        routes: dict = {}
        for path, local in self.folders.items():
            parts = path.split("/")
            for depth in range(1, len(parts)):
                ancestor = "/".join(parts[:depth])
                commit_tree.append(self._entry(ancestor, None))
            folder = {**self._entry(path, None), "sha": self.tree_sha(path)}
            listing = self._listing(local)
            commit_tree += [folder] + [
                {**item, "path": f"{path}/{item['path']}"} for item in listing
            ]
            routes[f"GET {REPO}/git/trees/{folder['sha']}"] = (
                200,
                {"sha": folder["sha"], "tree": listing, "truncated": False},
            )
            for item in listing:
                if item["type"] == "blob" and item["mode"] != "120000":
                    data = (local / item["path"]).read_bytes()
                    routes[f"GET {REPO}/git/blobs/{item['sha']}"] = (200, data)
        routes[f"GET {REPO}/git/trees/{COMMIT}"] = (
            200,
            {"sha": COMMIT, "tree": commit_tree, "truncated": False},
        )
        return routes


async def _source(client) -> str:
    """Connect and add the repository as the owner; its source id."""
    assert (await _connect(client)).status_code == 200
    added = await _add(client)
    assert added.status_code == 201, added.text
    return added.json()["source_id"]


async def _import(
    client, source_id: str, user: str = OWNER, manifest_path: str | None = None
):
    """Start an import as *user*, of the eval set at *manifest_path* when given."""
    return await client.post(
        f"/repo-sources/{source_id}/imports",
        json={"manifest_path": manifest_path} if manifest_path else None,
        headers=as_user(user),
    )


async def _imports(client, source_id: str) -> list[dict]:
    """The repository's imports, newest first."""
    response = await client.get(
        f"/repo-sources/{source_id}/imports", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _never(import_id: UUID) -> None:
    """A workflow that has not started reading yet."""


@pytest.mark.parametrize(
    ("status", "headers", "retried"),
    [
        (403, {"x-ratelimit-remaining": "0"}, True),
        (403, {"x-ratelimit-remaining": "12"}, False),
        (429, {}, True),
        (502, {}, True),
        (404, {}, False),
        (403, {"x-ratelimit-remaining": "40", "retry-after": "60"}, True),
    ],
)
def test_github_rate_limits_and_outages_are_retried(status, headers, retried) -> None:
    """GitHub's primary limit is a 403 with no requests left; only that 403 retries."""
    assert _retryable(httpx.Response(status, headers=headers)) is retried


async def test_a_copy_step_settles_every_copy_that_finished_beside_a_failure(
    monkeypatch,
) -> None:
    """Review (custom reviewer, PR 1288): copies that finish in one batch are all
    settled when one fails, so asyncio is left no exception it never retrieved."""

    async def short(storage, github, token, full_name, entry, scan=None):
        """Every copy fails as a blob shorter than its tree says."""
        raise ValueError(f"{entry.path} is not the {entry.size} bytes its tree says")

    monkeypatch.setattr(repo_imports, "copy_blob", short)
    source = repo_imports._Source(uuid4(), ADMIN, 1, 1, "o/r", 1, COMMIT, "")
    entries = [TreeEntry(f"f{n}", "100644", "blob", f"{n:040x}", 1) for n in range(2)]
    unretrieved: list[str] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(
        lambda _, context: unretrieved.append(context["message"])
    )
    try:
        with pytest.raises(ValueError, match="is not the 1 bytes"):
            await repo_imports._copy_blobs(
                None, None, None, "token", source, entries, set(), "ge_", None
            )
        gc.collect()
    finally:
        loop.set_exception_handler(previous)

    assert unretrieved == []


def test_the_prefetch_groups_a_deep_tree_in_work_linear_in_its_paths() -> None:
    """Review (Codex security, PR 1288): grouping runs on the worker's event loop, so
    ten times the depth costs about ten times the CPU, both timed on one host."""

    def spent(depth: int) -> float:
        """The least CPU, over three runs, grouping 300 entries *depth* folders deep."""
        deep = "/".join(["a"] * depth)
        tree = [
            TreeEntry(f"{deep}/f{n}", "100644", "blob", f"{n:040x}", 1)
            for n in range(300)
        ]
        runs = []
        for _ in range(3):
            start = time.process_time()
            grouped = repo_imports._by_folder(tree, {"evals/tasks/alpha", deep})
            runs.append(time.process_time() - start)
        assert [entry.path for entry in grouped[deep]] == [f"f{n}" for n in range(300)]
        return min(runs)

    # Linear work grows about 10 times here and the replaced loop about 100 times.
    shallow, deep = spent(300), spent(3000)
    assert deep < 30 * shallow, (shallow, deep)


async def test_list_imports_breaks_created_at_ties_by_import_id_desc(
    monkeypatch,
) -> None:
    """REST list_imports shares Zero's (created_at DESC, import_id DESC) order."""
    from types import SimpleNamespace

    from ge_api.db.tables.repo_sources import RepoImportTask
    from ge_core.ports.identity import Principal, Role

    source_id = uuid4()
    captured: list[object] = []

    class FakeSession:
        """Capture SQL statements without touching a database."""

        async def scalars(self, statement):
            """Record the query and return no rows."""
            captured.append(statement)
            return []

    async def fake_load_repo_source(_session, _principal, sid):
        """Return a minimal source matching *sid*."""
        return SimpleNamespace(source_id=sid)

    monkeypatch.setattr(repo_imports, "load_repo_source", fake_load_repo_source)
    principal = Principal(
        user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner", can_review=False
    )
    assert (
        await repo_imports.list_imports(FakeSession(), principal, source_id, 20) == []
    )
    order_sql = str(captured[0].compile())
    assert (
        "ORDER BY repo_imports.created_at DESC, repo_imports.import_id DESC"
        in order_sql
    )
    col = RepoImportTask.__table__.c["has_review_snapshot"]
    assert col.computed is not None and col.computed.persisted is True
    assert col.nullable is False
