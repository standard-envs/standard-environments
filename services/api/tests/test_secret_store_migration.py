"""`credentials.migrate_secret_store`: each secret copied to the new vault and read back
before every reference column moves, against fake tables and an in-memory vault."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
import sqlalchemy as sa
from selected_reads_support import passes
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BindParameter
from sqlalchemy.sql.functions import Function

from ge_api.db.tables import (
    GatewayLoginModel,
    JobGatewayRoute,
    JobLogRedactionContext,
    ModelEndpoint,
    PluginRunGatewayRoute,
    RefinementRound,
    UserCredential,
    WorkflowDatabase,
)
from ge_api.db.tables.credentials import UserTailnet
from ge_api.services.credentials import SecretStoreMigration, migrate_secret_store
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.ports.secrets import SecretNotFound

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
#: The reference columns a migration rewrites, as `table.column`, each to its count.
NONE_MOVED = {
    "user_credentials.secret_ref": 0,
    "user_tailnets.secret_ref": 0,
    "job_gateway_routes.secret_ref": 0,
    "job_gateway_routes.judge_secret_ref": 0,
    "plugin_run_gateway_routes.secret_ref": 0,
    "job_log_redaction_contexts.secret_ref": 0,
    "refinement_job_roles.secret_ref": 0,
    "refinement_rounds.linear_secret_ref": 0,
    "model_endpoints.connector_secret_ref": 0,
    "model_endpoints.upstream_key_secret_ref": 0,
    "workflow_databases.secret_ref": 0,
    "job_gateway_routes.credential_secret_ref": 0,
    "plugin_run_gateway_routes.credential_secret_ref": 0,
    "gateway_login_models.credential_secret_ref": 0,
}


class Kms:
    """An in-memory vault with `kms:` references; `corrupt` makes each read return
    other bytes than were written."""

    def __init__(self) -> None:
        """Start empty and reading back faithfully."""
        self.held: dict[str, str] = {}
        self.corrupt = False

    def reference_for(self, scope: str) -> str:
        """The stable reference reserved for *scope*."""
        return f"kms:{hashlib.sha256(scope.encode()).hexdigest()[:32]}"

    async def put_at(self, ref: str, secret: str) -> None:
        """Fill the reserved *ref* with *secret*."""
        assert ref.startswith("kms:"), ref
        self.held[ref] = secret

    async def get(self, ref: str) -> str:
        """The secret behind *ref*, or `SecretNotFound`."""
        if ref not in self.held:
            raise SecretNotFound(ref)
        return self.held[ref] + ("!" if self.corrupt else "")


def _evaluate(expr: Any, row: Any) -> Any:
    """The value an UPDATE's SET expression gives *row*, for the shapes a rewrite uses:
    a bound value, a column, `||` and PostgreSQL's 1-based `substr`."""
    if isinstance(expr, BindParameter):
        return expr.value
    if isinstance(expr, sa.Column):
        return getattr(row, expr.key)
    if isinstance(expr, BinaryExpression) and expr.operator is operators.concat_op:
        return _evaluate(expr.left, row) + _evaluate(expr.right, row)
    if isinstance(expr, Function) and expr.name == "substr":
        text, start = (_evaluate(arg, row) for arg in expr.clauses)
        return text[start - 1 :]
    raise AssertionError(f"the fake cannot evaluate {expr!r}")


