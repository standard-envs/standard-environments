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
from owner_trust_support import GATE, PINNED
from repo_sources_api_support import (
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












