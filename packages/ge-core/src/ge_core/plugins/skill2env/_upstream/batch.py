# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: verify retained completion receipts before resuming tasks.

"""Batch orchestration for monitored skill generation runs."""

from __future__ import annotations

import json
import re
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import MAX_CANDIDATE_BYTES, validate_regular_tree
from .buildaudit import BuildAuditor, task_digest
from .bundle import BundleError, load_skill_bundle
from .generator import MAX_WORKFLOWS, ContainerizedCodexRunner, _read_control_json
from .models import GenerationSummary
from .output import safe_name, write_corpus_manifest, write_json_atomic
from .pipeline import PipelineConfig, SkillPipeline
from .task_config import HarborTaskConfigError, validate_harbor_task_toml
from .tracker import RunTracker, make_job_id, utc_now
from .validation import DEFAULT_MAX_TASK_SIZE_MIB, REQUIRED_FILES, TaskPostChecker

DONE_MARKER = ".skill2env_done.json"
MAX_CORPUS_MANIFEST_BYTES = 8 * 1024**2
# This upstream CLI resumes completed partial batches without regenerating successes.
# GE does not call this scheduler; its importer checks exact per-variant receipts.
FINISHED_STATUSES = {"retained", "retained_partial", "skipped"}


@dataclass(frozen=True)
class BatchConfig:
    """Paths, creator limits and resume policy for a standalone skill batch."""

    input_root: Path
    output_root: Path
    run_dir: Path
    model: str
    reasoning_effort: str
    codex_version: str
    generator_image: str
    max_tasks_per_skill: int | None = None
    max_parallel_workers: int = 4
    max_task_size_mib: int = DEFAULT_MAX_TASK_SIZE_MIB
    resume: bool = False

    def __post_init__(self) -> None:
        """Refuse task limits above the shared candidate admission ceiling."""
        if not 1 <= self.max_task_size_mib <= MAX_CANDIDATE_BYTES // 1024**2:
            raise ValueError("max_task_size_mib exceeds candidate byte limit")

    def task_slots(self) -> int:
        """Tracker slots pre-registered per skill (planner decides actual count)."""
        if self.max_tasks_per_skill is None:
            return MAX_WORKFLOWS
        return min(MAX_WORKFLOWS, self.max_tasks_per_skill)


@dataclass(frozen=True)
class SkillSpec:
    """One discovered skill with its output and private tracker locations."""

    key: str
    source: Path
    output: Path
    state: Path
    relative: str


def discover_skills(
    input_root: Path, output_root: Path, run_dir: Path
) -> list[SkillSpec]:
    """Find nested SKILL.md entries and assign stable ordered batch paths."""
    input_root = input_root.expanduser().resolve()
    output_root = output_root.expanduser().resolve()
    run_dir = run_dir.expanduser().resolve()
    skill_files = sorted(input_root.rglob("SKILL.md"), key=lambda path: path.as_posix())
    specs = []
    for index, skill_file in enumerate(skill_files):
        source = skill_file.parent.resolve()
        relative_path = source.relative_to(input_root)
        relative = relative_path.as_posix() if relative_path.parts else "."
        key_part = "root" if relative == "." else safe_name(relative)
        key = f"{index:04d}-{key_part}"
        output = output_root if relative == "." else output_root / relative_path
        _check_output_path(output, output_root)
        specs.append(
            SkillSpec(
                key=key,
                source=source,
                output=output,
                state=run_dir / "skills" / key,
                relative=relative,
            )
        )
    return specs


def _check_output_path(output: Path, root: Path) -> None:
    """Refuse linked existing descendants before creating tracker or task state."""
    relative = output.absolute().relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise ValueError("skill output contains a linked or nondirectory component")


def create_batch_tracker(config: BatchConfig, specs: list[SkillSpec]) -> RunTracker:
    """Pre-register creator slots and private log locations for discovered skills."""
    for spec in specs:
        _check_output_path(spec.output, config.output_root.expanduser().resolve())
    slots = config.task_slots()
    jobs = []
    for spec in specs:
        common = {
            "skill_key": spec.key,
            "skill_id": spec.source.name,
            "skill_path": str(spec.source),
            "relative_path": spec.relative,
            "state_dir": str(spec.state),
        }
        for variant in range(slots):
            jobs.append(
                {
                    **common,
                    "id": make_job_id(spec.key, "creator", variant),
                    "phase": "creator",
                    "variant": variant,
                }
            )
    return RunTracker.create(
        config.run_dir,
        run_id=config.run_dir.name,
        kind="batch",
        config={
            "input_root": str(config.input_root),
            "output_root": str(config.output_root),
            "model": config.model,
            "reasoning_effort": config.reasoning_effort,
            "codex_version": config.codex_version,
            "generator_image": config.generator_image,
            "max_tasks_per_skill": config.max_tasks_per_skill,
            "max_parallel_workers": config.max_parallel_workers,
            "max_task_size_mib": config.max_task_size_mib,
            "resume": config.resume,
        },
        jobs=jobs,
    )


