"""Request-level taxonomy costs and replay for an existing shared provider key."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import TypeAdapter

from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyAccountingBlocked,
)
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.task_taxonomy import (
    ClassificationError,
    ClassifierResponse,
    ClassifierUsage,
    TaxonomyEvidence,
)
from ge_core.taxonomy_evidence import taxonomy_evidence_digest

_RESPONSE: TypeAdapter[ClassifierResponse] = TypeAdapter(ClassifierResponse)


class TaxonomyBudgetExhausted(RuntimeError):
    """The operation cannot start another paid request."""


_FALLBACK_DROPPED = "fallback_dropped"


def _cache_key(
    route: str, digest: str, cache_namespace: str | None = None
) -> tuple[str, ...]:
    """Keep namespaced correction responses separate from backlog cache keys."""
    return (
        (route, digest) if cache_namespace is None else (cache_namespace, route, digest)
    )


def append_record(path: Path, record: dict[str, Any]) -> None:
    """Append and flush a record before the caller performs its next action."""
    if path.is_symlink() or path.parent.is_symlink() or not path.parent.is_dir():
        raise ControlledTaxonomyAccountingBlocked("unsafe taxonomy ledger path")
    payload = (json.dumps(record, default=str, separators=(",", ":")) + "\n").encode()
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "ab") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_records(path: Path) -> list[dict[str, Any]]:
    """Reject partial or malformed records rather than losing an unknown charge."""
    if path.is_symlink():
        raise ControlledTaxonomyAccountingBlocked("unsafe taxonomy ledger path")
    if not path.exists():
        return []
    try:
        raw = path.read_bytes()
        if not raw.endswith(b"\n"):
            raise ValueError("partial record")
        records = [json.loads(line) for line in raw.splitlines()]
        if not all(isinstance(record, dict) for record in records):
            raise ValueError("invalid record")
        return records
    except (ValueError, OSError) as exc:
        raise ControlledTaxonomyAccountingBlocked(
            "taxonomy ledger is unreadable"
        ) from exc


class ApplicationTaxonomyBudget:
    """One cumulative paid-call budget shared by sampling, canary and apply stages."""

    def __init__(
        self,
        path: Path,
        *,
        limit: Decimal,
        identity: dict[str, Any],
        reconciliation: tuple[str, Decimal, str] | None = None,
    ) -> None:
        """Restore exact request costs and recover responses written before a crash."""
        if not limit.is_finite() or limit <= 0:
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy budget must be positive"
            )
        self.path = path
        self.limit = limit
        self.spent = Decimal(0)
        self.lock = asyncio.Lock()
        self.active_requests: set[str] = set()
        self.request_locks: dict[tuple[str, ...], asyncio.Lock] = {}
        self.responses = path.with_name(path.name + ".responses")
        if self.responses.is_symlink():
            raise ControlledTaxonomyAccountingBlocked("unsafe taxonomy response path")
        self.responses.mkdir(mode=0o700, exist_ok=True)
        self.cached: dict[tuple[str, ...], dict[str, Any]] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.reconciled: dict[str, ClassifierResponse] = {}
        self.reconciliation_receipts: dict[str, tuple[Decimal, str]] = {}
        self.completed: set[str] = set()
        self.classifier_version = identity.get("classifier_version")
        self.has_fallback = identity.get("fallback_routes") != "none"
        if self.classifier_version is not None and (
            not isinstance(self.classifier_version, str) or not self.classifier_version
        ):
            raise ControlledTaxonomyAccountingBlocked("invalid classifier version")
        header: dict[str, Any] = {
            "type": "header",
            "limit_usd": str(limit),
            "identity": identity,
        }
        records = read_records(path)
        recorded: dict[str, Any] = records[0] if records else header
        if isinstance(recorded.get("identity"), dict) and any(
            record.get("type") == _FALLBACK_DROPPED for record in records[1:]
        ):
            jev_only = {**recorded["identity"], "fallback_routes": "none"}
            recorded = {**recorded, "identity": jev_only}
        if not records:
            append_record(path, header)
        elif recorded != header:
            original_identity = recorded.get("identity")
            original_version = (
                original_identity.get("classifier_version")
                if isinstance(original_identity, dict)
                else None
            )
            carried = {"classifier_version": original_version}
            # Dropping the fallback keeps the ledger and its Jev charges, one way: the
            # move is recorded, so the ledger never reopens with a fallback route.
            routes = (
                original_identity.get("fallback_routes")
                if isinstance(original_identity, dict)
                else "none"
            )
            drops = identity.get("fallback_routes") == "none" and routes != "none"
            if drops:
                carried["fallback_routes"] = routes
            compatible_header = {**header, "identity": {**identity, **carried}}
            if (
                not isinstance(original_version, str)
                or not original_version
                or self.classifier_version is None
                or recorded != compatible_header
            ):
                raise ControlledTaxonomyAccountingBlocked(
                    "taxonomy budget identity changed"
                )
            if drops:
                append_record(path, {"type": _FALLBACK_DROPPED})
        self.original_classifier_version = (
            records[0]["identity"].get("classifier_version")
            if records
            else self.classifier_version
        )
        for record in records[1:]:
            kind = record.get("type")
            if kind == _FALLBACK_DROPPED:
                continue
            request_id = record.get("id")
            if (
                not isinstance(request_id, str)
                or len(request_id) != 32
                or not all(c in "0123456789abcdef" for c in request_id)
            ):
                raise ControlledTaxonomyAccountingBlocked(
                    "invalid taxonomy request identity"
                )
            if kind == "started" and request_id not in self.pending:
                self.pending[request_id] = record
            elif kind == "reconciliation" and request_id in self.pending:
                response = _RESPONSE.validate_json(record["response"])
                evidence = record.get("evidence")
                try:
                    cost = Decimal(record["cost_usd"])
                except (InvalidOperation, KeyError, TypeError) as exc:
                    raise ControlledTaxonomyAccountingBlocked(
                        "invalid taxonomy reconciliation record"
                    ) from exc
                if (
                    not cost.is_finite()
                    or cost < 0
                    or not isinstance(evidence, str)
                    or not evidence.strip()
                    or str(self.cost(self.pending[request_id], response))
                    != record.get("cost_usd")
                ):
                    raise ControlledTaxonomyAccountingBlocked(
                        "invalid taxonomy reconciliation record"
                    )
                receipt = (cost, evidence)
                previous_receipt = self.reconciliation_receipts.get(request_id)
                if previous_receipt is not None and previous_receipt != receipt:
                    raise ControlledTaxonomyAccountingBlocked(
                        "taxonomy reconciliation receipt changed"
                    )
                self.reconciliation_receipts[request_id] = receipt
                self.reconciled[request_id] = response
            elif kind == "completed" and request_id in self.pending:
                request = self.pending.pop(request_id)
                response = self.read_response(request)
                cost = self.cost(request, response)
                if str(cost) != record.get("cost_usd"):
                    raise ControlledTaxonomyAccountingBlocked(
                        "taxonomy request cost changed"
                    )
                self.spent += cost
                self.completed.add(request_id)
                self.cache(request, response)
            else:
                raise ControlledTaxonomyAccountingBlocked(
                    "invalid taxonomy request sequence"
                )
        for request in tuple(self.pending.values()):
            if reconciliation is not None and request["id"] == reconciliation[0]:
                self.reconcile(request, reconciliation[1], reconciliation[2])
                reconciliation = None
            self.finish(request, self.read_response(request))
        if reconciliation is not None:
            request_id, cost, evidence = reconciliation
            completed_receipt = self.reconciliation_receipts.get(request_id)
            if request_id in self.completed and completed_receipt == (cost, evidence):
                reconciliation = None
            else:
                raise ControlledTaxonomyAccountingBlocked(
                    "reconciliation does not name a pending request"
                )

    @property
    def remaining(self) -> Decimal:
        """The allowance before starting another paid request."""
        return max(Decimal(0), self.limit - self.spent)

    def start(
        self,
        digest: str,
        route: str,
        *,
        paid: bool,
        cache_namespace: str | None = None,
    ) -> dict[str, Any]:
        """Record request intent before any provider call."""
        if self.pending.keys() - self.active_requests:
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy request charge is unknown"
            )
        if cache_namespace is not None and not cache_namespace:
            raise ControlledTaxonomyAccountingBlocked(
                "invalid taxonomy cache namespace"
            )
        if paid and self.remaining <= 0:
            raise TaxonomyBudgetExhausted("taxonomy paid-call budget exhausted")
        request: dict[str, Any] = {
            "type": "started",
            "id": uuid4().hex,
            "digest": digest,
            "route": route,
            "paid": paid,
            "classifier_version": self.classifier_version,
            **(
                {"cache_namespace": cache_namespace}
                if cache_namespace is not None
                else {}
            ),
        }
        append_record(self.path, request)
        self.pending[request["id"]] = request
        return request

    def write_response(
        self, request: dict[str, Any], response: ClassifierResponse
    ) -> None:
        """Install the validated response before committing its charge to the ledger."""
        target = self.responses / (request["id"] + ".json")
        temporary = target.with_suffix(".pending")
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_RESPONSE.dump_json(response))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        descriptor = os.open(self.responses, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def read_response(self, request: dict[str, Any]) -> ClassifierResponse:
        """Require a durable response to establish a pending request's charge."""
        if request["id"] in self.reconciled:
            return self.reconciled[request["id"]]
        target = self.responses / (request["id"] + ".json")
        try:
            if target.is_symlink():
                raise ValueError("symlink response")
            return _RESPONSE.validate_json(target.read_bytes())
        except (ValueError, OSError) as exc:
            if request.get("paid") is False and not target.exists():
                return ClassifierResponse(
                    error=ClassificationError.TRANSPORT,
                    usage=ClassifierUsage(cost_usd=Decimal(0)),
                )
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy request charge is unknown"
            ) from exc

    @staticmethod
    def cost(request: dict[str, Any], response: ClassifierResponse) -> Decimal:
        """Use this request's charge without attributing unrelated shared-key usage."""
        if request.get("paid") is False:
            return Decimal(0)
        cost = None if response.usage is None else response.usage.cost_usd
        if cost is None and (
            response.error is ClassificationError.RATE_LIMIT
            or response.credits_exhausted
        ):
            return Decimal(0)
        if cost is None or not cost.is_finite() or cost < 0:
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy request charge is unknown"
            )
        return cost

    def cache(self, request: dict[str, Any], response: ClassifierResponse) -> None:
        """Reuse this classifier revision's decisions while retaining all charges."""
        if (
            request.get("classifier_version", self.original_classifier_version)
            != self.classifier_version
        ):
            return
        namespace = request.get("cache_namespace")
        if namespace is not None and (not isinstance(namespace, str) or not namespace):
            raise ControlledTaxonomyAccountingBlocked(
                "invalid taxonomy cache namespace"
            )
        # A schema failure is replayed only for a fallback to answer; alone, Jev is
        # asked again on the next retry.
        if response.error is None or (
            response.error is ClassificationError.SCHEMA
            and request["paid"]
            and self.has_fallback
        ):
            self.cached[_cache_key(request["route"], request["digest"], namespace)] = (
                request
            )

    def reconcile(self, request: dict[str, Any], cost: Decimal, evidence: str) -> None:
        """Attach an operator-established cost to one unknown paid request."""
        if (
            not cost.is_finite()
            or cost < 0
            or not evidence.strip()
            or request["paid"] is not True
        ):
            raise ControlledTaxonomyAccountingBlocked(
                "invalid taxonomy request reconciliation"
            )
        receipt = (cost, evidence)
        previous_receipt = self.reconciliation_receipts.get(request["id"])
        if previous_receipt is not None:
            if previous_receipt != receipt:
                raise ControlledTaxonomyAccountingBlocked(
                    "taxonomy reconciliation receipt changed"
                )
            return
        try:
            response = self.read_response(request)
        except ControlledTaxonomyAccountingBlocked:
            response = ClassifierResponse(error=ClassificationError.TRANSPORT)
        if response.usage is not None and response.usage.cost_usd is not None:
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy request already has a known charge"
            )
        response = replace(
            response, usage=replace(response.usage or ClassifierUsage(), cost_usd=cost)
        )
        append_record(
            self.path,
            {
                "type": "reconciliation",
                "id": request["id"],
                "cost_usd": str(cost),
                "evidence": evidence,
                "response": _RESPONSE.dump_json(response).decode(),
            },
        )
        self.reconciled[request["id"]] = response
        self.reconciliation_receipts[request["id"]] = receipt

    def finish(self, request: dict[str, Any], response: ClassifierResponse) -> None:
        """Record every completed charge, including calls in flight at the cap."""
        cost = self.cost(request, response)
        append_record(
            self.path, {"type": "completed", "id": request["id"], "cost_usd": str(cost)}
        )
        self.pending.pop(request["id"])
        self.spent += cost
        self.cache(request, response)


