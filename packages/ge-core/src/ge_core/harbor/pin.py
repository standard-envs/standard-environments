"""The pinned Harbor, read from where it is declared.

Repo rule 1 pins Harbor exactly, and ticket 002 made that pin load-bearing: our
`tasks.digest` is a hand reimplementation of Harbor's content-digest algorithm,
so a Harbor that is not the pinned one can silently stop trials resolving to
tasks. `se doctor` therefore has to be able to say *which* Harbor is on PATH and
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

An image installs a wheel instead, which PEP 610 records only by hash; the build
manifest (`write_wheel_manifest`) maps that hash back to the commit it was built from.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.metadata import (
    PackageNotFoundError,
    distribution,
    requires,
    version,
)
from pathlib import Path
from typing import Literal

#: The distribution that declares the pin.
DISTRIBUTION = "ge-core"
#: Distributions pinned to the fork. Every one must name the same commit.
PINNED_DISTRIBUTIONS = ("harbor", "harbor-rewardkit")
#: Retained in messages so a refusal names what it is talking about.
EXTRA = "harbor"
_REQUIREMENT_NAME = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")
_FULL_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
#: Where every image keeps the manifest of the Harbor wheels it installed.
WHEEL_MANIFEST_NAME = "harbor-wheels.json"
WHEEL_MANIFEST_PATH = Path("/opt/ge") / WHEEL_MANIFEST_NAME
WHEEL_MANIFEST_SCHEMA = 1
_REQUIREMENT_EXTRAS = (
    r"(?:\s*\[\s*[A-Za-z0-9][A-Za-z0-9_.-]*"
    r"(?:\s*,\s*[A-Za-z0-9][A-Za-z0-9_.-]*)*\s*\])?"
)


def _version_pin(distribution: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(distribution)}{_REQUIREMENT_EXTRAS}\s*==\s*(?P<version>[^\s;]+)$",
        re.IGNORECASE,
    )


def _direct_reference(distribution: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(distribution)}{_REQUIREMENT_EXTRAS}\s*@\s*(?P<url>\S+)$",
        re.IGNORECASE,
    )


class PinUnreadable(RuntimeError):
    """The pin could not be read from the installed metadata.

    Its own type because "we cannot tell you what Harbor should be" is a
    different report from "Harbor is the wrong version", and `se doctor`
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
        """One line naming the pinned thing, for `se doctor` and receipts."""
        if self.kind == "version":
            return f"harbor=={self.version}"
        return f"{self.url}@{self.commit}"

    @property
    def stamp(self) -> str:
        """A short string identifying this pin, safe to record in an artifact.

        Derived from the declaration alone, so it is available in an
        environment where Harbor is not installed -- which is the ordinary
        authoring environment, since `harbor` is an optional extra of ge-core
        and nothing in `ge_core` imports it.
        """
        if self.kind == "version":
            assert self.version is not None
            return self.version
        assert self.commit is not None
        return f"git+{self.commit[:12]}"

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

    `harbor` and `harbor-rewardkit` are mandatory requirements (principal
    ruling, 2026-08-26: "there should be no harbor less anything"), so this
    reads plain `Requires-Dist` entries -- there is no extra marker to match
    and no environment in which the pin is absent but ge-core is present.

    Both pinned distributions must name the *same* commit. Half a fork is not a
    pin: an agent adapter from one tree and a judge from another is two Harbors
    in one run, and it would surface as a judge that grades differently rather
    than as anything resembling a version problem.
    """
    try:
        declared = requires(DISTRIBUTION) or []
    except PackageNotFoundError as exc:  # pragma: no cover - broken install
        raise PinUnreadable(f"{DISTRIBUTION} is not installed") from exc

    pin: HarborPin | None = None
    companions: dict[str, HarborPin] = {}
    for requirement in declared:
        spec, _, marker = requirement.partition(";")
        # A conditional harbor requirement would reintroduce the optional mode
        # through the back door, so it is not accepted as the pin.
        if marker.strip():
            continue
        name = _requirement_name(spec)
        if name == "harbor":
            pin = HarborPin.parse(spec)
        elif name in PINNED_DISTRIBUTIONS:
            companions[name] = HarborPin.parse(spec, distribution=name)

    if pin is None:
        raise PinUnreadable(
            f"{DISTRIBUTION} declares no unconditional `harbor` requirement; "
            "the Harbor pin has moved"
        )

    for name, companion in companions.items():
        if companion.kind != "git" or pin.kind != "git":
            continue
        if companion.commit != pin.commit:
            raise PinUnreadable(
                f"the Harbor pin names {pin.commit} but {name} names "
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


#: The Harbor release the provider table, scaffold stamp and quality checks assume;
#: here, not in provider_support, so the worker's workflow sandbox can import it.
HARBOR_PINNED_VERSION = "0.25.0"


def pinned_harbor_version() -> str:
    """The Harbor version this checkout runs, e.g. `"0.21.0"`.

    Read from the *installed* distribution, and raising when it is absent. That
    is correct rather than unfortunate: `harbor` is a mandatory requirement
    (principal ruling, 2026-08-26), so "not installed" is a broken environment
    and the honest response is to say so loudly. Silently stamping a task with
    a version nothing verified would be the worse failure -- it produces an
    artifact asserting a Harbor that was never present.

    A version, not the pin's identity, because its callers stamp artifacts that
    name a Harbor *release*: `harbor_version` in a scaffolded task, and
    `HarborRecord(version=...)` in a curated dataset. Whether the installed
    tree is the *declared* one is a different question -- see `harbor_pin()`
    for the declaration and `installed_harbor_commit()` for the comparison.
    """
    try:
        return version("harbor")
    except PackageNotFoundError as exc:
        raise PinUnreadable(
            "harbor is not installed, and it is a required dependency of "
            f"{DISTRIBUTION}; this environment is broken rather than minimal"
        ) from exc


def write_wheel_manifest(pin: HarborPin, wheels: Iterable[Path], out_dir: Path) -> Path:
    """Record each wheel built from a git pin, by sha256, in `out_dir`'s manifest;
    returns its path, which `installed_harbor_commit` reads back by hash."""
    if pin.kind != "git" or pin.url is None or pin.commit is None:
        raise PinUnreadable(f"only a git pin has wheels to record, got {pin.identity}")
    rows = [
        {
            "filename": wheel.name,
            "digest": "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest(),
        }
        for wheel in sorted(wheels, key=lambda path: path.name)
    ]
    manifest = {
        "schema_version": WHEEL_MANIFEST_SCHEMA,
        "url": pin.url,
        "commit": pin.commit,
        "wheels": rows,
    }
    path = out_dir / WHEEL_MANIFEST_NAME
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    return path


@functools.cache
def running_harbor_commit() -> str | None:
    """This process's Harbor commit, read once (an install never changes under it);
    `None` when its install proves none."""
    try:
        return installed_harbor_commit()
    except PinUnreadable:
        return None


def installed_harbor_commit() -> str | None:
    """The commit PEP 610 records for a git install, or the build manifest vouches
    for by wheel hash; `None` when neither proves one (a fork's version cannot)."""
    try:
        recorded = distribution("harbor").read_text("direct_url.json")
    except PackageNotFoundError as exc:
        raise PinUnreadable("harbor is not installed") from exc
    if not recorded:
        return None
    try:
        record = json.loads(recorded)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    commit = (record.get("vcs_info") or {}).get("commit_id")
    if isinstance(commit, str):
        return commit.lower()
    sha256 = _archive_sha256(record.get("archive_info"))
    return _wheel_manifest_commit(sha256) if sha256 is not None else None


def _archive_sha256(archive_info: object) -> str | None:
    """The sha256 PEP 610 records for an archive install; `None` when there is
    none or when the `hashes` and legacy `hash` fields name different ones."""
    if not isinstance(archive_info, dict):
        return None
    hashes = archive_info.get("hashes")
    legacy = archive_info.get("hash")
    candidates = {
        digest.lower()
        for digest in (
            hashes.get("sha256") if isinstance(hashes, dict) else None,
            legacy.removeprefix("sha256=")
            if isinstance(legacy, str) and legacy.startswith("sha256=")
            else None,
        )
        if isinstance(digest, str)
    }
    if len(candidates) != 1:
        return None
    digest = candidates.pop()
    return digest if _SHA256.fullmatch(digest) else None


def _wheel_manifest_commit(sha256: str) -> str | None:
    """The commit the image's wheel manifest names for a wheel with this sha256,
    or `None` when the manifest is absent, malformed or does not list it."""
    try:
        manifest = json.loads(WHEEL_MANIFEST_PATH.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("schema_version") != (
        WHEEL_MANIFEST_SCHEMA
    ):
        return None
    commit, wheels = manifest.get("commit"), manifest.get("wheels")
    if not isinstance(commit, str) or not _FULL_COMMIT.fullmatch(commit):
        return None
    if not isinstance(wheels, list):
        return None
    digests = {
        row["digest"]
        for row in wheels
        if isinstance(row, dict) and isinstance(row.get("digest"), str)
    }
    return commit if f"sha256:{sha256}" in digests else None


__all__ = [
    "PINNED_DISTRIBUTIONS",
    "WHEEL_MANIFEST_NAME",
    "WHEEL_MANIFEST_PATH",
    "HarborPin",
    "PinUnreadable",
    "harbor_pin",
    "installed_harbor_commit",
    "pinned_harbor_version",
    "write_wheel_manifest",
]
