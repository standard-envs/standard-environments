"""Checks the LiteLLM proxy image build runs on each side of its one FastAPI swap.

Run by the image's Dockerfile with the image's own interpreter:
`check_overlay.py before|after`, reading `LITELLM_VERSION` and `FASTAPI_VERSION`.
"""

from __future__ import annotations

import importlib.metadata as metadata
import os
import sys
import sysconfig
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version


def base_problem(
    litellm: str, fastapi: str, want_litellm: str, want_fastapi: str
) -> str | None:
    """Why the base image cannot take the swap, or None when it can."""
    if litellm != want_litellm:
        return (
            f"the base is litellm {litellm} but the pin is {want_litellm}: "
            "mirror the pinned tag and update the FROM digest first"
        )
    if Version(fastapi) >= Version(want_fastapi):
        return (
            f"the base already ships fastapi {fastapi} and the lock has "
            f"{want_fastapi}: use the plain mirror and delete images/litellm-proxy"
        )
    return None


def swap_problem(
    entries: list[str], metadata_version: str, module_version: str, want: str
) -> str | None:
    """Why the swap did not leave exactly the locked FastAPI, or None when it did."""
    found = sorted(
        entry
        for entry in entries
        if entry.startswith("fastapi-") and entry.endswith(".dist-info")
    )
    if found != [f"fastapi-{want}.dist-info"]:
        return f"expected exactly fastapi-{want}.dist-info, found {found}"
    if metadata_version != want:
        return (
            f"importlib.metadata reports fastapi {metadata_version}, "
            f"the lock has {want}"
        )
    if module_version != want:
        return f"the fastapi module is {module_version}, the lock has {want}"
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


def main(argv: list[str]) -> int:
    """Run the `before` or `after` check, printing the problem and returning 1."""
    want_litellm = os.environ["LITELLM_VERSION"]
    want_fastapi = os.environ["FASTAPI_VERSION"]
    if argv == ["before"]:
        problem = base_problem(
            metadata.version("litellm"),
            metadata.version("fastapi"),
            want_litellm,
            want_fastapi,
        )
    elif argv == ["after"]:
        import fastapi

        site = Path(sysconfig.get_paths()["purelib"])
        problem = swap_problem(
            [path.name for path in site.iterdir()],
            metadata.version("fastapi"),
            fastapi.__version__,
            want_fastapi,
        )
        if problem is None:
            versions = {
                str(canonicalize_name(dist.metadata["Name"])): dist.version
                for dist in metadata.distributions()
            }
            unmet = requirement_problems(metadata.requires("fastapi") or [], versions)
            problem = "; ".join(unmet) or None
        if problem is None:
            from litellm.proxy.proxy_server import app

            print(f"litellm proxy builds {len(app.openapi()['paths'])} paths")
    else:
        problem = "usage: check_overlay.py before|after"
    if problem:
        print(f"check_overlay {' '.join(argv)}: {problem}", file=sys.stderr)
        return 1
    print(f"check_overlay {argv[0]}: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
