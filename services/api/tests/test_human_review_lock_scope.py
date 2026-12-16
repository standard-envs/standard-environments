"""The locks preparation, opens and saves take on one task's comparison: its family's
and its benchmark's shared review keys, then the comparison in one review scope."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import combinations
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.human_review_access import (
    HumanReviewReadOnly,
    TaskFamily,
    _lock_scope,
    _Scope,
)
from ge_core.ports.identity import Principal, Role

BENCHMARK = UUID("6f1c2a52-8f0e-4c55-9f3e-2d4b7a1e9c10")
OTHER_BENCHMARK = UUID("0b7d9e31-4a6c-4f2e-8d15-c3a9e7f20b44")
NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
WRITER = Principal(user_id="u1", role=Role.CONTRIBUTOR)
EDIT_REFUSAL = r"^benchmark Edit access is required to record your review$"


def _keyed_scope(benchmark: UUID | None, owner: str | None) -> _Scope:
    """A scope on one deployment, keyed in the layout `scope_key` writes for it."""
    parts = [f"benchmark:{benchmark}"] if benchmark else []
    parts += [f"owner:{owner}"] if owner else []
    return _Scope(benchmark, owner, "prod", ":".join([*parts, "deployment:prod"]))


#: Each (scope, task) locked: three `scope_key` layouts, one shared scope as two groups
#: build it (the pair that must share), another benchmark, and tasks a character apart.
COMPARISONS: list[tuple[_Scope, TaskFamily]] = [
    (_keyed_scope(None, "u1"), ("acme", "parse")),
    (_keyed_scope(None, "u2"), ("acme", "parse")),
    (_keyed_scope(BENCHMARK, "u1"), ("acme", "parse")),
    (_keyed_scope(BENCHMARK, None), ("acme", "parse")),
    (_keyed_scope(BENCHMARK, None), ("acme", "parse")),
    (_keyed_scope(OTHER_BENCHMARK, None), ("acme", "parse")),
    (_keyed_scope(None, "u1"), ("acme", "format")),
    (_keyed_scope(None, "u1"), ("other", "parse")),
    (_keyed_scope(None, "u1"), ("a,b", "c")),
    (_keyed_scope(None, "u1"), ("a", "b,c")),
    (_keyed_scope(None, "u1"), ("o'rg\\", 'ta:sk,"ü"')),
]


class _Transaction:
    """A session recording each advisory lock as (function, key, seed) and each table
    read as SQL, answering it with *state*: (archived_at, deletion_started_at, edit)."""

    def __init__(
        self, state: tuple[Any, Any, bool] | None = (None, None, True)
    ) -> None:
        self.locks: list[tuple[str, str, int]] = []
        self.reads: list[str] = []
        self.order: list[str] = []
        self.state = state

    async def execute(self, statement: Any) -> Any:
        """Record a lock's function and `hashtextextended(key, seed)` argument, or a
        read, which may only be of `custom_benchmarks`."""
        froms = statement.get_final_froms()
        if froms:
            assert [table.name for table in froms] == ["custom_benchmarks"]
            compiled = statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
            self.reads.append(" ".join(str(compiled).split()))
            self.order.append("read")
            return SimpleNamespace(first=lambda: self.state)
        (lock,) = statement.selected_columns
        (hashed,) = lock.clauses
        assert hashed.name == "hashtextextended"
        key, seed = (clause.value for clause in hashed.clauses)
        self.locks.append((lock.name, key, seed))
        self.order.append("lock")


def _family_key(family: TaskFamily) -> str:
    """The family key writers and deleters both take, spelled out to pin its layout."""
    return f"human-review-family:{json.dumps(list(family))}"


def _benchmark_key(benchmark: UUID) -> str:
    """The benchmark key its writers, archive and deletion all take, spelled out."""
    return f"human-review-benchmark:{benchmark}"


async def _locks(scope: _Scope, family: TaskFamily) -> list[tuple[str, str, int]]:
    """Every lock a fresh transaction takes for *scope* and *family*, in order."""
    transaction = _Transaction()
    await _lock_scope(transaction, scope, family, WRITER)  # type: ignore[arg-type]
    return transaction.locks


async def _lock(scope: _Scope, family: TaskFamily) -> tuple[str, str, int]:
    """The scope lock a fresh transaction takes, after its shared review keys."""
    *shared, scope_lock = await _locks(scope, family)
    assert {function for function, _, _ in shared} == {"pg_advisory_xact_lock_shared"}
    return scope_lock


async def test_a_comparison_takes_an_exclusive_lock_held_until_commit() -> None:
    """A second preparer or open of the comparison waits for the first one's commit,
    which `pg_advisory_xact_lock` gives: exclusive, waiting and transaction-scoped."""
    function, _key, _seed = await _lock(*COMPARISONS[0])
    assert function == "pg_advisory_xact_lock"


async def test_two_comparisons_share_a_lock_exactly_when_scope_and_task_match() -> None:
    """Opens from any group in one scope wait on each other for one task, and never on
    another task's or another scope's opens."""
    locks = [await _lock(scope, family) for scope, family in COMPARISONS]
    pairs = combinations(zip(locks, COMPARISONS, strict=True), 2)
    for (a, (scope_a, task_a)), (b, (scope_b, task_b)) in pairs:
        same = (scope_a.key, task_a) == (scope_b.key, task_b)
        assert (a[1:] == b[1:]) is same, (scope_a.key, task_a, scope_b.key, task_b)


async def test_a_comparison_first_takes_its_family_then_benchmark_key_shared() -> None:
    """Writers hold their family's key, then their benchmark's if the scope has one,
    shared and before the scope lock, so either deletion orders against them."""
    for scope, family in COMPARISONS:
        *shared, (scope_function, _, _) = await _locks(scope, family)
        keys = [_family_key(family)]
        keys += [_benchmark_key(scope.benchmark_id)] if scope.benchmark_id else []
        assert shared == [("pg_advisory_xact_lock_shared", key, 0) for key in keys]
        assert scope_function == "pg_advisory_xact_lock"


async def test_family_keys_match_across_scopes_and_differ_across_families() -> None:
    """One family's writers share one key whatever their scope, and a family an org,
    name, join or quote apart takes another."""
    keys = [(await _locks(scope, family))[0][1] for scope, family in COMPARISONS]
    pairs = combinations(zip(keys, COMPARISONS, strict=True), 2)
    for (a, (_, family_a)), (b, (_, family_b)) in pairs:
        assert (a == b) is (family_a == family_b), (family_a, family_b)


async def test_benchmark_keys_match_within_a_benchmark_and_differ_across() -> None:
    """A benchmark's private and shared scopes take one key, so its deletion waits for
    both; another benchmark's writers take another and never wait on it."""
    keyed = [
        (scope.benchmark_id, (await _locks(scope, family))[1])
        for scope, family in COMPARISONS
        if scope.benchmark_id is not None
    ]
    assert {benchmark for benchmark, _ in keyed} == {BENCHMARK, OTHER_BENCHMARK}
    for (benchmark_a, a), (benchmark_b, b) in combinations(keyed, 2):
        assert (a == b) is (benchmark_a == benchmark_b), (benchmark_a, benchmark_b)


