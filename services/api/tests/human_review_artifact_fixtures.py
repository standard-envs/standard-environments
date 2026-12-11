"""Shared native retained-tree and image fixtures without collected tests."""

import hashlib
import json
import struct
import zlib
from contextlib import aclosing
from pathlib import PurePosixPath
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.deps import get_object_storage, get_session
from ge_api.services.human_reviews import prepare_human_review
from ge_api.services.run_group_retries import owner_principal
from ge_api.services.run_outputs import JobOutputReference
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_cli_core.human_review import ReviewDescriptor
from ge_core.adapters.local_storage import LocalFileStorage


async def prepare_as_worker(client, group_id, task_id, user):
    """Prepare one task the way the worker does and return the wire read as JSON."""
    app = client._transport.app
    async with aclosing(app.dependency_overrides[get_session]()) as sessions:
        async for session in sessions:
            result = await prepare_human_review(
                session,
                await owner_principal(session, user),
                group_id,
                task_id,
                app.dependency_overrides[get_object_storage](),
                secrets=app.state.services.secrets,
            )
            return result.model_dump(mode="json", by_alias=True)


def review_session_factory(engine):
    """Create committed sessions within the fixture's owned physical database."""
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


def use_review_request_sessions(api_app, writer):
    """Replace SuiteSession with real request lifetimes and expose active requests."""
    factory = review_session_factory(writer.bind)
    active = []

    async def dependency():
        """Commit successful requests and always release their actual session."""
        async with factory() as request_session:
            active.append(request_session)
            try:
                yield request_session
                await request_session.commit()
            except BaseException:
                await request_session.rollback()
                raise
            finally:
                active.remove(request_session)

    api_app.dependency_overrides[get_session] = dependency
    return active


def descriptor() -> ReviewDescriptor:
    """Use unrelated generic names and completion semantics across every fixture."""
    return ReviewDescriptor(
        version=1,
        method="n_way_preference",
        group_by="task_version",
        candidates="selected_trials",
        min_candidates=2,
        reveal="after_selection",
        artifact_root="/logs/artifacts/editor/final",
        original="before.htm",
        revised="after.htm",
        changes="edits.json",
        provenance="proof.json",
        completion="finished.json",
        completion_field="state",
        completion_values=("sealed",),
    )


def digest(payload: bytes) -> str:
    """Hash exact fixture bytes as native authored provenance does."""
    return hashlib.sha256(payload).hexdigest()


def bundle(
    trial,
    *,
    boundary="",
    marker="sealed",
    original="<p>Before</p>",
    revised="<p>After</p>",
    extras=None,
    retained_base="retention-root",
):
    """Write the shape Harbor retains, including an explicit container-to-member
    mapping."""
    unit = trial / boundary
    output = unit / "artifacts" / retained_base / "editor/final"
    output.mkdir(parents=True, exist_ok=True)
    payloads = {
        "before.htm": original.encode(),
        "after.htm": revised.encode(),
        "edits.json": b'{"explanation":"why"}',
        "finished.json": json.dumps({"state": marker}).encode(),
        **(extras or {}),
    }
    payloads["proof.json"] = json.dumps(
        {
            "version": 1,
            "task_id": "generic/task",
            "sources": [],
            "baseline_sha256": digest(payloads["before.htm"]),
            "output_sha256": {name: digest(body) for name, body in payloads.items()},
        }
    ).encode()
    for name, body in payloads.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    (unit / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "source": "/logs/artifacts",
                    "destination": f"artifacts/{retained_base}",
                    "type": "directory",
                    "status": "ok",
                    "service": None,
                    "exclude": [],
                }
            ]
        )
    )
    return output


def resolved(trial, steps=None) -> ResolvedTrialArtifacts:
    """Seal a native result whose ordered step records are the only boundary
    authority."""
    result = {"finished_at": "2026-10-30T13:00:00Z", "agent_result": {}}
    if steps is not None:
        result["agent_result"] = None
        result["step_results"] = [
            {"step_name": name, "agent_result": {}} for name in steps
        ]
    (trial / "result.json").write_text(json.dumps(result))
    return ResolvedTrialArtifacts(uuid4(), trial, trial.parent, "codex")


def png_fixture(width=1, height=1):
    """Build a valid tiny PNG container with controllable declared canvas dimensions."""

    def chunk(kind, body):
        """Encode a complete PNG chunk with its checksum."""
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\0\0\0\0"))
        + chunk(b"IEND", b"")
    )


def webp_header(width, height, *, extended=False, lossy=False):
    """Build RIFF header fixtures without claiming compressed image decoder validity."""

    def chunk(kind, body):
        """Encode one padded RIFF chunk."""
        return (
            kind
            + struct.pack("<I", len(body))
            + body
            + (b"\0" if len(body) & 1 else b"")
        )

    body = b""
    if extended:
        body = chunk(
            b"VP8X",
            b"\0" * 4
            + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little"),
        )
    if lossy:
        body += chunk(
            b"VP8 ", b"\0\0\0\x9d\x01\x2a" + struct.pack("<HH", width, height)
        )
    else:
        body += chunk(
            b"VP8L",
            b"\x2f" + ((width - 1) | ((height - 1) << 14)).to_bytes(4, "little"),
        )
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def _owned_resolved(tmp_path, close):
    """Use the resolver's real reference ownership with a tracked local store."""

    class OwnedStorage(LocalFileStorage):
        """Expose an owned bucket client's close hook on complete storage behavior."""

        async def close(self):
            """Let the test observe release of the resolver-owned storage client."""
            await close()

    return ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial"),
        PurePosixPath("."),
        "codex",
        reference=JobOutputReference(None, OwnedStorage(tmp_path / "cas"), owned=True),
    )
