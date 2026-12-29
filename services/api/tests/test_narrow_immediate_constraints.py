"""Behavioral and drift checks for narrowed SET CONSTRAINTS in publish and deletion."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis
from ge_api.services import analysis_deletion as deletion_service
from ge_api.services import harbor_dataset_publish as publish_service
from ge_api.services.analysis_deletion import _Plan, delete_analysis
from ge_api.services.harbor_dataset_import import (
    ConverterRecord,
    DatasetRecord,
    HarborDatasetManifestV1,
    HarborRecord,
    ProvenanceRecord,
    SourceRevision,
    ValidatedDatasetImport,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PublicationPrecheck,
    UploadedDataset,
)
from ge_api.services.plugin_runs import PluginRunRefused
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Principal, Role


def _no_session() -> None:
    """Fail if a unit test unexpectedly opens a real session."""
    raise AssertionError("unexpected session open")


def _principal() -> Principal:
    """Return an admin principal for publisher tests."""
    return Principal(user_id="publisher-test", role=Role.ADMIN, display_name="Test")


def _validated_import() -> ValidatedDatasetImport:
    """Build a minimal empty-task validated manifest for publisher order tests."""
    manifest = HarborDatasetManifestV1(
        apps=[],
        conversion_failures=[],
        converter=ConverterRecord(
            name="fixture-converter",
            version="1.0.0",
            source_commit=None,
            mapping_digest=f"sha256:{'8' * 64}",
        ),
        dataset=DatasetRecord(
            name="fixture/dataset",
            version="1.0.0",
            title=None,
            description="Publisher test dataset",
            source_revision=SourceRevision(kind="release", value="v1.0.0"),
        ),
        format_version="ge.harbor-dataset-manifest/v1",
        harbor=HarborRecord(version="0.1.0", source_commit=None),
        objects=[],
        provenance=ProvenanceRecord(
            upstream="urn:ge:test:publisher",
            license_expression="UNKNOWN",
            license_source=None,
            source_digest=None,
            notices=[],
        ),
        tasks=[],
    )
    manifest_bytes = manifest.model_dump_json().encode()
    return ValidatedDatasetImport(
        manifest=manifest,
        manifest_bytes=manifest_bytes,
        manifest_digest=digest_bytes(manifest_bytes),
        tasks=(),
        components=(),
        objects=(),
    )


_EXPECTED_CANONICAL_CONSTRAINTS = (
    "trg_canonical_dataset_membership_publication",
    "trg_canonical_dataset_membership_publication_id",
    "trg_canonical_dataset_membership_tasks",
    "trg_canonical_component_binding",
    "trg_canonical_app_binding_reviewed",
    "trg_canonical_app_binding_private",
    "trg_canonical_task_app_binding_tasks",
    "trg_canonical_task_app_binding_reviewed",
    "trg_canonical_task_app_binding_private",
)
_SET_CONSTRAINTS_RE = re.compile(
    r"^\s*SET\s+CONSTRAINTS\s+(.+?)\s+(IMMEDIATE|DEFERRED)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations" / "versions"


class _OrderRecordingSession:
    """Minimal session double that only records event order and callback dispatch."""

    def __init__(
        self,
        *,
        events: list[str],
        deferred_callbacks: dict[str, Callable[[], None]],
        locked_rows: list[Analysis] | None = None,
        predecessor_violation: bool = False,
        commit_error: Exception | None = None,
    ) -> None:
        """Store ordered event sink and deferred callbacks without modeling Postgres."""
        self.events = events
        self._callbacks = dict(deferred_callbacks)
        self._locked_rows = list(locked_rows or ())
        self._predecessor_violation = predecessor_violation
        self._predecessor_immediate = False
        self._commit_error = commit_error
        self.rolled_back = False

    def add(self, row: object) -> None:
        """Accept ORM row staging."""
        del row

    async def flush(self) -> None:
        """Record a flush boundary."""
        self.events.append("flush")

    async def scalar(self, statement: object) -> None:
        """Return no sibling date for publisher helper lookups."""
        del statement
        return None

    async def scalars(self, statement: object) -> Mock:
        """Return pre-seeded locked analysis rows."""
        del statement
        return Mock(all=Mock(return_value=list(self._locked_rows)))

    async def execute(self, statement: object) -> Mock:
        """Record SET CONSTRAINTS and DML order and invoke targeted callbacks."""
        sql = str(statement)
        match = _SET_CONSTRAINTS_RE.match(sql)
        if match is not None:
            raw_targets, mode = match.group(1).strip(), match.group(2).upper()
            targets = (
                ["ALL"]
                if raw_targets.upper() == "ALL"
                else [part.strip() for part in raw_targets.split(",")]
            )
            self.events.append(f"set_constraints:{mode}:{','.join(targets)}")
            if mode == "IMMEDIATE":
                if targets == ["ALL"] or "fk_analyses_previous_analysis_id" in targets:
                    self._predecessor_immediate = True
                to_run = (
                    list(self._callbacks)
                    if targets == ["ALL"]
                    else [name for name in targets if name in self._callbacks]
                )
                for name in to_run:
                    self._callbacks.pop(name)()
            elif targets == ["ALL"] or "fk_analyses_previous_analysis_id" in targets:
                self._predecessor_immediate = False
            return Mock(one_or_none=Mock(return_value=None))
        upper = sql.upper()
        if upper.startswith("UPDATE ANALYSES"):
            self.events.append("update_analyses")
        elif upper.startswith("DELETE FROM ANALYSES"):
            self.events.append("delete_analysis")
            if self._predecessor_violation and self._predecessor_immediate:
                raise IntegrityError(
                    sql, {}, Exception("fk_analyses_previous_analysis_id")
                )
        return Mock(one_or_none=Mock(return_value=None))

    async def rollback(self) -> None:
        """Record transaction rollback."""
        self.rolled_back = True
        self.events.append("rollback")

    async def commit(self) -> None:
        """Drain remaining deferred callbacks at commit and record commit."""
        if self._predecessor_violation and not self._predecessor_immediate:
            raise IntegrityError(
                "COMMIT", {}, Exception("fk_analyses_previous_analysis_id")
            )
        for name in list(self._callbacks):
            self._callbacks.pop(name)()
        if self._commit_error is not None:
            self.events.append("commit_failed")
            raise self._commit_error
        self.events.append("commit")


def _patch_publish_tail(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
    """Stub post-flush publication helpers so their relative order is recorded."""

    def _recorder(label: str) -> AsyncMock:
        """Build an async stub that records *label* into *events*."""

        async def _fn(*_args: object, **_kwargs: object) -> list[object]:
            """Record invocation order and return an empty list."""
            events.append(label)
            return []

        return AsyncMock(side_effect=_fn)

    monkeypatch.setattr(
        "ge_api.services.publication_ranking.publication_families_for_name",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.returned_fork_families",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        _recorder("refresh_run_counts"),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_canonical_members",
        _recorder("lock_canonical_members"),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_task_counts",
        _recorder("refresh_task_counts"),
    )
    monkeypatch.setattr(
        "ge_api.services.lock_order.lock_families",
        _recorder("lock_families"),
    )
    monkeypatch.setattr(
        publish_service, "index_prepared_bundles", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(publish_service, "mark_dataset_round_registry", Mock())
    monkeypatch.setattr(
        publish_service,
        "project_then_mark",
        _recorder("project_then_mark"),
    )
    monkeypatch.setattr(publish_service, "refresh_listings", AsyncMock())
    monkeypatch.setattr(publish_service, "_mark_publication_current", AsyncMock())


async def test_publish_locked_defers_unrelated_viewer_callback_until_after_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid publish checks canonical validators early and leaves viewer deferred."""
    events: list[str] = []
    _patch_publish_tail(monkeypatch, events)
    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={
            "trg_canonical_dataset_membership_publication": lambda: events.append(
                "validator:membership"
            ),
            "campaign_viewers_settle": lambda: events.append(
                "deferred:viewer_callback"
            ),
        },
    )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )

    await publisher._publish_locked(
        session,  # type: ignore[arg-type]
        _validated_import(),
        UploadedDataset(components=(), tasks=(), objects=()),
        PublicationPrecheck(duplicate=False, components=()),
    )
    await session.commit()

    assert events.index("validator:membership") < events.index("lock_canonical_members")
    assert events.index("project_then_mark") < events.index("deferred:viewer_callback")
    assert events.index("deferred:viewer_callback") < events.index("commit")
    names = ",".join(publish_service.CANONICAL_VALIDATION_CONSTRAINTS)
    assert f"set_constraints:DEFERRED:{names}" in events


