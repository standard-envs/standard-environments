"""The checks and the environment `scripts/dev_zero.py` starts Zero with."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

LOCAL = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_eq_03"
LOGIN = "ge-dev-zero@example.iam"


def _load_dev_zero():
    """The Zero dev launcher, loaded from its file as the task runs it; registered
    first, because a dataclass reads its own module while it is defined."""
    path = Path(__file__).parents[2] / "scripts" / "dev_zero.py"
    spec = importlib.util.spec_from_file_location("ge_test_dev_zero", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Calls:
    """Stand-ins for the database and the launch, recording what reached them."""

    def __init__(self, dev_zero, **facts: object) -> None:
        """Answer every server read with *facts* over a ready server's."""
        ready = {
            "wal_level": "logical",
            "user": "ge",
            "user_replicates": True,
            "superuser": False,
            "login": LOGIN,
            "login_exists": True,
            "major": 18,
        }
        self.facts = dev_zero.ServerFacts(**{**ready, **facts})
        self.read: list[str] = []
        self.bootstrapped: list[str] = []
        self.launched: list[dict[str, str]] = []

    def read_server(self, upstream: str):
        """Record the read and answer the facts."""
        self.read.append(upstream)
        return self.facts

    def bootstrap(self, upstream: str) -> None:
        """Record the publication bootstrap."""
        self.bootstrapped.append(upstream)

    def launch(self, env: dict[str, str]) -> int:
        """Record the environment Zero would start with."""
        self.launched.append(env)
        return 0


def _start(dev_zero, calls: _Calls, tmp_path: Path, **values: object) -> int:
    """Run the start with *calls* in place of Postgres and npm."""
    settings: dict[str, object] = {
        "database_url": LOCAL,
        "web_port": 3090,
        "api_url": "http://localhost:8020",
        **values,
    }
    return dev_zero.start(
        tmp_path,
        **settings,
        read_server=calls.read_server,
        bootstrap=calls.bootstrap,
        launch=calls.launch,
    )


def test_zero_ports_follow_the_web_port() -> None:
    """Spec test 1, with the 2026-11-16 ruling: the root takes 4848 to 4850 too, so the
    stack on web 3020 no longer lands its query server on the root's 4870."""
    dev_zero = _load_dev_zero()

    assert dev_zero.zero_ports(3090) == (4938, 4939, 4940)
    assert dev_zero.zero_ports(None) == (4848, 4849, 4850)
    stacks = [dev_zero.zero_ports(port) for port in (None, 3010, 3020, 3090)]
    taken = [port for ports in stacks for port in ports]
    assert len(taken) == len(set(taken))


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            "postgresql+asyncpg://ge-dev@/ge",
            "Non-local databases require the in-process Cloud SQL connector",
        ),
        (
            "postgresql+asyncpg://ge:ge@10.20.0.3:5432/ge_test_eq_03",
            "Non-local databases require the in-process Cloud SQL connector",
        ),
        (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_dev",
            "Local Zero requires a ge_test database",
        ),
    ],
)
def test_a_database_that_is_not_a_loopback_ge_test_one_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], url: str, message: str
) -> None:
    """Spec test 2: the launcher's own refusal, before any read of that database."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero)

    assert _start(dev_zero, calls, tmp_path, database_url=url) == 1

    assert message in capsys.readouterr().out
    assert calls.read == [] and calls.launched == []


@pytest.mark.parametrize(
    ("facts", "statements"),
    [
        ({"wal_level": "replica"}, ["ALTER SYSTEM SET wal_level = 'logical';"]),
        ({"user_replicates": False}, ['ALTER ROLE "ge" WITH REPLICATION;']),
        ({"login_exists": False}, [f'CREATE ROLE "{LOGIN}" NOLOGIN;']),
        (
            {"wal_level": "replica", "user_replicates": False, "login_exists": False},
            [
                "ALTER SYSTEM SET wal_level = 'logical';",
                'ALTER ROLE "ge" WITH REPLICATION;',
                f'CREATE ROLE "{LOGIN}" NOLOGIN;',
            ],
        ),
    ],
)
def test_a_server_that_cannot_feed_zero_stops_with_the_fix(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    facts: dict[str, object],
    statements: list[str],
) -> None:
    """Spec test 3 and the ruling's role checks: each missing piece is printed as the
    statement that adds it, and the restart is named only when `wal_level` needs it."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero, **facts)

    assert _start(dev_zero, calls, tmp_path) == 1

    out = capsys.readouterr().out
    shown = [line.strip() for line in out.splitlines() if line.strip() in statements]
    assert shown == statements
    assert ("brew services restart postgresql@18" in out) == ("wal_level" in facts)
    assert calls.bootstrapped == [] and calls.launched == []


