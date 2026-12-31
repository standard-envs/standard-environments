"""Diff-scoped polling check and composed inventory."""

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest
from parser_install import parser_launch_guard, parser_setup  # noqa: F401

from scripts import polling_parser_install, polling_policy
from scripts.polling_guard import inventory
from scripts.polling_guard.common import Site
from scripts.polling_guard.javascript import ParserError

LOOP = "import time\n\n\ndef drain():\n    while True:\n        time.sleep(1)\n"
PLAIN = "def drain():\n    return 1\n"


def commit(root: Path, files: dict[str, str | None]) -> str:
    """Write or delete files, commit them, and return the new commit."""
    for path, text in files.items():
        target = root / path
        if text is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "step"], cwd=root, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Start a repository with one runtime file and no polling."""
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    commit(tmp_path, {"services/worker/loop.py": PLAIN})
    return tmp_path


def base_of(root: Path) -> str:
    """Name the first commit as the merge base."""
    return subprocess.run(
        ["git", "rev-list", "--max-parents=0", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_added_loop_is_refused(repo: Path) -> None:
    """A new loop wait names its file, owner, kind and count change."""
    head = commit(repo, {"services/worker/loop.py": LOOP})
    errors = polling_policy.check_diff(repo, base_of(repo), head)
    assert errors == ["  services/worker/loop.py: drain [loop-sleep] 0 -> 1"]


def test_marker_with_a_known_category_allows_the_owner(repo: Path) -> None:
    """Only a listed category with an owner and reason allows the wait."""
    marked = "# polling-allowed: retry drain backoff after a failed claim\n" + LOOP
    head = commit(repo, {"services/worker/loop.py": marked})
    assert polling_policy.check_diff(repo, base_of(repo), head) == []
    wrong = "# polling-allowed: convenience drain it is easier\n" + LOOP
    head = commit(repo, {"services/worker/loop.py": wrong})
    assert polling_policy.check_diff(repo, base_of(repo), head)


def test_removed_renamed_and_moved_waits_pass(repo: Path) -> None:
    """Removing a wait, renaming its owner or moving its file adds nothing."""
    start = commit(repo, {"services/worker/loop.py": LOOP})
    renamed = commit(repo, {"services/worker/loop.py": LOOP.replace("drain", "pump")})
    assert polling_policy.check_diff(repo, start, renamed) == []
    moved = commit(
        repo,
        {
            "services/worker/loop.py": None,
            "services/worker/pump.py": LOOP.replace("drain", "pump"),
        },
    )
    assert polling_policy.check_diff(repo, renamed, moved) == []
    removed = commit(repo, {"services/worker/pump.py": PLAIN})
    assert polling_policy.check_diff(repo, moved, removed) == []


def test_new_runtime_file_counts_from_empty_and_tests_are_ignored(repo: Path) -> None:
    """A new runtime file is checked whole; test paths are not runtime sources."""
    head = commit(
        repo,
        {"services/worker/new.py": LOOP, "services/worker/tests/test_x.py": LOOP},
    )
    assert polling_policy.check_diff(repo, base_of(repo), head) == [
        "  services/worker/new.py: drain [loop-sleep] 0 -> 1"
    ]


def test_new_shell_loop_in_a_script_is_refused(repo: Path) -> None:
    """Shell scripts go through the same per-file comparison."""
    script = "#!/bin/sh\nwhile true; do sleep 1; done\n"
    head = commit(repo, {"infra/x/wait.sh": script})
    assert polling_policy.check_diff(repo, base_of(repo), head) == [
        "  infra/x/wait.sh: <shell> [shell-loop-sleep] 0 -> 1"
    ]


def test_parser_failure_refuses_with_the_setup_command(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A JavaScript change without a working parser fails visibly."""
    head = commit(repo, {"web/src/poll.ts": "setInterval(run, 1000);\n"})

    def missing(documents: object) -> tuple[()]:
        """Stand in for a parser package that is not installed."""
        raise ParserError("Run scripts/polling_guard/parser/setup.sh")

    monkeypatch.setattr(inventory, "analyze_batch", missing)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        sys, "argv", ["polling_policy.py", "--check-diff", base_of(repo), head]
    )
    assert polling_policy.main() == 1
    assert "setup.sh" in capsys.readouterr().err


