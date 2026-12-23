"""Local-catalog taxonomy audit is conservative, repeatable, and Git-free."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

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


@pytest.mark.parametrize("change", ["late", "renamed", "digest_changed", "removed"])
async def test_apply_labels_only_the_tasks_its_lock_took(
    tmp_path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Only the exact prepared membership may write, even for a locked task."""
    locked = SimpleNamespace(
        task_id=uuid4(), digest=_digest("a"), domain=None, category=None
    )
    late = SimpleNamespace(
        task_id=uuid4(), digest=_digest("b"), domain=None, category=None
    )
    replaced = SimpleNamespace(
        task_id=locked.task_id,
        digest=_digest("replacement"),
        domain=None,
        category=None,
    )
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
    resolve = AsyncMock(return_value=ResolvedTaxonomy("math", "proof", ()))
    monkeypatch.setattr(task_taxonomy_backfill, "resolve_taxonomy", resolve)
    lock = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock)
    dataset_id = uuid4()
    membership = SimpleNamespace(
        dataset_id=dataset_id,
        source_task_id="a",
        task_id=locked.task_id,
        task_digest=locked.digest,
    )
    late_membership = SimpleNamespace(
        dataset_id=dataset_id,
        source_task_id="b",
        task_id=late.task_id,
        task_digest=late.digest,
    )
    before, after = MagicMock(), MagicMock()
    before.all.return_value = [(membership, locked)]
    renamed = SimpleNamespace(
        dataset_id=dataset_id,
        source_task_id="renamed",
        task_id=locked.task_id,
        task_digest=membership.task_digest,
    )
    changed_digest = SimpleNamespace(
        dataset_id=dataset_id,
        source_task_id=membership.source_task_id,
        task_id=replaced.task_id,
        task_digest=replaced.digest,
    )
    after.all.return_value = {
        "late": [(membership, locked), (late_membership, late)],
        "renamed": [(renamed, locked)],
        "digest_changed": [(changed_digest, replaced)],
        "removed": [],
    }[change]
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[before, after]),
        flush=AsyncMock(),
    )
    report = await task_taxonomy_backfill.backfill_task_taxonomy(
        session, catalog_root=tmp_path, apply=True
    )
    assert lock.await_args is not None
    assert set(lock.await_args.kwargs["tasks"]) == {locked.task_id}
    assert (locked.domain, locked.category) == (
        ("math", "proof") if change == "late" else (None, None)
    )
    assert (late.domain, late.category) == (None, None)
    assert (replaced.domain, replaced.category) == (None, None)
    if change != "late":
        resolve.assert_not_awaited()
    assert (report.changed, report.skipped) == {
        "late": (2, 1),
        "renamed": (0, 1),
        "digest_changed": (0, 1),
        "removed": (0, 0),
    }[change]
    assert report.to_dict()["skipped"] == (0 if change == "removed" else 1)


