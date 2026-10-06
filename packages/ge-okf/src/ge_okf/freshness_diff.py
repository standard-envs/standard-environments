"""Compare freshness with merge-base evidence without executing historical code."""

from __future__ import annotations

import html
import io
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from ge_okf.freshness import check_freshness
from ge_okf.impact import (
    ImpactConfigurationError,
    _git_merge_base,
    snapshot_scratch,
)
from ge_okf.models import FreshnessReport, StalenessItem
from ge_okf.validator import find_repo_root


def _identity(item: StalenessItem) -> tuple[str, ...]:
    return (
        item.concept_id,
        item.rule_id,
        item.reason.value,
        *(
            str(item.details.get(key, ""))
            for key in ("resource", "target", "upstream_stale_id", "relation")
        ),
    )


@dataclass(frozen=True)
class FreshnessComparison:
    """Retain both full reports and distinct introduced/resolved findings."""

    base: str
    merge_base: str
    baseline: FreshnessReport
    current: FreshnessReport
    introduced: tuple[StalenessItem, ...]
    resolved: tuple[StalenessItem, ...]

    @property
    def is_current(self) -> bool:
        return self.current.is_fresh and not self.introduced

    def as_json_dict(self) -> dict[str, object]:
        return {
            "base": self.base,
            "merge_base": self.merge_base,
            "baseline": self.baseline.model_dump(mode="json"),
            "current": self.current.model_dump(mode="json"),
            "introduced": [item.model_dump(mode="json") for item in self.introduced],
            "resolved": [item.model_dump(mode="json") for item in self.resolved],
            "is_current": self.is_current,
        }

    def markdown(self) -> str:
        lines = [
            "## OKF freshness comparison",
            "",
            f"Verdict: {'PASS' if self.is_current else 'FAIL'}. "
            f"{len(self.introduced)} introduced; {len(self.resolved)} resolved.",
            "Existing warnings remain visible below. "
            f"Reference time: {self.current.reference_time}.",
            "",
        ]
        introduced = {_identity(item) for item in self.introduced}
        for item in self.current.items:
            if item.severity == "INFO":
                continue
            disposition = "new" if _identity(item) in introduced else "existing"
            # Escape HTML in repository prose before rendering CI summaries.
            text = html.escape(
                f"{item.concept_id}: {item.reason.value} ({disposition}) "
                f"— {item.message}"
            )
            lines.append(f"- {text.replace(chr(10), ' ')}")
        return "\n".join(lines) + "\n"


def _snapshot(workspace: Path, revision: str, destination: Path) -> None:
    result = subprocess.run(
        ["git", "archive", "--format=tar", revision],
        cwd=workspace,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ImpactConfigurationError(
            f"cannot read freshness baseline {revision}: "
            f"{result.stderr.decode(errors='replace')}"
        )
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for member in archive:
            if not member.isfile():
                continue
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ImpactConfigurationError(f"unsafe baseline path: {member.name}")
            content = archive.extractfile(member)
            if content is not None:
                target = destination / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.read())


def compare_freshness(
    path: str | Path,
    *,
    base: str,
    workspace_root: str | Path | None = None,
    as_of: datetime | str | None = None,
    check_git: bool = True,
    strict: bool = False,
    warn_days: int = 14,
    external_roots: Sequence[str | Path] | None = None,
) -> FreshnessComparison:
    target = Path(path).resolve()
    workspace = (
        Path(workspace_root).resolve() if workspace_root else find_repo_root(target)
    )
    relative = target.relative_to(workspace)
    revision = _git_merge_base(workspace, base)
    reference_time = as_of if as_of is not None else datetime.now(UTC)
    current = check_freshness(
        target,
        as_of=reference_time,
        workspace_root=workspace,
        check_git=check_git,
        strict=strict,
        warn_days=warn_days,
        external_roots=external_roots,
    )
    with tempfile.TemporaryDirectory(
        prefix="ge-okf-freshness-", dir=snapshot_scratch()
    ) as directory:
        snapshot = Path(directory)
        _snapshot(workspace, revision, snapshot)
        (snapshot / relative).mkdir(parents=True, exist_ok=True)
        baseline = check_freshness(
            snapshot / relative,
            as_of=reference_time,
            workspace_root=snapshot,
            check_git=check_git,
            strict=strict,
            warn_days=warn_days,
            external_roots=external_roots,
            history_root=workspace,
            source_revision=revision,
        )
    before = {
        _identity(item): item for item in baseline.items if item.severity != "INFO"
    }
    after = {_identity(item): item for item in current.items if item.severity != "INFO"}
    return FreshnessComparison(
        base,
        revision,
        baseline,
        current,
        tuple(after[key] for key in sorted(after.keys() - before.keys())),
        tuple(before[key] for key in sorted(before.keys() - after.keys())),
    )
