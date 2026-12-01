"""Composing an agent image from an MCP selection (ticket 018, D16, SPEC 8.4c).

Four layers, the same split `test_image_contract.py` uses and for the same
reason.

**Pure**, over canonicalization and the digest. This is where the property the
whole ticket rests on lives -- the same selection written two different ways is
the same image -- and pinning it here means the regression is caught in CI on a
machine with no docker.

**Pure**, over the rendered build. Layer order is not decoration: it is what
makes adding a fourth MCP rebuild one layer instead of the image, and it is
checkable without building anything.

**Database**, over what gets recorded, including R32. A composed image is
private until its author publishes it *and* the review clears -- both, never
either -- and that is asserted against Postgres rather than against a comment.

**Docker**, marked and deselected in CI, over real builds: the cache hit, the
layer reuse, and the image that builds cleanly and fails certification.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import EnvironmentImage, ImageBuildSpec, ImageBuildSpecMcp
from ge_api.services import image_compose as image_compose_module
from ge_api.services.image_compose import (
    ComposeCancelled,
    ComposeError,
    ComposeResult,
    compose_build_spec,
    compose_image,
    fetch_git_component,
    record_composition,
    render_dockerfile,
    render_env_file,
    render_manifest,
    render_roots_file,
    render_run_script,
    stage_build_context,
)
from ge_api.services.image_contract import (
    ContractManifest,
    ContractReport,
    _fold,
    _parse_records,
)
from ge_api.services.image_spec import (
    COMPOSED_REPOSITORY,
    SPEC_SCHEMA,
    TAG_HEX_LENGTH,
    McpSource,
    SpecError,
    canonical_json,
    directory_digest,
    load_spec_document,
    parse_git_entry,
    resolve_catalog_component,
    resolve_spec,
)
from ge_api.services.images import ResolvedImage
from ge_core.models.catalog import (
    ImageBuildStatus,
    ImageDigestSource,
    ImageOrigin,
    McpSourceKind,
    SecurityReviewState,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_ROOT = REPO_ROOT / "catalog" / "mcp"
DATA = Path(__file__).resolve().parent / "data"
SPECS = DATA / "image_specs"
TEST_CATALOG = DATA / "mcp_catalog"

BASE_IMAGE = "ge-minimal:0.1.0"
#: A stand-in for a resolved base digest in the pure tests. Real resolution
#: needs a docker daemon; what these tests are about is the *serialization*, so
#: the digest is an input rather than something to go and measure.
BASE_DIGEST = "sha256:" + "ab" * 32
OTHER_BASE_DIGEST = "sha256:" + "cd" * 32


def _image_present(reference: str) -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(
            ["docker", "image", "inspect", reference],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _resolve(name: str, *, base_digest: str = BASE_DIGEST, catalog=CATALOG_ROOT):
    return resolve_spec(
        load_spec_document(SPECS / name),
        catalog_root=catalog,
        base_digest=base_digest,
        where=str(SPECS / name),
    )


def _base_manifest() -> ContractManifest:
    """The `ge-minimal` manifest, as `discover_manifest` would return it."""
    return ContractManifest(
        verbs={
            "entrypoint": "/usr/local/bin/ge-entrypoint",
            "stage": "/usr/local/bin/ge-stage",
            "mcp": "/usr/local/bin/ge-mcp",
            "collect": "/usr/local/bin/ge-collect",
            "import": "/usr/local/bin/ge-import",
        },
        source="manifest",
        contract_version="1",
        mcp_servers=("echo",),
        state_roots=("/filesystem", "/.ge_state/echo"),
        stage_dir_env="GE_STAGE_DIR",
        stage_expect_env="GE_STAGE_EXPECT",
        collect_path_env="GE_COLLECT_PATH",
    )


def _report(reference: str, *, ok: bool) -> ContractReport:
    """A contract report shaped like a real one, without running a container."""
    records = [
        "GE-CHECK\tentrypoint\tok\texec'd /bin/true and exited 0",
        "GE-CHECK\tstage_barrier\tok\texits 1 while the upload is incomplete",
        "GE-CHECK\tstage_release\tok\texits 0 once the world is staged",
        "GE-CHECK\tmcp_dispatch\tok\trejects an unknown server name (exit 2)",
        (
            "GE-CHECK\tmcp_server:clock\tok\tcompleted an initialize handshake"
            if ok
            else "GE-CHECK\tmcp_server:clock\tfailed\tno reply within 5s"
        ),
        "GE-CHECK\tcollect_artifact\tok\tone archive, 12 members, 512 bytes",
        "GE-CHECK\tcollect_reporting\tok\texits 1 when it cannot write",
        "GE-CHECK\timport\tok\tpresent; refuses to run without its input",
    ]
    report = ContractReport(
        reference=reference, verbs=_fold(_parse_records("\n".join(records)))
    )
    report.advertised_mcp_servers = ("clock", "notes")
    report.manifest_source = "manifest"
    report.resolved = ResolvedImage(
        reference=reference,
        repository=reference.split(":")[0],
        tag=reference.split(":")[1],
        registry_host=None,
        resolved_digest="sha256:" + "1f" * 32,
        digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        size_bytes=61_000_000,
    )
    return report


def _result(reference: str, *, ok: bool, **kwargs) -> ComposeResult:
    spec = _resolve("two-mcp.toml")
    report = _report(reference, ok=ok)
    return ComposeResult(
        spec=spec,
        report=report,
        status=ImageBuildStatus.BUILT if ok else ImageBuildStatus.FAILED,
        error=None if ok else "failed the five-verb contract: mcp",
        **kwargs,
    )


async def test_compose_build_spec_emits_docker_output_before_process_exit(
    tmp_path: Path, monkeypatch
) -> None:
    release = tmp_path / "release"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then exit 1; fi\n'
        "printf 'building first layer\\n'\n"
        'while [ ! -e "$GE_TEST_IMAGE_BUILD_RELEASE" ]; do sleep 0.01; done\n'
        "printf 'exporting image\\n'\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_RELEASE", str(release))
    spec = _resolve("two-mcp.toml")

    async def resolved_image(_reference: str, **_kwargs) -> ResolvedImage:
        return ResolvedImage(
            reference=spec.base_reference,
            repository=spec.base_reference.split(":")[0],
            tag=spec.base_reference.split(":")[1],
            registry_host=None,
            resolved_digest=spec.base_digest,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        )

    async def manifest(_reference: str, **_kwargs):
        return _base_manifest(), None

    monkeypatch.setattr(image_compose_module, "resolve_image", resolved_image)
    monkeypatch.setattr(image_compose_module, "discover_manifest", manifest)
    first = asyncio.Event()
    chunks: list[bytes] = []

    def progress(chunk: bytes) -> None:
        chunks.append(chunk)
        if b"building first layer" in b"".join(chunks):
            first.set()

    composing = asyncio.create_task(
        compose_build_spec(spec, certify=False, progress=progress)
    )
    await asyncio.wait_for(first.wait(), timeout=2)
    assert not composing.done()

    release.touch()
    result = await asyncio.wait_for(composing, timeout=2)

    assert b"".join(chunks) == b"building first layer\nexporting image\n"
    assert result.build_log_tail == "building first layer\nexporting image"


async def test_compose_waits_for_exit_after_child_closes_output_fds(
    tmp_path: Path, monkeypatch
) -> None:
    release = tmp_path / "release"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then exit 1; fi\n'
        "printf 'build detached output\\n'\n"
        "exec 1>&- 2>&-\n"
        'while [ ! -e "$GE_TEST_IMAGE_BUILD_RELEASE" ]; do sleep 0.01; done\n'
        "exit 7\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_RELEASE", str(release))
    spec = _resolve("two-mcp.toml")

    async def resolved_image(_reference: str, **_kwargs) -> ResolvedImage:
        return ResolvedImage(
            reference=spec.base_reference,
            repository=spec.base_reference.split(":")[0],
            tag=spec.base_reference.split(":")[1],
            registry_host=None,
            resolved_digest=spec.base_digest,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        )

    async def manifest(_reference: str, **_kwargs):
        return _base_manifest(), None

    monkeypatch.setattr(image_compose_module, "resolve_image", resolved_image)
    monkeypatch.setattr(image_compose_module, "discover_manifest", manifest)
    first = asyncio.Event()
    composing = asyncio.create_task(
        compose_build_spec(
            spec,
            certify=False,
            progress=lambda chunk: first.set() if chunk else None,
        )
    )

    await asyncio.wait_for(first.wait(), timeout=2)
    assert not composing.done()
    release.touch()
    result = await asyncio.wait_for(composing, timeout=2)

    assert result.status is ImageBuildStatus.FAILED
    assert result.error == "docker build exited 7"


async def test_compose_timeout_drains_noisy_stderr_and_reaps_process(
    tmp_path: Path, monkeypatch
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then exit 1; fi\n'
        "while :; do head -c 65536 /dev/zero >&2; done\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    spec = _resolve("two-mcp.toml")

    async def resolved_image(_reference: str, **_kwargs) -> ResolvedImage:
        return ResolvedImage(
            reference=spec.base_reference,
            repository=spec.base_reference.split(":")[0],
            tag=spec.base_reference.split(":")[1],
            registry_host=None,
            resolved_digest=spec.base_digest,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        )

    async def manifest(_reference: str, **_kwargs):
        return _base_manifest(), None

    monkeypatch.setattr(image_compose_module, "resolve_image", resolved_image)
    monkeypatch.setattr(image_compose_module, "discover_manifest", manifest)

    async def timed_compose() -> None:
        with pytest.raises(ComposeError, match="did not finish within"):
            await compose_build_spec(spec, certify=False, build_timeout=0.05)

    await asyncio.wait_for(timed_compose(), timeout=2)


async def test_compose_cancellation_terminates_process_group(
    tmp_path: Path, monkeypatch
) -> None:
    """Keep the fake Docker PID observable until cancellation reaps its group."""
    # Code rule 2 requires a docstring for test functions as well.
    pid_file = tmp_path / "pid"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then exit 1; fi\n'
        'echo $$ > "$GE_TEST_IMAGE_BUILD_PID"\n'
        "printf 'build running\\n'\n"
        "while :; do sleep 1; done\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_PID", str(pid_file))
    spec = _resolve("two-mcp.toml")

    async def resolved_image(_reference: str, **_kwargs) -> ResolvedImage:
        return ResolvedImage(
            reference=spec.base_reference,
            repository=spec.base_reference.split(":")[0],
            tag=spec.base_reference.split(":")[1],
            registry_host=None,
            resolved_digest=spec.base_digest,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        )

    async def manifest(_reference: str, **_kwargs):
        return _base_manifest(), None

    monkeypatch.setattr(image_compose_module, "resolve_image", resolved_image)
    monkeypatch.setattr(image_compose_module, "discover_manifest", manifest)
    started = asyncio.Event()
    cancel = asyncio.Event()

    async def wait_cancelled() -> None:
        """Block until the test requests cancellation."""
        await cancel.wait()

    composing = asyncio.create_task(
        compose_build_spec(
            spec,
            certify=False,
            progress=lambda chunk: started.set() if chunk else None,
            wait_cancelled=wait_cancelled,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    cancel.set()
    with pytest.raises(ComposeCancelled, match="docker was cancelled"):
        await asyncio.wait_for(composing, timeout=2)

    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_cache_hit_cancellation_terminates_certification_process(
    tmp_path: Path, monkeypatch
) -> None:
    """Terminate certification on cancellation after a cache hit."""
    pid_file = tmp_path / "pid"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then exit 0; fi\n'
        'echo $$ > "$GE_TEST_IMAGE_BUILD_PID"\n'
        "exec sleep 30\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_PID", str(pid_file))
    spec = _resolve("two-mcp.toml")

    async def resolved_image(_reference: str, **_kwargs) -> ResolvedImage:
        digest = (
            spec.base_digest
            if _reference == spec.base_reference
            else "sha256:" + "ef" * 32
        )
        return ResolvedImage(
            reference=_reference,
            repository=_reference.split(":")[0],
            tag=_reference.split(":")[1],
            registry_host=None,
            resolved_digest=digest,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        )

    monkeypatch.setattr(image_compose_module, "resolve_image", resolved_image)
    monkeypatch.setattr("ge_api.services.image_contract.resolve_image", resolved_image)
    cancel = asyncio.Event()

    async def wait_cancelled() -> None:
        """Block until the test requests cancellation."""
        await cancel.wait()

    composing = asyncio.create_task(
        compose_build_spec(spec, wait_cancelled=wait_cancelled)
    )
    try:
        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(0.01)
        assert pid_file.exists()
        cancel.set()
        with pytest.raises(ComposeCancelled, match="docker was cancelled"):
            await asyncio.wait_for(composing, timeout=2)

        pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if not composing.done():
            composing.cancel()
            with suppress(asyncio.CancelledError):
                await composing
        if pid_file.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("phase", ["base-resolve", "cache-inspect", "base-manifest"])
async def test_compose_cancellation_terminates_precheck_process(
    tmp_path: Path, monkeypatch, phase: str
) -> None:
    """Terminate the precheck process on composition cancellation."""
    pid_file = tmp_path / "pid"
    count_file = tmp_path / "count"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'count=$(($(cat "$GE_TEST_IMAGE_BUILD_COUNT" 2>/dev/null || echo 0) + 1))\n'
        'echo "$count" > "$GE_TEST_IMAGE_BUILD_COUNT"\n'
        'case "$GE_TEST_IMAGE_BUILD_PHASE:$count" in\n'
        "  base-resolve:1|cache-inspect:2|base-manifest:3)\n"
        '    echo $$ > "$GE_TEST_IMAGE_BUILD_PID"; exec sleep 30;;\n'
        "esac\n"
        'if [ "$count" = 1 ]; then\n'
        f"  echo 'ge-minimal@{BASE_DIGEST}|{BASE_DIGEST}|1024'; exit 0\n"
        "fi\n"
        'if [ "$count" = 2 ]; then exit 1; fi\n'
        "exit 1\n"
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_PID", str(pid_file))
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_COUNT", str(count_file))
    monkeypatch.setenv("GE_TEST_IMAGE_BUILD_PHASE", phase)
    cancel = asyncio.Event()

    async def wait_cancelled() -> None:
        """Block until the test requests cancellation."""
        await cancel.wait()

    composing = asyncio.create_task(
        compose_build_spec(_resolve("two-mcp.toml"), wait_cancelled=wait_cancelled)
    )
    try:
        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(0.01)
        assert pid_file.exists()
        cancel.set()
        with pytest.raises(ComposeCancelled, match="docker was cancelled"):
            await asyncio.wait_for(composing, timeout=2)

        pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if not composing.done():
            composing.cancel()
            with suppress(asyncio.CancelledError):
                await composing
        if pid_file.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


# --------------------------------------------------------------------------
# canonicalization and the content address
# --------------------------------------------------------------------------


def test_canonical_json_is_key_order_independent() -> None:
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})
    assert canonical_json({"a": {"z": 1, "y": 2}}) == b'{"a":{"y":2,"z":1}}'


def test_canonical_json_keeps_non_ascii_as_its_own_bytes() -> None:
    """RFC 8785's rule, and the one that survives a round trip through another
    language: `\\uXXXX` escapes would make the preimage depend on the encoder."""
    assert canonical_json({"name": "café"}) == '{"name":"café"}'.encode()


def test_the_same_selection_written_two_ways_has_one_digest() -> None:
    """The acceptance criterion, and the property the cache rests on.

    `two-mcp-reordered.toml` lists the servers in the other order and shuffles
    every table's keys. A selection is a set: if the digest moved, two
    contributors who picked the same three MCPs would build the same bytes
    twice, and image count would grow with task count -- ticket 005's storage
    mistake one layer up.
    """
    straight = _resolve("two-mcp.toml")
    shuffled = _resolve("two-mcp-reordered.toml")

    assert straight.digest == shuffled.digest
    assert straight.tag == shuffled.tag
    assert straight.mcp_names == ("clock", "notes") == shuffled.mcp_names


def test_changing_one_mcp_version_changes_the_digest(tmp_path: Path) -> None:
    """Also the acceptance criterion, from the other side."""
    spec = _resolve("two-mcp.toml")
    # A different *content* under the same name and version is a different pin,
    # which is the case a version string alone cannot express -- and the reason
    # the preimage carries a content digest rather than a version.
    shutil.copytree(CATALOG_ROOT, tmp_path / "catalog")
    edited = tmp_path / "catalog" / "clock" / "server.py"
    edited.write_text(edited.read_text() + "\n# changed\n")

    changed = resolve_spec(
        load_spec_document(SPECS / "two-mcp.toml"),
        catalog_root=tmp_path / "catalog",
        base_digest=BASE_DIGEST,
        where="<changed>",
    )
    assert changed.digest != spec.digest


def test_a_smaller_selection_is_a_different_image() -> None:
    assert _resolve("one-mcp.toml").digest != _resolve("two-mcp.toml").digest


def test_rebuilding_the_base_changes_the_spec_digest() -> None:
    """The base is pinned by digest inside the preimage, deliberately.

    Pinning by tag would mean rebuilding `ge-minimal` silently changes the bytes
    behind an unchanged spec digest -- the mutable-tag failure SPEC 5.3e exists
    to prevent, one layer up. The cost is accepted and is exactly this: every
    base rebuild invalidates every composed image.
    """
    first = _resolve("two-mcp.toml")
    second = _resolve("two-mcp.toml", base_digest=OTHER_BASE_DIGEST)
    assert first.digest != second.digest


def test_the_tag_is_derived_from_the_digest_and_nothing_else() -> None:
    spec = _resolve("two-mcp.toml")
    repository, _, tag = spec.tag.partition(":")
    assert repository == COMPOSED_REPOSITORY
    assert tag == spec.digest.split(":", 1)[1][:TAG_HEX_LENGTH]
    assert len(tag) == TAG_HEX_LENGTH


def test_the_schema_version_is_inside_the_preimage() -> None:
    """A digest taken under different rules is not the same digest. Without the
    schema in the preimage, changing the normalization would silently collide
    old images with new specs."""
    assert _resolve("two-mcp.toml").preimage()["schema"] == SPEC_SCHEMA


def test_the_preimage_carries_the_pin_and_not_the_descriptor() -> None:
    """What is hashed per MCP is the pin. The resolved `run`/`env`/`roots` are
    determined by it, and including them would force a clone before a cache
    lookup could answer."""
    entry = _resolve("two-mcp.toml").preimage()["mcps"][0]

    assert set(entry) == {"name", "source", "version"}
    assert entry["source"]["kind"] == McpSourceKind.CATALOG.value
    assert entry["source"]["content_digest"].startswith("sha256:")


# --------------------------------------------------------------------------
# the content pin over a component tree
# --------------------------------------------------------------------------


def test_directory_digest_is_path_order_independent_and_content_sensitive(
    tmp_path: Path,
) -> None:
    first = tmp_path / "a"
    second = tmp_path / "b"
    for root in (first, second):
        (root / "nested").mkdir(parents=True)
    for name, body in (("z.txt", "zed"), ("a.txt", "ay"), ("nested/c.txt", "see")):
        (first / name).write_text(body)
    for name, body in (("nested/c.txt", "see"), ("a.txt", "ay"), ("z.txt", "zed")):
        (second / name).write_text(body)

    assert directory_digest(first) == directory_digest(second)

    (second / "a.txt").write_text("bee")
    assert directory_digest(first) != directory_digest(second)


def test_directory_digest_covers_the_executable_bit(tmp_path: Path) -> None:
    """Whether `run` is executable is part of what a component *is*: a tree
    differing only in that bit produces an image that either works or does
    not."""
    root = tmp_path / "component"
    root.mkdir()
    script = root / "run"
    script.write_text("#!/bin/sh\n")
    plain = directory_digest(root)
    script.chmod(0o755)

    assert directory_digest(root) != plain


def test_directory_digest_ignores_working_artifacts(tmp_path: Path) -> None:
    """A `__pycache__` left by running the server once must not change the
    component's pin and rebuild the image."""
    root = tmp_path / "component"
    (root / "__pycache__").mkdir(parents=True)
    (root / "server.py").write_text("print(1)\n")
    clean = directory_digest(root)
    (root / "__pycache__" / "server.pyc").write_bytes(b"\x00\x01")

    assert directory_digest(root) == clean


