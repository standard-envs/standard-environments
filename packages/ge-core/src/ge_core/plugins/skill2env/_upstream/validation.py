# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: bound rewards and defer grading-copy checks for private creation.

"""Minimal must-have static checks for creator-authored Harbor tasks.

Static validation is intentionally thin: the Harbor Oracle/NOP acceptance run is
the authoritative quality gate. These checks only stop (a) material that must
never ship (Codex credentials, private source provenance) and (b) states that
would make the Harbor acceptance run itself meaningless (missing required files,
shell syntax errors, verifier material baked into the environment image).
Small imperfections in generated data are tolerated by design.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from harbor.models.task.config import VerifierEnvironmentMode
from harbor.models.task.verifier_mode import resolve_task_verifier_mode

from ge_core.harbor.image_sources import ImageSourceError, _dockerfile_instructions

from .axes import TaskAxes
from .models import ContractError, CreatorResult, SkillBundle
from .task_config import HarborTaskConfigError, validate_harbor_task_toml

REQUIRED_FILES = (
    "instruction.md",
    "task.toml",
    "environment/Dockerfile",
    "tests/rubric.md",
    "tests/Dockerfile",
    "tests/test.sh",
    "solution/solve.sh",
)
REQUIRED_DIRECTORIES = ("environment", "tests", "solution")
MIB_BYTES = 1024 * 1024
DEFAULT_MAX_TASK_SIZE_MIB = 128

# Public names that would corrupt grading or leak private creator state.
# Everything else (stray logs, extra helper dirs) is tolerated.
FORBIDDEN_PUBLIC_NAMES = {
    "creator-result.json",
    "reward.txt",
    "reward.json",
}


class PostCheckError(ContractError):
    """Static host refusal containing every failed task check."""

    def __init__(self, errors: Sequence[str]):
        """Retain all static check failures in one contract exception."""
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


@dataclass
class PostCheckReport:
    """Static task check outcome with named checks and accumulated refusals."""

    ok: bool
    checks: dict[str, bool] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize static check outcomes for private acceptance evidence."""
        return asdict(self)


