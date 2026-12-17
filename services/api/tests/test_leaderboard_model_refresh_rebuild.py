"""Model-setup marks, build snapshots and rebuilds, without persisted rows."""

import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.sql.util import find_tables
from sqlalchemy.sql.visitors import iterate

from ge_api.services import leaderboard_model_refresh as subject
from ge_api.services.analyze_parts import clear_mark
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.leaderboard_model_refresh import SetupBuildSnapshot
from ge_api.services.run_groups import canonical_run_group_digest

SETUP = UUID("00000000-0000-0000-0000-000000000010")
OTHER_SETUP = UUID("00000000-0000-0000-0000-000000000011")
OWNER = UUID("00000000-0000-0000-0000-000000000020")
BOARD = UUID("00000000-0000-0000-0000-000000000030")
OTHER_BOARD = UUID("00000000-0000-0000-0000-000000000031")
USER = "user-1"
DIGEST = "sha256:" + "a" * 64
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
LATER = datetime(2026, 1, 2, tzinfo=UTC)


class Result:
    """The rows one mocked statement returns."""

    def __init__(self, rows: object = ()) -> None:
        """Hold *rows*, read whole, iterated, as tuples or as the one row."""
        self._rows = list(rows) if isinstance(rows, (list, tuple)) else rows

    def all(self) -> list[object]:
        """Every row the statement selected."""
        return list(self._rows or ())

    def one_or_none(self) -> object | None:
        """The single row, or none when the statement selected nothing."""
        rows = self._rows or ()
        return rows[0] if rows else None

    def tuples(self) -> "Result":
        """The rows as tuples, which this result already keeps."""
        return self

    def __iter__(self):
        """Iterate the selected rows."""
        return iter(self._rows or ())


class Scope:
    """The async scope a sessionmaker or a read scope opens."""

    def __init__(self, session: object) -> None:
        """Hold the session this scope yields."""
        self.session = session

    async def __aenter__(self) -> object:
        """Open the scope with its session."""
        return self.session

    async def __aexit__(self, *_exc: object) -> None:
        """Close the scope."""
        return None


def _statement(statement: object) -> tuple[str | None, set[str]]:
    """A statement's tables and its SQL with values in place; None for a value such as a
    JSONB list that has no literal form, which no answer here is scoped by."""
    try:
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    except sa.exc.CompileError:
        sql = None
    return sql, {table.name for table in find_tables(statement)}


@dataclass
class Session:
    """A mocked `AsyncSession` answering from each statement's own tables, owner binds
    and the writes already taken, never from the order a caller happens to call it."""

    held: list[object] = field(default_factory=list)
    stored_ids: list[object] = field(default_factory=list)
    digest_rows: list[object] = field(default_factory=list)
    groups: list[object] = field(default_factory=list)
    boards: list[object] = field(default_factory=list)
    seen: list[object] = field(default_factory=list)
    pending: list[object] = field(default_factory=list)
    unstored: dict[str, list[object]] = field(default_factory=dict)
    board_pairs: list[object] = field(default_factory=list)
    settings: object = None
    updated: bool = False
    writes: list[object] = field(default_factory=list)
    asked: list[str | None] = field(default_factory=list)

    def begin(self) -> Scope:
        """Open the transaction a rebuild's write half takes."""
        return Scope(self)

    async def execute(self, statement: object, rows: object = None) -> Result:
        """Answer from the statement's tables, binds and the writes already taken."""
        sql, tables = _statement(statement)
        self.asked.append(sql)
        text = (sql or "").upper()
        if rows is not None or "INSERT" in text:
            self.writes.append((statement, rows))
            return Result()
        if text.lstrip().startswith("UPDATE"):
            self.updated = True
            return Result()
        if "custom_benchmarks" in tables:
            return Result(self.held)
        if tables & {"analyze_dataset_model_stats", "analyze_model_stats"}:
            if "COMPUTED_AT IS NULL" in text:
                name = (
                    "analyze_model_stats"
                    if "ANALYZE_MODEL_STATS " in text
                    else "analyze_dataset_model_stats"
                )
                return Result(self.unstored.get(name, []))
            if "MD5" in text:
                return Result([tuple(self.boards[0])] if self.boards else [])
            if "BOARD_ID" in text:
                return Result(self.board_pairs)
            return Result(self.boards)
        if "DIRTY IS TRUE" in text:
            return Result(self.pending if self.updated else self.seen)
        if tables == {"leaderboard_model_settings", "leaderboard_model_groups"}:
            if "EXISTS" in text:
                return Result(self.held)
            return Result(self.digest_rows)
        return Result([self.settings] if self.settings is not None else [])

    async def scalars(self, statement: object) -> Result:
        """Answer from the statement's own tables."""
        sql, tables = _statement(statement)
        self.asked.append(sql)
        text = (sql or "").upper()
        if text.lstrip().startswith("UPDATE"):
            self.updated = True
            return Result()
        if tables & {"analyze_dataset_model_stats", "analyze_model_stats"}:
            return Result(self.boards if "BOARD_ID" in text else self.stored_ids)
        if "ANY (" in text and "leaderboard_model_settings" in tables:
            return Result(self.stored_ids)
        if "CREATED_BY" in text or "BENCHMARK_ID" in text or "DATASET_ID" in text:
            return Result(self.held)
        return Result(self.groups)

    async def scalar(self, statement: object) -> object | None:
        """Answer the single-row read this statement makes."""
        sql, _tables = _statement(statement)
        self.asked.append(sql)
        return self.settings