@pytest.mark.parametrize("validator_name", _EXPECTED_CANONICAL_CONSTRAINTS)
async def test_publish_locked_surfaces_each_canonical_validator_failure_at_flush(
    monkeypatch: pytest.MonkeyPatch,
    validator_name: str,
) -> None:
    """Every canonical validator still raises at flush before locking or projection."""
    events: list[str] = []
    _patch_publish_tail(monkeypatch, events)

    def _fail() -> None:
        """Record failure and raise IntegrityError for *validator_name*."""
        events.append(f"fail:{validator_name}")
        raise IntegrityError("SET CONSTRAINTS", {}, Exception(validator_name))

    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={
            validator_name: _fail,
            "campaign_viewers_settle": lambda: events.append(
                "deferred:viewer_callback"
            ),
        },
    )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )

    with pytest.raises(IntegrityError):
        await publisher._publish_locked(
            session,  # type: ignore[arg-type]
            _validated_import(),
            UploadedDataset(components=(), tasks=(), objects=()),
            PublicationPrecheck(duplicate=False, components=()),
        )

    assert f"fail:{validator_name}" in events
    assert "lock_canonical_members" not in events
    assert "project_then_mark" not in events
    assert "deferred:viewer_callback" not in events


def _sample_analysis() -> Analysis:
    """Build a minimal finished analysis row for deletion tests."""
    return Analysis(
        analysis_id=uuid4(),
        submitted_by="admin-1",
        status=AnalysisStatus.READY,
        agent="se-analyze",
        input_tokens=0,
        cached_input_tokens=0,
        output_tokens=0,
        deployment="local",
        execution="local",
    )


