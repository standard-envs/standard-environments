"""The lock preparation and opens take on one task's comparison in one review scope."""

from __future__ import annotations

from itertools import combinations
from typing import Any
from uuid import UUID

from ge_api.services.human_review_access import TaskFamily, _lock_scope, _Scope

BENCHMARK = UUID("6f1c2a52-8f0e-4c55-9f3e-2d4b7a1e9c10")


def _keyed_scope(benchmark: UUID | None, owner: str | None) -> _Scope:
    """A scope on one deployment, keyed in the layout `scope_key` writes for it."""
    parts = [f"benchmark:{benchmark}"] if benchmark else []
    parts += [f"owner:{owner}"] if owner else []
    return _Scope(benchmark, owner, "prod", ":".join([*parts, "deployment:prod"]))


#: Each (scope, task) locked: three `scope_key` layouts, one shared scope as two groups
#: build it (the pair that must share), and tasks an org, name, join or quote apart.
COMPARISONS: list[tuple[_Scope, TaskFamily]] = [
    (_keyed_scope(None, "u1"), ("acme", "parse")),
    (_keyed_scope(None, "u2"), ("acme", "parse")),
    (_keyed_scope(BENCHMARK, "u1"), ("acme", "parse")),
    (_keyed_scope(BENCHMARK, None), ("acme", "parse")),
    (_keyed_scope(BENCHMARK, None), ("acme", "parse")),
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
        (lock,) = statement.selected_columns
        (hashed,) = lock.clauses
        assert hashed.name == "hashtextextended"
        key, seed = (clause.value for clause in hashed.clauses)
        self.locks.append((lock.name, key, seed))


async def _lock(scope: _Scope, family: TaskFamily) -> tuple[str, str, int]:
    """The one lock a fresh transaction takes for *scope* and *family*."""
    transaction = _Transaction()
    await _lock_scope(transaction, scope, family)  # type: ignore[arg-type]
    (lock,) = transaction.locks
    return lock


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