class Counted:
    """A change's `CountedBy`: what it counts and whether a setup's builder sees it."""

    def __init__(self, *, counts: bool = True) -> None:
        """Record whether this change counts what a setup's builder reads."""
        self.counts = counts
        self.ons: list[object] = []
        self.reads: list[object] = []

    def on(self, families: object) -> "Counted":
        """The same change, counting only this setup's saved families."""
        self.ons.append(families)
        return self

    async def stored_on(self, _session: object, _table: object) -> object:
        """A condition true for the setups this change already stores a trial of."""
        return sa.true()

    async def __call__(self, _session: object, builder: object) -> bool:
        """Whether this change counts trials the setup's builder would read."""
        self.reads.append(builder)
        return self.counts


class FakeCounted:
    """The `CountedBy` class itself, whose one-read index answers every setup."""

    @classmethod
    async def read_all(cls, _session: object, asked: object) -> None:
        """Answer every setup's builder read in one call, as the real index does."""
        cls.reads = list(asked)


def _setup_row(
    *,
    settings_id: UUID = SETUP,
    definition: object = None,
    kind: str = "custom",
    dirty: bool = True,
    updated_at: datetime = STAMP,
    computed_at: datetime | None = None,
) -> object:
    """A saved setup row as the mark and rebuild reads select it."""
    return SimpleNamespace(
        id=settings_id,
        definition={"task_ids": []} if definition is None else definition,
        kind=kind,
        created_by=USER if kind == "custom" else None,
        custom_benchmark_id=OWNER if kind == "benchmark" else None,
        dataset_id=None if kind == "benchmark" else OWNER,
        dirty=dirty,
        updated_at=updated_at,
        computed_at=computed_at,
    )


def _families(*names: str, org: str = "org") -> dict[str, object]:
    """A saved definition holding these task families."""
    tasks = [UUID(int=index + 1) for index in range(len(names))]
    return {
        "task_ids": [str(task) for task in tasks],
        "task_families": {
            str(task): [org, name] for task, name in zip(tasks, names, strict=True)
        },
    }


def test_setup_families_follows_members_and_reads_a_fixed_list() -> None:
    """A following or older save reads tasks now; a fixed save names its families."""
    definition = _families("one", "two")
    assert subject.setup_families(definition) == {("org", "one"), ("org", "two")}
    assert subject.setup_families(definition | {"follows_members": True}) is None
    assert subject.setup_families({"task_ids": ["x"]}) is None
    assert subject.setup_families({"task_ids": []}) == set()


async def test_setup_boards_makes_a_placeholder_for_a_new_group_and_keeps_rows() -> (
    None
):
    """A setup holding a group but no board gets a placeholder; a removed group keeps
    its row until the rebuild drops it."""
    session = Session(held=[(SETUP, OWNER)], boards=[BOARD])
    boards = await subject.setup_boards(session, "dataset", [SETUP, OTHER_SETUP])
    assert boards == [BOARD]
    statement, rows = session.writes[0]
    assert "ON CONFLICT DO NOTHING" in str(statement)
    assert rows == [
        {
            "settings_id": SETUP,
            "dataset_id": OWNER,
            "trial_ids": [],
            "run_group_ids": [],
        }
    ]
    assert await subject.setup_boards(session, "dataset", []) == []


