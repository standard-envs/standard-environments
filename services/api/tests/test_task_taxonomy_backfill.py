"""Local-catalog taxonomy audit is conservative, repeatable, and Git-free."""

from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.services.controlled_taxonomy_backfill import (
    backfill_controlled_taxonomy,
)
from ge_core.task_taxonomy import (
    AxisDecision,
    ClassifierResponse,
    ClassifierUsage,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
)


class _Classifier:
    def __init__(self, response: ClassifierResponse) -> None:
        self.response = response
        self.calls = 0
        self.requests = []

    async def classify(self, request):
        self.calls += 1
        self.requests.append(request)
        return self.response


def _controlled_response(
    *,
    capability: str = "workflow_execution",
    cost_usd: str = "0.0000042",
    request_id: str = "request-1",
) -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("business_operations", 0.98),
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice(capability, 0.97),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("text_only", 0.96),),
            ),
        ),
        usage=ClassifierUsage(
            input_tokens=321,
            output_tokens=12,
            cost_usd=Decimal(cost_usd),
            model="typesafe/jev-1.13",
            request_id=request_id,
        ),
    )


def _digest(seed: str) -> str:
    return "sha256:" + (seed.encode().hex() + "0" * 64)[:64]


def _update_catalog(
    root,
    *,
    schema_version: str | None = None,
    task_count: int | None = None,
    admission: dict[str, str] | None = None,
) -> None:
    path = root / "catalog.json"
    catalog = json.loads(path.read_text())
    if schema_version is not None:
        catalog["schema_version"] = schema_version
    dataset = catalog["datasets"][0]
    if task_count is not None:
        dataset["task_count"] = task_count
    if admission is not None:
        dataset["admission"] = admission
    path.write_text(json.dumps(catalog))


async def test_large_resume_exclusion_uses_one_postgres_array_bind(
    tmp_path,
) -> None:
    statements = []

    class Rows:
        def all(self):
            return []

    class Session:
        async def execute(self, statement):
            statements.append(statement)
            return Rows()

        async def scalars(self, statement):
            statements.append(statement)
            return Rows()

    excluded = tuple(uuid4() for _ in range(40_000))

    report = await backfill_controlled_taxonomy(
        Session(),
        storage=object(),
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=False,
        limit=1,
        exclude_task_ids=excluded,
        include_remaining=False,
    )

    compiled = statements[0].compile(dialect=postgresql.dialect())
    assert report.selected == 0
    assert "!= ALL" in str(compiled)
    assert compiled.params["controlled_taxonomy_excluded_task_ids"] == list(excluded)
