"""Stored credential rows behind a fake session that answers each statement by its own
filter, and the stored keys and agent roster the credential service tests build on."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import passes
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql import operators

from ge_api.db.tables import UserCredential
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialKind, CredentialProvider

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
COLUMNS = tuple(column.key for column in sa.inspect(UserCredential).column_attrs)

#: The pinned roster's rows for the agents these tests name, as Harbor discovery gives
#: them, and one whose discovery failed.
ROSTER = (
    *(
        NativeAgentDefinition(
            name,
            provider,
            (CredentialKind.OAUTH_SUBSCRIPTION, CredentialKind.API_KEY),
            ModelCatalogState.RUNTIME_DEFAULT,
        )
        for name, provider in (
            ("claude-code", CredentialProvider.ANTHROPIC),
            ("codex", CredentialProvider.OPENAI),
        )
    ),
    NativeAgentDefinition(
        "gemini-cli",
        CredentialProvider.GOOGLE,
        (CredentialKind.API_KEY,),
        ModelCatalogState.RUNTIME_DEFAULT,
    ),
    *(
        NativeAgentDefinition(name, None, (), ModelCatalogState.UNKNOWN)
        for name in ("aider", "oracle", "nop")
    ),
    NativeAgentDefinition(
        "broken", None, (), ModelCatalogState.UNKNOWN, error="import failed"
    ),
)


def use_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the credential service's roster reads from `ROSTER`: Harbor's own
    discovery takes over five seconds on its first call."""
    from ge_api.services import credentials

    monkeypatch.setattr(credentials, "native_agent_definitions", lambda: ROSTER)


def stored_key(
    provider: CredentialProvider = CredentialProvider.OPENAI,
    kind: CredentialKind = CredentialKind.API_KEY,
    *,
    secret_ref: str,
    user_id: str = "owner",
    label: str | None = None,
    is_default: bool = False,
    created_at: datetime = NOW,
    **values: Any,
) -> UserCredential:
    """A saved key row as registration writes it."""
    return UserCredential(
        credential_id=uuid4(),
        user_id=user_id,
        provider=provider,
        kind=kind,
        label=label or f"{provider.value} {kind.value}",
        secret_ref=secret_ref,
        fingerprint=uuid4().hex,
        hint="…made",
        is_default=is_default,
        created_at=created_at,
        usage_version=uuid4(),
        usage_inputs_edited=False,
        **values,
    )


class Vault:
    """The `user_credentials` table behind one session: reads filter by the statement's
    WHERE and ORDER BY, and a write changes only the rows its WHERE matches."""

    def __init__(self, *rows: UserCredential) -> None:
        """Store *rows* as committed; none is loaded into the session yet."""
        self.stored: dict[UUID, dict[str, Any]] = {
            row.credential_id: {key: getattr(row, key) for key in COLUMNS}
            for row in rows
        }
        self.loaded: dict[UUID, UserCredential] = {}
        #: Other transactions' commits, `(credential_id, values)`, one landing before
        #: each `refresh`, the moment a launch rereads the row.
        self.edits: list[tuple[UUID, dict[str, Any]]] = []
        #: The rows each `FOR UPDATE` read locked, in order.
        self.locked: list[UUID] = []

    @property
    def session(self) -> AsyncSession:
        """This vault as the session the service functions take."""
        return cast(AsyncSession, self)

    def _row(self, credential_id: UUID) -> UserCredential:
        """The session's object for a stored row, loading it on first read only."""
        if credential_id not in self.loaded:
            self.loaded[credential_id] = UserCredential(**self.stored[credential_id])
        return self.loaded[credential_id]

    def _matching(self, statement: Any) -> list[UUID]:
        """The stored rows *statement*'s WHERE keeps, in its ORDER BY."""
        found = [
            credential_id
            for credential_id, values in self.stored.items()
            if passes(UserCredential(**values), statement)
        ]
        for clause in reversed(getattr(statement, "_order_by_clauses", ())):
            # A bare column sorts ascending; `.asc()` and `.desc()` wrap it.
            column = getattr(clause, "element", clause).key
            found.sort(
                key=lambda credential_id: self.stored[credential_id][column],
                reverse=getattr(clause, "modifier", None) is operators.desc_op,
            )
        return found

    def _selected(self, statement: Any) -> list[Any]:
        """Return a credential row or one projected column from committed values."""
        assert isinstance(statement, sa.Select), statement
        assert [c["entity"] for c in statement.column_descriptions] == [UserCredential]
        found = self._matching(statement)
        if statement._for_update_arg is not None:
            self.locked.extend(found)
        (selected,) = statement.column_descriptions
        if selected["expr"] is UserCredential:
            return [self._row(credential_id) for credential_id in found]
        column = selected["expr"].key
        assert column in COLUMNS
        return [self.stored[credential_id][column] for credential_id in found]

    async def get(self, entity: type, credential_id: UUID) -> UserCredential | None:
        """The row by primary key, as the identity map holds it."""
        assert entity is UserCredential
        return self._row(credential_id) if credential_id in self.stored else None

    async def scalars(self, statement: Any) -> list[Any]:
        """Every row the statement selects."""
        return self._selected(statement)

    async def scalar(self, statement: Any) -> Any:
        """The first row the statement selects, or None."""
        return next(iter(self._selected(statement)), None)

    async def execute(self, statement: Any) -> SimpleNamespace:
        """Apply an UPDATE to the rows its WHERE matches and report how many."""
        assert isinstance(statement, sa.Update), statement
        assert statement.entity_description["entity"] is UserCredential
        values = {
            str(getattr(column, "key", column)): bind.value
            for column, bind in (statement._values or {}).items()
        }
        # Loaded objects keep their values, as `synchronize_session=False` leaves them.
        assert statement.get_execution_options()["synchronize_session"] is False
        found = self._matching(statement)
        for credential_id in found:
            self.stored[credential_id].update(values)
        return SimpleNamespace(rowcount=len(found))

    async def refresh(self, row: UserCredential) -> None:
        """Reload *row* from the table, after the next queued edit commits."""
        if self.edits:
            credential_id, values = self.edits.pop(0)
            self.stored[credential_id].update(values)
        for key, value in self.stored[row.credential_id].items():
            set_committed_value(row, key, value)

    async def flush(self) -> None:
        """Nothing to send: every write here already reached the table."""
