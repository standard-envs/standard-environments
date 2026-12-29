"""Render public score snapshots and coverage for an artifact consumer."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from ge_api.services.public_score_adapters import (
    TaskPublicScoreSnapshotRecord,
    resolve_public_score_adapter,
)
from ge_api.services.public_score_registry import PublicScoreSourceSpec

_SCHEMA_VERSION = 1


def _json_line(payload: object) -> str:
    """Render a stable UTF-8 JSON line with finite values."""
    return (
        json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )


def _snapshot_json(record: TaskPublicScoreSnapshotRecord) -> str:
    """Encode the complete flat snapshot with its read-only score map."""
    payload = {item.name: getattr(record, item.name) for item in fields(record)}
    payload["schema_version"] = _SCHEMA_VERSION
    payload["per_model_scores"] = dict(record.per_model_scores)
    return _json_line(payload)


@dataclass(frozen=True)
class PublicScoreExport:
    """Hold the versioned JSONL and report rendered for local extraction."""

    jsonl: str
    report_json: str


def extract_public_scores(
    spec: PublicScoreSourceSpec, artifact: Path
) -> PublicScoreExport:
    """Read a local source and render its versioned snapshots and coverage report."""
    source = spec.source()
    result = resolve_public_score_adapter(spec.adapter_id)(
        artifact, source, mapping=spec.field_map, harbor=spec.harbor_options
    )
    snapshots = "".join(_snapshot_json(record) for record in result.records)
    report = _json_line(
        {
            "schema_version": _SCHEMA_VERSION,
            "source_adapter": spec.adapter_id,
            **asdict(source),
            **asdict(result.summary),
        }
    )
    return PublicScoreExport(jsonl=snapshots, report_json=report)