def test_a_superuser_is_not_asked_for_the_replication_attribute(
    tmp_path: Path,
) -> None:
    """Review finding (2026-11-16): Postgres lets a superuser replicate without
    `REPLICATION`, so a superuser stack user starts with no `ALTER ROLE` printed."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero, user_replicates=False, superuser=True)

    assert _start(dev_zero, calls, tmp_path) == 0

    assert len(calls.launched) == 1


def test_an_api_url_without_a_port_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review finding (2026-11-16): `http://localhost` handed zero-cache
    `127.0.0.1:None`; the start now stops before reading the database."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero)

    assert _start(dev_zero, calls, tmp_path, api_url="http://localhost") == 1

    assert "GE_API_INTERNAL_URL names no port: http://localhost" in (
        capsys.readouterr().out
    )
    assert calls.read == [] and calls.launched == []


def test_a_server_that_can_feed_zero_bootstraps_and_starts(tmp_path: Path) -> None:
    """Spec test 3, the other half: with `logical` and both roles it goes on."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero)

    assert _start(dev_zero, calls, tmp_path) == 0

    upstream = "postgresql://ge:ge@localhost:5432/ge_test_eq_03"
    assert calls.read == [upstream]
    assert calls.bootstrapped == [upstream]
    assert len(calls.launched) == 1


def test_the_environment_names_its_own_replica_and_the_stacks_api(
    tmp_path: Path,
) -> None:
    """Spec test 4: the replica file sits in this checkout's own folder under
    `.ge-data/zero/`, and zero-cache asks the API this stack's web talks to."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero)

    _start(dev_zero, calls, tmp_path)

    env = calls.launched[0]
    replica = Path(env["ZERO_REPLICA_FILE"])
    assert replica.name == "replica.db"
    assert replica.parent.parent == tmp_path / ".ge-data" / "zero"
    assert replica.parent.name.startswith(f"{tmp_path.name}-")
    assert env["GE_ZERO_AUTHORIZE_URL"] == "http://127.0.0.1:8020/sync/authorize"
    assert env["ZERO_UPSTREAM_DB"] == "postgresql://ge:ge@localhost:5432/ge_test_eq_03"
    ports = (
        env["ZERO_PORT"],
        env["ZERO_CHANGE_STREAMER_PORT"],
        env["GE_ZERO_QUERY_PORT"],
    )
    assert ports == ("4938", "4939", "4940")


def test_each_start_gives_zero_cache_an_admin_password_of_its_own(
    tmp_path: Path,
) -> None:
    """zero-cache refuses to start without one (first real start, 2026-11-16); it is
    made per start, so no shared value exists to leak."""
    dev_zero = _load_dev_zero()
    calls = _Calls(dev_zero)

    _start(dev_zero, calls, tmp_path)
    _start(dev_zero, calls, tmp_path)

    first, second = (env["ZERO_ADMIN_PASSWORD"] for env in calls.launched)
    assert len(first) == 64 and int(first, 16) >= 0
    assert first != second


def test_zero_runs_its_start_script_under_node_with_no_npm_or_shell_between(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review finding (2026-11-16): `npm start` runs its script through `/bin/sh`, and
    a `/bin/sh` that keeps its child never passes the TERM on to the launcher."""
    dev_zero = _load_dev_zero()
    node = tmp_path / "node"
    ran: list[list[str]] = []
    monkeypatch.setattr(dev_zero, "pinned_node", lambda: node)
    monkeypatch.setattr(
        dev_zero, "run_until_stopped", lambda commands, env: ran.extend(commands) or 0
    )

    assert dev_zero.launch_zero({}) == 0

    assert ran[-1] == [str(node), "--experimental-strip-types", "src/launcher.ts"]


