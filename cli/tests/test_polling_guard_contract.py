"""Verify reviewed Python inventory and explicit partial scope."""

import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from scripts import polling_policy as policy


def test_new_and_increased_sites_fail_and_removal_retires_the_allowance() -> None:
    """Reject extra delays and retire removed waits."""
    site = policy.Site("services/api/src/example.py", "poll", "loop-sleep")
    recorded = {site: 1}
    assert not policy.violations(Counter({site: 1}), recorded)
    assert policy.violations(Counter({site: 2}), recorded)
    assert policy.violations(Counter(), recorded)
    assert policy.violations(
        Counter({policy.Site(site.path, "new_poll", site.kind): 1}), recorded
    )


def test_same_owner_wait_replacement_requires_code_review() -> None:
    """The count contract cannot distinguish a same-kind wait replacement."""
    path = "scripts/example.py"
    before = policy.scan_source(path, "def work():\n while retry():\n  time.sleep(1)\n")
    after = policy.scan_source(
        path, "def work():\n while unchanged():\n  time.sleep(1)\n"
    )
    assert before == after
    assert not policy.violations(after, dict(before))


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
    assert recorded[site] == 1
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


def test_cli_example_runtime_is_scanned_but_tests_are_excluded(tmp_path):
    """An indexed example server is runtime code; its tests are not."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in (
        "cli/example/demo/environment/server.py",
        "cli/example/demo/tests/test_server.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("while True:\n time.sleep(1)\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    sites = policy.inventory(tmp_path)
    assert {site.path for site in sites} == {"cli/example/demo/environment/server.py"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("reason", None),
        ("reason", {}),
        ("reason", []),
        ("reason", 3),
        ("reason", True),
        ("reason", ""),
        ("reason", "  "),
        ("count", 0),
        ("count", -1),
        ("count", "1"),
        ("count", True),
        ("count", 1.5),
        ("category", "unknown"),
    ],
)
def test_malformed_policy_rows_are_rejected(tmp_path, field, value):
    """Reasons must be strings, categories supported and counts positive integers."""
    row = dict(
        path="services/api/src/example.py",
        symbol="poll",
        kind="loop-sleep",
        count=1,
        category="outstanding",
        reason="Existing poll awaits removal.",
    )
    row[field] = value
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    with pytest.raises(ValueError, match="invalid polling policy row"):
        policy.read_policy(path)


def test_duplicate_rows_and_unsupported_version_are_rejected(tmp_path):
    """Duplicate allowances and unknown ledger versions cannot enter the ratchet."""
    row = dict(
        path="services/api/src/example.py",
        symbol="poll",
        kind="loop-sleep",
        count=1,
        category="outstanding",
        reason="Existing poll awaits removal.",
    )
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "sites": [row, row]}))
    with pytest.raises(ValueError, match="invalid polling policy row"):
        policy.read_policy(path)
    path.write_text(json.dumps({"version": 2, "sites": [row]}))
    with pytest.raises(ValueError, match="unsupported polling policy version"):
        policy.read_policy(path)


def test_invalid_policy_path_escapes_terminal_controls(tmp_path):
    """Malformed policy paths cannot inject terminal controls into errors."""
    row = dict(
        path="bad/\x1b[2J.py",
        symbol="poll",
        kind="loop-sleep",
        count=1,
        category="outstanding",
        reason="Candidate under review.",
    )
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    with pytest.raises(ValueError) as error:
        policy.read_policy(path)
    assert "\x1b" not in str(error.value)
    assert r"\u001b" in str(error.value)


@pytest.mark.parametrize("version", [True, 1.0])
def test_policy_version_requires_an_integer(tmp_path, version):
    """Boolean and floating metadata are not the version-one integer schema."""
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": version, "sites": []}))
    with pytest.raises(ValueError, match="unsupported polling policy version"):
        policy.read_policy(path)


def test_inventory_uses_index_and_ignores_untracked_scratch(tmp_path):
    """Indexed files participate in the inventory; untracked files do not."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "tracked.py").write_text("while True:\n time.sleep(1)\n")
    (scripts / "scratch.py").write_text("while True:\n time.sleep(1)\n")
    subprocess.run(["git", "add", "scripts/tracked.py"], cwd=tmp_path, check=True)
    assert policy.inventory(tmp_path) == Counter(
        {policy.Site("scripts/tracked.py", "<module>", "loop-sleep"): 1}
    )


