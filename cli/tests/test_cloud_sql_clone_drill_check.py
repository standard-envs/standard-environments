"""The drill check refuses wrong targets and fails when it cannot prove a restore."""

import io
import json
import sys
import types
import urllib.error
from datetime import datetime
from typing import Any

import asyncpg
import pytest

from scripts import cloud_sql_clone_drill_check as drill

POINT = "2026-12-03T21:00:00Z"
HEAD = "a4c8f1d27b93"
APP_CLONE = "ge-dev-pg-drill-1203"
GATEWAY_CLONE = "ge-litellm-poc-pg-drill-1203"


class FakeConn:
    """An asyncpg connection stand-in answering the app check's queries by text."""

    def __init__(
        self,
        alembic: str | Exception,
        grant: Exception | None = None,
        newest: datetime | None = None,
    ) -> None:
        """*alembic* is the clone's version, or the error reading it raises."""
        self.alembic = alembic
        self.grant = grant
        self.newest = newest
        self.closed = False

    async def fetchval(self, query: str, *args: Any) -> Any:
        """Single values: the Alembic version, catalog facts, counts, newest rows."""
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
        if "max(created_at)" in query:
            return self.newest
        return None

    async def fetch(self, query: str, *args: Any) -> list[tuple[Any, ...]]:
        """Row sets: alembic_version schema, databases, sizes, created_at tables."""
        if "relname = 'alembic_version'" in query:
            return [("public",)]
        if "pg_database" in query:
            return [("ge",), ("temporal",)]
        if "reltuples" in query:
            return [("trial_steps", 874000)]
        if "created_at" in query:
            return [("runs",)]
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


class FakeGatewayConn(FakeConn):
    """The gateway clone: two credentials rows, the given model rows, no timestamps."""

    def __init__(self, values: dict[str, list[Any]]) -> None:
        """*values* maps credentials and models to the JSON values each row holds."""
        super().__init__(HEAD)
        self.values = values

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        """Credentials and model rows as asyncpg would key them."""
        if "LiteLLM_CredentialsTable" in query:
            names = ["ge-sk-cred-1", "openai-shared"]
            return [
                {"credential_name": name, "v": json.dumps(dict(enumerate(vals)))}
                for name, vals in zip(names, self.values["credentials"], strict=True)
            ]
        return [{"p": json.dumps(dict(enumerate(v)))} for v in self.values["models"]]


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
    """Replace gcloud, SQL Admin, the connector and LiteLLM's decrypt helper."""
    state: dict[str, Any] = {"gcloud": [], "conns": [], "sql_admin": []}

    def fake_gcloud(*args: str) -> str:
        """Record the gcloud subcommand and answer with a placeholder."""
        state["gcloud"].append(args[:2])
        return "placeholder"

    def fake_sql_admin(method: str, url: str, token: str, body: dict[str, str]) -> str:
        """Record the SQL Admin call and return an operation name."""
        state["sql_admin"].append((method, url, body["name"]))
        return "operation"

    async def fake_connector(**kwargs: Any) -> FakeConnector:
        """A connector over the connections the test queued."""
        state["connector"] = FakeConnector(state["conns"])
        return state["connector"]

    def fake_decrypt(value: str, key: str) -> str | None:
        """LiteLLM's contract: the plaintext under the right key, None otherwise."""
        return value.removeprefix("enc:") if value.startswith("enc:") else None

    utils = types.ModuleType("litellm.proxy.common_utils.encrypt_decrypt_utils")
    utils.decrypt_if_encrypted_with = fake_decrypt  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, utils.__name__, utils)
    monkeypatch.setattr(drill, "gcloud", fake_gcloud)
    monkeypatch.setattr(drill, "sql_admin", fake_sql_admin)
    monkeypatch.setattr(drill, "create_async_connector", fake_connector)
    return state


