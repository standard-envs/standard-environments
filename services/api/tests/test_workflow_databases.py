"""Which team database a workflow keeps, what its owner is told when one cannot be
reached, and which job is handed it (STA-1431)."""

from __future__ import annotations

import asyncio
import json
import os
import traceback
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import certifi
import httpx
import psycopg
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from google_identity_support import JOB, SERVICE
from pydantic import SecretStr
from refinement_store_support import NOW, OWNER, Store
from selected_reads_support import passes, selected_rows
from test_internal_refinement import (
    FIRST,
    KEY,
    OTHER_KEY,
    SECOND_WORKFLOW,
    STRANGER,
    WORKFLOW,
    _asked,
    _code,
)
from test_refinement_access import SOURCE, App
from test_refinement_access import app as app  # noqa: F401 -- fixture
from test_refinement_runs import ENDED, FOLDER, LANE, _delete_workflow, _run

from ge_api import deps
from ge_api.db.tables import (
    RefinementJob,
    TraceFolder,
    TraceFolderShare,
    UserCredential,
    WorkflowDatabase,
    WorkflowLaneRepository,
)
from ge_api.db.tables.credentials import UserTailnet
from ge_api.main import _validation_error_without_echo, create_app
from ge_api.routers import refinement, settings
from ge_api.services import tailnets, workflow_databases
from ge_api.services.gateway_cleanup import DISCARD_KEY
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.ports.identity import Principal, Role

NETWORK, OTHER_NETWORK = UUID(int=71), UUID(int=72)
PASSWORD, NETWORK_KEY = "made-up-password", "tskey-auth-made-up"
PUBLIC = {"host": "db.example.com", "database": "evals", "login": "reader"}
#: A DNS name of 253 characters, the most one can have (RFC 1035, 2.3.4).
LONGEST = f"{'a' * 63}.{'b' * 63}.{'c' * 63}.{'d' * 57}.com"
#: A block in PEM form that holds no certificate.
BROKEN = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
PRIVATE = PUBLIC | {"host": "box.tail1234.ts.net", "tailnet_id": str(NETWORK)}
OF_JOB = f"/{FIRST}/database"
RUNBOOK = Path(__file__).resolve().parents[3] / "okf/runbooks/refinement-service.md"
#: Where libpq says it was, before its reason.
AT = 'connection failed: connection to server at "192.0.2.7", port 5432 failed: '
#: What psycopg 3.3.4 raised against scratch servers, by what was wrong.
CLOSED = psycopg.OperationalError(
    f"{AT}could not receive data from server: Connection refused"
)
SILENT = psycopg.errors.ConnectionTimeout("connection timeout expired")
NOT_POSTGRES = psycopg.OperationalError(
    f"{AT}received invalid response to SSL negotiation: H"
)
PLAIN = psycopg.OperationalError(
    f"{AT}server does not support SSL, but SSL was required"
)
WRONG_NAME = psycopg.OperationalError(
    f'{AT}server certificate for "db.example.test" does not match host name '
    '"db.example.com"'
)
NAMELESS = psycopg.OperationalError(
    f"{AT}could not get server's host name from server certificate"
)
UNKNOWN_CA = psycopg.OperationalError(f"{AT}SSL error: certificate verify failed")
OLD_TLS = psycopg.OperationalError(
    f"{AT}SSL error: tlsv1 alert protocol version\nThis may indicate that the server "
    "does not support any SSL protocol version between TLSv1.2 and TLSv1.3."
)
KERBEROS = psycopg.OperationalError(
    f"{AT}GSSAPI continuation error: No credentials were supplied, or the credentials "
    "were unavailable or inaccessible"
)
OAUTH = psycopg.OperationalError(
    f"{AT}server requires OAuth authentication, but oauth_issuer and oauth_client_id "
    "are not both set"
)
WRONG_LOGIN = psycopg.OperationalError(
    f'{AT}FATAL:  password authentication failed for user "reader"'
)
#: The words after AT when the server itself refused, and what its owner has to read.
REFUSED = {
    "wrong password": (
        'FATAL:  password authentication failed for user "reader"',
        "the password",
    ),
    "no such database": (
        'FATAL:  database "evals" does not exist',
        "the name of the database",
    ),
    "only reserved places left": (
        "FATAL:  remaining connection slots are reserved for roles with the "
        "SUPERUSER attribute",
        "full",
    ),
    "shutting down": ("FATAL:  the database system is shutting down", "shutting down"),
    "the login's own limit": (
        'FATAL:  too many connections for role "reader"',
        "connection limits",
    ),
    "no right to the database": (
        'FATAL:  permission denied for database "evals"\n'
        "DETAIL:  User does not have CONNECT privilege.",
        "may open this database",
    ),
    "barred by its rules": (
        'FATAL:  pg_hba.conf rejects connection for host "198.51.100.4", '
        'user "reader", database "evals", SSL encryption',
        "pg_hba.conf",
    ),
    "no database of a name libpq uses": (
        'FATAL:  database "server certificate" does not exist',
        "the name of the database",
    ),
    "a pooler's own trouble with TLS": (
        "FATAL:  server login failed: server does not support SSL",
        "may not let this login in",
    ),
    "in Russian": (
        'ВАЖНО:  база данных "evals" не существует',
        "the name of the database",
    ),
    "in Chinese": ('致命错误:  数据库 "evals" 不存在', "the name of the database"),
    "at the first of two addresses": (
        "could not receive data from server: Connection refused\n"
        "Multiple connection attempts failed. All failures were:\n"
        "- host: 'db.example.com', port: '5432', hostaddr: '192.0.2.7': "
        f'{AT}FATAL:  password authentication failed for user "reader"\n'
        "- host: 'db.example.com', port: '5432', hostaddr: '192.0.2.8': "
        f"{AT}could not receive data from server: Connection refused",
        "the password",
    ),
}
LONG_FOLDER = psycopg.OperationalError(
    'connection is bad: Unix-domain socket path "/a/b/.s.PGSQL.5432" is too long '
    "(maximum 103 bytes)"
)


class Found(list[Any]):
    """The rows of one read."""

    def one_or_none(self) -> Any:
        """The only row, or None."""
        (row,) = self or [None]
        return row


