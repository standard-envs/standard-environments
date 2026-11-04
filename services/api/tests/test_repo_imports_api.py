"""Repository imports (stage 3a): committed eval tasks read into private versions and a
benchmark, from trees and blobs in the shape GitHub answered on 2026-10-10."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import io
import json
import shutil
import tarfile
import time
import zipfile
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from test_owner_trust import GATE, PINNED
from test_repo_sources_api import (
    OWNER,
    PERMISSION,
    STRANGER,
    VALID_MANIFEST,
    _add,
    _connect,
    github_app,
    recorded,
)

from ge_api.db.tables import (
    ContentScan,
    RepoBlobObject,
    RepoImport,
    RepoImportTask,
    Task,
    TaskOwnerTrust,
)
from ge_api.services import repo_imports, upload_secrets
from ge_api.services.bundle_stream import store_streamed_bundle
from ge_api.services.bundles import archive_dir
from ge_api.services.repo_blobs import kept_blobs
from ge_api.services.repo_imports import (
    MAX_EVIDENCE_BYTES,
    UNREAD,
    TaskImportRefused,
    _retryable,
    abandon_import,
    fail_task,
    finish_import,
    import_task,
    pending_paths,
    prefetch_blobs,
)
from ge_api.testing import as_user, write_bundle
from ge_core.bundle import bundle_entries
from ge_core.github_app import GithubApp, TreeEntry
from ge_core.layer_manifest import digest_bytes
from ge_core.secret_scan import LeakScan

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


def listing_manifests(routes: dict) -> dict:
    """*routes* with every `se.toml` a contents route serves also in the commit tree,
    as GitHub lists each committed file."""
    prefix = f"GET {REPO}/contents/"
    served = [
        key.removeprefix(prefix)
        for key, (status, _) in routes.items()
        if key.startswith(prefix) and key.endswith("se.toml") and status == 200
    ]
    tree = f"GET {REPO}/git/trees/{COMMIT}"
    status, body = routes[tree]
    listed = {entry["path"] for entry in body["tree"]}
    added = [
        {"path": p, "mode": "100644", "type": "blob", "sha": f"m{len(p)}", "size": 64}
        for p in served
        if p not in listed
    ]
    return {**routes, tree: (status, {**body, "tree": body["tree"] + added})}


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
        github = github_app(listing_manifests({**fake.routes(), **(overrides or {})}))
        transport = github._client._transport  # type: ignore[attr-defined]
        handler = transport.handler

        def counting(request):
            """Count blob and commit-tree reads, then answer as recorded."""
            fake.blob_reads += "/git/blobs/" in request.url.path
            fake.tree_reads += request.url.path == f"{REPO}/git/trees/{COMMIT}"
            return handler(request)

        transport.handler = counting
        api_app.state.github_app = github

        async def start(import_id: UUID) -> None:
            """What `RepoImportWorkflow` does: the blobs first, then each folder."""
            try:
                await prefetch_blobs(session, bundle_storage, github, import_id)
            except httpx.HTTPStatusError:
                # The workflow goes on past a failed prefetch; each folder reads itself.
                await session.rollback()
            for path in await pending_paths(session, import_id):
                try:
                    await import_task(session, bundle_storage, github, import_id, path)
                except TaskImportRefused as exc:
                    await session.rollback()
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


async def _import(
    client, source_id: str, user: str = OWNER, manifest_path: str | None = None
):
    """Start an import as *user*, of the eval set at *manifest_path* when given."""
    return await client.post(
        f"/repo-sources/{source_id}/imports",
        json={"manifest_path": manifest_path} if manifest_path else None,
        headers=as_user(user),
    )


#: Two eval sets in one repository, as general-environments holds one per plugin.
SET_A = "packages/plugins/alpha/se.toml"
SET_B = "packages/plugins/beta/se.toml"


def _manifest_at(output: str, extra: bytes = b"") -> bytes:
    """A valid manifest whose tasks are read under *output*."""
    return (
        VALID_MANIFEST.replace(
            b'output = "build/tasks"', f'output = "{output}"'.encode()
        )
        + extra
    )


def two_sets(repo, extra_a: bytes = b"", extra_b: bytes = b"") -> dict:
    """The stand-in repository as two eval sets, alpha under SET_A's folder and beta
    under SET_B's; the manifest routes, to install again beside other routes."""
    repo.folders = {
        "packages/plugins/alpha/evals/alpha": repo.folders["evals/tasks/alpha"],
        "packages/plugins/beta/evals/beta": repo.folders["evals/tasks/beta"],
    }
    manifests = {
        f"GET {REPO}/contents/{SET_A}": (
            200,
            _manifest_at("packages/plugins/alpha/evals", extra_a),
        ),
        f"GET {REPO}/contents/{SET_B}": (
            200,
            _manifest_at("packages/plugins/beta/evals", extra_b),
        ),
    }
    repo.install(manifests)
    return manifests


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
    # No gate file: nothing to record, and nothing to flag, since it runs without one.
    assert (beta["trusted"], beta["reason"]) == (False, None)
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


async def test_a_reused_folder_drops_the_old_missing_gate_file_reason(
    client, session, users, repo
) -> None:
    """Imports before gate files became optional named their absence; reuse drops it."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    row = await session.get_one(
        RepoImportTask, (UUID(first["import_id"]), "evals/tasks/beta")
    )
    row.reason = "no gate.json in the folder"
    await session.commit()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    again = next(t for t in second["tasks"] if t["path"] == "evals/tasks/beta")
    assert (again["trusted"], again["reason"]) == (False, None)


async def test_a_reused_legacy_row_keeps_its_schema_failure_flag(
    client, session, users, repo
) -> None:
    """An old "no gate.json" row whose version fails the schema check stays flagged."""
    (repo.folders["evals/tasks/beta"] / "instruction.md").unlink()
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    row = await session.get_one(
        RepoImportTask, (UUID(first["import_id"]), "evals/tasks/beta")
    )
    row.reason = "no gate.json in the folder"
    await session.commit()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    again = next(t for t in second["tasks"] if t["path"] == "evals/tasks/beta")
    assert again["reason"] == (
        "the version failed the server's schema check, so it does not run"
    )


async def test_a_reused_legacy_row_with_a_receipt_since_names_no_old_refusal(
    client, session, users, repo
) -> None:
    """A receipt granted after an old "no gate.json" row reads trusted, plainly."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    beta = next(t for t in first["tasks"] if t["path"] == "evals/tasks/beta")
    row = await session.get_one(
        RepoImportTask, (UUID(first["import_id"]), "evals/tasks/beta")
    )
    row.reason = "no gate.json in the folder"
    await session.commit()
    trusted = await client.post(
        f"/tasks/{beta['task_id']}/trust",
        json={"evidence": GATE},
        headers=as_user(OWNER),
    )
    assert trusted.status_code == 200, trusted.text
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    again = next(t for t in second["tasks"] if t["path"] == "evals/tasks/beta")
    assert (again["trusted"], again["reason"]) == (
        True,
        "trusted by an earlier gate result",
    )


