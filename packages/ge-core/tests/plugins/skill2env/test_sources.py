"""Skill intake rejects hostile paths and preserves selected snapshots."""

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env.sources import (
    github_location,
    preview_upload,
    search_skillhub,
)


def test_bundle_inventory_bounds_reads_for_long_text_lines(tmp_path, monkeypatch):
    """A single long asset line must not make intake allocate the whole asset."""
    from ge_core.plugins.skill2env._upstream.bundle import _inspect_file

    path = tmp_path / "asset.txt"
    contents = b"first\r\n" + b"x" * 200_000 + b"\rlast"
    path.write_bytes(contents)
    original_open = Path.open

    class BoundedText:
        """Refuse unbounded line iteration while allowing fixed-size reads."""

        def __init__(self, handle):
            """Keep the real text stream for bounded reads."""
            self.handle = handle

        def __enter__(self):
            """Return the guarded stream."""
            return self

        def __exit__(self, *args):
            """Close the underlying descriptor."""
            self.handle.close()

        def __iter__(self):
            """Reject a read that could buffer a whole hostile line."""
            raise AssertionError("unbounded text line iteration")

        def read(self, size):
            """Require each text read to have a fixed upper bound."""
            assert 0 < size <= 65_536
            return self.handle.read(size)

    def guarded_open(target, mode="r", *args, **kwargs):
        """Guard this asset's text pass without altering its byte hash pass."""
        handle = original_open(target, mode, *args, **kwargs)
        return BoundedText(handle) if target == path and mode == "r" else handle

    monkeypatch.setattr(Path, "open", guarded_open)
    assert _inspect_file(path) == (
        len(contents),
        hashlib.sha256(contents).hexdigest(),
        "text",
        3,
    )


def skill_zip(files):
    """Make a skill ZIP without any executable intake processing."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return output.getvalue()


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b",
        "https://github.com.evil/a/b",
        "https://user@github.com/a/b",
        "https://github.com/a/b?token=secret",
    ],
)
def test_github_requires_unambiguous_public_origin(url):
    """Skill references cannot select another origin or carry credentials."""
    with pytest.raises(ValueError):
        github_location(url)


@pytest.mark.parametrize(
    "name", ["../SKILL.md", "/SKILL.md", "a/../../SKILL.md", "a\\SKILL.md"]
)
async def test_upload_refuses_archive_path_attacks(tmp_path, name):
    """Extraction rejects traversal before creating source objects."""
    storage = LocalFileStorage(tmp_path / "store")
    with pytest.raises(ValueError):
        await preview_upload(storage, skill_zip({name: "unsafe"}))
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/./repo",
        "https://github.com/a/..",
        "https://github.com/a/.git",
    ],
)
def test_github_refuses_dot_repository_components(url):
    """GitHub owner and repository components cannot collapse during URL resolution."""
    with pytest.raises(ValueError, match="owner and repository"):
        github_location(url)


async def test_upload_refuses_file_directory_collisions(tmp_path):
    """A regular file cannot also be an ancestor of another archive member."""
    with pytest.raises(ValueError, match="collid"):
        await preview_upload(
            LocalFileStorage(tmp_path / "store"),
            skill_zip(
                {
                    "SKILL.md": "Workflow.",
                    "data": "file",
                    "data/child": "other file",
                }
            ),
        )


async def test_upload_refuses_excessive_yaml_nesting(tmp_path):
    """Small deeply nested frontmatter is rejected before recursive YAML parsing."""
    header = "---\nname: " + "[" * 2000 + "sample" + "]" * 2000 + "\n---\nWorkflow."
    with pytest.raises(ValueError, match="nesting"):
        await preview_upload(
            LocalFileStorage(tmp_path / "store"), skill_zip({"SKILL.md": header})
        )


async def test_upload_maps_invalid_deflate_to_refusal(tmp_path):
    """Malformed compressed member bytes produce an intake error rather than a crash."""
    import struct

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("SKILL.md", "Workflow." * 20)
    payload = bytearray(output.getvalue())
    name_size, extra_size = struct.unpack_from("<HH", payload, 26)
    payload[30 + name_size + extra_size] = 0x07
    with pytest.raises(ValueError, match="valid unencrypted"):
        await preview_upload(LocalFileStorage(tmp_path / "store"), bytes(payload))


async def test_upload_preserves_executable_mode_without_suffix_guesses(tmp_path):
    """ZIP execute bits survive selection without granting permission by file suffix."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, mode, body in [
            ("SKILL.md", 0o100644, "Workflow."),
            ("tool.py", 0o100755, "print('ok')"),
            ("data.sh", 0o100644, "reference only"),
        ]:
            entry = zipfile.ZipInfo(name)
            entry.external_attr = mode << 16
            archive.writestr(entry, body)
    storage = LocalFileStorage(tmp_path / "store")
    source = (await preview_upload(storage, output.getvalue()))[0]
    restored = tmp_path / "restored"
    await storage.materialise_dir(source.manifest_digest, restored)
    assert (restored / "tool.py").stat().st_mode & 0o111
    assert not (restored / "data.sh").stat().st_mode & 0o111


