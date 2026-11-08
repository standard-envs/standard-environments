"""Every copy of a package that the repository's lockfiles hold."""

import json
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LockedCopy:
    """One locked version of a package, the lockfile holding it and that file's ecosystem."""

    path: str
    version: str
    ecosystem: str


def _pypi_name(name: str) -> str:
    """Normalize a Python package name the way PyPI and uv.lock compare them."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pnpm_versions(text: str, package: str) -> set[str]:
    """Read a package's versions from pnpm-lock.yaml text, whose keys may be quoted."""
    return set(re.findall(rf"^  '?{re.escape(package)}@([0-9][^:(\s']*)", text, re.M))


def npm_versions(text: str, package: str) -> set[str]:
    """Read a package's versions from package-lock.json text, nested copies included."""
    packages = json.loads(text).get("packages", {})
    wanted = f"node_modules/{package}"
    return {row["version"] for key, row in packages.items() if key.endswith(wanted)}


def uv_versions(text: str, package: str) -> set[str]:
    """Read a package's versions from uv.lock text."""
    wanted = _pypi_name(package)
    rows = tomllib.loads(text).get("package", [])
    return {row["version"] for row in rows if _pypi_name(row["name"]) == wanted and "version" in row}


_READERS = {
    "pnpm-lock.yaml": (pnpm_versions, "npm"),
    "package-lock.json": (npm_versions, "npm"),
    "uv.lock": (uv_versions, "PyPI"),
}


def locked_copies(repo_dir: Path, package: str) -> list[LockedCopy]:
    """List each locked version of `package` in every lockfile git tracks in `repo_dir`."""
    listed = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-files", *(f"*{name}" for name in _READERS)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    copies: list[LockedCopy] = []
    for path in sorted(listed):
        # A longer name such as generator-package-lock.json is the same format.
        reader, ecosystem = next(row for name, row in _READERS.items() if path.endswith(name))
        versions = reader((repo_dir / path).read_text(), package)
        copies.extend(LockedCopy(path, version, ecosystem) for version in sorted(versions))
    return copies
