"""Explicit, immutable source-build requirements for Harbor task bundles."""

from __future__ import annotations

import csv
import io
import json
import math
import posixpath
import re
import shlex
import tomllib
from bisect import bisect_left
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path
from typing import Any

import yaml

from ge_cli_core.task_layout import IMAGE_POLICY_ON_DEMAND, step_verifier_separate
from ge_core.harbor.compose_networks import _CONTEXT_DIR, resolved_bounded_compose
from ge_core.task_tree import TaskPath

POLICY = IMAGE_POLICY_ON_DEMAND
EXECUTED_COMPOSE_FILE = "docker-compose.yaml"
_FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.I)
_LITERAL_PLATFORM = re.compile(r"[a-z0-9_.-]+(?:/[a-z0-9_.-]+){1,2}")
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))")
_ARG_REFERENCE = re.compile(
    r"\$(?:\{([A-Za-z_][A-Za-z_0-9_]*)|([A-Za-z_][A-Za-z_0-9]*))"
)
_RESERVED = ("ge-", "ge_", "harbor-prebuilt:", "hb__")
_HEREDOC_WORD = re.compile(r"^\d*<<(-?)([^<]+)$")
_DIRECTIVE = re.compile(r"^#\s*(syntax|escape|check)\s*=\s*(.+?)\s*$", re.I)

# Code rule 12 incident, 2026-11-20: Multi-step SWE's arquillian-java6-to-25 needs
# 214,304 units (2.2 s), its long RUN checks counted by both inspection and approval.
MAX_IMAGE_WORK = 262_144
MAX_IMAGE_REFS = 2_048
MAX_IMAGE_REF_BYTES = 8 * 1024
MAX_IMAGE_CANDIDATE_BYTES = 4 * 1024 * 1024


class ImageSourceError(ValueError):
    """A source bundle cannot be built without changing its declared behavior."""


class ImageReferenceBudgetError(ImageSourceError):
    """Image dependency analysis exceeded a bounded resource budget."""


class UnresolvedComposeBuildArgument(ImageSourceError):
    """A reachable image depends on a runtime-interpolated Compose argument."""


# Inventory and source validation share budget state and scanner helpers here.
# A size-only split would add compatibility plumbing without changing that policy.
@dataclass
class ImageWorkBudget:
    """Count task-wide dependency work before retaining its results."""

    work: int = 0
    candidate_bytes: int = 0

    def charge(self, count: int = 1) -> None:
        """Charge work before retaining results."""
        self.work += count
        if self.work > MAX_IMAGE_WORK:
            raise ImageReferenceBudgetError("image dependency work budget exceeded")

    def candidate(self, ref: str) -> None:
        """Charge a candidate's UTF-8 bytes."""
        if len(ref) > MAX_IMAGE_REF_BYTES:
            raise ImageReferenceBudgetError("image reference byte budget exceeded")
        self.candidate_size(len(ref.encode("utf-8")))

    def candidate_size(self, size: int) -> None:
        """Charge a projected reference before it is materialized."""
        self.charge()
        if size > MAX_IMAGE_REF_BYTES:
            raise ImageReferenceBudgetError("image reference byte budget exceeded")
        self.candidate_bytes += size
        if self.candidate_bytes > MAX_IMAGE_CANDIDATE_BYTES:
            raise ImageReferenceBudgetError("image candidate byte budget exceeded")


_ACTIVE_IMAGE_BUDGET: ContextVar[ImageWorkBudget | None] = ContextVar(
    "image_work_budget", default=None
)


@contextmanager
def image_work_budget(
    budget: ImageWorkBudget | None = None,
) -> Iterator[ImageWorkBudget]:
    """Share a budget across all analysis of one task."""
    current = _ACTIVE_IMAGE_BUDGET.get()
    if current is not None:
        yield current
        return
    budget = budget or ImageWorkBudget()
    token = _ACTIVE_IMAGE_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _ACTIVE_IMAGE_BUDGET.reset(token)


def _budget() -> ImageWorkBudget:
    """Return the current task budget or a standalone budget."""
    return _ACTIVE_IMAGE_BUDGET.get() or ImageWorkBudget()


