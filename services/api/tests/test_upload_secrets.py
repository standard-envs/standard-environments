"""The server's own credential check on uploads (C1): what `ge push` refuses on the
author's machine is refused again on what the API stored, before anything indexes it."""

from __future__ import annotations

import asyncio
import io
import tarfile
import threading
import time
import zipfile
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import ContentScan, SkillOverlay, Task
from ge_api.services import upload_secrets
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user
from ge_core import secret_scan
from ge_core.layer_manifest import LayerEntry
from ge_core.storage_stream import SMALL_OBJECT_BYTES, CorruptObject

OWNER = "dev-contributor"
#: A GitHub token shape from the platform's sensitive-shape registry.
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2


def _tar_gz(files: dict[str, bytes]) -> bytes:
    """A `.tar.gz` holding *files* by path."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _zip(files: dict[str, bytes]) -> bytes:
    """A `.zip` holding *files* by path."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


async def _push(client, bundle_dir: Path, *allow: str):
    """POST *bundle_dir* to `/bundles` as the owner, with `allow` globs."""
    return await client.post(
        "/bundles",
        params={"allow": list(allow)},
        files={"bundle": ("b.tar.gz", archive_dir(bundle_dir), "application/gzip")},
        headers=as_user(OWNER),
    )


async def _task_count(session) -> int:
    """How many task versions are indexed."""
    return await session.scalar(sa.select(sa.func.count()).select_from(Task)) or 0


@pytest.mark.parametrize(
    ("files", "finding", "allow"),
    [
        (
            {"environment/fixture.py": f'KEY = "{TOKEN}"\n'.encode()},
            "environment/fixture.py: looks like a credential",
            "environment/fixture.py",
        ),
        (
            {"environment/.env": b"A=1\n"},
            "environment/.env: credential file name",
            "*/.env",
        ),
        (
            # Past the in-memory size, so the bytes stream to storage while scanned.
            {"environment/big.log": b"x\n" * SMALL_OBJECT_BYTES + TOKEN.encode()},
            "environment/big.log: looks like a credential",
            "environment/big.log",
        ),
        (
            # The server opens no archive a task holds: each is one finding.
            {"environment/repo.tar.gz": _tar_gz({"src/.netrc": b"machine x\n"})},
            f"environment/repo.tar.gz: {upload_secrets.NESTED_NOT_SCANNED}",
            "environment/repo.tar.gz!*",
        ),
        (
            {"environment/data.zip": _zip({"notes.txt": TOKEN.encode()})},
            f"environment/data.zip: {upload_secrets.NESTED_NOT_SCANNED}",
            "environment/data.zip!*",
        ),
        (
            {"environment/key.txt": b"ge-sk-0123456789ab.abcdefghijklmnopqrstuvwxyz\n"},
            "environment/key.txt: looks like a credential",
            "environment/key.txt",
        ),
    ],
)
async def test_a_credential_refuses_the_upload_unless_its_path_is_allowed(
    client,
    session,
    users,
    bundle_dir: Path,
    files: dict[str, bytes],
    finding: str,
    allow: str,
) -> None:
    """Names, contents, large streamed files, archive members and platform keys are
    refused with `ge push`'s wording; an `allow` glob on that path lets it through."""
    for path, data in files.items():
        (bundle_dir / path).write_bytes(data)

    refused = await _push(client, bundle_dir)
    assert refused.status_code == 422, refused.text
    assert finding in refused.json()["detail"]
    # A ge that predates this check keeps --allow local, so it is told to update.
    assert "does not send --allow, so update it" in refused.json()["detail"]
    assert await _task_count(session) == 0

    allowed = await _push(client, bundle_dir, allow)
    assert allowed.status_code == 201, allowed.text


async def test_a_literal_secret_in_task_toml_is_refused(
    client, session, users, bundle_dir: Path
) -> None:
    """A sensitive key holding a value instead of a `${NAME}` placeholder."""
    toml = bundle_dir / "task.toml"
    toml.write_text(toml.read_text() + '\n[verifier.env]\nAPI_KEY = "real-value"\n')

    refused = await _push(client, bundle_dir)

    assert refused.status_code == 422, refused.text
    assert (
        "task.toml: verifier.env.API_KEY holds a literal secret"
        in (refused.json()["detail"])
    )
    assert await _task_count(session) == 0


async def test_a_clean_bundle_is_unchanged(client, users, bundle_dir: Path) -> None:
    """The corpus bundle has nothing to refuse, with or without globs."""
    assert (await _push(client, bundle_dir)).status_code == 201