async def test_mark_setups_writes_the_row_and_marks_its_boards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A data mark dirties the setup row and marks each board with the same reason."""
    mark_boards = AsyncMock()
    boards = AsyncMock(return_value=[BOARD])
    monkeypatch.setattr(subject, "mark_boards", mark_boards)
    monkeypatch.setattr(subject, "setup_boards", boards)
    monkeypatch.setattr(subject, "reach", Mock())
    session = Session()
    await subject.mark_setups(session, "benchmark", [SETUP], "data", (("a", "b", []),))
    boards.assert_awaited_once_with(session, "benchmark", [SETUP])
    mark_boards.assert_awaited_once_with(session, [BOARD], "data", (("a", "b", []),))
    assert any(
        (sql or "").lstrip().upper().startswith("UPDATE") for sql in session.asked
    )


async def test_mark_setups_holds_the_row_of_a_going_runs_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A score mark leaves the setup row clean and marks only its boards."""
    mark_boards = AsyncMock()
    monkeypatch.setattr(subject, "mark_boards", mark_boards)
    monkeypatch.setattr(subject, "setup_boards", AsyncMock(return_value=[BOARD]))
    monkeypatch.setattr(subject, "reach", Mock())
    session = Session()
    await subject.mark_setups(session, "benchmark", [SETUP], "score")
    assert not any(
        (sql or "").lstrip().upper().startswith("UPDATE") for sql in session.asked
    )
    mark_boards.assert_awaited_once_with(session, [BOARD], "score", ())


async def test_mark_model_group_settings_reports_whether_one_was_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One owner's mark is that owner's single row in `mark_model_settings_of`."""
    marked = AsyncMock(return_value={SETUP})
    monkeypatch.setattr(subject, "mark_model_settings_of", marked)
    counted = Counted()
    session = Session()
    assert (
        await subject.mark_model_group_settings(
            session, "dataset", OWNER, "data", (), counted=counted, held_only=True
        )
        is True
    )
    args, kwargs = marked.await_args.args, marked.await_args.kwargs
    assert args[:3] == (session, "dataset", {OWNER: counted})
    assert kwargs == {"families": None, "held_only": True}
    marked.return_value = set()
    assert await subject.mark_model_group_settings(session, "dataset", OWNER) is False


def _patch_marks(
    monkeypatch: pytest.MonkeyPatch, **answers: object
) -> dict[str, object]:
    """Patch the collaborators a mark reads, returning the recorders."""
    recorded: dict[str, Mock] = {
        "mark_setups": AsyncMock(),
        "marks_of": AsyncMock(return_value=answers.get("marks", {})),
        "clear_mark": AsyncMock(return_value=answers.get("cleared", True)),
        "hold_mark": AsyncMock(),
        "build": AsyncMock(return_value=answers.get("store")),
        "stamp": AsyncMock(),
    }
    monkeypatch.setattr(subject, "mark_setups", recorded["mark_setups"])
    monkeypatch.setattr(subject, "marks_of", recorded["marks_of"])
    monkeypatch.setattr(subject, "clear_mark", recorded["clear_mark"])
    monkeypatch.setattr(subject, "hold_mark", recorded["hold_mark"])
    monkeypatch.setattr(subject, "build_model_group_settings", recorded["build"])
    monkeypatch.setattr(subject, "_stamp_built", recorded["stamp"])
    monkeypatch.setattr(subject, "scored_changes", AsyncMock(return_value=set()))
    monkeypatch.setattr(subject, "CountedBy", FakeCounted)
    monkeypatch.setattr(
        subject, "drain_board_lap", lambda _name: contextlib.nullcontext()
    )
    monkeypatch.setattr(subject, "pass_lap", lambda _name: contextlib.nullcontext())
    monkeypatch.setattr(subject, "pass_count", Mock())
    monkeypatch.setattr(subject, "pass_marks", Mock())
    monkeypatch.setattr(
        subject,
        "DRAIN_BOARD_TIMING",
        SimpleNamespace(get=lambda: SimpleNamespace(setup_rows=0)),
    )
    return recorded


@pytest.mark.parametrize("kind", ["nope", "dataset"])
async def test_mark_model_settings_of_answers_nothing_without_owners(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A board kind with no setup column, or no owners, marks nothing."""
    recorded = _patch_marks(monkeypatch)
    assert await subject.mark_model_settings_of(Session(), kind, {}) == set()
    recorded["mark_setups"].assert_not_awaited()


