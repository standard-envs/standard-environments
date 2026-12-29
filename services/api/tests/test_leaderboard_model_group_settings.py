"""Model-group settings, owner context and stored pages, without persisted rows."""

import importlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import CompileError
from sqlalchemy.sql.util import find_tables

from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelPage,
    LeaderboardModelSettingsWrite,
)
from ge_api.schemas import (
    BenchmarkLeaderboardEvidence,
    BenchmarkLeaderboardRow,
    DatasetLeaderboardConfigurationRead,
)
from ge_api.services import leaderboard_model_groups as subject
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
)
from ge_api.services.dataset_groups import DatasetGroupForbidden
from ge_api.services.leaderboard_model_refresh import SetupBuildSnapshot
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    ScoredConfiguration,
)

DIGEST = "sha256:" + "b" * 64
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
FIRST = UUID("00000000-0000-0000-0000-000000000001")
SECOND = UUID("00000000-0000-0000-0000-000000000002")
GROUP = UUID("00000000-0000-0000-0000-000000000004")
OTHER = UUID("00000000-0000-0000-0000-000000000005")
SETTINGS = UUID("00000000-0000-0000-0000-000000000006")
BENCHMARK = UUID("00000000-0000-0000-0000-000000000007")
USER = "user-1"


class Result:
    """The rows one mocked statement returns."""

    def __init__(self, rows: object = ()) -> None:
        """Hold *rows*, read whole, iterated, or as the first one."""
        self._rows = list(rows) if isinstance(rows, (list, tuple)) else rows

    def mappings(self) -> "Result":
        """Member rows already use the selected column names."""
        return self

    def all(self) -> list[object]:
        """Every row the statement selected."""
        return list(self._rows or ())

    def first(self) -> object | None:
        """The first row, or none when the statement selected nothing."""
        rows = self._rows or ()
        return rows[0] if rows else None

    def one_or_none(self) -> object | None:
        """The single row, or none when the statement selected nothing."""
        rows = self._rows or ()
        if len(rows) > 1:
            raise AssertionError(f"expected at most one row, got {len(rows)}")
        return rows[0] if rows else None

    def __iter__(self):
        """Iterate the selected rows, as `execute`'s result does."""
        return iter(self._rows or ())


def _statement(statement: object) -> tuple[str | None, set[str]]:
    """A statement's tables and its SQL with every value in place; the SQL is None for a
    value such as a JSONB list, which no test scopes an owner by."""
    try:
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    except CompileError:
        sql = None
    return sql, {table.name for table in find_tables(statement)}


def _binds(sql: str, key: object) -> bool:
    """Whether the statement binds *key*, as a UUID's dashed or hex form or a string."""
    return str(key) in sql or (isinstance(key, UUID) and key.hex in sql)


def _bound(values: dict[object, object], sql: str) -> object | None:
    """The value held for the key this statement binds, none for another key."""
    for key, value in values.items():
        if _binds(sql, key):
            return value
    return None


@dataclass
class Session:
    """A mocked `AsyncSession` whose reads answer from the statement they are given:
    the tables it names and the owner it binds, never the order the calls arrive in."""

    saved: list[object] = field(default_factory=list)
    groups: list[object] = field(default_factory=list)
    tasks: list[object] = field(default_factory=list)
    versions: list[tuple[str, str, int]] = field(default_factory=list)
    stored: list[object] = field(default_factory=list)
    setups: dict[object, object] = field(default_factory=dict)
    audiences: dict[object, object] = field(default_factory=dict)
    built: dict[object, object] = field(default_factory=dict)
    other: list[object] = field(default_factory=list)
    owner_id: object = None
    added: list[object] = field(default_factory=list)
    deleted: list[object] = field(default_factory=list)
    flushes: int = 0
    asked: list[str | None] = field(default_factory=list)

    def _visible(self, sql: str | None, tables: set[str]) -> bool:
        """Whether the statement asks about the owner this session answers for; a
        statement whose owner bind cannot be read fails instead of answering nothing."""
        if "leaderboard_model_settings" not in tables:
            return True
        if self.owner_id is None:
            if self.saved:
                raise AssertionError("a saved-settings read needs this fake's owner_id")
            return True
        if sql is None:
            raise AssertionError("the fake cannot read this statement's owner bind")
        return _binds(sql, self.owner_id)

    async def execute(self, statement: object) -> Result:
        """Answer from the statement's own tables and owner binds."""
        sql, tables = _statement(statement)
        self.asked.append(sql)
        if not self._visible(sql, tables):
            return Result()
        if {"leaderboard_model_settings", "leaderboard_model_groups"} <= tables:
            return Result(self.saved)
        if "leaderboard_model_groups" in tables:
            return Result(self.groups)
        if "canonical_dataset_tasks" in tables:
            return Result(self.tasks)
        if "tasks" in tables:
            return Result(self.versions)
        if (
            tables & {"analyze_dataset_model_stats", "analyze_model_stats"}
            and not self.stored
            and sql is not None
        ):
            value = _bound(self.built, sql)
            if value is not None:
                row = (
                    value
                    if isinstance(value, tuple)
                    else (value, STAMP if value else None)
                )
                return Result([row])
        return Result(self.stored)

    async def scalars(self, statement: object) -> Result:
        """Answer from the statement's own tables and owner binds."""
        sql, tables = _statement(statement)
        self.asked.append(sql)
        if not self._visible(sql, tables):
            return Result()
        if "leaderboard_model_groups" in tables:
            return Result(self.groups)
        return Result(self.tasks)

    async def scalar(self, statement: object) -> object | None:
        """Answer from the tables and the owner id the statement binds."""
        sql, tables = _statement(statement)
        self.asked.append(sql)
        if sql is None:
            return None
        if tables & {"analyze_dataset_model_stats", "analyze_model_stats"}:
            return _bound(self.built, sql)
        if "leaderboard_model_groups" in tables:
            return _bound(self.audiences, sql)
        return _bound(self.setups, sql)

    async def get(self, model: object, key: object) -> object | None:
        """The row this session holds for *model* and *key*, if any."""
        self.asked.append(f"get {getattr(model, '__name__', model)} {key}")
        return self.built.get((getattr(model, "__name__", model), str(key)))

    def add(self, row: object) -> None:
        """Record a row this session would insert."""
        self.added.append(row)

    async def flush(self) -> None:
        """Count a flush, which a caller needs before it reads the row back."""
        self.flushes += 1

    async def delete(self, row: object) -> None:
        """Record a row this session would delete."""
        self.deleted.append(row)