def _skills(root: Path, **extra: str) -> bytes:
    """One skill folder plus any *extra* files by path."""
    (root / "review").mkdir(parents=True)
    (root / "review" / "SKILL.md").write_text("# Review\n")
    for path, text in extra.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return archive_dir(root)


async def test_a_skill_overlay_holding_a_credential_is_refused_unless_allowed(
    client, session, users, tmp_path: Path
) -> None:
    """Overlays go through the same check, as `ge skills push` does locally."""
    await session.commit()
    body = _skills(tmp_path / "skills", **{"review/fixtures/token.txt": TOKEN})
    headers = {**as_user(OWNER), "content-type": "application/gzip"}

    refused = await client.post("/skill-overlays", content=body, headers=headers)
    assert refused.status_code == 422, refused.text
    assert (
        "review/fixtures/token.txt: looks like a credential"
        in (refused.json()["detail"])
    )
    count = sa.select(sa.func.count()).select_from(SkillOverlay)
    assert await session.scalar(count) == 0

    allowed = await client.post(
        "/skill-overlays",
        params={"allow": "review/fixtures/*"},
        content=body,
        headers=headers,
    )
    assert allowed.status_code == 201, allowed.text


async def test_a_wrapped_bundle_names_findings_by_their_path_in_the_task(
    client, session, users, tmp_path: Path
) -> None:
    """A bundle packed under one folder is re-rooted, so findings and allow globs use
    task paths, and a file outside the task root is never stored or reported."""
    from ge_api.testing import write_bundle

    task = write_bundle(tmp_path / "wrapper" / "mytask")
    (task / "environment" / "fixture.py").write_text(f'KEY = "{TOKEN}"\n')
    (tmp_path / "wrapper" / ".notes").mkdir()
    (tmp_path / "wrapper" / ".notes" / "token.txt").write_text(TOKEN)
    body = archive_dir(tmp_path / "wrapper")

    async def post(*allow: str):
        """POST the wrapped bundle with `allow` globs."""
        return await client.post(
            "/bundles",
            params={"allow": list(allow)},
            files={"bundle": ("b.tar.gz", body, "application/gzip")},
            headers=as_user(OWNER),
        )

    refused = await post()
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert "environment/fixture.py: looks like a credential" in detail
    assert "mytask/" not in detail and ".notes" not in detail
    assert (await post("environment/fixture.py")).status_code == 201


def test_a_task_toml_past_the_toml_bound_is_refused_unread() -> None:
    """Such a task.toml is refused before any byte is read, so a near-2 GiB one
    costs the API no memory."""
    from ge_api.services.bundle_stream import UploadRefused
    from ge_core.layer_manifest import LayerEntry

    class _NoReads:
        """Storage that fails the test on any read."""

        def read_range(self, *_args: object) -> bytes:
            """Refuse the read."""
            raise AssertionError("task.toml was read")

    entries = (LayerEntry("task.toml", "sha256:" + "1" * 64, SMALL_OBJECT_BYTES + 1),)

    with pytest.raises(UploadRefused, match="task.toml is past"):
        upload_secrets._reasons(_NoReads(), entries, set())  # type: ignore[arg-type]


@pytest.mark.parametrize("padding", [300 * 1024, SMALL_OBJECT_BYTES + 1])
async def test_a_padded_task_toml_is_refused_whatever_is_allowed(
    client, session, users, bundle_dir: Path, padding: int
) -> None:
    """A literal secret after padding is never parsed unchecked: past the TOML bound
    the task.toml is refused outright, which no `allow` glob changes."""
    toml = bundle_dir / "task.toml"
    toml.write_text(
        "#"
        + "x" * padding
        + "\n"
        + toml.read_text()
        + '\n[verifier.env]\nAPI_KEY = "sk-live-1"\n'
    )

    refused = await _push(client, bundle_dir, "task.toml", "*")

    assert refused.status_code == 422, refused.text
    assert "task.toml is past" in refused.json()["detail"]
    assert await _task_count(session) == 0


