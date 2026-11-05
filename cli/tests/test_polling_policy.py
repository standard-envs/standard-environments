"""Keep the polling inventory explicit and selected by the affected-surface gate."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from scripts import polling_policy as policy
from scripts import run_touched_tests


@pytest.mark.parametrize(
    "source,kind,count",
    [
        (
            "async def poll():\n while True:\n  await asyncio.sleep(1)\n",
            "loop-sleep",
            1,
        ),
        (
            "from asyncio import sleep as pause\n"
            "async def poll():\n for _ in range(3):\n  await pause(1)\n",
            "loop-sleep",
            1,
        ),
        (
            "async def poll():\n while True:\n"
            "  await asyncio.wait_for(stop.wait(), 5)\n",
            "loop-timeout",
            1,
        ),
        ("def poll():\n while not stop.wait(5):\n  read()\n", "loop-timeout", 1),
        (
            "def schedules():\n"
            " return [Sweep('a', period, 'read'), Sweep('b', period, 'read')]\n",
            "schedule",
            2,
        ),
        (
            "def run():\n script = 'while :; do read; sleep 5; done'\n",
            "shell-loop-sleep",
            1,
        ),
    ],
)
def test_python_wait_candidates(source: str, kind: str, count: int) -> None:
    """Count syntax candidates even when a bounded loop might be a valid retry."""
    sites = policy.scan_source("services/api/src/example.py", source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == count


@pytest.mark.parametrize(
    "source",
    [
        "async def wait():\n await asyncio.wait_for(queue.get(), 5)\n",
        "async def wait():\n while True:\n  await queue.get()\n",
        "async def wait():\n for item in work:\n"
        "  await asyncio.wait(tasks, return_when=FIRST_COMPLETED)\n",
        "def build():\n for _ in work:\n  def later():\n   time.sleep(1)\n",
    ],
)
def test_one_shot_and_blocking_waits_are_not_periodic(source: str) -> None:
    """A deadline, indefinite event wait or declaration inside a loop is not a poll."""
    assert not policy.scan_source("services/api/src/example.py", source)


@pytest.mark.parametrize(
    "source,kind",
    [
        ("function poll() { window.setInterval(read, 1000); }", "interval"),
        ("function poll() { setTimeout(poll, 1000); }", "recursive-timeout"),
        (
            "const poll = () => { setTimeout(() => poll(), 1000); };",
            "recursive-timeout",
        ),
        ("const poll = () => setTimeout(poll, 1000);", "recursive-timeout"),
        (
            "const poll = state => { setTimeout(() => poll(state), 1000); };",
            "recursive-timeout",
        ),
        (
            "const poll = async state => { setTimeout(() => poll(state), 1000); };",
            "recursive-timeout",
        ),
        (
            "class Client { open() { setTimeout(() => this.open(), 1000); } }",
            "recursive-timeout",
        ),
        (
            "async function poll() { while (true) { "
            "await new Promise(r => setTimeout(r, 1000)); } }",
            "loop-timeout",
        ),
        ("const query = { refetchInterval: 1000 };", "refetch-interval"),
    ],
)
def test_javascript_recurrence(source: str, kind: str) -> None:
    """Find intervals, direct recursion and timeout loops."""
    sites = policy.scan_source("services/zero/src/example.ts", source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == 1


def test_javascript_deadlines_and_comment_examples_are_not_recurrence() -> None:
    """Leave one-shot aborts, disabled query intervals and comment examples alone."""
    source = """
    // setInterval(read, 5);
    const example = 'setInterval(read, 5)';
    function request() { setTimeout(() => abort(), 5000); }
    const query = { refetchInterval: false as const };
    """
    assert not policy.scan_source("web/src/example.ts", source)


@pytest.mark.parametrize(
    "path", ["infra/start.sh", "infra/main-vm/compose.yaml", "mise.toml"]
)
def test_shell_waits_in_scripts_and_embedded_configuration(path: str) -> None:
    """Deployment commands remain visible when they live inside configuration."""
    sites = policy.scan_source(
        path, "command: |\n  while :; do\n    read_state\n    sleep 5\n  done\n"
    )
    assert sites == Counter({policy.Site(path, "<shell>", "shell-loop-sleep"): 1})


def test_hidden_polling_configuration_is_counted() -> None:
    """Count watchfiles polling and Zero authorization recurrence."""
    source = (
        "export WATCHFILES_FORCE_POLLING=true\n"
        "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5'\n"
        "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5'"
    )
    assert sum(policy.scan_source("mise.toml", source).values()) == 3
    assert not policy.scan_source("mise.toml", "WATCHFILES_FORCE_POLLING=false")


def test_new_and_increased_sites_fail_and_removal_retires_the_allowance() -> None:
    """Reject extra delays and retire removed waits."""
    site = policy.Site("services/api/src/example.py", "poll", "loop-sleep")
    recorded: dict[policy.Site, dict[str, object]] = {site: {"count": 1}}
    assert not policy.violations(Counter({site: 1}), recorded)
    assert policy.violations(Counter({site: 2}), recorded)
    assert policy.violations(Counter(), recorded)
    assert policy.violations(
        Counter({policy.Site(site.path, "new_poll", site.kind): 1}), recorded
    )


@pytest.mark.parametrize("category", ["retry", "blocking", "outstanding"])
def test_purpose_categories_are_explicit_and_do_not_exempt_new_sites(
    tmp_path: Path, category: str
) -> None:
    """Require reviewed rows for retry and blocking deadline syntax."""
    path = tmp_path / "policy.json"
    row = dict(
        path="services/api/src/example.py",
        symbol="request",
        kind="loop-timeout",
        count=1,
        category=category,
        reason="Each item has a bounded request deadline.",
    )
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    recorded = policy.read_policy(path)
    site = next(iter(recorded))
    assert not policy.violations(Counter({site: 1}), recorded)
    assert policy.violations(Counter({site: 2}), recorded)
    row["path"] = "services/*"
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    with pytest.raises(ValueError, match="runtime file"):
        policy.read_policy(path)


def test_inventory_reads_new_runtime_files_without_grandfathering_them(
    tmp_path: Path,
) -> None:
    """Reject a new poll even when it is already committed in HEAD."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    source = tmp_path / "services/new/src/poll.py"
    source.parent.mkdir(parents=True)
    source.write_text("async def poll():\n while True:\n  await asyncio.sleep(1)\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Guard",
            "-c",
            "user.email=guard@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    assert policy.violations(policy.inventory(tmp_path), {})


@pytest.mark.parametrize(
    "path",
    [
        "services/new/src/poll.py",
        "web/src/new.tsx",
        "scripts/new.py",
        "infra/new.sh",
        "mise.toml",
        "scripts/polling_policy.py",
        "scripts/polling_policy.json",
    ],
)
def test_gate_selects_the_guard_for_direct_source_and_configuration_changes(
    path: str,
) -> None:
    """Select the inventory test from each affected surface."""
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests._shared_guard_readers(path)
    )


def test_scanner_limits_are_visible() -> None:
    """Leave dynamic aliases and indirect recursion for code review."""
    assert not policy.scan_source(
        "services/api/src/example.py",
        "pause = asyncio.sleep\nasync def poll():\n while True:\n  await pause(1)\n",
    )
    assert not policy.scan_source(
        "services/zero/src/example.ts",
        "function poll() { setTimeout(scheduleAgain, 1000); }",
    )


def test_runtime_polling_inventory_matches_reviewed_rows() -> None:
    """Prevent new runtime waits while the explicitly outstanding sites are removed."""
    assert not policy.violations(
        policy.inventory(policy.ROOT), policy.read_policy(policy.POLICY)
    )
