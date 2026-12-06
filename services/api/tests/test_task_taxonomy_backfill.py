"""Local-catalog taxonomy audit is conservative, repeatable, and Git-free."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import canonical_task_counts, task_taxonomy_backfill
from ge_api.services.controlled_taxonomy_backfill import (
    backfill_controlled_taxonomy,
)
from ge_api.services.task_taxonomy import ExtractedTaxonomy, ResolvedTaxonomy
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
        self.requests: list[object] = []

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


async def test_apply_labels_only_the_tasks_its_lock_took(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A membership committed after the lock reaches the dataset read unlocked; the
    backfill leaves that task for the next run and counts it as skipped."""
    locked = SimpleNamespace(task_id=uuid4(), domain=None, category=None)
    late = SimpleNamespace(task_id=uuid4(), domain=None, category=None)
    definition = SimpleNamespace(
        catalog_dataset_id="d",
        manifest_path=PurePosixPath("d/dataset.toml"),
        dataset_root=PurePosixPath("d"),
        tasks_path=PurePosixPath("d/tasks"),
    )
    found = SimpleNamespace(source="task.toml")
    monkeypatch.setattr(
        task_taxonomy_backfill,
        "load_catalog_snapshot",
        lambda root: SimpleNamespace(entries=[SimpleNamespace(definition=definition)]),
    )
    monkeypatch.setattr(task_taxonomy_backfill, "maintenance_blockers", lambda e: ())
    monkeypatch.setattr(task_taxonomy_backfill, "_read_toml", lambda path: {})
    monkeypatch.setattr(task_taxonomy_backfill, "_read_texts", lambda root, ps: {})
    monkeypatch.setattr(
        task_taxonomy_backfill,
        "extract_taxonomy",
        lambda *args: ExtractedTaxonomy(domain=found, category=found),
    )
    monkeypatch.setattr(
        task_taxonomy_backfill,
        "resolve_taxonomy",
        AsyncMock(return_value=ResolvedTaxonomy("math", "proof", ())),
    )
    lock = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock)
    rows = MagicMock()
    rows.all.return_value = [
        (SimpleNamespace(source_task_id="a"), locked),
        (SimpleNamespace(source_task_id="b"), late),
    ]
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[locked.task_id]),
        execute=AsyncMock(return_value=rows),
        flush=AsyncMock(),
    )
    report = await task_taxonomy_backfill.backfill_task_taxonomy(
        session, catalog_root=tmp_path, apply=True
    )
    assert lock.await_args is not None
    assert set(lock.await_args.kwargs["tasks"]) == {locked.task_id}
    assert (locked.domain, locked.category) == ("math", "proof")
    assert (late.domain, late.category) == (None, None)
    assert (report.changed, report.skipped) == (2, 1)
    assert report.to_dict()["skipped"] == 1


def _reloading(task: SimpleNamespace, stored: tuple[str, str], events: list[str]):
    """An `execute` that, on a reload of *task*'s own row, sets it to the *stored*
    labels another writer committed, as `populate_existing` does."""

    async def execute(statement):
        """Apply the stored labels when *statement* reloads *task*'s row."""
        if statement.get_execution_options().get("populate_existing"):
            assert "FROM tasks" in str(statement)
            bound = statement.compile().params.values()
            asked = [v for p in bound for v in (p if isinstance(p, list) else [p])]
            if task.task_id in asked:
                task.domain, task.category = stored
                events.append("reload")
        return MagicMock()

    return execute


