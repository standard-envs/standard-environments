"""Prepare an offline, allowlisted context for the disposable phase-two image."""

from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import importlib.metadata
import io
import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path

SPIKE = Path("scripts/trace_studio_spike")
SOURCE_FILES = (
    "browser_origins.py",
    "cloud_sandbox.py",
    "dashboard_fixture.py",
    "index.html",
    "index.js",
    "launcher.py",
    "relay.py",
    "phase2.py",
    "prepare_image.py",
    "phase2-assets.json",
)
# Inventory observed on 2026-12-05 for the immutable pinned base, not a deadline.
# These caches do not serve the disposable fixture.
ROOT_HOME_LAYOUT = {
    "/root": {
        ".bashrc": stat.S_IFREG,
        ".profile": stat.S_IFREG,
        ".wget-hsts": stat.S_IFREG,
        ".cache": stat.S_IFDIR,
        ".local": stat.S_IFDIR,
    },
    "/root/.cache": {
        "ge-temporal-dev": stat.S_IFDIR,
        "mise": stat.S_IFDIR,
        "rosetta": stat.S_IFDIR,
        "uv": stat.S_IFDIR,
    },
    "/root/.local": {"state": stat.S_IFDIR},
    "/root/.local/state": {"gh": stat.S_IFDIR},
}


def require_absent(path: Path) -> None:
    """Accept only actual ENOENT metadata without reading credential contents."""
    try:
        path.lstat()
    except FileNotFoundError as error:
        if error.errno == errno.ENOENT:
            return
        raise
    raise ValueError("protected path is present")


def verify_credential_absence() -> None:
    """Check the runtime's exact shared credential paths plus its fixed HOME."""
    from scripts.trace_studio_spike.cloud_sandbox import (
        HOME,
        PROTECTED_CREDENTIAL_PATHS,
    )

    for path in (
        *PROTECTED_CREDENTIAL_PATHS,
        f"{HOME}/.config/gcloud/application_default_credentials.json",
    ):
        require_absent(Path(path))


def verify_root_home() -> None:
    """Authorize only the disposable build's known root-home layout without edits."""
    if os.geteuid() != 0 or Path(__file__).resolve() != Path(
        "/context/source/scripts/trace_studio_spike/prepare_image.py"
    ):
        raise ValueError("trusted root build required")
    verify_context(Path("/context"))
    verify_credential_absence()
    for directory, expected in ROOT_HOME_LAYOUT.items():
        path = Path(directory)
        try:
            info = path.lstat()
        except FileNotFoundError as error:
            if error.errno == errno.ENOENT:
                continue
            raise
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("unreviewed root-home directory type")
        for child in path.iterdir():
            if (
                child.name not in expected
                or stat.S_IFMT(child.lstat().st_mode) != expected[child.name]
            ):
                raise ValueError("unreviewed root-home entry")


def verify_root_absent() -> None:
    """Require a genuinely absent root home and all protected credential paths."""
    require_absent(Path("/root"))
    verify_credential_absence()


