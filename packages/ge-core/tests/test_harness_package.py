"""Portable harness package safety and identity."""

import gzip
import io
import tarfile

import pytest

from ge_cli_core.bounded_tar import MAX_TAR_HEADER_BYTES, MAX_TAR_HEADER_CHAIN
from ge_cli_core.harness_package import manifest, pack, safe_path, unpack


def test_package_round_trip_is_deterministic():
    """Both upload paths preserve source bytes and yield the same archive."""
    files = {
        "main.py": b"print('hello')\n",
        "se.toml": b'[harness]\nname="hello"\nentrypoint="main:Harness"\n',
    }
    archive = pack(files)
    assert pack(dict(reversed(list(files.items())))) == archive
    assert unpack(archive) == files
    assert manifest(files).entrypoint == "main:Harness"


@pytest.mark.parametrize(
    "path",
    [
        "../escape",
        "/escape",
        "a/../escape",
        "a//b",
        "a\\b",
        ".git/config",
        "a/.git/config",
        "",
    ],
)
def test_unsafe_paths_are_rejected(path):
    """No archive member may leave the destination or replace Git configuration."""
    with pytest.raises(ValueError):
        safe_path(path)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_links_and_special_files_are_rejected(kind):
    """Only ordinary source files are admitted from archives."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        entry = tarfile.TarInfo("source.py")
        entry.type = kind
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)
    with pytest.raises(ValueError, match="non-regular"):
        unpack(data.getvalue())


def test_manifest_checks_entrypoint_and_dependency_pins():
    """A file reference or a dependency range cannot masquerade as a runnable pin."""
    files = {"se.toml": b'[harness]\nname="hello"\nentrypoint="missing:Harness"\n'}
    with pytest.raises(ValueError, match="absent"):
        manifest(files)
    files["missing.py"] = b""
    files["se.toml"] += b'requirements="requirements.txt"\n'
    files["requirements.txt"] = b"httpx>=0.28\n"
    with pytest.raises(ValueError, match="exact"):
        manifest(files)
    files["requirements.txt"] = b"httpx==0.28.1\n"
    assert manifest(files).requirements == "requirements.txt"


def test_executable_mode_survives_source_round_trip():
    """A native executable remains executable after upload and pull."""
    from ge_cli_core.harness_package import SourceFiles

    files = SourceFiles()
    files["run.sh"] = b"#!/bin/sh\necho hello\n"
    files.executables.add("run.sh")
    archive = pack(files)
    restored = unpack(archive)
    assert restored.executables == {"run.sh"}
    assert pack(restored) == archive
    assert pack(dict(files)) != archive


def test_source_scan_refuses_platform_keys():
    """Uploaded source cannot embed a GE API credential."""
    from ge_cli_core.harness_package import scan_source

    with pytest.raises(ValueError, match="credentials"):
        scan_source({"main.py": b'KEY="ge-sk-0123456789ab.' + b"a" * 43 + b'"'})


@pytest.mark.parametrize("repository", [False, True])
def test_directory_members_count_towards_archive_limit(monkeypatch, repository):
    """Metadata-only archives cannot bypass the member budget."""
    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_DIRECTORY_HEADERS", 2)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for index in range(3):
            entry = tarfile.TarInfo(("root/" if repository else "") + f"folder-{index}")
            entry.type = tarfile.DIRTYPE
            archive.addfile(entry)
    read = harness_package.unpack_repository if repository else harness_package.unpack
    with pytest.raises(ValueError, match="count"):
        read(data.getvalue())


def test_requirements_comments_and_hashes_are_exact_pins():
    """pip annotations do not change an exact package version."""
    files = {
        "se.toml": b'[harness]\nname="pins"\nrequirements="requirements.txt"\n',
        "requirements.txt": b"httpx==0.28.1 --hash=sha256:abc # pinned\n",
    }
    assert manifest(files).requirements == "requirements.txt"


def test_hidden_tar_metadata_has_an_expansion_limit(monkeypatch):
    """PAX headers cannot allocate unbounded decompressed metadata."""
    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_METADATA_BYTES", 1024)
    monkeypatch.setattr(harness_package, "MAX_UNPACKED", 10)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        entry = tarfile.TarInfo("source.py")
        entry.pax_headers = {"comment": "x" * 20000}
        archive.addfile(entry, io.BytesIO(b""))
    with pytest.raises(ValueError, match="metadata"):
        unpack(data.getvalue())


@pytest.mark.parametrize("setting", ["MAX_UNPACKED", "MAX_FILES"])
def test_archive_budgets_refuse_oversized_packages(monkeypatch, setting):
    """Expanded bytes and regular files each enforce their cap."""
    from ge_cli_core import harness_package

    data = pack({"first.py": b"1234", "second.py": b"5678"})
    monkeypatch.setattr(harness_package, setting, 1)
    with pytest.raises(ValueError, match="exceeds"):
        unpack(data)


def test_an_archive_over_32_mib_packs_and_unpacks(monkeypatch):
    """No compressed-size limit; storing without compression keeps this fast."""
    from functools import partial

    monkeypatch.setattr(gzip, "GzipFile", partial(gzip.GzipFile, compresslevel=0))
    files = {"blob.bin": bytes(33 << 20)}
    data = pack(files)
    assert len(data) > 32 << 20
    assert unpack(data) == files


def test_unpack_does_not_require_temporary_disk(monkeypatch):
    """Source ingestion works without an operating-system temporary directory."""
    import tempfile

    def refuse_disk(*args, **kwargs):
        """Simulate a deployment without writable temporary disk."""
        raise OSError("no temporary disk")

    data = pack({"main.py": b"print(1)"})
    monkeypatch.setattr(tempfile, "TemporaryFile", refuse_disk)
    assert unpack(data) == {"main.py": b"print(1)"}


def test_extended_tar_header_chain_is_refused():
    """tarfile holds each PAX or GNU header whole, so one member's chain is bounded."""
    long_name = tarfile.TarInfo("d/" + "n" * 150).tobuf(tarfile.GNU_FORMAT)
    member = long_name[-tarfile.BLOCKSIZE :]
    data = (
        long_name[: -tarfile.BLOCKSIZE] * (MAX_TAR_HEADER_CHAIN + 1)
        + member
        + b"\0" * 1024
    )
    with pytest.raises(ValueError, match="more than 8 tar headers"):
        unpack(gzip.compress(data))