class Rows(Store):
    """The refinement store, with the saved connections' upsert and delete."""

    rows: list[Any]

    async def execute(self, statement: Any, _values: Any = None) -> Any:
        """A read's rows, which some callers walk through; the rest as in the store."""
        if isinstance(statement, sa.Select) and "pg_notify" not in str(statement):
            self.connected = True
            return Found(selected_rows(statement, self.rows, now=self.now))
        return await super().execute(statement, _values)

    async def scalar(self, statement: Any) -> Any:
        """The first value read, or the one an upsert or a delete returns."""
        if isinstance(statement, sa.sql.dml.Insert):
            entity = statement.entity_description["entity"]
            if entity is WorkflowDatabase:
                return self._upsert(statement)
        if isinstance(statement, sa.sql.dml.Delete):
            self.connected = True
            (gone,) = [
                row
                for row in self.of(statement.entity_description["entity"])
                if passes(row, statement)
            ] or [None]
            self.rows = [row for row in self.rows if row is not gone]
            (column,) = statement._returning
            assert isinstance(column, sa.Column) and isinstance(column.key, str)
            return getattr(gone, column.key, None)
        if isinstance(statement, sa.Select) and not statement.get_final_froms():
            # `SELECT EXISTS`, asked only of the proxies that use a Tailscale key.
            assert not self.of(UserCredential)
            return False
        return await super().scalar(statement)

    def _upsert(self, statement: Any) -> Any:
        """Store the row, or change the one that has its key."""
        self.connected = True
        values = {c.key: v.value for c, v in statement._values.items()}
        conflict = statement._post_values_clause
        keys = conflict.inferred_target_elements
        for row in self.of(WorkflowDatabase):
            if all(getattr(row, key) == values[key] for key in keys):
                for name, value in conflict.update_values_to_set:
                    now = isinstance(value, sa.sql.functions.now)
                    setattr(row, name, self.now if now else value)
                return row.saved_at
        self.rows.append(WorkflowDatabase(saved_at=self.now, **values))
        return self.now


class Vault(LocalFileSecretStore):
    """The file vault, noting each read and whether *rows* held a connection then."""

    def __init__(self, folder: Path, rows: Store) -> None:
        """Nothing read yet."""
        super().__init__(folder)
        self.rows = rows
        self.read: list[str] = []
        self.held: list[bool] = []
        self.meanwhile: Callable[[], None] = lambda: None

    async def get(self, ref: str) -> str:
        """One secret, while something else may happen."""
        self.read.append(ref)
        self.held.append(self.rows.connected)
        found = await super().get(ref)
        self.meanwhile()
        return found


class World:
    """The page's and the jobs' routes over one owner's workflows, and every server a
    connection is tried on."""

    def __init__(self, app: App, folder: Path) -> None:
        """The owner has two workflows, one shared, with a run in the shared one."""
        self.app = app
        self.store = app.store = Rows(
            *app.store.rows,
            TraceFolder(
                folder_id=SECOND_WORKFLOW, owner_id=OWNER, name="b", created_at=NOW
            ),
            TraceFolderShare(folder_id=WORKFLOW, user_id="sharee"),
            _run(1, folder=FOLDER),
            *(
                WorkflowLaneRepository(
                    workflow_id=WORKFLOW,
                    lane=lane,
                    source_id=SOURCE,
                    folder="",
                    linked_at=NOW,
                )
                for lane in (LANE, "zebra", "quiet")
            ),
        )
        self.vault = app.secrets = Vault(folder / "vault", self.store)
        #: What each try was made with, whether the app held a connection meanwhile,
        #: and how it ends.
        self.tries: list[dict[str, Any]] = []
        self.held: list[bool] = []
        self.fails: Exception | None = None
        self.meanwhile: Callable[[], None] = lambda: None
        #: Each name looked up, and where a name leads.
        self.asked: list[str] = []
        self.addresses: tuple[str, ...] = ("192.0.2.7",)
        #: The workflows whose pages were told of a change.
        self.told: list[UUID] = []

    async def connect(self, **way: Any) -> Any:
        """The person's own server, as `psycopg.AsyncConnection.connect` reaches it."""
        self.held.append(self.store.connected)
        if os.path.isabs(way["host"]):
            way["leads_to"] = os.readlink(f"{way['host']}/.s.PGSQL.{way['port']}")
        else:
            way["authorities"] = Path(way["sslrootcert"]).read_text()
        self.tries.append(way)
        self.meanwhile()
        if self.fails is not None:
            raise self.fails

        async def close() -> None:
            """Leave the server."""

        return SimpleNamespace(close=close)

    async def resolve(self, _resolver: Any, host: str) -> tuple[str, ...]:
        """Where *host* leads."""
        self.asked.append(host)
        return self.addresses

    async def network(self, tailnet_id: UUID = NETWORK, user: str = OWNER) -> str:
        """Save a Tailscale key; its place in the vault."""
        ref = await self.vault.put(NETWORK_KEY)
        self.store.rows.append(
            UserTailnet(
                tailnet_id=tailnet_id,
                user_id=user,
                label="lab",
                secret_ref=ref,
                saved_at=NOW,
            )
        )
        return ref

    async def page(
        self,
        method: str,
        path: str = "",
        *,
        who: str = OWNER,
        role: Role = Role.CONTRIBUTOR,
        api_key: bool = False,
        workflow_id: UUID = WORKFLOW,
        **body: Any,
    ) -> httpx.Response:
        """One request to the app's settings or workflow database routes."""
        self.store.expire_all()
        self.store.connected = False
        served = FastAPI()
        served.state.services = SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="test_")),
            runner=None,
            runners={},
        )
        served.add_exception_handler(
            RequestValidationError, _validation_error_without_echo
        )
        served.include_router(refinement.router)
        served.include_router(refinement.app_owned_router)
        served.include_router(settings.router)
        served.dependency_overrides |= {
            deps.get_current_user: lambda: Principal(user_id=who, role=role),
            deps.get_session: lambda: self.store,
            deps.get_services: lambda: SimpleNamespace(secrets=self.vault),
            deps.require_refinement: lambda: None,
        }
        if not path.startswith("/settings"):
            path = f"/refinement/workflows/{workflow_id}/database{path}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=served), base_url="http://test"
        ) as client:
            headers = {"Authorization": "Bearer test_key"} if api_key else {}
            return await client.request(
                method, path, json=body or None, headers=headers
            )

    async def save(self, lane: str = "", **changed: Any) -> httpx.Response:
        """Save a public database, *changed*, for the workflow or one of its lanes."""
        body = PUBLIC | {"password": PASSWORD} | changed
        return await self.page("PUT", f"?lane={lane}", **body)

    async def keep(
        self, workflow_id: UUID = WORKFLOW, lane: str = "", **changed: Any
    ) -> WorkflowDatabase:
        """A connection saved before."""
        row = WorkflowDatabase(
            workflow_id=workflow_id,
            lane=lane,
            secret_ref=await self.vault.put(f"{PASSWORD} {workflow_id.int} {lane}"),
            saved_at=NOW,
            **{**PUBLIC, "port": 5432, "tailnet_id": None, "ca_certificate": None}
            | changed,
        )
        self.store.rows.append(row)
        return row

    async def admit(self, **changed: Any) -> None:
        """Admit the first job, for the first workflow's run unless *changed*."""
        asked = _asked(**{**ENDED, "may_write": False, **changed})
        answer = await self.app.call("", asked, account=SERVICE, key=None)
        assert answer.status_code == 200, answer.text

    async def ask(self, key: str | None = KEY, account: str = JOB) -> httpx.Response:
        """Ask for the database as the first job."""
        self.store.connected = False
        return await self.app.call(OF_JOB, key=key, account=account)

    def saved(self) -> list[WorkflowDatabase]:
        """Every connection stored now."""
        return self.store.of(WorkflowDatabase)

    def discarded(self) -> list[str]:
        """The secrets the next commit hands to the cleanup."""
        return self.store.sync_session.info.get(DISCARD_KEY, [])