async def test_a_receipt_kept_without_a_gate_file_reads_trusted_with_no_refusal(
    client, session, users, repo
) -> None:
    """Dropping gate.json refuses nothing, so the kept receipt names no refusal."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    (repo.folders["evals/tasks/alpha"] / "gate.json").unlink()
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, first = await _imports(client, source_id)
    assert second["tasks"][0]["task_id"] == first["tasks"][0]["task_id"]
    assert (second["tasks"][0]["trusted"], second["tasks"][0]["reason"]) == (
        True,
        "trusted by an earlier gate result",
    )


async def test_a_folder_failing_the_schema_check_says_so_without_a_gate_file(
    client, session, users, repo
) -> None:
    """Such a version does not run, so its folder is flagged with the reason."""
    (repo.folders["evals/tasks/beta"] / "instruction.md").unlink()
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    beta = next(t for t in done["tasks"] if t["path"] == "evals/tasks/beta")
    assert beta["state"] == "done" and beta["trusted"] is False
    assert beta["reason"].startswith("the version failed the server's schema check")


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
    assert again.json()["detail"] == "an import of this eval set is already running"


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


async def test_an_import_finished_before_its_start_answered_stays_done(
    client, session, users, repo, api_app
) -> None:
    """A lost start acknowledgement never fails an import the worker already closed."""
    source_id = await _source(client)

    async def lost(import_id: UUID) -> None:
        """Temporal ran the workflow to the end; only its answer to the API was lost."""
        await session.execute(
            sa.update(RepoImport)
            .where(RepoImport.import_id == import_id)
            .values(state="done", finished_at=sa.func.now())
            .execution_options(synchronize_session=False)
        )
        raise ConnectionError("the start's answer was lost")

    api_app.state.repo_import_starter = lost
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    assert (done["state"], done["reason"]) == ("done", None)


async def test_imports_are_the_owners_alone(client, session, users, repo) -> None:
    """Another user can neither start nor read the owner's imports."""
    source_id = await _source(client)
    assert (await _import(client, source_id, user=STRANGER)).status_code == 404
    read = await client.get(
        f"/repo-sources/{source_id}/imports", headers=as_user(STRANGER)
    )
    assert read.status_code == 404


async def _never(import_id: UUID) -> None:
    """A workflow that has not started reading yet."""


async def test_imports_need_the_contributor_role(client, session, users, repo) -> None:
    """A lab user cannot import, back out or link: an import writes versions."""
    source_id = await _source(client)
    headers = as_user(LAB)
    assert (await _import(client, source_id, user=LAB)).status_code == 403
    current = await client.post(
        f"/repo-sources/{source_id}/imports/{UUID(int=1)}/current", headers=headers
    )
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": str(UUID(int=1))},
        headers=headers,
    )
    assert (current.status_code, linked.status_code) == (403, 403)


async def test_a_gate_result_its_tree_says_is_too_big_is_never_read(
    client, session, users, repo
) -> None:
    """A gate file too big by its tree size is never read; the version is untrusted."""
    gate = repo.folders["evals/tasks/alpha"] / "gate.json"
    gate.write_text(json.dumps({**GATE, "padding": "x" * MAX_EVIDENCE_BYTES}))
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha = done["tasks"][0]
    assert (alpha["state"], alpha["trusted"]) == ("done", False)
    assert alpha["reason"] == f"gate.json is over {MAX_EVIDENCE_BYTES} bytes"


async def test_a_gate_result_streaming_past_the_cap_is_cut_off(
    client, session, users, repo
) -> None:
    """A blob longer than its tree entry stops being read at the cap."""
    gate = (repo.folders["evals/tasks/alpha"] / "gate.json").read_bytes()
    sha = FakeRepo._blob_sha(gate)
    oversized = b"x" * (MAX_EVIDENCE_BYTES + 1)
    repo.install({f"GET {REPO}/git/blobs/{sha}": (200, oversized)})
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha = done["tasks"][0]
    assert (alpha["state"], alpha["trusted"]) == ("done", False)
    assert alpha["reason"] == f"gate.json is over {MAX_EVIDENCE_BYTES} bytes"


async def test_a_gate_result_github_will_not_serve_leaves_the_version_untrusted(
    client, session, users, repo
) -> None:
    """A 4xx reading gate.json is the folder's reason, not a retried, unread folder."""
    gate = (repo.folders["evals/tasks/alpha"] / "gate.json").read_bytes()
    sha = FakeRepo._blob_sha(gate)
    repo.install({f"GET {REPO}/git/blobs/{sha}": (403, {"message": "Forbidden"})})
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha = done["tasks"][0]
    assert (alpha["state"], alpha["trusted"]) == ("done", False)
    assert alpha["reason"] == "GitHub answered 403 for gate.json"


async def test_a_gate_result_that_is_not_json_is_named(
    client, session, users, repo
) -> None:
    """A malformed gate.json leaves the version untrusted with that reason."""
    (repo.folders["evals/tasks/alpha"] / "gate.json").write_text("{not json")
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    assert done["tasks"][0]["reason"] == "gate.json is not JSON"


async def test_a_gate_result_that_is_not_an_object_is_named(
    client, session, users, repo
) -> None:
    """Valid JSON that is not a gate result leaves the version untrusted, not failed."""
    (repo.folders["evals/tasks/alpha"] / "gate.json").write_text("[0.0, 1.0]")
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha = done["tasks"][0]
    assert (alpha["state"], alpha["trusted"]) == ("done", False)
    assert alpha["reason"] == "gate.json is not a gate result object"


async def test_a_rate_limited_folder_is_retried_not_refused(
    client, session, users, repo, bundle_storage, api_app
) -> None:
    """GitHub's 429 raises for the workflow to retry instead of failing the folder."""
    source_id = await _source(client)
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id)).status_code == 202
    [running] = await _imports(client, source_id)
    listing = repo.routes()[
        f"GET {REPO}/git/trees/{repo.tree_sha('evals/tasks/alpha')}"
    ]
    blob = next(e for e in listing[1]["tree"] if e["path"] == "task.toml")
    github = github_app(
        {
            **repo.routes(),
            f"GET {REPO}/git/blobs/{blob['sha']}": (429, {"message": "slow"}),
        }
    )
    with pytest.raises(httpx.HTTPStatusError):
        await import_task(
            session,
            bundle_storage,
            github,
            UUID(running["import_id"]),
            "evals/tasks/alpha",
        )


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


async def test_a_failed_import_reads_no_more_folders(
    client, session, users, repo, bundle_storage, api_app
) -> None:
    """A workflow Temporal started although the API failed its import writes nothing."""
    source_id = await _source(client)
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id)).status_code == 202
    [running] = await _imports(client, source_id)
    imported = await session.get_one(RepoImport, UUID(running["import_id"]))
    await abandon_import(session, imported)
    await session.commit()
    before = await session.scalar(sa.select(sa.func.count()).select_from(Task))
    await import_task(
        session,
        bundle_storage,
        api_app.state.github_app,
        imported.import_id,
        "evals/tasks/alpha",
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == before
    [failed] = await _imports(client, source_id)
    assert {(task["state"], task["reason"]) for task in failed["tasks"]} == {
        ("failed", UNREAD)
    }


async def test_bytes_another_user_owns_fail_the_folder(
    client, session, users, repo
) -> None:
    """A folder identical to another author's version is refused, not pointed at."""
    beta = repo.folders["evals/tasks/beta"]
    uploaded = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(beta), "application/gzip")},
        headers=as_user(STRANGER),
    )
    assert uploaded.status_code == 201, uploaded.text
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    beta_row = done["tasks"][1]
    assert (beta_row["state"], beta_row["task_id"]) == ("failed", None)
    assert beta_row["reason"] == "another user already owns this exact task version"


