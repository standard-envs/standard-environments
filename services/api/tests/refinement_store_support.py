"""Stored rows behind the refinement routes, read and written by the real statements,
and GitHub as recorded."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from repo_sources_api_support import INSTALLATION, github_app, recorded
from selected_reads_support import bound, passes, selected_rows
from sqlalchemy.dialects.postgresql.dml import OnConflictDoNothing, OnConflictDoUpdate
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ge_api.db.tables import (
    ComputeUsageActive,
    ComputeUsageAttempt,
    ComputeUsageClose,
    ComputeUsageStart,
    CredentialRenewal,
    RefinementJob,
    RepoSource,
)
from ge_api.services.compute_accounting import PayerDecision
from ge_api.services.live_changes import LIVE_CHANNEL
from ge_core.metering.payer import AttemptOutcome, Payer, payer_for
from ge_core.metering.pricing import AttemptShape

#: The real time, since a job's access ends a number of days after its admission.
NOW = datetime.now(UTC)
OWNER = "owner"
MINT = f"POST /app/installations/{INSTALLATION}/access_tokens"
READ_TOKEN = recorded("installation_access_token")["token"]
#: A read token that was asked to list pull requests too.
PULLS_TOKEN = "ghs_pulls"


class _Books(DeclarativeBase):
    """The tables a build that charges keeps for itself; core maps none."""


class Charge(_Books):
    """One charge for a close a person pays for."""

    __tablename__ = "charges"
    attempt_id: Mapped[UUID] = mapped_column(primary_key=True)


class Accounting:
    """The pricing a deployment binds: made-up rates, the public rule for who pays, and
    one charge for each close a person pays for."""

    def __init__(self) -> None:
        """Nothing priced yet."""
        #: Each machine a price was asked for.
        self.priced: list[AttemptShape] = []

    async def launch_rates(
        self, _session: Any, shape: AttemptShape, _at: datetime
    ) -> tuple[Decimal, Decimal]:
        """Some rate, whatever the machine."""
        self.priced.append(shape)
        return Decimal(1), Decimal(2)

    def payer_for(
        self, outcome: AttemptOutcome, reason: str | None = None
    ) -> PayerDecision:
        """Who pays, by the app's own rule."""
        return PayerDecision(payer_for(outcome, reason), "test")

    async def record_close_accounting(
        self, session: Any, attempt: ComputeUsageAttempt, *, payer: Payer, **_times: Any
    ) -> None:
        """Charge the person's organization."""
        if payer is Payer.USER:
            session.rows.append(Charge(attempt_id=attempt.attempt_id))


class Found(list[Any]):
    """The rows a statement read, as the database driver gives them."""

    def one_or_none(self) -> Any:
        """The one row, when there is one."""
        return self[0] if self else None

    def all(self) -> list[Any]:
        """Every row."""
        return self