#: Loads the script by path and runs `launch_zero` on a stand-in service and Node.
LAUNCH = """
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("ge_test_dev_zero_harness", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.ZERO = pathlib.Path(sys.argv[2])
module.pinned_node = lambda: pathlib.Path(sys.argv[3])
sys.exit(module.launch_zero({}))
"""
#: Stands in for `node` and `npm`, logging each call; NPM_CI makes `npm ci` fail, or
#: say it is ready and exit 9 on a TERM.
STAND_IN = """
import os, signal, sys
name = os.path.basename(sys.argv[0])
with open(os.environ["RAN_LOG"], "a") as log:
    log.write(" ".join([name, *sys.argv[1:]]) + "\\n")
if name == "npm" and os.environ["NPM_CI"] == "fail":
    sys.exit(3)
if name == "npm" and os.environ["NPM_CI"] == "wait":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(9))
    print("ready", os.getpid(), flush=True)
    signal.pause()
"""


def _launch(
    tmp_path: Path, *, installed: bool, npm_ci: str = ""
) -> subprocess.Popen[str]:
    """Run `launch_zero` in its own process on a service folder whose start script is
    `node launcher.js`, with stand-ins for `.nvmrc`'s `node` and `npm`."""
    zero, bin_folder = tmp_path / "zero", tmp_path / "bin"
    (zero / "node_modules").mkdir(parents=True)
    (zero / "package.json").write_text('{"scripts": {"start": "node launcher.js"}}')
    if installed:
        (zero / "node_modules" / ".package-lock.json").write_text("{}")
    bin_folder.mkdir()
    for name in ("node", "npm"):
        program = bin_folder / name
        program.write_text(f"#!{sys.executable}\n{STAND_IN}")
        program.chmod(0o755)
    path = Path(__file__).parents[2] / "scripts" / "dev_zero.py"
    return subprocess.Popen(
        [sys.executable, "-c", LAUNCH, str(path), str(zero), str(bin_folder / "node")],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "RAN_LOG": str(tmp_path / "ran.log"), "NPM_CI": npm_ci},
    )


def _ran(tmp_path: Path) -> list[str]:
    """The stand-ins' calls, in order."""
    log = tmp_path / "ran.log"
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize(
    ("installed", "expected"),
    [(False, ["npm ci", "node launcher.js"]), (True, ["node launcher.js"])],
    ids=["fresh", "installed"],
)
def test_a_fresh_checkout_installs_the_packages_before_the_start_script(
    tmp_path: Path, installed: bool, expected: list[str]
) -> None:
    """Review finding (2026-11-16): `npm ci` runs only in a checkout that never ran it,
    before the start script, which runs as `package.json` names it."""
    launch = _launch(tmp_path, installed=installed)

    assert launch.wait(timeout=30) == 0
    assert _ran(tmp_path) == expected


def test_a_failed_install_ends_the_start_with_its_exit_code(tmp_path: Path) -> None:
    """Review finding (2026-11-16): a failed `npm ci` stops the start before Zero."""
    launch = _launch(tmp_path, installed=False, npm_ci="fail")

    assert launch.wait(timeout=30) == 3
    assert _ran(tmp_path) == ["npm ci"]


def test_a_term_during_the_install_stops_it_and_never_starts_zero(
    tmp_path: Path,
) -> None:
    """Review finding (2026-11-16): a TERM while `npm ci` ran ended only the script, and
    the install kept writing `node_modules` and holding the log's pipe."""
    launch = _launch(tmp_path, installed=False, npm_ci="wait")
    child = None
    try:
        assert launch.stdout is not None
        word, child = launch.stdout.readline().split()
        assert word == "ready"

        launch.send_signal(signal.SIGTERM)

        assert launch.wait(timeout=10) == 9
        assert _ran(tmp_path) == ["npm ci"]
    finally:
        launch.kill()
        if child:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(child), signal.SIGKILL)


UPSTREAM = "postgresql://ge:ge@localhost:5432/ge_test_eq_03"


class _Connection:
    """Stands in for asyncpg's connection: answers the publication check and the slot
    query, and keeps the queries and statements it was given."""

    def __init__(
        self, *, exists: bool = False, slots: list[dict] | None = None
    ) -> None:
        """Answer *exists* to the publication check and *slots* to the slot query."""
        self.exists = exists
        self.slots = slots or []
        self.queries: list[str] = []
        self.executed: list[tuple[object, ...]] = []
        self.closed = False

    async def fetchval(self, *_: object) -> bool:
        """Whether the publication exists."""
        return self.exists

    async def fetch(self, query: str) -> list[dict]:
        """Keep *query* and answer the slots."""
        self.queries.append(query)
        return self.slots

    async def execute(self, *statement: object) -> None:
        """Keep the statement and its arguments."""
        self.executed.append(statement)

    async def close(self) -> None:
        """Note that the connection was closed."""
        self.closed = True