async def test_a_folder_naming_another_authors_task_fails_with_why(
    client, session, users, repo, tmp_path: Path
) -> None:
    """Imports share the org guard: new content under another author's name fails."""
    theirs = write_bundle(tmp_path / "theirs", name="acme/beta")
    uploaded = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(theirs), "application/gzip")},
        headers=as_user(STRANGER),
    )
    assert uploaded.status_code == 201, uploaded.text
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    beta_row = done["tasks"][1]
    assert (beta_row["state"], beta_row["task_id"]) == ("failed", None)
    assert "belongs to another author" in beta_row["reason"]


async def test_a_folder_with_a_link_is_refused(client, session, users, repo) -> None:
    """A symlink would be missing from the version the gate vouched for."""
    (repo.folders["evals/tasks/beta"] / "shortcut").symlink_to("task.toml")
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    beta = done["tasks"][1]
    assert beta["state"] == "failed"
    assert beta["reason"] == "links and submodules cannot be imported: shortcut"


async def test_a_folder_holding_a_credential_is_refused(
    client, session, users, repo
) -> None:
    """Imports get the check `POST /bundles` runs: a finding on a path no `[scan] allow`
    names fails the folder, and the author can push it with `se push --allow`."""
    (repo.folders["evals/tasks/beta"] / "environment" / ".env").write_text("A=1\n")
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha, beta = done["tasks"]
    assert alpha["state"] == "done"
    assert beta["state"] == "failed"
    assert "environment/.env: credential file name" in beta["reason"]


async def test_a_path_the_manifest_allows_passes_the_credential_check(
    client, session, users, repo
) -> None:
    """`[scan] allow` is `se push --allow` for an import: here a catalog whose records
    hold a task name like `world227-sk-task06` right beside the next column's text."""
    beta = repo.folders["evals/tasks/beta"]
    (beta / "environment" / "catalog.sqlite").write_bytes(
        b"\x00query-sk-wiki-0123query-sk-wiki-0123\x00"
    )
    two_sets(repo, extra_b=b'\n[scan]\nallow = ["environment/catalog.sqlite"]\n')
    source_id = await _source(client)
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    [done] = await _imports(client, source_id)
    [task] = done["tasks"]
    assert task["state"] == "done", task["reason"]


async def test_the_same_catalog_is_refused_without_the_manifest_naming_it(
    client, session, users, repo
) -> None:
    """Allowing a path is the owner's word, so a set that says nothing is refused."""
    beta = repo.folders["evals/tasks/beta"]
    (beta / "environment" / "catalog.sqlite").write_bytes(
        b"\x00query-sk-wiki-0123query-sk-wiki-0123\x00"
    )
    two_sets(repo)
    source_id = await _source(client)
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    [done] = await _imports(client, source_id)
    [task] = done["tasks"]
    assert task["state"] == "failed"
    assert "environment/catalog.sqlite: looks like a credential" in task["reason"]


async def test_narrowing_the_allow_list_checks_an_unchanged_folder_again(
    client, session, users, repo
) -> None:
    """A done row was checked under its import's list, so a new list checks again."""
    beta = repo.folders["evals/tasks/beta"]
    (beta / "environment" / "catalog.sqlite").write_bytes(
        b"\x00query-sk-wiki-0123query-sk-wiki-0123\x00"
    )
    two_sets(repo, extra_b=b'\n[scan]\nallow = ["environment/catalog.sqlite"]\n')
    source_id = await _source(client)
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    manifest = f"GET {REPO}/contents/{SET_B}"
    repo.install({manifest: (200, _manifest_at("packages/plugins/beta/evals", b""))})
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    second, first = await _imports(client, source_id)
    assert first["tasks"][0]["state"] == "done"
    assert second["tasks"][0]["state"] == "failed"
    assert "looks like a credential" in second["tasks"][0]["reason"]


def _code_snapshot(name: str) -> bytes:
    """A code snapshot as the code-review generator's `_tarball` writes one, repo/ plus
    the change's diff, packed in the archive format *name*'s suffix names."""
    buffer = io.BytesIO()
    members = {
        "repo/.git/HEAD": b"ref: refs/heads/main\n",
        "repo/src/settings.py": b'API_KEY = "sk-live-0123456789abcdefghijklmnop"\n',
        "repo/.env.local.example": b"OPENAI_API_KEY=\n",
        "change.diff": b"--- a/src/settings.py\n+++ b/src/settings.py\n",
    }
    if name.endswith(".zip"):
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as stored:
            for member, data in members.items():
                stored.writestr(member, data)
        return buffer.getvalue()
    with tarfile.open(
        fileobj=buffer, mode="w:gz" if name.endswith(".gz") else "w"
    ) as archive:
        for member, data in members.items():
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.mark.parametrize("name", ["repo.tar.gz", "repo.tar", "repo.zip"])
async def test_a_folder_holding_a_code_snapshot_imports(
    client, session, users, repo, name
) -> None:
    """An import reads the owner's own repository into a private version, so a code
    snapshot is not refused, even one whose member bytes the scanner reads as stored."""
    (repo.folders["evals/tasks/beta"] / "environment" / name).write_bytes(
        _code_snapshot(name)
    )
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    alpha, beta = done["tasks"]
    assert (alpha["state"], beta["state"]) == ("done", "done"), beta["reason"]


async def test_a_pointer_file_imports_the_files_it_names_from_the_content_store(
    client, session, users, repo, bundle_storage, tmp_path
) -> None:
    """A committed `<name>.cas.toml` puts the manifest's files under its prefix at
    `<name>/`, byte for byte, beside the git files; the rest stays out."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs" / "runs").mkdir(parents=True)
    (staged / "skill" / "SKILL.md").write_text("not under the prefix")
    (staged / "skill" / "inputs" / "run.json").write_text('{"run": 1}')
    (staged / "skill" / "inputs" / "runs" / "a.log").write_bytes(b"x" * 70_000)
    (staged / "skill" / "inputs" / "empty.txt").write_bytes(b"")
    stored = await bundle_storage.put_dir_layered(staged)
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_text(f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n')
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert beta["state"] == "done", beta["reason"]
    task = await session.get_one(Task, UUID(beta["task_id"]))
    held = {
        e.path: e.digest
        for e in await bundle_entries(bundle_storage, task.archive_digest)
    }
    staged_files = {
        e.path: e.digest for e in await bundle_entries(bundle_storage, stored.digest)
    }
    assert held["environment/inputs/run.json"] == staged_files["skill/inputs/run.json"]
    assert (
        held["environment/inputs/runs/a.log"] == staged_files["skill/inputs/runs/a.log"]
    )
    assert "environment/inputs.cas.toml" in held
    # An empty staged file is kept, not dropped for having no bytes to read.
    assert "environment/inputs/empty.txt" in held
    assert not any(
        path.endswith("SKILL.md")
        for path in held
        if path.startswith("environment/inputs")
    )


async def test_pointer_manifests_are_decoded_off_the_event_loop(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review (Codex security, PR 1288): a pointer's manifest is decoded on the blocking
    pool, in the page's prefetch and in the folder's read, so the loop never waits."""
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "run.json").write_text('{"run": 1}')
    stored = await bundle_storage.put_dir_layered(staged)
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_text(f'manifest = "{stored.digest}"\n')
    repo.install()
    decode = repo_imports.decode_layer_manifest
    on_loop: list[bool] = []

    def watched(data: bytes):
        """Decode, noting whether an event loop runs on this thread."""
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return decode(data)

    monkeypatch.setattr(repo_imports, "decode_layer_manifest", watched)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert beta["state"] == "done", beta["reason"]
    assert len(on_loop) >= 2 and not any(on_loop), on_loop