async def test_upload_bounds_discovered_skills_before_storage(tmp_path):
    """A bounded source cannot fan out thousands of snapshots into private storage."""
    storage = LocalFileStorage(tmp_path / "store")
    with pytest.raises(ValueError, match="skill count"):
        await preview_upload(
            storage,
            skill_zip({f"skill-{index}/SKILL.md": "Workflow." for index in range(33)}),
        )
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


async def test_upload_prepares_bundle_off_the_event_loop(tmp_path, monkeypatch):
    """Archive expansion and bundle inspection use a worker thread."""
    from threading import get_ident

    from ge_core.plugins.skill2env._upstream import bundle

    event_loop_thread = get_ident()
    original = bundle.load_skill_bundle
    inspected = []

    def inspect(root):
        """Record the actual thread that performs bundle inspection."""
        inspected.append(get_ident())
        return original(root)

    monkeypatch.setattr(bundle, "load_skill_bundle", inspect)
    await preview_upload(
        LocalFileStorage(tmp_path / "store"), skill_zip({"SKILL.md": "Workflow."})
    )
    assert inspected and all(thread != event_loop_thread for thread in inspected)


async def test_upload_selects_each_skill_with_supporting_files(tmp_path):
    """Multi-skill intake provides separate immutable selectable snapshots."""
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_upload(
        storage,
        skill_zip(
            {
                "repo/one/SKILL.md": (
                    "---\nname: one\ndescription: First workflow\n"
                    "license: MIT\n---\nUse references/data.txt"
                ),
                "repo/one/references/data.txt": "input fixture",
                "repo/two/SKILL.md": "---\nname: two\n---\nSecond workflow",
            }
        ),
    )
    assert [source.name for source in sources] == ["one", "two"]
    assert sources[0].file_count == 2
    assert sources[0].license == "MIT"
    restored = tmp_path / "restored"
    await storage.materialise_dir(sources[0].manifest_digest, restored)
    assert (restored / "references/data.txt").read_text() == "input fixture"
    assert not (restored / "two").exists()


async def test_skillhub_catalog_is_fetched_and_searchable(monkeypatch):
    """Discovery reads GitHub metadata without bundled skills or licenses."""
    from ge_core.plugins.skill2env import sources

    monkeypatch.setattr(sources, "_catalog_cache", None, raising=False)
    github_transport(
        monkeypatch,
        files={
            "SkillHub/skillhub_source_licenses.csv": (
                b"skill_group,skill_id,license,source_link,local_path\n"
                b"game-developer,game-developer,MIT,https://github.com/a/b,"
                b"SkillHub/skills/game-developer/SKILL.md\n"
            ),
        },
    )
    rows, total = await search_skillhub("game-developer", 10, 0)
    assert total > 0
    assert rows[0]["path"].startswith("SkillHub/skills/")
    assert rows[0]["license"]
    assert rows[0]["source_url"].startswith("https://github.com/")
    assert len(rows[0]["source_revision"]) == 40


async def test_parent_license_survives_selected_skill(tmp_path):
    """Selecting a nested skill preserves its repository copyright notice."""
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_upload(
        storage,
        skill_zip(
            {
                "repo/LICENSE": "Copyright original skill author. MIT.",
                "repo/skill/SKILL.md": "---\nname: skill\n---\nA sample workflow.",
            }
        ),
    )
    restored = tmp_path / "restored"
    await storage.materialise_dir(sources[0].manifest_digest, restored)
    assert (
        (restored / "source-licenses/repo/LICENSE").read_text().startswith("Copyright")
    )


