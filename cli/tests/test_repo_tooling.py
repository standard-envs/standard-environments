"""Regression tests for repository-local developer tooling."""

from __future__ import annotations

import ast
import importlib.util
import json
import math
import os
import pwd
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml

# Review finding shown invalid: ge-api is a workspace dependency of the project these
# tests run in, and importing LABELS states the runner labels once (Code rule 3).
from ge_api.services.review_runners import LABELS
from ge_okf.graph import GRAPH_EXPORTS
from scripts import run_touched_tests
from scripts.surface_map import dotted_names, is_source

#: Tooling files shared by every synthetic pre-push repository.
HOOK_TOOLING_FILES = (
    "gate_temp.py",
    "run_touched_tests.py",
    "surface_map.py",
    "compile_graph.py",
    "import_cache.py",
    "review_receipt.py",
    "suite_lock.py",
    "polling_parser_install.py",
    "ssh_keepalive.sh",
)
GE_CORE_SRC = Path(__file__).parents[2] / "packages/ge-core/src"


def _ge_core_imports(source: Path) -> set[str]:
    """The `ge_core` modules *source* imports, leaving out `except` fallbacks."""
    # Review finding shown invalid: a TYPE_CHECKING-only import is copied too, which
    # costs a file and breaks nothing; a real checkout carries it anyway.
    found: set[str] = set()
    inside = source.is_relative_to(GE_CORE_SRC)
    package = source.relative_to(GE_CORE_SRC).parts[:-1] if inside else ()
    nodes: list[ast.AST] = [ast.parse(source.read_text())]
    while nodes:
        node = nodes.pop()
        if isinstance(node, ast.ExceptHandler):
            continue
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else ()
            module = ".".join([*base, *(node.module.split(".") if node.module else [])])
            found.add(module)
            found.update(f"{module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        nodes.extend(ast.iter_child_nodes(node))
    return {name for name in found if name.split(".")[0] == "ge_core"}


def _ge_core_file(module: str) -> Path | None:
    """The file of dotted *module* under ge-core, or None where it names no module."""
    path = GE_CORE_SRC.joinpath(*module.split("."))
    options = (path.with_suffix(".py"), path / "__init__.py")
    return next((option for option in options if option.is_file()), None)


def _copy_ge_core(checkout: Path) -> None:
    """Copy the `ge_core` files the hook tooling imports into *checkout*, where the
    hook's bare interpreter looks for them, as it does in a real checkout."""
    scripts = Path(__file__).parents[2] / "scripts"
    pending: set[str] = set()
    for name in HOOK_TOOLING_FILES:
        if name.endswith(".py"):
            pending |= _ge_core_imports(scripts / name)
    files: set[Path] = set()
    while pending:
        source = _ge_core_file(pending.pop())
        if source is None or source in files:
            continue
        files.add(source)
        # An `__init__` is copied but its imports are not followed: ge_core's loads
        # `config` only on first use.
        if source.name != "__init__.py":
            pending |= _ge_core_imports(source)
    for source in files.copy():
        for parent in source.relative_to(GE_CORE_SRC).parents:
            if (init := GE_CORE_SRC / parent / "__init__.py").is_file():
                files.add(init)
    for source in files:
        target = checkout / "packages/ge-core/src" / source.relative_to(GE_CORE_SRC)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def test_ge_core_imports_leave_out_except_fallbacks(tmp_path: Path) -> None:
    """The import tried first is derived; the one in its `except` handler is not."""
    source = tmp_path / "tool.py"
    source.write_text(
        "try:\n    from ge_core.process_identity import x\n"
        "except ModuleNotFoundError:\n    from ge_core.harbor_runtime import x\n"
    )

    found = {name for name in _ge_core_imports(source) if _ge_core_file(name)}

    assert found == {"ge_core.process_identity"}


def test_ge_core_imports_follow_relative_imports(tmp_path, monkeypatch) -> None:
    """A module's relative imports of its siblings are derived as their dotted names."""
    package = tmp_path / "ge_core"
    package.mkdir()
    for name in ("__init__", "b", "c"):
        (package / f"{name}.py").write_text("")
    source = package / "a.py"
    source.write_text("from .b import x\nfrom . import c\n")
    monkeypatch.setattr(sys.modules[__name__], "GE_CORE_SRC", tmp_path)

    found = {name for name in _ge_core_imports(source) if _ge_core_file(name)}

    assert found == {"ge_core", "ge_core.b", "ge_core.c"}


def test_the_copied_hook_tooling_imports_on_a_bare_interpreter(tmp_path: Path) -> None:
    """With no site-packages, the copied `gate_temp` finds `ge_core` in the copy."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in HOOK_TOOLING_FILES:
        shutil.copy2(Path(__file__).parents[2] / "scripts" / name, scripts / name)
    _copy_ge_core(tmp_path)

    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; sys.path[:0] = ['.']; import gate_temp",
        ],
        cwd=scripts,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def _load_suite_lock():
    path = Path(__file__).parents[2] / "scripts" / "suite_lock.py"
    spec = importlib.util.spec_from_file_location("ge_test_suite_lock", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_suite_lock_is_private_and_scoped_to_the_current_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_lock = _load_suite_lock()

    assert Path(suite_lock.lock_path(uid=501)).name == "ge-full-suite-501.lock"
    assert suite_lock.lock_path(uid=501) != suite_lock.lock_path(uid=502)

    monkeypatch.setattr(suite_lock.os, "geteuid", lambda: 501)
    monkeypatch.setattr(
        suite_lock,
        "lock_path",
        lambda *, uid=None: str(tmp_path / "ge-full-suite-501.lock"),
    )
    monkeypatch.setattr(
        suite_lock.sys,
        "argv",
        ["suite_lock.py", "--", sys.executable, "-c", "raise SystemExit(0)"],
    )
    assert suite_lock.main() == 0
    slot = tmp_path / "ge-lane-0.lock"
    assert slot.is_file()
    assert stat.S_IMODE(slot.stat().st_mode) == 0o600


def test_suite_lock_path_ignores_process_temp_directory_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_lock = _load_suite_lock()

    monkeypatch.setenv("TMPDIR", "/tmp/first")
    monkeypatch.setenv("TEMP", "/tmp/second")
    monkeypatch.setenv("TMP", "/tmp/third")
    first = suite_lock.lock_path(uid=501)

    monkeypatch.setenv("TMPDIR", "/var/tmp/other-first")
    monkeypatch.setenv("TEMP", "/var/tmp/other-second")
    monkeypatch.setenv("TMP", "/var/tmp/other-third")

    assert first == suite_lock.lock_path(uid=501)
    assert first == str(Path.home() / ".cache" / "ge-gate" / "ge-full-suite-501.lock")


def test_the_suite_lock_follows_the_account_and_not_home(tmp_path: Path) -> None:
    """One user's suites take one lock even when a wrapper hands a run another `HOME`:
    the folder comes from the account's home, which the environment cannot move."""
    scripts = Path(__file__).parents[2] / "scripts"
    account_home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    shown = subprocess.run(
        [
            sys.executable,
            "-c",
            "import suite_lock; print(suite_lock.lock_path(uid=501))",
        ],
        env={**os.environ, "PYTHONPATH": str(scripts), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )

    assert shown.stdout.strip() == str(
        account_home / ".cache" / "ge-gate" / "ge-full-suite-501.lock"
    )


def test_a_suite_run_through_the_lock_keeps_its_temp_files_under_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper gives its child the worktree temp folder and that slot's `gwN`."""
    suite_lock = _load_suite_lock()
    seen = tmp_path / "seen"
    monkeypatch.setenv("TMPDIR", str(tmp_path / "callers-own"))
    monkeypatch.setattr(
        suite_lock,
        "lock_path",
        lambda *, uid=None: str(tmp_path / "ge-full-suite-501.lock"),
    )
    held = [suite_lock.acquire_slots(1) for _ in range(4)]
    report = (
        "import os, tempfile\n"
        f"open({str(seen)!r}, 'w').write("
        "tempfile.gettempdir() + '\\n' + os.environ['PYTEST_XDIST_WORKER'])"
    )
    monkeypatch.setattr(
        suite_lock.sys, "argv", ["suite_lock.py", "--", sys.executable, "-c", report]
    )

    try:
        assert suite_lock.main() == 0
    finally:
        for slots in held:
            slots.close()

    expected = Path.home() / ".cache" / "ge-gate-tmp" / Path.cwd().name
    folder, worker = seen.read_text().splitlines()
    assert Path(folder) == expected
    taken = {f"gw{index}" for slots in held for index in slots.indexes}
    assert re.fullmatch(r"gw\d+", worker) and worker not in taken
    assert suite_lock.gate_temp_dir("/work/trees/ticket-123") == str(
        Path.home() / ".cache" / "ge-gate-tmp" / "ticket-123"
    )


def test_a_gate_temp_folder_already_chosen_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook checks a pushed commit out into a folder named `tree`; suites started
    there keep the temp folder the gate chose for the worktree that pushed."""
    suite_lock = _load_suite_lock()
    chosen = Path.home() / ".cache" / "ge-gate-tmp" / "ticket-123"
    monkeypatch.setenv("TMPDIR", str(chosen))
    monkeypatch.chdir(tmp_path)

    assert suite_lock.gate_temp_dir() == str(chosen)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "elsewhere"))
    assert suite_lock.gate_temp_dir() == str(
        Path.home() / ".cache" / "ge-gate-tmp" / tmp_path.name
    )


def test_the_gate_points_everything_it_starts_at_its_own_temp_folder(
    tmp_path: Path,
) -> None:
    """The classifier's runs (suites, contracts, the pushed-tree checkout) take the one
    folder `suite_lock.gate_temp_dir` names, whatever `TMPDIR` the caller had."""
    scripts = Path(__file__).parents[2] / "scripts"
    expected = Path.home() / ".cache" / "ge-gate-tmp" / tmp_path.name
    program = (
        "import os, stat, run_touched_tests as gate;"
        "os.umask(0o022);"
        "print(gate.use_gate_temp_dir()); print(os.environ['TMPDIR']);"
        "print(oct(stat.S_IMODE(os.stat(os.environ['TMPDIR']).st_mode)))"
    )
    try:
        shown = subprocess.run(
            [sys.executable, "-c", program],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(scripts), "TMPDIR": "/nowhere"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert shown.stdout.split() == [str(expected), str(expected), "0o700"]
        assert expected.is_dir()
    finally:
        shutil.rmtree(expected, ignore_errors=True)


def test_the_verifier_example_writes_its_output_outside_the_checkout() -> None:
    """The README's self-check is throwaway output: it goes to a folder under
    `~/.cache` that the reader makes first, so Docker does not create it as root."""
    readme = (
        Path(__file__).parents[2] / "images" / "verifier" / "README.md"
    ).read_text()
    scratch = "~/.cache/ge-verifier-example"

    assert f"-v {scratch}:/logs/verifier" in readme
    assert readme.index(f"mkdir -p {scratch}") < readme.index(f"-v {scratch}:")


def test_the_gate_temp_folder_is_private_even_when_it_already_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suite files and the pushed-tree checkout land here: mode 0700 whatever the
    umask, and a folder an older run left open is closed."""
    suite_lock = _load_suite_lock()
    monkeypatch.setattr(suite_lock, "_CACHE", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "callers-own"))
    monkeypatch.chdir(tmp_path)
    old_umask = os.umask(0o022)
    try:
        made = Path(suite_lock.make_gate_temp_dir())
        assert stat.S_IMODE(made.stat().st_mode) == 0o700
        made.chmod(0o755)
        assert suite_lock.make_gate_temp_dir() == str(made)
        assert stat.S_IMODE(made.stat().st_mode) == 0o700
    finally:
        os.umask(old_umask)


#: The proxy tests' instance, and libpq's own limit on a Unix socket path.
PROXY_INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-postgres"
LIBPQ_SOCKET_BYTES = 103


def _proxy_task(tmp_path: Path, socket_root: Path) -> subprocess.CompletedProcess[str]:
    """Run the `control-plane:db:proxy` task's script against a fake proxy binary."""
    root = Path(__file__).parents[2]
    script = tomllib.loads((root / "mise.toml").read_text())["tasks"][
        "control-plane:db:proxy"
    ]["run"]
    work = tmp_path / "dev"
    (work / ".terraform").mkdir(parents=True)
    target = work / ".terraform" / "ge-cloud-sql-target.env"
    target.write_text(f"GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME={PROXY_INSTANCE}\n")
    target.chmod(0o600)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    proxy = fake_bin / "cloud-sql-proxy"
    proxy.write_text('#!/usr/bin/env bash\necho started "$@"\n')
    proxy.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", script],
        cwd=work,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GE_CLOUD_SQL_PROXY_SOCKET_ROOT": str(socket_root),
        },
        capture_output=True,
        text=True,
    )


def test_the_proxy_refuses_a_socket_path_libpq_cannot_use(tmp_path: Path) -> None:
    """The default root follows `HOME`; past libpq's 103 bytes the proxy would start
    and every connection fail, so the task stops first and names the setting."""
    refused = _proxy_task(tmp_path / "long", tmp_path / ("s" * 80))
    assert refused.returncode == 2, refused.stdout
    assert "GE_CLOUD_SQL_PROXY_SOCKET_ROOT" in refused.stderr
    assert "started" not in refused.stdout

    cache = Path.home() / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    # The started case needs root + "/<instance>/.s.PGSQL.5432" within libpq's limit.
    short = Path(tempfile.mkdtemp(prefix="", dir=cache))
    try:
        socket = f"{short.resolve()}/{PROXY_INSTANCE}/.s.PGSQL.5432"
        if len(socket.encode()) > LIBPQ_SOCKET_BYTES:
            pytest.skip(
                f"$HOME/.cache is too long for a {LIBPQ_SOCKET_BYTES}-byte socket"
            )
        started = _proxy_task(tmp_path / "short", short)
    finally:
        shutil.rmtree(short, ignore_errors=True)
    assert started.returncode == 0, started.stderr
    assert "started --unix-socket" in started.stdout


def test_the_suite_lock_makes_its_own_private_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first run on a machine creates the lock folder, mode 0700."""
    suite_lock = _load_suite_lock()
    folder = tmp_path / "cache" / "ge-gate"
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", str(folder))
    monkeypatch.setattr(
        suite_lock.sys,
        "argv",
        ["suite_lock.py", "--", sys.executable, "-c", "raise SystemExit(0)"],
    )

    assert suite_lock.main() == 0
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    names = sorted(path.name for path in folder.iterdir())
    assert names == [
        f"ge-full-suite-{os.geteuid()}.lock",
        *[f"ge-lane-{index}.lock" for index in range(10)],
        "ge-lane-admit.lock",
        "ge-lane-wake.stamp",
    ]
    assert {stat.S_IMODE(path.stat().st_mode) for path in folder.iterdir()} == {0o600}


def test_pytest_defaults_exclude_docker_but_explicit_selection_runs_it(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).parents[2]
    probe = tmp_path / "test_marker_probe.py"
    probe.write_text(
        "import pytest\n\n"
        "def test_unit():\n    pass\n\n"
        "@pytest.mark.docker\ndef test_docker():\n    pass\n",
        encoding="utf-8",
    )

    default = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(repo / "pyproject.toml"),
            str(probe),
            "-q",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    explicit = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(repo / "pyproject.toml"),
            str(probe),
            "-q",
            "-m",
            "docker",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )

    assert default.returncode == 0, default.stdout + default.stderr
    assert "1 passed, 1 deselected" in default.stdout
    assert explicit.returncode == 0, explicit.stdout + explicit.stderr
    assert "1 passed, 1 deselected" in explicit.stdout


def test_ci_okf_checks_have_history_and_a_merge_base() -> None:
    workflow = (
        Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")
    lint = workflow.split("  lint:\n", maxsplit=1)[1]

    assert re.search(
        r"uses: actions/checkout@[0-9a-f]{40} # v[^\n]+\n"
        r"\s+with:\n"
        r"\s+fetch-depth: 0\n"
        r"\s+persist-credentials: false",
        lint,
    )
    assert "if: github.event_name == 'pull_request'" not in lint
    # A branch dispatch has no PR base or `before`; compare with its merge base.
    assert "PR_BASE: ${{ github.event.pull_request.base.sha }}" in lint
    assert "PUSH_BEFORE: ${{ github.event.before }}" in lint
    assert 'base="${PR_BASE:-$PUSH_BEFORE}"' in lint
    assert '[ -n "$base" ] || base="$(git merge-base origin/main HEAD)"' in lint
    assert "github.sha" not in lint
    assert "ge-okf freshness okf/ --no-strict --external-root .notes" in lint
    assert '--base "$OKF_BASE" --json --summary-file "$GITHUB_STEP_SUMMARY"' in lint
    assert "ge-okf impact okf/ --policy okf/coverage-policy.json" in lint
    assert '--base "$OKF_BASE"\n' in lint
    assert "if: always()" in lint
    assert "name: okf-freshness" in lint
    assert "path: ${{ runner.temp }}/okf-freshness.json" in lint


def test_pre_push_code_review_plugin_markdown_still_runs_cli_tests(
    tmp_path: Path,
):
    """A prompt (SKILL.md) in the code-review plugin runs the temp-folder guard on
    its code blocks, and the plugin's own suite, which fails when its evals were not
    regenerated."""
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "packages/plugins/code-review/src/plugin/skills/review-tests/SKILL.md",
        capture_all=True,
        # The plugin's suite is in the repository, as it is in this one: a plugin
        # folder with no `tests/` selects none.
        extra_base_paths=("packages/plugins/code-review/tests/test_generator.py",),
    )
    assert "<cli/tests/test_temp_folder_guard.py>" in calls[-1]
    assert "<packages/plugins/code-review/tests>" in calls[-1]


def test_code_review_workflow_reviews_only_ready_same_repository_prs() -> None:
    """Drafts, forks and Dependabot are not reviewed; the last two get no secrets."""
    workflow = yaml.safe_load(
        (
            Path(__file__).parents[2] / ".github" / "workflows" / "code-review.yml"
        ).read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["review"]
    guard = " ".join(job["if"].split())
    assert guard == (  # exact: every condition must hold, and nothing may widen it
        "!github.event.pull_request.draft && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "github.event.pull_request.user.login != 'dependabot[bot]'"
    )
    checkout = job["steps"][0]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 0  # the action needs the merge base
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    # PyYAML reads the bare `on:` key as True.
    triggers = workflow[True]["pull_request"]["types"]
    assert set(triggers) == {
        "opened",
        "synchronize",
        "reopened",
        "ready_for_review",
    }
    review = job["steps"][1]
    assert review["uses"] == "./packages/plugins/code-review"
    assert review["with"] == {
        "se-api-key": "${{ secrets.SE_API_KEY }}",
        "github-token": "${{ github.token }}",
    }


def test_review_workflows_run_the_default_branch_tool_on_bot_branches() -> None:
    """A `bot/` pull request is reviewed by the default branch's copy of the tool, so
    code an alert-triage actor pushed never runs beside the SE key (PR 1827)."""
    workflows = Path(__file__).parents[2] / ".github" / "workflows"
    is_bot = "startsWith(github.event.pull_request.head.ref, 'bot/')"
    trusted = "github.event.repository.default_branch"
    steps = yaml.safe_load((workflows / "code-review.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]["review"]["steps"]
    own, fetch, main = steps[1], steps[2], steps[3]
    assert len(steps) == 4
    assert own["uses"] == "./packages/plugins/code-review"
    assert own["if"] == f"${{{{ !{is_bot} }}}}"
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", fetch["uses"])
    assert fetch["if"] == main["if"] == f"${{{{ {is_bot} }}}}"
    assert fetch["with"] == {
        "ref": f"${{{{ {trusted} }}}}",
        "persist-credentials": False,
        "sparse-checkout": "packages/plugins/code-review\n",
        "path": ".review-tool",
    }
    assert main["uses"] == "./.review-tool/packages/plugins/code-review"
    assert main["with"] == own["with"]
    ocr = yaml.safe_load(
        (workflows / "open-code-review.yml").read_text(encoding="utf-8")
    )["jobs"]["review"]["steps"][0]
    assert ocr["with"]["path"] == ".review-tool"
    # The card step imports review_core from the first and runs agent_cli.py from
    # the second.
    assert ocr["with"]["sparse-checkout"].split() == [
        "packages/plugins/code-review",
        "packages/plugins/open-code-review",
    ]
    # Others take the merge commit the workflow runs from, so a branch older than
    # read-card.sh still has it (PR 2213).
    assert ocr["with"]["ref"] == f"${{{{ {is_bot} && {trusted} || github.sha }}}}"


def test_review_workflows_run_on_the_review_runners_with_a_per_run_label() -> None:
    """Both review jobs ask for the review runners' labels and one naming the run, so
    the one-job runner started for a run serves that run alone."""
    # Review finding shown invalid: code-review-base-change.yml cannot set `runs-on` on
    # a job that calls a workflow, and the title-or-body-edit test below pins that job
    # to exactly `if`, `uses` and `secrets`.
    workflows = Path(__file__).parents[2] / ".github" / "workflows"
    for name in ("code-review.yml", "open-code-review.yml"):
        runs_on = yaml.safe_load((workflows / name).read_text(encoding="utf-8"))[
            "jobs"
        ]["review"]["runs-on"]
        assert set(runs_on) >= LABELS, name
        assert [label for label in runs_on if label not in LABELS] == [
            "review-${{ github.run_id }}-${{ github.run_attempt }}"
        ], name


def test_code_review_title_or_body_edit_leaves_the_review_check_alone() -> None:
    """Only the base-change workflow hears `edited`: a title or body edit neither
    cancels the review (PR 835) nor posts a skipped `review` over it (PR 840)."""
    workflows = Path(__file__).parents[2] / ".github" / "workflows"
    review = yaml.safe_load((workflows / "code-review.yml").read_text(encoding="utf-8"))
    rereview = yaml.safe_load(
        (workflows / "code-review-base-change.yml").read_text(encoding="utf-8")
    )
    # PyYAML reads the bare `on:` key as True.
    assert "edited" not in review[True]["pull_request"]["types"]
    assert "workflow_call" in review[True]
    assert "concurrency" not in review  # workflow-level groups apply before `if:`
    assert review["jobs"]["review"]["concurrency"] == {
        "group": "code-review-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
    assert rereview[True] == {"pull_request": {"types": ["edited"]}}
    assert rereview["jobs"] == {
        "rereview": {
            "if": "github.event.changes.base",
            "uses": "./.github/workflows/code-review.yml",
            "secrets": "inherit",
        }
    }
    assert rereview["permissions"] == review["permissions"]


def test_no_file_is_tracked_under_docs() -> None:
    """okf/ is the only documentation; plans and working notes go to .notes."""
    repo = Path(__file__).parents[2]
    tracked = subprocess.run(
        ["git", "ls-files", "--", "docs"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert tracked == [], "move these into okf/ as notes, or out of the repo"


def test_the_notes_link_is_ignored_and_not_tracked() -> None:
    """`.notes` is each clone's own link, never tracked, ignored by this repository's
    own rule; a `.notes/` line fails this, as it matches only a folder."""
    repo = Path(__file__).parents[2]
    tracked = subprocess.run(
        ["git", "ls-files", "--", ".notes"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert tracked == []
    # -v names the matching rule, so a global or info/exclude `.notes` cannot stand in.
    rule = subprocess.run(
        ["git", "check-ignore", "-v", ".notes"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    assert rule.split("\t")[0].split(":", 2)[::2] == [".gitignore", ".notes"], rule


def test_ci_okf_base_step_fails_when_the_merge_base_is_unavailable(tmp_path: Path):
    workflow = yaml.safe_load(
        (Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml").read_text()
    )
    step = next(
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if step.get("name") == "Resolve the OKF merge base"
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    env_file = tmp_path / "github-env"
    env = {**os.environ, "GITHUB_ENV": str(env_file), "PR_BASE": "", "PUSH_BEFORE": ""}
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "OKF_BASE=\n" not in (env_file.read_text() if env_file.exists() else "")


def test_okf_graph_exports_are_ignored_not_committed() -> None:
    # The exports derive from the notes; committed copies conflicted on every merge.
    repo = Path(__file__).parents[2]
    exports = [f"okf/{export.file_name}" for export in GRAPH_EXPORTS]
    assert "okf/graph.json" in exports and "okf/graph.html" in exports
    tracked = subprocess.run(
        ["git", "ls-files", "--", *exports],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    ignored = subprocess.run(
        ["git", "check-ignore", "--", *exports],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    assert tracked == []
    assert sorted(ignored) == sorted(exports)


def test_okf_graph_html_snapshot_is_committed_not_ignored() -> None:
    """The dated page under okf/diagrams is tracked; only okf/graph.html is ignored."""
    repo = Path(__file__).parents[2]
    snapshot = "okf/diagrams/graph.html"
    tracked = subprocess.run(
        ["git", "ls-files", "--", snapshot],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    ignored = subprocess.run(
        ["git", "check-ignore", "--", snapshot],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    assert tracked == [snapshot]
    assert ignored == []
    assert 'id="okf-graph-data"' in (repo / snapshot).read_text(encoding="utf-8")


_Tag = tuple[str, dict[str, str], str]


class _PageTags(HTMLParser):
    """Collect a page's tags in source order as a browser reads them, each with the
    text that follows it."""

    def __init__(self) -> None:
        """Start with no tags read."""
        super().__init__()
        self.tags: list[_Tag] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Keep the tag and its attributes; the first of a repeated name wins."""
        first: dict[str, str] = {}
        for name, value in attrs:
            first.setdefault(name, value or "")
        self.tags.append((tag, first, ""))

    def handle_endtag(self, tag: str) -> None:
        """Keep a closing tag as `/name`."""
        self.tags.append((f"/{tag}", {}, ""))

    def handle_data(self, data: str) -> None:
        """Add text, entities decoded, to the tag it follows."""
        if self.tags:
            name, attrs, text = self.tags[-1]
            self.tags[-1] = (name, attrs, text + data)


