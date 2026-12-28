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


def parse_requirements(text: str) -> dict[str, str]:
    """Parse staged `name==version --hash=...` lines into `{name: version}`."""
    want: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        req = Requirement(line.split()[0])
        specs = list(req.specifier)
        if len(specs) != 1 or specs[0].operator != "==":
            raise ValueError(f"expected exact == pin in staged requirement: {line!r}")
        name = str(canonicalize_name(req.name))
        if name in want:
            raise ValueError(f"duplicate staged requirement for {name}")
        want[name] = specs[0].version
    if not want:
        raise ValueError("staged requirements.txt contains no packages")
    return want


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


def module_name(package: str) -> str:
    """The module *package* installs, which for dnspython is `dns`."""
    files = metadata.files(package) or []
    modules = (Path(file.parts[0]).stem for file in files if file.suffix == ".py")
    return next(modules, package)


def _module_version(package: str) -> str | None:
    """Import *package*'s module and return its `__version__` string, if defined."""
    version = getattr(
        importlib.import_module(module_name(package)), "__version__", None
    )
    return version if isinstance(version, str) else None


def _check_after(want: dict[str, str]) -> str | None:
    """Verify orjson is absent and every overlaid package's dist-info, deps, versions,
    and OpenAPI."""
    versions = {
        str(canonicalize_name(dist.metadata["Name"])): dist.version
        for dist in metadata.distributions()
    }
    if "orjson" in versions:
        return (
            f"orjson {versions['orjson']} is installed; no release fixes its advisories"
        )
    unmet: list[str] = []
    for package in want:
        unmet.extend(requirement_problems(metadata.requires(package) or [], versions))
    if unmet:
        return "; ".join(unmet)
    entries = _site_entries()
    for package, version in want.items():
        problem = swap_problem(
            package,
            entries,
            metadata.version(package),
            _module_version(package),
            version,
        )
        if problem is not None:
            return problem
    from litellm.proxy.proxy_server import app

    print(f"litellm proxy builds {len(app.openapi()['paths'])} paths")
    return None


def main(argv: list[str]) -> int:
    """Run the `before` or `after` check, printing the problem and returning 1."""
    want_litellm = os.environ["LITELLM_VERSION"]
    want = parse_requirements(Path(__file__).with_name("requirements.txt").read_text())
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