# --------------------------------------------------------------------------
# resolution: everything fails before anything is built
# --------------------------------------------------------------------------


def test_an_unknown_mcp_fails_and_names_what_is_available() -> None:
    with pytest.raises(SpecError) as excinfo:
        _resolve("unknown-mcp.toml")

    message = str(excinfo.value)
    assert "definitely-not-published" in message
    # Both real components listed, so a contributor who guessed wrong learns
    # what to guess instead rather than opening a directory listing.
    assert "clock" in message and "notes" in message


def test_every_unresolved_name_is_reported_in_one_message(tmp_path: Path) -> None:
    """A contributor who typed two names wrong should learn both the first
    time, not one build at a time."""
    spec = tmp_path / "spec.toml"
    spec.write_text(
        'base = "ge-minimal:0.1.0"\n'
        '[[mcp]]\nname = "nope-one"\n'
        '[[mcp]]\nname = "nope-two"\n'
    )
    with pytest.raises(SpecError) as excinfo:
        resolve_spec(
            load_spec_document(spec),
            catalog_root=CATALOG_ROOT,
            base_digest=BASE_DIGEST,
        )
    message = str(excinfo.value)
    assert "nope-one" in message and "nope-two" in message
    assert "2 of 2" in message


def test_a_version_pin_that_does_not_match_is_an_error() -> None:
    """A pin that silently resolves to whatever is there is not a pin."""
    with pytest.raises(SpecError, match="9.9.9"):
        _resolve("wrong-version.toml")