def _page_tags(page: str) -> list[_Tag]:
    """Read every tag of a page in source order: its name (`/name` when closing), its
    attributes and the text up to the next tag."""
    parser = _PageTags()
    parser.feed(page)
    parser.close()
    return parser.tags


def _view_width(view_box: str) -> float | None:
    """Width of a viewBox wherever its corner sits, or None when SVG would not draw it.
    Its ASCII numbers may take a sign, fraction or exponent."""
    # SVG 1.1's <number> needs a digit after a decimal point, so "1280." is refused;
    # only transform's own grammar takes it.
    num = r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
    ws = r"[ \t\r\n]"
    sep = rf"(?:{ws}+,?{ws}*|,{ws}*)"
    view = re.fullmatch(rf"{ws}*{num}{sep}{num}{sep}{num}{sep}{num}{ws}*", view_box)
    if not view:
        return None
    x, y, width, height = (float(number) for number in view.groups())
    finite = all(math.isfinite(number) for number in (x, y, width, height))
    return width if finite and width > 0 and height > 0 else None


def _system_design_page() -> tuple[str, list[tuple[str, str]], list[_Tag], float]:
    """Load the system design page, its flat CSS rules, the tags inside its map (the
    `<svg>` inside the `.scroll` box) and the map's viewBox width."""
    repo = Path(__file__).parents[2]
    page = (repo / "okf/diagrams/system-design.html").read_text(encoding="utf-8")
    rules = re.findall(r"^\s*([^{}@\n]+?)\s*\{([^{}]*)\}", page, re.MULTILINE)
    tags = _page_tags(page)
    (start,) = [
        at + 1
        for at, (name, attrs, _text) in enumerate(tags)
        if name == "div" and "scroll" in attrs.get("class", "").split()
    ]
    end = next(at for at in range(start, len(tags)) if tags[at][0] == "/svg")
    view_width = _view_width(tags[start][1].get("viewbox", ""))
    assert tags[start][0] == "svg" and view_width is not None, tags[start]
    return page, rules, tags[start + 1 : end], view_width


def test_okf_view_width_takes_only_viewboxes_svg_accepts() -> None:
    """Single commas, spaces and newlines split viewBox numbers, which may carry a sign,
    fraction or exponent; a viewBox SVG ignores or draws nothing from gets None."""
    for view_box in (
        "0 0 1280 520",
        "0,0,1280,520",
        " 0, 0 ,1280\n520 ",
        "0 0 1.28e3 520",
        "-0 +0 128E1 5.2e2",
        "0 0 .128e4 520",
        "10 0 1280 520",
        "-10 5.5 1280 520",
    ):
        assert _view_width(view_box) == 1280, view_box
    for view_box in (
        "0,,0,1280,520",
        "0 0 1280",
        "0 0 1280 , , 520",
        "0 0 1.2.8 520",
        "0 0 1280e 520",
        "0 0 -1280 520",
        "0 0 1280 0",
        "1e999 0 1280 520",
        "٠ 0 1280 520",
        "0 0 1280 520",
        "0 0 1280 1e999",
        "0 0 1280. 520",
    ):
        assert _view_width(view_box) is None, view_box


def test_okf_page_tags_read_past_a_quoted_greater_than() -> None:
    """A `>` inside a quoted attribute value ends no tag, so the attributes after it
    still reach the system design page tests."""
    tags = _page_tags('<text data-note="a > b" class="lbl" x="4">judge</text>')
    assert tags == [
        ("text", {"data-note": "a > b", "class": "lbl", "x": "4"}, "judge"),
        ("/text", {}, ""),
    ]


def test_okf_system_design_map_fits_its_wrapper() -> None:
    """The map never narrows below its viewBox, and the page wrapper holds it
    with the scroll box's padding and borders at every window width."""
    _page, rules, _drawing, view_width = _system_design_page()
    # A viewBox unit draws at 1px or more only while the map never narrows below it.
    (fit,) = [body for selector, body in rules if selector == ".scroll svg"]
    min_width = re.search(r"min-width:\s*([\d.]+)px", fit)
    assert min_width is not None and float(min_width[1]) >= view_width
    # `.wrap` must fit the SVG's minimum width plus the scroll box's padding and borders
    # (section and figure add no margin), or the map scrolls sideways at every width.
    (wrap,) = [body for selector, body in rules if selector == ".wrap"]
    (box,) = [body for selector, body in rules if selector == ".scroll"]
    max_width = re.search(r"max-width:\s*([\d.]+)px", wrap)
    padding = re.search(r"padding:([^;]+)", box)
    border = re.search(r"border:\s*([\d.]+)px", box)
    assert max_width is not None and padding is not None and border is not None
    sides = [float(px) for px in re.findall(r"([\d.]+)px", padding[1])]
    assert len(sides) == len(padding[1].split()), padding[1]
    right = sides[1] if len(sides) > 1 else sides[0]
    left = sides[3] if len(sides) == 4 else right
    needed = float(min_width[1]) + right + left + 2 * float(border[1])
    assert float(max_width[1]) >= needed, (max_width[1], needed)


def test_okf_system_design_map_keeps_label_floor() -> None:
    """No label on the system design map draws under 12px."""
    _page, rules, drawing, _view_width = _system_design_page()
    labels = [attrs for name, attrs, _text in drawing if name == "text"]
    assert labels
    # A rule reaches a label when a selector ends in `text`, or in classes and an id the
    # label carries with no other element named (`.s`, `svg text.s`, `#key`).
    reach: list[tuple[set[str], str]] = []
    for selector, body in rules:
        for part in selector.split(","):
            last = re.split(r"[\s>+~]+", part.strip())[-1]
            last = re.sub(r"::?[\w-]+(\([^)]*\))?|\[[^\]]*\]", "", last)
            shape = re.fullmatch(r"([\w*-]*)((?:[.#][\w-]+)*)", last)
            if shape and shape[1] in {"", "*", "text"} and (shape[1] or shape[2]):
                names = set(re.findall(r"[.#][\w-]+", shape[2]))
                reach += [
                    (names, size) for size in re.findall(r"font-size:([^;]+)", body)
                ]
    for attrs in labels:
        assert attrs.get("class") and not {"font-size", "style"} & attrs.keys(), attrs
        own = {f".{name}" for name in attrs["class"].split()}
        own |= {f"#{attrs['id']}"} if "id" in attrs else set()
        sizes = [size.strip() for names, size in reach if names <= own]
        assert sizes, attrs
        # Even a size a more specific rule overrides must clear 12px: a label that
        # loses the override (a renamed class, a dropped rule) falls back to it.
        for size in sizes:
            px = re.fullmatch(r"([\d.]+)px", size)
            assert px is not None and float(px[1]) >= 12, (attrs, size)


def test_okf_system_design_scroll_boxes_take_keyboard_focus() -> None:
    """Each box on the system design page that scrolls sideways takes keyboard
    focus under its own section heading's name."""
    page, rules, _drawing, _view_width = _system_design_page()
    # Safari leaves a scroll box out of the tab order unless it carries tabindex; it is
    # a group, since its named section is already the landmark a region would repeat.
    tags = _page_tags(page)
    # A browser names a box after the first element with its id, so ids must be unique.
    ids = [attrs["id"] for _n, attrs, _t in tags if attrs.get("id")]
    assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})
    where = {
        attrs["id"]: at for at, (_n, attrs, _t) in enumerate(tags) if attrs.get("id")
    }
    scrollers = {
        part.strip()[1:]
        for selector, body in rules
        if re.search(r"overflow(?:-x)?:\s*(?:auto|scroll)", body)
        for part in selector.split(",")
        if re.fullmatch(r"\.[\w-]+", part.strip())
    }
    assert scrollers
    found: set[str] = set()
    sections: list[tuple[str | None, int]] = []
    for at, (name, attrs, _text) in enumerate(tags):
        if name == "/section":
            named, start = sections.pop()
            assert named is None or start < where.get(named, -1) < at, named
            continue
        if name == "section":
            sections.append((attrs.get("aria-labelledby"), at))
            continue
        box = (
            set(attrs.get("class", "").split()) & scrollers if name == "div" else set()
        )
        if box:
            found |= box
            heading = attrs.get("aria-labelledby")
            assert attrs.get("tabindex") == "0" and attrs.get("role") == "group", attrs
            assert heading is not None and heading in where, attrs
            assert sections and heading == sections[-1][0], attrs
    assert found == scrollers


def _edge_segments(path: str) -> list[tuple[float, float, float, float]]:
    """Boxes of an edge path's runs: only M, H and V, each with exactly its numbers,
    and at least one run, so a run this reader would skip fails instead."""
    assert set(re.findall(r"[A-Za-z]", path)) <= {"M", "H", "V"}, path
    x = y = 0.0
    segments = []
    for move, value in re.findall(r"([MHV])([^MHV]*)", path):
        # The page supplies 19 literal edge paths; all are fully consumed, with
        # no runtime or generated input supplying other paths to this check.
        to = [float(v) for v in re.findall(r"-?[\d.]+", value)]
        assert len(to) == (2 if move == "M" else 1), path
        if move == "M":
            x, y = to
            continue
        nx, ny = (to[0], y) if move == "H" else (x, to[0])
        segments.append((min(x, nx), min(y, ny), max(x, nx), max(y, ny)))
        x, y = nx, ny
    assert segments, path
    return segments


def test_okf_edge_segments_refuse_a_run_they_would_skip() -> None:
    """H and V take one number, M two, and a path needs a run, so a repeated or
    missing number or an empty edge fails instead of hiding a run from the check."""
    assert _edge_segments("M0 0 H100 V50") == [(0, 0, 100, 0), (100, 0, 100, 50)]
    for path in ("M0 0 H100 200 V50", "M0 0 V", "M0 H100", "", "M0 0"):
        with pytest.raises(AssertionError):
            _edge_segments(path)


def test_okf_system_design_map_keeps_labels_clear_of_other_arrows() -> None:
    """No arrow label or group heading on the system design map touches an arrow's
    line, except the arrow a label names (the last one drawn before it)."""
    page, _rules, drawing, _view_width = _system_design_page()
    css = dict(re.findall(r"^(\.[\w.]+) \{([^}]*)\}", page, re.MULTILINE))

    def number(classes: list[str], prop: str) -> float:
        """Read `prop` from the class rules, the most specific (`.lbl.run`) winning."""
        value = 0.0
        for depth in range(1, len(classes) + 1):
            rule = css.get("." + ".".join(classes[:depth]), "")
            found = re.search(rf"\b{prop}:\s*([\d.]+)", rule)
            value = float(found[1]) if found else value
        return value

    edges: list[tuple[float, list[tuple[float, float, float, float]]]] = []
    marks: list[tuple[str, float, tuple[float, float, float, float], int]] = []
    for name, attrs, text in drawing:
        classes = attrs.get("class", "").split()
        if name == "path" and classes[:1] == ["edge"]:
            segments = _edge_segments(attrs["d"])
            edges.append((number(classes, "stroke-width") / 2, segments))
            continue
        if name != "text" or classes[:1] not in (["h"], ["lbl"]):
            continue
        size = number(classes, "font-size")
        # Widths of 0.38em (narrow), 0.78em (capitals, digits, m, w) and 0.58em bound
        # Chromium's measure of every label here, overestimating by at most 21%.
        thin = "iIljft r.,:;'|!()[]-·/"
        narrow = sum(c in thin for c in text)
        wide = sum(
            c not in thin and (c.isupper() or c.isdigit() or c in "mw@%&") for c in text
        )
        em = 0.38 * narrow + 0.78 * wide + 0.58 * (len(text) - narrow - wide)
        width = (em + len(text) * number(classes, "letter-spacing")) * size
        shift = {"middle": width / 2, "end": width}.get(
            attrs.get("text-anchor", ""), 0.0
        )
        left, base = float(attrs["x"]) - shift, float(attrs["y"])
        box = (left, base - size, left + width, base + size / 4)
        halo = number(classes, "stroke-width") / 2 if classes[0] == "lbl" else 0.0
        marks.append((text, halo, box, len(edges) - 1 if classes[0] == "lbl" else -1))
    assert edges and marks
    for text, halo, box, own in marks:
        for index, (line, segments) in enumerate(edges):
            if index == own:
                continue
            for seg in segments:
                dx = max(0.0, seg[0] - box[2], box[0] - seg[2])
                dy = max(0.0, seg[1] - box[3], box[1] - seg[3])
                assert math.hypot(dx, dy) > halo + line, (text, index, seg)


def test_full_python_suite_excludes_machine_local_markers() -> None:
    repo = Path(__file__).parents[2]
    command = subprocess.check_output(["make", "-n", "test-py"], cwd=repo, text=True)

    assert '-m "not docker and not apex and not gcs and not live"' in command


@pytest.mark.parametrize(
    ("target", "suite"),
    (
        ("test-api", 'services/api/tests -- -m "not docker and not apex and not gcs"'),
        ("test-worker", 'services/worker/tests -- -m "not docker"'),
        ("test-orchestrator", 'services/orchestrator/tests -- -m "not docker"'),
    ),
)
def test_focused_database_suites_use_the_cross_worktree_lock(target: str, suite: str):
    """Each runs under the suite lock on the gate's bounded lanes, never `-n auto`."""
    repo = Path(__file__).parents[2]
    command = subprocess.check_output(
        ["make", "--no-print-directory", "-n", target], cwd=repo, text=True
    )
    assert command.strip() == (
        f"uv run python scripts/lanes/bounded_suite.py gate --suite-lock {suite}"
    )


@pytest.mark.parametrize(
    ("target", "suite"),
    (
        ("test-cli", 'cli -- -m "not docker"'),
        ("test-criteria", 'packages/ge-criteria -- -m "not docker"'),
        (
            "test-adapter-apex",
            'packages/ge-adapter-apex -- -m "not docker and not apex"',
        ),
    ),
)
def test_unlocked_suites_and_the_full_suite_run_on_the_bounded_runner(
    target: str, suite: str
) -> None:
    """Each runs the gate's budget through the runner, not a bare `pytest`."""
    repo = Path(__file__).parents[2]
    command = subprocess.check_output(
        ["make", "--no-print-directory", "-n", target], cwd=repo, text=True
    )
    assert (
        command.strip() == f"uv run python scripts/lanes/bounded_suite.py gate {suite}"
    )


def test_the_full_suite_runs_on_the_bounded_runner_under_the_lock() -> None:
    """`make test-py` shares the suite lock between chunks across every package."""
    repo = Path(__file__).parents[2]
    command = subprocess.check_output(
        ["make", "--no-print-directory", "-n", "test-py"], cwd=repo, text=True
    )
    assert command.startswith(
        "uv run python scripts/lanes/bounded_suite.py gate --suite-lock "
        "packages services cli -- "
    )


#: Targets that select one live marker and never run in CI or the gate.
LIVE_TARGETS = frozenset({"test-okf-live", "test-docker", "test-apex", "test-gcs"})


def test_no_ordinary_test_target_calls_bare_pytest() -> None:
    """Every `make test-*` suite but the live-marker ones runs on the bounded runner."""
    repo = Path(__file__).parents[2]
    bare: list[str] = []
    target = ""
    for line in (repo / "Makefile").read_text().splitlines():
        if re.match(r"^[\w-]+:", line):
            target = line.split(":")[0]
        elif (
            line.startswith("\t")
            and target.startswith("test-")
            and "pytest" in line
            and "bounded_suite.py" not in line
        ):
            bare.append(target)
    assert sorted(set(bare) - LIVE_TARGETS) == []
    assert set(bare) <= LIVE_TARGETS


def test_no_make_target_runs_pytest_on_a_worker_per_core() -> None:
    """`-n auto` gave the full suite one worker per core, 32 on beast."""
    makefile = (Path(__file__).parents[2] / "Makefile").read_text()
    recipes = [line for line in makefile.splitlines() if line.startswith("\t")]
    assert not [line for line in recipes if "-n auto" in line]


def _review_receipt(
    head: str,
    base: str = "0" * 40,
    *,
    verdict: str = "Ready to merge",
    findings: tuple[dict, ...] = (),
    model: str = "claude-sonnet-5-5",
    subtype: str = "success",
    status: str = "complete",
    prose_after: str | None = None,
    reported_by: str | None = None,
    result_prefix: str = "",
    result_suffix: str = "",
) -> str:
    """The event array `claude -p --output-format json` writes with verbose on,
    ending in the result event whose `result` is the ce-code-review JSON."""
    report = {
        "status": status,
        "verdict": verdict,
        "scope": {"base": base, "head_sha": head},
        "findings": list(findings),
    }
    # With prose_after, the report is an earlier assistant message (reported_by
    # names a subagent's tool call) and the result is a prose summary.
    emitted = [
        {
            "type": "assistant",
            "parent_tool_use_id": reported_by,
            "message": {"content": [{"type": "text", "text": json.dumps(report)}]},
        }
    ]
    return json.dumps(
        [
            {"type": "system", "subtype": "init", "model": model},
            {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
            *(emitted if prose_after is not None else []),
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "is_error": True, "content": "exit 1"}
                    ]
                },
            },
            {
                "type": "result",
                "subtype": subtype,
                "is_error": subtype != "success",
                "modelUsage": {model: {"inputTokens": 1}},
                "result": (
                    result_prefix + json.dumps(report) + result_suffix
                    if prose_after is None
                    else prose_after
                ),
            },
        ]
    )


