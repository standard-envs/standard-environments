"""Run the existing-corpus taxonomy rollout with a shared-key application budget."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa

from ge_api.db.session import session_scope
from ge_api.db.tables import TaskTaxonomyAssignment, TaskTaxonomyClassificationRun
from ge_api.services.application_taxonomy_budget import (
    ApplicationTaxonomyBudget,
    BudgetedTaxonomyClassifier,
    TaxonomyBudgetExhausted,
    append_record,
    read_records,
)
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillInvalidSelection,
    ControlledBackfillRetryableError,
    backfill_controlled_taxonomy,
    controlled_taxonomy_candidate_task_ids,
)
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyAccountingBlocked,
    TaxonomyExit,
    taxonomy_fallback,
    taxonomy_fallback_route,
    taxonomy_mode,
    taxonomy_scope,
)
from ge_api.services.controlled_taxonomy_status import controlled_taxonomy_status
from ge_api.settings import ApiSettings
from ge_core.adapters.openrouter_taxonomy import OpenRouterJevTaxonomyClassifier
from ge_core.config import Settings
from ge_core.ports.storage import ObjectStorage
from ge_core.task_taxonomy import (
    OPENROUTER_JEV_MODEL,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_CONFIDENCE_BAR,
    TAXONOMY_REGISTRY,
)

if TYPE_CHECKING:
    from ge_api.cli import _TaxonomyRolloutLease


async def run_application_taxonomy_rollout(
    args: argparse.Namespace,
    *,
    settings: ApiSettings,
    core: Settings,
    secret: str,
    gateway_url: str | None = None,
    commit_sha: str,
    lease: _TaxonomyRolloutLease,
    storage: ObjectStorage,
) -> int:
    """Freeze a stage's scope and commit bounded batches under the taxonomy lease."""
    if settings.taxonomy_fallback_transport not in {"none", "subscription"}:
        raise ControlledBackfillInvalidSelection(
            "application mode requires no paid fallback"
        )
    correction = bool(args.task_id)
    if correction and (not args.apply or taxonomy_scope(args) != "all"):
        raise ControlledBackfillInvalidSelection(
            "application correction requires --apply and no scope filter"
        )
    if args.budget_ledger is None or args.total_cost_usd is None:
        raise ControlledBackfillInvalidSelection(
            "application mode requires --budget-ledger and --total-cost-usd"
        )
    if args.report_json.resolve() == args.budget_ledger.resolve():
        raise ControlledBackfillInvalidSelection(
            "stage report and budget ledger must be different files"
        )
    identity = {
        "taxonomy_version": TAXONOMY_REGISTRY.version,
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "primary_model": OPENROUTER_JEV_MODEL,
        "confidence_bar": TAXONOMY_CONFIDENCE_BAR,
        "fallback_routes": taxonomy_fallback_route(settings),
        "key_digest": hashlib.sha256(secret.encode()).hexdigest(),
    }
    reconciliation = None
    if any(
        value is not None
        for value in (
            args.reconcile_request,
            args.reconciled_cost_usd,
            args.reconciliation_evidence,
        )
    ):
        if any(
            value is None
            for value in (
                args.reconcile_request,
                args.reconciled_cost_usd,
                args.reconciliation_evidence,
            )
        ):
            raise ControlledBackfillInvalidSelection(
                "reconciliation requires request id, cost and evidence"
            )
        reconciliation = (
            args.reconcile_request,
            args.reconciled_cost_usd,
            args.reconciliation_evidence,
        )
    budget = ApplicationTaxonomyBudget(
        args.budget_ledger,
        limit=args.total_cost_usd,
        identity=identity,
        reconciliation=reconciliation,
    )
    scope = taxonomy_scope(args)
    stage_identity = {
        **identity,
        **(
            {
                "mode": taxonomy_mode(args),
                "task_ids": sorted(str(task_id) for task_id in args.task_id),
            }
            if correction
            else {}
        ),
        "commit_sha": commit_sha,
        "apply": args.apply,
        "scope": scope,
        "max_tasks": args.max_tasks,
        "batch_size": args.batch_size,
        "concurrency": args.concurrency,
        "max_cost_usd": str(args.max_cost_usd),
        "seed": args.seed,
        "budget_ledger": str(args.budget_ledger.resolve()),
    }
    # Provider journals rewrite their history and reconcile exclusive-key usage.
    # Shared-key stages append commits while the request ledger owns exact costs.
    records = read_records(args.report_json)
    if not records:
        if correction:
            candidates = tuple(args.task_id)
        else:
            async with session_scope(settings) as session:
                candidates = await lease.run(
                    controlled_taxonomy_candidate_task_ids(
                        session,
                        limit=None if args.apply else args.max_tasks,
                        scope=scope,
                        sample_seed=args.seed
                        if not args.apply and scope == "current"
                        else None,
                    )
                )
        append_record(
            args.report_json,
            {
                "type": "header",
                "identity": stage_identity,
                "starting_cost_usd": str(budget.spent),
                "task_ids": [str(task_id) for task_id in candidates],
                **({"cache_namespace": uuid4().hex} if correction else {}),
            },
        )
        records = read_records(args.report_json)
    if (
        records[0].get("type") != "header"
        or records[0].get("identity") != stage_identity
    ):
        raise ControlledTaxonomyAccountingBlocked("taxonomy stage identity changed")
    cache_namespace = records[0].get("cache_namespace") if correction else None
    if correction and (not isinstance(cache_namespace, str) or not cache_namespace):
        raise ControlledTaxonomyAccountingBlocked(
            "taxonomy correction stage is missing its cache namespace"
        )
    task_ids = tuple(UUID(value) for value in records[0]["task_ids"])
    starting_cost = Decimal(records[0]["starting_cost_usd"])
    completed = {
        UUID(value)
        for record in records[1:]
        for value in record.get("completed_task_ids", [])
    }
    if not completed.issubset(set(task_ids)):
        raise ControlledTaxonomyAccountingBlocked(
            "taxonomy stage completed tasks escape its frozen worklist"
        )
    attempted_unresolved = {
        UUID(task["task_id"])
        for record in records[1:]
        if record.get("type") == "batch"
        for task in record.get("report", {}).get("tasks", [])
        if task.get("status") == "unresolved"
    }
    if not attempted_unresolved.issubset(set(task_ids)):
        raise ControlledTaxonomyAccountingBlocked(
            "taxonomy stage attempted tasks escape its frozen worklist"
        )
    processed = len(completed)
    operation_ids = [
        UUID(record["operation_id"])
        for record in records[1:]
        if record.get("type") == "started"
    ]
    if args.apply and operation_ids:
        async with session_scope(settings) as session:
            recovered = (
                set(
                    await lease.run(
                        session.scalars(
                            sa.select(TaskTaxonomyClassificationRun.task_id).where(
                                TaskTaxonomyClassificationRun.rollout_operation_id.in_(
                                    operation_ids
                                ),
                                TaskTaxonomyClassificationRun.status == "accepted",
                            )
                        )
                    )
                )
                - completed
            )
        if recovered:
            append_record(
                args.report_json,
                {
                    "type": "recovered",
                    "processed": len(recovered),
                    "completed_task_ids": [
                        str(value) for value in sorted(recovered, key=str)
                    ],
                },
            )
            completed.update(recovered)
            processed += len(recovered)
    exit_status = TaxonomyExit.INCOMPLETE
    async with httpx.AsyncClient() as client:
        primary = BudgetedTaxonomyClassifier(
            OpenRouterJevTaxonomyClassifier(
                client, api_key=secret, gateway_url=gateway_url
            ),
            budget,
            route=OPENROUTER_JEV_MODEL,
            paid=True,
            max_spend_usd=starting_cost + args.max_cost_usd,
            cache_namespace=cache_namespace,
        )
        unpaid = taxonomy_fallback(settings, client, secret)
        fallback = (
            None
            if unpaid is None
            else BudgetedTaxonomyClassifier(
                unpaid,
                budget,
                route=taxonomy_fallback_route(settings),
                paid=False,
                cache_namespace=cache_namespace,
            )
        )
        while processed < args.max_tasks:
            lease.raise_if_lost()
            remaining_cost = min(
                budget.remaining, args.max_cost_usd - (budget.spent - starting_cost)
            )
            batch_limit = 1 if remaining_cost <= 0 else args.batch_size
            fresh = tuple(
                task_id
                for task_id in task_ids
                if task_id not in completed and task_id not in attempted_unresolved
            )
            if fresh:
                selected = fresh[: min(batch_limit, args.max_tasks - processed)]
            elif args.retry_unresolved:
                retryable = tuple(
                    task_id
                    for task_id in task_ids
                    if task_id in attempted_unresolved and task_id not in completed
                )
                selected = retryable[: min(batch_limit, args.max_tasks - processed)]
            else:
                selected = ()
            if not selected:
                if attempted_unresolved - completed:
                    exit_status = TaxonomyExit.UNRESOLVED
                break
            if args.apply and not correction:
                async with session_scope(settings) as session:
                    assigned = set(
                        await lease.run(
                            session.scalars(
                                sa.select(TaskTaxonomyAssignment.task_id).where(
                                    TaskTaxonomyAssignment.task_id.in_(selected),
                                    TaskTaxonomyAssignment.taxonomy_version
                                    == TAXONOMY_REGISTRY.version,
                                )
                            )
                        )
                    )
                if assigned:
                    append_record(
                        args.report_json,
                        {
                            "type": "skipped",
                            "completed_task_ids": [
                                str(value) for value in sorted(assigned, key=str)
                            ],
                        },
                    )
                    completed.update(assigned)
                    processed = len(completed)
                    selected = tuple(
                        value for value in selected if value not in assigned
                    )
                    if not selected:
                        continue
            try:
                operation_id = uuid4()
                append_record(
                    args.report_json,
                    {
                        "type": "started",
                        "operation_id": str(operation_id),
                        "task_ids": [str(value) for value in selected],
                    },
                )
                with tempfile.TemporaryDirectory(
                    prefix="controlled-taxonomy-", dir=core.bundle_root.parent
                ) as root:
                    async with session_scope(settings) as session:
                        report = await lease.run(
                            backfill_controlled_taxonomy(
                                session,
                                storage=storage,
                                bundle_root=Path(root),
                                primary=primary,
                                fallback=fallback,
                                apply=args.apply,
                                limit=len(selected),
                                concurrency=(
                                    args.concurrency if remaining_cost > 0 else 1
                                ),
                                task_ids=selected if correction else None,
                                candidate_task_ids=None if correction else selected,
                                scope=scope,
                                max_cost_usd=(
                                    remaining_cost if remaining_cost > 0 else None
                                ),
                                include_remaining=False,
                                rollout_operation_id=operation_id
                                if args.apply
                                else None,
                            )
                        )
                lease.raise_if_lost()
                finished = [
                    task.task_id
                    for task in report.tasks
                    if task.status in {"accepted", "already_assigned"}
                ]
                newly_completed = set(finished) - {str(value) for value in completed}
                append_record(
                    args.report_json,
                    {
                        "type": "batch",
                        "attempted": report.selected,
                        "processed": len(newly_completed),
                        "completed_task_ids": finished,
                        "cost_usd": str(budget.spent),
                        "report": asdict(report),
                    },
                )
                completed.update(UUID(value) for value in newly_completed)
                attempted_unresolved.update(
                    UUID(task.task_id)
                    for task in report.tasks
                    if task.status == "unresolved"
                )
                processed = len(completed)
                print(
                    json.dumps(
                        {
                            "processed": processed,
                            "classified": report.classified,
                            "unresolved": report.unresolved,
                            "cost_usd": str(budget.spent),
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )
                if not report.cost_complete:
                    exit_status = TaxonomyExit.ACCOUNTING_BLOCKED
                    break
                if report.unresolved:
                    exit_status = TaxonomyExit.UNRESOLVED
                    break
                if not report.selected:
                    if (
                        budget.remaining <= 0
                        or budget.spent - starting_cost >= args.max_cost_usd
                    ):
                        exit_status = TaxonomyExit.BUDGET_EXHAUSTED
                    break
            except TaxonomyBudgetExhausted:
                exit_status = TaxonomyExit.BUDGET_EXHAUSTED
                break
            except ControlledBackfillRetryableError as exc:
                append_record(
                    args.report_json,
                    {
                        "type": "retryable",
                        "cost_usd": str(budget.spent),
                        "error": str(exc),
                        "retry_after_seconds": exc.retry_after_seconds,
                        "tasks": [asdict(task) for task in exc.tasks],
                    },
                )
                print(f"retry_after_seconds={exc.retry_after_seconds}", flush=True)
                return TaxonomyExit.RETRYABLE
    async with session_scope(settings) as session:
        status = await lease.run(controlled_taxonomy_status(session))
    if exit_status == TaxonomyExit.INCOMPLETE:
        fresh_remaining = set(task_ids) - completed - attempted_unresolved
        if attempted_unresolved - completed and not fresh_remaining:
            exit_status = TaxonomyExit.UNRESOLVED
        elif status.complete:
            exit_status = TaxonomyExit.COMPLETE
        elif status.latest_unresolved:
            exit_status = TaxonomyExit.UNRESOLVED
    append_record(
        args.report_json,
        {
            "type": "summary",
            "cost_usd": str(budget.spent),
            "processed_tasks": processed,
            "status": asdict(status),
            "complete": status.complete,
        },
    )
    print(
        json.dumps(
            {
                "cost_usd": str(budget.spent),
                "status": asdict(status),
                "complete": status.complete,
            },
            default=str,
            sort_keys=True,
        ),
        flush=True,
    )
    return exit_status