async def test_literal_stars_are_valid_but_yaml_aliases_are_refused(tmp_path):
    """Harmless descriptions keep punctuation while YAML alias expansion is denied."""
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_upload(
        storage,
        skill_zip(
            {
                "SKILL.md": (
                    '---\nname: sample\ndescription: "A * B & C"\n---\nWorkflow.'
                ),
            }
        ),
    )
    assert sources[0].description == "A * B & C"
    with pytest.raises(ValueError, match="aliases"):
        await preview_upload(
            storage,
            skill_zip(
                {
                    "SKILL.md": (
                        "---\nname: &name sample\ndescription: *name\n---\nWorkflow."
                    ),
                }
            ),
        )


@pytest.mark.parametrize("header", ["---\r\n", " --- \n", "---\n---x: harmless\n"])
async def test_frontmatter_guard_matches_upstream_delimiters(tmp_path, header):
    """Every upstream-recognized header rejects aliases before bundle parsing."""
    storage = LocalFileStorage(tmp_path / "store")
    with pytest.raises(ValueError, match="aliases"):
        await preview_upload(
            storage,
            skill_zip(
                {
                    "SKILL.md": header
                    + "name: &a sample\ndescription: *a\n---\nWorkflow."
                }
            ),
        )


@pytest.mark.parametrize("mode", [0o120777, 0o010600, 0o060600])
async def test_upload_refuses_links_and_special_entries(tmp_path, mode):
    """ZIP type bits cannot introduce symlinks, FIFOs, or device entries."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        entry = zipfile.ZipInfo("SKILL.md")
        entry.external_attr = mode << 16
        archive.writestr(entry, "unsafe")
    with pytest.raises(ValueError, match="symlink or special"):
        await preview_upload(LocalFileStorage(tmp_path / "store"), output.getvalue())


async def test_upload_refuses_duplicate_and_encrypted_entries(tmp_path):
    """Duplicate normalized paths and encrypted member headers are rejected."""
    storage = LocalFileStorage(tmp_path / "store")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("SKILL.md", "first")
        with pytest.warns(UserWarning, match="Duplicate"):
            archive.writestr("SKILL.md", "second")
    with pytest.raises(ValueError, match="duplicate"):
        await preview_upload(storage, output.getvalue())
    encrypted = bytearray(skill_zip({"SKILL.md": "sample"}))
    for signature, offset in [(b"PK\x03\x04", 6), (b"PK\x01\x02", 8)]:
        encrypted[encrypted.index(signature) + offset] |= 1
    with pytest.raises(ValueError, match="encrypted"):
        await preview_upload(storage, bytes(encrypted))


@pytest.mark.parametrize(
    "bound", ["MAX_UPLOAD_BYTES", "MAX_SOURCE_BYTES", "MAX_SOURCE_FILES"]
)
async def test_upload_refuses_resource_limits(tmp_path, monkeypatch, bound):
    """Compressed, expanded, and entry-count limits fail before snapshot storage."""
    from ge_core.plugins.skill2env import sources

    monkeypatch.setattr(sources, bound, 1)
    with pytest.raises(ValueError, match="exceeds"):
        await preview_upload(
            LocalFileStorage(tmp_path / "store"),
            skill_zip({"SKILL.md": "sample", "data.txt": "input"}),
        )


@pytest.mark.parametrize("change", [1, -1])
async def test_upload_refuses_declared_size_lies(tmp_path, change):
    """Malformed ZIP inventories cannot disguise different uncompressed bytes."""
    import struct

    malformed = bytearray(skill_zip({"SKILL.md": "sample"}))
    for signature, offset in [(b"PK\x03\x04", 22), (b"PK\x01\x02", 24)]:
        struct.pack_into(
            "<I", malformed, malformed.index(signature) + offset, 6 + change
        )
    with pytest.raises(ValueError):
        await preview_upload(LocalFileStorage(tmp_path / "store"), bytes(malformed))


@pytest.mark.parametrize(
    "status,message",
    [
        (404, "not found"),
        (403, "rate limit"),
        (429, "rate limit"),
        (503, "download failed"),
    ],
)
async def test_fixed_origin_download_maps_remote_errors(tmp_path, status, message):
    """Unavailable public sources produce actionable intake refusals."""
    import httpx

    from ge_core.plugins.skill2env.sources import _read_url

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status))
    ) as client:
        with pytest.raises(ValueError, match=message):
            await _read_url(
                client, "https://api.github.com/repos/a/b", 64, tmp_path / "spool"
            )


async def test_fixed_origin_download_denies_other_hosts_and_timeouts(tmp_path):
    """Origin restrictions apply before requests and timeouts stay user-visible."""
    import httpx

    from ge_core.plugins.skill2env.sources import _read_url

    def timeout(request):
        """Simulate a stalled fixed-origin transport without network access."""
        raise httpx.ReadTimeout("private transport detail", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        with pytest.raises(ValueError, match="origin"):
            await _read_url(
                client, "https://evil.example/payload", 64, tmp_path / "spool"
            )
        with pytest.raises(ValueError, match="did not respond"):
            await _read_url(
                client, "https://api.github.com/repos/a/b", 64, tmp_path / "spool"
            )


async def test_download_limit_is_enforced_while_streaming(tmp_path):
    """A missing Content-Length cannot bypass bounded disk streaming."""
    import httpx

    from ge_core.plugins.skill2env.sources import _read_url

    consumed = []

    class Chunks(httpx.AsyncByteStream):
        """Supply a response that exceeds its limit before the stream ends."""

        async def __aiter__(self):
            """Observe which chunks the bounded reader actually consumes."""
            for index in range(10):
                consumed.append(index)
                yield b"x" * 65536

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Chunks())
        )
    ) as client:
        with pytest.raises(ValueError, match="byte limit"):
            await _read_url(
                client,
                "https://raw.githubusercontent.com/a/b/rev/file",
                65536,
                tmp_path / "spool",
            )
    assert consumed == [0, 1]
    assert (tmp_path / "spool").stat().st_size == 65536


def github_transport(
    monkeypatch, *, mode="100644", files=None, truncated=False, size_delta=0
):
    """Resolve a pinned GitHub fixture through the real disk-spooled downloader."""
    import httpx

    from ge_core.plugins.skill2env import sources

    revision = "a" * 40
    blobs = files or {
        "skill/SKILL.md": b"---\nname: sample\nlicense: MIT\n---\nWorkflow.",
        "LICENSE": b"Copyright sample author. MIT.",
    }
    original = httpx.AsyncClient

    def handle(request):
        """Serve pinned metadata while refusing nonexistent fixture refs."""
        if "/git/matching-refs/" in request.url.path:
            return httpx.Response(
                200,
                json=[
                    {
                        "ref": "refs/heads/main",
                        "object": {"type": "commit", "sha": revision},
                    }
                ]
                if "/heads/" in request.url.path
                else [],
            )
        if "/commits/" in request.url.path:
            ref = request.url.path.partition("/commits/")[2]
            return (
                httpx.Response(200, json={"sha": revision})
                if ref in {"main", "HEAD", revision}
                else httpx.Response(404)
            )
        if "/git/trees/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "truncated": truncated,
                    "tree": [
                        {
                            "path": path,
                            "type": "blob",
                            "mode": mode,
                            "size": len(data) + size_delta,
                            "sha": hashlib.sha1(
                                f"blob {len(data)}\0".encode() + data,
                                usedforsecurity=False,
                            ).hexdigest(),
                        }
                        for path, data in blobs.items()
                    ],
                },
            )
        name = request.url.path.partition(f"/{revision}/")[2]
        return httpx.Response(200, content=blobs[name])

    monkeypatch.setattr(
        sources.httpx,
        "AsyncClient",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)),
    )


async def test_github_streams_pinned_source_and_parent_license(tmp_path, monkeypatch):
    """The snapshot keeps exact source bytes and ancestor licenses on disk."""
    from ge_core.plugins.skill2env.sources import preview_github

    github_transport(monkeypatch)
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_github(storage, "https://github.com/a/b/tree/main/skill")
    assert sources[0].source_revision == "a" * 40
    restored = tmp_path / "restored"
    await storage.materialise_dir(sources[0].manifest_digest, restored)
    assert (
        restored / "source-licenses/LICENSE"
    ).read_text() == "Copyright sample author. MIT."


@pytest.mark.parametrize("mode", ["100644", "100755"])
async def test_github_preserves_repository_execute_bits(tmp_path, monkeypatch, mode):
    """Intake retains execute permissions from GitHub metadata."""
    from ge_core.plugins.skill2env.sources import preview_github

    github_transport(monkeypatch, mode=mode)
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_github(storage, "https://github.com/a/b/tree/main/skill")
    restored = tmp_path / "restored"
    await storage.materialise_dir(sources[0].manifest_digest, restored)
    assert (restored / "SKILL.md").stat().st_mode & 0o777 == int(mode, 8) & 0o777


@pytest.mark.parametrize("fault", ["truncated", "size", "spool"])
async def test_github_integrity_refusal_stores_no_source(tmp_path, monkeypatch, fault):
    """Incomplete inventories, inconsistent sizes and disk failure refuse admission."""
    from ge_core.plugins.skill2env import sources

    github_transport(
        monkeypatch, truncated=fault == "truncated", size_delta=int(fault == "size")
    )
    original = sources._read_url

    async def read(client, url, *args, **kwargs):
        """Inject only a local spool failure after repository metadata resolves."""
        if fault == "spool" and url.startswith("https://raw.githubusercontent.com/"):
            raise OSError("private spool detail")
        return await original(client, url, *args, **kwargs)

    monkeypatch.setattr(sources, "_read_url", read)
    with pytest.raises(
        ValueError,
        match={
            "truncated": "inventory",
            "size": "size differs",
            "spool": "could not be spooled",
        }[fault],
    ):
        await sources.preview_github(
            LocalFileStorage(tmp_path / "store"),
            "https://github.com/a/b/tree/main/skill",
        )
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


@pytest.mark.parametrize("mode", ["120000", "160000", "100600"])
async def test_github_refuses_nonregular_modes(tmp_path, monkeypatch, mode):
    """GitHub symlinks and unsupported file types never reach a snapshot."""
    from ge_core.plugins.skill2env.sources import preview_github

    github_transport(monkeypatch, mode=mode)
    with pytest.raises(ValueError, match="symlinks|mode"):
        await preview_github(
            LocalFileStorage(tmp_path / "store"),
            "https://github.com/a/b/tree/main/skill",
        )


async def test_skillhub_preserves_only_selected_remote_licenses(tmp_path, monkeypatch):
    """Only the selected skill's copyright assets cross into its immutable snapshot."""
    from ge_core.plugins.skill2env import sources

    monkeypatch.setattr(sources, "_catalog_cache", None, raising=False)
    license_path = "SkillHub/licenses/a/b/rev/LICENSE"
    github_transport(
        monkeypatch,
        files={
            "SkillHub/skillhub_source_licenses.csv": (
                b"skill_group,skill_id,license,source_link,local_path\n"
                b"sample,sample,MIT,https://github.com/a/b,"
                b"SkillHub/skills/sample/SKILL.md\n"
            ),
            "SkillHub/skills/sample/SKILL.md": b"---\nname: sample\n---\nWorkflow.",
            license_path: b"Copyright original sample author. MIT.",
            "SkillHub/licenses/unrelated/repo/rev/LICENSE": b"Unrelated license.",
        },
    )
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_skillhub(storage, "SkillHub/skills/sample")
    assert result[0].source_kind == "skillhub"
    assert result[0].license == "MIT"
    assert result[0].source_revision == "a" * 40
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (restored / "source-licenses" / license_path).read_bytes() == (
        b"Copyright original sample author. MIT."
    )
    assert not (restored / "source-licenses/SkillHub/licenses/unrelated").exists()