async def test_an_unreadable_schema_after_a_refused_grant_exits_non_zero(
    edges: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """A hidden alembic_version plus a refused grant must not pass as finished."""
    refused = asyncpg.InsufficientPrivilegeError("no")
    edges["conns"] = [FakeConn(asyncpg.UndefinedTableError("missing"), grant=refused)]
    with pytest.raises(SystemExit) as exc:
        await drill.main(["app", "proj", "acct", APP_CLONE, POINT])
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
        await drill.main(["app", "proj", "acct", APP_CLONE, POINT])
    assert exc.value.code == "alembic_version unreadable: the app check did not finish"
    assert edges["connector"].opened == 2


async def test_one_reconnect_after_the_grant_reads_the_schema_and_newest_row(
    edges: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """The second connection reads the head; a zoneless created_at counts as UTC."""
    newest = datetime(2026, 12, 3, 20, 42, 23, 600000)
    edges["conns"] = [
        FakeConn(asyncpg.InsufficientPrivilegeError("denied")),
        FakeConn(HEAD, newest=newest),
    ]
    await drill.main(["app", "proj", "acct", APP_CLONE, POINT])
    printed = json.loads(capsys.readouterr().out)
    assert (printed["alembic_version"], printed["databases"]) == (
        HEAD,
        ["ge", "temporal"],
    )
    assert printed["newest_row"] == "2026-12-03T20:42:23.600000+00:00"
    assert printed["seconds_before_point"] == 1056.4
    assert edges["connector"].opened == 2


async def test_a_gateway_value_that_does_not_decrypt_exits_non_zero(
    edges: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """One credential under another key fails the run instead of printing a pass."""
    values: dict[str, list[Any]] = {
        "credentials": [["enc:a", 7], ["enc:b", "wrong-key"]],
        "models": [["enc:c"]],
    }
    edges["conns"] = [FakeGatewayConn(values)]
    with pytest.raises(SystemExit) as exc:
        await drill.main(["gateway", "proj", "acct", GATEWAY_CLONE, POINT])
    assert exc.value.code == "1 stored values did not decrypt under the master key"
    printed = json.loads(capsys.readouterr().out)
    assert printed["credentials"] == {
        "rows": 2,
        "saved_key_rows": 1,
        "values": 3,
        "decrypted": 2,
        "saved_key_values": 1,
        "saved_key_decrypted": 1,
    }
    assert printed["models"] == {"rows": 1, "values": 1, "decrypted": 1}


async def test_a_gateway_whose_values_all_decrypt_passes(edges: dict[str, Any]) -> None:
    """Every stored string decrypting is the gateway's pass."""
    values: dict[str, list[Any]] = {
        "credentials": [["enc:a"], ["enc:b"]],
        "models": [["enc:c", True]],
    }
    edges["conns"] = [FakeGatewayConn(values)]
    await drill.main(["gateway", "proj", "acct", GATEWAY_CLONE, POINT])
    assert ("secrets", "versions") in edges["gcloud"]


@pytest.mark.parametrize(
    ("kind", "instance"),
    [
        ("app", "ge-dev-pg"),
        ("gateway", "ge-litellm-poc-pg"),
        ("app", "ge-dev-pg-drill-12"),
        ("app", "ge-dev-pg-drill-1203x"),
        ("app", "ge-dev-pg-drill-9999"),
        ("gateway", APP_CLONE),
        ("app", GATEWAY_CLONE),
    ],
)
async def test_the_guard_refuses_a_wrong_instance_before_any_call(
    edges: dict[str, Any], kind: str, instance: str
) -> None:
    """Live instances, bad dates and the other check's clone reach nothing."""
    with pytest.raises(SystemExit) as exc:
        await drill.main([kind, "proj", "acct", instance, POINT])
    assert exc.value.code == f"refusing: {instance} is not a {kind} -drill-<mmdd> clone"
    assert (edges["gcloud"], edges["sql_admin"]) == ([], [])


async def test_a_restore_point_without_a_zone_is_refused_before_any_call(
    edges: dict[str, Any],
) -> None:
    """A zoneless point would crash after the checks ran, so it is refused first."""
    with pytest.raises(SystemExit) as exc:
        await drill.main(["app", "proj", "acct", APP_CLONE, "2026-12-03T21:00:00"])
    assert exc.value.code == "refusing: the restore point has no zone; end it in Z"
    assert edges["gcloud"] == []


def test_an_existing_app_login_gets_its_password_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 409 on creating drill_reader falls back to setting its password."""
    calls: list[str] = []

    def fake_sql_admin(method: str, url: str, token: str, body: dict[str, str]) -> str:
        """Refuse the create as a duplicate and accept the password update."""
        calls.append(f"{method} {url.rsplit('/', 1)[-1]}")
        if method == "POST":
            raise urllib.error.HTTPError(url, 409, "exists", {}, io.BytesIO())  # type: ignore[arg-type]
        return "put-operation"

    monkeypatch.setattr(drill, "sql_admin", fake_sql_admin)
    op = drill.set_clone_password(drill.KINDS["app"], "proj", APP_CLONE, "tok", "pw")
    assert (op, calls) == (
        "put-operation",
        ["POST users", "PUT users?name=drill_reader"],
    )


async def test_a_gateway_clone_with_nothing_to_decrypt_exits_non_zero(
    edges: dict[str, Any],
) -> None:
    """Empty credentials and model tables prove no key, so they are not a pass."""
    values: dict[str, list[Any]] = {"credentials": [[], []], "models": []}
    edges["conns"] = [FakeGatewayConn(values)]
    with pytest.raises(SystemExit) as exc:
        await drill.main(["gateway", "proj", "acct", GATEWAY_CLONE, POINT])
    assert exc.value.code == (
        "no stored values to decrypt: the gateway check proved nothing"
    )
