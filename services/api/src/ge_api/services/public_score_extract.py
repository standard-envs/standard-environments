"""Write the versioned public score artifact and coverage report."""

from __future__ import annotations

import json
from contextlib import ExitStack, suppress
from dataclasses import asdict, fields
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISREG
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


def _stage_text(path: Path, text: str, cleanup: ExitStack) -> Path:
    """Write a temporary artifact with the mode of any existing regular file."""
    existing_mode = None
    with suppress(FileNotFoundError):
        existing_mode = path.lstat().st_mode
    if existing_mode is not None and S_ISDIR(existing_mode):
        raise IsADirectoryError(f"public score destination is a directory: {path}")

    with NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as file:
        temporary = Path(file.name)
        cleanup.callback(temporary.unlink, missing_ok=True)
        file.write(text)
    if existing_mode is not None and S_ISREG(existing_mode):
        temporary.chmod(S_IMODE(existing_mode) & 0o777)
    return temporary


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
    destinations = [(output, snapshots)]
    if report_json is not None:
        destinations.append((report_json, report))
    with ExitStack() as cleanup:
        staged = [
            (_stage_text(path, text, cleanup), path) for path, text in destinations
        ]
        for temporary, path in staged:
            temporary.replace(path)
    return report
