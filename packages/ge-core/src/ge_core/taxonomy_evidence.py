"""Bounded, deterministic evidence extraction for controlled taxonomy."""

from __future__ import annotations

import json
import os
import stat
import tomllib
from collections.abc import Mapping, Sequence
from typing import cast

from ge_cli_core.harbor.task_instruction import resolve_instruction_path
from ge_core.layer_manifest import digest_bytes
from ge_core.task_taxonomy import TaxonomyEvidence
from ge_core.task_tree import ManifestPath, TaskPath

MAX_TAXONOMY_EVIDENCE_FILE_BYTES = 32_768
_MAX_LIST_ITEMS = 32
_MAX_PAIR_NAME = 128
_MAX_PAIR_VALUE = 512
_MAX_TOOL_NAME = 256
_SCALAR_LIMITS = {
    "title": 512,
    "summary": 2_048,
    "instructions": 8_192,
    "readme": 8_192,
}


class TaxonomyEvidenceError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _regular_prefix(path: TaskPath, limit: int) -> tuple[bytes, bool]:
    """At most *limit* leading bytes of a regular file, and whether it was longer."""
    if isinstance(path, ManifestPath):
        if not path.is_file():
            raise FileNotFoundError(path.as_posix())
        data = path.read_verified_prefix(limit + 1)
        return data[:limit], len(data) > limit
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor: int | None = None
    try:
        descriptor = os.open(cast("os.PathLike[str]", path), flags)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("taxonomy evidence is not a regular file")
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
    return raw[:limit], metadata.st_size > limit or len(raw) > limit


def _bounded_text(path: TaskPath, *, required: bool = False) -> str:
    """The leading bytes of *path* as text; empty when absent unless *required*."""
    try:
        raw, truncated = _regular_prefix(path, MAX_TAXONOMY_EVIDENCE_FILE_BYTES)
    except FileNotFoundError as exc:
        if not required:
            return ""
        raise TaxonomyEvidenceError("taxonomy_evidence_missing") from exc
    except OSError as exc:
        raise TaxonomyEvidenceError("taxonomy_evidence_invalid") from exc
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        return f"{text}\n[truncated at {MAX_TAXONOMY_EVIDENCE_FILE_BYTES} bytes]\n"
    return text


def taxonomy_evidence_from_bundle(
    bundle: TaskPath,
    *,
    task_id: str,
    benchmark_id: str,
    title: str,
    summary: str,
    source_labels: Sequence[tuple[str, str]] = (),
    declared_tools: Sequence[str] = (),
    runtime_shape: Sequence[tuple[str, str]] = (),
) -> TaxonomyEvidence:
    """The bounded classifier evidence read from a task bundle."""
    runtime = list(runtime_shape)
    task_toml = _bounded_text(bundle / "task.toml", required=True)
    try:
        parsed = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError:
        parsed = {}
    environment = parsed.get("environment")
    if isinstance(environment, Mapping):
        runtime.extend(
            (str(key), str(value))
            for key, value in environment.items()
            if isinstance(key, str) and isinstance(value, (str, int, float, bool))
        )
    instruction_path = resolve_instruction_path(bundle)
    if instruction_path is None:
        raise TaxonomyEvidenceError("taxonomy_evidence_missing")
    return TaxonomyEvidence(
        task_id=task_id,
        benchmark_id=benchmark_id,
        title=title,
        summary=summary,
        instructions=_bounded_text(instruction_path, required=True),
        readme=_bounded_text(bundle / "README.md"),
        source_labels=tuple(source_labels),
        declared_tools=tuple(declared_tools),
        runtime_shape=tuple(sorted(runtime)),
    )


def _bounded_pairs(values: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    rows = (
        {
            "name": name[:_MAX_PAIR_NAME],
            "value": value[:_MAX_PAIR_VALUE],
        }
        for name, value in values
    )
    return sorted(rows, key=lambda row: (row["name"], row["value"]))[:_MAX_LIST_ITEMS]


def taxonomy_classifier_record(evidence: TaxonomyEvidence) -> dict[str, object]:
    """Return the exact identity-free evidence record sent to classifiers."""
    record: dict[str, object] = {
        name: getattr(evidence, name)[:limit] for name, limit in _SCALAR_LIMITS.items()
    }
    record["source_labels"] = _bounded_pairs(evidence.source_labels)
    record["declared_tools"] = sorted(
        value[:_MAX_TOOL_NAME] for value in evidence.declared_tools
    )[:_MAX_LIST_ITEMS]
    record["runtime_shape"] = _bounded_pairs(evidence.runtime_shape)
    return record


def taxonomy_evidence_digest(evidence: TaxonomyEvidence) -> str:
    raw = (
        json.dumps(
            taxonomy_classifier_record(evidence), separators=(",", ":"), sort_keys=True
        ).encode()
        + b"\n"
    )
    return digest_bytes(raw)


__all__ = [
    "TaxonomyEvidenceError",
    "taxonomy_classifier_record",
    "taxonomy_evidence_digest",
    "taxonomy_evidence_from_bundle",
]
