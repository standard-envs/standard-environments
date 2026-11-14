"""Complete retained HTML review evidence, prepared without executing repository
code."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_api.services.human_review_contract import (
    ReviewArtifactError as ReviewArtifactError,
)
from ge_api.services.human_review_contract import review_relative_path as _relative
from ge_api.services.human_review_renderer import CSP as CSP
from ge_api.services.human_review_renderer import POLICY_VERSION as POLICY_VERSION
from ge_api.services.human_review_renderer import _render_documents
from ge_api.services.run_outputs import LaneOutputStorage, LaneOutputUnavailable
from ge_api.services.transcript_projection import run_scrubber
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    _CorruptStoredFile,
    _Entry,
    _open_entry,
    resolve_trial_artifacts,
)
from ge_core.harbor.step_agents import agent_skipped
from ge_core.human_review import ReviewDescriptor
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import Scrubber, scrub, scrub_structure

_HASH = re.compile(r"[0-9a-f]{64}\Z")


class ReviewFileEvidence(BaseModel):
    """Full source and display hashes; raw bytes never leave preparation."""

    model_config = ConfigDict(frozen=True)
    raw_sha256: str
    scrubbed_sha256: str
    display_sha256: str | None = None
    raw_bytes: int


class PreparedReviewArtifacts(BaseModel):
    """A private prepared payload; documents require an empty-sandbox srcdoc iframe."""

    model_config = ConfigDict(frozen=True)
    policy_version: str
    boundary: str
    boundary_evidence: dict[str, str]
    baseline_sha256: str
    documents: dict[str, str]
    document_sha256: dict[str, str]
    changes: dict[str, Any] | list[Any]
    provenance: dict[str, Any]
    completion: dict[str, Any]
    files: dict[str, ReviewFileEvidence]
    notices: tuple[str, ...]


def _digest(payload: bytes) -> str:
    """Hash complete bytes, never a preview or a clipped buffer."""
    return hashlib.sha256(payload).hexdigest()


def _refuse_constant(value: str) -> None:
    """Refuse the NaN and Infinity constants the standard decoder would accept."""
    raise ValueError(f"non-finite number {value}")


def _json(payload: bytes, label: str) -> Any:
    """Decode an authority record that can also be encoded back to UTF-8 for display."""
    try:
        value = json.loads(payload, parse_constant=_refuse_constant)
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError) as exc:
        raise ReviewArtifactError("invalid_json", f"{label} is not valid JSON") from exc
    return value


def _read(resolved: ResolvedTrialArtifacts, path: PurePosixPath) -> bytes:
    """Read full bytes through the existing no-link, digest-checked retained-tree
    reader."""
    opened = _open_entry(
        _Entry(
            "review-evidence",
            "output-file",
            resolved.trial_dir,
            tuple(path.parts[:-1]),
            path.name,
            resolved.tree,
        )
    )
    if opened is None:
        raise ReviewArtifactError(
            "missing_artifacts", "Required review evidence is unavailable"
        )
    try:
        with opened:
            # Whole and uncapped on purpose: sanitizing needs the parsed document, only
            # the worker runs this, and no measured incident backs a limit. The reader
            # can already download these same bytes.
            payload = opened.read_exact()
    except _CorruptStoredFile as exc:
        raise ReviewArtifactError(
            "invalid_evidence", "Retained evidence failed its content digest"
        ) from exc
    except (OSError, LaneOutputUnavailable) as exc:
        raise ReviewArtifactError(
            "unavailable_artifacts", "Review evidence could not be read"
        ) from exc
    if payload is None:
        raise ReviewArtifactError(
            "changed_evidence", "Review evidence changed during preparation"
        )
    return payload


def _read_sealed(resolved: ResolvedTrialArtifacts, path: PurePosixPath) -> bytes:
    """Read past the sealed result, where an absent file is never still publishing."""
    try:
        return _read(resolved, path)
    except ReviewArtifactError as exc:
        if exc.code != "missing_artifacts":
            raise
        raise ReviewArtifactError(
            "missing_output", "This run did not retain a declared output"
        ) from exc


def _final_boundary(
    resolved: ResolvedTrialArtifacts, scrubber: Callable[[str], str]
) -> tuple[PurePosixPath, bytes]:
    """Use Harbor's recorded execution order; never recover an earlier successful
    snapshot."""
    raw_result = _read(resolved, PurePosixPath("result.json"))
    result = _json(raw_result, "Trial result")
    if not isinstance(result, dict) or not result.get("finished_at"):
        raise ReviewArtifactError(
            "incomplete_execution", "Trial has no sealed execution result"
        )
    steps = result.get("step_results")
    if steps is None:
        selected, boundary = result, PurePosixPath(".")
    elif isinstance(steps, list) and steps:
        names: list[str] = []
        for step in steps:
            if not isinstance(step, dict) or not isinstance(step.get("step_name"), str):
                raise ReviewArtifactError(
                    "invalid_boundary", "Trial step order is malformed"
                )
            name = _relative(step["step_name"])
            _require_safe_name(step["step_name"], scrubber)
            if len(name.parts) != 1 or str(name) in names:
                raise ReviewArtifactError(
                    "invalid_boundary", "Trial step order is ambiguous"
                )
            names.append(str(name))
        selected, boundary = steps[-1], PurePosixPath("steps", names[-1])
    else:
        raise ReviewArtifactError(
            "invalid_boundary", "Trial has no authoritative final step"
        )
    if (
        selected.get("agent_result") is None
        and selected.get("agent_execution") is None
        and not agent_skipped(selected)
    ):
        raise ReviewArtifactError(
            "invalid_boundary", "Final recorded boundary did not execute an agent"
        )
    return boundary, raw_result


def _retained_root(
    resolved: ResolvedTrialArtifacts,
    boundary: PurePosixPath,
    artifact_root: str,
    scrubber: Callable[[str], str],
) -> tuple[PurePosixPath, bytes]:
    """Resolve a container path only through its exact Harbor collection records."""
    raw_manifest = _read_sealed(resolved, boundary / "artifacts/manifest.json")
    manifest = _json(raw_manifest, "Artifact manifest")
    if not isinstance(manifest, list):
        raise ReviewArtifactError(
            "invalid_mapping", "Artifact collection manifest is malformed"
        )
    requested = PurePosixPath(artifact_root)
    _require_safe_name(artifact_root, scrubber)
    matches: set[str] = set()
    for record in manifest:
        if not isinstance(record, dict) or record.get("service") not in {None, "main"}:
            continue
        source, destination = record.get("source"), record.get("destination")
        if not isinstance(source, str) or not isinstance(destination, str):
            continue
        source_path = PurePosixPath(source)
        if (
            not source_path.is_absolute()
            or source_path.as_posix() != source
            or any(part in {".", ".."} for part in source.split("/"))
            or any(character in source for character in "\\\x00%:#?")
        ):
            continue
        try:
            suffix = requested.relative_to(source_path)
        except ValueError:
            continue
        if record.get("type") != "directory" or record.get("status") != "ok":
            raise ReviewArtifactError(
                "invalid_mapping", "Final artifact collection did not succeed"
            )
        target = _relative(destination)
        _require_safe_name(destination, scrubber)
        if target.parts[0] != "artifacts" or len(target.parts) < 2:
            raise ReviewArtifactError(
                "invalid_mapping", "Artifact destination is outside retained outputs"
            )
        matches.add((boundary / target / suffix).as_posix())
    if len(matches) != 1:
        raise ReviewArtifactError(
            "invalid_mapping", "Container artifact root has no unique retained mapping"
        )
    return PurePosixPath(matches.pop()), raw_manifest


def _require_safe_name(name: str, scrubber: Callable[[str], str]) -> None:
    """Refuse credential-bearing identity instead of rewriting a retained path."""
    if scrubber(name) != name:
        raise ReviewArtifactError(
            "unsafe_path", "Review evidence contains an unsafe path"
        )


class _Evidence:
    """A preparation-local byte ledger; it never holds a database lock."""

    def __init__(
        self,
        resolved: ResolvedTrialArtifacts,
        root: PurePosixPath,
        scrubber: Callable[[str], str] = scrub,
    ) -> None:
        """Bind reads to one authorized trial and its final retained directory."""
        self.resolved, self.root = resolved, root
        self.scrub = scrubber
        self.raw: dict[str, bytes] = {}
        self.evidence: dict[str, ReviewFileEvidence] = {}
        self.notices: set[str] = set()

    def read(self, name: str) -> bytes:
        """Read a complete safe member once."""
        path = self.relative(name)
        if name not in self.raw:
            self.raw[name] = _read_sealed(self.resolved, self.root / path)
        return self.raw[name]

    def relative(self, name: str) -> PurePosixPath:
        """Check both common path syntax and the source job's exact material."""
        path = _relative(name)
        _require_safe_name(name, self.scrub)
        return path

    def text(self, name: str, *, structured: bool = False) -> str:
        """Decode and scrub source bytes before any renderer or API can expose them."""
        raw = self.read(name)
        if structured:
            value = _json(raw, "Review JSON")
            sanitized = scrub_structure(value, self.scrub)
            safe = json.dumps(sanitized, ensure_ascii=False)
            changed = sanitized != value
        else:
            try:
                decoded = raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ReviewArtifactError(
                    "invalid_encoding", "Review text must be valid UTF-8"
                ) from exc
            safe = self.scrub(decoded)
            changed = safe != decoded
        self.record(name, safe.encode())
        if changed:
            self.notices.add(
                "Credential scrubbing changed displayed evidence; "
                "raw and display hashes differ."
            )
        return safe

    def record(self, name: str, scrubbed: bytes, display: bytes | None = None) -> None:
        """Bind raw bytes separately from scrubbed and optionally rendered bytes."""
        raw = self.read(name)
        self.evidence[name] = ReviewFileEvidence(
            raw_sha256=_digest(raw),
            scrubbed_sha256=_digest(scrubbed),
            display_sha256=None if display is None else _digest(display),
            raw_bytes=len(raw),
        )