def test_selecting_the_same_server_twice_is_an_error(tmp_path: Path) -> None:
    """One name is one directory under /opt/ge/mcp, so the second would
    overwrite the first rather than add anything."""
    spec = tmp_path / "spec.toml"
    spec.write_text(
        'base = "ge-minimal:0.1.0"\n[[mcp]]\nname = "clock"\n[[mcp]]\nname = "clock"\n'
    )
    with pytest.raises(SpecError, match="selected twice"):
        resolve_spec(
            load_spec_document(spec),
            catalog_root=CATALOG_ROOT,
            base_digest=BASE_DIGEST,
        )


def test_a_git_source_must_pin_a_full_commit(tmp_path: Path) -> None:
    """R28's protocol is a commit. A branch is a moving target, so a spec
    pinned to one produces different bytes under the same digest."""
    spec = tmp_path / "spec.toml"
    spec.write_text(
        'base = "ge-minimal:0.1.0"\n'
        "[[mcp]]\n"
        'name = "theirs"\n'
        'repo = "https://github.com/someone/mcp"\n'
        'commit = "main"\n'
    )
    with pytest.raises(SpecError, match="40-character SHA"):
        resolve_spec(
            load_spec_document(spec),
            catalog_root=CATALOG_ROOT,
            base_digest=BASE_DIGEST,
        )


