"""Task uploads straight to storage: a file list, the missing files, a finalize that
verifies, checks for credentials and indexes exactly as `POST /bundles` does."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Task, UploadSession
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, write_bundle

OWNER = "dev-contributor"
OTHER = "dev-reviewer"
#: A GitHub token shape from the platform's sensitive-shape registry.
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2


def _files(root: Path) -> list[dict]:
    """The task's files as `se push` lists them: path, sha256, size and mode."""
    listed = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        data = path.read_bytes()
        listed.append(
            {
                "path": path.relative_to(root).as_posix(),
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "executable": bool(os.stat(path).st_mode & 0o111),
            }
        )
    return listed


async def _open(client, root: Path, *, user: str = OWNER, **extra):
    """POST the task's file list."""
    return await client.post(
        "/uploads",
        json={"task": "acme/widget", "files": _files(root), **extra},
        headers=as_user(user),
    )


async def _send(client, root: Path, session_id: str, *, user: str = OWNER) -> list:
    """PUT every needed file to its target, as the CLI does on a local store."""
    targets, start = [], 0
    while start is not None:
        page = await client.get(
            f"/uploads/{session_id}/targets",
            params={"start": start},
            headers=as_user(user),
        )
        assert page.status_code == 200, page.text
        targets += page.json()["items"]
        start = page.json()["next_start"]
    for target in targets:
        assert target["protocol"] == "put"
        sent = await client.put(
            target["url"],
            content=(root / target["path"]).read_bytes(),
            headers=as_user(user),
        )
        assert sent.status_code == 204, sent.text
    return targets


async def _push(client, root: Path, *, user: str = OWNER, **extra):
    """Open, send and finalize; returns the finalize response."""
    opened = await _open(client, root, user=user, **extra)
    assert opened.status_code == 201, opened.text
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id, user=user)
    return await client.post(f"/uploads/{session_id}/finalize", headers=as_user(user))


async def test_a_session_upload_indexes_the_task_post_bundles_would(
    client, session, users, tmp_path: Path
) -> None:
    """The same files give the same task either way: the bundle route first creates
    it, and the session route then finds it (200, created false)."""
    root = write_bundle(tmp_path / "bundle")
    other = write_bundle(tmp_path / "fresh", name="acme/fresh")

    fresh = await _push(client, other)
    bundled = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(OWNER),
    )
    again = await _push(client, root)

    assert fresh.status_code == 201, fresh.text
    assert fresh.json()["task"]["visibility"] == bundled.json()["task"]["visibility"]
    assert bundled.status_code == 201, bundled.text
    assert again.status_code == 200, again.text
    assert again.json()["task"]["task_id"] == bundled.json()["task"]["task_id"]
    assert again.json()["archive_digest"] == bundled.json()["archive_digest"]


async def test_a_repush_sends_only_the_changed_file(
    client, session, users, tmp_path: Path
) -> None:
    """Files the caller's own last version holds are skipped; a changed one is sent."""
    root = write_bundle(tmp_path / "bundle")
    first = await _push(client, root)
    assert first.status_code == 201, first.text
    (root / "instruction.md").write_text("A new instruction.\n")

    opened = await _open(client, root)
    targets = await _send(client, root, opened.json()["session_id"])
    done = await client.post(
        f"/uploads/{opened.json()['session_id']}/finalize", headers=as_user(OWNER)
    )

    assert opened.json()["needed_count"] == 1
    assert [target["path"] for target in targets] == ["instruction.md"]
    assert done.status_code == 201, done.text
    assert done.json()["task"]["version"] == first.json()["task"]["version"] + 1


async def test_another_users_files_are_never_skipped(
    client, session, users, tmp_path: Path
) -> None:
    """Skips come only from the caller's own versions, so a session never says
    whether a file exists in someone else's task."""
    root = write_bundle(tmp_path / "bundle")
    assert (await _push(client, root, user=OTHER)).status_code == 201

    opened = await _open(client, root)

    assert opened.json()["needed_count"] == opened.json()["file_count"]