def test_a_member_header_over_the_byte_cap_is_refused():
    """tarfile holds one member's PAX header whole, so its bytes are capped."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as archive:
        entry = tarfile.TarInfo("source.py")
        entry.pax_headers = {"comment": "x" * (MAX_TAR_HEADER_BYTES + 1)}
        archive.addfile(entry, io.BytesIO(b""))
    with pytest.raises(ValueError, match="tar headers pass"):
        unpack(gzip.compress(data.getvalue()))


def test_global_pax_headers_over_the_byte_cap_are_refused():
    """Global PAX metadata accumulates across the stream, not per member."""
    header = tarfile.TarInfo.create_pax_global_header({"comment": "x" * 600_000})
    with pytest.raises(ValueError, match="tar headers pass"):
        unpack(gzip.compress(header * 2 + b"\0" * 1024))


def test_sparse_tar_member_is_refused():
    """tarfile reads an old-GNU sparse map without bound; no harness needs one."""
    entry = tarfile.TarInfo("sparse.bin")
    entry.type = tarfile.GNUTYPE_SPARSE
    entry.size = 0
    data = entry.tobuf(tarfile.GNU_FORMAT) + b"\0" * 1024
    with pytest.raises(ValueError, match="sparse"):
        unpack(gzip.compress(data))


def test_small_pax_headers_share_one_expansion_budget(monkeypatch):
    """Individually small metadata fields cannot reset the cumulative tar budget."""
    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_METADATA_BYTES", 20 * 1024)
    monkeypatch.setattr(harness_package, "MAX_UNPACKED", 1)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        for index in range(3):
            entry = tarfile.TarInfo(f"source{index}.py")
            entry.pax_headers = {"comment": "x" * 8000}
            archive.addfile(entry, io.BytesIO(b""))
    with pytest.raises(ValueError, match="metadata"):
        unpack(data.getvalue())


def test_source_scan_uses_configured_platform_prefix():
    """Custom installation keys receive the same credential refusal as defaults."""
    from ge_cli_core.harness_package import scan_source

    with pytest.raises(ValueError, match="credentials"):
        scan_source(
            {"main.py": b'KEY="acme-key-012345abcdef.' + b"a" * 32 + b'"'},
            platform_key_prefix="acme-key-",
        )


def test_nested_source_archives_share_one_inspection_budget(monkeypatch):
    """Separately admissible nested archives cannot each reset upload inspection."""
    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_UNPACKED", 100_000)
    archive = pack({"plain.txt": b"ordinary source"})
    harness_package.scan_source({"one.tar.gz": archive})
    harness_package.scan_source({"two.tar.gz": archive})
    with pytest.raises(ValueError, match="inspection"):
        harness_package.scan_source({"one.tar.gz": archive, "two.tar.gz": archive})


@pytest.mark.parametrize(
    "parent", ["a" * 81, "https://example.com/source", "line\\nbreak"]
)
def test_manifest_parent_is_a_bounded_catalog_or_version_identity(parent):
    """Untrusted parent metadata cannot become arbitrarily large list output."""
    with pytest.raises(ValueError):
        manifest({"se.toml": f'[harness]\nname="child"\nparent="{parent}"\n'.encode()})


@pytest.mark.parametrize("path", ["a" * 256, "é" * 128, "/".join(["a" * 250] * 17)])
def test_package_paths_fit_portable_filesystem_limits(path):
    """Both byte-sized components and total paths must remain extractable."""
    with pytest.raises(ValueError, match="path"):
        safe_path(path)


@pytest.mark.parametrize(
    "field,value", [("entrypoint", "main:" + "A" * 1024), ("requirements", "a" * 1025)]
)
def test_manifest_file_metadata_is_bounded(field, value):
    """All stored file references stay small, including an oversized class name."""
    with pytest.raises(ValueError):
        manifest(
            {
                "se.toml": f'[harness]\nname="child"\n{field}="{value}"\n'.encode(),
                "main.py": b"",
            }
        )


def test_manifest_parent_accepts_catalog_and_version_identities():
    """Parent references accept catalog slugs and immutable version UUIDs."""
    for parent in ("terminus-2", "01234567-89ab-cdef-0123-456789abcdef"):
        assert (
            manifest(
                {"se.toml": f'[harness]\nname="child"\nparent="{parent}"\n'.encode()}
            ).parent
            == parent
        )


def test_valid_component_byte_boundary_remains_usable():
    """ASCII and Unicode filenames use byte limits without rejecting valid edges."""
    for path in ("a" * 255, "é" * 127 + "a"):
        assert safe_path(path) == path


def test_manifest_byte_limit_precedes_toml_parsing(monkeypatch):
    """Oversized configuration never reaches the TOML parser."""
    from unittest.mock import Mock

    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_MANIFEST_BYTES", 32, raising=False)
    parse = Mock(side_effect=AssertionError("parser must not run"))
    monkeypatch.setattr(harness_package.tomllib, "loads", parse)
    with pytest.raises(ValueError, match="se.toml.*limit"):
        manifest({"se.toml": b"x" * 33})
    parse.assert_not_called()


@pytest.mark.parametrize(
    "limit,contents",
    [
        ("MAX_REQUIREMENTS_BYTES", b"a" * 33),
        ("MAX_REQUIREMENT_LINE_BYTES", b"pkg==1 " + b"\\\n" * 20 + b"a" * 30),
        ("MAX_REQUIREMENT_LINES", b"pkg==1\n" * 33),
    ],
)
def test_requirement_limits_precede_requirement_parsing(monkeypatch, limit, contents):
    """Bound bytes, joined lines and line count before parsing any requirement."""
    from unittest.mock import Mock

    import packaging.requirements

    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, limit, 32, raising=False)
    parse = Mock(side_effect=AssertionError("parser must not run"))
    monkeypatch.setattr(packaging.requirements, "Requirement", parse)
    with pytest.raises(ValueError, match="requirements.*limit"):
        manifest(
            {
                "se.toml": (
                    b'[harness]\nname="bounds"\nrequirements="requirements.txt"\n'
                ),
                "requirements.txt": contents,
            }
        )
    parse.assert_not_called()


@pytest.mark.parametrize(
    "config,requirements",
    [
        (b'[harness]\nname="okay"\nunexpected="DO_NOT_ECHO"\n', None),
        (b'[harness]\nname="DO_NOT_ECHO', None),
        (
            b'[harness]\nname="okay"\nrequirements="requirements.txt"\n',
            b"DO_NOT_ECHO !!!",
        ),
        (b"\xffDO_NOT_ECHO", None),
        (
            b'[harness]\nname="okay"\nrequirements="requirements.txt"\n',
            b"\xffDO_NOT_ECHO",
        ),
    ],
)
def test_configuration_errors_do_not_echo_uploaded_input(config, requirements):
    """Parser refusals expose bounded guidance instead of uploaded configuration."""
    files = {"se.toml": config}
    if requirements is not None:
        files["requirements.txt"] = requirements
    with pytest.raises(ValueError) as refused:
        manifest(files)
    assert "DO_NOT_ECHO" not in str(refused.value)
    assert len(str(refused.value)) < 200
    assert refused.value.__suppress_context__


def test_requirement_continuations_keep_exact_hash_pins():
    """Bounded logical lines retain ordinary pip hash and continuation support."""
    assert (
        manifest(
            {
                "se.toml": b'[harness]\nname="pins"\nrequirements="requirements.txt"\n',
                "requirements.txt": (
                    b"httpx==0.28.1 \\\r\n --hash=sha256:abc # pinned\n"
                ),
            }
        ).requirements
        == "requirements.txt"
    )


@pytest.mark.parametrize("operation", ["pack", "unpack"])
@pytest.mark.parametrize("paths", [("a", "a/b.py"), ("a/b.py", "a")])
def test_package_refuses_file_directory_collisions(paths, operation):
    """Member order cannot admit a file that must also be a parent directory."""
    files = {path: b"source" for path in paths}
    if operation == "pack":
        with pytest.raises(ValueError, match="collid"):
            pack(files)
        return
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path, content in files.items():
            member = tarfile.TarInfo(path)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    with pytest.raises(ValueError, match="collid"):
        unpack(data.getvalue())


@pytest.mark.parametrize("operation", ["unpack", "unpack_repository", "source_archive"])
def test_corrupt_deflate_is_a_package_validation_error(operation):
    """A real gzip header with a reserved deflate block yields a bounded refusal."""
    from ge_cli_core import harness_package

    corrupted = bytes.fromhex("1f8b0800000000000003") + b"\x07" + b"\0" * 8
    with pytest.raises(ValueError, match="complete .tar.gz"):
        if operation == "source_archive":
            with harness_package.source_archive(corrupted) as archive:
                list(archive)
        else:
            getattr(harness_package, operation)(corrupted)


@pytest.mark.parametrize("operation", ["unpack", "unpack_repository", "source_archive"])
@pytest.mark.parametrize("damage", ["missing", "checksum", "junk"])
def test_package_rejects_invalid_gzip_end(operation, damage):
    """Every archive consumer checks the gzip trailer and rejects trailing junk."""
    from ge_cli_core import harness_package

    data = pack({"root/source.py": b"print(42)\n"})
    if damage == "missing":
        data = data[:-8]
    elif damage == "checksum":
        data = data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
    else:
        data += b"junk"
    with pytest.raises(ValueError, match="complete .tar.gz"):
        if operation == "source_archive":
            with harness_package.source_archive(io.BytesIO(data)) as archive:
                list(archive)
        else:
            getattr(harness_package, operation)(io.BytesIO(data))


@pytest.mark.parametrize("suffix", [b"\0" * 40, b""])
def test_package_accepts_padding_and_data_after_tar(suffix):
    """Gzip can contain extra tar-end data and carry zero padding after its end."""
    original = pack({"source.py": b"source"})
    data = gzip.compress(gzip.decompress(original) + b"after tar") + suffix
    assert unpack(data) == {"source.py": b"source"}


def test_data_after_tar_still_uses_expansion_budget(monkeypatch):
    """Discarded decompressed bytes cannot bypass the existing archive budget."""
    from ge_cli_core import harness_package

    original = pack({"source.py": b"source"})
    raw = gzip.decompress(original)
    monkeypatch.setattr(harness_package, "MAX_UNPACKED", len(raw))
    monkeypatch.setattr(harness_package, "MAX_METADATA_BYTES", 0)
    with pytest.raises(harness_package.SourceBudgetExceeded, match="metadata limit"):
        unpack(gzip.compress(raw + bytes(100_000)))


def test_later_gzip_member_is_checked():
    """A bad concatenated gzip member after the tar terminator is refused."""
    data = pack({"source.py": b"source"}) + gzip.compress(b"tail")[:-8]
    with pytest.raises(ValueError, match="complete .tar.gz"):
        unpack(data)


def test_archive_consumer_error_is_not_replaced():
    """A consumer that stops early retains its error without draining the archive."""
    from ge_cli_core.harness_package import source_archive

    data = pack({"source.py": b"source"})[:-8]
    with pytest.raises(RuntimeError, match="consumer stopped"), source_archive(data):
        raise RuntimeError("consumer stopped")


def test_repository_wrapper_does_not_consume_relative_path_budget():
    """The same 1024-byte source path is accepted via CLI and repository import."""
    from ge_cli_core.harness_package import unpack_repository

    path = "/".join(["a" * 255] * 3 + ["b" * 254, "c"])
    assert len(path.encode()) == 1024
    files = {path: b"executable source"}
    assert unpack(pack(files)) == files
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        member = tarfile.TarInfo("repository-commit/" + path)
        member.size = len(files[path])
        member.mode = 0o755
        archive.addfile(member, io.BytesIO(files[path]))
    imported = unpack_repository(data.getvalue())
    assert imported == files
    assert imported.executables == {path}


@pytest.mark.parametrize(
    "paths",
    [
        ["../main.py"],
        ["/root/main.py"],
        ["./main.py"],
        ["root/main.py", "other/next.py"],
        ["root/" + "/".join(["a" * 255] * 5)],
    ],
)
def test_repository_root_and_relative_paths_remain_validated(paths):
    """Removing transport wrapping does not admit traversal or oversized paths."""
    from ge_cli_core.harness_package import unpack_repository

    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path in paths:
            member = tarfile.TarInfo(path)
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        unpack_repository(data.getvalue())


@pytest.mark.parametrize("separator", [b" ", b" \\\n", b" \\\r\n"])
def test_all_requirement_hash_annotations_preserve_exact_pin_validation(separator):
    """Multiple hashes work on one line or continuations without admitting ranges."""
    requirements = separator.join(
        [
            b"httpx==0.28.1",
            b"--hash=sha256:" + b"a" * 64,
            b"--hash=sha256:" + b"b" * 64,
            b"--hash=sha256:" + b"c" * 64,
        ]
    )
    files = {
        "se.toml": b'[harness]\nname="hashes"\nrequirements="requirements.txt"\n',
        "requirements.txt": requirements,
    }
    assert manifest(files).requirements == "requirements.txt"
    files["requirements.txt"] = requirements.replace(b"==", b">=")
    with pytest.raises(ValueError, match="exact == versions"):
        manifest(files)


@pytest.mark.parametrize(
    "paths",
    [
        ("Foo.py", "foo.py"),
        ("caf\u00e9.py", "cafe\u0301.py"),
        ("Foo", "foo/main.py"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("operation", ["pack", "unpack"])
def test_package_refuses_portable_path_collisions(paths, reverse, operation):
    """Case and canonical Unicode aliases cannot overwrite files on extraction."""
    files = {path: b"source" for path in (reversed(paths) if reverse else paths)}
    if operation == "pack":
        with pytest.raises(ValueError, match="collid"):
            pack(files)
        return
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path, content in files.items():
            member = tarfile.TarInfo(path)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    with pytest.raises(ValueError, match="collid") as refused:
        unpack(data.getvalue())
    assert len(str(refused.value)) < 200


def test_portable_collision_check_preserves_distinct_original_paths():
    """Canonical comparison preserves filenames and does not apply NFKC folding."""
    files = {
        "caf\u00e9.py": b"accented",
        "cafe.py": b"plain",
        "\u2460.py": b"circled",
        "1.py": b"digit",
    }
    assert unpack(pack(files)) == files


@pytest.mark.parametrize("repository", [False, True])
def test_directory_headers_do_not_spend_regular_file_budget(monkeypatch, repository):
    """Upload and GitHub archives admit the same files despite explicit directories."""
    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_FILES", 3)
    files = {f"folder{index}/source.py": b"x" for index in range(3)}
    data = io.BytesIO()
    prefix = "repository-commit/" if repository else ""
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        if repository:
            root = tarfile.TarInfo("repository-commit")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
        for path, content in files.items():
            directory = tarfile.TarInfo(prefix + path.split("/", 1)[0])
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            member = tarfile.TarInfo(prefix + path)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    read = harness_package.unpack_repository if repository else harness_package.unpack
    assert read(data.getvalue()) == files
    assert unpack(pack(files)) == files


@pytest.mark.parametrize("repository", [False, True])
def test_regular_file_budget_is_independent_of_member_budget(monkeypatch, repository):
    """A larger header allowance never admits more than MAX_FILES regular files."""
    from ge_cli_core import harness_package

    monkeypatch.setattr(harness_package, "MAX_FILES", 2)
    prefix = "repository-commit/" if repository else ""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for number in range(3):
            member = tarfile.TarInfo(f"{prefix}{number}.py")
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
    read = harness_package.unpack_repository if repository else harness_package.unpack
    with pytest.raises(ValueError, match="file count"):
        read(data.getvalue())


@pytest.mark.parametrize("repository", [False, True])
def test_many_nested_directory_headers_preserve_source_tree(monkeypatch, repository):
    """Explicit ancestors do not reject a small valid tree accepted by CLI packing."""
    from ge_cli_core import harness_package
    from ge_cli_core.harness_package import unpack_repository

    # Directory headers do not count against the file cap: 3 files, 600 headers.
    monkeypatch.setattr(harness_package, "MAX_FILES", 3)
    files = {f"tree{i}/" + "d/" * 200 + "source.py": b"x" for i in range(3)}
    assert unpack(pack(files)) == files
    data = io.BytesIO()
    prefix = "repo/" if repository else ""
    with tarfile.open(fileobj=data, mode="w:gz", format=tarfile.GNU_FORMAT) as archive:
        if repository:
            member = tarfile.TarInfo("repo")
            member.type = tarfile.DIRTYPE
            archive.addfile(member)
        for path, content in files.items():
            parts = path.split("/")
            for depth in range(1, len(parts)):
                member = tarfile.TarInfo(prefix + "/".join(parts[:depth]))
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            member = tarfile.TarInfo(prefix + path)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    read = unpack_repository if repository else unpack
    assert read(data.getvalue()) == files


@pytest.mark.parametrize("names", [("ge.toml",), ("se.toml", "ge.toml")])
def test_harness_metadata_is_read_from_the_newest_manifest_name(names):
    """A project on `ge.toml` keeps its `[harness]`; given both, `se.toml` is read."""
    files = {name: f'[harness]\nname="{name[:2]}"\n'.encode() for name in names}
    assert manifest(files).name == names[0][:2]


def _repo_archive(entries):
    """Build a gzip tar under `repo/` from (kind, path, payload[, mode]) tuples."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        root = tarfile.TarInfo("repo")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        for item in entries:
            kind, path, payload = item[:3]
            mode = item[3] if len(item) > 3 else 0o644
            member = tarfile.TarInfo(f"repo/{path}")
            if kind == "file":
                member.size = len(payload)
                member.mode = mode
                archive.addfile(member, io.BytesIO(payload))
            elif kind == "link":
                member.type = tarfile.SYMTYPE
                member.linkname = payload
                archive.addfile(member)
            else:
                member.type = kind
                archive.addfile(member)
    return data.getvalue()