async def test_too_many_allow_globs_are_refused_before_the_body_is_read(
    client, session, users, bundle_dir: Path, tmp_path: Path, monkeypatch
) -> None:
    """Every finding is matched against every glob, so their number and length are
    capped, on bundles and skill overlays alike, before any byte is stored."""
    from ge_api.routers import bundles
    from ge_api.services import skill_overlays

    streamed: list[str] = []

    async def never(*args: object, **kwargs: object) -> None:
        """Note that a body was streamed; the refusal must come first."""
        streamed.append("body")

    monkeypatch.setattr(bundles, "store_streamed_bundle", never)
    monkeypatch.setattr(skill_overlays, "store_streamed_bundle", never)
    globs = [f"g{index}/*" for index in range(secret_scan.MAX_ALLOW_GLOBS + 1)]

    refused = await _push(client, bundle_dir, *globs)
    overlay = await client.post(
        "/skill-overlays",
        params={"allow": globs},
        content=_skills(tmp_path / "skills", **{"review/notes.txt": "hi"}),
        headers={**as_user(OWNER), "content-type": "application/gzip"},
    )

    assert refused.status_code == 422, refused.text
    assert "allow globs" in refused.json()["detail"]
    assert overlay.status_code == 422, overlay.text
    assert "allow globs" in overlay.json()["detail"]
    assert streamed == []
    assert await _task_count(session) == 0


async def test_an_overlong_allow_glob_is_refused(
    client, session, users, bundle_dir: Path
) -> None:
    """A single glob past the length cap is refused before any is matched."""
    glob = "g" * (secret_scan.MAX_ALLOW_GLOB_CHARS + 1)

    refused = await _push(client, bundle_dir, glob)

    assert refused.status_code == 422, refused.text
    assert "allow globs" in refused.json()["detail"]
    assert await _task_count(session) == 0


async def test_a_configured_key_prefix_is_what_uploads_are_checked_for(
    client, api_app, session, users, bundle_dir: Path
) -> None:
    """A deployment's own prefix, not the default, names its platform keys."""
    from dataclasses import replace

    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={"api_key_prefix": "acme-sk-"}
    )
    api_app.state.services = replace(
        services, settings=services.settings.model_copy(update={"identity": identity})
    )
    (bundle_dir / "environment" / "key.txt").write_bytes(
        b"acme-sk-0123456789ab.abcdefghijklmnopqrstuvwxyz\n"
    )

    refused = await _push(client, bundle_dir)

    assert refused.status_code == 422, refused.text
    assert "environment/key.txt: looks like a credential" in refused.json()["detail"]


async def test_an_upload_whose_many_findings_are_all_allowed_is_accepted(
    client, session, users, bundle_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allowed findings past the listing cap are counted as allowed, never refused."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 2)
    for index in range(5):
        case = bundle_dir / "environment" / f"case{index}"
        case.mkdir()
        (case / ".env").write_text("KEY=x\n")

    accepted = await _push(client, bundle_dir, "environment/case*/.env")

    assert accepted.status_code == 201, accepted.text


async def test_a_task_holding_a_repository_archive_pushes_with_its_glob(
    client, session, users, bundle_dir: Path
) -> None:
    """The server opens no archive a task holds; `X!*`, the glob `ge push` users pass
    for everything in X, allows X itself, so such a task pushes unchanged."""
    (bundle_dir / "environment" / "repo.tar.gz").write_bytes(
        _tar_gz({"src/app.py": TOKEN.encode()})
    )

    refused = await _push(client, bundle_dir)
    accepted = await _push(client, bundle_dir, "environment/repo.tar.gz!*")

    assert refused.status_code == 422, refused.text
    assert upload_secrets.NESTED_NOT_SCANNED in refused.json()["detail"]
    assert accepted.status_code == 201, accepted.text


async def test_a_repeated_path_is_judged_by_its_last_member(
    client, session, users, bundle_dir: Path
) -> None:
    """A tar may repeat a path; the stored file is the last one, so a credential in an
    earlier copy no longer refuses the upload."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(bundle_dir, arcname=".")
        for data in (TOKEN.encode(), b"clean\n"):
            info = tarfile.TarInfo("./environment/notes.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", buffer.getvalue(), "application/gzip")},
        headers=as_user(OWNER),
    )

    assert response.status_code == 201, response.text


async def test_a_refusal_names_how_many_findings_it_does_not_list(
    client, session, users, bundle_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long first finding can fill the byte cap; the rest are still counted."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDING_BYTES", 10)
    for name in ("a", "b"):
        (bundle_dir / "environment" / f"{name}.env").write_text("KEY=x\n")

    refused = await _push(client, bundle_dir)

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"].endswith("; and 1 more")


@pytest.mark.parametrize(
    ("kind", "pax"),
    [
        (tarfile.GNUTYPE_SPARSE, {}),
        (tarfile.REGTYPE, {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}),
        (tarfile.REGTYPE, {"GNU.sparse.map": "0,1", "GNU.sparse.size": "1"}),
    ],
    ids=["old-gnu", "pax-1.0", "pax-0.1"],
)
async def test_a_sparse_member_in_an_upload_is_refused(
    client, session, users, bundle_dir: Path, kind: bytes, pax: dict[str, str]
) -> None:
    """The upload's own tar reader refuses every sparse form before parsing its map."""
    buffer = io.BytesIO()
    fmt = tarfile.PAX_FORMAT if pax else tarfile.GNU_FORMAT
    with tarfile.open(fileobj=buffer, mode="w:gz", format=fmt) as tar:
        tar.add(bundle_dir, arcname=".")
        info = tarfile.TarInfo("./environment/sparse")
        info.type = kind
        info.pax_headers = pax
        tar.addfile(info)

    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", buffer.getvalue(), "application/gzip")},
        headers=as_user(OWNER),
    )

    assert response.status_code == 422, response.text
    assert "sparse member" in response.json()["detail"]