async def test_benchmark_deletion_holds_its_writers_key_alone_and_exclusively() -> None:
    """A benchmark's archive and each deletion transaction take, in one statement that
    reads no table, the key every writer in any of its scopes holds shared."""
    from ge_api.services.human_review_access import lock_benchmark_reviews

    transaction = _Transaction()
    await lock_benchmark_reviews(cast(AsyncSession, transaction), BENCHMARK)
    assert transaction.locks == [
        ("pg_advisory_xact_lock", _benchmark_key(BENCHMARK), 0)
    ]
    assert transaction.reads == []


@pytest.mark.parametrize(
    "state",
    [(NOW, None, True), (None, NOW, True), (NOW, NOW, True), (NOW, None, False)],
    ids=["archived", "deletion-started", "both", "archived-and-edit-gone"],
)
async def test_a_benchmark_writer_refuses_once_its_keys_show_the_benchmark_read_only(
    state: tuple[Any, Any, bool],
) -> None:
    """A writer that waited behind an archive or a started deletion is refused as
    `_authorize` refuses it, flags before Edit, from a read after the keys (STA-900)."""
    for scope in (_keyed_scope(BENCHMARK, "u1"), _keyed_scope(BENCHMARK, None)):
        transaction = _Transaction(state)
        session = cast(AsyncSession, transaction)
        with pytest.raises(HumanReviewReadOnly, match=r"^this benchmark is read-only$"):
            await _lock_scope(session, scope, ("acme", "parse"), WRITER)
        assert transaction.order == ["lock", "lock", "lock", "read"]


