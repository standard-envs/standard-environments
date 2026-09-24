"""Crash-safe operator journal and OpenRouter budget metadata for taxonomy."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx


class ControlledTaxonomyRolloutRefused(ValueError):
    pass


class ControlledTaxonomyAccountingBlocked(ControlledTaxonomyRolloutRefused):
    pass


@dataclass(frozen=True, slots=True)
class OpenRouterKeyMetadata:
    label: str
    limit: Decimal
    limit_remaining: Decimal
    usage: Decimal
    limit_reset: str | None


def _decimal(value: object, *, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ControlledTaxonomyRolloutRefused(f"invalid OpenRouter {field}")
    parsed = Decimal(value)
    if not parsed.is_finite() or parsed < 0:
        raise ControlledTaxonomyRolloutRefused(f"invalid OpenRouter {field}")
    return parsed


async def fetch_openrouter_key_metadata(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    base_url: str = "https://openrouter.ai",
) -> OpenRouterKeyMetadata:
    response = await client.get(
        f"{base_url.rstrip('/')}/api/v1/key",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=15,
    )
    response.raise_for_status()
    try:
        document = json.loads(response.content, parse_float=Decimal)
        data = document["data"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ControlledTaxonomyRolloutRefused(
            "invalid OpenRouter current-key response"
        ) from exc
    if not isinstance(data, Mapping):
        raise ControlledTaxonomyRolloutRefused(
            "invalid OpenRouter current-key response"
        )
    label = data.get("label")
    if not isinstance(label, str) or not label:
        raise ControlledTaxonomyRolloutRefused("OpenRouter key label is missing")
    if data.get("limit") is None:
        raise ControlledTaxonomyRolloutRefused("OpenRouter taxonomy key is uncapped")
    limit = _decimal(data["limit"], field="limit")
    remaining = _decimal(data.get("limit_remaining"), field="limit_remaining")
    usage = _decimal(data.get("usage"), field="usage")
    reset = data.get("limit_reset")
    if reset is not None and not isinstance(reset, str):
        raise ControlledTaxonomyRolloutRefused("invalid OpenRouter limit_reset")
    return OpenRouterKeyMetadata(
        label=label,
        limit=limit,
        limit_remaining=remaining,
        usage=usage,
        limit_reset=reset,
    )


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return value


class ControlledTaxonomyJournal:
    def __init__(self, path: Path, identity: Mapping[str, object]) -> None:
        if path.is_symlink() or path.parent.is_symlink() or not path.parent.is_dir():
            raise ControlledTaxonomyRolloutRefused("unsafe taxonomy report path")
        self.path = path
        normalized = _jsonable(identity)
        if not isinstance(normalized, dict):
            raise ControlledTaxonomyRolloutRefused("invalid taxonomy report identity")
        self.identity = normalized
        self.records, repair_needed = self._load()
        if self.records:
            self._validate_records()
            header = self.records[0]
            existing = header.get("identity")
            if not isinstance(existing, dict):
                raise ControlledTaxonomyRolloutRefused(
                    "taxonomy report identity does not match this operation"
                )
            expected = dict(self.identity)
            expected["starting_usage"] = existing.get("starting_usage")
            if header.get("type") != "header":
                raise ControlledTaxonomyRolloutRefused(
                    "taxonomy report identity does not match this operation"
                )
            differences = {
                key
                for key in existing.keys() | expected.keys()
                if existing.get(key) != expected.get(key)
            }
            if differences == {"provider_limit_reset"}:
                raise ControlledTaxonomyAccountingBlocked(
                    "OpenRouter key reset changed for the taxonomy report"
                )
            if differences:
                raise ControlledTaxonomyRolloutRefused(
                    "taxonomy report identity does not match this operation"
                )
            self.identity = existing
            if repair_needed:
                self._replace()
        else:
            self.records = [{"type": "header", "identity": self.identity}]
            self._replace()

    def _load(self) -> tuple[list[dict[str, Any]], bool]:
        if not self.path.exists():
            return [], False
        records: list[dict[str, Any]] = []
        repair_needed = False
        try:
            lines = self.path.read_bytes().splitlines(keepends=True)
            if not lines:
                raise ValueError
            for index, line in enumerate(lines):
                final = index == len(lines) - 1
                if final and not line.endswith(b"\n"):
                    repair_needed = True
                    break
                try:
                    value = json.loads(line)
                except (UnicodeDecodeError, ValueError):
                    if final:
                        repair_needed = True
                        break
                    raise
                if not isinstance(value, dict):
                    raise ValueError
                records.append(value)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ControlledTaxonomyRolloutRefused(
                "taxonomy report is not valid JSONL"
            ) from exc
        if not records:
            raise ControlledTaxonomyRolloutRefused("taxonomy report is not valid JSONL")
        return records, repair_needed

    @staticmethod
    def _record_int(record: Mapping[str, Any], field: str) -> int:
        value = record.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ControlledTaxonomyRolloutRefused(f"invalid taxonomy journal {field}")
        return value

    @staticmethod
    def _record_decimal(record: Mapping[str, Any], field: str) -> Decimal:
        value = record.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ControlledTaxonomyRolloutRefused(f"invalid taxonomy journal {field}")
        try:
            parsed = Decimal(str(value))
        except ArithmeticError:
            raise ControlledTaxonomyRolloutRefused(
                f"invalid taxonomy journal {field}"
            ) from None
        if not parsed.is_finite() or parsed < 0:
            raise ControlledTaxonomyRolloutRefused(f"invalid taxonomy journal {field}")
        return parsed

    def _validate_records(self) -> None:
        if self.records[0].get("type") != "header":
            raise ControlledTaxonomyRolloutRefused("taxonomy report is not valid JSONL")
        started: set[int] = set()
        selected_by_batch: dict[int, int] = {}
        terminal: set[int] = set()
        last_started = 0
        terminal_types = {
            "batch_completed",
            "batch_reconciled",
            "batch_retryable",
        }
        classified: set[int] = set()
        for index, record in enumerate(self.records):
            kind = record.get("type")
            if index == 0:
                continue
            if kind == "summary":
                self._record_decimal(record, "cost_usd")
                continue
            if kind not in {"batch_started", "batch_classified", *terminal_types}:
                raise ControlledTaxonomyRolloutRefused(
                    "taxonomy report is not valid JSONL"
                )
            batch = self._record_int(record, "batch")
            if batch < 1:
                raise ControlledTaxonomyRolloutRefused("invalid taxonomy journal batch")
            if kind == "batch_started":
                task_ids = record.get("task_ids")
                if (
                    batch <= last_started
                    or batch in started
                    or not isinstance(task_ids, list)
                ):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal batch sequence"
                    )
                try:
                    parsed_task_ids = [UUID(value) for value in task_ids]
                except (AttributeError, TypeError, ValueError):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal task identities"
                    ) from None
                if len(set(parsed_task_ids)) != len(parsed_task_ids):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal task identities"
                    )
                raw_baseline = record.get("baseline_assignments", {})
                if not isinstance(raw_baseline, dict) or not all(
                    isinstance(task_id, str)
                    and task_id in task_ids
                    and isinstance(classification_ids, list)
                    and len(classification_ids) == len(set(classification_ids))
                    and all(isinstance(value, str) for value in classification_ids)
                    for task_id, classification_ids in raw_baseline.items()
                ):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal baseline assignments"
                    )
                try:
                    for classification_ids in raw_baseline.values():
                        for value in classification_ids:
                            UUID(value)
                except ValueError:
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal baseline assignments"
                    ) from None
                self._record_decimal(record, "provider_usage")
                started.add(batch)
                selected_by_batch[batch] = len(task_ids)
                last_started = batch
                continue
            if batch not in started or batch in terminal:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal batch sequence"
                )
            selected = self._record_int(record, "selected")
            if selected > selected_by_batch[batch]:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal selected count"
                )
            self._record_decimal(record, "cost_usd")
            if kind == "batch_classified":
                if batch in classified:
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal batch sequence"
                    )
                committed = self._record_int(record, "committed")
                report = record.get("report")
                if committed > selected or not isinstance(report, dict):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal classified checkpoint"
                    )
                classified.add(batch)
                continue
            if kind == "batch_completed":
                committed = self._record_int(record, "committed")
                if committed > selected:
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal committed count"
                    )
            elif kind == "batch_reconciled":
                assigned = self._record_int(record, "assigned")
                if assigned > selected:
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal assigned count"
                    )
            terminal.add(batch)

    def _fsync_parent(self) -> None:
        descriptor = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _replace(self) -> None:
        document = "".join(
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            for record in self.records
        )
        descriptor, temporary = tempfile.mkstemp(
            dir=self.path.parent,
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(document)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            self._fsync_parent()
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def append(self, record: Mapping[str, object]) -> None:
        normalized = _jsonable(record)
        if not isinstance(normalized, dict):
            raise ControlledTaxonomyRolloutRefused("invalid taxonomy journal record")
        line = (
            json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP or self.path.is_symlink():
                raise ControlledTaxonomyRolloutRefused(
                    "unsafe taxonomy report path"
                ) from exc
            raise
        opened = os.fstat(descriptor)
        current = os.stat(self.path, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or (opened.st_dev, opened.st_ino) != (
            current.st_dev,
            current.st_ino,
        ):
            os.close(descriptor)
            raise ControlledTaxonomyRolloutRefused("unsafe taxonomy report path")
        try:
            offset = 0
            while offset < len(line):
                written = os.write(descriptor, line[offset:])
                if written == 0:
                    raise OSError("taxonomy journal append made no progress")
                offset += written
            os.fsync(descriptor)
            current = os.stat(self.path, follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode) or (opened.st_dev, opened.st_ino) != (
                current.st_dev,
                current.st_ino,
            ):
                raise ControlledTaxonomyRolloutRefused("unsafe taxonomy report path")
        finally:
            os.close(descriptor)
        self.records.append(normalized)

    @property
    def cumulative_cost_usd(self) -> Decimal:
        return sum(
            (
                Decimal(record["cost_usd"])
                for record in self.records
                if record.get("type")
                in {"batch_completed", "batch_retryable", "batch_reconciled"}
            ),
            start=Decimal(0),
        )

    @property
    def processed_tasks(self) -> int:
        return sum(self._committed_tasks(record) for record in self.records)

    @staticmethod
    def _committed_tasks(record: Mapping[str, Any]) -> int:
        if record.get("type") == "batch_completed":
            return int(record.get("committed", 0))
        if record.get("type") == "batch_reconciled":
            return int(record.get("committed", record.get("assigned", 0)))
        return 0

    @property
    def attempted_tasks(self) -> int:
        return sum(
            int(record.get("selected", 0))
            for record in self.records
            if record.get("type")
            in {"batch_completed", "batch_retryable", "batch_reconciled"}
        )

    @property
    def next_batch(self) -> int:
        return 1 + max(
            (int(record.get("batch", 0)) for record in self.records),
            default=0,
        )

    @property
    def open_batch(self) -> dict[str, Any] | None:
        terminal = {
            int(record["batch"])
            for record in self.records
            if record.get("type")
            in {"batch_completed", "batch_retryable", "batch_reconciled"}
            and "batch" in record
        }
        for record in reversed(self.records):
            if (
                record.get("type") == "batch_started"
                and int(record["batch"]) not in terminal
            ):
                return record
        return None

    @property
    def classified_batch(self) -> dict[str, Any] | None:
        opened = self.open_batch
        if opened is None:
            return None
        batch = int(opened["batch"])
        for record in reversed(self.records):
            if (
                record.get("type") == "batch_classified"
                and int(record.get("batch", 0)) == batch
            ):
                return record
        return None

    @property
    def completed_task_ids(self) -> tuple[UUID, ...]:
        completed: set[UUID] = set()
        terminal_batches = {
            int(record["batch"])
            for record in self.records
            if record.get("type") in {"batch_completed", "batch_reconciled"}
        }
        for record in self.records:
            if (
                record.get("type") != "batch_classified"
                or int(record.get("batch", 0)) not in terminal_batches
            ):
                continue
            report = record.get("report")
            tasks = report.get("tasks") if isinstance(report, dict) else None
            if not isinstance(tasks, list):
                continue
            for task in tasks:
                if not isinstance(task, dict) or task.get("status") not in {
                    "accepted",
                    "already_assigned",
                }:
                    continue
                try:
                    completed.add(UUID(task["task_id"]))
                except (KeyError, TypeError, ValueError):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal classified checkpoint"
                    ) from None
        return tuple(sorted(completed, key=str))

    @property
    def last_provider_usage(self) -> Decimal:
        for record in reversed(self.records):
            if (
                record.get("type")
                in {
                    "batch_completed",
                    "batch_reconciled",
                    "batch_retryable",
                }
                and "provider_usage" in record
            ):
                return Decimal(str(record["provider_usage"]))
        return Decimal(str(self.identity["starting_usage"]))


__all__ = [
    "ControlledTaxonomyAccountingBlocked",
    "ControlledTaxonomyJournal",
    "ControlledTaxonomyRolloutRefused",
    "OpenRouterKeyMetadata",
    "fetch_openrouter_key_metadata",
]
