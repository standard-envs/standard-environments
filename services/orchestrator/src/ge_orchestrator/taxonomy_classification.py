"""Deterministic evidence extraction and controlled taxonomy classification."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.task_taxonomy import (
    OPENROUTER_FALLBACK_MODEL,
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_CONFIDENCE_BAR,
    TAXONOMY_REGISTRY,
    TAXONOMY_SECONDARY_CONFIDENCE_BAR,
    ClassificationError,
    ClassifierResponse,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyEvidence,
    best_guess_classification,
    resolve_classification,
)
from ge_core.taxonomy_evidence import (
    TaxonomyEvidenceError,
    taxonomy_evidence_digest,
    taxonomy_evidence_from_bundle,
)
from ge_core.taxonomy_report import (
    TaskTaxonomyResult,
    TaxonomyReport,
    TaxonomyReportInvalid,
    model_revision_matches,
    taxonomy_report_from_document,
)

REPORT_NAME = "taxonomy-classification.v1.json"
PROGRESS_NAME = ".taxonomy-classification.v1.progress"
CLASSIFIER_VERSION = TAXONOMY_CLASSIFIER_VERSION
JEV_MODEL = OPENROUTER_JEV_MODEL
FALLBACK_MODEL = OPENROUTER_FALLBACK_MODEL
_MAX_REPORT_BYTES = 128 * 1024 * 1024
#: Canonical rows measure ~1.3 KiB at max selections; the bound scales past ~100k tasks.
_REPORT_BYTES_PER_TASK = 4 * 1024
_CLASSIFICATION_CONCURRENCY = 8
_PERMANENT_CODES = ("taxonomy_provider_rejected", "taxonomy_provider_credits_exhausted")
_Outcome = tuple[tuple[TaxonomyAssignment, ...], FallbackReason | None, str]
CACHE_DIRNAME = ".taxonomy-cache"
_OPERATOR_MESSAGES = {
    "taxonomy_provider_credits_exhausted": (
        "OpenRouter refused for lack of credit, or because another user of the key "
        "holds its in-flight budget; add credit or wait, then re-run the publish, "
        "which reuses every task already classified"
    ),
}


@dataclass(slots=True)
class ClassificationTally:
    fresh: int = 0
    reused: int = 0


class TaxonomyClassificationRefused(ValueError):
    def __init__(self, code: str, *, task_id: str | None = None) -> None:
        detail = code if task_id is None else f"{code}: task {task_id}"
        if code in _OPERATOR_MESSAGES:
            detail = f"{detail}: {_OPERATOR_MESSAGES[code]}"
        super().__init__(detail)
        self.code = code
        self.task_id = task_id


class TaxonomyClassificationRetryable(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        retry_after_seconds: float | None = None,
        in_flight_budget: bool = False,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        self.in_flight_budget = in_flight_budget


def _regular_bytes(path: Path, limit: int) -> tuple[bytes, bool]:
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("file is not a bounded regular file")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    truncated = metadata.st_size > limit or len(raw) > limit
    return raw[:limit], truncated


def _safe_bundle_path(root: Path, value: object) -> Path:
    if not isinstance(value, str):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    relative = PurePosixPath(value)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    return root.joinpath(*relative.parts)


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return ()
    return tuple(value)


def evidence_from_task(
    envelope_root: Path,
    dataset: Mapping[str, object],
    task: Mapping[str, object],
) -> TaxonomyEvidence:
    """Build one manifest task's taxonomy evidence from its bundle and the dataset."""
    bundle = _safe_bundle_path(envelope_root, task.get("bundle_path"))
    runtime: list[tuple[str, str]] = []
    topology = task.get("topology")
    if isinstance(topology, Mapping):
        for key in ("environment_type", "verifier_environment_mode", "step_count"):
            value = topology.get(key)
            if isinstance(value, (str, int)):
                runtime.append((key, str(value)))
        dimensions = _strings(topology.get("dimensions"))
        if dimensions:
            runtime.append(("dimensions", ",".join(dimensions)))
    harbor_name = task.get("harbor_name")
    source_task_id = task.get("source_task_id")
    if not isinstance(harbor_name, str) or not isinstance(source_task_id, str):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    description = dataset.get("description")
    # No dataset version: a republished, unchanged task must keep its cached digest.
    name = dataset.get("name")
    source_labels = (("dataset_name", name),) if isinstance(name, str) else ()
    try:
        return taxonomy_evidence_from_bundle(
            bundle,
            task_id=source_task_id,
            benchmark_id=str(dataset.get("name", "")),
            title=harbor_name,
            summary=description if isinstance(description, str) else "",
            source_labels=source_labels,
            declared_tools=_strings(task.get("app_identities")),
            runtime_shape=runtime,
        )
    except TaxonomyEvidenceError as exc:
        raise TaxonomyClassificationRefused(exc.code) from exc


