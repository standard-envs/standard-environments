"""`mise run migrate` picks the migrator identity instead of failing as the runtime."""

import importlib.util
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate.py"
INSTANCE = "proj:us-east1:ge-dev-pg"
RUNTIME = (
    "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
    "?host=%2Ftmp%2Fge-runtime.x%2Fproj%3Aus-east1%3Age-dev-pg"
)
# The shape `ps -axo command` printed for the live proxies on 2026-09-09.
PS_LINES = [
    "/usr/bin/cloud-sql-proxy --unix-socket /tmp/ge-runtime.ofzXCI --auto-iam-authn "
    "--impersonate-service-account ge-dev-runtime@proj.iam.gserviceaccount.com "
    f"{INSTANCE}",
    "/usr/bin/cloud-sql-proxy --unix-socket /tmp/ge-migrate.other --auto-iam-authn "
    "--impersonate-service-account ge-prod-migrator@other.iam.gserviceaccount.com "
    "other:us-east1:ge-prod-pg",
    "/usr/bin/cloud-sql-proxy --unix-socket /tmp/ge-migrate.W1PgQL --auto-iam-authn "
    "--impersonate-service-account ge-dev-migrator@proj.iam.gserviceaccount.com "
    f"{INSTANCE}",
    "bash -c set -o pipefail",
]


def _load():
    spec = importlib.util.spec_from_file_location("migrate_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_OPEN_SOCKETS: list[socket.socket] = []
_SOCKET_ROOTS: list[Path] = []


def _release_control_planes() -> None:
    while _OPEN_SOCKETS:
        _OPEN_SOCKETS.pop().close()
    while _SOCKET_ROOTS:
        shutil.rmtree(_SOCKET_ROOTS.pop(), ignore_errors=True)


@pytest.fixture(autouse=True)
def _released_control_planes():
    yield
    _release_control_planes()


def _control_plane(
    tmp_path: Path,
    *,
    live_socket: bool,
    instance: str = INSTANCE,
    pid: int | None = None,
):
    pid = os.getpid() if pid is None else pid
    """The files the prepare and proxy control-plane tasks write (%q-quoted)."""
    dev = tmp_path / "dev"
    (dev / ".terraform").mkdir(parents=True)
    root = Path(tempfile.mkdtemp(prefix="ge-sock-", dir="/tmp"))  # AF_UNIX path limit
    _SOCKET_ROOTS.append(root)
    (dev / ".terraform" / "ge-cloud-sql-target.env").write_text(
        f"GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME={INSTANCE}\n"
        "GE_DB_RUNTIME_USER=ge-dev-runtime@proj.iam\n"
        "GE_DB_MIGRATOR_USER=ge-dev-migrator@proj.iam\n"
    )
    (dev / ".terraform" / "ge-cloud-sql-proxy.identity").write_text(
        f"GE_CLOUD_SQL_PROXY_PID={pid}\nGE_CLOUD_SQL_PROXY_INSTANCE={instance}\n"
        f"GE_CLOUD_SQL_PROXY_SOCKET_ROOT={root}\n"
    )
    if live_socket:
        (root / instance).mkdir(parents=True)
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(root / instance / ".s.PGSQL.5432"))
        _OPEN_SOCKETS.append(sock)
    return dev, root


def test_an_explicit_migrator_url_wins(tmp_path):
    migrate = _load()
    url, source = migrate.choose_database_url(
        {"GE_MIGRATE_DATABASE_URL": "postgresql+asyncpg://m@/ge"},
        PS_LINES,
        RUNTIME,
        dev_dir=tmp_path,
    )
    assert (url, source) == ("postgresql+asyncpg://m@/ge", "GE_MIGRATE_DATABASE_URL")


def test_the_control_plane_proxy_identity_is_used_when_its_socket_is_live(tmp_path):
    """Macroscope (PR 279): `control-plane:db:proxy` runs without impersonation."""
    migrate = _load()
    dev, root = _control_plane(tmp_path, live_socket=True)
    url, source = migrate.choose_database_url({}, [], RUNTIME, dev_dir=dev)
    assert source == "control-plane proxy identity"
    assert url.startswith("postgresql+asyncpg://ge-dev-migrator%40proj.iam@/ge?host=")
    assert migrate.make_url(url).query["host"] == f"{root}/{INSTANCE}"


def test_a_dead_or_foreign_control_plane_proxy_is_ignored(tmp_path):
    """Codex/Macroscope (PR 279): a file-discovered proxy must match the .env target."""
    migrate = _load()
    dev, _ = _control_plane(tmp_path, live_socket=False)
    assert migrate.migrator_url_from_control_plane(dev, "ge", INSTANCE) is None
    dev, _ = _control_plane(tmp_path / "b", live_socket=True, instance="x:y:z")
    assert migrate.migrator_url_from_control_plane(dev, "ge", INSTANCE) is None
    dev, _ = _control_plane(tmp_path / "c", live_socket=True)
    assert migrate.migrator_url_from_control_plane(dev, "ge", "x:y:z") is None