class BudgetedTaxonomyClassifier:
    """Account for concurrent requests and replay durable responses."""

    def __init__(
        self,
        classifier: TaxonomyClassifier,
        budget: ApplicationTaxonomyBudget,
        *,
        route: str,
        paid: bool,
        max_spend_usd: Decimal | None = None,
        cache_namespace: str | None = None,
    ) -> None:
        """Bind route, paid status, spend ceiling, and optional reuse namespace."""
        if max_spend_usd is not None and (
            not max_spend_usd.is_finite() or max_spend_usd < 0
        ):
            raise ValueError("taxonomy stage spend ceiling must be nonnegative")
        if cache_namespace is not None and not cache_namespace:
            raise ValueError("taxonomy cache namespace must be nonempty")
        self.classifier, self.budget, self.route, self.paid = (
            classifier,
            budget,
            route,
            paid,
        )
        self.max_spend_usd = max_spend_usd
        self.cache_namespace = cache_namespace

    async def classify(self, request: TaxonomyEvidence) -> ClassifierResponse:
        """Lock ledger writes and coalesce identical requests during provider waits."""
        digest = taxonomy_evidence_digest(request)
        key = _cache_key(self.route, digest, self.cache_namespace)
        request_lock = self.budget.request_locks.setdefault(key, asyncio.Lock())
        async with request_lock:
            async with self.budget.lock:
                cached = self.budget.cached.get(key)
                if cached is not None:
                    response = self.budget.read_response(cached)
                    usage = response.usage or ClassifierUsage()
                    return replace(
                        response,
                        usage=replace(
                            usage,
                            input_tokens=0,
                            output_tokens=0,
                            cost_usd=Decimal(0),
                            request_id=None,
                        ),
                        replayed=True,
                    )
                if (
                    self.paid
                    and self.max_spend_usd is not None
                    and self.budget.spent >= self.max_spend_usd
                ):
                    raise TaxonomyBudgetExhausted(
                        "taxonomy stage spend ceiling exhausted"
                    )
                intent = self.budget.start(
                    digest,
                    self.route,
                    paid=self.paid,
                    cache_namespace=self.cache_namespace,
                )
                self.budget.active_requests.add(intent["id"])
            try:
                response = await self.classifier.classify(request)
                if not self.paid:
                    response = replace(
                        response,
                        usage=replace(
                            response.usage or ClassifierUsage(), cost_usd=Decimal(0)
                        ),
                    )
                async with self.budget.lock:
                    self.budget.write_response(intent, response)
                    self.budget.finish(intent, response)
                return response
            finally:
                self.budget.active_requests.discard(intent["id"])