class TaskPostChecker:
    """Check structure, shell syntax, Harbor schema validity, and privacy."""

    def check(
        self,
        task_dir: Path,
        *,
        expected_name: str,
        bundle: SkillBundle,
        creator_result: CreatorResult,
        axes: TaskAxes | None = None,
        check_grading_separation: bool = True,
    ) -> PostCheckReport:
        """Check required structure, scripts, Harbor configuration and public-task
        privacy."""
        del expected_name, creator_result, axes  # host authors task.toml itself
        task_dir = task_dir.resolve()
        report = PostCheckReport(ok=False)
        errors: list[str] = []

        self._check_structure(task_dir, errors)
        report.checks["structure"] = not errors
        if errors:
            report.errors = errors
            return report

        dockerfile = _read_text(task_dir / "environment" / "Dockerfile", errors)

        before = len(errors)
        self._check_task_toml(task_dir / "task.toml", errors)
        report.checks["task_toml"] = len(errors) == before

        before = len(errors)
        self._check_shell(task_dir / "tests" / "test.sh", errors)
        self._check_shell(task_dir / "solution" / "solve.sh", errors)
        report.checks["scripts"] = len(errors) == before

        before = len(errors)
        self._check_grader_startup(task_dir / "tests" / "Dockerfile", errors)
        report.checks["grader_startup"] = len(errors) == before

        before = len(errors)
        self._check_privacy(
            task_dir,
            dockerfile,
            bundle,
            errors,
            check_grading_separation=check_grading_separation,
        )
        report.checks["privacy"] = len(errors) == before

        report.errors = errors
        report.ok = not errors
        return report

    @staticmethod
    def _check_structure(task_dir: Path, errors: list[str]) -> None:
        """Refuse missing required files, private artifacts and nonrelocatable task
        links."""
        if not task_dir.is_dir():
            errors.append(f"task directory missing: {task_dir}")
            return
        for relative_name in REQUIRED_FILES:
            path = task_dir / relative_name
            if not path.is_file() or path.is_symlink():
                errors.append(f"required regular file missing: {relative_name}")
        if (task_dir / "rubric.md").exists():
            errors.append("root rubric.md is not allowed; use tests/rubric.md")
        for directory in REQUIRED_DIRECTORIES:
            path = task_dir / directory
            if not path.is_dir() or path.is_symlink():
                errors.append(f"required regular directory missing: {directory}")

        for root, directories, files in os.walk(task_dir, followlinks=False):
            root_path = Path(root)
            for name in directories + files:
                path = root_path / name
                relative = path.relative_to(task_dir)
                if path.name in FORBIDDEN_PUBLIC_NAMES:
                    errors.append(f"private/generated artifact is public: {relative}")
                if not path.is_symlink():
                    continue
                if Path(os.readlink(path)).is_absolute():
                    errors.append(
                        f"absolute task symlink cannot be relocated: {relative}"
                    )
                    continue
                try:
                    subtree = task_dir / relative.parts[0]
                    path.resolve(strict=True).relative_to(subtree)
                except (OSError, RuntimeError, ValueError):
                    errors.append(
                        f"symlink escapes its task subtree or is broken: {relative}"
                    )

    @staticmethod
    def _check_task_toml(path: Path, errors: list[str]) -> None:
        """Read and validate the host-authored Harbor task configuration."""
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"cannot read task.toml: {exc}")
            return
        try:
            config = validate_harbor_task_toml(text)
        except HarborTaskConfigError as exc:
            errors.append(str(exc))
            return
        if resolve_task_verifier_mode(config) != VerifierEnvironmentMode.SEPARATE:
            errors.append("Skill2Env requires a separate verifier environment")

    @staticmethod
    def _check_grader_startup(path: Path, errors: list[str]) -> None:
        """Keep grader recipes from replacing Harbor's container keepalive command."""
        text = _read_text(path, errors)
        try:
            for instruction in _dockerfile_instructions(text):
                parts = instruction.split(None, 1)
                if parts[0].upper() != "ENTRYPOINT":
                    continue
                try:
                    entrypoint = json.loads(parts[1]) if len(parts) > 1 else None
                except json.JSONDecodeError:
                    entrypoint = None
                if entrypoint != []:
                    errors.append(
                        "tests/Dockerfile cannot set a nonempty ENTRYPOINT; "
                        "Harbor keeps the grader alive, then executes /tests/test.sh"
                    )
        except ImageSourceError as exc:
            errors.append(f"invalid tests/Dockerfile: {exc}")

    @staticmethod
    def _check_shell(path: Path, errors: list[str]) -> None:
        """Run bounded Bash syntax checks without executing task scripts."""
        try:
            syntax = subprocess.run(
                ["bash", "-n", str(path)], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"cannot statically validate {path.name}: {exc}")
        else:
            if syntax.returncode != 0:
                errors.append(f"invalid Bash in {path.name}: {syntax.stderr.strip()}")

    @staticmethod
    def _check_privacy(
        task_dir: Path,
        dockerfile: str,
        bundle: SkillBundle,
        errors: list[str],
        *,
        check_grading_separation: bool = True,
    ) -> None:
        """Refuse privileged Docker inputs, credentials and leaked private source
        provenance."""
        for line in _dockerfile_logical_lines(dockerfile):
            if not re.match(r"^\s*(COPY|ADD)\b", line, re.I):
                continue
            if ".." in line:
                errors.append("Dockerfile COPY/ADD cannot use parent paths")

        if check_grading_separation:
            _check_grading_copies(task_dir, errors)

        private_patterns = [
            (token, re.compile(re.escape(token), re.I))
            for token in (bundle.source_path, bundle.digest)
            if token
        ]
        for path in task_dir.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(task_dir)
            if path.name.casefold() == "auth.json" or any(
                part.casefold() == ".codex" for part in relative.parts
            ):
                errors.append(f"task may contain Codex credentials: {relative}")
                continue
            # task.toml legitimately records the bundle digest in its metadata.
            if path.name != "task.toml":
                for token, pattern in private_patterns:
                    try:
                        matched = _text_file_matches(path, pattern, len(token))
                    except OSError as exc:
                        errors.append(f"cannot scan task privacy for {relative}: {exc}")
                        break
                    if matched:
                        errors.append(
                            f"task contains private source provenance: {relative}"
                        )
                        break


