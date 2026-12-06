"""Harnesses whose pinned Harbor installer honors a version pick, one row each.
A harness with no row installs whatever its installer resolves, as before."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

__all__ = [
    "MAX_VERSION_CHARS",
    "UNKNOWN_VERSION",
    "HARNESS_RELEASES",
    "CatalogRelease",
    "HarnessRelease",
    "ReleaseArtifact",
    "ReleaseSource",
    "VersionCheck",
    "admits_release_digests",
    "bare_version",
    "check_reported_version",
    "harness_release",
    "pinned_version",
    "release_digests_value",
]

#: Installers splice the version into shell unquoted; never trust a shape alone.
#: The longest version any row admits; installers splice it into shell.
MAX_VERSION_CHARS = 64
_SAFE_VERSION = re.compile(rf"[A-Za-z0-9._+-]{{1,{MAX_VERSION_CHARS}}}")
_UNSAFE_PROBES = ("1.2.3;id", "$(id)", "1.2.3 && id", "`id`", "1.2.3|sh")
_NPM_STABLE = r"^\d+\.\d+\.\d+$"
#: Harbor's word for a version it could not read (`AgentInfo.version`).
UNKNOWN_VERSION = "unknown"
#: A campaign's version when its harness has no locked release: any recorded one counts.
UNPINNED_VERSION = "unpinned"
#: A dotted version, with the `v` the CLI printed and any suffix, inside one line.
_VERSION_IN_LINE = re.compile(
    r"(?<![\w.+-])(v?\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.+-]*)?)(?![\w+-])"
)
#: The `v` a CLI prints before a version; no release row, pin or catalog entry has it.
_PRINTED_V = re.compile(r"^v(?=\d)")


class ReleaseSource(StrEnum):
    NPM = "npm"
    GITHUB = "github"
    #: A pointer file naming the channel's current release, as `x.ai/cli/stable`.
    CHANNEL = "channel"

    @property
    def lists_every_release(self) -> bool:
        """True when a listing names every live release, so one it drops is withdrawn;
        a channel pointer names only the newest, and moving on withdraws nothing."""
        return self is not ReleaseSource.CHANNEL


#: Linux platforms a trial container may be, keyed as Harbor's installers select them.
LINUX_PLATFORMS = frozenset(
    ("linux_x64", "linux_x64_musl", "linux_arm64", "linux_arm64_musl")
)
#: The platform the main VM lists on (glibc x86_64, measured 2026-10-01).
LISTING_PLATFORM = "linux_x64"


@dataclass(frozen=True, slots=True)
class ReleaseArtifact:
    """Where a release's linux build lives at its source: an npm platform build
    (`<version><suffix>`) or GitHub assets by platform; `member` is the binary."""

    member: str
    npm_platform_suffix: str | None = None
    github_assets: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    #: Other members of the same archive the binary needs beside it.
    helpers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Refuse a member outside the archive, zero or two source recipes, or
        GitHub assets that are not linux platforms including the listing host."""
        for member in (self.member, *self.helpers):
            if not member or member.startswith("/") or ".." in member:
                raise ValueError("an artifact member must be a path inside the archive")
        if (self.npm_platform_suffix is None) == (not self.github_assets):
            raise ValueError("an artifact names exactly one source recipe")
        if self.github_assets and (
            not set(self.github_assets) <= LINUX_PLATFORMS
            or LISTING_PLATFORM not in self.github_assets
        ):
            raise ValueError(
                f"github assets must be linux platforms including {LISTING_PLATFORM}"
            )
        object.__setattr__(
            self, "github_assets", MappingProxyType(dict(self.github_assets))
        )

    def members(self) -> dict[str, Any]:
        """The archive members an artifact record names: the binary, and its helpers
        only when it has any, so other rows' records stay as they were."""
        return {
            "member": self.member,
            **({"helpers": list(self.helpers)} if self.helpers else {}),
        }


@dataclass(frozen=True, slots=True)
class CatalogRelease:
    """One stable release as its source lists it, ready for `harness_releases`."""

    version: str
    published_at: datetime
    #: True when the source reports the release deprecated or retracted.
    deprecated: bool
    #: `{url, digest, member[, platform_digests]}` for the listing host, or None
    #: when the release has no linux build there.
    artifact: Mapping[str, Any] | None = None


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
    #: How the main VM installs a release to list its models; None lists without one.
    artifact: ReleaseArtifact | None = None
    #: Harbor kwarg carrying the release's per-platform digests, for installers
    #: that verify a pinned download themselves.
    digests_kwarg: str | None = None
    #: The pointer is a script that embeds one version, not a file that is the version.
    embeds_version: bool = False
    #: The vendor script the installer pipes the version to in place of the package
    #: (claude-code's bootstrap on every image since Harbor 0.28).
    install_script: str | None = None

    def __post_init__(self) -> None:
        if not self.version_kwarg:
            raise ValueError(
                "a release row needs the Harbor kwarg carrying the version"
            )
        if not self.package:
            raise ValueError("a release row needs its source package")
        if self.digests_kwarg is not None and (
            self.artifact is None or not self.artifact.github_assets
        ):
            raise ValueError("a digests kwarg needs per-platform github assets")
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
        """True when `version` is a safe, anchored release of this row's shape."""
        return bool(
            _SAFE_VERSION.fullmatch(version)
            and re.fullmatch(self.version_shape, version)
        )

    @property
    def pin_kwargs(self) -> tuple[str, ...]:
        """The Harbor kwargs a version pin writes: the version, then its digests."""
        return (self.version_kwarg,) + (
            (self.digests_kwarg,) if self.digests_kwarg is not None else ()
        )