class Store:
    """Stored rows every statement is really run over; `now` is the database's clock."""

    def __init__(self, *rows: Any) -> None:
        """Hold *rows* as the database's."""
        self.rows = list(rows)
        self.now = NOW
        #: Rows another request commits just before this one's first write.
        self.rivals: list[Any] = []
        #: The foreign key a row deleted meanwhile breaks at this one's first write.
        self.broken: str | None = None
        #: What this request has read by key: like a session, it is not read again.
        self.loaded: dict[Any, Any] = {}
        #: Whether this request holds one of the pool's connections, as any read does.
        self.connected = False
        #: What another request commits while this one waits for a job's lock.
        self.meanwhile: Callable[[], None] | None = None
        #: Whether a launch holds the renewal lock, and each key it was tried by.
        self.launch_renews = False
        self.tried: list[str] = []
        #: What a launch that has that lock commits while this one waits for it.
        self.launch_lands: Callable[[], None] | None = None
        #: Each lock and row that another request can make this one wait for, in order.
        self.taken: list[str] = []
        #: What a commit asks for afterwards, as the real session's `info` holds it.
        self.sync_session = SimpleNamespace(info={})
        #: Each subject a commit sends to the open pages.
        self.told: list[str] = []
        #: What a session that ends without a commit goes back to.
        self._committed = self._snapshot()

    def expire_all(self) -> None:
        """Forget what was read, so the next look sees what others committed."""
        self.loaded.clear()

    async def close(self) -> None:
        """Give the connection back and forget what was read; a read takes one again."""
        self.expire_all()
        self.connected = False

    def lands(self, change: Callable[[], Any]) -> None:
        """Another request's *change*, committed: no rollback of this one undoes it."""
        change()
        self._committed = self._snapshot()

    def of(self, entity: type) -> list[Any]:
        """Each stored row of one table."""
        return [row for row in self.rows if isinstance(row, entity)]

    def _snapshot(self) -> list[tuple[Any, dict[str, Any]]]:
        """Every row with its values now."""
        return [
            (row, {c.key: getattr(row, c.key) for c in sa.inspect(type(row)).columns})
            for row in self.rows
        ]

    def _restore(self, before: list[tuple[Any, dict[str, Any]]]) -> None:
        """Undo every write since *before*."""
        self.rows = [row for row, _ in before]
        for row, values in before:
            for name, value in values.items():
                setattr(row, name, value)

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """A savepoint: what was written in it goes when it fails."""
        before = self._snapshot()
        try:
            yield
        except BaseException:
            self._restore(before)
            raise

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Store]:
        """A session of its own, which keeps only what it commits."""
        self.expire_all()
        self._committed = self._snapshot()
        try:
            yield self
        finally:
            self._restore(self._committed)

    async def get(self, entity: type, key: Any, **_locks: Any) -> Any:
        """The row with this primary key, the one read before when there is one."""
        self.connected = True
        names = [column.key for column in sa.inspect(entity).primary_key]
        wanted = key if isinstance(key, tuple) else (key,)
        for row in self.of(entity):
            if tuple(getattr(row, name) for name in names) == wanted:
                self.loaded.setdefault((entity, wanted), row)
        return self.loaded.get((entity, wanted))

    async def scalar(self, statement: Any) -> Any:
        """The first value read, or the key of a row this insert stored."""
        self.connected = True
        if isinstance(statement, sa.sql.dml.Insert):
            return await self.execute(statement)
        if isinstance(statement, sa.sql.dml.Delete):
            entity = statement.entity_description["entity"]
            self.taken.append(entity.__tablename__)
            gone = [r for r in self.of(entity) if passes(r, statement, now=self.now)]
            self.rows = [row for row in self.rows if row not in gone]
            ((_, column),) = ((c, c.key) for c in statement._returning)
            return getattr(gone[0], column) if gone else None
        if "pg_try_advisory_xact_lock" in str(statement):
            self.tried.append(bound(statement)[0])
            return not self.launch_renews
        if statement._for_update_arg is not None:
            self.taken.append(statement.get_final_froms()[0].name)
            if self.meanwhile is not None:
                landed, self.meanwhile = self.meanwhile, None
                landed()
        found = selected_rows(statement, self.rows, now=self.now)
        return found[0][0] if found else None

    async def execute(self, statement: Any, _values: Any = None) -> Any:
        """The rows read, or a write's effect on the stored ones."""
        self.connected = True
        if isinstance(statement, sa.Select) and "pg_notify" in str(statement):
            values = bound(statement)
            assert LIVE_CHANNEL in values
            self.told += next(value for value in values if isinstance(value, list))
            return None
        if isinstance(statement, sa.sql.dml.Insert):
            self.rows += self.rivals
            self.rivals = []
            if self.broken is not None:
                raise sa.exc.IntegrityError(
                    "INSERT",
                    {},
                    Exception(
                        f'insert or update on table "refinement_rounds" violates '
                        f'foreign key constraint "{self.broken}"'
                    ),
                )
            entity = statement.entity_description["entity"]
            if entity is CredentialRenewal:
                return self._claims(statement)
            if statement._multi_values:
                ((given,),) = statement._multi_values
            else:
                given = statement._values
            values = {
                getattr(c, "key", c): getattr(v, "value", v) for c, v in given.items()
            }
            conflict = statement._post_values_clause
            assert isinstance(conflict, OnConflictDoNothing), "the stored row must stay"
            unique = {c.key for c in entity.__table__.c if c.primary_key or c.unique}
            # SQLAlchemy keeps a target given by name as text: names meet names here.
            covered = set(conflict.inferred_target_elements or unique)
            for row in self.of(entity):
                same = {k for k in unique & {*values} if getattr(row, k) == values[k]}
                if same - covered:
                    # Postgres does this to one of two that insert the same row at once.
                    raise sa.exc.IntegrityError("INSERT", {}, Exception(str(same)))
                if same:
                    return None
            (key,) = conflict.inferred_target_elements or sa.inspect(entity).primary_key
            key = getattr(key, "key", key)
            if entity is RefinementJob:
                values["admitted_at"] = self.now
            if entity is ComputeUsageAttempt:
                values["attempt_id"] = uuid4()
            self.rows.append(entity(**values))
            self._triggers(self.rows[-1])
            return values[key]
        if isinstance(statement, sa.sql.dml.Update):
            hit = [
                row
                for row in self.of(statement.entity_description["entity"])
                if passes(row, statement, now=self.now)
            ]
            for row in hit:
                for column in statement._values:
                    setattr(row, column.key, self.now)
            return SimpleNamespace(rowcount=len(hit))
        if isinstance(statement, sa.TextClause):
            # An advisory lock: only a launch that renews makes this one wait.
            if _values and _values.get("k", "").startswith("ge:credential-refresh:"):
                self.taken.append(_values["k"])
                if self.launch_lands is not None:
                    self.launch_lands()
            return None
        found = selected_rows(statement, self.rows, now=self.now)
        return Found(found)

    def _claims(self, statement: Any) -> None:
        """Store this claim, over the one its sign-in has."""
        conflict = statement._post_values_clause
        assert isinstance(conflict, OnConflictDoUpdate)
        values = {c.key: v for c, v in statement._values.items()}
        assert dict(conflict.update_values_to_set).keys() == values.keys() - {
            "credential_id"
        }
        ends = values["ends_at"]
        assert str(ends.left) == "clock_timestamp()"
        claim = CredentialRenewal(
            credential_id=values["credential_id"].value,
            claim_id=values["claim_id"].value,
            ends_at=self.now + ends.right.value,
        )
        self.rows = [
            row
            for row in self.rows
            if not isinstance(row, CredentialRenewal)
            or row.credential_id != claim.credential_id
        ] + [claim]

    def _triggers(self, row: Any) -> None:
        """The open usage lines as the database's own triggers keep them."""
        if isinstance(row, ComputeUsageAttempt):
            self.rows.append(ComputeUsageActive(attempt_id=row.attempt_id))
        if isinstance(row, ComputeUsageStart | ComputeUsageClose):
            for line in self.of(ComputeUsageActive):
                if line.attempt_id == row.attempt_id:
                    line.running_at = row.running_at
                    if isinstance(row, ComputeUsageClose):
                        self.rows.remove(line)

    async def get_one(self, entity: type, key: Any) -> Any:
        """The row with this primary key, which must be there."""
        found = await self.get(entity, key)
        assert found is not None
        return found

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of every row read."""
        self.connected = True
        return [row[0] for row in selected_rows(statement, self.rows, now=self.now)]

    def add_all(self, rows: list[Any]) -> None:
        """Store new rows."""
        self.rows += rows

    async def flush(self) -> None:
        """Every row is stored as it is added."""

    async def commit(self) -> None:
        """What is written now stays, and the connection goes back."""
        self._committed = self._snapshot()
        self.connected = False

    async def rollback(self) -> None:
        """Undo what was not committed, and give the connection back."""
        self._restore(self._committed)
        await self.close()

    async def refresh(self, row: Any) -> None:
        """A row is the stored one already."""


def connected_source(source_id: UUID, github_repo_id: int) -> RepoSource:
    """One repository the owner connected."""
    return RepoSource(
        source_id=source_id,
        owner_id=OWNER,
        installation_id=INSTALLATION,
        github_repo_id=github_repo_id,
        full_name="davidbzyk/Ollama",
        default_branch="main",
        github_user_id=130847618,
        manifest_path="se.toml",
        created_at=NOW,
    )


class GitHub:
    """GitHub's recorded answers, *changed* by a test, and every route asked for."""

    def __init__(self) -> None:
        """Answer as recorded."""
        self.changed: dict[str, Any] = {}
        self.asked: list[str] = []
        self.permissions: list[Any] = []
        #: The tokens made and handed back, and what happens while GitHub is asked.
        self.made: list[str] = []
        self.revoked: list[str] = []
        self.meanwhile: Callable[[], Any] | None = None

    def alive(self) -> list[str]:
        """The tokens made and not handed back; each still opens the repository."""
        ended = Counter(sent.removeprefix("Bearer ") for sent in self.revoked)
        return list((Counter(self.made) - ended).elements())

    def watch(self, store: Store) -> list[bool]:
        """Whether *store* holds a connection at each question asked from now on."""
        held: list[bool] = []

        def note() -> Callable[[], Any]:
            """Write this question down, and stay for the next one."""
            held.append(store.connected)
            return note

        self.asked.clear()
        self.meanwhile = note
        return held

    def app(self) -> Any:
        """The App over a transport that also notes each request."""
        app = github_app(self.changed)
        transport = app._client._transport
        answer = transport.handler

        def noted(request: httpx.Request) -> httpx.Response:
            """The recorded answer, with a write token told apart from a read one."""
            route = f"{request.method} {request.url.path}"
            self.asked.append(route)
            if self.meanwhile is not None:
                self.meanwhile = self.meanwhile()
            if route == "DELETE /installation/token":
                self.revoked.append(request.headers["authorization"])
            response = answer(request)
            if route == MINT and response.status_code == 201:
                wanted = httpx.Response(200, content=request.content).json()
                self.permissions.append(wanted["permissions"])
                pushes = wanted["permissions"].get("contents") == "write"
                lists = wanted["permissions"].get("pull_requests") == "read"
                read = PULLS_TOKEN if lists else READ_TOKEN
                self.made.append("ghs_write" if pushes else read)
                return httpx.Response(
                    201, json={**response.json(), "token": self.made[-1]}
                )
            return response

        async def answered(request: httpx.Request) -> httpx.Response:
            """GitHub takes its time, in which everything else gets its turns."""
            for _ in range(20):
                await asyncio.sleep(0)
            return noted(request)

        transport.handler = answered
        return app
