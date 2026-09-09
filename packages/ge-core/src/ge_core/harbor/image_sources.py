"""Explicit, immutable source-build requirements for Harbor task bundles."""

from __future__ import annotations

import csv
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

POLICY = "on_demand"
_FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.I)
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))")
_RESERVED = ("ge-", "ge_", "harbor-prebuilt:", "hb__")
_LEADING_TOKEN = re.compile(r'\s*("[^"]*"|\'[^\']*\'|\S+)')


def _leading_flags(rest: str) -> list[str]:
    """Tokenize only the ``--flag=...`` prefix of a RUN instruction.

    Stops at the first non-flag token so the shell command that follows
    (which may hold heredocs or unbalanced quotes) is never parsed.
    """
    flags: list[str] = []
    pos = 0
    while pos < len(rest):
        match = _LEADING_TOKEN.match(rest, pos)
        if not match:
            break
        token = match[1]
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        if not token.startswith("--"):
            break
        flags.append(token)
        pos = match.end()
    return flags


def _mount_from_refs(value: str) -> list[str]:
    """Extract every ``from=`` target out of one ``--mount=...`` value."""
    try:
        fields = next(csv.reader([value]))
    except (csv.Error, StopIteration):
        return []
    refs = []
    for field_ in fields:
        key, sep, val = field_.partition("=")
        if sep and key.strip().lower() == "from" and val.strip():
            refs.append(val.strip())
    return refs


class ImageSourceError(ValueError):
    """A source bundle cannot be built without changing its declared behavior."""


def image_policy(raw: dict[str, Any]) -> str | None:
    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ImageSourceError("metadata must be a table")
    ge = metadata.get("ge") or {}
    if not isinstance(ge, dict):
        raise ImageSourceError("metadata.ge must be a table")
    policy = ge.get("image_policy")
    if policy not in (None, POLICY):
        raise ImageSourceError(f"unknown metadata.ge.image_policy: {policy!r}")
    return policy


def contained(root: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ImageSourceError(f"build path escapes task bundle: {path.name}")
    return resolved


def dockerfile_dependencies(
    text: str, args: dict[str, str], *, target: str | None = None
) -> tuple[str, ...]:
    variables = dict(args)
    stages: list[list[str]] = []
    names: dict[str, int] = {}
    for line in text.replace("\\\n", " ").splitlines():
        instruction = line.strip().split(None, 1)
        if not instruction:
            continue
        if instruction[0].upper() == "ARG" and not stages:
            declaration = instruction[1].strip() if len(instruction) > 1 else ""
            declarations = shlex.split(declaration)
            if len(declarations) != 1:
                raise ImageSourceError("declare one ARG per instruction")
            key, _, value = declarations[0].partition("=")
            variables.setdefault(key.strip(), value.strip())
        match = _FROM.match(line)
        if match:
            ref = _VAR.sub(lambda m: variables.get(m[1] or m[2], m[0]), match[1])
            stages.append([ref])
            if match[2]:
                names[match[2].lower()] = len(stages) - 1
        elif instruction[0].upper() in ("COPY", "ADD") and stages:
            if len(instruction) == 1:
                raise ImageSourceError(f"{instruction[0]} requires operands")
            for option in shlex.split(instruction[1]):
                if not option.startswith("--"):
                    break
                if option.startswith("--from="):
                    stages[-1].append(option.partition("=")[2])
        elif instruction[0].upper() == "RUN" and stages:
            rest = instruction[1] if len(instruction) > 1 else ""
            for option in _leading_flags(rest):
                if option.startswith("--mount="):
                    for ref in _mount_from_refs(option[len("--mount=") :]):
                        stages[-1].append(ref)
    if not stages:
        raise ImageSourceError("Dockerfile has no FROM stage")
    if target is not None and (not isinstance(target, str) or not target):
        raise ImageSourceError("Dockerfile target must be a nonempty string")
    if target is not None and target.lower() not in names:
        raise ImageSourceError(f"unknown Dockerfile target: {target}")
    selected = names[target.lower()] if target else len(stages) - 1
    dependencies: dict[str, None] = {}
    visited: set[int] = set()
    visiting: set[int] = set()

    def visit(index: int) -> None:
        if index in visiting:
            raise ImageSourceError("Dockerfile stage dependency cycle")
        if index in visited:
            return
        visiting.add(index)
        for position, ref in enumerate(stages[index]):
            if "$" in ref or not ref:
                raise ImageSourceError(f"unresolved build image: {ref!r}")
            dependency = int(ref) if ref.isdigit() else names.get(ref.lower())
            if position == 0 and dependency is not None and dependency >= index:
                dependency = None
            if dependency is not None:
                if dependency >= len(stages):
                    raise ImageSourceError(f"unknown Dockerfile stage: {ref}")
                visit(dependency)
            elif ref.lower() != "scratch":
                dependencies[ref] = None
        visiting.remove(index)
        visited.add(index)

    visit(selected)
    return tuple(dependencies)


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
        if role == "environment" and any(
            recipe.role != role for recipe in ordered.values()
        ):
            raise ImageSourceError("agent images cannot depend on verifier recipes")
        return tuple(ordered.values())


def inspect_image_sources(root: Path) -> ImageSources | None:
    try:
        return _inspect_image_sources(root)
    except ImageSourceError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError, yaml.YAMLError) as exc:
        raise ImageSourceError(f"invalid image source declaration: {exc}") from exc


