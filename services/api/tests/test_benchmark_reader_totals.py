"""A benchmark's ordinary readers get its committed groups through its own read context,
and each family whose totals differ from the owner's is replaced whole (STA-878a)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import LeaderboardTaskTotals, RunGroup
from ge_api.services import benchmark_reader_totals, leaderboard_groups
from ge_api.services.benchmark_reader_totals import (
    ORDINARY_AUDIENCE,
    family_replacement,
)
from ge_api.services.leaderboard_totals import TOTALS_COLUMNS

BENCHMARK = uuid4()
#: The owner's stored key, and the ordinary readers' rows of the same benchmark.
OWNER = ("benchmark", BENCHMARK, "")
READER = ("benchmark", BENCHMARK, ORDINARY_AUDIENCE)
F, G, H = ("org", "f"), ("org", "g"), ("org", "h")
START = datetime(2026, 12, 1, tzinfo=UTC)
CONFIG = {"model_name": "m", "harness": "codex", "reasoning_effort": "high"}


def _row(family: str, *roots: int, owner=OWNER, **given: Any) -> dict[str, Any]:
    """One totals row of *family* holding one solved attempt per run root in *roots*,
    shaped as `totals_select` writes it."""
    trials = [UUID(int=root) for root in roots]
    name = family.split("/")[1]
    row: dict[str, Any] = {
        "owner_kind": owner[0],
        "owner_id": owner[1],
        "creator": owner[2],
        "round_pool": "pool",
        "config_digest": "d1",
        "task_key": family,
        "config": CONFIG,
        "attempts": len(roots),
        "successes": len(roots),
        "rewards": [1.0] * len(roots),
        "solved": [True] * len(roots),
        "trial_ids": trials,
        "root_trial_ids": trials,
        "order_started_at": [START + timedelta(minutes=root) for root in roots],
        "root_agent_job_ids": [UUID(int=1000 + root) for root in roots],
        "root_finished_at": [START + timedelta(minutes=root + 1) for root in roots],
        "task_ids": [UUID(int=9)] * len(roots),
        "ran_task_ids": [UUID(int=9)] * len(roots),
        "task_orgs": ["org"] * len(roots),
        "family_names": [name] * len(roots),
        "executed_versions": [1] * len(roots),
        "task_digests": ["sha"] * len(roots),
        "task_names": [name] * len(roots),
        "job_ids": [UUID(int=2000 + root) for root in roots],
        "judges": [{"backend": "claude", "effort": "high"}] * len(roots),
        "writer_version": 3,
        **given,
    }
    assert list(row) == list(TOTALS_COLUMNS)
    return row


def _join(group: Any) -> str:
    """The name a group join reads its run group under."""
    return group.__tablename__ if group is RunGroup else sa.inspect(group).name


def test_a_private_grant_reaches_a_committed_group_the_campaign_scope_does_not(
    monkeypatch,
):
    """The readers' scope opens the benchmark's committed groups through its own read
    context at every group join; the campaign's leaves only a published one open."""
    groups: list[tuple[Any, str, Any]] = []
    tasks: list[tuple[Any, Any]] = []
    shared, visible = (
        leaderboard_groups.shared_group,
        leaderboard_groups.task_visible_to,
    )

    def group_read(principal, group=RunGroup, *, benchmark_id=None):
        """Record the audience and context of one group join."""
        groups.append((principal, _join(group), benchmark_id))
        return shared(principal, group, benchmark_id=benchmark_id)

    def task_read(principal, *, benchmark_id=None):
        """Record the audience and context of the newer-version read."""
        tasks.append((principal, benchmark_id))
        return visible(principal, benchmark_id=benchmark_id)

    monkeypatch.setattr(leaderboard_groups, "shared_group", group_read)
    monkeypatch.setattr(leaderboard_groups, "task_visible_to", task_read)

    leaderboard_groups.group_evidence(leaderboard_groups.reader_group_scope(BENCHMARK))
    reader, reader_tasks = set(groups), set(tasks)
    groups.clear()
    tasks.clear()
    leaderboard_groups.group_evidence(leaderboard_groups.shared_group_scope(BENCHMARK))

    joins = ("run_groups", "scored_group")
    assert reader == {(None, join, BENCHMARK) for join in joins}
    assert set(groups) == {(None, join, None) for join in joins}
    assert reader_tasks == set(tasks) == {(None, BENCHMARK)}


class _Session:
    """Answers the totals table's read with the owner's stored rows and any other read
    with the readers' rows, keeping each statement."""

    def __init__(self, base: list[dict], reader: list[dict]) -> None:
        """Hold the rows each read answers."""
        self.base, self.reader = base, reader
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        """Record *statement* and answer its rows as mappings."""
        self.statements.append(statement)
        stored = LeaderboardTaskTotals.__table__ in statement.get_final_froms()
        rows = self.base if stored else self.reader
        return SimpleNamespace(mappings=lambda: iter(rows))


