"""Enforce the complete reviewed inventory on committed runtime changes."""

import subprocess
from collections import Counter

import pytest

from scripts import polling_policy as policy
from scripts import run_touched_tests


def test_deleted_extensionless_source_selects_guard(tmp_path, monkeypatch):
    """A removed extensionless runtime file still selects the stale-row guard."""
    guard = tmp_path / "cli/tests/test_polling_guard_inventory.py"
    guard.parent.mkdir(parents=True)
    guard.touch()
    monkeypatch.chdir(tmp_path)
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests._shared_guard_readers("images/new/run")
    )


@pytest.mark.parametrize(
    "path",
    [
        "services/new/src/poll.py",
        "web/src/new.tsx",
        "services/zero/src/new.ts",
        "landing/src/new.js",
        "ramp-up/app/layout.jsx",
        "scripts/new.mjs",
        "scripts/new.cjs",
        "web/src/new.mts",
        "web/src/new.cts",
        "landing/src/new.astro",
        "scripts/new.py",
        "infra/new.sh",
        "infra/new.toml",
        "infra/new.yaml",
        ".github/workflows/new.yml",
        "images/control-plane/Dockerfile",
        "Makefile",
        ".githooks/pre-push",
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
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests._shared_guard_readers(path)
    )
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests.touched_surfaces([path])[0]
    )


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "README.md",
        ".githooks/README.md",
        "services/api/tests/test_example.py",
        "web/src/example.test.ts",
        "packages/x/fixtures/example.toml",
    ],
)
def test_unrelated_inputs_do_not_select_polling_guard(path, monkeypatch):
    """The shared gate selects this guard only for files the scanner reads."""
    monkeypatch.setattr(
        run_touched_tests,
        "_suite_texts",
        lambda _root: [("cli/tests/test_polling_guard_inventory.py", repr(path))],
    )
    assert not policy.runtime_source(path)
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        not in run_touched_tests._shared_guard_readers(path)
    )
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        not in run_touched_tests.touched_surfaces([path])[0]
    )


@pytest.mark.parametrize("path", ["ramp-up/app/layout.jsx", ".githooks/pre-push"])
def test_jsx_and_extensionless_hooks_are_scanned(path):
    """Both existing runtime forms participate in the scanner and gate."""
    assert policy.runtime_source(path)


def test_runtime_polling_inventory_matches_reviewed_rows() -> None:
    """Prevent new runtime waits while the explicitly outstanding sites are removed."""
    assert not policy.violations(
        policy.inventory(policy.ROOT, language="all"),
        policy.read_policy(policy.POLICY, language="all"),
    )


def test_actual_custom_dockerfile_is_a_scanner_and_gate_input():
    """The checked-in production toolchain Dockerfile has the same guard as images."""
    path = "infra/runner-builder/toolchain.Dockerfile"
    assert (policy.ROOT / path).is_file()
    assert policy.runtime_source(path)
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests._shared_guard_readers(path)
    )


@pytest.mark.parametrize(
    "path",
    [
        "catalog/mcp/clock/server.py",
        "catalog/mcp/notes/component.toml",
        "images/minimal/runtime/ge-entrypoint",
        "images/minimal/mcp/echo/run",
    ],
)
def test_shipped_catalog_and_extensionless_scripts_select_guard(path):
    """The source catalog and image launchers share inventory and gate coverage."""
    assert policy.runtime_source(path)
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests._shared_guard_readers(path)
    )