def _gate_run(tmp_path: Path, *targets: str) -> str:
    """The call the hook makes to run *targets*: its own lock, the clone lock it holds
    and the bounded runner on the gate budget."""
    scripts = (tmp_path / "repo" / "scripts").resolve()
    clone = (tmp_path / "repo" / ".git").resolve() / "ge-prepush.lock"
    return (
        f"uv <run> <python> <{scripts}/lanes/bounded_suite.py> <gate> <--suite-lock> "
        f"<--clone-lock> <{clone}> " + " ".join(f"<{t}>" for t in targets)
    )


def _without_guard_completion(command: list[str]) -> list[str]:
    """Normalize only the fresh completion assignment, retaining exact target checks."""
    if command[0] != "make":
        return command
    assignments = [
        arg for arg in command if arg.startswith("GE_PRE_PUSH_TEMP_GUARD_DONE=")
    ]
    assert len(assignments) <= 1
    for assignment in assignments:
        completion = Path(assignment.split("=", 1)[1])
        assert completion.is_absolute()
        assert completion.parent.name.startswith("ge-prepush-contracts-")
        assert not completion.parent.exists()
    return [arg for arg in command if arg not in assignments]


def _linked_test(source: str) -> str:
    """The test the fake repository links to *source*, so the map has one to choose."""
    return (
        f"{run_touched_tests.python_surface(source)}/test_linked_{Path(source).stem}.py"
    )


def _restore_aliased_checkout(real: Path, fixture: Path, original: bytes) -> None:
    """Write the checkout back only when the fixture path is that same file."""
    if (
        fixture.exists()
        and fixture.resolve() == real.resolve()
        and real.read_bytes() != original
    ):
        real.write_bytes(original)


def test_a_checkout_edit_stays_when_the_fixture_is_a_copy(tmp_path: Path) -> None:
    """Cleanup restores a checkout file only when the fixture path is that file."""
    real = tmp_path / "task.py"
    real.write_text("original\n", encoding="utf-8")
    original = real.read_bytes()
    copy = tmp_path / "copy.py"
    copy.write_text("original\n", encoding="utf-8")
    real.write_text("developer edit\n", encoding="utf-8")

    _restore_aliased_checkout(real, copy, original)

    assert real.read_text(encoding="utf-8") == "developer edit\n"
    _restore_aliased_checkout(real, real, original)
    assert real.read_bytes() == original


def test_a_ge_core_fixture_does_not_write_into_the_checkout(tmp_path: Path) -> None:
    """The hook fixture copies ge-core, so a write there stays out of the checkout."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _copy_ge_core(repo)
    # Review (PR 2615), shown invalid: a directory symlink fails here, before the
    # write, so the checkout this fixture protects is not overwritten.
    assert not (repo / "packages/ge-core").is_symlink()
    copied = next((repo / "packages/ge-core/src").rglob("*.py"))
    real = GE_CORE_SRC / copied.relative_to(repo / "packages/ge-core/src")
    original = real.read_bytes()
    copied_stat = copied.stat()
    real_stat = real.stat()
    assert not copied.is_symlink()
    assert (copied_stat.st_dev, copied_stat.st_ino) != (
        real_stat.st_dev,
        real_stat.st_ino,
    )

    copied.write_bytes(b"VALUE = 1\n")

    assert real.read_bytes() == original


def _hook_make_calls_for_change(
    tmp_path: Path,
    relative_paths: str | tuple[str, ...],
    *,
    new_branch: bool = False,
    capture_all: bool = False,
    delete_paths: tuple[str, ...] = (),
    renames: tuple[tuple[str, str], ...] = (),
    repeat_update: bool = False,
    remove_paths_before_hook: tuple[str, ...] = (),
    second_ref_path: str | None = None,
    expect_success: bool = True,
    extra_base_paths: tuple[str, ...] = (),
    append_paths: tuple[str, ...] = (),
    environment: dict[str, str] | None = None,
    missing_remote_base: bool = False,
    earlier_pr_path: str | None = None,
    fail_command: str | None = None,
    overlap_during: str | None = None,
    crash_hook: bool = False,
    review_receipt: Callable[[str, str], str] | None = _review_receipt,
    remote_ref: str = "refs/heads/topic",
    fix_after_review: bool = False,
    base_file_text: dict[str, str] | None = None,
    empty_input: bool = False,
    hook_runner: Callable[[Path, dict[str, str], str], subprocess.CompletedProcess[str]]
    | None = None,
) -> tuple[list[str], str]:
    """Build a pushed repository with the real hook's tooling dependencies."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(Path(__file__).parents[2] / ".githooks" / "pre-push", hook)
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    for script in HOOK_TOOLING_FILES:
        shutil.copy2(
            Path(__file__).parents[2] / "scripts" / script, scripts_dir / script
        )
    shutil.copytree(Path(__file__).parents[2] / "scripts/lanes", scripts_dir / "lanes")
    _copy_ge_core(repo)
    shutil.copy2(Path(__file__).parents[2] / "Makefile", repo / "Makefile")
    paths = (relative_paths,) if isinstance(relative_paths, str) else relative_paths
    changed_files = [repo / relative_path for relative_path in paths]
    for relative_path, changed_file in zip(paths, changed_files, strict=True):
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        if relative_path not in append_paths:
            changed_file.write_text("VALUE = 1\n", encoding="utf-8")
    linked = [path for path in (*paths, earlier_pr_path) if path and is_source(path)]
    for source in linked:
        reader = repo / _linked_test(source)
        reader.parent.mkdir(parents=True, exist_ok=True)
        module = dotted_names(source)[-1]
        reader.write_text(f"from {module} import VALUE\n", encoding="utf-8")
    if earlier_pr_path:
        (repo / earlier_pr_path).parent.mkdir(parents=True, exist_ok=True)
        (repo / earlier_pr_path).write_text("VALUE = 1\n", encoding="utf-8")
    for path in extra_base_paths:
        changed_file = repo / path
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        text = (base_file_text or {}).get(path, "VALUE = 1\n")
        changed_file.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    if not missing_remote_base:
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", base],
            cwd=repo,
            check=True,
        )
    remote_tip = base
    if earlier_pr_path:
        earlier_file = repo / earlier_pr_path
        earlier_file.parent.mkdir(parents=True, exist_ok=True)
        earlier_file.write_text("VALUE = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-qm", "earlier PR change"], cwd=repo, check=True
        )
        remote_tip = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
    renamed_sources = {old for old, _new in renames}
    for relative_path, changed_file in zip(paths, changed_files, strict=True):
        if relative_path in delete_paths:
            changed_file.unlink()
        elif relative_path in append_paths:
            changed_file.write_text(
                changed_file.read_text(encoding="utf-8") + "\n# changed\n",
                encoding="utf-8",
            )
        elif relative_path not in renamed_sources:
            changed_file.write_text("VALUE = 2\n", encoding="utf-8")
    for old, new in renames:
        destination = repo / new
        destination.parent.mkdir(parents=True, exist_ok=True)
        (repo / old).rename(destination)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "change surface"], cwd=repo, check=True)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    second_head = None
    if second_ref_path is not None:
        for changed_file in changed_files:
            changed_file.unlink(missing_ok=True)
        second_file = repo / second_ref_path
        second_file.parent.mkdir(parents=True, exist_ok=True)
        second_file.write_text("VALUE = 3\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-qm", "second ref surface"], cwd=repo, check=True
        )
        second_head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
    for relative_path in remove_paths_before_hook:
        (repo / relative_path).unlink(missing_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "commands.log"
    for command in ("make", "uv", "pnpm"):
        fake_command = bin_dir / command
        fake_command.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"with open({str(command_log)!r}, 'a') as stream:\n"
            f"    stream.write(json.dumps([{command!r}, *sys.argv[1:]]) + '\\n')\n"
            + ("raise SystemExit(7)\n" if fail_command == command else ""),
            encoding="utf-8",
        )
        fake_command.chmod(0o755)
    previous = "0" * 40 if new_branch else remote_tip
    if review_receipt is not None:
        short = subprocess.check_output(
            ["git", "rev-parse", "--short", head], cwd=repo, text=True
        ).strip()
        (repo / ".review").mkdir(exist_ok=True)
        merge_base = subprocess.run(
            ["git", "merge-base", head, "refs/remotes/origin/main"],
            cwd=repo,
            capture_output=True,
            text=True,
        ).stdout.strip()
        (repo / ".review" / f"{short}.json").write_text(
            review_receipt(head, merge_base)
        )
    if fix_after_review:
        changed_files[0].write_text("VALUE = 3\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-qam", "review fix"], cwd=repo, check=True)
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
    update = f"refs/heads/topic {head} {remote_ref} {previous}\n"
    if second_head is not None:
        update += f"refs/heads/other {second_head} refs/heads/other {head}\n"
    hook_env = (
        os.environ
        | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GE_PRE_PUSH_FULL": "0"}
        | (environment or {})
    )
    hook_input = "" if empty_input else update * (2 if repeat_update else 1)
    if hook_runner is not None:
        result = hook_runner(repo, hook_env, hook_input)
    elif overlap_during:
        from cli.tests.test_prepush_queue import _run_overlap

        result = _run_overlap(repo, hook_env, hook_input, overlap_during, crash_hook)
    else:
        result = subprocess.run(
            [str(hook), "origin", "unused"],
            cwd=repo,
            env=hook_env,
            input=hook_input,
            capture_output=True,
            text=True,
            # 2026-11-14: 5 s timed out 16 runs in three pushes at a load average of
            # 52 to 76; alone the slowest takes 3.5 s.
            timeout=60,
        )
    raw_calls = (
        [
            _without_guard_completion(json.loads(line))
            for line in command_log.read_text().splitlines()
        ]
        if command_log.exists()
        else []
    )
    if not capture_all:
        calls = [" ".join(call[1:]) for call in raw_calls if call[0] == "make"]
    else:
        calls = [
            f"{call[0]} " + " ".join(f"<{argument}>" for argument in call[1:])
            for call in raw_calls
        ]
    if expect_success:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
    return calls, result.stdout + result.stderr


def _zero_link(tmp_path: Path) -> str:
    """The gate's call linking Zero's packages through the hook checkout's Makefile."""
    makefile = (tmp_path / "repo/Makefile").resolve()
    return f"make <-f> <{makefile}> <services/zero/node_modules>"


def test_pre_push_runs_exact_mixed_python_test_files(tmp_path: Path):
    paths = (
        "packages/ge-core/tests/test_models.py",
        "cli/tests/test_commands.py",
        "services/api/tests/test_tasks_api.py",
    )
    calls, output = _hook_make_calls_for_change(tmp_path, paths, capture_all=True)

    assert calls == [
        "uv <run> <ruff> <check> <--> <cli/tests/test_commands.py> "
        "<packages/ge-core/tests/test_models.py> "
        "<services/api/tests/test_tasks_api.py>",
        "uv <run> <ruff> <format> <--check> <--> <cli/tests/test_commands.py> "
        "<packages/ge-core/tests/test_models.py> "
        "<services/api/tests/test_tasks_api.py>",
        _gate_run(
            tmp_path,
            "cli/tests/test_commands.py",
            "packages/ge-core/tests/test_models.py",
            "services/api/tests/test_tasks_api.py",
        ),
    ]
    assert "running 3 touched Python test files" in output
    assert "contracts check-py" not in output


@pytest.mark.parametrize(
    "path",
    (
        "packages/ge-core/tests/test_models.py",
        "cli/tests/test_commands.py",
        "services/api/tests/test_tasks_api.py",
    ),
)
def test_pre_push_runs_each_python_test_surface_by_exact_path(
    tmp_path: Path, path: str
):
    calls, output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)

    assert calls[-1] == _gate_run(tmp_path, path)
    assert "running 1 touched Python test files" in output


def test_pre_push_runs_exact_web_test_files(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        (
            "web/src/app/tasks/task card.test.tsx",
            "web/scripts/extract-gates.test.mjs",
        ),
        capture_all=True,
    )

    assert calls == [
        "pnpm <--dir> <web> <install> <--frozen-lockfile>",
        _zero_link(tmp_path),
        "pnpm <--dir> <web> <exec> <eslint> <--> "
        "<scripts/extract-gates.test.mjs> <src/app/tasks/task card.test.tsx>",
        "pnpm <--dir> <web> <exec> <vitest> <run> "
        "<scripts/extract-gates.test.mjs> <src/app/tasks/task card.test.tsx>",
    ]
    assert "running 2 touched web test files" in output
    assert "make lint-web test-web" not in output


def test_pre_push_scopes_test_only_first_push_against_remote_main(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "services/worker/tests/test_service.py",
        new_branch=True,
        capture_all=True,
    )

    assert calls[-1] == _gate_run(tmp_path, "services/worker/tests/test_service.py")
    assert "running 1 touched Python test files" in output


def test_pre_push_does_not_run_a_deleted_test_file(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/tests/test_removed.py",
        delete_paths=("services/api/tests/test_removed.py",),
        capture_all=True,
    )

    assert calls == []
    assert "running 1 touched Python test files" in output


def test_pre_push_runs_the_destination_of_a_renamed_test_file(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "cli/tests/test_old.py",
        renames=(("cli/tests/test_old.py", "cli/tests/test_new.py"),),
        capture_all=True,
    )

    assert calls[-1] == _gate_run(tmp_path, "cli/tests/test_new.py")


def test_pre_push_keeps_the_source_surface_for_source_to_test_rename(
    tmp_path: Path,
):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "packages/ge-core/src/ge_core/legacy.py",
        renames=(
            (
                "packages/ge-core/src/ge_core/legacy.py",
                "packages/ge-core/tests/test_legacy.py",
            ),
        ),
        capture_all=True,
    )

    assert (
        calls[0] == "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py>"
    )
    assert "<packages/ge-core/tests/test_linked_legacy.py>" in calls[-1]
    assert "<packages/ge-core/tests/test_legacy.py>" in calls[-1]
    assert "packages/ge-core/tests" in output


def test_pre_push_passes_test_paths_as_shell_safe_arguments(tmp_path: Path):
    path = "cli/tests/test_name with space;touch SHOULD_NOT_EXIST.py"
    calls, _output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)

    assert f"<{path}>" in calls[-1]
    assert not (tmp_path / "repo" / "SHOULD_NOT_EXIST.py").exists()


def test_pre_push_mixed_production_and_tests_runs_the_union(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        (
            "services/api/src/ge_api/routers/tasks.py",
            "packages/ge-core/tests/test_models.py",
        ),
        capture_all=True,
    )
    assert (
        calls[0] == "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py>"
    )
    assert calls[-1] == _gate_run(
        tmp_path,
        _linked_test("services/api/src/ge_api/routers/tasks.py"),
        "packages/ge-core/tests/test_models.py",
    )
    assert "services/worker/tests" not in output


def test_pre_push_prints_the_tests_the_map_did_not_choose(tmp_path: Path):
    """The printed selection also names what the rules beside the map added."""
    _calls, output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/routers/tasks.py",
        extra_base_paths=("services/worker/tests/test_names_it.py",),
        base_file_text={
            "services/worker/tests/test_names_it.py": (
                "PATH = 'services/api/src/ge_api/routers/tasks.py'\n"
            )
        },
        capture_all=True,
    )
    assert "pre-push: 1 test files chosen" in output
    assert (
        "pre-push: 1 more by other rules (shared guards, tests naming a changed "
        "file): services/worker/tests/test_names_it.py" in output
    )
    assert (
        "pre-push: 2 test targets in all: services/worker/tests/test_names_it.py, "
        "services/api/tests/test_linked_tasks.py" in output
    )


@pytest.mark.parametrize(
    ("path", "owner"),
    (
        ("packages/ge-core/tests/conftest.py", "packages/ge-core/tests"),
        ("cli/tests/helpers.py", "cli/tests"),
        ("services/api/tests/fixtures.py", "services/api/tests"),
    ),
)
def test_pre_push_runs_python_support_files_at_the_owning_test_root(
    tmp_path: Path, path: str, owner: str
):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        path,
        capture_all=True,
        extra_base_paths=(f"{owner}/test_owner.py",),
    )

    assert calls[-1] == _gate_run(tmp_path, owner)
    assert f"<{path}>" not in calls[-1]
    assert "contracts check-py" not in output


@pytest.mark.parametrize(
    "path",
    (
        "cli/example/demo-sheet/tests/criteria.py",
        "cli/example/composed-two-mcp/tests/criteria.py",
    ),
)
def test_pre_push_static_checks_support_data_without_runnable_pytest_modules(
    tmp_path: Path, path: str
):
    calls, output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)

    assert calls == [
        f"uv <run> <ruff> <check> <--> <{path}>",
        f"uv <run> <ruff> <format> <--check> <--> <{path}>",
    ]
    assert "contracts check-py" not in output


def test_pre_push_runs_non_current_ref_tests_from_the_pushed_tree(tmp_path: Path):
    path = "cli/tests/test_non_current.py"
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        path,
        capture_all=True,
        remove_paths_before_hook=(path,),
    )

    assert calls[-1] == _gate_run(tmp_path, path)
    assert "contracts check-py" not in output


def test_pre_push_keeps_paths_associated_with_each_pushed_sha(tmp_path: Path):
    first = "cli/tests/test_first_ref.py"
    second = "cli/tests/test_second_ref.py"
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        first,
        capture_all=True,
        second_ref_path=second,
    )

    pytest_calls = [call for call in calls if "bounded_suite.py>" in call]
    assert len(pytest_calls) == 2
    assert any(f"<{first}>" in call for call in pytest_calls)
    assert any(f"<{second}>" in call for call in pytest_calls)
    assert "contracts check-py" not in output


def test_pre_push_deduplicates_test_paths_across_multiple_ref_updates(tmp_path: Path):
    path = "cli/tests/test_commands.py"
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        path,
        capture_all=True,
        repeat_update=True,
    )

    assert calls[-1].count(f"<{path}>") == 1


@pytest.mark.parametrize("separator", ("\t", "\n"))
def test_pre_push_preserves_literal_control_characters_in_test_path_argv(
    tmp_path: Path, separator: str
):
    path = f"cli/tests/test_control{separator}character.py"
    calls, output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)

    assert calls[-1] == _gate_run(tmp_path, path)
    assert "contracts check-py" not in output


@pytest.mark.parametrize(
    "path",
    (
        "infra/relay/README.md",
        "README.md",
        "web/scripts/extract-gates.mjs",
        "mise.toml",
    ),
)
def test_pre_push_runs_the_temp_folder_guard_for_every_file_it_reads(
    tmp_path: Path, path: str
):
    """The guard reads doc code blocks, JS tooling and `mise.toml`; a push that changes
    only one of them still runs the suite that holds it."""
    calls, output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)

    target = (
        "cli/tests" if path == "mise.toml" else "cli/tests/test_temp_folder_guard.py"
    )
    assert any(f"<{target}>" in call for call in calls), calls
    assert "no application test surface" not in output


def test_pre_push_skips_application_gate_for_repository_metadata(tmp_path: Path):
    """A metadata-only push has no application test surface."""
    calls, output = _hook_make_calls_for_change(tmp_path, ".gitignore")
    assert calls == []
    assert "no application test surface" in output


@pytest.mark.parametrize(
    ("path", "root"),
    (
        ("services/api/src/ge_api/routers/tasks.py", "services/api/tests"),
        ("services/worker/src/ge_worker/service.py", "services/worker/tests"),
        (
            "services/orchestrator/src/ge_orchestrator/service.py",
            "services/orchestrator/tests",
        ),
        ("packages/ge-core/src/ge_core/models/task.py", "packages/ge-core/tests"),
        (
            "packages/ge-criteria/src/ge_criteria/criteria.py",
            "packages/ge-criteria/tests",
        ),
        (
            "packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py",
            "packages/ge-adapter-apex/tests",
        ),
        ("packages/ge-okf/src/ge_okf/impact.py", "packages/ge-okf/tests"),
        ("cli/src/ge_cli/main.py", "cli/tests"),
    ),
)
def test_pre_push_runs_only_the_owning_python_surface(
    tmp_path: Path, path: str, root: str
):
    calls, _output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)
    contract = (
        " <contracts-openapi> <contracts-schema>"
        if path.startswith(("services/api/", "packages/"))
        else ""
    )
    assert calls == [
        f"make <contracts-okf> <contracts-temp>{contract} <lint-py> <type-py>",
        _gate_run(tmp_path, _linked_test(path)),
    ]


@pytest.mark.parametrize(
    "path", ("infra/gcpbatch/main.tf", "infra/litellm/config.yaml")
)
def test_pre_push_runs_the_tests_that_read_infrastructure(tmp_path: Path, path: str):
    """A ge-core test enforcing an invariant on the file and the dependency-policy
    test reading all of infra/ run; neither suite runs whole."""
    readers = {
        "packages/ge-core/tests/test_invariant.py": f'FILE = "{path}"\n',
        "cli/tests/test_dependency_policy.py": 'TREE = ROOT / "infra"\n',
        "packages/ge-core/tests/test_unrelated.py": "VALUE = 1\n",
    }
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        path,
        capture_all=True,
        extra_base_paths=tuple(readers),
        base_file_text=readers,
    )

    assert "<packages/ge-core/tests/test_invariant.py>" in calls[-1]
    assert "<cli/tests/test_dependency_policy.py>" in calls[-1]
    assert "test_unrelated.py" not in calls[-1]
    assert "<packages/ge-core/tests>" not in calls[-1]