@pytest.fixture
def world(app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    """Every server and name answered here, and files in this test's own folder."""
    built = World(app, tmp_path)

    async def told(_session: Any, workflow_id: UUID) -> None:
        """Note whose pages hear of a change."""
        built.told.append(workflow_id)

    async def resolve(resolver: Any, host: str) -> tuple[str, ...]:
        """Look one name up."""
        return await built.resolve(resolver, host)

    monkeypatch.setattr(workflow_databases, "notify_trace_folder", told)
    monkeypatch.setattr(workflow_databases.SystemResolver, "resolve", resolve)
    # 192.0.2.0/24 is for documents; it stands for a public address here.
    public = workflow_databases.address_is_public
    monkeypatch.setattr(
        workflow_databases,
        "address_is_public",
        lambda address: address.startswith("192.0.2.") or public(address),
    )
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", built.connect)
    for module in (workflow_databases, tailnets):
        monkeypatch.setattr(
            module, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path / "data")
        )
    return built


def test_the_api_reference_names_no_service_the_apps_own_routes_need() -> None:
    """They never ask it, so a client must not be told it can be missing or down."""
    served = FastAPI()
    served.include_router(refinement.router)
    served.include_router(refinement.app_owned_router)
    paths = served.openapi()["paths"]
    one = "/refinement/workflows/{workflow_id}"
    listed = paths["/refinement/databases"]["get"]["responses"]
    assert "404" not in listed and "503" not in listed
    for own in ("database", "credentials", "staged-settings", "staged-settings/{name}"):
        for operation in paths[f"{one}/{own}"].values():
            assert "503" not in operation["responses"]
            assert operation["responses"]["404"]["description"] == "Workflow not found"
    gated = paths[f"{one}/settings"]["get"]["responses"]
    assert "not set up" in gated["404"]["description"] and "503" in gated


@pytest.mark.parametrize("lane", ["", "nightly"])
@pytest.mark.parametrize(
    ("empty", "address", "refused"),
    [
        ("GE_API_REFINEMENT_SERVICE_URL", "", 404),
        ("GE_API_REFINEMENT_CLAIM_PRIVATE_KEY", "https://refinement.test", 503),
    ],
)
async def test_database_routes_work_without_refinement_service(
    world, lane, empty, address, refused
):
    """An owner manages either scope while refinement's own routes answer what the
    runbook's row for the empty setting says."""
    config = ApiSettings(
        _env_file=None,  # type: ignore[call-arg]
        refinement_service_url=address,
        refinement_claim_private_key=None,
    )
    served = create_app()
    served.state.refinement_service = RefinementService(config)
    served.dependency_overrides |= {
        deps.get_current_user: lambda: Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        deps.get_session: lambda: world.store,
        deps.get_services: lambda: SimpleNamespace(secrets=world.vault),
        deps.get_api_config: lambda: config,
    }
    path = f"/refinement/workflows/{WORKFLOW}/database"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=served), base_url="http://test"
    ) as client:
        assert (await client.get(path)).status_code == 200
        saved = await client.put(
            path, params={"lane": lane}, json=PUBLIC | {"password": PASSWORD}
        )
        assert saved.status_code == 200, saved.text
        assert (await client.get(path)).json()["connections"][0]["lane"] == lane
        served.dependency_overrides[deps.get_current_user] = lambda: Principal(
            user_id="sharee", role=Role.CONTRIBUTOR
        )
        assert (await client.get(path)).json() == {"is_set": True, "connections": None}
        assert (
            await client.put(path, json=PUBLIC | {"password": PASSWORD})
        ).status_code == 404
        assert (await client.delete(path)).status_code == 404
        served.dependency_overrides[deps.get_current_user] = lambda: Principal(
            user_id=OWNER, role=Role.CONTRIBUTOR
        )
        assert (await client.delete(path, params={"lane": lane})).status_code == 204
        neighbour = await client.get(f"/refinement/workflows/{WORKFLOW}")
        assert neighbour.status_code == refused
        row = next(
            line
            for line in RUNBOOK.read_text().splitlines()
            if line.startswith(f"| `{empty}` |")
        )
        assert f"answer {neighbour.status_code}" in row
        assert "`/refinement/workflows/{id}/database` remains available" in row
        served.dependency_overrides[deps.get_current_user] = lambda: Principal(
            user_id=STRANGER, role=Role.CONTRIBUTOR
        )
        assert (await client.get(path)).status_code == 404
        assert (
            await client.put(path, json=PUBLIC | {"password": PASSWORD})
        ).status_code == 404
        assert (await client.delete(path)).status_code == 404


# --- The job's side ---------------------------------------------------------------


async def test_a_job_gets_no_database_that_another_workflow_saved(world):
    """The owner's other workflow has one, for the same lane name too; the job is told
    there is none, and no password is read."""
    await world.keep(SECOND_WORKFLOW)
    await world.keep(SECOND_WORKFLOW, LANE)
    await world.admit()

    answer = await world.ask()

    assert _code(answer) == (404, "no_database")
    assert world.vault.read == []


@pytest.mark.parametrize(
    ("lanes", "used"),
    [(("", LANE, "zebra"), LANE), (("", "zebra"), ""), (("zebra",), None)],
    ids=["the run's lane has its own", "only the workflow has one", "neither"],
)
async def test_the_runs_lane_decides_which_connection(world, lanes, used):
    """Its own first, then the workflow's, and never another lane's. The round's lane
    holds the round's settings and says nothing about the rows."""
    for lane in lanes:
        await world.keep(lane=lane, database=f"of-{lane}")
    await world.admit(lane="zebra")

    answer = await world.ask()

    if used is None:
        assert _code(answer) == (404, "no_database")
        return
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    assert answer.json() == {
        "host": PUBLIC["host"],
        "port": 5432,
        "database": f"of-{used}",
        "login": PUBLIC["login"],
        "password": f"{PASSWORD} {WORKFLOW.int} {used}",
        "ca_certificate": None,
        "tailscale_key": None,
    }


async def test_a_private_database_comes_with_its_key(world):
    """The job joins the owner's network itself."""
    await world.network()
    await world.keep(host=PRIVATE["host"], tailnet_id=NETWORK)
    await world.admit()

    assert (await world.ask()).json()["tailscale_key"] == NETWORK_KEY


