"""Checks the LiteLLM proxy image build runs before and after its wheel overlay.

Run by the Dockerfile via `/app/.venv/bin/python`: `check_overlay.py before|after`.
"""

from __future__ import annotations

import importlib
import importlib.metadata as metadata
import os
import sys
import sysconfig
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

#: (distribution name, env var, module name when __version__ is exported else None).
OVERLAY_ENV: tuple[tuple[str, str, str | None], ...] = (
    ("fastapi", "FASTAPI_VERSION", "fastapi"),
    ("pydantic", "PYDANTIC_VERSION", "pydantic"),
    ("pydantic-core", "PYDANTIC_CORE_VERSION", "pydantic_core"),
    ("typing-inspection", "TYPING_INSPECTION_VERSION", None),
    ("typing-extensions", "TYPING_EXTENSIONS_VERSION", None),
)


def base_problem(
    litellm: str,
    installed: dict[str, str],
    want_litellm: str,
    want: dict[str, str],
) -> str | None:
    """Why the base image cannot take the overlay, or None when it can."""
    if litellm != want_litellm:
        return (
            f"the base is litellm {litellm} but the pin is {want_litellm}: "
            "mirror the pinned tag and update the FROM digest first"
        )
    if all(
        Version(installed[name]) >= Version(target) for name, target in want.items()
    ):
        return (
            "the base already meets every overlaid package: "
            "use the plain mirror and delete images/litellm-proxy"
        )
    for name, target in want.items():
        have = installed[name]
        if Version(have) > Version(target):
            return (
                f"the base ships {name} {have}, newer than lock {target}: "
                "refusing to downgrade"
            )
    return None


def swap_problem(
    package: str,
    entries: list[str],
    metadata_version: str,
    module_version: str | None,
    want: str,
) -> str | None:
    """Why the overlay did not leave *package* at *want*, or None when it did."""
    prefix = f"{package.replace('-', '_')}-"
    expected = f"{prefix}{want}.dist-info"
    found = sorted(
        entry
        for entry in entries
        if entry.startswith(prefix) and entry.endswith(".dist-info")
    )
    if found != [expected]:
        return f"expected exactly {expected}, found {found}"
    if metadata_version != want:
        return (
            f"importlib.metadata reports {package} {metadata_version}, "
            f"the lock has {want}"
        )
    if module_version is not None and module_version != want:
        return f"the {package} module is {module_version}, the lock has {want}"
    return None


def requirement_problems(requires: list[str], versions: dict[str, str]) -> list[str]:
    """The Requires-Dist lines the installed versions do not meet, skipping extras."""
    problems = []
    for line in requires:
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate({"extra": ""}):
            continue
        have = versions.get(canonicalize_name(requirement.name))
        if have is None:
            problems.append(f"{requirement.name} is not installed ({requirement})")
        elif not requirement.specifier.contains(have, prereleases=True):
            problems.append(f"{requirement.name} {have} does not meet {requirement}")
    return problems


def _site_entries() -> list[str]:
    """Directory names across purelib and platlib site-packages."""
    paths = sysconfig.get_paths()
    site_dirs = {Path(paths["purelib"]), Path(paths["platlib"])}
    return [entry.name for site in site_dirs for entry in site.iterdir()]


def _check_after(want: dict[str, str]) -> str | None:
    """Verify every overlaid package's dist-info, deps, versions, and OpenAPI."""
    versions = {
        str(canonicalize_name(dist.metadata["Name"])): dist.version
        for dist in metadata.distributions()
    }
    unmet: list[str] = []
    for package, _, _ in OVERLAY_ENV:
        unmet.extend(requirement_problems(metadata.requires(package) or [], versions))
    if unmet:
        return "; ".join(unmet)
    entries = _site_entries()
    for package, _, module_name in OVERLAY_ENV:
        module_version = (
            importlib.import_module(module_name).__version__
            if module_name is not None
            else None
        )
        problem = swap_problem(
            package,
            entries,
            metadata.version(package),
            module_version,
            want[package],
        )
        if problem is not None:
            return problem
    from litellm.proxy.proxy_server import app

    print(f"litellm proxy builds {len(app.openapi()['paths'])} paths")
    return None


def main(argv: list[str]) -> int:
    """Run the `before` or `after` check, printing the problem and returning 1."""
    want_litellm = os.environ["LITELLM_VERSION"]
    want = {package: os.environ[env_var] for package, env_var, _ in OVERLAY_ENV}
    if argv == ["before"]:
        installed = {package: metadata.version(package) for package in want}
        problem = base_problem(
            metadata.version("litellm"), installed, want_litellm, want
        )
    elif argv == ["after"]:
        problem = _check_after(want)
    else:
        problem = "usage: check_overlay.py before|after"
    if problem:
        print(f"check_overlay {' '.join(argv)}: {problem}", file=sys.stderr)
        return 1
    print(f"check_overlay {argv[0]}: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
