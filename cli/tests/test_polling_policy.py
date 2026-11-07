"""Diff-scoped polling check and composed inventory."""

import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from scripts import polling_policy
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


@pytest.fixture(scope="module")
def parser_setup() -> None:
    """Provision the parser package from its frozen lock for these tests."""
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        ["sh", str(root / "scripts/polling_guard/parser/setup.sh")], check=True
    )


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