def test_unpack_repository_keeps_symlinks_when_requested():
    """`links=True` preserves symlink targets verbatim; default still refuses them."""
    from ge_cli_core.harness_package import unpack_repository

    long_target = "a/" * 60 + "end"
    data = _repo_archive(
        [
            ("file", "main.py", b"x", 0o755),
            ("link", "rel", "main.py"),
            ("link", "esc", "../../etc/passwd"),
            ("link", "abs", "/abs/target"),
            ("link", "long", long_target),
        ]
    )
    imported = unpack_repository(data, links=True)
    assert dict(imported) == {"main.py": b"x"}
    assert imported.executables == {"main.py"}
    assert imported.links == {
        "rel": "main.py",
        "esc": "../../etc/passwd",
        "abs": "/abs/target",
        "long": long_target,
    }
    with pytest.raises(ValueError, match="non-regular"):
        unpack_repository(data)


@pytest.mark.parametrize(
    "kind", [tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE]
)
def test_unpack_repository_with_links_still_refuses_other_special_files(kind):
    """Hard links, FIFOs and devices stay refused even when `links=True`."""
    from ge_cli_core.harness_package import unpack_repository

    data = _repo_archive([("file", "main.py", b"x"), (kind, "special", "")])
    with pytest.raises(ValueError, match="non-regular"):
        unpack_repository(data, links=True)