def _patch_deletion_helpers(monkeypatch: pytest.MonkeyPatch, root: Analysis) -> str:
    """Stub deletion plan and notification helpers and return the matching token."""
    plan = _Plan(ordered=[root], followups=[])
    monkeypatch.setattr(deletion_service, "_plan", AsyncMock(return_value=plan))
    monkeypatch.setattr(
        deletion_service, "_observed_results", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        deletion_service, "benchmark_analysis_owners", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        deletion_service, "remember_deleted_analysis_trees", AsyncMock()
    )
    monkeypatch.setattr(deletion_service, "notify_leaderboard_pages", AsyncMock())
    monkeypatch.setattr(deletion_service, "notify_benchmark_analyses", AsyncMock())
    return plan.token


async def test_delete_analysis_commits_before_removing_files_and_defers_viewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deletion commits (running deferred callbacks) before removing run files."""
    events: list[str] = []
    root = _sample_analysis()
    token = _patch_deletion_helpers(monkeypatch, root)
    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={
            "campaign_viewers_settle": lambda: events.append(
                "deferred:viewer_callback"
            ),
        },
        locked_rows=[root],
    )
    store = AsyncMock()
    store.delete_prefix = AsyncMock(
        side_effect=lambda _prefix: events.append("delete_prefix")
    )

    deleted = await delete_analysis(
        session,  # type: ignore[arg-type]
        root,
        Principal(user_id="admin-1", role=Role.ADMIN, display_name="Admin"),
        token,
        store,
    )

    assert deleted == [root.analysis_id]
    assert events.index("delete_analysis") < events.index("deferred:viewer_callback")
    assert events.index("deferred:viewer_callback") < events.index("commit")
    assert events.index("commit") < events.index("delete_prefix")


async def test_delete_analysis_leaves_files_untouched_when_commit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit failure never removes run files while the analysis rows survive."""
    events: list[str] = []
    root = _sample_analysis()
    token = _patch_deletion_helpers(monkeypatch, root)
    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={},
        locked_rows=[root],
        commit_error=RuntimeError("40P01 deadlock at commit"),
    )
    store = AsyncMock()
    store.delete_prefix = AsyncMock(
        side_effect=lambda _prefix: events.append("delete_prefix")
    )

    with pytest.raises(RuntimeError, match="40P01 deadlock at commit"):
        await delete_analysis(
            session,  # type: ignore[arg-type]
            root,
            Principal(user_id="admin-1", role=Role.ADMIN, display_name="Admin"),
            token,
            store,
        )

    assert "commit_failed" in events
    assert "delete_prefix" not in events


