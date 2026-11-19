"""Install one Node release from nodejs.org, refused unless its SHA256 matches.
Usage: [NODE_LIBC=musl] python3 fetch_node.py <.nvmrc> <node-releases.json> <target>"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

DIST = "https://nodejs.org/dist"
#: Docker's TARGETARCH to the platform name in Node's tarball file names.
ARCHES = {"amd64": "x64", "arm64": "arm64"}
#: Explicit client name sent instead of Python's default;
#: matches ge_core.pinned_clis.USER_AGENT.
USER_AGENT = "pinned-cli-fetch/1.0"


def install(
    version: str, sha256: str, arch: str, target: Path, *, dist: str = DIST
) -> None:
    """Stream the tarball to disk, check its SHA256, then unpack it into `target`
    without the release's top folder; a mismatch leaves `target` untouched."""
    name = f"node-v{version}-linux-{arch}"
    tarball = target.parent / f"{name}.tar.xz"
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    url = f"{dist}/v{version}/{name}.tar.xz"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request) as response, tarball.open("wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != sha256:
        tarball.unlink()
        raise SystemExit(f"{name}.tar.xz sha256 {digest.hexdigest()} != {sha256}")
    with tarfile.open(tarball) as archive:
        archive.extractall(target.parent, filter="tar")
    tarball.unlink()
    shutil.move(target.parent / name, target)


def main(argv: list[str]) -> None:
    """Read the release from .nvmrc and its checksum row for this build's arch;
    NODE_LIBC=musl takes the row's `<arch>-musl` key and that Alpine tarball."""
    nvmrc, releases, target = (Path(arg) for arg in argv)
    version = nvmrc.read_text().strip()
    arch = ARCHES[os.environ.get("TARGETARCH", "amd64")]
    if os.environ.get("NODE_LIBC") == "musl":
        arch = f"{arch}-musl"
    sha256 = json.loads(releases.read_text())[version][arch]
    install(version, sha256, arch, target)


if __name__ == "__main__":
    main(sys.argv[1:])
