"""Persistent output comments obey evidence ACLs and immutable artifact identity."""

import hashlib
from pathlib import Path

from test_trial_artifacts_api import (
    LEAKED,
    RUNNER,
    STRANGER,
    _run,
    _task,
    _write_output_archive,
    _write_output_file,
)

from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


async def test_comments_persist_and_never_move_to_other_bytes(
    client, session, users, tmp_path
):
    """Reloading preserves a comment while another digest receives none."""
    task = await _task(
        session, name="artifact-comments", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    directory = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = _write_output_file(directory)
    target = {
        "artifact_name": "artifacts/final.md",
        "artifact_sha256": hashlib.sha256(payload).hexdigest(),
    }
    response = await client.post(
        f"/trials/{trial.trial_id}/output-comments",
        json={**target, "body": f"Useful revision {LEAKED}"},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 201, response.text
    saved = response.json()
    assert saved["user_id"] == RUNNER
    assert saved["created_at"]
    assert LEAKED not in saved["body"]
    reloaded = await client.get(
        f"/trials/{trial.trial_id}/output-comments",
        params=target,
        headers=as_user(RUNNER),
    )
    assert reloaded.status_code == 200, reloaded.text
    assert reloaded.json() == [saved]
    different = await client.get(
        f"/trials/{trial.trial_id}/output-comments",
        params={**target, "artifact_sha256": "0" * 64},
        headers=as_user(RUNNER),
    )
    assert different.json() == []
    stale = await client.post(
        f"/trials/{trial.trial_id}/output-comments",
        json={**target, "artifact_sha256": "0" * 64, "body": "stale"},
        headers=as_user(RUNNER),
    )
    assert stale.status_code == 409


async def test_comments_reuse_evidence_acl_and_validate_change_ids(
    client, session, users, tmp_path
):
    """A stranger cannot read/write private feedback or invent a change ID."""
    task = await _task(session, name="comment-acl", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    directory = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = _write_output_file(directory)
    target = {
        "artifact_name": "artifacts/final.md",
        "artifact_sha256": hashlib.sha256(payload).hexdigest(),
    }
    for method in ("get", "post"):
        kwargs = (
            {"params": target}
            if method == "get"
            else {"json": {**target, "body": "private"}}
        )
        response = await getattr(client, method)(
            f"/trials/{trial.trial_id}/output-comments",
            headers=as_user(STRANGER),
            **kwargs,
        )
        assert response.status_code == 404, response.text
    invalid = await client.post(
        f"/trials/{trial.trial_id}/output-comments",
        json={**target, "body": "Unknown", "change_id": "invented"},
        headers=as_user(RUNNER),
    )
    assert invalid.status_code == 422


async def test_archive_digest_identifies_raw_bytes_while_preview_stays_scrubbed(
    client, session, users, tmp_path
):
    """Archive members and direct outputs expose the same immutable identity."""
    task = await _task(
        session, name="archive-comments", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    directory = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = _write_output_archive(directory)
    target = {
        "archive_name": "artifacts/tmp/apex_final.tar.gz",
        "artifact_name": "app/answer.md",
        "artifact_sha256": hashlib.sha256(payload).hexdigest(),
    }
    preview = await client.get(
        f"/trials/{trial.trial_id}/outputs/content",
        params={"archive": target["archive_name"], "member": target["artifact_name"]},
        headers=as_user(RUNNER),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["artifact_sha256"] == target["artifact_sha256"]
    assert LEAKED not in preview.json()["text"]
    response = await client.post(
        f"/trials/{trial.trial_id}/output-comments",
        json={**target, "body": "Archive review"},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 201, response.text
    loaded = await client.get(
        f"/trials/{trial.trial_id}/output-comments",
        params=target,
        headers=as_user(RUNNER),
    )
    assert loaded.json() == [response.json()]


async def test_truncated_output_cannot_receive_complete_review_comments(
    client, session, users, tmp_path, monkeypatch
):
    """The preview cap never turns an incomplete document into reviewable bytes."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_ARTIFACT_BYTES", 32)
    task = await _task(
        session, name="comment-truncated", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    directory = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = _write_output_file(
        directory, payload=b"<html><body>" + b"x" * 100 + b"</body></html>"
    )
    target = {
        "artifact_name": "artifacts/final.md",
        "artifact_sha256": hashlib.sha256(payload).hexdigest(),
    }
    response = await client.post(
        f"/trials/{trial.trial_id}/output-comments",
        json={**target, "body": "Incomplete"},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 409, response.text


async def test_per_change_comment_is_persisted_against_retained_change_manifest(
    client, session, users, tmp_path
):
    """A known stable change ID survives reload beside its original artifact digest."""
    import json

    from test_trial_artifacts_api import _private

    task = await _task(
        session, name="comment-change", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    directory = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = _write_output_file(
        directory, payload=b'<h1 id="lead">Clear introduction</h1>'
    )
    artifacts = directory / "artifacts"
    (artifacts / "final.md").rename(artifacts / "revised.html")
    changes = artifacts / "changes.json"
    changes.write_text(json.dumps({"changes": [{"id": "lead", "reason": "Clarity"}]}))
    _private(changes)
    manifest = artifacts / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "source": f"/logs/{name}",
                    "destination": f"artifacts/{name}",
                    "type": "file",
                    "status": "ok",
                    "service": None,
                }
                for name in ("revised.html", "changes.json")
            ]
        )
    )
    target = {
        "artifact_name": "artifacts/revised.html",
        "artifact_sha256": hashlib.sha256(payload).hexdigest(),
    }
    response = await client.post(
        f"/trials/{trial.trial_id}/output-comments",
        json={**target, "change_id": "lead", "body": "Clearer introduction"},
        headers=as_user(RUNNER),
    )
    assert response.status_code == 201, response.text
    loaded = await client.get(
        f"/trials/{trial.trial_id}/output-comments",
        params=target,
        headers=as_user(RUNNER),
    )
    assert loaded.json() == [response.json()]
    assert loaded.json()[0]["change_id"] == "lead"


def test_scrubbed_expansion_is_also_a_truncated_preview(monkeypatch):
    """A scrubber expansion cannot leave an incomplete HTML preview marked whole."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_ARTIFACT_BYTES", 32)
    monkeypatch.setattr(trial_artifacts, "scrub", lambda text: text + "x" * 100)
    text, truncated = trial_artifacts._scrubbed_output_head(b"<html>tiny</html>")
    assert truncated
    assert len(text.encode()) <= 32