def charge_image_candidate(ref: str) -> None:
    """Charge an image candidate to the current task budget."""
    _budget().candidate(ref)


def _local_build_context(context: str) -> str:
    """Resolve Harbor's task-directory placeholder without host environment."""
    return _CONTEXT_DIR.sub(".", context, count=1)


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


def _json_form(operands: list[str], budget: ImageWorkBudget | None = None) -> bool:
    """Recognize Dockerfile JSON form after bounding its structural tokens."""
    if not operands or not operands[0].startswith("["):
        return False
    budget = budget or _budget()
    text = " ".join(operands)
    quoted = escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted and char in "[{,:":
            budget.charge()
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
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


def _dockerfile_instructions(text: str, ends: list[int] | None = None) -> Iterator[str]:
    """Keep instruction continuations separate from literal heredoc bodies; *ends*
    gets each yielded instruction's last physical line (1-based)."""
    budget = _budget()
    consumed = 0

    def physical() -> Iterator[str]:
        """The text's lines, counted as the parser takes them."""
        nonlocal consumed
        for raw in io.StringIO(text.lstrip("\ufeff"), newline=None):
            consumed += 1
            yield raw.rstrip("\r\n")

    lines = physical()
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
        words = []
        for word in _raw_words(body):
            budget.charge()
            words.append(word)
        first_operand = 0
        while first_operand < len(words) and words[first_operand].startswith("--"):
            first_operand += 1
        operands = words[first_operand:]
        if command in ("RUN", "COPY", "ADD") and not _json_form(operands, budget):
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
        if ends is not None:
            ends.append(consumed)
        yield line


def with_stage_arg(text: str, name: str, source: str) -> str:
    """*text* with every stage defaulting *name* to build argument *source*; by ARG
    scoping, a value the recipe, a global ARG or a build argument gives *name* wins."""
    # A stage whose own default reads *name* (`ENV X=${X:-v}`) would take *source*'s
    # value; none of 275,571 recipes in 381 published bundles reads a tool proxy name.
    ends: list[int] = []
    after = set()
    for line in _dockerfile_instructions(text, ends):
        if _FROM.match(line):
            after.add(ends[-1])
    out = []
    for number, line in enumerate(io.StringIO(text.lstrip("\ufeff"), newline=None), 1):
        out.append(line if line.endswith("\n") else line + "\n")
        if number in after:
            out.append(f"ARG {source}\nARG {name}=${{{name}:-${source}}}\n")
    return "".join(out)


def dockerfile_instructions(text: str) -> Iterator[str]:
    """Each Dockerfile instruction on one line; a heredoc body stays in its RUN."""
    return _dockerfile_instructions(text)


def _leading_flags(rest: str) -> list[str]:
    """Unquote leading RUN flags without parsing the following shell command."""
    budget = _budget()
    flags: list[str] = []
    for raw in _raw_words(rest):
        if not raw.lstrip("\"'").startswith("--"):
            break
        budget.charge()
        tokens = shlex.split(raw)
        if len(tokens) != 1:
            raise ImageSourceError("invalid Dockerfile RUN flag")
        flags.append(tokens[0])
    return flags


def _mount_from_refs(value: str) -> list[str]:
    """Extract every ``from=`` target out of one ``--mount=...`` value."""
    # CSV parsing returns all fields at once; bound that allocation first.
    _budget().charge(value.count(",") + 1)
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


