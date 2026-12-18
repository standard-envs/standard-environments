"""restore.sh: a dump restores only into a new local ge_test_* database."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RESTORE = ROOT / "infra" / "db-dumps" / "restore.sh"

# psql and pg_restore as restore.sh calls them: each logs its arguments.
FAKE = """#!/bin/sh
if [ -n "${PGPORT-}${PGHOSTADDR-}${PGSERVICE-}${PGSERVICEFILE-}" ]; then
  echo "inherited destination" >>"$FAKE_LOG"
fi
echo "$(basename "$0") $*" >>"$FAKE_LOG"
case "$*" in *alembic_version*) echo 183b1c2d3e4f ;; esac
"""


@pytest.fixture
def tools(
    tmp_path: Path, script_env: Callable[[dict[str, str]], dict[str, str]]
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("psql", "pg_restore"):
        (bin_dir / tool).write_text(FAKE)
        (bin_dir / tool).chmod(0o755)
    (tmp_path / "night.dump").write_bytes(b"PGDMP")
    return script_env(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(tmp_path / "calls"),
        }
    )


def _restore(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(RESTORE), *args], env=env, capture_output=True, text=True
    )


def test_a_dump_restores_into_a_new_ge_test_database(
    tools: dict[str, str], tmp_path: Path
) -> None:
    done = _restore(tools, str(tmp_path / "night.dump"), "ge_test_drill")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "183b1c2d3e4f"
    calls = (tmp_path / "calls").read_text().splitlines()
    untrusted_idx = next(
        i for i, call in enumerate(calls) if "pg_available_extension_versions" in call
    )
    list_idx = next(
        i
        for i, call in enumerate(calls)
        if call == "pg_restore --list" or call.startswith("pg_restore --list ")
    )
    create_idx = next(
        i for i, call in enumerate(calls) if "create database ge_test_drill" in call
    )
    restore_idx = next(
        i
        for i, call in enumerate(calls)
        if call.startswith(
            "pg_restore --dbname=postgresql://ge:ge@localhost:5432/ge_test_drill "
        )
    )
    head_idx = next(i for i, call in enumerate(calls) if "alembic_version" in call)
    assert untrusted_idx < list_idx < create_idx < restore_idx < head_idx
    untrusted_sql = "\n".join(calls[untrusted_idx:list_idx])
    assert "v.superuser" in untrusted_sql
    assert "NOT v.trusted" in untrusted_sql


def test_every_psql_call_skips_the_startup_file(
    tools: dict[str, str], tmp_path: Path
) -> None:
    """No psql call in the restore reads the user's .psqlrc."""
    for name in ("psql", "pg_restore"):
        (tmp_path / "bin" / name).write_text(
            '#!/bin/sh\nfor a; do case "$a" in -*) o="$o $a" ;; esac; done\n'
            f'echo "{name}$o" >>"$FAKE_LOG"\n'
            'case "$*" in *alembic_version*) echo 183b1c2d3e4f ;; esac\n'
        )

    done = _restore(tools, str(tmp_path / "night.dump"), "ge_test_drill")

    assert done.returncode == 0, done.stderr
    psql = [c for c in (tmp_path / "calls").read_text().splitlines() if c[:4] == "psql"]
    assert len(psql) == 3
    for call in psql:
        shorts = [w[1:] for w in call.split()[1:] if not w.startswith("--")]
        assert any(w.isalpha() and "X" in w for w in shorts), call


def test_restore_pins_archive_across_symlink_rotation(
    tmp_path: Path, script_env: Callable[[dict[str, str]], dict[str, str]]
) -> None:
    """Rotating the current symlink between --list and restore keeps the same dump."""
    gen1 = tmp_path / "gen1"
    gen2 = tmp_path / "gen2"
    gen1.mkdir()
    gen2.mkdir()
    (gen1 / "ge.dump").write_text("GEN1-ARCHIVE")
    (gen2 / "ge.dump").write_text("GEN2-ARCHIVE")
    current = tmp_path / "current"
    current.symlink_to(gen1)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_psql = f"""#!/bin/sh
case "$*" in
  *"create database"*)
    ln -s "{gen2}" "{tmp_path / "current.new"}"
    python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' \\
      "{tmp_path / "current.new"}" "{current}"
    rm -rf "{gen1}"
    ;;
  *alembic_version*)
    echo 183b1c2d3e4f
    ;;
esac
"""
    fake_restore = """#!/bin/sh
for last; do :; done
if [ -f "$last" ]; then
  payload="$(cat "$last")"
else
  payload="$(cat)"
fi
case "$*" in
  *"--list"*) printf 'list:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
  *) printf 'restore:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
esac
"""
    (bin_dir / "psql").write_text(fake_psql)
    (bin_dir / "psql").chmod(0o755)
    (bin_dir / "pg_restore").write_text(fake_restore)
    (bin_dir / "pg_restore").chmod(0o755)

    env = script_env(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "ARCHIVE_LOG": str(tmp_path / "archives"),
        }
    )
    done = _restore(env, str(current / "ge.dump"), "ge_test_rotate")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "archives").read_text().splitlines() == [
        "list:GEN1-ARCHIVE",
        "restore:GEN1-ARCHIVE",
    ]


