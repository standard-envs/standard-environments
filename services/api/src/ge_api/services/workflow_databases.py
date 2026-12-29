"""The team database a workflow's owner saves, tried once before it is kept, and handed
to the workflow's running jobs that ask for it (ADR-0092)."""

from __future__ import annotations

import re
import ssl
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from math import isqrt
from typing import Annotated
from uuid import UUID

import certifi
import psycopg
import sqlalchemy as sa
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    model_validator,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceFolder, TraceRun, WorkflowDatabase
from ge_api.db.tables.credentials import UserTailnet
from ge_api.services.credentials import lock_secret_registry
from ge_api.services.data_removals import LANE_DELETING, has_open_lane_removal
from ge_api.services.gateway_cleanup import discard_secret
from ge_api.services.live_changes import notify_trace_folder
from ge_api.services.refinement_jobs import working_job
from ge_api.services.refinement_roles import RefinementRefused, Text
from ge_api.services.tailnets import (
    TailnetUnreached,
    check_tailnet,
    peer_database,
    tailnet_ref,
)
from ge_api.services.trace_ingest import clean_lane
from ge_api.services.traces import (
    TraceNotFound,
    readable_workflow_owners,
    require_owned_folder,
)
from ge_core.adapters.direct_openrouter_gateway import SystemResolver
from ge_core.config import get_settings
from ge_core.models.self_hosted import address_is_public
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretNotFound, SecretStore

#: How long one address may take to answer; `connect_timeout` counts whole seconds.
_ANSWER_SECONDS = 5
#: The table's `host_is_one_name` CHECK.
_ONE_NAME = re.compile(
    r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])?", re.ASCII
)
#: DNS's own limit, not ours: 255 octets as sent (RFC 1035, 2.3.4), so 253 characters.
_NAME_LENGTH = 253
#: A block stops at the next BEGIN, or a text of BEGINs would be read again from each.
_CERTIFICATE = re.compile(
    r"-----BEGIN CERTIFICATE-----(?:(?!-----BEGIN ).)+?-----END CERTIFICATE-----",
    re.DOTALL,
)
#: How libpq writes a server's own error: its severity, in the server's language, then
#: a colon and two spaces. The driver gives no SQLSTATE for a login that failed.
_REFUSED = re.compile(r" failed: [^\n:]+:  ")

NOT_PUBLIC = (
    "This name has to lead to public addresses only, and it doesn't, or it could not "
    "be looked up. Check the name. For a private machine, use its Tailscale name and a "
    "Tailscale key."
)
#: The same for a closed port, silence and a server that is no Postgres, so the words
#: don't tell these three apart. The time an answer takes still can.
NO_ANSWER = (
    "Couldn't connect to Postgres. Check the address and port and that the server "
    "accepts connections. Check whether it takes a password for this login. "
    "A public server must offer TLS 1.2 or newer."
)
NO_TLS = (
    "This server does not offer TLS, so the password and your rows would cross the "
    "internet in plain text. Turn TLS on, or reach the server over Tailscale."
)
WRONG_CERTIFICATE = (
    "The server's certificate has expired, does not match its name, or is signed by a "
    "CA we don't know. Check the name, or add the server's CA certificate."
)
#: One sentence with every cause, since the driver does not say which it was.
LOGIN_REFUSED = (
    "The server refused this login. Check the login, the name of the database and "
    "the password if required. The server may be full, starting or shutting "
    "down, or may not let this login in: check its access rules (pg_hba.conf), its "
    "connection limits and whether the login may open this database."
)
#: Only a developer's computer meets this: the deployed folder's path is short.
FOLDER_TOO_LONG = (
    "The path of the app's own data folder is too long to reach a private server. Set "
    "GE_DATA_DIR to a shorter one."
)
KEY_MISSING = "Choose one of your saved Tailscale keys."
#: Why a Tailscale name was not reached, by the helper's word for it.
_UNREACHED = {
    "join": (
        "Couldn't join the Tailscale network with the saved key. It may have expired "
        "(keys last 90 days at most), been revoked, been good for one use only, or "
        "wait for the new machine's approval. If the key is right, try again later."
    ),
    "peer": (
        "The Tailscale network shows this key no machine of this name. Check the name, "
        "that the machine has joined the network, and that the key may reach it."
    ),
}


class DatabaseRefused(Exception):
    """The connection was not saved; the message is one of this module's sentences and
    never the server's own words."""


