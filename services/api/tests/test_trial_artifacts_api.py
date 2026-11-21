"""137.5: a trial's traces are listed and served, bounded and scrubbed.

Three axes, because each one has already failed somewhere in this repo:

1. **What is listed** -- only files Harbor actually wrote, whatever the grading
   outcome. An ungraded trial with no `verifier/reward-details.json` still has
   an agent transcript, and the principal's requirement is exactly that case:
   "even if it doesnt grade it should show the trajectory if it completed".
2. **Who may read** -- own always, public-task always, nothing private at
   any status (rulings 7 and 13-14). The negative direction is
   tested too: a stranger reading a *running* run on a private task is the
   case the widening must not swallow.
3. **What comes back** -- every byte through `ge_core.scrubber.scrub`, a name
   outside the closed catalog refused before it reaches the filesystem, and a
   symlinked trace refused rather than followed.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.services.trial_artifacts import (
    _DOWNLOAD_READ_BYTES,
    MAX_ARTIFACT_BYTES,
    ResolvedTrialArtifacts,
    download_filename,
    read_retained_reward_details,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"

AGENT = "antigravity-cli"
#: A real OpenAI-shaped key. The scrubber must mask this before publication --
#: an agent echoing its own environment into its transcript is the leak the
#: raw-tail floor would otherwise widen.
LEAKED = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4


class _StorageMustNotBeRead:
    def __init__(self, context: str) -> None:
        self.context = context

    async def materialise_dir(self, digest, target):
        raise AssertionError(f"{self.context} read {digest} into {target}")

    async def extract_dir(self, digest, target):
        raise AssertionError(f"{self.context} read {digest} into {target}")


def _private(path: Path) -> Path:
    """Make a synthetic artifact satisfy the production reader's file contract."""
    path.chmod(0o600)
    return path


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _task(
    session: AsyncSession, *, name: str, visibility: TaskVisibility
) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=_digest(name),
        contributor_id=RUNNER,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=ReviewState.DRAFT,
        provenance=(
            TaskProvenance.BENCHMARK_REFERENCE
            if visibility is TaskVisibility.BENCHMARK
            else TaskProvenance.CONTRIBUTED
        ),
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    return task


def _write_trial_tree(root: Path, job_id: UUID, trial_name: str) -> Path:
    """The layout `ge_core.adapters.local_runner` actually produces on disk."""
    job_dir = root / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    trial_dir = output_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "verifier").mkdir(parents=True)
    harbor_log = job_dir / "harbor.log"
    harbor_log.write_text("harbor: launching trial\n")
    _private(harbor_log)
    transcript = trial_dir / "agent" / f"{AGENT}.txt"
    transcript.write_text(
        f"thinking about the task\nexport OPENAI_API_KEY={LEAKED}\ndone\n"
    )
    _private(transcript)
    trajectory = trial_dir / "agent" / "trajectory.json"
    trajectory.write_text(
        '{"schema_version":"ATIF-v1.7","agent":{"name":"antigravity-cli"},"steps":[]}'
    )
    _private(trajectory)
    return output_dir


def _write_output_archive(
    trial_dir: Path,
    *,
    nested: bool = False,
    binary: bool | bytes = False,
    payload: bytes | None = None,
) -> bytes:
    if payload is None:
        payload = f"# Answer\n\nThe retained result.\n\nkey={LEAKED}\n".encode()
    archive = trial_dir / "artifacts" / "tmp" / "apex_final.tar.gz"
    archive.parent.mkdir(parents=True)
    with tarfile.open(archive, "w:gz") as bundle:
        member = tarfile.TarInfo("app/answer.md")
        member.size = len(payload)
        bundle.addfile(member, io.BytesIO(payload))
        if nested:
            nested_payload = b"not opened"
            nested_member = tarfile.TarInfo("app/bundle.zip")
            nested_member.size = len(nested_payload)
            bundle.addfile(nested_member, io.BytesIO(nested_payload))
        if binary:
            binary_payload = b"\x00\xffsecret=" + LEAKED.encode() + b"\x01"
            if isinstance(binary, bytes):
                binary_payload = binary
            binary_member = tarfile.TarInfo("app/result.bin")
            binary_member.size = len(binary_payload)
            bundle.addfile(binary_member, io.BytesIO(binary_payload))
    manifest = trial_dir / "artifacts" / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "source": "/tmp/apex_final.tar.gz",
                    "destination": "artifacts/tmp/apex_final.tar.gz",
                    "type": "file",
                    "status": "ok",
                    "service": None,
                }
            ]
        )
    )
    _private(manifest)
    _private(archive)
    return payload


def _write_output_file(trial_dir: Path, *, payload: bytes | None = None) -> bytes:
    if payload is None:
        payload = f"# Direct answer\n\nkey={LEAKED}\n".encode()
    output = trial_dir / "artifacts" / "final.md"
    output.parent.mkdir(parents=True)
    output.write_bytes(payload)
    _private(output)
    manifest = trial_dir / "artifacts" / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "source": "/logs/final.md",
                    "destination": "artifacts/final.md",
                    "type": "file",
                    "status": "ok",
                    "service": None,
                }
            ]
        )
    )
    _private(manifest)
    return payload