@pytest.mark.parametrize(
    "mode",
    ["race", "both_filled", "shared", "preview", "missing_file", "complete_member"],
)
async def test_catalog_evidence_precedes_lock_and_fresh_labels_win(
    tmp_path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Prepare both datasets before one writer lock, then use fresh blank labels."""
    events: list[str] = []
    definitions = [
        SimpleNamespace(
            catalog_dataset_id=name,
            manifest_path=PurePosixPath(f"{name}/dataset.toml"),
            dataset_root=PurePosixPath(name),
            tasks_path=PurePosixPath(f"{name}/tasks"),
        )
        for name in ("a", "b")
    ]
    tasks = [
        SimpleNamespace(task_id=uuid4(), domain=None, category=None)
        for _ in definitions
    ]
    if mode == "shared":
        tasks[1] = tasks[0]
    memberships = [
        SimpleNamespace(
            dataset_id=uuid4(),
            source_task_id="t",
            task_id=task.task_id,
            task_digest=_digest(str(task.task_id)),
        )
        for task in tasks
    ]
    complete = SimpleNamespace(task_id=uuid4(), domain="math", category="proof")
    complete_member = SimpleNamespace(
        dataset_id=memberships[0].dataset_id,
        source_task_id="complete",
        task_id=complete.task_id,
        task_digest=_digest("complete"),
    )
    found = SimpleNamespace(source="task.toml")
    monkeypatch.setattr(
        task_taxonomy_backfill,
        "load_catalog_snapshot",
        lambda root: SimpleNamespace(
            entries=[SimpleNamespace(definition=d) for d in definitions]
        ),
    )
    monkeypatch.setattr(task_taxonomy_backfill, "maintenance_blockers", lambda e: ())

    def read_toml(path):
        """Record descriptor reads."""
        events.append("toml")
        if mode == "missing_file" and path.name == "task.toml":
            raise FileNotFoundError(path)
        return {}

    real_extract = task_taxonomy_backfill.extract_taxonomy

    def read_texts(root, paths):
        """Record README reads; supply explicit labels for the missing TOML case."""
        events.append("texts")
        if mode == "missing_file":
            return {str(paths[0]): "| Domain | math |\n| Category | proof |"}
        return {}

    def extract(*args):
        """Record extraction of both label axes."""
        events.append("extract")
        if mode == "missing_file":
            return real_extract(*args)
        return ExtractedTaxonomy(domain=found, category=found)

    async def lock(session, *, tasks):
        """Take one lock for both prepared tasks."""
        events.append("lock")
        assert set(tasks) == {task.task_id for task in outer_tasks}

    async def execute(statement):
        """Simulate the database seeing a concurrent committed label only on reload."""
        i = 0 if "a" in statement.compile().params.values() else 1
        if statement.get_execution_options().get("populate_existing"):
            events.append("reload")
            if mode in {"race", "both_filled", "missing_file"}:
                tasks[0].domain = "concurrent"
            if mode == "both_filled":
                tasks[0].category = "existing"
        else:
            events.append("snapshot")
        result = MagicMock()
        rows = [(memberships[i], tasks[i])]
        if mode == "complete_member" and i == 0:
            if statement.get_execution_options().get("populate_existing"):
                sql = str(statement.compile(dialect=postgresql.dialect()))
                assert (
                    "tasks.domain IS NULL OR tasks.category IS NULL "
                    "OR tasks.task_id = ANY" in sql
                )
                ids = [
                    v
                    for v in statement.compile().params.values()
                    if isinstance(v, list)
                ]
                assert len(ids) == 1 and set(ids[0]) == {task.task_id for task in tasks}
                assert complete.task_id not in ids[0]
            else:
                rows.append((complete_member, complete))
        result.all.return_value = rows
        return result

    async def resolve(session, unresolved, **kwargs):
        """Resolve only the axes that are blank on the fresh row."""
        events.append("resolve")
        assert kwargs["persist"]
        return ResolvedTaxonomy(
            "math" if unresolved.domain else None,
            "proof" if unresolved.category else None,
            (),
        )

    outer_tasks = tasks
    preview = SimpleNamespace(is_active=True, rollback=AsyncMock())
    monkeypatch.setattr(task_taxonomy_backfill, "_read_toml", read_toml)
    monkeypatch.setattr(task_taxonomy_backfill, "_read_texts", read_texts)
    monkeypatch.setattr(task_taxonomy_backfill, "extract_taxonomy", extract)
    monkeypatch.setattr(task_taxonomy_backfill, "resolve_taxonomy", resolve)
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock)
    session = SimpleNamespace(
        execute=execute,
        flush=AsyncMock(),
        begin_nested=AsyncMock(return_value=preview),
    )
    report = await task_taxonomy_backfill.backfill_task_taxonomy(
        session, catalog_root=tmp_path, apply=mode != "preview"
    )
    if mode == "preview":
        assert "lock" not in events and "reload" not in events
        preview.rollback.assert_awaited_once()
        assert (report.changed, report.unchanged, report.skipped) == (4, 0, 0)
        assert all(task.domain is None and task.category is None for task in tasks)
        return
    assert events.count("lock") == 1
    assert events.count("extract") == 2
    assert events.count("reload") == 2
    assert max(
        i for i, event in enumerate(events) if event in {"toml", "texts", "extract"}
    ) < events.index("lock")
    assert events.index("lock") < events.index("reload") < events.index("resolve")
    assert max(i for i, event in enumerate(events) if event == "reload") < events.index(
        "resolve"
    )
    assert [(task.domain, task.category) for task in tasks] == {
        "race": [("concurrent", "proof"), ("math", "proof")],
        "missing_file": [("concurrent", "proof"), ("math", "proof")],
        "both_filled": [("concurrent", "existing"), ("math", "proof")],
        "shared": [("math", "proof"), ("math", "proof")],
        "complete_member": [("math", "proof"), ("math", "proof")],
    }[mode]
    assert (report.changed, report.unchanged, report.skipped) == (
        (4, 2, 0)
        if mode == "complete_member"
        else (2, 2, 0)
        if mode in {"both_filled", "shared"}
        else (3, 1, 0)
    )
    if mode == "complete_member":
        assert [
            (audit.catalog_dataset_id, audit.task_count) for audit in report.datasets
        ] == [("a", 2), ("b", 1)]
    assert len(report.errors) == (2 if mode == "missing_file" else 0)
    assert events.count("resolve") == (1 if mode in {"both_filled", "shared"} else 2)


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

    task = SimpleNamespace(
        task_id=uuid4(), org="o", name="t", domain="math", category="proof"
    )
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
    mark = AsyncMock()
    monkeypatch.setattr(controlled_taxonomy, "refresh_listings", relist)
    monkeypatch.setattr(controlled_taxonomy, "mark_taxonomy_boards", mark)
    runs = MagicMock()
    runs.all.return_value = [
        SimpleNamespace(
            task_id=task.task_id, classification_id=uuid4(), taxonomy_version="v1"
        )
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

    fork, fresh, source = (
        SimpleNamespace(task_id=uuid4(), org="o", name=f"f-{i}") for i in range(3)
    )
    rows = MagicMock()
    rows.all.return_value = [(fork, source.task_id), (fresh, source.task_id)]
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", AsyncMock())
    inherit = AsyncMock(return_value=True)
    monkeypatch.setattr(fork_taxonomy_backfill, "inherit_task_taxonomy", inherit)
    monkeypatch.setattr(fork_taxonomy_backfill, "refresh_listings", AsyncMock())
    monkeypatch.setattr(fork_taxonomy_backfill, "mark_taxonomy_boards", AsyncMock())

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


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["scalar", "assignment_only", "unchanged"])
async def test_persist_controlled_taxonomy_marks_app_boards_on_any_label_edit(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Primary or assignment-only edits refresh listings and mark app boards; no-op
    rewrites with matching scalars and assignments mark neither."""
    from ge_api.services import controlled_taxonomy
    from ge_core.task_taxonomy import TaxonomyAssignment

    task = SimpleNamespace(
        task_id=uuid4(), org="org", name="task-1", domain="math", category="proof"
    )
    new_assignments = (
        TaxonomyAssignment(TaxonomyAxis.DOMAIN, "math", 0.9, True),
        TaxonomyAssignment(TaxonomyAxis.CAPABILITY, "proof", 0.9, True),
        *(
            (TaxonomyAssignment(TaxonomyAxis.ENVIRONMENT, "shell", 0.9, False),)
            if case == "assignment_only"
            else ()
        ),
    )
    prior_rows = [
        (task.task_id, "domain", "math", True),
        (task.task_id, "capability", "proof", True),
    ]
    stored_scalars = ("code", "debugging") if case == "scalar" else ("math", "proof")
    labels = controlled_taxonomy._Labels(
        new_assignments, {TaxonomyAxis.DOMAIN: "math", TaxonomyAxis.CAPABILITY: "proof"}
    )
    monkeypatch.setattr(
        controlled_taxonomy,
        "taxonomy_report_from_document",
        lambda report: SimpleNamespace(
            document=report, taxonomy_version="v1", classifier_version="c"
        ),
    )
    monkeypatch.setattr(
        controlled_taxonomy, "_validated_labels", lambda *a, **k: labels
    )
    relist = AsyncMock()
    mark = AsyncMock()
    monkeypatch.setattr(controlled_taxonomy, "refresh_listings", relist)
    monkeypatch.setattr(controlled_taxonomy, "mark_taxonomy_boards", mark)
    runs = MagicMock()
    runs.all.return_value = [
        SimpleNamespace(
            task_id=task.task_id, classification_id=uuid4(), taxonomy_version="v1"
        )
    ]

    async def execute(statement):
        """Return prior assignments on DELETE RETURNING and reload stored scalars."""
        if statement.get_execution_options().get("populate_existing"):
            task.domain, task.category = stored_scalars
            return MagicMock()
        result = MagicMock()
        result.all.return_value = prior_rows
        return result

    session = SimpleNamespace(
        add=MagicMock(),
        scalars=AsyncMock(return_value=runs),
        execute=execute,
        flush=AsyncMock(),
    )
    document = {
        "harbor_name": "t",
        "assignments": [],
        **dict.fromkeys(
            ("evidence_digest", "provider", "requested_model", "resolved_model"), "x"
        ),
    }
    changed: set[tuple[str, str]] = set()
    await controlled_taxonomy.persist_controlled_taxonomy(
        session,
        tasks=[("t", task)],
        report={"tasks": [document]},
        report_digest="d",
        changed_families=changed,
    )
    if case == "unchanged":
        assert changed == set()
        relist.assert_not_awaited()
        mark.assert_not_awaited()
    else:
        assert changed == {("org", "task-1")}
        relist.assert_awaited_once()
        mark.assert_awaited_once_with(session, {("org", "task-1")})


@pytest.mark.asyncio
async def test_persist_controlled_taxonomy_defers_marking_when_mark_boards_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-step callers pass `mark_boards=False` to collect families without taking
    owner or mark locks early."""
    from ge_api.services import controlled_taxonomy

    task = SimpleNamespace(
        task_id=uuid4(), org="org", name="task-2", domain="code", category="debugging"
    )
    labels = controlled_taxonomy._Labels(
        (), {TaxonomyAxis.DOMAIN: "math", TaxonomyAxis.CAPABILITY: "proof"}
    )
    monkeypatch.setattr(
        controlled_taxonomy,
        "taxonomy_report_from_document",
        lambda report: SimpleNamespace(
            document=report, taxonomy_version="v1", classifier_version="c"
        ),
    )
    monkeypatch.setattr(
        controlled_taxonomy, "_validated_labels", lambda *a, **k: labels
    )
    relist = AsyncMock()
    mark = AsyncMock()
    monkeypatch.setattr(controlled_taxonomy, "refresh_listings", relist)
    monkeypatch.setattr(controlled_taxonomy, "mark_taxonomy_boards", mark)
    runs = MagicMock()
    runs.all.return_value = [
        SimpleNamespace(
            task_id=task.task_id, classification_id=uuid4(), taxonomy_version="v1"
        )
    ]

    async def execute(_statement):
        """Return empty result rows for delete and reload."""
        result = MagicMock()
        result.all.return_value = []
        return result

    session = SimpleNamespace(
        add=MagicMock(),
        scalars=AsyncMock(return_value=runs),
        execute=execute,
        flush=AsyncMock(),
    )
    document = {
        "harbor_name": "t",
        "assignments": [],
        **dict.fromkeys(
            ("evidence_digest", "provider", "requested_model", "resolved_model"), "x"
        ),
    }
    changed: set[tuple[str, str]] = set()
    await controlled_taxonomy.persist_controlled_taxonomy(
        session,
        tasks=[("t", task)],
        report={"tasks": [document]},
        report_digest="d",
        mark_boards=False,
        changed_families=changed,
    )
    assert changed == {("org", "task-2")}
    relist.assert_awaited_once()
    mark.assert_not_awaited()


@pytest.mark.asyncio
async def test_mark_taxonomy_boards_preserves_lock_order_after_task_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mark_taxonomy_boards` takes owner locks before marks through `project_then_mark`
    and requests taxonomy rebuilds, keeping `lock_order.STAGES` monotonic."""
    from score_drain_support import SyncSession

    from ge_api.services import (
        analyze_rebuild,
        analyze_stats,
        controlled_taxonomy,
        lock_order,
        score_projection,
    )

    owner_low, owner_high = UUID(int=10), UUID(int=20)
    sync = SyncSession()
    session = SimpleNamespace(sync_session=sync, info=sync.info)
    # Simulate `lock_task_writes` having already completed stages tasks..members.
    lock_order.reach(session, "tasks", "t")
    lock_order.reach(session, "members", "m")

    events: list[str] = []

    async def fake_with_parents(_s, fams):
        """Return families unchanged."""
        return set(fams)

    async def fake_family_owners(_s, _fams):
        """Return two owners in reverse UUID order."""
        return {("benchmark", owner_high), ("dataset", owner_low)}

    async def fake_project_then_mark(_s, mark_fn, owners=()):
        """Record planned owners and run the mark callback."""
        events.append(f"plan:{sorted(owners)}")
        await mark_fn()

    async def fake_lock_family_owners(s, fams):
        """Advance lock stage to owners in sorted order."""
        lock_order.reach_all(
            s,
            "owners",
            [f"analyze-judge:{owner_low}", f"analyze-judge:{owner_high}"],
        )
        events.append(f"lock_owners:{sorted(fams)}")

    async def fake_mark_family_boards(s, fams):
        """Advance lock stage to marks and return marked owners."""
        lock_order.reach(s, "marks")
        events.append(f"mark_boards:{sorted(fams)}")
        return {("benchmark", owner_high): set(fams), ("dataset", owner_low): set(fams)}

    rebuilds: list[tuple[object, object]] = []
    monkeypatch.setattr(analyze_stats, "with_returned_parents", fake_with_parents)
    monkeypatch.setattr(analyze_stats, "family_owners", fake_family_owners)
    monkeypatch.setattr(score_projection, "project_then_mark", fake_project_then_mark)
    monkeypatch.setattr(analyze_stats, "lock_family_owners", fake_lock_family_owners)
    monkeypatch.setattr(analyze_stats, "mark_family_boards", fake_mark_family_boards)
    monkeypatch.setattr(
        analyze_rebuild,
        "request_rebuilds",
        lambda _s, owners, *, cause=None, **_kw: rebuilds.append((set(owners), cause)),
    )

    families = {("o", "a"), ("o", "b")}
    await controlled_taxonomy.mark_taxonomy_boards(session, families)
    assert events == [
        f"plan:{[owner_low, owner_high]}",
        f"lock_owners:{sorted(families)}",
        f"mark_boards:{sorted(families)}",
    ]
    assert rebuilds == [
        ({("benchmark", owner_high), ("dataset", owner_low)}, "taxonomy")
    ]


@pytest.mark.asyncio
async def test_fork_backfill_refreshes_listings_and_marks_boards_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`backfill_fork_taxonomy(apply=True)` collects all relabeled forks and refreshes
    listings and marks app boards once after its loop."""
    from ge_api.services import fork_taxonomy_backfill

    fork_a = SimpleNamespace(task_id=uuid4(), org="o", name="fork-a")
    fork_b = SimpleNamespace(task_id=uuid4(), org="o", name="fork-b")
    source = SimpleNamespace(task_id=uuid4())
    rows = MagicMock()
    rows.all.return_value = [(fork_a, source.task_id), (fork_b, source.task_id)]
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", AsyncMock())
    monkeypatch.setattr(
        fork_taxonomy_backfill, "inherit_task_taxonomy", AsyncMock(return_value=True)
    )
    relist = AsyncMock()
    mark = AsyncMock()
    monkeypatch.setattr(fork_taxonomy_backfill, "refresh_listings", relist)
    monkeypatch.setattr(fork_taxonomy_backfill, "mark_taxonomy_boards", mark)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=rows),
        scalars=AsyncMock(return_value=[]),
    )
    report = await fork_taxonomy_backfill.backfill_fork_taxonomy(session, apply=True)
    assert report.skipped == ()
    relist.assert_awaited_once()
    mark.assert_awaited_once_with(session, {("o", "fork-a"), ("o", "fork-b")})


@pytest.mark.asyncio
async def test_backfill_controlled_taxonomy_batches_one_board_mark_pass_across_groups(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two accepted tasks sharing a harbor_name split into two persist calls, yet
    `mark_taxonomy_boards` runs once after the loop with both families."""
    from ge_api.services import controlled_taxonomy_backfill
    from ge_core.taxonomy_evidence import TaxonomyEvidence

    task_a = SimpleNamespace(
        task_id=uuid4(),
        org="o",
        name="fam-a",
        version=1,
        digest=_digest("a"),
        title="A",
        domain=None,
        category=None,
        difficulty=None,
        tags=[],
    )
    task_b = SimpleNamespace(
        task_id=uuid4(),
        org="o",
        name="fam-b",
        version=1,
        digest=_digest("b"),
        title="B",
        domain=None,
        category=None,
        difficulty=None,
        tags=[],
    )
    rows = [
        (
            task_a,
            SimpleNamespace(
                harbor_name="dup",
                source_task_id="src-a",
                bundle_path="a",
                bundle_manifest_digest="m-a",
            ),
            SimpleNamespace(name="ds", version="1", description=""),
        ),
        (
            task_b,
            SimpleNamespace(
                harbor_name="dup",
                source_task_id="src-b",
                bundle_path="b",
                bundle_manifest_digest="m-b",
            ),
            SimpleNamespace(name="ds", version="1", description=""),
        ),
    ]

    async def fake_evidence(task, _membership, dataset_name, *, storage):
        """Return distinct evidence per task without storage I/O."""
        return TaxonomyEvidence(
            task_id=str(task.task_id), benchmark_id=dataset_name, instructions=task.name
        )

    monkeypatch.setattr(controlled_taxonomy_backfill, "_evidence", fake_evidence)
    monkeypatch.setattr(
        controlled_taxonomy_backfill, "lock_task_identities", AsyncMock()
    )
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", AsyncMock())
    persist_calls: list[bool] = []

    async def fake_persist(
        _s,
        *,
        tasks,
        mark_boards: bool = True,
        changed_families: set[tuple[str, str]] | None = None,
        **_kw,
    ):
        """Record each group persist call and emit its changed family."""
        persist_calls.append(mark_boards)
        assert mark_boards is False
        assert changed_families is not None
        for _, task in tasks:
            changed_families.add((task.org, task.name))
        return {task.task_id: uuid4() for _, task in tasks}

    mark = AsyncMock()
    monkeypatch.setattr(
        controlled_taxonomy_backfill, "persist_controlled_taxonomy", fake_persist
    )
    monkeypatch.setattr(controlled_taxonomy_backfill, "mark_taxonomy_boards", mark)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=MagicMock(all=lambda: rows)),
        scalars=AsyncMock(return_value=MagicMock(all=lambda: [])),
        flush=AsyncMock(),
    )
    await backfill_controlled_taxonomy(
        session,
        storage=object(),
        bundle_root=tmp_path / "cache",
        primary=_Classifier(_controlled_response()),
        fallback=_Classifier(_controlled_response()),
        apply=True,
        limit=2,
        include_remaining=False,
    )
    assert persist_calls == [False, False]
    mark.assert_awaited_once_with(session, {("o", "fam-a"), ("o", "fam-b")})