async def test_a_pointer_naming_a_committed_path_refuses_the_folder(
    client, session, users, repo, bundle_storage, tmp_path
) -> None:
    """A pointed-to file may not land on a path git already holds, so no bundle carries
    two different files under one name."""
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "task.toml").write_text("shadow")
    stored = await bundle_storage.put_dir_layered(staged)
    folder = repo.folders["evals/tasks/beta"]
    (folder / "environment" / "task.toml").write_text("committed")
    (folder / "environment.cas.toml").write_text(f'manifest = "{stored.digest}"\n')
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert (beta["state"], beta["reason"]) == (
        "failed",
        "environment/task.toml is both committed and named by a pointer",
    )


async def test_an_empty_pointer_is_refused_as_not_a_pointer(
    client, session, users, repo
) -> None:
    """Review (Gitar, PR 1288): an empty pointer's stored copy is not read by size, so
    the folder fails naming the pointer, as when its bytes came from GitHub."""
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_bytes(b"")
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert beta["state"] == "failed"
    assert beta["reason"].startswith(
        "environment/inputs.cas.toml is not a content-store pointer"
    ), beta["reason"]


async def test_a_pointer_over_the_manifest_size_cap_is_refused_unread(
    client, session, users, repo, monkeypatch
) -> None:
    """Review (PR 950): a pointer blob past `MAX_MANIFEST_BYTES` fails its folder by
    its declared size, before any byte of it is read from GitHub."""
    body = f'manifest = "sha256:{"0" * 64}"\n'.encode()
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_bytes(body)
    repo.install()
    monkeypatch.setattr(repo_imports, "MAX_MANIFEST_BYTES", 16)
    read: list[bytes] = []
    blob = GithubApp.blob

    async def recording_blob(self, *args, **kwargs):
        """GitHub's blob stream, keeping each blob's bytes as it is read."""
        held = bytearray()
        async for chunk in blob(self, *args, **kwargs):
            held += chunk
            yield chunk
        read.append(bytes(held))

    monkeypatch.setattr(GithubApp, "blob", recording_blob)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert (beta["state"], beta["reason"]) == (
        "failed",
        "environment/inputs.cas.toml is over 16 bytes",
    )
    assert read and body not in read


async def test_a_pointer_blob_is_read_under_the_shared_github_read_bound(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review (Codex, PR 950): pointer blobs hold a slot of the worker's GitHub read
    bound like every blob, so many pointer folders stay within it."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs").mkdir(parents=True)
    (staged / "skill" / "inputs" / "run.json").write_text("{}")
    stored = await bundle_storage.put_dir_layered(staged)
    body = f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n'.encode()
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_bytes(body)
    repo.install()

    slots = asyncio.Semaphore(8)
    for read in (repo_imports.import_task, repo_imports.prefetch_blobs):
        monkeypatch.setitem(read.__kwdefaults__, "reads", slots)
    bounded_reads: list[str] = []
    copy_blob = repo_imports.copy_blob

    async def recording_copy(storage, github, token, full_name, entry, scan=None):
        """`copy_blob`, noting each path read while a shared slot is held."""
        if slots.locked() or slots._value < 8:
            bounded_reads.append(entry.path)
        return await copy_blob(storage, github, token, full_name, entry, scan)

    monkeypatch.setattr(repo_imports, "copy_blob", recording_copy)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert beta["state"] == "done", beta["reason"]
    # Read once, under a slot: its stored copy is both parsed and bundled.
    pointer_reads = [p for p in bounded_reads if p.endswith("inputs.cas.toml")]
    assert pointer_reads == ["evals/tasks/beta/environment/inputs.cas.toml"]


async def test_pointers_past_the_bundle_entry_cap_refuse_the_folder(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review (Codex, PR 950): pointer expansion meets the bundle's entry cap as it
    goes, so a huge manifest fails the folder before the stream is built."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs").mkdir(parents=True)
    for n in range(30):
        (staged / "skill" / "inputs" / f"{n}.json").write_text(str(n))
    stored = await bundle_storage.put_dir_layered(staged)
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_text(f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n')
    repo.install()
    monkeypatch.setattr(repo_imports, "MAX_BUNDLE_ENTRIES", 20)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    alpha, beta = done["tasks"]
    assert alpha["state"] == "done"
    assert (beta["state"], beta["reason"]) == (
        "failed",
        "bundle has more than 20 entries",
    )


async def test_a_pointed_file_the_store_lost_refuses_the_folder(
    client, session, users, repo, bundle_storage, tmp_path
) -> None:
    """Review (gitar, PR 950): a manifest naming a file the store no longer holds
    fails the folder with why, instead of a bare error the worker retries."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs").mkdir(parents=True)
    (staged / "skill" / "inputs" / "run.json").write_text('{"lost": 1}')
    stored = await bundle_storage.put_dir_layered(staged)
    [lost] = [
        e
        for e in await bundle_entries(bundle_storage, stored.digest)
        if e.path == "skill/inputs/run.json"
    ]
    assert await bundle_storage.delete(lost.digest)
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_text(f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n')
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert (beta["state"], beta["reason"]) == (
        "failed",
        f"environment/inputs/run.json: {lost.digest} is not in the content store",
    )


async def _stage_inputs(
    bundle_storage, root: Path, files: dict[str, str]
) -> tuple[str, set[str]]:
    """Stage *files* under `skill/inputs/` as `ge` stages run inputs, a layered
    manifest; return the manifest's digest and the files' digests."""
    for name, text in files.items():
        (root / "skill" / "inputs" / name).parent.mkdir(parents=True, exist_ok=True)
        (root / "skill" / "inputs" / name).write_text(text)
    stored = await bundle_storage.put_dir_layered(root)
    return stored.digest, {
        e.digest
        for e in await bundle_entries(bundle_storage, stored.digest)
        if not e.directory and e.path.startswith("skill/inputs/")
    }


def _pointed_reads(monkeypatch, bundle_storage, digests: set[str]) -> list[str]:
    """Every read of one of *digests* from the store, as it happens."""
    reads: list[str] = []
    original = bundle_storage.open_reader

    def spy(digest, *args, **kwargs):
        """Note a pointed read, then read as usual."""
        if digest in digests:
            reads.append(digest)
        return original(digest, *args, **kwargs)

    monkeypatch.setattr(bundle_storage, "open_reader", spy)
    return reads


async def test_a_changed_folder_reads_its_pointed_files_only_once(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Pointed files join the bundle by digest: their bytes are read once, for the
    credential check, and a later import of the changed folder reads none of them."""
    manifest, digests = await _stage_inputs(
        bundle_storage,
        tmp_path / "staged",
        {
            "run.json": '{"run": 1}',
            # The line a review run's transcript recorded from `test_local_runner.py`.
            "steps/tests/agent/trajectory.json": (
                '    token = "ya29.not-a-real-antigravity-oauth-token"\n'
            ),
        },
    )
    beta = repo.folders["evals/tasks/beta"]
    (beta / "environment" / "inputs.cas.toml").write_text(
        f'manifest = "{manifest}"\nprefix = "skill/inputs/"\n'
    )
    reads = _pointed_reads(monkeypatch, bundle_storage, digests)
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    assert first["tasks"][1]["state"] == "done", first["tasks"][1]["reason"]
    assert sorted(reads) == sorted(digests)
    recorded = await session.scalars(
        sa.select(ContentScan.digest).where(ContentScan.flagged.is_(False))
    )
    # The page's blob copies record a verdict as they pass, beside the pointed files'.
    copied = await session.scalars(
        sa.select(RepoBlobObject.digest).where(
            RepoBlobObject.source_id == UUID(source_id)
        )
    )
    assert set(recorded) == digests | set(copied)

    reads.clear()
    with (beta / "instruction.md").open("a") as instruction:
        instruction.write("\nRead the inputs first.\n")
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    assert second["tasks"][1]["state"] == "done", second["tasks"][1]["reason"]
    assert second["tasks"][1]["task_id"] != first["tasks"][1]["task_id"]
    assert reads == []


async def test_a_pointed_credential_refuses_the_folder(
    client, session, users, repo, bundle_storage, tmp_path
) -> None:
    """A pointed file is never streamed past the member scan, so its verdict from the
    content check is what refuses the folder, named by its path in the bundle."""
    manifest, _ = await _stage_inputs(
        bundle_storage,
        tmp_path / "staged",
        {"leak.txt": "ghp_" + "a1B2c3D4e5F6g7H8" * 2},
    )
    (repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml").write_text(
        f'manifest = "{manifest}"\nprefix = "skill/inputs/"\n'
    )
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert done["tasks"][1]["state"] == "failed"
    assert (
        "environment/inputs/leak.txt: looks like a credential"
        in done["tasks"][1]["reason"]
    )


async def test_a_pointer_to_a_digest_the_store_lacks_refuses_the_folder(
    client, session, users, repo
) -> None:
    """A pointer naming nothing the content store holds fails its folder with why."""
    missing = "sha256:" + "0" * 64
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_text(f'manifest = "{missing}"\n')
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    alpha, beta = done["tasks"]
    assert alpha["state"] == "done"
    assert beta["state"] == "failed"
    assert (
        beta["reason"]
        == f"environment/inputs.cas.toml: {missing} is not in the content store"
    )


async def test_a_folder_holding_a_key_under_a_custom_prefix_is_refused(
    client, session, users, repo, monkeypatch
) -> None:
    """An import checks for keys under the prefix it is given, as a deployment with
    its own prefix configures, not only the default one."""
    import sys
    from functools import partial

    # The worker hands its one key prefix to the blob prefetch and every folder.
    module = sys.modules[__name__]
    monkeypatch.setattr(
        module, "import_task", partial(import_task, key_prefix="acme-sk-")
    )
    monkeypatch.setattr(
        module, "prefetch_blobs", partial(prefetch_blobs, key_prefix="acme-sk-")
    )
    key = "acme-sk-0123456789ab.abcdefghijklmnopqrstuvwxyz\n"
    (repo.folders["evals/tasks/beta"] / "environment" / "key.txt").write_text(key)
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    beta = done["tasks"][1]
    assert beta["state"] == "failed"
    assert "environment/key.txt: looks like a credential" in beta["reason"]


async def test_access_lost_mid_import_fails_the_folders(
    client, session, users, repo, api_app
) -> None:
    """Each folder rechecks the owner's access; losing it fails the rest."""
    source_id = await _source(client)
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id)).status_code == 202
    repo.install({PERMISSION: (200, recorded("collaborator_permission_none"))})
    [running] = await _imports(client, source_id)
    await api_app.state.repo_import_starter(UUID(running["import_id"]))
    [done] = await _imports(client, source_id)
    assert done["state"] == "failed"
    assert {row["reason"] for row in done["tasks"]} == {
        "the owner no longer has access to davidbzyk/Ollama on GitHub"
    }