def test_a_git_repo_that_starts_with_a_dash_is_refused() -> None:
    """The repo reaches `git remote add` as an argv value, where `-` is an option."""
    with pytest.raises(SpecError, match="starts with '-'"):
        parse_git_entry({"repo": "-upload-pack=evil", "commit": "a" * 40}, "t")


@pytest.mark.parametrize("subdir", ["/etc", "../etc", "a/../b", "a\\b", "a//b"])
def test_a_git_subdir_must_be_a_relative_path(subdir: str) -> None:
    """A subdir is joined onto the checkout, and an absolute path replaces it."""
    with pytest.raises(SpecError, match="relative path"):
        parse_git_entry(
            {
                "repo": "https://github.com/someone/mcp",
                "commit": "a" * 40,
                "subdir": subdir,
            },
            "t",
        )


def test_a_relative_git_subdir_is_kept() -> None:
    """The validated subdir is what `fetch_git_component` joins onto the clone."""
    source = parse_git_entry(
        {
            "repo": "https://github.com/someone/mcp",
            "commit": "a" * 40,
            "subdir": "servers/echo",
        },
        "t",
    )
    assert source.subdir == "servers/echo"


async def test_fetching_a_git_repo_that_starts_with_a_dash_is_refused(
    tmp_path: Path,
) -> None:
    """The clone helper refuses the option-shaped repo before it runs git."""
    source = McpSource(
        kind=McpSourceKind.GIT, repo="-upload-pack=evil", commit="a" * 40
    )
    with pytest.raises(ComposeError, match="starts with '-'"):
        await fetch_git_component(source, tmp_path / "checkout")