def test_unpack_repository_links_count_against_file_limit(monkeypatch):
    """Links share MAX_FILES with regular files during both unpack and pack."""
    from ge_cli_core import harness_package
    from ge_cli_core.harness_package import SourceFiles, unpack_repository

    monkeypatch.setattr(harness_package, "MAX_FILES", 2)
    allowed = _repo_archive([("file", "a.py", b"x"), ("link", "b", "a.py")])
    imported = unpack_repository(allowed, links=True)
    assert dict(imported) == {"a.py": b"x"}
    assert imported.links == {"b": "a.py"}
    assert pack(imported)
    too_many_links = _repo_archive(
        [("file", "a.py", b"x"), ("link", "b", "a.py"), ("link", "c", "a.py")]
    )
    with pytest.raises(harness_package.SourceBudgetExceeded, match="file count"):
        unpack_repository(too_many_links, links=True)
    too_many_files = _repo_archive(
        [("link", "b", "a.py"), ("link", "c", "a.py"), ("file", "a.py", b"x")]
    )
    with pytest.raises(harness_package.SourceBudgetExceeded, match="file count"):
        unpack_repository(too_many_files, links=True)
    over = SourceFiles()
    over["a.py"] = b"x"
    over.links = {"b": "a.py", "c": "a.py"}
    with pytest.raises(ValueError, match="file count"):
        pack(over)