class _FromArgs:
    """Keep global ARG expressions in declaration order for lazy FROM expansion."""

    def __init__(
        self,
        args: Mapping[str, str],
        build_platform: str | None = None,
        target_platform: str | None = None,
    ) -> None:
        """Seed each automatic name independently, including explicit overrides."""
        self.args = args
        self.history: dict[str, list[tuple[int, str]]] = {}
        self.position = 0
        for prefix, platform in (
            ("BUILD", build_platform),
            ("TARGET", target_platform),
        ):
            os_name = arch = variant = None
            if platform and _LITERAL_PLATFORM.fullmatch(platform):
                os_name, _, rest = platform.partition("/")
                arch, _, variant = rest.partition("/")
            else:
                platform = None
            self._bind(prefix + "PLATFORM", platform)
            self._bind(prefix + "OS", os_name)
            self._bind(prefix + "ARCH", arch)
            self._bind(prefix + "VARIANT", variant)

    def _bind(self, key: str, default: str | None) -> None:
        """Record a new binding when a caller or the declaration supplies a value."""
        value = self.args.get(key, default)
        if value is not None:
            self.history.setdefault(key, []).append((self.position, value))
            self.position += 1

    def instructions(self, text: str) -> Iterator[str]:
        """Consume global declarations until the first FROM in the logical stream."""
        lines = _dockerfile_instructions(text)
        for line in lines:
            instruction = line.split(None, 1)
            command = instruction[0].upper()
            if command == "ARG":
                declarations = shlex.split(
                    instruction[1] if len(instruction) > 1 else ""
                )
                if len(declarations) != 1:
                    raise ImageSourceError("declare one ARG per instruction")
                key, separator, value = declarations[0].partition("=")
                self._bind(key.strip(), value.strip() if separator else None)
                continue
            yield line
            if command == "FROM":
                yield from lines
                return

    def _binding(self, key: str, scope: int) -> tuple[int, str] | None:
        """Find the last binding strictly before this expression."""
        entries = self.history.get(key)
        if not entries:
            return None
        index = bisect_left(entries, (scope, ""))
        return entries[index - 1] if index else None

    def resolve(self, template: str) -> str:
        """Expand a FROM lazily using earlier declared Dockerfile arguments."""
        budget = _budget()
        # Each nested frame sees strictly earlier declarations, even for ARG X=$X.
        frames = [(template, 0, self.position)]
        pieces: list[str] = []
        size = 0

        def emit(text: str, start: int, end: int) -> None:
            """Check the byte limit before retaining a result slice."""
            nonlocal size
            if end - start > MAX_IMAGE_REF_BYTES - size:
                raise ImageReferenceBudgetError("image reference byte budget exceeded")
            if budget.candidate_bytes + size + end - start > MAX_IMAGE_CANDIDATE_BYTES:
                raise ImageReferenceBudgetError("image candidate byte budget exceeded")
            piece = text[start:end]
            size += len(piece.encode("utf-8"))
            if size > MAX_IMAGE_REF_BYTES:
                raise ImageReferenceBudgetError("image reference byte budget exceeded")
            if budget.candidate_bytes + size > MAX_IMAGE_CANDIDATE_BYTES:
                raise ImageReferenceBudgetError("image candidate byte budget exceeded")
            pieces.append(piece)

        while frames:
            text, cursor, scope = frames[-1]
            variable = _VAR.search(text, cursor)
            if variable is None:
                emit(text, cursor, len(text))
                frames.pop()
                continue
            budget.charge()
            emit(text, cursor, variable.start())
            frames[-1] = (text, variable.end(), scope)
            key = variable[1] or variable[2]
            binding = self._binding(key, scope)
            if binding is None:
                emit(text, variable.start(), variable.end())
            elif key in self.args:
                # Compose-provided values are not expanded using the controller.
                emit(binding[1], 0, len(binding[1]))
            else:
                frames.append((binding[1], 0, binding[0]))
        budget.candidate_size(size)
        return "".join(pieces)

    def depends_on_arg(self, name: str, *, missing: frozenset[str] | None) -> bool:
        """Trace Dockerfile ARG defaults to dynamic or unset Compose arguments."""
        budget = _budget()
        pending = [(name, self.position)]
        visited: set[int] = set()
        while pending:
            key, scope = pending.pop()
            budget.charge()
            binding = self._binding(key, scope)
            if (
                missing is not None
                and key in missing
                and (binding is None or not binding[1] or "$" in binding[1])
            ):
                return True
            if binding is None or binding[0] in visited:
                continue
            position, value = binding
            visited.add(position)
            if key in self.args:
                if missing is None and "$" in value:
                    return True
                continue
            for variable in _ARG_REFERENCE.finditer(value):
                budget.charge()
                pending.append((variable[1] or variable[2], position))
        return False


