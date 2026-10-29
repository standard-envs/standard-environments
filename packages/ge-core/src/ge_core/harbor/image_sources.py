"""Explicit, immutable source-build requirements for Harbor task bundles."""

from __future__ import annotations

import csv
import json
import math
import posixpath
import re
import shlex
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ge_core.task_tree import TaskPath

POLICY = "on_demand"
_FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.I)
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))")
_RESERVED = ("ge-", "ge_", "harbor-prebuilt:", "hb__")
_HEREDOC_WORD = re.compile(r"^\d*<<(-?)([^<]+)$")
_DIRECTIVE = re.compile(r"^#\s*(syntax|escape|check)\s*=\s*(.+?)\s*$", re.I)


def _raw_words(text: str) -> Iterator[str]:
    """Split Dockerfile words while retaining quotes and escapes."""
    start = 0
    quote = ""
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char.isspace():
            if start < index:
                yield text[start:index]
            start = index + 1
    if start < len(text):
        yield text[start:]


def _json_form(operands: list[str]) -> bool:
    if not operands or not operands[0].startswith("["):
        return False
    try:
        value = json.loads(" ".join(operands))
    except json.JSONDecodeError:
        return False
    if not isinstance(value, list):
        return False
    if not all(isinstance(item, str) for item in value):
        raise ImageSourceError("Dockerfile JSON arrays must contain only strings")
    return True


def _platform_key(platform: str) -> tuple[str, ...]:
    parts = platform.lower().split("/")
    if len(parts) >= 2:
        parts[1] = {"x86_64": "amd64", "aarch64": "arm64"}.get(parts[1], parts[1])
        if parts[1] == "arm64" and (len(parts) == 2 or parts[2] == "v8"):
            return tuple(parts[:2])
    return tuple(parts)


def _dockerfile_instructions(text: str) -> Iterator[str]:
    """Keep instruction continuations separate from literal heredoc bodies."""
    lines = iter(text.lstrip("\ufeff").splitlines())
    escape = "\\"
    directives = True
    seen_directives: set[str] = set()
    for line in lines:
        stripped = line.lstrip()
        directive = _DIRECTIVE.fullmatch(stripped) if directives else None
        if directive:
            key, value = directive[1].lower(), directive[2]
            if key in seen_directives:
                raise ImageSourceError(f"duplicate Dockerfile {key} directive")
            seen_directives.add(key)
            if key == "escape":
                escape = value
                if escape not in ("\\", "`"):
                    raise ImageSourceError("invalid Dockerfile escape directive")
            continue
        directives = False
        if not stripped or stripped.startswith("#"):
            continue
        line = stripped
        while line.rstrip().endswith(escape) and not line.rstrip().endswith(escape * 2):
            line = line.rstrip()[:-1]
            for continuation in lines:
                if continuation.strip() and not continuation.lstrip().startswith("#"):
                    line += continuation
                    break
            else:
                raise ImageSourceError("unterminated Dockerfile continuation")
        instruction = line.split(None, 1)
        body = instruction[1] if len(instruction) > 1 else ""
        command = instruction[0].upper()
        if command == "ONBUILD":
            nested = body.split(None, 1)
            if not nested:
                raise ImageSourceError("ONBUILD requires an instruction")
            command, body = nested[0].upper(), nested[1] if len(nested) > 1 else ""
        words = list(_raw_words(body))
        operands = list(words)
        while operands and operands[0].startswith("--"):
            operands.pop(0)
        if command in ("RUN", "COPY", "ADD") and not _json_form(operands):
            for word in words:
                match = _HEREDOC_WORD.fullmatch(word)
                if not match:
                    continue
                names = shlex.split(match[2])
                if len(names) != 1:
                    continue
                for content in lines:
                    if (content.lstrip("\t") if match[1] else content) == names[0]:
                        break
                else:
                    raise ImageSourceError("unterminated Dockerfile heredoc")
        yield line