class RefTables:
    """The tables whose columns name secrets, behind one session: a read keeps the rows
    its WHERE passes, and an UPDATE sets its expression on the rows its WHERE keeps."""

    def __init__(self, *rows: Any) -> None:
        """Hold *rows*, ORM objects of the reference tables, as committed."""
        self.rows = list(rows)
        #: Each statement kind in order: the advisory lock's scope, `read` or `update`.
        self.log: list[str] = []

    @property
    def session(self) -> AsyncSession:
        """These tables as the session the migration takes."""
        return cast(AsyncSession, self)

    async def execute(
        self, statement: Any, params: dict[str, Any] | None = None
    ) -> SimpleNamespace | None:
        """Take an advisory lock, or apply an UPDATE and report its row count."""
        if isinstance(statement, sa.TextClause):
            assert params is not None
            self.log.append(params["scope"])
            return None
        assert isinstance(statement, sa.Update), statement
        assert statement.get_execution_options()["synchronize_session"] is False
        table = statement.entity_description["entity"]
        assert statement._values is not None
        ((column, expr),) = statement._values.items()
        kept = [row for row in self.rows if type(row) is table]
        kept = [row for row in kept if passes(row, statement)]
        for row in kept:
            setattr(row, str(getattr(column, "key", column)), _evaluate(expr, row))
        self.log.append("update")
        return SimpleNamespace(rowcount=len(kept))

    async def scalars(self, statement: Any) -> list[Any]:
        """The one selected column of each row the statement's WHERE keeps."""
        (selected,) = statement.column_descriptions
        column = selected["expr"]
        self.log.append("read")
        return [
            getattr(row, column.key)
            for row in self.rows
            if type(row) is selected["entity"] and passes(row, statement)
        ]


@pytest.fixture
def source(tmp_path: Path) -> LocalFileSecretStore:
    """The file vault a migration copies from, in this test's own folder."""
    return LocalFileSecretStore(tmp_path / "vault")


async def _scene(source: LocalFileSecretStore) -> tuple[RefTables, dict[str, str]]:
    """Every reference table with a row, the source holding each live row's secret,
    a revoked key's leftover material, and a file no row names; refs by role."""
    refs = {
        role: await source.put(f"made-up-{role}")
        for role in (
            "key",
            "tailnet",
            "route",
            "plugin",
            "context",
            "connector",
            "database",
            "revoked",
            "loose",
        )
    }
    refs["unminted"] = source.reference_for("unminted-plugin-route")
    tables = RefTables(
        UserTailnet(secret_ref=refs["tailnet"], revoked_at=None),
        UserCredential(secret_ref=refs["key"], revoked_at=None),
        UserCredential(secret_ref=refs["revoked"], revoked_at=NOW),
        UserCredential(secret_ref="kms:" + "a" * 32, revoked_at=None),
        JobGatewayRoute(
            secret_ref=refs["route"],
            judge_secret_ref=None,
            credential_secret_ref=refs["key"],
            released_at=None,
        ),
        PluginRunGatewayRoute(
            secret_ref=refs["plugin"],
            credential_secret_ref=refs["key"],
            minted_at=NOW,
            released_at=None,
        ),
        PluginRunGatewayRoute(
            secret_ref=refs["unminted"],
            credential_secret_ref=refs["key"],
            minted_at=None,
            released_at=None,
        ),
        JobLogRedactionContext(secret_ref=refs["context"], purged_at=None),
        ModelEndpoint(
            connector_secret_ref=refs["connector"],
            upstream_key_secret_ref=None,
            revoked_at=None,
        ),
        GatewayLoginModel(credential_secret_ref=refs["key"]),
        WorkflowDatabase(secret_ref=refs["database"]),
    )
    return tables, refs


def _kms(ref: str) -> str:
    """*ref* moved to the KMS backend under the same hex."""
    return "kms:" + ref.removeprefix("file:")


def _refs(tables: RefTables) -> list[tuple[str, ...]]:
    """Every reference column's value on every row, in row order."""
    return [
        tuple(
            getattr(row, prop.key)
            for prop in sa.inspect(type(row)).column_attrs
            if "secret_ref" in prop.key
        )
        for row in tables.rows
    ]