async def test_bytes_that_differ_from_the_list_are_refused_and_nothing_indexed(
    client, session, users, tmp_path: Path
) -> None:
    """A listed digest the uploaded bytes do not hash to is refused at finalize."""
    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    page = await client.get(f"/uploads/{session_id}/targets", headers=as_user(OWNER))
    for target in page.json()["items"]:
        data = (root / target["path"]).read_bytes()
        if target["path"] == "instruction.md":
            data = b"x" * target["size"]
        await client.put(target["url"], content=data, headers=as_user(OWNER))

    done = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    assert done.status_code == 422, done.text
    assert (
        "instruction.md: the uploaded bytes are not the listed"
        in (done.json()["detail"])
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_a_file_never_sent_is_refused(
    client, session, users, tmp_path: Path
) -> None:
    """Finalize before every needed file arrived names the missing one."""
    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)

    done = await client.post(
        f"/uploads/{opened.json()['session_id']}/finalize", headers=as_user(OWNER)
    )

    assert done.status_code == 422, done.text
    assert "was not uploaded" in done.json()["detail"]


async def test_a_credential_refuses_finalize_unless_allowed(
    client, session, users, tmp_path: Path
) -> None:
    """The server's credential check runs on the uploaded bytes, `allow` included."""
    root = write_bundle(tmp_path / "bundle")
    (root / "environment" / "fixture.py").write_text(f'KEY = "{TOKEN}"\n')

    refused = await _push(client, root)
    allowed = await _push(client, root, allow=["environment/fixture.py"])

    assert refused.status_code == 422, refused.text
    assert (
        "environment/fixture.py: looks like a credential" in (refused.json()["detail"])
    )
    assert allowed.status_code == 201, allowed.text


async def test_a_wrong_sized_put_is_refused(
    client, session, users, tmp_path: Path
) -> None:
    """A PUT body longer or shorter than the listed size stages nothing."""
    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)
    page = await client.get(
        f"/uploads/{opened.json()['session_id']}/targets", headers=as_user(OWNER)
    )
    target = page.json()["items"][0]
    data = (root / target["path"]).read_bytes()

    long = await client.put(target["url"], content=data + b"!", headers=as_user(OWNER))
    short = await client.put(target["url"], content=data[:-1], headers=as_user(OWNER))

    assert long.status_code == 422 and "declared" in long.json()["detail"]
    assert short.status_code == 422 and "declared" in short.json()["detail"]


async def test_a_second_finalize_answers_with_the_same_task(
    client, session, users, tmp_path: Path
) -> None:
    """A client retrying a finalize whose answer it lost gets the task again (200)."""
    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id)

    first = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))
    second = await client.post(
        f"/uploads/{session_id}/finalize", headers=as_user(OWNER)
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 200, second.text
    assert second.json()["task"]["task_id"] == first.json()["task"]["task_id"]
    assert second.json()["size_bytes"] == first.json()["size_bytes"] > 0


async def test_sessions_are_capped_owned_and_listed_files_checked(
    client, session, users, tmp_path: Path
) -> None:
    """Two open sessions per user: a third is refused while both are active and
    replaces one idle ten minutes; a stranger's is not found; bad lists are refused."""
    root = write_bundle(tmp_path / "bundle")
    first, second = await _open(client, root), await _open(client, root)
    busy = await _open(client, root)
    await session.execute(
        sa.update(UploadSession)
        .where(UploadSession.session_id == UUID(first.json()["session_id"]))
        .values(last_active_at=sa.func.now() - sa.text("interval '11 minutes'"))
    )
    await session.commit()
    third = await _open(client, root)
    replaced, kept = [
        await client.get(
            f"/uploads/{opened.json()['session_id']}/targets", headers=as_user(OWNER)
        )
        for opened in (first, second)
    ]
    stranger = await client.get(
        f"/uploads/{second.json()['session_id']}/targets", headers=as_user(OTHER)
    )
    far = [
        await client.get(
            f"/uploads/{second.json()['session_id']}/targets",
            params={"start": 2**40},
            headers=as_user(OWNER),
        ),
        await client.put(
            f"/uploads/{second.json()['session_id']}/files/{2**40}",
            content=b"x",
            headers=as_user(OWNER),
        ),
    ]
    files = _files(root)
    unsafe = await client.post(
        "/uploads",
        json={"files": [*files, {**files[0], "path": "../escape"}]},
        headers=as_user(OTHER),
    )
    rootless = await client.post(
        "/uploads",
        json={"files": [f for f in files if f["path"] != "task.toml"]},
        headers=as_user(OTHER),
    )

    assert (first.status_code, second.status_code) == (201, 201)
    assert busy.status_code == 429, busy.text
    assert "active in the last 10 minutes" in busy.json()["detail"]
    assert third.status_code == 201, third.text
    assert (replaced.status_code, kept.status_code) == (404, 200)
    assert stranger.status_code == 404
    # An index past any file is a validation error, never a driver overflow.
    assert [response.status_code for response in far] == [422, 422]
    assert unsafe.status_code == 422 and "unsafe path" in unsafe.json()["detail"]
    assert rootless.status_code == 422 and "no task.toml" in rootless.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(UploadSession)
            .where(UploadSession.owner_id == OTHER)
        )
        == 0
    )