def dockerfile_stage_platforms(
    text: str,
    args: Mapping[str, str] | None = None,
    *,
    build_platform: str | None = None,
    target_platform: str | None = None,
) -> list[tuple[int, str | None, str, str | None]]:
    """Return each FROM's index, alias, expanded source and optional platform."""
    return [
        (
            index,
            alias,
            source,
            raw if raw and _LITERAL_PLATFORM.fullmatch(raw) else None,
        )
        for index, alias, source, raw in _dockerfile_stages(
            text, args, build_platform, target_platform
        )
    ]


def _dockerfile_stages(
    text: str,
    args: Mapping[str, str] | None,
    build_platform: str | None,
    target_platform: str | None,
) -> list[tuple[int, str | None, str, str | None]]:
    """Keep an unresolved platform distinct from an omitted flag."""
    stages: list[tuple[int, str | None, str, str | None]] = []
    with image_work_budget() as budget:
        from_args = _FromArgs(args or {}, build_platform, target_platform)
        for line in from_args.instructions(text):
            match = _FROM.match(line)
            if not match:
                continue
            source, alias = match.groups()
            budget.candidate(source)
            if "$" in source:
                source = from_args.resolve(source)
            if alias:
                budget.candidate(alias)
            # The optional platform flag precedes the scanner's first capture.
            raw = line[: match.start(1)].partition("=")[2].strip() or None
            if raw:
                budget.candidate(raw)
                if "$" in raw:
                    raw = from_args.resolve(raw)
            stages.append((len(stages), alias, source, raw))
    return stages