async def test_a_task_toml_at_the_toml_bound_is_accepted(
    client, session, users, bundle_dir: Path
) -> None:
    """The bound is inclusive: exactly `MAX_TASK_TOML_BYTES` is checked and indexed."""
    toml = bundle_dir / "task.toml"
    body = toml.read_bytes()
    bound = secret_scan.MAX_TASK_TOML_BYTES
    for size, status in ((bound + 1, 422), (bound, 201)):
        toml.write_bytes(b"#" + b"x" * (size - len(body) - 2) + b"\n" + body)
        assert toml.stat().st_size == size

        response = await _push(client, bundle_dir, "task.toml")

        assert response.status_code == status, response.text


async def test_a_deeply_nested_task_toml_is_refused_whatever_is_allowed(
    client, session, users, bundle_dir: Path
) -> None:
    """Nesting tomllib cannot parse in bounded memory is refused, never an allowed
    finding, so no glob lets it reach the parse that indexes the task."""
    toml = bundle_dir / "task.toml"
    toml.write_text(toml.read_text() + "a" + ".a" * 100 + ' = "x"\n')

    refused = await _push(client, bundle_dir, "task.toml", "*")

    assert refused.status_code == 422, refused.text
    assert "task.toml nests past 64 levels" in refused.json()["detail"]
    assert await _task_count(session) == 0