@pytest.mark.parametrize("path", ("docs/new-plan.md", "docs/spike/probe.py"))
def test_pre_push_runs_the_tooling_suite_for_a_file_under_docs(
    tmp_path: Path, path: str
):
    """docs/ is retired, so a push adding to it runs the suite holding the guard."""
    calls, _output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)

    target = (
        "cli/tests/test_temp_folder_guard.py" if path.endswith(".md") else "cli/tests"
    )
    assert calls and f"<{target}>" in calls[-1]


def test_pre_push_runs_web_static_and_vitest_without_python(tmp_path: Path):
    """Web files carry OKF coverage too, so a web-only push runs `contracts`."""
    calls, _output = _hook_make_calls_for_change(
        tmp_path, "web/src/screen.tsx", capture_all=True
    )
    assert calls == [
        "make <contracts-okf> <contracts-temp> <lint-web>",
        "pnpm <--dir> <web> <install> <--frozen-lockfile>",
        _zero_link(tmp_path),
        "pnpm <--dir> <web> <exec> <vitest> <run>",
    ]


def test_pre_push_combines_python_roots_and_deduplicates_contained_tests(
    tmp_path: Path,
):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        (
            "services/api/src/ge_api/main.py",
            "services/worker/src/ge_worker/service.py",
            "services/api/tests/conftest.py",
            "services/api/tests/test_tasks.py",
        ),
        capture_all=True,
    )
    assert len(calls) == 2
    assert calls[-1] == _gate_run(
        tmp_path,
        "services/worker/tests/test_linked_service.py",
        "services/api/tests",
    )


def test_pre_push_combines_python_and_web_surfaces(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        (
            "services/api/src/ge_api/main.py",
            "web/src/screen.tsx",
            "web/src/screen.test.tsx",
        ),
        capture_all=True,
    )
    assert (
        calls[0] == "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py> <lint-web>"
    )
    assert len([call for call in calls if "bounded_suite.py>" in call]) == 1
    assert f"<{_linked_test('services/api/src/ge_api/main.py')}>" in calls[-2]
    assert calls[-1] == "pnpm <--dir> <web> <exec> <vitest> <run>"


@pytest.mark.parametrize("path", ("pyproject.toml", "uv.lock", "conftest.py"))
def test_pre_push_shared_python_configuration_selects_only_readers(
    tmp_path: Path, path: str
):
    calls, _output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)
    contract = (
        " <contracts-policy> <contracts-locks> <contracts-openapi> <contracts-schema>"
        if path != "conftest.py"
        else ""
    )
    assert (
        calls[0]
        == f"make <contracts-okf> <contracts-temp>{contract} <lint-py> <type-py>"
    )
    assert len(calls) == 1
    assert not any("bounded_suite.py>" in call for call in calls)


@pytest.mark.parametrize(
    "path",
    (
        "Makefile",
        ".githooks/pre-commit",
        ".github/workflows/ci.yml",
        "scripts/new_tool.py",
    ),
)
def test_pre_push_shared_tooling_selects_cli_and_both_static_surfaces(
    tmp_path: Path, path: str
):
    calls, _output = _hook_make_calls_for_change(tmp_path, path, capture_all=True)
    expected = (
        "make <contracts> <lint-py> <type-py> <lint-web>"
        if path == "Makefile"
        else "make <contracts-okf> <contracts-temp>"
    )
    if path.endswith(".py"):
        expected += " <lint-py> <type-py>"
    # The pushed Makefile here is a stand-in with no lint-web, so the hook links Zero.
    linked = [_zero_link(tmp_path)] if path == "Makefile" else []
    assert calls[: len(linked) + 1] == [*linked, expected]
    assert calls[-1] == _gate_run(tmp_path, "cli/tests")


def test_pre_push_unmapped_non_code_reports_no_surface_without_the_full_gate(
    tmp_path: Path,
):
    calls, output = _hook_make_calls_for_change(
        tmp_path, "new-surface/input.data", capture_all=True
    )
    assert calls == ["make <contracts-okf> <contracts-temp>"]
    assert "no test surface for ['new-surface/input.data']" in output
    assert "runs in CI" not in output


def test_pre_push_code_review_plugin_code_runs_its_own_suite(tmp_path: Path):
    """Code in the code-review plugin runs the plugin's tests, never the full gate."""
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "packages/plugins/code-review/generator/generate.py",
        capture_all=True,
    )
    assert "<packages/plugins/code-review/tests>" in calls[-1]
    assert "running the full gate" not in output


def test_pre_push_classifier_change_keeps_tooling_coverage(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "scripts/run_touched_tests.py",
        append_paths=("scripts/run_touched_tests.py",),
        capture_all=True,
    )
    assert calls[0] == "make <contracts> <lint-py> <type-py>"
    assert "<cli/tests>" in calls[-1]


@pytest.mark.parametrize(
    ("source", "test_path", "expected_lint"),
    (
        (
            "services/api/src/ge_api/main.py",
            "web/src/component.test.tsx",
            "pnpm <--dir> <web> <exec> <eslint> <--> <src/component.test.tsx>",
        ),
        (
            "web/src/component.tsx",
            "cli/tests/test_changed.py",
            "uv <run> <ruff> <check> <--> <cli/tests/test_changed.py>",
        ),
    ),
)
def test_pre_push_lints_changed_tests_outside_the_production_static_surface(
    tmp_path: Path,
    source: str,
    test_path: str,
    expected_lint: str,
):
    calls, _output = _hook_make_calls_for_change(
        tmp_path, (source, test_path), capture_all=True
    )
    assert expected_lint in calls


def test_pre_push_mixed_support_file_uses_its_owner_alongside_production(
    tmp_path: Path,
):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        ("services/worker/src/ge_worker/service.py", "services/api/tests/helpers.py"),
        capture_all=True,
        extra_base_paths=("services/api/tests/test_owner.py",),
    )
    assert (
        "<services/worker/tests/test_linked_service.py> <services/api/tests>"
        in calls[-1]
    )
    assert "<services/api/tests/helpers.py>" not in calls[-1]


def test_pre_push_mixed_diff_tests_the_exact_pushed_tree(tmp_path: Path):
    test_path = "cli/tests/test_pushed.py"
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        ("services/api/src/ge_api/main.py", test_path),
        capture_all=True,
        remove_paths_before_hook=(test_path,),
    )
    assert (
        calls[0] == "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py>"
    )
    assert f"<{test_path}>" in calls[-1]


def test_pre_push_uses_the_entire_pr_not_only_the_latest_push(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "cli/tests/test_changed.py",
        earlier_pr_path="services/api/src/ge_api/main.py",
        capture_all=True,
    )
    assert (
        calls[0] == "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py>"
    )
    assert (
        "<services/api/tests/test_linked_main.py> <cli/tests/test_changed.py>"
        in calls[-1]
    )


@pytest.mark.parametrize(
    "path",
    ("README.md", "services/api/src/ge_api/main.py", "cli/tests/test_changed.py"),
)
def test_pre_push_rejects_repository_wide_gate(tmp_path: Path, path: str):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        path,
        environment={"GE_PRE_PUSH_FULL": "1"},
        capture_all=True,
        expect_success=False,
    )
    assert calls == []
    assert "repository-wide test suites are disabled" in output


@pytest.mark.parametrize("value", ("", "true", "yes", "2", "1;touch BAD"))
def test_pre_push_rejects_invalid_full_gate_values(tmp_path: Path, value: str):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "README.md",
        environment={"GE_PRE_PUSH_FULL": value},
        expect_success=False,
    )
    assert calls == []
    assert "repository-wide test suites are disabled" in output


def test_pre_push_missing_pr_base_requires_fetching_the_base(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "cli/tests/test_changed.py",
        missing_remote_base=True,
        expect_success=False,
    )
    assert calls == []
    assert "cannot establish the PR base" in output
    assert "fetch the remote default branch and retry" in output


def test_pre_push_with_no_ref_to_update_passes_without_blaming_the_base(
    tmp_path: Path,
):
    """Git hands the hook no lines when nothing new is pushed or it rejected the ref
    (a stale --force-with-lease); that is not a missing PR base, and git reports it."""
    calls, output = _hook_make_calls_for_change(
        tmp_path, "cli/tests/test_changed.py", empty_input=True
    )
    assert calls == []
    assert "cannot establish the PR base" not in output


def test_pre_push_missing_base_cannot_enable_repository_wide_gate(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "cli/tests/test_changed.py",
        missing_remote_base=True,
        environment={"GE_PRE_PUSH_FULL": "1"},
        expect_success=False,
    )
    assert calls == []


def test_pre_push_static_failure_prevents_behavioral_checks(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        capture_all=True,
        fail_command="make",
        expect_success=False,
    )
    assert calls == [
        "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py>"
    ]


def test_pre_push_selected_test_failure_rejects_push(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        capture_all=True,
        fail_command="uv",
        expect_success=False,
    )
    assert len(calls) == 2
    assert "bounded_suite.py>" in calls[-1]


@pytest.mark.parametrize("stage", ("make", "uv"))
def test_pre_push_clone_lock_covers_static_and_selected_test_stages(
    tmp_path: Path, stage: str
):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        capture_all=True,
        overlap_during=stage,
    )
    assert (
        calls[0] == "make <contracts-okf> <contracts-temp> <contracts-openapi> "
        "<contracts-schema> <lint-py> <type-py>"
    )
    assert len(calls) == 4


def test_pre_push_clone_lock_survives_hook_crash_during_selected_tests(tmp_path: Path):
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        capture_all=True,
        overlap_during="uv",
        crash_hook=True,
        expect_success=False,
    )
    assert len(calls) == 4


def test_pre_push_scopes_first_push_against_remote_main(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(tmp_path, ".gitignore", new_branch=True)
    assert calls == []
    assert "no application test surface" in output


def test_pre_push_refuses_a_first_push_without_a_review_receipt(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        new_branch=True,
        review_receipt=None,
        expect_success=False,
    )

    assert calls == []
    assert "no readable review receipt" in output
    assert "CLAUDE.md Git rule 6" in output


def test_pre_push_asks_no_review_of_a_first_push_that_changes_only_markdown(
    tmp_path: Path,
):
    _calls, output = _hook_make_calls_for_change(
        tmp_path,
        ("CLAUDE.md", "okf/runbooks/note.md"),
        new_branch=True,
        review_receipt=None,
    )

    assert "review receipt" not in output
    assert "CLAUDE.md Git rule 6" not in output


def test_pre_push_still_wants_a_review_when_markdown_ships_with_code(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        ("okf/runbooks/note.md", "services/api/src/ge_api/main.py"),
        new_branch=True,
        review_receipt=None,
        expect_success=False,
    )

    assert calls == []
    assert "no readable review receipt" in output


def test_pre_push_accepts_one_review_whose_findings_were_fixed_after_it(
    tmp_path: Path,
):
    """The review runs once: its commit precedes the fixes, and what it found
    is fixed afterwards without another pass."""
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        new_branch=True,
        review_receipt=lambda head, base: _review_receipt(
            head, base, verdict="Not ready", findings=({"severity": "P1"},)
        ),
        fix_after_review=True,
    )

    assert calls == [
        "contracts-okf contracts-temp contracts-openapi contracts-schema "
        "lint-py type-py"
    ]
    assert "review receipt" not in output


def test_pre_push_refuses_a_review_of_a_commit_the_push_lacks(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        "services/api/src/ge_api/main.py",
        new_branch=True,
        review_receipt=lambda _head, base: _review_receipt("e" * 40, base),
        expect_success=False,
    )

    assert calls == []
    assert "is not in this push" in output


def test_pre_push_reads_the_receipt_checker_beside_the_hook(tmp_path: Path):
    """core.hooksPath points every worktree at one hook; a branch cut before the
    checker existed must still get the checker's verdict, not a missing file."""
    tooling = tmp_path / "tooling"
    (tooling / ".githooks").mkdir(parents=True)
    (tooling / "scripts").mkdir()
    root = Path(__file__).parents[2]
    shutil.copy2(root / ".githooks" / "pre-push", tooling / ".githooks" / "pre-push")
    shutil.copy2(
        root / "scripts" / "review_receipt.py",
        tooling / "scripts" / "review_receipt.py",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("old branch\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-qm", "b"],
        cwd=repo,
        check=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True)
    result = subprocess.run(
        [str(tooling / ".githooks" / "pre-push"), "origin", "unused"],
        cwd=repo,
        input=f"refs/heads/old {head.strip()} refs/heads/old {'0' * 40}\n",
        capture_output=True,
        text=True,
        env=os.environ | {"GE_PRE_PUSH_FULL": "0"},
    )

    assert result.returncode == 1
    assert "no readable review receipt" in result.stderr


def test_pre_push_reads_the_receipt_checker_in_the_pushed_tree(tmp_path: Path):
    """A branch's CLAUDE.md decides the receipt its session writes, so that branch's
    checker reads it; main's copy refused the first `/review high` receipt (PR 1689)."""
    tooling = tmp_path / "tooling"
    (tooling / ".githooks").mkdir(parents=True)
    (tooling / "scripts").mkdir()
    root = Path(__file__).parents[2]
    shutil.copy2(root / ".githooks" / "pre-push", tooling / ".githooks" / "pre-push")
    shutil.copy2(
        root / "scripts" / "review_receipt.py",
        tooling / "scripts" / "review_receipt.py",
    )
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "review_receipt.py").write_text(
        "import sys\nprint('branch checker ran', file=sys.stderr)\nsys.exit(1)\n"
    )
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "b"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True)
    result = subprocess.run(
        [str(tooling / ".githooks" / "pre-push"), "origin", "unused"],
        cwd=repo,
        input=f"refs/heads/new {head.strip()} refs/heads/new {'0' * 40}\n",
        capture_output=True,
        text=True,
        env=os.environ | {"GE_PRE_PUSH_FULL": "0"},
    )

    assert result.returncode == 1
    assert "branch checker ran" in result.stderr


def test_pre_push_reads_the_classifier_beside_the_hook(tmp_path: Path):
    """A branch cut before the classifier existed is still gated by the one
    shared hook's classifier, not refused for a missing file."""
    tooling = tmp_path / "tooling"
    (tooling / ".githooks").mkdir(parents=True)
    (tooling / "scripts").mkdir()
    root = Path(__file__).parents[2]
    shutil.copy2(root / ".githooks" / "pre-push", tooling / ".githooks" / "pre-push")
    for script in HOOK_TOOLING_FILES:
        shutil.copy2(root / "scripts" / script, tooling / "scripts" / script)
    shutil.copytree(root / "scripts/lanes", tooling / "scripts/lanes")
    _copy_ge_core(tooling)
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("old branch\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True)
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", base.strip()],
        cwd=repo,
        check=True,
    )
    (repo / "cli" / "tests").mkdir(parents=True)
    (repo / "cli" / "tests" / "test_old.py").write_text("VALUE = 1\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "change"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"
    for command in ("make", "uv", "pnpm"):
        (bin_dir / command).write_text(
            f'#!/bin/sh\necho {command} "$@" >> {log}\n', encoding="utf-8"
        )
        (bin_dir / command).chmod(0o755)
    result = subprocess.run(
        [str(tooling / ".githooks" / "pre-push"), "origin", "unused"],
        cwd=repo,
        input=f"refs/heads/old {head.strip()} refs/heads/old {base.strip()}\n",
        capture_output=True,
        text=True,
        env=os.environ
        | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GE_PRE_PUSH_FULL": "0"},
    )

    assert result.returncode == 0, result.stderr
    assert "cli/tests/test_old.py" in log.read_text()


@pytest.mark.parametrize(
    ("paths", "first_call"),
    (
        (("okf/architectures/note.md",), "make <contracts-okf> <contracts-temp>"),
        (
            ("okf/architectures/note.md", "web/src/screen.tsx"),
            "make <contracts-okf> <contracts-temp> <lint-web>",
        ),
    ),
)
def test_pre_push_validates_okf_notes_without_the_test_suites(
    tmp_path: Path, paths: tuple[str, ...], first_call: str
):
    calls, output = _hook_make_calls_for_change(tmp_path, paths, capture_all=True)

    assert calls[0] == first_call
    assert "no application test surface" not in output
    assert not any("ge-okf/tests" in call or "cli/tests" in call for call in calls)


def test_pre_push_runs_the_suites_that_name_a_changed_script(tmp_path: Path):
    """A root script's behavioural tests live in its owner's suite, not cli/tests."""
    parity = "services/worker/tests/test_verifier_parity.py"
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        "scripts/build_verifier_image.py",
        capture_all=True,
        extra_base_paths=(parity,),
        base_file_text={
            parity: 'SCRIPT = ROOT / "scripts" / "build_verifier_image.py"\n'
        },
    )

    assert (
        "<cli/tests/test_temp_folder_guard.py> "
        "<services/worker/tests/test_verifier_parity.py>" in calls[-1]
    )
    assert "<packages/ge-core/tests>" not in calls[-1]


@pytest.mark.parametrize(
    ("path", "reader", "text", "root"),
    (
        (
            ".github/workflows/migrate-database.yml",
            "packages/ge-core/tests/test_database_migration_workflow.py",
            'WORKFLOW = ROOT / ".github/workflows/migrate-database.yml"\n',
            "packages/ge-core/tests",
        ),
        (
            "images/verifier/Dockerfile",
            "services/worker/tests/test_verifier_parity.py",
            'VERIFIER = REPO_ROOT / "images" / "verifier" / "Dockerfile"\n',
            "services/worker/tests",
        ),
        (
            "Makefile",
            "packages/ge-core/tests/test_storage_removal_guard.py",
            'SCANNED = ("Dockerfile*", "Makefile")\n',
            "packages/ge-core/tests",
        ),
    ),
)
def test_pre_push_runs_the_suites_whose_tests_read_a_changed_file(
    tmp_path: Path, path: str, reader: str, text: str, root: str
):
    """Tooling, workflow and image files are read by owner suites; a test names
    one by its path, its pathlib parts, or a root file's quoted name."""
    calls, _output = _hook_make_calls_for_change(
        tmp_path,
        path,
        capture_all=True,
        extra_base_paths=(reader,),
        base_file_text={reader: text},
    )

    assert f"<{reader}>" in calls[-1]
    assert f"<{root}>" not in calls[-1]


def test_pre_push_runs_the_shared_contracts_on_an_older_pushed_tree(
    tmp_path: Path,
):
    """A branch cut before contracts gained the OKF checks still gets them from
    the Makefile beside the shared hook."""
    tooling = tmp_path / "tooling"
    (tooling / ".githooks").mkdir(parents=True)
    (tooling / "scripts").mkdir()
    root = Path(__file__).parents[2]
    shutil.copy2(root / ".githooks" / "pre-push", tooling / ".githooks" / "pre-push")
    for script in HOOK_TOOLING_FILES:
        shutil.copy2(root / "scripts" / script, tooling / "scripts" / script)
    shutil.copytree(root / "scripts/lanes", tooling / "scripts/lanes")
    _copy_ge_core(tooling)
    (tooling / "Makefile").write_text("contracts:\n\tge-okf validate okf/\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "Makefile").write_text("contracts:\n\tuv lock --check\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", base], cwd=repo, check=True
    )
    (repo / "okf").mkdir()
    (repo / "okf" / "note.md").write_text("# Note\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "note"], cwd=repo, check=True)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"
    (bin_dir / "make").write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    (bin_dir / "make").chmod(0o755)
    result = subprocess.run(
        [str(tooling / ".githooks" / "pre-push"), "origin", "unused"],
        cwd=repo,
        input=f"refs/heads/old {head} refs/heads/old {base}\n",
        capture_output=True,
        text=True,
        env=os.environ
        | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GE_PRE_PUSH_FULL": "0"},
    )

    assert result.returncode == 0, result.stderr
    assert [
        _without_guard_completion(["make", *shlex.split(line)])
        for line in log.read_text().splitlines()
    ] == [
        ["make", "contracts"],
        ["make", "-f", str(tooling / "Makefile"), "contracts"],
    ]


def test_review_receipt_refuses_a_review_behind_the_merge_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale review of a commit main already had, then a rebase onto main,
    covers none of the branch diff even though the push contains it."""
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    shas = []
    for name in ("stale", "main", "branch"):
        (tmp_path / name).write_text(name)
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
        subprocess.run([*git, "commit", "-qm", name], cwd=tmp_path, check=True)
        shas.append(
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True
            ).strip()
        )
    stale, main, pushed = shas
    review = tmp_path / ".review"
    review.mkdir()
    (review / "stale.json").write_text(_review_receipt(stale, main))
    monkeypatch.chdir(tmp_path)

    refused = _load_review_receipt().refusal(review, pushed, main)

    assert refused is not None and "is not ahead of the merge base" in refused


def test_review_receipt_survives_merging_main_into_the_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one review ran against an older main; merging main moved the merge base,
    and the hook refused every such branch until it was reviewed again."""
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    run = lambda *args: subprocess.run(  # noqa: E731
        [*git, *args], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    for name in ("old-main", "branch", "new-main"):
        if name == "branch":
            run("checkout", "-qb", "feature")
        if name == "new-main":
            run("checkout", "-q", "main")
        (tmp_path / name).write_text(name)
        run("add", ".")
        run("commit", "-qm", name)
    old_main, reviewed, new_main = (
        run("rev-parse", ref) for ref in ("main~1", "feature", "main")
    )
    run("checkout", "-q", "feature")
    run("merge", "-q", "--no-edit", "main")
    pushed = run("rev-parse", "HEAD")
    review = tmp_path / ".review"
    review.mkdir()
    (review / "one.json").write_text(_review_receipt(reviewed, old_main))
    monkeypatch.chdir(tmp_path)

    assert _load_review_receipt().refusal(review, pushed, new_main) is None


def _load_review_receipt():
    path = Path(__file__).parents[2] / "scripts" / "review_receipt.py"
    spec = importlib.util.spec_from_file_location("review_receipt", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HEAD = "d" * 40
BASE = "b" * 40


@pytest.mark.parametrize(
    ("receipt", "reason"),
    [
        ("[]", "never finished"),
        (_review_receipt(HEAD, BASE, subtype="error_max_turns"), "run failed"),
        (_review_receipt(HEAD, BASE, status="failed"), "did not complete"),
        (_review_receipt(HEAD, BASE, model="claude-sonnet-5"), "did not run on"),
        (_review_receipt(HEAD[:9], BASE), "not a full commit SHA"),
        (_review_receipt(HEAD, "c" * 40), "is not the merge base"),
        (_review_receipt(BASE, BASE), "reviews no change"),
    ],
    ids=[
        "no-result",
        "max-turns",
        "failed-status",
        "other-model",
        "abbreviated-head",
        "other-base",
        "empty-branch",
    ],
)
def test_review_receipt_refuses_anything_but_a_complete_review_on_an_accepted_model(
    tmp_path: Path, receipt: str, reason: str
) -> None:
    path = tmp_path / "receipt.json"
    path.write_text(receipt)

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and reason in refused


def _prose_receipt_naming(run_dir: Path) -> str:
    """A review whose report leaf ran in the background: its own Bash call names the
    run folder, and the result is the prose recap of a later wake."""
    return json.dumps(
        [
            {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_run",
                            "name": "Bash",
                            "input": {
                                "command": f'RUN_DIR="{run_dir}"; mkdir -p "$RUN_DIR"'
                            },
                        }
                    ]
                },
            },
            {
                "type": "user",
                "parent_tool_use_id": None,
                "message": {
                    "content": [
                        {
                            "tool_use_id": "toolu_run",
                            "type": "tool_result",
                            "content": f"BASE:{BASE}\n",
                        }
                    ]
                },
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 1}},
                "result": "Here is the review result again: ready to merge.",
            },
        ]
    )