def test_inventory_honors_python_source_encoding_cookie(tmp_path):
    """Python source coding cookies work independently of the host locale."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "scripts/source.py"
    path.parent.mkdir()
    source = "# coding: latin-1\n# café\nwhile True:\n time.sleep(1)\n"
    path.write_bytes(source.encode("latin-1"))
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert sum(policy.inventory(tmp_path).values()) == 1
    assert policy.inventory(tmp_path, language="shell") == Counter()


def test_python_inventory_excludes_untracked_and_other_languages(tmp_path):
    """The Python selection excludes other supported languages."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "scripts"
    path.mkdir()
    (path / "service.py").write_text("while True:\n time.sleep(1)\n")
    (path / "service.js").write_text("setInterval(run, 1000);\n")
    (path / "scratch.py").write_text("while True:\n time.sleep(1)\n")
    subprocess.run(
        ["git", "add", "scripts/service.py", "scripts/service.js"],
        cwd=tmp_path,
        check=True,
    )
    assert policy.inventory(tmp_path) == Counter(
        {policy.Site("scripts/service.py", "<module>", "loop-sleep"): 1}
    )
    assert policy.scan_source(
        "scripts/service.js", "setInterval(run, 1000)"
    ) == Counter({policy.Site("scripts/service.js", "<module>", "interval"): 1})


def test_direct_script_uses_the_canonical_site_class(monkeypatch):
    """Direct script and package imports share one Site identity."""
    import runpy

    from scripts.polling_guard.common import Site

    monkeypatch.setattr(sys, "path", sys.path.copy())
    loaded = runpy.run_path(
        str(policy.ROOT / "scripts/polling_policy.py"), run_name="probe"
    )
    assert loaded["Site"] is Site
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--help",
        ],
        cwd=policy.ROOT.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--language {config,python,javascript,shell}" in result.stdout


def test_python_inventory_cli_requires_explicit_scope():
    """The CLI cannot be mistaken for an enabled whole-runtime guard."""
    result = subprocess.run(
        [sys.executable, str(policy.ROOT / "scripts/polling_policy.py"), "--inventory"],
        cwd=policy.ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "--language" in result.stderr
    unsupported = subprocess.run(
        [
            sys.executable,
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "all",
            "--inventory",
        ],
        cwd=policy.ROOT,
        capture_output=True,
        text=True,
    )
    assert unsupported.returncode != 0
    assert "invalid choice" in unsupported.stderr


def test_python_inventory_cli_check_exit_status(tmp_path):
    """The documented check accepts a matching ledger and rejects new waits."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in (
        "scripts/polling_policy.py",
        "scripts/polling_guard/__init__.py",
        "scripts/polling_guard/common.py",
        "scripts/polling_guard/config.py",
        "scripts/polling_guard/javascript.py",
        "scripts/polling_guard/python.py",
        "scripts/polling_guard/shell.py",
    ):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(policy.ROOT / name, target)
    (tmp_path / "scripts/polling_policy.json").write_text('{"version": 1, "sites": []}')
    source = tmp_path / "services/demo/src/app.py"
    source.parent.mkdir(parents=True)
    source.write_text("pass\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    command = [
        sys.executable,
        str(tmp_path / "scripts/polling_policy.py"),
        "--language",
        "python",
    ]
    good = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert good.returncode == 0
    source.write_text("while True:\n time.sleep(1)\n")
    bad = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert bad.returncode == 1
    assert "services/demo/src/app.py" in bad.stdout
    source.write_text("pass\n")
    escaped = source.parent / "\x1b[2Jpoll.py"
    escaped.write_text("while True:\n time.sleep(1)\n")
    subprocess.run(["git", "add", str(escaped)], cwd=tmp_path, check=True)
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert "\x1b" not in result.stdout
    assert r"\u001b[2Jpoll.py" in result.stdout


def test_python_inventory_matches_reviewed_rows():
    """The partial inventory tracks the reviewed Python snapshot exactly."""
    assert not policy.violations(
        policy.inventory(policy.ROOT), policy.read_policy(policy.POLICY)
    )


def test_python_inventory_cli_prints_json_without_editing_the_ledger():
    """The explicit Python-only inventory is read-only and machine-readable."""
    before = policy.POLICY.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "python",
            "--inventory",
        ],
        cwd=policy.ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    rows = json.loads(result.stdout)
    assert rows and all(set(row) == {"path", "symbol", "kind", "count"} for row in rows)
    assert all(row["path"].endswith(".py") for row in rows)
    assert rows == sorted(
        rows, key=lambda row: (row["path"], row["symbol"], row["kind"])
    )
    assert policy.POLICY.read_bytes() == before