def test_restore_pins_archive_without_copying_across_filesystems(
    tmp_path: Path,
    script_env: Callable[[dict[str, str]], dict[str, str]],
) -> None:
    """Pinning across filesystems never copies the archive into ~/.cache."""
    gen1 = tmp_path / "gen1"
    gen2 = tmp_path / "gen2"
    gen1.mkdir()
    gen2.mkdir()
    (gen1 / "ge.dump").write_text("GEN1-EXTERNAL")
    (gen2 / "ge.dump").write_text("GEN2-EXTERNAL")
    current = tmp_path / "current"
    current.symlink_to(gen1)
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Simulate an external backup volume where hard-linking into ~/.cache fails (EXDEV).
    (bin_dir / "ln").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "ln").chmod(0o755)
    (bin_dir / "cp").write_text(
        '#!/bin/sh\necho "restore.sh must not copy dump" >&2\nexit 99\n'
    )
    (bin_dir / "cp").chmod(0o755)
    fake_psql = f"""#!/bin/sh
case "$*" in
  *"create database"*)
    python3 -c '
import os, sys
os.symlink(sys.argv[1], sys.argv[2])
os.replace(sys.argv[2], sys.argv[3])
' "{gen2}" "{tmp_path / "current.new"}" "{current}"
    rm -rf "{gen1}"
    ;;
  *alembic_version*)
    echo 183b1c2d3e4f
    ;;
esac
"""
    fake_restore = """#!/bin/sh
payload="$(cat)"
case "$*" in
  *"--list"*) printf 'list:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
  *) printf 'restore:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
esac
"""
    (bin_dir / "psql").write_text(fake_psql)
    (bin_dir / "psql").chmod(0o755)
    (bin_dir / "pg_restore").write_text(fake_restore)
    (bin_dir / "pg_restore").chmod(0o755)

    env = script_env(
        {
            "HOME": str(fake_home),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "ARCHIVE_LOG": str(tmp_path / "archives"),
        }
    )
    done = _restore(env, str(current / "ge.dump"), "ge_test_external")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "archives").read_text().splitlines() == [
        "list:GEN1-EXTERNAL",
        "restore:GEN1-EXTERNAL",
    ]


def test_restore_refuses_missing_python3_before_creating_database(
    tmp_path: Path,
) -> None:
    """Missing python3 fails upfront before creating the target database."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("awk", "basename", "bash", "mkdir", "mktemp", "rm"):
        resolved = shutil.which(tool)
        assert resolved is not None, f"missing host tool {tool}"
        (bin_dir / tool).symlink_to(resolved)
    for tool in ("psql", "pg_restore"):
        (bin_dir / tool).write_text(FAKE)
        (bin_dir / tool).chmod(0o755)
    dump = tmp_path / "night.dump"
    dump.write_bytes(b"PGDMP")
    env = {
        "HOME": str(tmp_path),
        "PATH": str(bin_dir),
        "FAKE_LOG": str(tmp_path / "calls"),
    }
    done = _restore(env, str(dump), "ge_test_missing_py")
    assert done.returncode == 2
    assert "python3" in done.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("port", ["", ":5432"])
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_restore_ignores_libpq_destination_overrides(
    tools: dict[str, str], tmp_path: Path, host: str, port: str
) -> None:
    """Neither a direct override nor a service can redirect a local restore."""
    service = tmp_path / "pg_service.conf"
    service.write_text("[other]\nhostaddr=192.0.2.2\n")
    server = f"postgresql://ge@{host}{port}"
    tools.update(
        GE_DB_DUMP_RESTORE_SERVER=server,
        PGPORT="6543",
        PGHOSTADDR="192.0.2.1",
        PGSERVICE="other",
        PGSERVICEFILE=str(service),
    )
    done = _restore(tools, str(tmp_path / "night.dump"))

    assert done.returncode == 0, done.stderr
    calls = (tmp_path / "calls").read_text()
    assert "inherited destination" not in calls
    assert calls.count(f"{server}/postgres") == 2
    assert calls.count(f"{server}/ge_test_restore") == 2


@pytest.mark.parametrize("name", ["ge", "postgres", "ge_test", "ge_test_x; drop"])
def test_anything_but_a_ge_test_database_is_refused(
    tools: dict[str, str], tmp_path: Path, name: str
) -> None:
    done = _restore(tools, str(tmp_path / "night.dump"), name)

    assert done.returncode == 2
    assert "is not a ge_test_* database" in done.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    "server",
    [
        "postgresql://ge:ge@10.0.0.5:5432",
        "postgresql://ge@db.example.com",
        "postgresql://ge@/?host=/tmp/proxy/general-envs-poc-20260824:us-east1:ge-dev-pg",
    ],
)
def test_only_a_local_server_is_restored_into(
    tools: dict[str, str], tmp_path: Path, server: str
) -> None:
    """#533 review: an inherited server URL must not carry a dump onto a remote host."""
    tools["GE_DB_DUMP_RESTORE_SERVER"] = server

    done = _restore(tools, str(tmp_path / "night.dump"), "ge_test_drill")

    assert done.returncode == 2
    assert "not a local server" in done.stderr
    assert not (tmp_path / "calls").exists()