def checked_bytes(path: Path, expected: str | None = None) -> bytes:
    """Read a regular, unlinked file and reject an unexpected digest."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"not an independent regular file: {path}")
    content = path.read_bytes()
    if expected and hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"SHA256 mismatch: {path}")
    return content


def archive_files(content: bytes, expected: dict[str, str]) -> dict[str, bytes]:
    """Read only exact, independently hashed regular archive members."""
    result = {}
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:*") as archive:
        for name, digest in expected.items():
            member = archive.getmember(name)
            if not member.isfile() or member.issym() or member.islnk():
                raise ValueError(f"not a regular archive member: {name}")
            stream = archive.extractfile(member)
            assert stream is not None
            data = stream.read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"SHA256 mismatch: {name}")
            result[name] = data
    return result


def prepare_context(
    repo: Path, plugins: Path, xterm_tarball: Path, debs: Path, output: Path
) -> dict[str, str]:
    """Stage committed spike code and exact upstream bytes without network access."""
    manifest = json.loads(checked_bytes(repo / SPIKE / "phase2-assets.json"))
    paths = [str(SPIKE / name) for name in (*SOURCE_FILES, "Dockerfile.phase2")]
    subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--error-unmatch", *paths],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "diff", "--exit-code", "HEAD", "--", *paths],
        check=True,
        capture_output=True,
    )
    commit = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    staged = {
        f"source/{SPIKE / name}": checked_bytes(repo / SPIKE / name)
        for name in SOURCE_FILES
    }
    staged["Dockerfile.phase2"] = checked_bytes(repo / SPIKE / "Dockerfile.phase2")
    tts = manifest["tts"]
    archive = subprocess.check_output(
        ["git", "-C", str(plugins), "archive", tts["commit"], tts["prefix"].rstrip("/")]
    )
    if hashlib.sha256(archive).hexdigest() != tts["archive_sha256"]:
        raise ValueError("TTS git archive SHA256 mismatch")
    for name, content in archive_files(
        archive, {tts["prefix"] + name: digest for name, digest in tts["files"].items()}
    ).items():
        staged["tts/" + name.removeprefix(tts["prefix"])] = content
    xterm = manifest["xterm"]
    archive = checked_bytes(xterm_tarball, xterm["sha256"])
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
    if integrity != xterm["integrity"]:
        raise ValueError("xterm npm integrity mismatch")
    for name, content in archive_files(archive, xterm["files"]).items():
        staged["assets/" + Path(name).name] = content
    for package in manifest["debian"]["packages"]:
        name = package["filename"]
        staged["debs/" + name] = checked_bytes(debs / name, package["sha256"])
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in staged.items()}
    staged["provenance/context.json"] = (
        json.dumps({"source_commit": commit, "files": hashes}, indent=2) + "\n"
    ).encode()
    output.mkdir(parents=True, exist_ok=False)
    for name, content in staged.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return hashes


def verify_base(manifest: dict) -> None:
    """Refuse a base whose installed packages differ from its GE lock."""
    for name, expected in manifest["base"]["python_packages"].items():
        if importlib.metadata.version(name) != expected:
            raise ValueError(f"base package differs: {name}=={expected}")


def verify_context(root: Path) -> None:
    """Verify prepared bytes before the Dockerfile installs any package."""
    receipt = json.loads(checked_bytes(root / "provenance/context.json"))
    actual = {
        str(path.relative_to(root))
        for path in root.rglob("*")
        if not stat.S_ISDIR(path.lstat().st_mode)
    }
    if actual != set(receipt["files"]) | {"provenance/context.json"}:
        raise ValueError("context contains missing or unexpected files")
    for name, digest in receipt["files"].items():
        checked_bytes(root / name, digest)


def verify_installed(manifest: dict) -> None:
    """Check the exact Debian additions after offline installation."""
    verify_base(manifest)
    for package in manifest["debian"]["packages"]:
        version = subprocess.check_output(
            ["dpkg-query", "-W", "-f", "${Version}", package["name"]], text=True
        )
        if version != package["version"]:
            raise ValueError(f"installed Debian package differs: {package['name']}")


def main() -> None:
    """Prepare locally or run the Dockerfile's offline verification step."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugins", type=Path)
    parser.add_argument("--xterm-tarball", type=Path)
    parser.add_argument("--debs", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify-context", type=Path)
    parser.add_argument("--verify-installed", action="store_true")
    parser.add_argument("--verify-root-home", action="store_true")
    parser.add_argument("--verify-root-absent", action="store_true")
    args = parser.parse_args()
    if args.verify_root_home:
        verify_root_home()
        return
    if args.verify_root_absent:
        verify_root_absent()
        return
    if args.verify_installed:
        verify_installed(
            json.loads(Path(__file__).with_name("phase2-assets.json").read_text())
        )
        return
    if args.verify_context:
        verify_context(args.verify_context)
        verify_base(
            json.loads(Path(__file__).with_name("phase2-assets.json").read_text())
        )
        return
    if not all((args.plugins, args.xterm_tarball, args.debs, args.output)):
        parser.error(
            "preparation requires --plugins, --xterm-tarball, --debs and --output"
        )
    hashes = prepare_context(
        Path(__file__).resolve().parents[2],
        args.plugins,
        args.xterm_tarball,
        args.debs,
        args.output,
    )
    print(
        json.dumps({"context": str(args.output), "files": len(hashes)}, sort_keys=True)
    )


if __name__ == "__main__":
    main()