@pytest.mark.parametrize(("lane", "used"), [(LANE, LANE), ("quiet", ""), ("", "")])
async def test_a_job_without_a_run_gets_what_its_rounds_lane_uses(world, lane, used):
    """A build reads no run, and a round of the whole workflow has no lane either."""
    for saved in ("", LANE):
        await world.keep(lane=saved, database=f"of-{saved}")
    await world.admit(run=None, lane=lane)

    answer = await world.ask()

    assert answer.status_code == 200, answer.text
    assert answer.json()["database"] == f"of-{used}"


async def test_only_the_running_job_itself_gets_the_password(world):
    """The service's own account holds every job's key hash and still gets nothing."""
    await world.keep()
    await world.admit()

    assert (await world.ask(account=SERVICE)).status_code == 403
    wrong = await world.ask(key=OTHER_KEY)
    assert wrong.status_code == 404
    ended = await world.app.call(f"/{FIRST}/finish", key=KEY)
    assert ended.status_code == 204
    assert _code(await world.ask()) == (409, "job_ended")
    _delete_workflow(world.store)
    assert world.vault.read == []


@pytest.mark.parametrize("change", ["removed", "replaced", "ended", "key removed"])
async def test_what_changed_while_the_vault_answered_is_not_given_out(world, change):
    """The second look decides, and the password read before it stays here."""
    await world.network()
    row = await world.keep(host=PRIVATE["host"], tailnet_id=NETWORK)
    await world.admit()

    def meanwhile() -> None:
        """What the owner or the service commits."""
        if change == "removed":
            world.store.rows.remove(row)
        elif change == "replaced":
            row.host = "other.tail1234.ts.net"
        elif change == "ended":
            (job,) = world.store.of(RefinementJob)
            job.ended_at = NOW
        else:
            (network,) = world.store.of(UserTailnet)
            network.revoked_at = NOW

    world.vault.meanwhile = lambda: meanwhile() if len(world.vault.read) == 2 else None

    answer = await world.ask()

    assert answer.status_code in (404, 409)
    assert PASSWORD not in answer.text
    assert NETWORK_KEY not in answer.text


async def test_no_connection_is_held_while_the_vault_answers_a_job(world):
    """One slow vault must not use up the app's few database connections."""
    await world.network()
    await world.keep(host=PRIVATE["host"], tailnet_id=NETWORK)
    await world.admit()

    assert (await world.ask()).status_code == 200

    assert world.vault.held == [False, False]


# --- The owner's side -------------------------------------------------------------


def _source(row: WorkflowDatabase) -> dict[str, str]:
    """The exact selection a page submits from its list."""
    return {
        "source_workflow_id": str(row.workflow_id),
        "source_lane": row.lane,
        "source_saved_at": row.saved_at.isoformat(),
    }


async def test_copy_in_opposite_directions_can_acquire_both_folders(world):
    """Two requests for the same pair must not each wait for the other's lock."""
    left = await world.keep(WORKFLOW)
    right = await world.keep(SECOND_WORKFLOW)
    locks = {row.workflow_id: asyncio.Lock() for row in (left, right)}
    started = {key: asyncio.Event() for key in locks}

    async def acquire(source, target):
        """Keep each transaction's locks until it has checked both workflows."""
        async with AsyncExitStack() as transaction:

            class Contender(Rows):
                """Make the first lock attempts overlap, as in two open tabs."""

                async def scalar(self, statement):
                    """Hold each locked folder while the other request competes."""
                    row = await super().scalar(statement)
                    if (
                        isinstance(row, TraceFolder)
                        and statement._for_update_arg is not None
                    ):
                        started[target.workflow_id].set()
                        await transaction.enter_async_context(locks[row.folder_id])
                        await started[source.workflow_id].wait()
                    return row

            selected = await workflow_databases._lock_databases(
                Contender(*world.store.rows),
                Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
                target.workflow_id,
                "",
                workflow_databases.WorkflowDatabaseCopy.model_validate(_source(source)),
            )

            assert all(lock.locked() for lock in locks.values())
            return selected

    copies = [
        asyncio.create_task(acquire(a, b)) for a, b in ((left, right), (right, left))
    ]
    try:
        done, pending = await asyncio.wait(copies, timeout=0.5)
        assert not pending, "opposite copies deadlocked"
        assert all(task.result() is not None for task in done)
    finally:
        for task in copies:
            task.cancel()
        await asyncio.gather(*copies, return_exceptions=True)


@pytest.mark.parametrize("change", ["added", "replaced", "removed"])
async def test_copy_preserves_a_concurrent_destination_change(world, change):
    """A save or removal during verification wins over the earlier copy."""
    source = await world.keep(SECOND_WORKFLOW)
    before = None if change == "added" else await world.keep(lane="mac")
    newer = None
    if change != "removed":
        newer = await world.keep(lane="mac", database="newer")
        newer.saved_at += timedelta(seconds=1)
        world.store.rows.remove(newer)

    def edit_destination():
        """Another tab finishes its edit while the copy checks the login."""
        if before is not None:
            world.store.rows.remove(before)
        if newer is not None:
            world.store.rows.append(newer)

    world.meanwhile = edit_destination
    answer = await asyncio.wait_for(
        world.page("POST", "?lane=mac", **_source(source)), 1
    )
    assert answer.status_code == 409
    assert "destination changed" in answer.json()["detail"]
    assert world.saved() == ([source] if newer is None else [source, newer])
    if newer is not None:
        assert newer.database == "newer"
    assert not world.discarded() and not world.told


async def test_copy_keeps_an_independent_verified_connection(world):
    """Removing the original leaves the destination and its job a working password."""
    bundle = Path(certifi.where()).read_text()
    ca = bundle[bundle.index("-----BEGIN") :].split("-----END CERTIFICATE-----")[0]
    ca += "-----END CERTIFICATE-----\n"
    source = await world.keep(SECOND_WORKFLOW, "nightly", ca_certificate=ca, port=6432)
    old = (await world.keep(database="old")).secret_ref
    answer = await world.page("POST", **_source(source))
    assert answer.status_code == 200, answer.text
    assert answer.json()["lane"] == ""
    assert "password" not in answer.json() and "secret_ref" not in answer.json()
    assert world.told == [WORKFLOW] and world.discarded() == [old]
    assert world.vault.held == world.held == [False]
    (way,) = world.tries
    assert (way["sslmode"], way["authorities"], way["port"]) == (
        "verify-full",
        ca,
        "6432",
    )
    password = f"{PASSWORD} {SECOND_WORKFLOW.int} nightly"
    assert way["password"] == password
    target = next(row for row in world.saved() if row.workflow_id == WORKFLOW)
    assert target.secret_ref not in (old, source.secret_ref)
    assert (
        await world.page("DELETE", "?lane=nightly", workflow_id=SECOND_WORKFLOW)
    ).status_code == 204
    assert world.discarded() == [old, source.secret_ref]
    await world.vault.delete(source.secret_ref)
    await world.admit()
    job = (await world.ask()).json()
    assert (job["database"], job["password"], job["ca_certificate"]) == (
        "evals",
        password,
        ca,
    )