def dockerfile_dependencies(
    text: str,
    args: dict[str, str],
    *,
    target: str | None = None,
    unset_args: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Analyze the reachable external images within the task budget."""
    with image_work_budget():
        return _dockerfile_dependencies(
            text, args, target=target, unset_args=unset_args
        )


def _dockerfile_dependencies(
    text: str,
    args: dict[str, str],
    *,
    target: str | None,
    unset_args: frozenset[str],
) -> tuple[str, ...]:
    """Collect bounded stage edges and walk the selected dependency graph."""
    from_args = _FromArgs(args)
    budget = _budget()
    stages: list[list[str]] = []
    names: dict[str, int] = {}
    for line in from_args.instructions(text):
        instruction = line.strip().split(None, 1)
        match = _FROM.match(line)
        if match:
            # Stage bases are resolved only if reachable from the selected stage.
            budget.candidate(match[1])
            stages.append([match[1]])
            if match[2]:
                budget.candidate(match[2])
                names[match[2].lower()] = len(stages) - 1
        elif instruction[0].upper() in ("COPY", "ADD") and stages:
            if len(instruction) == 1:
                raise ImageSourceError(f"{instruction[0]} requires operands")
            for raw_option in _raw_words(instruction[1]):
                budget.charge()
                options = shlex.split(raw_option)
                if len(options) != 1:
                    raise ImageSourceError("invalid Dockerfile COPY option")
                option = options[0]
                if not option.startswith("--"):
                    break
                if option.startswith("--from="):
                    ref = option.partition("=")[2]
                    budget.candidate(ref)
                    stages[-1].append(ref)
        elif instruction[0].upper() == "RUN" and stages:
            rest = instruction[1] if len(instruction) > 1 else ""
            for option in _leading_flags(rest):
                if option.startswith("--mount="):
                    for ref in _mount_from_refs(option[len("--mount=") :]):
                        budget.candidate(ref)
                        stages[-1].append(ref)
    if not stages:
        raise ImageSourceError("Dockerfile has no FROM stage")
    if target is not None and (not isinstance(target, str) or not target):
        raise ImageSourceError("Dockerfile target must be a nonempty string")
    if target is not None:
        budget.candidate(target)
    if target is not None and target.lower() not in names:
        raise ImageSourceError(f"unknown Dockerfile target: {target}")
    selected = names[target.lower()] if target else len(stages) - 1
    dependencies: dict[str, None] = {}
    visited: set[int] = set()
    visiting: set[int] = set()

    stack = [(selected, 0)]
    visiting.add(selected)
    while stack:
        index, position = stack[-1]
        if position == len(stages[index]):
            stack.pop()
            visiting.remove(index)
            visited.add(index)
            continue
        stack[-1] = (index, position + 1)
        ref = stages[index][position]
        interpolated = missing = False
        if position == 0:
            interpolated = any(
                from_args.depends_on_arg(variable[1] or variable[2], missing=None)
                for variable in _ARG_REFERENCE.finditer(ref)
            )
            missing = any(
                from_args.depends_on_arg(variable[1] or variable[2], missing=unset_args)
                for variable in _ARG_REFERENCE.finditer(ref)
            )
            ref = from_args.resolve(ref)
        if "$" in ref or not ref:
            if missing:
                raise UnresolvedComposeBuildArgument(
                    "reachable build image has no value or Dockerfile default "
                    "for a Compose build arg"
                )
            if interpolated:
                raise UnresolvedComposeBuildArgument(
                    "reachable build image uses an interpolated Compose build arg"
                )
            raise ImageSourceError(f"unresolved build image: {ref!r}")
        dependency = int(ref) if ref.isdigit() else names.get(ref.lower())
        if position == 0 and dependency is not None and dependency >= index:
            dependency = None
        if dependency is not None:
            if dependency >= len(stages):
                raise ImageSourceError(f"unknown Dockerfile stage: {ref}")
            if dependency in visiting:
                raise ImageSourceError("Dockerfile stage dependency cycle")
            if dependency not in visited:
                visiting.add(dependency)
                stack.append((dependency, 0))
        elif ref.lower() != "scratch":
            dependencies[ref] = None
    return tuple(dependencies)


def dockerfile_from_instructions(text: str) -> list[re.Match[str]]:
    """Read bounded FROM instructions, falling back to a line scan."""
    with image_work_budget() as budget:

        def scan(lines: Iterator[str]) -> list[re.Match[str]]:
            """Collect references and stage names before appending each match."""
            matches: list[re.Match[str]] = []
            for line in lines:
                match = _FROM.match(line)
                if match:
                    budget.candidate(match.group(1))
                    if match.group(2):
                        budget.candidate(match.group(2))
                    matches.append(match)
            return matches

        try:
            return scan(_dockerfile_instructions(text))
        except (ImageReferenceBudgetError, UnresolvedComposeBuildArgument):
            raise
        except (ImageSourceError, ValueError):
            return scan(iter(io.StringIO(text, newline=None)))


def dockerfile_bases(
    text: str, args: Mapping[str, str] | None = None, target: str | None = None
) -> tuple[str, ...]:
    """Collect literal FROMs and reachable external build dependencies."""
    with image_work_budget():
        matches = dockerfile_from_instructions(text)
        stages = {match.group(2).lower() for match in matches if match.group(2)}
        found: dict[str, None] = {}

        def add(ref: str) -> None:
            """Add one distinct external image under the result cap."""
            if ref not in found and len(found) >= MAX_IMAGE_REFS:
                raise ImageReferenceBudgetError("image reference count budget exceeded")
            found[ref] = None

        for match in matches:
            ref = match.group(1)
            if (
                ref.lower() not in stages
                and ref.lower() != "scratch"
                and not ref.startswith("$")
            ):
                add(ref)
        try:
            resolved = dockerfile_dependencies(text, dict(args or {}), target=target)
        except (ImageReferenceBudgetError, UnresolvedComposeBuildArgument):
            raise
        except (ImageSourceError, ValueError):
            resolved = ()
        for ref in resolved:
            add(ref)
        return tuple(found)


def dockerfile_frontend(text: str) -> str | None:
    """Return a leading syntax directive, excluding instructions/heredoc content."""
    frontend = None
    for line in io.StringIO(text.lstrip("\ufeff"), newline=None):
        line = line.rstrip("\r\n")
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
        """Order source recipes after their dependencies for one role."""
        aliases = self.aliases
        ordered: dict[str, ImageRecipe] = {}
        visiting: set[str] = set()

        def visit(recipe: ImageRecipe) -> None:
            """Walk recipe dependencies without growing the call stack."""
            if recipe.key in ordered:
                return
            stack = [(recipe, iter(recipe.dependencies))]
            visiting.add(recipe.key)
            while stack:
                current, dependencies = stack[-1]
                dep = next(dependencies, None)
                if dep is None:
                    stack.pop()
                    visiting.remove(current.key)
                    ordered[current.key] = current
                    continue
                child = aliases.get(dep)
                if child is None or child.key in ordered:
                    continue
                if child.key in visiting:
                    raise ImageSourceError(f"image dependency cycle at {child.key}")
                visiting.add(child.key)
                stack.append((child, iter(child.dependencies)))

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


def step_verifier_roles(raw: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """`(steps/<name>/tests, environment table)` for each step whose verifier runs
    separately, the table Harbor picks: the step's, the task verifier's, the task's."""
    from ge_cli_core.harbor.task_instruction import declared_step_names, is_step_name

    verifier = raw.get("verifier") or {}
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
        if not step_verifier_separate(verifier, step_verifier):
            continue
        config = (
            step_verifier.get("environment")
            or verifier.get("environment")
            or raw.get("environment")
            or {}
        )
        roles.append((f"steps/{name}/tests", config))
    return roles


def prebuilt_role_images(raw: Mapping[str, Any]) -> dict[str, str]:
    """Role images that Harbor pulls instead of building."""
    verifier = raw.get("verifier") or {}
    configs = (
        ("environment", raw.get("environment")),
        ("tests", verifier.get("environment")),
        *step_verifier_roles(raw),
    )
    return {
        role: image
        for role, config in configs
        if isinstance(config, dict)
        and isinstance((image := config.get("docker_image")), str)
        and image
    }


@dataclass(frozen=True, slots=True)
class DeclaredBuild:
    """A service's contained recipe and unexpanded build options."""

    role: str
    service: str
    path: str
    args: dict[str, str] | None
    target: Any
    unset_args: frozenset[str] = frozenset()

    @property
    def dockerfile(self) -> str:
        """Return the bundle-relative Dockerfile path."""
        return self.path


ComposeBuild = DeclaredBuild


def parse_compose(document: str | Mapping[str, Any]) -> Mapping[str, Any]:
    """Parse a Compose document once; malformed documents contribute no services."""
    if isinstance(document, str):
        try:
            document = resolved_bounded_compose(document, name="docker-compose.yaml")
        except ValueError:
            return {}
    return document if isinstance(document, Mapping) else {}


def declared_compose_builds(
    compose: Mapping[str, str | Mapping[str, Any]],
    *,
    skip_main_roles: frozenset[str] = frozenset(),
) -> list[DeclaredBuild]:
    """Compose build declarations with contained recipe paths and build options."""
    with image_work_budget():
        return _declared_compose_builds(compose, skip_main_roles=skip_main_roles)


def compose_builds(compose: Mapping[str, str]) -> tuple[DeclaredBuild, ...]:
    """Return contained Compose builds using the shared bounded parser."""
    return tuple(declared_compose_builds(compose))


def _declared_compose_builds(
    compose: Mapping[str, str | Mapping[str, Any]],
    *,
    skip_main_roles: frozenset[str],
) -> list[DeclaredBuild]:
    """Collect bounded build declarations and their explicit options."""
    declarations: list[DeclaredBuild] = []
    for role, document in compose.items():
        services = parse_compose(document).get("services") or {}
        items = services.items() if isinstance(services, dict) else ()
        # Shared validation refuses authored profiles and additional_contexts.
        for name, settings in items:
            if name == "main" and role in skip_main_roles:
                continue
            build = settings.get("build") if isinstance(settings, dict) else None
            build = {"context": build} if isinstance(build, str) else build
            if not isinstance(build, dict):
                continue
            _budget().charge()
            context = _local_build_context(str(build.get("context", ".")))
            path = posixpath.normpath(
                posixpath.join(
                    role, context, str(build.get("dockerfile", "Dockerfile"))
                )
            )
            if not path.startswith(f"{role}/"):
                continue
            args = build.get("args", {})
            if isinstance(args, (list, dict)):
                _budget().charge(len(args))
            if isinstance(args, list) and all(isinstance(item, str) for item in args):
                pairs = (item.partition("=") for item in args)
                args = {
                    key: value if separator else None for key, separator, value in pairs
                }
            unset_args: frozenset[str] = frozenset()
            if isinstance(args, dict) and all(
                isinstance(key, str)
                and (value is None or isinstance(value, (str, int, float, bool)))
                for key, value in args.items()
            ):
                unset_args = frozenset(
                    key for key, value in args.items() if value is None
                )
                args = {
                    key: str(value).lower() if isinstance(value, bool) else str(value)
                    for key, value in args.items()
                    if value is not None
                }
            else:
                args = None
            declarations.append(
                DeclaredBuild(role, name, path, args, build.get("target"), unset_args)
            )
    return declarations


def declared_build_files(
    compose: Mapping[str, str | Mapping[str, Any]],
    *,
    skip_main_roles: frozenset[str] = frozenset(),
    include_defaults: bool = True,
) -> set[str]:
    """Bundle paths of the Dockerfiles each role builds, from `{role: compose text}`;
    what cannot be read is left for `inspect_image_sources` to refuse."""
    paths = (
        {f"{role}/Dockerfile" for role in BUILD_ROLES} if include_defaults else set()
    )
    paths.update(
        build.path
        for build in declared_compose_builds(compose, skip_main_roles=skip_main_roles)
    )
    return paths


def inspect_image_sources(root: TaskPath) -> ImageSources | None:
    """The task's image sources, any parse failure raised as `ImageSourceError`."""
    try:
        with image_work_budget():
            return _inspect_image_sources(root)
    except ImageReferenceBudgetError:
        raise
    except ImageSourceError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError, yaml.YAMLError) as exc:
        raise ImageSourceError(f"invalid image source declaration: {exc}") from exc


