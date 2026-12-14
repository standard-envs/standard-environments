"""Private TLS connections to a single peer on the credential owner's tailnet."""

import asyncio
import hashlib
import json
import os
import shutil
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID
from weakref import WeakValueDictionary

import httpx
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.credentials import UserTailnet
from ge_core.config import get_settings
from ge_core.models.credential import CredentialShapeRejected
from ge_core.ports.secrets import SecretNotFound, SecretStore


@dataclass(frozen=True)
class TailnetKey:
    """The secret and the exact vault version that reached the peer."""

    ref: str
    secret: SecretStr


async def check_tailnet(
    session: AsyncSession, user_id: str, tailnet_id: UUID, ref: str | None
) -> None:
    """Keep the selected network version locked through saving its discovered models."""
    current = await session.scalar(
        sa.select(UserTailnet.secret_ref)
        .where(
            UserTailnet.user_id == user_id,
            UserTailnet.tailnet_id == tailnet_id,
            UserTailnet.revoked_at.is_(None),
        )
        .with_for_update(read=True)
    )
    if not current or current != ref:
        raise CredentialShapeRejected(
            "The selected Tailscale key changed during discovery"
        )


async def tailnet_key(
    session: AsyncSession, store: SecretStore, user_id: str, tailnet_id: UUID | None
) -> TailnetKey | None:
    """Resolve only an active key belonging to the caller, including on refresh."""
    if tailnet_id is None:
        return None
    ref = await session.scalar(
        sa.select(UserTailnet.secret_ref).where(
            UserTailnet.user_id == user_id,
            UserTailnet.tailnet_id == tailnet_id,
            UserTailnet.revoked_at.is_(None),
        )
    )
    if ref:
        try:
            return TailnetKey(ref, SecretStr(await store.get(ref)))
        except SecretNotFound:
            pass
    raise CredentialShapeRejected("Choose an active Tailscale key from your account")


@dataclass
class _Connection:
    """A live Unix socket lease. No saved keys or peer records reside in the pool."""

    socket: str
    process: asyncio.subprocess.Process
    users: int = 0
    expiry: asyncio.TimerHandle | None = None
    pool: httpx.AsyncHTTPTransport | None = None


_connections: dict[str, _Connection] = {}
# Each waiter holds a strong reference, including while a failed join releases the lock.
_connecting: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


async def _reap(
    identity: str,
    process: asyncio.subprocess.Process,
    directory: AbstractContextManager[str],
) -> None:
    """Release the socket directory when the userspace node exits."""
    with directory:
        try:
            await process.wait()
        finally:
            if process.stdin:
                process.stdin.close()
    active = _connections.get(identity)
    if active and active.process is process:
        del _connections[identity]


_reapers: set[asyncio.Task[None]] = set()


async def _join(identity: str, host: str, port: int, key: SecretStr) -> _Connection:
    """Give the helper its auth key on a pipe. Closing the pipe logs the node out."""
    import tempfile

    root = get_settings().data_dir
    root.mkdir(parents=True, exist_ok=True)
    directory = tempfile.TemporaryDirectory(prefix="ge-ts-", dir=root)
    # A worktree's absolute path can exceed the Unix socket path length.
    socket_dir = os.path.relpath(directory.name)
    if len(directory.name) < len(socket_dir):
        socket_dir = directory.name
    try:
        process = await asyncio.create_subprocess_exec(
            shutil.which("ge-tailnet") or "ge-tailnet",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"HOME": directory.name},
        )
    except OSError:
        directory.cleanup()
        raise CredentialShapeRejected(
            "The Tailscale connector is unavailable"
        ) from None
    task = asyncio.create_task(_reap(identity, process, directory))
    _reapers.add(task)
    task.add_done_callback(_reapers.discard)
    assert process.stdin and process.stdout
    try:
        process.stdin.write(
            json.dumps(
                dict(
                    Key=key.get_secret_value(),
                    Host=host,
                    Port=str(port),
                    Dir=socket_dir,
                    Name="ge-" + identity[:12],
                )
            ).encode()
            + b"\n"
        )
        if await process.stdout.readline() != b"ready\n":
            raise CredentialShapeRejected(
                "Could not reach the tailnet peer. Check the key, name and access."
            )
    except BaseException:
        process.stdin.close()
        raise
    return _Connection(socket_dir + "/peer", process)


def _expire(identity: str, connection: _Connection) -> None:
    """Disconnect an idle peer without affecting an in-flight stream."""
    if _connections.get(identity) is connection:
        del _connections[identity]
    if connection.process.stdin:
        connection.process.stdin.close()


@asynccontextmanager
async def _peer(
    tailnet_id: UUID, key: SecretStr, url: str
) -> AsyncIterator[_Connection]:
    """Share a transport only within one saved key version and HTTPS peer."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if parsed.scheme != "https" or not host or not host.endswith(".ts.net"):
        raise CredentialShapeRejected(
            "Enter the proxy's full HTTPS Tailscale name ending in .ts.net"
        )
    port = parsed.port or 443
    identity = hashlib.sha256(
        f"{tailnet_id}/{host}/{port}/{key.get_secret_value()}".encode()
    ).hexdigest()
    lock = _connecting.setdefault(identity, asyncio.Lock())
    async with lock:
        connection = _connections.get(identity)
        if connection is None or connection.process.returncode is not None:
            connection = await _join(identity, host, port, key)
            _connections[identity] = connection
        if connection.expiry:
            connection.expiry.cancel()
        connection.users += 1
    try:
        yield connection
    finally:
        connection.users -= 1
        if not connection.users:
            connection.expiry = asyncio.get_running_loop().call_later(
                60, _expire, identity, connection
            )
            pool, connection.pool = connection.pool, None
            if pool is not None:
                await pool.aclose()


@asynccontextmanager
async def peer_socket(tailnet_id: UUID, key: SecretStr, url: str) -> AsyncIterator[str]:
    """Borrow the Unix socket for a discovery request."""
    async with _peer(tailnet_id, key, url) as connection:
        yield connection.socket


@asynccontextmanager
async def peer_transport(
    tailnet_id: UUID, key: SecretStr, url: str
) -> AsyncIterator[httpx.AsyncHTTPTransport]:
    """Concurrent streams share HTTPX's connection pool for this one private peer."""
    async with _peer(tailnet_id, key, url) as connection:
        if connection.pool is None:
            connection.pool = httpx.AsyncHTTPTransport(
                uds=connection.socket, trust_env=False
            )
        yield connection.pool
