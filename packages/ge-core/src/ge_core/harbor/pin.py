"""The pinned Harbor, read from where it is declared.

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

**Two shapes, one invariant** (ticket 125). `harbor==0.21.0` was the only shape
until the agy patches -- a rewritten `antigravity-cli` adapter and rewardkit's
`agy` judge backend -- landed in a fork nobody has released. `harbor @
git+<url>@<sha>` is what carries them. That widens rule 1 without bending it: a
commit is a *stricter* pin than a version, because a release can be yanked and
re-uploaded under the same number and a SHA cannot. What would bend it is a
branch or a tag, which resolves to a different tree every time somebody pushes
while still looking like a pin -- so those are refused by name.

**Two questions, deliberately separate.** `harbor_pin()` answers "what did we
declare", which for a git pin is a URL and a commit. `pinned_harbor_version()`
answers "which Harbor version is this", which is still a version string even
under a git pin -- it goes into every scaffolded task's `task.toml`, where a
SHA would be the wrong kind of value. For a `==` pin the declaration answers
both. For a git pin the commit is the declaration, and the version that commit
builds is a property of the commit, which the installed distribution reports.
The drift check follows the same split: version equality cannot detect a fork
(whose `__version__` still reads `0.21.0`), so the git form is checked against
PEP 610's `direct_url.json`, which records the commit uv actually resolved.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution, requires, version
from typing import Literal

#: The distribution that declares the pin, and the extra it declares it under.
DISTRIBUTION = "ge-core"
EXTRA = "harbor"
_EXTRA_MARKER = re.compile(r"\bextra\s*==\s*(['\"])harbor\1", re.IGNORECASE)
_REQUIREMENT_NAME = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")
_FULL_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def _version_pin(distribution: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(distribution)}\s*==\s*(?P<version>[^\s;]+)$", re.IGNORECASE
    )


def _direct_reference(distribution: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(distribution)}\s*@\s*(?P<url>\S+)$", re.IGNORECASE)


class PinUnreadable(RuntimeError):
    """The pin could not be read from the installed metadata.

    Its own type because "we cannot tell you what Harbor should be" is a
    different report from "Harbor is the wrong version", and `ge doctor`
    renders them differently.
    """


@dataclass(frozen=True)
class HarborPin:
    """What the `harbor` extra declares, in whichever shape it declares it."""

    kind: Literal["version", "git"]
    #: Set for a `==` pin. `None` for a git pin, where the commit is the pin --
    #: see `pinned_harbor_version()` for the version a git-pinned Harbor has.
    version: str | None
    #: Set for a git pin: the repository, with `git+` and any `#fragment` gone.
    url: str | None
    #: Set for a git pin: a full 40-character commit, never a branch or tag.
    commit: str | None

    @property
    def identity(self) -> str:
        """One line naming the pinned thing, for `ge doctor` and receipts."""
        if self.kind == "version":
            return f"harbor=={self.version}"
        return f"{self.url}@{self.commit}"

    @classmethod
    def parse(cls, spec: str, *, distribution: str = "harbor") -> HarborPin:
        """Read one requirement string, or say why it is not a pin.

        The marker (`; extra == "harbor"`) is stripped by the caller; this sees
        only the specifier half. `distribution` names which requirement is
        being read -- the extra also carries `harbor-rewardkit`, and the same
        exactness rules apply to it.
        """
        spec = spec.strip()

        match = _version_pin(distribution).fullmatch(spec)
        if match is not None:
            return cls(kind="version", version=match["version"], url=None, commit=None)

        match = _direct_reference(distribution).fullmatch(spec)
        if match is None:
            raise PinUnreadable(f"the {EXTRA} extra must be an exact pin, got {spec!r}")
        return cls._parse_git_url(match["url"], spec)

    @classmethod
    def _parse_git_url(cls, url: str, spec: str) -> HarborPin:
        # `git+https://host/owner/repo@<ref>#subdirectory=...`. Only the `git+`
        # scheme is accepted: a direct URL to a wheel or an sdist names a file
        # that can be replaced at that address without the name changing, which
        # is the same hazard as a range.
        if not url.lower().startswith("git+"):
            raise PinUnreadable(
                f"the {EXTRA} extra must be a version pin or a git pin, got {spec!r}"
            )
        url = url[len("git+") :]
        url, _, _fragment = url.partition("#")

        # Split on the LAST `@`, because an `ssh://git@github.com/...` URL has
        # one of its own in the userinfo.
        base, separator, ref = url.rpartition("@")
        if not separator or not _FULL_COMMIT.fullmatch(ref.lower()):
            raise PinUnreadable(
                f"the {EXTRA} git pin must name an exact 40-character commit, "
                f"got {spec!r}; a branch or tag resolves to a different tree "
                "every time someone pushes, which is a range wearing a pin's "
                "clothing"
            )
        return cls(
            kind="git",
            version=None,
            url=base.removesuffix(".git"),
            commit=ref.lower(),
        )


def harbor_pin() -> HarborPin:
    """The Harbor this checkout declares, read from `ge-core`'s metadata.

    The extra carries more than one distribution -- `harbor` itself and
    `harbor-rewardkit`, which is where the `agy` judge backend lives. They are
    selected by name rather than by position, because `Requires-Dist` order is
    a build-backend detail and picking the first entry happened to work only
    while `harbor` sorted first.

    Every git-pinned entry under the extra must name the *same* commit. Half a
    fork is not a pin: an agent adapter from one tree and a judge from another
    is two Harbors in one run, and the failure would surface as a judge that
    grades differently rather than as anything that looks like a version
    problem.
    """
    try:
        declared = requires(DISTRIBUTION) or []
    except PackageNotFoundError as exc:  # pragma: no cover - broken install
        raise PinUnreadable(f"{DISTRIBUTION} is not installed") from exc

    pin: HarborPin | None = None
    companions: dict[str, HarborPin] = {}
    for requirement in declared:
        # `Requires-Dist: harbor==0.21.0; extra == "harbor"` -- the marker is
        # what distinguishes the optional pin from a mandatory dependency, so
        # it is matched rather than stripped and hoped over.
        spec, _, marker = requirement.partition(";")
        if _EXTRA_MARKER.search(marker) is None:
            continue
        name = _requirement_name(spec)
        if name == "harbor":
            pin = HarborPin.parse(spec)
        elif name is not None:
            companions[name] = HarborPin.parse(spec, distribution=name)

    if pin is None:
        raise PinUnreadable(
            f"{DISTRIBUTION} declares no `harbor` requirement under the "
            f"`{EXTRA}` extra; the Harbor pin has moved"
        )

    for name, companion in companions.items():
        if companion.kind != "git" or pin.kind != "git":
            continue
        if companion.commit != pin.commit:
            raise PinUnreadable(
                f"the {EXTRA} extra pins harbor at {pin.commit} but {name} at "
                f"{companion.commit}; every entry must name one fork commit, "
                "because an agent adapter from one tree and a judge from "
                "another is two Harbors in one run"
            )
    return pin


def _requirement_name(spec: str) -> str | None:
    """The distribution a requirement specifier names, normalised (PEP 503)."""
    match = _REQUIREMENT_NAME.match(spec.strip())
    if match is None:
        return None
    return re.sub(r"[-_.]+", "-", match["name"]).lower()


def pinned_harbor_version() -> str:
    """The exact Harbor version this checkout conforms to, e.g. `"0.21.0"`.

    Still a version string under a git pin, because that is what its callers
    need: `harbor_version` in a scaffolded `task.toml`, and the string
    `ge doctor` compares against `harbor --version`. Under a git pin the
    version is read from the installed fork rather than invented, and raises if
    Harbor is absent -- "we cannot tell you" is the honest answer there, and is
    already the shape `ge doctor` renders.
    """
    pin = harbor_pin()
    if pin.kind == "version":
        assert pin.version is not None
        return pin.version
    return _installed_harbor_version()


def installed_harbor_commit() -> str | None:
    """The commit uv actually resolved, per PEP 610, or `None` if not a VCS install.

    The drift check for a git pin. Version equality cannot do that job: a
    fork's `harbor.__version__` still reads its upstream base, so comparing
    versions passes while running an arbitrary tree.
    """
    try:
        recorded = distribution("harbor").read_text("direct_url.json")
    except PackageNotFoundError as exc:
        raise PinUnreadable("harbor is not installed") from exc
    if not recorded:
        return None
    try:
        vcs_info = json.loads(recorded).get("vcs_info") or {}
    except json.JSONDecodeError:
        return None
    commit = vcs_info.get("commit_id")
    return commit.lower() if isinstance(commit, str) else None


def _installed_harbor_version() -> str:
    try:
        return version("harbor")
    except PackageNotFoundError as exc:
        raise PinUnreadable(
            "the harbor pin is a git commit, so its version comes from the "
            "installed distribution -- and harbor is not installed"
        ) from exc


__all__ = [
    "HarborPin",
    "PinUnreadable",
    "harbor_pin",
    "installed_harbor_commit",
    "pinned_harbor_version",
]