async def test_each_secret_is_copied_and_read_back_before_every_reference_moves(
    source: LocalFileSecretStore,
) -> None:
    """Live and loose material lands under the same hex, every `file:` reference on
    every table moves, and a revoked key's leftover stays only in the source."""
    tables, refs = await _scene(source)
    target = Kms()

    moved = await migrate_secret_store(tables.session, source, cast(Any, target))

    live = (
        "tailnet",
        "key",
        "route",
        "plugin",
        "context",
        "connector",
        "database",
        "loose",
    )
    assert target.held == {_kms(refs[role]): f"made-up-{role}" for role in live}
    assert moved == SecretStoreMigration(
        material=9,
        copied=8,
        verified=8,
        rewritten={
            **NONE_MOVED,
            "user_credentials.secret_ref": 2,
            "user_tailnets.secret_ref": 1,
            "job_gateway_routes.secret_ref": 1,
            "plugin_run_gateway_routes.secret_ref": 2,
            "job_log_redaction_contexts.secret_ref": 1,
            "model_endpoints.connector_secret_ref": 1,
            "workflow_databases.secret_ref": 1,
            "job_gateway_routes.credential_secret_ref": 1,
            "plugin_run_gateway_routes.credential_secret_ref": 2,
            "gateway_login_models.credential_secret_ref": 1,
        },
        retired=1,
    )
    key = _kms(refs["key"])
    assert _refs(tables) == [
        (_kms(refs["tailnet"]),),
        (key,),
        (_kms(refs["revoked"]),),
        ("kms:" + "a" * 32,),
        (_kms(refs["route"]), None, key),
        (_kms(refs["plugin"]), key),
        (_kms(refs["unminted"]), key),
        (_kms(refs["context"]),),
        (_kms(refs["connector"]), None),
        (key,),
        (_kms(refs["database"]),),
    ]
    assert sorted([ref async for ref in source.iter_refs()]) == sorted(
        ref for role, ref in refs.items() if role != "unminted"
    )
    assert tables.log[0] == "ge:secret-reference-registry"
    assert tables.log[-len(NONE_MOVED) :] == ["update"] * len(NONE_MOVED)


async def test_a_live_reference_with_no_material_refuses_before_anything_moves(
    source: LocalFileSecretStore,
) -> None:
    """A live row naming a `file:` secret the source lacks stops the migration with
    that reference, before a copy or a rewrite; one on another backend is not asked."""
    tables, refs = await _scene(source)
    await source.delete(refs["connector"])
    before = _refs(tables)
    target = Kms()

    with pytest.raises(ValueError) as refused:
        await migrate_secret_store(tables.session, source, cast(Any, target))

    assert str(refused.value) == (
        f"references with no material in the source: [{refs['connector']!r}]"
    )
    assert (target.held, _refs(tables)) == ({}, before)
    assert "update" not in tables.log


async def test_a_dry_run_counts_the_material_and_moves_nothing(
    source: LocalFileSecretStore,
) -> None:
    """A dry run reports what it would leave behind and copies or rewrites nothing."""
    tables, _ = await _scene(source)
    before = _refs(tables)
    target = Kms()

    counted = await migrate_secret_store(
        tables.session, source, cast(Any, target), dry_run=True
    )

    assert counted == SecretStoreMigration(9, 0, 0, {}, 1)
    assert (target.held, _refs(tables)) == ({}, before)
    assert "update" not in tables.log


async def test_a_secret_that_reads_back_wrong_stops_before_any_reference_moves(
    source: LocalFileSecretStore,
) -> None:
    """A copy the new vault does not return byte for byte fails the migration with no
    reference rewritten, so every row still reads the source."""
    tables, _ = await _scene(source)
    before = _refs(tables)
    target = Kms()
    target.corrupt = True

    with pytest.raises(ValueError, match="did not read back as written"):
        await migrate_secret_store(tables.session, source, cast(Any, target))

    assert len(target.held) == 1
    assert _refs(tables) == before
    assert "update" not in tables.log


async def test_round_version_moves_without_keeping_old_material_alive(
    source: LocalFileSecretStore,
) -> None:
    """A comparison copy follows the vault prefix even after its old key is gone."""
    saved = RefinementRound(
        round_id=UUID(int=1),
        user_id="owner",
        lane="",
        github_repo_id=22,
        full_name="org/repo",
        folder="",
        commit_sha="a" * 40,
        linear_job_id=UUID(int=2),
        linear_targets=["EX-2"],
        linear_credential_id=UUID(int=3),
        linear_secret_ref="file:" + "a" * 32,
    )
    target = Kms()
    moved = await migrate_secret_store(
        RefTables(saved).session, source, cast(Any, target)
    )
    assert saved.linear_secret_ref == "kms:" + "a" * 32
    assert moved.rewritten["refinement_rounds.linear_secret_ref"] == 1
    assert target.held == {}