async def test_fetching_a_git_source_with_an_escaping_subdir_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    """The clone helper re-checks the subdir before joining it onto the clone."""

    async def no_git(*_args, **_kwargs):
        """The guard must run before any git command."""
        raise AssertionError("git ran for an escaping subdir")

    monkeypatch.setattr(image_compose_module, "_run", no_git)
    source = McpSource(
        kind=McpSourceKind.GIT,
        repo="https://github.com/someone/mcp",
        commit="a" * 40,
        subdir="../etc",
    )
    with pytest.raises(ComposeError, match="relative path"):
        await fetch_git_component(source, tmp_path / "checkout")


async def test_fetching_a_git_subdir_symlink_that_escapes_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    """A relative subdir can still be a symlink out of the clone."""
    target = tmp_path / "checkout"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "component").symlink_to(outside, target_is_directory=True)

    async def no_git(*_args, **_kwargs):
        """The clone steps need no git to exercise the containment check."""
        return 0, "", ""

    monkeypatch.setattr(image_compose_module, "_run", no_git)
    source = McpSource(
        kind=McpSourceKind.GIT,
        repo="https://github.com/someone/mcp",
        commit="a" * 40,
        subdir="component",
    )
    with pytest.raises(ComposeError, match="outside the checkout"):
        await fetch_git_component(source, target)


def test_a_system_package_that_is_not_a_package_name_is_refused(
    tmp_path: Path,
) -> None:
    """These strings are interpolated into a generated `apt-get install` line."""
    spec = tmp_path / "spec.toml"
    spec.write_text(
        'base = "ge-minimal:0.1.0"\n'
        'system_packages = ["jq; rm -rf /"]\n'
        '[[mcp]]\nname = "clock"\n'
    )
    with pytest.raises(SpecError, match="not a package name"):
        resolve_spec(
            load_spec_document(spec),
            catalog_root=CATALOG_ROOT,
            base_digest=BASE_DIGEST,
        )


def test_a_declared_base_digest_that_has_moved_is_refused(tmp_path: Path) -> None:
    spec = tmp_path / "spec.toml"
    spec.write_text(
        'base = "ge-minimal:0.1.0"\n'
        f'base_digest = "{OTHER_BASE_DIGEST}"\n'
        '[[mcp]]\nname = "clock"\n'
    )
    with pytest.raises(SpecError, match="tag moved under the spec"):
        resolve_spec(
            load_spec_document(spec),
            catalog_root=CATALOG_ROOT,
            base_digest=BASE_DIGEST,
        )


def test_a_component_declaring_a_relative_state_root_is_refused(
    tmp_path: Path,
) -> None:
    """`ge-roots` keeps only absolute paths, so a relative one would be silently
    dropped and its data would never reach `collect`."""
    component = tmp_path / "wonky"
    component.mkdir()
    (component / "component.toml").write_text(
        'name = "wonky"\nversion = "0.1.0"\nrun = "true"\nroots = ["state"]\n'
    )
    with pytest.raises(SpecError, match="not absolute"):
        resolve_catalog_component("wonky", catalog_root=tmp_path)


# --------------------------------------------------------------------------
# the rendered build
# --------------------------------------------------------------------------


def test_the_dockerfile_orders_layers_for_cache_reuse(tmp_path: Path) -> None:
    """Base, packages, one layer per MCP in name order, manifest last.

    Not decoration. The prefix is a pure function of the sorted selection, so
    adding a server that declares no new package rebuilds exactly one layer
    rather than the image.
    """
    document = load_spec_document(SPECS / "two-mcp.toml")
    document["system_packages"] = ["jq"]
    spec = resolve_spec(
        document, catalog_root=CATALOG_ROOT, base_digest=BASE_DIGEST, where="<t>"
    )
    lines = render_dockerfile(spec).splitlines()
    index = {
        "from": next(i for i, ln in enumerate(lines) if ln.startswith("FROM ")),
        "apt": next(i for i, ln in enumerate(lines) if ln.startswith("RUN apt-get")),
        "clock": next(i for i, ln in enumerate(lines) if "COPY mcp/clock/" in ln),
        "notes": next(i for i, ln in enumerate(lines) if "COPY mcp/notes/" in ln),
        "manifest": next(
            i for i, ln in enumerate(lines) if "COPY ge-contract.json" in ln
        ),
    }

    assert index["from"] < index["apt"] < index["clock"] < index["notes"]
    assert index["notes"] < index["manifest"]
    assert lines[index["from"]] == f"FROM {BASE_IMAGE}"
    assert "jq" in lines[index["apt"] + 1]