async def test_finishing_marks_unread_folders_failed(
    client, session, users, repo, api_app
) -> None:
    """A workflow that ended early leaves no folder pending and frees the slot."""
    source_id = await _source(client)
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id)).status_code == 202
    [running] = await _imports(client, source_id)
    await finish_import(session, UUID(running["import_id"]))
    imported = await session.get(RepoImport, UUID(running["import_id"]))
    assert imported is not None and imported.state == "failed"
    rows = await session.scalars(
        sa.select(RepoImportTask).where(RepoImportTask.import_id == imported.import_id)
    )
    assert {(row.state, row.reason) for row in rows} == {("failed", UNREAD)}


async def test_a_manifest_names_where_the_tasks_are(
    client, session, users, api_app, bundle_storage, tmp_path
) -> None:
    """`[generate] output` decides the folder; tasks elsewhere are not imported."""
    fake = FakeRepo(
        {
            "build/tasks/alpha": task_folder(tmp_path / "alpha", "alpha"),
            "evals/tasks/beta": task_folder(tmp_path / "beta", "beta"),
        }
    )
    github = github_app(
        listing_manifests(
            {**fake.routes(), f"GET {REPO}/contents/se.toml": (200, VALID_MANIFEST)}
        )
    )
    api_app.state.github_app = github
    api_app.state.repo_import_starter = _never
    source_id = await _source(client)
    started = await _import(client, source_id)
    assert started.status_code == 202, started.text
    assert [row["path"] for row in started.json()["tasks"]] == ["build/tasks/alpha"]


async def test_a_manifest_found_in_the_tree_names_where_the_tasks_are(
    client, session, users, api_app, bundle_storage, tmp_path
) -> None:
    """A plugin's `se.toml` away from the root is found, and its output is imported."""
    nested = "packages/plugins/review/se.toml"
    fake = FakeRepo(
        {
            "packages/plugins/review/evals/alpha": task_folder(
                tmp_path / "alpha", "alpha"
            ),
            "evals/tasks/beta": task_folder(tmp_path / "beta", "beta"),
        }
    )
    routes = fake.routes()
    status, tree = routes[f"GET {REPO}/git/trees/{COMMIT}"]
    blob = next(entry for entry in tree["tree"] if entry["type"] == "blob")
    tree["tree"].append({**blob, "path": nested})
    manifest = VALID_MANIFEST.replace(
        b'output = "build/tasks"', b'output = "packages/plugins/review/evals"'
    )
    github = github_app({**routes, f"GET {REPO}/contents/{nested}": (200, manifest)})
    transport = github._client._transport  # type: ignore[attr-defined]
    handler, tree_reads = transport.handler, []

    def counting(request):
        """Count reads of the commit's tree, then answer as recorded."""
        tree_reads.extend(
            [1] if request.url.path == f"{REPO}/git/trees/{COMMIT}" else []
        )
        return handler(request)

    transport.handler = counting
    api_app.state.github_app = github
    api_app.state.repo_import_starter = _never
    source_id = await _source(client)
    started = await _import(client, source_id)
    assert started.status_code == 202, started.text
    assert [row["path"] for row in started.json()["tasks"]] == [
        "packages/plugins/review/evals/alpha"
    ]
    # Review (PR 893): discovery's tree read is the one the import lists folders from.
    assert len(tree_reads) == 1


async def test_an_import_on_a_repository_with_several_sets_must_name_one(
    client, session, users, repo
) -> None:
    """Each se.toml is an eval set: an import names one, a 409 lists them when it does
    not, and only the named set's folders are read."""
    two_sets(repo)
    source_id = await _source(client)

    unnamed = await _import(client, source_id)
    unknown = await _import(client, source_id, manifest_path="nowhere/se.toml")
    named = await _import(client, source_id, manifest_path=SET_A)

    assert unnamed.status_code == 409
    assert unnamed.json()["detail"].endswith(f"name one: {SET_A}, {SET_B}")
    assert unknown.status_code == 409
    assert unknown.json()["detail"].startswith("no eval set at nowhere/se.toml")
    assert named.status_code == 202, named.text
    [done] = await _imports(client, source_id)
    assert done["manifest_path"] == SET_A
    assert [task["path"] for task in done["tasks"]] == [
        "packages/plugins/alpha/evals/alpha"
    ]


