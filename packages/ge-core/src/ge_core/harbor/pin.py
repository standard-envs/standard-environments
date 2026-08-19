"""The pinned Harbor version, read from where it is declared.

Repo rule 1 pins Harbor exactly, and ticket 002 made that pin load-bearing: our
`tasks.digest` is a hand reimplementation of Harbor's content-digest algorithm,
so a Harbor that is not the pinned one can silently stop trials resolving to
tasks. `ge doctor` therefore has to be able to say *which* Harbor is on PATH and
whether it is the one we conform to (ticket 011).

The declaration lives in `packages/ge-core/pyproject.toml` as the `harbor`
extra, and this reads it from the installed distribution's metadata rather than
restating the number. Two copies of a version string is one copy too many: the
day someone bumps the dependency, a hardcoded constant keeps asserting the old
number and the drift check passes while drifting. `services/api/tests` already
reads it straight from the pyproject for the same reason; this is the same fact
reachable from an installed wheel, where the pyproject is not.
"""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, requires

#: The distribution that declares the pin, and the extra it declares it under.
DISTRIBUTION = "ge-core"
EXTRA = "harbor"
_EXTRA_MARKER = re.compile(r"\bextra\s*==\s*(['\"])harbor\1", re.IGNORECASE)
_HARBOR_PIN = re.compile(r"^harbor\s*==\s*(?P<version>[^\s;]+)$", re.IGNORECASE)


class PinUnreadable(RuntimeError):
    """The pin could not be read from the installed metadata.

    Its own type because "we cannot tell you what Harbor should be" is a
    different report from "Harbor is the wrong version", and `ge doctor`
    renders them differently.
    """


def pinned_harbor_version() -> str:
    """The exact Harbor version this checkout conforms to, e.g. `"0.21.0"`."""
    try:
        declared = requires(DISTRIBUTION) or []
    except PackageNotFoundError as exc:  # pragma: no cover - broken install
        raise PinUnreadable(f"{DISTRIBUTION} is not installed") from exc

    for requirement in declared:
        # `Requires-Dist: harbor==0.21.0; extra == "harbor"` -- the marker is
        # what distinguishes the optional pin from a mandatory dependency, so
        # it is matched rather than stripped and hoped over.
        spec, _, marker = requirement.partition(";")
        if _EXTRA_MARKER.search(marker) is None:
            continue
        spec = spec.strip()
        match = _HARBOR_PIN.fullmatch(spec)
        if match is None:
            raise PinUnreadable(f"the {EXTRA} extra must be an exact pin, got {spec!r}")
        return match["version"]

    raise PinUnreadable(
        f"{DISTRIBUTION} declares no `{EXTRA}` extra; the Harbor pin has moved"
    )


__all__ = ["PinUnreadable", "pinned_harbor_version"]