@pytest.mark.usefixtures("parser_setup")
def test_template_literal_shell_and_timers_are_composed() -> None:
    """JavaScript timers and shell loops in template literals both count."""
    source = (
        "setInterval(run, 1000);\n"
        "exec(`while ${ready}; do sleep 1; done`);\n"
        'const label = "while true; do sleep 1; done";\n'
    )
    assert inventory.scan_sources({"scripts/run.mjs": source}) == Counter(
        {
            Site("scripts/run.mjs", "<module>", "interval"): 1,
            Site("scripts/run.mjs", "<embedded-shell>", "shell-loop-sleep"): 1,
        }
    )


SCHEDULER = """resource "google_cloud_scheduler_job" "billing" {
  for_each  = local.main_vm
  name      = "ge-billing"
  region    = var.region
  schedule  = "30 */6 * * *"
  time_zone = "Etc/UTC"
}
"""
COMPOSE = """services:
  zero:
    image: zero
    healthcheck:
      test: ["CMD", "node", "-e", "fetch('http://127.0.0.1:4848/keepalive')"]
      interval: 30s
      timeout: 5s
"""


def test_cron_and_healthcheck_owners_are_marked_by_their_identity_head(
    repo: Path,
) -> None:
    """Owners whose identity carries cron or probe text are named before `[`."""
    head = commit(
        repo,
        {"infra/x/billing_job.tf": SCHEDULER, "infra/zero/compose.yaml": COMPOSE},
    )
    assert polling_policy.check_diff(repo, base_of(repo), head) == [
        "  infra/x/billing_job.tf: google_cloud_scheduler_job.billing [schedule] "
        "0 -> 1",
        "  infra/zero/compose.yaml: healthcheck [healthcheck] 0 -> 1",
    ]
    head = commit(
        repo,
        {
            "infra/x/billing_job.tf": "# polling-allowed: recovery "
            "google_cloud_scheduler_job.billing prices closed usage\n" + SCHEDULER,
            "infra/zero/compose.yaml": "# polling-allowed: sampling healthcheck "
            "container liveness\n" + COMPOSE,
        },
    )
    assert polling_policy.check_diff(repo, base_of(repo), head) == []


