"""Portable harness source packages, validated without importing user code."""

from __future__ import annotations

import gzip
import io
import tarfile
import tomllib
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_UNPACKED = 128 * 1024 * 1024
MAX_FILES = 10000


class SourceFiles(dict[str, bytes]):
    """Source bytes with executable permissions preserved across transports."""

    def __init__(self) -> None:
        """Start an empty source tree with no executable files."""
        super().__init__()
        self.executables: set[str] = set()


class HarnessManifest(BaseModel):
    """The execution metadata carried in a project's ge.toml [harness] section."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    entrypoint: str | None = Field(
        default=None, pattern=r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$"
    )
    requirements: str | None = None
    parent: str | None = None


def safe_path(value: str) -> str:
    """Require a canonical relative POSIX filename before reading or writing it."""
    path = PurePosixPath(value)
    if (
        not value
        or not path.parts
        or path.is_absolute()
        or str(path) != value
        or any(p in {"..", ".git"} for p in path.parts)
        or "\\" in value
        or "\x00" in value
    ):
        raise ValueError(f"Unsafe package path: {value!r}")
    return value


def unpack(data: bytes) -> SourceFiles:
    """Read bounded regular files; archives never extract onto the API filesystem."""
    if len(data) > MAX_ARCHIVE:
        raise ValueError("Harness archive exceeds 32 MiB")
    result = SourceFiles()
    size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive:
                if member.isdir():
                    continue
                name = safe_path(member.name)
                if not member.isfile() or name in result:
                    raise ValueError(f"Duplicate or non-regular file: {name}")
                size += member.size
                if size > MAX_UNPACKED or len(result) >= MAX_FILES:
                    raise ValueError(
                        "Harness archive exceeds expanded size or file count limit"
                    )
                handle = archive.extractfile(member)
                if handle is None:
                    raise ValueError(f"Missing archive file: {name}")
                result[name] = handle.read()
                if member.mode & 0o111:
                    result.executables.add(name)
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError("Expected a complete .tar.gz harness archive") from exc
    return result


def pack(files: dict[str, bytes]) -> bytes:
    """Build a deterministic archive from a bounded source tree."""
    if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_UNPACKED:
        raise ValueError("Harness tree exceeds expanded size or file count limit")
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as archive,
    ):
        for path, content in sorted(files.items()):
            info = tarfile.TarInfo(safe_path(path))
            info.size = len(content)
            info.mode = 0o755 if path in getattr(files, "executables", ()) else 0o644
            archive.addfile(info, io.BytesIO(content))
    data = buffer.getvalue()
    if len(data) > MAX_ARCHIVE:
        raise ValueError("Harness archive exceeds 32 MiB")
    return data


def manifest(files: dict[str, bytes]) -> HarnessManifest:
    """Validate files and exact dependency pins without executing setup code."""
    document = tomllib.loads(files.get("ge.toml", b"").decode("utf-8"))
    parsed = HarnessManifest.model_validate(document.get("harness", {}))
    if parsed.entrypoint:
        module = parsed.entrypoint.split(":")[0].replace(".", "/")
        if not any(
            path in files
            for path in (
                module + ".py",
                module + "/__init__.py",
                "src/" + module + ".py",
                "src/" + module + "/__init__.py",
            )
        ):
            raise ValueError("Harness entrypoint module is absent from the package")
    if parsed.requirements:
        path = safe_path(parsed.requirements)
        if path not in files:
            raise ValueError("Harness requirements file is absent")
        from packaging.requirements import Requirement

        for line in files[path].decode("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            requirement = Requirement(line)
            pins = list(requirement.specifier)
            if (
                requirement.url
                or len(pins) != 1
                or pins[0].operator != "=="
                or "*" in pins[0].version
            ):
                raise ValueError("Harness dependencies must use exact == versions")
    return parsed


def scan_source(files: dict[str, bytes]) -> None:
    """Apply the existing credential scan before a source archive leaves its owner."""
    from ge_core.secret_scan import (
        DEFAULT_KEY_PREFIX,
        Findings,
        platform_key,
        refusal_summary,
        scan_file,
    )

    findings = Findings()
    platform = platform_key(DEFAULT_KEY_PREFIX)
    for name, content in files.items():
        scan_file(io.BytesIO(content), name, len(content), 0, platform, findings)
    if findings:
        raise ValueError(
            "Remove credentials before uploading: " + refusal_summary(findings)
        )
