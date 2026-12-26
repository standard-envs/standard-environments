"""What an imported attempt's stored provenance says on a run row: its label, its
comparison key and its models, stated once for every reader."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from ge_api.schemas import ImportedRunLabel, ImportedRunRead
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_core.ports.runner import RunStatus


class _Outcome(Protocol):
    """The stored grade columns `scored_import` reads."""

    status: Any
    authoritative: Any
    outcome_class: Any
    score_reward: Any
    solved: Any


class _Import(Protocol):
    """The job columns `imported_run_read` reads."""

    imported_history: Any
    retry_of_trial_id: Any
    status: Any


def import_label(
    meta: Mapping[str, Any], *, regrade: bool, status: RunStatus
) -> ImportedRunLabel | None:
    """Why an import is not an ordinary graded attempt, or None when it is one."""
    if meta["control"]:
        return "control"
    if meta["partial"]:
        return "partial"
    if regrade:
        return "regrade"
    if meta["earned"] is None and status == RunStatus.SUCCEEDED:
        return "ungraded"
    return None


def run_version(meta: Mapping[str, Any] | None, version: int | None) -> int | None:
    """The version a run ran: its task row's *version*, or None for an import that is
    only filed under that row because no version's files matched."""
    # Review finding shown invalid: every importer so far has written `version`.
    return None if meta is not None and meta["version"] is None else version


def import_models(meta: Mapping[str, Any], model_name: str | None) -> list[str]:
    """The seats' recorded models, else the trial's own."""
    # Review (cubic, PR 4303): a seat without `model` cannot raise here, as the filter
    # runs before the lookup; the seat is left out.
    models = sorted({s["model"] for s in meta["roster"].values() if s.get("model")})
    return models or ([model_name] if model_name else [])


def import_comparison(meta: Mapping[str, Any], config_digest: str | None) -> str | None:
    """The key imports of one lineup, version and grader share; None when the import
    is not comparable. `scored_import` says whether the attempt counts under it."""
    # Platform eligibility needs credential provenance. Private comparisons
    # use the recorded lock.
    config = config_digest or meta.get("configuration")
    if not (meta["comparable"] and config):
        return None
    return public_evaluation_configuration_digest(
        {
            "config": config,
            "seats": meta["roster"],
            "executed": meta["executed"],
            "grader": meta["grader"],
        }
    )


def scored_import(row: _Outcome) -> bool:
    """Whether an import's stored outcome is a sample its comparison counts."""
    return bool(
        row.authoritative
        and row.outcome_class == "scored"
        and row.score_reward is not None
        and row.status == RunStatus.SUCCEEDED
        and row.solved is not None
    )


def imported_run_read(
    job: _Import,
    trial_id: UUID,
    model_name: str | None,
    config_digest: str | None,
) -> ImportedRunRead | None:
    """The import facts of *job*'s one trial, superseded or not; None if hosted."""
    meta = job.imported_history
    if meta is None:
        return None
    usage = meta["usage"]
    return ImportedRunRead(
        trial_id=trial_id,
        source_trial_id=job.retry_of_trial_id,
        label=import_label(
            meta, regrade=job.retry_of_trial_id is not None, status=job.status
        ),
        version=meta["version"],
        executed=meta["executed"],
        grader=meta["grader"],
        earned=meta["earned"],
        available=meta["available"],
        models=import_models(meta, model_name),
        usage_usd=usage.get("usd"),
        unpriced=usage.get("unpriced"),
        comparison=import_comparison(meta, config_digest),
    )