def _file_fingerprint(path: Path) -> tuple[int, bytes] | None:
    """Hash nonempty file bytes with fixed-size reads, independent of its filename."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(64 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return (size, digest.digest()) if size else None


def _check_grading_copies(task_dir: Path, errors: list[str]) -> None:
    """Refuse exact private grading copies inside the solver's environment context."""
    private: dict[tuple[int, bytes], set[Path]] = {}
    for directory in ("tests", "solution", "environment"):
        for path in (task_dir / directory).rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(task_dir)
            try:
                fingerprint = _file_fingerprint(path)
            except OSError as exc:
                errors.append(
                    f"cannot scan private grading copies for {relative}: {exc}"
                )
                continue
            if fingerprint is None:
                continue
            if directory == "environment":
                matches = private.get(fingerprint, set())
                if relative == Path("environment/Dockerfile"):
                    matches = matches - {Path("tests/Dockerfile")}
                if matches:
                    errors.append(
                        f"environment contains private grading file bytes: {relative}"
                    )
            elif not relative.is_relative_to(Path("tests/public")):
                private.setdefault(fingerprint, set()).add(relative)


def completed_task_size_bytes(task_dir: Path) -> int:
    """Sum regular-file sizes in a completed public task without following symlinks."""
    total = 0
    for root, _, files in os.walk(task_dir, followlinks=False):
        root_path = Path(root)
        for name in files:
            path = root_path / name
            if not path.is_symlink() and path.is_file():
                total += path.stat().st_size
    return total


def reward_passes(value: Any) -> bool:
    """True when every numeric reward leaf equals 1 (a full pass)."""
    leaves = list(_numeric_leaves(value))
    if not leaves:
        raise ValueError("reward contains no numeric values")
    return all(item == 1.0 for item in leaves)


def reward_mean(value: Any) -> float:
    """Mean over normalized numeric reward leaves."""
    leaves = list(_numeric_leaves(value))
    if not leaves:
        raise ValueError("reward contains no numeric values")
    return sum(leaves) / len(leaves)


def reward_max(value: Any) -> float:
    """Maximum numeric reward leaf; enforces the NOP ceiling per dimension."""
    leaves = list(_numeric_leaves(value))
    if not leaves:
        raise ValueError("reward contains no numeric values")
    return max(leaves)


def _numeric_leaves(value: Any) -> Iterable[float]:
    """Yield finite numeric leaves within the normalized reward interval."""
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("reward values must be finite")
        if not 0.0 <= value <= 1.0:
            raise ValueError("reward values must be in [0, 1]")
        yield float(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _numeric_leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _numeric_leaves(item)


def _read_text(path: Path, errors: list[str]) -> str:
    """Read required task text and append an actionable refusal on failure."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"cannot read {path.name}: {exc}")
        return ""


def _text_file_matches(path: Path, pattern: re.Pattern[str], token_length: int) -> bool:
    """Scan every file with bounded decoding and enough overlap for the literal
    token."""
    overlap = ""
    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        while chunk := handle.read(64 * 1024):
            value = overlap + chunk
            if pattern.search(value):
                return True
            overlap = value[-(token_length - 1) :] if token_length > 1 else ""
    return False


def _dockerfile_logical_lines(value: str) -> list[str]:
    """Join continued Dockerfile lines for privileged-input checks."""
    logical: list[str] = []
    current = ""
    for line in value.splitlines():
        stripped = line.rstrip()
        current += stripped[:-1] + " " if stripped.endswith("\\") else stripped
        if not stripped.endswith("\\"):
            logical.append(current)
            current = ""
    if current:
        logical.append(current)
    return logical
