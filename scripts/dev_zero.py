"""Start this stack's zero-cache on its own `ge_test*` database, or drop what one left;
`mise run dev:zero` and `dev:zero:drop` run it; runbook: isolated-worktree-dev-stack."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import importlib.util
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from urllib.parse import urlsplit

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncpg  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from ge_api.db import zero_publication  # noqa: E402
from ge_api.settings import get_api_settings  # noqa: E402
from scripts.dev_db import Refused, local_test_url  # noqa: E402

# Review note (2026-11-16): the private helper is reused, not copied (Code rule 3); its
# module imports only the standard library and its own package, and a rename fails
# this script's tests at import.
from scripts.polling_guard.javascript import _pinned_node  # noqa: E402
from scripts.web_dev import DEFAULT_PORT  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ZERO = ROOT / "services" / "zero"
#: zero-cache's own default port, the root stack's; every other stack shifts it.
ZERO_PORT = 4848
#: The API the web's `/api/ge` bridge reads when GE_API_INTERNAL_URL is unset.
DEFAULT_API_URL = "http://localhost:8001"
#: Where the settings read the stack's database URL, in any letter case.
DATABASE_URL_NAME = "GE_API_DATABASE_URL"


@dataclass(frozen=True)
class ServerFacts:
    """What the local Postgres must hold before a zero-cache can replicate from it."""

    wal_level: str
    user: str
    user_replicates: bool
    superuser: bool
    login: str
    login_exists: bool
    major: int


def zero_ports(web_port: int | None) -> tuple[int, int, int]:
    """Zero, its change streamer and its query server for the stack on *web_port*;
    stacks whose web ports are at least 3 apart share none."""
    # Review note (2026-11-16): no range check. The launcher's `queryServerPort` refuses
    # a query port past 65535 before it spawns anything, a positive PORT cannot go below
    # 1849, and a used port fails zero-cache's bind with EADDRINUSE naming it.
    base = ZERO_PORT + (web_port or DEFAULT_PORT) - DEFAULT_PORT
    return base, base + 1, base + 2


def upstream_url(database_url: str) -> str:
    """The stack's database as zero-cache's driver names it, after `local_test_url`'s
    refusal."""
    url = local_test_url(database_url)
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def replica_folder(checkout: Path) -> Path:
    """This checkout's replica folder beside the file vault, named for its folder and
    path, since a worktree's `.ge-data` may link to another checkout's."""
    # Review note (2026-11-16): nothing cleans a `.ge-data/zero/replica.db` from before
    # these folders; that layout never shipped (dev:zero lands with #2089), and the
    # two checkouts that ran it were dropped.
    # Review note (2026-11-16): 12 hex characters are the length of a name and limit no
    # work, so Rule 12 does not apply (orchestrator's ruling); two same-named checkouts
    # collide only by sharing all 48 bits, 2^-48 for a pair.
    path_id = hashlib.sha256(str(checkout.resolve()).encode()).hexdigest()[:12]
    return checkout / ".ge-data" / "zero" / f"{checkout.name}-{path_id}"


@contextmanager
def holding(checkout: Path, action: str) -> Iterator[None]:
    """Hold this checkout's Zero lock for *action*, refusing at once while a start or
    drop holds it, and empty its file before letting go; it sits beside the replica."""
    folder = replica_folder(checkout)
    folder.parent.mkdir(parents=True, exist_ok=True)
    path = folder.with_name(f"{folder.name}.lock")
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Review note (2026-11-17): a refusal between a holder's flock and its write
            # reads the file a holder emptied as it let go and names only the path (one
            # killed by -9 left its line); renaming breaks the lock and a re-read waits.
            lock.seek(0)
            holder = lock.read().strip() or "run"
            raise Refused(f"another dev:zero {holder} holds {path}") from None
        lock.truncate(0)
        lock.write(f"{action} pid {os.getpid()}\n")
        lock.flush()
        try:
            yield
        finally:
            # Review note (2026-11-17): `truncate(0)` sets the size to 0 whatever the
            # stream offset; test_a_refusal_never_names_a_holder_that_already_let_go.
            lock.truncate(0)


def setup_statements(facts: ServerFacts) -> list[str]:
    """The one-time superuser statements the server still lacks, in run order."""
    statements = []
    if facts.wal_level != "logical":
        statements.append("ALTER SYSTEM SET wal_level = 'logical';")
    if not (facts.user_replicates or facts.superuser):
        user = zero_publication.quote(facts.user)
        statements.append(f"ALTER ROLE {user} WITH REPLICATION;")
    if not facts.login_exists:
        statements.append(f"CREATE ROLE {zero_publication.quote(facts.login)} NOLOGIN;")
    return statements


def setup_message(statements: list[str], facts: ServerFacts) -> str:
    """How to give the server what it lacks: once, as a superuser, then a restart only
    when `wal_level` changed."""
    lines = [
        "dev zero: the local Postgres cannot feed Zero yet. Once, as a superuser",
        "(Homebrew's is your own account, `psql -d postgres`) and with no test",
        "connection open, run:",
        *(f"  {statement}" for statement in statements),
    ]
    if facts.wal_level != "logical":
        lines.append(
            f"then `brew services restart postgresql@{facts.major}`, and check that "
            "`show wal_level` prints logical."
        )
    lines.append(
        "Why each is needed: okf/runbooks/isolated-worktree-dev-stack.md, Zero."
    )
    return "\n".join(lines)


def zero_environment(
    checkout: Path,
    upstream: str,
    web_port: int | None,
    api_url: str,
    signing_secret: str | None,
) -> dict[str, str]:
    """What the launcher reads: this stack's database, API, token secret, replica file
    and ports, and the admin password zero-cache requires, made for this start only."""
    zero, streamer, query = zero_ports(web_port)
    if (api_port := urlsplit(api_url).port) is None:
        raise Refused(f"GE_API_INTERNAL_URL names no port: {api_url}")
    if len((signing_secret or "").encode()) < 32:
        raise Refused(
            "GE_API_ZERO_SIGNING_SECRET must hold the 32 bytes or more this stack's "
            "API signs sync tokens with; the query server checks them with it"
        )
    return {
        "ZERO_ADMIN_PASSWORD": secrets.token_hex(32),
        "GE_API_ZERO_SIGNING_SECRET": signing_secret or "",
        "ZERO_UPSTREAM_DB": upstream,
        "GE_ZERO_AUTHORIZE_URL": f"http://127.0.0.1:{api_port}/sync/authorize",
        "ZERO_REPLICA_FILE": str(replica_folder(checkout) / "replica.db"),
        "ZERO_PORT": str(zero),
        "ZERO_CHANGE_STREAMER_PORT": str(streamer),
        "GE_ZERO_QUERY_PORT": str(query),
    }


async def _read_server(upstream: str) -> ServerFacts:
    """Read what `setup_statements` checks, as the stack's own database user."""
    login = zero_publication.load_document()["zero_server_db_login"]
    connection = await asyncpg.connect(upstream)
    try:
        row = await connection.fetchrow(
            "SELECT current_setting('wal_level'), current_user, rolreplication, "
            "rolsuper, EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1), "
            "current_setting('server_version_num')::int / 10000 "
            "FROM pg_roles WHERE rolname = current_user",
            login,
        )
    finally:
        await connection.close()
    wal_level, user, replicates, superuser, login_exists, major = row
    return ServerFacts(
        wal_level, user, replicates, superuser, login, login_exists, major
    )


