"""Crash-safe operator journal and OpenRouter budget metadata for taxonomy."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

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
        self.records = self._load()
        if self.records:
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
        else:
            self.records = [{"type": "header", "identity": self.identity}]
            self._replace()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if not lines:
                raise ValueError
            for line in lines:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError
                records.append(value)
        except (OSError, ValueError) as exc:
            raise ControlledTaxonomyRolloutRefused(
                "taxonomy report is not valid JSONL"
            ) from exc
        return records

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
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def append(self, record: Mapping[str, object]) -> None:
        normalized = _jsonable(record)
        if not isinstance(normalized, dict):
            raise ControlledTaxonomyRolloutRefused("invalid taxonomy journal record")
        self.records.append(normalized)
        self._replace()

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


__all__ = [
    "ControlledTaxonomyAccountingBlocked",
    "ControlledTaxonomyJournal",
    "ControlledTaxonomyRolloutRefused",
    "OpenRouterKeyMetadata",
    "fetch_openrouter_key_metadata",
]