_DIGEST_ENTRY = re.compile(r"^(linux_(?:x64|arm64)(?:_musl)?)=(sha256:[0-9a-f]{64})$")


def release_digests_value(
    release: HarnessRelease, platform_digests: Mapping[str, str]
) -> str | None:
    """The `digests_kwarg` value for a pinned launch: each row platform's recorded
    digest; None when the row takes none or the listing platform's is missing."""
    if release.digests_kwarg is None or release.artifact is None:
        return None
    platforms = sorted(set(release.artifact.github_assets) & set(platform_digests))
    if LISTING_PLATFORM not in platforms:
        return None
    return ",".join(f"{p}={platform_digests[p]}" for p in platforms)


def admits_release_digests(release: HarnessRelease, value: object) -> bool:
    """True when `value` names only the row's platforms, once each, by sha256; the
    installer splices it into shell, so nothing else may pass."""
    if release.artifact is None or not isinstance(value, str) or not value:
        return False
    seen: set[str] = set()
    for entry in value.split(","):
        match = _DIGEST_ENTRY.fullmatch(entry)
        if match is None or match[1] in seen:
            return False
        if match[1] not in release.artifact.github_assets:
            return False
        seen.add(match[1])
    return True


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
            # Review (2026-12-06), shown invalid: STA-378 keeps 0.28's bootstrap path;
            # pinning it would add an install check, which the principal has ruled out.
            install_script="https://downloads.claude.ai/claude-code-releases/bootstrap.sh",
        ),
        HarnessRelease(
            harness="codex",
            version_kwarg="version",
            source=ReleaseSource.NPM,
            package="@openai/codex",
            version_shape=_NPM_STABLE,
            self_reports_version=True,
            # The build `npm install -g @openai/codex@<v>` resolves on linux x64.
            artifact=ReleaseArtifact(
                member="package/vendor/x86_64-unknown-linux-musl/bin/codex",
                npm_platform_suffix="-linux-x64",
                # 0.162 runs its shell tool through this, found next to `codex`.
                helpers=(
                    "package/vendor/x86_64-unknown-linux-musl/bin/codex-code-mode-host",
                ),
            ),
        ),
        HarnessRelease(
            harness="antigravity-cli",
            version_kwarg="version",
            source=ReleaseSource.GITHUB,
            package="google-antigravity/antigravity-cli",
            version_shape=_NPM_STABLE,
            # Its trajectory echoes `self.version()`, the request, not the CLI's report.
            self_reports_version=False,
            artifact=ReleaseArtifact(
                member="antigravity",
                # Sync records these digests, old releases included. A retry copying
                # an older job's config, or a launch before the first sync, lacks one:
                # it installs unchecked and prints `no recorded digest`. Refusing
                # would fail those runs, and digest refusals are being relaxed.
                github_assets={
                    "linux_x64": "agy_cli_linux_x64.tar.gz",
                    "linux_x64_musl": "agy_cli_linux_x64_musl.tar.gz",
                    "linux_arm64": "agy_cli_linux_arm64.tar.gz",
                    "linux_arm64_musl": "agy_cli_linux_arm64_musl.tar.gz",
                },
            ),
            digests_kwarg="version_digests",
        ),
        HarnessRelease(
            harness="cursor-cli",
            version_kwarg="version",
            source=ReleaseSource.CHANNEL,
            # The install script embeds the current lab version; a pin downloads it.
            package="https://cursor.com/install",
            version_shape=r"^\d{4}\.\d{2}\.\d{2}-[0-9a-f]+$",
            # Its trajectory echoes `self.version()`, the request, not the CLI's report.
            self_reports_version=False,
            embeds_version=True,
        ),
        HarnessRelease(
            harness="grok-build",
            version_kwarg="version",
            source=ReleaseSource.CHANNEL,
            # The installer's own channel pointer; `install.sh -s <v>` installs a pick.
            package="https://x.ai/cli/stable",
            version_shape=_NPM_STABLE,
            # Its trajectory echoes `self.version()`, the request, not the CLI's report.
            self_reports_version=False,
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


def bare_version(text: str) -> str:
    """A CLI's captured `--version` output as its version, less a printed `v`: `text`
    when already bare, else the one on its last line (warnings above), or `unknown`."""
    text = text.strip()
    if text.casefold() == UNKNOWN_VERSION:
        return UNKNOWN_VERSION
    # Review finding shown invalid: goose's recorded version is the bare token `stable`
    # (production agents, 2026-11-13), so a version-shape check would turn it into
    # `unknown` and drop its evaluation configuration; only the shell-safe check holds.
    # Review finding shown invalid: dropping a `v` renames no stored round; production
    # holds no `v`-prefixed or `v2`-style version (agents, trials, 2026-11-14), and no
    # release row admits one, so no replay that worked is now refused.
    if _SAFE_VERSION.fullmatch(text):
        return _PRINTED_V.sub("", text)
    # Only the last line, and its first version: one in a warning above it, or a runtime
    # in a trailing parenthesis, would be a wrong identity, worse than `unknown`.
    # Review finding shown not to occur: text after the version line; production's one
    # multi-line version (OpenHands, 2026-11-14) ends on its version line.
    found = _VERSION_IN_LINE.findall(text.splitlines()[-1]) if text else []
    # Review finding shown invalid: no new cap. MAX_VERSION_CHARS is the existing pick
    # limit; a stored version over it made completion 500 (issue 1569, 2026-11-06).
    if found and len(found[0]) <= MAX_VERSION_CHARS:
        return _PRINTED_V.sub("", found[0])
    return UNKNOWN_VERSION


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