async def test_controlled_labels_compare_against_the_reloaded_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task read before the lock may show labels another writer has replaced; the
    write reloads it, so a move back to the read labels updates and relists."""
    from ge_api.services import controlled_taxonomy

    task = SimpleNamespace(task_id=uuid4(), domain="math", category="proof")
    labels = controlled_taxonomy._Labels(
        (), {TaxonomyAxis.DOMAIN: "math", TaxonomyAxis.CAPABILITY: "proof"}
    )
    monkeypatch.setattr(
        controlled_taxonomy,
        "taxonomy_report_from_document",
        lambda report: SimpleNamespace(
            document=report, taxonomy_version="v", classifier_version="c"
        ),
    )
    monkeypatch.setattr(
        controlled_taxonomy, "_validated_labels", lambda *a, **k: labels
    )
    relist = AsyncMock()
    monkeypatch.setattr(controlled_taxonomy, "refresh_listings", relist)
    runs = MagicMock()
    runs.all.return_value = [
        SimpleNamespace(task_id=task.task_id, classification_id=uuid4())
    ]
    events: list[str] = []
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=runs),
        execute=_reloading(task, ("code", "debugging"), events),
        flush=AsyncMock(),
    )
    document = {
        "harbor_name": "t",
        "assignments": [],
        **dict.fromkeys(
            ("evidence_digest", "provider", "requested_model", "resolved_model"), "x"
        ),
    }
    await controlled_taxonomy.persist_controlled_taxonomy(
        session, tasks=[("t", task)], report={"tasks": [document]}, report_digest="d"
    )
    assert (task.domain, task.category) == ("math", "proof")
    relist.assert_awaited_once()


async def test_inherited_labels_reload_the_task_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inheritance writes through the same label write, so it reloads the task row
    first and compares against what is stored."""
    from ge_api.services import controlled_taxonomy

    task = SimpleNamespace(task_id=uuid4(), domain=None, category=None)
    source = SimpleNamespace(
        **dict.fromkeys(
            (
                "evidence_digest",
                "taxonomy_version",
                "classifier_version",
                "provider",
                "requested_model",
                "resolved_model",
                "fallback_reason",
                "decision",
                "report_digest",
            ),
            "x",
        )
    )
    monkeypatch.setattr(
        controlled_taxonomy,
        "inheritable_labels",
        AsyncMock(return_value=SimpleNamespace(source=source, labels="labels")),
    )
    events: list[str] = []

    def write(session, written, classification, labels) -> bool:
        """Record the label write and the labels it found on the task."""
        events.append(f"write {written.domain}")
        return True

    monkeypatch.setattr(controlled_taxonomy, "_write_labels", write)
    session = SimpleNamespace(
        add=MagicMock(),
        flush=AsyncMock(),
        execute=_reloading(task, ("code", "debugging"), events),
    )
    assert await controlled_taxonomy.inherit_task_taxonomy(session, uuid4(), task)
    assert events == ["reload", "write code"]


async def test_fork_backfill_skips_a_fork_labelled_after_its_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork labelled between the backfill's read and its lock keeps those labels: it
    is skipped, not labelled again, while a fork still unlabelled is labelled."""
    from ge_api.services import fork_taxonomy_backfill

    fork, fresh, source = (SimpleNamespace(task_id=uuid4()) for _ in range(3))
    rows = MagicMock()
    rows.all.return_value = [(fork, source.task_id), (fresh, source.task_id)]
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", AsyncMock())
    inherit = AsyncMock(return_value=True)
    monkeypatch.setattr(fork_taxonomy_backfill, "inherit_task_taxonomy", inherit)

    async def scalars(statement):
        """The asked ids a recheck returns: those with an assignment when it asks for
        one (only *fork*, labelled since the read), all of them when it does not."""
        bound = statement.compile().params.values()
        asked = [v for p in bound for v in (p if isinstance(p, list) else [p])]
        assigned = "task_taxonomy_assignments" in str(statement)
        return (
            [i for i in asked if i in {fork.task_id, fresh.task_id}]
            if not assigned
            else [i for i in asked if i == fork.task_id]
        )

    session = SimpleNamespace(execute=AsyncMock(return_value=rows), scalars=scalars)
    report = await fork_taxonomy_backfill.backfill_fork_taxonomy(session, apply=True)
    assert [call.args[2] for call in inherit.await_args_list] == [fresh]
    assert report.skipped == (fork.task_id,)