@pytest.mark.parametrize("password", ["", PASSWORD])
async def test_copy_to_a_lane_keeps_the_tailnet_and_auth_mode(world, helper, password):
    """The workflow default can be copied to its lane with or without a password."""
    await world.network()
    helper("ready")
    assert (await world.page("PUT", **PRIVATE, password=password)).status_code == 200
    (source,) = world.saved()
    answer = await world.page("POST", "?lane=nightly", **_source(source))
    await _left()
    assert answer.status_code == 200, answer.text
    assert NETWORK_KEY not in answer.text and PASSWORD not in answer.text
    (target,) = [db for db in world.saved() if db.lane == "nightly"]
    assert target.tailnet_id == NETWORK and source.secret_ref != target.secret_ref
    assert await world.vault.get(target.secret_ref) == password
    assert len(world.tries) == 2
    assert world.tries[-1]["password"] == (password or None)
    assert world.tries[-1].get("require_auth") == (None if password else "none")


@pytest.mark.parametrize("side", [WORKFLOW, SECOND_WORKFLOW])
@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
async def test_copy_requires_ownership_on_both_sides(world, side, role):
    """Neither a share nor administrator rights allow copying in either direction."""
    row = await world.keep(SECOND_WORKFLOW)
    folder = next(f for f in world.store.of(TraceFolder) if f.folder_id == side)
    folder.owner_id = STRANGER
    world.store.rows.append(TraceFolderShare(folder_id=side, user_id=OWNER))
    answer = await world.page("POST", role=role, **_source(row))
    assert (answer.status_code, answer.json()) == (
        404,
        {"detail": "Workflow not found"},
    )
    assert not world.vault.read and not world.tries and world.saved() == [row]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("api key", 403),
        ("host", 422),
        ("password", 422),
        ("missing lane", 422),
        ("self", 422),
        ("inherited", 404),
        ("stale", 409),
        ("lost password", 409),
    ],
)
async def test_copy_refuses_before_login(world, change, status):
    """Only an intact, current selection in a browser session reaches the server."""
    row = await world.keep(WORKFLOW if change == "self" else SECOND_WORKFLOW)
    body = _source(row)
    if change == "inherited":
        body["source_lane"] = "nightly"
    elif change == "stale":
        body["source_saved_at"] = "2020-01-01T00:00:00Z"
    elif change == "missing lane":
        del body["source_lane"]
    elif change == "lost password":
        await world.vault.delete(row.secret_ref)
    elif change in {"host", "password"}:
        body[change] = PASSWORD
    answer = await world.page("POST", api_key=change == "api key", **body)
    assert answer.status_code == status, answer.text
    assert PASSWORD not in answer.text and row.secret_ref not in answer.text
    assert not world.tries and world.saved() == [row]
    if change != "lost password":
        assert not world.vault.read


@pytest.mark.parametrize("source", [True, False])
@pytest.mark.parametrize("during", [True, False])
async def test_copy_checks_both_lane_removals_before_and_after_login(
    world, source, during
):
    """An open removal blocks the read or the write, even after a successful probe."""
    from ge_api.db.tables import DataRemoval

    row = await world.keep(SECOND_WORKFLOW, "from")
    removal = DataRemoval(
        removal_id=UUID(int=98),
        scope="lane",
        owner_id=OWNER,
        workflow_id=SECOND_WORKFLOW if source else WORKFLOW,
        lane="from" if source else "to",
        remove_at=NOW,
        attempts=0,
        created_at=NOW,
    )
    if during:
        world.meanwhile = lambda: world.store.rows.append(removal)
    else:
        world.store.rows.append(removal)
    answer = await asyncio.wait_for(world.page("POST", "?lane=to", **_source(row)), 1)
    assert answer.status_code == 409 and "lane is being deleted" in answer.text
    assert bool(world.tries) is during and world.saved() == [row]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("password", 409),
        ("host", 409),
        ("removed", 409),
        ("source owner", 404),
        ("target owner", 404),
        ("login", 422),
    ],
)
async def test_copy_rechecks_after_external_access(world, change, status):
    """A stale connection or failed probe leaves the current target untouched."""
    row = await world.keep(SECOND_WORKFLOW)
    target = await world.keep(database="before")
    old = target.secret_ref
    if change == "password":
        new = await world.vault.put("replacement")
        world.vault.meanwhile = lambda: setattr(row, "secret_ref", new)
    elif change == "host":
        world.meanwhile = lambda: setattr(row, "host", "other.example.com")
    elif change == "removed":
        world.meanwhile = lambda: world.store.rows.remove(row)
    elif change == "login":
        world.fails = WRONG_LOGIN
    else:
        side = SECOND_WORKFLOW if change == "source owner" else WORKFLOW
        folder = next(f for f in world.store.of(TraceFolder) if f.folder_id == side)
        world.meanwhile = lambda: setattr(folder, "owner_id", STRANGER)
    answer = await asyncio.wait_for(world.page("POST", **_source(row)), 1)
    assert answer.status_code == status, answer.text
    assert PASSWORD not in answer.text and "FATAL" not in answer.text
    assert target.secret_ref == old and target.database == "before"
    assert not world.discarded() and not world.told


async def test_copy_rechecks_the_network_key(world, helper):
    """A rotated key cannot authorize a save verified with its predecessor."""
    await world.network()
    helper("ready")
    row = await world.keep(SECOND_WORKFLOW, host=PRIVATE["host"], tailnet_id=NETWORK)
    (network,) = world.store.of(UserTailnet)
    new = await world.vault.put("rotated")
    world.meanwhile = lambda: setattr(network, "secret_ref", new)
    answer = await asyncio.wait_for(world.page("POST", **_source(row)), 1)
    await _left()
    assert answer.status_code == 422 and "Tailscale key was changed" in answer.text
    assert world.saved() == [row] and not world.told


async def test_a_saved_connection_reads_back_without_its_password(world):
    """Every field survives a reload but the password, which only a job is given."""
    saved = await world.save()
    lane = await world.save("nightly", port=6432)

    assert (saved.status_code, lane.status_code) == (200, 200), saved.text
    read = await world.page("GET")
    kept = PUBLIC | {"tailnet_id": None, "ca_certificate": None}
    whole, own = read.json()["connections"]
    assert whole.pop("saved_at") and own.pop("saved_at")
    assert whole == kept | {"lane": "", "port": 5432}
    assert own == kept | {"lane": "nightly", "port": 6432}
    for answer in (saved, lane, read):
        assert PASSWORD not in answer.text
    assert [await world.vault.get(row.secret_ref) for row in world.saved()] == [
        PASSWORD
    ] * 2
    assert world.told == [WORKFLOW, WORKFLOW]