async def test_delete_analysis_refuses_predecessor_violation_before_file_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A surviving follow-up fails at DELETE, rolls back, and deletes no files."""
    events: list[str] = []
    root = _sample_analysis()
    token = _patch_deletion_helpers(monkeypatch, root)
    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={
            "campaign_viewers_settle": lambda: events.append(
                "deferred:viewer_callback"
            ),
        },
        locked_rows=[root],
        predecessor_violation=True,
    )
    store = AsyncMock()
    store.delete_prefix = AsyncMock(
        side_effect=lambda _prefix: events.append("delete_prefix")
    )

    with pytest.raises(PluginRunRefused) as exc_info:
        await delete_analysis(
            session,  # type: ignore[arg-type]
            root,
            Principal(user_id="admin-1", role=Role.ADMIN, display_name="Admin"),
            token,
            store,
        )

    assert exc_info.value.code == "stale"
    assert session.rolled_back is True
    assert "delete_prefix" not in events
    assert "deferred:viewer_callback" not in events


async def test_delete_analysis_maps_commit_integrity_error_to_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit-time IntegrityError rolls back, returns stale, and deletes no files."""
    events: list[str] = []
    root = _sample_analysis()
    token = _patch_deletion_helpers(monkeypatch, root)
    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={},
        locked_rows=[root],
        commit_error=IntegrityError("COMMIT", {}, Exception("deferred_violation")),
    )
    store = AsyncMock()
    store.delete_prefix = AsyncMock(
        side_effect=lambda _prefix: events.append("delete_prefix")
    )

    with pytest.raises(PluginRunRefused) as exc_info:
        await delete_analysis(
            session,  # type: ignore[arg-type]
            root,
            Principal(user_id="admin-1", role=Role.ADMIN, display_name="Admin"),
            token,
            store,
        )

    assert exc_info.value.code == "stale"
    assert session.rolled_back is True
    assert "commit_failed" in events
    assert "delete_prefix" not in events


async def test_delete_analysis_continues_post_commit_file_cleanup_on_store_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed post-commit delete_prefix logs and continues removing remaining runs."""
    events: list[str] = []
    first, second = _sample_analysis(), _sample_analysis()
    plan = _Plan(ordered=[first, second], followups=[])
    monkeypatch.setattr(deletion_service, "_plan", AsyncMock(return_value=plan))
    monkeypatch.setattr(
        deletion_service, "_observed_results", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        deletion_service, "benchmark_analysis_owners", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        deletion_service, "remember_deleted_analysis_trees", AsyncMock()
    )
    monkeypatch.setattr(deletion_service, "notify_leaderboard_pages", AsyncMock())
    monkeypatch.setattr(deletion_service, "notify_benchmark_analyses", AsyncMock())
    session = _OrderRecordingSession(
        events=events,
        deferred_callbacks={},
        locked_rows=[first, second],
    )
    store = AsyncMock()

    async def _delete_with_first_failure(prefix: str) -> int:
        """Fail on the first run's prefix and succeed on the second."""
        events.append(f"delete_prefix:{prefix}")
        if str(first.analysis_id) in prefix:
            raise OSError("storage unavailable")
        return 1

    store.delete_prefix = AsyncMock(side_effect=_delete_with_first_failure)

    with caplog.at_level("WARNING"):
        deleted = await delete_analysis(
            session,  # type: ignore[arg-type]
            second,
            Principal(user_id="admin-1", role=Role.ADMIN, display_name="Admin"),
            plan.token,
            store,
        )

    assert deleted == [first.analysis_id, second.analysis_id]
    first_idx = events.index(f"delete_prefix:plugin-runs/{first.analysis_id}/")
    second_idx = events.index(f"delete_prefix:plugin-runs/{second.analysis_id}/")
    assert events.index("commit") < first_idx < second_idx
    assert str(first.analysis_id) in caplog.text