def _verify_provenance(
    evidence: _Evidence, descriptor: ReviewDescriptor, required: tuple[str, ...]
) -> str:
    """Validate completion and every declared raw digest before rendering evidence."""
    provenance = _json(evidence.read(descriptor.provenance), "Provenance")
    completion = _json(evidence.read(descriptor.completion), "Completion")
    if (
        not isinstance(completion, dict)
        or completion.get(descriptor.completion_field)
        not in descriptor.completion_values
    ):
        raise ReviewArtifactError(
            "invalid_completion",
            "Final boundary does not declare an accepted completion",
        )
    if not isinstance(provenance, dict) or provenance.get("version") != 1:
        raise ReviewArtifactError("invalid_provenance", "Provenance version must be 1")
    if (
        not isinstance(provenance.get("task_id"), str)
        or not provenance["task_id"].strip()
        or not isinstance(provenance.get("sources"), list)
        or any(not isinstance(source, dict) for source in provenance["sources"])
    ):
        raise ReviewArtifactError(
            "invalid_provenance",
            "Provenance requires a task identity and source records",
        )
    baseline = provenance.get("baseline_sha256")
    if not isinstance(baseline, str) or baseline != _digest(
        evidence.read(descriptor.original)
    ):
        raise ReviewArtifactError(
            "invalid_provenance", "Original bytes do not match the declared baseline"
        )
    declared = provenance.get("output_sha256")
    if (
        not isinstance(declared, dict)
        or not set(required) - {descriptor.provenance} <= declared.keys()
    ):
        raise ReviewArtifactError(
            "invalid_provenance", "Provenance must hash every required output"
        )
    for name, expected in declared.items():
        if (
            not isinstance(name, str)
            or not isinstance(expected, str)
            or _HASH.fullmatch(expected) is None
        ):
            raise ReviewArtifactError(
                "invalid_provenance", "Provenance digest declaration is malformed"
            )
        if _digest(evidence.read(name)) != expected:
            raise ReviewArtifactError(
                "invalid_provenance", "Retained bytes disagree with a provenance digest"
            )
        payload = evidence.read(name)
        try:
            safe_payload = evidence.scrub(payload.decode("utf-8")).encode()
        except UnicodeDecodeError:
            safe_payload = evidence.scrub(payload.decode("latin-1")).encode("latin-1")
        evidence.record(name, safe_payload)
    return baseline


