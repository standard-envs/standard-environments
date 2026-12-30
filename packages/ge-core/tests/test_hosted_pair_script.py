"""Tests for scripts/test_hosted_pair.py and the public pre-push .hosted handoff."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from hosted_image_test_support import _git

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER = REPO_ROOT / "scripts" / "test_hosted_pair.py"
PUBLIC_HOOK = REPO_ROOT / ".githooks" / "pre-push"
ZERO_SHA = "0" * 40


def _load_runner() -> Any:
    """Import scripts/test_hosted_pair.py as a module."""
    spec = importlib.util.spec_from_file_location("test_hosted_pair_mod", RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _init_repo(repo: Path, files: dict[str, str]) -> str:
    """Create a minimal git repo with one initial commit."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD").strip()


def _write_recording_uv(
    bin_dir: Path,
    log: Path,
    *,
    read_path: str | None = None,
    read_core_path: str | None = None,
    fail_on: str = "",
) -> None:
    """Install a stub uv binary recording argv, cwd, and core/git env vars."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    uv_path = bin_dir / "uv"
    read_expr = (
        f"Path({read_path!r}).read_text() if Path({read_path!r}).exists() else None"
        if read_path
        else "None"
    )
    read_core_expr = (
        f"(Path(os.environ['SE_CORE_DIR']) / {read_core_path!r}).read_text() "
        f"if os.environ.get('SE_CORE_DIR') and "
        f"(Path(os.environ['SE_CORE_DIR']) / {read_core_path!r}).exists() else None"
        if read_core_path
        else "None"
    )
    uv_path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({\n"
        "        'argv': sys.argv[1:],\n"
        "        'cwd': os.getcwd(),\n"
        "        'mypypath': os.environ.get('MYPYPATH'),\n"
        "        'se_core_dir': os.environ.get('SE_CORE_DIR'),\n"
        "        'uv_project_env': os.environ.get('UV_PROJECT_ENVIRONMENT'),\n"
        "        'git_dir': os.environ.get('GIT_DIR'),\n"
        f"        'content': {read_expr},\n"
        f"        'core_content': {read_core_expr},\n"
        "    }) + '\\n')\n"
        f"if {fail_on!r} and {fail_on!r} in sys.argv[1:]:\n"
        "    raise SystemExit(1)\n",
        encoding="utf-8",
    )
    uv_path.chmod(uv_path.stat().st_mode | stat.S_IXUSR)


def _runner_env(bin_dir: Path, extra: dict[str, str]) -> dict[str, str]:
    """Build a clean environment with stubbed uv first in PATH."""
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        **extra,
    }


def test_private_side_runs_full_suite_and_snapshots_non_head(tmp_path: Path) -> None:
    """Private push matches H/.githooks/pre-push contract, strips git env, snapshots
    non-HEAD commits, skips deletions, and propagates check failures."""
    core = tmp_path / "core"
    hosted = core / ".hosted"
    _init_repo(core, {"packages/ge-core/pyproject.toml": "[project]\nname='ge-core'\n"})
    base_sha = _init_repo(hosted, {"ge_hosted/__init__.py": "v = 1\n"})
    _git(hosted, "checkout", "-b", "feature")
    (hosted / "ge_hosted" / "only_feature.py").write_text("x = 2\n", encoding="utf-8")
    _git(hosted, "add", ".")
    _git(hosted, "commit", "-m", "feature")
    feature_sha = _git(hosted, "rev-parse", "HEAD").strip()
    _git(hosted, "checkout", "main")

    # 1. Deletion-only push skips everything.
    log_del = tmp_path / "del.jsonl"
    bin_del = tmp_path / "bin_del"
    _write_recording_uv(bin_del, log_del)
    res_del = subprocess.run(
        [sys.executable, str(RUNNER), "origin", "https://example.invalid/h.git"],
        cwd=hosted,
        input=f"(delete) {ZERO_SHA} refs/heads/old {base_sha}\n",
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_del,
            {
                "SE_CORE_DIR": str(core),
                "SE_HOSTED_DIR": str(hosted),
                "GIT_DIR": str(tmp_path / "fake-git-dir"),
            },
        ),
        check=False,
    )
    assert res_del.returncode == 0, res_del.stderr
    assert not log_del.exists()

    # 2. Pushing non-HEAD branch snapshots feature_sha and runs ruff, mypy, pytest.
    log_feat = tmp_path / "feat.jsonl"
    bin_feat = tmp_path / "bin_feat"
    _write_recording_uv(bin_feat, log_feat, read_path="ge_hosted/only_feature.py")
    res_feat = subprocess.run(
        [sys.executable, str(RUNNER), "origin", "https://example.invalid/h.git"],
        cwd=hosted,
        input=f"refs/heads/feature {feature_sha} refs/heads/feature {base_sha}\n",
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_feat,
            {
                "SE_CORE_DIR": str(core),
                "SE_HOSTED_DIR": str(hosted),
                "GIT_DIR": str(tmp_path / "fake-git-dir"),
            },
        ),
        check=False,
    )
    assert res_feat.returncode == 0, res_feat.stderr
    calls = [json.loads(line) for line in log_feat.read_text().splitlines()]
    assert [c["argv"] for c in calls] == [
        ["run", "--project", str(hosted.resolve()), "ruff", "check", "."],
        ["run", "--project", str(core.resolve()), "--frozen", "mypy"],
        ["run", "--project", str(core.resolve()), "--frozen", "pytest"],
    ]
    assert all(c["cwd"] != str(hosted.resolve()) for c in calls)
    assert all(c["content"] == "x = 2\n" for c in calls)
    assert all(c["se_core_dir"] == str(core.resolve()) for c in calls)
    assert all(c["git_dir"] is None for c in calls)
    expected_mypypath = ":".join(
        str(core.resolve() / rel)
        for rel in (
            "packages/ge-cli-core/src",
            "packages/ge-cloud-run-identity/src",
            "packages/ge-core/src",
            "services/api/src",
            "services/worker/src",
        )
    )
    assert calls[1]["mypypath"] == expected_mypypath

    # 3. A failing check stops the push non-zero.
    log_fail = tmp_path / "fail.jsonl"
    bin_fail = tmp_path / "bin_fail"
    _write_recording_uv(bin_fail, log_fail, fail_on="mypy")
    res_fail = subprocess.run(
        [sys.executable, str(RUNNER), "origin", "https://example.invalid/h.git"],
        cwd=hosted,
        input=f"refs/heads/main {base_sha} refs/heads/main {ZERO_SHA}\n",
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_fail, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res_fail.returncode == 1


def test_public_side_skips_when_hosted_absent_or_unrelated_and_runs_when_coupled(
    tmp_path: Path,
) -> None:
    """Public side skips cleanly when .hosted is absent or only unrelated paths
    changed, and runs the full private suite when a hosted-coupled path changed."""
    core = tmp_path / "core"
    core_sha = _init_repo(
        core,
        {
            ".gitignore": ".hosted/\n",
            "packages/ge-core/pyproject.toml": "[project]\nname='ge-core'\n",
        },
    )
    hosted = core / ".hosted"
    paths_coupled = tmp_path / "coupled.json"
    paths_coupled.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [
                    {"sha": core_sha, "paths": ["services/api/src/ge_api/serve.py"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    paths_unrelated = tmp_path / "unrelated.json"
    paths_unrelated.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [{"sha": core_sha, "paths": ["okf/README.md", "cli/x.py"]}],
            }
        ),
        encoding="utf-8",
    )

    # 1. Absent .hosted skips cleanly with zero uv invocations.
    log = tmp_path / "uv.jsonl"
    bin_dir = tmp_path / "bin"
    _write_recording_uv(bin_dir, log)
    res_absent = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--side",
            "public",
            "--paths-file",
            str(paths_coupled),
        ],
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_dir, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res_absent.returncode == 0, res_absent.stderr
    assert "skipping" in res_absent.stdout.lower()
    assert not log.exists()

    # 2. Present .hosted + unrelated public paths skips cleanly.
    _init_repo(hosted, {"ge_hosted/__init__.py": "v = 1\n"})
    res_unrel = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--side",
            "public",
            "--paths-file",
            str(paths_unrelated),
        ],
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_dir, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res_unrel.returncode == 0, res_unrel.stderr
    assert "skipping" in res_unrel.stdout.lower()
    assert not log.exists()

    # 3. Present .hosted + coupled public path runs full private ruff + mypy + pytest.
    res_coupled = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--side",
            "public",
            "--paths-file",
            str(paths_coupled),
        ],
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_dir, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res_coupled.returncode == 0, res_coupled.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [c["argv"] for c in calls] == [
        ["run", "--project", str(hosted.resolve()), "ruff", "check", "."],
        ["run", "--project", str(core.resolve()), "--frozen", "mypy"],
        ["run", "--project", str(core.resolve()), "--frozen", "pytest"],
    ]
    assert all(c["cwd"] == str(hosted.resolve()) for c in calls)


def test_public_pre_push_hook_preserves_manifest_after_run_gate_unlinks_it(
    tmp_path: Path,
) -> None:
    """Hook hands off intact changed-paths manifest even after --run-gate unlinks it."""
    core = tmp_path / "core"
    core_sha = _init_repo(core, {"services/api/src/ge_api/main.py": "x = 1\n"})
    hosted = core / ".hosted"
    _init_repo(hosted, {"pyproject.toml": "[project]\nname='hosted'\n"})

    hook_copy = core / ".githooks" / "pre-push"
    hook_copy.parent.mkdir(parents=True, exist_ok=True)
    hook_copy.write_text(PUBLIC_HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    hook_copy.chmod(0o755)

    scripts_dir = core / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "test_hosted_pair.py").write_text(
        RUNNER.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (scripts_dir / "suite_lock.py").write_text(
        "import os, sys\n"
        "idx = sys.argv.index('--') + 1\n"
        "os.execv(sys.argv[idx], sys.argv[idx:])\n",
        encoding="utf-8",
    )
    (scripts_dir / "run_touched_tests.py").write_text(
        "import contextlib, json, os, sys\n"
        "from pathlib import Path\n"
        "@contextlib.contextmanager\n"
        "def _working_directory(path):\n"
        "    prev = Path.cwd()\n"
        "    os.chdir(path)\n"
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        "        os.chdir(prev)\n"
        "@contextlib.contextmanager\n"
        "def _pushed_tree(_sha):\n"
        "    yield Path.cwd()\n"
        "def bound_environment(tree):\n"
        "    return {'UV_PROJECT_ENVIRONMENT': str(tree.resolve() / '.venv')}\n"
        "if __name__ == '__main__':\n"
        "    args = sys.argv[1:]\n"
        "    if args[0] == '--collect':\n"
        "        Path(args[3]).write_text(json.dumps({'version': 2, 'groups': [\n"
        f"            {{'sha': {core_sha!r},\n"
        "             'paths': ['services/api/src/ge_api/main.py']}]\n"
        "        }), encoding='utf-8')\n"
        "        raise SystemExit(0)\n"
        "    if args[0] == '--has-paths':\n"
        "        raise SystemExit(0)\n"
        "    if args[0] == '--run-gate':\n"
        "        Path(args[1]).unlink(missing_ok=True)\n"
        "        raise SystemExit(0)\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    log = tmp_path / "uv.jsonl"
    _write_recording_uv(bin_dir, log)

    res = subprocess.run(
        ["sh", str(hook_copy), "origin", "https://example.invalid/repo.git"],
        input=f"refs/heads/feat {core_sha} refs/heads/feat {core_sha}\n",
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(bin_dir, {"GE_PRE_PUSH_PYTHON": sys.executable}),
        check=False,
    )
    assert res.returncode == 0, res.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [c["argv"] for c in calls] == [
        ["run", "--project", str(hosted.resolve()), "ruff", "check", "."],
        ["run", "--project", str(core.resolve()), "--frozen", "mypy"],
        ["run", "--project", str(core.resolve()), "--frozen", "pytest"],
    ]


def test_public_side_treats_hosted_image_plugins_as_hosted_coupled(
    tmp_path: Path,
) -> None:
    """Changing scripts/hosted_image_plugins.py alone triggers the private suite."""
    core = tmp_path / "core"
    core_sha = _init_repo(
        core, {".gitignore": ".hosted/\n", "scripts/hosted_image_plugins.py": "x = 1\n"}
    )
    hosted = core / ".hosted"
    _init_repo(hosted, {"pyproject.toml": "[project]\nname='hosted'\n"})

    paths_file = tmp_path / "paths.json"
    paths_file.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [
                    {"sha": core_sha, "paths": ["scripts/hosted_image_plugins.py"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    log = tmp_path / "uv.jsonl"
    _write_recording_uv(bin_dir, log)

    res = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--side",
            "public",
            "--paths-file",
            str(paths_file),
        ],
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_dir, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert log.exists(), f"private suite was skipped: {res.stdout}"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [c["argv"] for c in calls] == [
        ["run", "--project", str(hosted.resolve()), "ruff", "check", "."],
        ["run", "--project", str(core.resolve()), "--frozen", "mypy"],
        ["run", "--project", str(core.resolve()), "--frozen", "pytest"],
    ]


def test_public_side_checks_pushed_commit_snapshot_not_dirty_working_tree(
    tmp_path: Path,
) -> None:
    """Public side tests each manifest group's pushed commit, not a dirty/moved tree."""
    core = tmp_path / "core"
    pushed_sha = _init_repo(
        core,
        {
            ".gitignore": ".hosted/\n",
            "services/api/src/ge_api/main.py": "VERSION = 'pushed-v1'\n",
        },
    )
    # Advance HEAD and leave dirty edits so working tree differs from pushed_sha.
    (core / "services/api/src/ge_api/main.py").write_text(
        "VERSION = 'newer-commit-v2'\n", encoding="utf-8"
    )
    _git(core, "add", "services/api/src/ge_api/main.py")
    _git(core, "commit", "-m", "newer")
    (core / "services/api/src/ge_api/main.py").write_text(
        "VERSION = 'uncommitted-v3'\n", encoding="utf-8"
    )

    hosted = core / ".hosted"
    _init_repo(hosted, {"pyproject.toml": "[project]\nname='hosted'\n"})

    paths_file = tmp_path / "paths.json"
    paths_file.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [
                    {"sha": pushed_sha, "paths": ["services/api/src/ge_api/main.py"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    log = tmp_path / "uv.jsonl"
    _write_recording_uv(bin_dir, log, read_core_path="services/api/src/ge_api/main.py")

    res = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--side",
            "public",
            "--paths-file",
            str(paths_file),
        ],
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_dir, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res.returncode == 0, res.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == 3
    assert all(c["se_core_dir"] != str(core.resolve()) for c in calls)
    assert all(c["core_content"] == "VERSION = 'pushed-v1'\n" for c in calls)
    assert calls[0]["uv_project_env"] is None
    assert calls[1]["uv_project_env"] == str(Path(calls[1]["se_core_dir"]) / ".venv")
    assert calls[2]["uv_project_env"] == str(Path(calls[2]["se_core_dir"]) / ".venv")
    assert not Path(calls[0]["se_core_dir"]).exists()


def test_public_side_treats_cloud_run_identity_as_hosted_coupled(
    tmp_path: Path,
) -> None:
    """Changing packages/ge-cloud-run-identity/ triggers the private suite
    with its mypy root."""
    rel_path = "packages/ge-cloud-run-identity/src/ge_cloud_run_identity/__init__.py"
    runner_mod = _load_runner()
    assert runner_mod.is_hosted_coupled(rel_path) is True

    core = tmp_path / "core"
    core_sha = _init_repo(core, {".gitignore": ".hosted/\n", rel_path: "x = 1\n"})
    hosted = core / ".hosted"
    _init_repo(hosted, {"pyproject.toml": "[project]\nname='hosted'\n"})

    paths_file = tmp_path / "paths.json"
    paths_file.write_text(
        json.dumps(
            {
                "version": 2,
                "groups": [{"sha": core_sha, "paths": [rel_path]}],
            }
        ),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    log = tmp_path / "uv.jsonl"
    _write_recording_uv(bin_dir, log)

    res = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--side",
            "public",
            "--paths-file",
            str(paths_file),
        ],
        cwd=core,
        text=True,
        capture_output=True,
        env=_runner_env(
            bin_dir, {"SE_CORE_DIR": str(core), "SE_HOSTED_DIR": str(hosted)}
        ),
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert log.exists(), f"private suite was skipped: {res.stdout}"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [c["argv"] for c in calls] == [
        ["run", "--project", str(hosted.resolve()), "ruff", "check", "."],
        ["run", "--project", str(core.resolve()), "--frozen", "mypy"],
        ["run", "--project", str(core.resolve()), "--frozen", "pytest"],
    ]
    assert f"{calls[1]['se_core_dir']}/packages/ge-cloud-run-identity/src" in calls[1][
        "mypypath"
    ].split(":")


def test_hosted_lint_uses_the_checked_snapshot_and_propagates_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lint error in the pushed hosted tree stops the suite."""
    runner = _load_runner()
    core = tmp_path / "core"
    hosted = tmp_path / "hosted"
    snapshot = tmp_path / "snapshot"
    core.mkdir()
    hosted.mkdir()
    (core / "revision").write_text("pushed", encoding="utf-8")
    (snapshot / "scripts").mkdir(parents=True)
    (snapshot / "scripts/lint_hosted_web.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "assert Path('scripts/lint_hosted_web.py').is_file()\n"
        "revision = Path(os.environ['SE_CORE_DIR']) / 'revision'\n"
        "assert revision.read_text() == 'pushed'\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    _write_recording_uv(bin_dir, tmp_path / "uv.jsonl")
    monkeypatch.setenv("PATH", _runner_env(bin_dir, {})["PATH"])
    assert runner._run_private_suite(snapshot, hosted, core) == 7