async def test_a_session_repush_moves_the_pushers_benchmark_to_the_new_version(
    client, session, users, tmp_path: Path
) -> None:
    """As `POST /bundles` does: a re-push through a session repoints the pusher's live
    benchmark holding the old version."""
    root = write_bundle(tmp_path / "bundle")
    first = (await _push(client, root)).json()["task"]
    created = await client.post(
        "/custom-benchmarks",
        json={
            "name": "follows",
            "domain_keys": ["software_computing"],
            "capability_keys": ["coding_software_maintenance"],
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    benchmark = created.json()["benchmark_id"]
    appended = await client.post(
        f"/custom-benchmarks/{benchmark}/tasks/append",
        json={"tasks": [{"task_id": first["task_id"], "digest": first["digest"]}]},
        headers=as_user(OWNER),
    )
    assert appended.status_code == 200, appended.text
    (root / "instruction.md").write_text("Do the thing, carefully.\n")

    second = (await _push(client, root)).json()["task"]

    page = await client.get(
        f"/custom-benchmarks/{benchmark}/tasks", headers=as_user(OWNER)
    )
    assert second["version"] == first["version"] + 1
    assert [item["task"]["task_id"] for item in page.json()["items"]] == [
        second["task_id"]
    ]


async def test_one_callers_concurrent_opens_stay_under_the_cap(
    isolated_engine, tmp_path: Path
) -> None:
    """An open waits on the caller's user row, so it counts what an open in another
    API process has just committed and the cap holds."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.schemas import UploadSessionCreate
    from ge_api.services.upload_sessions import (
        MAX_OPEN_SESSIONS,
        UploadSessionLimit,
        open_session,
    )
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.ports.identity import Principal, Role

    caller = Principal(user_id="lock-opener", role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    body = UploadSessionCreate(files=_files(write_bundle(tmp_path / "bundle")))
    storage = LocalFileStorage(tmp_path / "cas")
    async with factory() as seed:
        seed.add(User(user_id=caller.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        for _ in range(MAX_OPEN_SESSIONS - 1):
            await open_session(seed, storage, caller, body)
        await seed.commit()

    async with factory() as holder, factory() as opener:
        # Another process's open, mid-flight: it holds the row and has inserted.
        await holder.execute(
            sa.select(User.user_id)
            .where(User.user_id == caller.user_id)
            .with_for_update(key_share=True)
        )
        holder.add(
            UploadSession(
                owner_id=caller.user_id,
                allow=[],
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await holder.flush()
        waiting = asyncio.ensure_future(open_session(opener, storage, caller, body))
        done, _ = await asyncio.wait({waiting}, timeout=0.5)
        assert not done
        await holder.commit()
        # Both open sessions are fresh, so the one that waited is refused at the cap.
        with pytest.raises(UploadSessionLimit):
            await asyncio.wait_for(waiting, timeout=10)

    async with factory() as check:
        held = await check.scalar(
            sa.select(sa.func.count())
            .select_from(UploadSession)
            .where(UploadSession.owner_id == caller.user_id)
        )
    assert held == MAX_OPEN_SESSIONS


async def test_reading_targets_or_sending_a_file_keeps_a_session_from_being_replaced(
    client, session, users, tmp_path: Path
) -> None:
    """Activity is the client reading its targets or sending a file through the API:
    each moves the session's last-active time, which the cap's idle rule reads."""
    root = write_bundle(tmp_path / "bundle")
    session_id = UUID((await _open(client, root)).json()["session_id"])

    async def age() -> None:
        """Set the session's last activity eleven minutes back."""
        await session.execute(
            sa.update(UploadSession)
            .where(UploadSession.session_id == session_id)
            .values(last_active_at=sa.func.now() - sa.text("interval '11 minutes'"))
        )
        await session.commit()

    async def idle() -> bool:
        """Whether the session has been inactive past the idle limit."""
        session.expire_all()
        return bool(
            await session.scalar(
                sa.select(
                    UploadSession.last_active_at
                    < sa.func.now() - sa.text("interval '10 minutes'")
                ).where(UploadSession.session_id == session_id)
            )
        )

    await age()
    aged = await idle()
    page = await client.get(f"/uploads/{session_id}/targets", headers=as_user(OWNER))
    after_targets = await idle()
    await age()
    target = page.json()["items"][0]
    sent = await client.put(
        target["url"],
        content=(root / target["path"]).read_bytes(),
        headers=as_user(OWNER),
    )
    after_put = await idle()

    assert sent.status_code == 204, sent.text
    assert (aged, after_targets, after_put) == (True, False, False)


async def test_a_refused_finalize_closes_the_session(
    client, session, users, tmp_path: Path
) -> None:
    """Bytes the platform refuses are refused for good, so the session ends with the
    refusal and its slot is free at once, not when it would have expired."""
    root = write_bundle(tmp_path / "bundle")
    (root / "environment" / "fixture.py").write_text(f'KEY = "{TOKEN}"\n')
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id)

    refused = await client.post(
        f"/uploads/{session_id}/finalize", headers=as_user(OWNER)
    )
    again = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    assert refused.status_code == 422, refused.text
    assert again.status_code == 404, again.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(UploadSession)) == 0
    )