def test_a_stale_proxy_record_is_rejected(tmp_path):
    """Codex (PR 279): a dead PID or a leftover plain file is not a live proxy."""
    migrate = _load()
    dev, root = _control_plane(tmp_path, live_socket=True, pid=2**22 + 7)
    assert migrate.migrator_url_from_control_plane(dev, "ge", INSTANCE) is None
    dev, root = _control_plane(tmp_path / "b", live_socket=False)
    (root / INSTANCE).mkdir(parents=True)
    (root / INSTANCE / ".s.PGSQL.5432").touch()  # plain file left behind
    assert migrate.migrator_url_from_control_plane(dev, "ge", INSTANCE) is None


def test_a_plain_host_env_url_is_never_redirected_to_a_proxy(tmp_path):
    """Greptile (PR 279): localhost in .env means localhost, whatever proxies run."""
    migrate = _load()
    dev, _ = _control_plane(tmp_path, live_socket=True)
    local = "postgresql+asyncpg://ge:ge@localhost:5432/ge"
    assert migrate.choose_database_url({}, PS_LINES, local, dev_dir=dev) == (
        local,
        "GE_API_DATABASE_URL",
    )


def test_urls_are_normalized_for_alembic_and_the_preflight_keeps_the_driver():
    """Codex/Greptile (PR 279): bare postgresql:// and libpq options survive."""
    migrate = _load()
    sync = "postgresql://m:pw@h/ge?sslmode=require"
    assert migrate.alembic_url(sync) == "postgresql+psycopg://m:pw@h/ge?sslmode=require"
    assert migrate.preflight_is_async(sync) is False
    assert migrate.preflight_is_async("postgresql+asyncpg://m@/ge") is True
    assert (
        migrate.alembic_url("postgresql+asyncpg://m@/ge")
        == "postgresql+asyncpg://m@/ge"
    )


def test_process_discovery_is_pinned_to_the_env_instance(tmp_path):
    """Macroscope/Greptile (PR 279): a migrator proxy for another instance must lose."""
    migrate = _load()
    url, source = migrate.choose_database_url({}, PS_LINES, RUNTIME, dev_dir=tmp_path)
    assert source == "running migrator proxy"
    assert url == (
        "postgresql+asyncpg://ge-dev-migrator%40proj.iam@/ge"
        "?host=%2Ftmp%2Fge-migrate.W1PgQL%2Fproj%3Aus-east1%3Age-dev-pg"
    )
    only_foreign = [PS_LINES[0], PS_LINES[1]]
    assert migrate.choose_database_url({}, only_foreign, RUNTIME, dev_dir=tmp_path) == (
        RUNTIME,
        "GE_API_DATABASE_URL",
    )


def test_the_refusal_says_what_to_do():
    migrate = _load()
    message = migrate.refusal("ge-dev-runtime@proj.iam")
    assert "ge-dev-runtime@proj.iam cannot create tables" in message
    assert "control-plane:db:proxy" in message and "GE_MIGRATE_DATABASE_URL" in message


def test_nothing_is_migrated_when_no_database_was_named(monkeypatch, tmp_path) -> None:
    """There is no default database any more: with neither the app's URL nor the
    migrator's own set, the script refuses rather than hand Alembic an empty target."""
    from ge_api.settings import DatabaseNotConfigured, get_api_settings

    migrate = _load()
    monkeypatch.delenv("GE_API_DATABASE_URL", raising=False)
    monkeypatch.delenv(migrate.MIGRATOR_URL_ENV, raising=False)
    monkeypatch.chdir(tmp_path)  # no `.env` to read either
    get_api_settings.cache_clear()
    try:
        with pytest.raises(DatabaseNotConfigured):
            migrate.starting_database_url({})
        # The migrator's own URL needs no starting point from the app.
        assert migrate.starting_database_url({migrate.MIGRATOR_URL_ENV: "x"}) == ""
    finally:
        get_api_settings.cache_clear()


def test_a_live_control_plane_is_released_with_its_socket_and_directory(tmp_path):
    _, root = _control_plane(tmp_path, live_socket=True)
    sock = _OPEN_SOCKETS[-1]

    _release_control_planes()

    assert sock.fileno() == -1
    assert not root.exists()


def test_an_in_process_runtime_url_still_finds_the_migrator(tmp_path):
    """Review (in-process Cloud SQL): a host-less URL names no instance, so the
    instance comes from GE_API_CLOUD_SQL_INSTANCE and discovery still runs."""
    migrate = _load()
    in_process = "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
    url, source = migrate.choose_database_url(
        {}, PS_LINES, in_process, dev_dir=tmp_path, cloud_sql_instance=INSTANCE
    )
    assert source == "running migrator proxy"
    assert url.startswith("postgresql+asyncpg://ge-dev-migrator%40proj.iam@/ge")