def read_server(upstream: str) -> ServerFacts:
    """The facts `setup_statements` checks, read once."""
    return asyncio.run(_read_server(upstream))


def _bootstrap_module() -> ModuleType:
    """Production's bootstrap script, whose rendering the local path applies."""
    path = ROOT / "infra" / "zero" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("ge_zero_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _bootstrap(upstream: str) -> None:
    """Create the publication on a database that has none; `migrate.py`'s `converge`
    keeps it current after that."""
    document = zero_publication.load_document()
    connection = await asyncpg.connect(upstream)
    try:
        if await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_publication WHERE pubname = $1)",
            document["publication"],
        ):
            # Review note (2026-11-16): an existing publication is left as is, as
            # production's once-only bootstrap leaves it; locally zero-cache connects as
            # the stack's user, who created the database, so the login role's grants
            # never gate it.
            return
        sql = _bootstrap_module().bootstrap_sql(
            document["zero_server_db_login"],
            make_url(upstream).database,
            grant_replication=False,
        )
        await connection.execute(sql)
    finally:
        await connection.close()
    print(f"dev zero: created publication {document['publication']}", flush=True)


def bootstrap_publication(upstream: str) -> None:
    """Give the stack's database the publication production's bootstrap would."""
    asyncio.run(_bootstrap(upstream))


def pinned_node() -> Path:
    """`.nvmrc`'s Node: mise's install, else a `node` on PATH at that release."""
    release = (ROOT / ".nvmrc").read_text().strip()
    if found := _pinned_node(release):
        return Path(found)
    on_path = shutil.which("node")
    if on_path:
        done = subprocess.run(
            [on_path, "--version"], capture_output=True, text=True, check=False
        )
        if done.stdout.strip() == f"v{release}":
            return Path(on_path)
    raise Refused(
        f"Node {release} (.nvmrc) is not installed: mise install node@{release}"
    )


def run_until_stopped(commands: Sequence[tuple[list[str], dict[str, str]]]) -> int:
    """Run each command with its environment in the service folder until one fails or a
    TERM comes, passing it on; a group kill ends `tee` first, missing Zero's workers."""
    running: list[subprocess.Popen[bytes]] = []
    stopping: list[bool] = []

    def forward(*_: object) -> None:
        """Pass a TERM on to the running command, or keep it until one has started."""
        stopping.append(True)
        for child in running:
            child.send_signal(signal.SIGTERM)

    signal.signal(signal.SIGTERM, forward)
    code = 0
    for command, env in commands:
        if code or stopping:
            break
        with subprocess.Popen(command, cwd=ZERO, env=env or None) as child:
            running[:] = [child]
            if stopping:
                child.send_signal(signal.SIGTERM)
            code = child.wait()
    return code