async def test_an_open_upload_is_cancelled_by_its_owner_alone(
    client, session, users, tmp_path: Path
) -> None:
    """`DELETE /uploads/{id}` ends the caller's open session and frees its slot; a
    stranger's, a repeated or a finalized one reads as not found."""
    root = write_bundle(tmp_path / "bundle")
    first, second = await _open(client, root), await _open(client, root)
    first_id = first.json()["session_id"]

    stranger = await client.delete(f"/uploads/{first_id}", headers=as_user(OTHER))
    cancelled = await client.delete(f"/uploads/{first_id}", headers=as_user(OWNER))
    repeated = await client.delete(f"/uploads/{first_id}", headers=as_user(OWNER))
    reopened = await _open(client, root)
    second_id = second.json()["session_id"]
    await _send(client, root, second_id)
    done = await client.post(f"/uploads/{second_id}/finalize", headers=as_user(OWNER))
    finalized = await client.delete(f"/uploads/{second_id}", headers=as_user(OWNER))

    assert (stranger.status_code, cancelled.status_code) == (404, 204)
    assert repeated.status_code == 404
    assert reopened.status_code == 201, reopened.text
    assert done.status_code == 201, done.text
    assert finalized.status_code == 404


async def test_a_file_rewritten_while_finalize_checks_it_is_never_published(
    client, session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """The client can still write a staged file after finalize read it back, so only
    the version read is published: a swap is refused and the digest holds nothing."""
    import io

    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    targets = await _send(client, root, session_id)
    victim = next(t for t in targets if t["path"] == "instruction.md")
    digest = next(f["digest"] for f in _files(root) if f["path"] == victim["path"])
    name = f"{UUID(session_id).hex}-{victim['ordinal']}"
    publish = bundle_storage.publish_staged

    async def swapped(staged: str, **kwargs):
        """Rewrite the file the moment before it is published, as a racing client."""
        if staged == name:
            await bundle_storage.put_staged(
                name, io.BytesIO(b"x" * victim["size"]), size=victim["size"]
            )
        return await publish(staged, **kwargs)

    monkeypatch.setattr(bundle_storage, "publish_staged", swapped)
    done = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    assert done.status_code == 422, done.text
    assert (
        "instruction.md: the upload changed while it was being checked"
        in (done.json()["detail"])
    )
    assert not await bundle_storage.exists(digest)
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_a_finalize_that_failed_partway_runs_again_and_then_drops_its_copies(
    client, session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Staged copies stay until the task is indexed, so a finalize the store failed
    after some files were published finds them again; a finished one leaves none."""
    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id)
    publish = bundle_storage.publish_staged
    calls = []

    async def failing_once(staged: str, **kwargs):
        """Publish, but fail the second file's publish the first time round."""
        calls.append(staged)
        if len(calls) == 2:
            raise ConnectionError("storage is briefly away")
        return await publish(staged, **kwargs)

    monkeypatch.setattr(bundle_storage, "publish_staged", failing_once)
    with pytest.raises(ConnectionError):
        await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))
    await session.rollback()
    again = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    assert again.status_code == 201, again.text
    staged = [p.name for p in bundle_storage._root.glob("tmp/upload-*")]
    assert staged == []