def _connecting(monkeypatch: pytest.MonkeyPatch, dev_zero, connection: _Connection):
    """Make every asyncpg connection *dev_zero* opens the stand-in."""

    async def connect(_: str) -> _Connection:
        """Hand out the stand-in."""
        return connection

    monkeypatch.setattr(dev_zero.asyncpg, "connect", connect)


@pytest.mark.parametrize("exists", [False, True], ids=["absent", "existing"])
def test_the_publication_is_created_only_where_absent_and_alters_no_role(
    monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    """Review finding (2026-11-16): nothing ran `_bootstrap` itself, so a start that
    skipped the SQL, or ran it on every start, still passed."""
    dev_zero = _load_dev_zero()
    connection = _Connection(exists=exists)
    _connecting(monkeypatch, dev_zero, connection)

    dev_zero.bootstrap_publication(UPSTREAM)

    assert connection.closed
    if exists:
        assert connection.executed == []
        return
    [(sql,)] = connection.executed
    assert isinstance(sql, str)
    assert "CREATE PUBLICATION" in sql
    assert 'ON DATABASE "ge_test_eq_03"' in sql
    assert "ALTER ROLE" not in sql


def test_drop_drops_every_idle_logical_slot_of_this_database_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review finding (2026-11-16): nothing ran `_drop_slots` itself; its query keeps
    to this database's logical slots, and it drops each one found."""
    dev_zero = _load_dev_zero()
    idle = [{"slot_name": "ge_display_0_a", "active": False}]
    connection = _Connection(
        slots=[*idle, {"slot_name": "ge_display_0_b", "active": False}]
    )
    _connecting(monkeypatch, dev_zero, connection)

    dropped = dev_zero.drop_replication_slots(UPSTREAM)

    assert dropped == ["ge_display_0_a", "ge_display_0_b"]
    [query] = connection.queries
    assert "database = current_database()" in query
    assert "slot_type = 'logical'" in query
    assert [statement[1:] for statement in connection.executed] == [
        ("ge_display_0_a",),
        ("ge_display_0_b",),
    ]
    assert all("pg_drop_replication_slot" in str(s[0]) for s in connection.executed)
    assert connection.closed


def test_drop_drops_nothing_while_any_slot_is_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review finding (2026-11-16): one active slot stops the drop before any slot is
    dropped, so another replication consumer is never cut off."""
    dev_zero = _load_dev_zero()
    connection = _Connection(
        slots=[
            {"slot_name": "ge_display_0_a", "active": False},
            {"slot_name": "ge_display_0_b", "active": True},
        ]
    )
    _connecting(monkeypatch, dev_zero, connection)

    with pytest.raises(dev_zero.Refused, match="slot ge_display_0_b is in use"):
        dev_zero.drop_replication_slots(UPSTREAM)

    assert connection.executed == []
    assert connection.closed


#: Loads the script by path and runs CHILD under it, as `launch_zero` runs the launcher.
HARNESS = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ge_test_dev_zero_harness", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
sys.exit(module.run_until_stopped([[sys.executable, "-c", sys.argv[2]]], {}))
"""
#: HARNESS with a TERM sent to the script once CHILD is ready, before `Popen` returns.
EARLY_TERM = """
import importlib.util, os, signal, subprocess, sys
spec = importlib.util.spec_from_file_location("ge_test_dev_zero_harness", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
real = subprocess.Popen
def popen(*args, **kwargs):
    child = real(*args, stdout=subprocess.PIPE, text=True, **kwargs)
    print(child.stdout.readline().strip(), flush=True)
    os.kill(os.getpid(), signal.SIGTERM)
    return child
module.subprocess.Popen = popen
sys.exit(module.run_until_stopped([[sys.executable, "-c", sys.argv[2]]], {}))
"""
#: Stands in for npm: says it is ready, then exits 7 on TERM.
CHILD = """
import os, signal, sys
signal.signal(signal.SIGTERM, lambda *_: sys.exit(7))
print("ready", os.getpid(), flush=True)
signal.pause()
"""


@pytest.mark.parametrize("harness_source", [HARNESS, EARLY_TERM], ids=["late", "early"])
def test_one_term_to_the_script_stops_zero_and_waits_for_it(
    harness_source: str,
) -> None:
    """The runbook's stop: a group kill took `tee` down before Zero and left a detached
    zero-cache worker spinning (2026-11-16); early is a TERM before `Popen` returns."""
    path = Path(__file__).parents[2] / "scripts" / "dev_zero.py"
    harness = subprocess.Popen(
        [sys.executable, "-c", harness_source, str(path), CHILD],
        stdout=subprocess.PIPE,
        text=True,
    )
    child = None
    try:
        assert harness.stdout is not None
        word, child = harness.stdout.readline().split()
        assert word == "ready"

        if harness_source is HARNESS:
            harness.send_signal(signal.SIGTERM)

        assert harness.wait(timeout=10) == 7
    finally:
        harness.kill()
        if child:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(child), signal.SIGKILL)