def _run_folder_report(tmp_path: Path, head: str) -> Path:
    """A receipt named for HEAD whose report is only the run folder's review.json."""
    run_dir = tmp_path / "scratch" / "review" / "run"
    run_dir.mkdir(parents=True)
    report = {"status": "complete", "scope": {"base": BASE, "head_sha": head}}
    (run_dir / "review.json").write_text(json.dumps(report))
    receipt = tmp_path / f"{HEAD[:9]}.json"
    receipt.write_text(_prose_receipt_naming(run_dir))
    return receipt


def test_review_receipt_reads_the_report_from_the_review_run_folder(
    tmp_path: Path,
) -> None:
    """A prose-ending review counts through its run folder's review.json."""
    receipt = _run_folder_report(tmp_path, HEAD)

    assert _load_review_receipt().reviewed_head(receipt, BASE) == (HEAD, "")


def test_review_receipt_ignores_a_run_folder_report_for_another_commit(
    tmp_path: Path,
) -> None:
    """A run folder report counts only for the commit the receipt is named for."""
    receipt = _run_folder_report(tmp_path, "e" * 40)

    head, refused = _load_review_receipt().reviewed_head(receipt, BASE)

    assert head is None and "not JSON" in refused


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-opus-5-5"])
def test_review_receipt_accepts_a_sonnet_or_opus_5_5_review(
    tmp_path: Path, model: str
) -> None:
    """Git rule 6 runs the review on Sonnet 5.5; an Opus 5.5 receipt still counts."""
    path = tmp_path / "receipt.json"
    path.write_text(_review_receipt(HEAD, BASE, model=model))

    assert _load_review_receipt().reviewed_head(path, BASE) == (HEAD, "")


def test_review_receipt_accepts_any_verdict_and_failed_tool_calls(
    tmp_path: Path,
) -> None:
    """Findings are fixed after the one review, so they do not decide the receipt,
    and a failed tool call inside the review is not the review failing."""
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(HEAD, BASE, verdict="Not ready", findings=({"severity": "P0"},))
    )

    assert _load_review_receipt().reviewed_head(path, BASE) == (HEAD, "")


BUILT_IN_FINDING = {
    "file": "services/api/src/ge_api/services/leaderboard_groups.py",
    "line": 909,
    "summary": "The merged row's digest now depends on a display label.",
    "failure_scenario": "A backfill records a level and the digest changes.",
}


def _built_in_review_receipt(result: str) -> str:
    """The events `claude -p "/review high"` wrote for ce9147102 on 2026-11-09: the
    review runs forked, so one text message and a result carry the findings array."""
    return json.dumps(
        [
            {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
            {"type": "rate_limit_event"},
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {"content": [{"type": "text", "text": result}]},
            },
            {"type": "rate_limit_event"},
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 0,
                "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 1}},
                "result": result,
            },
        ]
    )


@pytest.mark.parametrize(
    "result",
    [
        f"```json\n{json.dumps([BUILT_IN_FINDING], indent=2)}\n```",
        "```json\n[]\n```",
        "[]",
        "Reviewed:\n\n```python\nx = 1\n```\n\n```json\n[]\n```",
    ],
    ids=["fenced-findings", "fenced-empty", "bare-empty", "earlier-code-fence"],
)
def test_review_receipt_accepts_the_built_in_review_findings_array(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: str
) -> None:
    """Git rule 6's `/review high` ends in a findings array with no status or scope,
    which was refused as not JSON; the receipt binds through its file name."""
    main, reviewed = _two_commit_repo(tmp_path)
    review = tmp_path / ".review"
    review.mkdir()
    receipt = review / f"{reviewed[:9]}.json"
    receipt.write_text(_built_in_review_receipt(result))
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()

    assert module.reviewed_head(receipt, main) == (reviewed, "")
    assert module.refusal(review, reviewed, main) is None


@pytest.mark.parametrize(
    "trim_final_prose", [False, True], ids=["original", "derived-assistant-fallback"]
)
def test_review_receipt_accepts_pr_2325_findings_with_braces_in_prose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trim_final_prose: bool
) -> None:
    """Replay PR 2325's b0e581a74 receipt and a case derived by trimming its final
    trailing prose while retaining the original assistant message."""
    fixture = Path(__file__).parent / "data" / "review_receipt_b0e581a74.json"
    events = json.loads(fixture.read_text(encoding="utf-8"))
    if trim_final_prose:
        text, fence, _ = events[-1]["result"].rpartition("\n```")
        assert fence
        events[-1]["result"] = text + fence
    main, reviewed = _two_commit_repo(tmp_path)
    review = tmp_path / ".review"
    review.mkdir()
    receipt = review / f"{reviewed[:9]}.json"
    receipt.write_text(json.dumps(events), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert _load_review_receipt().reviewed_head(receipt, main) == (reviewed, "")


# Review finding declined (PR 2712 r3): these sit beside main's 31 receipt tests in this
# module; moving only the new ones splits them, and moving all is its own change.
@pytest.mark.parametrize("shape", ["inline", "prose"])
def test_review_receipt_accepts_pr_2711_arrays_on_a_line_of_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """PR 2711's d3a6629536 receipts, trimmed to the events the parser reads: `[]` in
    inline code before or after the prose, which Git rule 6 allows, was refused."""
    fixture = Path(__file__).parent / "data" / f"review_receipt_d3a6629536_{shape}.json"
    main, reviewed = _two_commit_repo(tmp_path)
    review = tmp_path / ".review"
    review.mkdir()
    receipt = review / f"{reviewed[:9]}.json"
    receipt.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()

    assert module.reviewed_head(receipt, main) == (reviewed, "")
    # The array names no commit, so the file name binds it: never another commit.
    for name, reason in ((main[:9], "reviews no change"), ("feedface1", "full commit")):
        other = review / f"{name}.json"
        other.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
        assert reason in module.reviewed_head(other, main)[1]


def _session_receipt(messages: list[tuple[str | None, str]], result: str) -> list:
    """A built-in review's events with these (parent tool use, text) messages and
    result, in the order `claude -p` writes them."""
    events = json.loads(_built_in_review_receipt(result))
    said = [
        {
            "type": "assistant",
            "parent_tool_use_id": parent,
            "message": {"content": [{"type": "text", "text": text}]},
        }
        for parent, text in messages
    ]
    return events[:2] + said + events[-2:]


def test_review_receipt_takes_the_last_findings_array_the_session_wrote() -> None:
    """An early `[]` never hides the findings a later message of the session reports."""
    finding = {"file": "a.py", "line": 3, "summary": "The lock is taken late."}
    events = _session_receipt(
        [
            (None, "`[]`\n\nNothing yet."),
            (None, f"Found one:\n\n{json.dumps([finding])}"),
        ],
        "Done.",
    )

    report = _load_review_receipt()._report(events[-1], events, HEAD[:9])

    assert report == {"status": "complete", "findings": [finding]}


_FINDING = {"file": "a.py", "line": 3, "summary": "The lock is taken late."}


@pytest.mark.parametrize(
    "text",
    [
        f"```json\n{json.dumps([_FINDING])}\n```\n\n[see above]",
        f"`{json.dumps([_FINDING])}`\n\n```text\nnot json\n```",
        f"`{json.dumps([_FINDING])}`\r\nDone.",
        f"`{json.dumps([_FINDING])}`\n\n[1]",
    ],
    ids=["later-bracket-line", "later-text-fence", "crlf", "later-non-findings-array"],
)
def test_review_receipt_finds_the_array_a_later_line_or_fence_follows(
    text: str,
) -> None:
    """The newest span holding findings counts; a later bracket line, fence of prose,
    valid non-findings array or CRLF line end never hides it (PR 2711, PR 2712 r3)."""
    assert _load_review_receipt()._findings_array(text) == [_FINDING]


def test_review_receipt_reads_a_bare_array_over_several_lines() -> None:
    """A pretty-printed array between prose, which Git rule 6 allows bare (PR 2712)."""
    text = f"Found one:\n\n{json.dumps([_FINDING], indent=2)}\n\nThat is all."

    assert _load_review_receipt()._findings_array(text) == [_FINDING]


@pytest.mark.parametrize(
    "messages, result",
    [
        ([(None, "`[]`\n\nClean."), (None, "Returned `{}` for the cache.")], "Done."),
        ([(None, "`[]`\n\nClean.")], "Returned `{}` for the cache."),
    ],
    ids=["newest-message", "final-recap"],
)
def test_review_receipt_reads_past_a_stray_object(
    messages: list[tuple[str | None, str]], result: str
) -> None:
    """A `{}` in prose, the newest message's or the recap's, is no report; an older
    array counts (PR 2712)."""
    events = _session_receipt(messages, result)

    report = _load_review_receipt()._report(events[-1], events, HEAD[:9])

    assert report == {"status": "complete", "findings": []}


@pytest.mark.parametrize(
    "text",
    [
        f"The parser returned:\n\n{json.dumps([[]], indent=2)}\n\nas expected.",
        "The parser returned [\n  []\n]\nas expected.",
        'The draft was:\n[\nnot json\n[{"file": "a.py", "line": 3, "summary": "x"}]\n]'
        "\nas noted.",
    ],
    ids=["outer-on-its-own-line", "outer-mid-sentence", "outer-not-json"],
)
def test_review_receipt_reads_no_array_nested_in_another(text: str) -> None:
    """An array on its own line inside another, even one opened mid-sentence or one that
    is not JSON, belongs to that one and is no report (PR 2712 r2, r4, r5)."""
    assert _load_review_receipt()._findings_array(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "The parser handles an unpaired `[` correctly,\n\n`[]`\n\n"
        "No issues with an unpaired `]` either.",
        "The parser handles an unpaired `[` correctly,\n\n[]\n\n"
        "No issues with an unpaired `]` either.",
        "An unpaired [ opens here,\n\n[]\n\nand a quoted `]` closes nothing.",
        "The token `` x`[ `` is quoted.\n\n[]\n\nA bare ] follows.",
        "The example starts with [.\nAfter the literal `` ` `` it closes with ] "
        "before `foo`.\n\n[]\n\nA stray bare ] follows.",
        "The token \\\\`[` is quoted.\n\n[]\n\nA bare ] follows.",
    ],
    ids=[
        "quoted-report",
        "bare-report",
        "bare-open-quoted-close",
        "shorter-run-inside-span",
        "whole-runs-only",
        "escaped-backslash-run",
    ],
)
def test_review_receipt_reads_a_report_between_quoted_lone_brackets(text: str) -> None:
    """A lone `[` or `]` quoted in prose pairs with no bracket outside its own code
    span, so a report between them counts (Devin, PR 2712 r5)."""
    assert _load_review_receipt()._findings_array(text) == []


def test_review_receipt_reads_no_array_inside_a_quoted_backtick() -> None:
    """A backtick inside a string opens no code span, so the outer array still holds
    the `[]` on its own line, which is no report (Devin, PR 2726 r1)."""
    assert _load_review_receipt()._findings_array('x = ["`", `b`,\n[]\n]') is None


def test_review_receipt_reads_no_report_after_a_quoted_backtick_in_prose() -> None:
    """A backtick in a prose string opens no span, so the bare `[` after it still holds
    the `[]` on its own line, and main refuses this receipt too (PR 2726 r5, r6)."""
    text = 'The token is "`" then [draft `x`\n[]\n]'
    assert _load_review_receipt()._findings_array(text) is None


def test_review_receipt_reads_no_array_inside_escaped_backticks() -> None:
    """An escaped backtick opens no code span, so the `]` between two of them closes
    the outer array and the `[]` inside it is no report (PR 2726 r2)."""
    assert (
        _load_review_receipt()._findings_array("[draft\n[]\nthen \\`]\\` ends it")
        is None
    )


def test_review_receipt_pairs_no_code_span_across_a_quoted_backtick() -> None:
    """A backtick in a string shifts no later span's pairing, so the outer array still
    closes after `b` and the `[]` inside it is no report (Codex, PR 2726 r3)."""
    text = 'Example [\n[]\n"`", `b`], then `x`.'
    assert _load_review_receipt()._findings_array(text) is None


def test_review_receipt_refuses_a_bare_empty_object_result() -> None:
    """A result that is exactly `{}` is JSON, not prose, so the session's own messages
    are not read for a report, as for any other non-report JSON (PR 2712 r2)."""
    events = _session_receipt([(None, "`[]`\n\nClean.")], "{}")

    assert _load_review_receipt()._report(events[-1], events, HEAD[:9]) is None


def test_review_receipt_reads_no_older_report_past_a_whole_empty_message() -> None:
    """Under a prose result, a newest message that is exactly `{}` is the session's
    last report, so an older complete one never clears the push (PR 2712 r4)."""
    older = json.dumps({"status": "complete", "findings": []})
    events = _session_receipt([(None, older), (None, "{}")], "Done.")

    assert _load_review_receipt()._report(events[-1], events, HEAD[:9]) in (None, {})


def test_review_receipt_takes_the_array_from_pr_2711_messages_under_a_prose_recap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR 2711's prose receipt with only its opening line as the recap: the array is
    then in the session's own message alone (PR 2712)."""
    fixture = Path(__file__).parent / "data" / "review_receipt_d3a6629536_prose.json"
    events = json.loads(fixture.read_text(encoding="utf-8"))
    events[-1]["result"] = "I found no bugs in this change."
    main, reviewed = _two_commit_repo(tmp_path)
    (tmp_path / ".review").mkdir()
    receipt = tmp_path / ".review" / f"{reviewed[:9]}.json"
    receipt.write_text(json.dumps(events), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert _load_review_receipt().reviewed_head(receipt, main) == (reviewed, "")


@pytest.mark.parametrize(
    "messages, result",
    [
        ([(None, "It returns `[]` when empty.")], "It returns `[]` when empty."),
        ([("toolu_1", "`[]`")], "Done."),
        (
            [(None, "I found no bugs in this change.")],
            "I found no bugs in this change.",
        ),
    ],
    ids=["mid-sentence", "subagent", "no-array"],
)
def test_review_receipt_refuses_a_prose_report_with_no_array_of_its_own(
    tmp_path: Path, messages: list, result: str
) -> None:
    """An array only mid-sentence, only in a subagent's message, or nowhere is no
    report, so the receipt stays refused as not JSON."""
    path = tmp_path / f"{HEAD}.json"
    path.write_text(json.dumps(_session_receipt(messages, result)))

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "not JSON" in refused


@pytest.mark.parametrize(
    "result",
    [
        '[{"status": "complete"}]',
        '```json\n[{"file": "a.py"}]\n```',
        "[1]",
        "No bugs found.",
    ],
    ids=["status-object", "finding-missing-fields", "not-objects", "prose"],
)
def test_review_receipt_refuses_what_is_not_a_built_in_findings_array(
    tmp_path: Path, result: str
) -> None:
    """Only an array of objects with file, line and summary counts as its report."""
    path = tmp_path / f"{HEAD}.json"
    path.write_text(_built_in_review_receipt(result))

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "not JSON" in refused


def test_review_receipt_ignores_a_status_object_in_a_later_tagged_fence(
    tmp_path: Path,
) -> None:
    """Only untagged and json fences hold a report: a later yaml example is not one."""
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(
            HEAD,
            BASE,
            result_prefix="```json\n",
            result_suffix='\n```\n\n```yaml\n{"status": "failed"}\n```',
        )
    )

    assert _load_review_receipt().reviewed_head(path, BASE) == (HEAD, "")


def test_review_receipt_reads_a_bare_report_after_a_prose_line(tmp_path: Path) -> None:
    """A session hook can make the review open with a status line before unfenced
    JSON (receipt e5641c2fa, 2026-09-30); the report after the prose still counts."""
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(
            HEAD,
            BASE,
            result_prefix="\U0001f9e0 MEMORY: F (0/8 fresh) \u00b7 no runs yet\n\n",
        )
    )

    assert _load_review_receipt().reviewed_head(path, BASE) == (HEAD, "")


def test_review_receipt_refuses_a_status_object_inside_a_malformed_wrapper(
    tmp_path: Path,
) -> None:
    """Only an outermost object counts: a report nested in broken JSON is not one."""
    report = json.dumps(
        {"status": "complete", "scope": {"base": BASE, "head_sha": HEAD}}
    )
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(
            HEAD, BASE, prose_after=f"Report wrapper: {{not valid: {report}}}"
        )
    )
    events = json.loads(path.read_text())
    path.write_text(json.dumps([e for e in events if e.get("type") != "assistant"]))

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "not JSON" in refused


def test_review_receipt_skips_objects_inside_a_trailing_array(tmp_path: Path) -> None:
    """An object inside an array after the report is an element, never the report."""
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(
            HEAD,
            BASE,
            result_prefix="Review:\n",
            result_suffix='\n[{"status": "failed"}]',
        )
    )

    assert _load_review_receipt().reviewed_head(path, BASE) == (HEAD, "")


def test_review_receipt_reads_the_sha_of_an_annotated_base(tmp_path: Path) -> None:
    """The review writes `<sha> (merge-base of HEAD and origin/main)` (PR 520)."""
    accepted, refused = tmp_path / "accepted.json", tmp_path / "refused.json"
    accepted.write_text(
        _review_receipt(HEAD, f"{BASE} (merge-base of HEAD and origin/main)")
    )
    refused.write_text(
        _review_receipt(HEAD, f"{'c' * 40} (merge-base of HEAD and origin/main)")
    )
    module = _load_review_receipt()

    assert module.reviewed_head(accepted, BASE) == (HEAD, "")
    assert "is not the merge base" in module.reviewed_head(refused, BASE)[1]


def test_review_receipt_reads_the_sha_after_a_ref_named_base(tmp_path: Path) -> None:
    """The review also writes `origin/main (merge-base <sha>)`, seen on 2026-09-29."""
    accepted, refused = tmp_path / "accepted.json", tmp_path / "refused.json"
    accepted.write_text(_review_receipt(HEAD, f"origin/main (merge-base {BASE})"))
    refused.write_text(_review_receipt(HEAD, f"origin/main (merge-base {'c' * 40})"))
    module = _load_review_receipt()

    assert module.reviewed_head(accepted, BASE) == (HEAD, "")
    assert "is not the merge base" in module.reviewed_head(refused, BASE)[1]


def test_review_receipt_ignores_a_base_sha_outside_the_annotation(
    tmp_path: Path,
) -> None:
    """#532 review: a wrong leading SHA naming the merge base elsewhere is refused."""
    receipt = tmp_path / "receipt.json"
    receipt.write_text(_review_receipt(HEAD, f"{'c' * 40} (compared with {BASE})"))

    refusal = _load_review_receipt().reviewed_head(receipt, BASE)[1]

    assert "is not the merge base" in refusal