async def test_a_skipped_file_gone_from_storage_is_refused_not_an_error(
    client, session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """A store that reads lazily finds a missing object at the first read, after it
    was opened; finalize answers with the file's name and why."""
    root = write_bundle(tmp_path / "bundle")
    first = await _push(client, root)
    (root / "instruction.md").write_text("A new instruction.\n")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id)

    class Lazy:
        """A reader whose object turns out to be missing when first read."""

        def __enter__(self):
            """Enter as an open stream does."""
            return self

        def __exit__(self, *exc) -> None:
            """Close nothing."""
            return None

        def read(self, size: int = -1) -> bytes:
            """Fail as a ranged read of a missing object does."""
            raise FileNotFoundError("no object")

    monkeypatch.setattr(bundle_storage, "open_reader", lambda *a, **k: Lazy())
    done = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    assert first.status_code == 201 and opened.json()["needed_count"] == 1
    assert done.status_code == 422, done.text
    assert (
        "kept from your earlier version is missing from storage"
        in (done.json()["detail"])
    )


async def test_one_target_can_be_read_alone(
    client, session, users, tmp_path: Path
) -> None:
    """A client mid-upload reads a single target, which is cheap to sign and counts
    as activity; the page still says where the next one starts."""
    root = write_bundle(tmp_path / "bundle")
    session_id = (await _open(client, root)).json()["session_id"]

    one = await client.get(
        f"/uploads/{session_id}/targets",
        params={"start": 1, "limit": 1},
        headers=as_user(OWNER),
    )
    none = await client.get(
        f"/uploads/{session_id}/targets",
        params={"limit": 0},
        headers=as_user(OWNER),
    )

    assert one.status_code == 200, one.text
    assert [item["ordinal"] for item in one.json()["items"]] == [1]
    assert one.json()["next_start"] == 2
    assert none.status_code == 422