def _replica(tmp_path: Path) -> Path:
    """A replica file where the start puts one."""
    replica = _load_dev_zero().replica_folder(tmp_path) / "replica.db"
    replica.parent.mkdir(parents=True)
    replica.write_text("replica")
    return replica


def _dropping(dropped: list[str], slots: list[str]):
    """A slot drop that records the database it was given and answers *slots*."""

    def drop_slots(upstream: str) -> list[str]:
        """Record *upstream* and answer the slots it dropped."""
        dropped.append(upstream)
        return slots

    return drop_slots


@pytest.mark.parametrize(
    ("owner_path", "linked_path"),
    [("general-environments", "eq-03"), ("team-a/eq-03", "team-b/eq-03")],
    ids=["root-and-worktree", "same-folder-name"],
)
def test_checkouts_sharing_a_linked_data_folder_keep_their_own_replicas(
    tmp_path: Path, owner_path: str, linked_path: str
) -> None:
    """Review findings (2026-11-16): a checkout whose `.ge-data` links to another's
    shared its replica, even by folder name, and its drop deleted it."""
    dev_zero = _load_dev_zero()
    owner, linked = tmp_path / owner_path, tmp_path / linked_path
    (owner / ".ge-data").mkdir(parents=True)
    linked.mkdir(parents=True)
    (linked / ".ge-data").symlink_to(owner / ".ge-data")
    kept = dev_zero.replica_folder(owner) / "replica.db"
    kept.parent.mkdir(parents=True)
    kept.write_text("kept")

    assert dev_zero.drop(linked, database_url=LOCAL, drop_slots=_dropping([], [])) == 0

    assert kept.read_text() == "kept"


def test_drop_refuses_a_database_that_is_not_a_loopback_ge_test_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Spec test 5: no slot is touched and the replica stays."""
    dev_zero = _load_dev_zero()
    replica = _replica(tmp_path)
    dropped: list[str] = []

    code = dev_zero.drop(
        tmp_path,
        database_url="postgresql+asyncpg://ge-dev@/ge",
        drop_slots=_dropping(dropped, []),
    )

    assert code == 1
    assert "Cloud SQL connector" in capsys.readouterr().out
    assert dropped == [] and replica.exists()


def test_drop_removes_the_slot_then_the_replica(tmp_path: Path) -> None:
    """The stack's slots go first; its Zero data folder goes after them."""
    dev_zero = _load_dev_zero()
    replica = _replica(tmp_path)
    dropped: list[str] = []

    code = dev_zero.drop(
        tmp_path,
        database_url=LOCAL,
        drop_slots=_dropping(dropped, ["ge_display_0_1"]),
    )

    assert code == 0
    assert dropped == ["postgresql://ge:ge@localhost:5432/ge_test_eq_03"]
    assert not replica.parent.exists()


def test_drop_keeps_the_replica_while_its_slot_is_in_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A slot still in use refuses the drop and keeps the replica."""
    dev_zero = _load_dev_zero()
    replica = _replica(tmp_path)

    def busy(upstream: str) -> list[str]:
        """Answer as Postgres does for an active slot."""
        raise dev_zero.Refused(
            "slot ge_display_0_1 is in use: stop `mise run dev:zero` first"
        )

    assert dev_zero.drop(tmp_path, database_url=LOCAL, drop_slots=busy) == 1

    assert "stop `mise run dev:zero` first" in capsys.readouterr().out
    assert replica.exists()