async def test_a_public_server_requires_a_password_even_on_change(world):
    """Omission cannot reuse the previous password or try a public login without one."""
    previous = await world.keep()

    answer = await world.page("PUT", **PUBLIC)

    assert answer.status_code == 422
    assert (world.asked, world.tries, world.discarded()) == ([], [], [])
    assert world.saved() == [previous]


async def test_others_learn_only_that_there_is_a_database(world):
    """A sharee sees a yes; a stranger sees no workflow; neither may change it."""
    await world.keep()

    shared = await world.page("GET", who="sharee")
    assert shared.json() == {"is_set": True, "connections": None}
    assert (await world.page("GET", who=STRANGER)).status_code == 404
    for who in ("sharee", STRANGER):
        body = PUBLIC | {"password": PASSWORD}
        assert (await world.page("PUT", who=who, **body)).status_code == 404
        assert (await world.page("DELETE", who=who)).status_code == 404
    assert (world.tries, len(world.saved())) == ([], 1)


async def test_a_replaced_connection_gives_up_its_old_password(world):
    """Its row stays one row, dated now, and names the new secret."""
    earlier = await world.keep()
    old, earlier.saved_at = earlier.secret_ref, NOW.replace(year=2025)
    other = await world.keep(lane="nightly")

    assert (await world.save(database="new")).status_code == 200

    assert world.saved() == [earlier, other]
    assert (earlier.database, earlier.saved_at) == ("new", NOW)
    assert await world.vault.get(earlier.secret_ref) == PASSWORD
    assert world.discarded() == [old]


async def test_a_removed_connection_gives_up_its_password(world):
    """Only the lane asked for goes; asking again changes nothing."""
    whole, lane = await world.keep(), await world.keep(lane="nightly")

    for _ in range(2):
        assert (await world.page("DELETE", "?lane=nightly")).status_code == 204

    assert world.saved() == [whole]
    assert world.discarded() == [lane.secret_ref]
    assert world.told == [WORKFLOW]


@pytest.mark.parametrize(
    "changed",
    [
        {"host": "db.example.com,evil.example.com"},
        {"host": "/tmp/socket"},
        {"host": "192.0.2.7"},
        {"host": "localhost"},
        {"host": LONGEST.replace("d.com", "dd.com")},
        {"port": 0},
        {"port": "5432/../elsewhere"},
        {"password": ""},
        {"password": "a\x00b"},
        {"host": "box.tail1234.ts.net"},
        {"tailnet_id": str(NETWORK)},
        {"ca_certificate": "made-up"},
        {"ca_certificate": Path(certifi.where()).read_text() + BROKEN},
        PRIVATE | {"ca_certificate": Path(certifi.where()).read_text()[:6000]},
        {"sslmode": "disable"},
    ],
    ids=[
        "two hosts",
        "a folder",
        "an address",
        "a local name",
        "a longer name than DNS has",
        "no port",
        "a path as the port",
        "no password",
        "NUL in the password",
        "a Tailscale name without its key",
        "a key for a public name",
        "no certificate in the CA",
        "a broken certificate after good ones",
        "a CA for a Tailscale name",
        "an unknown field",
    ],
)
async def test_a_connection_that_reads_two_ways_is_refused_untried(world, changed):
    """libpq would take a list of hosts or a folder; a private name needs its key. The
    refusal doesn't repeat the password."""
    answer = await world.save(**changed)

    assert answer.status_code == 422
    assert PASSWORD not in answer.text
    assert (world.asked, world.tries, world.saved()) == ([], [], [])


async def _refusal(world: World, fails: Exception, **changed: Any) -> str:
    """The sentence a save answers with when the server *fails* it so."""
    world.fails = fails
    answer = await world.save(**changed)
    assert answer.status_code == 422, answer.text
    assert world.saved() == []
    sentence: str = answer.json()["detail"]
    for private in (PASSWORD, "reader", "192.0.2.7", "5432", "db.example"):
        assert private not in sentence
    return sentence


async def test_a_closed_a_silent_and_a_foreign_port_read_the_same(world):
    """The words don't tell which of the three it was."""
    said = {await _refusal(world, end) for end in (CLOSED, SILENT, NOT_POSTGRES)}

    assert said == {workflow_databases.NO_ANSWER}


async def test_a_server_whose_tls_does_not_do_says_which_part_to_fix(world):
    """None, a certificate that doesn't fit, and one version that is too old."""
    assert await _refusal(world, PLAIN) == workflow_databases.NO_TLS
    for end in (WRONG_NAME, NAMELESS, UNKNOWN_CA):
        assert await _refusal(world, end) == workflow_databases.WRONG_CERTIFICATE
    assert "TLS 1.2" in await _refusal(world, OLD_TLS)


async def test_a_server_that_wants_no_password_is_not_called_silent(world):
    """The driver gives up before the server refuses, so it reads like no answer."""
    for end in (KERBEROS, OAUTH):
        assert "takes a password for this login" in await _refusal(world, end)


@pytest.mark.parametrize(("words", "cause"), REFUSED.values(), ids=REFUSED)
async def test_a_login_the_server_refused_is_told_its_cause(world, words, cause):
    """The driver doesn't say which cause it was, and the server may write any language,
    so the one sentence names them all: no right part is called wrong."""
    said = await _refusal(world, psycopg.OperationalError(AT + words))

    assert said.startswith("The server refused this login.")
    assert cause in said


async def test_no_traceback_carries_the_drivers_words(world):
    """They name the address and the login, and an unexpected error is logged whole."""
    world.fails = WRONG_LOGIN
    body = workflow_databases.WorkflowDatabaseWrite.model_validate(
        PUBLIC | {"password": PASSWORD}
    )

    with pytest.raises(workflow_databases.DatabaseRefused) as refused:
        await workflow_databases._try(body, None)

    logged = "".join(traceback.format_exception(refused.value))
    assert "192.0.2.7" not in logged
    assert "password authentication failed" not in logged


@pytest.mark.parametrize(
    "addresses",
    [
        (),
        ("10.0.0.4",),
        ("192.0.2.7", "127.0.0.1"),
        ("192.0.2.7", "169.254.169.254"),
        ("64:ff9b::a00:4",),
        ("::10.0.0.4",),
        ("fec0::1",),
    ],
    ids=str,
)
async def test_a_name_that_leads_inside_is_refused_untried(world, addresses):
    """One private answer among public ones is enough, and so is 10.0.0.4 written as
    the address a NAT64 gateway turns into it."""
    world.addresses = addresses

    answer = await world.save()

    said = answer.json()["detail"]
    assert "lead to public addresses only" in said
    assert "could not be looked up. Check the name." in said
    assert (world.tries, world.saved()) == ([], [])