def test_the_upload_routes_document_their_answers_under_their_own_names(
    api_app,
) -> None:
    """Each route's refusals are in its OpenAPI entry, and no operation id is one
    another route already has, which a generated client would silently merge."""
    paths = api_app.openapi()["paths"]
    operations = [
        operation["operationId"]
        for path in paths.values()
        for operation in path.values()
    ]
    finalize = paths["/uploads/{session_id}/finalize"]["post"]["responses"]

    assert len(operations) == len(set(operations))
    assert {"200", "201", "404", "409", "422", "429"} <= set(finalize)
    assert "429" in paths["/uploads"]["post"]["responses"]
    assert "404" in paths["/uploads/{session_id}"]["delete"]["responses"]


def test_the_upload_open_refusal_names_no_hourly_limit(api_app) -> None:
    """The open's 429 names only the limits still in force, so generated API docs
    advertise no hourly cap."""
    refusal = api_app.openapi()["paths"]["/uploads"]["post"]["responses"]["429"]

    assert "hour" not in refusal["description"]


async def test_an_idle_looking_session_a_finalize_holds_is_not_replaced(
    isolated_engine, tmp_path: Path
) -> None:
    """A long finalize sends the API nothing for minutes yet holds its session's row;
    an open at the cap takes that as in use and answers at once, without waiting."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.schemas import UploadSessionCreate
    from ge_api.services.upload_sessions import (
        MAX_OPEN_SESSIONS,
        UploadSessionLimit,
        open_session,
    )
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.ports.identity import Principal, Role

    caller = Principal(user_id="finalizing", role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    body = UploadSessionCreate(files=_files(write_bundle(tmp_path / "bundle")))
    storage = LocalFileStorage(tmp_path / "cas")
    async with factory() as seed:
        seed.add(User(user_id=caller.user_id, role=Role.CONTRIBUTOR, display_name="F"))
        await seed.flush()
        for _ in range(MAX_OPEN_SESSIONS):
            await open_session(seed, storage, caller, body)
        await seed.execute(
            sa.update(UploadSession).values(
                last_active_at=datetime.now(UTC) - timedelta(minutes=11)
            )
        )
        await seed.commit()

    mine = UploadSession.owner_id == caller.user_id
    async with factory() as finalizing, factory() as opener:
        await finalizing.execute(sa.select(UploadSession).where(mine).with_for_update())
        with pytest.raises(UploadSessionLimit):
            await asyncio.wait_for(
                open_session(opener, storage, caller, body), timeout=5
            )
        await opener.rollback()
        await finalizing.rollback()
        # With the rows free again, both are simply idle and one gives way.
        await open_session(opener, storage, caller, body)

    async with factory() as check:
        held = await check.scalar(
            sa.select(sa.func.count()).select_from(UploadSession).where(mine)
        )
    assert held == MAX_OPEN_SESSIONS


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda files: [*files, files[0]], "names a path twice"),
        (
            lambda files: [*files, {**files[0], "path": "task.toml/inner"}],
            "is nested below a file",
        ),
        (lambda files: [*files, {**files[0], "path": "/etc/passwd"}], "unsafe path"),
        (lambda files: [*files, {**files[0], "path": "a\\b"}], "unsafe path"),
        (lambda files: [*files, {**files[0], "path": "."}], "unsafe path"),
        (lambda files: [*files, {**files[0], "path": "a/./b"}], "unsafe path"),
        (lambda files: [*files, {**files[0], "path": "a\x00b"}], "unsafe path"),
        (lambda files: [*files, {**files[0], "path": "x" * 4097}], None),
    ],
)
async def test_a_file_list_a_tar_could_not_hold_is_refused_at_open(
    client, session, users, tmp_path: Path, change, reason
) -> None:
    """The list is held to the path rules a packed bundle's members are: each bad
    list is refused before anything is recorded or sent."""
    files = change(_files(write_bundle(tmp_path / "bundle")))

    refused = await client.post(
        "/uploads", json={"files": files}, headers=as_user(OWNER)
    )

    assert refused.status_code == 422, refused.text
    if reason is not None:
        assert reason in refused.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(UploadSession)) == 0
    )


@pytest.mark.parametrize(
    ("cap", "reason"),
    [
        ("MAX_BUNDLE_ENTRIES", "more than 2 entries"),
        ("MAX_BUNDLE_DECOMPRESSED_BYTES", "unpacks past 2 bytes"),
        ("MAX_TREE_ENTRIES", "more than 2 entries with its folders"),
    ],
)
async def test_a_file_list_past_a_bundle_cap_is_refused_at_open(
    client, session, users, tmp_path: Path, monkeypatch, cap, reason
) -> None:
    """The counts and sizes a packed bundle is held to bound the list too."""
    import ge_api.services.upload_sessions as sessions

    monkeypatch.setattr(sessions, cap, 2)
    files = _files(write_bundle(tmp_path / "bundle"))

    refused = await client.post(
        "/uploads", json={"files": files}, headers=as_user(OWNER)
    )

    assert refused.status_code == 422, refused.text
    assert reason in refused.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(UploadSession)) == 0
    )


async def test_a_skipped_file_deleted_from_storage_is_named_as_missing(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """A file the caller was told to skip, whose stored copy has gone, is refused as
    missing from storage, never as a file the caller failed to upload."""
    root = write_bundle(tmp_path / "bundle")
    first = await _push(client, root)
    kept = next(f for f in _files(root) if f["path"] == "environment/Dockerfile")
    (root / "instruction.md").write_text("A new instruction.\n")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id)
    await bundle_storage.delete(kept["digest"])

    done = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    assert first.status_code == 201
    assert done.status_code == 422, done.text
    assert (
        "environment/Dockerfile: the copy kept from your earlier version"
        in (done.json()["detail"])
    )


async def test_small_files_are_read_back_together_and_a_large_one_alone(
    client, session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Waits on storage overlap for small files, so a task of many files finalizes
    sooner; a file past the small size streams by itself, and both paths check bytes."""
    import threading
    import time

    import ge_api.services.upload_sessions as sessions

    opening = threading.Lock()
    active, peaks = [0], [0]
    real = bundle_storage.open_staged

    def counted(name: str):
        """Open the staged file slowly, recording how many opens overlap."""
        with opening:
            active[0] += 1
            peaks[-1] = max(peaks[-1], active[0])
        time.sleep(0.05)
        try:
            return real(name)
        finally:
            with opening:
                active[0] -= 1

    monkeypatch.setattr(bundle_storage, "open_staged", counted)
    root = write_bundle(tmp_path / "bundle")
    together = await _push(client, root)
    peaks.append(0)
    monkeypatch.setattr(sessions, "_SMALL_FILE_BYTES", 0)
    alone = await _push(client, root, user=OTHER)
    # The streamed path checks bytes too: a changed file sent as other bytes is refused.
    (root / "instruction.md").write_text("Changed.\n")
    bad = await _open(client, root)
    bad_id = bad.json()["session_id"]
    page = await client.get(f"/uploads/{bad_id}/targets", headers=as_user(OWNER))
    for target in page.json()["items"]:
        await client.put(
            target["url"], content=b"y" * target["size"], headers=as_user(OWNER)
        )
    refused = await client.post(f"/uploads/{bad_id}/finalize", headers=as_user(OWNER))

    assert together.status_code == 201, together.text
    # The same bytes from another user are the same task again (200), read back first.
    assert alone.status_code == 200, alone.text
    assert peaks[0] > 1 and peaks[1] == 1
    assert (
        refused.status_code == 422 and "are not the listed" in refused.json()["detail"]
    )