async def test_mark_model_settings_of_marks_a_setup_storing_the_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup already storing a trial of the change is marked, whatever it builds."""
    counted = Counted(counts=False)
    recorded = _patch_marks(monkeypatch)
    session = Session(
        held=[(SETUP, {"task_ids": [], "follows_members": True}, "user-1", OWNER)],
        stored_ids=[SETUP],
        seen=[],
    )
    marked = await subject.mark_model_settings_of(
        session, "dataset", {OWNER: counted}, "data"
    )
    assert marked == {OWNER}
    recorded["mark_setups"].assert_awaited_once_with(
        session, "dataset", [SETUP], "data", ()
    )
    assert counted.ons == []


async def test_mark_model_settings_of_skips_a_setup_that_saved_other_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup whose saved families do not touch the change is left alone."""
    recorded = _patch_marks(monkeypatch)
    session = Session(
        held=[
            (SETUP, _families("other"), "user-1", OWNER),
            (OTHER_SETUP, _families("one"), "user-1", OWNER),
        ]
    )
    marked = await subject.mark_model_settings_of(
        session,
        "dataset",
        {OWNER: Counted()},
        "data",
        families={("org", "one")},
    )
    assert marked == {OWNER}
    assert recorded["mark_setups"].await_args.args[2] == [OTHER_SETUP]


async def test_mark_model_settings_of_counts_only_the_saved_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The change is narrowed to a setup's saved families before its build is asked."""
    counted = Counted(counts=True)
    recorded = _patch_marks(monkeypatch)
    session = Session(held=[(SETUP, _families("one"), "user-1", OWNER)])
    await subject.mark_model_settings_of(session, "dataset", {OWNER: counted}, "data")
    assert counted.ons == [{("org", "one")}]
    assert counted.reads
    recorded["mark_setups"].assert_awaited_once()


async def test_mark_model_settings_of_skips_a_setup_the_change_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup whose builder reads none of the change's trials is not marked."""
    counted = Counted(counts=False)
    recorded = _patch_marks(monkeypatch)
    session = Session(held=[(SETUP, {}, "user-1", OWNER)])
    assert (
        await subject.mark_model_settings_of(session, "dataset", {OWNER: counted})
        == set()
    )
    recorded["mark_setups"].assert_not_awaited()


async def test_mark_model_settings_of_holds_only_a_setup_whose_board_is_score_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`held_only` keeps a setup whose board carries a score mark and drops the rest."""
    counted = Counted()
    recorded = _patch_marks(
        monkeypatch, marks={BOARD: (DIGEST, "score"), OTHER_BOARD: (DIGEST, "data")}
    )
    session = Session(
        held=[
            (SETUP, {}, "user-1", OWNER),
            (OTHER_SETUP, {}, "user-1", OWNER),
        ],
        board_pairs=[(SETUP, BOARD), (OTHER_SETUP, OTHER_BOARD)],
    )
    marked = await subject.mark_model_settings_of(
        session, "dataset", {OWNER: counted}, "data", held_only=True
    )
    assert marked == {OWNER}
    assert recorded["mark_setups"].await_args.args[2] == [SETUP]


async def test_stamp_built_leaves_a_setup_dirty_when_a_mark_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A left mark keeps the setup dirty and asks a non-final listing refresh."""
    listing = AsyncMock()
    monkeypatch.setattr("ge_api.services.public_benchmarks.ask_setup_listing", listing)
    session = Session()
    await subject._stamp_built(lambda: Scope(session), SETUP, STAMP, True)
    sql = "\n".join(text for text in session.asked if text)
    assert "updated_at=clock_timestamp()" in sql
    assert "dirty=" in sql
    listing.assert_awaited_once_with(session, SETUP, final=False)