async def test_skillhub_index_refreshes_without_a_code_release(monkeypatch):
    """A changed GitHub head appears after the metadata cache expires."""
    import httpx

    from ge_core.plugins.skill2env import sources

    state = {"clock": 0, "revision": "a" * 40, "name": "first"}
    requests = []
    original = httpx.AsyncClient

    def handle(request):
        """Serve two real-shaped index revisions without downloading any skill."""
        requests.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"sha": state["revision"]})
        assert (
            f"/{state['revision']}/SkillHub/skillhub_source_licenses.csv"
            in request.url.path
        )
        return httpx.Response(
            200,
            content=(
                "skill_group,skill_id,license,source_link,local_path\n"
                f"sample,{state['name']},MIT,https://github.com/a/b,"
                f"SkillHub/skills/{state['name']}/SKILL.md\n"
            ).encode(),
        )

    monkeypatch.setattr(sources, "_catalog_cache", None)
    monkeypatch.setattr(sources, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(
        sources.httpx,
        "AsyncClient",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)),
    )
    assert (await sources.search_skillhub())[0][0]["name"] == "first"
    state.update(clock=599, revision="b" * 40, name="second")
    assert (await sources.search_skillhub())[0][0]["name"] == "first"
    assert len(requests) == 2
    state["clock"] = 600
    rows, total = await sources.search_skillhub("second")
    assert total == 1 and rows[0]["source_revision"] == "b" * 40
    assert len(requests) == 4