async def test_a_new_gate_file_rereads_trust_instead_of_reusing_it(
    client, session, users, repo
) -> None:
    """A folder kept whole but judged by another gate file is read again."""
    alpha = repo.folders["evals/tasks/alpha"]
    (alpha / "gate-next.json").write_text(json.dumps({**GATE, "nop_reward": 1.0}))
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    manifest = VALID_MANIFEST.replace(b'output = "build/tasks"', b'output = "evals"')
    repo.install(
        {
            f"GET {REPO}/contents/se.toml": (
                200,
                manifest + b'[gate]\nevidence = "gate-next.json"\n',
            )
        }
    )
    assert (await _import(client, source_id)).status_code == 202
    second, first = await _imports(client, source_id)
    assert first["tasks"][0]["trusted"] is True
    # Read again under the new file: its refusal is reported beside the kept receipt.
    assert second["tasks"][0]["reason"].startswith(
        "trusted by an earlier gate result; this commit's was refused: "
    )
    assert "nop did not score 0.0" in second["tasks"][0]["reason"]


async def test_an_accepted_version_is_trusted_without_a_receipt(
    client, session, users, repo
) -> None:
    """A folder whose bytes are an accepted version runs; the import says so."""
    from ge_core.models.review import ReviewState

    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    beta = next(t for t in first["tasks"] if t["path"] == "evals/tasks/beta")
    task = await session.get_one(Task, UUID(beta["task_id"]))
    task.state = ReviewState.ACCEPTED
    await session.commit()
    (repo.folders["evals/tasks/beta"] / "gate.json").write_text(json.dumps(GATE))
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    again = next(t for t in second["tasks"] if t["path"] == "evals/tasks/beta")
    assert again["task_id"] == beta["task_id"]
    assert (again["trusted"], again["reason"]) == (
        True,
        "accepted after review, so it runs without a gate result",
    )


async def test_a_reused_folder_reports_trust_granted_since(
    client, session, users, repo
) -> None:
    """An unchanged folder is not reread, but its trust is: acceptance shows at once."""
    from ge_core.models.review import ReviewState

    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    beta = next(t for t in first["tasks"] if t["path"] == "evals/tasks/beta")
    assert beta["trusted"] is False
    task = await session.get_one(Task, UUID(beta["task_id"]))
    task.state = ReviewState.ACCEPTED
    await session.commit()
    reads = repo.blob_reads
    assert (await _import(client, source_id)).status_code == 202
    assert repo.blob_reads == reads
    second, _ = await _imports(client, source_id)
    again = next(t for t in second["tasks"] if t["path"] == "evals/tasks/beta")
    assert (again["trusted"], again["reason"]) == (
        True,
        "accepted after review, so it runs without a gate result",
    )


async def test_a_trust_receipt_from_an_earlier_gate_is_reported(
    client, session, users, repo
) -> None:
    """A version an earlier gate result trusted still runs; the folder says why."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    gate = repo.folders["evals/tasks/alpha"] / "gate.json"
    gate.write_text(json.dumps({**GATE, "nop_reward": 1.0}))
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, first = await _imports(client, source_id)
    assert second["tasks"][0]["task_id"] == first["tasks"][0]["task_id"]
    assert second["tasks"][0]["trusted"] is True
    assert second["tasks"][0]["reason"].startswith(
        "trusted by an earlier gate result; this commit's was refused: "
    )


async def test_every_dead_import_of_a_repository_is_superseded(
    client, session, users, repo, api_app
) -> None:
    """Review (eval sets): with a dead import in each of two sets, starting either set
    supersedes both, so neither reads as still running."""
    manifests = two_sets(repo)
    source_id = await _source(client)
    api_app.state.repo_import_starter = _never
    for path in (SET_B, SET_A):
        assert (await _import(client, source_id, manifest_path=path)).status_code == 202
    for item in await _imports(client, source_id):
        row = await session.get(RepoImport, UUID(item["import_id"]))
        assert row is not None
        row.created_at = row.created_at - timedelta(hours=2)
    await session.commit()
    repo.install(manifests)

    started = await _import(client, source_id, manifest_path=SET_A)

    assert started.status_code == 202, started.text
    states = [item["state"] for item in await _imports(client, source_id)]
    assert states == ["done", "failed", "failed"]


async def test_the_imports_list_takes_its_newest_window_per_eval_set(
    client, session, users, repo
) -> None:
    """Review (eval sets): a set's history stays listed however busy another set is."""
    two_sets(repo)
    source_id = await _source(client)
    for path in (SET_B, SET_A, SET_A):
        assert (await _import(client, source_id, manifest_path=path)).status_code == 202

    listed = await client.get(
        f"/repo-sources/{source_id}/imports",
        params={"manifest_path": SET_B, "limit": 1},
        headers=as_user(OWNER),
    )

    assert listed.status_code == 200, listed.text
    assert [item["manifest_path"] for item in listed.json()] == [SET_B]


async def test_an_import_running_past_an_hour_is_superseded(
    client, session, users, repo, api_app
) -> None:
    """A running import whose workflow never started stops holding the repository."""
    source_id = await _source(client)
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id)).status_code == 202
    [orphan] = await _imports(client, source_id)
    row = await session.get(RepoImport, UUID(orphan["import_id"]))
    assert row is not None
    row.created_at = row.created_at - timedelta(hours=2)
    await session.commit()
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    _, old = await _imports(client, source_id)
    assert (old["state"], old["reason"]) == (
        "failed",
        "superseded: it was still running an hour after it started",
    )
    assert {(task["state"], task["reason"]) for task in old["tasks"]} == {
        ("failed", UNREAD)
    }


class _Scans:
    """Every credential scan run while it records: the bytes each one was fed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Record each `LeakScan.feed`, keyed by the scan fed."""
        self.fed: dict[LeakScan, bytearray] = {}
        feed = LeakScan.feed

        def recording(scan: LeakScan, chunk: bytes) -> None:
            """Note *chunk* against *scan*, then scan it."""
            self.fed.setdefault(scan, bytearray()).extend(chunk)
            feed(scan, chunk)

        monkeypatch.setattr(LeakScan, "feed", recording)

    def contents(self) -> list[bytes]:
        """Each scan's bytes, in the order the scans began."""
        return [bytes(data) for data in self.fed.values()]


class _StorageLog:
    """The objects a store wrote and read while it records."""

    def __init__(self, storage, monkeypatch: pytest.MonkeyPatch) -> None:
        """Wrap *storage*'s writes and reads in place."""
        self.written: list[str] = []
        self.read: list[str] = []
        put_bytes, put_stream = storage.put_bytes, storage.put_stream

        async def writing_bytes(data, **kwargs):
            """`put_bytes`, noting the digest it stored."""
            stored = await put_bytes(data, **kwargs)
            self.written.append(stored.digest)
            return stored

        async def writing_stream(reader, **kwargs):
            """`put_stream`, noting the digest it stored."""
            stored = await put_stream(reader, **kwargs)
            self.written.append(stored.digest)
            return stored

        monkeypatch.setattr(storage, "put_bytes", writing_bytes)
        monkeypatch.setattr(storage, "put_stream", writing_stream)
        for name in ("open_reader", "read_range", "get_bytes", "get_prefix"):
            monkeypatch.setattr(storage, name, self._reading(getattr(storage, name)))

    def _reading(self, method):
        """*method*, noting the digest each call reads."""

        def reading(digest, *args, **kwargs):
            """Note *digest*, then read it."""
            self.read.append(digest)
            return method(digest, *args, **kwargs)

        return reading