async def test_a_public_server_is_reached_only_at_the_addresses_checked(world):
    """The name is looked up once, so no second answer can lead inside; the certificate
    must still fit the name, and one of the app's connections is not held."""
    world.addresses = ("192.0.2.7", "192.0.2.8")

    assert (await world.save(port=6432)).status_code == 200

    (way,) = world.tries
    assert world.asked == ["db.example.com"]
    assert way["host"] == "db.example.com,db.example.com"
    assert way["hostaddr"] == "192.0.2.7,192.0.2.8"
    assert way["port"] == "6432,6432"
    assert (way["sslmode"], way["gssencmode"]) == ("verify-full", "disable")
    assert way["authorities"] == Path(certifi.where()).read_text()
    assert world.held == [False]


async def test_a_servers_own_ca_replaces_the_public_ones(world, tmp_path):
    """Only the certificates in what was pasted are kept, and the file is gone after."""
    bundle = Path(certifi.where()).read_text()
    own = bundle[bundle.index("-----BEGIN") :].split("-----END CERTIFICATE-----")[0]
    own += "-----END CERTIFICATE-----"

    answer = await world.save(ca_certificate=f"my notes\n{own}\nmore notes")

    assert answer.status_code == 200, answer.text
    assert world.tries[0]["authorities"] == own + "\n"
    assert world.saved()[0].ca_certificate == own + "\n"
    assert list((tmp_path / "data").iterdir()) == []


async def test_the_longest_name_dns_has_is_taken(world):
    """Its 253 characters are DNS's own limit and leave no real name out."""
    assert len(LONGEST) == 253

    assert (await world.save(host=LONGEST)).status_code == 200

    assert world.asked == [LONGEST]


async def test_a_certificate_cut_off_before_its_end_takes_no_other_with_it(world):
    """A block ends before the next one begins. Were it to run on, a paste of beginnings
    alone would be read again from each of them."""
    bundle = Path(certifi.where()).read_text()
    whole = bundle[bundle.index("-----BEGIN") :].split("-----END CERTIFICATE-----")[0]
    whole += "-----END CERTIFICATE-----"

    answer = await world.save(ca_certificate=f"{whole[:200]}\n{whole}\n")

    assert answer.status_code == 200, answer.text
    assert world.saved()[0].ca_certificate == whole + "\n"


@pytest.mark.parametrize(
    ("change", "status", "words"),
    [
        ("workflow deleted", 404, "Workflow not found"),
        ("key replaced", 422, "key was changed or removed meanwhile"),
    ],
)
async def test_what_changed_while_the_server_answered_is_not_saved(
    world, helper, change, status, words
):
    """The workflow and the key are looked at again before the password is kept."""
    ref = await world.network()
    helper("ready")

    def meanwhile() -> None:
        """What the owner commits in another window."""
        if change == "workflow deleted":
            _delete_workflow(world.store)
        else:
            (network,) = world.store.of(UserTailnet)
            network.secret_ref = "file:newer"

    world.meanwhile = meanwhile

    answer = await world.save(**PRIVATE)

    assert answer.status_code == status
    assert words in answer.json()["detail"]
    assert world.saved() == []
    assert [held async for held in world.vault.iter_refs()] == [ref]


# --- Over Tailscale ---------------------------------------------------------------


@pytest.fixture
def helper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    """Put a `ge-tailnet` on the path that says one word, as the built one does, and
    writes down what it was given; it leaves when its input closes."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))

    def says(word: str) -> Path:
        """Install it; where it writes its arguments and environment, then its input."""
        given = tmp_path / "given"
        script = folder / "ge-tailnet"
        script.write_text(
            "#!/bin/sh\nread -r line\n"
            f'{{ echo "$*"; export -p; echo; echo "$line"; }} > \'{given}\'\n'
            f"echo {word}\n[ '{word}' = ready ] && while read -r _; do :; done\n"
        )
        script.chmod(0o755)
        return given

    yield says


async def _left() -> None:
    """Wait until every helper has left and its folder is gone."""
    async with asyncio.timeout(2):
        await asyncio.gather(*tailnets._reapers)


async def test_a_private_server_is_reached_over_the_owners_network(
    world, helper, tmp_path
):
    """The key goes to the helper on its input and nowhere else; the client finds the
    server in the helper's folder, and both are gone afterwards."""
    await world.network()
    given = helper("ready")

    answer = await world.save(**PRIVATE)

    assert answer.status_code == 200, answer.text
    around, asked = given.read_text().split("\n\n")
    assert NETWORK_KEY not in around
    told = json.loads(asked)
    assert (told["Key"], told["Host"]) == (NETWORK_KEY, PRIVATE["host"])
    (way,) = world.tries
    assert way["leads_to"] == "peer"
    assert (world.held, world.vault.held) == ([False], [False])
    assert world.asked == []
    await _left()
    assert not os.path.exists(way["host"])
    (row,) = world.saved()
    assert (row.host, row.tailnet_id) == (PRIVATE["host"], NETWORK)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [({}, ""), ({"password": ""}, ""), ({"password": PASSWORD}, PASSWORD)],
    ids=["omitted", "empty", "supplied"],
)
async def test_a_tailnet_login_replaces_the_password_for_the_job(
    world, helper, fields, expected
):
    """A new trial and its job use the submitted password or no password at all."""
    await world.network()
    old = (await world.keep()).secret_ref
    helper("ready")

    answer = await world.page("PUT", **PRIVATE, **fields)
    await _left()

    assert answer.status_code == 200, answer.text
    assert "password" not in answer.json()
    (way,) = world.tries
    assert way["leads_to"] == "peer"
    assert way["password"] == (expected or None)
    assert way.get("require_auth") == (None if expected else "none")
    assert world.discarded() == [old]
    (saved,) = world.saved()
    assert saved.secret_ref != old
    assert await world.vault.get(saved.secret_ref) == expected
    await world.admit()
    job = await world.ask()
    assert job.status_code == 200, job.text
    assert job.json()["password"] == expected
    assert job.json()["tailscale_key"] == NETWORK_KEY


async def test_each_way_a_private_server_is_missed_is_told_apart(world, helper):
    """A key that opens no network and a machine it doesn't show need different fixes; a
    helper that says neither, and a machine that is silent, read like any silence."""
    await world.network()
    said = {}
    for word in ("join", "peer", "''"):
        helper(word)
        said[word] = (await world.save(**PRIVATE)).json()["detail"]
    assert world.tries == []
    for cause in ("expired", "revoked", "one use only", "approval", "try again later"):
        assert cause in said["join"]
    for cause in ("Check the name", "has joined the network", "may reach it"):
        assert cause in said["peer"]
    assert said["''"] == workflow_databases.NO_ANSWER

    helper("ready")
    assert await _refusal(world, CLOSED, **PRIVATE) == workflow_databases.NO_ANSWER
    too_long = await _refusal(world, LONG_FOLDER, **PRIVATE)
    assert too_long == workflow_databases.FOLDER_TOO_LONG
    await _left()