def test_a_selection_needing_no_packages_gets_no_apt_layer() -> None:
    """`ge-minimal` plus two small components should be the base plus a few
    kilobytes. An `apt-get update` layer for an empty package list would be
    tens of megabytes of index for nothing."""
    rendered = render_dockerfile(_resolve("two-mcp.toml"))

    assert "apt-get" not in rendered


def test_the_dockerfile_never_touches_the_five_verbs() -> None:
    """D16's whole point: composition adds `mcp <name>` handlers and nothing
    else, so `task.toml` generation does not branch on which image it got."""
    rendered = render_dockerfile(_resolve("two-mcp.toml"))

    for verb in ("ge-entrypoint", "ge-stage", "ge-collect", "ge-import"):
        assert verb not in rendered
    assert "ENTRYPOINT" not in rendered


def test_the_spec_digest_is_recorded_in_the_image_itself() -> None:
    """Given only a running container, the selection behind it is one label
    away. Without it, a composed image on a machine whose index was rebuilt is
    anonymous."""
    spec = _resolve("two-mcp.toml")

    assert spec.digest in render_dockerfile(spec)


def test_the_run_script_execs_rather_than_forks() -> None:
    """A wrapper that forks and waits puts a shell between the dispatcher and
    the server, and stdio through an extra process is how a handshake goes
    missing."""
    mcp = _resolve("two-mcp.toml").mcps[0]
    script = render_run_script(mcp)

    assert script.startswith("#!/bin/sh")
    assert "exec python3 -u server.py" in script


def test_the_env_file_quotes_values_for_sourcing() -> None:
    mcp = _resolve("two-mcp.toml").mcps[0]
    rendered = render_env_file(mcp)

    assert "CLOCK_STATE_ROOT='/.ge_state/clock'" in rendered
    assert "export CLOCK_STATE_ROOT" in rendered


@pytest.mark.parametrize("key", ["BAD; touch /tmp/pwn", "reboot\n"])
def test_an_env_key_that_is_not_an_identifier_is_refused(
    key: str, tmp_path: Path
) -> None:
    """The env file is sourced, so a key is shell syntax unless it is a name."""
    component = tmp_path / "wonky"
    component.mkdir()
    (component / "component.toml").write_text(
        'name = "wonky"\nversion = "0.1.0"\nrun = "true"\n[env]\n'
        f'{json.dumps(key)} = "value"\n'
    )
    with pytest.raises(SpecError, match="env key"):
        resolve_catalog_component("wonky", catalog_root=tmp_path)


def test_the_roots_file_declares_the_components_state(tmp_path: Path) -> None:
    """This one file is what keeps `stage` and `collect` independent of the
    selection: `ge-roots` unions it across every installed server."""
    mcps = _resolve("two-mcp.toml").mcps
    for mcp, root in zip(mcps, ("clock", "notes"), strict=True):
        assert f"/.ge_state/{root}" in render_roots_file(mcp)


def test_the_manifest_advertises_every_server_and_keeps_the_base_verbs() -> None:
    """The advertisement is what lets 012's checker probe each server rather
    than only the dispatcher, and what lets the workbench generate
    `[[environment.mcp_servers]]` without knowing which image it got."""
    spec = _resolve("two-mcp.toml")
    manifest = render_manifest(spec, _base_manifest())

    assert manifest["mcp_servers"] == ["clock", "echo", "notes"]
    assert manifest["verbs"] == _base_manifest().verbs
    assert "/filesystem" in manifest["state_roots"]
    assert "/.ge_state/clock" in manifest["state_roots"]
    assert manifest["composed_from"]["spec_digest"] == spec.digest
    assert manifest["collect_path_env"] == "GE_COLLECT_PATH"


def test_the_staged_context_generates_the_dispatcher_files(tmp_path: Path) -> None:
    """`run`, `env`, and `roots` are written *after* the component tree is
    copied, so a component shipping files by those names cannot shadow the
    dispatcher's contract."""
    spec = _resolve("two-mcp.toml")
    stage_build_context(spec, tmp_path, _base_manifest())

    assert (tmp_path / "Dockerfile").is_file()
    for name in ("clock", "notes"):
        component = tmp_path / "mcp" / name
        assert (component / "server.py").is_file()
        assert (component / "run").read_text().startswith("#!/bin/sh")
        assert (component / "roots").read_text().count("/.ge_state/") == 1
    manifest = json.loads((tmp_path / "ge-contract.json").read_text())
    assert manifest["image"] == spec.tag


# --------------------------------------------------------------------------
# recording
# --------------------------------------------------------------------------


async def test_a_certified_composition_is_recorded_as_built(session) -> None:
    result = _result("ge-composed:aaaa", ok=True)

    spec_id = await record_composition(session, result)

    row = await session.get(ImageBuildSpec, spec_id)
    assert row.status is ImageBuildStatus.BUILT
    assert row.spec_digest == result.spec.digest
    assert row.tag == result.spec.tag
    assert row.base_digest == BASE_DIGEST
    assert row.built_image_id is not None
    assert row.build_error is None

    image = await session.get(EnvironmentImage, row.built_image_id)
    assert image.image_origin is ImageOrigin.COMPOSED
    assert image.contract_ok is True
    # The ticket's own exclusion, visible in the row: local daemon builds only,
    # so 017's portability signal correctly reports "not yet portable".
    assert image.registry_host is None