def _one_name(value: str) -> str:
    """*value* as one DNS name, or ValueError: libpq reads a comma as several hosts and
    a slash as a folder, and a certificate names no address in digits."""
    name = value.strip().lower().removesuffix(".")
    if len(name) > _NAME_LENGTH or not _ONE_NAME.fullmatch(name):
        raise ValueError("enter the server's full name, such as db.example.com")
    return name


def _certificates(value: str) -> str:
    """The certificates in *value* and nothing else, or ValueError when none is there
    that can be read."""
    found = _CERTIFICATE.findall(value)
    # In groups: OpenSSL sorts a store at each certificate, and each store takes time.
    size = isqrt(len(found)) or 1
    try:
        for at in range(0, len(found) or 1, size):
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(
                cadata="\n".join(found[at : at + size])
            )
    except (ValueError, ssl.SSLError):
        raise ValueError("paste a certificate in PEM form") from None
    return "\n".join(found) + "\n"


def _lane(value: str) -> str:
    """*value* as a run's lane is written; empty stays the whole workflow."""
    return value and clean_lane(value)


#: A lane's name; empty for every lane without a connection of its own.
SavedLane = Annotated[str, AfterValidator(_lane)]


class _Address(BaseModel):
    """Where a database is and who logs in, all but the password."""

    host: Annotated[str, AfterValidator(_one_name)]
    port: Annotated[int, Field(ge=1, le=65535)] = 5432
    database: Text
    login: Text
    #: One of the owner's saved Tailscale keys; None for a public address.
    tailnet_id: UUID | None = None
    #: The CA that signed the server's certificate; None for a public one.
    ca_certificate: Annotated[str, AfterValidator(_certificates)] | None = None


class WorkflowDatabaseWrite(_Address):
    """A public address requires a password on every save. For a .ts.net host with a
    Tailscale key, an empty or omitted password requests a passwordless login."""

    model_config = ConfigDict(extra="forbid")

    password: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def one_way_in(self) -> WorkflowDatabaseWrite:
        """Take a Tailscale name with its key and a public name without one."""
        password = self.password.get_secret_value()
        if "\x00" in password:
            raise ValueError("a password holds no NUL")
        private = self.host.endswith(".ts.net")
        if private and self.tailnet_id is None:
            raise ValueError("choose the Tailscale key that reaches this machine")
        if self.tailnet_id is not None and not private:
            raise ValueError(
                "enter the machine's full Tailscale name, which ends in .ts.net"
            )
        if private and self.ca_certificate is not None:
            raise ValueError("a CA certificate is only for a public address")
        if not private and not password:
            raise ValueError("enter a password for a public address")
        return self


class WorkflowDatabaseCopy(BaseModel):
    """The exact connection selected from the owner's saved databases."""

    model_config = ConfigDict(extra="forbid")

    source_workflow_id: UUID
    source_lane: SavedLane
    source_saved_at: datetime


class WorkflowDatabaseRead(BaseModel):
    """A saved connection as its owner sees it; the password never comes back."""

    model_config = ConfigDict(from_attributes=True)

    #: Empty for the whole workflow's.
    lane: str
    host: str
    port: int
    database: str
    login: str
    tailnet_id: UUID | None
    ca_certificate: str | None
    saved_at: datetime


class WorkflowDatabasesRead(BaseModel):
    """Whether a workflow has a database, and for its owner each saved connection."""

    is_set: bool
    #: None for anyone the workflow is shared with.
    connections: list[WorkflowDatabaseRead] | None


class OwnedWorkflowDatabaseRead(WorkflowDatabaseRead):
    """One saved connection in a workflow the caller owns, without its password."""

    workflow_id: UUID
    workflow_name: str
    #: Active Tailscale key label when reached over Tailscale, else None.
    tailnet_label: str | None = None


class JobDatabase(BaseModel):
    """What a job needs to open the connection itself."""

    host: str
    port: int
    database: str
    login: str
    password: str = Field(repr=False)
    ca_certificate: str | None
    #: Set when *host* is a machine on the owner's Tailscale network.
    tailscale_key: str | None = Field(repr=False)


