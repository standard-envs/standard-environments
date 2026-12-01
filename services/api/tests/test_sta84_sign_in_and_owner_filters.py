"""STA-84: member email lookup and round sources keep the filters their siblings use."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.identity import can_sign_in
from ge_api.services.orgs import add_member
from ge_api.services.round_completion import RoundCompletionRefused, _source_job
from ge_api.services.visibility import job_evidence_allowed
from ge_core.ports.identity import Principal, Role

_CALLER = Principal(user_id="caller-1", role=Role.CONTRIBUTOR)


def _sql(clause: sa.ClauseElement) -> str:
    """Render *clause* with values inlined, so a predicate can be found inside it."""
    return str(
        clause.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _where(statement: sa.Select[Any]) -> sa.ClauseElement:
    """The lookup's WHERE clause, which both of these selects always set."""
    clause = statement.whereclause
    assert clause is not None
    return clause


async def test_add_member_skips_accounts_that_cannot_sign_in(monkeypatch) -> None:
    """A tombstoned or inactive account that shares the email is not a candidate."""
    captured: list[sa.Select[tuple[str]]] = []

    async def scalars(statement: sa.Select[tuple[str]]) -> SimpleNamespace:
        """Record the email lookup and hand back one live account."""
        captured.append(statement)
        return SimpleNamespace(all=lambda: ["live-user"])

    monkeypatch.setattr(
        "ge_api.services.orgs._owned",
        _async_return(SimpleNamespace()),
    )
    monkeypatch.setattr("ge_api.services.orgs._view", _async_return(SimpleNamespace()))
    session = cast(
        AsyncSession,
        SimpleNamespace(
            scalars=scalars,
            execute=_async_return(None),
            flush=_async_return(None),
        ),
    )

    await add_member(session, "owner", "acme", "Person@Example.com")

    assert _sql(can_sign_in()) in _sql(_where(captured[0]))


async def test_source_job_skips_another_users_owner_only_job() -> None:
    """The source query leaves out a job whose evidence the caller may not see."""
    captured: list[sa.Select[tuple[Any, ...]]] = []

    async def execute(statement: sa.Select[tuple[Any, ...]]) -> SimpleNamespace:
        """Record the source lookup and report that it matched nothing."""
        captured.append(statement)
        return SimpleNamespace(all=lambda: [])

    session = cast(
        AsyncSession,
        SimpleNamespace(execute=execute, scalars=_async_return([])),
    )

    with pytest.raises(RoundCompletionRefused):
        await _source_job(session, _CALLER, frozenset({f"sha256:{'ab' * 32}"}))

    assert _sql(job_evidence_allowed(_CALLER)) in _sql(_where(captured[0]))


def _async_return(value: object):
    """An async stand-in that returns *value* and ignores its arguments."""

    async def _call(*_args: object, **_kwargs: object) -> object:
        """Return the canned value."""
        return value

    return _call
