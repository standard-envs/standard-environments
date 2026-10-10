"""Repository imports (stage 3a, 2026-10-10): a connected repository's committed eval
tasks read into private versions and held by its benchmark. GitHub's trees and blobs
are served in the shape recorded on 2026-10-10, from task folders written here."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmarks_api import BODY as BENCHMARK
from test_owner_trust import GATE, PINNED
from test_repo_sources_api import (
    OWNER,
    PERMISSION,
    STRANGER,
    _add,
    _connect,
    github_app,
    recorded,
)

from ge_api.db.tables import RepoImportTask, Task, TaskOwnerTrust
from ge_api.services.repo_imports import (
    TaskImportRefused,
    fail_task,
    finish_import,
    import_task,
    pending_paths,
)
from ge_api.testing import as_user, write_bundle

REPO = "/repos/davidbzyk/Ollama"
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

    @staticmethod
    def _blob_sha(data: bytes) -> str:
        """Git's object id for a blob."""
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    def _entry(self, path: str, file: Path | None) -> dict:
        """One entry as GitHub lists it: blobs carry a size, trees do not."""
        if file is None:
            return {"path": path, "mode": "040000", "type": "tree", "sha": "t" + path}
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
                item.relative_to(local).as_posix(), item if item.is_file() else None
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
                if item["type"] == "blob":
                    data = (local / item["path"]).read_bytes()
                    routes[f"GET {REPO}/git/blobs/{item['sha']}"] = (200, data)
        routes[f"GET {REPO}/git/trees/{COMMIT}"] = (
            200,
            {"sha": COMMIT, "tree": commit_tree, "truncated": False},
        )
        return routes


@pytest.fixture
def repo(api_app, session, bundle_storage, tmp_path):
    """Two task folders under `evals/tasks`, read by an inline stand-in workflow."""
    fake = FakeRepo(
        {
            "evals/tasks/alpha": task_folder(tmp_path / "alpha", "alpha"),
            "evals/tasks/beta": task_folder(tmp_path / "beta", "beta", gate=None),
        }
    )

    def install(overrides: dict | None = None) -> None:
        """Point the app and the stand-in at the repository as it is now."""
        github = github_app({**fake.routes(), **(overrides or {})})
        transport = github._client._transport  # type: ignore[attr-defined]
        handler = transport.handler

        def counting(request):
            """Count blob reads, then answer as recorded."""
            fake.blob_reads += "/git/blobs/" in request.url.path
            return handler(request)

        transport.handler = counting
        api_app.state.github_app = github

        async def start(import_id: UUID) -> None:
            """What `RepoImportWorkflow` does, one folder per savepoint."""
            for path in await pending_paths(session, import_id):
                try:
                    async with session.begin_nested():
                        await import_task(
                            session, bundle_storage, github, import_id, path
                        )
                except TaskImportRefused as exc:
                    await fail_task(session, import_id, path, str(exc))
            await finish_import(session, import_id)
            await session.commit()

        api_app.state.repo_import_starter = start

    fake.install = install  # type: ignore[attr-defined]
    install()
    return fake


async def _source(client) -> str:
    """Connect and add the repository as the owner; its source id."""
    assert (await _connect(client)).status_code == 200
    added = await _add(client)
    assert added.status_code == 201, added.text
    return added.json()["source_id"]


async def _import(client, source_id: str, user: str = OWNER):
    """Start an import as *user*."""
    return await client.post(
        f"/repo-sources/{source_id}/imports", headers=as_user(user)
    )