def test_review_receipt_expands_a_short_head_that_names_one_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Layer 3's review wrote `head_sha: 8f9ff1e05`; a prefix naming exactly one
    commit is that commit, and the push is then judged on the full SHA."""
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    shas = []
    for name in ("main", "branch"):
        (tmp_path / name).write_text(name)
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
        subprocess.run([*git, "commit", "-qm", name], cwd=tmp_path, check=True)
        shas.append(
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True
            ).strip()
        )
    main, reviewed = shas
    review = tmp_path / ".review"
    review.mkdir()
    (review / f"{reviewed[:9]}.json").write_text(_review_receipt(reviewed[:9], main))
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()

    assert module.reviewed_head(review / f"{reviewed[:9]}.json", main) == (reviewed, "")
    assert module.refusal(review, reviewed, main) is None


def _fenced_review_receipt(
    status: str | None = "complete",
    findings: tuple[dict, ...] = (),
    fence: str = "```json",
    around: tuple[str, str] = ("", ""),
) -> str:
    """The receipt ce-code-review 3.22.4 wrote for 410c892c6: one result event whose
    `result` is a fenced report with a prose `scope` and no `head_sha`."""
    report = {
        **({"status": status} if status else {}),
        "scope": "current branch vs origin/main (3 commits, merge-base 164e01b90)",
        "verdict": "No findings. The change is sound.",
        "findings": list(findings),
        "coverage": {"reviewed": ["services/api/src/ge_api/services/task_runtime.py"]},
    }
    text = json.dumps(report, indent=2)
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 28}},
            "result": around[0]
            + (f"{fence}\n{text}\n```" if fence else text)
            + around[1],
        }
    )


def _two_commit_repo(path: Path) -> tuple[str, str]:
    """A repo with a main commit and a branch commit; their full SHAs."""
    git = ["git", "-c", "user.email=t@e.com", "-c", "user.name=T"]
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    shas = []
    for name in ("main", "branch"):
        (path / name).write_text(name)
        subprocess.run(["git", "add", "."], cwd=path, check=True)
        subprocess.run([*git, "commit", "-qm", name], cwd=path, check=True)
        shas.append(
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=path, text=True
            ).strip()
        )
    return shas[0], shas[1]


@pytest.mark.parametrize("fence", ["```json", "```", ""], ids=["json", "plain", "bare"])
def test_review_receipt_binds_a_prose_scope_report_to_the_commit_it_is_named_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fence: str
) -> None:
    """Rule 6 names the receipt `$(git rev-parse --short HEAD).json`; the skill's
    fenced report has a prose scope and no head_sha, which was refused as not JSON."""
    main, reviewed = _two_commit_repo(tmp_path)
    review = tmp_path / ".review"
    review.mkdir()
    receipt = review / f"{reviewed[:9]}.json"
    receipt.write_text(_fenced_review_receipt(fence=fence))
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()

    assert module.reviewed_head(receipt, main) == (reviewed, "")
    assert module.refusal(review, reviewed, main) is None


@pytest.mark.parametrize(
    "around",
    [
        ("", "\n\n\U0001f5e3\ufe0f Review done, nothing to fix."),
        ("Here is the review:\n\n", ""),
        ("Done.\n", "\n```\nnot json\n```\nSee above."),
    ],
    ids=["trailing-voice-line", "leading-prose", "later-non-json-fence"],
)
def test_review_receipt_finds_the_fenced_report_among_prose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, around: tuple[str, str]
) -> None:
    """The LifeOS output format leaks into `claude -p`: prose can surround the fence."""
    main, reviewed = _two_commit_repo(tmp_path)
    receipt = tmp_path / f"{reviewed[:9]}.json"
    receipt.write_text(_fenced_review_receipt(around=around))
    monkeypatch.chdir(tmp_path)

    assert _load_review_receipt().reviewed_head(receipt, main) == (reviewed, "")


def test_review_receipt_takes_the_last_fenced_block_that_sets_a_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status-less snippet after the report is skipped; a later status decides."""
    main, reviewed = _two_commit_repo(tmp_path)
    receipt = tmp_path / f"{reviewed[:9]}.json"
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()
    done = _fenced_review_receipt(around=("", '\n```json\n{"note": "x"}\n```'))
    redone = _fenced_review_receipt("failed", around=("```json\n{}\n```\n", ""))
    receipt.write_text(done)
    assert module.reviewed_head(receipt, main) == (reviewed, "")
    first = json.loads(_fenced_review_receipt())["result"]
    later = json.loads(_fenced_review_receipt("failed"))["result"]
    event = json.loads(done) | {"result": f"{first}\n{later}"}
    receipt.write_text(json.dumps(event))
    assert "did not complete" in module.reviewed_head(receipt, main)[1]
    receipt.write_text(redone)
    assert "did not complete" in module.reviewed_head(receipt, main)[1]


def test_review_receipt_named_commit_must_be_in_the_push_and_ahead_of_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt named for the merge base, an unknown commit or a non-SHA is refused."""
    main, reviewed = _two_commit_repo(tmp_path)
    review = tmp_path / ".review"
    review.mkdir()
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()
    for name, reason in (
        (main[:9], "reviews no change"),
        ("feedface1", "not a full commit SHA"),
        ("receipt", "not a full commit SHA"),
    ):
        receipt = review / f"{name}.json"
        receipt.write_text(_fenced_review_receipt())
        assert reason in module.reviewed_head(receipt, main)[1]
    assert module.refusal(review, main, main) is not None  # nothing ahead of main


@pytest.mark.parametrize(
    ("status", "findings", "accepted"),
    [
        ("complete", (), True),
        ("complete", ({"severity": "P0"},), True),
        ("ok", (), True),
        ("ok", ({"severity": "P1"},), False),
        ("failed", (), False),
        ("partial", (), False),
        ("degraded", (), False),
        (None, (), False),
    ],
)
def test_review_receipt_takes_complete_or_a_clean_ok_as_a_finished_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str | None,
    findings: tuple[dict, ...],
    accepted: bool,
) -> None:
    """The skill's finished status is `complete`; `ok` counts only with no findings."""
    main, reviewed = _two_commit_repo(tmp_path)
    receipt = tmp_path / f"{reviewed[:9]}.json"
    receipt.write_text(_fenced_review_receipt(status, findings))
    monkeypatch.chdir(tmp_path)

    head, why = _load_review_receipt().reviewed_head(receipt, main)

    assert (head == reviewed) is accepted
    assert accepted or "did not complete" in why


def test_review_receipt_refuses_when_the_merge_base_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "receipt.json"
    path.write_text(_review_receipt(HEAD, BASE))

    head, refused = _load_review_receipt().reviewed_head(path, "")

    assert head is None and "merge base" in refused


@pytest.mark.parametrize(
    "path",
    ("newsvc/src/app.py", "newsvc/launch.sh", "newsvc/src/handler.js", "newsvc/a.mjs"),
)
def test_pre_push_refuses_unmapped_code_without_a_repository_wide_fallback(
    tmp_path: Path, path: str
):
    """Unknown code needs an owning surface without triggering every suite."""
    calls, output = _hook_make_calls_for_change(tmp_path, path, expect_success=False)

    assert calls == []
    assert "unmapped code" in output
    assert "runs in CI" not in output


def test_pre_push_does_not_ask_a_new_tag_for_a_review(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        ".gitignore",
        new_branch=True,
        review_receipt=None,
        remote_ref="refs/tags/pre-squash-164",
    )

    assert calls == []
    assert "review receipt" not in output


def test_pre_push_follow_up_pushes_need_no_review_receipt(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path, ".gitignore", review_receipt=None
    )

    assert calls == []
    assert "no application test surface" in output


def _write_lock_test_classifier(repo: Path) -> None:
    """Keep lock fixtures on one fake contract without needing a committed tree."""
    scripts = repo / "scripts"
    scripts.mkdir()
    shutil.copy2(Path(__file__).parents[2] / "scripts/suite_lock.py", scripts)
    (scripts / "run_touched_tests.py").write_text(
        "import os, pathlib, sys\n"
        "if '--collect' in sys.argv:\n"
        "    pathlib.Path(sys.argv[-1]).write_text('[\"README.md\"]')\n"
        "elif '--run-gate' in sys.argv:\n"
        "    os.execvp('make', ['make', 'contracts-temp'])\n"
    )


def test_pre_push_cleans_first_manifest_when_second_mktemp_fails(tmp_path: Path):
    source = Path(__file__).parents[2] / ".githooks" / "pre-push"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(source, hook)
    _write_lock_test_classifier(repo)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "mktemp-count"
    fake_mktemp = bin_dir / "mktemp"
    fake_mktemp.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys, tempfile\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        "count = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(count))\n"
        "if count == 2:\n    raise SystemExit(1)\n"
        "template = pathlib.Path(sys.argv[1])\n"
        "prefix = template.name.replace('XXXXXX', '')\n"
        "fd, path = tempfile.mkstemp(dir=template.parent, prefix=prefix)\n"
        "os.close(fd)\n"
        "print(path)\n",
        encoding="utf-8",
    )
    fake_mktemp.chmod(0o755)
    result = subprocess.run(
        [str(hook)],
        cwd=repo,
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert list((repo / ".git").glob("ge-prepush-updates.*")) == []
    assert list((repo / ".git").glob("ge-prepush-paths.*")) == []


def test_okf_critical_flow_policy_maps_existing_implementation() -> None:
    from ge_okf.impact import CoveragePolicy, _coverage_index, _matches, _rule_matches

    root = Path(__file__).parents[2]
    policy = CoveragePolicy.parse(
        (root / "okf/coverage-policy.json").read_text(), "okf/coverage-policy.json"
    )
    coverage = _coverage_index(root / "okf", root)
    tracked = (
        subprocess.check_output(["git", "ls-files", "-z"], cwd=root)
        .decode()
        .split("\0")
    )
    critical = [
        path
        for path in tracked
        if any(_matches(path, pattern) for pattern in policy.required)
        and not any(_matches(path, pattern) for pattern in policy.exclusions)
    ]
    assert critical, "The critical-flow policy must select implementation files"
    missing = [
        path
        for path in critical
        if not any(_rule_matches(path, rule) for rule in coverage.rules)
    ]
    assert missing == [], f"Critical implementation lacks OKF coverage: {missing}"


def test_okf_requires_the_code_review_plugins_code_but_not_its_prompts() -> None:
    """PR 851: plugin code needs its OKF note; a prompt or eval edit needs none."""
    from ge_okf.impact import CoveragePolicy, _coverage_index, _matches, _rule_matches

    root = Path(__file__).parents[2]
    policy = CoveragePolicy.parse(
        (root / "okf/coverage-policy.json").read_text(), "okf/coverage-policy.json"
    )
    rules = _coverage_index(root / "okf", root).rules
    plugin = "packages/plugins/code-review"
    note = "okf/architectures/code-review-plugin.md"

    def required(path: str) -> bool:
        """Whether the checked-in policy requires an OKF mapping for path."""
        return any(_matches(path, pattern) for pattern in policy.required)

    def notes(path: str) -> set[str]:
        """The OKF notes whose sources or covers map path."""
        return {rule.concept_path for rule in rules if _rule_matches(path, rule)}

    # Exact, so removing or narrowing any of the plugin's patterns fails here.
    ours = {
        p
        for p in policy.required
        if p.startswith((plugin, ".github/workflows/code-review"))
    }
    assert ours == {
        ".github/workflows/code-review*.yml",
        f"{plugin}/action.yml",
        f"{plugin}/se.toml",
        f"{plugin}/generator/*.py",
        f"{plugin}/generator/*.toml",
        f"{plugin}/generator/exclude.txt",
        f"{plugin}/generator/rubric/*.py",
        f"{plugin}/generator/rubric/*.sh",
        f"{plugin}/generator/team/*.py",
        f"{plugin}/run-review.sh",
        f"{plugin}/src/review_core/**/*.json",
        f"{plugin}/src/review_core/**/*.py",
        f"{plugin}/src/review_core/**/*.toml",
    }
    tracked = (
        subprocess.check_output(["git", "ls-files", "-z"], cwd=root)
        .decode()
        .split("\0")
    )
    for pattern in sorted(ours):
        files = [path for path in tracked if _matches(path, pattern)]
        assert files, f"{pattern} matches no tracked file"
        assert all(notes(path) == {note} for path in files), pattern
    for prompt in (
        f"{plugin}/src/review_core/launcher/prompt.md",
        f"{plugin}/generator/rubric/prompt.md",
        f"{plugin}/src/plugin/skills/review-tests/SKILL.md",
        f"{plugin}/generator/cases/ge-d02/case.toml",
        f"{plugin}/evals/team-tasks/ge-d02/task.toml",
    ):
        assert not required(prompt) and not notes(prompt), prompt


def test_review_receipt_reads_the_report_a_prose_summary_follows(
    tmp_path: Path,
) -> None:
    """PR 551 and 546: the review emitted its JSON report, then ended on a prose
    summary, and the hook refused the receipt as not JSON."""
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(HEAD, BASE, prose_after="The JSON report is above.")
    )

    assert _load_review_receipt().reviewed_head(path, BASE) == (HEAD, "")


def test_review_receipt_ignores_a_report_only_a_subagent_wrote(
    tmp_path: Path,
) -> None:
    path = tmp_path / "receipt.json"
    path.write_text(
        _review_receipt(HEAD, BASE, prose_after="Done.", reported_by="toolu_1")
    )

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "not JSON" in refused


def test_review_receipt_takes_the_latest_report_before_a_prose_summary(
    tmp_path: Path,
) -> None:
    """A later failed report under a prose result refuses, whatever came earlier."""
    complete = json.loads(_review_receipt(HEAD, BASE, prose_after="Done."))
    failed = json.loads(
        _review_receipt(HEAD, BASE, status="failed", prose_after="Done.")
    )
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(complete[:-1] + failed[1:]))

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "did not complete" in refused


def test_review_receipt_never_trades_a_final_json_report_for_an_earlier_one(
    tmp_path: Path,
) -> None:
    """CodeRabbit: a final JSON report without `status` fell back to an earlier
    complete one; only a prose result reads earlier messages."""
    earlier = json.loads(_review_receipt(HEAD, BASE, prose_after="Done."))
    earlier[-1]["result"] = json.dumps({"verdict": "Ready to merge"})
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(earlier))

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "did not complete" in refused


def test_review_receipt_refuses_a_later_fallback_report_without_status(
    tmp_path: Path,
) -> None:
    """Codex: under a prose result, a later report missing `status` was skipped and
    an older complete one cleared the push."""
    complete = json.loads(_review_receipt(HEAD, BASE, prose_after="Done."))
    later = {"verdict": "Ready to merge", "scope": {"base": BASE, "head_sha": HEAD}}
    complete.insert(
        -1,
        {
            "type": "assistant",
            "parent_tool_use_id": None,
            "message": {"content": [{"type": "text", "text": json.dumps(later)}]},
        },
    )
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(complete))

    head, refused = _load_review_receipt().reviewed_head(path, BASE)

    assert head is None and "did not complete" in refused


def _run_graph_hook(
    tmp_path: Path, hook: str, *args: str, okf: bool = True, okf_link: bool = False
) -> str:
    """Run a graph hook and wait for its inherited background job to exit."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    if okf_link:
        (tmp_path / "elsewhere").mkdir()
        (repo / "okf").symlink_to(tmp_path / "elsewhere")
    elif okf:
        (repo / "okf").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    (bin_dir / "uv").write_text(f'#!/bin/sh\necho "$PWD $*" >> {log}\n')
    (bin_dir / "uv").chmod(0o755)
    hooks = Path(__file__).parents[2] / ".githooks"
    read_fd, write_fd = os.pipe()
    try:
        try:
            subprocess.run(
                [str(hooks / hook), *args],
                cwd=repo,
                check=True,
                env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
                pass_fds=(write_fd,),
            )
        finally:
            os.close(write_fd)
        ready, _, _ = select.select([read_fd], [], [], 10)
        if not ready:
            raise TimeoutError("graph hook background job did not finish in 10s")
        if os.read(read_fd, 1):
            raise RuntimeError("graph hook completion pipe unexpectedly received data")
        return log.read_text() if log.exists() else ""
    finally:
        os.close(read_fd)


def test_a_repo_without_okf_skips_the_graph_wait_without_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A skipped hook returns on pipe EOF instead of polling for a log file."""
    monkeypatch.setattr(
        time,
        "sleep",
        lambda _seconds: pytest.fail("graph hook wait must not poll"),
    )

    assert _run_graph_hook(tmp_path, "post-merge", "0", okf=False) == ""


@pytest.mark.parametrize(
    ("hook", "args"),
    [
        ("post-merge", ("0",)),
        ("post-checkout", ("a", "b", "1")),
        ("post-checkout", ("a", "b", "0")),
        ("post-rewrite", ("rebase",)),
        ("post-commit", ()),
        ("post-applypatch", ()),
    ],
)
def test_a_pull_checkout_or_rebase_rebuilds_the_ignored_okf_graph(
    tmp_path: Path, hook: str, args: tuple[str, ...]
) -> None:
    """The graph exports are git-ignored (PR 558); nobody regenerates them by hand,
    so the shared hooks rebuild each checkout's copy after its notes change."""
    ran = _run_graph_hook(tmp_path, hook, *args)

    # Codex: the tool runs from the hooks' own checkout, never the checked-out branch.
    hooks_checkout = Path(__file__).parents[2]
    repo = (tmp_path / "repo").resolve()
    assert ran.split()[1:] == [
        "run", "--project", str(hooks_checkout), "ge-okf", "graph",
        f"{repo}/okf", "-o", f"{repo}/okf", "--format", "all",
    ]  # fmt: skip


def test_a_repo_without_okf_rebuilds_nothing(tmp_path: Path) -> None:
    assert _run_graph_hook(tmp_path, "post-merge", "0", okf=False) == ""


def test_a_symlinked_okf_directory_rebuilds_nothing(tmp_path: Path) -> None:
    """Codex security: a branch's symlinked okf/ aims the exports outside the repo."""
    assert (
        _run_graph_hook(tmp_path, "post-checkout", "a", "b", "1", okf_link=True) == ""
    )


def test_overlapping_graph_refreshes_run_one_at_a_time_and_the_last_runs(
    tmp_path: Path,
) -> None:
    """Codex: two refreshes finishing together wrote the same exports at once."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "okf").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    (bin_dir / "uv").write_text(
        f"#!/bin/sh\necho start >> {log}\nsleep 0.5\necho end >> {log}\n"
    )
    (bin_dir / "uv").chmod(0o755)
    hook = Path(__file__).parents[2] / ".githooks" / "post-merge"
    env = os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    for _ in range(3):
        subprocess.run([str(hook), "0"], cwd=repo, check=True, env=env)
    for _ in range(60):
        lock = repo / ".git" / "okf-graph.lock"
        if log.exists() and not lock.exists() and log.read_text().endswith("end\n"):
            break
        time.sleep(0.1)

    runs = log.read_text().split()
    assert runs == ["start", "end"] * (len(runs) // 2) and 1 <= len(runs) // 2 <= 3


def test_post_merge_refreshes_only_the_okf_graph() -> None:
    """A merge rebuilds the OKF graph; it never starts a test recording."""
    hook = (Path(__file__).parents[2] / ".githooks" / "post-merge").read_text()

    assert "okf-graph-refresh" in hook and "coverage" not in hook


def test_install_hooks_points_every_worktree_at_this_checkout() -> None:
    """Codex: a relative hooksPath read each branch's own .githooks, so a branch cut
    before a hook existed lost it and the tool ran from the branch."""
    makefile = (Path(__file__).parents[2] / "Makefile").read_text()

    assert 'git config core.hooksPath "$(CURDIR)/.githooks"' in makefile


def _load_web_dev():
    """The web dev wrapper, loaded from its file as the task runs it."""
    path = Path(__file__).parents[2] / "scripts" / "web_dev.py"
    spec = importlib.util.spec_from_file_location("ge_test_web_dev", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dev_server(tmp_path: Path, *, exit_on_start: int) -> tuple[list[str], Path]:
    """A stand-in for `pnpm dev`: a parent with a child, as pnpm runs next-server.
    Each start logs both pids; start number *exit_on_start* exits on its own."""
    tmp_path.mkdir(exist_ok=True)
    log = tmp_path / "starts.log"
    script = tmp_path / "server.py"
    script.write_text(
        "import os, subprocess, sys\n"
        f"log = {str(log)!r}\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        "with open(log, 'a') as out:\n"
        "    out.write(f'{os.getpid()} {child.pid}\\n')\n"
        "starts = len(open(log).read().splitlines())\n"
        f"if starts == {exit_on_start}:\n"
        "    child.kill()\n"
        "    sys.exit(0)\n"
        "child.wait()\n"
    )
    return [sys.executable, str(script)], log


def _free_port_env() -> dict[str, str]:
    """This environment with PORT on a free port, as a worktree server sets it."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return {**os.environ, "PORT": str(probe.getsockname()[1])}


def _alive(pid: int) -> bool:
    """Whether a process with this pid still exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _started(log: Path, count: int) -> list[list[int]]:
    """The pids of each start, once *count* starts are logged."""
    for _ in range(100):
        lines = log.read_text().splitlines() if log.exists() else []
        if len(lines) >= count:
            return [[int(pid) for pid in line.split()] for line in lines]
        time.sleep(0.05)
    raise AssertionError(f"the server did not start {count} time(s)")


def test_the_web_dev_server_restarts_when_head_moves(tmp_path: Path) -> None:
    """2026-10-06: the root dev server served day-old code after fast-forwards because
    its file watcher had stopped; a HEAD move now replaces the whole server."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=2)
    heads = iter(["aaa", "aaa", "bbb"])

    code = web_dev.serve(
        command,
        tmp_path,
        head=lambda _cwd: next(heads, "bbb"),
        sleep=lambda _s: _started(log, 1),
    )

    first, second = _started(log, 2)
    assert code == 0
    assert not any(_alive(pid) for pid in first)
    assert first[0] != second[0]


