"""Install one Bun release from GitHub, refused unless its SHA256 matches.
Usage: [BUN_LIBC=musl] python3 fetch_bun.py <.bun-version> <releases.json> <target>"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

DIST = "https://github.com/oven-sh/bun/releases/download"
#: Docker's TARGETARCH and libc to Bun's Linux asset suffix (baseline x64 matches
#: upstream Dockerfiles).
ARCHES = {
    ("amd64", "glibc"): "x64-baseline",
    ("arm64", "glibc"): "aarch64",
    ("amd64", "musl"): "x64-musl-baseline",
    ("arm64", "musl"): "aarch64-musl",
}
#: Explicit client name sent instead of Python's default;
#: matches ge_core.pinned_clis.USER_AGENT.
USER_AGENT = "pinned-cli-fetch/1.0"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def parse_version(path: Path) -> str:
    """Read and validate the exact single-line semver pin from `.bun-version`."""
    raw = path.read_text().replace("\r\n", "\n")
    lines = raw.splitlines()
    if len(lines) != 1 or not VERSION_RE.fullmatch(lines[0]):
        raise SystemExit(f"invalid .bun-version: {raw!r}")
    return lines[0]


def select_arch(targetarch: str, libc: str) -> str:
    """Resolve Docker's TARGETARCH and BUN_LIBC to Bun's Linux asset suffix."""
    arch = ARCHES.get((targetarch, libc))
    if arch is None:
        raise SystemExit(
            f"unsupported Bun target: TARGETARCH={targetarch!r} BUN_LIBC={libc!r}"
        )
    return arch


def install(
    version: str, sha256: str, arch: str, target: Path, *, dist: str = DIST
) -> None:
    """Stream the zip to disk, verify its SHA256, then stage world-executable bin/bun
    and bin/bunx into `target`; a mismatch or bad archive leaves `target` untouched."""
    if target.exists():
        raise SystemExit(f"target already exists: {target}")
    name = f"bun-linux-{arch}"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_zip = tempfile.mkstemp(dir=target.parent, prefix=f".{name}.", suffix=".zip")
    os.close(fd)
    archive_path = Path(tmp_zip)
    staging: Path | None = None
    try:
        digest = hashlib.sha256()
        url = f"{dist}/bun-v{version}/{name}.zip"
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with (
            urllib.request.urlopen(request) as response,
            archive_path.open("wb") as out,
        ):
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha256:
            raise SystemExit(f"{name}.zip sha256 {digest.hexdigest()} != {sha256}")
        member = f"{name}/bun"
        staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}."))
        with zipfile.ZipFile(archive_path) as archive:
            if member not in archive.namelist():
                raise SystemExit(f"{name}.zip missing {member}")
            bin_dir = staging / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            bun = bin_dir / "bun"
            with archive.open(member) as src, bun.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        staging.chmod(0o755)
        bin_dir.chmod(0o755)
        bun.chmod(0o755)
        (bin_dir / "bunx").symlink_to("bun")
        shutil.move(str(staging), str(target))
        staging = None
    finally:
        archive_path.unlink(missing_ok=True)
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str]) -> None:
    """Read `.bun-version` and its checksum row for TARGETARCH and BUN_LIBC."""
    if len(argv) != 3:
        raise SystemExit(
            "usage: fetch_bun.py <.bun-version> <bun-releases.json> <target>"
        )
    pin_file, releases_file, target = (Path(arg) for arg in argv)
    version = parse_version(pin_file)
    arch = select_arch(
        os.environ.get("TARGETARCH") or "amd64",
        os.environ.get("BUN_LIBC") or "glibc",
    )
    releases = json.loads(releases_file.read_text())
    row = releases.get(version) if isinstance(releases, dict) else None
    sha256 = row.get(arch) if isinstance(row, dict) else None
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise SystemExit(f"missing sha256 for bun {version} ({arch})")
    install(version, sha256, arch, target)


if __name__ == "__main__":
    main(sys.argv[1:])