def test_extensionless_shebang_sources_use_the_inventory_root(tmp_path, monkeypatch):
    """Only executable shell inputs enter the inventory among extensionless data."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    script = tmp_path / "images/new/run"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\nwhile :; do sleep 1; done\n")
    data = script.with_name("roots")
    data.write_text("/state\n")
    guard = tmp_path / "cli/tests/test_polling_guard_inventory.py"
    guard.parent.mkdir(parents=True)
    guard.touch()
    subprocess.run(["git", "add", "images/new/run"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    assert policy.runtime_source("images/new/run")
    assert not policy.runtime_source("images/new/roots")
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests._shared_guard_readers("images/new/run")
    )
    assert policy.inventory(tmp_path, language="all") == Counter(
        {policy.Site("images/new/run", "<shell>", "shell-loop-sleep"): 1}
    )
    assert not policy.runtime_source("catalog/datasets/example.py")


@pytest.mark.parametrize(
    "path",
    [
        "infra/zero/env.example",
        "infra/example/.env",
        "infra/example/.env.example",
        "infra/example/main.tf",
    ],
)
def test_deployment_templates_select_polling_guard(path, tmp_path):
    """Deployment templates share scanner and affected-surface selection."""
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text("WATCHFILES_FORCE_POLLING=true\n")
    assert policy.runtime_source(path, root=tmp_path)
    assert (
        "cli/tests/test_polling_guard_inventory.py"
        in run_touched_tests.touched_surfaces([path])[0]
    )


def test_catalog_runtime_file_reaches_final_gate_routing():
    """The catalog owner selects the guard and does not remain unmapped code."""
    path = "catalog/mcp/clock/server.py"
    roots, _, unknown = run_touched_tests.touched_surfaces([path])
    assert "cli/tests/test_polling_guard_inventory.py" in roots
    assert path not in unknown


def test_deployment_cadence_and_probe_changes_reach_the_guard():
    """Timer cadence and Compose probe identity are part of each reviewed site."""
    timer = "infra/check.timer"
    assert run_touched_tests.polling_runtime_source(timer)
    assert policy.configuration_sites(
        timer, "[Timer]\nOnUnitActiveSec=5min\n"
    ) != policy.configuration_sites(timer, "[Timer]\nOnUnitActiveSec=10min\n")
    path = "infra/compose.yaml"
    base = (
        "services:\n  web:\n    healthcheck:\n"
        "      test: [CMD, curl, /ready]\n      interval: 30s\n"
    )
    assert policy.configuration_sites(path, base) != policy.configuration_sites(
        path, base.replace("/ready", "/other")
    )
    assert policy.configuration_sites(path, base) != policy.configuration_sites(
        path, base.replace("30s", "45s")
    )


def test_all_combines_domains_and_rejects_ledger_drift(tmp_path):
    """The composed inventory counts each domain once and catches every mismatch."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = {
        "services/x/job.py": "import time\nwhile True: time.sleep(1)\n",
        "web/src/a.ts": "setInterval(() => refresh(), 1000);\n",
        "infra/x.sh": "while :; do sleep 1; done\n",
        "infra/x.timer": "[Timer]\nOnUnitActiveSec=5min\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    parts = [
        policy.inventory(tmp_path, language=language)
        for language in ("python", "javascript", "shell", "config")
    ]
    combined = sum(parts, Counter())
    assert all(parts)
    assert policy.inventory(tmp_path, language="all") == combined
    assert len(combined) == sum(map(len, parts))
    assert not policy.violations(combined, dict(combined))
    site = next(iter(combined))
    assert policy.violations(combined, {})
    assert policy.violations(combined, dict(combined) | {site: combined[site] + 1})
    assert policy.violations(combined - Counter({site: combined[site]}), dict(combined))


def test_all_ledger_contains_exactly_the_four_component_ledgers():
    """The all-domain ledger does not silently drop or duplicate a component."""
    parts = [
        policy.read_policy(policy.POLICY, language=language)
        for language in ("python", "javascript", "shell", "config")
    ]
    combined = {site: count for part in parts for site, count in part.items()}
    assert len(combined) == sum(map(len, parts))
    assert policy.read_policy(policy.POLICY, language="all") == combined


@pytest.mark.parametrize("state", ["clean", "dirty", "staged", "other-head"])
def test_outbound_snapshot_exposes_committed_poll_and_preserves_caller(
    tmp_path, monkeypatch, state
):
    """Scan the outbound commit without mutating the caller."""
    import os
    import shutil
    import sys

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("__pycache__/\n")
    shutil.copytree(
        policy.ROOT / "scripts/polling_guard",
        tmp_path / "scripts/polling_guard",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(
        policy.ROOT / "scripts/polling_policy.py",
        tmp_path / "scripts/polling_policy.py",
    )
    (tmp_path / "scripts/polling_policy.json").write_text('{"version": 1, "sites": []}')
    source = tmp_path / "services/x/job.py"
    source.parent.mkdir(parents=True)
    source.write_text("import time\nwhile True: time.sleep(1)\n")
    src = tmp_path / "packages/example/src"
    src.mkdir(parents=True)
    (src / "outbound_marker.py").write_text('VALUE = "outbound"\n')

    def git(*args):
        """Run Git inside the disposable real repository."""
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("add", "-A")
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "outbound",
    )
    outbound = git("rev-parse", "HEAD").strip()
    if state != "clean":
        source.write_text("VALUE = 1\n")
    if state in {"staged", "other-head"}:
        git("add", "services/x/job.py")
    if state == "other-head":
        git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "other",
        )
    before = (
        source.read_bytes(),
        git("status", "--porcelain=v1"),
        git("diff", "--cached"),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(policy.ROOT))
    seen = []

    def execute_current(_paths):
        """Run the actual committed inventory CLI in the admitted tree."""
        result = subprocess.run(
            [sys.executable, "scripts/polling_policy.py", "--language", "all"],
            capture_output=True,
            text=True,
        )
        marker = subprocess.run(
            [
                sys.executable,
                "-c",
                "import outbound_marker; print(outbound_marker.VALUE)",
            ],
            capture_output=True,
            text=True,
        )
        seen.append((result, marker))

    monkeypatch.setattr(run_touched_tests, "execute_gate", execute_current)
    run_touched_tests.execute_groups(
        ["services/x/job.py"], [(outbound, ["services/x/job.py"])], gate=True
    )
    assert seen[0][0].returncode == 1
    assert "services/x/job.py" in seen[0][0].stdout
    assert seen[0][1].returncode == 0, seen[0][1].stderr
    assert seen[0][1].stdout.strip() == "outbound"
    assert before == (
        source.read_bytes(),
        git("status", "--porcelain=v1"),
        git("diff", "--cached"),
    )
    assert os.environ["PYTHONPATH"] == str(policy.ROOT)