def dockerfile_instructions(text: str) -> Iterator[str]:
    """Each Dockerfile instruction on one line; a heredoc body stays in its RUN."""
    return _dockerfile_instructions(text)


def _leading_flags(rest: str) -> list[str]:
    """Unquote leading RUN flags without parsing the following shell command."""
    flags: list[str] = []
    for raw in _raw_words(rest):
        if not raw.lstrip("\"'").startswith("--"):
            break
        tokens = shlex.split(raw)
        if len(tokens) != 1:
            raise ImageSourceError("invalid Dockerfile RUN flag")
        flags.append(tokens[0])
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


def contained[P: TaskPath](root: P, path: P) -> P:
    """*path* resolved, refused unless it lies under *root*."""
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
    for line in _dockerfile_instructions(text):
        instruction = line.strip().split(None, 1)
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


def dockerfile_frontend(text: str) -> str | None:
    """Return a leading syntax directive, excluding instructions/heredoc content."""
    frontend = None
    for line in text.lstrip("\ufeff").splitlines():
        directive = _DIRECTIVE.fullmatch(line.lstrip())
        if directive is None:
            break
        if directive[1].lower() == "syntax":
            if frontend is not None:
                raise ImageSourceError("duplicate Dockerfile syntax directive")
            frontend = directive[2]
    return frontend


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
    no_cache: bool = False
    frontend: str | None = None


@dataclass(frozen=True)
class ImageSources:
    """The images a task builds from source and the external ones it pulls."""

    recipes: tuple[ImageRecipe, ...]
    external_images: tuple[str, ...]
    image_services: dict[str, str] = field(default_factory=dict)
    image_service_platforms: dict[str, str] = field(default_factory=dict)
    task_root: TaskPath | None = None

    @property
    def base_images(self) -> tuple[str, ...]:
        dependencies = (
            dep
            for recipe in self.recipes
            for dep in recipe.dependencies
            if dep not in self.aliases
        )
        frontends = (recipe.frontend for recipe in self.recipes if recipe.frontend)
        # Frontends execute remotely and cannot come from ordinary local recipes.
        return tuple(dict.fromkeys((*dependencies, *frontends)))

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
        for key, alias in self.image_services.items():
            if key.startswith(role + "/") and alias in aliases:
                visit(aliases[alias])
        if role == "environment" and any(
            recipe.role != role for recipe in ordered.values()
        ):
            raise ImageSourceError("agent images cannot depend on verifier recipes")
        return tuple(ordered.values())


BUILD_ROLES = ("environment", "tests")


def _separate(verifier: Mapping[str, Any]) -> bool | None:
    """Whether a verifier table asks for its own environment, as Harbor's
    `_resolve_mode` reads it; None when the table leaves it unset."""
    mode = verifier.get("environment_mode")
    if mode is not None:
        return mode == "separate"
    return True if verifier.get("environment") is not None else None