def test_the_resolver_reads_the_configured_instance_itself(monkeypatch, tmp_path):
    """Codex (PR 583): migrations_report called the resolver without the instance,
    so `migrate:status` never looked for the migrator behind a host-less URL."""
    from ge_api.settings import get_api_settings

    migrate = _load()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GE_API_CLOUD_SQL_INSTANCE", INSTANCE)
    get_api_settings.cache_clear()
    try:
        in_process = "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
        url, source = migrate.choose_database_url(
            {}, PS_LINES, in_process, dev_dir=tmp_path
        )
        assert source == "running migrator proxy"
        local = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_x"
        assert migrate.choose_database_url({}, PS_LINES, local, dev_dir=tmp_path) == (
            local,
            "GE_API_DATABASE_URL",
        )
    finally:
        get_api_settings.cache_clear()


def test_a_host_less_url_without_an_instance_is_migrated_as_written(
    monkeypatch, tmp_path, capsys
):
    """Codex (PR 583): a local Unix-socket URL was refused as if it were Cloud SQL."""
    from ge_api.settings import get_api_settings

    class ReachedPreflight(Exception):
        """The script got past the Cloud SQL refusal to its privilege check."""

    def preflight(url: str):
        """Stop at the privilege check instead of connecting."""
        raise ReachedPreflight(url)

    migrate = _load()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(migrate.MIGRATOR_URL_ENV, raising=False)
    monkeypatch.delenv("GE_API_CLOUD_SQL_INSTANCE", raising=False)
    monkeypatch.setenv("GE_API_DATABASE_URL", "postgresql+asyncpg://m@/ge")
    monkeypatch.setattr(migrate, "_process_lines", lambda: [])
    monkeypatch.setattr(migrate, "schema_access", preflight)
    get_api_settings.cache_clear()
    try:
        with pytest.raises(ReachedPreflight):
            migrate.main()
        out = capsys.readouterr().out
        assert "migrating local socket/ge (GE_API_DATABASE_URL)" in out
    finally:
        get_api_settings.cache_clear()


def test_an_explicit_migrator_url_is_not_read_as_cloud_sql(monkeypatch, tmp_path):
    """Codex (PR 586): with an instance configured, a host-less GE_MIGRATE_DATABASE_URL
    was refused as the runtime URL; only the runtime URL may be read as Cloud SQL."""
    from ge_api.settings import get_api_settings

    class ReachedPreflight(Exception):
        """The script got past the Cloud SQL refusal to its privilege check."""

    def preflight(url: str):
        """Stop at the privilege check instead of connecting."""
        raise ReachedPreflight(url)

    migrate = _load()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GE_API_CLOUD_SQL_INSTANCE", INSTANCE)
    monkeypatch.setenv(
        migrate.MIGRATOR_URL_ENV, "postgresql+asyncpg://m@/ge_test_local"
    )
    monkeypatch.setattr(migrate, "schema_access", preflight)
    get_api_settings.cache_clear()
    try:
        with pytest.raises(ReachedPreflight):
            migrate.main()
    finally:
        get_api_settings.cache_clear()


def test_migrate_runs_alembic_upgrade_heads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """migrate.py invokes `alembic upgrade heads` (never singular `head`)."""
    import subprocess

    from ge_api.settings import get_api_settings

    migrate = _load()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        migrate.MIGRATOR_URL_ENV, "postgresql+psycopg://m@localhost:5432/ge"
    )
    monkeypatch.setattr(migrate, "_process_lines", lambda: [])
    monkeypatch.setattr(migrate, "schema_access", lambda _url: ("m", True))
    monkeypatch.setattr(migrate, "converge_zero_publication", lambda _url: None)
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record each subprocess command without invoking Alembic."""
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(migrate.subprocess, "run", fake_run)
    get_api_settings.cache_clear()
    try:
        assert migrate.main() == 0
    finally:
        get_api_settings.cache_clear()
    assert commands == [["alembic", "upgrade", "heads"], ["alembic", "current"]]


@pytest.mark.parametrize(
    ("destination", "head_revisions", "expected"),
    [
        ("a2", ("a2",), True),
        (("a2",), ("a2",), True),
        (("b2",), ("b2",), True),
        (("a2", "b2"), ("a2", "b2"), True),
        (("b2", "a2"), ("a2", "b2"), True),
        ("a2", ("a2", "b2"), False),
        ("-1", ("a2", "b2"), False),
        ("a1", ("a2",), False),
    ],
)
def test_env_targets_head_matches_single_and_multi_head_targets(
    destination: str | tuple[str, ...],
    head_revisions: tuple[str, ...],
    expected: bool,
) -> None:
    """env.py enables per-revision transactions for head and heads targets only."""
    import ast

    env_path = Path(__file__).resolve().parents[1] / "migrations" / "env.py"
    tree = ast.parse(env_path.read_text(), str(env_path))
    fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_targets_head"
    )

    class _Ctx:
        """Minimal Alembic context stand-in for _targets_head."""

        @staticmethod
        def get_revision_argument() -> str | tuple[str, ...]:
            """Return the requested target revision(s)."""
            return destination

        @staticmethod
        def get_head_revisions() -> tuple[str, ...]:
            """Return the effective head revisions."""
            return head_revisions

    ns: dict[str, object] = {"context": _Ctx()}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(env_path), "exec"), ns)
    targets_head = ns["_targets_head"]
    assert callable(targets_head)
    assert targets_head() is expected
