"""Per-PR attestation files: a PR records its stamps beside the notes, not in them.
Each YAML file under `<okf>/attestations/` lists records, one file per PR."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

ATTESTATIONS_DIR = "attestations"
KINDS = ("reread", "dependency-only")
STATUSES = ("pass", "warning", "unknown", "fail")
#: Statuses that claim a check passed; the graph's trust tier counts only these.
CONFIRMING = ("pass", "warning")
REREAD_STATUSES = (*CONFIRMING, "unknown")
DEPENDENCY_PREFIX = "Dependency-only:"


@dataclass(frozen=True)
class AttestationRecord:
    """One stamp: who looked at which note, when, how, and with what verdict."""

    note: str
    by: str
    at: datetime
    kind: str
    status: str
    method: str
    details: str | None
    source_file: str


@dataclass(frozen=True)
class AttestationProblem:
    """A record or file that breaks the attestation contract."""

    source_file: str
    message: str


def parse_timestamp(value: Any) -> datetime | None:
    """A record timestamp as an aware datetime, assuming UTC when it has no zone."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    return None


def format_timestamp(value: datetime) -> str:
    """An aware timestamp as ISO UTC text, retaining fractional seconds."""
    return value.astimezone(UTC).isoformat(timespec="auto").replace("+00:00", "Z")


def _text(entry: dict[str, Any], key: str) -> str:
    """A record's string field, empty when absent or not a string."""
    value = entry.get(key)
    return value.strip() if isinstance(value, str) else ""


def _faults(entry: dict[str, Any]) -> list[str]:
    """What is wrong with one record's fields, empty when it is valid."""
    faults = [
        f"needs a non-empty `{k}`"
        for k in ("note", "by", "method")
        if not _text(entry, k)
    ]
    kind, status, method = (
        _text(entry, "kind"),
        _text(entry, "status"),
        _text(entry, "method"),
    )
    if parse_timestamp(entry.get("at")) is None:
        faults.append("needs `at` as an ISO date or time")
    if kind not in KINDS:
        faults.append(f"`kind` must be one of {', '.join(KINDS)}")
    if status not in STATUSES:
        faults.append(f"`status` must be one of {', '.join(STATUSES)}")
    if kind == "dependency-only" and (
        status != "unknown"
        or not method.startswith(DEPENDENCY_PREFIX)
        or not method.removeprefix(DEPENDENCY_PREFIX).strip()
    ):
        faults.append(
            f"a dependency-only record is `unknown` with a `{DEPENDENCY_PREFIX}` method"
        )
    if kind == "reread" and status not in REREAD_STATUSES:
        allowed = ", ".join(f"`{item}`" for item in REREAD_STATUSES)
        faults.append(f"a reread record has one of: {allowed}")
    if kind == "reread" and method.startswith(DEPENDENCY_PREFIX):
        faults.append(f"a reread record's method does not start `{DEPENDENCY_PREFIX}`")
    return faults


def parse_records(
    text: str, source: str
) -> tuple[list[AttestationRecord], list[AttestationProblem]]:
    """Valid records of one attestation file's *text*, and the faults in the rest."""
    records: list[AttestationRecord] = []
    problems: list[AttestationProblem] = []
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as exc:
        # PyYAML raises ValueError, not YAMLError, for a date like 2026-02-30.
        return records, [AttestationProblem(source, f"cannot be read: {exc}")]
    if not isinstance(data, list) or not data:
        return records, [AttestationProblem(source, "must be a non-empty list")]
    for position, entry in enumerate(data, start=1):
        faults = _faults(entry) if isinstance(entry, dict) else ["is not a mapping"]
        problems.extend(
            AttestationProblem(source, f"record {position}: {fault}")
            for fault in faults
        )
        if not faults:
            details = entry.get("details")
            records.append(
                AttestationRecord(
                    _text(entry, "note"),
                    _text(entry, "by"),
                    parse_timestamp(entry["at"]) or datetime.now(UTC),
                    _text(entry, "kind"),
                    _text(entry, "status"),
                    _text(entry, "method"),
                    details if isinstance(details, str) and details else None,
                    source,
                )
            )
    return records, problems


def load_attestations(
    okf_dir: Path,
) -> tuple[list[AttestationRecord], list[AttestationProblem]]:
    """Valid records of the bundle's attestation files, and the faults in the rest."""
    records: list[AttestationRecord] = []
    problems: list[AttestationProblem] = []
    folder = okf_dir / ATTESTATIONS_DIR
    if folder.is_symlink() or (
        folder.exists() and folder.resolve().parent != okf_dir.resolve()
    ):
        # Nothing is listed or read through a link that leaves the bundle.
        source = folder.relative_to(okf_dir.parent).as_posix()
        return records, [AttestationProblem(source, "is a symlink and is not read")]
    for path in sorted(folder.glob("*.yaml")):
        source = path.relative_to(okf_dir.parent).as_posix()
        if path.is_symlink():
            # Never read through a planted link: its contents could reach a report.
            problems.append(AttestationProblem(source, "is a symlink and is not read"))
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(AttestationProblem(source, f"cannot be read: {exc}"))
            continue
        found, faults = parse_records(text, source)
        records.extend(found)
        problems.extend(faults)
    return records, problems


def attestation_path(okf_dir: Path, name: str, today: date | None = None) -> Path:
    """The file one PR (named *name*, usually its branch) writes its records to."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "pr"
    # The hash keeps names that slug alike (`okf/foo`, `okf-foo`) in files of their own.
    tag = hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()[:6]
    folder = okf_dir / ATTESTATIONS_DIR
    # A branch keeps the file it started, whatever day it records on.
    for held in sorted(folder.glob(f"????-??-??-{slug}-{tag}.yaml")):
        return held
    stamp = (today or datetime.now(UTC).date()).isoformat()
    return folder / f"{stamp}-{slug}-{tag}.yaml"


def render_record(record: AttestationRecord) -> str:
    """One record as YAML list lines, strings double-quoted (JSON strings are YAML)."""
    at = format_timestamp(record.at)
    lines = [
        f"- note: {json.dumps(record.note)}",
        f"  by: {json.dumps(record.by)}",
        f"  at: {json.dumps(at)}",
        f"  kind: {record.kind}",
        f"  status: {record.status}",
        f"  method: {json.dumps(record.method)}",
    ]
    if record.details:
        lines.append(f"  details: {json.dumps(record.details)}")
    return "\n".join(lines) + "\n"
