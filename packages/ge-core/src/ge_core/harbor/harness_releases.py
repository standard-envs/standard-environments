"""Harnesses whose pinned Harbor installer honors a version pick, one row each.
A harness with no row installs whatever its installer resolves, as before."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "HARNESS_RELEASES",
    "HarnessRelease",
    "ReleaseSource",
    "VersionCheck",
    "check_reported_version",
    "harness_release",
    "pinned_version",
]

#: Installers splice the version into shell unquoted; never trust a shape alone.
_SAFE_VERSION = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_UNSAFE_PROBES = ("1.2.3;id", "$(id)", "1.2.3 && id", "`id`", "1.2.3|sh")
_NPM_STABLE = r"^\d+\.\d+\.\d+$"


class ReleaseSource(StrEnum):
    NPM = "npm"


class VersionCheck(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    #: The trajectory only echoes the request, or carried no admissible report.
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class HarnessRelease:
    harness: str
    #: Harbor ``agents[].kwargs`` name the installer reads the version from.
    version_kwarg: str
    source: ReleaseSource
    package: str
    version_shape: str
    #: The trajectory carries the CLI's own version report, not an echo of the request.
    self_reports_version: bool

    def __post_init__(self) -> None:
        if not self.version_kwarg:
            raise ValueError(
                "a release row needs the Harbor kwarg carrying the version"
            )
        if not self.package:
            raise ValueError("a release row needs its source package")
        if not (
            self.version_shape.startswith("^") and self.version_shape.endswith("$")
        ):
            raise ValueError("a version shape must be anchored ^...$")
        try:
            shape = re.compile(self.version_shape)
        except re.error as exc:
            raise ValueError(f"a version shape must compile: {exc}") from exc
        if any(shape.fullmatch(probe) for probe in _UNSAFE_PROBES):
            raise ValueError("a version shape must refuse unsafe shell characters")

    def admits(self, version: str) -> bool:
        return bool(
            _SAFE_VERSION.fullmatch(version)
            and re.fullmatch(self.version_shape, version)
        )


HARNESS_RELEASES: dict[str, HarnessRelease] = {
    row.harness: row
    for row in (
        HarnessRelease(
            harness="claude-code",
            version_kwarg="version",
            source=ReleaseSource.NPM,
            package="@anthropic-ai/claude-code",
            version_shape=_NPM_STABLE,
            self_reports_version=True,
        ),
        HarnessRelease(
            harness="codex",
            version_kwarg="version",
            source=ReleaseSource.NPM,
            package="@openai/codex",
            version_shape=_NPM_STABLE,
            self_reports_version=True,
        ),
        HarnessRelease(
            harness="gemini-cli",
            version_kwarg="version",
            source=ReleaseSource.NPM,
            package="@google/gemini-cli",
            version_shape=_NPM_STABLE,
            self_reports_version=False,
        ),
    )
}


def harness_release(harness: str) -> HarnessRelease | None:
    """The release row for ``harness``; ``None`` when its version cannot be picked."""
    return HARNESS_RELEASES.get(harness)


def pinned_version(harness: str, agent_kwargs: object) -> str | None:
    """The release a trial's ``config.agent.kwargs`` pinned; ``None`` when unpinned."""
    release = harness_release(harness)
    if release is None or not isinstance(agent_kwargs, Mapping):
        return None
    pinned = agent_kwargs.get(release.version_kwarg)
    return pinned if isinstance(pinned, str) and release.admits(pinned) else None


def check_reported_version(
    harness: str, *, pinned: str | None, reported: str | None
) -> VersionCheck | None:
    """A pin against the CLI's own trajectory report; ``None`` when unpinned."""
    release = harness_release(harness)
    if release is None or pinned is None:
        return None
    if (
        not release.self_reports_version
        or reported is None
        or not release.admits(reported)
    ):
        return VersionCheck.UNVERIFIED
    return VersionCheck.MATCH if reported == pinned else VersionCheck.MISMATCH