def _owner(
    *,
    benchmark: object = None,
    principal: object = None,
    kind: str = "custom",
    can_edit: bool = True,
) -> subject.ModelGroupOwner:
    """One audience's owner, as each route builds it."""
    return subject.ModelGroupOwner(
        owner_id=FIRST,
        principal=principal,
        benchmark=benchmark,
        kind=kind,
        can_edit=can_edit,
    )


def _principal(*, admin: bool = False, user_id: str = USER) -> object:
    """A signed-in principal with its dataset authority."""
    return SimpleNamespace(is_admin=admin, user_id=user_id)


def _benchmark(*, archived: bool = False) -> object:
    """A custom benchmark owner record."""
    return SimpleNamespace(
        archived_at=SimpleNamespace() if archived else None,
        benchmark_id=BENCHMARK,
        deletion_started_at=None,
        owner_id=USER,
        visibility="private",
    )


def _task(task_id: UUID, name: str, version: int = 1, org: str = "org") -> object:
    """A visible task's identity and version."""
    return SimpleNamespace(task_id=task_id, org=org, name=name, version=version)


def _definition(
    task_ids: list[UUID] | None = None, **changes: object
) -> dict[str, object]:
    """A saved setup definition with its fixed task identities."""
    ids = [FIRST] if task_ids is None else task_ids
    return {
        "task_ids": [str(task_id) for task_id in ids],
        "task_families": {str(task_id): ["org", "one"] for task_id in ids},
        **changes,
    }


def _group(name: str = "Model A", **changes: object) -> LeaderboardModelGroupDefinition:
    """An allowed model group with an ordered inclusive task version range."""
    values = {
        "group_id": GROUP,
        "name": name,
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0"]},
        **changes,
    }
    return LeaderboardModelGroupDefinition.model_validate(values)


def _body(
    task_ids: list[UUID] | None = None, groups: list[object] | None = None
) -> LeaderboardModelSettingsWrite:
    """A settings write with its client concurrency token."""
    return LeaderboardModelSettingsWrite.model_validate(
        {
            "version": "v1",
            "task_ids": [FIRST] if task_ids is None else task_ids,
            "groups": [_group()] if groups is None else groups,
        }
    )


def _evidence(name: str = "group_evidence") -> sa.CTE:
    """A folded-totals CTE with the columns the page joins read; no test runs it."""
    return sa.select(
        sa.cast(sa.literal(str(FIRST)), sa.UUID).label("task_id"),
        sa.cast(sa.literal(""), sa.Text).label("config_digest"),
        sa.cast(sa.literal("{}"), JSONB).label("config"),
        sa.cast(sa.literal(1), sa.Integer).label("executed_version"),
        sa.cast(sa.literal("org"), sa.Text).label("task_org"),
        sa.cast(sa.literal("one"), sa.Text).label("family_name"),
    ).cte(name)


def _context(
    *,
    owner: object = None,
    tasks: list[object] | None = None,
    members: object = None,
    definition: object = None,
    groups: list[object] | None = None,
    row: object = None,
) -> subject.ModelGroupContext:
    """A setup's context with a saved definition and groups when given."""
    if row is None and definition is not None:
        row = SimpleNamespace(
            id=SETTINGS,
            definition=definition,
            custom_benchmark_id=None,
            dataset_id=FIRST,
            kind="custom",
            dirty=False,
            computed_at=None,
        )
    return subject.ModelGroupContext(
        owner=_owner() if owner is None else owner,
        evidence=_evidence(),
        tasks=tasks or [],
        row=row,
        groups=[] if groups is None else groups,
        members=members,
    )


@pytest.mark.parametrize(
    ("benchmark", "principal", "kind", "can_edit", "editable"),
    [
        (_benchmark(), _principal(), "custom", True, True),
        (_benchmark(), _principal(), "custom", False, False),
        (_benchmark(), _principal(admin=True), "custom", False, True),
        (None, _principal(), "custom", True, True),
        (None, _principal(), "public", True, False),
        (None, _principal(admin=True), "public", True, True),
        (None, None, "public", True, False),
    ],
)
def test_owner_edit_authority_follows_the_benchmark_dataset_and_admin(
    benchmark, principal, kind, can_edit, editable
) -> None:
    """A benchmark editor, its own dataset's creator and an admin may each save."""
    owner = _owner(
        benchmark=benchmark, principal=principal, kind=kind, can_edit=can_edit
    )
    assert owner.editable() is editable


