"""Per-PR attestation files: a PR records its stamps beside the notes, not in them.
Each YAML file under `<okf>/attestations/` lists records, one file per PR."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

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


def attest_stem(name: str) -> str:
    """The part of a PR's file name after its date, for a PR named *name*."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "pr"
    # The hash keeps names that slug alike (`okf/foo`, `okf-foo`) in files of their own.
    tag = hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()[:6]
    return f"{slug}-{tag}"


def file_stem(file_name: str) -> str | None:
    """The stem of a dated attestation file name, or None for any other name."""
    dated = re.fullmatch(r"\d{4}-\d{2}-\d{2}-(.+)\.yaml", file_name)
    return dated[1] if dated else None


def attestation_path(okf_dir: Path, name: str, today: date | None = None) -> Path:
    """The file one PR (named *name*, usually its branch) writes its records to."""
    stem = attest_stem(name)
    folder = okf_dir / ATTESTATIONS_DIR
    # A branch keeps the file it started, whatever day it records on.
    for held in sorted(folder.glob(f"????-??-??-{stem}.yaml")):
        return held
    stamp = (today or datetime.now(UTC).date()).isoformat()
    return folder / f"{stamp}-{stem}.yaml"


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


@contextmanager
def write_lock(workspace: Path) -> Iterator[None]:
    """Serialize attestation file updates across commands in one repository."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    lock_root = Path(result.stdout.strip()) if result.returncode == 0 else workspace
    lock_name = (
        "ge-okf-attest.lock" if result.returncode == 0 else ".ge-okf-attest.lock"
    )
    lock_path = lock_root / lock_name
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def retract_records(
    text: str,
    source: str,
    note_names: list[str],
    by: str,
    at: datetime,
    selector: str,
    method: str,
    details: str | None,
) -> tuple[str | None, str | None]:
    """Return canonical text with each exact confirming reread retracted."""
    records, problems = parse_records(text, source)
    if problems:
        return None, f"cannot retract from invalid file {source}."

    document = yaml.compose(text)
    canonical_source = text
    canonical_format = False
    if isinstance(document, SequenceNode) and len(document.value) == len(records):
        canonical_format = True
        for entry, record in reversed(list(zip(document.value, records, strict=True))):
            at_nodes = (
                [
                    value
                    for key, value in entry.value
                    if isinstance(key, ScalarNode) and key.value == "at"
                ]
                if isinstance(entry, MappingNode)
                else []
            )
            at_node = at_nodes[0] if len(at_nodes) == 1 else None
            if not isinstance(at_node, ScalarNode) or not (
                entry.start_mark.index
                <= at_node.start_mark.index
                < at_node.end_mark.index
                <= entry.end_mark.index
            ):
                canonical_format = False
                break
            raw_at = text[at_node.start_mark.index : at_node.end_mark.index]
            simple_at = (at_node.style is None and raw_at == at_node.value) or (
                at_node.style in ('"', "'")
                and at_node.start_mark.line == at_node.end_mark.line
                and raw_at.startswith(at_node.style)
                and raw_at.endswith(at_node.style)
            )
            if not simple_at:
                canonical_format = False
                break
            rendered_at = json.dumps(format_timestamp(record.at))
            canonical_source = (
                canonical_source[: at_node.start_mark.index]
                + rendered_at
                + canonical_source[at_node.end_mark.index :]
            )
    if not canonical_format or canonical_source != "".join(
        render_record(record) for record in records
    ):
        return (
            None,
            f"cannot safely retract from non-canonical attestation file {source}.",
        )

    updated = list(records)
    for note_name in dict.fromkeys(note_names):
        matches = [
            index
            for index, record in enumerate(records)
            if record.note == note_name
            and record.by == by
            and record.at == at
            and record.kind == "reread"
        ]
        if len(matches) != 1 or records[matches[0]].status not in CONFIRMING:
            return None, f"no unique confirming reread for {note_name} at {selector}."
        index = matches[0]
        record = records[index]
        reason = f"Retraction: {method}"
        if details and details.strip():
            reason = f"{reason}\n{details.strip()}"
        updated[index] = replace(
            record,
            status="unknown",
            details="\n".join(part for part in (record.details, reason) if part),
        )
    return "".join(render_record(record) for record in updated), None