async def test_allow_globs_past_their_matching_budget_refuse_the_upload(
    client, session, users, bundle_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Matching work is charged per finding; past the budget the upload is refused,
    never left to hold the worker."""
    monkeypatch.setattr(secret_scan, "_MAX_ALLOW_WORK", 1)
    (bundle_dir / "environment" / ".env").write_text("A=1\n")

    refused = await _push(client, bundle_dir, "environment/*")

    assert refused.status_code == 422, refused.text
    assert "allow globs take too long" in refused.json()["detail"]
    assert await _task_count(session) == 0


class _Clock:
    """A `time` stand-in whose clock moves only when a test moves it."""

    def __init__(self, step: float = 0.0) -> None:
        """Start at 0, moving *step* seconds on every read."""
        self.now, self.step = 0.0, step

    def monotonic(self) -> float:
        """The current time, then move on by *step*."""
        self.now += self.step
        return self.now


async def test_an_upload_is_scanned_to_its_end_however_long_that_takes(
    client, session, users, bundle_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No scan time limit refuses an upload: 607 MB of run inputs took longer than
    the old 120 s, and the scan already runs in time linear in its input."""
    monkeypatch.setattr(secret_scan, "time", _Clock(step=100.0))

    stored = await _push(client, bundle_dir)

    assert stored.status_code == 201, stored.text
    assert await _task_count(session) == 1


async def test_a_slowly_streamed_clean_upload_is_not_refused(
    bundle_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload whose chunks arrive an hour apart is stored as usual."""
    from ge_api.services.bundle_stream import store_streamed_bundle
    from ge_core.adapters.local_storage import LocalFileStorage

    clock = _Clock()
    monkeypatch.setattr(secret_scan, "time", clock)
    body = archive_dir(bundle_dir)

    async def slow():
        """The archive in small chunks, each an hour after the last."""
        for start in range(0, len(body), 256):
            clock.now += 3600.0
            yield body[start : start + 256]

    streamed = await store_streamed_bundle(
        LocalFileStorage(tmp_path / "cas"),
        slow(),
        member_scan=upload_secrets.member_scan("ge-sk-"),
    )

    assert streamed.flagged == frozenset()


async def test_a_wrapped_bundle_keeps_only_its_own_folders_flagged_paths(
    tmp_path: Path,
) -> None:
    """Flagged paths are matched on the root folder's whole segment: a hidden sibling
    whose name starts the same is left out, and the root's own path is re-rooted."""
    from ge_api.services.bundle_stream import store_streamed_bundle
    from ge_core.adapters.local_storage import LocalFileStorage

    body = _tar_gz(
        {
            "task/task.toml": b'version = "1.0"\n',
            "task/leak.txt": TOKEN.encode(),
            ".task-extra/leak.txt": TOKEN.encode(),
            ".task/other.txt": TOKEN.encode(),
        }
    )

    async def chunks():
        """The archive in one chunk."""
        yield body

    streamed = await store_streamed_bundle(
        LocalFileStorage(tmp_path / "cas"),
        chunks(),
        member_scan=upload_secrets.member_scan("ge-sk-"),
    )

    assert streamed.flagged == frozenset({"leak.txt"})
    assert {entry.path for entry in streamed.entries} >= streamed.flagged


@pytest.mark.parametrize("root", ["", "task/"])
async def test_an_oversized_root_task_toml_is_never_scanned(
    root: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root task.toml its declared size already refuses streams past no scan, so it
    is never read; the upload is refused for its size."""
    from ge_api.services.bundle_stream import store_streamed_bundle
    from ge_core.adapters.local_storage import LocalFileStorage

    scanned: list[str] = []

    class Recording(upload_secrets.LeakScan):
        """The upload scan, noting each path it is made for."""

        def __init__(self, path: str, *args: object) -> None:
            """Note *path*, then scan as usual."""
            scanned.append(path)
            super().__init__(path, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(upload_secrets, "LeakScan", Recording)
    body = _tar_gz(
        {
            f"{root}task.toml": b"#" * secret_scan.MAX_TASK_TOML_BYTES + b"\n",
            f"{root}notes.txt": b"hello\n",
        }
    )

    async def chunks():
        """The archive in one chunk."""
        yield body

    storage = LocalFileStorage(tmp_path / "cas")
    streamed = await store_streamed_bundle(
        storage, chunks(), member_scan=upload_secrets.member_scan("ge-sk-")
    )

    assert scanned == [f"{root}notes.txt"]
    with pytest.raises(UploadRefused, match="task.toml is past"):
        await upload_secrets.check_upload_secrets(storage, streamed)


async def _stored(storage, files: dict[str, bytes]) -> list[LayerEntry]:
    """*files* put in *storage*, as the entries a layer manifest lists for them."""
    return [
        LayerEntry(path, (await storage.put_bytes(data)).digest, len(data))
        for path, data in files.items()
    ]


def _reads(monkeypatch: pytest.MonkeyPatch, storage) -> list[str]:
    """Every digest read from *storage*, as it is opened."""
    reads: list[str] = []
    original = storage.open_reader

    def spy(digest, *args, **kwargs):
        """Note the read, then read as usual."""
        reads.append(digest)
        return original(digest, *args, **kwargs)

    monkeypatch.setattr(storage, "open_reader", spy)
    return reads


async def test_stored_bytes_are_read_once_under_the_same_rules(
    session, bundle_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict per digest and rules: a second check reads nothing, a path sharing
    flagged bytes is flagged too, and another key prefix reads everything again."""
    entries = await _stored(
        bundle_storage,
        {
            "a/leak.txt": TOKEN.encode(),
            "b/copy.txt": TOKEN.encode(),
            "c/clean.txt": b"hello\n",
        },
    )
    reads = _reads(monkeypatch, bundle_storage)

    first = await upload_secrets.flagged_stored(
        session, bundle_storage, entries, "ge-sk-"
    )
    assert first == {"a/leak.txt", "b/copy.txt"}
    assert len(reads) == 2
    reads.clear()
    again = await upload_secrets.flagged_stored(
        session, bundle_storage, entries, "ge-sk-"
    )
    assert (again, reads) == (first, [])
    await upload_secrets.flagged_stored(session, bundle_storage, entries, "acme-sk-")
    assert len(reads) == 2


async def test_a_file_judged_by_name_is_read_every_time_and_never_recorded(
    session, bundle_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package config's verdict turns on its name, so its bytes have no verdict."""
    entries = await _stored(
        bundle_storage, {"environment/.npmrc": b"//registry/:_authToken=abc123\n"}
    )
    reads = _reads(monkeypatch, bundle_storage)

    for _ in range(2):
        flagged = await upload_secrets.flagged_stored(
            session, bundle_storage, entries, "ge-sk-"
        )
        assert flagged == {"environment/.npmrc"}
    assert len(reads) == 2
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ContentScan)) == 0
    )


async def test_a_failed_read_stops_the_reads_still_waiting(
    session, bundle_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder refused for one lost file reads no more of the store: only the reads
    already in flight finish."""
    present = await _stored(
        bundle_storage, {f"f{n}.txt": f"file {n}".encode() for n in range(40)}
    )
    lost = LayerEntry("inputs/run.json", "sha256:" + "0" * 64, 3)
    reads = _reads(monkeypatch, bundle_storage)
    counted = bundle_storage.open_reader

    def slow(digest, *args, **kwargs):
        """Take a moment over each stored read, so the lost one fails while they run."""
        if digest != lost.digest:
            time.sleep(0.05)
        return counted(digest, *args, **kwargs)

    monkeypatch.setattr(bundle_storage, "open_reader", slow)

    with pytest.raises(FileNotFoundError):
        await upload_secrets.flagged_stored(
            session, bundle_storage, [lost, *present], "ge-sk-"
        )
    await asyncio.sleep(0.5)
    assert len(reads) <= upload_secrets.FILES_IN_FLIGHT


async def test_stored_reads_run_on_the_storage_pool(
    session, bundle_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pointed reads use the process's storage pool, as `stored_chunks` did, never the
    default pool that launch and cancel calls share."""
    entries = await _stored(
        bundle_storage, {f"f{n}.txt": f"file {n}".encode() for n in range(12)}
    )
    threads: list[str] = []
    original = bundle_storage.open_reader

    def spy(digest, *args, **kwargs):
        """Note the thread the read runs on, then read as usual."""
        threads.append(threading.current_thread().name)
        return original(digest, *args, **kwargs)

    monkeypatch.setattr(bundle_storage, "open_reader", spy)
    await upload_secrets.flagged_stored(session, bundle_storage, entries, "ge-sk-")
    assert len(threads) == 12
    assert all(name.startswith("storage") for name in threads), threads


async def test_a_stored_file_the_store_lost_is_named_by_its_path(
    session, bundle_storage
) -> None:
    """The check says which file is missing, so a refusal can name it."""
    lost = LayerEntry("inputs/run.json", "sha256:" + "0" * 64, 3)

    with pytest.raises(
        FileNotFoundError, match=f"inputs/run.json: {lost.digest} is not in the"
    ):
        await upload_secrets.flagged_stored(session, bundle_storage, [lost], "ge-sk-")


async def test_a_verdict_holds_only_at_the_size_its_bytes_were_read_at(
    session, bundle_storage
) -> None:
    """A manifest declaring another size for known bytes is read, and the store's
    reader refuses it, however clean the bytes' recorded verdict is."""
    [clean] = await _stored(bundle_storage, {"run.json": b'{"run": 1}'})
    assert not await upload_secrets.flagged_stored(
        session, bundle_storage, [clean], "ge-sk-"
    )

    lying = LayerEntry("other.json", clean.digest, 1)
    with pytest.raises(CorruptObject):
        await upload_secrets.flagged_stored(session, bundle_storage, [lying], "ge-sk-")


async def test_verdicts_are_inserted_in_digest_order(
    session, bundle_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Folders sharing digests insert them in one order, so two folders never wait on
    each other in a cycle Postgres breaks by failing one."""
    from sqlalchemy.dialects import postgresql

    stored = await _stored(
        bundle_storage, {f"f{n}.txt": f"file {n}".encode() for n in range(6)}
    )
    entries = sorted(stored, key=lambda e: e.digest or "", reverse=True)
    inserted: list[str] = []
    original = session.execute

    async def spy(statement, *args, **kwargs):
        """Note the digests an insert writes, in its order, then run it."""
        if isinstance(statement, sa.Insert):
            params = statement.compile(dialect=postgresql.dialect()).params
            inserted.extend(
                next(
                    value
                    for value in params.values()
                    if isinstance(value, list) and value and isinstance(value[0], str)
                )
            )
        return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", spy)
    await upload_secrets.flagged_stored(session, bundle_storage, entries, "ge-sk-")
    assert inserted == sorted(e.digest for e in entries)