def test_the_web_dev_server_keeps_running_when_git_cannot_name_head(
    tmp_path: Path,
) -> None:
    """A failed HEAD read is not a move: the server is left alone."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=1)
    heads = iter(["aaa", "", ""])

    code = web_dev.serve(
        command,
        tmp_path,
        head=lambda _cwd: next(heads, ""),
        sleep=lambda _s: time.sleep(0.05),
    )

    assert code == 0
    assert len(_started(log, 1)) == 1


def test_an_interrupted_web_dev_server_takes_its_whole_process_group_with_it(
    tmp_path: Path,
) -> None:
    """Ctrl+C reaches only the wrapper, so it must end pnpm and next-server itself."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=0)

    def interrupt(_seconds: float) -> None:
        """Ctrl+C, once the server is up."""
        _started(log, 1)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        web_dev.serve(command, tmp_path, head=lambda _cwd: "aaa", sleep=interrupt)

    (pids,) = _started(log, 1)
    assert not any(_alive(pid) for pid in pids)


def test_a_head_that_could_not_be_read_at_start_is_learned_later(
    tmp_path: Path,
) -> None:
    """Review, 2026-10-06: an empty first read left the wrapper blind to later moves."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=2)
    heads = iter(["", "aaa", "bbb"])

    code = web_dev.serve(
        command,
        tmp_path,
        head=lambda _cwd: next(heads, "bbb"),
        sleep=lambda _s: _started(log, 1),
    )

    assert code == 0
    assert len(_started(log, 2)) == 2


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signalled_web_dev_wrapper_stops_its_server(
    tmp_path: Path, signum: signal.Signals
) -> None:
    """Ctrl+C, stopping the task and closing the terminal each end the server too."""
    command, log = _dev_server(tmp_path, exit_on_start=0)
    script = Path(__file__).parents[2] / "scripts" / "web_dev.py"
    wrapper = subprocess.Popen(
        [sys.executable, str(script), *command], cwd=tmp_path, env=_free_port_env()
    )
    (pids,) = _started(log, 1)

    wrapper.send_signal(signum)

    assert wrapper.wait(timeout=15) == 128 + signum
    assert not any(_alive(pid) for pid in pids)


def _chatty_server(tmp_path: Path) -> tuple[list[str], Path]:
    """A stand-in for next-server's logging: it writes a line every 50 ms and, like
    Node, keeps running when a write fails on a closed pipe."""
    tmp_path.mkdir(exist_ok=True)
    log = tmp_path / "starts.log"
    script = tmp_path / "chatty.py"
    script.write_text(
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        f"open({str(log)!r}, 'a').write(f'{{os.getpid()}}\\n')\n"
        "while True:\n"
        "    try:\n"
        "        os.write(1, b'GET /benchmarks 200\\n')\n"
        "    except OSError:\n"
        "        pass\n"
        "    time.sleep(0.05)\n"
    )
    return [sys.executable, str(script)], log


def _gone(pids: list[int], seconds: float = 10.0) -> bool:
    """Whether every pid has exited within *seconds*."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not any(_alive(pid) for pid in pids):
            return True
        time.sleep(0.05)
    return False


def test_a_killed_web_dev_wrapper_takes_its_server_with_it(tmp_path: Path) -> None:
    """2026-10-21: a session's shell was killed with the wrapper in it, and the orphaned
    next-server spun at 100% CPU on its dead log pipe until stopped by hand."""
    command, log = _chatty_server(tmp_path)
    script = Path(__file__).parents[2] / "scripts" / "web_dev.py"
    wrapper = subprocess.Popen(
        [sys.executable, str(script), *command],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        env=_free_port_env(),
    )
    (pids,) = _started(log, 1)

    wrapper.kill()
    wrapper.wait(timeout=15)

    try:
        assert _gone(pids)
    finally:
        for pid in pids:
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_a_closed_log_pipe_stops_the_web_dev_server(tmp_path: Path) -> None:
    """When the `tee` reading the server's log exits, the server stops instead of
    retrying every write on a pipe nobody reads."""
    command, log = _chatty_server(tmp_path)
    script = Path(__file__).parents[2] / "scripts" / "web_dev.py"
    wrapper = subprocess.Popen(
        [sys.executable, str(script), *command],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        env=_free_port_env(),
    )
    (pids,) = _started(log, 1)
    assert wrapper.stdout is not None

    wrapper.stdout.close()

    try:
        assert _gone(pids)
        wrapper.wait(timeout=15)
    finally:
        for pid in [*pids, wrapper.pid]:
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_a_server_whose_leader_exits_is_ended_with_its_group(tmp_path: Path) -> None:
    """Review of the guard: when pnpm exits while next-server still holds the log pipe,
    the wrapper still sees the exit, as it did before the guard."""
    tmp_path.mkdir(exist_ok=True)
    log = tmp_path / "orphan.pid"
    script = tmp_path / "leader.py"
    script.write_text(
        "import subprocess, sys\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(log)!r}, 'w').write(str(child.pid))\n"
        "sys.exit(3)\n"
    )
    web_dev = _load_web_dev()

    code = web_dev.serve(
        [sys.executable, str(script)],
        tmp_path,
        head=lambda _cwd: "aaa",
        sleep=lambda _s: time.sleep(0.05),
    )

    orphan = int(log.read_text())
    try:
        assert code == 3
        assert _gone([orphan])
    finally:
        if _alive(orphan):
            os.kill(orphan, signal.SIGKILL)


def test_the_web_task_runs_the_dev_server_through_the_restarting_wrapper() -> None:
    """`mise run web` is the one documented way to start the web dev server, and each
    start installs web's packages and links Zero's shared sources to them."""
    mise = tomllib.loads((Path(__file__).parents[2] / "mise.toml").read_text())

    assert (
        '../scripts/web_dev.py --before "make -C .. -B web/node_modules '
        'services/zero/node_modules" pnpm dev' in mise["tasks"]["web"]["run"]
    )


def test_the_web_dev_wrapper_runs_its_before_command_ahead_of_every_start(
    tmp_path: Path,
) -> None:
    """2026-10-06: the root checkout ran Next 16.3.5 against a lockfile pinning 16.3.8;
    packages are now installed before the first start and before each restart."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=2)
    order = tmp_path / "order.log"
    record = [
        sys.executable,
        "-c",
        f"open({str(order)!r}, 'a').write('before\\n')",
    ]
    heads = iter(["aaa", "aaa", "bbb"])

    def waited(_seconds: float) -> None:
        """Let the server start, and note it, before the next HEAD read."""
        _started(log, 1)
        with order.open("a") as out:
            out.write("running\n")

    code = web_dev.serve(
        command,
        tmp_path,
        before=record,
        head=lambda _cwd: next(heads, "bbb"),
        sleep=waited,
    )

    assert code == 0
    lines = order.read_text().split()
    first, second = (at for at, line in enumerate(lines) if line == "before")
    assert first == 0 and "running" in lines[first:second]


def test_a_failed_before_command_still_starts_the_web_dev_server(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An install that fails (no network) must not take the dev server down with it."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=1)

    code = web_dev.serve(
        command,
        tmp_path,
        before=[sys.executable, "-c", "raise SystemExit(7)"],
        head=lambda _cwd: "aaa",
        sleep=lambda _s: time.sleep(0.05),
    )

    assert code == 0
    assert len(_started(log, 1)) == 1
    assert "exit 7" in capsys.readouterr().out


def test_stopping_the_web_dev_server_outlasts_a_zombie_only_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS answers EPERM, not ESRCH, while a group holds only an unreaped zombie."""
    web_dev = _load_web_dev()
    server = subprocess.Popen(["sleep", "60"], start_new_session=True)
    real_killpg = os.killpg
    answers = iter([PermissionError(), PermissionError()])

    def killpg(pgid: int, signum: int) -> None:
        """The real call, except the first two liveness checks answer EPERM."""
        if signum == 0 and (answer := next(answers, None)) is not None:
            raise answer
        real_killpg(pgid, signum)

    monkeypatch.setattr(web_dev.os, "killpg", killpg)

    web_dev.stop(server)

    assert server.returncode is not None and not _alive(server.pid)


def test_a_signal_during_a_stop_waits_until_the_server_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CodeRabbit (PR 748): a second signal raised inside the stop and left a server
    that ignores SIGTERM alive; closing a terminal can deliver two."""
    web_dev = _load_web_dev()
    ready = tmp_path / "ready"
    stubborn = (
        "import pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(ready)!r}).touch()\n"
        "time.sleep(60)\n"
    )
    server = subprocess.Popen([sys.executable, "-c", stubborn], start_new_session=True)
    for _ in range(100):
        if ready.exists():
            break
        time.sleep(0.05)
    real_sleep = time.sleep
    signals = iter([signal.SIGTERM])

    def sleep(seconds: float) -> None:
        """A sleep the handler runs in once, as it does between any two steps."""
        if (signum := next(signals, None)) is not None:
            web_dev._leave(signum, None)
        real_sleep(seconds)

    monkeypatch.setattr(web_dev, "STOP_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(web_dev.time, "sleep", sleep)
    try:
        with pytest.raises(SystemExit) as left:
            web_dev.stop(server)
        assert left.value.code == 128 + signal.SIGTERM
        assert server.poll() is not None
    finally:
        server.kill()
        server.wait()


def test_a_signal_during_the_before_command_ends_its_whole_process_group(
    tmp_path: Path,
) -> None:
    """Review, 2026-10-06: only the install's own process was killed, so the scripts it
    had spawned kept writing node_modules after the wrapper was gone."""
    install, installs = _dev_server(tmp_path / "install", exit_on_start=0)
    server, starts = _dev_server(tmp_path / "server", exit_on_start=0)
    script = Path(__file__).parents[2] / "scripts" / "web_dev.py"
    wrapper = subprocess.Popen(
        [sys.executable, str(script), "--before", shlex.join(install), *server],
        cwd=tmp_path,
    )
    (pids,) = _started(installs, 1)

    wrapper.send_signal(signal.SIGTERM)

    assert wrapper.wait(timeout=15) == 128 + signal.SIGTERM
    assert not any(_alive(pid) for pid in pids)
    assert not starts.exists()


def _okf_resolver():
    """scripts/resolve_okf_attestations.py loaded as a module."""
    path = Path(__file__).parents[2] / "scripts" / "resolve_okf_attestations.py"
    spec = importlib.util.spec_from_file_location("ge_test_okf_resolver", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _note(verified: str, *, timestamp: str, body: str = "The note's text.\n") -> str:
    """An OKF note shaped as okf/ writes one: frontmatter, then the text."""
    return (
        '---\ntype: architecture\ntitle: "Worker loop"\n'
        f'timestamp: "{timestamp}"\nstatus: stable\nverified:\n{verified}---\n\n'
        f"# Worker loop\n\n{body}"
    )


def _entry(by: str, at: str) -> str:
    """One `verified:` list entry as a PR prepends it."""
    return (
        f'  - by: "{by}"\n    at: "{at}"\n    details: "Attestation only ({by})."\n'
        f'    method: "Searched the note for {by}."\n    status: pass\n'
    )


def _conflicted_note(
    tmp_path: Path,
    base: str,
    ours: str,
    theirs: str,
    *,
    name: str = "note.md",
    style: str = "merge",
) -> Path:
    """A repository whose merge of `theirs` into `ours` stops on okf/<name>, with
    git's `merge.conflictStyle` set to *style*."""

    def git(*args: str) -> None:
        """One git command in the test repository."""
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "merge.conflictStyle", style)
    note = tmp_path / "okf" / name
    note.parent.mkdir()
    note.write_text(base)
    git("add", ".")
    git("commit", "-qm", "base")
    for branch, text in (("theirs", theirs), ("ours", ours)):
        git("checkout", "-q", "-b", branch, "main")
        note.write_text(text)
        git("commit", "-qam", branch)
    merged = subprocess.run(
        ["git", "merge", "-q", "theirs"], cwd=tmp_path, capture_output=True
    )
    assert merged.returncode != 0, "the fixture must conflict"
    return note


def _run_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """The resolver's exit status, run in the test repository."""
    monkeypatch.chdir(tmp_path)
    return _okf_resolver().main()


def test_okf_resolver_keeps_both_attestations_and_the_later_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two PRs that each prepend an attestation and bump the timestamp."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    meta = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])
    assert [entry["by"] for entry in meta["verified"]] == [
        "claude/ours",
        "claude/theirs",
        "claude/older",
    ]
    assert meta["timestamp"] == "2026-10-12T05:00:00Z"
    unmerged = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert unmerged.stdout == ""


def test_okf_resolver_folds_a_single_attestation_both_sides_rewrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note whose `verified:` is one mapping keeps ours and chains theirs in; each
    side prepended its record to the chain it found, as attestations do."""
    first = (
        "First. Earlier: The first record.",
        "Read first. Earlier: Read the first.",
    )

    def side(by: str, words: str) -> str:
        """One side's mapping: its own record ahead of the chain the base held."""
        return _single(
            by, f"{words} Earlier: {first[0]}", f"Read {by}. Earlier: {first[1]}"
        )

    note = _conflicted_note(
        tmp_path,
        _note(_single("claude/first", *first), timestamp="2026-10-11T00:00:00Z"),
        _note(side("claude/ours", "Ours."), timestamp="2026-10-11T00:00:00Z"),
        _note(side("claude/theirs", "Theirs."), timestamp="2026-10-11T00:00:00Z"),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert verified["by"] == "claude/ours"
    assert verified["details"] == (
        "Ours. Earlier: Theirs. Earlier: First. Earlier: The first record."
    )
    assert verified["method"] == (
        "Read claude/ours. Earlier: Read claude/theirs. Earlier: Read first. "
        "Earlier: Read the first."
    )
    assert "  status: pass" in note.read_text()


def test_okf_resolver_leaves_a_conflict_in_the_text_for_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conflict in the note's text is never resolved by rule."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z", body="One.\n"),
        _note(shared, timestamp="2026-10-11T00:00:00Z", body="Ours.\n"),
        _note(shared, timestamp="2026-10-11T00:00:00Z", body="Theirs.\n"),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def _single(by: str, details: str, method: str) -> str:
    """A one-mapping `verified:` block, as adr-0009 writes it."""
    return (
        f'  by: "{by}"\n  at: "2026-10-12T00:00:00Z"\n'
        f'  details: "{details}"\n  method: "{method}"\n  status: pass\n'
    )


def test_okf_resolver_keeps_every_new_segment_of_a_chained_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (resolver): a side that attested twice lost all but its newest segment."""
    note = _conflicted_note(
        tmp_path,
        _note(
            _single("claude/first", "First.", "Read first."),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            _single(
                "claude/ours",
                "Ours. Earlier: First.",
                "Read ours. Earlier: Read first.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Two. Earlier: One. Earlier: First.",
                "Read two. Earlier: Read one. Earlier: Read first.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert verified["details"] == "Ours. Earlier: Two. Earlier: One. Earlier: First."
    assert verified["method"] == (
        "Read ours. Earlier: Read two. Earlier: Read one. Earlier: Read first."
    )


def test_okf_resolver_never_touches_a_timestamp_line_in_the_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (resolver): a `timestamp:` line in the text was rewritten and staged."""
    example = '```yaml\ntimestamp: "2026-01-01"\n```\n'
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z", body=example),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
            body=example,
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
            body=example,
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    assert 'timestamp: "2026-01-01"' in note.read_text().split("\n---\n", 1)[1]


def test_okf_resolver_keeps_a_note_first_attested_as_one_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (resolver): a mapping base under two list sides crashed the whole run."""
    first = _single("claude/first", "First.", "Read first.")
    as_entry = "  - " + first[2:].replace("\n  ", "\n    ")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + as_entry,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + as_entry,
            timestamp="2026-10-12T04:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    meta = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])
    assert [entry["by"] for entry in meta["verified"]] == [
        "claude/ours",
        "claude/theirs",
        "claude/first",
    ]


def test_okf_resolver_refuses_a_field_both_sides_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (resolver): a field both sides changed is a person's call, never ours."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")

    def titled(title: str, by: str) -> str:
        """The note with its own title and one new attestation."""
        return _note(
            _entry(by, "2026-10-12T00:00:00Z") + shared,
            timestamp="2026-10-12T00:00:00Z",
        ).replace('title: "Worker loop"', f'title: "{title}"')

    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        titled("Worker loop (ours)", "claude/ours"),
        titled("Worker loop (theirs)", "claude/theirs"),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_leaves_files_outside_okf_and_deleted_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review (resolver): a non-OKF file and a note one side deleted are only named."""

    def git(*args: str) -> None:
        """One git command in the test repository."""
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "okf").mkdir()
    readme, note = tmp_path / "README.md", tmp_path / "okf" / "note.md"
    readme.write_text("base\n")
    note.write_text(
        _note(
            _entry("claude/older", "2026-10-11T00:00:00Z"),
            timestamp="2026-10-11T00:00:00Z",
        )
    )
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-q", "-b", "theirs")
    readme.write_text("theirs\n")
    git("rm", "-q", "okf/note.md")
    git("commit", "-qam", "theirs")
    git("checkout", "-q", "-b", "ours", "main")
    readme.write_text("ours\n")
    note.write_text(
        note.read_text().replace("2026-10-11T00:00:00Z", "2026-10-12T00:00:00Z")
    )
    git("commit", "-qam", "ours")
    subprocess.run(["git", "merge", "-q", "theirs"], cwd=tmp_path, capture_output=True)
    before = readme.read_text(), note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1

    left = capsys.readouterr().err
    assert "README.md: not an OKF note" in left
    assert "okf/note.md: one side deleted the note" in left
    assert (readme.read_text(), note.read_text()) == before
    unmerged = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert unmerged.stdout.split() == ["README.md", "okf/note.md"]


@pytest.mark.parametrize("style", ["diff3", "zdiff3"])
def test_okf_resolver_takes_our_side_under_diff3_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, style: str
) -> None:
    """Review (PR 852): diff3 hunks kept base lines as ours, failing every note."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
        style=style,
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    meta = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])
    assert [entry["by"] for entry in meta["verified"]] == [
        "claude/ours",
        "claude/theirs",
        "claude/older",
    ]


def test_okf_resolver_never_folds_a_failed_attestation_into_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR 852): their failed mapping was chained under our `status: pass`."""
    first = _single("claude/first", "First.", "Read first.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _single(
                "claude/ours",
                "Ours. Earlier: First.",
                "Read ours. Earlier: Read first.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Theirs. Earlier: First.",
                "Read theirs. Earlier: Read first.",
            ).replace("status: pass", "status: fail"),
            timestamp="2026-10-11T00:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_orders_timestamps_by_instant_across_offsets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR 852): `+10:00` digits outranked a later `Z` instant."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T00:00:00Z") + shared,
            timestamp="2026-10-12T10:00:00+10:00",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    assert yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["timestamp"] == (
        "2026-10-12T05:00:00Z"
    )


def test_okf_resolver_resolves_a_note_with_a_space_in_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR 852): the conflicted path list was split on spaces."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
        name="worker loop.md",
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0


def test_okf_resolver_refuses_sides_that_disagree_on_the_attestation_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review (PR 852): a list on one side and a mapping on the other had no test."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _single("claude/theirs", "Theirs.", "Read theirs."),
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before
    assert "disagree on the shape of `verified:`" in capsys.readouterr().err


