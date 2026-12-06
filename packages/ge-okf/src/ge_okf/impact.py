"""Diff-aware enforcement for explicitly governed OKF sources."""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from ge_okf.attestations import (
    ATTESTATIONS_DIR,
    CONFIRMING,
    AttestationRecord,
    attest_stem,
    file_stem,
    load_attestations,
    parse_records,
)
from ge_okf.models import RETIRED_STATUSES
from ge_okf.parser import OKFParser, ParserError


def snapshot_scratch() -> Path:
    """Where a base revision's notes are unpacked for a comparison: `~/.cache/ge-okf`,
    never the OS temp folder. Each snapshot is removed when its check returns."""
    root = Path.home() / ".cache" / "ge-okf"
    root.mkdir(parents=True, exist_ok=True)
    return root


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
    required_unmapped_paths: tuple[str, ...] = ()
    excluded_paths: tuple[str, ...] = ()
    #: Notes the PR edits that a dependency-only record it adds also names.
    edited_dependency_only: tuple[str, ...] = ()

    @property
    def is_current(self) -> bool:
        """Whether every covered change updated a note and no new dependency-only
        record names a note the PR edits."""
        return (
            not self.missing_updates
            and not self.required_unmapped_paths
            and not self.edited_dependency_only
        )


@dataclass(frozen=True)
class _CoverageRule:
    pattern: str
    concept_path: str
    is_pattern: bool


@dataclass(frozen=True)
class _CoverageIndex:
    """Each live note's coverage rules, every note's path, and the retired notes."""

    rules: tuple[_CoverageRule, ...]
    concept_paths: frozenset[str]
    retired_paths: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CoveragePolicy:
    """Critical source patterns and explicit exemptions from mandatory mapping."""

    required: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()

    @classmethod
    def parse(cls, content: str, label: str) -> CoveragePolicy:
        try:
            value = json.loads(content)
        except ValueError as exc:
            raise ImpactConfigurationError(
                f"invalid OKF policy {label}: {exc}"
            ) from exc
        if (
            not isinstance(value, dict)
            or set(value) != {"version", "required", "exclusions"}
            or type(value["version"]) is not int
            or value["version"] != 1
        ):
            raise ImpactConfigurationError(
                f"{label}: expected policy version 1, required and exclusions"
            )
        required = _coverage_patterns(value["required"], label)
        if not required or not isinstance(value["exclusions"], list):
            raise ImpactConfigurationError(
                f"{label}: required must be nonempty and exclusions a list"
            )
        excluded: list[str] = []
        for entry in value["exclusions"]:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"pattern", "reason"}
                or not isinstance(entry["reason"], str)
                or not entry["reason"].strip()
            ):
                raise ImpactConfigurationError(
                    f"{label}: each exclusion requires a pattern and nonempty reason"
                )
            excluded.extend(_coverage_patterns([entry["pattern"]], label))
        for pattern in (*required, *excluded):
            _validate_pattern(pattern, label)
            if pattern == ".":
                raise ImpactConfigurationError(f"{label}: invalid coverage pattern '.'")
        return cls(required, tuple(excluded))