def test_owner_holds_the_rows_of_its_own_audience() -> None:
    """A custom dataset adds the creator to the kind, a public one keeps the kind."""
    custom, _ = _statement(sa.select(_owner(principal=_principal()).holds()))
    public, _ = _statement(
        sa.select(_owner(principal=_principal(), kind="public").holds())
    )
    benchmark, _ = _statement(sa.select(_owner(benchmark=_benchmark()).holds()))
    assert _binds(custom, FIRST) and "kind = 'custom'" in custom
    assert f"created_by = '{USER}'" in custom
    assert "kind = 'public'" in public and "created_by" not in public
    assert "custom_benchmark_id" in benchmark and _binds(benchmark, FIRST)
    assert "dataset_id" not in benchmark


def _answer(value: object, called: list[object], name: str):
    """A patched async helper that records its call and returns *value*."""

    async def answer(*args: object) -> object:
        """Record this helper's call and answer with the value it was given."""
        called.append((name, args))
        return value

    return answer


async def test_benchmark_context_reads_evidence_tasks_and_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark's context takes its own evidence, tasks and member families."""
    called: list[object] = []
    monkeypatch.setattr(
        subject,
        "benchmark_evidence",
        lambda benchmark, principal: (
            called.append(("evidence", benchmark, principal)) or _evidence()
        ),
    )
    monkeypatch.setattr(
        subject,
        "visible_benchmark_group_tasks",
        _answer([_task(FIRST, "one")], called, "tasks"),
    )
    monkeypatch.setattr(
        subject,
        "benchmark_member_families",
        _answer(frozenset({("org", "one")}), called, "members"),
    )
    saved = [
        (SimpleNamespace(id=SETTINGS), None),
        (SimpleNamespace(id=SETTINGS), _group().model_dump(mode="json")),
    ]
    session = Session(owner_id=FIRST, saved=saved)
    benchmark = _benchmark()
    principal = _principal()
    context = await subject.model_group_context(
        session, _owner(benchmark=benchmark, principal=principal)
    )
    assert [call[0] for call in called] == ["evidence", "tasks", "members"]
    assert context.members == frozenset({("org", "one")})
    assert context.row.id == SETTINGS
    assert [group.name for group in context.groups] == ["Model A"]
    assert context.evidence is not None


