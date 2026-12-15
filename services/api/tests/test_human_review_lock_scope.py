"""The locks preparation, opens and saves take on one task's comparison: its family's
and its benchmark's shared review keys, then the comparison in one review scope."""

from __future__ import annotations

import json
from itertools import combinations
from typing import Any, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.human_review_access import TaskFamily, _lock_scope, _Scope

BENCHMARK = UUID("6f1c2a52-8f0e-4c55-9f3e-2d4b7a1e9c10")
OTHER_BENCHMARK = UUID("0b7d9e31-4a6c-4f2e-8d15-c3a9e7f20b44")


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
    """A session recording each advisory lock asked of it as (function, key, seed)."""

    def __init__(self) -> None:
        self.locks: list[tuple[str, str, int]] = []

    async def execute(self, statement: Any) -> None:
        """Read the lock function and its `hashtextextended(key, seed)` argument."""
        assert not statement.get_final_froms()
        (lock,) = statement.selected_columns
        (hashed,) = lock.clauses
        assert hashed.name == "hashtextextended"
        key, seed = (clause.value for clause in hashed.clauses)
        self.locks.append((lock.name, key, seed))


def _family_key(family: TaskFamily) -> str:
    """The family key writers and deleters both take, spelled out to pin its layout."""
    return f"human-review-family:{json.dumps(list(family))}"


def _benchmark_key(benchmark: UUID) -> str:
    """The benchmark key its writers and its final deletion both take, spelled out."""
    return f"human-review-benchmark:{benchmark}"


async def _locks(scope: _Scope, family: TaskFamily) -> list[tuple[str, str, int]]:
    """Every lock a fresh transaction takes for *scope* and *family*, in order."""
    transaction = _Transaction()
    await _lock_scope(transaction, scope, family)  # type: ignore[arg-type]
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
    """A benchmark's final deletion takes, in one statement that reads no table, the key
    every writer in any of its scopes holds shared."""
    from ge_api.services.human_review_access import lock_benchmark_reviews

    transaction = _Transaction()
    await lock_benchmark_reviews(cast(AsyncSession, transaction), BENCHMARK)
    assert transaction.locks == [
        ("pg_advisory_xact_lock", _benchmark_key(BENCHMARK), 0)
    ]