#: The criteria selecting the owner's stored rows, each SQL beside the value it binds.
OWNER_ROWS = [
    ("leaderboard_task_totals.owner_kind = %(owner_kind_1)s", "benchmark"),
    ("leaderboard_task_totals.owner_id = %(owner_id_1)s::UUID", BENCHMARK),
    ("leaderboard_task_totals.creator = %(creator_1)s", ""),
]
F_G_H = ["org/f", "org/g", "org/h"]


def _criteria(statement: Any) -> list[tuple[str, Any]]:
    """Each WHERE criterion of *statement* as its SQL beside the one value it binds."""
    found = []
    for criterion in statement.whereclause.clauses:
        compiled = criterion.compile(dialect=postgresql.dialect())
        (value,) = compiled.params.values()
        found.append((str(compiled), value))
    return found


def _projection(monkeypatch) -> tuple[list[tuple], object]:
    """Record the readers' scope and totals build; the build is one select."""
    built: list[tuple] = []
    scope = object()

    def reader_scope(benchmark_id):
        """Record the benchmark whose readers' scope is built."""
        built.append(("scope", benchmark_id))
        return scope

    def totals(read, owner, families):
        """Record the scope, owner and families the projection totals."""
        built.append(("totals", read, owner, families))
        return [sa.select(sa.literal(1))]

    monkeypatch.setattr(benchmark_reader_totals, "reader_group_scope", reader_scope)
    monkeypatch.setattr(benchmark_reader_totals, "scope_totals", totals)
    return built, scope


async def test_the_reader_loses_f_and_gains_h(monkeypatch):
    """The owner holds F={a,b} and G={c}, the readers G={c} and H={d}: F and H are
    replaced, F with no rows and H with d alone, and G keeps the owner's row."""
    built, scope = _projection(monkeypatch)
    a, b, c, d = 1, 2, 3, 4
    base = [_row("org/f", a, b), _row("org/g", c)]
    reader = [_row("org/g", c, owner=READER), _row("org/h", d, owner=READER)]
    session = _Session(base, reader)

    found = await benchmark_reader_totals.reader_replacement(
        session, BENCHMARK, {F, G, H}
    )

    assert found.compared == {"org/f", "org/g", "org/h"}
    assert found.families == {"org/f": (), "org/h": (reader[1],)}
    assert built == [("scope", BENCHMARK), ("totals", scope, READER, {F, G, H})]
    named = ("leaderboard_task_totals.task_key = ANY (%(param_1)s::TEXT[])", F_G_H)
    assert _criteria(session.statements[0]) == [*OWNER_ROWS, named]


async def test_a_whole_benchmark_compares_every_family_either_side_holds(monkeypatch):
    """With no families named, the owner's whole stored scope is read and each family
    found on either side is compared."""
    built, scope = _projection(monkeypatch)
    session = _Session([_row("org/f", 1)], [_row("org/h", 2, owner=READER)])

    found = await benchmark_reader_totals.reader_replacement(session, BENCHMARK)

    assert found.compared == {"org/f", "org/h"}
    assert set(found.families) == {"org/f", "org/h"}
    assert built[1] == ("totals", scope, READER, None)
    assert _criteria(session.statements[0]) == OWNER_ROWS


def test_a_different_retained_root_replaces_a_family_whose_totals_agree():
    """A tie kept another root: attempts and successes agree, the evidence does not."""
    found = family_replacement([_row("org/g", 3)], [_row("org/g", 5, owner=READER)])

    assert set(found.families) == {"org/g"}


def test_attempt_order_and_value_types_replace_a_family():
    """The same attempts in another order, or a judge value of another type, differ."""
    first, second = _row("org/f", 1, 2), _row("org/g", 3, judges=[{"score": 1}])
    reordered = _row(
        "org/f", 2, 1, owner=READER, order_started_at=first["order_started_at"]
    )
    retyped = _row("org/g", 3, owner=READER, judges=[{"score": True}])

    found = family_replacement([first, second], [reordered, retyped])

    assert set(found.families) == {"org/f", "org/g"}


def test_storage_columns_and_key_order_never_replace_a_family():
    """Where a row is stored, its writer version and a judge's key order are not what
    it holds, so such a family is the owner's."""
    owner = _row("org/f", 1, judges=[{"backend": "claude", "effort": "high"}])
    reader = _row(
        "org/f",
        1,
        owner=("benchmark", uuid4(), ORDINARY_AUDIENCE),
        writer_version=2,
        judges=[{"effort": "high", "backend": "claude"}],
    )

    found = family_replacement([owner], [reader])

    assert found.compared == {"org/f"} and found.families == {}


def test_a_named_family_empty_on_both_sides_is_compared_and_kept():
    """A family the caller names that neither side holds is compared and needs no
    replacement, so a later writer can drop an old one."""
    found = family_replacement([], [], ["org/gone"])

    assert found.compared == {"org/gone"} and found.families == {}
