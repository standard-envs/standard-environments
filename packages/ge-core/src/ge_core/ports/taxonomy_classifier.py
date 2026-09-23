"""Port for benchmark taxonomy classifiers."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ge_core.task_taxonomy import ClassifierResponse, TaxonomyEvidence


@runtime_checkable
class TaxonomyClassifier(Protocol):
    async def classify(self, request: TaxonomyEvidence) -> ClassifierResponse: ...


__all__ = ["TaxonomyClassifier"]