async def test_stamp_built_clears_dirt_only_when_the_row_has_not_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean build clears `dirty` when `updated_at` still matches the read."""
    listing = AsyncMock()
    monkeypatch.setattr("ge_api.services.public_benchmarks.ask_setup_listing", listing)
    session = Session()
    await subject._stamp_built(lambda: Scope(session), SETUP, STAMP, False)
    update = [text for text in session.asked if text and "CASE" in text][0]
    assert "leaderboard_model_settings.updated_at = '" in update
    assert STAMP.date().isoformat() in update
    assert "!= " not in update and "clock_timestamp()" not in update
    listing.assert_awaited_once_with(session, SETUP, final=True)


async def test_setup_definition_digest_covers_the_ordered_groups() -> None:
    """A saved setup digests its definition with each group in stored order."""
    definition = _families("one")
    group = {
        "group_id": str(BOARD),
        "name": "Model A",
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 2,
        "harness_versions": {"codex": ["1.0"]},
    }
    second = group | {"group_id": str(OTHER_BOARD), "name": "Model B"}
    session = Session(digest_rows=[(definition, group), (definition, second)])
    digest = await subject.setup_definition_digest(session, SETUP)
    assert any(
        "ORDER BY leaderboard_model_groups.position" in (sql or "")
        for sql in session.asked
    )
    assert digest == canonical_run_group_digest(
        {**definition, "groups": [group, second]}
    )
    assert digest != canonical_run_group_digest(
        {**definition, "groups": [second, group]}
    )
    assert await subject.setup_definition_digest(Session(digest_rows=[]), SETUP) is None


def test_setup_builder_names_who_each_setup_is_built_as() -> None:
    """A benchmark builds as its owner, a personal setup as its creator, a public one
    with no account."""
    sql, _tables = _statement(sa.select(subject._setup_builder()))
    assert "custom_benchmarks.owner_id" in sql
    assert "coalesce(leaderboard_model_settings.created_by" in sql
    assert "NULL" in sql.upper()


async def test_reading_a_build_snapshot_carries_the_board_stamp() -> None:
    """A stored page snapshots its stamp and digest; a setup without one, neither."""
    stored = _setup_row(computed_at=STAMP)
    session = Session(boards=[(LATER, "b" * 64)])
    snapshot = await subject.read_setup_build_snapshot(session, stored)
    assert snapshot == SetupBuildSnapshot(
        kind="dataset",
        definition_digest=None,
        settings_computed_at=STAMP,
        board_computed_at=LATER,
        page_digest="b" * 64,
    )
    empty = await subject.read_setup_build_snapshot(Session(boards=[]), stored)
    assert (empty.board_computed_at, empty.page_digest) == (None, None)


def _rebuild_patches(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    *,
    store: object = None,
    build_error: Exception | None = None,
    marks: dict[object, object] | None = None,
    cleared: bool = True,
    keeps: tuple[UUID, ...] = (),
) -> dict[str, Mock]:
    """Patch a rebuild's collaborators and hand it a maker over *session*."""
    scored = subject.SCORED
    held = subject.HELD
    monkeypatch.setattr(subject, "SCORED", type(scored)("test-scored"))
    monkeypatch.setattr(subject, "HELD", type(held)("test-held"))
    recorded = _patch_marks(monkeypatch, marks=marks or {}, cleared=cleared)
    monkeypatch.setattr(subject, "reading", lambda _maker: lambda: Scope(session))

    async def keeping(_session: object, _settings: object) -> object:
        """Hold the marks this build keeps and hand back the store it read."""
        for board in keeps:
            subject.HELD.get().add(board)
        return store

    if build_error is not None:
        recorded["build"].side_effect = build_error
    else:
        recorded["build"].side_effect = keeping
    return recorded


@pytest.mark.parametrize(
    ("build_error", "store", "failed", "stamped", "again"),
    [
        (None, AsyncMock(return_value=True), False, True, False),
        (RuntimeError("build broke"), None, True, False, False),
    ],
)
async def test_rebuild_stores_and_stamps_or_records_a_failed_build(
    monkeypatch: pytest.MonkeyPatch,
    build_error: Exception | None,
    store: object,
    failed: bool,
    stamped: bool,
    again: bool,
) -> None:
    """A stored build is stamped; a raised one is failed; neither owes a pass."""
    session = Session(seen=[(SETUP, STAMP)], settings=_setup_row(), boards=[BOARD])
    recorded = _rebuild_patches(
        monkeypatch, session, store=store, build_error=build_error
    )
    result = await subject.rebuild_model_group_settings(
        lambda: Scope(session), "dataset", OWNER
    )
    assert (result.again, result.failed) == (again, failed)
    if stamped:
        assert recorded["stamp"].await_args.args[1:] == (SETUP, STAMP, False)
    else:
        recorded["stamp"].assert_not_awaited()