def step_verifier_roles(raw: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """`(steps/<name>/tests, environment table)` for each step whose verifier runs
    separately, the table Harbor picks: the step's, the task verifier's, the task's."""
    from ge_core.harbor.task_instruction import declared_step_names, is_step_name

    verifier = raw.get("verifier") or {}
    task_separate = bool(_separate(verifier))
    declared = raw.get("steps")
    steps = {
        step.get("name"): step
        for step in (declared if isinstance(declared, list) else ())
        if isinstance(step, Mapping)
    }
    roles: list[tuple[str, dict[str, Any]]] = []
    for name in declared_step_names(raw):
        if not is_step_name(name):
            continue
        step_verifier = steps[name].get("verifier") or {}
        separate = _separate(step_verifier)
        if not (task_separate if separate is None else separate):
            continue
        config = (
            step_verifier.get("environment")
            or verifier.get("environment")
            or raw.get("environment")
            or {}
        )
        roles.append((f"steps/{name}/tests", config))
    return roles


@dataclass(frozen=True)
class ComposeBuild:
    """One compose `build:` service and the Dockerfile it builds."""

    role: str
    service: str
    dockerfile: str
    args: dict[str, str] = field(default_factory=dict)
    target: str | None = None


def compose_builds(compose: Mapping[str, str]) -> tuple[ComposeBuild, ...]:
    """Each `build:` service of `{role: compose text}` with its Dockerfile in the role;
    what cannot be read is left for `inspect_image_sources` to refuse."""
    builds: list[ComposeBuild] = []
    for role, text in compose.items():
        try:
            services = (yaml.safe_load(text) or {}).get("services") or {}
        except (yaml.YAMLError, AttributeError):
            continue
        for name, settings in services.items() if isinstance(services, dict) else ():
            build = settings.get("build") if isinstance(settings, dict) else None
            build = {"context": build} if isinstance(build, str) else build
            if not isinstance(build, dict):
                continue
            context = str(build.get("context", ".")).replace("${CONTEXT_DIR}", ".")
            path = posixpath.normpath(
                posixpath.join(
                    role, context, str(build.get("dockerfile", "Dockerfile"))
                )
            )
            # Review (#1263): list `args`, `dockerfile_inline` and
            # `additional_contexts` read as absent and a null arg as "None"; no catalog
            # build sets any `args` (0 of 3,748, 2026-10-28), and the strict collector
            # refuses list-form args too.
            args = build.get("args")
            target = build.get("target")
            if path.startswith(f"{role}/"):
                builds.append(
                    ComposeBuild(
                        role,
                        str(name),
                        path,
                        {
                            str(k): str(v).lower() if isinstance(v, bool) else str(v)
                            for k, v in (args if isinstance(args, dict) else {}).items()
                        },
                        target if isinstance(target, str) and target else None,
                    )
                )
    return tuple(builds)


def declared_build_files(compose: dict[str, str]) -> set[str]:
    """Bundle paths of the Dockerfiles each role builds, from `{role: compose text}`;
    what cannot be read is left for `inspect_image_sources` to refuse."""
    # Review (#1263): no aggregate read cap; catalog bundles name at most 2 build
    # Dockerfiles, 10,119 bytes together (2026-10-28), each under the per-file cap.
    paths = {f"{role}/Dockerfile" for role in BUILD_ROLES}
    return paths | {build.dockerfile for build in compose_builds(compose)}


def dockerfile_bases(
    text: str, args: Mapping[str, str] | None = None, target: str | None = None
) -> tuple[str, ...]:
    """Every `FROM` (an unused stage too, as before), then what the build also pulls
    (`COPY --from`, `--mount from=`, ARG-built `FROM`s) when the stages resolve."""
    try:
        lines = list(_dockerfile_instructions(text))
    except (ImageSourceError, ValueError):
        lines = text.splitlines()
    matches = [m for line in lines if (m := _FROM.match(line))]
    stages = {m[2].lower() for m in matches if m[2]}
    # Review (#1263): every FROM stays scanned, past a build `target` and beside a
    # partly interpolated base, and no `# syntax=` frontend is added; no catalog compose
    # build sets a target, has such a base or names a frontend (2026-10-28).
    scanned = [
        ref
        for m in matches
        if (ref := m[1]).lower() not in stages
        and ref.lower() != "scratch"
        and not ref.startswith("$")
    ]
    try:
        resolved = dockerfile_dependencies(text, dict(args or {}), target=target)
    except (ImageSourceError, ValueError):
        resolved = ()
    return tuple(dict.fromkeys((*scanned, *resolved)))


def inspect_image_sources(root: TaskPath) -> ImageSources | None:
    """The task's image sources, any parse failure raised as `ImageSourceError`."""
    try:
        return _inspect_image_sources(root)
    except ImageSourceError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError, yaml.YAMLError) as exc:
        raise ImageSourceError(f"invalid image source declaration: {exc}") from exc