def _strip_downgrade(source: str, tree: ast.Module) -> str:
    """Return *source* with its `downgrade` function body removed."""
    lines = source.splitlines(keepends=True)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade":
            start = node.lineno - 1
            end = node.end_lineno or node.lineno
            return "".join(lines[:start] + lines[end:])
    return source


def _ordered_migration_upgrades() -> list[tuple[Path, str]]:
    """Return every migration file and its non-downgrade source in revision order."""
    by_rev: dict[str, tuple[str | None, Path, str]] = {}
    for path in sorted(_MIGRATIONS_DIR.glob("*.py")):
        source = path.read_text()
        tree = ast.parse(source, filename=str(path))
        rev: str | None = None
        down: str | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "revision":
                        rev = ast.literal_eval(node.value)
                    elif isinstance(target, ast.Name) and target.id == "down_revision":
                        down = ast.literal_eval(node.value)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                if node.target.id == "revision":
                    rev = ast.literal_eval(node.value)
                elif node.target.id == "down_revision":
                    down = ast.literal_eval(node.value)
        if rev is not None:
            by_rev[rev] = (down, path, _strip_downgrade(source, tree))

    ordered: list[tuple[Path, str]] = []
    visited: set[str] = set()

    def visit(rev: str) -> None:
        """Depth-first walk of migration ancestors before visiting *rev*."""
        if rev in visited or rev not in by_rev:
            return
        down, path, upgrade_src = by_rev[rev]
        if isinstance(down, str):
            visit(down)
        elif isinstance(down, tuple):
            for parent in down:
                visit(parent)
        visited.add(rev)
        ordered.append((path, upgrade_src))

    for rev in sorted(by_rev):
        visit(rev)
    return ordered


def test_canonical_validation_constraints_match_migrations() -> None:
    """Named publisher constraints match active trg_canonical_* migration triggers."""
    active: set[str] = set()
    event_re = re.compile(
        r"(CREATE\s+CONSTRAINT\s+TRIGGER|DROP\s+TRIGGER(?:\s+IF\s+EXISTS)?)\s+(trg_canonical_\w+)",
        re.IGNORECASE,
    )
    for _path, upgrade_src in _ordered_migration_upgrades():
        for match in event_re.finditer(upgrade_src):
            action, name = match.group(1).upper(), match.group(2)
            if action.startswith("CREATE"):
                active.add(name)
            else:
                active.discard(name)

    configured = publish_service.CANONICAL_VALIDATION_CONSTRAINTS
    assert len(configured) == len(set(configured))
    assert set(configured) == active


def test_predecessor_constraint_matches_migrations() -> None:
    """Named deletion constraint matches the deferrable predecessor FK in migrations."""
    deferrable_state: bool | None = None
    for _path, upgrade_src in _ordered_migration_upgrades():
        if "fk_analyses_previous_analysis_id" not in upgrade_src:
            continue
        if "create_foreign_key" in upgrade_src:
            deferrable_state = (
                "deferrable=True" in upgrade_src
                and 'initially="DEFERRED"' in upgrade_src
            )
    assert deletion_service.PREDECESSOR_CONSTRAINT == "fk_analyses_previous_analysis_id"
    assert deferrable_state is True