async def test_a_file_put_is_refused_where_it_has_no_place(
    client, session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """The API takes a file only for the caller's own open session, for a file it
    needs, and only on a store that signs no upload URL."""
    root = write_bundle(tmp_path / "bundle")
    first = await _push(client, root)
    (root / "instruction.md").write_text("A new instruction.\n")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    targets = await _send(client, root, session_id)
    needed = targets[0]["ordinal"]
    skipped = next(n for n in range(len(_files(root))) if n != needed)

    async def put(ordinal: int, user: str = OWNER):
        """PUT one byte as *user* to the session's file *ordinal*."""
        return await client.put(
            f"/uploads/{session_id}/files/{ordinal}",
            content=b"x",
            headers=as_user(user),
        )

    stranger = await put(needed, OTHER)
    unneeded = await put(skipped)

    async def signed(name: str, *, size: int, expires_seconds: int = 900) -> str:
        """Sign as GCS does, so the store takes the bytes itself."""
        return f"https://storage.test/{name}"

    monkeypatch.setattr(bundle_storage, "upload_url", signed)
    signing = await put(needed)
    monkeypatch.undo()
    done = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))
    finalized = await put(needed)

    assert first.status_code == 201 and len(targets) == 1
    assert (stranger.status_code, unneeded.status_code) == (404, 404)
    assert signing.status_code == 422 and "signed URL" in signing.json()["detail"]
    assert done.status_code == 201, done.text
    assert finalized.status_code == 404