@pytest.mark.parametrize(
    "entries,match",
    [
        ([("link", "a", "t"), ("file", "a/b.py", b"x")], "collid"),
        ([("link", "A", "t"), ("file", "a/b.py", b"x")], "collid"),
        ([("file", "a", b"x"), ("link", "a/b", "t")], "collid"),
        ([("link", "a", "t1"), ("link", "a/b", "t2")], "collid"),
        ([("file", "a", b"x"), ("link", "a", "t")], "Duplicate"),
        ([("link", "a", "t1"), ("file", "a", b"x")], "Duplicate"),
        ([("link", "a", "t1"), ("link", "a", "t2")], "Duplicate"),
        ([("link", "Foo", "t"), ("file", "foo", b"x")], "collid"),
    ],
)
def test_unpack_repository_links_participate_in_collisions(entries, match):
    """Links cannot duplicate, alias or sit above/below files or other links."""
    from ge_cli_core.harness_package import unpack_repository

    data = _repo_archive(entries)
    with pytest.raises(ValueError, match=match):
        unpack_repository(data, links=True)


@pytest.mark.parametrize(
    "files,links",
    [
        ({"a/b.py": b"x"}, {"a": "t"}),
        ({"a/b.py": b"x"}, {"A": "t"}),
        ({"a": b"x"}, {"a": "t"}),
        ({"foo": b"x"}, {"Foo": "t"}),
        ({"a": b"x"}, {"a/b": "t"}),
        ({}, {"a": "t1", "a/b": "t2"}),
    ],
)
def test_pack_rejects_link_collisions(files, links):
    """Packing refuses links that collide with or shadow files or other links."""
    from ge_cli_core.harness_package import SourceFiles

    source = SourceFiles()
    source.update(files)
    source.links = dict(links)
    with pytest.raises(ValueError, match="collid"):
        pack(source)