@pytest.mark.asyncio
async def test_persist_and_fork_backfill_fail_loud_when_task_lacks_family_attrs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither `persist_controlled_taxonomy` nor `backfill_fork_taxonomy` silently skips
    a relabeled task missing `org` or `name`."""
    from ge_api.services import controlled_taxonomy, fork_taxonomy_backfill

    broken = SimpleNamespace(task_id=uuid4(), domain="code", category="debugging")
    labels = controlled_taxonomy._Labels(
        (), {TaxonomyAxis.DOMAIN: "math", TaxonomyAxis.CAPABILITY: "proof"}
    )
    monkeypatch.setattr(
        controlled_taxonomy,
        "taxonomy_report_from_document",
        lambda report: SimpleNamespace(
            document=report, taxonomy_version="v1", classifier_version="c"
        ),
    )
    monkeypatch.setattr(
        controlled_taxonomy, "_validated_labels", lambda *a, **k: labels
    )
    monkeypatch.setattr(controlled_taxonomy, "refresh_listings", AsyncMock())
    runs = MagicMock()
    runs.all.return_value = [
        SimpleNamespace(
            task_id=broken.task_id, classification_id=uuid4(), taxonomy_version="v1"
        )
    ]
    session = SimpleNamespace(
        add=MagicMock(),
        scalars=AsyncMock(return_value=runs),
        execute=AsyncMock(return_value=MagicMock(all=lambda: [])),
        flush=AsyncMock(),
    )
    document = {
        "harbor_name": "t",
        "assignments": [],
        **dict.fromkeys(
            ("evidence_digest", "provider", "requested_model", "resolved_model"), "x"
        ),
    }
    with pytest.raises(AttributeError):
        await controlled_taxonomy.persist_controlled_taxonomy(
            session,
            tasks=[("t", broken)],
            report={"tasks": [document]},
            report_digest="d",
            mark_boards=False,
        )

    rows = MagicMock()
    rows.all.return_value = [(broken, uuid4())]
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", AsyncMock())
    monkeypatch.setattr(
        fork_taxonomy_backfill, "inherit_task_taxonomy", AsyncMock(return_value=True)
    )
    fork_session = SimpleNamespace(
        execute=AsyncMock(return_value=rows),
        scalars=AsyncMock(return_value=[]),
    )
    with pytest.raises(AttributeError):
        await fork_taxonomy_backfill.backfill_fork_taxonomy(fork_session, apply=True)