async def test_a_composition_that_fails_certification_is_not_usable(session) -> None:
    """The acceptance criterion, and the one place two tickets could have
    contradicted each other.

    012 wants a `contract_ok = false` row to be *recordable*; 018 wants the
    image "not recorded as usable". Both hold: the image row exists with its
    per-verb detail, and it is the *spec* that stays unusable. Deleting the
    image would leave a reviewer with a status and nothing to read.
    """
    result = _result("ge-composed:bbbb", ok=False)

    spec_id = await record_composition(session, result)

    row = await session.get(ImageBuildSpec, spec_id)
    assert row.status is ImageBuildStatus.FAILED
    assert row.status is not ImageBuildStatus.BUILT
    assert "five-verb contract" in row.build_error

    image = await session.get(EnvironmentImage, row.built_image_id)
    assert image is not None, "the evidence must survive the failure"
    assert image.contract_ok is False
    assert image.image_origin is ImageOrigin.COMPOSED


async def test_the_selection_is_recorded_in_layer_order(session) -> None:
    result = _result("ge-composed:cccc", ok=True)

    spec_id = await record_composition(session, result)

    rows = (
        await session.scalars(
            sa.select(ImageBuildSpecMcp)
            .where(ImageBuildSpecMcp.spec_id == spec_id)
            .order_by(ImageBuildSpecMcp.position)
        )
    ).all()
    assert [row.name for row in rows] == ["clock", "notes"]
    assert [row.position for row in rows] == [0, 1]
    assert all(row.source_kind is McpSourceKind.CATALOG for row in rows)
    assert all(row.content_digest.startswith("sha256:") for row in rows)


async def test_recomposing_the_same_selection_reuses_the_row(session) -> None:
    """The digest is unique, so a second compose of the same selection updates
    one row rather than accumulating a second answer for the same cache key."""
    first = await record_composition(session, _result("ge-composed:dddd", ok=True))
    second = await record_composition(session, _result("ge-composed:dddd", ok=True))

    assert first == second
    count = await session.scalar(sa.select(sa.func.count()).select_from(ImageBuildSpec))
    assert count == 1


async def test_pending_cache_lookup_cannot_demote_a_built_spec(session) -> None:
    built = _result("ge-composed:cache-ready", ok=True)
    spec_id = await record_composition(session, built)
    row = await session.get(ImageBuildSpec, spec_id)
    built_image_id = row.built_image_id

    same_id = await record_composition(session, ComposeResult(spec=built.spec))

    await session.refresh(row)
    assert same_id == spec_id
    assert row.status is ImageBuildStatus.BUILT
    assert row.built_image_id == built_image_id
    assert row.build_error is None


async def test_pending_cache_lookup_cannot_erase_a_failed_spec(session) -> None:
    failed = _result("ge-composed:cache-failed", ok=False)
    spec_id = await record_composition(session, failed)
    row = await session.get(ImageBuildSpec, spec_id)

    same_id = await record_composition(session, ComposeResult(spec=failed.spec))

    await session.refresh(row)
    assert same_id == spec_id
    assert row.status is ImageBuildStatus.FAILED
    assert row.build_error == "failed the five-verb contract: mcp"


async def test_status_cannot_be_claimed_by_a_caller(session) -> None:
    """`record_composition` derives `status` from the report, exactly as
    `record_contract_check` derives `contract_ok`. There is no argument through
    which a caller could claim otherwise."""
    result = _result("ge-composed:eeee", ok=False)
    result.status = ImageBuildStatus.BUILT  # a caller lying about the outcome

    spec_id = await record_composition(session, result)

    row = await session.get(ImageBuildSpec, spec_id)
    assert row.status is ImageBuildStatus.FAILED


# --------------------------------------------------------------------------
# R32: published AND reviewed, both, never either
# --------------------------------------------------------------------------


async def test_publishing_alone_does_not_make_a_composed_image_shareable(
    session,
) -> None:
    """R32, in the schema rather than in a comment.

    `is_shareable` is a stored generated column, so this is not a rule an
    application path can forget, a backfill can bypass, or a psql session can
    set by hand. The security review is P3 and undesigned and nothing here
    implements it -- what is implemented is that publication alone is not
    enough.
    """
    spec_id = await record_composition(session, _result("ge-composed:ffff", ok=True))
    row = await session.get(ImageBuildSpec, spec_id)
    assert row.is_shareable is False

    row.published_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(row)
    assert row.is_shareable is False, "published, not yet reviewed"

    row.review_state = SecurityReviewState.APPROVED
    await session.flush()
    await session.refresh(row)
    assert row.is_shareable is True


async def test_review_alone_does_not_make_a_composed_image_shareable(
    session,
) -> None:
    spec_id = await record_composition(session, _result("ge-composed:0001", ok=True))
    row = await session.get(ImageBuildSpec, spec_id)

    row.review_state = SecurityReviewState.APPROVED
    await session.flush()
    await session.refresh(row)

    assert row.is_shareable is False


async def test_a_composed_image_starts_task_scoped(session) -> None:
    """SPEC 5.4's terminal, legal state: an image built into one contributor's
    own container needs no review, because the blast radius is a task they
    already control. Review is the price of becoming available to everyone
    else."""
    spec_id = await record_composition(session, _result("ge-composed:0002", ok=True))
    row = await session.get(ImageBuildSpec, spec_id)

    assert row.review_state is SecurityReviewState.TASK_SCOPED
    assert row.published_at is None
    assert row.is_shareable is False


async def test_an_unbuilt_spec_cannot_be_published(session) -> None:
    """A published spec with no bytes behind it would sit one review away from
    shareable while naming nothing."""
    result = _result("ge-composed:0003", ok=False)
    spec_id = await record_composition(session, result)
    row = await session.get(ImageBuildSpec, spec_id)

    savepoint = await session.begin_nested()
    row.published_at = datetime.now(UTC)
    with pytest.raises((IntegrityError, DBAPIError)):
        await session.flush()
    await savepoint.rollback()