def evidence_digest(evidence: TaxonomyEvidence) -> str:
    return taxonomy_evidence_digest(evidence)


def _permanent_code(response: ClassifierResponse) -> str:
    if response.credits_exhausted:
        return "taxonomy_provider_credits_exhausted"
    return "taxonomy_provider_rejected"


def _jev_revision(response: ClassifierResponse) -> str:
    """Name the Jev revision that answered; another model's answer is asked again."""
    served = None if response.usage is None else response.usage.model
    if served is None:
        return JEV_MODEL
    if not model_revision_matches(served, JEV_MODEL):
        raise TaxonomyClassificationRetryable("taxonomy_primary_model_mismatch")
    return served


def _jev_best_guess(response: ClassifierResponse, jev: str) -> _Outcome:
    """Commit Jev's own low-confidence answer; an outright failure waits for a retry."""
    guess = best_guess_classification((response,))
    if guess is None:
        # Jev already retried with backoff; the next activity attempt asks again.
        raise TaxonomyClassificationRetryable(
            "taxonomy_provider_unavailable"
            if response.error is ClassificationError.TRANSPORT
            else "taxonomy_primary_unusable"
        )
    return guess[1], FallbackReason.LOW_CONFIDENCE_BEST_GUESS, jev


async def classify_evidence(
    evidence: TaxonomyEvidence,
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier | None,
    confidence_bar: float = TAXONOMY_CONFIDENCE_BAR,
) -> _Outcome:
    primary_response = await primary.classify(evidence)
    if primary_response.error is ClassificationError.RATE_LIMIT:
        raise TaxonomyClassificationRetryable(
            "taxonomy_provider_rate_limited",
            retry_after_seconds=primary_response.retry_after_seconds,
            in_flight_budget=primary_response.in_flight_budget,
        )
    if primary_response.error is ClassificationError.PERMANENT:
        raise TaxonomyClassificationRefused(_permanent_code(primary_response))
    jev = _jev_revision(primary_response)
    first = resolve_classification(primary_response, primary_threshold=confidence_bar)
    if not first.requires_fallback:
        return first.assignments, None, jev
    if fallback is None:
        return _jev_best_guess(primary_response, jev)
    fallback_response = await fallback.classify(evidence)
    if fallback_response.error is ClassificationError.RATE_LIMIT:
        raise TaxonomyClassificationRetryable(
            "taxonomy_provider_rate_limited",
            retry_after_seconds=fallback_response.retry_after_seconds,
            in_flight_budget=fallback_response.in_flight_budget,
        )
    if fallback_response.error is ClassificationError.PERMANENT:
        raise TaxonomyClassificationRefused(_permanent_code(fallback_response))
    second = resolve_classification(fallback_response, primary_threshold=confidence_bar)
    if second.requires_fallback:
        if second.fallback_reason is FallbackReason.TRANSPORT_ERROR:
            raise TaxonomyClassificationRetryable("taxonomy_provider_unavailable")
        guess = best_guess_classification((primary_response, fallback_response))
        if guess is None:
            raise TaxonomyClassificationRefused(
                "taxonomy_classification_unresolved", task_id=evidence.task_id
            )
        index, assignments = guess
        return (
            assignments,
            FallbackReason.LOW_CONFIDENCE_BEST_GUESS,
            (jev, fallback_response.resolved_model or FALLBACK_MODEL)[index],
        )
    return (
        second.assignments,
        first.fallback_reason,
        fallback_response.resolved_model or FALLBACK_MODEL,
    )