async def test_someone_elses_key_is_no_key(world, helper):
    """The key is looked for among the caller's own; the helper is not started."""
    await world.network(user=STRANGER)
    given = helper("ready")

    answer = await world.save(**PRIVATE)

    assert answer.json()["detail"] == workflow_databases.KEY_MISSING
    assert not given.exists()
    assert (world.vault.read, world.saved()) == ([], [])


async def test_a_key_a_database_needs_is_not_removed(world):
    """The refusal names the workflows, so their owner knows where to go; a key that no
    connection names can go."""
    await world.network()
    await world.network(OTHER_NETWORK)
    await world.keep(SECOND_WORKFLOW, host=PRIVATE["host"], tailnet_id=NETWORK)

    kept = await world.page("DELETE", f"/settings/tailnets/{NETWORK}")
    gone = await world.page("DELETE", f"/settings/tailnets/{OTHER_NETWORK}")

    assert kept.status_code == 409
    assert kept.json()["detail"].endswith("in these workflows first: b")
    assert gone.status_code == 204
    listed = await world.page("GET", "/settings/tailnets")
    assert [row["tailnet_id"] for row in listed.json()] == [str(NETWORK)]
    assert listed.json()[0]["saved_at"] == NOW.isoformat().replace("+00:00", "Z")


def test_a_password_shows_in_no_repr() -> None:
    """A log line that prints either object prints no secret."""
    job = workflow_databases.JobDatabase(
        **PUBLIC,
        port=5432,
        password=PASSWORD,
        ca_certificate=None,
        tailscale_key=NETWORK_KEY,
    )
    body = workflow_databases.WorkflowDatabaseWrite.model_validate(
        PUBLIC | {"password": PASSWORD}
    )

    assert isinstance(body.password, SecretStr)
    for shown in (repr(job), str(job), repr(body)):
        assert PASSWORD not in shown
        assert NETWORK_KEY not in shown


async def test_saving_database_for_deleting_lane_returns_409_before_connecting(
    world, monkeypatch
) -> None:
    """Open lane removal blocks lane database saves before touching Postgres."""
    from ge_api.db.tables import DataRemoval
    from ge_api.services.data_removals import LANE_DELETING

    called = False

    async def fail_try(*_args, **_kwargs) -> None:
        """Fail if connection probing runs for a deleting lane."""
        nonlocal called
        called = True

    monkeypatch.setattr(workflow_databases, "_try", fail_try)
    world.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=98),
            scope="lane",
            owner_id=OWNER,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    answer = await world.save(lane="mac", **PUBLIC)
    assert (answer.status_code, answer.json(), called) == (
        409,
        {"detail": LANE_DELETING},
        False,
    )


async def test_list_owned_workflow_databases_isolates_owner_and_omits_secrets(
    world,
) -> None:
    """GET /refinement/databases lists only owned workflow connections while off,
    omits secrets, isolates admins, and resolves only active owned Tailscale labels."""
    revoked_network = UUID(int=73)
    stranger_workflow = UUID(int=903)
    deleted_workflow = UUID(int=904)
    app_workflow = UUID(int=905)

    await world.network(NETWORK, user=OWNER)
    revoked_ref = await world.vault.put(NETWORK_KEY)
    world.store.rows.extend(
        [
            UserTailnet(
                tailnet_id=revoked_network,
                user_id=OWNER,
                label="old-mac",
                secret_ref=revoked_ref,
                saved_at=NOW,
                revoked_at=NOW,
            ),
            TraceFolder(
                folder_id=stranger_workflow, owner_id=STRANGER, name="stranger-wf"
            ),
            TraceFolderShare(folder_id=stranger_workflow, user_id=OWNER),
            TraceFolder(
                folder_id=deleted_workflow,
                owner_id=None,
                former_owner_id=OWNER,
                name="deleted-wf",
            ),
            TraceFolder(
                folder_id=app_workflow,
                owner_id=None,
                keeps_refinement=True,
                name="app-wf",
            ),
        ]
    )
    await world.network(OTHER_NETWORK, user=STRANGER)

    # Save out of order to prove ordering by (workflow_name, workflow_id, lane).
    await world.keep(WORKFLOW, lane="mac", host=PRIVATE["host"], tailnet_id=NETWORK)
    await world.keep(
        SECOND_WORKFLOW, lane="", host="b.tail1234.ts.net", tailnet_id=revoked_network
    )
    await world.keep(WORKFLOW, lane="", host="db.example.com")
    await world.keep(
        stranger_workflow,
        lane="",
        host="other.tail1234.ts.net",
        tailnet_id=OTHER_NETWORK,
    )
    await world.keep(deleted_workflow, lane="", host="gone.example.com")
    await world.keep(app_workflow, lane="", host="app.example.com")

    async def get_all(who: str, role: Role = Role.CONTRIBUTOR) -> httpx.Response:
        """Call GET /refinement/databases with refinement unconfigured."""
        served = FastAPI()
        served.include_router(refinement.app_owned_router)
        config = ApiSettings(_env_file=None, refinement_service_url="")  # type: ignore[call-arg]
        served.dependency_overrides |= {
            deps.get_current_user: lambda: Principal(user_id=who, role=role),
            deps.get_session: lambda: world.store,
            deps.get_api_config: lambda: config,
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=served), base_url="http://test"
        ) as client:
            return await client.get("/refinement/databases")

    owner_resp = await get_all(OWNER)
    assert owner_resp.status_code == 200
    owner_rows = owner_resp.json()
    assert [
        (r["workflow_id"], r["workflow_name"], r["lane"], r["host"], r["tailnet_label"])
        for r in owner_rows
    ] == [
        (str(WORKFLOW), "a", "", "db.example.com", None),
        (str(WORKFLOW), "a", "mac", PRIVATE["host"], "lab"),
        (str(SECOND_WORKFLOW), "b", "", "b.tail1234.ts.net", None),
    ]
    for row in owner_rows:
        assert "password" not in row
        assert "secret_ref" not in row
        assert PASSWORD not in json.dumps(row)

    # Admin calling GET /refinement/databases sees only their own workflows.
    admin_resp = await get_all(STRANGER, role=Role.ADMIN)
    assert admin_resp.status_code == 200
    assert [
        (r["workflow_id"], r["workflow_name"], r["lane"], r["tailnet_label"])
        for r in admin_resp.json()
    ] == [(str(stranger_workflow), "stranger-wf", "", "lab")]

    # Account with no owned databases receives an empty list.
    empty_resp = await get_all("nobody-user")
    assert (empty_resp.status_code, empty_resp.json()) == (200, [])