class BatchRunner:
    """Coordinate skill workers and verify durable resume receipts."""

    def __init__(
        self,
        config: BatchConfig,
        specs: list[SkillSpec],
        runner: ContainerizedCodexRunner,
        tracker: RunTracker,
    ):
        """Attach the shared creator runner, durable tracker and host auditor."""
        self.config = config
        self.specs = specs
        self.runner = runner
        self.tracker = tracker
        self.auditor = BuildAuditor()

    def run(self) -> GenerationSummary:
        """Resume verified receipts and run pending skills before writing the corpus
        manifest."""
        summaries: dict[str, GenerationSummary] = {}
        pending: list[SkillSpec] = []
        if self.config.resume:
            for spec in self.specs:
                finished = _load_finished_state(spec)
                if finished is None:
                    pending.append(spec)
                    continue
                self._mark_skill_resumed(spec, finished)
                summaries[spec.key] = _resumed_summary(finished, spec.output)
        else:
            pending = list(self.specs)
        # Pools are sized to the worker budget; the runner's global semaphore is
        # the true cap on concurrent Codex containers across skills and variants.
        executor = ThreadPoolExecutor(
            max_workers=min(self.config.max_parallel_workers, max(len(pending), 1)),
            thread_name_prefix="skill2env-skill",
        )
        futures: dict[Future[GenerationSummary], SkillSpec] = {}
        interrupted = False
        try:
            for spec in pending:
                futures[executor.submit(self._run_skill, spec)] = spec
            for future in as_completed(futures):
                spec = futures[future]
                try:
                    summaries[spec.key] = future.result()
                except Exception as exc:  # Last-resort isolation between skills.
                    self._mark_skill_failed(spec, str(exc))
                    summaries[spec.key] = _failed_summary()
        except KeyboardInterrupt:
            interrupted = True
            self.runner.cancel_all()
            for future in futures:
                future.cancel()
            self.tracker.cancel_nonterminal("Batch generation interrupted")
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

        if interrupted:
            summary = _aggregate_summaries(summaries, requested=len(self.specs))
            unfinished = len(self.specs) - len(summaries)
            if unfinished:
                status_counts = summary["status_counts"]
                status_counts["cancelled"] = (
                    status_counts.get("cancelled", 0) + unfinished
                )
                summary["terminal_records"] = len(self.specs)
            summary["interrupted"] = True
            self.tracker.finish(
                "cancelled", message="Batch generation interrupted", summary=summary
            )
            raise KeyboardInterrupt

        summary = _aggregate_summaries(summaries, requested=len(self.specs))
        self.config.output_root.mkdir(parents=True, exist_ok=True)
        manifest_attempts = list(summary["attempts"])
        if self.config.resume:
            manifest_attempts = _merge_prior_manifest(
                self.config.output_root, manifest_attempts
            )
        write_corpus_manifest(self.config.output_root, manifest_attempts)
        passed = bool(summary["acceptance_gate"]["passed"])
        self.tracker.finish(
            "succeeded" if passed else "failed",
            message="Batch generation completed"
            if passed
            else "Batch generation had failures",
            summary=summary,
        )
        return summary

    def _run_skill(self, spec: SkillSpec) -> GenerationSummary:
        """Run host acceptance for one skill and persist its completion receipt."""
        pipeline_config = PipelineConfig(
            skill_path=spec.source,
            output_dir=spec.output,
            state_dir=spec.state,
            model=self.runner.model,
            reasoning_effort=self.runner.reasoning_effort,
            codex_version=self.runner.codex_version,
            generator_image=self.runner.image,
            max_tasks_per_skill=self.config.max_tasks_per_skill,
            max_parallel_workers=self.config.max_parallel_workers,
            max_task_size_mib=self.config.max_task_size_mib,
            write_manifest=False,
        )
        summary = SkillPipeline(
            pipeline_config,
            self.runner,
            auditor=self.auditor,
            post_checker=TaskPostChecker(),
            tracker=self.tracker,
            show_progress=False,
        ).run()
        self._write_done_marker(spec, summary)
        return summary

    def _write_done_marker(self, spec: SkillSpec, summary: GenerationSummary) -> None:
        """Record durable per-skill completion so later runs can resume past it."""
        counts = dict(summary.get("status_counts", {}))
        status = next(iter(counts)) if len(counts) == 1 else None
        if status not in FINISHED_STATUSES:
            return
        spec.output.mkdir(parents=True, exist_ok=True)
        bundle_digest = summary.get("bundle_digest")
        if not isinstance(bundle_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", bundle_digest
        ):
            return
        attempts = []
        for attempt in summary.get("attempts", []):
            if attempt.get("status") != "retained":
                continue
            path = attempt.get("path")
            if not isinstance(path, (str, Path)):
                return
            try:
                relative = Path(path).resolve().relative_to(spec.output.resolve())
            except (KeyError, TypeError, ValueError, OSError):
                return
            attempts.append({**attempt, "path": relative.as_posix()})
        payload = {
            "schema_version": "1.3",
            "bundle_digest": bundle_digest,
            "skill": spec.relative,
            "status": status,
            "retained_tasks": int(summary.get("retained_tasks", 0)),
            "attempts": attempts,
            "acceptance_gate": summary.get(
                "acceptance_gate",
                {"no_generation_failures": status != "retained_partial"},
            ),
            "run_id": self.config.run_dir.name,
            "completed_at": utc_now(),
        }
        write_json_atomic(spec.output / DONE_MARKER, payload)

    def _mark_skill_resumed(self, spec: SkillSpec, finished: dict[str, Any]) -> None:
        """Retire pre-registered creator slots covered by a verified completion
        receipt."""
        status = finished.get("status", "retained")
        for variant in range(self.config.task_slots()):
            job_id = make_job_id(spec.key, "creator", variant)
            self.tracker.update_job(
                job_id,
                status="skipped",
                stage="resumed",
                message=f"Finished in a previous run ({status})",
            )

    def _mark_skill_failed(self, spec: SkillSpec, message: str) -> None:
        """Record the same terminal skill failure for every registered creator slot."""
        job_ids = [
            make_job_id(spec.key, "creator", variant)
            for variant in range(self.config.task_slots())
        ]
        for job_id in job_ids:
            self.tracker.update_job(
                job_id,
                status="failed",
                stage="failed",
                message=message,
            )


