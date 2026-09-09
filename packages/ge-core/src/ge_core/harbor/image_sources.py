"""Explicit, immutable source-build requirements for Harbor task bundles."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

POLICY = "on_demand"
_FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.I)
_COPY = re.compile(r"^\s*(?:COPY|ADD)\s+--from=(\S+)", re.I)
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))")
_RESERVED = ("ge-", "ge_", "harbor-prebuilt:", "hb__")


class ImageSourceError(ValueError):
    """A source bundle cannot be built without changing its declared behavior."""


def image_policy(raw: dict[str, Any]) -> str | None:
    metadata = raw.get("metadata") or {}
    ge = metadata.get("ge") or {}
    policy = ge.get("image_policy")
    if policy not in (None, POLICY):
        raise ImageSourceError(f"unknown metadata.ge.image_policy: {policy!r}")
    return policy


def contained(root: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ImageSourceError(f"build path escapes task bundle: {path.name}")
    return resolved


def dockerfile_dependencies(text: str, args: dict[str, str]) -> tuple[str, ...]:
    variables = dict(args)
    stages: set[str] = set()
    dependencies: list[str] = []
    for line in text.replace("\\\n", " ").splitlines():
        if line.strip().upper().startswith("ARG "):
            key, _, value = line.strip()[4:].partition("=")
            variables.setdefault(key, value)
        match = _FROM.match(line) or _COPY.match(line)
        if not match:
            continue
        ref = _VAR.sub(lambda m: variables.get(m[1] or m[2], m[0]), match[1])
        if "$" in ref or not ref:
            raise ImageSourceError(f"unresolved build image: {ref!r}")
        if ref.lower() != "scratch" and ref.lower() not in stages and not ref.isdigit():
            dependencies.append(ref)
        if len(match.groups()) > 1 and match[2]:
            stages.add(match[2].lower())
    return tuple(dict.fromkeys(dependencies))


@dataclass(frozen=True)
class ImageRecipe:
    key: str
    role: str
    service: str
    context: Path
    dockerfile: Path
    alias: str | None
    dependencies: tuple[str, ...]
    args: dict[str, str] = field(default_factory=dict)
    target: str | None = None
    platform: str | None = None


@dataclass(frozen=True)
class ImageSources:
    recipes: tuple[ImageRecipe, ...]
    external_images: tuple[str, ...]

    @property
    def base_images(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                dep
                for recipe in self.recipes
                for dep in recipe.dependencies
                if dep not in self.aliases
            )
        )

    @property
    def aliases(self) -> dict[str, ImageRecipe]:
        return {recipe.alias: recipe for recipe in self.recipes if recipe.alias}

    def ordered(self, role: str) -> tuple[ImageRecipe, ...]:
        aliases = self.aliases
        ordered: dict[str, ImageRecipe] = {}
        visiting: set[str] = set()

        def visit(recipe: ImageRecipe) -> None:
            if recipe.key in visiting:
                raise ImageSourceError(f"image dependency cycle at {recipe.key}")
            if recipe.key in ordered:
                return
            visiting.add(recipe.key)
            for dep in recipe.dependencies:
                if dep in aliases:
                    visit(aliases[dep])
            visiting.remove(recipe.key)
            ordered[recipe.key] = recipe

        for recipe in self.recipes:
            if recipe.role == role:
                visit(recipe)
        return tuple(ordered.values())


def inspect_image_sources(root: Path) -> ImageSources | None:
    raw = tomllib.loads((root / "task.toml").read_text())
    if image_policy(raw) != POLICY:
        return None
    recipes: list[ImageRecipe] = []
    external: list[str] = []
    verifier = raw.get("verifier") or {}
    for role, config in (
        ("environment", raw.get("environment") or {}),
        ("tests", verifier.get("environment") or {}),
    ):
        directory = root / role
        compose = directory / "docker-compose.yaml"
        if (directory / "docker-compose.yml").exists():
            raise ImageSourceError(
                "use docker-compose.yaml, the Harbor-supported filename"
            )
        document = yaml.safe_load(compose.read_text()) if compose.exists() else {}
        document = document or {}
        if not isinstance(document, dict) or document.get("include"):
            raise ImageSourceError(f"{role}: unsupported Compose include/document")
        services = document.get("services") or {}
        if not isinstance(services, dict):
            raise ImageSourceError(f"{role}: invalid Compose services")
        services = {"main": {}, **services}
        for service, settings in services.items():
            if not isinstance(settings, dict) or settings.get("extends"):
                raise ImageSourceError(f"{role}/{service}: unsupported Compose service")
            alias = settings.get("image") or (
                config.get("docker_image") if service == "main" else None
            )
            build = settings.get("build")
            if (
                build is None
                and service == "main"
                and (directory / "Dockerfile").is_file()
            ):
                build = {"context": "."}
            if build is None:
                if alias:
                    external.append(alias)
                continue
            if isinstance(build, str):
                build = {"context": build}
            allowed = {"context", "dockerfile", "args", "target"}
            if not isinstance(build, dict) or set(build) - allowed:
                raise ImageSourceError(
                    f"{role}/{service}: unsupported Compose build options"
                )
            context = contained(root, directory / build.get("context", "."))
            dockerfile = contained(
                root, context / build.get("dockerfile", "Dockerfile")
            )
            if not context.is_dir() or not dockerfile.is_file():
                raise ImageSourceError(
                    f"{role}/{service}: missing Dockerfile or build context"
                )
            for child in context.rglob("*"):
                contained(root, child)
            args = build.get("args") or {}
            if not isinstance(args, dict) or any(v is None for v in args.values()):
                raise ImageSourceError("build args must have explicit values")
            args = {str(k): str(v) for k, v in args.items()}
            if alias and (
                not isinstance(alias, str)
                or "$" in alias
                or alias.startswith(_RESERVED)
            ):
                raise ImageSourceError(
                    f"reserved or unresolved source image alias: {alias!r}"
                )
            recipes.append(
                ImageRecipe(
                    key=f"{role}/{service}",
                    role=role,
                    service=service,
                    context=context,
                    dockerfile=dockerfile,
                    alias=alias,
                    dependencies=dockerfile_dependencies(dockerfile.read_text(), args),
                    args=args,
                    target=build.get("target"),
                    platform=settings.get("platform"),
                )
            )
    if not recipes:
        raise ImageSourceError("on_demand task has no packaged image recipes")
    aliases = [r.alias for r in recipes if r.alias]
    if len(set(aliases)) != len(aliases):
        raise ImageSourceError("multiple recipes produce the same image alias")
    result = ImageSources(tuple(recipes), tuple(dict.fromkeys(external)))
    result.ordered("environment")
    result.ordered("tests")
    return result