def _inspect_image_sources(root: TaskPath) -> ImageSources | None:
    """Read task.toml and each role's Compose file into the task's image sources."""
    from ge_core.gcp_batch.egress import require_workload_image_names

    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    if image_policy(raw) != POLICY:
        return None
    recipes: list[ImageRecipe] = []
    image_services: dict[str, str] = {}
    image_service_platforms: dict[str, str] = {}
    verifier = raw.get("verifier") or {}
    # A step's verifier folder is a role only when it exists; else Harbor uses `tests/`.
    steps = [
        (role, c) for role, c in step_verifier_roles(raw) if (root / role).is_dir()
    ]
    for role, config in (
        ("environment", raw.get("environment") or {}),
        ("tests", verifier.get("environment") or {}),
        *steps,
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
            declared = "image" in settings or (
                service == "main" and "docker_image" in config
            )
            alias = (
                settings.get("image")
                if "image" in settings
                else (config.get("docker_image") if service == "main" else None)
            )
            if isinstance(alias, str):
                require_workload_image_names([alias])
            if declared and (
                not isinstance(alias, str)
                or not alias.strip()
                or "$" in alias
                or alias.startswith(_RESERVED)
            ):
                raise ImageSourceError(
                    f"reserved, empty, or unresolved source image alias: {alias!r}"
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
                    image_services[f"{role}/{service}"] = alias
                    if platform is not None:
                        image_service_platforms[f"{role}/{service}"] = platform
                continue
            if isinstance(build, str):
                build = {"context": build}
            allowed = {"context", "dockerfile", "args", "target", "no_cache"}
            if not isinstance(build, dict) or set(build) - allowed:
                raise ImageSourceError(
                    f"{role}/{service}: unsupported Compose build options"
                )
            no_cache = build.get("no_cache", False)
            if not isinstance(no_cache, bool):
                raise ImageSourceError("Compose no_cache must be a boolean")
            context_value = build.get("context", ".")
            if isinstance(context_value, str):
                context_value = context_value.replace("${CONTEXT_DIR}", ".")
            context = contained(directory, directory / context_value)
            dockerfile = contained(
                directory, context / build.get("dockerfile", "Dockerfile")
            )
            if not context.is_dir() or not dockerfile.is_file():
                raise ImageSourceError(
                    f"{role}/{service}: missing Dockerfile or build context"
                )
            for child in context.rglob("*"):
                contained(directory, child)
            args = build.get("args", {})
            if not isinstance(args, dict) or any(
                not isinstance(k, str)
                or not k
                or "=" in k
                or "\x00" in k
                or not isinstance(v, (str, int, float, bool))
                or (isinstance(v, str) and "\x00" in v)
                or (isinstance(v, float) and not math.isfinite(v))
                for k, v in args.items()
            ):
                raise ImageSourceError(
                    "build args must have explicit scalar values and string names"
                )
            args = {
                k: str(v).lower() if isinstance(v, bool) else str(v)
                for k, v in args.items()
            }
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
                    no_cache=no_cache,
                    frontend=dockerfile_frontend(
                        dockerfile.read_text(encoding="utf-8")
                    ),
                )
            )
    if not recipes:
        raise ImageSourceError("on_demand task has no packaged image recipes")
    aliases = [r.alias for r in recipes if r.alias]
    if len(set(aliases)) != len(aliases):
        raise ImageSourceError("multiple recipes produce the same image alias")
    result = ImageSources(
        tuple(recipes),
        tuple(
            dict.fromkeys(
                alias for alias in image_services.values() if alias not in aliases
            )
        ),
        image_services=image_services,
        image_service_platforms=image_service_platforms,
        task_root=root,
    )
    for key, alias in image_services.items():
        producer = result.aliases.get(alias)
        platform = image_service_platforms.get(key)
        if (
            producer
            and platform
            and (
                producer.platform is None
                or _platform_key(producer.platform) != _platform_key(platform)
            )
        ):
            raise ImageSourceError(
                f"{key}: platform {platform} conflicts with source alias {alias} "
                f"built for {producer.platform or 'an implicit platform'}"
            )
    for role in ("environment", "tests", *(role for role, _ in steps)):
        result.ordered(role)
    return result