async def _run(
    session: AsyncSession,
    tmp_path: Path,
    *,
    task: Task | None,
    submitted_by: str = RUNNER,
    status: RunStatus = RunStatus.SUCCEEDED,
    trial_name: str = "widget__abc1234",
) -> Trial:
    job_id = uuid4()
    output_dir = _write_trial_tree(tmp_path, job_id, trial_name)
    session.add(
        JobSubmission(
            job_id=job_id,
            task_id=task.task_id if task is not None else None,
            env=[],
            credentials=[],
            submitted_by=submitted_by,
            status=status,
            environment="docker",
            harbor_job_config={},
            output_dir=str(output_dir),
            external_ref="4242",
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        trial_uri=f"file://{output_dir}/{trial_name}",
        task_id=task.task_id if task is not None else None,
        task_name=f"acme/{task.name}" if task is not None else "acme/unindexed",
        task_digest=task.digest if task is not None else None,
        agent_name=AGENT,
        model_name="gemini-3.7-flash-medium",
        model_provider="antigravity",
        cost_usd=None,
        submitted_by=submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return trial


async def test_listing_covers_written_traces_and_omits_the_ungraded_one(
    client, session, users, tmp_path
) -> None:
    """An ungraded trial still has traces. That is the whole point of 137."""
    task = await _task(session, name="listing", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    rows = response.json()
    assert [row["name"] for row in rows] == [
        f"agent/{AGENT}.txt",
        "agent/trajectory.json",
        "harbor.log",
    ]
    assert [row["kind"] for row in rows] == [
        "agent-transcript",
        "agent-trajectory",
        "harbor-log",
    ]
    # No reward-details.json was written: the verifier never ran. A row for it
    # would be a promise the fetch route cannot keep.
    assert all(row["name"] != "verifier/reward-details.json" for row in rows)
    assert all(row["size_bytes"] > 0 and not row["truncated"] for row in rows)


async def test_listing_joins_manifest_archive_members_to_the_trace_catalog(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="outputs", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = _write_output_archive(trial_dir)

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    output = next(
        row
        for row in response.json()
        if row["name"] == "artifacts/tmp/apex_final.tar.gz"
    )
    assert output["kind"] == "output-archive"
    assert output["media_type"] == "application/gzip"
    assert output["members"] == [
        {
            "name": "app/answer.md",
            "media_type": "text/markdown",
            "size_bytes": len(payload),
        }
    ]


async def test_output_member_is_readable_and_downloadable_only_after_scrubbing(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="outputread", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_archive(trial_dir)
    params = {
        "archive": "artifacts/tmp/apex_final.tar.gz",
        "member": "app/answer.md",
    }

    content = await client.get(
        f"/trials/{trial.trial_id}/outputs/content",
        params=params,
        headers=as_user(RUNNER),
    )
    download = await client.get(
        f"/trials/{trial.trial_id}/outputs/download",
        params=params,
        headers=as_user(RUNNER),
    )

    assert content.status_code == 200, content.text
    assert content.json()["name"] == "app/answer.md"
    assert content.json()["media_type"] == "text/markdown"
    assert "The retained result" in content.json()["text"]
    assert LEAKED not in content.json()["text"]
    assert "[redacted:" in content.json()["text"]
    assert download.status_code == 200, download.text
    assert download.headers["content-type"].startswith("text/markdown")
    assert download.headers["content-disposition"] == (
        f'attachment; filename="{trial.trial_id}-app-answer.md"'
    )
    assert LEAKED not in download.text
    assert "[redacted:" in download.text


async def test_oversized_markdown_preview_keeps_its_head_and_says_it_is_truncated(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="largeoutput", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    head = b"THE-DOCUMENT-HEAD\n"
    secret_label = b"\nkey="
    payload = (
        head
        + b"x" * (MAX_ARTIFACT_BYTES - len(head) - len(secret_label) - 8)
        + secret_label
        + LEAKED.encode()
        + b"\nTHE-TAIL\n"
    )
    _write_output_archive(trial_dir, payload=payload)

    response = await client.get(
        f"/trials/{trial.trial_id}/outputs/content",
        params={
            "archive": "artifacts/tmp/apex_final.tar.gz",
            "member": "app/answer.md",
        },
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert response.json()["truncated"] is True
    assert response.json()["text"].startswith("THE-DOCUMENT-HEAD\n")
    assert LEAKED[:16] not in response.json()["text"]
    assert "[redacte" not in response.json()["text"]
    assert "THE-TAIL" not in response.json()["text"]


async def test_complete_output_keeps_a_literal_partial_redaction_marker(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="literalmarker", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = b"The document literally ends with [redacted:"
    _write_output_archive(trial_dir, payload=payload)

    response = await client.get(
        f"/trials/{trial.trial_id}/outputs/content",
        params={
            "archive": "artifacts/tmp/apex_final.tar.gz",
            "member": "app/answer.md",
        },
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert response.json()["truncated"] is False
    assert response.json()["text"] == payload.decode()


async def test_direct_manifest_file_uses_the_existing_read_and_download_routes(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="directoutput", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_file(trial_dir)

    content = await client.get(
        f"/trials/{trial.trial_id}/artifacts/artifacts/final.md",
        headers=as_user(RUNNER),
    )
    download = await client.get(
        f"/trials/{trial.trial_id}/artifacts/artifacts/final.md/download",
        headers=as_user(RUNNER),
    )

    assert content.status_code == 200, content.text
    assert content.json()["kind"] == "output-file"
    assert content.json()["media_type"] == "text/markdown"
    assert LEAKED not in content.json()["text"]
    assert download.status_code == 200, download.text
    assert download.headers["content-type"].startswith("text/markdown")
    assert LEAKED not in download.text


async def test_oversized_direct_output_lists_and_previews_the_head_as_truncated(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="largedirect", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    payload = b"DIRECT-DOCUMENT-HEAD\n" + b"x" * MAX_ARTIFACT_BYTES + b"\nDIRECT-TAIL\n"
    _write_output_file(trial_dir, payload=payload)

    listing = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    content = await client.get(
        f"/trials/{trial.trial_id}/artifacts/artifacts/final.md",
        headers=as_user(RUNNER),
    )

    assert listing.status_code == 200, listing.text
    row = next(item for item in listing.json() if item["name"] == "artifacts/final.md")
    assert row["truncated"] is True
    assert content.status_code == 200, content.text
    assert content.json()["truncated"] is True
    assert content.json()["text"].startswith("DIRECT-DOCUMENT-HEAD\n")
    assert "DIRECT-TAIL" not in content.json()["text"]


async def test_nested_archives_are_not_catalogued_or_served(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="nested", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_archive(trial_dir, nested=True)

    listing = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    refused = await client.get(
        f"/trials/{trial.trial_id}/outputs/download",
        params={
            "archive": "artifacts/tmp/apex_final.tar.gz",
            "member": "app/bundle.zip",
        },
        headers=as_user(RUNNER),
    )

    archive = next(row for row in listing.json() if row["kind"] == "output-archive")
    assert [member["name"] for member in archive["members"]] == ["app/answer.md"]
    assert refused.status_code == 404, refused.text


async def test_output_members_follow_run_visibility(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="privateoutput", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_archive(trial_dir)

    response = await client.get(
        f"/trials/{trial.trial_id}/outputs/content",
        params={
            "archive": "artifacts/tmp/apex_final.tar.gz",
            "member": "app/answer.md",
        },
        headers=as_user(STRANGER),
    )

    assert response.status_code == 404, response.text


async def test_binary_output_download_preserves_bytes_while_scrubbing(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="binaryoutput", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_archive(trial_dir, binary=True)

    response = await client.get(
        f"/trials/{trial.trial_id}/outputs/download",
        params={
            "archive": "artifacts/tmp/apex_final.tar.gz",
            "member": "app/result.bin",
        },
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert response.content.startswith(b"\x00\xffsecret=")
    assert LEAKED.encode() not in response.content
    assert b"[redacted:openai-api-key]" in response.content
    assert response.content.endswith(b"\x01")


async def test_output_archive_and_member_caps_are_enforced(
    client, session, users, tmp_path, monkeypatch
) -> None:
    import ge_api.services.trial_artifacts as artifacts

    task = await _task(session, name="outputcaps", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    _write_output_archive(trial_dir)
    route = f"/trials/{trial.trial_id}/artifacts"

    monkeypatch.setattr(artifacts, "MAX_OUTPUT_MEMBER_BYTES", 8)
    member_limited = await client.get(route, headers=as_user(RUNNER))
    archive = next(
        row for row in member_limited.json() if row["kind"] == "output-archive"
    )
    assert archive["members"] == []

    monkeypatch.setattr(artifacts, "MAX_OUTPUT_ARCHIVE_BYTES", 1)
    archive_limited = await client.get(route, headers=as_user(RUNNER))
    assert all(row["kind"] != "output-archive" for row in archive_limited.json())


async def test_reward_details_appears_once_the_verifier_writes_it(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="graded", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    details = (
        Path(str(trial.trial_uri).removeprefix("file://"))
        / "verifier"
        / "reward-details.json"
    )
    details.write_text('{"reward":{"score":1.0,"criteria":[]}}')
    _private(details)

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    assert "verifier/reward-details.json" in {row["name"] for row in response.json()}


async def test_fetch_scrubs_every_byte_it_serves(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="scrubbed", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/{AGENT}.txt",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == f"agent/{AGENT}.txt"
    assert body["media_type"] == "text/plain"
    assert body["truncated"] is False
    assert "thinking about the task" in body["text"]
    assert LEAKED not in body["text"]
    assert "[redacted:" in body["text"]


async def test_oversized_transcript_serves_its_tail_and_says_so(
    client, session, users, tmp_path
) -> None:
    """Refusing the biggest transcripts would hide exactly the longest runs."""
    task = await _task(session, name="oversized", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    transcript = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / f"{AGENT}.txt"
    )
    transcript.write_bytes(b"x" * MAX_ARTIFACT_BYTES + b"THE-TAIL\n")

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/{AGENT}.txt",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is True
    assert body["size_bytes"] == MAX_ARTIFACT_BYTES + 9
    assert body["text"].endswith("THE-TAIL\n")
    assert len(body["text"]) <= MAX_ARTIFACT_BYTES


#: Names outside the closed catalog. `..` segments are asserted at the service
#: level as well as over HTTP, because an HTTP client normalizes `../` away
#: before the server ever sees it -- testing traversal only through the client
#: would prove the client's behaviour, not ours.
OUTSIDE_THE_CATALOG = (
    "agent/setup",
    "trial.log",
    "result.json",
    "%2e%2e/harbor.log",
    "agent",
    "",
)


@pytest.mark.parametrize("name", OUTSIDE_THE_CATALOG)
async def test_a_name_outside_the_catalog_is_refused_over_http(
    client, session, users, tmp_path, name
) -> None:
    task = await _task(
        session, name=f"closed{abs(hash(name))}", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/{name}", headers=as_user(RUNNER)
    )

    assert response.status_code == 404, response.text


async def test_traversal_names_never_reach_the_filesystem(
    session, users, tmp_path
) -> None:
    """The catalog is matched by exact name, so `..` has nothing to escape."""
    from ge_api.services.trial_artifacts import read_artifact, resolve_trial_artifacts
    from ge_core.ports.identity import Principal, Role

    task = await _task(session, name="traversal", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    resolved = await resolve_trial_artifacts(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        trial.trial_id,
        secrets=None,
    )
    assert resolved is not None

    for name in (
        "../../harbor.log",
        "agent/../../../../etc/passwd",
        "/etc/passwd",
        f"agent/{AGENT}.txt/../../harbor.log",
    ):
        assert read_artifact(resolved, name) is None, name


async def test_a_symlinked_trace_is_refused_rather_than_followed(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="symlink", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    secret = tmp_path / "elsewhere.txt"
    secret.write_text("operator material that is not this trial's trace\n")
    log = Path(str(trial.trial_uri).removeprefix("file://")).parent.parent.parent
    (log / "harbor.log").unlink()
    os.symlink(secret, log / "harbor.log")

    listing = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    fetch = await client.get(
        f"/trials/{trial.trial_id}/artifacts/harbor.log", headers=as_user(RUNNER)
    )

    assert listing.status_code == 200, listing.text
    assert "harbor.log" not in {row["name"] for row in listing.json()}
    assert fetch.status_code == 404, fetch.text


async def test_traces_follow_run_visibility(client, session, users, tmp_path) -> None:
    """Own always, public-task always, nothing private at any status
    (flipped per rulings 13-14: succeeded no longer publicizes)."""
    private = await _task(session, name="private", visibility=TaskVisibility.PRIVATE)
    curated = await _task(session, name="curated", visibility=TaskVisibility.BENCHMARK)
    succeeded = await _run(session, tmp_path, task=private)
    running = await _run(
        session,
        tmp_path,
        task=private,
        status=RunStatus.RUNNING,
        trial_name="widget__running1",
    )
    benchmark_running = await _run(
        session,
        tmp_path,
        task=curated,
        status=RunStatus.RUNNING,
        trial_name="widget__bench001",
    )

    async def visible(trial: Trial, user: str) -> int:
        response = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(user)
        )
        return response.status_code

    assert await visible(running, RUNNER) == 200  # own, whatever the status
    assert await visible(succeeded, RUNNER) == 200  # own succeeded, likewise
    assert await visible(succeeded, STRANGER) == 404  # private stays private
    assert await visible(benchmark_running, STRANGER) == 200  # benchmark task
    assert await visible(running, STRANGER) == 404  # private task, still running
    assert await visible(running, ADMIN) == 200

    # The fetch route applies the same predicate as the listing route: a
    # widening that covered the list and not the content would be the leak.
    hidden = await client.get(
        f"/trials/{running.trial_id}/artifacts/agent/{AGENT}.txt",
        headers=as_user(STRANGER),
    )
    assert hidden.status_code == 404, hidden.text


async def test_download_serves_the_whole_file_as_a_scrubbed_attachment(
    client, session, users, tmp_path
) -> None:
    """140.C: the same visibility and the same scrub, as a file rather than
    a JSON envelope."""
    task = await _task(session, name="download", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )

    transcript = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/{AGENT}.txt/download",
        headers=as_user(RUNNER),
    )
    recorded = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert transcript.status_code == 200, transcript.text
    assert transcript.headers["content-type"].startswith("text/plain")
    assert transcript.headers["content-disposition"] == (
        f'attachment; filename="{trial.trial_id}-agent-{AGENT}.txt"'
    )
    assert "thinking about the task" in transcript.text
    assert LEAKED not in transcript.text
    assert "[redacted:" in transcript.text
    # Structured scrubbing preserves all JSON values but can change whitespace.
    assert recorded.headers["content-type"].startswith("application/json")
    assert recorded.status_code == 200, recorded.text
    assert recorded.json() == json.loads(trajectory.read_bytes())


async def test_download_is_whole_where_the_json_route_serves_a_tail(
    client, session, users, tmp_path
) -> None:
    """The 4 MiB tail bound is a property of the JSON envelope, not of the
    artifact; a secret straddling a read boundary is still masked."""
    task = await _task(session, name="wholefile", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    transcript = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / f"{AGENT}.txt"
    )
    head = b"THE-HEAD\n"
    filler = b"y" * 79 + b"\n"
    # The secret opens 20 bytes before the first read boundary, so its bytes
    # arrive in two different `os.pread` results.
    lead = filler * ((_DOWNLOAD_READ_BYTES - len(head) - 20) // len(filler))
    pad = b"z" * (_DOWNLOAD_READ_BYTES - len(head) - len(lead) - 20)
    body = head + lead + pad + f"export KEY={LEAKED}\n".encode()
    transcript.write_bytes(body + filler * (MAX_ARTIFACT_BYTES // len(filler)))
    on_disk = transcript.stat().st_size
    assert on_disk > MAX_ARTIFACT_BYTES

    downloaded = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/{AGENT}.txt/download",
        headers=as_user(RUNNER),
    )
    envelope = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/{AGENT}.txt",
        headers=as_user(RUNNER),
    )

    assert downloaded.status_code == 200, downloaded.text
    assert LEAKED not in downloaded.text
    assert downloaded.text.startswith("THE-HEAD\n")
    assert downloaded.text.endswith("y" * 79 + "\n")
    # Only the secret changed length, so the whole file is otherwise intact.
    assert len(downloaded.content) == on_disk - len(LEAKED) + len(
        "[redacted:openai-api-key]"
    )
    assert envelope.json()["truncated"] is True
    assert "THE-HEAD" not in envelope.json()["text"]


async def test_download_refuses_a_name_outside_the_catalog(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="dlclosed", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/setup/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 404, response.text


async def test_download_follows_run_visibility(
    client, session, users, tmp_path
) -> None:
    """The new route reuses `trial_traces_visible_to`; a stranger on a private
    task gets the same 404 the JSON route gives."""
    private = await _task(session, name="dlprivate", visibility=TaskVisibility.PRIVATE)
    curated = await _task(
        session, name="dlcurated", visibility=TaskVisibility.BENCHMARK
    )
    mine = await _run(session, tmp_path, task=private)
    benchmark = await _run(
        session, tmp_path, task=curated, trial_name="widget__bench777"
    )

    async def status_for(trial: Trial, user: str) -> int:
        response = await client.get(
            f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
            headers=as_user(user),
        )
        return response.status_code

    assert await status_for(mine, RUNNER) == 200
    assert await status_for(mine, STRANGER) == 404
    assert await status_for(mine, ADMIN) == 200
    assert await status_for(benchmark, STRANGER) == 200


async def test_a_trial_with_no_job_or_no_output_dir_has_no_traces(
    client, session, users, tmp_path
) -> None:
    """`output_dir` is null until the runner starts; that is not an error."""
    task = await _task(session, name="unstarted", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    job.output_dir = None
    await session.flush()

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )

    assert response.status_code == 404, response.text


async def test_imported_trial_rematerialises_snapshot_from_object_storage(
    client, session, users, tmp_path, api_app
) -> None:
    """An importer machine's cache path is a locator hint, not durable state."""
    task = await _task(
        session, name="portable-import", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None

    source = Path(job.output_dir)
    source_trial = source / trial.trial_name
    trajectory = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": AGENT},
        "steps": [
            {"step_id": step_id, "source": "agent", "message": f"step {step_id}"}
            for step_id in range(1, 10)
        ],
    }
    (source_trial / "agent/trajectory.json").write_text(json.dumps(trajectory))
    _write_output_file(source_trial, payload=b"portable retained output\n")
    snapshot = tmp_path / "retained-snapshot"
    snapshot.mkdir()
    (snapshot / "harbor.log").write_text("retained importer log\n")
    os.rename(source_trial, snapshot / trial.trial_name)
    stored = await api_app.state.services.storage.put_dir_layered(snapshot)

    # This absolute prefix belongs to the CLI importer host and deliberately
    # does not exist on the API host. The content-addressed leaf is portable.
    job.output_dir = f"/other-host/cli-cache/{stored.digest.replace(':', '-')}"
    await session.flush()

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    recorded = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json",
        headers=as_user(RUNNER),
    )
    downloaded = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )
    output = await client.get(
        f"/trials/{trial.trial_id}/artifacts/artifacts/final.md",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert {row["name"] for row in response.json()} >= {
        "agent/trajectory.json",
        f"agent/{AGENT}.txt",
        "harbor.log",
        "artifacts/final.md",
    }
    assert recorded.status_code == 200, recorded.text
    assert len(json.loads(recorded.json()["text"])["steps"]) == 9
    assert downloaded.status_code == 200, downloaded.text
    assert len(json.loads(downloaded.text)["steps"]) == 9
    assert output.status_code == 200, output.text
    assert output.json()["text"] == "portable retained output\n"


async def test_a_batch_trial_is_served_from_the_lane_bucket_when_the_disk_is_empty(
    client, session, users, tmp_path, api_app
) -> None:
    """445: an API container never held the run directory; the grader tree in the
    lane bucket, addressed by `job_provider_phases.output_digest`, serves the trial."""
    from ge_api.db.tables import JobProviderPhase
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="bucket-first", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    local_output = Path(job.output_dir)  # <root>/<job>/jobs/<job>
    _write_output_file(local_output / trial.trial_name, payload=b"from the bucket\n")
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    # The grader tree as `GcpBatchRunner` ships it: harbor.log beside `jobs/`.
    shipped = await lane_bucket.put_dir_layered(local_output.parent.parent)
    job.environment = "gcpbatch"
    job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    import shutil

    shutil.rmtree(local_output.parent.parent)
    opened: list[str] = []

    async def lane_output_storage(job, phase: str):
        opened.append(f"{job.environment}:{phase}")
        return lane_bucket

    api_app.state.lane_output_storage = lane_output_storage
    try:
        listing = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
        )
        output = await client.get(
            f"/trials/{trial.trial_id}/artifacts/artifacts/final.md",
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert listing.status_code == 200, listing.text
    assert {row["name"] for row in listing.json()} >= {
        "agent/trajectory.json",
        f"agent/{AGENT}.txt",
        "harbor.log",
        "artifacts/final.md",
    }
    assert output.status_code == 200, output.text
    assert output.json()["text"] == "from the bucket\n"
    assert set(opened) == {"gcpbatch:grader"}


async def _resolve_job_trial(session, job, trial, lane_output_storage):
    """`resolve_job_trial` for one test trial, the way the artifact routes call it."""
    from ge_api.services.trial_artifacts import resolve_job_trial

    return await resolve_job_trial(
        session,
        job,
        trial_id=trial.trial_id,
        trial_name=trial.trial_name,
        agent_name=trial.agent_name,
        lane_output_storage=lane_output_storage,
    )


async def test_a_docker_trial_is_served_from_the_bucket_when_the_disk_is_empty(
    client, session, users, tmp_path, api_app, bundle_storage
) -> None:
    """457: `job_output_reference` reads a shipped docker tree through
    `lane_output_storage_for`'s new branch, the same as a batch job's bucket."""
    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.job_logs import lane_output_storage_for
    from ge_core.config import StorageSettings

    task = await _task(
        session, name="docker-bucket-first", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent  # <root>/<job>, harbor.log beside jobs/
    _write_output_file(
        Path(job.output_dir) / trial.trial_name, payload=b"from the bucket\n"
    )
    shipped = await bundle_storage.put_dir_layered(tree)
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    import shutil

    shutil.rmtree(tree)
    # `bundle_storage` and `default_storage` must be the same bucket for the
    # docker branch to find what was just shipped above.
    settings = api_app.state.services.settings.model_copy(
        update={"storage": StorageSettings(root=tmp_path / "blobs")}
    )
    api_app.state.lane_output_storage = lane_output_storage_for(settings)
    try:
        output = await client.get(
            f"/trials/{trial.trial_id}/artifacts/artifacts/final.md",
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert output.status_code == 200, output.text
    assert output.json()["text"] == "from the bucket\n"


async def test_a_local_lanes_job_output_prefers_its_own_tree_then_the_bucket(
    session, users, tmp_path
) -> None:
    """457: a host with a docker run's finished folder never touches the bucket;
    one without reads the shipped copy, writing nothing back."""
    from ge_api.db.tables import JobProviderPhase
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="lease-order", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    # A finished run: Harbor's `result.json` is what marks the tree complete.
    (Path(job.output_dir) / "result.json").write_text("{}")
    tree = Path(job.output_dir).parent.parent
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(tree)
    job.environment = "docker"
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="docker",
            external_job_name="ge-docker",
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    reads: list[str] = []

    async def lane_output_storage(job, phase: str):
        reads.append(f"{job.environment}:{phase}")
        return lane_bucket

    local = await _resolve_job_trial(session, job, trial, lane_output_storage)
    assert local is not None and local.tree is None and reads == []
    assert local.trial_dir == Path(job.output_dir).resolve() / trial.trial_name

    import shutil

    shutil.rmtree(tree)
    stored = await _resolve_job_trial(session, job, trial, lane_output_storage)
    assert stored is not None and stored.tree is not None
    assert stored.reference is not None
    assert (stored.reference.digest, reads) == (shipped.digest, ["docker:grader"])
    assert stored.trial_dir.as_posix() == f"jobs/{job.job_id}/{trial.trial_name}"
    assert stored.tree.file(f"{stored.trial_dir}/agent/trajectory.json") is not None
    assert not tree.exists()  # nothing was written back to this host


@pytest.mark.parametrize("bucket", ["serves", "cannot be opened"])
async def test_a_remote_lane_never_reads_this_hosts_tree(
    session, users, tmp_path, bucket
) -> None:
    """SN-U11: a batch job's output is its bucket, never a tree an older worker left
    here; an ungraded job answers from its agent tree, an unreachable bucket is 503."""
    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.run_outputs import LaneOutputUnavailable
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(
        session, name=f"remote-{bucket[:6]}", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    (Path(job.output_dir) / "result.json").write_text("{}")
    tree = Path(job.output_dir).parent.parent
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(tree)
    job.environment = "gcpbatch"
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="agent",
            provider="gcpbatch",
            external_job_name="ge-agent",
            output_digest=shipped.digest,
        )
    )
    await session.flush()

    async def lane_output_storage(job, phase: str):
        if bucket == "cannot be opened":
            raise LaneOutputUnavailable("the job's bucket is in another estate")
        return lane_bucket

    if bucket == "cannot be opened":
        with pytest.raises(LaneOutputUnavailable):
            await _resolve_job_trial(session, job, trial, lane_output_storage)
        return
    resolved = await _resolve_job_trial(session, job, trial, lane_output_storage)
    assert resolved is not None and resolved.tree is not None
    assert resolved.reference is not None
    assert resolved.reference.digest == shipped.digest


async def test_job_output_lease_reads_the_digest_from_the_handle_before_any_ingest(
    session, users, tmp_path
) -> None:
    """445: a run whose result processing failed has no `job_provider_phases` rows
    (six, 2026-09-18); the handle in `external_ref` carries each `output_digest`."""
    import shutil

    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="handle-digest", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(tree)
    shutil.rmtree(tree)
    job.environment = "gcpbatch"
    job.external_ref = json.dumps(
        {
            "bucket": "ge-dev-batch",
            "project": "ge-dev",
            "agent": {"output_digest": "sha256:" + "0" * 64},
            "grader": {"output_digest": shipped.digest},
        }
    )
    await session.flush()

    async def lane_output_storage(job, phase: str):
        assert phase == "grader"
        return lane_bucket

    resolved = await _resolve_job_trial(session, job, trial, lane_output_storage)
    assert resolved is not None and resolved.tree is not None
    assert resolved.reference is not None
    assert resolved.reference.digest == shipped.digest
    assert resolved.tree.file(f"{resolved.trial_dir}/agent/trajectory.json")


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (RuntimeError("503 backend error"), "unavailable"),
        # Review finding 2 (445): a corrupt object is not "no such trial" either.
        (ValueError("object content does not match digest"), "unavailable"),
        (FileNotFoundError("no object"), "missing"),
    ],
)
async def test_a_lane_bucket_outage_is_unavailable_and_only_absence_is_missing(
    session, users, tmp_path, failure, outcome
) -> None:
    """Review follow-on / B7 (445): the recovery's broad `except` sat under every
    batch read, so a bucket outage read as "no such trial". Red before: both
    cases returned the local path and the page said 404."""
    import shutil

    from ge_api.services.run_outputs import LaneOutputUnavailable
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(
        session, name=f"outage-{outcome}", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent
    shipped = await LocalFileStorage(tmp_path / "lane-bucket").put_dir_layered(tree)
    shutil.rmtree(tree)
    job.environment = "gcpbatch"
    job.external_ref = json.dumps(
        {
            "bucket": "ge-dev-batch",
            "project": "ge-dev",
            "grader": {"output_digest": shipped.digest},
        }
    )
    await session.flush()

    class _FailingBucket:
        async def get_prefix(self, _digest: str, _max_bytes: int) -> bytes:
            raise failure

    async def lane_output_storage(job, phase: str):
        return _FailingBucket()

    async def resolve():
        """Resolve the trial against the lane bucket."""
        return await _resolve_job_trial(session, job, trial, lane_output_storage)

    if outcome == "unavailable":
        with pytest.raises(LaneOutputUnavailable, match=type(failure).__name__):
            await resolve()
    else:
        # Absence is a miss: the local path is read, and it holds nothing.
        missed = await resolve()
        assert missed is not None and missed.tree is None
        assert not Path(missed.trial_dir).exists()


async def test_a_partially_extracted_local_tree_is_not_the_record(
    session, users, tmp_path
) -> None:
    """Review I2 (445): `materialise_dir` writes in place, so a killed extraction
    leaves a non-empty tree; only the runner's own `result.json` marker completes it."""
    from ge_api.db.tables import JobProviderPhase
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="partial-tree", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    output = Path(job.output_dir)
    (output / "result.json").write_text("{}")
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(output.parent.parent)
    job.environment = "gcpbatch"
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    # The extraction died after the transcript and before the marker.
    (output / "result.json").unlink()
    (output / trial.trial_name / "agent" / "trajectory.json").unlink()

    async def lane_output_storage(job, phase: str):
        return lane_bucket

    resolved = await _resolve_job_trial(session, job, trial, lane_output_storage)
    assert resolved is not None and resolved.tree is not None
    assert resolved.reference is not None
    assert resolved.reference.digest == shipped.digest
    assert resolved.tree.file(f"{resolved.trial_dir}/agent/trajectory.json")


async def test_a_lane_bucket_in_another_estate_is_unavailable_not_missing(
    client, session, users, tmp_path, api_app
) -> None:
    """Review I1 (445): after a bucket migration a scored trial must say its
    outputs are unavailable, never 404 as "no trial"."""
    import shutil

    from ge_api.services.job_logs import lane_output_storage_for

    task = await _task(session, name="estate-moved", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    shutil.rmtree(Path(job.output_dir).parent.parent)
    job.environment = "gcpbatch"
    job.external_ref = json.dumps(
        {
            "bucket": "the-old-bucket",
            "project": "the-old-project",
            "grader": {"output_digest": "sha256:" + "1" * 64},
        }
    )
    await session.flush()
    services = api_app.state.services
    api_app.state.lane_output_storage = lane_output_storage_for(services.settings)
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 503, response.text
    assert "unavailable" in response.json()["detail"]


async def test_a_corrupt_lane_manifest_is_unavailable_not_missing(
    session, users, tmp_path
) -> None:
    """PR 441 review (445 B7): a bounded prefix read cannot verify itself, so the
    manifest's own digest check is where a corrupt manifest must be reported."""
    import shutil

    from ge_api.services.run_outputs import LaneOutputUnavailable
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="corrupt-lane", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent
    shipped = await LocalFileStorage(tmp_path / "lane-bucket").put_dir_layered(tree)
    shutil.rmtree(tree)
    job.environment = "gcpbatch"
    job.external_ref = json.dumps(
        {
            "bucket": "ge-dev-batch",
            "project": "ge-dev",
            "grader": {"output_digest": shipped.digest},
        }
    )
    await session.flush()

    class _CorruptBucket:
        async def get_prefix(self, _digest: str, _max_bytes: int) -> bytes:
            return b"not the manifest that was shipped"

    async def lane_output_storage(job, phase: str):
        return _CorruptBucket()

    with pytest.raises(LaneOutputUnavailable, match="CorruptObject"):
        await _resolve_job_trial(session, job, trial, lane_output_storage)


async def test_a_lane_bucket_outage_on_the_artifact_routes_is_unavailable(
    client, session, users, tmp_path, api_app
) -> None:
    """PR 441 review (445 B7): the artifact routes resolve the lease themselves and
    left the outage unsurfaced, so a failing bucket read as "no trial"."""
    import shutil

    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="outage-route", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent
    shipped = await LocalFileStorage(tmp_path / "lane-bucket").put_dir_layered(tree)
    shutil.rmtree(tree)
    job.environment = "gcpbatch"
    job.external_ref = json.dumps(
        {
            "bucket": "ge-dev-batch",
            "project": "ge-dev",
            "grader": {"output_digest": shipped.digest},
        }
    )
    await session.flush()

    class _FailingBucket:
        async def get_prefix(self, _digest: str, _max_bytes: int) -> bytes:
            raise RuntimeError("503 backend error")

    async def lane_output_storage(job, phase: str):
        return _FailingBucket()

    api_app.state.lane_output_storage = lane_output_storage
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 503, response.text
    assert "RuntimeError" in response.json()["detail"]


async def test_a_bucket_read_never_fetches_what_the_page_cannot_serve(
    client, session, users, tmp_path, api_app, monkeypatch
) -> None:
    """445: a real grader tree is 33 files, one a 1.4 GB output archive the page
    already refuses to open; the listing must match the local one without it."""
    import shutil

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services import trial_artifacts
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import decode_layer_manifest

    # The page's own cap, scaled down so the fixture is kilobytes, not gigabytes.
    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_ARCHIVE_BYTES", 4096)
    task = await _task(session, name="slice", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    output = Path(job.output_dir)
    (output / "result.json").write_text("{}")
    trial_dir = output / trial.trial_name
    _write_output_file(trial_dir, payload=b"small output\n")
    huge = trial_dir / "artifacts" / "tmp" / "apex_final.tar.gz"
    huge.parent.mkdir(parents=True)
    huge.write_bytes(os.urandom(8192))
    manifest = trial_dir / "artifacts" / "manifest.json"
    records = json.loads(manifest.read_text())
    records.append(
        {
            "destination": "artifacts/tmp/apex_final.tar.gz",
            "type": "file",
            "status": "ok",
        }
    )
    manifest.write_text(json.dumps(records))
    other = output / "other__trial" / "agent"
    other.mkdir(parents=True)
    # Distinct bytes: the store dedupes by content, and these blobs get deleted.
    (other / "trajectory.json").write_text('{"trial": "the other one"}')

    local_listing = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    assert local_listing.status_code == 200, local_listing.text

    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(output.parent.parent)
    entries = decode_layer_manifest(await lane_bucket.get_bytes(shipped.digest))
    # Deleting the blobs proves they are never read, not merely not kept.
    for entry in entries:
        unwanted = entry.path.endswith(".tar.gz") or "other__trial" in entry.path
        if unwanted and entry.digest is not None:
            lane_bucket._path_for(entry.digest).unlink(missing_ok=True)
    shutil.rmtree(output.parent.parent)
    job.environment = "gcpbatch"
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    await session.flush()

    async def lane_output_storage(job, phase: str):
        return lane_bucket

    api_app.state.lane_output_storage = lane_output_storage
    try:
        bucket_listing = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
        )
        small = await client.get(
            f"/trials/{trial.trial_id}/artifacts/artifacts/final.md",
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert bucket_listing.status_code == 200, bucket_listing.text

    def shape(rows):
        return sorted((row["name"], row["kind"], row["size_bytes"]) for row in rows)

    assert shape(bucket_listing.json()) == shape(local_listing.json())
    assert small.json()["text"] == "small output\n"
    # Store-nothing: the bucket is read file by file and nothing lands on disk.
    assert not (
        api_app.state.services.settings.bundle_root / "trial-artifacts"
    ).exists()


@pytest.mark.parametrize("separate_store", [False, True])
@pytest.mark.parametrize("original_present", [False, True])
@pytest.mark.parametrize("probe_failure", [False, True])
@pytest.mark.parametrize("recovery_failure", [False, True])
@pytest.mark.parametrize("original_trial_missing", [False, True])
async def test_legacy_numeric_projection_reads_available_original(
    client,
    session,
    users,
    tmp_path,
    api_app,
    monkeypatch,
    separate_store: bool,
    original_present: bool,
    probe_failure: bool,
    recovery_failure: bool,
    original_trial_missing: bool,
) -> None:
    """Legacy numeric projection reads available original."""
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(
        session, name="legacy-original", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    source = Path(job.output_dir)
    public = api_app.state.services.storage
    monkeypatch.setattr(api_app.state.services.settings, "data_dir", tmp_path / "cache")
    monkeypatch.setattr(api_app.state, "artifact_storage", public, raising=False)
    original_store = (
        LocalFileStorage(tmp_path / "original-objects") if separate_store else public
    )
    monkeypatch.setattr(
        api_app.state, "original_artifact_storage", original_store, raising=False
    )
    projection = tmp_path / "projection"
    (projection / trial.trial_name / "agent").mkdir(parents=True)
    (projection / trial.trial_name / "agent" / "antigravity-cli.txt").write_text(
        "projection only\n"
    )
    projected = await public.put_dir_layered(projection)
    if original_trial_missing:
        (source / trial.trial_name).rename(source / "other-trial")
    original = (
        await original_store.put_dir_layered(source) if original_present else None
    )
    job.output_dir = f"/other-host/cache/{projected.digest.replace(':', '-')}"
    job.harbor_job_config = {
        "_cli_evidence_projection": {
            "policy": "numeric-grading-v1",
            "private_snapshot_digest": original.digest
            if original
            else "sha256:" + "a" * 64,
        }
    }
    await session.flush()
    if probe_failure:
        from unittest.mock import AsyncMock

        monkeypatch.setattr(
            original_store,
            "exists",
            AsyncMock(side_effect=ConnectionError("store unavailable")),
        )
    from ge_api.deps import get_session

    closed = False

    class AuthorizedSession:
        def __getattr__(self, name):
            return getattr(session, name)

        async def close(self):
            nonlocal closed
            closed = True

    async def session_override():
        yield AuthorizedSession()

    api_app.dependency_overrides[get_session] = session_override
    exists = original_store.exists

    async def checked_exists(digest):
        assert closed, "authorized DB session must close before object probes"
        return await exists(digest)

    monkeypatch.setattr(original_store, "exists", checked_exists)
    get_prefix = original_store.get_prefix

    async def checked_prefix(digest, max_bytes):
        if recovery_failure and original is not None and digest == original.digest:
            raise ConnectionError("original download unavailable")
        return await get_prefix(digest, max_bytes)

    monkeypatch.setattr(original_store, "get_prefix", checked_prefix)
    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/antigravity-cli.txt",
        headers=as_user(RUNNER),
    )
    if (
        original_present
        and not probe_failure
        and not recovery_failure
        and original_trial_missing
    ):
        # A readable original missing this trial is authoritative, not a
        # storage outage to hide by switching back to the old projection.
        assert response.status_code == 404, response.text
        return
    assert response.status_code == 200, response.text
    text = response.json()["text"]
    if original_present and not probe_failure and not recovery_failure:
        assert text != "projection only\n"
        assert LEAKED not in text
    else:
        assert text == "projection only\n"


async def test_artifact_authorization_precedes_retained_snapshot_recovery(
    client, session, users, tmp_path, api_app, monkeypatch
) -> None:
    task = await _task(
        session, name="private-portable", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    job.output_dir = "/other-host/cache/sha256-" + "a" * 64
    await session.flush()
    monkeypatch.setattr(
        api_app.state,
        "artifact_storage",
        _StorageMustNotBeRead("unauthorized request"),
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(STRANGER)
    )

    assert response.status_code == 404, response.text


async def test_ordinary_local_and_missing_non_digest_paths_do_not_read_storage(
    client, session, users, tmp_path, api_app, monkeypatch
) -> None:
    local_task = await _task(
        session, name="ordinary-local-path", visibility=TaskVisibility.PRIVATE
    )
    local_trial = await _run(session, tmp_path, task=local_task)
    missing_task = await _task(
        session, name="ordinary-missing-path", visibility=TaskVisibility.PRIVATE
    )
    missing_trial = await _run(
        session, tmp_path, task=missing_task, trial_name="widget__missing"
    )
    missing_job = await session.get(JobSubmission, missing_trial.job_id)
    assert missing_job is not None
    missing_job.output_dir = "/other-host/cache/not-a-content-digest"
    await session.flush()
    monkeypatch.setattr(
        api_app.state,
        "artifact_storage",
        _StorageMustNotBeRead("ordinary path"),
    )

    local = await client.get(
        f"/trials/{local_trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    missing = await client.get(
        f"/trials/{missing_trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )

    assert local.status_code == 200, local.text
    assert missing.status_code == 200, missing.text
    assert missing.json() == []


def test_safe_cut_covers_every_multiline_scrub_shape() -> None:
    """Streamed downloads cut only where no scrub pattern can straddle; this
    pins that exactly the shapes _safe_cut guards can cross a newline."""
    import re

    from ge_core.scrubber import _KEY_POLICY

    newline_capable = {
        shape["name"]
        for shape in _KEY_POLICY["shapes"]
        if re.search(r"\\s|\\S|\\n|\[\^", shape["pattern"])
        or "(?s)" in shape["pattern"]
    }
    assert newline_capable == {"bearer", "private-key"}, (
        "a new multi-line scrub shape must teach trial_artifacts._safe_cut its "
        "straddle rule before streamed downloads may cut inside it"
    )


def test_output_member_name_cannot_inject_a_download_header() -> None:
    trial_id = uuid4()

    filename = download_filename(trial_id, 'app/"answer"\r\nX-Evil: yes.md')

    assert filename == f"{trial_id}-app-answer-X-Evil-yes.md"


@pytest.mark.parametrize(
    "failure", ["malformed", "missing", "symlink", "duplicate", "oversized"]
)
def test_retained_details_refuse_incomplete_step_collections(
    tmp_path: Path, failure: str
):
    root_detail = {
        "mean_score": {"score": 0, "criteria": [], "note": "judge not invoked"}
    }
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    if failure == "duplicate":
        root_detail = {"step-1/mean_score": root_detail["mean_score"]}
    (verifier / "reward-details.json").write_text(json.dumps(root_detail))
    step = tmp_path / "steps" / "step-1" / "verifier"
    step.mkdir(parents=True)
    detail_file = step / "reward-details.json"
    document = json.dumps({"mean_score": {"score": 1, "criteria": []}})
    if failure == "symlink":
        target = tmp_path / "other-details.json"
        target.write_text(document)
        detail_file.symlink_to(target)
    elif failure != "missing":
        detail_file.write_text(
            "{"
            if failure == "malformed"
            else " " * MAX_ARTIFACT_BYTES + document
            if failure == "oversized"
            else document
        )
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)
    assert read_retained_reward_details(resolved) is None


def test_retained_details_namespace_root_and_step_grades(tmp_path: Path):
    detail = {"mean_score": {"score": 0, "criteria": [], "note": "judge not invoked"}}
    for directory in [
        tmp_path / "verifier",
        tmp_path / "steps" / "step-1" / "verifier",
    ]:
        directory.mkdir(parents=True)
        (directory / "reward-details.json").write_text(json.dumps(detail))
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)
    assert read_retained_reward_details(resolved) == {
        "mean_score": detail["mean_score"],
        "step-1/mean_score": detail["mean_score"],
    }


def test_retained_details_refuse_mutation_during_attestation(tmp_path: Path):
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    path = verifier / "reward-details.json"
    path.write_text('{"score":{"score":0,"criteria":[],"note":"judge not invoked"}}')
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)

    def validate():
        path.write_text(
            '{"score":{"score":1,"criteria":[],"note":"judge did run now"}}'
        )
        return True

    assert read_retained_reward_details(resolved, validate=validate) is None


def _write_run_folder(trial: Trial) -> Path:
    """451: the rest of a Harbor job folder, as job 55380b97's grader tree held it."""
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    harbor_job = trial_dir.parent
    files = {
        harbor_job / "result.json": '{"n_total_trials": 1}',
        harbor_job / "config.json": f'{{"env": "OPENAI_API_KEY={LEAKED}"}}',
        trial_dir / "result.json": '{"trial_name": "widget__abc1234"}',
        trial_dir / "verifier" / "grade_details.json": '{"verifier_results": []}',
        trial_dir / "verifier" / "test-stdout.txt": "[grade] running\n",
        trial_dir / "agent" / "sessions" / "one.jsonl": '{"type":"user"}\n',
        # Above Harbor's folder, beside a sibling trial, or hidden: never offered.
        harbor_job.parent.parent / "handle.json": '{"uid": "ge-1"}',
        harbor_job.parent.parent / "evidence" / ".harbor-state-1" / "hmac.key": "k",
        harbor_job / "other__zzz9999" / "result.json": '{"trial_name": "other"}',
        trial_dir / ".hidden": "nope",
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        _private(path)
    return trial_dir


async def test_the_run_folder_lists_every_retained_file_and_nothing_above_it(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="folder", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    response = await client.get(
        f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["truncated"] is False
    rows = {row["path"]: row for row in response.json()["files"]}
    assert sorted(rows) == [
        "config.json",
        "harbor.log",
        "result.json",
        "widget__abc1234/agent/antigravity-cli.txt",
        "widget__abc1234/agent/sessions/one.jsonl",
        "widget__abc1234/agent/trajectory.json",
        "widget__abc1234/result.json",
        "widget__abc1234/verifier/grade_details.json",
        "widget__abc1234/verifier/test-stdout.txt",
    ]
    assert rows["widget__abc1234/agent/sessions/one.jsonl"]["previewable"] is True
    assert all(row["size_bytes"] > 0 for row in rows.values())


async def test_a_run_file_is_read_and_downloaded_only_after_scrubbing(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="folder-read", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    read = await client.get(
        f"/trials/{trial.trial_id}/files/content",
        params={"path": "config.json"},
        headers=as_user(RUNNER),
    )
    download = await client.get(
        f"/trials/{trial.trial_id}/files/download",
        params={"path": "widget__abc1234/verifier/test-stdout.txt"},
        headers=as_user(RUNNER),
    )

    assert read.status_code == 200, read.text
    assert LEAKED not in read.text and "[redacted:" in read.json()["text"]
    assert download.status_code == 200, download.text
    assert download.text == "[grade] running\n"
    assert download.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize(
    "path",
    [
        "../../handle.json",
        "../../evidence/.harbor-state-1/hmac.key",
        "other__zzz9999/result.json",
        "widget__abc1234/.hidden",
        "/etc/passwd",
        "widget__abc1234/linked.txt",
    ],
)
async def test_a_path_outside_the_run_folder_is_never_served(
    client, session, users, tmp_path, path: str
) -> None:
    task = await _task(session, name="folder-out", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    (trial_dir / "linked.txt").symlink_to(
        trial_dir.parent.parent.parent / "handle.json"
    )

    for route in ("content", "download"):
        response = await client.get(
            f"/trials/{trial.trial_id}/files/{route}",
            params={"path": path},
            headers=as_user(RUNNER),
        )
        assert response.status_code == 404, (route, response.text)


async def test_the_run_folder_downloads_as_one_scrubbed_archive(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="folder-tar", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    response = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/gzip"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{trial.job_id}-run-folder.tar.gz"'
    )
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as bundle:
        members = {member.name: member for member in bundle.getmembers()}
        config = bundle.extractfile(f"{trial.job_id}/config.json")
        assert config is not None
        packed = config.read().decode()
    assert f"{trial.job_id}/widget__abc1234/verifier/grade_details.json" in members
    assert f"{trial.job_id}/harbor.log" in members
    assert not any("hmac" in name or "other__" in name for name in members)
    assert LEAKED not in packed and "[redacted:" in packed


async def test_the_run_folder_follows_run_visibility(
    client, session, users, tmp_path
) -> None:
    task = await _task(session, name="folder-vis", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    for route in ("files", "files/archive"):
        response = await client.get(
            f"/trials/{trial.trial_id}/{route}", headers=as_user(STRANGER)
        )
        assert response.status_code == 404, (route, response.text)


async def test_a_binary_too_large_to_scrub_is_marked_and_named_in_the_archive(
    client, session, users, tmp_path, monkeypatch
) -> None:
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_MEMBER_BYTES", 8)
    task = await _task(session, name="folder-big", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    big = trial_dir / "artifacts" / "final.bin"
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_bytes(b"\x00\x01" * 16)
    _private(big)
    path = "widget__abc1234/artifacts/final.bin"

    listing = await client.get(
        f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
    )
    download = await client.get(
        f"/trials/{trial.trial_id}/files/download",
        params={"path": path},
        headers=as_user(RUNNER),
    )
    archive = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    rows = {row["path"]: row for row in listing.json()["files"]}
    assert rows[path]["downloadable"] is False and rows[path]["previewable"] is False
    assert rows["config.json"]["downloadable"] is True
    assert download.status_code == 404
    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        names = bundle.getnames()
        note = bundle.extractfile(f"{trial.job_id}/OMITTED.txt")
        assert note is not None
        assert path in note.read().decode()
    assert f"{trial.job_id}/{path}" not in names


async def test_the_run_folder_is_the_owners_even_where_the_traces_are_public(
    client, session, users, tmp_path
) -> None:
    """PR 445 T12/T16: the folder holds the configuration the detail route redacts."""
    task = await _task(session, name="folder-pub", visibility=TaskVisibility.BENCHMARK)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    async def status_of(route: str, user: str, **params: str) -> int:
        response = await client.get(
            f"/trials/{trial.trial_id}/{route}", params=params, headers=as_user(user)
        )
        return response.status_code

    assert await status_of("artifacts", STRANGER) == 200
    for route, params in (
        ("files", {}),
        ("files/content", {"path": "config.json"}),
        ("files/download", {"path": "config.json"}),
        ("files/archive", {}),
    ):
        assert await status_of(route, STRANGER, **params) == 404, route
        assert await status_of(route, ADMIN, **params) == 200, route
        assert await status_of(route, RUNNER, **params) == 200, route


async def test_a_compressed_container_is_never_served_because_it_cannot_be_scrubbed(
    client, session, users, tmp_path
) -> None:
    """PR 445 T10: a key inside a tar.gz is invisible to a scrubber reading bytes."""
    task = await _task(session, name="folder-zip", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    _write_output_archive(trial_dir)
    _private(trial_dir / "artifacts" / "tmp" / "apex_final.tar.gz")
    path = "widget__abc1234/artifacts/tmp/apex_final.tar.gz"

    listing = await client.get(
        f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
    )
    download = await client.get(
        f"/trials/{trial.trial_id}/files/download",
        params={"path": path},
        headers=as_user(RUNNER),
    )
    archive = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    rows = {row["path"]: row for row in listing.json()["files"]}
    assert rows[path]["downloadable"] is False
    assert download.status_code == 404
    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        assert f"{trial.job_id}/{path}" not in bundle.getnames()
        note = bundle.extractfile(f"{trial.job_id}/OMITTED.txt")
        assert note is not None and path in note.read().decode()


async def test_a_file_that_fails_its_safety_check_is_named_not_dropped(
    client, session, users, tmp_path
) -> None:
    """ce-code-review #1 / PR 445 T8: a world-writable file is refused by the reader."""
    task = await _task(session, name="folder-unsafe", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    (trial_dir / "verifier" / "test-stdout.txt").chmod(0o666)

    archive = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        note = bundle.extractfile(f"{trial.job_id}/OMITTED.txt")
        assert note is not None
        assert "widget__abc1234/verifier/test-stdout.txt" in note.read().decode()


async def test_a_run_folder_over_the_archive_cap_is_refused_not_cut_short(
    client, session, users, tmp_path, monkeypatch
) -> None:
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_RUN_ARCHIVE_BYTES", 32)
    task = await _task(session, name="folder-cap", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    response = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    assert response.status_code == 413, response.text


async def test_a_listing_cut_at_the_file_cap_says_so_in_the_list_and_the_archive(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """PR 445 T13."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 4)
    task = await _task(session, name="folder-many", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    listing = await client.get(
        f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
    )
    archive = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    assert listing.json()["truncated"] is True
    assert len(listing.json()["files"]) == 4
    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        note = bundle.extractfile(f"{trial.job_id}/OMITTED.txt")
        assert note is not None and "first 4 files" in note.read().decode()


def test_one_file_is_found_without_walking_the_folder(tmp_path, monkeypatch) -> None:
    """ce-code-review #4: a read resolves its path; only the listing walks."""
    from ge_api.services import trial_artifacts
    from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, read_run_file

    trial_dir = tmp_path / "jobs" / "j1" / "widget__abc1234"
    (trial_dir / "verifier").mkdir(parents=True)
    (trial_dir / "verifier" / "reward.json").write_text('{"reward": 1.0}')
    _private(trial_dir / "verifier" / "reward.json")
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=tmp_path, agent_name=AGENT
    )

    def no_walk(*args, **kwargs):
        raise AssertionError("a single read walked the folder")

    monkeypatch.setattr(trial_artifacts.os, "walk", no_walk)

    content = read_run_file(resolved, "widget__abc1234/verifier/reward.json")

    assert content is not None and content.text == '{"reward": 1.0}'
    for outside in ("../x", "widget__abc1234/../../x", "other/reward.json", "/abs"):
        assert read_run_file(resolved, outside) is None


def _resolved_folder(tmp_path: Path, files: dict[str, str]):
    from ge_api.services.trial_artifacts import ResolvedTrialArtifacts

    trial_dir = tmp_path / "jobs" / "j1" / "widget__abc1234"
    for name, text in files.items():
        path = trial_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        _private(path)
    return ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=tmp_path, agent_name=AGENT
    )


def test_files_below_the_depth_limit_mark_the_listing_cut(
    tmp_path, monkeypatch
) -> None:
    """PR 445 round 2, N1: a pruned directory is a cut, not a complete listing."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "_MAX_RUN_DEPTH", 1)
    resolved = _resolved_folder(tmp_path, {"a/keep.txt": "k", "a/b/deep.txt": "d"})

    listing = trial_artifacts.list_run_files(resolved)

    assert [row.path for row in listing.files] == ["widget__abc1234/a/keep.txt"]
    assert listing.truncated is True


def test_enumeration_stops_at_the_cap_instead_of_reading_every_name(
    tmp_path, monkeypatch
) -> None:
    """PR 445 round 2, N2/N5: one huge directory must not be read to the end."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 3)
    resolved = _resolved_folder(tmp_path, {f"out/f{i:03}.txt": "x" for i in range(50)})
    seen = 0
    real_scandir = os.scandir

    def counting_scandir(path):
        class Counted:
            def __enter__(self):
                self.inner = real_scandir(path)
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                nonlocal seen
                for item in self.inner:
                    seen += 1
                    yield item

        return Counted()

    monkeypatch.setattr(trial_artifacts.os, "scandir", counting_scandir)

    listing = trial_artifacts.list_run_files(resolved)

    assert len(listing.files) == 3 and listing.truncated is True
    assert seen < 20


@pytest.mark.parametrize("name", ["pay\\..\\..\\out.txt", "bell\x07.txt", "nl\n.txt"])
def test_a_name_unsafe_on_another_platform_is_never_listed_or_packed(
    tmp_path, name: str
) -> None:
    """PR 445 round 2, N6: a backslash is a separator to a Windows extractor."""
    from ge_api.services.trial_artifacts import list_run_files, read_run_file

    resolved = _resolved_folder(tmp_path, {name: "x", "ok.txt": "fine"})

    assert [row.path for row in list_run_files(resolved).files] == [
        "widget__abc1234/ok.txt"
    ]
    assert read_run_file(resolved, f"widget__abc1234/{name}") is None


def test_a_credential_shaped_name_is_never_listed(tmp_path) -> None:
    """PR 445 round 3: a path is served verbatim, so it must survive the scrubber."""
    from ge_api.services.trial_artifacts import list_run_files, read_run_file

    resolved = _resolved_folder(tmp_path, {f"{LEAKED}.txt": "x", "ok.txt": "fine"})

    listing = list_run_files(resolved)

    assert [row.path for row in listing.files] == ["widget__abc1234/ok.txt"]
    assert read_run_file(resolved, f"widget__abc1234/{LEAKED}.txt") is None


def test_compressed_bytes_under_an_innocent_suffix_are_not_served(tmp_path) -> None:
    """PR 445 round 3: the container is known by its magic bytes, not its name."""
    import gzip

    from ge_api.services.trial_artifacts import list_run_files, open_run_file_download

    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine"})
    hidden = resolved.trial_dir / "notes.dat"
    hidden.write_bytes(gzip.compress(f"key={LEAKED}".encode()))
    _private(hidden)

    rows = {row.path: row for row in list_run_files(resolved).files}

    assert rows["widget__abc1234/notes.dat"].downloadable is False
    assert open_run_file_download(resolved, "widget__abc1234/notes.dat") is None
    assert rows["widget__abc1234/ok.txt"].downloadable is True


def test_an_unreadable_subtree_marks_the_listing_cut(tmp_path) -> None:
    """PR 445 round 4, C2: a directory the API cannot read is a gap, not absence."""
    from ge_api.services.trial_artifacts import list_run_files

    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine", "locked/in.txt": "x"})
    locked = resolved.trial_dir / "locked"
    locked.chmod(0o000)
    try:
        listing = list_run_files(resolved)
    finally:
        locked.chmod(0o700)

    assert [row.path for row in listing.files] == ["widget__abc1234/ok.txt"]
    assert listing.truncated is True


def test_directories_count_against_the_scan_so_empty_ones_cannot_stall_it(
    tmp_path, monkeypatch
) -> None:
    """PR 445 round 4, C7."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 2)
    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine"})
    for index in range(40):
        (resolved.trial_dir / f"empty{index:02}").mkdir()
    scanned: list[str] = []
    real_scandir = os.scandir

    def recording_scandir(path):
        scanned.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(trial_artifacts.os, "scandir", recording_scandir)

    listing = trial_artifacts.list_run_files(resolved)

    assert listing.truncated is True
    assert len(scanned) < 15


class _ManifestOnlyBucket:
    """452: a lane bucket that serves object reads and fails any tree fetch."""

    def __init__(self, inner) -> None:
        self._inner = inner

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        return await self._inner.get_prefix(digest, max_bytes)

    async def get_bytes(self, digest: str) -> bytes:
        return await self._inner.get_bytes(digest)

    async def exists(self, digest: str) -> bool:
        return await self._inner.exists(digest)

    def open_reader(self, digest: str, **kwargs):
        """The inner store's reader."""
        return self._inner.open_reader(digest, **kwargs)

    async def materialise_dir(self, digest, target, select=None):
        raise AssertionError(f"the listing materialised {digest} into {target}")

    async def extract_dir(self, digest, target):
        raise AssertionError(f"the listing extracted {digest} into {target}")


async def _ship_run_folder(session, api_app, tmp_path, trial):
    """The grader tree as `GcpBatchRunner` ships it, with this host's copy gone."""
    import shutil

    from ge_api.db.tables import JobProviderPhase
    from ge_core.adapters.local_storage import LocalFileStorage

    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(tree)
    job.environment = "gcpbatch"
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    shutil.rmtree(tree)
    bucket = _ManifestOnlyBucket(lane_bucket)

    async def lane_output_storage(job, phase: str):
        return bucket

    api_app.state.lane_output_storage = lane_output_storage
    return lane_bucket


async def test_a_purged_batch_trials_files_route_serves_nothing(
    client, session, users, tmp_path, api_app
) -> None:
    """459: purged means gone -- the shipped tree is still in the bucket (the
    sweep command reclaims it separately) but the route must not read it."""
    task = await _task(session, name="purged-files", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await _ship_run_folder(session, api_app, tmp_path, trial)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    job.purged_at = datetime.now(UTC)
    await session.flush()

    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 200, response.text
    assert response.json()["files"] == []
    assert response.json()["directories"] == []


async def test_a_purged_batch_trials_artifacts_route_serves_nothing(
    client, session, users, tmp_path, api_app
) -> None:
    """459: the same shipped-but-purged tree, through the artifacts route."""
    task = await _task(
        session, name="purged-artifacts", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await _ship_run_folder(session, api_app, tmp_path, trial)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None
    job.purged_at = datetime.now(UTC)
    await session.flush()

    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    # `output_dir` is still set (purge stamps the row, it does not clear it),
    # so this is the same "answers, finds nothing" shape as a genuinely empty
    # tree -- not the 404 a trial with no `output_dir` at all gets.
    assert response.status_code == 200, response.text
    assert response.json() == []


async def test_an_unpurged_batch_trial_is_unaffected(
    client, session, users, tmp_path, api_app
) -> None:
    """459: the purged check must not fire for an ordinary shipped run."""
    task = await _task(session, name="not-purged", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await _ship_run_folder(session, api_app, tmp_path, trial)

    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 200, response.text
    assert response.json()["files"]


async def test_a_shipped_run_folder_is_listed_from_its_manifest_not_fetched(
    client, session, users, tmp_path, api_app
) -> None:
    """452: the tree's layer manifest (`put_dir_layered`, the shape
    `GcpBatchRunner` ships) is the listing; materialising it is an error."""
    task = await _task(session, name="man-list", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    local = await client.get(f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER))
    assert local.status_code == 200, local.text

    await _ship_run_folder(session, api_app, tmp_path, trial)
    try:
        bucket = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert bucket.status_code == 200, bucket.text
    assert bucket.json()["truncated"] is False
    assert sorted(row["path"] for row in bucket.json()["files"]) == sorted(
        row["path"] for row in local.json()["files"]
    )
    rows = {row["path"]: row for row in bucket.json()["files"]}
    assert rows["harbor.log"]["previewable"] is True
    assert rows["config.json"]["downloadable"] is True
    assert rows["harbor.log"]["modified_at"] is None
    assert all(row["size_bytes"] > 0 for row in rows.values())


async def test_a_docker_run_folder_is_listed_from_its_manifest_once_shipped(
    client, session, users, tmp_path, api_app, bundle_storage
) -> None:
    """457: a docker job's shipped tree is listed from its manifest exactly as a
    batch job's is -- `list_run_files_from_manifest` needs no new branch."""
    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.job_logs import lane_output_storage_for
    from ge_core.config import StorageSettings

    task = await _task(
        session, name="docker-man-list", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    local = await client.get(f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER))
    assert local.status_code == 200, local.text

    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    tree = Path(job.output_dir).parent.parent
    shipped = await bundle_storage.put_dir_layered(tree)
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    import shutil

    shutil.rmtree(tree)
    settings = api_app.state.services.settings.model_copy(
        update={"storage": StorageSettings(root=tmp_path / "blobs")}
    )
    api_app.state.lane_output_storage = lane_output_storage_for(settings)
    try:
        bucket = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert bucket.status_code == 200, bucket.text
    assert sorted(row["path"] for row in bucket.json()["files"]) == sorted(
        row["path"] for row in local.json()["files"]
    )


async def test_a_shipped_run_folder_is_listed_one_directory_at_a_time(
    client, session, users, tmp_path, api_app
) -> None:
    """452: the page expands a directory and fetches only its children."""
    task = await _task(session, name="man-dir", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await _ship_run_folder(session, api_app, tmp_path, trial)
    try:
        root = await client.get(
            f"/trials/{trial.trial_id}/files",
            params={"directory": ""},
            headers=as_user(RUNNER),
        )
        verifier = await client.get(
            f"/trials/{trial.trial_id}/files",
            params={"directory": f"{trial.trial_name}/verifier"},
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert root.status_code == 200, root.text
    assert sorted(row["path"] for row in root.json()["files"]) == [
        "config.json",
        "harbor.log",
        "result.json",
    ]
    assert root.json()["directories"] == [trial.trial_name]
    assert sorted(row["path"] for row in verifier.json()["files"]) == [
        f"{trial.trial_name}/verifier/grade_details.json",
        f"{trial.trial_name}/verifier/test-stdout.txt",
    ]
    assert verifier.json()["directories"] == []


async def test_a_local_run_folder_is_listed_one_directory_at_a_time(
    client, session, users, tmp_path
) -> None:
    """452: the docker lane keeps the bounded walk and answers the same shape."""
    task = await _task(session, name="walk-dir", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)

    root = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": ""},
        headers=as_user(RUNNER),
    )
    agent = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": f"{trial.trial_name}/agent"},
        headers=as_user(RUNNER),
    )

    assert root.status_code == 200, root.text
    assert sorted(row["path"] for row in root.json()["files"]) == [
        "config.json",
        "harbor.log",
        "result.json",
    ]
    assert root.json()["directories"] == [trial.trial_name]
    assert agent.json()["directories"] == [f"{trial.trial_name}/agent/sessions"]
    assert sorted(row["path"] for row in agent.json()["files"]) == [
        f"{trial.trial_name}/agent/{AGENT}.txt",
        f"{trial.trial_name}/agent/trajectory.json",
    ]


async def test_a_big_early_directory_does_not_hide_a_later_one_from_the_walk(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """452 review R4: the file cap is per directory, so a later one still opens."""
    from ge_api.services import trial_artifacts

    task = await _task(session, name="walk-late", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    (trial_dir / "aaa").mkdir()
    for index in range(3):
        (trial_dir / "aaa" / f"{index}.txt").write_text("early\n")
    (trial_dir / "zzz").mkdir()
    (trial_dir / "zzz" / "keep.txt").write_text("late\n")
    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 2)

    top = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": trial.trial_name},
        headers=as_user(RUNNER),
    )
    late = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": f"{trial.trial_name}/zzz"},
        headers=as_user(RUNNER),
    )
    early = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": f"{trial.trial_name}/aaa"},
        headers=as_user(RUNNER),
    )

    assert f"{trial.trial_name}/zzz" in top.json()["directories"]
    assert [row["path"] for row in late.json()["files"]] == [
        f"{trial.trial_name}/zzz/keep.txt"
    ]
    assert late.json()["truncated"] is False
    assert len(early.json()["files"]) == 2
    assert early.json()["truncated"] is True


async def test_a_local_directory_listing_scans_only_that_directory(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """452 review R5: a directory click is one scan, never the whole job folder."""
    from ge_api.services import trial_artifacts

    task = await _task(session, name="walk-scan", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    scanned: list[str] = []
    real = os.scandir

    def recording(target):
        scanned.append(str(target))
        return real(target)

    monkeypatch.setattr(trial_artifacts.os, "scandir", recording)

    agent = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": f"{trial.trial_name}/agent"},
        headers=as_user(RUNNER),
    )

    assert agent.status_code == 200, agent.text
    assert [Path(item) for item in scanned if str(trial_dir.parent) in item] == [
        trial_dir / "agent"
    ]


async def test_a_sibling_trials_directory_is_never_listed(
    client, session, users, tmp_path
) -> None:
    """452: a directory request outside this trial's tree answers nothing."""
    task = await _task(session, name="walk-sib", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    sibling = trial_dir.parent / "other__zzz9999"
    (sibling / "agent").mkdir(parents=True)
    (sibling / "agent" / "secret.txt").write_text("someone else's trial\n")

    root = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": ""},
        headers=as_user(RUNNER),
    )
    other = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": "other__zzz9999/agent"},
        headers=as_user(RUNNER),
    )
    above = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": ".."},
        headers=as_user(RUNNER),
    )

    assert root.json()["directories"] == [trial.trial_name]
    assert other.json() == {"files": [], "truncated": False, "directories": []}
    missing = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": f"{trial.trial_name}/never-written"},
        headers=as_user(RUNNER),
    )
    assert missing.json() == {"files": [], "truncated": False, "directories": []}
    assert above.json() == {"files": [], "truncated": False, "directories": []}


async def test_the_whole_folder_manifest_listing_is_capped_but_a_directory_is_not(
    client, session, users, tmp_path, api_app, monkeypatch
) -> None:
    """452 review R1: only the one-answer form is capped; the page's form is not."""
    from ge_api.services import trial_artifacts

    task = await _task(session, name="man-cap", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await _ship_run_folder(session, api_app, tmp_path, trial)
    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 2)
    try:
        whole = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
        root = await client.get(
            f"/trials/{trial.trial_id}/files",
            params={"directory": ""},
            headers=as_user(RUNNER),
        )
    finally:
        del api_app.state.lane_output_storage

    assert len(whole.json()["files"]) == 2
    assert whole.json()["truncated"] is True
    assert len(root.json()["files"]) == 3
    assert root.json()["truncated"] is False


@pytest.mark.parametrize("fault", ["wrong-bytes", "too-large", "not-a-manifest"])
async def test_an_unreadable_run_manifest_is_unavailable_not_an_empty_folder(
    client, session, users, tmp_path, api_app, monkeypatch, fault
) -> None:
    """452 review R3: each manifest refusal is a 503 naming the failure."""
    import sqlalchemy as sa

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services import run_outputs

    task = await _task(session, name=f"man-{fault}", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    lane_bucket = await _ship_run_folder(session, api_app, tmp_path, trial)
    if fault == "wrong-bytes":

        async def tampered(self, digest: str, max_bytes: int) -> bytes:
            return b'{"entries": []}'

        monkeypatch.setattr(_ManifestOnlyBucket, "get_prefix", tampered)
    elif fault == "too-large":
        monkeypatch.setattr(run_outputs, "MAX_LAYER_MANIFEST_BYTES", 8)
    else:
        blob = await lane_bucket.put_bytes(b"a tar, not a layer manifest")
        phase = await session.scalar(
            sa.select(JobProviderPhase).where(JobProviderPhase.job_id == trial.job_id)
        )
        phase.output_digest = blob.digest
        await session.flush()
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert response.status_code == 503, response.text
    failure = {
        "wrong-bytes": "CorruptObject",
        "too-large": "TooLarge",
        "not-a-manifest": "LayerManifestError",
    }[fault]
    assert failure in response.json()["detail"]


async def test_the_deepest_listed_directory_offers_no_child_it_cannot_open(
    client, session, users, tmp_path
) -> None:
    """PR 447 Codex: a child past the depth cap is cut, never an empty expander."""
    from ge_api.services.trial_artifacts import _MAX_RUN_DEPTH

    task = await _task(session, name="walk-deep", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    levels = ["d"] * _MAX_RUN_DEPTH
    deepest = trial_dir.joinpath(*levels)
    (deepest / "more").mkdir(parents=True)
    (deepest / "kept.txt").write_text("at the cap\n")
    (deepest / "more" / "lost.txt").write_text("past the cap\n")

    response = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": "/".join([trial.trial_name, *levels])},
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert [row["path"].rsplit("/", 1)[1] for row in response.json()["files"]] == [
        "kept.txt"
    ]
    assert response.json()["directories"] == []
    assert response.json()["truncated"] is True


async def test_a_manifest_cut_belongs_to_the_directory_it_happened_under(
    client, session, users, tmp_path, api_app
) -> None:
    """PR 447 Codex: a sibling trial's over-deep path never marks this trial cut,
    and this trial's own marks only the directories above it."""
    from ge_api.services.trial_artifacts import _MAX_RUN_DEPTH

    task = await _task(session, name="man-scope", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    too_deep = ["d"] * (_MAX_RUN_DEPTH + 2)
    sibling = trial_dir.parent / "other__zzz9999"
    sibling.joinpath(*too_deep).mkdir(parents=True)
    (sibling.joinpath(*too_deep) / "theirs.txt").write_text("sibling\n")
    await _ship_run_folder(session, api_app, tmp_path, trial)

    async def listing(directory: str | None) -> dict:
        params = {} if directory is None else {"directory": directory}
        response = await client.get(
            f"/trials/{trial.trial_id}/files", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 200, response.text
        return response.json()

    try:
        assert (await listing(None))["truncated"] is False
        assert (await listing(f"{trial.trial_name}/agent"))["truncated"] is False
    finally:
        del api_app.state.lane_output_storage


async def test_a_manifest_cut_marks_only_the_directories_above_it(
    client, session, users, tmp_path, api_app
) -> None:
    """PR 447 Codex: a directory with nothing cut under it is not called cut."""
    from ge_api.services.trial_artifacts import _MAX_RUN_DEPTH

    task = await _task(session, name="man-under", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    too_deep = trial_dir.joinpath("deep", *["d"] * (_MAX_RUN_DEPTH + 2))
    too_deep.mkdir(parents=True)
    (too_deep / "mine.txt").write_text("past the cap\n")
    await _ship_run_folder(session, api_app, tmp_path, trial)

    async def cut(directory: str | None) -> bool:
        params = {} if directory is None else {"directory": directory}
        response = await client.get(
            f"/trials/{trial.trial_id}/files", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 200, response.text
        return response.json()["truncated"]

    try:
        assert await cut(None) is True
        assert await cut(f"{trial.trial_name}/deep") is True
        assert await cut(f"{trial.trial_name}/agent") is False
    finally:
        del api_app.state.lane_output_storage


async def test_a_manifest_missing_from_the_bucket_is_a_miss_not_an_outage(
    client, session, users, tmp_path, api_app, monkeypatch
) -> None:
    """PR 447 Codex: an absent object is "no such folder", as the resolver rules."""
    task = await _task(session, name="man-gone", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await _ship_run_folder(session, api_app, tmp_path, trial)

    async def absent(self, *args, **kwargs):
        raise FileNotFoundError("no such object")

    monkeypatch.setattr(_ManifestOnlyBucket, "get_prefix", absent)
    monkeypatch.setattr(_ManifestOnlyBucket, "materialise_dir", absent)
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    # Not the bucket's outage: the walk answers, as it does for any folder that is gone.
    assert response.status_code == 200, response.text
    assert response.json() == {"files": [], "truncated": True, "directories": []}


async def test_a_local_directory_listing_opens_only_that_directorys_files(
    client, session, users, tmp_path, monkeypatch
) -> None:
    """452: a directory click must not open and sniff the whole folder again."""
    from ge_api.services import trial_artifacts

    task = await _task(session, name="walk-opens", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    opened: list[str] = []
    real = trial_artifacts._run_file_read

    def recording(entry):
        opened.append(entry.name)
        return real(entry)

    monkeypatch.setattr(trial_artifacts, "_run_file_read", recording)

    agent = await client.get(
        f"/trials/{trial.trial_id}/files",
        params={"directory": f"{trial.trial_name}/agent"},
        headers=as_user(RUNNER),
    )

    assert agent.status_code == 200, agent.text
    assert sorted(opened) == [
        f"{trial.trial_name}/agent/{AGENT}.txt",
        f"{trial.trial_name}/agent/trajectory.json",
    ]
    assert agent.json()["directories"] == [f"{trial.trial_name}/agent/sessions"]


async def test_a_file_the_reader_refuses_is_listed_and_marked_not_downloadable(
    client, session, users, tmp_path
) -> None:
    """PR 445 late finding: an unservable file is named, never dropped."""
    task = await _task(session, name="folder-keep", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    (trial_dir / "verifier" / "test-stdout.txt").chmod(0o666)
    path = f"{trial.trial_name}/verifier/test-stdout.txt"

    listing = await client.get(
        f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
    )
    download = await client.get(
        f"/trials/{trial.trial_id}/files/download",
        params={"path": path},
        headers=as_user(RUNNER),
    )

    rows = {row["path"]: row for row in listing.json()["files"]}
    assert path in rows
    assert rows[path]["downloadable"] is False and rows[path]["previewable"] is False
    assert download.status_code == 404


async def test_a_manifest_row_the_slice_refuses_is_listed_not_downloadable(
    client, session, users, tmp_path, api_app, monkeypatch
) -> None:
    """452: an output over the cap `trial_slice` enforces is named, not fetched."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_ARCHIVE_BYTES", 16)
    task = await _task(session, name="man-cap", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    big = trial_dir / "artifacts" / "final.md"
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_text("a report far larger than the cap\n")
    _private(big)
    await _ship_run_folder(session, api_app, tmp_path, trial)
    try:
        listing = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    rows = {row["path"]: row for row in listing.json()["files"]}
    over = rows[f"{trial.trial_name}/artifacts/final.md"]
    assert over["downloadable"] is False and over["previewable"] is False
    assert rows["config.json"]["downloadable"] is True


async def test_a_shipped_verifier_patch_lists_as_text_as_on_this_host(
    client, session, users, tmp_path, api_app
) -> None:
    """A stored tree names text by suffix alone: `verifier/model.patch`, an agent diff
    (2026-11-02 production), previews there as the byte sniff previews it on a host."""
    task = await _task(session, name="man-patch", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    patch = trial_dir / "verifier" / "model.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text("diff --git a/calc.py b/calc.py\n+    return a + b\n")
    _private(patch)
    path = f"{trial.trial_name}/verifier/model.patch"
    local = await client.get(f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER))
    await _ship_run_folder(session, api_app, tmp_path, trial)
    try:
        shipped = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    before = {row["path"]: row for row in local.json()["files"]}[path]
    after = {row["path"]: row for row in shipped.json()["files"]}[path]
    assert before["previewable"] is True
    assert after["previewable"] is True


class _Surrogate:
    """`os.scandir`'s answer for a name the filesystem encoding cannot decode.

    APFS refuses to create one, so the entry is injected; ext4 does not refuse.
    """

    name = "latin\udcff.txt"

    def is_file(self, follow_symlinks: bool = True) -> bool:
        return True

    def is_dir(self, follow_symlinks: bool = True) -> bool:
        return False

    def stat(self, follow_symlinks: bool = True):
        return os.stat(__file__)


def test_a_name_that_is_not_utf8_is_cut_from_the_walk_never_serialized(
    tmp_path, monkeypatch
) -> None:
    """PR 445 late finding: a surrogate name would fail the response encoding."""
    from ge_api.services import trial_artifacts

    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine"})
    real_scandir = os.scandir

    class _WithSurrogate:
        def __init__(self, path) -> None:
            self.path = path

        def __enter__(self):
            self.inner = real_scandir(self.path)
            return self

        def __exit__(self, *exc) -> None:
            self.inner.close()

        def __iter__(self):
            yield from self.inner
            yield _Surrogate()

    monkeypatch.setattr(trial_artifacts.os, "scandir", _WithSurrogate)

    listing = trial_artifacts.list_run_files(resolved)

    assert [row.path for row in listing.files] == ["widget__abc1234/ok.txt"]
    assert listing.truncated is True
    assert json.dumps(listing.model_dump(mode="json"))


def test_a_manifest_name_that_is_not_utf8_is_cut_from_the_listing() -> None:
    """PR 445 late finding, the manifest half: a lone escape decodes to a
    surrogate that `json.dumps` cannot encode."""
    from pathlib import PurePosixPath
    from uuid import uuid4

    from ge_api.services.run_outputs import StoredTree
    from ge_api.services.trial_artifacts import (
        ResolvedTrialArtifacts,
        _manifest_run_rows,
    )
    from ge_core.layer_manifest import LayerEntry

    entries = (
        LayerEntry(path="jobs/j1/widget/ok.txt", digest=_digest("ok"), size=3),
        LayerEntry(path="jobs/j1/widget/la\udcfft.txt", digest=_digest("bad"), size=3),
    )
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("jobs/j1/widget"),
        job_dir=PurePosixPath("."),
        agent_name="agent",
        tree=StoredTree(None, {entry.path: entry for entry in entries}),  # type: ignore[arg-type]
    )

    rows, cuts = _manifest_run_rows(resolved)

    assert [row.path for row in rows] == ["widget/ok.txt"]
    assert cuts == ["widget/la\udcfft.txt"]


def test_fixture_files_are_not_group_writable_whatever_the_host_umask(
    tmp_path: Path,
) -> None:
    """The safety checks refuse group-writable artifacts, so fixtures must not be.

    Red only on a 002-umask host by design: the bug is that host umask leaking in, and a
    child pytest forcing 002 is the pattern #638 drops for timing out the gate.
    """
    path = tmp_path / "reward-details.json"
    path.write_text("{}")

    assert stat.S_IMODE(path.stat().st_mode) & 0o022 == 0


# Retained-grading routes reuse this module’s authorization and storage fixtures.
# Keeping them here exercises the same security boundary as raw artifact reads.
@pytest.mark.parametrize("step", [None, "research"])
@pytest.mark.parametrize("authority", ["invalid", "absent"])
async def test_native_grading_report_is_readable_without_changing_authority(
    client, session, users, tmp_path, step, authority, bundle_storage
):
    """Retained native explanations are readable even when indexing refused evidence."""
    task = await _task(session, name="native-report", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.harbor_payload = {"_ge_evidence_authority": authority}
    task_root = tmp_path / "task-rubric"
    companion = (
        task_root / (f"steps/{step}/tests" if step else "tests") / "grading_config.json"
    )
    companion.parent.mkdir(parents=True)
    companion.write_text(
        json.dumps(
            {
                "verifiers": [
                    {
                        "verifier_id": "ver_city",
                        "verifier_values": {"criteria": "States RMS is 1.00"},
                    }
                ],
                "grading_settings": {"llm_judge_model": "task-default-not-actual"},
            }
        )
    )
    task.archive_digest = (await bundle_storage.put_dir_layered(task_root)).digest
    await session.flush()
    root = Path(trial.trial_uri.removeprefix("file://"))
    directory = root / "steps" / step / "verifier" if step else root / "verifier"
    directory.mkdir(parents=True, exist_ok=True)
    report = directory / "grade_details.json"
    report.write_text(
        json.dumps(
            {
                "verifier_results": [
                    {
                        "verifier_id": "ver_city",
                        "score": 1.0,
                        "status": "ok",
                        "verifier_result_values": {
                            "grade_rationale": "The table states 1.00.",
                            "judge_grade": "pass",
                        },
                    }
                ],
                "scoring_results": {"final_score": 1.0},
            }
        )
    )
    _private(report)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    data = response.json()
    dimension = f"{step}/reward" if step else "reward"
    assert (
        data["details"][dimension]["criteria"][0]["reasoning"]
        == "The table states 1.00."
    )
    assert (
        data["details"][dimension]["criteria"][0]["description"] == "States RMS is 1.00"
    )
    assert data["details"][dimension]["judge"]["model"] is None
    assert data["status"] == "available"
    assert data["evidence_invalid"] is True
    assert data["sources"] == [report.relative_to(root).as_posix()]
    denied = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(STRANGER)
    )
    assert denied.status_code == 404
    listing = await client.get(
        f"/trials/{trial.trial_id}/artifacts", headers=as_user(RUNNER)
    )
    assert report.relative_to(root).as_posix() in [
        item["name"] for item in listing.json()
    ]
    await session.refresh(trial)
    assert trial.harbor_payload["_ge_evidence_authority"] == authority


@pytest.mark.parametrize(
    "payload", ["not json", "[" * 2000], ids=["malformed", "nested"]
)
async def test_invalid_retained_report_is_explicitly_incomplete(
    client, session, users, tmp_path, payload
):
    """Malformed and deeply nested reports return a diagnostic, not an empty score."""
    task = await _task(
        session, name="invalid-report", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    root = Path(trial.trial_uri.removeprefix("file://"))
    report = root / "verifier" / "grade_details.json"
    report.write_text(payload)
    _private(report)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "incomplete"
    assert response.json()["details"] is None
    assert response.json()["errors"]


async def test_stored_step_report_is_catalogued_and_normalized(tmp_path):
    """A shipped manifest exposes step reports with their own rubric companions."""
    import asyncio
    from pathlib import PurePosixPath

    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_api.services.run_outputs import StoredTree
    from ge_api.services.trial_artifacts import list_artifacts
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest

    root = tmp_path / "shipped"
    path = root / "trial/steps/research/verifier/grade_details.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "verifier_results": [
                    {"verifier_id": "city", "score": 1, "status": "ok"}
                ],
                "scoring_results": {"final_score": 1},
            }
        )
    )
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(root)
    entries = decode_layer_manifest(await read_layer_manifest(storage, stored.digest))
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("trial"),
        job_dir=PurePosixPath("."),
        agent_name="agent",
        tree=StoredTree(storage, {entry.path: entry for entry in entries}),
    )
    artifacts = await asyncio.to_thread(list_artifacts, resolved)
    names = [item.name for item in artifacts if item.kind == "reward-details"]
    assert names == ["steps/research/verifier/grade_details.json"]
    result = await asyncio.to_thread(
        normalize_retained_grading,
        resolved,
        names,
        {
            "steps/research/tests/grading_config.json": {
                "verifiers": [
                    {
                        "verifier_id": "city",
                        "verifier_values": {"criteria": "Step wording"},
                    }
                ],
            },
        },
    )
    assert (
        result.details["research/reward"]["criteria"][0]["description"]
        == "Step wording"
    )
    await resolved.aclose()


def test_truncated_grading_report_is_incomplete(tmp_path):
    """A bounded partial read must never masquerade as absent reasoning."""
    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES

    path = tmp_path / "verifier/reward-details.json"
    path.parent.mkdir()
    path.write_bytes(b" " * (MAX_DETAILS_BYTES + 1))
    _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="agent",
    )
    result = normalize_retained_grading(resolved, ["verifier/reward-details.json"], {})
    assert result.status == "incomplete"
    assert result.details is None
    assert result.errors


@pytest.mark.parametrize("stored", [False, True], ids=["local", "stored"])
@pytest.mark.parametrize("oversized", [False, True], ids=["within-limit", "over-limit"])
async def test_retained_grading_uses_detail_size_bound(tmp_path, stored, oversized):
    """Local and shipped reports use the ingest limit and still scrub explanations."""
    import asyncio
    from pathlib import PurePosixPath

    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_api.services.run_outputs import StoredTree
    from ge_api.services.trial_artifacts import list_artifacts, read_artifact
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES
    from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest

    root = tmp_path / "source"
    path = root / "trial/verifier/grade_details.json"
    path.parent.mkdir(parents=True)
    document = {
        "verifier_results": [
            {
                "verifier_id": "city",
                "score": 1,
                "status": "ok",
                "verifier_result_values": {"grade_rationale": f"Evidence {LEAKED}"},
            }
        ],
        "scoring_results": {"final_score": 1},
    }
    size = MAX_DETAILS_BYTES + 1 if oversized else MAX_ARTIFACT_BYTES + 1
    payload = json.dumps(document).encode()
    path.write_bytes(payload + b" " * (size - len(payload)))
    _private(path)
    tree = None
    if stored:
        storage = LocalFileStorage(tmp_path / "cas")
        layer = await storage.put_dir_layered(root)
        entries = decode_layer_manifest(
            await read_layer_manifest(storage, layer.digest)
        )
        tree = StoredTree(storage, {entry.path: entry for entry in entries})
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("trial") if stored else root / "trial",
        job_dir=PurePosixPath(".") if stored else root,
        agent_name="agent",
        tree=tree,
    )
    try:
        result = await asyncio.to_thread(
            normalize_retained_grading, resolved, ["verifier/grade_details.json"], {}
        )
        artifact = await asyncio.to_thread(
            read_artifact, resolved, "verifier/grade_details.json"
        )
        listing = await asyncio.to_thread(list_artifacts, resolved)
        listed = next(
            item for item in listing if item.name == "verifier/grade_details.json"
        )
        assert artifact is not None
        assert artifact.truncated == listed.truncated == oversized
        if oversized:
            assert result.status == "incomplete"
            assert result.details is None
            assert result.errors
        else:
            assert result.status == "available"
            assert result.errors == []
            reasoning = result.details["reward"]["criteria"][0]["reasoning"]
            assert "Evidence" in reasoning
            assert LEAKED not in reasoning
    finally:
        await resolved.aclose()


async def test_unused_native_companion_does_not_make_report_incomplete(
    client, session, users, tmp_path
):
    """A complete RewardKit report does not depend on a lower-priority native rubric."""
    task = await _task(
        session, name="report-precedence", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    root = Path(trial.trial_uri.removeprefix("file://")) / "verifier"
    (root / "reward-details.json").write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1,
                    "criteria": [{"id": "city", "value": 1, "weight": 1}],
                }
            }
        )
    )
    (root / "grade_details.json").write_text("{}")
    _private(root / "reward-details.json")
    _private(root / "grade_details.json")
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "available"
    assert response.json()["errors"] == []


async def test_step_companions_share_one_authorized_manifest_read(
    client, session, users, tmp_path, bundle_storage, monkeypatch
):
    """Several step rubrics share one manifest fetch and retain their own wording."""
    from unittest.mock import AsyncMock

    from ge_api.services import task_tree

    task = await _task(
        session, name="step-companions", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    root = Path(trial.trial_uri.removeprefix("file://"))
    task_root = tmp_path / "rubrics"
    for step in ("research", "delivery"):
        companion = task_root / "steps" / step / "tests/grading_config.json"
        companion.parent.mkdir(parents=True)
        companion.write_text(
            json.dumps(
                {
                    "verifiers": [
                        {
                            "verifier_id": "city",
                            "verifier_values": {"criteria": f"Wording for {step}"},
                        }
                    ]
                }
            )
        )
        report = root / "steps" / step / "verifier/grade_details.json"
        report.parent.mkdir(parents=True)
        report.write_text(
            json.dumps(
                {
                    "verifier_results": [
                        {"verifier_id": "city", "score": 1, "status": "ok"}
                    ],
                    "scoring_results": {"final_score": 1},
                }
            )
        )
        _private(report)
    task.archive_digest = (await bundle_storage.put_dir_layered(task_root)).digest
    await session.flush()
    import asyncio

    from ge_api.routers import trials

    active = peak = 0
    read_companion = trials.read_manifest_file

    async def tracked_read(*args, **kwargs):
        """Independent companion reads should overlap within the request limit."""
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return await read_companion(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(trials, "read_manifest_file", tracked_read)
    manifest_read = AsyncMock(wraps=task_tree.read_manifest)
    monkeypatch.setattr(task_tree, "read_manifest", manifest_read)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "available"
    assert manifest_read.await_count == 1
    assert peak == 2
    for step in ("research", "delivery"):
        assert (
            response.json()["details"][f"{step}/reward"]["criteria"][0]["description"]
            == f"Wording for {step}"
        )


@pytest.mark.parametrize("stored", [True, False], ids=["bundle", "no-bundle"])
async def test_grading_details_hold_no_connection_while_storage_reads(
    client, session, users, tmp_path, bundle_storage, monkeypatch, stored
):
    """Rubric, manifest and report reads wait on storage after the session is released,
    also when the task's bundle is unreadable (PR 1893 review, PR 1965 review)."""
    import asyncio
    import time

    import sqlalchemy as sa

    from ge_api.routers import trials
    from ge_api.services import task_tree
    from ge_api.testing import SuiteSession

    task = await _task(
        session, name="held-connection", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    root = Path(trial.trial_uri.removeprefix("file://"))
    companion = tmp_path / "held" / "steps" / "research" / "tests/grading_config.json"
    companion.parent.mkdir(parents=True)
    companion.write_text(
        json.dumps({"verifiers": [{"verifier_id": "city", "verifier_values": {}}]})
    )
    report = root / "steps" / "research" / "verifier/grade_details.json"
    report.parent.mkdir(parents=True)
    report.write_text(
        json.dumps(
            {
                "verifier_results": [
                    {"verifier_id": "city", "score": 1, "status": "ok"}
                ],
                "scoring_results": {"final_score": 1},
            }
        )
    )
    _private(report)
    task.archive_digest = (
        (await bundle_storage.put_dir_layered(tmp_path / "held")).digest
        if stored
        else None
    )
    await session.flush()

    # A session holds a connection from its first statement after a release until the
    # next release. The suite's shared connection only records the release, which is the
    # contract: production's AsyncSession.close returns the connection to the pool, so
    # the order of statements, releases and waits is what decides (PR 1965 review).
    events: list[tuple[str, float]] = []
    close = SuiteSession.close

    async def released(self):
        """Record a release of the session's connection."""
        events.append(("release", time.monotonic()))
        return await close(self)

    def statement(*_args) -> None:
        """Record one statement on the session's connection."""
        events.append(("statement", time.monotonic()))

    waits: list[tuple[float, float]] = []

    def slow(read):
        """Wrap one storage read in a fixed wait the test can find."""

        async def wrapped(*args, **kwargs):
            """Wait on the store, then read."""
            start = time.monotonic()
            await asyncio.sleep(0.2)
            waits.append((start, time.monotonic()))
            return await read(*args, **kwargs)

        return wrapped

    def blocked(read):
        """Wrap one report read, run in a worker thread, in a fixed wait."""

        def wrapped(*args, **kwargs):
            """Wait on the store in this thread, then read."""
            start = time.monotonic()
            time.sleep(0.2)
            waits.append((start, time.monotonic()))
            return read(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(SuiteSession, "close", released)
    monkeypatch.setattr(task_tree, "read_manifest", slow(task_tree.read_manifest))
    monkeypatch.setattr(trials, "read_manifest_file", slow(trials.read_manifest_file))
    monkeypatch.setattr(
        trials, "normalize_retained_grading", blocked(trials.normalize_retained_grading)
    )
    engine = session.bind.engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", statement)
    try:
        response = await client.get(
            f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", statement)
    assert response.status_code == 200, response.text
    # Manifest, rubric and report; with no bundle only the rubric attempt and report.
    assert len(waits) == (3 if stored else 2)
    held: list[tuple[float, float]] = []
    opened = None
    for kind, at in events + [("release", time.monotonic())]:
        if kind == "statement" and opened is None:
            opened = at
        elif kind == "release" and opened is not None:
            held.append((opened, at))
            opened = None
    overlap = sum(
        max(0.0, min(end, until) - max(start, since))
        for start, end in waits
        for since, until in held
    )
    assert overlap == 0, f"connection held {overlap * 1000:.0f} ms during storage waits"


async def test_trial_detail_holds_no_connection_while_storage_reads(
    client, session, users, tmp_path, api_app, monkeypatch
):
    """The owner's detail reads its regrade choices' bundles after the session is
    released, and the queries after them reconnect (PR 1893 review)."""
    import asyncio
    import time

    import sqlalchemy as sa

    from ge_api.db.tables import JobProviderPhase, TrialReward
    from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
    from ge_api.testing import SuiteSession

    store = api_app.state.services.storage
    task = await _task(session, name="stored", visibility=TaskVisibility.PRIVATE)
    bundle = tmp_path / "stored-bundle"
    bundle.mkdir()
    (bundle / "task.toml").write_text(
        'version = "1.0"\n\n[verifier]\ntimeout_sec = 60\n'
    )
    task.archive_digest = (await store.put_dir_layered(bundle)).digest
    trial = await _run(session, tmp_path, task=task, trial_name="stored__1")
    trial.finished_at = datetime.now(UTC)
    trial.harbor_payload = {"agent_result": {"n_input_tokens": 1}}
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=0.75,
            status="scored",
            kind=None,
        )
    )
    job = await session.get(JobSubmission, trial.job_id)
    snapshot = tmp_path / "stored-snapshot"
    snapshot.mkdir()
    os.rename(Path(job.output_dir) / trial.trial_name, snapshot / trial.trial_name)
    stored = await store.put_dir_layered(snapshot)
    job.output_dir = f"/other-host/cli-cache/{stored.digest.replace(':', '-')}"
    # A worker-local lane regrades from the tree it shipped, so the owner's detail
    # reads its regrade choices.
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase=LOCAL_SHIP_PHASE,
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest=stored.digest,
        )
    )
    # A real close detaches every object and rolls back what is not committed; the
    # suite's shared session only keeps what the test wrote, so that is committed.
    await session.commit()
    session.expunge_all()
    url = f"/trials/{trial.trial_id}"
    events: list[tuple[str, float]] = []
    waits: list[tuple[float, float]] = []
    callers: list[str] = []

    def caller() -> str:
        """The application frames that asked for this storage read."""
        import traceback

        return " < ".join(
            f"{frame.name}:{frame.lineno}"
            for frame in reversed(traceback.extract_stack())
            if "/ge_api/" in frame.filename or "/ge_core/" in frame.filename
        )

    async def released(self):
        """Close as production does: detach every object, roll back, then release."""
        self._session.expunge_all()
        await self._session.rollback()
        events.append(("release", time.monotonic()))

    def statement(*_args) -> None:
        """Record one statement on the session's connection."""
        events.append(("statement", time.monotonic()))

    def slow(read):
        """Wrap one storage read in a fixed wait the test can find."""
        if asyncio.iscoroutinefunction(read):

            async def waited(*args, **kwargs):
                """Wait on the store, then read."""
                start = time.monotonic()
                await asyncio.sleep(0.02)
                waits.append((start, time.monotonic()))
                callers.append(caller())
                return await read(*args, **kwargs)

            return waited

        def blocked(*args, **kwargs):
            """Wait on the store in this thread, then read."""
            start = time.monotonic()
            time.sleep(0.02)
            waits.append((start, time.monotonic()))
            callers.append(caller())
            return read(*args, **kwargs)

        return blocked

    monkeypatch.setattr(SuiteSession, "close", released)
    for name in ("get_prefix", "exists", "stat", "open_reader", "read_range"):
        monkeypatch.setattr(store, name, slow(getattr(store, name)))
    engine = session.bind.engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", statement)
    try:
        response = await client.get(url, headers=as_user(RUNNER))
    finally:
        sa.event.remove(engine, "before_cursor_execute", statement)
    assert response.status_code == 200, response.text
    held: list[tuple[float, float]] = []
    opened = None
    for kind, at in [*events, ("release", time.monotonic())]:
        if kind == "statement" and opened is None:
            opened = at
        elif kind == "release" and opened is not None:
            held.append((opened, at))
            opened = None
    overlapping = [
        who
        for (start, end), who in zip(waits, callers, strict=True)
        if any(min(end, until) > max(start, since) for since, until in held)
    ]
    assert response.json()["grading_task_versions"], response.json()
    assert waits
    assert overlapping == [], "\n".join(overlapping)
    # The bundle reads are cached now, so this answer comes from the queries alone.
    assert (await client.get(url, headers=as_user(RUNNER))).json() == response.json()


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
async def test_nonfinite_retained_report_is_incomplete(
    client, session, users, tmp_path, number
):
    """Nonfinite retained values produce a diagnostic instead of a broken response."""
    task = await _task(
        session, name="nonfinite-report", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    path = (
        Path(trial.trial_uri.removeprefix("file://")) / "verifier/reward-details.json"
    )
    path.write_text('{"reward":{"score":' + number + ',"criteria":[]}}')
    _private(path)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "incomplete"
    assert response.json()["details"] is None
    assert response.json()["errors"]


def test_step_scan_race_preserves_root_artifact_catalog(tmp_path, monkeypatch):
    """A disappearing local steps directory must not hide safe root reports."""
    from ge_api.services.trial_artifacts import list_artifacts, read_artifact

    (tmp_path / "steps").mkdir()
    path = tmp_path / "verifier/reward-details.json"
    path.parent.mkdir()
    path.write_text('{"reward":{"score":1,"criteria":[]}}')
    _private(path)
    original = Path.iterdir

    def disappearing(self):
        """Model a purge between the directory check and scan."""
        if self == tmp_path / "steps":
            raise FileNotFoundError("steps were removed")
        return original(self)

    monkeypatch.setattr(Path, "iterdir", disappearing)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    assert "verifier/reward-details.json" in [
        entry.name for entry in list_artifacts(resolved)
    ]
    assert read_artifact(resolved, "verifier/reward-details.json") is not None


@pytest.mark.parametrize("step", [None, "research"])
@pytest.mark.parametrize(
    "payload", ["not json", " " * (8 * 1024 * 1024 + 1)], ids=["malformed", "oversized"]
)
def test_selected_invalid_report_never_falls_back(tmp_path, step, payload):
    """The first present format owns a directory even when it cannot be read."""
    from ge_api.services.retained_grading import normalize_retained_grading

    directory = f"steps/{step}/verifier" if step else "verifier"
    root = tmp_path / directory
    root.mkdir(parents=True)
    names = [f"{directory}/reward-details.json", f"{directory}/assertion_results.json"]
    for name, content in zip(
        names, [payload, '[{"type":"stale","passed":true}]'], strict=True
    ):
        path = tmp_path / name
        path.write_text(content)
        _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    result = normalize_retained_grading(resolved, names, {})
    assert result.status == "incomplete"
    assert result.sources == names[:1]
    assert result.details is None


def test_retained_check_text_matches_ingested_text(tmp_path):
    """Structured descriptions and long text have the same representation as indexes."""
    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_core.harbor.reward_details import parse_reward_details
    from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS

    payload = [{"type": "check", "passed": True, "params": {"expected": "é" * 9000}}]
    path = tmp_path / "verifier/assertion_results.json"
    path.parent.mkdir()
    path.write_text(json.dumps(payload))
    _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    converter = next(
        row for row in VERIFIER_DETAIL_FORMATS if row.filename == path.name
    )
    expected = parse_reward_details(converter.convert(payload, None))[0]
    result = normalize_retained_grading(
        resolved, ["verifier/assertion_results.json"], {}
    )
    assert result.status == "available"
    assert (
        result.details[expected.dimension]["criteria"][0]["description"]
        == expected.description
    )


async def test_grading_read_never_expands_output_archives(
    client, session, users, tmp_path, monkeypatch
):
    """Fetching verifier explanations does not stream unrelated output archives."""
    from ge_api.services import trial_artifacts

    task = await _task(
        session, name="grading-with-archive", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    root = Path(trial.trial_uri.removeprefix("file://"))
    _write_output_archive(root)
    path = root / "verifier/reward-details.json"
    path.write_text('{"reward":{"score":1,"criteria":[]}}')
    _private(path)

    def refuse_archive(*args, **kwargs):
        """Archive discovery is unrelated to grading report discovery."""
        pytest.fail("grading read expanded output archives")

    monkeypatch.setattr(trial_artifacts, "_archive_members", refuse_archive)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "available"


@pytest.mark.parametrize("as_components", [False, True])
def test_retained_criterion_text_bounds_preserve_errors(tmp_path, as_components):
    """Text normalization retains errored evidence without applying score admission."""
    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_core.harbor.reward_details import bounded_reward_text

    fields = {
        name: {"text": "é" * 9000}
        for name in ("name", "raw", "reasoning", "description", "error")
    }
    criterion = {"id": "check", "value": None, "weight": 1, **fields}
    detail = {"score": 0, "criteria": [criterion]}
    path = tmp_path / "verifier/reward-details.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "reward": [detail] if as_components else detail,
                "foreign": {"custom": [1, 2]},
            }
        )
    )
    _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    result = normalize_retained_grading(resolved, ["verifier/reward-details.json"], {})
    assert result.status == "available"
    normalized = (
        result.details["reward"][0] if as_components else result.details["reward"]
    )
    assert normalized["criteria"][0] == {
        "id": "check",
        "value": None,
        "weight": 1,
        **{name: bounded_reward_text(value) for name, value in fields.items()},
    }
    assert result.details["foreign"] == {"custom": [1, 2]}


@pytest.mark.parametrize("count_limit,byte_limit", [(1, 10000), (32, 1000)])
async def test_grading_request_bounds_reports_and_companions(
    client,
    session,
    users,
    tmp_path,
    bundle_storage,
    monkeypatch,
    count_limit,
    byte_limit,
):
    """A request budgets report and companion payloads before fetching either."""
    from ge_api.routers import trials
    from ge_api.services import retained_grading

    task = await _task(
        session, name="bounded-grading", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    root = Path(trial.trial_uri.removeprefix("file://"))
    task_root = tmp_path / "bounded-rubrics"
    for step in ("a", "b", "c"):
        report = root / "steps" / step / "verifier/grade_details.json"
        report.parent.mkdir(parents=True)
        report.write_text(
            json.dumps(
                {
                    "verifier_results": [
                        {"verifier_id": "city", "score": 1, "status": "ok"}
                    ],
                    "scoring_results": {"final_score": 1},
                }
            )
            + " " * 200
        )
        _private(report)
        companion = task_root / "steps" / step / "tests/grading_config.json"
        companion.parent.mkdir(parents=True)
        companion.write_text(
            json.dumps(
                {
                    "verifiers": [
                        {
                            "verifier_id": "city",
                            "verifier_values": {"criteria": "Retained wording"},
                        }
                    ]
                }
            )
            + " " * 200
        )
    task.archive_digest = (await bundle_storage.put_dir_layered(task_root)).digest
    await session.flush()
    monkeypatch.setattr(trials, "MAX_GRADING_REPORTS", count_limit, raising=False)
    monkeypatch.setattr(trials, "MAX_GRADING_READ_BYTES", byte_limit, raising=False)
    reads = []
    report_read = retained_grading.read_artifact
    companion_read = trials.read_manifest_file

    def read_report(resolved, name, **kwargs):
        """Record report bytes before the actual bounded read."""
        reads.append(("report", (root / name).stat().st_size))
        return report_read(resolved, name, **kwargs)

    async def read_companion(storage, entries, path, **kwargs):
        """Record companion bytes before the actual bounded read."""
        reads.append(
            ("companion", next(entry.size for entry in entries if entry.path == path))
        )
        return await companion_read(storage, entries, path, **kwargs)

    monkeypatch.setattr(retained_grading, "read_artifact", read_report)
    monkeypatch.setattr(trials, "read_manifest_file", read_companion)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert sum(size for _, size in reads) <= byte_limit
    assert sum(kind == "report" for kind, _ in reads) <= count_limit
    assert response.json()["status"] == "incomplete"
    assert any("budget" in error for error in response.json()["errors"])
    assert response.json()["details"]


@pytest.mark.parametrize("companion_content", [None, b"not json", b"\xff"])
async def test_selected_native_report_keeps_text_when_companion_is_unreadable(
    client, session, users, tmp_path, bundle_storage, companion_content
):
    """Unreadable companions preserve report explanations with a diagnostic."""
    task = await _task(
        session, name="missing-rubric", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    task_root = tmp_path / "unreadable-rubric"
    (task_root / "tests").mkdir(parents=True)
    (task_root / "task.toml").write_text('name = "native"')
    if companion_content is not None:
        (task_root / "tests/grading_config.json").write_bytes(companion_content)
    task.archive_digest = (await bundle_storage.put_dir_layered(task_root)).digest
    await session.flush()
    report = (
        Path(trial.trial_uri.removeprefix("file://")) / "verifier/grade_details.json"
    )
    report.write_text(
        json.dumps(
            {
                "verifier_results": [
                    {
                        "verifier_id": "city",
                        "score": 1,
                        "status": "ok",
                        "verifier_result_values": {
                            "grade_rationale": "Recorded rationale"
                        },
                    }
                ],
                "scoring_results": {"final_score": 1},
            }
        )
    )
    _private(report)
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "incomplete"
    assert (
        response.json()["details"]["reward"]["criteria"][0]["reasoning"]
        == "Recorded rationale"
    )
    assert any(
        "rubric could not be loaded" in error for error in response.json()["errors"]
    )


# Review (PR 1899), shown invalid: the masking cases stay in this module. It was 3,730
# lines before them, CLAUDE.md sets no file length, and they run on this file's own
# trial, run-folder and shipping helpers, which a split would have to move too.
async def test_every_file_route_masks_the_runs_opaque_credential(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: a saved key with no vendor prefix, echoed into a run's files, is masked
    by exact value on every route that serves those files, not only by shape."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(session, name="opaque", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    echoed = f"calling the endpoint with X-Api-Key: {opaque}\n"
    (trial_dir / "agent" / f"{AGENT}.txt").write_text(echoed)
    (trial_dir / "verifier" / "test-stdout.txt").write_text(echoed)
    (trial_dir / "agent" / f"notes-{opaque}.txt").write_text("named\n")
    _private(trial_dir / "agent" / f"notes-{opaque}.txt")
    grade = {"verifier_id": "city", "score": 1, "status": "ok"}
    grade["verifier_result_values"] = {"grade_rationale": echoed}
    (trial_dir / "verifier" / "grade_details.json").write_text(
        json.dumps({"verifier_results": [grade], "scoring_results": {"final_score": 1}})
    )
    _write_output_archive(trial_dir, payload=echoed.encode())
    manifest = trial_dir / "artifacts" / "manifest.json"
    (trial_dir / "artifacts" / "final.md").write_text(echoed)
    _private(trial_dir / "artifacts" / "final.md")
    rows = json.loads(manifest.read_text())
    rows.append(
        {**rows[0], "source": "/logs/final.md", "destination": "artifacts/final.md"}
    )
    manifest.write_text(json.dumps(rows))
    member = {"archive": "artifacts/tmp/apex_final.tar.gz", "member": "app/answer.md"}
    stdout = {"path": "widget__abc1234/verifier/test-stdout.txt"}
    requests = [
        (f"artifacts/agent/{AGENT}.txt", None),
        (f"artifacts/agent/{AGENT}.txt/download", None),
        ("artifacts/artifacts/final.md/download", None),
        ("outputs/content", member),
        ("outputs/download", member),
        ("files/content", stdout),
        ("files/download", stdout),
        ("grading-details", None),
    ]

    for route, params in requests:
        response = await client.get(
            f"/trials/{trial.trial_id}/{route}", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 200, (route, response.text)
        assert opaque not in response.text, route
        assert "calling the endpoint" in response.text, route
    archive = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )
    assert archive.status_code == 200, archive.text
    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        packed = b"".join(
            bundle.extractfile(entry).read()  # type: ignore[union-attr]
            for entry in bundle.getmembers()
            if entry.isfile()
        )
    assert opaque.encode() not in packed and b"calling the endpoint" in packed
    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        assert not any(opaque in name for name in bundle.getnames())
    listing = await client.get(
        f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
    )
    assert listing.status_code == 200, listing.text
    assert opaque not in listing.text and "test-stdout.txt" in listing.text


async def test_binary_downloads_mask_the_runs_opaque_credential(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: the three downloads that serve a file's bytes as they are mask a saved key
    with no vendor prefix and keep the bytes around it."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    blob = b"\x00\xffkey=" + opaque.encode() + b"\x01\xfe"
    task = await _task(session, name="opaquebin", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    _write_output_archive(trial_dir, binary=blob)
    for path in (
        trial_dir / "artifacts" / "result.bin",
        trial_dir / "agent" / "dump.bin",
    ):
        path.write_bytes(blob)
        _private(path)
    manifest = trial_dir / "artifacts" / "manifest.json"
    rows = json.loads(manifest.read_text())
    rows.append(
        {**rows[0], "source": "/logs/result.bin", "destination": "artifacts/result.bin"}
    )
    manifest.write_text(json.dumps(rows))
    member = {"archive": "artifacts/tmp/apex_final.tar.gz", "member": "app/result.bin"}
    requests = [
        ("outputs/download", member),
        ("artifacts/artifacts/result.bin/download", None),
        ("files/download", {"path": "widget__abc1234/agent/dump.bin"}),
    ]

    for route, params in requests:
        response = await client.get(
            f"/trials/{trial.trial_id}/{route}", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 200, (route, response.text)
        assert opaque.encode() not in response.content, route
        assert response.content.startswith(b"\x00\xffkey=["), route
        assert response.content.endswith(b"]\x01\xfe"), route


def test_a_tail_cut_inside_an_encoded_saved_key_shows_none_of_the_key() -> None:
    """A preview whose first byte falls inside a JSON-encoded copy of a saved key, at
    any depth and any byte, drops what is left of that copy."""
    from ge_api.services.trial_artifacts import _scrubbed_tail
    from ge_core.scrubber import Scrubber

    key = 'Qx7v"R2\\mT9p\u00e9Lw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM'
    run = Scrubber([key])
    for ensure_ascii in (False, True):
        form = key
        for _depth in range(3):
            form = json.dumps(form, ensure_ascii=ensure_ascii)[1:-1]
            payload = f"{form}\nlast line\n".encode()
            for cut in range(1, len(form.encode())):
                assert _scrubbed_tail(payload[cut:], True, run) == "\nlast line\n"


async def test_a_downloaded_trajectory_masks_the_runs_opaque_credential(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: a saved key with no vendor prefix inside a trajectory's JSON string is
    masked in the streamed download, which stays valid JSON."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(session, name="opaque-json", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    recorded = json.loads(trajectory.read_text())
    step = {"step_id": 1, "source": "agent", "message": f"X-Api-Key: {opaque} sent"}
    trajectory.write_text(json.dumps({**recorded, "steps": [step]}))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert opaque not in response.text
    [served] = response.json()["steps"]
    assert served == {**step, "message": "X-Api-Key: [redacted:credential] sent"}


async def test_a_long_clean_trajectory_download_keeps_its_envelope(
    client, api_app, session, users, tmp_path
) -> None:
    """A large clean ATIF download keeps its metadata and steps intact."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.benchmark_agents.artifacts import messages_to_atif

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="long-clean-atif", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = messages_to_atif(
        [
            {
                "role": "assistant",
                "content": "checking the file " + "x" * (span + 500),
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": "tool result " + "x" * (span + 500),
            },
            {
                "role": "assistant",
                "content": "ordinary content " + "x" * (span + 500),
            },
        ],
        name="codex",
        model="test-model",
        revision="1.0",
        session="session-2449",
        status="completed",
        usage={},
        tool_definitions=[],
    )
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert response.json() == document


async def test_download_keeps_over_span_function_parameter_schemas_and_masks_defaults(
    client, api_app, session, users, tmp_path
) -> None:
    """Direct and wrapped tool schemas retain structure and mask nested credentials."""
    from jsonschema import Draft7Validator, Draft202012Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    dependent_required = [f"dependent_{index:03d}" for index in range(16)]
    oversized_login = {
        **saved_login,
        "extra_metadata": "x" * (span + 500),
    }
    task = await _task(
        session, name="long-tool-schemas", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "dependentRequired": {"request": dependent_required},
                    "description": "x" * (span + 500),
                    "default": oversized_login,
                    "properties": {
                        "request": {
                            "type": "object",
                            "description": "x" * (span + 500),
                            "default": saved_login,
                            "properties": {"path": {"type": "string"}},
                        },
                        "object_items": {
                            "type": "array",
                            "items": {
                                "description": "x" * (span + 500),
                                "default": saved_login,
                            },
                        },
                    },
                    "allOf": [
                        {
                            "properties": {
                                "filter": {
                                    "type": "object",
                                    "default": saved_login,
                                }
                            }
                        }
                    ],
                    "dependencies": {
                        "request": {
                            "description": "x" * (span + 500),
                            "properties": {"session": {"default": saved_login}},
                        },
                        "path": ["basePath"],
                    },
                },
            },
        },
        {
            "type": "function",
            "name": "search_files",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "object",
                        "description": "x" * (span + 500),
                        "default": saved_login,
                    },
                    "array_items": {
                        "type": "array",
                        "items": [
                            {
                                "description": "x" * (span + 500),
                                "default": saved_login,
                            }
                        ],
                    },
                },
            },
        },
    ]
    trajectory.write_text(json.dumps(document))
    expected_document = json.loads(trajectory.read_text())
    expected_function = expected_document["agent"]["tool_definitions"][0]["function"]
    expected_function["parameters"]["default"] = "[redacted:credential]"
    expected_function["parameters"]["properties"]["request"]["default"] = (
        "[redacted:credential]"
    )
    expected_function["parameters"]["properties"]["object_items"]["items"][
        "default"
    ] = "[redacted:credential]"
    expected_function["parameters"]["allOf"][0]["properties"]["filter"]["default"] = (
        "[redacted:credential]"
    )
    expected_function["parameters"]["dependencies"]["request"]["properties"]["session"][
        "default"
    ] = "[redacted:credential]"
    expected_document["agent"]["tool_definitions"][1]["parameters"]["properties"][
        "query"
    ]["default"] = "[redacted:credential]"
    expected_document["agent"]["tool_definitions"][1]["parameters"]["properties"][
        "array_items"
    ]["items"][0]["default"] = "[redacted:credential]"

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result == expected_document
    assert result["agent"]["tool_definitions"][0]["function"]["parameters"][
        "dependentRequired"
    ] == {"request": dependent_required}
    Draft202012Validator.check_schema(
        result["agent"]["tool_definitions"][0]["function"]["parameters"]
    )
    Draft7Validator.check_schema(result["agent"]["tool_definitions"][1]["parameters"])


async def test_download_fails_closed_on_duplicate_key_credential_objects(
    client, api_app, session, users, tmp_path
) -> None:
    """Duplicate-key objects fail closed when they could conceal a saved credential."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="duplicate-key-credential", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {"name": "read_file", "duplicate_saved_login": None},
        }
    ]
    serialized = json.dumps(document)
    placeholder = '"duplicate_saved_login": null'
    duplicate_login = (
        '{"refresh_token":'
        + json.dumps("x" * (span + 1))
        + ',"refresh_token":'
        + json.dumps(saved_login["refresh_token"])
        + ',"account":'
        + json.dumps(saved_login["account"])
        + ',"email":'
        + json.dumps(saved_login["email"])
        + "}"
    )
    assert json.loads(duplicate_login) == saved_login
    assert serialized.count(placeholder) == 1
    trajectory.write_text(
        serialized.replace(placeholder, '"duplicate_saved_login":' + duplicate_login)
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert (
        response.json()["agent"]["tool_definitions"][0]["function"][
            "duplicate_saved_login"
        ]
        == "[redacted:credential]"
    )
    assert "acct-1" not in response.text
    assert "someone@example.com" not in response.text


async def test_download_preserves_explicit_draft_3_dependency_strings(
    client, api_app, session, users, tmp_path
) -> None:
    """Only explicitly declared Draft 3 dependency strings retain property names."""
    from jsonschema import Draft3Validator, Draft7Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    parameters = {
        "dependencies": {"credit_card": "billing_address"},
        "$schema": Draft3Validator.META_SCHEMA["$schema"],
        "type": "object",
        "properties": {
            "credit_card": {"type": "string"},
            "billing_address": {"type": "string"},
        },
    }
    newer_parameters = {
        "$schema": Draft7Validator.META_SCHEMA["$schema"],
        "type": "object",
        "dependencies": {"credit_card": "billing_address"},
    }
    task = await _task(
        session, name="draft-3-dependency-string", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {"name": "billing", "parameters": parameters},
        },
        {"name": "newer", "parameters": newer_parameters},
    ]
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    definitions = response.json()["agent"]["tool_definitions"]
    result = definitions[0]["function"]["parameters"]
    assert result["dependencies"] == {"credit_card": "billing_address"}
    Draft3Validator.check_schema(result)
    instance = {"credit_card": "4111", "billing_address": "street"}
    original_validator = Draft3Validator(parameters)
    downloaded_validator = Draft3Validator(result)
    assert original_validator.is_valid(instance)
    assert downloaded_validator.is_valid(instance)
    assert not downloaded_validator.is_valid({"credit_card": "4111"})
    assert definitions[1]["parameters"]["dependencies"]["credit_card"] == (
        "[redacted:credential]"
    )


async def test_download_keeps_over_span_step_metrics_and_call_details(
    client, api_app, session, users, tmp_path
) -> None:
    """Over-span step metadata streams with nested credentials masked."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.benchmark_agents.artifacts import messages_to_atif

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="oversized-step-metadata", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = messages_to_atif(
        [
            {
                "role": "assistant",
                "content": "read file",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            }
        ],
        name="codex",
        model="test-model",
        revision="1.0",
        session="session-2449",
        status="completed",
        usage={},
        tool_definitions=[],
    )
    long_value = "x" * (span + 500)
    document["steps"][0]["metrics"] = {
        "prompt_tokens": 123,
        "completion_tokens": 45,
        "extra": {"source": long_value},
    }
    document["steps"][0]["tool_calls"][0]["extra"] = {
        "raw_payload": long_value,
        "saved_login": saved_login,
    }
    document["steps"][0].setdefault("extra", {})["tool_call_details"] = {
        "call-1": {
            "raw_arguments": long_value,
            "item_type": "custom_tool_call",
            "status": "completed",
            "saved_login": saved_login,
        }
    }
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result_step = response.json()["steps"][0]
    assert result_step["metrics"] == document["steps"][0]["metrics"]
    assert result_step["tool_calls"][0]["extra"]["raw_payload"] == long_value
    assert result_step["tool_calls"][0]["extra"]["saved_login"] == (
        "[redacted:credential]"
    )
    assert result_step["extra"]["tool_call_details"]["call-1"]["raw_arguments"] == (
        long_value
    )
    assert result_step["extra"]["tool_call_details"]["call-1"]["saved_login"] == (
        "[redacted:credential]"
    )


async def test_download_keeps_over_span_draft_7_dependency_arrays(
    client, api_app, session, users, tmp_path
) -> None:
    """An over-span Draft 7 dependency list survives with credentials still masked."""
    from jsonschema import Draft7Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    dependency_names = [f"dependent_{index:03d}" for index in range(16)]
    parameters = {
        "type": "object",
        "description": "x" * (span + 500),
        "dependencies": {"request": dependency_names},
        "properties": {"auth": {"default": saved_login}},
    }
    task = await _task(
        session, name="long-draft-7-dependencies", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {"name": "dependent", "parameters": parameters},
        }
    ]
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()["agent"]["tool_definitions"][0]["function"]["parameters"]
    assert result["dependencies"]["request"] == dependency_names
    assert result["properties"]["auth"]["default"] == "[redacted:credential]"
    Draft7Validator.check_schema(result)


async def test_download_masks_invalid_scalar_values_in_schema_maps(
    client, api_app, session, users, tmp_path
) -> None:
    """Invalid scalar members in schema maps are redacted in streamed trajectories."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    parameters = {"type": "object"}
    for keyword in ("$defs", "dependencies", "dependentRequired", "properties"):
        parameters[keyword] = {**saved_login, "padding": "x" * (span + 500)}
    parameters["$defs"]["always"] = True
    parameters["dependencies"]["always"] = False
    parameters["dependentRequired"]["request"] = ["allowed"]
    parameters["properties"]["enabled"] = True

    task = await _task(
        session, name="invalid-schema-maps", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {"type": "function", "function": {"name": "invalid", "parameters": parameters}}
    ]
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()["agent"]["tool_definitions"][0]["function"]["parameters"]
    for keyword in ("$defs", "dependencies", "dependentRequired", "properties"):
        assert result[keyword]["refresh_token"] != saved_login["refresh_token"]
        assert result[keyword]["account"] == "[redacted:credential]"
        assert result[keyword]["email"] == "[redacted:credential]"
        assert result[keyword]["padding"] == "[redacted:credential]"
    assert result["$defs"]["always"] is True
    assert result["dependencies"]["always"] is False
    assert result["dependentRequired"]["request"] == ["allowed"]
    assert result["properties"]["enabled"] is True


async def test_download_keeps_over_span_schema_value_arrays_and_masks_enum_objects(
    client, api_app, session, users, tmp_path
) -> None:
    """A schema keeps over-span value arrays and masks credentials in array data."""
    from jsonschema import Draft202012Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {"refresh_token": "x", "account": "acct-1", "email": "s@x"}
    span = len(json.dumps(saved_login, separators=(",", ":")))
    credential = json.dumps(saved_login)
    examples = [saved_login, *[f"example_{index:03d}" for index in range(16)]]
    task = await _task(
        session, name="long-schema-value-arrays", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    schema = {
        "type": ["null", "boolean", "object", "array", "number", "integer", "string"],
        "required": [
            "property_name_0001",
            "property_name_0002",
            "property_name_0003",
            "property_name_0004",
        ],
        "enum": [
            saved_login,
            {
                "properties": {"saved": {"default": saved_login}},
                "padding": "x" * (span + 50),
            },
            "x" * (span + 50),
        ],
        "examples": examples,
    }
    document["agent"]["tool_definitions"] = [
        {"type": "function", "name": "direct", "parameters": schema},
        {
            "type": "function",
            "function": {"name": "wrapped", "parameters": schema},
        },
    ]
    trajectory.write_text(json.dumps(document))
    expected_document = json.loads(trajectory.read_text())
    for definition in expected_document["agent"]["tool_definitions"]:
        parameters = (
            definition.get("parameters") or definition["function"]["parameters"]
        )
        parameters["enum"] = [
            "[redacted:credential]",
            "[redacted:credential]",
            "x" * (span + 50),
        ]
        parameters["examples"] = ["[redacted:credential]", *examples[1:]]

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result == expected_document
    for definition in result["agent"]["tool_definitions"]:
        parameters = (
            definition.get("parameters") or definition["function"]["parameters"]
        )
        Draft202012Validator.check_schema(parameters)


async def test_download_masks_credentials_in_over_span_property_schemas(
    client, api_app, session, users, tmp_path
) -> None:
    """Over-span property schemas fail closed without exposing saved credentials."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {"refresh_token": "x", "account": "acct-1", "email": "s@x"}
    span = len(json.dumps(saved_login, separators=(",", ":")))
    credential = json.dumps(saved_login)
    task = await _task(
        session,
        name="over-span-property-schema-credential",
        visibility=TaskVisibility.PRIVATE,
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "early_credential_schema": {
                            **saved_login,
                            "padding": "x" * (span + 50),
                        },
                        "late_credential_schema": {
                            "description": "x" * (span + 50),
                            **saved_login,
                        },
                    },
                },
            },
        }
    ]
    trajectory.write_text(json.dumps(document))
    expected_document = json.loads(trajectory.read_text())
    parameters = expected_document["agent"]["tool_definitions"][0]["function"][
        "parameters"
    ]
    parameters["properties"] = {
        "early_credential_schema": "[redacted:credential]",
        "late_credential_schema": {
            "description": "x" * (span + 50),
            "refresh_token": "[redacted:credential]",
            "account": "[redacted:credential]",
            "email": "[redacted:credential]",
        },
    }

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert "acct-1" not in response.text
    assert "s@x" not in response.text
    assert response.json() == expected_document


def test_a_tail_cut_inside_a_character_of_a_saved_key_shows_none_of_the_key() -> None:
    """TM-03: a preview window cut between the bytes of a key's character still
    drops the end of that key."""
    from ge_api.services.trial_artifacts import _scrubbed_tail
    from ge_core.scrubber import Scrubber

    key = "\u00e9Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    payload = f"{key}\nlast line\n".encode()[1:]

    assert _scrubbed_tail(payload, True, Scrubber([key])) == "\nlast line\n"


async def test_files_are_withheld_when_the_runs_credentials_cannot_be_masked(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: with no exact scrubber a file, and the names a listing serves, are
    refused rather than served shape-only."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    task = await _task(session, name="unmaskable", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await record_job_log_redaction_context(
        session,
        api_app.state.services.secrets,
        trial.job_id,
        [],
        diagnostics_unavailable=True,
    )
    await session.commit()
    stdout = {"path": "widget__abc1234/verifier/test-stdout.txt"}

    for route, params in [
        (f"artifacts/agent/{AGENT}.txt/download", None),
        ("files/content", stdout),
        ("files/archive", None),
        ("files", None),
        ("artifacts", None),
    ]:
        response = await client.get(
            f"/trials/{trial.trial_id}/{route}", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 503, (route, response.text)


async def test_no_route_names_a_file_after_the_runs_opaque_credential(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: an output file, an archive member or a run file named after a saved key
    is left out of every listing and refused when asked for by name."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(session, name="opaque-names", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    (trial_dir / "agent" / f"notes-{opaque}.txt").write_text("named\n")
    _private(trial_dir / "agent" / f"notes-{opaque}.txt")
    _write_output_archive(trial_dir, payload=b"kept\n")
    archive = trial_dir / "artifacts" / "tmp" / "apex_final.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name in ("app/answer.md", f"app/{opaque}.md"):
            member = tarfile.TarInfo(name)
            member.size = 5
            bundle.addfile(member, io.BytesIO(b"kept\n"))
    (trial_dir / "artifacts" / f"out-{opaque}.md").write_text("kept\n")
    _private(trial_dir / "artifacts" / f"out-{opaque}.md")
    manifest = trial_dir / "artifacts" / "manifest.json"
    rows = json.loads(manifest.read_text())
    named = f"artifacts/out-{opaque}.md"
    rows.append({**rows[0], "source": f"/logs/out-{opaque}.md", "destination": named})
    manifest.write_text(json.dumps(rows))
    base = f"/trials/{trial.trial_id}"

    listing = await client.get(f"{base}/artifacts", headers=as_user(RUNNER))

    assert listing.status_code == 200, listing.text
    assert opaque not in listing.text
    assert "apex_final.tar.gz" in listing.text and "app/answer.md" in listing.text
    archive_name = "artifacts/tmp/apex_final.tar.gz"
    member = {"archive": archive_name, "member": f"app/{opaque}.md"}
    run_file = {"path": f"widget__abc1234/agent/notes-{opaque}.txt"}
    for route, params in [
        (f"artifacts/{named}", None),
        (f"artifacts/{named}/download", None),
        ("outputs/content", member),
        ("outputs/download", member),
        ("files/content", run_file),
        ("files/download", run_file),
    ]:
        response = await client.get(
            f"{base}/{route}", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 404, (route, response.status_code)
        assert opaque not in response.headers.get("content-disposition", ""), route
    kept = await client.get(
        f"{base}/outputs/content",
        params={"archive": archive_name, "member": "app/answer.md"},
        headers=as_user(RUNNER),
    )
    assert kept.status_code == 200 and "kept" in kept.text


async def test_a_shipped_run_lists_no_file_or_folder_named_after_a_saved_key(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: a shipped run's manifest listing, by route or by page, leaves out the
    files and folders named after a saved key, and holds no database connection."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_api.services.trial_artifacts import (
        resolve_trial_artifacts,
        run_file_pages,
    )
    from ge_core.ports.identity import Principal, Role

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(
        session, name="opaque-shipped", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    secrets = api_app.state.services.secrets
    await record_job_log_redaction_context(session, secrets, trial.job_id, [opaque])
    (trial_dir / "agent" / f"notes-{opaque}.txt").write_text("named\n")
    (trial_dir / "agent" / f"dir-{opaque}").mkdir()
    (trial_dir / "agent" / f"dir-{opaque}" / "inner.txt").write_text("inner\n")
    agent = f"{trial.trial_name}/agent"
    await _ship_run_folder(session, api_app, tmp_path, trial)
    await session.commit()
    try:
        listings = [
            await client.get(
                f"/trials/{trial.trial_id}/files",
                params=params,
                headers=as_user(RUNNER),
            )
            for params in (None, {"directory": agent})
        ]
        resolved = await resolve_trial_artifacts(
            session,
            Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
            trial.trial_id,
            lane_output_storage=api_app.state.lane_output_storage,
            secrets=secrets,
        )
        assert resolved is not None and resolved.tree is not None
        released = not session.in_transaction()
        paged = run_file_pages(resolved)(agent)
        await resolved.aclose()
    finally:
        del api_app.state.lane_output_storage

    for listing in listings:
        assert listing.status_code == 200, listing.text
        assert opaque not in listing.text
    assert f"{agent}/sessions" in listings[1].json()["directories"]
    assert opaque not in paged.model_dump_json()
    assert paged.directories == [f"{agent}/sessions"]
    assert released


async def test_a_shipped_runs_root_log_is_left_out_when_its_name_is_a_saved_key(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: the stored tree's root `harbor.log`, listed where the job folder has
    none, passes the same name check as every other row."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    task = await _task(session, name="root-log-key", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, ["harbor.log"]
    )
    await _ship_run_folder(session, api_app, tmp_path, trial)
    await session.commit()
    try:
        listing = await client.get(
            f"/trials/{trial.trial_id}/files", headers=as_user(RUNNER)
        )
    finally:
        del api_app.state.lane_output_storage

    assert listing.status_code == 200, listing.text
    paths = [row["path"] for row in listing.json()["files"]]
    assert "config.json" in paths and "harbor.log" not in paths


async def test_the_run_folder_archive_never_names_a_file_after_a_saved_key(
    client, api_app, session, users, tmp_path
) -> None:
    """A run file named after a saved key is left out of the archive
    and its OMITTED.txt note lists it by its masked name, never the key."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(
        session, name="opaque-archive", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    (trial_dir / "agent" / f"notes-{opaque}.txt").write_text("named\n")
    _private(trial_dir / "agent" / f"notes-{opaque}.txt")

    archive = await client.get(
        f"/trials/{trial.trial_id}/files/archive", headers=as_user(RUNNER)
    )

    assert archive.status_code == 200, archive.text
    with tarfile.open(fileobj=io.BytesIO(archive.content), mode="r:gz") as bundle:
        names = bundle.getnames()
        bodies = {
            entry.name: bundle.extractfile(entry).read()  # type: ignore[union-attr]
            for entry in bundle.getmembers()
            if entry.isfile()
        }
    assert not any(opaque in name for name in names)
    assert not any(opaque.encode() in body for body in bodies.values())
    note = bodies[f"{trial.job_id}/OMITTED.txt"].decode()
    assert "notes-" in note and "[redacted:" in note


async def test_an_output_archive_named_after_a_saved_key_is_listed_and_served_nowhere(
    client, api_app, session, users, tmp_path
) -> None:
    """An output archive whose own name holds a saved key is left out of the listing
    and refused by the output routes, while a cleanly named archive is still served."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(
        session, name="opaque-archive-name", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    _write_output_archive(trial_dir, payload=b"kept\n")
    named = f"artifacts/tmp/apex-{opaque}.tar.gz"
    keyed = trial_dir / named
    with tarfile.open(keyed, "w:gz") as bundle:
        member = tarfile.TarInfo("app/answer.md")
        member.size = 5
        bundle.addfile(member, io.BytesIO(b"kept\n"))
    _private(keyed)
    manifest = trial_dir / "artifacts" / "manifest.json"
    rows = json.loads(manifest.read_text())
    rows.append(
        {**rows[0], "source": f"/tmp/apex-{opaque}.tar.gz", "destination": named}
    )
    manifest.write_text(json.dumps(rows))
    base = f"/trials/{trial.trial_id}"

    listing = await client.get(f"{base}/artifacts", headers=as_user(RUNNER))

    assert listing.status_code == 200, listing.text
    assert opaque not in listing.text
    assert "apex_final.tar.gz" in listing.text
    for route in ("outputs/content", "outputs/download"):
        response = await client.get(
            f"{base}/{route}",
            params={"archive": named, "member": "app/answer.md"},
            headers=as_user(RUNNER),
        )
        assert response.status_code == 404, (route, response.status_code)
        assert opaque not in response.headers.get("content-disposition", ""), route
    kept = await client.get(
        f"{base}/outputs/content",
        params={
            "archive": "artifacts/tmp/apex_final.tar.gz",
            "member": "app/answer.md",
        },
        headers=as_user(RUNNER),
    )
    assert kept.status_code == 200 and "kept" in kept.text


async def test_a_grading_report_under_a_path_with_a_saved_key_is_not_served(
    client, api_app, session, users, tmp_path
) -> None:
    """A grading report whose path holds a saved key is neither listed nor served by
    grading-details, and the key is absent from the whole response."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(
        session, name="opaque-report-path", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    document = json.dumps(
        {"reward": {"score": 1, "criteria": [{"id": "city", "value": 1, "weight": 1}]}}
    )
    for step in ("step-1", f"step-{opaque}"):
        report = trial_dir / "steps" / step / "verifier" / "reward-details.json"
        report.parent.mkdir(parents=True)
        report.write_text(document)
        _private(report)

    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    assert opaque not in response.text
    assert "[redacted:" not in response.text
    assert list(response.json()["details"]) == ["step-1/reward"]


async def test_a_grading_report_holding_a_saved_json_credential_still_parses(
    client, api_app, session, users, tmp_path
) -> None:
    """A grading report that embeds a saved JSON credential as an object is served as
    valid JSON with the credential masked, so its criteria are still read."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    credential = json.dumps({"refresh_token": opaque, "account": "acct-1"})
    task = await _task(
        session, name="json-credential-report", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    report = trial_dir / "steps" / "step-1" / "verifier" / "reward-details.json"
    report.parent.mkdir(parents=True)
    report.write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1,
                    "criteria": [{"id": "city", "value": 1, "weight": 1}],
                    "auth": json.loads(credential),
                }
            }
        )
    )
    _private(report)

    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )

    assert response.status_code == 200, response.text
    assert opaque not in response.text
    body = response.json()
    assert body["details"]["step-1/reward"]["auth"] == "[redacted:credential]", body
    # The fixture's empty `grade_details.json` is the one report that cannot be read.
    assert not [error for error in body["errors"] if "reward-details" in error], body


async def test_a_preview_cut_through_the_runs_opaque_credential_drops_its_end(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: a preview is the file's last bytes; a saved key the cut falls inside
    leaves only its end, which the preview drops since no exact match can see it."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(session, name="opaque-tail", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial_dir = _write_run_folder(trial)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    # The last MAX_ARTIFACT_BYTES start 20 characters before the key's end.
    body = f"key {opaque} ".encode() + b"x" * (MAX_ARTIFACT_BYTES - 21) + b"\nTAIL\n"
    (trial_dir / "agent" / f"{AGENT}.txt").write_bytes(body)
    (trial_dir / "verifier" / "test-stdout.txt").write_bytes(body)
    stdout = {"path": "widget__abc1234/verifier/test-stdout.txt"}

    for route, params in [
        (f"artifacts/agent/{AGENT}.txt", None),
        ("files/content", stdout),
    ]:
        response = await client.get(
            f"/trials/{trial.trial_id}/{route}", params=params, headers=as_user(RUNNER)
        )
        assert response.status_code == 200, (route, response.text[:200])
        text = response.json()["text"]
        assert response.json()["truncated"] is True, route
        assert opaque[-8:] not in text, route
        assert text.startswith(" xxxx") and text.endswith("\nTAIL\n"), route


async def test_a_resolve_cancelled_while_its_scrubber_is_built_closes_the_tree(
    api_app, session, users, tmp_path, monkeypatch
) -> None:
    """A request cancelled while the run's scrubber is built still closes the store
    its located tree opened."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import trial_artifacts
    from ge_core.ports.identity import Principal, Role

    task = await _task(session, name="cancelled", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    located = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(
        trial_artifacts, "locate_trial_artifacts", AsyncMock(return_value=located)
    )
    monkeypatch.setattr(
        trial_artifacts,
        "run_scrubber",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )

    with pytest.raises(asyncio.CancelledError):
        await trial_artifacts.resolve_trial_artifacts(
            session,
            Principal(user_id="admin", role=Role.ADMIN),
            trial.trial_id,
            secrets=api_app.state.services.secrets,
        )

    located.aclose.assert_awaited_once()


async def test_a_resolve_refused_for_unmaskable_credentials_closes_the_tree(
    api_app, session, users, tmp_path, monkeypatch
) -> None:
    """A run whose exact scrubber cannot be built is refused only after the store its
    located tree opened is closed."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import trial_artifacts
    from ge_core.ports.identity import Principal, Role

    task = await _task(session, name="unmaskable", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    located = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(
        trial_artifacts, "locate_trial_artifacts", AsyncMock(return_value=located)
    )
    monkeypatch.setattr(trial_artifacts, "run_scrubber", AsyncMock(return_value=None))

    with pytest.raises(trial_artifacts.RunCredentialsUnmaskable):
        await trial_artifacts.resolve_trial_artifacts(
            session,
            Principal(user_id="admin", role=Role.ADMIN),
            trial.trial_id,
            secrets=api_app.state.services.secrets,
        )

    located.aclose.assert_awaited_once()