async def test_a_built_spec_must_name_an_image(session) -> None:
    savepoint = await session.begin_nested()
    session.add(
        ImageBuildSpec(
            spec_digest="sha256:" + "9" * 64,
            schema_version=SPEC_SCHEMA,
            base_reference=BASE_IMAGE,
            tag="ge-composed:0004",
            status=ImageBuildStatus.BUILT,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError)):
        await session.flush()
    await savepoint.rollback()


async def test_a_source_that_does_not_pin_is_refused(session) -> None:
    """A pin that does not pin would let two byte sets share one spec digest,
    which is the single thing content addressing exists to prevent."""
    spec_id = await record_composition(session, _result("ge-composed:0005", ok=True))

    savepoint = await session.begin_nested()
    session.add(
        ImageBuildSpecMcp(
            spec_id=spec_id,
            name="unpinned",
            position=9,
            source_kind=McpSourceKind.GIT,
            source_repo="https://github.com/someone/mcp",
            source_commit=None,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError)):
        await session.flush()
    await savepoint.rollback()


# --------------------------------------------------------------------------
# docker: real builds
# --------------------------------------------------------------------------


@pytest.mark.docker
async def test_composing_twice_builds_once() -> None:
    """The cache, end to end and against the daemon.

    The first run builds; the second must not invoke `docker build` and must
    return the same image digest. Without this, image count grows with task
    count.
    """
    first = await compose_image(
        SPECS / "two-mcp.toml", catalog_root=CATALOG_ROOT, rebuild=True
    )
    assert first.status is ImageBuildStatus.BUILT, first.render()
    assert first.cache_hit is False

    second = await compose_image(SPECS / "two-mcp.toml", catalog_root=CATALOG_ROOT)
    assert second.cache_hit is True
    assert second.spec.digest == first.spec.digest
    assert second.image_digest == first.image_digest


@pytest.mark.docker
async def test_a_composed_image_certifies_against_the_five_verbs() -> None:
    """012's checker, run on our own output. A composed image that fails is a
    build failure, so this is the criterion the builder is judged by."""
    result = await compose_image(SPECS / "two-mcp.toml", catalog_root=CATALOG_ROOT)

    assert result.report is not None
    assert result.report.contract_ok is True, result.render()
    # Both servers advertised, so both were probed with a real handshake -- and
    # `echo` from the base is still there, which is what "composition only adds
    # handlers" means concretely.
    assert set(result.report.advertised_mcp_servers) == {"clock", "echo", "notes"}


@pytest.mark.docker
async def test_a_composed_image_stays_close_to_its_base() -> None:
    """The ticket's size tripwire, with the diagnosis corrected.

    The harvest measured apex's bulk as 8.9 GB across eleven virtualenvs, not
    as a fat base -- so the honest check is against *the base*, not against
    apex's 5.42 GB. Two components that add a few kilobytes of Python should
    add a few kilobytes of image.
    """
    result = await compose_image(SPECS / "two-mcp.toml", catalog_root=CATALOG_ROOT)
    base = subprocess.run(
        ["docker", "image", "inspect", BASE_IMAGE, "--format", "{{.Size}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    overhead = result.size_bytes - int(base.stdout.strip())

    assert 0 <= overhead < 5_000_000, f"two tiny MCPs added {overhead} bytes"


@pytest.mark.docker
async def test_an_image_that_fails_certification_is_a_build_failure() -> None:
    """The `deadlocking` component starts and answers nothing.

    "The process did not exit non-zero" passes; the `initialize` handshake times
    out. The image builds cleanly and must not be usable -- and must still be
    on disk, because the per-verb detail is the whole finding.
    """
    result = await compose_image(
        SPECS / "deadlocking.toml",
        catalog_root=TEST_CATALOG,
        rebuild=True,
        mcp_timeout=5.0,
    )

    assert result.status is ImageBuildStatus.FAILED
    assert result.usable is False
    assert result.report is not None and result.report.contract_ok is False
    assert _image_present(result.tag), "the evidence must stay inspectable"


@pytest.mark.docker
async def test_adding_a_server_reuses_the_layers_below_it() -> None:
    """Layer ordering, measured rather than asserted.

    A one-MCP image and a two-MCP image that share `clock` must share every
    layer up to and including it -- that is what "adding a fourth MCP rebuilds
    one layer" means, and it is only true because the prefix is a pure function
    of the sorted selection.
    """
    two = await compose_image(SPECS / "two-mcp.toml", catalog_root=CATALOG_ROOT)
    one = await compose_image(
        SPECS / "one-mcp.toml", catalog_root=CATALOG_ROOT, rebuild=True
    )

    def layers(reference: str) -> list[str]:
        out = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                reference,
                "--format",
                "{{json .RootFS.Layers}}",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(out.stdout)

    shared = layers(one.tag)
    full = layers(two.tag)
    assert full[: len(shared) - 1] == shared[:-1], "the base prefix must be shared"


def test_the_digest_does_not_depend_on_where_the_catalog_lives(
    tmp_path: Path,
) -> None:
    """The cache must survive a different checkout location.

    The component's *path* is where it was read from on one machine; its
    content digest is what was read. Hashing the path would mean the same
    selection resolved from `/Users/a/repo` and from `/srv/build/repo` builds
    the same bytes twice, which is the failure content addressing exists to
    prevent.
    """
    shutil.copytree(CATALOG_ROOT, tmp_path / "elsewhere")
    here = _resolve("two-mcp.toml")
    there = resolve_spec(
        load_spec_document(SPECS / "two-mcp.toml"),
        catalog_root=tmp_path / "elsewhere",
        base_digest=BASE_DIGEST,
        where="<elsewhere>",
    )

    assert here.digest == there.digest
    # Provenance still differs, and that is correct: the row records where this
    # build read the component from.
    assert here.mcps[0].source.path != there.mcps[0].source.path