async def _classify_batch(
    rows: Sequence[tuple[str, TaxonomyEvidence]],
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier | None,
    on_done: Callable[[str, _Outcome], Awaitable[None]] | None = None,
    confidence_bar: float = TAXONOMY_CONFIDENCE_BAR,
) -> dict[str, _Outcome]:
    async def classify_one(digest: str, evidence: TaxonomyEvidence) -> _Outcome:
        outcome = await classify_evidence(evidence, primary, fallback, confidence_bar)
        if on_done is not None:
            await on_done(digest, outcome)
        return outcome

    outcomes = await asyncio.gather(
        *(classify_one(digest, evidence) for digest, evidence in rows),
        return_exceptions=True,
    )
    if len(rows) > 1 and all(
        isinstance(o, TaxonomyClassificationRetryable) and o.in_flight_budget
        for o in outcomes
    ):
        # A wave that all met the in-flight 402 never sees an idle account, so one
        # task goes alone: only then can the provider's answer mean spent credit.
        # Another activity's traffic keeps it retryable; the next attempt is a
        # Retry-After later, by which time that traffic has settled.
        try:
            outcomes[0] = await classify_one(*rows[0])
        except (TaxonomyClassificationRefused, TaxonomyClassificationRetryable) as exc:
            outcomes[0] = exc
    permanent = next(
        (
            outcome
            for outcome in outcomes
            if isinstance(outcome, TaxonomyClassificationRefused)
            and outcome.code in _PERMANENT_CODES
        ),
        None,
    )
    if permanent is not None:
        raise TaxonomyClassificationRefused(permanent.code) from permanent
    retryable = next(
        (
            outcome
            for outcome in outcomes
            if isinstance(outcome, TaxonomyClassificationRetryable)
        ),
        None,
    )
    if retryable is not None:
        raise retryable
    refused = next(
        (
            outcome
            for outcome in outcomes
            if isinstance(outcome, TaxonomyClassificationRefused)
        ),
        None,
    )
    if refused is not None:
        raise TaxonomyClassificationRefused(
            refused.code, task_id=refused.task_id
        ) from refused
    results: dict[str, _Outcome] = {}
    for (digest, _), outcome in zip(rows, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            raise outcome
        results[digest] = outcome
    return results


def _outcome_of(stored: TaskTaxonomyResult) -> _Outcome:
    reason = (
        None
        if stored.fallback_reason is None
        else FallbackReason(stored.fallback_reason)
    )
    return stored.assignments, reason, stored.resolved_model


def _result_of(
    harbor_name: str, source_task_id: str, digest: str, outcome: _Outcome
) -> TaskTaxonomyResult:
    assignments, fallback_reason, model = outcome
    return TaskTaxonomyResult(
        harbor_name=harbor_name,
        source_task_id=source_task_id,
        evidence_digest=digest,
        provider=OPENROUTER_TAXONOMY_PROVIDER,
        requested_model=JEV_MODEL,
        resolved_model=model,
        fallback_reason=None if fallback_reason is None else fallback_reason.value,
        assignments=assignments,
    )


def _clears_bar(stored: TaskTaxonomyResult, confidence_bar: float) -> bool:
    # Review (STA-437): a best guess is reused in later versions on purpose; the same
    # evidence asks Jev the same question, and a low-confidence Jev answer is kept.
    if stored.fallback_reason == FallbackReason.LOW_CONFIDENCE_BEST_GUESS.value:
        return True
    return all(
        item.confidence >= confidence_bar for item in stored.assignments if item.primary
    )


def cache_path(root: Path, dataset_name: str, confidence_bar: float) -> Path:
    """Durable rows live per dataset and per classifier identity."""
    identity = json.dumps(
        [
            TAXONOMY_REGISTRY.version,
            CLASSIFIER_VERSION,
            OPENROUTER_TAXONOMY_PROVIDER,
            JEV_MODEL,
            FALLBACK_MODEL,
            confidence_bar,
            TAXONOMY_SECONDARY_CONFIDENCE_BAR,
        ]
    )
    return (
        root
        / hashlib.sha256(dataset_name.encode()).hexdigest()[:32]
        / hashlib.sha256(identity.encode()).hexdigest()[:32]
    )


async def build_report(
    envelope_root: Path,
    manifest: Mapping[str, object],
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier | None,
    *,
    resume: TaxonomyReport | None = None,
    checkpoint: Callable[[int, TaxonomyReport], Awaitable[None]] | None = None,
    reset_checkpoint: Callable[[], Awaitable[None]] | None = None,
    resume_results: Sequence[TaskTaxonomyResult] = (),
    load_results: Callable[[Sequence[str]], Awaitable[Sequence[TaskTaxonomyResult]]]
    | None = None,
    checkpoint_results: Callable[[Sequence[TaskTaxonomyResult]], Awaitable[None]]
    | None = None,
    confidence_bar: float = TAXONOMY_CONFIDENCE_BAR,
    tally: ClassificationTally | None = None,
) -> TaxonomyReport:
    dataset = manifest.get("dataset")
    tasks = manifest.get("tasks")
    if not isinstance(dataset, Mapping) or not isinstance(tasks, list):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    if not all(isinstance(raw_task, Mapping) for raw_task in tasks):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    cache: dict[str, _Outcome] = {}
    results: list[TaskTaxonomyResult] = []
    for stored in resume_results:
        if _clears_bar(stored, confidence_bar):
            cache[stored.evidence_digest] = _outcome_of(stored)
    if resume is not None:
        resume_valid = True
        try:
            resume = taxonomy_report_from_document(resume.document)
        except TaxonomyReportInvalid:
            resume_valid = False
        if len(resume.tasks) > len(tasks):
            resume_valid = False
        for offset in range(
            0,
            len(resume.tasks) if resume_valid else 0,
            _CLASSIFICATION_CONCURRENCY,
        ):
            stored_batch = resume.tasks[offset : offset + _CLASSIFICATION_CONCURRENCY]
            raw_batch = tasks[offset : offset + len(stored_batch)]
            evidence_batch = await asyncio.gather(
                *(
                    asyncio.to_thread(
                        evidence_from_task, envelope_root, dataset, raw_task
                    )
                    for raw_task in raw_batch
                )
            )
            for evidence, stored in zip(evidence_batch, stored_batch, strict=True):
                digest = evidence_digest(evidence)
                if (
                    evidence.title != stored.harbor_name
                    or evidence.task_id != stored.source_task_id
                    or digest != stored.evidence_digest
                ):
                    resume_valid = False
                    break
                cache.setdefault(digest, _outcome_of(stored))
                results.append(stored)
            del evidence_batch
            if not resume_valid:
                break
        if not resume_valid:
            cache.clear()
            results.clear()
            for stored in resume_results:
                if _clears_bar(stored, confidence_bar):
                    cache[stored.evidence_digest] = _outcome_of(stored)
            if reset_checkpoint is not None:
                await reset_checkpoint()
    for offset in range(len(results), len(tasks), _CLASSIFICATION_CONCURRENCY):
        batch = tasks[offset : offset + _CLASSIFICATION_CONCURRENCY]
        evidence_batch = await asyncio.gather(
            *(
                asyncio.to_thread(evidence_from_task, envelope_root, dataset, raw_task)
                for raw_task in batch
            )
        )
        lightweight: list[tuple[str, str, str]] = []
        unique: dict[str, TaxonomyEvidence] = {}
        for evidence in evidence_batch:
            digest = evidence_digest(evidence)
            lightweight.append((evidence.title, evidence.task_id, digest))
            if digest not in cache:
                unique.setdefault(digest, evidence)

        if load_results is not None and unique:
            for stored in await load_results(tuple(unique)):
                if stored.evidence_digest in unique and _clears_bar(
                    stored, confidence_bar
                ):
                    cache[stored.evidence_digest] = _outcome_of(stored)
                    del unique[stored.evidence_digest]

        names = {digest: (name, task_id) for name, task_id, digest in lightweight}

        async def persist_done(
            digest: str,
            outcome: _Outcome,
            names: dict[str, tuple[str, str]] = names,
        ) -> None:
            if checkpoint_results is not None:
                name, task_id = names[digest]
                await checkpoint_results([_result_of(name, task_id, digest, outcome)])

        cache.update(
            await _classify_batch(
                tuple(unique.items()),
                primary,
                fallback,
                persist_done,
                confidence_bar,
            )
        )
        if tally is not None:
            tally.fresh += len(unique)
        for harbor_name, source_task_id, digest in lightweight:
            results.append(
                _result_of(harbor_name, source_task_id, digest, cache[digest])
            )
        if checkpoint is not None:
            await checkpoint(
                offset,
                TaxonomyReport(
                    taxonomy_version=TAXONOMY_REGISTRY.version,
                    classifier_version=CLASSIFIER_VERSION,
                    tasks=tuple(results[offset:]),
                ),
            )
        del evidence_batch, unique, evidence
    if tally is not None:
        tally.reused = len(results) - tally.fresh
    return TaxonomyReport(
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=CLASSIFIER_VERSION,
        tasks=tuple(results),
    )


def report_from_document(value: object) -> TaxonomyReport:
    try:
        return taxonomy_report_from_document(value)
    except TaxonomyReportInvalid as exc:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid") from exc


def read_report(path: Path, *, task_total: int = 0) -> TaxonomyReport:
    limit = max(_MAX_REPORT_BYTES, task_total * _REPORT_BYTES_PER_TASK)
    try:
        raw, truncated = _regular_bytes(path, limit)
        if truncated:
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        document = json.loads(raw)
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid") from exc
    report = report_from_document(document)
    if raw != report.report_bytes:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid")
    return report


def read_progress(path: Path) -> TaxonomyReport:
    try:
        entries = sorted(
            entry for entry in path.iterdir() if not entry.name.startswith(".")
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid") from exc
    if not entries:
        raise FileNotFoundError(path)
    tasks: list[TaskTaxonomyResult] = []
    expected_start = 0
    for entry in entries:
        parts = entry.stem.split("-")
        if (
            len(parts) != 2
            or not all(part.isdigit() for part in parts)
            or int(parts[0]) != expected_start
        ):
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        stop = int(parts[1])
        batch = read_report(entry)
        if stop <= expected_start or len(batch.tasks) != stop - expected_start:
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        tasks.extend(batch.tasks)
        expected_start = stop
    return TaxonomyReport(
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=CLASSIFIER_VERSION,
        tasks=tuple(tasks),
    )


def write_report(path: Path, report: TaxonomyReport) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        try:
            data = report.report_bytes
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("incomplete taxonomy report write")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.link(temporary, path, follow_symlinks=False)
        directory = os.open(path.parent, os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def write_progress(path: Path, start: int, report: TaxonomyReport) -> None:
    path.mkdir(exist_ok=True)
    batch_path = path / f"{start:08d}-{start + len(report.tasks):08d}.json"
    try:
        write_report(batch_path, report)
    except FileExistsError:
        if read_report(batch_path).digest != report.digest:
            raise OSError("conflicting taxonomy progress batch") from None


def _cache_path(path: Path, digest: str) -> Path:
    return path / f".cache-{digest.replace(':', '-')}.json"


def write_progress_results(
    path: Path,
    results: Sequence[TaskTaxonomyResult],
    confidence_bar: float = TAXONOMY_CONFIDENCE_BAR,
) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for result in results:
        single = TaxonomyReport(
            taxonomy_version=TAXONOMY_REGISTRY.version,
            classifier_version=CLASSIFIER_VERSION,
            tasks=(result,),
        )
        cache = _cache_path(path, result.evidence_digest)
        try:
            write_report(cache, single)
        except FileExistsError:
            # Only an entry that no longer reads or fails the bar is stale.
            try:
                current = read_report(cache).tasks
                stale = not all(_clears_bar(row, confidence_bar) for row in current)
            except (TaxonomyClassificationRefused, FileNotFoundError):
                stale = True
            if stale:
                cache.unlink(missing_ok=True)
                with contextlib.suppress(FileExistsError):
                    write_report(cache, single)


def read_progress_results(
    path: Path, digests: Sequence[str] | None = None
) -> tuple[TaskTaxonomyResult, ...]:
    try:
        entries = (
            sorted(path.glob(".cache-*.json"))
            if digests is None
            else [_cache_path(path, digest) for digest in digests]
        )
    except OSError:
        return ()
    results: list[TaskTaxonomyResult] = []
    for entry in entries:
        try:
            results.extend(read_report(entry).tasks)
        except (OSError, TaxonomyClassificationRefused):
            continue  # a missing or unreadable row is just a miss
    return tuple(results)


def remove_progress(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass


def report_evidence_is_current(
    envelope_root: Path, manifest: Mapping[str, object], report: TaxonomyReport
) -> bool:
    """Whether each report row's evidence digest is still the one its task derives."""
    dataset = manifest.get("dataset")
    tasks = manifest.get("tasks")
    if not isinstance(dataset, Mapping) or not isinstance(tasks, list):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    if len(tasks) != len(report.tasks):
        return False
    return all(
        isinstance(task, Mapping)
        and evidence_digest(evidence_from_task(envelope_root, dataset, task))
        == stored.evidence_digest
        for task, stored in zip(tasks, report.tasks, strict=True)
    )


def require_report_matches_manifest(
    report: TaxonomyReport, manifest: Mapping[str, object]
) -> None:
    tasks = manifest.get("tasks")
    if not isinstance(tasks, Sequence) or isinstance(tasks, (str, bytes)):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    manifest_names = [
        task.get("harbor_name") if isinstance(task, Mapping) else None for task in tasks
    ]
    if manifest_names != [task.harbor_name for task in report.tasks]:
        raise TaxonomyClassificationRefused("taxonomy_report_manifest_mismatch")


__all__ = [
    "CACHE_DIRNAME",
    "FALLBACK_MODEL",
    "ClassificationTally",
    "REPORT_NAME",
    "PROGRESS_NAME",
    "TaxonomyClassificationRefused",
    "TaxonomyClassificationRetryable",
    "TaxonomyReport",
    "build_report",
    "cache_path",
    "read_progress",
    "read_progress_results",
    "read_report",
    "remove_progress",
    "report_evidence_is_current",
    "require_report_matches_manifest",
    "write_report",
    "write_progress",
    "write_progress_results",
]