def test_missing_inventory_guard_rejects_runtime_change(tmp_path, monkeypatch):
    """An active policy cannot silently skip its deleted inventory test."""
    policy_file = tmp_path / "scripts/polling_policy.py"
    policy_file.parent.mkdir(parents=True)
    policy_file.touch()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    source = tmp_path / "services/example/job.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "without guard",
        ],
        cwd=tmp_path,
        check=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    source.write_text("VALUE = 2\n")
    monkeypatch.chdir(tmp_path)
    for path in ("services/example/job.py", run_touched_tests.POLLING_GUARD):
        with pytest.raises(ValueError, match="polling inventory guard.*missing"):
            run_touched_tests.execute_groups([path], [(sha, [path])], gate=True)
    assert source.read_text() == "VALUE = 2\n"


def test_catalog_selects_recorded_and_mcp_folder_readers_only(tmp_path, monkeypatch):
    """Catalog routing keeps real readers without unrelated catalog labels."""
    path = "catalog/mcp/clock/server.py"
    guard = "cli/tests/test_polling_guard_inventory.py"
    mapped = "cli/tests/test_recorded.py"
    reader = "cli/tests/test_mcp_reader.py"
    unrelated = "cli/tests/test_unrelated.py"
    for name in (guard, mapped, reader, unrelated):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        run_touched_tests,
        "_suite_texts",
        lambda _root: [
            (reader, 'root = "catalog/mcp"'),
            (unrelated, 'scope = "catalog"'),
        ],
    )
    monkeypatch.setattr(
        run_touched_tests,
        "coverage_map",
        lambda: run_touched_tests.CoverageMap(
            commit="unused", recorded="2026-11-06", files={path: (mapped,)}
        ),
    )
    roots, _, unknown = run_touched_tests._touched_surfaces([path])
    assert {guard, mapped, reader} <= set(roots)
    assert unrelated not in roots
    assert not unknown


def test_dirty_caller_classifier_does_not_hide_outbound_poll(tmp_path):
    """Use the committed classifier even if the caller edited its own copy."""
    import os
    import shutil
    import sys

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    root = policy.ROOT
    for name in (
        "run_touched_tests.py",
        "coverage_map.py",
        "import_cache.py",
        "suite_lock.py",
        "polling_policy.py",
    ):
        target = tmp_path / "scripts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(root / "scripts" / name, target)
    for name in ("lanes", "polling_guard"):
        shutil.copytree(
            root / "scripts" / name,
            tmp_path / "scripts" / name,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    (tmp_path / ".gitignore").write_text("__pycache__/\n")
    (tmp_path / "scripts/polling_policy.json").write_text('{"version":1,"sites":[]}')
    guard = tmp_path / "cli/tests/test_polling_guard_inventory.py"
    guard.parent.mkdir(parents=True)
    guard.touch()
    source = tmp_path / "services/x/job.py"
    source.parent.mkdir(parents=True)
    source.write_text("import time\nwhile True: time.sleep(1)\n")
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "outbound",
        ],
        check=True,
    )
    sha = subprocess.run(
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    common = tmp_path / "scripts/polling_guard/common.py"
    original = common.read_text()
    text = original.replace(
        '    """Classify runtime inputs; each scanner selects its supported types."""',
        '    """Classify runtime inputs; each scanner selects its supported types."""'
        "\n    return False",
    )
    assert text != original
    common.write_text(text)
    before = common.read_bytes()
    before_index = subprocess.run(
        [*git, "diff", "--cached"], capture_output=True, check=True
    ).stdout
    driver = """from scripts import run_touched_tests as gate
import subprocess, sys
path = "services/x/job.py"
def run(_paths):
    '''Run the admitted inventory against the outbound source.'''
    assert gate.POLLING_GUARD in gate._shared_guard_readers(path)
    result = subprocess.run(
        [sys.executable, "scripts/polling_policy.py", "--language", "all"],
        capture_output=True, text=True,
    )
    assert result.returncode == 1 and path in result.stdout
gate.execute_gate = run
gate.execute_groups([path], [(sys.argv[1], [path])], gate=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", driver, sha],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert common.read_bytes() == before
    assert (
        subprocess.run(
            [*git, "diff", "--cached"], capture_output=True, check=True
        ).stdout
        == before_index
    )
