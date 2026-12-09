"""The two locks credential edits take: the secret registry's advisory lock, judged
against the usage trigger's, and an edit's row lock, by PostgreSQL's conflict rules."""

from __future__ import annotations

import re
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from credential_vault_support import Vault, stored_key
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    _read_credential_for_update,
    lock_secret_registry,
)
from scripts.repo_scans import scanned_files

VERSIONS = Path(__file__).parents[1] / "migrations/versions"
REPO = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/migrations/versions/*.py",)
TRIGGER_FUNCTION = "credential_vault_usage_lock()"
#: A migration's own revision id, and the revisions it follows.
REVISION = re.compile(r"^revision\b[^=]*=\s*[\"']([^\"']+)[\"']", re.M)
DOWN_REVISION = re.compile(r"^down_revision\b[^=]*=(.*)$", re.M)
#: One advisory-lock call over a hashed text key, as PostgreSQL spells the family.
LOCK_CALL = re.compile(r"(pg_\w+)\(\s*(hashtext\w*)\((.+?)(?:,\s*(-?\d+))?\)\s*\)")
#: PostgreSQL's conflicting row-level lock modes, each pair either way round.
ROW_CONFLICTS = {
    frozenset({"UPDATE"}),
    frozenset({"UPDATE", "NO KEY UPDATE"}),
    frozenset({"UPDATE", "SHARE"}),
    frozenset({"UPDATE", "KEY SHARE"}),
    frozenset({"NO KEY UPDATE"}),
    frozenset({"NO KEY UPDATE", "SHARE"}),
}
#: The row-lock clause PostgreSQL's dialect ends a locking SELECT with.
ROW_CLAUSE = re.compile(
    r" FOR (UPDATE|NO KEY UPDATE|SHARE|KEY SHARE)(?: OF \S+)?( NOWAIT| SKIP LOCKED)?$"
)


@dataclass(frozen=True)
class AdvisoryLock:
    """One advisory lock: its PostgreSQL function, and the key it hashes, with whether
    that key is fixed text rather than an expression computed per row."""

    function: str
    key: tuple[str, str, int | None]
    fixed: bool

    def __post_init__(self) -> None:
        """Refuse a function outside PostgreSQL's advisory-lock family."""
        family = r"pg_(try_)?advisory(_xact)?_lock(_shared)?"
        assert re.fullmatch(family, self.function), self.function
        assert self.key[0] in {"hashtext", "hashtextextended"}, self.key

    @property
    def exclusive(self) -> bool:
        """Whether no other holder of the key may share it."""
        return not self.function.endswith("_shared")

    @property
    def held_to_commit(self) -> bool:
        """Whether the transaction's end releases it, not the connection's."""
        return "_xact_" in self.function

    @property
    def waits(self) -> bool:
        """Whether a held key blocks the caller instead of answering false."""
        return not self.function.startswith("pg_try_")


def _advisory_locks(sql: str, params: dict[str, Any]) -> list[AdvisoryLock]:
    """Every advisory lock *sql* takes, its key text read from a bind or a literal."""
    locks: list[AdvisoryLock] = []
    for function, hashing, argument, seed in LOCK_CALL.findall(sql):
        if argument.startswith(":"):
            text, fixed = params[argument[1:]], True
        elif literal := re.fullmatch(r"'([^']*)'", argument):
            text, fixed = literal[1], True
        else:
            text, fixed = argument, False
        key = (hashing, text, int(seed) if seed else None)
        locks.append(AdvisoryLock(function, key, fixed))
    return locks


def _blocks(a: AdvisoryLock, b: AdvisoryLock) -> bool:
    """Whether holding *a* makes *b* wait: one key, and either one exclusive."""
    return a.key == b.key and (a.exclusive or b.exclusive)


class Advisory:
    """A transaction that reads the one advisory lock each statement asks for."""

    def __init__(self) -> None:
        """Start holding nothing."""
        self.taken: list[AdvisoryLock] = []

    @property
    def session(self) -> AsyncSession:
        """This transaction as the session the lock helper takes."""
        return cast(AsyncSession, self)

    async def execute(self, statement: Any, params: dict[str, Any]) -> None:
        """Take the statement's lock; a statement that is anything more fails."""
        assert isinstance(statement, sa.TextClause), statement
        sql = " ".join(str(statement).split())
        assert re.fullmatch("SELECT " + LOCK_CALL.pattern, sql), sql
        self.taken.extend(_advisory_locks(sql, params))


async def _registry_lock() -> AdvisoryLock:
    """The one lock `lock_secret_registry` takes in a fresh transaction."""
    transaction = Advisory()
    await lock_secret_registry(transaction.session)
    (lock,) = transaction.taken
    return lock


def _trigger_revisions() -> list[Path]:
    """The migrations naming the usage trigger's lock function, base to head, by each
    file's own `revision` and `down_revision`."""
    files, follows = {}, {}
    for path in scanned_files(REPO, SCANS, untracked=True):
        text = path.read_text()
        (revision,) = REVISION.findall(text)
        (down,) = DOWN_REVISION.findall(text)
        files[revision] = (path, TRIGGER_FUNCTION in text)
        follows[revision] = re.findall(r"[\"']([^\"']+)[\"']", down)
    order = TopologicalSorter(follows).static_order()
    return [files[rev][0] for rev in order if rev in files and files[rev][1]]


def _trigger_locks() -> list[AdvisoryLock]:
    """Every advisory lock the installed `credential_vault_usage_lock()` takes, read
    from the migrations' SQL with Alembic's operations mocked."""
    sql = ""
    for path in _trigger_revisions():
        upgrade = run_path(str(path))["upgrade"]
        operations = Mock()
        with patch.dict(upgrade.__globals__, {"op": operations}):
            upgrade()
        sql += " ".join(str(call.args[0]) for call in operations.execute.call_args_list)
    body = sql.rsplit("FUNCTION credential_vault_usage_lock() RETURNS trigger", 1)[1]
    return _advisory_locks(" ".join(body.split("$$;", 1)[0].split()), {})


async def test_two_registrations_wait_on_each_other_until_commit() -> None:
    """A second registration waits for the first: the lock is exclusive, blocks rather
    than failing, and lasts to commit; its key is judged against the trigger's."""
    first, second = await _registry_lock(), await _registry_lock()

    assert _blocks(first, second)
    assert first.waits and first.held_to_commit


async def test_a_registration_waits_on_the_usage_triggers_registry_locks() -> None:
    """Usage writes lock the registry in their trigger, shared for an owner's report
    and exclusive otherwise, and a registration waits on either one."""
    registry = [lock for lock in _trigger_locks() if lock.fixed]
    assert sorted(lock.exclusive for lock in registry) == [False, True]

    mine = await _registry_lock()

    assert [_blocks(mine, lock) for lock in registry] == [True, True]


@dataclass(frozen=True)
class RowLock:
    """A row lock a read takes: its PostgreSQL mode, and whether it waits for a
    holder rather than failing or skipping the row."""

    mode: str
    waits: bool


def _row_lock(statement: Any) -> RowLock | None:
    """The row lock *statement* takes, read from the SQL PostgreSQL is sent."""
    sql = str(statement.compile(dialect=postgresql.dialect()))
    clause = ROW_CLAUSE.search(sql)
    return RowLock(clause[1], not clause[2]) if clause else None


def _row_blocks(a: RowLock, mode: str) -> bool:
    """Whether holding *a* makes a lock in *mode* on the same row wait."""
    return frozenset({a.mode, mode}) in ROW_CONFLICTS


class RowLocks(Vault):
    """The vault, also keeping the row lock each single-row read asks for."""

    def __init__(self, *rows: Any) -> None:
        """Store *rows* as the vault does, with no read sent yet."""
        super().__init__(*rows)
        self.row_locks: list[RowLock | None] = []

    async def scalar(self, statement: Any) -> Any:
        """Note the read's row lock, then answer it as the vault does."""
        self.row_locks.append(_row_lock(statement))
        return await super().scalar(statement)


#: The owner's two keys, the first stored first, and another user's.
FIRST, SECOND, THEIRS = UUID(int=1), UUID(int=2), UUID(int=3)


def _rows() -> RowLocks:
    """The three keys stored, each under its fixed id."""
    rows = []
    for credential_id, user_id in ((FIRST, "owner"), (SECOND, "owner"), (THEIRS, "o2")):
        row = stored_key(secret_ref=f"file:{credential_id.int}", user_id=user_id)
        row.credential_id = credential_id
        rows.append(row)
    return RowLocks(*rows)


async def _edit(credential_id: UUID, user_id: str = "owner") -> tuple[Any, RowLocks]:
    """Read *credential_id* for an edit by *user_id*, over freshly stored rows."""
    rows = _rows()
    found = await _read_credential_for_update(
        rows.session, credential_id=credential_id, user_id=user_id
    )
    return found, rows


async def test_an_edit_reads_and_locks_only_the_key_it_names() -> None:
    """The read filters on the key's id: the owner's second key comes back, not their
    first, as the session's own object, and only that row is locked."""
    found, rows = await _edit(SECOND)

    assert found.credential_id == SECOND and found is rows.loaded[SECOND]
    assert rows.locked == [SECOND]


async def test_two_edits_of_one_key_wait_for_each_other() -> None:
    """A second edit of the key waits for the first one's commit instead of failing,
    skipping the row or reading it alongside."""
    _, first = await _edit(SECOND)
    _, second = await _edit(SECOND)
    (mine,), (theirs,) = first.row_locks, second.row_locks

    assert mine is not None and theirs is not None
    assert _row_blocks(mine, theirs.mode)
    assert mine.waits and theirs.waits


@pytest.mark.parametrize(
    "writer",
    ["NO KEY UPDATE", "KEY SHARE"],
    ids=["plain-update", "referencing-row"],
)
async def test_an_edit_holds_off_every_other_writer_of_the_key(writer: str) -> None:
    """While an edit holds the key, an UPDATE of the row waits, and so does a row
    written in a table whose foreign key names the key (its check takes KEY SHARE)."""
    _, rows = await _edit(SECOND)
    (mine,) = rows.row_locks

    assert mine is not None and _row_blocks(mine, writer)


@pytest.mark.parametrize(
    ("credential_id", "refusal"),
    [
        (UUID(int=404), CredentialNotFound),
        (THEIRS, CredentialForbidden),
    ],
    ids=["missing", "another-user"],
)
async def test_an_edit_of_a_key_the_caller_does_not_own_is_refused(
    credential_id: UUID, refusal: type[Exception]
) -> None:
    """A key nobody holds is not found, and another user's key is forbidden rather
    than reported missing; either refusal names the key asked for."""
    with pytest.raises(refusal) as refused:
        await _edit(credential_id)

    assert refused.value.args == (str(credential_id),)