def _counting_blobs(api_app) -> dict[str, int]:
    """Count each blob sha's GitHub reads from here on, on the installed App."""
    counts: dict[str, int] = {}
    transport = api_app.state.github_app._client._transport
    handler = transport.handler

    def counting(request):
        """Count a blob read, then answer as recorded."""
        if "/git/blobs/" in request.url.path:
            sha = request.url.path.rpartition("/")[2]
            counts[sha] = counts.get(sha, 0) + 1
        return handler(request)

    transport.handler = counting
    return counts


def _edit(repo, folder: str, path: str, text: str) -> None:
    """Change one committed file of *folder*, as a new commit would."""
    (repo.folders[folder] / path).write_text(text)
    repo.install()


async def test_a_changed_folder_reads_only_its_changed_blobs_from_github(
    client, session, users, repo, api_app
) -> None:
    """Re-importing a folder with one changed file reads that one blob from GitHub;
    every other file is the copy the repository already kept."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    _edit(repo, "evals/tasks/beta", "instruction.md", "Do the new thing.\n")
    counts = _counting_blobs(api_app)

    assert (await _import(client, source_id)).status_code == 202

    second, first = await _imports(client, source_id)
    assert second["state"] == "done", second
    assert second["tasks"][1]["task_id"] != first["tasks"][1]["task_id"]
    changed = FakeRepo._blob_sha(b"Do the new thing.\n")
    assert counts == {changed: 1}


async def test_a_blob_two_folders_share_is_read_once_per_import(
    client, session, users, repo, api_app
) -> None:
    """A file two folders hold alike is read from GitHub once for the whole import."""
    alpha = {
        p.relative_to(repo.folders["evals/tasks/alpha"]).as_posix(): p.read_bytes()
        for p in repo.folders["evals/tasks/alpha"].rglob("*")
        if p.is_file()
    }
    beta = repo.folders["evals/tasks/beta"]
    shared = [path for path, data in alpha.items() if (beta / path).is_file()]
    assert len(shared) > 2 and all(
        (beta / path).read_bytes() == alpha[path]
        for path in shared
        if path != "task.toml"
    )
    counts = _counting_blobs(api_app)
    source_id = await _source(client)

    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert done["state"] == "done", done
    assert counts and set(counts.values()) == {1}


async def test_a_kept_blob_is_not_stored_or_scanned_again(
    client, session, users, repo, bundle_storage, monkeypatch
) -> None:
    """Re-importing a changed folder stores and scans only its changed file; the rest
    are already in the store with a clean verdict, so only the new manifest is added."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    _edit(repo, "evals/tasks/beta", "instruction.md", "Do the new thing.\n")
    scans = _Scans(monkeypatch)
    log = _StorageLog(bundle_storage, monkeypatch)

    assert (await _import(client, source_id)).status_code == 202

    second, _ = await _imports(client, source_id)
    task = await session.get_one(Task, UUID(second["tasks"][1]["task_id"]))
    held = {
        e.path: e.digest
        for e in await bundle_entries(bundle_storage, task.archive_digest)
    }
    assert set(log.written) == {held["instruction.md"], task.archive_digest}
    assert scans.contents() == [b"Do the new thing.\n"]


async def test_no_transaction_is_open_while_stored_bytes_are_scanned(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review (headless, 2026-10-29): a folder's and the prefetch's scans of stored
    bytes run with no transaction open, as the import's other store reads do."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs").mkdir(parents=True)
    (staged / "skill" / "inputs" / "run.json").write_text("{}")
    stored = await bundle_storage.put_dir_layered(staged)
    body = f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n'.encode()
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_bytes(body)
    repo.install()
    open_during: list[bool] = []
    stored_leaks = upload_secrets._stored_leaks

    def recording(*args, **kwargs):
        """`_stored_leaks`, noting whether the import's session holds a transaction."""
        open_during.append(session.in_transaction())
        return stored_leaks(*args, **kwargs)

    monkeypatch.setattr(upload_secrets, "_stored_leaks", recording)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert [task["state"] for task in done["tasks"]] == ["done", "done"]
    assert open_during and not any(open_during), open_during


async def test_a_folder_past_the_bundle_limits_is_refused_before_its_blobs_are_read(
    client, session, users, repo, monkeypatch
) -> None:
    """Review (Codex, PR 1288): a folder's tree gives its file count and sizes, so one
    past the bundle limits is refused before any of its blobs is copied and kept."""
    monkeypatch.setattr(repo_imports, "MAX_BUNDLE_ENTRIES", 2)
    copied: list[str] = []
    copy_blob = repo_imports.copy_blob

    async def recording_copy(storage, github, token, full_name, entry, scan=None):
        """`copy_blob`, noting each path copied."""
        copied.append(entry.path)
        return await copy_blob(storage, github, token, full_name, entry, scan)

    monkeypatch.setattr(repo_imports, "copy_blob", recording_copy)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert {(task["state"], task["reason"]) for task in done["tasks"]} == {
        ("failed", "bundle has more than 2 entries")
    }
    assert copied == []


async def test_blob_lookups_bind_more_values_than_one_statement_may(session) -> None:
    """Review (Codex, PR 1288): a page may hold more blobs than asyncpg's 32,767 bind
    parameters, so a blob lookup binds one array, not a value each."""
    shas = [f"{n:040x}" for n in range(40_000)]

    assert await kept_blobs(session, uuid4(), shas) == {}


async def test_a_copy_step_holds_no_more_copies_than_the_read_bound(
    client, session, users, repo, monkeypatch
) -> None:
    """Review (Codex, PR 1288): a copy step starts at most the read bound's number of
    copies at once, so a page of many blobs does not make a task for each up front."""
    monkeypatch.setattr(repo_imports, "GITHUB_READS_IN_FLIGHT", 2)
    running = peak = 0
    copy_blob = repo_imports.copy_blob

    async def counting_copy(storage, github, token, full_name, entry, scan=None):
        """`copy_blob`, counting the copies running at once."""
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0)
            return await copy_blob(storage, github, token, full_name, entry, scan)
        finally:
            running -= 1

    monkeypatch.setattr(repo_imports, "copy_blob", counting_copy)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert [task["state"] for task in done["tasks"]] == ["done", "done"]
    assert peak == 2


async def test_the_prefetch_copies_nothing_for_a_folder_its_links_refuse(
    client, session, users, repo, monkeypatch
) -> None:
    """Review (Codex, PR 1288): the prefetch applies the folder read's tree rules, so a
    folder a symlink refuses has none of its blobs copied and kept."""
    (repo.folders["evals/tasks/beta"] / "shortcut").symlink_to("task.toml")
    repo.install()
    copied: list[str] = []
    copy_blob = repo_imports.copy_blob

    async def recording_copy(storage, github, token, full_name, entry, scan=None):
        """`copy_blob`, noting each path copied."""
        copied.append(entry.path)
        return await copy_blob(storage, github, token, full_name, entry, scan)

    monkeypatch.setattr(repo_imports, "copy_blob", recording_copy)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert done["tasks"][1]["state"] == "failed"
    assert copied and not any(p.startswith("evals/tasks/beta/") for p in copied)