def _aggregate_summaries(
    summaries: dict[str, GenerationSummary], *, requested: int
) -> GenerationSummary:
    """Combine skill counts and preserve any terminal failure in batch acceptance."""
    counts: dict[str, int] = {}
    retained = 0
    invocations = 0
    terminal = 0
    failed = False
    attempts: list[dict[str, object]] = []
    for summary in summaries.values():
        terminal += int(summary.get("terminal_records", 0))
        retained += int(summary.get("retained_tasks", 0))
        invocations += int(summary.get("generator_invocations", 0))
        attempts.extend(list(summary.get("attempts", [])))
        for status, count in dict(summary.get("status_counts", {})).items():
            counts[str(status)] = counts.get(str(status), 0) + int(count)
        gate = summary.get("acceptance_gate", {})
        if not isinstance(gate, dict) or not gate.get("no_generation_failures", False):
            failed = True
    if len(summaries) != requested:
        failed = True
    passed = retained > 0 and not failed
    return {
        "schema_version": "3.0",
        "requested_skills": requested,
        "terminal_records": terminal,
        "status_counts": counts,
        "retained_tasks": retained,
        "generator_invocations": invocations,
        "attempts": attempts,
        "acceptance_gate": {
            "all_retained_tasks_host_accepted": retained > 0,
            "no_generation_failures": not failed,
            "passed": passed,
        },
    }