async def list_owned_workflow_databases(
    session: AsyncSession, principal: Principal
) -> list[OwnedWorkflowDatabaseRead]:
    """All saved connections across workflows the caller owns, ordered by workflow then
    lane, resolving active owned Tailscale key labels in one batched read."""
    rows = list(
        await session.execute(
            sa.select(WorkflowDatabase, TraceFolder.name)
            .join(TraceFolder, TraceFolder.folder_id == WorkflowDatabase.workflow_id)
            .where(TraceFolder.owner_id == principal.user_id)
            .order_by(
                TraceFolder.name, WorkflowDatabase.workflow_id, WorkflowDatabase.lane
            )
        )
    )
    tailnet_ids = {db.tailnet_id for db, _ in rows if db.tailnet_id is not None}
    labels: dict[UUID, str] = {}
    if tailnet_ids:
        tailnet_rows = await session.execute(
            sa.select(UserTailnet.tailnet_id, UserTailnet.label).where(
                UserTailnet.user_id == principal.user_id,
                UserTailnet.tailnet_id.in_(tailnet_ids),
                UserTailnet.revoked_at.is_(None),
            )
        )
        labels = {tailnet_id: label for tailnet_id, label in tailnet_rows}
    return [
        OwnedWorkflowDatabaseRead(
            workflow_id=db.workflow_id,
            workflow_name=workflow_name,
            lane=db.lane,
            host=db.host,
            port=db.port,
            database=db.database,
            login=db.login,
            tailnet_id=db.tailnet_id,
            tailnet_label=(
                labels.get(db.tailnet_id) if db.tailnet_id is not None else None
            ),
            ca_certificate=db.ca_certificate,
            saved_at=db.saved_at,
        )
        for db, workflow_name in rows
    ]


async def read_workflow_databases(
    session: AsyncSession, principal: Principal, workflow_id: UUID
) -> WorkflowDatabasesRead:
    """The workflow's own connection first, then its lanes'."""
    found = await readable_workflow_owners(session, principal, workflow_id)
    if not found:
        raise TraceNotFound
    ((owner_id, _),) = found
    rows = await session.scalars(
        sa.select(WorkflowDatabase)
        .where(WorkflowDatabase.workflow_id == workflow_id)
        .order_by(WorkflowDatabase.lane)
    )
    saved = [WorkflowDatabaseRead.model_validate(row) for row in rows]
    return WorkflowDatabasesRead(
        is_set=bool(saved),
        connections=saved if owner_id == principal.user_id else None,
    )


class _SourceDatabase(WorkflowDatabaseRead):
    """An independent snapshot for comparison after vault and server access."""

    secret_ref: str = Field(repr=False)

    async def connection(self, store: SecretStore) -> WorkflowDatabaseWrite:
        """Combine the stored password with exactly the address it was saved for."""
        try:
            password = SecretStr(await store.get(self.secret_ref))
            return WorkflowDatabaseWrite(
                password=password,
                **self.model_dump(exclude={"lane", "saved_at", "secret_ref"}),
            )
        except (SecretNotFound, ValidationError):
            raise _source_changed() from None


def _source_changed() -> RefinementRefused:
    """A stale selection must be made again from the current list."""
    return RefinementRefused(
        "database_changed", "The saved database changed. Choose it again."
    )


async def _lock_databases(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    lane: str,
    body: WorkflowDatabaseWrite | WorkflowDatabaseCopy,
) -> WorkflowDatabaseWrite | _SourceDatabase | None:
    """Lock folders in UUID order before reading the selected connection."""
    scopes = [(workflow_id, lane)]
    if isinstance(body, WorkflowDatabaseCopy):
        scopes.append((body.source_workflow_id, body.source_lane))
    for folder in sorted({folder for folder, _ in scopes}):
        await require_owned_folder(session, principal, folder)
    for folder, name in scopes:
        if name and await has_open_lane_removal(session, folder, name):
            raise RefinementRefused("lane_deleting", LANE_DELETING)
    if isinstance(body, WorkflowDatabaseWrite):
        return body
    if scopes[0] == scopes[1]:
        raise DatabaseRefused("Choose a different workflow or lane to copy from.")
    row = await session.scalar(
        sa.select(WorkflowDatabase).where(
            WorkflowDatabase.workflow_id == body.source_workflow_id,
            WorkflowDatabase.lane == body.source_lane,
        )
    )
    if row is None:
        return None
    if row.saved_at != body.source_saved_at:
        raise _source_changed()
    return _SourceDatabase.model_validate(row)