def test_okf_resolver_keeps_a_structured_field_in_a_mapping_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR 852): a nested extension field was written as invalid YAML."""

    def side(by: str, words: str) -> str:
        """One side's mapping, carrying a nested `source:` the schema allows."""
        return _single(
            by, f"{words} Earlier: First.", f"Read {by}. Earlier: Read first."
        )

    nested = '  source:\n    kind: "test"\n'
    note = _conflicted_note(
        tmp_path,
        _note(
            _single("claude/first", "First.", "Read first.") + nested,
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(side("claude/ours", "Ours.") + nested, timestamp="2026-10-11T00:00:00Z"),
        _note(
            side("claude/theirs", "Theirs.") + nested, timestamp="2026-10-11T00:00:00Z"
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert verified["source"] == {"kind": "test"}
    assert verified["details"] == "Ours. Earlier: Theirs. Earlier: First."


def test_okf_resolver_keeps_non_ascii_attestation_text_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (PR 852): merged mappings escaped `—` as `\\u2014`."""
    first = _single("claude/first", "First — read.", "Read first → done.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _single(
                "claude/ours",
                "Ours. Earlier: First — read.",
                "Read ours. Earlier: Read first → done.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Theirs. Earlier: First — read.",
                "Read theirs. Earlier: Read first → done.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    assert '"Ours. Earlier: Theirs. Earlier: First — read."' in note.read_text()
    assert "\\u" not in note.read_text()


def test_okf_resolver_refuses_a_side_that_rewrote_the_shared_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A side that edited the shared "Earlier:" history is left for a person."""
    first = _single("claude/first", "First.", "Read first.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _single(
                "claude/ours",
                "Ours. Earlier: First.",
                "Read ours. Earlier: Read first.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Theirs. Earlier: Rewritten.",
                "Read theirs. Earlier: Read first.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before
    assert "rewrote the attestation history" in capsys.readouterr().err


def test_okf_resolver_merges_a_mapping_field_only_theirs_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extension field only theirs changed in a mapping attestation is kept."""

    def side(by: str, words: str, kind: str) -> str:
        """One side's mapping with its own `source:` kind."""
        return (
            _single(by, f"{words} Earlier: First.", f"Read {by}. Earlier: Read first.")
            + f'  source:\n    kind: "{kind}"\n'
        )

    note = _conflicted_note(
        tmp_path,
        _note(
            _single("claude/first", "First.", "Read first.")
            + '  source:\n    kind: "a"\n',
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(side("claude/ours", "Ours.", "a"), timestamp="2026-10-11T00:00:00Z"),
        _note(side("claude/theirs", "Theirs.", "b"), timestamp="2026-10-11T00:00:00Z"),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert verified["source"] == {"kind": "b"}


def _as_entry(single: str) -> str:
    """A one-mapping `verified:` block rewritten as one list entry, as a PR that
    prepends a list entry above a note's old record leaves it."""
    return "  - " + single[2:].replace("\n  ", "\n    ")


def test_okf_resolver_merges_a_record_one_side_turned_into_a_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ours puts a list entry above the old record; theirs chains onto that record."""
    first = _single("claude/first", "First.", "Read first.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + _as_entry(first),
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Theirs. Earlier: First.",
                "Read theirs. Earlier: Read first.",
            ),
            timestamp="2026-10-12T04:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert [entry["by"] for entry in verified] == ["claude/ours", "claude/theirs"]
    assert verified[1]["details"] == "Theirs. Earlier: First."


def test_okf_resolver_merges_a_record_theirs_turned_into_a_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same changeover with the sides swapped keeps both new records."""
    first = _single("claude/first", "First.", "Read first.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _single(
                "claude/ours",
                "Ours. Earlier: First.",
                "Read ours. Earlier: Read first.",
            ),
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + _as_entry(first),
            timestamp="2026-10-12T04:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert [entry["by"] for entry in verified] == ["claude/theirs", "claude/ours"]
    assert verified[1]["details"] == "Ours. Earlier: First."


def test_okf_resolver_refuses_a_changeover_that_edited_the_old_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list side whose copy of the old record differs from the base is left alone."""
    first = _single("claude/first", "First.", "Read first.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z")
            + _as_entry(first.replace("First.", "Edited.")),
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Theirs. Earlier: First.",
                "Read theirs. Earlier: Read first.",
            ),
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_refuses_a_timestamp_with_no_utc_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A timestamp with no offset cannot be ordered; the note is left for a person."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before
    assert "names no UTC offset" in capsys.readouterr().err


def test_okf_resolver_keeps_a_null_extension_field_in_a_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extension field theirs added as `null` survives the mapping merge."""

    def side(by: str, words: str) -> str:
        """One side's mapping ahead of the shared record."""
        return _single(
            by, f"{words} Earlier: First.", f"Read {by}. Earlier: Read first."
        )

    note = _conflicted_note(
        tmp_path,
        _note(
            _single("claude/first", "First.", "Read first."),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(side("claude/ours", "Ours."), timestamp="2026-10-11T00:00:00Z"),
        _note(
            side("claude/theirs", "Theirs.") + "  ticket: null\n",
            timestamp="2026-10-11T00:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert "ticket" in verified and verified["ticket"] is None


def test_okf_resolver_keeps_their_whole_record_when_ours_left_it_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only theirs re-attested (ours bumped the timestamp): their `by` and `at` win."""
    first = _single("claude/first", "First.", "Read first.")
    theirs = _single(
        "claude/theirs", "Theirs. Earlier: First.", "Read theirs. Earlier: Read first."
    ).replace('at: "2026-10-12T00:00:00Z"', 'at: "2026-10-12T04:00:00Z"')
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(first, timestamp="2026-10-12T05:00:00Z"),
        _note(theirs, timestamp="2026-10-12T04:00:00Z"),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0

    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert (verified["by"], verified["at"]) == ("claude/theirs", "2026-10-12T04:00:00Z")
    assert verified["details"] == "Theirs. Earlier: First."


def test_okf_resolver_stages_only_the_note_it_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note whose name is a glob stages itself, never other notes it would match."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
        name="*.md",
    )
    other = tmp_path / "okf" / "other.md"
    other.write_text("A local edit nobody asked to stage.\n")

    assert _run_resolver(tmp_path, monkeypatch) == 0

    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "okf/other.md" not in staged.stdout.split()


def test_okf_resolver_refuses_a_null_field_its_hunk_would_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A field theirs added as `null` inside the conflict is not mistaken for absent."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ).replace(
            'timestamp: "2026-10-12T04:00:00Z"\n',
            'timestamp: "2026-10-12T04:00:00Z"\nreviewed: null\n',
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_chains_a_method_only_one_side_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `method` only ours added to a base without one gains no empty segment."""

    def record(by: str, details: str, method: str | None) -> str:
        """A mapping, with `method` left out when None."""
        lines = _single(by, details, method or "-")
        return lines if method else lines.replace('  method: "-"\n', "")

    note = _conflicted_note(
        tmp_path,
        _note(record("claude/first", "First.", None), timestamp="2026-10-11T00:00:00Z"),
        _note(
            record("claude/ours", "Ours. Earlier: First.", "Read ours."),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            record("claude/theirs", "Theirs. Earlier: First.", None),
            timestamp="2026-10-11T00:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert verified["method"] == "Read ours."


def test_okf_resolver_refuses_both_sides_turning_a_list_into_one_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list base both sides replaced with a mapping would lose its history."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _single("claude/ours", "Ours.", "Read ours."),
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _single("claude/theirs", "Theirs.", "Read theirs."),
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_refuses_a_timestamp_one_side_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ours deleted `timestamp:` while theirs bumped it: a person decides."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ).replace('timestamp: "2026-10-12T05:00:00Z"\n', ""),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_refuses_a_field_only_theirs_changed_inside_the_hunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their title edit beside the conflicting timestamp is never dropped for ours."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ).replace('title: "Worker loop"', 'title: "Worker loop (theirs)"'),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before
    unmerged = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert unmerged.stdout.split() == ["okf/note.md"]


def test_okf_resolver_refuses_a_timestamp_theirs_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Theirs deleted `timestamp:` while ours bumped it: a person decides."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ).replace('timestamp: "2026-10-12T04:00:00Z"\n', ""),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_refuses_a_side_that_removed_a_shared_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ours dropped the entry both started from: its history is a person's call."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z"),
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z") + shared,
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_refuses_a_side_that_edited_a_shared_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Theirs corrected the entry both started from: never kept twice."""
    shared = _entry("claude/older", "2026-10-11T00:00:00Z")
    note = _conflicted_note(
        tmp_path,
        _note(shared, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _entry("claude/ours", "2026-10-12T05:00:00Z") + shared,
            timestamp="2026-10-12T05:00:00Z",
        ),
        _note(
            _entry("claude/theirs", "2026-10-12T04:00:00Z")
            + shared.replace("Attestation only", "Corrected"),
            timestamp="2026-10-12T04:00:00Z",
        ),
    )
    before = note.read_text()

    assert _run_resolver(tmp_path, monkeypatch) == 1
    assert note.read_text() == before


def test_okf_resolver_reads_a_missing_status_as_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-attested mapping that leaves out `status` matches one that writes pass."""
    first = _single("claude/first", "First.", "Read first.")
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(
            _single(
                "claude/ours",
                "Ours. Earlier: First.",
                "Read ours. Earlier: Read first.",
            ),
            timestamp="2026-10-11T00:00:00Z",
        ),
        _note(
            _single(
                "claude/theirs",
                "Theirs. Earlier: First.",
                "Read theirs. Earlier: Read first.",
            ).replace("  status: pass\n", ""),
            timestamp="2026-10-11T00:00:00Z",
        ),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert verified["details"] == "Ours. Earlier: Theirs. Earlier: First."


def test_okf_resolver_reads_a_null_method_as_an_unchanged_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ours only wrote `method: null` where the base had none: theirs' record stands."""
    first = _single("claude/first", "First.", "-").replace('  method: "-"\n', "")
    theirs = _single(
        "claude/theirs", "Theirs. Earlier: First.", "Read theirs."
    ).replace('at: "2026-10-12T00:00:00Z"', 'at: "2026-10-12T04:00:00Z"')
    note = _conflicted_note(
        tmp_path,
        _note(first, timestamp="2026-10-11T00:00:00Z"),
        _note(first + "  method: null\n", timestamp="2026-10-12T05:00:00Z"),
        _note(theirs, timestamp="2026-10-12T04:00:00Z"),
    )

    assert _run_resolver(tmp_path, monkeypatch) == 0
    verified = yaml.safe_load(note.read_text().split("\n---\n")[0][4:])["verified"]
    assert (verified["by"], verified["at"]) == ("claude/theirs", "2026-10-12T04:00:00Z")


def _codex_events() -> list[dict]:
    """Native event shapes observed from codex-cli 0.162.1 exec review --json."""
    return [
        {"type": "thread.started", "thread_id": "native-review-thread"},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {
                "id": "item_0",
                "type": "command_execution",
                "status": "failed",
                "exit_code": 1,
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "agent_message",
                "text": "Review comment: [P2] Restore the empty-input guard.",
            },
        },
        {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}},
    ]


def _write_codex_receipt(
    path: Path, head: str, base: str, events: list[dict] | None = None
) -> dict:
    """Write native-event fixtures and their matching invocation metadata."""
    import hashlib

    module = _load_review_receipt()
    transcript = path.with_suffix(".codex.jsonl")
    raw = (
        "\n".join(
            json.dumps(event)
            for event in (events if events is not None else _codex_events())
        )
        + "\n"
    )
    transcript.write_text(raw)
    model, effort = "gpt-6.1-sol", "high"
    data = {
        "format": "codex-exec-review-v1",
        "head_sha": head,
        "base_sha": base,
        "model": model,
        "reasoning_effort": effort,
        "command": module._codex_command(base, model, effort),
        "exit_code": 0,
        "events_file": transcript.name,
        "events_sha256": hashlib.sha256(raw.encode()).hexdigest(),
    }
    path.write_text(json.dumps(data))
    return data


def test_codex_receipt_accepts_native_completed_review_and_followup_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine CLI-shaped completion counts despite findings or a failed tool call."""
    base, head = _two_commit_repo(tmp_path)
    review = tmp_path / ".review"
    review.mkdir()
    receipt = review / f"{head}.codex.json"
    _write_codex_receipt(receipt, head, base)
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()
    assert module.reviewed_head(receipt, base) == (head, "")
    (tmp_path / "branch").write_text("review finding fixed")
    subprocess.run(["git", "add", "branch"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@e.com",
            "-c",
            "user.name=T",
            "commit",
            "-qm",
            "fix",
        ],
        check=True,
    )
    pushed = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert module.refusal(review, pushed, base) is None


@pytest.mark.parametrize(
    "events",
    [
        _codex_events()[:-1],
        [
            *_codex_events()[:-1],
            {"type": "turn.failed", "error": {"message": "interrupted"}},
        ],
        [*_codex_events(), {"type": "turn.started"}],
        [
            event
            for event in _codex_events()
            if event.get("item", {}).get("type") != "agent_message"
        ],
        [{"type": "thread.started", "thread_id": "another-thread"}, *_codex_events()],
    ],
    ids=[
        "truncated",
        "failed",
        "unfinished-followup",
        "no-review-message",
        "mixed-threads",
    ],
)
def test_codex_receipt_refuses_incomplete_native_reviews(
    tmp_path: Path, events: list[dict]
) -> None:
    """Terminal CLI completion and the session's own review message are required."""
    path = tmp_path / "receipt.codex.json"
    _write_codex_receipt(path, HEAD, BASE, events)
    assert "did not complete" in _load_review_receipt().reviewed_head(path, BASE)[1]


@pytest.mark.parametrize(
    "patch, reason",
    [
        ({"exit_code": 1}, "run failed"),
        ({"base_sha": "c" * 40}, "is not the merge base"),
        ({"head_sha": BASE}, "reviews no change"),
        ({"head_sha": HEAD[:9]}, "no full reviewed commit"),
        (
            {"command": ["codex", "exec", "summarize changes"]},
            "does not record a Codex review",
        ),
        ({"model": "another-model"}, "does not record a Codex review"),
        ({"instructions": ""}, "does not record a Codex review"),
        ({"events_file": "../elsewhere.codex.jsonl"}, "beside its receipt"),
        ({"events_sha256": "0" * 64}, "hash does not match"),
    ],
    ids=[
        "failed-process",
        "wrong-base",
        "empty-change",
        "short-head",
        "other-command",
        "model-mismatch",
        "empty-instructions",
        "foreign-transcript",
        "tampered-stream",
    ],
)
def test_codex_receipt_refuses_unbound_or_failed_invocations(
    tmp_path: Path, patch: dict, reason: str
) -> None:
    """Completion alone cannot substitute for the review command and retained bytes."""
    path = tmp_path / "receipt.codex.json"
    data = _write_codex_receipt(path, HEAD, BASE)
    path.write_text(json.dumps(data | patch))
    assert reason in _load_review_receipt().reviewed_head(path, BASE)[1]


@pytest.mark.parametrize(
    "changed",
    [
        "dirty-before",
        "dirty-after",
        "head-moved",
        "process-failed",
        "truncated",
        "success",
    ],
)
@pytest.mark.parametrize(
    "instructions",
    [
        'Read the toolkit "code-reviewer" instructions.\nDo not delegate.',
        "Review Unicode 🔍",
    ],
)
def test_codex_review_runner_issues_receipts_only_for_completed_stable_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str, instructions: str
) -> None:
    """The runner records explicit model settings and refuses dirty or failed runs."""
    base, head = _two_commit_repo(tmp_path)
    (tmp_path / ".git/info/exclude").write_text(".review/\n")
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", base],
        cwd=tmp_path,
        check=True,
    )
    monkeypatch.chdir(tmp_path)
    module = _load_review_receipt()
    commands = []
    real_run = subprocess.run

    def run(command, **kwargs):
        """Stub only the external Codex process, leaving commit checks as real Git."""
        if command[0] != "codex":
            return real_run(command, **kwargs)
        commands.append(command)
        if changed == "dirty-after":
            (tmp_path / "branch").write_text("changed while reviewing")
        if changed == "head-moved":
            real_run(
                [
                    "git",
                    "-c",
                    "user.email=t@e.com",
                    "-c",
                    "user.name=T",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "moved",
                ],
                check=True,
            )
        events = _codex_events()[:-1] if changed == "truncated" else _codex_events()
        kwargs["stdout"].write(
            ("\n".join(json.dumps(event) for event in events) + "\n").encode()
        )
        return subprocess.CompletedProcess(
            command, 1 if changed == "process-failed" else 0
        )

    monkeypatch.setattr(module.subprocess, "run", run)
    if changed == "dirty-before":
        (tmp_path / "branch").write_text("uncommitted")
    result = module.run_codex_review(
        ["--model", "gpt-6-luna", "--effort", "xhigh", "--instructions", instructions]
    )
    receipts = list((tmp_path / ".review").glob("*.json"))
    assert (result == 0) == (changed == "success")
    assert bool(receipts) == (changed == "success")
    if changed == "success":
        assert module.reviewed_head(receipts[0], base) == (head, "")
        assert commands == [
            module._codex_command(base, "gpt-6-luna", "xhigh", instructions)
        ]
        if instructions:
            import tomllib

            assert (
                tomllib.loads(commands[0][-1])["developer_instructions"] == instructions
            )
            receipt_data = json.loads(receipts[0].read_text())
            receipt_data["instructions"] = "different instructions"
            receipts[0].write_text(json.dumps(receipt_data))
            assert module.reviewed_head(receipts[0], base)[0] is None
            del receipt_data["instructions"]
            receipts[0].write_text(json.dumps(receipt_data))
            assert module.reviewed_head(receipts[0], base)[0] is None
    elif changed == "dirty-before":
        assert commands == []


@pytest.mark.parametrize(
    "arguments", [[], ["--instructions", ""], ["--instructions", "  "]]
)
def test_codex_review_runner_requires_instructions(monkeypatch, arguments):
    """New runs reject missing or blank instructions before touching Git or Codex."""
    module = _load_review_receipt()

    def unexpected_git(*args):
        """Fail if an invalid review request reaches repository inspection."""
        raise AssertionError("Git must not run before validating instructions")

    monkeypatch.setattr(module, "_git_output", unexpected_git)
    assert module.run_codex_review(arguments) == 1


def test_a_web_dev_server_refuses_a_port_another_server_already_holds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """2026-10-20/21: a second server on [::1]:3000 beside the root's 127.0.0.1:3000
    started silently, and open tabs reloaded each time their HMR socket switched."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=1)
    other = {4242: (4242, "node pid 4242 on [::1]:3000")}

    code = web_dev.serve(
        command,
        tmp_path,
        head=lambda _cwd: "aaa",
        port=3000,
        listeners=lambda _p: other,
    )

    assert code == 1
    assert not log.exists()
    assert (
        "port 3000 is already served by node pid 4242 on [::1]:3000"
        in capsys.readouterr().out
    )


def test_a_web_dev_server_warns_once_when_another_server_takes_its_port(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that arrives after ours cannot be refused, so the log names it once."""
    web_dev = _load_web_dev()
    command, log = _dev_server(tmp_path, exit_on_start=2)
    heads = iter(["aaa", "aaa", "aaa", "bbb"])
    other = {4242: (4242, "node pid 4242 on [::1]:3000")}
    calls = iter([{}, other, other, {}])

    code = web_dev.serve(
        command,
        tmp_path,
        head=lambda _cwd: next(heads, "bbb"),
        sleep=lambda _s: _started(log, 1),
        port=3000,
        listeners=lambda _p: next(calls, {}),
    )

    assert code == 0
    out = capsys.readouterr().out
    assert out.count("node pid 4242 on [::1]:3000 also serves port 3000") == 1


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof on PATH")
@pytest.mark.parametrize("family,address", [("v4", "127.0.0.1"), ("v6", "::1")])
def test_port_listeners_finds_a_listener_on_either_loopback_family(
    family: str, address: str
) -> None:
    """The collision spans address families, so the check must see both."""
    import socket

    web_dev = _load_web_dev()
    kind = socket.AF_INET if family == "v4" else socket.AF_INET6
    with socket.socket(kind, socket.SOCK_STREAM) as listener:
        listener.bind((address, 0))
        listener.listen()
        port = listener.getsockname()[1]
        found = web_dev.port_listeners(port)

    group, label = found[os.getpid()]
    assert group == os.getpgrp()
    assert label.endswith(f":{port}")


def test_port_listeners_finds_none_where_lsof_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A machine without lsof must still start its server (PR 1168 review)."""
    web_dev = _load_web_dev()

    def missing(*_args: object, **_kwargs: object) -> None:
        """Stand in for subprocess.run on a machine with no lsof."""
        raise FileNotFoundError("lsof")

    monkeypatch.setattr(web_dev.subprocess, "run", missing)
    assert web_dev.port_listeners(3000) == {}


def _load_probe_cli_self_update():
    """Import `scripts/probe_cli_self_update.py`, a script outside any package."""
    path = Path(__file__).parents[2] / "scripts" / "probe_cli_self_update.py"
    spec = importlib.util.spec_from_file_location("ge_test_probe_cli_update", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("run", "code"), [("false", 3), ("true", 0)])
def test_a_self_update_probe_whose_run_fails_reports_nothing_tested(
    tmp_path: Path, run: str, code: int
) -> None:
    """A run that exits non-zero never reached the updater, so the probe must not call
    the binary unchanged; a run that succeeds still reports it unchanged."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "fakecli"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    # Hosts without GNU coreutils: pass on the run's status, as GNU timeout does
    # for a run that ends before its limit.
    shim = bin_dir / "timeout"
    shim.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    shim.chmod(0o755)
    script = _load_probe_cli_self_update().container_script(
        install=":", binary="fakecli", run=run, env=[], seconds=1
    )

    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == code, result.stdout + result.stderr


def _agent_receipt(path: Path, **changes: object) -> Path:
    """An alert-triage actor's subagent review, as `finish review` writes it."""
    data = {
        "format": "agent-review-v1",
        "model": "claude-sonnet-5-5",
        "head_sha": HEAD,
        "base_sha": BASE,
        "status": "complete",
        "findings": [],
        **changes,
    }
    path.write_text(json.dumps(data))
    return path


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "anthropic/claude-sonnet-5-5"])
def test_review_receipt_accepts_an_actors_subagent_review(
    tmp_path: Path, model: str
) -> None:
    """An alert-triage actor reviews through a Sonnet 5.5 subagent, as a session's
    delegated agent does; it counts under the gateway's id too (PR 1773)."""
    receipt = _agent_receipt(tmp_path / "receipt.json", model=model)

    assert _load_review_receipt().reviewed_head(receipt, BASE) == (HEAD, "")


@pytest.mark.parametrize(
    ("changes", "refused"),
    [
        ({"model": "claude-haiku-5-5"}, "did not run on"),
        ({"head_sha": "abc123"}, "full reviewed commit"),
        ({"head_sha": BASE}, "no change"),
        ({"status": "partial"}, "did not complete"),
    ],
    ids=["haiku", "short-sha", "no-change", "incomplete"],
)
def test_review_receipt_refuses_an_actor_review_it_cannot_count(
    tmp_path: Path, changes: dict[str, object], refused: str
) -> None:
    """The subagent receipt keeps rule 6's bar: Sonnet or Opus 5.5, a whole commit with
    a change, and a finished review."""
    receipt = _agent_receipt(tmp_path / "receipt.json", **changes)

    head, why = _load_review_receipt().reviewed_head(receipt, BASE)

    assert head is None and refused in why