def test_parser_failure_names_the_setup_script_beside_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hook reads one checkout's parser; the message names that exact script."""
    from scripts.polling_guard import javascript

    def failed(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        """Stand in for a worker that cannot load its dependencies."""
        return subprocess.CompletedProcess("node", 1, b"", b"polling parser: missing")

    monkeypatch.setattr(javascript.subprocess, "run", failed)
    document = javascript.SourceDocument("web/x.ts", "run();\n", "ts")
    with pytest.raises(ParserError) as raised:
        javascript.analyze_batch([document])
    assert str(javascript._WORKER.parents[1] / "setup.sh") in str(raised.value)
    assert "pinned Node and Bun" in str(raised.value)


@pytest.mark.usefixtures("parser_setup")
def test_nested_templates_keep_the_walk_in_step() -> None:
    """A template nested in an interpolation keeps later loops and code apart."""
    from scripts.polling_guard.javascript import SourceDocument, analyze_batch

    source = (
        'const cmd = `set -e; ${retry ? `until up; do sleep 2; done` : ""} echo ok`;\n'
        'const label = `a ${flag ? `b ${name}` : ""} c`;\n'
        "exec(`while true; do sleep 1; done`);\n"
    )
    (analysis,) = analyze_batch([SourceDocument("scripts/run.mjs", source, "js")])
    assert inventory.template_shell_sites(analysis) == Counter(
        {Site("scripts/run.mjs", "<embedded-shell>", "shell-loop-sleep"): 2}
    )


def test_a_file_moved_out_of_tests_is_checked_whole(repo: Path) -> None:
    """Waits in a test file moved into runtime source were never vetted."""
    commit(repo, {"services/worker/tests/test_spin.py": LOOP})
    start = commit(repo, {"services/worker/README.md": "notes\n"})
    moved = commit(
        repo,
        {"services/worker/tests/test_spin.py": None, "services/worker/spin.py": LOOP},
    )
    assert polling_policy.check_diff(repo, start, moved) == [
        "  services/worker/spin.py: drain [loop-sleep] 0 -> 1"
    ]


def test_owners_sharing_a_head_are_counted_together(repo: Path) -> None:
    """Two probes in one file report one owner line with the combined count."""
    compose = COMPOSE + (
        "  api:\n    image: api\n    healthcheck:\n"
        '      test: ["CMD", "curl", "-f", "http://127.0.0.1:8001/health"]\n'
        "      interval: 10s\n"
    )
    head = commit(repo, {"infra/zero/compose.yaml": compose})
    assert polling_policy.check_diff(repo, base_of(repo), head) == [
        "  infra/zero/compose.yaml: healthcheck [healthcheck] 0 -> 2"
    ]


def test_scripts_are_admitted_by_their_committed_first_line(repo: Path) -> None:
    """An uncommitted shebang edit cannot hide a committed shell script."""
    head = commit(repo, {"infra/x/wait": "#!/bin/sh\nwhile true; do sleep 1; done\n"})
    (repo / "infra/x/wait").write_text("#!/usr/bin/env python3\nprint(1)\n")
    assert polling_policy.check_diff(repo, base_of(repo), head) == [
        "  infra/x/wait: <shell> [shell-loop-sleep] 0 -> 1"
    ]


def test_markers_count_only_on_comment_lines(repo: Path) -> None:
    """Marker-shaped text inside a string does not allow an owner's new waits."""
    assert polling_policy.allowed_owners(
        "# polling-allowed: retry a backoff\n"
        "  // polling-allowed: sampling b probe\n"
        "/* polling-allowed: recovery c sweep */\n"
        'help = "polling-allowed: retry drain example"\n'
    ) == {"a", "b", "c"}
    source = 'HELP = "polling-allowed: retry drain example"\n' + LOOP
    head = commit(repo, {"services/worker/loop.py": source})
    assert polling_policy.check_diff(repo, base_of(repo), head) == [
        "  services/worker/loop.py: drain [loop-sleep] 0 -> 1"
    ]


def test_unreadable_files_refuse_with_their_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file the scanners cannot read or parse refuses the push by name."""
    monkeypatch.chdir(repo)
    base = base_of(repo)
    for path, content in (
        ("services/worker/bad.py", b"def f(:\n"),
        ("infra/x/conf.yaml", b"a: [\n"),
        ("services/worker/latin.py", b"x = '\xff'\n"),
    ):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(content)
        head = commit(repo, {})
        monkeypatch.setattr(
            sys, "argv", ["polling_policy.py", "--check-diff", base, head]
        )
        assert polling_policy.main() == 1
        assert path in capsys.readouterr().err
        (repo / path).unlink()
        commit(repo, {})


@pytest.fixture
def pinned_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give MISE_DATA_DIR a private install of the .nvmrc Node from this machine."""
    from scripts.polling_guard import javascript

    expected = (Path(__file__).resolve().parents[2] / ".nvmrc").read_text().strip()
    real = javascript._pinned_node(expected)
    on_path = shutil.which("node")
    if real is None and on_path:
        version = subprocess.run(
            [on_path, "-p", "process.versions.node"], capture_output=True, text=True
        )
        real = on_path if version.stdout.strip() == expected else None
    if real is None:
        pytest.skip(f"Node {expected} is not installed")
    bin_dir = tmp_path / "mise" / "installs" / "node" / expected / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "node").symlink_to(real)
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise"))
    return bin_dir


