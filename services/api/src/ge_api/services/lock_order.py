"""One lock order for every transaction, and the seal that keeps a path in it."""

from collections.abc import Iterable, Sequence
from typing import Any, Literal, get_args
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ge_api.db.base import text_array, uuid_array

Stage = Literal[
    "tasks",
    "rows",
    "keys",
    "members",
    "families",
    "turns",
    "owners",
    "marks",
    "campaigns",
    "issues",
]
#: Stages in order, each once: written task rows, canonical rows, task keys, custom rows
#: (`lock_task_writes`), families, run-end turns, owners, marks, campaigns, then issues.
STAGES: tuple[Stage, ...] = get_args(Stage)

#: The locks this session's open transactions took, as (stage, key, transaction).
_LOCKS = "lock_order_locks"
#: Owners a path asks the projection to lock with its own, in one sorted statement.
PLAN_OWNERS = "lock_order_plan_owners"

Family = tuple[str, str]


class LockOrderError(RuntimeError):
    """A path asked for a lock stage earlier than one its transaction already began."""


def _open(session: AsyncSession | Session) -> list[Any]:
    """The session's open transactions, the innermost savepoint first."""
    sync = getattr(session, "sync_session", session)
    chain: list[Any] = []
    current: Any = sync.get_nested_transaction() or sync.get_transaction()
    while current is not None:
        chain.append(current)
        current = current.parent
    return chain


def _ancestry(transaction: Any) -> list[Any]:
    """*transaction* and each transaction around it, innermost first."""
    chain: list[Any] = []
    while transaction is not None:
        chain.append(transaction)
        transaction = transaction.parent
    return chain


def _outermost(transaction: Any) -> Any:
    """The transaction at the root of *transaction*'s savepoints, None for None."""
    chain = _ancestry(transaction)
    return chain[-1] if chain else None


def _forget_rolled_back(session: Session, transaction: Any) -> None:
    """A rollback to a savepoint releases its locks and those of savepoints in it."""
    if transaction.nested:
        session.info[_LOCKS] = [
            lock
            for lock in session.info.get(_LOCKS, ())
            if not any(t is transaction for t in _ancestry(lock[2]))
        ]


sa.event.listen(Session, "after_soft_rollback", _forget_rolled_back)


def _bind_unbegun(session: Session, transaction: Any) -> None:
    """A record made before any transaction began belongs to the one its lock statement
    begins next, so a later call in that transaction still reads it."""
    if transaction.parent is None:
        session.info[_LOCKS] = [
            (stage, key, transaction if held is None else held)
            for stage, key, held in session.info.get(_LOCKS, ())
        ]


sa.event.listen(Session, "after_transaction_create", _bind_unbegun)


def reach(session: AsyncSession | Session, stage: Stage, key: str = "") -> bool:
    """Begin *stage* for lock *key*; False when the whole transaction holds it already.
    A stage earlier than one begun raises, since no retry makes the held locks safe."""
    return bool(reach_all(session, stage, [key]))


def reach_all(
    session: AsyncSession | Session, stage: Stage, keys: Iterable[str]
) -> list[str]:
    """`reach` for each of *keys* in one pass over the held records, giving those begun
    now; a call per key would rescan every held record for each key."""
    chain = _open(session)
    # A savepoint's locks, open or released, stay held to the outer commit, so its
    # records stay; `_forget_rolled_back` drops them when a rollback releases the locks.
    outer = chain[-1] if chain else None
    locks = [
        lock for lock in session.info.get(_LOCKS, ()) if _outermost(lock[2]) is outer
    ]
    session.info[_LOCKS] = locks
    held = {lock[:2] for lock in locks}
    new = [key for key in dict.fromkeys(keys) if not key or (stage, key) not in held]
    began = max((STAGES.index(lock[0]) for lock in locks), default=0)
    if new and STAGES.index(stage) < began:
        raise LockOrderError(
            f"lock stage {stage!r} asked for {new[0] or 'a lock'} after "
            f"{STAGES[began]!r} began; a transaction takes {', '.join(STAGES)} in that "
            "order"
        )
    root = chain[0] if chain else None
    for key in new:
        if key or (stage, key, root) not in locks:
            locks.append((stage, key, root))
    return new


def forget_for_harness(session: AsyncSession | Session) -> None:
    """Forget the lock records where a test stands in for a request's commit; only tests
    and `testing.py` call it, and production clears them when its transaction ends."""
    session.info.pop(_LOCKS, None)


async def _lock_sorted(
    session: AsyncSession, stage: Stage, keys: Iterable[str]
) -> None:
    """Take the advisory locks of the *keys* not yet held, sorted, in one statement."""
    await lock_keys(
        session, sorted(reach_all(session, stage, keys)), extended=stage == "turns"
    )


