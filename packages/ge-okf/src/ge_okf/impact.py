"""Diff-aware enforcement for explicitly governed OKF sources."""

from __future__ import annotations

import fnmatch
import subprocess
import tempfile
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


def _git_merge_base(workspace_root: Path, base: str) -> str:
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
    return merge_base.stdout.strip()


def _decode_git_paths(output: bytes) -> tuple[str, ...]:
    """Decode NUL-delimited Git paths without rejecting filesystem bytes."""
    return tuple(
        path for path in output.decode(errors="surrogateescape").split("\0") if path
    )


def _git_changed_paths(
    workspace_root: Path, merge_base: str, display_base: str
) -> tuple[str, ...]:
    result = subprocess.run(
        [
            "git",
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            merge_base,
            "--",
        ],
        cwd=workspace_root,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise ImpactConfigurationError(
            f"cannot compare OKF impact against {display_base!r}: {message}"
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
        for path in _decode_git_paths(output)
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
    path_parts = PurePosixPath(path).parts
    pattern_parts = PurePosixPath(pattern).parts
    reachable = [False] * (len(path_parts) + 1)
    reachable[0] = True

    for part in pattern_parts:
        following = [False] * (len(path_parts) + 1)
        if part == "**":
            can_reach = False
            for index in range(len(path_parts) + 1):
                can_reach = can_reach or reachable[index]
                following[index] = can_reach
        else:
            for index, path_part in enumerate(path_parts):
                if reachable[index] and fnmatch.fnmatchcase(path_part, part):
                    following[index + 1] = True
        reachable = following

    return reachable[-1]


def _coverage_rules_at_revision(
    workspace_root: Path,
    okf_relative: Path,
    revision: str,
) -> tuple[_CoverageRule, ...]:
    """Load coverage metadata from the merge-base tree."""
    pathspec = okf_relative.as_posix()
    command = ["git", "ls-tree", "-r", "--name-only", "-z", revision, "--"]
    if pathspec != ".":
        command.append(pathspec)
    listed = subprocess.run(
        command,
        cwd=workspace_root,
        capture_output=True,
        check=False,
    )
    if listed.returncode != 0:
        message = listed.stderr.decode(errors="replace").strip()
        raise ImpactConfigurationError(
            f"cannot read OKF coverage at {revision!r}: {message}"
        )

    markdown_paths = tuple(
        path for path in _decode_git_paths(listed.stdout) if path.endswith(".md")
    )
    with tempfile.TemporaryDirectory(prefix="ge-okf-impact-") as temp_dir:
        snapshot_root = Path(temp_dir)
        for repo_path in markdown_paths:
            content = subprocess.run(
                ["git", "show", f"{revision}:{repo_path}"],
                cwd=workspace_root,
                capture_output=True,
                check=False,
            )
            if content.returncode != 0:
                message = content.stderr.decode(errors="replace").strip()
                raise ImpactConfigurationError(
                    f"cannot read {repo_path!r} at {revision!r}: {message}"
                )
            destination = snapshot_root / repo_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content.stdout)
        snapshot_okf = snapshot_root / okf_relative
        snapshot_okf.mkdir(parents=True, exist_ok=True)
        return _coverage_rules(snapshot_okf, snapshot_root)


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
        okf_relative = target.relative_to(workspace)
    except ValueError as exc:
        raise ImpactConfigurationError("OKF root must be inside the workspace") from exc
    okf_prefix = (
        "" if okf_relative == Path(".") else okf_relative.as_posix().rstrip("/") + "/"
    )

    merge_base = _git_merge_base(workspace, base)
    changed = _git_changed_paths(workspace, merge_base, base)
    changed_concepts = frozenset(
        path for path in changed if path.startswith(okf_prefix)
    )
    source_changes = tuple(path for path in changed if not path.startswith(okf_prefix))
    rules = _coverage_rules(target, workspace)
    base_rules = _coverage_rules_at_revision(workspace, okf_relative, merge_base)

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
        base_covering = tuple(
            sorted(
                {
                    rule.concept_path
                    for rule in base_rules
                    if _matches(source_path, rule.pattern)
                }
            )
        )
        removed_covering = tuple(sorted(set(base_covering) - set(covering)))
        if removed_covering:
            missing.append(MissingConceptUpdate(source_path, removed_covering))
        elif not covering:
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
