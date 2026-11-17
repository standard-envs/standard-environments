"""Bake each CLI judge in `JUDGE_CLIS` (from `scripts/build_verifier_image.py`) from
its pinned artifact for `TARGETARCH`, digest-checked before it is unpacked."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path, PurePosixPath

#: Docker's `TARGETARCH`, by the key each judge's artifacts are listed under.
ARCHES = {"amd64": "AMD64", "arm64": "ARM64"}

#: Sent in place of Python's default client name, which some hosts refuse; the value
#: of `ge_core.pinned_clis.USER_AGENT`, held equal by test_verifier_parity.
USER_AGENT = "pinned-cli-fetch/1.0"


class InstallRefused(Exception):
    """A judge CLI the image cannot bake as pinned; the build stops with this reason."""


def fetch(url: str) -> bytes:
    """The bytes at *url*; only https is fetched."""
    if not url.startswith("https://"):
        raise InstallRefused(f"{url}: only https artifacts are fetched")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read()


def verified(label: str, artifact: dict) -> bytes:
    """*artifact*'s download, refused unless its sha256 or sha512 is the pinned one."""
    algorithm, _, expected = str(artifact.get("digest", "")).partition(":")
    if algorithm not in ("sha256", "sha512") or not expected:
        raise InstallRefused(f"{label}: digest must be sha256 or sha512")
    payload = fetch(str(artifact.get("url", "")))
    actual = hashlib.new(algorithm, payload).hexdigest()
    if actual != expected.lower():
        raise InstallRefused(f"{label}: {algorithm} {actual} != pinned {expected}")
    return payload


def unpacked(label: str, payload: bytes, member: str | None) -> bytes:
    """*member* of the verified gzip tar *payload*, or *payload* itself without one."""
    if member is None:
        return payload
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        try:
            stream = archive.extractfile(member)
        except KeyError:
            stream = None
        if stream is None:
            raise InstallRefused(f"{label}: the archive has no file {member}")
        return stream.read()


def place(dest: Path, name: str, body: bytes) -> None:
    """Write *body* as the executable `dest/name`."""
    path = dest / name
    path.write_bytes(body)
    path.chmod(0o755)


def install(judge: dict, arch: str, dest: Path) -> None:
    """Put *judge*'s binary, helpers and companions for *arch* in *dest*, then check the
    binary reports the pinned version."""
    name = judge["judge"]
    artifact = judge["artifacts"].get(arch)
    if not isinstance(artifact, dict):
        raise InstallRefused(f"{name}: no pinned artifact for {arch}")
    payload = verified(name, artifact)
    member = artifact.get("member")
    place(dest, judge["binary"], unpacked(name, payload, member))
    for helper in artifact.get("helpers", ()):
        place(dest, PurePosixPath(helper).name, unpacked(name, payload, helper))
    for companion, spec in artifact.get("companions", {}).items():
        label = f"{name} {companion}"
        body = unpacked(label, verified(label, spec), spec.get("member"))
        place(dest, companion, body)
    run = subprocess.run(
        [str(dest / judge["binary"]), "--version"], capture_output=True, text=True
    )
    if run.returncode != 0 or judge["version"] not in run.stdout:
        reported = (run.stdout or run.stderr).strip()
        raise InstallRefused(
            f"{name}: baked binary reports {reported!r}, not {judge['version']}"
        )
    print(f"judge cli baked: {name} {judge['version']} ({arch})")


def main(argv: list[str]) -> int:
    """Install every judge in `JUDGE_CLIS` into the folder *argv* names."""
    target = os.environ.get("TARGETARCH") or "amd64"
    arch = ARCHES.get(target)
    try:
        if arch is None:
            raise InstallRefused(f"unsupported TARGETARCH={target}")
        try:
            judges = json.loads(os.environ.get("JUDGE_CLIS") or "[]")
        except ValueError:
            raise InstallRefused("JUDGE_CLIS is not JSON") from None
        if not isinstance(judges, list) or not judges:
            raise InstallRefused("JUDGE_CLIS names no judge")
        dest = Path(argv[1])
        for judge in judges:
            install(judge, arch, dest)
    except InstallRefused as refused:
        print(f"install_judge_clis: {refused}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
