"""Stored rows behind the refinement routes, read and written by the real statements,
and GitHub as recorded."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import sqlalchemy as sa
from repo_sources_api_support import INSTALLATION, github_app, recorded
from selected_reads_support import bound, passes, selected_rows
from sqlalchemy.dialects.postgresql.dml import OnConflictDoNothing

from ge_api.db.tables import RefinementJob, RepoSource
from ge_api.services.live_changes import LIVE_CHANNEL

#: The real time, since a job's access ends a number of days after its admission.
NOW = datetime.now(UTC)
OWNER = "owner"
MINT = f"POST /app/installations/{INSTALLATION}/access_tokens"
READ_TOKEN = recorded("installation_access_token")["token"]
#: A read token that was asked to list pull requests too.
PULLS_TOKEN = "ghs_pulls"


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
        #: What a commit asks for afterwards, as the real session's `info` holds it.
        self.sync_session = SimpleNamespace(info={})
        #: Each subject a commit sends to the open pages.
        self.told: list[str] = []

    def expire_all(self) -> None:
        """Forget what was read, so the next look sees what others committed."""
        self.loaded.clear()

    async def close(self) -> None:
        """Give the connection back and forget what was read; a read takes one again."""
        self.expire_all()
        self.connected = False

    def of(self, entity: type) -> list[Any]:
        """Each stored row of one table."""
        return [row for row in self.rows if isinstance(row, entity)]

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
        if statement._for_update_arg is not None and self.meanwhile is not None:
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
            values = {c.key: v.value for c, v in statement._values.items()}
            conflict = statement._post_values_clause
            assert isinstance(conflict, OnConflictDoNothing), "the stored row must stay"
            (key,) = conflict.inferred_target_elements
            if await self.get(entity, values[key]) is not None:
                return None
            if entity is RefinementJob:
                values["admitted_at"] = self.now
            self.rows.append(entity(**values))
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
            return None  # an advisory lock, which one session never waits for
        found = selected_rows(statement, self.rows, now=self.now)
        return SimpleNamespace(one_or_none=lambda: found[0] if found else None)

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
        """Every row is stored as it is added."""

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