async def test_rebuild_owes_another_pass_to_a_discarded_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that stores nothing leaves its setup dirty and is retried."""
    session = Session(
        seen=[(SETUP, STAMP)],
        settings=_setup_row(),
        boards=[BOARD],
        pending=[(SETUP, STAMP)],
        updated=True,
    )
    recorded = _rebuild_patches(
        monkeypatch, session, store=AsyncMock(return_value=False)
    )
    result = await subject.rebuild_model_group_settings(
        lambda: Scope(session), "dataset", OWNER
    )
    assert (result.again, result.failed) == (True, False)
    recorded["stamp"].assert_not_awaited()
    scoped = [
        sql for sql in session.asked if sql and "leaderboard_model_settings.id =" in sql
    ]
    assert scoped and all(OWNER.hex in sql or str(OWNER) in sql for sql in scoped)


async def test_rebuild_holds_a_kept_mark_and_clears_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held board keeps its mark; a board no longer held has its mark cleared."""
    session = Session(
        seen=[(SETUP, STAMP)], settings=_setup_row(), boards=[BOARD, OTHER_BOARD]
    )
    recorded = _rebuild_patches(
        monkeypatch,
        session,
        store=AsyncMock(return_value=True),
        marks={BOARD: (DIGEST, "score"), OTHER_BOARD: (DIGEST, "data")},
        keeps=(BOARD,),
    )
    await subject.rebuild_model_group_settings(lambda: Scope(session), "dataset", OWNER)
    recorded["hold_mark"].assert_awaited_once_with(session, BOARD, DIGEST)
    recorded["clear_mark"].assert_awaited_once_with(session, OTHER_BOARD, DIGEST)
    assert recorded["stamp"].await_args.args[3] is False


async def test_rebuild_stays_dirty_while_a_mark_cannot_be_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mark the rebuild cannot clear leaves the setup owing its next pass."""
    session = Session(
        seen=[(SETUP, STAMP)], settings=_setup_row(), boards=[OTHER_BOARD]
    )
    recorded = _rebuild_patches(
        monkeypatch,
        session,
        store=AsyncMock(return_value=True),
        marks={OTHER_BOARD: (DIGEST, "data")},
        cleared=False,
    )
    await subject.rebuild_model_group_settings(lambda: Scope(session), "dataset", OWNER)
    assert recorded["stamp"].await_args.args[3] is True


async def test_definition_mark_arriving_during_build_survives_older_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that saw DATA cannot clear a newer DEFINITION mark."""
    mark = {"digest": "old-data", "why": "data"}

    def matches(statement: object) -> bool:
        """Apply the actual statement's digest condition to the current mark."""
        guards = [
            expression.right.value
            for expression in iterate(statement.whereclause)
            if getattr(getattr(expression, "left", None), "name", None) == "digest"
            and hasattr(getattr(expression, "right", None), "value")
        ]
        return not guards or mark["digest"] in guards

    class MarkSession(Session):
        """Model the mark row while using the real conditional clear statements."""

        async def scalars(self, statement: object) -> Result:
            """Delete the mark only when the statement's digest condition matches."""
            if isinstance(statement, sa.sql.dml.Delete):
                if matches(statement):
                    mark["why"] = "deleted"
                    return Result(["definition"])
                return Result()
            return await super().scalars(statement)

        async def execute(self, statement: object, rows: object = None) -> object:
            """Apply the clear's conditional update without touching the newer mark."""
            if isinstance(statement, sa.sql.dml.Update):
                if matches(statement):
                    mark["why"] = "score"
                    return SimpleNamespace(rowcount=1)
                return SimpleNamespace(rowcount=0)
            return await super().execute(statement, rows)

    session = MarkSession(
        seen=[(SETUP, STAMP)],
        settings=_setup_row(),
        boards=[BOARD],
        pending=[(SETUP, LATER)],
        updated=False,
    )

    async def store(_session: object) -> bool:
        """A newer definition mark arrives after the build read its old mark."""
        mark.update(digest="new-definition", why="definition")
        session.updated = True
        return True

    recorded = _rebuild_patches(
        monkeypatch,
        session,
        store=store,
        marks={BOARD: ("old-data", "data")},
    )
    monkeypatch.setattr(subject, "clear_mark", clear_mark)
    result = await subject.rebuild_model_group_settings(
        lambda: Scope(session), "benchmark", OWNER
    )
    assert mark == {"digest": "new-definition", "why": "definition"}
    assert recorded["stamp"].await_args.args[3] is True
    assert result == RebuildPass(again=True, failed=False)