async def save_workflow_database(
    session: AsyncSession,
    store: SecretStore,
    principal: Principal,
    workflow_id: UUID,
    lane: str,
    request: WorkflowDatabaseWrite | WorkflowDatabaseCopy,
) -> WorkflowDatabaseRead:
    """Connect once, then keep the connection in the place of an earlier one."""
    address = await _lock_databases(session, principal, workflow_id, lane, request)
    if address is None:
        raise TraceNotFound
    destination = sa.select(
        WorkflowDatabase.secret_ref, WorkflowDatabase.saved_at
    ).where(WorkflowDatabase.workflow_id == workflow_id, WorkflowDatabase.lane == lane)
    copying = isinstance(request, WorkflowDatabaseCopy)
    before = (await session.execute(destination)).one_or_none() if copying else None
    ref = None
    if address.tailnet_id is not None:
        ref = await tailnet_ref(session, principal.user_id, address.tailnet_id)
        if ref is None:
            raise DatabaseRefused(KEY_MISSING)
    # Neither the workflow's lock nor a connection of the app's is held while the vault
    # and the person's own server answer.
    await session.close()
    try:
        key = None if ref is None else SecretStr(await store.get(ref))
    except SecretNotFound:
        raise DatabaseRefused(KEY_MISSING) from None
    body = (
        address
        if isinstance(address, WorkflowDatabaseWrite)
        else await address.connection(store)
    )
    await _try(body, key)

    await lock_secret_registry(session)
    current = await _lock_databases(session, principal, workflow_id, lane, request)
    if current != address:
        raise _source_changed()
    if body.tailnet_id is not None:
        await check_tailnet(session, principal.user_id, body.tailnet_id, ref)
    earlier = (await session.execute(destination)).one_or_none()
    if copying and earlier != before:
        raise RefinementRefused(
            "database_changed",
            "The destination changed. Check Settings → Databases before copying again.",
        )
    values = {
        **body.model_dump(exclude={"password"}),
        "secret_ref": await store.put(body.password.get_secret_value()),
    }
    saved_at = await session.scalar(
        insert(WorkflowDatabase)
        .values(workflow_id=workflow_id, lane=lane, **values)
        .on_conflict_do_update(
            index_elements=["workflow_id", "lane"],
            set_={**values, "saved_at": sa.func.now()},
        )
        .returning(WorkflowDatabase.saved_at)
    )
    assert saved_at is not None  # the upsert always returns its row
    if earlier is not None:
        discard_secret(session, earlier[0])
    await notify_trace_folder(session, workflow_id)
    return WorkflowDatabaseRead(
        lane=lane, saved_at=saved_at, **body.model_dump(exclude={"password"})
    )


async def remove_workflow_database(
    session: AsyncSession, principal: Principal, workflow_id: UUID, lane: str
) -> None:
    """Forget one connection and its password; a lane then uses the workflow's."""
    await require_owned_folder(session, principal, workflow_id)
    ref = await session.scalar(
        sa.delete(WorkflowDatabase)
        .where(
            WorkflowDatabase.workflow_id == workflow_id, WorkflowDatabase.lane == lane
        )
        .returning(WorkflowDatabase.secret_ref)
    )
    if ref is not None:
        discard_secret(session, ref)
        await notify_trace_folder(session, workflow_id)


@dataclass(frozen=True)
class _Kept:
    """A saved connection as stored now, with its places in the vault."""

    host: str
    port: int
    database: str
    login: str
    ca_certificate: str | None
    secret_ref: str
    tailnet_ref: str | None


