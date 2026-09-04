"""Diff-aware enforcement for explicitly governed OKF sources."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from ge_okf.parser import OKFParser, ParserError


class ImpactConfigurationError(ValueError):
    """Raised when deterministic coverage metadata is unsafe or invalid."""


@dataclass(frozen=True)
class MissingConceptUpdate:
    """A changed source whose covering concepts were not changed."""

    source_path: str
    concept_paths: tuple[str, ...]


@dataclass(frozen=True)
class ImpactReport:
    """Result of comparing a repository diff with OKF coverage metadata."""

    base: str
    changed_paths: tuple[str, ...]
    changed_concepts: tuple[str, ...]
    unmapped_paths: tuple[str, ...]
    missing_updates: tuple[MissingConceptUpdate, ...]

    @property
    def is_current(self) -> bool:
        return not self.missing_updates


@dataclass(frozen=True)
class _CoverageRule:
    pattern: str
    concept_path: str


def _git_changed_paths(workspace_root: Path, base: str) -> tuple[str, ...]:
    merge_base = subprocess.run(
        ["git", "merge-base", base, "HEAD"],
        cwd=workspace_root,
        capture_output=True,
        check=False,
        text=True,
    )
    if merge_base.returncode != 0 or not merge_base.stdout.strip():
        message = merge_base.stderr.strip()
        raise ImpactConfigurationError(
            f"cannot find merge base for OKF impact against {base!r}: {message}"
        )
    result = subprocess.run(
        [
            "git",
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            merge_base.stdout.strip(),
            "--",
        ],
        cwd=workspace_root,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise ImpactConfigurationError(
            f"cannot compare OKF impact against {base!r}: {message}"
        )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=workspace_root,
        capture_output=True,
        check=True,
    )
    paths = {
        path
        for output in (result.stdout, untracked.stdout)
        for path in output.decode().split("\0")
        if path
    }
    return tuple(sorted(paths))


def _validate_pattern(pattern: str, concept_path: str) -> str:
    candidate = pattern.strip()
    parsed = urlparse(candidate)
    if (
        not candidate
        or parsed.scheme
        or candidate.startswith("/")
        or "\\" in candidate
        or ".." in PurePosixPath(candidate).parts
    ):
        raise ImpactConfigurationError(
            f"{concept_path} has invalid repository coverage pattern {pattern!r}"
        )
    return candidate


def _local_exact_path(value: str) -> str | None:
    candidate = value.strip()
    if not candidate or any(char.isspace() for char in candidate):
        return None
    parsed = urlparse(candidate)
    if parsed.scheme or candidate.startswith("/") or "\\" in candidate:
        return None
    path = PurePosixPath(candidate)
    if ".." in path.parts or any(char in candidate for char in "*?["):
        return None
    return candidate


def _coverage_rules(okf_root: Path, workspace_root: Path) -> tuple[_CoverageRule, ...]:
    try:
        documents = OKFParser(workspace_root).parse_directory(okf_root)
    except ParserError as exc:
        raise ImpactConfigurationError(str(exc)) from exc
    rules: set[_CoverageRule] = set()
    for document in documents:
        concept_path = document.relative_path
        frontmatter = document.frontmatter
        if frontmatter.resource:
            resource = _local_exact_path(frontmatter.resource)
            if resource:
                rules.add(_CoverageRule(resource, concept_path))
        for source in frontmatter.sources:
            value = source.resource if hasattr(source, "resource") else str(source)
            source_path = _local_exact_path(value)
            if source_path:
                rules.add(_CoverageRule(source_path, concept_path))
        for pattern in frontmatter.covers:
            rules.add(
                _CoverageRule(_validate_pattern(pattern, concept_path), concept_path)
            )
    return tuple(sorted(rules, key=lambda rule: (rule.pattern, rule.concept_path)))


def _matches(path: str, pattern: str) -> bool:
    return PurePosixPath(path).full_match(pattern)


def check_impact(
    okf_root: str | Path,
    *,
    base: str,
    workspace_root: str | Path | None = None,
) -> ImpactReport:
    """Compare changes since base with explicit OKF coverage metadata."""
    target = Path(okf_root).resolve()
    workspace = (
        Path(workspace_root).resolve() if workspace_root else target.parent.resolve()
    )
    if not target.is_dir():
        raise ImpactConfigurationError(f"OKF root is not a directory: {target}")
    try:
        okf_prefix = target.relative_to(workspace).as_posix().rstrip("/") + "/"
    except ValueError as exc:
        raise ImpactConfigurationError("OKF root must be inside the workspace") from exc

    changed = _git_changed_paths(workspace, base)
    changed_concepts = frozenset(
        path for path in changed if path.startswith(okf_prefix)
    )
    source_changes = tuple(path for path in changed if not path.startswith(okf_prefix))
    rules = _coverage_rules(target, workspace)

    missing: list[MissingConceptUpdate] = []
    unmapped: list[str] = []
    for source_path in source_changes:
        covering = tuple(
            sorted(
                {
                    rule.concept_path
                    for rule in rules
                    if _matches(source_path, rule.pattern)
                }
            )
        )
        if not covering:
            unmapped.append(source_path)
        elif changed_concepts.isdisjoint(covering):
            missing.append(MissingConceptUpdate(source_path, covering))

    return ImpactReport(
        base=base,
        changed_paths=changed,
        changed_concepts=tuple(sorted(changed_concepts)),
        unmapped_paths=tuple(unmapped),
        missing_updates=tuple(missing),
    )
