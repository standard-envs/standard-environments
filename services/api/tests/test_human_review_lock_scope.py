"""The locks preparation, opens and saves take on one task's comparison: its family's
shared review key, then the comparison in one review scope."""

from __future__ import annotations

import json
import re
from itertools import combinations
from typing import Any
from uuid import UUID

from sqlalchemy.dialects import postgresql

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


def _family_key(family: TaskFamily) -> str:
    """The family key writers and deleters both take, spelled out to pin its layout."""
    return f"human-review-family:{json.dumps(list(family))}"


async def _locks(scope: _Scope, family: TaskFamily) -> list[tuple[str, str, int]]:
    """Every lock a fresh transaction takes for *scope* and *family*, in order."""
    transaction = _Transaction()
    await _lock_scope(transaction, scope, family)  # type: ignore[arg-type]
    return transaction.locks


async def _lock(scope: _Scope, family: TaskFamily) -> tuple[str, str, int]:
    """The scope lock a fresh transaction takes, after its family's shared key."""
    family_lock, scope_lock = await _locks(scope, family)
    assert family_lock[0] == "pg_advisory_xact_lock_shared"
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


async def test_a_comparison_first_takes_its_family_key_shared() -> None:
    """Writers of one task in any scope hold its family key together, before the scope
    lock, so a deletion holding that key alone orders against all of them (STA-900)."""
    for scope, family in COMPARISONS:
        (function, key, seed), (scope_function, _, _) = await _locks(scope, family)
        assert (function, key, seed) == (
            "pg_advisory_xact_lock_shared",
            _family_key(family),
            0,
        )
        assert scope_function == "pg_advisory_xact_lock"


async def test_family_keys_match_across_scopes_and_differ_across_families() -> None:
    """One family's writers share one key whatever their scope, and a family an org,
    name, join or quote apart takes another."""
    keys = [(await _locks(scope, family))[0][1] for scope, family in COMPARISONS]
    pairs = combinations(zip(keys, COMPARISONS, strict=True), 2)
    for (a, (_, family_a)), (b, (_, family_b)) in pairs:
        assert (a == b) is (family_a == family_b), (family_a, family_b)


async def test_benchmark_deletion_locks_the_families_of_its_groups_and_rounds() -> None:
    """A benchmark's final deletion holds, alone and sorted, the key of every family its
    groups pin or its rounds compare, read for that benchmark only."""
    from ge_api.services.human_review_access import lock_benchmark_review_families

    statements: list[str] = []

    class Session:
        """Answers the family read with a repeat; records each statement as SQL."""

        async def execute(self, statement: Any) -> list[tuple[str, str]]:
            """Record *statement*; the first one reads three family rows."""
            statements.append(
                str(
                    statement.compile(
                        dialect=postgresql.dialect(),
                        compile_kwargs={"literal_binds": True},
                    )
                )
            )
            return [("o", "t"), ("a", "b"), ("o", "t")] if len(statements) == 1 else []

    await lock_benchmark_review_families(Session(), BENCHMARK)  # type: ignore[arg-type]
    read, lock = statements
    assert f"run_groups.custom_benchmark_id = '{BENCHMARK}'" in read
    assert f"human_review_collections.custom_benchmark_id = '{BENCHMARK}'" in read
    assert "pg_advisory_xact_lock(hashtextextended(" in lock and "_shared" not in lock
    assert re.findall(r"'(human-review-family:[^']*)'", lock) == [
        _family_key(("a", "b")),
        _family_key(("o", "t")),
    ]
