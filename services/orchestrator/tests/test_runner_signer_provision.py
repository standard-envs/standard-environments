"""Exercise Git's real private-fork URL rewriting used by production frozen setup."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ge_core.git_cmd import GIT_NO_AUTO_MAINTENANCE


@pytest.mark.parametrize("owner", ["standard-envs", "davidbzyk"])
@pytest.mark.parametrize("suffix", ["", ".git"])
def test_frozen_harbor_urls_use_the_vm_read_only_identity(tmp_path, suffix, owner):
    """uv.lock and controller bundles spell the same fork with different suffixes."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    content = script.read_text().split("cat >\"${config}/gitconfig\" <<'EOF'\n", 1)[1]
    config = tmp_path / "gitconfig"
    config.write_text(content.split("\nEOF", 1)[0] + "\n")
    result = subprocess.run(
        [
            "git",
            "ls-remote",
            "--get-url",
            f"https://github.com/{owner}/harbor-patches" + suffix,
        ],
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert (
        result.stdout.strip()
        == "git@ge-runner-harbor:standard-envs/harbor-patches" + suffix
    )


def _git(path, *args):
    """Run real Git only within the isolated seed and bare source fixtures."""
    return subprocess.check_output(
        ["git", *GIT_NO_AUTO_MAINTENANCE, "-C", str(path), *args], text=True
    ).strip()


def test_provision_trust_allows_shared_worktree_clone_only(tmp_path):
    """Real Git accepts the installed worktree's admin directory for signer clones."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "test@example.test")
    _git(seed, "config", "user.name", "Test")
    (seed / "reviewed").write_text("reviewed source")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "reviewed revision")
    source = tmp_path / "source.git"
    _git(tmp_path, "clone", "--bare", "-q", str(seed), str(source))
    release = tmp_path / "release"
    _git(source, "worktree", "add", "--quiet", "--detach", str(release), "HEAD")
    system = tmp_path / "system.gitconfig"
    env = {
        **os.environ,
        "GIT_CONFIG_SYSTEM": str(system),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "0",
        "RELEASE": str(release),
    }
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    trust = script.read_text().split("git config --system --add safe.directory", 1)[1]
    trust = (
        "git config --system --add safe.directory"
        + trust.split("previous_release=", 1)[0]
    )
    subprocess.run(["bash", "-ec", trust], env=env, check=True, capture_output=True)
    env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
    snapshot = tmp_path / "snapshot"
    result = subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--shared",
            "--no-checkout",
            str(release),
            str(snapshot),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert _git(snapshot, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    refused = subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--no-checkout",
            str(seed),
            str(tmp_path / "foreign"),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0 and "dubious ownership" in refused.stderr


def test_provision_sync_uses_reviewed_candidate_python_version(tmp_path):
    """The actual uv command follows the reviewed checkout's interpreter pin."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    sync = (
        "/opt/ge-runner/bin/uv sync"
        + script.read_text()
        .split("/opt/ge-runner/bin/uv sync", 1)[1]
        .split("# Reuse", 1)[0]
    )
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / ".python-version").write_text("3.15.1\n")
    calls, uv = tmp_path / "calls", tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{calls}"\n')
    uv.chmod(0o755)
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\n" + sync.replace("/opt/ge-runner/bin/uv", str(uv)),
        ],
        env={**os.environ, "RELEASE": str(candidate)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == [
        "sync",
        "--project",
        str(candidate),
        "--package",
        "ge-orchestrator",
        "--frozen",
        "--no-dev",
        "--python",
        "3.15.1",
        "--compile-bytecode",
        "--quiet",
    ]


def test_provision_precompiles_the_signers_read_only_sources(tmp_path):
    """2026-10-07: the signer cannot write bytecode into its release, so every start
    recompiled ge_api (117 of 130 s) and outran systemd's 120-second start deadline."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    step = script.read_text().split("# Precompile", 1)[1].split("\n", 1)[1]
    step = step.split("git config --system", 1)[0]
    release = tmp_path / "release"
    module = release / "services" / "api" / "src" / "ge_api" / "schemas.py"
    module.parent.mkdir(parents=True)
    module.write_text("VALUE = 1\n")
    core = release / "packages" / "ge-core" / "src" / "ge_core" / "__init__.py"
    core.parent.mkdir(parents=True)
    core.write_text("")
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / ".venv" / "bin" / "python").symlink_to(sys.executable)
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\numask 077\n" + step],
        env={**os.environ, "RELEASE": str(release)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    (compiled,) = (module.parent / "__pycache__").glob("schemas.*.pyc")
    assert compiled.stat().st_mode & 0o044 == 0o044


def test_existing_source_imports_new_reviewed_seed_revision(tmp_path):
    """An existing bare source receives the reviewed seed before worktree creation."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "test@example.test")
    _git(seed, "config", "user.name", "Test")
    (seed / "reviewed").write_text("first revision")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "first revision")
    source = tmp_path / "source.git"
    _git(tmp_path, "clone", "--bare", "-q", str(seed), str(source))
    (seed / "reviewed").write_text("updated reviewed revision")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "updated reviewed revision")
    revision = _git(seed, "rev-parse", "HEAD")
    absent = subprocess.run(
        ["git", "-C", str(source), "cat-file", "-e", revision],
        capture_output=True,
    )
    assert absent.returncode != 0
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    setup = script.read_text().split(
        'revision=$(git -C "${RELEASE}" rev-parse HEAD)', 1
    )[1]
    setup = (
        'revision=$(git -C "${RELEASE}" rev-parse HEAD)'
        + setup.split("curl -fsSL", 1)[0]
    )
    pool = tmp_path / "releases"
    python_install = tmp_path / "python-install"
    python_install.mkdir()
    setup = setup.replace("/srv/ge-runner-source.git", str(source))
    setup = setup.replace("/srv/ge-runner-releases", str(pool))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + setup],
        env={
            **os.environ,
            "RELEASE": str(seed),
            "GIT_CONFIG_NOSYSTEM": "1",
            "releases": str(pool),
            "UV_PYTHON_INSTALL_DIR": str(python_install),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert _git(source, "cat-file", "-t", revision) == "commit"
    assert _git(pool / revision, "rev-parse", "HEAD") == revision
    assert (pool / revision / "reviewed").read_text() == "updated reviewed revision"


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
def test_provision_restarts_running_signer_with_updated_unit(provision_activation_host):
    """Installing a new unit updates the already-running signer process too."""
    executable, env, current, _, installed, active, calls, _ = provision_activation_host
    env["FAIL_CANDIDATE"] = "0"
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert (
        active.read_text()
        == (Path(env["here"]) / "ge-runner-image-builder.service").read_text()
    )
    assert current.resolve() == Path(env["RELEASE"])
    assert {unit.name for unit in installed.iterdir()} == {
        "ge-runner-image-builder.service",
        "multi-user.target.wants",
    }
    assert calls.read_text().splitlines() == [
        "is-active --quiet ge-runner-image-builder",
        _INVOCATION_QUERY,
        "daemon-reload",
        "enable ge-runner-image-builder",
        "restart ge-runner-image-builder",
        "uv cache prune",
    ]
    assert _wanted(installed).is_symlink()
    assert not list(Path(env["cache"]).glob("signer-*"))


_INVOCATION_QUERY = "show -p InvocationID --value ge-runner-image-builder"


def _call(step):
    """The systemctl call the fake logs for a replay step name."""
    if step == "show":
        return _INVOCATION_QUERY
    return step if step == "daemon-reload" else f"{step} ge-runner-image-builder"


def _on_host(text, root):
    """Point provision.sh's host paths at the activation fixture's folders."""
    text = text.replace("/srv/ge-runner-release", str(root / "current"))
    text = text.replace("/etc/systemd/system", str(root / "installed"))
    text = text.replace("/run/systemd/system", str(root / "runtime"))
    text = text.replace("/opt/ge-runner/bin/uv", str(root / "bin" / "uv"))
    if sys.platform != "darwin":
        return text
    # macOS find has no -printf, so a shell prints each link and its target.
    link = """-exec sh -c 'printf "%s %s\\n" "$1" "$(readlink "$1")"' sh {} \\;"""
    return text.replace("mv -Tf ", "mv -fh ").replace(r"-printf '%p %l\n'", link)


@pytest.fixture
def provision_activation_host(tmp_path):
    """Run the actual activation transaction with old checkout and installed units."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    content = script.read_text()
    marker = (
        "previous_release="
        if "previous_release=" in content
        else 'ln -sfn "${RELEASE}"'
    )
    recovery = content.split("flock 9\n", 1)[1].split("id ge-runner-builder", 1)[0]
    loop = content.index("ge-runner-release.timer ge-runner-release.service; do")
    legacy = content[content.rindex("\n", 0, loop) + 1 :].split("\ndone\n", 1)[0]
    activation = recovery + legacy + "\ndone\n" + marker + content.split(marker, 1)[1]
    old, candidate = tmp_path / "old", tmp_path / "candidate"
    old.mkdir()
    candidate.mkdir()
    current = tmp_path / "current"
    current.symlink_to(old)
    installed, units, cache, bindir, runtime = (
        tmp_path / name for name in ("installed", "units", "cache", "bin", "runtime")
    )
    for directory in (installed, units, cache, bindir, runtime):
        directory.mkdir()
    for name in (
        "ge-runner-image-builder.service",
        "ge-runner-release.service",
        "ge-runner-release.timer",
    ):
        if name == "ge-runner-image-builder.service":
            (installed / name).write_text("previous " + name)
            (units / name).write_text((script.parent / name).read_text())
        else:
            (units / name).write_text("candidate legacy " + name)
    calls, active = tmp_path / "calls", tmp_path / "active"
    active.write_text((installed / "ge-runner-image-builder.service").read_text())
    invocation = tmp_path / "invocation"
    invocation.write_text("prior\n")
    unit = installed / "ge-runner-image-builder.service"
    wanted = _wanted(installed)
    wanted.parent.mkdir()
    wanted.symlink_to(unit)
    control = bindir / "systemctl"
    control.write_text(
        "#!/bin/sh\n"
        # No legacy release units are loaded on the host any more.
        'if [ "$1" = cat ]; then exit 1; fi\n'
        f'echo "$*" >> "{calls}"\n'
        'if [ "$1" = is-active ]; then\n'
        '  if [ "${FAIL_ACTIVITY_QUERY:-0}" = 1 ]; then exit 1; fi\n'
        "  state=active code=0\n"
        f'  if [ ! -f "{active}" ]; then state=inactive code=4\n'
        f'  elif grep -qx stopped "{active}"; then state=inactive code=3\n'
        f'  elif grep -qxE "failed|activating" "{active}"; then\n'
        f'    state=$(cat "{active}") code=3\n'
        "  fi\n"
        '  [ "$2" = --quiet ] || echo "$state"\n'
        '  exit "$code"\n'
        "fi\n"
        'if [ "$1" = show ]; then\n'
        '  if [ "${FAIL_INVOCATION_QUERY:-0}" = 1 ]; then exit 1; fi\n'
        f'  exec cat "{invocation}"\n'
        "fi\n"
        'if [ "$1" = "${FAIL_RECOVERY:-}" ] && '
        f'[ "$(readlink "{current}")" != "$RELEASE" ]; then exit 1; fi\n'
        'if [ "$1" = "${FAIL_STEP:-}" ] && '
        f'[ "$(grep -c "^$1" "{calls}")" = 1 ]; then exit 1; fi\n'
        # Like systemd: enable and disable need the unit file, disable removes every
        # persistent link to it, and stop needs it loaded.
        'if [ "$1" = enable ]; then\n'
        f'  [ -f "{unit}" ] || exit 1\n'
        f'  exec {shutil.which("ln")} -sfn "{unit}" "{wanted}"\n'
        "fi\n"
        'if [ "$1" = disable ]; then\n'
        f'  [ -f "{unit}" ] || exit 1\n'
        f'  exec {shutil.which("find")} "{installed}" -type l '
        f"-lname '*{unit.name}' -delete\n"
        "fi\n"
        'if [ "$1" = stop ]; then\n'
        f'  [ -f "{unit}" ] || [ -f "{active}" ] || exit 5\n'
        f'  echo stopped > "{active}"\n'
        "fi\n"
        'if [ "$1" = restart ]; then\n'
        # Like systemd: every start attempt is a new invocation.
        f'  grep -c "^restart" "{calls}" > "{invocation}"\n'
        '  if [ "${FAIL_CANDIDATE:-1}" = 1 ] && '
        f'[ "$(readlink "{current}")" = "$RELEASE" ]; then\n'
        f'    echo stopped > "{active}"; exit 1\n'
        "  fi\n"
        f'  cp "{unit}" "{active}"\n'
        '  if [ -n "${AFTER_RESTART:-}" ] && '
        f'[ "$(readlink "{current}")" = "$RELEASE" ]; then\n'
        '    kill -"$AFTER_RESTART" "$PPID"\n'
        "  fi\n"
        "fi\n"
    )
    control.chmod(0o755)
    for name in ("ln", "mv"):
        link_step = bindir / name
        link_step.write_text(
            "#!/bin/sh\n"
            f'if [ "${{FAIL_STEP:-}}" = {name} ] && [ ! -e "$0.failed" ] && '
            f'case "$*" in *"{current}.new"*) true;; *) false;; esac; then\n'
            '  : > "$0.failed"; exit 1\n'
            "fi\n"
            f'PATH=${{PATH#*:}}; exec {name} "$@"\n'
        )
        link_step.chmod(0o755)
    uv = bindir / "uv"
    uv.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "${{UV_CACHE_DIR}}|$*" >> "{cache}/uv-calls"\n'
        f'echo "uv $*" >> "{calls}"\n'
        'exit "${FAIL_PRUNE:-0}"\n'
    )
    uv.chmod(0o755)
    executable = tmp_path / "activate.sh"
    executable.write_text(
        f"set -euo pipefail\ncd {tmp_path}\n" + _on_host(activation, tmp_path)
    )
    source = tmp_path / "source.git"
    _git(tmp_path, "init", "--bare", "-q", str(source))
    env = {
        **os.environ,
        "source": str(source),
        "releases": str(tmp_path / "releases"),
        "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
        "RELEASE": str(candidate),
        "here": str(units),
        "cache": str(cache),
        "UV_CACHE_DIR": str(cache / "uv"),
    }
    return executable, env, current, old, installed, active, calls, cache


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize("fail", [False, True])
def test_provision_owns_setup_through_cleanup_or_rollback(
    provision_activation_host, fail
):
    """Another installer cannot take the lock during setup, cleanup or rollback."""
    executable, env, current, old, _, _, calls, cache = provision_activation_host
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    prefix = script.read_text().split("releases=/srv/ge-runner-releases\n", 1)[1]
    setup = prefix.split("flock 9\n", 1)[0] + "flock 9\n"
    probe = """
if flock -n "$cache/provision.lock" true; then
  echo "unlocked" >&2
  exit 90
fi
"""
    for name in ("systemctl", "uv"):
        tool = executable.parent / "bin" / name
        tool.write_text(tool.read_text().replace("#!/bin/sh\n", "#!/bin/sh\n" + probe))
    result = subprocess.run(
        ["bash", "-ec", setup + probe + executable.read_text()],
        env={**env, "FAIL_CANDIDATE": str(int(fail))},
        capture_output=True,
        text=True,
    )
    assert result.returncode == int(fail), result.stderr
    assert "unlocked" not in result.stderr
    assert current.resolve() == (old if fail else Path(env["RELEASE"]))
    if fail:
        assert calls.read_text().count("restart ge-runner-image-builder") == 2
    else:
        assert "uv cache prune" in calls.read_text()
    subprocess.run(["flock", "-n", cache / "provision.lock", "true"], check=True)


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
def test_failed_provision_restores_previous_release_and_units(
    provision_activation_host,
):
    """A rejected ready check restores the prior checkout and signer unit."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert current.resolve() == old
    assert {unit.name for unit in installed.iterdir()} == {
        "ge-runner-image-builder.service",
        "multi-user.target.wants",
    }
    assert (
        installed / "ge-runner-image-builder.service"
    ).read_text() == "previous ge-runner-image-builder.service"
    assert active.read_text() == "previous ge-runner-image-builder.service"
    assert calls.read_text().splitlines() == [
        "is-active --quiet ge-runner-image-builder",
        _INVOCATION_QUERY,
        "daemon-reload",
        "enable ge-runner-image-builder",
        "restart ge-runner-image-builder",
        _INVOCATION_QUERY,
        "disable ge-runner-image-builder",
        "daemon-reload",
        "restart ge-runner-image-builder",
    ]
    assert _wanted(installed).is_symlink()
    assert not list(cache.glob("signer-*"))
    assert not (cache / "uv-calls").exists()


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("ln", []),
        ("mv", []),
        ("install", []),
        ("daemon-reload", ["daemon-reload"]),
        ("enable", ["daemon-reload", "enable ge-runner-image-builder"]),
    ],
)
def test_failed_unit_activation_restores_previous_release_and_units(
    provision_activation_host, step, expected
):
    """A failure before the restart rolls back; only a moved link restarts it."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    if step == "install":
        (Path(env["here"]) / "ge-runner-image-builder.service").unlink()
    env["FAIL_STEP"] = step
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "runner signer provision failed" in result.stderr
    assert "restored previous configuration" in result.stderr
    assert current.resolve() == old
    assert not Path(f"{current}.new").is_symlink()
    assert (
        installed / "ge-runner-image-builder.service"
    ).read_text() == "previous ge-runner-image-builder.service"
    assert active.read_text() == "previous ge-runner-image-builder.service"
    made = calls.read_text().splitlines()
    moved = step not in ("ln", "mv")
    assert ("restart ge-runner-image-builder" in made) == moved
    assert made == [
        "is-active --quiet ge-runner-image-builder",
        _INVOCATION_QUERY,
        *expected,
        _INVOCATION_QUERY,
        "disable ge-runner-image-builder",
        "daemon-reload",
        *(["restart ge-runner-image-builder"] if moved else []),
    ]
    assert _wanted(installed).is_symlink()
    assert not list(cache.glob("signer-*"))
    assert not (cache / "uv-calls").exists()


def _wanted(installed):
    """The fixture's multi-user.target.wants link that enabling the signer creates."""
    return installed / "multi-user.target.wants" / "ge-runner-image-builder.service"


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
def test_failed_first_install_leaves_no_enablement(provision_activation_host):
    """A rejected first install stops, disables and removes its candidate unit."""
    executable, env, current, _, installed, active, calls, cache = (
        provision_activation_host
    )
    current.unlink()
    (installed / "ge-runner-image-builder.service").unlink()
    _wanted(installed).unlink()
    active.unlink()
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1, result.stderr
    assert "restored previous configuration" in result.stderr
    assert not current.is_symlink()
    assert not [path for path in installed.rglob("*") if not path.is_dir()]
    assert not _wanted(installed).is_symlink()
    assert active.read_text() == "stopped\n"
    assert calls.read_text().splitlines() == [
        "daemon-reload",
        "enable ge-runner-image-builder",
        "restart ge-runner-image-builder",
        "stop ge-runner-image-builder",
        "disable ge-runner-image-builder",
        "daemon-reload",
    ]
    assert not list(cache.glob("signer-*"))


