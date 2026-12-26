"""Immutable source dependencies approved as part of the reviewed task bundle."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ge_core.harbor.image_sources import (
    ImageSourceError,
    ImageSources,
    _dockerfile_instructions,
    _leading_flags,
    dockerfile_frontend,
    inspect_team_sources,
)
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.task_tree import TaskPath

if TYPE_CHECKING:
    from ge_core.ports.runner import TeamExecutionDescriptor

#: A tag beside the digest is allowed and ignored, as `docker pull` ignores it.
_PINNED = re.compile(
    r"(?P<host>[a-z0-9][a-z0-9.-]*(?::[0-9]+)?)/"
    r"[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"@sha256:(?P<digest>[0-9a-f]{64})"
)


def image_digest(reference: str) -> str:
    """The hex digest of a fully qualified `registry/repository[:tag]@sha256` pin."""
    match = _PINNED.fullmatch(reference)
    if match is None or not any(c in match["host"] for c in ".:"):
        raise ImageSourceError(
            "source image approval requires a fully qualified "
            "registry/repository@sha256 digest"
        )
    return match["digest"]


def pinned_image(reference: str) -> str:
    """Docker's identity for a pinned reference, `registry/repository@digest`: a tag
    beside the digest is dropped, as Docker records the pull without it."""
    name, separator, digest = normalized_image(reference).partition("@")
    if not separator:
        raise ImageSourceError("image reference has no digest")
    if name.rfind(":") > name.rfind("/"):
        name = name.rsplit(":", 1)[0]
    return f"{name}@{digest}"


def normalized_image(reference: str) -> str:
    """Docker's familiar-name expansion, restricted to literal image references."""
    name, separator, digest = reference.partition("@")
    if separator and not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ImageSourceError("invalid source image digest")
    tag = ""
    if name.rfind(":") > name.rfind("/"):
        name, tag = name.rsplit(":", 1)
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", tag):
            raise ImageSourceError("invalid source image tag")
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        host, repository = first, rest
    else:
        host, repository = "docker.io", name
    if host == "index.docker.io":
        host = "docker.io"
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", host) or not re.fullmatch(
        r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*",
        repository,
    ):
        raise ImageSourceError("invalid literal source image reference")
    if host == "docker.io" and "/" not in repository:
        repository = "library/" + repository
    result = f"{host}/{repository}"
    if tag:
        result += ":" + tag
    if separator:
        return result + "@" + digest
    return result if tag else result + ":latest"


def approval_difference(
    declared: Collection[str], sources: ImageSources
) -> tuple[list[str], list[str]]:
    """The images a task needs approved and does not name, then the ones it names and
    does not use."""
    required = {*sources.base_images, *sources.external_images}
    return sorted(required - set(declared)), sorted(set(declared) - required)


def approved_source_images(root: TaskPath, sources: ImageSources) -> dict[str, str]:
    """The approved base image for each source recipe, refusing unapproved ones."""
    policy = read_build_network_policy(root)
    for recipe in sources.recipes:
        if "BUILDKIT_SYNTAX" in recipe.args:
            raise ImageSourceError("external Dockerfile frontends are not supported")
        text = recipe.dockerfile.read_text(encoding="utf-8")
        if dockerfile_frontend(text) != recipe.frontend:
            raise ImageSourceError("Dockerfile frontend differs from inspected source")
        for instruction in _dockerfile_instructions(text):
            parts = instruction.split(None, 1)
            command = parts[0].upper()
            if command == "RUN" and policy.mode == "none":
                for flag in _leading_flags(parts[1] if len(parts) > 1 else ""):
                    key, _, value = flag.partition("=")
                    if key == "--network" and value != "none":
                        raise ImageSourceError(
                            "offline builds require RUN --network=none"
                        )
            if command == "ONBUILD":
                raise ImageSourceError("source recipes cannot declare ONBUILD triggers")
            if command == "ADD" and re.search(
                r"(?:https?://|git://|git@)", instruction
            ):
                raise ImageSourceError("remote ADD sources are not supported")
    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    declared = raw["metadata"]["ge"].get("source_images")
    if not isinstance(declared, dict):
        raise ImageSourceError("missing metadata.ge.source_images approval table")
    missing, foreign = approval_difference(declared, sources)
    if missing or foreign:
        raise ImageSourceError(
            "source image approvals do not match task dependencies: "
            f"missing={missing}, foreign={foreign}"
        )
    approved = {}
    for reference, target in declared.items():
        if not isinstance(target, str):
            raise ImageSourceError(f"invalid source image approval for {reference!r}")
        image_digest(target)
        # Every build path reads these values, so each gets the form BuildKit allows.
        approved[reference] = pinned_image(target)
    build_source_policy(approved, [])
    return approved


