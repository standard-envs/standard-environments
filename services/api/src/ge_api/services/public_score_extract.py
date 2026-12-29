"""Write the versioned public score artifact and coverage report."""

from __future__ import annotations

import json
from dataclasses import asdict, fields
from pathlib import Path
from tempfile import NamedTemporaryFile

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


def _replace_text(path: Path, text: str) -> None:
    """Write a complete local artifact before replacing its destination."""
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            file.write(text)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def extract_public_scores(
    spec: PublicScoreSourceSpec,
    artifact: Path,
    output: Path,
    *,
    report_json: Path | None = None,
) -> str:
    """Extract a verified source locally and return the serialized coverage report."""
    paths = [artifact.resolve(), output.resolve()]
    if report_json is not None:
        paths.append(report_json.resolve())
    if len(paths) != len(set(paths)):
        raise ValueError("input, output, and report paths must be distinct")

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
    _replace_text(output, snapshots)
    if report_json is not None:
        _replace_text(report_json, report)
    return report