@pytest.mark.parametrize("kind", ["public", "custom"])
async def test_dataset_context_scopes_the_tasks_by_audience(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A public dataset reads its community's tasks, a custom one its creator's."""
    called: list[object] = []
    monkeypatch.setattr(
        subject,
        "community_scope",
        lambda owner_id: called.append(("community", owner_id)),
    )
    monkeypatch.setattr(
        subject,
        "creator_scope",
        lambda owner_id, user_id: called.append(("creator", owner_id, user_id)),
    )
    monkeypatch.setattr(subject, "group_evidence", lambda scope: scope)
    visibility = Mock(side_effect=lambda _principal: sa.true())
    monkeypatch.setattr(subject, "public_task_clause", lambda: sa.true())
    monkeypatch.setattr(subject, "visible_to", visibility)
    session = Session(owner_id=FIRST, tasks=[_task(FIRST, "one"), _task(SECOND, "two")])
    context = await subject.model_group_context(
        session, _owner(principal=_principal(), kind=kind)
    )
    expected = "community" if kind == "public" else "creator"
    assert [call[0] for call in called] == [expected]
    assert context.members is None
    assert [task.task_id for task in context.tasks] == [FIRST, SECOND]
    assert "canonical_dataset_tasks" in (session.asked[0] or "")
    assert visibility.called is (kind == "custom")


async def test_saved_setup_ids_names_only_the_owners_that_have_a_row() -> None:
    """Each audience's saved setup is reported; one without a row is left out."""
    owners = {
        "custom": _owner(principal=_principal()),
        "public": subject.ModelGroupOwner(
            owner_id=SECOND, principal=_principal(), kind="public"
        ),
    }
    session = Session(setups={FIRST: SETTINGS})
    assert await subject.saved_setup_ids(session, owners) == {"custom": SETTINGS}
    no_rows = Session(setups={})
    assert await subject.saved_setup_ids(no_rows, owners) == {}


async def test_default_audience_is_the_first_with_a_saved_group() -> None:
    """The first audience whose setup holds a group opens the leaderboard; else none."""
    owners = {
        "custom": _owner(principal=_principal()),
        "public": subject.ModelGroupOwner(
            owner_id=SECOND, principal=_principal(), kind="public"
        ),
    }
    only_public = Session(audiences={FIRST: False, SECOND: True})
    assert await subject.default_audience(only_public, owners) == "public"
    both = Session(audiences={FIRST: True, SECOND: True})
    assert await subject.default_audience(both, owners) == "custom"
    neither = Session(audiences={FIRST: False, SECOND: False})
    assert await subject.default_audience(neither, owners) is None


def test_summary_reports_a_saved_task_the_viewer_can_no_longer_see() -> None:
    """A saved family the viewer cannot see marks the setup unavailable and empty."""
    context = _context(
        tasks=[_task(SECOND, "visible")],
        definition={
            "task_ids": [str(FIRST)],
            "task_families": {str(FIRST): ["other", "x"]},
        },
    )
    summary = subject.read_model_summary(context)
    assert summary.unavailable is True
    assert summary.task_ids == []
    assert summary.task_count == 1


def test_benchmark_version_moves_with_the_offered_families() -> None:
    """A benchmark's token adds the offered families, so a stale save is refused."""
    context = _context(
        owner=_owner(benchmark=_benchmark(), principal=_principal()),
        tasks=[_task(FIRST, "one"), _task(SECOND, "two")],
        members=frozenset({("org", "one")}),
        definition=_definition([]),
    )
    offered = subject._version(context)
    dataset = _context(definition=_definition([]))
    assert offered != subject._version(dataset)
    assert subject._version(dataset) == subject._version(
        _context(definition=_definition([]))
    )


def test_families_drop_a_member_that_left_and_join_a_following_setup() -> None:
    """A member that left the benchmark is dropped; a following setup takes new ones."""
    tasks = [_task(FIRST, "one"), _task(SECOND, "two", 2)]
    dropped = _context(
        tasks=tasks,
        members=frozenset({("org", "one")}),
        definition={
            "task_ids": [str(FIRST), str(SECOND)],
            "task_families": {str(FIRST): ["org", "one"], str(SECOND): ["org", "two"]},
        },
    )
    assert subject.setup_families(dropped) == {("org", "one"): str(FIRST)}
    following = _context(
        tasks=tasks,
        members=frozenset({("org", "one"), ("org", "two")}),
        definition=_definition([FIRST], follows_members=True),
    )
    assert subject.setup_families(following) == {
        ("org", "one"): str(FIRST),
        ("org", "two"): str(SECOND),
    }


def test_families_refuse_a_setup_whose_tasks_all_left() -> None:
    """A saved setup with nothing left cannot produce an empty model leaderboard."""
    context = _context(
        tasks=[_task(FIRST, "one"), _task(SECOND, "two")],
        members=frozenset(),
        definition=_definition([FIRST, SECOND]),
    )
    with pytest.raises(BenchmarkRevisionNotFound, match="every saved"):
        subject.setup_families(context)


def test_group_comparison_copies_the_saved_boundaries() -> None:
    """A model group's evidence rule is its saved range and harness versions."""
    group = _group()
    comparison = subject.group_comparison(group, [FIRST, SECOND])
    assert comparison.group_id == GROUP
    assert comparison.task_ids == [FIRST, SECOND]
    assert (comparison.task_version_from, comparison.task_version_to) == (1, 3)
    assert comparison.harness_versions == {"codex": ["1.0"]}


@pytest.mark.parametrize(
    ("archived", "definition", "unavailable", "editable"),
    [
        (False, _definition([FIRST]), False, True),
        (True, _definition([FIRST]), False, True),
        (False, None, False, True),
    ],
)
def test_summary_reports_archived_unavailable_and_edit_authority(
    archived: bool, definition: object, unavailable: bool, editable: bool
) -> None:
    """The summary states the owner's archive, a lost saved task and who may edit."""
    context = _context(
        owner=_owner(benchmark=_benchmark(archived=archived), principal=_principal()),
        tasks=[_task(FIRST, "one")],
        members=frozenset({("org", "one")}),
        definition=definition,
    )
    summary = subject.read_model_summary(context)
    assert summary.archived is archived
    assert summary.unavailable is unavailable
    assert summary.editable is editable
    assert summary.task_count == 1
    assert summary.settings_id == (SETTINGS if definition is not None else None)


class Observed(NamedTuple):
    """One observed configuration, which a caller reads as a row or by attribute."""

    harness: str
    harness_version: str
    model_provider: str | None
    model_name: str | None
    reasoning_effort: str | None
    config_digest: str


def _config(
    harness: str = "codex",
    version: str = "1.0",
    provider: str | None = "openai",
    model: str | None = "model-a",
    effort: str | None = "high",
    digest: str = "digest-1",
) -> Observed:
    """One observed configuration, as the editor read selects it."""
    return Observed(harness, version, provider, model, effort, digest)


async def test_settings_read_offers_family_versions_and_ordered_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The editor read offers each family's versions and one row per model identity."""
    context = _context(
        tasks=[_task(FIRST, "one", 1), _task(SECOND, "one", 2)],
        definition=_definition([FIRST]),
        row=SimpleNamespace(
            id=SETTINGS,
            definition=_definition([FIRST]),
            custom_benchmark_id=None,
            dataset_id=FIRST,
            kind="custom",
            dirty=False,
            computed_at=None,
        ),
    )
    session = Session(versions=[("org", "one", 1), ("org", "one", 2)])
    configurations = [
        _config(model="model-b", effort="high", digest="digest-1"),
        _config(model="model-a", effort=None, digest="digest-2"),
        _config(model="model-a", effort=None, provider=None, digest="digest-2"),
    ]
    monkeypatch.setattr(
        subject,
        "observed_configurations",
        AsyncMock(return_value=configurations),
    )
    monkeypatch.setattr(
        subject, "observed_efforts", AsyncMock(return_value={"digest-1": ("low",)})
    )
    read = await subject.read_model_settings(session, context)
    assert [task.task_name for task in read.tasks] == ["one"]
    assert read.tasks[0].versions == [1, 2]
    assert read.task_versions == [1, 2]
    assert read.harness_versions == {"codex": ["1.0"]}
    assert [
        (model.model_provider, model.model_name, model.reasoning_effort)
        for model in read.models
    ] == [("openai", "model-a", None), ("openai", "model-b", "high")]
    assert read.models[1].effective_reasoning_effort == "high"
    assert read.models[0].effective_reasoning_effort is None


def _writable(
    *,
    owner: object = None,
    row: object = None,
    groups: list[object] | None = None,
    definition: object = None,
) -> subject.ModelGroupContext:
    """A setup's context whose saved row and groups a save may replace."""
    if row is None:
        row = SimpleNamespace(
            id=SETTINGS,
            definition=definition or _definition([FIRST]),
            custom_benchmark_id=None,
            dataset_id=FIRST,
            kind="custom",
            created_by=USER,
            dirty=False,
            computed_at=None,
            updated_at=None,
        )
    return subject.ModelGroupContext(
        owner=_owner(principal=_principal()) if owner is None else owner,
        evidence=_evidence(),
        tasks=[_task(FIRST, "one")],
        row=row,
        groups=[] if groups is None else groups,
        members=None,
    )


#: Where a save's imported helpers live, since each is imported inside the call.
WRITES = {
    "notify_comparison_definition": "ge_api.services.live_changes",
    "mark_setups": "ge_api.services.leaderboard_model_refresh",
    "request_rebuilds": "ge_api.services.analyze_rebuild",
    "unstore_new_creator": "ge_api.services.leaderboard_totals",
}


def _patch_write(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Patch the writes a save makes beside its own rows, returning the recorders."""
    recorded: dict[str, object] = {}
    for name, module_name in WRITES.items():
        recorder = Mock() if name == "request_rebuilds" else AsyncMock()
        recorded[name] = recorder
        monkeypatch.setattr(importlib.import_module(module_name), name, recorder)
    return recorded


async def test_write_refuses_a_non_editor_and_a_stale_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only an editor may save, and only against the token this read produced."""
    recorded = _patch_write(monkeypatch)
    session = Session()
    public = _writable(
        owner=_owner(principal=_principal(), kind="public"),
        definition=_definition([FIRST]),
    )
    with pytest.raises(DatasetGroupForbidden, match="only an admin"):
        await subject.write_model_settings(session, public, _body())
    context = _writable()
    with pytest.raises(CustomBenchmarkConflict, match="changed"):
        await subject.write_model_settings(session, context, _body())
    assert recorded["mark_setups"].called is False


async def test_write_creates_the_row_and_unstores_a_new_creator_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first save inserts the setup row and unstores a creator's dataset view."""
    recorded = _patch_write(monkeypatch)
    context = _writable(row=None, definition=None)
    context = subject.ModelGroupContext(
        context.owner, context.evidence, context.tasks, None, [], None
    )
    body = _body(groups=[_group()])
    body.version = subject._version(context)
    session = Session()
    saved = await subject.write_model_settings(session, context, body)
    row = session.added[0]
    assert row.dataset_id == FIRST and row.kind == "custom"
    assert row.created_by == USER
    assert row.definition == {
        "task_ids": [str(FIRST)],
        "task_families": {str(FIRST): ["org", "one"]},
    }
    assert session.flushes == 2
    recorded["unstore_new_creator"].assert_awaited_once_with(session, FIRST, USER)
    recorded["notify_comparison_definition"].assert_awaited_once()
    recorded["mark_setups"].assert_awaited_once()
    recorded["request_rebuilds"].assert_called_once()
    assert saved.row is row
    assert [group.name for group in saved.groups] == ["Model A"]


async def test_write_moves_updates_and_deletes_the_stored_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A save keeps a group's UUID, reorders it, and deletes the one it dropped."""
    recorded = _patch_write(monkeypatch)
    kept = SimpleNamespace(
        group_id=GROUP, position=1, definition=_group().model_dump(mode="json")
    )
    dropped = SimpleNamespace(group_id=OTHER, position=0, definition={})
    context = _writable(groups=[_group(), _group(name="Model B", group_id=OTHER)])
    session = Session(groups=[kept, dropped])
    body = _body(task_ids=[FIRST], groups=[_group(name="Model A2")])
    body.version = subject._version(context)
    await subject.write_model_settings(session, context, body)
    assert kept.position == 0 and kept.definition["name"] == "Model A2"
    assert session.added == []
    assert session.deleted == [dropped]
    recorded["notify_comparison_definition"].assert_awaited_once()


async def test_write_inserts_a_benchmark_setup_without_unstoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark save inserts by benchmark id and unstores nothing."""
    recorded = _patch_write(monkeypatch)
    benchmark_owner = _owner(benchmark=_benchmark(), principal=_principal())
    context = _writable(owner=benchmark_owner, row=None, definition=None)
    context = subject.ModelGroupContext(
        context.owner, context.evidence, context.tasks, None, [], None
    )
    body = _body(groups=[_group()])
    body.version = subject._version(context)
    session = Session()
    await subject.write_model_settings(session, context, body)
    row = session.added[0]
    assert row.custom_benchmark_id == FIRST
    assert row.dataset_id is None
    assert row.kind == "benchmark"
    recorded["unstore_new_creator"].assert_not_awaited()
    kwargs = recorded["notify_comparison_definition"].await_args.kwargs
    assert kwargs["public"] is False
    assert kwargs["benchmark"] is context.owner.benchmark


async def test_write_announces_a_public_dataset_change_to_its_creator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A public dataset save announces the change publicly and names its creator."""
    recorded = _patch_write(monkeypatch)
    context = _writable(owner=_owner(principal=_principal(admin=True), kind="public"))
    body = _body(groups=[_group()])
    body.version = subject._version(context)
    stored = SimpleNamespace(group_id=GROUP, position=0, definition={})
    session = Session(groups=[stored])
    await subject.write_model_settings(session, context, body)
    kwargs = recorded["notify_comparison_definition"].await_args.kwargs
    assert kwargs["public"] is True
    assert kwargs["recipients"] == (USER,)
    assert kwargs["benchmark"] is None


async def test_write_skips_the_definition_notify_when_nothing_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rewriting the same definition and groups announces nothing and still rebuilds."""
    recorded = _patch_write(monkeypatch)
    group = _group()
    context = _writable(groups=[group])
    context = subject.ModelGroupContext(
        context.owner,
        context.evidence,
        context.tasks,
        context.row,
        [group],
        None,
    )
    session = Session(
        groups=[SimpleNamespace(group_id=GROUP, position=0, definition={})]
    )
    body = _body(task_ids=[FIRST], groups=[_group()])
    body.version = subject._version(context)
    await subject.write_model_settings(session, context, body)
    recorded["notify_comparison_definition"].assert_not_awaited()
    recorded["mark_setups"].assert_awaited_once()
    recorded["request_rebuilds"].assert_called_once()


async def test_stored_page_needs_a_saved_row_and_a_signed_in_viewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup with no row, or a request with no viewer, reads live instead."""
    monkeypatch.setattr(subject, "scores_state", AsyncMock(return_value=(False, False)))
    no_row = _context()
    session = Session()
    assert (
        await subject._stored_model_page(
            session, no_row, [str(FIRST)], limit=50, offset=0, sort=()
        )
        is None
    )
    assert session.asked == []
    no_viewer = _writable(owner=_owner(principal=None, kind="public"))
    assert (
        await subject._stored_model_page(
            Session(stored=[SimpleNamespace(page={})]),
            no_viewer,
            [str(FIRST)],
            limit=50,
            offset=0,
            sort=(),
        )
        is None
    )


async def test_stored_page_answers_from_the_store_beside_its_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored page is asked with this read's owner, flags, sort and window."""
    stored = SimpleNamespace(page={})
    page = SimpleNamespace(items=[])
    monkeypatch.setattr(subject, "scores_state", AsyncMock(return_value=(True, False)))
    monkeypatch.setattr(subject, "reads_stored_setup", AsyncMock(return_value=True))
    from_store = AsyncMock(return_value=page)
    monkeypatch.setattr(subject, "answer_from_store", from_store)
    session = Session(stored=[stored])
    got = await subject._stored_model_page(
        session,
        _writable(),
        [str(FIRST), str(SECOND)],
        limit=4,
        offset=2,
        sort=("rank",),
    )
    assert got is page
    args, kwargs = from_store.await_args.args, from_store.await_args.kwargs
    assert args[1] is stored and args[2] is True
    assert args[3] is LeaderboardModelPage
    assert args[4] == ("dataset", FIRST)
    assert args[5] == (True, False)
    assert (kwargs["limit"], kwargs["offset"], kwargs["sort"]) == (4, 2, ("rank",))


@pytest.mark.parametrize(
    ("benchmark", "coverage", "may_read", "reads", "expected"),
    [
        (None, None, True, True, False),
        (SimpleNamespace(archived_at=None), object(), True, False, True),
        (SimpleNamespace(archived_at=None), object(), False, False, False),
        (None, object(), False, True, True),
        (None, object(), True, False, False),
    ],
)
async def test_stored_setup_reads_by_the_coverage_and_owner_rule(
    monkeypatch: pytest.MonkeyPatch,
    benchmark: object,
    coverage: object,
    may_read: bool,
    reads: bool,
    expected: bool,
) -> None:
    """No coverage is unreadable; a benchmark and a dataset each use their rule."""
    monkeypatch.setattr(subject, "coverage_of", Mock(return_value=coverage))
    may = AsyncMock(return_value=may_read)
    dataset = AsyncMock(return_value=reads)
    monkeypatch.setattr(subject, "viewer_may_read_stored_page", may)
    monkeypatch.setattr(subject, "viewer_reads_dataset_page", dataset)
    session = Session()
    got = await subject.reads_stored_setup(
        session, _principal(), benchmark, SimpleNamespace()
    )
    assert got is expected
    if coverage is None:
        may.assert_not_awaited()
        dataset.assert_not_awaited()
    elif benchmark is not None:
        may.assert_awaited_once()
        dataset.assert_not_awaited()
    else:
        dataset.assert_awaited_once()
        may.assert_not_awaited()


def _scored_row() -> BenchmarkLeaderboardRow:
    """A leaderboard row as the scoring service presents one configuration."""
    configuration = DatasetLeaderboardConfigurationRead(
        digest=DIGEST,
        model_provider="openai",
        model_name="model-a",
        harness="harbor",
        harness_version="1.0",
        reasoning_effort="high",
        judges=[],
    )
    return BenchmarkLeaderboardRow(
        configuration_id="identity",
        configuration=configuration,
        mean_score=0.75,
        completed_rounds=2,
        task_count=1,
        covered_tasks=1,
        next_round_covered_tasks=1,
        pass_at_k={"1": 0.5},
        evidence=[
            BenchmarkLeaderboardEvidence(
                task_id=FIRST,
                task_digest="sha256:" + "a" * 64,
                configuration_id=DIGEST,
                task_version=1,
                task_name="one",
                trial_id=SECOND,
                job_id=SECOND,
                group_id=GROUP,
                round_number=1,
                score=0.75,
                included=True,
            )
        ],
    )


def test_model_rows_keep_saved_identities_for_scored_and_empty_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each group keeps its UUID and name; an unscored one shows no figure."""
    scored = _group()
    empty = _group(
        name="Model B",
        group_id=OTHER,
        model_provider="google",
        model_name="model-b",
        reasoning_effort=None,
        harness_versions={"codex": ["1.0", "2.0"], "claude-code": ["3.0"]},
    )
    merge = Mock()
    monkeypatch.setattr(subject, "leaderboard_row", Mock(return_value=_scored_row()))
    monkeypatch.setattr(subject, "merge_original_configurations", merge)
    observed = SimpleNamespace(observed={"config-1": ("high",)})
    rows = subject._model_rows(
        [scored, empty],
        [str(FIRST)],
        {str(GROUP): observed},
        {str(GROUP): [("config-1", {"model": "x"})]},
        round_group=None,
    )
    assert [row.model_group_id for row in rows] == [GROUP, OTHER]
    assert [row.model_group_name for row in rows] == ["Model A", "Model B"]
    assert rows[0].mean_score == 0.75
    placeholder = rows[1]
    assert placeholder.mean_score is None
    assert (placeholder.completed_rounds, placeholder.covered_tasks) == (0, 0)
    assert placeholder.task_count == 1
    assert placeholder.pass_at_k == {}
    assert placeholder.configuration.harness == "Mixed (claude-code, codex)"
    assert placeholder.configuration.harness_version == "Mixed (1.0, 2.0, 3.0)"
    assert placeholder.configuration.model_name == "model-b"
    assert merge.called


#: Where the build's imported helpers live, each imported inside the call.
BUILDS = {
    "read_setup_build_snapshot": "ge_api.services.leaderboard_model_refresh",
    "setup_definition_digest": "ge_api.services.leaderboard_model_refresh",
    "folded_evidence": "ge_api.services.leaderboard_totals",
}


def _patch_build(
    monkeypatch: pytest.MonkeyPatch, **answers: object
) -> dict[str, object]:
    """Patch the reads and writes a build makes beside its own rows."""
    recorded: dict[str, object] = {}
    for name, module_name in BUILDS.items():
        recorder = AsyncMock(return_value=answers.get(name))
        recorded[name] = recorder
        monkeypatch.setattr(importlib.import_module(module_name), name, recorder)
    page = AsyncMock(return_value=answers.get("page"))
    recorded["model_group_page"] = page
    monkeypatch.setattr(subject, "model_group_page", page)
    recorded["store"] = AsyncMock(return_value=True)
    recorded["build_model_setup"] = AsyncMock(return_value=recorded["store"])
    monkeypatch.setattr(
        importlib.import_module("ge_api.services.analyze_stats"),
        "build_model_setup",
        recorded["build_model_setup"],
    )
    monkeypatch.setattr(
        subject,
        "creator_scope",
        lambda owner_id, user_id: sa.true(),
    )
    monkeypatch.setattr(subject, "group_evidence", lambda scope: _evidence())
    return recorded


def _settings_row(*, benchmark: bool = False, created_by: object = USER) -> object:
    """A saved setup row of a dataset or a benchmark."""
    return SimpleNamespace(
        id=SETTINGS,
        custom_benchmark_id=BENCHMARK if benchmark else None,
        dataset_id=None if benchmark else FIRST,
        kind="benchmark" if benchmark else "custom",
        created_by=created_by,
        definition=_definition([FIRST]),
        dirty=False,
        computed_at=None,
    )


def _snapshot() -> SetupBuildSnapshot:
    """A setup's stamps before a build, with no definition digest yet."""
    return SetupBuildSnapshot(
        kind="dataset",
        definition_digest=None,
        settings_computed_at=None,
        board_computed_at=None,
        page_digest=None,
    )


async def test_build_keeps_no_page_for_a_setup_with_no_creator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom dataset whose creator is gone keeps no page and no comparison."""
    monkeypatch.setattr(
        subject.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=None),
    )
    recorded = _patch_build(
        monkeypatch,
        read_setup_build_snapshot=_snapshot(),
        setup_definition_digest="digest",
    )
    build = await subject.build_model_group_settings(Session(), _settings_row())
    assert await build(Session()) is True
    args = recorded["build_model_setup"].await_args.args
    assert args[2] is None
    assert (args[3], args[4]) == (None, [])
    assert recorded["build_model_setup"].await_args.kwargs["windows"] == {}
    recorded["setup_definition_digest"].assert_awaited_once()
    assert recorded["model_group_page"].called is False


async def test_build_saves_a_dataset_page_with_its_groups_and_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build scores the saved groups, names their windows and stores what it read."""
    principal = _principal()
    monkeypatch.setattr(
        subject.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=principal),
    )
    monkeypatch.setattr(
        subject, "_families", Mock(return_value={("org", "one"): str(FIRST)})
    )
    page = SimpleNamespace(items=[])
    recorded = _patch_build(
        monkeypatch,
        read_setup_build_snapshot=_snapshot(),
        setup_definition_digest="fallback",
        folded_evidence=_evidence(),
        page=page,
    )
    session = Session(
        owner_id=FIRST,
        saved=[
            (_settings_row(), None),
            (_settings_row(), _group().model_dump(mode="json")),
        ],
    )
    context = _writable(groups=[_group()], row=_settings_row())
    monkeypatch.setattr(subject, "model_group_context", AsyncMock(return_value=context))
    build = await subject.build_model_group_settings(session, _settings_row())
    await build(session)
    args = recorded["build_model_setup"].await_args.args
    assert args[3] is page
    assert args[4] == [FIRST]
    kwargs = recorded["build_model_setup"].await_args.kwargs
    assert kwargs["windows"] == {GROUP: (1, 3)}
    assert kwargs["snapshot"].definition_digest is not None
    assert kwargs["snapshot"].definition_digest != "fallback"
    recorded["setup_definition_digest"].assert_not_awaited()


async def test_build_keeps_no_page_for_a_saved_task_that_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saved task that left stores no page and still rebuilds the board."""
    principal = _principal()
    monkeypatch.setattr(
        subject.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=principal),
    )
    monkeypatch.setattr(
        subject,
        "_families",
        Mock(
            side_effect=BenchmarkRevisionNotFound("every saved model-group task left")
        ),
    )
    recorded = _patch_build(
        monkeypatch, read_setup_build_snapshot=_snapshot(), folded_evidence=_evidence()
    )
    context = _writable(groups=[_group()])
    monkeypatch.setattr(subject, "model_group_context", AsyncMock(return_value=context))
    build = await subject.build_model_group_settings(Session(), _settings_row())
    await build(Session())
    assert recorded["build_model_setup"].await_args.args[3] is None
    assert recorded["build_model_setup"].await_args.args[4] == []


async def test_build_marks_a_benchmark_available_through_its_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark build loads its owner's benchmark, and keeps no page when it left."""
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id=USER, archived_at=None)
    monkeypatch.setattr(
        subject.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        subject,
        "load_owned",
        AsyncMock(side_effect=CustomBenchmarkNotFound("no active owner")),
    )
    recorded = _patch_build(
        monkeypatch,
        read_setup_build_snapshot=_snapshot(),
        setup_definition_digest="digest",
    )
    session = Session(built={("CustomBenchmark", str(BENCHMARK)): benchmark})
    build = await subject.build_model_group_settings(
        session, _settings_row(benchmark=True)
    )
    await build(session)
    assert recorded["build_model_setup"].await_args.args[3] is None
    assert [sql for sql in session.asked if sql and sql.startswith("get ")] == [
        f"get CustomBenchmark {BENCHMARK}"
    ]