def _load_policy(
    path: Path, workspace: Path, revision: str
) -> tuple[CoveragePolicy, ...]:
    try:
        relative = path.resolve().relative_to(workspace).as_posix()
        current = CoveragePolicy.parse(path.read_text(encoding="utf-8"), relative)
    except (OSError, ValueError) as exc:
        raise ImpactConfigurationError(
            f"cannot load repository OKF policy {path}: {exc}"
        ) from exc
    previous = subprocess.run(
        ["git", "show", f"{revision}:{relative}"],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    if previous.returncode == 0:
        original = CoveragePolicy.parse(previous.stdout, relative)
        return current, original
    # A new policy has no merge-base blob; other Git failures must not erase protection.
    exists = subprocess.run(
        ["git", "ls-tree", revision, "--", relative],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    if exists.returncode or exists.stdout.strip():
        raise ImpactConfigurationError(
            f"cannot read merge-base policy {relative}: {previous.stderr.strip()}"
        )
    return (current,)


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


def _tree_entries(output: bytes) -> tuple[tuple[str, str], ...]:
    """The (path, object id) of each entry a `git ls-tree -r -z` listing names."""
    entries = []
    for line in _decode_git_paths(output):
        meta, _, path = line.partition("\t")
        entries.append((path, meta.rsplit(" ", 1)[-1]))
    return tuple(entries)


def _read_blobs(workspace_root: Path, object_ids: Iterable[str]) -> dict[str, bytes]:
    """Read every blob of *object_ids* through one `git cat-file`, leaving out an
    object the store reports missing; a git process that fails raises its error."""
    request = "".join(f"{object_id}\n" for object_id in object_ids).encode()
    if not request:
        return {}
    result = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=workspace_root,
        input=request,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip()
        raise ImpactConfigurationError(f"cannot read merge-base OKF files: {message}")
    blobs: dict[str, bytes] = {}
    output, offset = result.stdout, 0
    while offset < len(output):
        end = output.index(b"\n", offset)
        header = output[offset:end].split(b" ")
        offset = end + 1
        # "<oid> <type> <size>" precedes its content; "<oid> missing" carries none.
        if len(header) == 3:
            size = int(header[2])
            if header[1] == b"blob":
                blobs[header[0].decode()] = output[offset : offset + size]
            offset += size + 1
    return blobs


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
    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        raise ImpactConfigurationError(
            f"{concept_path} has invalid coverage pattern {pattern!r}"
        ) from exc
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


def _local_exact_path(value: str, concept_path: str) -> str | None:
    candidate = value.strip().split("#", 1)[0]
    if not candidate:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        raise ImpactConfigurationError(
            f"{concept_path} has invalid exact coverage reference {value!r}"
        ) from exc
    if parsed.scheme or candidate.startswith("/") or "\\" in candidate:
        return None
    path = PurePosixPath(candidate)
    if ".." in path.parts:
        return None
    return path.as_posix()


def _coverage_patterns(value: object, concept_path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ImpactConfigurationError(
            f"{concept_path} field 'covers' must be a list of non-empty strings"
        )
    return tuple(item.strip() for item in value)


def _coverage_index(okf_root: Path, workspace_root: Path) -> _CoverageIndex:
    """Validate every note's coverage and keep the rules of the notes not retired."""
    try:
        documents = OKFParser(workspace_root).parse_directory(okf_root)
    except ParserError as exc:
        raise ImpactConfigurationError(str(exc)) from exc
    rules: set[_CoverageRule] = set()
    retired: set[str] = set()
    for document in documents:
        concept_path = document.relative_path
        frontmatter = document.frontmatter
        note_rules: set[_CoverageRule] = set()
        if frontmatter.resource:
            resource = _local_exact_path(frontmatter.resource, concept_path)
            if resource:
                note_rules.add(_CoverageRule(resource, concept_path, False))
        for source in frontmatter.sources:
            value = source.resource if hasattr(source, "resource") else str(source)
            source_path = _local_exact_path(value, concept_path)
            if source_path:
                note_rules.add(_CoverageRule(source_path, concept_path, False))
        for pattern in _coverage_patterns(frontmatter.covers, concept_path):
            note_rules.add(
                _CoverageRule(
                    _validate_pattern(pattern, concept_path), concept_path, True
                )
            )
        # A tombstone records code that once was; live code it names owes it nothing.
        if frontmatter.status in RETIRED_STATUSES:
            retired.add(concept_path)
        else:
            rules |= note_rules
    return _CoverageIndex(
        rules=tuple(
            sorted(
                rules,
                key=lambda rule: (rule.pattern, rule.concept_path, rule.is_pattern),
            )
        ),
        concept_paths=frozenset(document.relative_path for document in documents),
        retired_paths=frozenset(retired),
    )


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


def _rule_matches(path: str, rule: _CoverageRule) -> bool:
    return _matches(path, rule.pattern) if rule.is_pattern else path == rule.pattern


def _coverage_rules_at_revision(
    workspace_root: Path,
    okf_relative: Path,
    revision: str,
) -> _CoverageIndex:
    """Load coverage metadata from the merge-base tree."""
    pathspec = okf_relative.as_posix()
    command = ["git", "ls-tree", "-r", "-z", revision, "--"]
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

    markdown = tuple(
        entry for entry in _tree_entries(listed.stdout) if entry[0].endswith(".md")
    )
    blobs = _read_blobs(workspace_root, (object_id for _, object_id in markdown))
    with tempfile.TemporaryDirectory(
        prefix="ge-okf-impact-", dir=snapshot_scratch()
    ) as temp_dir:
        snapshot_root = Path(temp_dir)
        for repo_path, object_id in markdown:
            content = blobs.get(object_id)
            if content is None:
                raise ImpactConfigurationError(
                    f"cannot read {repo_path!r} at {revision!r}: object not found"
                )
            destination = snapshot_root / repo_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        snapshot_okf = snapshot_root / okf_relative
        snapshot_okf.mkdir(parents=True, exist_ok=True)
        return _coverage_index(snapshot_okf, snapshot_root)


def _record_key(record: AttestationRecord) -> tuple[object, ...]:
    """What makes a record the same stamp when it is read from two revisions."""
    return (
        record.note,
        record.by,
        record.at,
        record.kind,
        record.status,
        record.method,
    )


def _base_records(
    workspace_root: Path, merge_base: str, folder: str
) -> set[tuple[object, ...]]:
    """Every stamp the attestation files held at the merge base, so a copied or
    renamed file brings no old record in as new."""
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "-z", merge_base, "--", f"{folder}/"],
        cwd=workspace_root,
        capture_output=True,
        check=False,
    )
    if listed.returncode != 0:
        message = listed.stderr.decode(errors="replace").strip()
        raise ImpactConfigurationError(
            f"cannot read attestations at {merge_base!r}: {message}"
        )
    files = [
        entry for entry in _tree_entries(listed.stdout) if entry[0].endswith(".yaml")
    ]
    blobs = _read_blobs(workspace_root, (object_id for _, object_id in files))
    keys: set[tuple[object, ...]] = set()
    for repo_path, object_id in files:
        if object_id in blobs:
            text = blobs[object_id].decode(errors="replace")
            held, _ = parse_records(text, repo_path)
            keys.update(_record_key(old) for old in held)
    return keys


def _branch_name(ref: str) -> str:
    """The branch a local or remote-tracking ref names."""
    name = ref.removeprefix("refs/heads/")
    return name if name != ref else ref.split("/", 3)[-1]


def _other_branch_records(
    workspace_root: Path, files: frozenset[str]
) -> set[tuple[Path, tuple[object, ...]]]:
    """Records another branch here holds in a changed file `ge-okf attest` named for
    it: that branch's stamps, carried by a branch stacked on it, keyed by file."""
    listed = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname) %(objectname) %(upstream)"],
        cwd=workspace_root,
        capture_output=True,
        check=False,
        text=True,
    )
    rows = [line.split(" ") for line in listed.stdout.splitlines()]
    branch = subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"],
        cwd=workspace_root,
        capture_output=True,
        check=False,
        text=True,
    ).stdout.strip()
    head = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "HEAD"],
        cwd=workspace_root,
        capture_output=True,
        check=False,
        text=True,
    ).stdout.strip()
    # Detached (as the pre-push gate's tree is), the local branches at HEAD are its own.
    mine = [
        row
        for row in rows
        if row[0] == branch
        or (not branch and row[0].startswith("refs/heads/") and row[1] == head)
    ]
    # A renamed branch, a PR carried on under another local name, or a branch still
    # tracking the one it was cut from tracks that name, so its file stays judged.
    own = {
        attest_stem(_branch_name(ref))
        for row in mine
        for ref in (row[0], *row[2:])
        if ref
    }
    if not own:
        return set()
    # Only refs present here count: a parent ref this clone lacks keeps its file judged.
    refs: dict[str, list[str]] = {}
    for row in rows:
        if row[0].startswith(("refs/heads/", "refs/remotes/")):
            refs.setdefault(attest_stem(_branch_name(row[0])), []).append(row[0])
    held: set[tuple[Path, tuple[object, ...]]] = set()
    for path in sorted(files):
        stem = file_stem(PurePosixPath(path).name)
        if stem is None or stem in own:
            continue
        for ref in refs.get(stem, ()):
            shown = subprocess.run(
                ["git", "show", f"{ref}:{path}"],
                cwd=workspace_root,
                capture_output=True,
                check=False,
            )
            if shown.returncode != 0:
                continue
            # Only the records that branch holds: one this PR added there stays judged.
            records, _ = parse_records(shown.stdout.decode(errors="replace"), path)
            resolved = (workspace_root / path).resolve()
            held.update((resolved, _record_key(record)) for record in records)
    return held


