"""What bounds a task upload session: its file list's size, the caller's opens an hour
and upload slots, and staged files that go as soon as a session ends unfinished."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_upload_sessions import OTHER, OWNER, TOKEN, _files, _open, _send

import ge_api.services.upload_sessions as sessions
from ge_api.db.tables import UploadSession, UploadSessionFile
from ge_api.deps import target_slot, upload_slot
from ge_api.services.upload_sessions import staged_name
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role
from ge_core.secret_scan import MAX_ALLOW_GLOB_CHARS, MAX_ALLOW_GLOBS


def _staged(storage, session_id: str, targets: list) -> list[bool]:
    """Whether each target's staged file is still in the store."""
    held = []
    for target in targets:
        try:
            storage.open_staged(
                staged_name(UUID(session_id), target["ordinal"])
            ).stream.close()
        except FileNotFoundError:
            held.append(False)
        else:
            held.append(True)
    return held


async def test_a_cancelled_upload_takes_its_staged_files_with_it(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """Cancelling deletes what the session staged at once, not at the daily sweep,
    and leaves another open session's files alone."""
    root = write_bundle(tmp_path / "bundle")
    gone, kept = (await _open(client, root)).json(), (await _open(client, root)).json()
    gone_targets = await _send(client, root, gone["session_id"])
    kept_targets = await _send(client, root, kept["session_id"])
    before = _staged(bundle_storage, gone["session_id"], gone_targets)

    cancelled = await client.delete(
        f"/uploads/{gone['session_id']}", headers=as_user(OWNER)
    )

    assert cancelled.status_code == 204, cancelled.text
    assert before and all(before)
    assert not any(_staged(bundle_storage, gone["session_id"], gone_targets))
    assert all(_staged(bundle_storage, kept["session_id"], kept_targets))


async def test_a_refused_finalize_deletes_its_staged_files(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """A refusal ends the session for good, so the bytes it refused are deleted with
    it instead of waiting for the sweep."""
    root = write_bundle(tmp_path / "bundle")
    (root / "environment" / "fixture.py").write_text(f'KEY = "{TOKEN}"\n')
    session_id = (await _open(client, root)).json()["session_id"]
    targets = await _send(client, root, session_id)

    refused = await client.post(
        f"/uploads/{session_id}/finalize", headers=as_user(OWNER)
    )

    assert refused.status_code == 422, refused.text
    assert targets and not any(_staged(bundle_storage, session_id, targets))


async def test_an_idle_upload_a_new_one_replaces_loses_its_staged_files(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """A session that gives way at the cap ends as a cancelled one does: its staged
    files are deleted, and the session that stayed keeps its own."""
    root = write_bundle(tmp_path / "bundle")
    idle, busy = (await _open(client, root)).json(), (await _open(client, root)).json()
    idle_targets = await _send(client, root, idle["session_id"])
    busy_targets = await _send(client, root, busy["session_id"])
    await session.execute(
        sa.update(UploadSession)
        .where(UploadSession.session_id == UUID(idle["session_id"]))
        .values(last_active_at=sa.func.now() - sa.text("interval '11 minutes'"))
    )
    await session.commit()

    replacing = await _open(client, root)

    assert replacing.status_code == 201, replacing.text
    assert not any(_staged(bundle_storage, idle["session_id"], idle_targets))
    assert all(_staged(bundle_storage, busy["session_id"], busy_targets))


async def test_a_store_that_fails_to_clear_staged_files_fails_no_cancel(
    client, session, users, bundle_storage, tmp_path: Path, monkeypatch, caplog
) -> None:
    """Deleting staged files is best effort: a storage error is logged, the session
    still ends, and the files wait for the sweep."""
    root = write_bundle(tmp_path / "bundle")
    session_id = (await _open(client, root)).json()["session_id"]

    async def failing(prefix: str) -> None:
        """A store that cannot be reached."""
        raise OSError(f"storage is down for {prefix}")

    monkeypatch.setattr(bundle_storage, "clear_staged", failing)

    cancelled = await client.delete(f"/uploads/{session_id}", headers=as_user(OWNER))

    assert cancelled.status_code == 204, cancelled.text
    assert "for the staging sweep" in caplog.text
    assert await session.get(UploadSession, UUID(session_id)) is None


async def test_a_finalized_uploads_file_list_goes_with_the_owners_next_open(
    client, session, users, tmp_path: Path
) -> None:
    """A finalized session keeps its row and file list ten minutes, to answer a
    repeated finalize, and no longer: pushing over and over does not pile them up."""
    root = write_bundle(tmp_path / "bundle")
    old, recent = [(await _open(client, root)).json()["session_id"] for _ in range(2)]
    for session_id in (old, recent):
        await _send(client, root, session_id)
        done = await client.post(
            f"/uploads/{session_id}/finalize", headers=as_user(OWNER)
        )
        assert done.status_code in (200, 201), done.text
    await session.execute(
        sa.update(UploadSession)
        .where(UploadSession.session_id == UUID(old))
        .values(finalized_at=sa.func.now() - sa.text("interval '11 minutes'"))
    )
    await session.commit()

    opened = await _open(client, root)
    listed = dict(
        (
            await session.execute(
                sa.select(UploadSessionFile.session_id, sa.func.count()).group_by(
                    UploadSessionFile.session_id
                )
            )
        ).all()
    )
    again = await client.post(f"/uploads/{recent}/finalize", headers=as_user(OWNER))

    assert opened.status_code == 201, opened.text
    assert UUID(old) not in listed
    assert listed[UUID(recent)] == listed[UUID(opened.json()["session_id"])] > 0
    assert again.status_code == 200, again.text


async def test_a_repeated_finalize_answers_with_the_archive_this_session_sent(
    client, session, users, tmp_path: Path
) -> None:
    """Files that match a held task's content but not its modes index as that task
    with their own archive digest, and a repeated finalize gives that digest again."""
    root = write_bundle(tmp_path / "bundle")
    first_id = (await _open(client, root)).json()["session_id"]
    await _send(client, root, first_id)
    held = await client.post(f"/uploads/{first_id}/finalize", headers=as_user(OWNER))
    (root / "instruction.md").chmod(0o755)

    session_id = (await _open(client, root)).json()["session_id"]
    first, again = [
        await client.post(f"/uploads/{session_id}/finalize", headers=as_user(OWNER))
        for _ in range(2)
    ]

    assert held.status_code == 201, held.text
    assert (first.status_code, again.status_code) == (200, 200), first.text
    assert first.json()["task"]["task_id"] == held.json()["task"]["task_id"]
    assert first.json()["archive_digest"] != held.json()["archive_digest"]
    assert again.json()["archive_digest"] == first.json()["archive_digest"]
    assert again.json()["size_bytes"] == first.json()["size_bytes"] > 0


async def test_opens_with_a_file_to_send_are_capped_by_the_hour(
    client, session, users, tmp_path: Path, monkeypatch
) -> None:
    """Opening and cancelling over and over stops at the hourly cap (429 with the
    wait), for that user alone, and opens again once the hour has passed."""
    monkeypatch.setattr(sessions, "MAX_OPENS_PER_HOUR", 2)
    monkeypatch.setattr(sessions, "_opens", {})
    root = write_bundle(tmp_path / "bundle")
    for _ in range(2):
        opened = await _open(client, root)
        assert opened.status_code == 201, opened.text
        await client.delete(
            f"/uploads/{opened.json()['session_id']}", headers=as_user(OWNER)
        )

    capped = await _open(client, root)
    stranger = await _open(client, root, user=OTHER)
    started, count = sessions._opens[OWNER]
    sessions._opens[OWNER] = (started - 3600, count)
    later = await _open(client, root)

    assert capped.status_code == 429, capped.text
    assert "at most 2 uploads an hour" in capped.json()["detail"]
    assert 3500 < int(capped.headers["retry-after"]) <= 3601
    assert stranger.status_code == 201, stranger.text
    assert later.status_code == 201, later.text
    assert sessions._opens[OWNER][1] == 1


async def test_an_open_with_nothing_to_send_is_not_counted_in_the_hour(
    client, session, users, tmp_path: Path, monkeypatch
) -> None:
    """Pushing a task again unchanged signs no upload target, so it is free: only an
    open that needs a file counts, and one refused at the cap is not counted."""
    monkeypatch.setattr(sessions, "MAX_OPENS_PER_HOUR", 1)
    monkeypatch.setattr(sessions, "_opens", {})
    root = write_bundle(tmp_path / "bundle")
    first = await _open(client, root)
    await _send(client, root, first.json()["session_id"])
    done = await client.post(
        f"/uploads/{first.json()['session_id']}/finalize", headers=as_user(OWNER)
    )

    unchanged = [await _open(client, root) for _ in range(2)]
    (root / "instruction.md").write_text("A new instruction.\n")
    changed = await _open(client, root)

    assert done.status_code == 201, done.text
    assert [opened.status_code for opened in unchanged] == [201, 201]
    assert [opened.json()["needed_count"] for opened in unchanged] == [0, 0]
    assert changed.status_code == 429, changed.text
    assert sessions._opens[OWNER][1] == 1


async def test_opening_an_upload_holds_one_of_the_callers_upload_slots(
    client, session, users, tmp_path: Path
) -> None:
    """A file list is admitted as every upload is: with the caller's two slots held,
    an open is refused before its list is read, and admitted once one is free."""
    root = write_bundle(tmp_path / "bundle")
    caller = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    held = [upload_slot(caller), upload_slot(caller)]
    for slot in held:
        await anext(slot)

    refused = await client.post(
        "/uploads", json={"files": "not a list"}, headers=as_user(OWNER)
    )
    await held[0].aclose()
    admitted = await _open(client, root)
    await held[1].aclose()

    assert refused.status_code == 429, refused.text
    assert "uploads at once" in refused.json()["detail"]
    assert admitted.status_code == 201, admitted.text


async def test_reading_targets_holds_one_of_the_callers_target_slots(
    client, session, users, tmp_path: Path
) -> None:
    """With the caller's two target slots held a read is refused (429); it is admitted
    once one is free."""
    opened = await _open(client, write_bundle(tmp_path / "bundle"))
    path = f"/uploads/{opened.json()['session_id']}/targets"
    caller = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    held = [target_slot(caller), target_slot(caller)]
    for slot in held:
        await anext(slot)

    refused = await client.get(path, headers=as_user(OWNER))
    await held[0].aclose()
    admitted = await client.get(path, headers=as_user(OWNER))
    await held[1].aclose()

    assert refused.status_code == 429, refused.text
    assert "target reads at once" in refused.json()["detail"]
    assert admitted.status_code == 200, admitted.text


async def test_target_urls_are_signed_after_the_session_row_is_released(
    client, session, users, bundle_storage, monkeypatch, tmp_path: Path
) -> None:
    """Signing is a call to IAM per file; it happens with no transaction open, so the
    row lock a read takes is not held across it and other reads do not queue on it."""
    opened = await _open(client, write_bundle(tmp_path / "bundle"))
    open_while_signing: list[bool] = []
    upload_url = bundle_storage.upload_url

    async def signing(name: str, *, size: int, **kwargs):
        """Note whether the request's transaction is still open, then sign."""
        open_while_signing.append(session.in_transaction())
        return await upload_url(name, size=size, **kwargs)

    monkeypatch.setattr(bundle_storage, "upload_url", signing)

    page = await client.get(
        f"/uploads/{opened.json()['session_id']}/targets", headers=as_user(OWNER)
    )

    assert page.status_code == 200, page.text
    assert open_while_signing and not any(open_while_signing)


@pytest.mark.parametrize(
    "allow",
    [["*"] * (MAX_ALLOW_GLOBS + 1), ["a" * (MAX_ALLOW_GLOB_CHARS + 1)]],
    ids=["too-many", "too-long"],
)
async def test_allow_globs_past_their_limits_are_refused_by_the_request_model(
    client, session, users, tmp_path: Path, allow
) -> None:
    """The limits on `allow` globs are the request model's, so a list past them is
    refused as it is decoded; one at the limits opens."""
    files = _files(write_bundle(tmp_path / "bundle"))
    at_limit = ["a" * MAX_ALLOW_GLOB_CHARS] * MAX_ALLOW_GLOBS

    refused = await client.post(
        "/uploads", json={"files": files, "allow": allow}, headers=as_user(OWNER)
    )
    opened = await client.post(
        "/uploads", json={"files": files, "allow": at_limit}, headers=as_user(OWNER)
    )

    assert refused.status_code == 422, refused.text
    assert [error["loc"][:2] for error in refused.json()["detail"]] == [
        ["body", "allow"]
    ]
    assert opened.status_code == 201, opened.text