def prepare_review_artifacts(
    resolved: ResolvedTrialArtifacts,
    descriptor: ReviewDescriptor,
    *,
    scrubber: Callable[[str], str] = scrub,
) -> PreparedReviewArtifacts:
    """Prepare a complete immutable display from one already-authorized retained
    trial; blocking."""
    try:
        return _prepared_artifacts(resolved, descriptor, scrubber)
    except RecursionError as exc:
        # No retry can render this, so it is final instead of repeating every sweep.
        raise ReviewArtifactError(
            "unprocessable_output", "Review output is nested too deeply to render"
        ) from exc


def _prepared_artifacts(
    resolved: ResolvedTrialArtifacts,
    descriptor: ReviewDescriptor,
    scrubber: Callable[[str], str],
) -> PreparedReviewArtifacts:
    """Check the retained evidence, then render its documents and changes."""
    boundary, raw_result = _final_boundary(resolved, scrubber)
    root, raw_manifest = _retained_root(
        resolved, boundary, descriptor.artifact_root, scrubber
    )
    evidence = _Evidence(resolved, root, scrubber)
    required = (
        descriptor.original,
        descriptor.revised,
        descriptor.changes,
        descriptor.provenance,
        descriptor.completion,
    )
    for name in required:
        evidence.read(name)
    baseline = _verify_provenance(evidence, descriptor, required)
    documents = _render_documents(evidence, descriptor)
    changes = _json(
        evidence.text(descriptor.changes, structured=True).encode(), "Changes"
    )
    if not isinstance(changes, (dict, list)):
        raise ReviewArtifactError(
            "invalid_changes", "Changes must be a JSON object or array"
        )
    safe_provenance = _json(
        evidence.text(descriptor.provenance, structured=True).encode(), "Provenance"
    )
    safe_completion = _json(
        evidence.text(descriptor.completion, structured=True).encode(), "Completion"
    )
    evidence.notices.add(
        "Source and task labels in authored provenance are claims; "
        "host execution identity is authoritative."
    )
    return PreparedReviewArtifacts(
        policy_version=POLICY_VERSION,
        boundary=boundary.as_posix(),
        boundary_evidence={
            "result_sha256": _digest(raw_result),
            "manifest_sha256": _digest(raw_manifest),
        },
        baseline_sha256=baseline,
        documents=documents,
        document_sha256={
            name: _digest(document.encode()) for name, document in documents.items()
        },
        changes=changes,
        provenance=safe_provenance,
        completion=safe_completion,
        files=evidence.evidence,
        notices=tuple(sorted(evidence.notices)),
    )