def test_unpack_repository_accepts_link_only_repository():
    """A repository containing only a symlink is accepted when `links=True`."""
    from ge_cli_core.harness_package import unpack_repository

    data = _repo_archive([("link", "only", "../elsewhere")])
    imported = unpack_repository(data, links=True)
    assert dict(imported) == {}
    assert imported.executables == set()
    assert imported.links == {"only": "../elsewhere"}
    with pytest.raises(ValueError, match="non-regular"):
        unpack_repository(data)


def test_pack_writes_links_and_preserves_plain_digests():
    """Plain and executable-only digests match `main`; links pack deterministically."""
    import hashlib

    from ge_cli_core.harness_package import SourceFiles

    plain = {
        "main.py": b"print(1)\n",
        "pkg/helper.py": b"x = 2\n",
        "se.toml": b'[harness]\nname="demo"\nentrypoint="main:Harness"\n',
    }
    assert (
        hashlib.sha256(pack(plain)).hexdigest()
        == "740150bf916d5ce84114a5e0f540b438f6d9cdacb7976d755616ebfac159126e"
    )
    executable = SourceFiles()
    executable.update(plain)
    executable["run.sh"] = b"#!/bin/sh\necho ok\n"
    executable.executables.add("run.sh")
    assert (
        hashlib.sha256(pack(executable)).hexdigest()
        == "7ab816aa967b6fa7fd5abe17e2e89eadac41db2511578684c25b9a99af9d2435"
    )

    long_target = "d/" * 60 + "target"
    first = SourceFiles()
    first["z.py"] = b"z"
    first["run.sh"] = b"#!/bin/sh\n"
    first.executables.add("run.sh")
    first.links = {"a-esc": "../../etc/passwd", "m-long": long_target}
    second = SourceFiles()
    second["run.sh"] = b"#!/bin/sh\n"
    second["z.py"] = b"z"
    second.executables.add("run.sh")
    second.links = {"m-long": long_target, "a-esc": "../../etc/passwd"}
    archive = pack(first)
    assert pack(second) == archive
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == ["a-esc", "m-long", "run.sh", "z.py"]
    assert members[0].issym() and members[0].linkname == "../../etc/passwd"
    assert members[0].size == 0
    assert members[1].issym() and members[1].linkname == long_target
    assert members[2].isfile() and members[2].mode == 0o755
    assert members[3].isfile() and members[3].mode == 0o644