def check_impact(
    okf_root: str | Path,
    *,
    base: str,
    workspace_root: str | Path | None = None,
    policy: str | Path | None = None,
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
    merge_base = _git_merge_base(workspace, base)
    coverage_policies = (
        _load_policy(workspace / policy, workspace, merge_base)
        if policy is not None
        else ()
    )
    changed = _git_changed_paths(workspace, merge_base, base)
    current_coverage = _coverage_index(target, workspace)
    base_coverage = _coverage_rules_at_revision(workspace, okf_relative, merge_base)
    known_concepts = current_coverage.concept_paths | base_coverage.concept_paths
    folder = (okf_relative / ATTESTATIONS_DIR).as_posix()
    attestation_files = frozenset(
        path
        for path in changed
        if path.startswith(f"{folder}/") and path.endswith(".yaml")
    )
    # A note a record the PR adds names counts as updated, as an edit to it does.
    changed_files = {(workspace / path).resolve() for path in attestation_files}
    held = _base_records(workspace, merge_base, folder) if changed_files else set()
    added = [
        record
        for record in load_attestations(target)[0]
        if (target.parent / record.source_file).resolve() in changed_files
        and _record_key(record) not in held
    ]
    attested = frozenset(
        record.note
        for record in added
        if record.kind == "dependency-only" or record.status in CONFIRMING
    )
    # A dependency-only record is for a note named only through what it depends on.
    # Review finding shown invalid: a deleted or whitespace-edited note is in `changed`,
    # so removing the record clears this failure; a deleted note's covered sources still
    # need their coverage re-homed, as they did before this rule.
    edited = [
        record
        for record in added
        if record.kind == "dependency-only" and record.note in changed
    ]
    # Another branch's stamps stay its claim, yet count above as updates (STA-369).
    theirs = _other_branch_records(workspace, attestation_files) if edited else set()
    edited_dependency_only = tuple(
        sorted(
            {
                record.note
                for record in edited
                if ((target.parent / record.source_file).resolve(), _record_key(record))
                not in theirs
            }
        )
    )
    changed_concepts = frozenset(path for path in changed if path in known_concepts) | (
        attested & known_concepts
    )
    rules = current_coverage.rules
    base_rules = base_coverage.rules
    all_rules = rules + base_rules
    source_changes = tuple(
        path
        for path in changed
        if path not in attestation_files
        and (
            path not in known_concepts
            or any(_rule_matches(path, rule) for rule in all_rules)
        )
    )

    missing: list[MissingConceptUpdate] = []
    unmapped: list[str] = []
    for source_path in source_changes:
        covering = tuple(
            sorted(
                {
                    rule.concept_path
                    for rule in rules
                    if _rule_matches(source_path, rule)
                }
            )
        )
        base_covering = tuple(
            sorted(
                {
                    rule.concept_path
                    for rule in base_rules
                    if _rule_matches(source_path, rule)
                }
            )
        )
        dropped = set(base_covering) - set(covering)
        added_covering = tuple(sorted(set(covering) - set(base_covering)))
        exists = os.path.lexists(workspace / source_path)
        # A deleted file (lexists: a dangling symlink still exists) leaves `covers:`
        # with its notes, which must change with it; it then needs no mapping.
        if dropped and not exists and set(base_covering) <= set(changed_concepts):
            continue
        # A note this diff retired was edited by that diff, which meets its old claim.
        retired_here = dropped & current_coverage.retired_paths & changed_concepts
        if retired_here and not exists:
            # Retiring drops coverage: a deleted file still owes every unchanged note.
            stale = tuple(sorted(set(base_covering) - changed_concepts))
            missing.append(MissingConceptUpdate(source_path, stale))
            continue
        removed_covering = tuple(sorted(dropped - retired_here))
        coverage_rehomed = bool(
            removed_covering
            and added_covering
            and not changed_concepts.isdisjoint(added_covering)
        )
        if removed_covering and not coverage_rehomed:
            missing.append(MissingConceptUpdate(source_path, removed_covering))
        elif not covering:
            unmapped.append(source_path)
        elif changed_concepts.isdisjoint(covering) and not retired_here:
            missing.append(MissingConceptUpdate(source_path, covering))

    required_unmapped = tuple(
        path
        for path in unmapped
        if any(
            any(_matches(path, pattern) for pattern in policy.required)
            and not any(_matches(path, pattern) for pattern in policy.exclusions)
            for policy in coverage_policies
        )
    )
    excluded = tuple(
        path
        for path in unmapped
        if path not in required_unmapped
        and any(
            _matches(path, pattern)
            for policy in coverage_policies
            for pattern in policy.exclusions
        )
    )

    return ImpactReport(
        base=base,
        changed_paths=changed,
        changed_concepts=tuple(sorted(changed_concepts)),
        unmapped_paths=tuple(unmapped),
        missing_updates=tuple(missing),
        required_unmapped_paths=required_unmapped,
        excluded_paths=excluded,
        edited_dependency_only=edited_dependency_only,
    )
