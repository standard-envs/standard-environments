"""Intake feedback regressions preserve complete bounded immutable skill snapshots."""

import asyncio
import hashlib
import io
import json
import struct
import threading
import zipfile
from urllib.parse import unquote

import httpx
import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import sources


def archive_bytes(files):
    """Create an ordinary uploaded skill archive without executing its content."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def github_fixture(
    monkeypatch, files, *, ref="main", extra_entries=(), modes=None, namespace="heads"
):
    """Serve real-shaped pinned commit, tree and raw-file responses."""
    original = httpx.AsyncClient
    revision = "a" * 40
    requests = []
    modes = modes or {}

    def handle(request):
        """Refuse nonexistent refs instead of accepting arbitrary commit paths."""
        requests.append(str(request.url))
        if "/git/matching-refs/" in request.url.path:
            requested_namespace, prefix = unquote(
                request.url.path.partition("/git/matching-refs/")[2]
            ).split("/", 1)
            return httpx.Response(
                200,
                json=[
                    {
                        "ref": f"refs/{namespace}/{ref}",
                        "object": {"type": "commit", "sha": revision},
                    }
                ]
                if requested_namespace == namespace and ref.startswith(prefix)
                else [],
            )
        if "/commits/" in request.url.path:
            candidate = unquote(request.url.path.partition("/commits/")[2])
            return (
                httpx.Response(200, json={"sha": revision})
                if candidate == ref
                else httpx.Response(404)
            )
        if "/git/trees/" in request.url.path:
            entries = [
                {
                    "path": name,
                    "type": "blob",
                    "mode": modes.get(name, "100644"),
                    "size": len(content),
                    "sha": hashlib.sha1(
                        f"blob {len(content)}\0".encode() + content,
                        usedforsecurity=False,
                    ).hexdigest(),
                }
                for name, content in files.items()
            ]
            return httpx.Response(
                200, json={"truncated": False, "tree": entries + list(extra_entries)}
            )
        name = request.url.path.partition(f"/{revision}/")[2]
        return httpx.Response(200, content=files[name])

    monkeypatch.setattr(
        sources.httpx,
        "AsyncClient",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)),
    )
    return requests


async def test_selected_submodule_refuses_complete_source_admission(
    tmp_path, monkeypatch
):
    """A selected gitlink cannot silently disappear from the immutable snapshot."""
    github_fixture(
        monkeypatch,
        {"skill/SKILL.md": b"Review a project."},
        extra_entries=[
            {
                "path": "skill/vendor",
                "type": "commit",
                "mode": "160000",
                "sha": "b" * 40,
            }
        ],
    )
    storage = LocalFileStorage(tmp_path / "store")
    with pytest.raises(ValueError, match="submodule|mode"):
        await sources.preview_github(storage, "https://github.com/a/b/tree/main/skill")
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


async def test_invalid_second_skill_writes_no_first_snapshot(tmp_path):
    """Every discovered skill passes validation before the first object write."""
    storage = LocalFileStorage(tmp_path / "store")
    with pytest.raises(ValueError, match="delimiter"):
        await sources.preview_upload(
            storage,
            archive_bytes(
                {
                    "a/SKILL.md": "Valid skill.",
                    "b/SKILL.md": "---\nname: broken\nMissing closing delimiter.",
                }
            ),
        )
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


@pytest.mark.parametrize("kind,tail", [("tree", "skill"), ("blob", "skill/SKILL.md")])
@pytest.mark.parametrize("ref", ["feature/foo", "release/v1/final"])
async def test_slash_github_refs_keep_selected_folder(
    tmp_path, monkeypatch, kind, tail, ref
):
    """Slash-containing branches and tags resolve before selecting the skill path."""
    github_fixture(
        monkeypatch,
        {"skill/SKILL.md": b"Review a project.", "elsewhere/SKILL.md": b"Unselected."},
        ref=ref,
    )
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_github(
        storage, f"https://github.com/a/b/{kind}/{ref}/{tail}"
    )
    assert len(result) == 1 and result[0].skill_path == "skill"
    assert result[0].source_revision == "a" * 40
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (restored / "SKILL.md").read_bytes() == b"Review a project."
    assert not (restored / "elsewhere").exists()


async def test_unsupported_zip_method_is_actionable_refusal(tmp_path):
    """A real unsupported ZIP method stays within the ValueError intake contract."""
    data = bytearray(archive_bytes({"SKILL.md": "Review a project."}))
    for signature, offset in [(b"PK\x03\x04", 8), (b"PK\x01\x02", 10)]:
        struct.pack_into("<H", data, data.index(signature) + offset, 99)
    with pytest.raises(ValueError, match="valid.*ZIP"):
        await sources.preview_upload(LocalFileStorage(tmp_path / "store"), bytes(data))


async def test_github_ancestor_license_cannot_replace_skill_asset(
    tmp_path, monkeypatch
):
    """Generated license paths cannot overwrite selected source bytes."""
    github_fixture(
        monkeypatch,
        {
            "repo/skill/SKILL.md": b"Review a project.",
            "repo/skill/source-licenses/repo/LICENSE": b"Selected asset.",
            "repo/LICENSE": b"Ancestor license.",
        },
    )
    with pytest.raises(ValueError, match="license.*colli"):
        await sources.preview_github(
            LocalFileStorage(tmp_path / "store"),
            "https://github.com/a/b/tree/main/repo/skill",
        )


async def test_upload_ancestor_license_cannot_replace_skill_asset(tmp_path):
    """Snapshot preparation also refuses uploaded ancestor-license collisions."""
    with pytest.raises(ValueError, match="license.*colli"):
        await sources.preview_upload(
            LocalFileStorage(tmp_path / "store"),
            archive_bytes(
                {
                    "LICENSE": "Ancestor license.",
                    "skill/SKILL.md": "Review a project.",
                    "skill/source-licenses/LICENSE": "Selected asset.",
                }
            ),
        )


@pytest.mark.parametrize(
    "path", ["x" * 256, "é" * 128, "/".join(["a"] * 100), "/".join(["x" * 250] * 4)]
)
def test_source_path_bounds_precede_host_staging(path):
    """Untrusted component, UTF-8 length and depth excesses refuse intake early."""
    with pytest.raises(ValueError, match="path.*limit"):
        sources.safe_path(path)


async def test_large_metadata_parse_runs_outside_api_event_loop(tmp_path, monkeypatch):
    """JSON decoding occurs off the event-loop thread while a heartbeat advances."""
    loop_thread = threading.get_ident()
    original = json.load
    parsed = []
    heartbeat = asyncio.Event()

    def load(handle):
        """Observe the actual parsing thread and preserve production JSON decoding."""
        parsed.append(threading.get_ident())
        assert threading.get_ident() != loop_thread
        return original(handle)

    async def pulse():
        """Mark unrelated event-loop work as runnable during metadata intake."""
        await asyncio.sleep(0)
        heartbeat.set()

    monkeypatch.setattr(sources.json, "load", load)
    client_type = httpx.AsyncClient
    async with client_type(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"tree": [{"path": f"a/{i}"} for i in range(1000)]}
            )
        )
    ) as client:
        pulse_task = asyncio.create_task(pulse())
        payload = await sources._json_url(
            client, "https://api.github.com/repos/a/b/git/trees/main"
        )
        await pulse_task
    assert len(payload["tree"]) == 1000
    assert parsed and heartbeat.is_set()


@pytest.mark.parametrize("mode", ["100644", "100755"])
async def test_ancestor_license_retains_repository_execute_bits(
    tmp_path, monkeypatch, mode
):
    """License downloads preserve the same execute metadata as selected files."""
    github_fixture(
        monkeypatch,
        {"skill/SKILL.md": b"Review a project.", "LICENSE": b"Original copyright."},
        modes={"LICENSE": mode},
    )
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_github(
        storage, "https://github.com/a/b/tree/main/skill"
    )
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (restored / "source-licenses/LICENSE").stat().st_mode & 0o777 == int(
        mode, 8
    ) & 0o777