async def test_store_builds_and_stores_the_page_on_one_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rebuild entrypoint builds and stores with the session it was given."""
    stored: list[object] = []

    async def store(session: object) -> bool:
        """Record the session the build stores with, as a build's result does."""
        stored.append(session)
        return True

    monkeypatch.setattr(
        subject, "build_model_group_settings", AsyncMock(return_value=store)
    )
    session = Session()
    assert await subject.store_model_group_settings(session, _settings_row()) is True
    assert subject.build_model_group_settings.await_args.args[1].id == SETTINGS
    assert subject.build_model_group_settings.await_args.kwargs == {
        "ask_reader_rebuild": True
    }
    assert stored == [session]


async def test_page_marks_a_never_built_setup_as_building(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saved setup with a pending build answers Building, not a live read."""
    building = Mock(return_value="measured later")
    monkeypatch.setattr(subject, "_stored_model_page", AsyncMock(return_value=None))
    monkeypatch.setattr(subject, "building_page", building)
    monkeypatch.setattr(subject, "score_samples", AsyncMock())
    context = _writable(groups=[_group()])
    context.row.dirty = True
    session = Session(built={"analyze_dataset_model_stats": False})
    page = await subject.model_group_page(session, context)
    assert page == "measured later"
    args = building.call_args.args
    assert args[0] is LeaderboardModelPage
    assert args[1] == ("dataset", FIRST)
    assert args[2] == "missing"
    assert building.call_args.kwargs["limit"] == 50
    subject.score_samples.assert_not_awaited()


async def test_page_rows_come_from_the_folded_evidence_of_a_custom_creator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A built page scores the creator's folded totals, not the request's live CTE."""
    monkeypatch.setattr(subject, "_stored_model_page", AsyncMock(return_value=None))
    monkeypatch.setattr(subject, "score_samples", AsyncMock(return_value={}))
    monkeypatch.setattr(subject, "order_page", AsyncMock(return_value=[]))
    monkeypatch.setattr(subject, "scores_state", AsyncMock(return_value=(False, False)))
    evidence = AsyncMock(return_value=_evidence("folded_evidence"))
    monkeypatch.setattr(subject, "dataset_read_evidence", evidence)
    context = _writable(groups=[_group()])
    context = subject.ModelGroupContext(
        context.owner,
        _evidence("live_evidence"),
        context.tasks,
        context.row,
        context.groups,
        None,
    )
    context.row.computed_at = STAMP
    session = Session(built={"analyze_dataset_model_stats": True})
    page = await subject.model_group_page(session, context)
    evidence.assert_awaited_once_with(session, FIRST, USER, context.owner.principal)
    samples = subject.score_samples.await_args.args[1]
    samples_sql = str(samples.compile())
    assert "folded_evidence" in samples_sql
    assert "live_evidence" not in samples_sql
    assert page.benchmark_id == FIRST
    assert page.total == 1


async def test_page_answers_a_stored_page_without_scoring_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored page that this reader may have answers the read, and nothing scores."""
    stored = LeaderboardModelPage(
        benchmark_id=FIRST,
        items=[],
        incomplete=[],
        total=0,
        limit=50,
        offset=0,
        revision="r",
        revisions=[],
        unresolved_group_ids=[],
    )
    monkeypatch.setattr(subject, "_stored_model_page", AsyncMock(return_value=stored))
    monkeypatch.setattr(subject, "score_samples", AsyncMock())
    context = _writable(groups=[_group()])
    assert await subject.model_group_page(Session(), context) is stored
    subject.score_samples.assert_not_awaited()


async def test_page_merges_every_scored_groups_original_configurations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each scored group keeps the configurations the evidence was merged from."""
    scored = ScoredConfiguration(
        rounds=1,
        covered_tasks=1,
        next_round_covered_tasks=1,
        mean_score=0.5,
        attempts={str(FIRST): 1},
        successes={str(FIRST): 1},
        judges=[],
        samples=[
            {
                "config": {},
                "original_config_digest": "d1",
                "included": True,
                "trial_id": SECOND,
                "root_trial_id": FIRST,
            }
        ],
    )
    merge = Mock()
    monkeypatch.setattr(subject, "_stored_model_page", AsyncMock(return_value=None))
    monkeypatch.setattr(
        subject, "score_samples", AsyncMock(return_value={str(GROUP): scored})
    )
    monkeypatch.setattr(subject, "leaderboard_row", Mock(return_value=_scored_row()))
    monkeypatch.setattr(subject, "merge_original_configurations", merge)
    monkeypatch.setattr(subject, "order_page", AsyncMock(return_value=[]))
    monkeypatch.setattr(subject, "scores_state", AsyncMock(return_value=(False, False)))
    context = _writable(groups=[_group()])
    page = await subject.model_group_page(Session(), context, use_prepared=False)
    assert page.total == 1
    assert merge.call_args.args[1] == [("d1", {})]