async def test_pointed_files_past_the_unpacked_limit_are_refused_unread(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review (custom review, PR 1288): pointed-to files count toward the unpacked limit
    before any of them is read, as their bytes did when an import streamed them."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs").mkdir(parents=True)
    (staged / "skill" / "inputs" / "big.txt").write_bytes(b"x" * 8192)
    stored = await bundle_storage.put_dir_layered(staged)
    body = f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n'.encode()
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_bytes(body)
    repo.install()
    largest = max(
        sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
        for folder in repo.folders.values()
    )
    monkeypatch.setattr(repo_imports, "MAX_BUNDLE_DECOMPRESSED_BYTES", largest + 1024)
    read: list[str] = []
    stored_leaks = upload_secrets._stored_leaks

    def recording(storage, entry, platform):
        """`_stored_leaks`, noting every path it reads."""
        read.append(entry.path)
        return stored_leaks(storage, entry, platform)

    monkeypatch.setattr(upload_secrets, "_stored_leaks", recording)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    _, beta = done["tasks"]
    assert (beta["state"], beta["reason"]) == (
        "failed",
        f"bundle unpacks past {largest + 1024} bytes; refused",
    )
    assert not any(path.endswith("big.txt") for path in read), read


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


async def test_the_prefetch_scans_pointed_files_one_folder_at_a_time(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review (Codex security, PR 1288): the prefetch scans each folder's pointed-to
    files on their own, so it never holds a whole page's pointed files at once."""
    for name in ("alpha", "beta"):
        staged = tmp_path / f"staged-{name}"
        (staged / "skill" / "inputs").mkdir(parents=True)
        (staged / "skill" / "inputs" / f"{name}.txt").write_text(name)
        stored = await bundle_storage.put_dir_layered(staged)
        body = f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n'.encode()
        folder = repo.folders[f"evals/tasks/{name}"] / "environment"
        (folder / "inputs.cas.toml").write_bytes(body)
    repo.install()
    calls: list[list[str]] = []
    flagged_stored = repo_imports.flagged_stored

    async def recording(session, storage, entries, key_prefix):
        """`flagged_stored`, keeping the paths each call checks."""
        calls.append([entry.path for entry in entries])
        return await flagged_stored(session, storage, entries, key_prefix)

    monkeypatch.setattr(repo_imports, "flagged_stored", recording)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert [task["state"] for task in done["tasks"]] == ["done", "done"]
    prefetched = [paths for paths in calls if paths and paths[0].startswith("evals/")]
    assert sorted(len({p.split("/")[2] for p in paths}) for paths in prefetched) == [
        1,
        1,
    ], prefetched


async def test_an_import_does_not_scan_archive_bytes(
    client, session, users, repo, monkeypatch
) -> None:
    """An archive a task holds is never read for credentials on import: its findings
    are not reported there, so scanning it would only cost the folder time."""
    snapshot = _code_snapshot("repo.tar.gz")
    (repo.folders["evals/tasks/beta"] / "environment" / "repo.tar.gz").write_bytes(
        snapshot
    )
    repo.install()
    scans = _Scans(monkeypatch)
    source_id = await _source(client)

    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert done["state"] == "done", done
    assert scans.contents() and snapshot not in scans.contents()


async def test_a_blob_github_answers_with_other_bytes_for_is_imported_but_never_kept(
    client, session, users, repo, bundle_storage
) -> None:
    """Bytes that do not hash to their git sha are imported as GitHub served them, as
    before, but never kept as that blob, so no later import reuses them."""
    listing = repo.routes()[f"GET {REPO}/git/trees/{repo.tree_sha('evals/tasks/beta')}"]
    entry = next(e for e in listing[1]["tree"] if e["path"] == "instruction.md")
    served = b"x" * entry["size"]
    repo.install({f"GET {REPO}/git/blobs/{entry['sha']}": (200, served)})
    source_id = await _source(client)

    assert (await _import(client, source_id)).status_code == 202

    [done] = await _imports(client, source_id)
    assert done["state"] == "done", done
    task = await session.get_one(Task, UUID(done["tasks"][1]["task_id"]))
    [held] = [
        e
        for e in await bundle_entries(bundle_storage, task.archive_digest)
        if e.path == "instruction.md"
    ]
    assert held.digest == digest_bytes(served)
    kept = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RepoBlobObject)
        .where(RepoBlobObject.blob_sha == entry["sha"])
    )
    assert kept == 0


async def test_a_pointed_file_scanned_once_is_not_read_again(
    client, session, users, repo, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A file a pointer names keeps its clean verdict, so re-importing its folder does
    not read it from the store again; the verdict lasts only as long as the object."""
    staged = tmp_path / "staged"
    (staged / "skill" / "inputs").mkdir(parents=True)
    (staged / "skill" / "inputs" / "run.json").write_text('{"run": 1}')
    stored = await bundle_storage.put_dir_layered(staged)
    [pointed] = [
        e
        for e in await bundle_entries(bundle_storage, stored.digest)
        if e.path == "skill/inputs/run.json"
    ]
    pointer = repo.folders["evals/tasks/beta"] / "environment" / "inputs.cas.toml"
    pointer.write_text(f'manifest = "{stored.digest}"\nprefix = "skill/inputs/"\n')
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    _edit(repo, "evals/tasks/beta", "instruction.md", "Do the new thing.\n")
    log = _StorageLog(bundle_storage, monkeypatch)

    assert (await _import(client, source_id)).status_code == 202

    second, _ = await _imports(client, source_id)
    assert second["tasks"][1]["state"] == "done", second
    assert pointed.digest not in log.read


async def test_a_kept_blob_under_a_config_name_is_still_checked_by_name(
    client, session, users, repo
) -> None:
    """A clean verdict covers bytes, not names: bytes kept clean as a note are still
    read as a package config when a later commit names them `.npmrc`."""
    auth = b"//registry.npmjs.org/:_authToken=hunter2\n"
    (repo.folders["evals/tasks/beta"] / "environment" / "npmrc.txt").write_bytes(auth)
    repo.install()
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    (repo.folders["evals/tasks/alpha"] / "environment" / ".npmrc").write_bytes(auth)
    repo.install()

    assert (await _import(client, source_id)).status_code == 202

    second, first = await _imports(client, source_id)
    assert first["tasks"][1]["state"] == "done", first
    alpha = second["tasks"][0]
    assert alpha["state"] == "failed"
    assert "environment/.npmrc: looks like a credential" in alpha["reason"]


async def test_reimported_versions_match_a_fresh_read(
    client, session, users, repo, bundle_storage
) -> None:
    """A version built from kept blobs holds the same files, bytes and modes as one
    built by streaming the whole folder, so reuse never changes what a task is."""
    beta = repo.folders["evals/tasks/beta"]
    (beta / "tests" / "test.sh").chmod(0o755)
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    _edit(repo, "evals/tasks/beta", "instruction.md", "Do the new thing.\n")

    assert (await _import(client, source_id)).status_code == 202

    second, _ = await _imports(client, source_id)
    task = await session.get_one(Task, UUID(second["tasks"][1]["task_id"]))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as packed:
        for file in sorted(p for p in beta.rglob("*") if p.is_file()):
            info = tarfile.TarInfo(file.relative_to(beta).as_posix())
            info.size = file.stat().st_size
            info.mode = 0o755 if file.stat().st_mode & 0o100 else 0o644
            packed.addfile(info, io.BytesIO(file.read_bytes()))

    async def chunks():
        """The folder as one upload body, each file at its committed mode."""
        yield raw.getvalue()

    fresh = await store_streamed_bundle(bundle_storage, chunks())
    assert task.archive_digest == fresh.manifest.digest