async def review_scrubber(
    session: AsyncSession, secrets: SecretStore | None, job_id: UUID
) -> Callable[[str], str]:
    """The run's exact scrubber joined with its source agent run's for a regrade; the
    shape scrub the trial download routes use when either cannot be built."""
    # Not fail-open: `open_output_member_download` serves these files under `scrub`
    # alone to `trial_readable_to`, and review reads require the narrower
    # `trial_visible_to`, so this exposes nothing the reader cannot download.
    # Refusing here would strand a review on a deleted or unreadable credential.
    job = await session.get(JobSubmission, job_id)
    if job is None or secrets is None:
        return scrub
    job_ids = {job_id, job.source_agent_job_id or job_id}
    built = [await run_scrubber(session, secrets, item) for item in job_ids]
    scrubbers = [item for item in built if isinstance(item, Scrubber)]
    return Scrubber.combine(scrubbers) if len(scrubbers) == len(built) else scrub


async def prepare_trial_review_artifacts(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    descriptor: ReviewDescriptor,
    *,
    scrubber: Callable[[str], str] = scrub,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
) -> PreparedReviewArtifacts | None:
    """Authorize via the existing trial reader, then prepare outside transactions
    and close storage."""
    try:
        resolved = await resolve_trial_artifacts(
            session,
            principal,
            trial_id,
            storage=storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=None,
        )
    except LaneOutputUnavailable as exc:
        raise ReviewArtifactError(
            "unavailable_artifacts", "Review evidence could not be read"
        ) from exc
    if resolved is None:
        return None
    try:
        await session.close()
        # A cancel leaves this thread on a closed client: its reads fail, its result is
        # dropped and nothing was stored, so the next repair sweep prepares it again.
        return await asyncio.to_thread(
            prepare_review_artifacts, resolved, descriptor, scrubber=scrubber
        )
    finally:
        await resolved.aclose()
