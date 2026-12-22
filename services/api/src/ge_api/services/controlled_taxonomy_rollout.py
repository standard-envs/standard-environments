"""Crash-safe operator journal and OpenRouter budget metadata for taxonomy."""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import stat
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from enum import IntEnum
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from ge_api.services.controlled_taxonomy_reports import (
    ControlledBackfillAssignmentReport,
    ControlledBackfillTaskReport,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.openrouter_taxonomy import OpenRouterStructuredTaxonomyClassifier
from ge_core.adapters.subscription_taxonomy import SubscriptionTaxonomyClassifier
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.task_taxonomy import parse_subscription_routes

_TERMINAL_RECORD_TYPES = frozenset(
    {"batch_completed", "batch_reconciled", "batch_retryable"}
)
_MUTABLE_IDENTITY_FIELDS = frozenset(
    {"max_cost_usd", "provider_limit", "provider_limit_reset"}
)


class TaxonomyExit(IntEnum):
    """Shared operator outcomes for both taxonomy budget modes."""

    COMPLETE = 0
    INVALID = 2
    INCOMPLETE = 3
    UNRESOLVED = 4
    BUDGET_EXHAUSTED = 5
    LOCKED = 6
    ACCOUNTING_BLOCKED = 7
    RETRYABLE = 75


class TaxonomyRouteNotConfigured(ValueError):
    """The paid classifier has no usable credential; the text names the setting."""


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


@dataclass(slots=True)
class _JournalValidationState:
    started: set[int]
    selected_by_batch: dict[int, int]
    terminal: set[int]
    last_started: int
    classified: set[int]
    accounting_blocked: set[int]
    started_task_ids_by_batch: dict[int, set[str]]
    worklist: set[str] | None
    skipped_worklist_task_ids: set[str]
    classified_task_ids_by_batch: dict[int, set[str]]
    completed_classified_task_ids_by_batch: dict[int, set[str]]
    completed_task_ids: set[str]
    attempted_task_ids: set[str]

    @classmethod
    def empty(cls) -> _JournalValidationState:
        return cls(
            started=set(),
            selected_by_batch={},
            terminal=set(),
            last_started=0,
            classified=set(),
            accounting_blocked=set(),
            started_task_ids_by_batch={},
            worklist=None,
            skipped_worklist_task_ids=set(),
            classified_task_ids_by_batch={},
            completed_classified_task_ids_by_batch={},
            completed_task_ids=set(),
            attempted_task_ids=set(),
        )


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
    def __init__(
        self,
        path: Path,
        identity: Mapping[str, object],
        *,
        acknowledge_accounting_change: bool = False,
    ) -> None:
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
            header_identity = header.get("identity")
            if not isinstance(header_identity, dict):
                raise ControlledTaxonomyRolloutRefused(
                    "taxonomy report identity does not match this operation"
                )
            existing = self._effective_identity(header_identity)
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
            immutable_differences = differences - _MUTABLE_IDENTITY_FIELDS
            if immutable_differences:
                raise ControlledTaxonomyRolloutRefused(
                    "taxonomy report identity does not match this operation"
                )
            if (
                "provider_limit_reset" in differences
                and not acknowledge_accounting_change
            ):
                raise ControlledTaxonomyAccountingBlocked(
                    "OpenRouter key reset changed for the taxonomy report"
                )
            self.identity = existing
            if repair_needed:
                self._replace()
            if differences:
                changes = {key: expected.get(key) for key in differences}
                record: dict[str, object] = {
                    "type": "identity_changed",
                    "changes": changes,
                }
                if "provider_limit_reset" in differences:
                    record["provider_usage"] = normalized.get("starting_usage")
                self.append(record)
                self.identity.update(changes)
        else:
            self.records = [{"type": "header", "identity": self.identity}]
            self._replace()
            self._validate_records()

    def _effective_identity(self, header_identity: Mapping[str, Any]) -> dict[str, Any]:
        identity = dict(header_identity)
        for record in self.records:
            if record.get("type") != "identity_changed":
                continue
            changes = record.get("changes")
            if isinstance(changes, Mapping):
                identity.update(changes)
        return identity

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

    @classmethod
    def _task_report(cls, value: object) -> ControlledBackfillTaskReport:
        if not isinstance(value, Mapping):
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal task report"
            )
        try:
            task_id = str(UUID(value["task_id"]))
            evidence_digest = value["evidence_digest"]
            status = value["status"]
            resolved_model = value["resolved_model"]
            fallback_reason = value.get("fallback_reason")
            reused = value["reused"]
            model_calls = value["model_calls"]
            input_tokens = value["input_tokens"]
            output_tokens = value["output_tokens"]
            cost_complete = value["cost_complete"]
            request_ids = value["request_ids"]
            raw_assignments = value["assignments"]
            classification_id = value.get("classification_id")
        except (KeyError, TypeError, ValueError) as exc:
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal task report"
            ) from exc
        if (
            not isinstance(evidence_digest, str)
            or not isinstance(status, str)
            or not isinstance(resolved_model, str)
            or (fallback_reason is not None and not isinstance(fallback_reason, str))
            or not isinstance(reused, bool)
            or isinstance(model_calls, bool)
            or not isinstance(model_calls, int)
            or model_calls < 0
            or isinstance(input_tokens, bool)
            or not isinstance(input_tokens, int)
            or input_tokens < 0
            or isinstance(output_tokens, bool)
            or not isinstance(output_tokens, int)
            or output_tokens < 0
            or not isinstance(cost_complete, bool)
            or not isinstance(request_ids, list)
            or not all(isinstance(request_id, str) for request_id in request_ids)
            or not isinstance(raw_assignments, list)
            or not (classification_id is None or isinstance(classification_id, str))
        ):
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal task report"
            )
        assignments: list[ControlledBackfillAssignmentReport] = []
        for assignment in raw_assignments:
            if not isinstance(assignment, Mapping):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal task report"
                )
            axis = assignment.get("axis")
            key = assignment.get("key")
            confidence = assignment.get("confidence")
            primary = assignment.get("primary")
            if (
                not isinstance(axis, str)
                or not isinstance(key, str)
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence)
                or not 0 <= confidence <= 1
                or not isinstance(primary, bool)
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal task report"
                )
            assignments.append(
                ControlledBackfillAssignmentReport(
                    axis=axis,
                    key=key,
                    confidence=float(confidence),
                    primary=primary,
                )
            )
        try:
            parsed_classification_id = (
                None if classification_id is None else str(UUID(classification_id))
            )
        except ValueError:
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal task report"
            ) from None
        return ControlledBackfillTaskReport(
            task_id=task_id,
            evidence_digest=evidence_digest,
            status=status,
            resolved_model=resolved_model,
            fallback_reason=fallback_reason,
            reused=reused,
            model_calls=model_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cls._record_decimal(value, "cost_usd"),
            cost_complete=cost_complete,
            request_ids=tuple(request_ids),
            assignments=tuple(assignments),
            classification_id=parsed_classification_id,
        )

    def _validate_records(self) -> None:
        if self.records[0].get("type") != "header":
            raise ControlledTaxonomyRolloutRefused("taxonomy report is not valid JSONL")
        state = _JournalValidationState.empty()
        for index, record in enumerate(self.records):
            if index == 0:
                continue
            self._validate_record(record, state)
        self._validation_state = state

    def _validate_record(
        self,
        record: Mapping[str, Any],
        state: _JournalValidationState,
    ) -> None:
        kind = record.get("type")
        if kind == "summary":
            self._record_decimal(record, "cost_usd")
            return
        if kind == "provider_usage_reconciled":
            self._record_decimal(record, "cost_usd")
            self._record_decimal(record, "provider_cost_usd")
            self._record_decimal(record, "provider_usage")
            return
        if kind == "provider_checkpoint_advanced":
            self._record_decimal(record, "provider_usage")
            return
        if kind == "identity_changed":
            changes = record.get("changes")
            if (
                not isinstance(changes, Mapping)
                or not changes
                or not set(changes).issubset(_MUTABLE_IDENTITY_FIELDS)
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal identity change"
                )
            for field in {"max_cost_usd", "provider_limit"} & set(changes):
                self._record_decimal(changes, field)
            reset = changes.get("provider_limit_reset")
            if "provider_limit_reset" in changes and not (
                reset is None or isinstance(reset, str)
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal identity change"
                )
            if "provider_limit_reset" in changes or "provider_usage" in record:
                self._record_decimal(record, "provider_usage")
            return
        if kind == "worklist_planned":
            task_ids = record.get("task_ids")
            if (
                state.worklist is not None
                or state.started
                or not isinstance(task_ids, list)
                or (
                    self.identity.get("mode") == "dry_run"
                    and len(task_ids) > int(self.identity["max_tasks"])
                )
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal worklist"
                )
            try:
                parsed_worklist = [str(UUID(value)) for value in task_ids]
            except (AttributeError, TypeError, ValueError):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal worklist"
                ) from None
            if len(parsed_worklist) != len(set(parsed_worklist)):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal worklist"
                )
            state.worklist = set(parsed_worklist)
            return
        if kind == "worklist_skipped":
            task_ids = record.get("task_ids")
            if state.worklist is None or not isinstance(task_ids, list):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal worklist"
                )
            try:
                parsed_skipped = {str(UUID(value)) for value in task_ids}
            except (AttributeError, TypeError, ValueError):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal worklist"
                ) from None
            if (
                len(parsed_skipped) != len(task_ids)
                or not parsed_skipped.issubset(state.worklist)
                or parsed_skipped & state.skipped_worklist_task_ids
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal worklist"
                )
            state.skipped_worklist_task_ids.update(parsed_skipped)
            return
        if kind == "accounting_acknowledged":
            batch = self._record_int(record, "batch")
            if batch < 1 or batch not in state.accounting_blocked:
                raise ControlledTaxonomyRolloutRefused("invalid taxonomy journal batch")
            self._record_decimal(record, "provider_usage")
            state.accounting_blocked.remove(batch)
            return
        if kind not in {
            "batch_started",
            "batch_classified",
            *_TERMINAL_RECORD_TYPES,
        }:
            raise ControlledTaxonomyRolloutRefused("taxonomy report is not valid JSONL")
        batch = self._record_int(record, "batch")
        if batch < 1:
            raise ControlledTaxonomyRolloutRefused("invalid taxonomy journal batch")
        if kind == "batch_started":
            task_ids = record.get("task_ids")
            if (
                batch <= state.last_started
                or batch in state.started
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
            rollout_operation_id = record.get("rollout_operation_id")
            if rollout_operation_id is not None:
                try:
                    UUID(rollout_operation_id)
                except (AttributeError, TypeError, ValueError):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy rollout operation identity"
                    ) from None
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
            raw_classifications = record.get("baseline_classifications", {})
            if not isinstance(raw_classifications, dict) or not all(
                isinstance(task_id, str)
                and task_id in task_ids
                and isinstance(classification_ids, list)
                and len(classification_ids) == len(set(classification_ids))
                and all(isinstance(value, str) for value in classification_ids)
                for task_id, classification_ids in raw_classifications.items()
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal baseline classifications"
                )
            try:
                for classification_ids in raw_classifications.values():
                    for value in classification_ids:
                        UUID(value)
            except ValueError:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal baseline classifications"
                ) from None
            self._record_decimal(record, "provider_usage")
            state.started.add(batch)
            state.selected_by_batch[batch] = len(task_ids)
            state.started_task_ids_by_batch[batch] = set(task_ids)
            state.last_started = batch
            return
        if batch not in state.started or batch in state.terminal:
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal batch sequence"
            )
        selected = self._record_int(record, "selected")
        if selected > state.selected_by_batch[batch]:
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal selected count"
            )
        self._record_decimal(record, "cost_usd")
        if kind in _TERMINAL_RECORD_TYPES:
            self._record_decimal(record, "provider_usage")
            if "reported_cost_usd" in record:
                self._record_decimal(record, "reported_cost_usd")
            if "provider_cost_usd" in record:
                self._record_decimal(record, "provider_cost_usd")
        if kind in _TERMINAL_RECORD_TYPES and not isinstance(
            record.get("cost_complete"), bool
        ):
            raise ControlledTaxonomyRolloutRefused(
                "invalid taxonomy journal cost completeness"
            )
        if kind in _TERMINAL_RECORD_TYPES and record.get("cost_complete") is False:
            state.accounting_blocked.add(batch)
        if kind == "batch_classified":
            if batch in state.classified:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal batch sequence"
                )
            committed = self._record_int(record, "committed")
            report = record.get("report")
            if committed > selected or not isinstance(report, dict):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal classified checkpoint"
                )
            tasks = report.get("tasks")
            if not isinstance(tasks, list) or len(tasks) != selected:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal classified checkpoint"
                )
            started_task_ids = state.started_task_ids_by_batch[batch]
            accepted = 0
            checkpoint_task_ids: list[UUID] = []
            completed_checkpoint_task_ids: set[str] = set()
            for task in tasks:
                if not isinstance(task, Mapping):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal classified checkpoint"
                    )
                try:
                    task_id = UUID(task["task_id"])
                except (KeyError, TypeError, ValueError):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal classified checkpoint"
                    ) from None
                status = task.get("status")
                if status not in {"accepted", "already_assigned", "unresolved"}:
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal classified checkpoint"
                    )
                if str(task_id) not in started_task_ids:
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal classified checkpoint"
                    )
                checkpoint_task_ids.append(task_id)
                accepted += status in {"accepted", "already_assigned"}
                if status in {"accepted", "already_assigned"}:
                    completed_checkpoint_task_ids.add(str(task_id))
            if (
                len(checkpoint_task_ids) != len(set(checkpoint_task_ids))
                or committed != accepted
            ):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal classified checkpoint"
                )
            state.classified.add(batch)
            state.classified_task_ids_by_batch[batch] = {
                str(task_id) for task_id in checkpoint_task_ids
            }
            state.completed_classified_task_ids_by_batch[batch] = (
                completed_checkpoint_task_ids
            )
            return
        if kind == "batch_completed":
            committed = self._record_int(record, "committed")
            if committed > selected:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal committed count"
                )
            state.attempted_task_ids.update(
                state.classified_task_ids_by_batch.get(batch, set())
            )
            state.completed_task_ids.update(
                state.completed_classified_task_ids_by_batch.get(batch, set())
            )
        elif kind == "batch_reconciled":
            assigned = self._record_int(record, "assigned")
            if assigned > selected:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal assigned count"
                )
            committed = self._record_int(record, "committed")
            if committed > selected:
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal committed count"
                )
            accepted_reconciled_ids: set[str] = set()
            for field in ("accepted_task_ids", "unresolved_task_ids"):
                raw_task_ids = record.get(field, [])
                if not isinstance(raw_task_ids, list):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal reconciled tasks"
                    )
                try:
                    parsed_reconciled = [UUID(value) for value in raw_task_ids]
                except (AttributeError, TypeError, ValueError):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal reconciled tasks"
                    ) from None
                if len(parsed_reconciled) != len(set(parsed_reconciled)) or any(
                    str(task_id) not in state.started_task_ids_by_batch[batch]
                    for task_id in parsed_reconciled
                ):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy journal reconciled tasks"
                    )
                state.attempted_task_ids.update(
                    str(task_id) for task_id in parsed_reconciled
                )
                if field == "accepted_task_ids":
                    accepted_reconciled_ids.update(
                        str(task_id) for task_id in parsed_reconciled
                    )
                    state.completed_task_ids.update(
                        str(task_id) for task_id in parsed_reconciled
                    )
            accepted_classifications = record.get("accepted_classifications", [])
            if not isinstance(accepted_classifications, list):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy reconciled classifications"
                )
            seen_classifications: set[tuple[str, str]] = set()
            for classification in accepted_classifications:
                if not isinstance(classification, Mapping):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy reconciled classifications"
                    )
                try:
                    classification_task_id = str(UUID(classification["task_id"]))
                    classification_id = str(UUID(classification["classification_id"]))
                except (KeyError, TypeError, ValueError):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy reconciled classifications"
                    ) from None
                pair = (classification_task_id, classification_id)
                if (
                    classification_task_id not in accepted_reconciled_ids
                    or pair in seen_classifications
                ):
                    raise ControlledTaxonomyRolloutRefused(
                        "invalid taxonomy reconciled classifications"
                    )
                seen_classifications.add(pair)
        elif kind == "batch_retryable":
            tasks = record.get("tasks", [])
            if not isinstance(tasks, list):
                raise ControlledTaxonomyRolloutRefused(
                    "invalid taxonomy journal retryable tasks"
                )
            for task in tasks:
                self._task_report(task)
        state.terminal.add(batch)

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
        temporary: str | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(document)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            self._fsync_parent()
        except OSError as exc:
            raise ControlledTaxonomyRolloutRefused(
                "taxonomy report could not be written"
            ) from exc
        finally:
            if temporary is not None and os.path.exists(temporary):
                with suppress(OSError):
                    os.unlink(temporary)

    def append(self, record: Mapping[str, object]) -> None:
        normalized = _jsonable(record)
        if not isinstance(normalized, dict):
            raise ControlledTaxonomyRolloutRefused("invalid taxonomy journal record")
        validation_state = deepcopy(self._validation_state)
        self._validate_record(normalized, validation_state)
        self.records.append(normalized)
        line = (
            json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.path, flags)
        except OSError as exc:
            self.records.pop()
            if exc.errno == errno.ELOOP or self.path.is_symlink():
                raise ControlledTaxonomyRolloutRefused(
                    "unsafe taxonomy report path"
                ) from exc
            raise ControlledTaxonomyRolloutRefused(
                "taxonomy report could not be written"
            ) from exc
        try:
            opened = os.fstat(descriptor)
            current = os.stat(self.path, follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode) or (opened.st_dev, opened.st_ino) != (
                current.st_dev,
                current.st_ino,
            ):
                raise ControlledTaxonomyRolloutRefused("unsafe taxonomy report path")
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
        except ControlledTaxonomyRolloutRefused:
            self.records.pop()
            raise
        except OSError as exc:
            self.records.pop()
            raise ControlledTaxonomyRolloutRefused(
                "taxonomy report could not be written"
            ) from exc
        finally:
            os.close(descriptor)
        self._validation_state = validation_state

    @property
    def cumulative_cost_usd(self) -> Decimal:
        reported = sum(
            (
                Decimal(str(record.get("reported_cost_usd", record.get("cost_usd", 0))))
                for record in self.records
                if record.get("type") in _TERMINAL_RECORD_TYPES
            ),
            start=Decimal(0),
        )
        provider = sum(
            (
                Decimal(str(record.get("provider_cost_usd", record.get("cost_usd", 0))))
                for record in self.records
                if record.get("type")
                in {*_TERMINAL_RECORD_TYPES, "provider_usage_reconciled"}
            ),
            start=Decimal(0),
        )
        return max(reported, provider)

    @property
    def processed_tasks(self) -> int:
        return sum(self._committed_tasks(record) for record in self.records)

    @staticmethod
    def _committed_tasks(record: Mapping[str, Any]) -> int:
        if record.get("type") == "batch_completed":
            return int(record.get("committed", 0))
        if record.get("type") == "batch_reconciled":
            return int(record.get("committed", record.get("assigned", 0)))
        if record.get("type") == "worklist_skipped":
            task_ids = record.get("task_ids", [])
            return len(task_ids) if isinstance(task_ids, list) else 0
        return 0

    @property
    def attempted_tasks(self) -> int:
        return sum(
            int(record.get("selected", 0))
            for record in self.records
            if record.get("type") in _TERMINAL_RECORD_TYPES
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
            if record.get("type") in _TERMINAL_RECORD_TYPES and "batch" in record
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
        completed = (
            self._validation_state.completed_task_ids
            | self._validation_state.skipped_worklist_task_ids
        )
        return tuple(UUID(task_id) for task_id in sorted(completed))

    @property
    def planned_task_ids(self) -> tuple[UUID, ...]:
        for record in self.records:
            if record.get("type") != "worklist_planned":
                continue
            task_ids = record.get("task_ids")
            if isinstance(task_ids, list):
                return tuple(UUID(value) for value in task_ids)
        return ()

    @property
    def has_worklist(self) -> bool:
        return any(record.get("type") == "worklist_planned" for record in self.records)

    @property
    def attempted_task_ids(self) -> tuple[UUID, ...]:
        return tuple(
            UUID(task_id)
            for task_id in sorted(self._validation_state.attempted_task_ids)
        )

    @property
    def accounting_blocked_batch(self) -> int | None:
        acknowledged = {
            int(record["batch"])
            for record in self.records
            if record.get("type") == "accounting_acknowledged"
        }
        for record in reversed(self.records):
            if (
                record.get("type") in _TERMINAL_RECORD_TYPES
                and record.get("cost_complete") is False
                and int(record["batch"]) not in acknowledged
            ):
                return int(record["batch"])
        return None

    @property
    def retryable_task_reports(self) -> tuple[ControlledBackfillTaskReport, ...]:
        consumed = set(self.attempted_task_ids) | set(self.completed_task_ids)
        reports: dict[UUID, ControlledBackfillTaskReport] = {}
        terminal_unresolved = {
            "accounting_error",
            "evidence_unavailable",
            "provider_rejected",
        }
        for record in self.records:
            if record.get("type") != "batch_retryable":
                continue
            tasks = record.get("tasks", [])
            if not isinstance(tasks, list):
                continue
            for value in tasks:
                report = self._task_report(value)
                task_id = UUID(report.task_id)
                if task_id in consumed:
                    reports.pop(task_id, None)
                    continue
                if report.cost_complete and (
                    report.assignments or report.fallback_reason in terminal_unresolved
                ):
                    reports[task_id] = report
        return tuple(reports[task_id] for task_id in sorted(reports, key=str))

    @property
    def last_provider_usage(self) -> Decimal:
        for record in reversed(self.records):
            if (
                record.get("type")
                in {
                    *_TERMINAL_RECORD_TYPES,
                    "provider_usage_reconciled",
                    "provider_checkpoint_advanced",
                    "identity_changed",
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


def taxonomy_scope(args: argparse.Namespace) -> str:
    """Keep sampling and apply scope identical across budget modes."""
    if args.current_only:
        return "current"
    if args.historical_only:
        return "historical"
    if not args.apply and not args.task_id:
        return "current"
    return "all"


def taxonomy_mode(args: argparse.Namespace) -> str:
    """Name the immutable stage mode in its identity."""
    if args.task_id:
        return "correction"
    return "apply" if args.apply else "dry_run"


def taxonomy_openrouter_route(
    settings: ApiSettings, *, gateway: bool = True
) -> tuple[str, str | None]:
    """The key paid classifier calls carry, and the gateway address they go to if any.

    Half a gateway pair is refused; *gateway* off reads OpenRouter's own key only."""
    if gateway:
        url, key = settings.taxonomy_gateway_url, settings.taxonomy_gateway_key
        # An empty SecretStr is falsy, so a key set to nothing counts as not set.
        if url and key:
            return key.get_secret_value(), url
        if url:
            raise TaxonomyRouteNotConfigured("GE_API_TAXONOMY_GATEWAY_KEY")
        if key:
            raise TaxonomyRouteNotConfigured("GE_API_TAXONOMY_GATEWAY_URL")
    raw = settings.taxonomy_openrouter_api_key
    if raw is None:
        raise TaxonomyRouteNotConfigured("GE_API_TAXONOMY_OPENROUTER_API_KEY")
    return raw.get_secret_value(), None


def taxonomy_fallback(
    settings: ApiSettings, client: httpx.AsyncClient, secret: str
) -> TaxonomyClassifier | None:
    """Construct the configured fallback; `none` means Jev's own best guess stands."""
    # Backfill reuse is by digest across routes on purpose: a paid row stays valid.
    if settings.taxonomy_fallback_transport == "none":
        return None
    if settings.taxonomy_fallback_transport == "subscription":
        return SubscriptionTaxonomyClassifier(
            routes=parse_subscription_routes(
                settings.taxonomy_subscription_fallback_routes
            ),
            max_concurrency=settings.taxonomy_subscription_max_concurrency,
            timeout_seconds=settings.taxonomy_subscription_timeout_seconds,
        )
    return OpenRouterStructuredTaxonomyClassifier(client, api_key=secret)


def taxonomy_fallback_route(settings: ApiSettings) -> str:
    """Name the unpaid fallback, or its absence, in ledger and stage identities."""
    if settings.taxonomy_fallback_transport == "none":
        return "none"
    return settings.taxonomy_subscription_fallback_routes