def _require_team_platform(recipe: ImageRecipe, platform: str) -> None:
    """Check the selected output and its FROM ancestry, excluding COPY sources."""
    stages = _dockerfile_stages(
        recipe.dockerfile.read_text(encoding="utf-8"), recipe.args, platform, platform
    )
    names = {alias.lower(): i for i, alias, _, _ in stages if alias}
    index = names[recipe.target.lower()] if recipe.target else len(stages) - 1
    while True:
        _, _, source, declared = stages[index]
        if declared is not None and _platform_key(declared) != _platform_key(platform):
            raise ImageSourceError(f"hosted team output must use {platform}")
        parent = int(source) if source.isdigit() else names.get(source.lower())
        if parent is None or parent >= index:
            return
        index = parent


def inspect_team_sources(root: TaskPath) -> ImageSources:
    """Select the hosted contract's one environment recipe and independent verifier."""
    from ge_core.harbor.team_contract import TaskImageBuild

    build = TaskImageBuild()
    sources = inspect_image_sources(root)
    if sources is None:
        raise ImageSourceError("hosted team requires on_demand image sources")
    if step_verifier_roles(
        tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    ):
        raise ImageSourceError("hosted team does not support separate step verifiers")
    recipes = sources.ordered("environment")
    if (
        len(recipes) != 1
        or recipes[0].service != "main"
        or recipes[0].context != (root / build.context).resolve()
        or recipes[0].dockerfile != (root / build.dockerfile).resolve()
        or recipes[0].platform not in (None, build.platform)
        or any(key.startswith("environment/") for key in sources.image_services)
    ):
        raise ImageSourceError(
            "hosted team requires one linux/amd64 environment/Dockerfile"
        )
    _require_team_platform(recipes[0], build.platform)
    verifier = sources.ordered("tests")
    if any(r.role != "tests" for r in verifier) or (
        not any(r.service == "main" for r in verifier)
        and "tests/main" not in sources.image_services
    ):
        raise ImageSourceError("hosted team requires an independent verifier image")
    return replace(
        sources,
        recipes=(replace(recipes[0], platform=build.platform), *verifier),
    )