async def _imports(client, source_id: str) -> list[dict]:
    """The repository's imports, newest first."""
    response = await client.get(
        f"/repo-sources/{source_id}/imports", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_an_import_reads_each_folder_and_trusts_on_its_gate_result(
    client, session, users, repo
) -> None:
    """Both folders become the owner's private versions; the gated one is trusted."""
    source_id = await _source(client)
    started = await _import(client, source_id)
    assert started.status_code == 202, started.text
    assert started.json()["commit_sha"] == COMMIT

    [done] = await _imports(client, source_id)
    assert done["state"] == "done"
    alpha, beta = done["tasks"]
    assert (alpha["path"], alpha["state"], alpha["trusted"]) == (
        "evals/tasks/alpha",
        "done",
        True,
    )
    assert (beta["trusted"], beta["reason"]) == (False, "no gate.json in the folder")
    tasks = {
        task.task_id: task
        for task in await session.scalars(
            sa.select(Task).where(
                Task.task_id.in_([UUID(alpha["task_id"]), UUID(beta["task_id"])])
            )
        )
    }
    assert {task.contributor_id for task in tasks.values()} == {OWNER}
    assert {task.visibility.value for task in tasks.values()} == {"private"}
    assert await session.get(TaskOwnerTrust, UUID(alpha["task_id"])) is not None


async def test_a_new_gate_result_alone_keeps_the_version(
    client, session, users, repo
) -> None:
    """The gate result stays out of the version, so re-running the gate makes none."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    gate = repo.folders["evals/tasks/alpha"] / "gate.json"
    gate.write_text(json.dumps({**GATE, "checked_at": "2026-10-10T12:00:00+00:00"}))
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, first = await _imports(client, source_id)
    assert second["tasks"][0]["task_id"] == first["tasks"][0]["task_id"]
    assert second["tasks"][0]["trusted"] is True


async def test_a_failing_gate_result_imports_the_version_untrusted(
    client, session, users, repo, tmp_path
) -> None:
    """The server's own trust check decides; its reason is shown on the folder."""
    shutil.copy(
        task_folder(tmp_path / "bad", "alpha", gate={**GATE, "nop_reward": 1.0})
        / "gate.json",
        repo.folders["evals/tasks/alpha"] / "gate.json",
    )
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha = done["tasks"][0]
    assert alpha["state"] == "done" and alpha["trusted"] is False
    assert "nop did not score 0.0" in alpha["reason"]


async def test_an_unchanged_folder_is_reused_without_reading_github_again(
    client, session, users, repo
) -> None:
    """A second import of the same trees keeps each version and reads no blob."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    reads = repo.blob_reads
    assert (await _import(client, source_id)).status_code == 202
    second, first = await _imports(client, source_id)
    assert second["state"] == "done"
    assert [row["task_id"] for row in second["tasks"]] == [
        row["task_id"] for row in first["tasks"]
    ]
    assert repo.blob_reads == reads


async def test_a_folder_whose_bytes_differ_from_its_tree_fails_the_import(
    client, session, users, repo
) -> None:
    """GitHub serving other bytes than the tree says is recorded, never stored."""
    source_id = await _source(client)
    listing = repo.routes()[f"GET {REPO}/git/trees/{repo.tree_sha('evals/tasks/beta')}"]
    task_toml = next(e for e in listing[1]["tree"] if e["path"] == "task.toml")
    repo.install({f"GET {REPO}/git/blobs/{task_toml['sha']}": (200, b"short")})
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    assert done["state"] == "failed"
    assert done["reason"] == "1 of 2 task folders failed"
    beta = done["tasks"][1]
    assert beta["state"] == "failed" and "not the" in beta["reason"]
    assert beta["task_id"] is None


async def test_an_import_needs_task_folders_access_and_no_running_one(
    client, session, users, repo, api_app
) -> None:
    """No `task.toml` under `evals/`, lost access, or one already running: 409."""
    source_id = await _source(client)
    repo.install(
        {f"GET {REPO}/git/trees/{COMMIT}": (200, {"tree": [], "truncated": False})}
    )
    empty = await _import(client, source_id)
    assert empty.status_code == 409
    assert empty.json()["detail"].startswith("no folder under evals/ holds a task.toml")

    repo.install({PERMISSION: (200, recorded("collaborator_permission_none"))})
    assert (await _import(client, source_id)).status_code == 409

    async def never(import_id: UUID) -> None:
        """A workflow that has not started reading yet."""

    repo.install()
    api_app.state.repo_import_starter = never
    assert (await _import(client, source_id)).status_code == 202
    again = await _import(client, source_id)
    assert again.status_code == 409
    assert again.json()["detail"] == "an import of this repository is already running"


async def test_an_import_that_cannot_start_frees_the_repository(
    client, session, users, repo, api_app
) -> None:
    """When the workflow cannot start, the import fails so the next one may run."""
    source_id = await _source(client)

    async def down(import_id: UUID) -> None:
        """Temporal unreachable."""
        raise ConnectionError("Temporal failed its health check")

    api_app.state.repo_import_starter = down
    assert (await _import(client, source_id)).status_code == 503
    [failed] = await _imports(client, source_id)
    assert (failed["state"], failed["reason"]) == (
        "failed",
        "the import could not be started",
    )
    repo.install()
    assert (await _import(client, source_id)).status_code == 202


async def test_imports_are_the_owners_alone(client, session, users, repo) -> None:
    """Another user can neither start nor read the owner's imports."""
    source_id = await _source(client)
    assert (await _import(client, source_id, user=STRANGER)).status_code == 404
    read = await client.get(
        f"/repo-sources/{source_id}/imports", headers=as_user(STRANGER)
    )
    assert read.status_code == 404


async def _benchmark(client, source_id: str) -> str:
    """Create a custom benchmark and keep it on the repository; its id."""
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    assert created.status_code == 201, created.text
    benchmark_id = created.json()["benchmark_id"]
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    assert linked.status_code == 200, linked.text
    return benchmark_id


async def _members(client, benchmark_id: str) -> list[str]:
    """The benchmark's member task ids, in order."""
    listed = await client.get(
        f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(OWNER)
    )
    assert listed.status_code == 200, listed.text
    return [item["task"]["task_id"] for item in listed.json()["items"]]


async def test_the_benchmark_holds_the_newest_import_and_can_back_out(
    client, session, users, repo
) -> None:
    """Each whole import moves the benchmark to it; an old one made current reverts."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    assert await _members(client, benchmark_id) == []

    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in first["tasks"]
    ]
    source = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    assert source.json()["benchmark_id"] == benchmark_id
    assert source.json()["current_import_id"] == first["import_id"]

    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nA changed instruction.\n")
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    assert second["tasks"][0]["task_id"] != first["tasks"][0]["task_id"]
    assert second["tasks"][1]["task_id"] == first["tasks"][1]["task_id"]
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in second["tasks"]
    ]

    back = await client.post(
        f"/repo-sources/{source_id}/imports/{first['import_id']}/current",
        headers=as_user(OWNER),
    )
    assert back.status_code == 200, back.text
    assert back.json()["import_id"] == first["import_id"]
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in first["tasks"]
    ]


async def test_a_failed_import_leaves_the_benchmark_where_it_was(
    client, session, users, repo
) -> None:
    """Only a whole import moves the benchmark; only a finished one is made current."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    assert (await _import(client, source_id)).status_code == 202
    held = await _members(client, benchmark_id)

    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text("changed")
    listing = repo.routes()[
        f"GET {REPO}/git/trees/{repo.tree_sha('evals/tasks/alpha')}"
    ]
    changed = next(e for e in listing[1]["tree"] if e["path"] == "instruction.md")
    repo.install({f"GET {REPO}/git/blobs/{changed['sha']}": (404, {})})
    assert (await _import(client, source_id)).status_code == 202
    failed, _ = await _imports(client, source_id)
    assert failed["state"] == "failed"
    assert await _members(client, benchmark_id) == held

    refused = await client.post(
        f"/repo-sources/{source_id}/imports/{failed['import_id']}/current",
        headers=as_user(OWNER),
    )
    assert refused.status_code == 409


async def test_a_benchmark_follows_one_repository_and_each_repository_one_benchmark(
    client, session, users, repo
) -> None:
    """Linking the same pair again is a no-op; another pairing is refused."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    other = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Another"},
        headers=as_user(OWNER),
    )
    again = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    assert again.status_code == 200
    second = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": other.json()["benchmark_id"]},
        headers=as_user(OWNER),
    )
    assert second.status_code == 409
    rows = await session.scalar(sa.select(sa.func.count()).select_from(RepoImportTask))
    assert rows == 0