def _load_finished_state(spec: SkillSpec) -> dict[str, Any] | None:
    """Resume accepted task receipts bound to the current complete source inventory."""
    marker = spec.output / DONE_MARKER
    if marker.exists() or marker.is_symlink():
        if marker.is_symlink() or not marker.is_file():
            return None
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or data.get("status") not in FINISHED_STATUSES:
            return None
        if data.get("schema_version") != "1.3":
            return None
        # Changed sources rerun the pipeline with fresh random task names.
        # Earlier accepted versions retain their exact digests in the corpus.
        try:
            if data.get("bundle_digest") != load_skill_bundle(spec.source).digest:
                return None
        except (BundleError, OSError):
            return None
        retained = data.get("retained_tasks")
        if type(retained) is not int or retained < 0:
            return None
        if data["status"] == "skipped":
            return data if retained == 0 else None
        attempts = data.get("attempts")
        if not isinstance(attempts, list) or len(attempts) != retained or retained == 0:
            return None
        paths = set()
        for attempt in attempts:
            if not isinstance(attempt, dict):
                return None
            relative = attempt.get("path")
            digest = attempt.get("digest")
            if (
                not isinstance(relative, str)
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or attempt.get("status") != "retained"
                or not isinstance(attempt.get("task_name"), str)
                or not attempt["task_name"]
                or type(attempt.get("variant")) is not int
                or attempt["variant"] < 0
                or not isinstance(attempt.get("axes"), dict)
            ):
                return None
            path = Path(relative)
            if path.is_absolute() or not path.parts or ".." in path.parts:
                return None
            absolute = spec.output / path
            try:
                local = absolute.resolve() == spec.output.resolve() / path
            except (OSError, RuntimeError):
                return None
            if not local:
                return None
            if path.as_posix() in paths or not _valid_published_task(absolute, digest):
                return None
            paths.add(path.as_posix())
        return data
    return None


def _valid_published_task(path: Path, digest: str | None = None) -> bool:
    """Check task structure and compare accepted bytes when a receipt is available."""
    if path.is_symlink() or not path.is_dir():
        return False
    if any(not (path / relative).is_file() for relative in REQUIRED_FILES):
        return False
    try:
        validate_regular_tree(path)
        validate_harbor_task_toml((path / "task.toml").read_text(encoding="utf-8"))
        return digest is None or task_digest(path) == digest
    except (OSError, UnicodeError, ValueError, HarborTaskConfigError):
        return False


def _resumed_summary(
    finished: dict[str, Any], output: Path | None = None
) -> GenerationSummary:
    """Restore accepted entries while preserving persisted partial failures."""
    retained = int(finished.get("retained_tasks", 0) or 0)
    gate = finished.get("acceptance_gate", {})
    no_failures = (
        isinstance(gate, dict)
        and gate.get(
            "no_generation_failures", finished.get("status") != "retained_partial"
        )
        is True
    )
    return {
        "schema_version": "3.0",
        "requested_skills": 1,
        "terminal_records": 1,
        "status_counts": {"resumed": 1},
        "retained_tasks": retained,
        "generator_invocations": 0,
        "attempts": [
            {
                **attempt,
                "path": str(output / attempt["path"])
                if output is not None
                else attempt["path"],
            }
            for attempt in finished.get("attempts", [])
        ],
        "acceptance_gate": {
            "all_retained_tasks_host_accepted": retained > 0,
            "no_generation_failures": no_failures,
            "passed": retained > 0 and no_failures,
        },
    }


def _merge_prior_manifest(
    output_root: Path, attempts: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Merge fresh manifest entries with unchanged accepted receipts."""
    manifest_path = output_root / "_corpus_manifest.json"
    try:
        prior = _read_control_json(manifest_path, max_bytes=MAX_CORPUS_MANIFEST_BYTES)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return attempts
    new_names = {
        str(attempt.get("task_name"))
        for attempt in attempts
        if attempt.get("task_name")
    }
    merged: list[dict[str, object]] = []
    for entry in prior.get("attempts", []) if isinstance(prior, dict) else []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("task_name")
        relative = entry.get("path")
        if not name or name in new_names or not isinstance(relative, str):
            continue
        relative_path = Path(relative)
        digest = entry.get("digest")
        if (
            relative_path.is_absolute()
            or not relative_path.parts
            or ".." in relative_path.parts
        ):
            continue
        absolute = output_root / relative_path
        try:
            if absolute.resolve() != output_root.resolve() / relative_path:
                continue
        except (OSError, RuntimeError):
            continue
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            continue
        if not _valid_published_task(absolute, digest=digest):
            continue
        merged.append({**entry, "path": str(absolute)})
    merged.extend(attempts)
    return merged


def _failed_summary() -> GenerationSummary:
    """Return a terminal failed skill summary without accepted task receipts."""
    return {
        "schema_version": "3.0",
        "requested_skills": 1,
        "terminal_records": 1,
        "status_counts": {"failed": 1},
        "retained_tasks": 0,
        "generator_invocations": 0,
        "attempts": [],
        "acceptance_gate": {
            "all_retained_tasks_host_accepted": False,
            "no_generation_failures": False,
            "passed": False,
        },
    }