def executed_build_roles(
    root: TaskPath, raw: Mapping[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    """Roles Harbor runs as build contexts: `environment`, `tests` when separate,
    and existing `steps/<name>/tests` folders."""
    verifier = raw.get("verifier")
    verifier_map = verifier if isinstance(verifier, Mapping) else {}
    all_steps = step_verifier_roles(raw)
    # A step's verifier folder is a role only when it exists; else Harbor uses `tests/`.
    steps = [(role, c) for role, c in all_steps if (root / role).is_dir()]
    listed = raw.get("steps")
    step_envs: dict[str, Mapping[str, Any]] = {}
    for step in listed if isinstance(listed, list) else ():
        if not isinstance(step, Mapping) or not isinstance(step.get("name"), str):
            continue
        sv = step.get("verifier")
        se = sv.get("environment") if isinstance(sv, Mapping) else None
        if isinstance(se, Mapping):
            step_envs[f"steps/{step['name']}/tests"] = se
    tests_needed = (
        any(
            not (
                bool(step_envs.get(role, {}).get("docker_image"))
                or (
                    (root / role).is_dir()
                    and (
                        (root / role / "Dockerfile").is_file()
                        or (root / role / EXECUTED_COMPOSE_FILE).is_file()
                    )
                )
            )
            for role, _ in all_steps
        )
        if listed
        else step_verifier_separate(verifier_map, {})
    )
    env = raw.get("environment")
    verifier_env = verifier_map.get("environment")
    return [
        ("environment", dict(env) if isinstance(env, Mapping) else {}),
        *(
            [("tests", dict(verifier_env) if isinstance(verifier_env, Mapping) else {})]
            if tests_needed
            else []
        ),
        *steps,
    ]


def _inspect_image_sources(root: TaskPath) -> ImageSources | None:
    """Read task.toml and each role's Compose file into the task's image sources."""
    from ge_core.gcp_batch.egress import require_workload_image_names

    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    if image_policy(raw) != POLICY:
        return None
    recipes: list[ImageRecipe] = []
    image_services: dict[str, str] = {}
    image_service_platforms: dict[str, str] = {}
    roles = executed_build_roles(root, raw)
    for role, config in roles:
        directory = root / role
        if directory.is_symlink():
            raise ImageSourceError(f"{role}: build role directory cannot be a symlink")
        compose = contained(directory, directory / EXECUTED_COMPOSE_FILE)
        if (directory / "docker-compose.yml").exists():
            raise ImageSourceError(
                "use docker-compose.yaml, the Harbor-supported filename"
            )
        document = (
            resolved_bounded_compose(
                compose.read_text(encoding="utf-8"), name=compose.name
            )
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
                _budget().candidate(alias)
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
                context_value = _local_build_context(context_value)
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
            frontend = dockerfile_frontend(dockerfile.read_text(encoding="utf-8"))
            if frontend:
                _budget().candidate(frontend)
            _budget().charge()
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
                    frontend=frontend,
                )
            )
    if not recipes:
        raise ImageSourceError("on_demand task has no packaged image recipes")
    aliases = [r.alias for r in recipes if r.alias]
    alias_set = set(aliases)
    if len(alias_set) != len(aliases):
        raise ImageSourceError("multiple recipes produce the same image alias")
    external: dict[str, None] = {}
    for alias in image_services.values():
        if alias not in alias_set and alias not in external:
            if len(external) >= MAX_IMAGE_REFS:
                raise ImageReferenceBudgetError("image reference count budget exceeded")
            external[alias] = None
    final_refs = set(external)
    for recipe in recipes:
        for ref in chain(
            recipe.dependencies, (recipe.frontend,) if recipe.frontend else ()
        ):
            if ref not in alias_set and ref not in final_refs:
                if len(final_refs) >= MAX_IMAGE_REFS:
                    raise ImageReferenceBudgetError(
                        "image reference count budget exceeded"
                    )
                final_refs.add(ref)
    result = ImageSources(
        tuple(recipes),
        tuple(external),
        image_services=image_services,
        image_service_platforms=image_service_platforms,
        task_root=root,
    )
    producers = result.aliases
    for key, alias in image_services.items():
        producer = producers.get(alias)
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
    for role, _ in roles:
        result.ordered(role)
    return result