async def test_a_finalized_upload_signs_no_more_targets(
    client, session, users, tmp_path: Path
) -> None:
    """Once a session is finalized nothing more can be sent for it, so its targets
    read as not found, as its file PUT and its cancel do."""
    root = write_bundle(tmp_path / "bundle")
    opened = await _open(client, root)
    session_id = opened.json()["session_id"]
    await _send(client, root, session_id)
    before = await client.get(f"/uploads/{session_id}/targets", headers=as_user(OWNER))
    done = await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))

    after = await client.get(f"/uploads/{session_id}/targets", headers=as_user(OWNER))

    assert (before.status_code, done.status_code) == (200, 201)
    assert after.status_code == 404, after.text


async def test_a_file_still_arriving_through_the_api_keeps_its_session_active(
    client, session, users, tmp_path: Path, monkeypatch
) -> None:
    """A file sent through the API can take longer than the idle limit; its session's
    activity moves while the bytes arrive, so an open at the cap does not replace it."""
    from datetime import timedelta

    import ge_api.services.upload_sessions as sessions

    monkeypatch.setattr(sessions, "ACTIVITY_REFRESH", timedelta(0))
    root = write_bundle(tmp_path / "bundle")
    session_id = UUID((await _open(client, root)).json()["session_id"])
    page = await client.get(f"/uploads/{session_id}/targets", headers=as_user(OWNER))
    target = page.json()["items"][0]
    data = (root / target["path"]).read_bytes()

    async def slowly():
        """The file in two parts, the session aged past the idle limit in between."""
        yield data[:1]
        await session.execute(
            sa.update(UploadSession)
            .where(UploadSession.session_id == session_id)
            .values(last_active_at=sa.func.now() - sa.text("interval '11 minutes'"))
        )
        await session.commit()
        yield data[1:]

    sent = await client.put(
        target["url"],
        content=slowly(),
        headers={**as_user(OWNER), "content-length": str(len(data))},
    )
    session.expire_all()
    idle = await session.scalar(
        sa.select(
            UploadSession.last_active_at
            < sa.func.now() - sa.text("interval '10 minutes'")
        ).where(UploadSession.session_id == session_id)
    )

    assert sent.status_code == 204, sent.text
    assert idle is False


async def test_a_path_that_is_not_unicode_text_is_refused_by_the_request_model(
    client, session, users, tmp_path: Path
) -> None:
    """A JSON-escaped lone surrogate is no string to the request model (422), so the
    path checks, which encode a path, never see one."""
    import json

    files = _files(write_bundle(tmp_path / "bundle"))
    body = json.dumps({"files": [*files, {**files[0], "path": "LONE"}]})

    refused = await client.post(
        "/uploads",
        content=body.replace("LONE", "a\\ud800b"),
        headers={**as_user(OWNER), "content-type": "application/json"},
    )

    assert refused.status_code == 422, refused.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(UploadSession)) == 0
    )