async def job_database(
    session: AsyncSession, store: SecretStore, job_id: UUID, key: str | None
) -> JobDatabase:
    """The connection of the job's lane, else its workflow's, while the job runs and its
    workflow is there. The lane is its run's, or its round's when it has no run."""

    async def look() -> _Kept:
        """The connection as stored now, or raise why the job gets none."""
        known = await working_job(session, job_id, key)
        run_id = known.job.trace_run_id
        lane = known.round.lane if run_id is None else TraceRun.lane
        found = sa.select(WorkflowDatabase).where(
            WorkflowDatabase.workflow_id == known.round.workflow_id,
            sa.or_(WorkflowDatabase.lane == lane, WorkflowDatabase.lane == ""),
        )
        if run_id is not None:
            found = found.join(TraceRun, TraceRun.run_id == run_id)
        saved = await session.scalar(
            found.order_by(WorkflowDatabase.lane.desc()).limit(1)
        )
        if saved is None:
            raise RefinementRefused("no_database", "this workflow has no database")
        network = None
        if saved.tailnet_id is not None:
            network = await tailnet_ref(session, known.round.user_id, saved.tailnet_id)
            if network is None:
                raise _changed()
        return _Kept(
            host=saved.host,
            port=saved.port,
            database=saved.database,
            login=saved.login,
            ca_certificate=saved.ca_certificate,
            secret_ref=saved.secret_ref,
            tailnet_ref=network,
        )

    kept = await look()
    # No connection is held while the vault answers, and nothing read before is kept.
    await session.close()
    try:
        password = await store.get(kept.secret_ref)
        network_key = kept.tailnet_ref and await store.get(kept.tailnet_ref)
    except SecretNotFound:
        raise _changed() from None
    # What a person removed or replaced meanwhile is not given out.
    if await look() != kept:
        raise _changed()
    # Review (Codex security, PR 4576), no defect: the job's own program logs in with
    # these. TM-40 in the threat model has the risk, and what must hold before the
    # routes are switched on.
    return JobDatabase(
        host=kept.host,
        port=kept.port,
        database=kept.database,
        login=kept.login,
        password=password,
        ca_certificate=kept.ca_certificate,
        tailscale_key=network_key,
    )


def _changed() -> RefinementRefused:
    """The refusal when the connection is not what the first look found."""
    return RefinementRefused(
        "database_changed", "the workflow's database connection changed; ask again"
    )


async def _try(body: WorkflowDatabaseWrite, key: SecretStr | None) -> None:
    """Log in once and leave, or raise the sentence that says why it failed."""
    if key is None:
        addresses = await _public_addresses(body.host)
        with _authorities(body.ca_certificate) as path:
            refusal = await _refusal(
                body,
                # One entry for each checked address, so that no second lookup of the
                # name can lead anywhere else.
                host=",".join([body.host] * len(addresses)),
                hostaddr=",".join(addresses),
                port=",".join([str(body.port)] * len(addresses)),
                sslmode="verify-full",
                sslrootcert=path,
            )
    else:
        try:
            async with peer_database(key, body.host, body.port) as folder:
                refusal = await _refusal(body, host=folder, port=str(body.port))
        except TailnetUnreached as exc:
            refusal = _UNREACHED.get(exc.step, NO_ANSWER)
    if refusal is not None:
        raise DatabaseRefused(refusal)


async def _public_addresses(host: str) -> tuple[str, ...]:
    """Every address *host* has now, refused unless all of them are public."""
    try:
        found = await SystemResolver().resolve(host)
    except (OSError, UnicodeError):
        found = ()
    if not found or not all(address_is_public(address) for address in found):
        raise DatabaseRefused(NOT_PUBLIC)
    return found


@contextmanager
def _authorities(own: str | None) -> Iterator[str]:
    """The file of CAs to trust: the public ones, or the server's *own* and no other."""
    if own is None:
        yield certifi.where()
        return
    root = get_settings().data_dir
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=root, suffix=".crt") as file:
        file.write(own)
        file.flush()
        yield file.name


async def _refusal(body: WorkflowDatabaseWrite, **way: str) -> str | None:
    """Why the login failed, or None when it worked. Returned, not raised, so that no
    traceback carries the driver's words, which name the address and the login."""
    password = body.password.get_secret_value()
    if not password:
        # Never answer a password challenge with libpq's environment or password file.
        way["require_auth"] = "none"
    try:
        connection = await psycopg.AsyncConnection.connect(
            dbname=body.database,
            user=body.login,
            password=password or None,
            connect_timeout=_ANSWER_SECONDS,
            gssencmode="disable",
            **way,  # type: ignore[arg-type]
        )
    except psycopg.Error as exc:
        return _sentence(exc)
    await connection.close()
    return None


def _sentence(exc: psycopg.Error) -> str:
    """Our own words for what the driver reports, with every cause that can lead there.
    A server's refusal is known first, so the words read after it are libpq's own."""
    said = str(exc)
    if _REFUSED.search(said):
        return LOGIN_REFUSED
    if "server does not support SSL" in said:
        return NO_TLS
    if "certificate verify failed" in said or "server certificate" in said:
        return WRONG_CERTIFICATE
    if "Unix-domain socket path" in said:
        return FOLDER_TOO_LONG
    return NO_ANSWER