def approved_mirrors(
    approved: dict[str, str], selected: dict[str, str]
) -> dict[str, str]:
    result = {}
    for reference, original in approved.items():
        mirror = selected.get(reference)
        if mirror is None or image_digest(mirror) != image_digest(original):
            raise ImageSourceError(
                f"source image {reference!r} is missing or differs "
                "from its task approval"
            )
        result[reference] = mirror
    build_source_policy(result, [])
    return result


@dataclass(frozen=True)
class ApprovedTeamImages:
    """Verified recipe graph and each role's selection from the frozen Batch pins."""

    sources: ImageSources
    task_images: dict[str, str]
    verifier_images: dict[str, str]


def approved_team_images(
    root: TaskPath,
    archive_digest: str,
    team: TeamExecutionDescriptor,
    selected: dict[str, str],
) -> ApprovedTeamImages:
    """Check the stored version against the descriptor before selecting role pins."""
    from ge_cli_core.repo_manifest import authored_package_task

    if archive_digest != team.task_digest:
        raise ImageSourceError("team archive differs from the frozen version")
    sources = inspect_team_sources(root)
    declaration = (root / "task.toml").read_bytes()
    stamps = declaration.removeprefix(authored_package_task(declaration))
    if not stamps.startswith(
        f"\n# se-team-package-sha256={team.package_fingerprint}\n".encode()
    ):
        raise ImageSourceError(
            "team package fingerprint differs from the frozen version"
        )
    return _team_pins(root, sources, selected)


def team_verifier_images(root: TaskPath, selected: dict[str, str]) -> dict[str, str]:
    """Select the admitted verifier inputs of the regrade's chosen task version."""
    return _team_pins(root, inspect_team_sources(root), selected).verifier_images


def _team_pins(
    root: TaskPath, sources: ImageSources, selected: dict[str, str]
) -> ApprovedTeamImages:
    """Separate the two roles after checking every base against the task approvals."""
    pins = approved_mirrors(approved_source_images(root, sources), selected)
    task = ImageSources(sources.ordered("environment"), ())
    verifier = ImageSources(sources.ordered("tests"), sources.external_images)
    return ApprovedTeamImages(
        sources=sources,
        task_images={name: pins[name] for name in task.base_images},
        verifier_images={
            name: pins[name]
            for name in (*verifier.base_images, *verifier.external_images)
        },
    )


def mirror_source_images(
    approved: dict[str, str], registries: dict[str, str]
) -> dict[str, str]:
    """Select operator-owned registry copies while preserving each approved digest."""
    canonical: dict[str, str] = {}
    for host, configured_prefix in registries.items():
        if "/" in host:
            raise ImageSourceError("source mirror keys must be registry hosts")
        probe = f"{host}/probe@sha256:{'0' * 64}"
        image_digest(probe)
        host = normalized_image(probe).partition("/")[0]
        if host in canonical and canonical[host] != configured_prefix:
            raise ImageSourceError("conflicting mirrors for equivalent registry hosts")
        canonical[host] = configured_prefix
    selected = {}
    for alias, original in approved.items():
        host, _, path = normalized_image(original).partition("/")
        prefix = canonical.get(host)
        selected[alias] = (
            f"{prefix.rstrip('/')}/{path}" if prefix is not None else original
        )
    return approved_mirrors(approved, selected)


def build_source_policy(images: dict[str, str], layouts: list[str]) -> dict:
    allowed = ["local://*", *layouts]
    conversions: dict[str, str] = {}
    for alias, target in images.items():
        image_digest(target)
        source = f"docker-image://{normalized_image(alias)}"
        destination = f"docker-image://{pinned_image(target)}"
        if source in conversions and conversions[source] != destination:
            raise ImageSourceError("conflicting approvals for equivalent image aliases")
        conversions[source] = destination
        allowed.append(destination)
    if any(
        conversions.get(target, target) != target for target in conversions.values()
    ):
        raise ImageSourceError("an approved digest cannot be remapped by another alias")
    return {
        "rules": [
            *[
                {
                    "action": "CONVERT",
                    "selector": {"identifier": source},
                    "updates": {"identifier": destination},
                }
                for source, destination in sorted(conversions.items())
                if source != destination
            ],
            {"action": "DENY", "selector": {"identifier": "*"}},
            *[
                {"action": "ALLOW", "selector": {"identifier": value}}
                for value in sorted(set(allowed))
            ],
        ]
    }