async def lock_keys(
    session: AsyncSession,
    keys: Sequence[str],
    *,
    extended: bool,
    given_order: bool = False,
) -> None:
    """Take the advisory locks of *keys* in one statement, sorted by key or in the order
    given; *extended* hashes with `hashtextextended` instead of `hashtext`."""
    if not keys:
        return
    keyed = (
        sa.func.unnest(text_array(keys))
        .table_valued("k", with_ordinality="n")
        .render_derived()
    )
    # OFFSET 0 keeps the sorted subquery unflattened, and Postgres evaluates volatile
    # target-list calls after the sort, so the locks are taken in exactly this order.
    ordered = (
        sa.select(keyed.c.k)
        .order_by(keyed.c.n if given_order else keyed.c.k)
        .offset(0)
        .subquery()
    )
    number = (
        sa.func.hashtextextended(ordered.c.k, 0)
        if extended
        else sa.func.hashtext(ordered.c.k)
    )
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(number)).select_from(ordered)
    )


async def lock_families(session: AsyncSession, families: Iterable[Family]) -> None:
    """Take the score locks of these families, sorted; one held is not asked again."""
    await _lock_sorted(session, "families", map(_family_key, families))


def _family_key(family: Family) -> str:
    """The advisory key every projection of this family shares."""
    return f"score:{family[0]}/{family[1]}"


def _owner_key(owner: UUID) -> str:
    """The advisory key a board owner and its score writers share."""
    return f"analyze-judge:{owner}"


def library_score_is_fenced(
    session: AsyncSession, family: Family, dataset_id: UUID
) -> bool:
    """Whether this transaction holds the score family or its Library owner's lock."""
    chain = _open(session)
    if not chain:
        return False
    keys = {("families", _family_key(family)), ("owners", _owner_key(dataset_id))}
    return any(
        (stage, key) in keys and _outermost(transaction) is chain[-1]
        for stage, key, transaction in session.info.get(_LOCKS, ())
    )


def held(
    session: AsyncSession | Session, stage: Stage, keys: Iterable[str]
) -> set[str]:
    """Those of *keys* this transaction holds in *stage*, recording nothing."""
    chain = _open(session)
    records = session.info.get(_LOCKS, ()) if chain else ()
    found = {k for s, k, t in records if s == stage and _outermost(t) is chain[-1]}
    return found.intersection(keys)


def record_member_plan(session: AsyncSession, jobs: Iterable[UUID]) -> None:
    """Tie the first queue scan to the same transaction and savepoint as its locks."""
    reach_all(session, "members", ["score_plan", *(f"score_job:{j}" for j in jobs)])


def unplanned_jobs(session: AsyncSession, jobs: set[UUID]) -> set[UUID] | None:
    """Jobs outside the first member plan, or None before member locking."""
    if not session.info.get(_LOCKS):
        return None
    keys = {job: f"score_job:{job}" for job in jobs}
    planned = held(session, "members", ["score_plan", *keys.values()])
    if "score_plan" not in planned:
        return None
    return {job for job, key in keys.items() if key not in planned}


def held_owners(session: AsyncSession | Session, owners: Iterable[UUID]) -> set[UUID]:
    """Those of *owners* whose lock (`lock_owners`) this transaction holds."""
    chain = _open(session)
    if not chain:
        return set()
    held = {
        key
        for stage, key, transaction in session.info.get(_LOCKS, ())
        if stage == "owners" and _outermost(transaction) is chain[-1]
    }
    return {owner for owner in owners if _owner_key(owner) in held}


async def lock_runs(session: AsyncSession, runs: Iterable[UUID]) -> None:
    """Take the run-end turns of these runs, sorted."""
    # The key keeps its old name so processes on both sides of a deploy share a turn.
    await _lock_sorted(session, "turns", (f"watched-run:{run}" for run in runs))


async def lock_owners(session: AsyncSession, owners: Iterable[UUID]) -> None:
    """Take the owner locks of these benchmarks or datasets and the plan's, sorted."""
    planned = session.info.get(PLAN_OWNERS, ())
    await _lock_sorted(session, "owners", map(_owner_key, {*owners, *planned}))


def note_key_shares(session: AsyncSession, campaigns: Iterable[UUID]) -> None:
    """Record campaign rows the caller key-share locked as begun, so a family asked for
    after them raises; the caller's own statement takes the lock."""
    for campaign in campaigns:
        reach(session, "campaigns", f"campaign-hold:{campaign}")


async def lock_campaigns(
    session: AsyncSession, campaigns: Iterable[UUID], *, ending: bool = False
) -> None:
    """Lock these campaign rows in id order, FOR UPDATE when *ending*, which waits out a
    join's key share; a row already held in that mode is not asked again."""
    from ge_api.db.tables import Campaign

    kind = "campaign-end" if ending else "campaign"
    new = sorted({c for c in campaigns if reach(session, "campaigns", f"{kind}:{c}")})
    if new:
        await session.execute(
            sa.select(Campaign.campaign_id)
            .where(Campaign.campaign_id == sa.any_(uuid_array(new)))
            .order_by(Campaign.campaign_id)
            .with_for_update(key_share=not ending)
        )