async def test_rebuild_reports_a_mark_that_arrived_while_it_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup marked again during its build owes another pass."""
    session = Session(
        seen=[(SETUP, STAMP)], settings=_setup_row(), pending=[(SETUP, LATER)]
    )

    async def stamp(
        _maker: object, _settings: object, _stamp: object, _left: bool
    ) -> None:
        session.updated = True

    recorded = _rebuild_patches(
        monkeypatch, session, store=AsyncMock(return_value=True)
    )
    recorded["stamp"].side_effect = stamp
    result = await subject.rebuild_model_group_settings(
        lambda: Scope(session), "dataset", OWNER
    )
    assert result == RebuildPass(True, False)


async def test_rebuild_skips_a_setup_that_is_no_longer_dirty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup cleared before its turn builds nothing and stamps nothing."""
    session = Session(seen=[(SETUP, STAMP)], settings=_setup_row(dirty=False))
    recorded = _rebuild_patches(
        monkeypatch, session, store=AsyncMock(return_value=True)
    )
    result = await subject.rebuild_model_group_settings(
        lambda: Scope(session), "dataset", OWNER
    )
    assert result == RebuildPass(False, False)
    recorded["build"].assert_not_awaited()
    recorded["stamp"].assert_not_awaited()


async def test_marked_model_group_owners_names_the_owners_of_both_kinds() -> None:
    """Every marked setup's kind and owner is reported, and only a dirty row counts."""
    session = Session(held=[OWNER])
    assert await subject.marked_model_group_owners(session) == {
        ("benchmark", OWNER),
        ("dataset", OWNER),
    }
    assert len(session.asked) == 2
    assert all("dirty IS true" in sql for sql in session.asked)
    assert all("settings_column" not in sql for sql in session.asked)


async def test_backfill_marks_an_unstored_setup_and_asks_for_its_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup holding groups, never built and with no stored row is marked once."""
    recorded = _patch_marks(monkeypatch)
    request_rebuilds = Mock()
    monkeypatch.setattr(
        "ge_api.services.analyze_rebuild.request_rebuilds", request_rebuilds
    )
    session = Session(
        unstored={
            "analyze_model_stats": [(SETUP, OWNER), (OTHER_SETUP, OWNER)],
            "analyze_dataset_model_stats": [(SETUP, OWNER)],
        }
    )
    maker = lambda: Scope(session)  # noqa: E731 - the maker a worker runs with
    assert await subject._mark_unstored_setups(maker) == 3
    assert recorded["mark_setups"].await_count == 2
    assert all(
        call.kwargs["cause"] == "setup_backfill"
        for call in request_rebuilds.call_args_list
    )
    assert [call.args[1] for call in request_rebuilds.call_args_list] == [
        [("benchmark", OWNER)],
        [("dataset", OWNER)],
    ]


async def test_backfill_answers_how_many_it_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start-up backfill reports the count its own commit marked."""
    _patch_marks(monkeypatch)
    monkeypatch.setattr("ge_api.services.analyze_rebuild.request_rebuilds", Mock())
    session = Session(
        unstored={
            "analyze_model_stats": [(SETUP, OWNER), (OTHER_SETUP, OWNER)],
            "analyze_dataset_model_stats": [(SETUP, OWNER)],
        }
    )
    assert await subject.backfill_model_setups(lambda: Scope(session)) == 3


async def test_backfill_answers_zero_and_retries_beside_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed backfill marks nothing and is queued beside its siblings."""
    retry = Mock()
    monkeypatch.setattr(subject, "retry_beside", retry)
    monkeypatch.setattr(
        subject, "_mark_unstored_setups", AsyncMock(side_effect=RuntimeError("db down"))
    )
    assert await subject.backfill_model_setups(lambda: None) == 0
    retry.assert_called_once()
    assert retry.call_args.args[1] == "model setup backfill"