async def test_a_benchmark_writer_refuses_once_its_keys_show_its_edit_gone() -> None:
    """A writer whose Edit share was lowered or removed while it waited on a key is
    refused with `_authorize`'s Edit 403, from that read after the keys (STA-900)."""
    for scope in (_keyed_scope(BENCHMARK, "u1"), _keyed_scope(BENCHMARK, None)):
        transaction = _Transaction((None, None, False))
        session = cast(AsyncSession, transaction)
        with pytest.raises(HumanReviewReadOnly, match=EDIT_REFUSAL):
            await _lock_scope(session, scope, ("acme", "parse"), WRITER)
        assert transaction.order == ["lock", "lock", "lock", "read"]


@pytest.mark.parametrize(
    "state", [(None, None, True), None], ids=["live-editable", "missing"]
)
async def test_a_benchmark_writer_goes_on_when_its_benchmark_is_live_or_gone(
    state: tuple[Any, Any, bool] | None,
) -> None:
    """A live benchmark the writer still edits, or a row already deleted, leaves the
    writer to the checks it runs today."""
    transaction = _Transaction(state)
    session = cast(AsyncSession, transaction)
    await _lock_scope(session, _keyed_scope(BENCHMARK, None), ("acme", "parse"), WRITER)
    assert transaction.order == ["lock", "lock", "lock", "read"]


async def test_the_state_read_takes_the_scopes_flags_and_the_writers_edit() -> None:
    """The read is bound to the scope's own benchmark, selects its two flags and this
    writer's Edit access as columns, and filters on nothing else."""
    for benchmark in (BENCHMARK, OTHER_BENCHMARK):
        for user_id in ("u1", "u2"):
            transaction = _Transaction()
            session = cast(AsyncSession, transaction)
            writer = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
            await _lock_scope(
                session, _keyed_scope(benchmark, "u1"), ("acme", "parse"), writer
            )
            assert transaction.reads == [
                "SELECT custom_benchmarks.archived_at,"
                " custom_benchmarks.deletion_started_at,"
                f" custom_benchmarks.owner_id = '{user_id}' OR (EXISTS (SELECT 1"
                " FROM custom_benchmark_shares"
                " WHERE custom_benchmark_shares.benchmark_id"
                " = custom_benchmarks.benchmark_id"
                f" AND custom_benchmark_shares.user_id = '{user_id}'"
                " AND custom_benchmark_shares.can_edit IS true)) AS anon_1"
                " FROM custom_benchmarks"
                f" WHERE custom_benchmarks.benchmark_id = '{benchmark}'"
            ]


async def test_an_operator_writers_edit_column_is_constant_true() -> None:
    """An operator keeps Edit whatever the grants say, as `_authorize` reads it."""
    transaction = _Transaction()
    operator = Principal(user_id="op", role=Role.ADMIN)
    session = cast(AsyncSession, transaction)
    await _lock_scope(
        session, _keyed_scope(BENCHMARK, None), ("acme", "parse"), operator
    )
    assert transaction.reads == [
        "SELECT custom_benchmarks.archived_at,"
        " custom_benchmarks.deletion_started_at, true AS anon_1 FROM custom_benchmarks"
        f" WHERE custom_benchmarks.benchmark_id = '{BENCHMARK}'"
    ]


async def test_owner_scopes_read_no_benchmark_state() -> None:
    """A scope with no benchmark takes its two keys and reads nothing, whatever a
    benchmark read would answer, Edit included."""
    for scope, family in COMPARISONS:
        if scope.benchmark_id is None:
            transaction = _Transaction((NOW, NOW, False))
            await _lock_scope(cast(AsyncSession, transaction), scope, family, WRITER)
            assert (transaction.order, transaction.reads) == (["lock", "lock"], [])
