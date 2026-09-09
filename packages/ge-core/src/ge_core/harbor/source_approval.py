"""Immutable source dependencies approved as part of the reviewed task bundle."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from ge_core.harbor.image_sources import (
    ImageSourceError,
    ImageSources,
    _dockerfile_instructions,
)

_PINNED = re.compile(
    r"(?P<host>[a-z0-9][a-z0-9.-]*(?::[0-9]+)?)/"
    r"[a-z0-9][a-z0-9._/-]*@sha256:(?P<digest>[0-9a-f]{64})"
)


def image_digest(reference: str) -> str:
    match = _PINNED.fullmatch(reference)
    if match is None or not any(c in match["host"] for c in ".:"):
        raise ImageSourceError(
            "source image approval requires a fully qualified "
            "registry/repository@sha256 digest"
        )
    return match["digest"]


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


def approved_source_images(root: Path, sources: ImageSources) -> dict[str, str]:
    for recipe in sources.recipes:
        if "BUILDKIT_SYNTAX" in recipe.args:
            raise ImageSourceError("external Dockerfile frontends are not supported")
        text = recipe.dockerfile.read_text(encoding="utf-8")
        for line in text.lstrip("\ufeff").splitlines():
            directive = re.match(r"\s*#\s*(syntax|escape|check)\s*=", line, re.I)
            if directive is None:
                break
            if directive[1].lower() == "syntax":
                raise ImageSourceError(
                    "external Dockerfile frontends are not supported"
                )
        for instruction in _dockerfile_instructions(text):
            command = instruction.split(None, 1)[0].upper()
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
    required = set(sources.base_images) | set(sources.external_images)
    if set(declared) != required:
        missing = sorted(required - set(declared))
        foreign = sorted(set(declared) - required)
        raise ImageSourceError(
            "source image approvals do not match task dependencies: "
            f"missing={missing}, foreign={foreign}"
        )
    for reference, target in declared.items():
        if not isinstance(target, str):
            raise ImageSourceError(f"invalid source image approval for {reference!r}")
        image_digest(target)
    build_source_policy(dict(declared), [])
    return dict(declared)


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


def build_source_policy(images: dict[str, str], layouts: list[str]) -> dict:
    allowed = ["local://*", *layouts]
    conversions: dict[str, str] = {}
    for alias, target in images.items():
        image_digest(target)
        source = f"docker-image://{normalized_image(alias)}"
        destination = f"docker-image://{normalized_image(target)}"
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