def launch_zero(zero_env: dict[str, str]) -> int:
    """Run `npm ci` where it never ran, then the start script under `.nvmrc`'s Node
    directly; `npm ci` never gets the Zero values or the database URL they came from."""
    node = pinned_node()
    hidden = {name.upper() for name in (*zero_env, DATABASE_URL_NAME)}
    env = {
        **{
            name: value
            for name, value in os.environ.items()
            if name.upper() not in hidden
        },
        "PATH": f"{node.parent}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    start = json.loads((ZERO / "package.json").read_text())["scripts"]["start"]
    commands = [([str(node), *shlex.split(start)[1:]], {**env, **zero_env})]
    # Review note (2026-11-16): web's make target only adds missing links and never
    # removes `.package-lock.json`, so `npm ci` runs once per checkout, as the
    # runbook says.
    if not (ZERO / "node_modules" / ".package-lock.json").exists():
        commands.insert(0, ([str(node.parent / "npm"), "ci"], env))
    return run_until_stopped(commands)


def start(
    checkout: Path,
    *,
    database_url: str,
    web_port: int | None,
    api_url: str,
    signing_secret: str | None,
    read_server: Callable[[str], ServerFacts] = read_server,
    bootstrap: Callable[[str], None] = bootstrap_publication,
    launch: Callable[[dict[str, str]], int] = launch_zero,
) -> int:
    """Check the stack's database and its server, bootstrap the publication, start
    Zero; anything missing stops the start with what to do."""
    try:
        upstream = upstream_url(database_url)
        zero_env = zero_environment(
            checkout, upstream, web_port, api_url, signing_secret
        )
        with holding(checkout, "start"):
            facts = read_server(upstream)
            if statements := setup_statements(facts):
                print(setup_message(statements, facts), flush=True)
                return 1
            bootstrap(upstream)
            return launch(zero_env)
    except Refused as refusal:
        print(f"dev zero: {refusal}", flush=True)
        return 1


async def _drop_slots(upstream: str) -> list[str]:
    """Drop every logical slot on the stack's database; refuse while one is held."""
    connection = await asyncpg.connect(upstream)
    try:
        slots = await connection.fetch(
            "SELECT slot_name, active FROM pg_replication_slots "
            "WHERE database = current_database() AND slot_type = 'logical' "
            "ORDER BY slot_name"
        )
        if busy := [row["slot_name"] for row in slots if row["active"]]:
            raise Refused(
                f"slot {', '.join(busy)} is in use: stop `mise run dev:zero` first"
            )
        for row in slots:
            await connection.execute(
                "SELECT pg_drop_replication_slot($1)", row["slot_name"]
            )
    finally:
        await connection.close()
    return [row["slot_name"] for row in slots]


def drop_replication_slots(upstream: str) -> list[str]:
    """The names of the slots dropped from the stack's database."""
    return asyncio.run(_drop_slots(upstream))


def drop(
    checkout: Path,
    *,
    database_url: str,
    drop_slots: Callable[[str], list[str]] = drop_replication_slots,
) -> int:
    """Drop the stack's slots, then its replica, refusing while a start runs; a slot
    left behind makes the local Postgres keep WAL and refuse `DROP DATABASE`."""
    folder = replica_folder(checkout)
    try:
        upstream = upstream_url(database_url)
        with holding(checkout, "drop"):
            dropped = drop_slots(upstream)
            removed = folder.exists()
            # Review note (2026-11-17): slots go first because a slot left behind blocks
            # `DROP DATABASE` and a leftover folder blocks nothing; an rmtree error was
            # a traceback naming its path before this lock too, and a rerun finishes it.
            if removed:
                shutil.rmtree(folder)
    except Refused as refusal:
        print(f"dev zero: {refusal}", flush=True)
        return 1
    replica = f"removed {folder}" if removed else f"no replica at {folder}"
    print(f"dev zero: dropped {', '.join(dropped) or 'no slot'}; {replica}", flush=True)
    return 0


def main(argv: Sequence[str]) -> int:
    """Start Zero for this checkout's stack, or drop what it left behind."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "drop"))
    args = parser.parse_args(argv)
    settings = get_api_settings()
    database_url = settings.required_database_url()
    if args.action == "drop":
        return drop(ROOT, database_url=database_url)
    # Review note (2026-11-16): the web reads PORT and GE_API_INTERNAL_URL from its
    # process environment too (`scripts/web_dev.py`), and neither mise task loads
    # `.env`, so the web and its Zero always see the same two values.
    port = os.environ.get("PORT")
    # The secret the stack's API reads, from the shell or `.env`: both hold one value.
    secret = settings.zero_signing_secret
    return start(
        ROOT,
        database_url=database_url,
        web_port=int(port) if port else None,
        api_url=os.environ.get("GE_API_INTERNAL_URL") or DEFAULT_API_URL,
        signing_secret=secret.get_secret_value() if secret else None,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