@pytest.mark.usefixtures("parser_setup")
def test_launcher_runs_one_pinned_node_whatever_path_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned_install: Path
) -> None:
    """mise's .nvmrc install is used directly, so a batch still starts one process."""
    from scripts.polling_guard import javascript

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "node").write_text("#!/bin/sh\necho v26.0.0\n")
    (fake / "node").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    original = subprocess.run
    with patch.object(javascript.subprocess, "run", wraps=original) as run:
        (analysis,) = javascript.analyze_batch(
            [javascript.SourceDocument("web/x.ts", "run();\n", "ts")]
        )
    assert run.call_count == 1
    assert analysis.full_code == "run();\n"


@pytest.mark.usefixtures("pinned_install")
def test_setup_finds_the_pinned_node_through_mise(tmp_path: Path) -> None:
    """Setup uses mise's .nvmrc release when PATH carries another Node, as hooks do."""
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "node").write_text("#!/bin/sh\necho v26.0.0\n")
    (fake / "node").chmod(0o755)
    setup = (
        Path(__file__).resolve().parents[2] / "scripts/polling_guard/parser/setup.sh"
    )
    result = subprocess.run(
        ["sh", str(setup)],
        env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


FAKE_BUN = """#!/bin/sh
if [ "$1" = "--version" ]; then
  [ "$TEST_BUN_VERSION" != "missing" ] || exit 1
  echo "$TEST_BUN_VERSION"
elif [ "$1" = "install" ] && [ "$PWD" = "$TEST_PARSER_PACKAGE" ]; then
  printf "%s\\n" "$@" > "$TEST_INSTALL_LOG"
  [ "$TEST_INSTALLED" != "fails" ] || exit 1
  mkdir -p node_modules/dep
  echo "{\\"name\\": \\"dep\\", \\"version\\": \\"$TEST_INSTALLED\\"}" \\
    > node_modules/dep/package.json
else exit 1; fi
"""


def _run_bun_setup(
    tmp_path: Path,
    bun_version: str,
    installed: str,
    pin: str = "1.4.5\n",
    before: str | None = None,
    receipt: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """Run a copy of setup.sh under fake Node and Bun over a tree whose dep is at
    `before` (None: no node_modules); its result, the install log and the receipt."""
    root = Path(__file__).resolve().parents[2]
    checkout = tmp_path / "parser checkout"
    package = checkout / "scripts/polling_guard/parser"
    package.mkdir(parents=True)
    shutil.copy(root / "scripts/polling_guard/parser/setup.sh", package / "setup.sh")
    shutil.copy(
        root / "scripts/polling_parser_install.py",
        checkout / "scripts/polling_parser_install.py",
    )
    (checkout / ".nvmrc").write_text("24.22.1\n")
    (checkout / ".bun-version").write_bytes(pin.encode())
    (package / "package.json").write_text('{"dependencies": {"dep": "1.0.0"}}\n')
    (package / "bun.lock").write_text("{}\n")
    if before is not None:
        (package / "node_modules/dep").mkdir(parents=True)
        (package / "node_modules/dep/package.json").write_text(
            json.dumps({"name": "dep", "version": before})
        )
    if receipt:
        (package / "node_modules/.bun-install-receipt.json").write_text('{"schema": 1}')
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "node").write_text("#!/bin/sh\necho v24.22.1\n")
    (fake / "bun").write_text(FAKE_BUN)
    for tool in ("node", "bun"):
        (fake / tool).chmod(0o755)
    install_log = tmp_path / "install.log"
    result = subprocess.run(
        ["sh", str(package / "setup.sh")],
        cwd=checkout,
        env={
            **os.environ,
            "PATH": f"{fake}:{os.environ['PATH']}",
            "MISE_DATA_DIR": str(tmp_path / "no-mise"),
            "TEST_PARSER_PACKAGE": str(package),
            "TEST_BUN_VERSION": bun_version,
            "TEST_INSTALLED": installed,
            "TEST_INSTALL_LOG": str(install_log),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, install_log, package / "node_modules/.bun-install-receipt.json"


@pytest.mark.parametrize(
    ("bun_version", "pin"),
    [
        ("1.4.5", "1.4.5\n"),
        ("1.4.5", "1.4.5\r\n"),
        ("1.4.4", "1.4.5\n"),
        ("missing", "1.4.5\n"),
    ],
)
def test_setup_checks_bun_against_the_bun_version_pin(
    tmp_path: Path, bun_version: str, pin: str
) -> None:
    """Setup installs only with .bun-version's Bun (a CRLF line read as the Bun
    installer reads it), frozen with scripts off, then records the receipt."""
    result, install_log, receipt = _run_bun_setup(tmp_path, bun_version, "1.0.0", pin)
    if bun_version == "1.4.5":
        assert result.returncode == 0, result.stderr
        assert install_log.read_text().splitlines() == [
            "install",
            "--frozen-lockfile",
            "--ignore-scripts",
        ]
        recorded = json.loads(receipt.read_text())
        assert recorded["packages"] == {"dep": {"name": "dep", "version": "1.0.0"}}
    else:
        assert result.returncode == 1
        found = "none" if bun_version == "missing" else bun_version
        assert f"found {found}" in result.stderr
        assert not install_log.exists()


@pytest.mark.parametrize("installed", ["fails", "0.9.0"])
def test_a_failed_setup_leaves_no_receipt(tmp_path: Path, installed: str) -> None:
    """A failed install, or a direct package off its exact pin, leaves no receipt."""
    result, install_log, receipt = _run_bun_setup(
        tmp_path, "1.4.5", installed, before="1.0.0", receipt=True
    )
    assert result.returncode != 0
    assert install_log.is_file()
    assert not receipt.exists()


@pytest.mark.parametrize(
    ("before", "installed", "forced"),
    [
        (None, "1.0.0", False),
        ("1.0.0", "1.0.0", False),
        ("0.9.0", "1.0.0", True),
        ("0.9.0", "0.9.0", True),
    ],
)
def test_setup_forces_its_install_only_over_a_damaged_tree(
    tmp_path: Path, before: str | None, installed: str, forced: bool
) -> None:
    """A fresh tree, or a whole one with no receipt, gets the plain frozen install; one
    with a direct package off its pin gets --force and records only once repaired."""
    result, install_log, receipt = _run_bun_setup(
        tmp_path, "1.4.5", installed, before=before
    )
    assert install_log.is_file(), result.stderr
    assert ("--force" in install_log.read_text().splitlines()) is forced
    repaired = installed == "1.0.0"
    assert (result.returncode == 0, receipt.exists()) == (repaired, repaired)
    if repaired:
        assert polling_parser_install._complete(receipt.parents[1])


def test_pinned_node_lookup_only_accepts_a_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A .nvmrc value that is not a version cannot steer the launcher elsewhere."""
    from scripts.polling_guard import javascript

    (tmp_path / "mise" / "installs" / "node").mkdir(parents=True)
    (tmp_path / "x" / "bin").mkdir(parents=True)
    (tmp_path / "x" / "bin" / "node").write_text("#!/bin/sh\n")
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise"))
    assert javascript._pinned_node("../../../x") is None


def test_setup_refuses_an_nvmrc_that_is_not_a_version(tmp_path: Path) -> None:
    """Setup reads only a plain version from .nvmrc before building any path."""
    root = Path(__file__).resolve().parents[2]
    package = tmp_path / "scripts" / "polling_guard" / "parser"
    package.mkdir(parents=True)
    shutil.copy(root / "scripts/polling_guard/parser/setup.sh", package / "setup.sh")
    (tmp_path / ".nvmrc").write_text("../../x\n")
    result = subprocess.run(
        ["sh", str(package / "setup.sh")], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert "must hold a version" in result.stderr


def test_task_qa_wakes_declares_no_wait() -> None:
    """The conversation wake registry runs on notices alone: no sleep or timer."""
    from scripts.polling_guard.python import scan_python

    path = "services/api/src/ge_api/services/task_qa_wakes.py"
    source = (Path(__file__).resolve().parents[2] / path).read_text()
    assert not scan_python(path, source).sites
