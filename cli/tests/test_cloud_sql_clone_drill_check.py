"""The clone drill check refuses live instances and fails on an unreadable schema."""

import json
from typing import Any

import asyncpg
import pytest

from scripts import cloud_sql_clone_drill_check as drill

POINT = "2026-12-03T21:00:00Z"
HEAD = "a4c8f1d27b93"


class FakeConn:
    """An asyncpg connection stand-in answering the app check's queries by text."""

    def __init__(
        self, alembic: str | Exception, grant: Exception | None = None
    ) -> None:
        """*alembic* is the clone's version, or the error reading it raises."""
        self.alembic = alembic
        self.grant = grant
        self.closed = False

    async def fetchval(self, query: str, *args: Any) -> Any:
        """Single values: the Alembic version, catalog facts, counts."""
        if "version_num" in query:
            if isinstance(self.alembic, Exception):
                raise self.alembic
            return self.alembic
        if "current_database" in query:
            return "ge"
        if "current_setting" in query:
            return "public"
        if "has_schema_privilege" in query:
            return True
        if "count(*)" in query:
            return 325
        return None

    async def fetch(self, query: str, *args: Any) -> list[tuple[Any, ...]]:
        """Row sets: where alembic_version lives, databases, table sizes."""
        if "relname = 'alembic_version'" in query:
            return [("public",)]
        if "pg_database" in query:
            return [("ge",), ("temporal",)]
        if "reltuples" in query:
            return [("trial_steps", 874000)]
        return []

    async def execute(self, query: str) -> None:
        """The read grant, which raises *grant* when the clone refuses it."""
        if "GRANT" in query and self.grant is not None:
            raise self.grant

    def is_closed(self) -> bool:
        """Whether close() ran."""
        return self.closed

    async def close(self) -> None:
        """Close the fake connection."""
        self.closed = True


class FakeConnector:
    """Hands out the given connections in order and counts them."""

    def __init__(self, conns: list[FakeConn]) -> None:
        """*conns* are returned one per connect_async call."""
        self.conns = conns
        self.opened = 0

    async def connect_async(self, *args: Any, **kwargs: Any) -> FakeConn:
        """The next connection."""
        self.opened += 1
        return self.conns.pop(0)

    async def close_async(self) -> None:
        """Nothing to release."""


@pytest.fixture
def edges(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace gcloud, SQL Admin and the connector; tests set state["conns"]."""
    state: dict[str, Any] = {"gcloud": [], "conns": []}

    def fake_gcloud(*args: str) -> str:
        state["gcloud"].append(args[:2])
        return "token"

    async def fake_connector(**kwargs: Any) -> FakeConnector:
        state["connector"] = FakeConnector(state["conns"])
        return state["connector"]

    monkeypatch.setattr(drill, "gcloud", fake_gcloud)
    monkeypatch.setattr(drill, "sql_admin", lambda *args: "operation")
    monkeypatch.setattr(drill, "create_async_connector", fake_connector)
    return state


async def test_an_unreadable_schema_after_a_refused_grant_exits_non_zero(
    edges: dict[str, Any], capsys
) -> None:
    """A hidden alembic_version plus a refused grant must not pass as finished."""
    edges["conns"] = [
        FakeConn(
            asyncpg.UndefinedTableError("missing"),
            grant=asyncpg.InsufficientPrivilegeError("no"),
        )
    ]
    with pytest.raises(SystemExit) as exc:
        await drill.main(["app", "proj", "acct", "ge-dev-pg-drill-1203", POINT])
    assert exc.value.code == "alembic_version unreadable: the app check did not finish"
    printed = json.loads(capsys.readouterr().out)
    assert printed["read_grant"] == "refused: InsufficientPrivilegeError"


async def test_a_reconnect_that_never_reads_the_schema_exits_non_zero(
    edges: dict[str, Any],
) -> None:
    """Two connections that both need the grant end in an error, not exit 0."""
    denied = asyncpg.InsufficientPrivilegeError("denied")
    edges["conns"] = [FakeConn(denied), FakeConn(denied)]
    with pytest.raises(SystemExit) as exc:
        await drill.main(["app", "proj", "acct", "ge-dev-pg-drill-1203", POINT])
    assert exc.value.code == "alembic_version unreadable: the app check did not finish"
    assert edges["connector"].opened == 2


async def test_one_reconnect_after_the_grant_reads_the_schema(
    edges: dict[str, Any], capsys
) -> None:
    """The first connection grants pg_read_all_data and the second reads the head."""
    edges["conns"] = [
        FakeConn(asyncpg.InsufficientPrivilegeError("denied")),
        FakeConn(HEAD),
    ]
    await drill.main(["app", "proj", "acct", "ge-dev-pg-drill-1203", POINT])
    printed = json.loads(capsys.readouterr().out)
    assert (printed["alembic_version"], printed["read_grant"]) == (
        HEAD,
        "pg_read_all_data granted on the clone",
    )
    assert printed["databases"] == ["ge", "temporal"]
    assert edges["connector"].opened == 2


@pytest.mark.parametrize(
    "instance",
    ["ge-dev-pg", "ge-litellm-poc-pg", "ge-dev-pg-drill-12", "ge-dev-pg-drill-1203x"],
)
async def test_the_name_guard_refuses_a_live_instance_before_any_call(
    edges: dict[str, Any], instance: str
) -> None:
    """Nothing reaches gcloud or SQL Admin for a name without -drill-<mmdd>."""
    with pytest.raises(SystemExit) as exc:
        await drill.main(["app", "proj", "acct", instance, POINT])
    assert exc.value.code == f"refusing: {instance} is not a -drill-<mmdd> clone"
    assert edges["gcloud"] == []