def _links(root):
    """Every symlink under root, by its path below root, with its target."""
    return {
        str(path.relative_to(root)): os.readlink(path)
        for path in root.rglob("*")
        if path.is_symlink()
    }


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize("form", ["enabled", "disabled", "runtime", "alias", "linked"])
def test_failed_update_restores_the_prior_unit_links(provision_activation_host, form):
    """Rollback recreates the prior links and unit form, never through enable."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    unit = installed / "ge-runner-image-builder.service"
    runtime = installed.parent / "runtime"
    previous = active.read_text()
    if form != "enabled":
        _wanted(installed).unlink()
    if form == "runtime":
        (runtime / "multi-user.target.wants").mkdir()
        (runtime / "multi-user.target.wants" / unit.name).symlink_to(unit)
    elif form == "alias":
        (installed / "ge-signer.service").symlink_to(unit.name)
    elif form == "linked":
        elsewhere = installed.parent / "linked" / unit.name
        elsewhere.parent.mkdir()
        unit.rename(elsewhere)
        unit.symlink_to(elsewhere)
    before = (_links(installed), _links(runtime))
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1, result.stderr
    assert current.resolve() == old
    assert (_links(installed), _links(runtime)) == before
    assert unit.read_text() == previous
    assert active.read_text() == previous
    assert calls.read_text().splitlines()[5:] == [
        _INVOCATION_QUERY,
        "disable ge-runner-image-builder",
        "daemon-reload",
        "restart ge-runner-image-builder",
    ]
    assert not list(cache.glob("signer-*"))


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize("step", ["restart", "ln"])
@pytest.mark.parametrize("form", ["masked", "dangling"])
def test_failed_install_restores_a_masked_or_dangling_unit(
    provision_activation_host, form, step
):
    """Rollback puts a masked or dangling unit link back as the same link."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    unit = installed / "ge-runner-image-builder.service"
    _wanted(installed).unlink()
    unit.unlink()
    target = "/dev/null" if form == "masked" else installed.parent / "gone" / unit.name
    unit.symlink_to(target)
    active.write_text("stopped\n")
    # Debian's GNU install replaces a link to /dev/null, which uutils refuses.
    # Ubuntu ships GNU install as gnuinstall.
    gnu = shutil.which("gnuinstall") or shutil.which("install")
    tool = executable.parent / "bin" / "install"
    tool.write_text(f'#!/bin/sh\nexec {gnu} "$@"\n')
    tool.chmod(0o755)
    if step == "ln":
        env["FAIL_STEP"] = "ln"
    before = _links(installed)
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1, result.stderr
    assert current.resolve() == old
    assert _links(installed) == before
    assert active.read_text() == "stopped\n"
    replaced = [
        "daemon-reload",
        "enable ge-runner-image-builder",
        "restart ge-runner-image-builder",
        "stop ge-runner-image-builder",
        "disable ge-runner-image-builder",
    ]
    assert calls.read_text().splitlines() == [
        "is-active --quiet ge-runner-image-builder",
        *(replaced if step == "restart" else []),
        "daemon-reload",
    ]
    assert not list(cache.glob("signer-*"))


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize(
    ("signal", "step", "first_install"),
    [
        ("TERM", "install", False),
        ("HUP", "daemon-reload", False),
        ("INT", "daemon-reload", False),
        ("TERM", "daemon-reload", True),
        ("KILL", "daemon-reload", False),
    ],
)
def test_interrupted_activation_restores_the_recorded_state(
    provision_activation_host, signal, step, first_install
):
    """A signal mid-activation rolls back; a kill leaves the record for the retry."""
    executable, env, current, old, installed, active, _, cache = (
        provision_activation_host
    )
    unit = installed / "ge-runner-image-builder.service"
    previous = unit.read_text()
    if first_install:
        current.unlink()
        unit.unlink()
        _wanted(installed).unlink()
        active.unlink()
    tool = executable.parent / "bin" / ("install" if step == "install" else "systemctl")
    original = (
        tool.read_text()
        if tool.exists()
        else f'#!/bin/sh\nexec {shutil.which("install")} "$@"\n'
    )
    argument = "-m" if step == "install" else step
    interrupt = (
        f'if [ "$(readlink "{current}")" = "$RELEASE" ] && '
        f'[ "$1" = "{argument}" ]; then\n'
        f'  kill -{signal} "$PPID"; exit 0\n'
        "fi\n"
    )
    tool.write_text(original.replace("#!/bin/sh\n", "#!/bin/sh\n" + interrupt))
    tool.chmod(0o755)
    # Background test runners can ignore SIGINT. Model the attended install.
    result = subprocess.run(
        ["env", "--default-signal=INT", "bash", str(executable)],
        env={**env, "FAIL_CANDIDATE": "0"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stderr
    assert not (cache / "uv-calls").exists()
    if signal != "KILL":
        assert "runner signer provision failed" in result.stderr
    if signal == "KILL":
        assert result.returncode == -9
        assert current.resolve() == Path(env["RELEASE"])
        assert (cache / "signer-rollback").exists()
        tool.write_text(original)
        retry = subprocess.run(
            ["bash", str(executable)], env=env, capture_output=True, text=True
        )
        assert retry.returncode == 1, retry.stderr
        assert not (cache / "uv-calls").exists()
    assert not list(cache.glob("signer-*"))
    if first_install:
        assert not current.is_symlink()
        assert not unit.exists()
        assert not _wanted(installed).is_symlink()
    else:
        assert current.resolve() == old
        assert unit.read_text() == previous
        assert active.read_text() == previous
        assert _wanted(installed).is_symlink()


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize(
    ("prior", "signal", "fail_recovery"),
    [
        ("absent", "TERM", False),
        ("active", "TERM", False),
        ("stopped", "TERM", False),
        ("absent", "KILL", False),
        ("active", "KILL", False),
        ("absent", "TERM", True),
    ],
)
def test_interrupted_restart_restores_signer_activity(
    provision_activation_host, prior, signal, fail_recovery
):
    """Restore the running state even when recovery resumes on the next install."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    unit = installed / "ge-runner-image-builder.service"
    previous = unit.read_text()
    if prior == "absent":
        current.unlink()
        unit.unlink()
        _wanted(installed).unlink()
        active.unlink()
    elif prior == "stopped":
        active.write_text("stopped\n")
    recovery = "restart" if prior == "active" else "stop"
    marker = cache / "signer-rollback"
    result = subprocess.run(
        ["bash", str(executable)],
        env={
            **env,
            "FAIL_CANDIDATE": "0",
            "AFTER_RESTART": signal,
            "FAIL_RECOVERY": recovery if fail_recovery else "",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == (-9 if signal == "KILL" else 1), result.stderr
    if signal == "KILL" or fail_recovery:
        assert marker.exists()
        assert active.read_text() == (Path(env["here"]) / unit.name).read_text()
        calls.write_text("")
        # The retry's candidate fails too, after the replay restored the prior state.
        retry = subprocess.run(
            ["bash", str(executable)], env=env, capture_output=True, text=True
        )
        assert retry.returncode == 1, retry.stderr
        replay = {
            "absent": ["stop", "disable", "daemon-reload"],
            "active": ["show", "disable", "daemon-reload", "restart"],
        }[prior]
        assert calls.read_text().splitlines()[: len(replay)] == [
            _call(step) for step in replay
        ]
    assert active.read_text() == (previous if prior == "active" else "stopped\n")
    if prior == "absent":
        assert not current.is_symlink()
        assert not unit.exists()
        assert not _wanted(installed).is_symlink()
    else:
        assert current.resolve() == old
        assert unit.read_text() == previous
        assert _wanted(installed).is_symlink()
    assert not marker.exists()
    assert not (cache / "uv-calls").exists()


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize("signal", ["TERM", "KILL"])
def test_failed_rollback_restart_warns_and_frees_later_runs(
    provision_activation_host, signal
):
    """A prior signer that cannot restart warns once; the record no longer blocks."""
    executable, env, current, old, installed, active, _, cache = (
        provision_activation_host
    )
    unit = installed / "ge-runner-image-builder.service"
    previous = unit.read_text()
    marker = cache / "signer-rollback"
    env["FAIL_CANDIDATE"] = "0"
    first = subprocess.run(
        ["bash", str(executable)],
        env={**env, "AFTER_RESTART": signal, "FAIL_RECOVERY": "restart"},
        capture_output=True,
        text=True,
    )
    if signal == "TERM":
        assert first.returncode == 1, first.stderr
        assert "runner signer rollback restart failed" in first.stderr
        assert not marker.exists()
        assert current.resolve() == old
        assert unit.read_text() == previous
        assert _wanted(installed).is_symlink()
        return
    assert first.returncode == -9, first.stderr
    assert marker.exists()
    retry = subprocess.run(
        ["bash", str(executable)],
        env={**env, "FAIL_RECOVERY": "restart"},
        capture_output=True,
        text=True,
    )
    assert retry.returncode == 0, retry.stderr
    assert "runner signer rollback restart failed" in retry.stderr
    assert current.resolve() == Path(env["RELEASE"])
    assert active.read_text() == unit.read_text() != previous
    assert not marker.exists()


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize(
    ("failure", "unread", "stopped"),
    [
        ("enable", False, False),
        ("after-restart", False, True),
        ("after-restart", True, False),
    ],
)
def test_rollback_without_a_release_link_stops_only_a_process_the_install_started(
    provision_activation_host, failure, unread, stopped
):
    """With no release link, rollback stops a signer only on a new InvocationID."""
    executable, env, current, _, installed, active, calls, cache = (
        provision_activation_host
    )
    unit = installed / "ge-runner-image-builder.service"
    previous = unit.read_text()
    current.unlink()
    if failure == "enable":
        env["FAIL_STEP"] = "enable"
    else:
        env.update(FAIL_CANDIDATE="0", AFTER_RESTART="TERM")
    if unread:
        env["FAIL_INVOCATION_QUERY"] = "1"
    running = (
        Path(env["here"]) / unit.name if failure != "enable" else unit
    ).read_text()
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1, result.stderr
    assert "restored previous configuration" in result.stderr
    assert not current.is_symlink()
    assert unit.read_text() == previous
    assert _wanted(installed).is_symlink()
    assert active.read_text() == ("stopped\n" if stopped else running)
    replay = calls.read_text().splitlines()
    assert replay.count("stop ge-runner-image-builder") == stopped
    assert replay.count("restart ge-runner-image-builder") == (failure != "enable")
    assert not list(cache.glob("signer-*"))


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize("fail", [False, True])
def test_activation_replaces_a_stale_backup_link_instead_of_writing_through_it(
    provision_activation_host, fail
):
    """A backup symlink left by a killed cleanup is replaced, not written through."""
    executable, env, _, _, installed, _, _, cache = provision_activation_host
    unit = installed / "ge-runner-image-builder.service"
    previous = unit.read_text()
    external = executable.parent / "external.service"
    external.write_text("operator external unit")
    (cache / "signer-unit.previous").symlink_to(external)
    env["FAIL_CANDIDATE"] = str(int(fail))
    result = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )
    assert result.returncode == int(fail), result.stderr
    assert external.read_text() == "operator external unit"
    if fail:
        assert not unit.is_symlink()
        assert unit.read_text() == previous
    assert not list(cache.glob("signer-*"))


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
def test_locked_prefix_replays_a_killed_install_before_setup(
    provision_activation_host,
):
    """A rerun replays the record under the lock, before setup or prepare can fail."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    previous = active.read_text()
    killed = subprocess.run(
        ["bash", str(executable)],
        env={**env, "FAIL_CANDIDATE": "0", "AFTER_RESTART": "KILL"},
        capture_output=True,
        text=True,
    )
    assert killed.returncode == -9, killed.stderr
    assert current.resolve() == Path(env["RELEASE"])
    calls.write_text("")
    result = _run_locked_prefix(executable, env)
    assert result.returncode == 0, result.stderr
    assert current.resolve() == old
    assert (installed / "ge-runner-image-builder.service").read_text() == previous
    assert active.read_text() == previous
    assert _wanted(installed).is_symlink()
    assert calls.read_text().splitlines() == [
        _INVOCATION_QUERY,
        "disable ge-runner-image-builder",
        "daemon-reload",
        "restart ge-runner-image-builder",
    ]
    assert not list(cache.glob("signer-*"))


def _run_locked_prefix(executable, env):
    """Run provision.sh from its lock through setup's start, as prepare does."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    prefix = script.read_text().split("releases=/srv/ge-runner-releases\n", 1)[1]
    locked = prefix.split("id ge-runner-builder", 1)[0]
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + _on_host(locked, executable.parent)],
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
def test_replay_after_a_kill_before_the_link_moves_leaves_the_signer_serving(
    provision_activation_host,
):
    """A kill after the record but before any live change replays with no restart."""
    executable, env, current, old, installed, active, calls, cache = (
        provision_activation_host
    )
    previous = active.read_text()
    tool = executable.parent / "bin" / "ln"
    original = tool.read_text()
    kill = f'case "$*" in *"{current}.new"*) kill -KILL "$PPID"; exit 1;; esac\n'
    tool.write_text(original.replace("#!/bin/sh\n", "#!/bin/sh\n" + kill, 1))
    killed = subprocess.run(
        ["bash", str(executable)],
        env={**env, "FAIL_CANDIDATE": "0"},
        capture_output=True,
        text=True,
    )
    assert killed.returncode == -9, killed.stderr
    assert (cache / "signer-rollback").exists()
    tool.write_text(original)
    calls.write_text("")
    result = _run_locked_prefix(executable, env)
    assert result.returncode == 0, result.stderr
    assert current.resolve() == old
    assert active.read_text() == previous
    assert _wanted(installed).is_symlink()
    assert "restart ge-runner-image-builder" not in calls.read_text().splitlines()
    assert not list(cache.glob("signer-*"))


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
def test_successful_retry_reports_recovery_without_failure(provision_activation_host):
    """After a killed install, report recovery without declaring the retry failed."""
    executable, env, current, _, installed, active, _, cache = provision_activation_host
    env["FAIL_CANDIDATE"] = "0"
    killed = subprocess.run(
        ["bash", str(executable)],
        env={**env, "AFTER_RESTART": "KILL"},
        capture_output=True,
        text=True,
    )
    assert killed.returncode == -9, killed.stderr
    assert (cache / "signer-rollback").exists()

    retry = subprocess.run(
        ["bash", str(executable)], env=env, capture_output=True, text=True
    )

    assert retry.returncode == 0, retry.stderr
    assert current.resolve() == Path(env["RELEASE"])
    assert (
        active.read_text()
        == (installed / "ge-runner-image-builder.service").read_text()
    )
    assert _wanted(installed).is_symlink()
    assert not list(cache.glob("signer-*"))
    assert "restored previous configuration" in retry.stderr
    assert "failed" not in retry.stderr


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="Linux provision host")
@pytest.mark.parametrize(
    "state", ["query-error", "inactive", "unknown", "failed", "activating"]
)
def test_rollback_distinguishes_query_error_from_inactivity(
    provision_activation_host, state
):
    """A query error keeps a running signer; every exit-3 state records it stopped."""
    executable, env, current, old, _, active, calls, cache = provision_activation_host
    previous = active.read_text()
    running = state == "query-error"
    if state == "query-error":
        env["FAIL_ACTIVITY_QUERY"] = "1"
    elif state == "unknown":
        active.unlink()
    else:
        active.write_text("stopped\n" if state == "inactive" else state)

    result = subprocess.run(
        ["bash", str(executable)],
        env={**env, "FAIL_CANDIDATE": "1"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stderr
    assert current.resolve() == old
    assert active.read_text() == (previous if running else "stopped\n")
    steps = (
        ["show", "disable", "daemon-reload", "restart"]
        if running
        else ["stop", "disable", "daemon-reload"]
    )
    assert calls.read_text().splitlines()[4 + running :] == [
        _call(step) for step in steps
    ]
    assert not list(cache.glob("signer-*"))


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("prune_failed", [False, True])
def test_provision_prunes_uv_cache_only_after_success(
    provision_activation_host, failed, prune_failed
):
    """Execute the restart boundary; only a successful activation prunes its cache."""
    executable, env, current, _, installed, active, calls, cache = (
        provision_activation_host
    )
    current.unlink()
    (installed / "ge-runner-image-builder.service").unlink()
    _wanted(installed).unlink()
    active.unlink()
    env["FAIL_CANDIDATE"] = "1" if failed else "0"
    env["FAIL_PRUNE"] = "1" if prune_failed else "0"
    result = subprocess.run(
        ["bash", str(executable)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == int(failed), result.stderr
    if failed:
        assert not (cache / "uv-calls").exists()
        assert not current.is_symlink()
        assert active.read_text() == "stopped\n"
    else:
        assert "runner signer installed on the existing Temporal VM" in result.stdout
        if prune_failed:
            assert "runner signer activated; uv cache prune failed" in result.stderr
        else:
            assert result.stderr == ""
        assert calls.read_text().splitlines() == [
            "daemon-reload",
            "enable ge-runner-image-builder",
            "restart ge-runner-image-builder",
            "uv cache prune",
        ]
        assert current.resolve() == Path(env["RELEASE"])
        assert (
            active.read_text()
            == (installed / "ge-runner-image-builder.service").read_text()
        )
        assert (cache / "uv-calls").read_text().splitlines() == [
            f"{env['UV_CACHE_DIR']}|cache prune"
        ]


def test_provision_quiesces_legacy_release_timer_before_git_setup(tmp_path):
    """The removed release automation is stopped before manual checkout mutation."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    content = script.read_text()
    marker = "for legacy in ge-runner-release.timer ge-runner-release.service; do"
    migration = (
        marker + content.split(marker, 1)[1].split(': "${RELEASE:', 1)[0]
        if marker in content
        else ""
    )
    installed, bindir = tmp_path / "installed", tmp_path / "bin"
    installed.mkdir()
    bindir.mkdir()
    active, calls = tmp_path / "active-timer", tmp_path / "calls"
    active.touch()
    for name in ("ge-runner-release.timer", "ge-runner-release.service"):
        (installed / name).write_text("legacy unit")
    (installed / "ge-runner-image-builder.service").write_text("serving signer")
    control = bindir / "systemctl"
    control.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'if [ "$1" = cat ]; then\n'
        f'  test -f "{installed}/$2"; exit $?\n'
        "fi\n"
        f'if [ "$1" = disable ]; then rm -f "{active}"; fi\n'
    )
    control.chmod(0o755)
    migration = migration.replace("/etc/systemd/system", str(installed))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + migration + f'\ntest ! -f "{active}"'],
        env={**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert {unit.name for unit in installed.iterdir()} == {
        "ge-runner-image-builder.service"
    }
    assert (
        installed / "ge-runner-image-builder.service"
    ).read_text() == "serving signer"
    assert calls.read_text().splitlines() == [
        "cat ge-runner-release.timer",
        "disable --now ge-runner-release.timer",
        "cat ge-runner-release.service",
        "disable --now ge-runner-release.service",
        "daemon-reload",
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "none",
        pytest.param(
            "readiness",
            marks=pytest.mark.skipif(
                os.uname().sysname != "Linux", reason="Linux rollback host"
            ),
        ),
        "cleanup",
        "registry",
        "repeat",
    ],
)
def test_provision_retains_only_current_and_previous_managed_worktrees(
    provision_activation_host, tmp_path, failure
):
    """Registered generations prune after readiness while protecting other paths."""
    executable, env, current, _, installed, active, _, cache = provision_activation_host
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "test@example.test")
    _git(seed, "config", "user.name", "Test")
    revisions = []
    for index in range(3):
        (seed / "reviewed").write_text(str(index))
        _git(seed, "add", ".")
        _git(seed, "commit", "-qm", f"release {index}")
        revisions.append(_git(seed, "rev-parse", "HEAD"))
    source = Path(env["source"])
    _git(source, "fetch", "-q", str(seed), "HEAD")
    releases = Path(env["releases"])
    generations = [releases / revision for revision in revisions]
    outside, custom = tmp_path / "outside", releases / "operator-checkout"
    link = releases / ("d" * 40)
    for checkout in [*generations, outside, custom, link]:
        _git(
            source,
            "worktree",
            "add",
            "-q",
            "--detach",
            str(checkout),
            checkout.name if checkout in generations else revisions[0],
        )
        (checkout / ".venv").mkdir()
        (checkout / ".venv/marker").write_text(checkout.name)
    target = tmp_path / "symlink-target"
    link.rename(target)
    link.symlink_to(target, target_is_directory=True)
    unmanaged = releases / ("e" * 40)
    unmanaged.mkdir()
    (unmanaged / "marker").write_text("unregistered")
    oldest, previous, candidate = generations
    previous_release = candidate if failure == "repeat" else previous
    current.unlink()
    current.symlink_to(previous_release)
    env["RELEASE"] = str(candidate)
    env["FAIL_CANDIDATE"] = "1" if failure == "readiness" else "0"
    if failure == "cleanup":
        _git(source, "worktree", "lock", str(oldest))
    if failure == "registry":
        env["source"] = str(tmp_path / "missing-source")
    result = subprocess.run(
        ["bash", str(executable)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == int(failure == "readiness"), result.stderr
    assert current.resolve() == (previous if failure == "readiness" else candidate)
    for checkout in (previous, candidate, outside, custom, link):
        assert (checkout / ".venv/marker").read_text() == checkout.name
    assert link.is_symlink()
    assert (unmanaged / "marker").read_text() == "unregistered"
    assert _git(source, "rev-parse", "--is-bare-repository") == "true"
    if failure == "none":
        assert not oldest.exists()
        assert str(oldest) not in _git(source, "worktree", "list", "--porcelain")
        assert result.stderr == ""
    else:
        assert (oldest / ".venv/marker").read_text() == oldest.name
        if failure in ("cleanup", "registry"):
            assert "runner signer activated; worktree cleanup failed" in result.stderr
        elif failure == "repeat":
            assert result.stderr == ""
    if failure != "readiness":
        assert "runner signer installed on the existing Temporal VM" in result.stdout
        assert (
            cache / "uv-calls"
        ).read_text() == f"{env['UV_CACHE_DIR']}|cache prune\n"
        assert (
            active.read_text()
            == (installed / "ge-runner-image-builder.service").read_text()
        )