def _inspect_image_sources(root: Path) -> ImageSources | None:
    from ge_core.gcp_batch.egress import require_workload_image_names

    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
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
        if directory.is_symlink():
            raise ImageSourceError(f"{role}: build role directory cannot be a symlink")
        compose = contained(directory, directory / "docker-compose.yaml")
        if (directory / "docker-compose.yml").exists():
            raise ImageSourceError(
                "use docker-compose.yaml, the Harbor-supported filename"
            )
        document = (
            yaml.safe_load(compose.read_text(encoding="utf-8"))
            if compose.exists()
            else {}
        )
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
            if "profiles" in settings:
                raise ImageSourceError(
                    f"{role}/{service}: unsupported Compose profiles"
                )
            platform = settings.get("platform")
            if platform is not None and (
                not isinstance(platform, str) or not platform.strip() or "$" in platform
            ):
                raise ImageSourceError(
                    f"{role}/{service}: platform must be a resolved string"
                )
            alias = settings.get("image") or (
                config.get("docker_image") if service == "main" else None
            )
            if isinstance(alias, str):
                require_workload_image_names([alias])
            if alias is not None and (
                not isinstance(alias, str)
                or "$" in alias
                or alias.startswith(_RESERVED)
            ):
                raise ImageSourceError(
                    f"reserved or unresolved source image alias: {alias!r}"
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
            context = contained(directory, directory / build.get("context", "."))
            dockerfile = contained(
                directory, context / build.get("dockerfile", "Dockerfile")
            )
            if not context.is_dir() or not dockerfile.is_file():
                raise ImageSourceError(
                    f"{role}/{service}: missing Dockerfile or build context"
                )
            for child in context.rglob("*"):
                contained(directory, child)
            args = build.get("args") or {}
            if not isinstance(args, dict) or any(v is None for v in args.values()):
                raise ImageSourceError("build args must have explicit values")
            args = {str(k): str(v) for k, v in args.items()}
            recipes.append(
                ImageRecipe(
                    key=f"{role}/{service}",
                    role=role,
                    service=service,
                    context=context,
                    dockerfile=dockerfile,
                    alias=alias,
                    dependencies=dockerfile_dependencies(
                        dockerfile.read_text(encoding="utf-8"),
                        args,
                        target=build.get("target"),
                    ),
                    args=args,
                    target=build.get("target"),
                    platform=platform,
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
