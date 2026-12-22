"""Build image admission and supersession."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from retry_stub_support import write_stub_dir
from test_deploy_workflow_script import (
    ROOT,
    WORKFLOWS,
    _commit,
    _git,
    _load,
    _workflow,
)
from test_deploy_workflow_script import repo as repo


def _gh_command(command: list[str]) -> list[str]:
    """The `gh` command a call runs, without the network retry helper before it."""
    return command[1:] if command[0].endswith("retry_network.sh") else command


def test_only_hosted_build_admission_checks_freshness_and_can_cancel() -> None:
    """Keep a queued Beast build eligible while newer main CI is pending."""
    workflow = _workflow(WORKFLOWS / "build-images.yml")
    pending = workflow["jobs"]["pending"]
    build = workflow["jobs"]["build"]

    assert workflow["permissions"]["actions"] == "read"
    assert pending["permissions"]["actions"] == "write"
    assert pending["runs-on"] == "ubuntu-latest"
    assert pending["if"] == (
        "github.ref == 'refs/heads/main' "
        "&& ((github.actor_id == '130847618' "
        "&& github.event.workflow_run.event == 'push' "
        "&& github.event.workflow_run.conclusion == 'success') "
        "|| (github.event_name == 'workflow_dispatch' "
        "&& (github.actor_id == '130847618' "
        "|| github.actor_id == vars.RELEASE_TRIGGER_ACTOR_ID)))"
    )
    assert build["runs-on"] == ["self-hosted", "beast"]
    assert "permissions" not in build
    assert "environment" not in pending and "environment" not in build

    admit = next(s for s in pending["steps"] if s.get("id") == "admission")
    decision = next(s for s in pending["steps"] if s.get("id") == "check")
    image_push = next(
        s for s in build["steps"] if "Build and push" in s.get("name", "")
    )
    assert "--cancel-older" in admit["run"]
    tested_sha = "${{ github.event.workflow_run.head_sha || github.sha }}"
    assert admit["env"]["HEAD_SHA"] == tested_sha
    assert decision["env"]["HEAD_SHA"] == tested_sha
    assert build["env"]["COMMIT"] == tested_sha
    assert build["steps"][0]["with"]["ref"] == tested_sha
    assert workflow["run-name"] == f"Build images {tested_sha}"
    assert decision["if"] == "steps.admission.outputs.current == 'true'"
    assert all("build-admission" not in step.get("run", "") for step in build["steps"])
    assert build["if"] == (
        "needs.pending.outputs.build == 'true' && github.ref == 'refs/heads/main'"
    )
    assert "if" not in image_push


def _evaluate(expression: str, context: dict[str, str]) -> object:
    """Evaluate a workflow expression over fixed values as GitHub reads it: a name with
    no value is null, and comparing a string with null is false."""
    python = expression.replace("&&", " and ").replace("||", " or ")
    python = re.sub(
        r"\b(?:github|vars|needs)(?:\.\w+)+",
        lambda m: f"ctx.get({m.group(0)!r})",
        python,
    )
    return eval(python, {"__builtins__": {}}, {"ctx": context, "format": str.format})


def _admits(condition: str, context: dict[str, str]) -> bool:
    """Whether a workflow `if` is true over fixed context values."""
    return bool(_evaluate(condition, context))


OWNER, APP, STRANGER = "130847618", "424242", "999"
CI_PUSH = {
    "github.event_name": "workflow_run",
    "github.event.workflow_run.event": "push",
    "github.event.workflow_run.conclusion": "success",
}
DISPATCH = {"github.event_name": "workflow_dispatch"}


@pytest.mark.parametrize(
    ("context", "admitted"),
    [
        ({**CI_PUSH, "github.actor_id": OWNER}, True),
        (
            {
                **CI_PUSH,
                "github.actor_id": OWNER,
                "github.event.workflow_run.event": "workflow_dispatch",
            },
            False,
        ),
        (
            {
                **CI_PUSH,
                "github.actor_id": OWNER,
                "github.event.workflow_run.conclusion": "failure",
            },
            False,
        ),
        ({**CI_PUSH, "github.actor_id": STRANGER}, False),
        (
            {**CI_PUSH, "github.actor_id": APP, "vars.RELEASE_TRIGGER_ACTOR_ID": APP},
            False,
        ),
        ({**DISPATCH, "github.actor_id": OWNER}, True),
        (
            {**DISPATCH, "github.actor_id": APP, "vars.RELEASE_TRIGGER_ACTOR_ID": APP},
            True,
        ),
        ({**DISPATCH, "github.actor_id": APP}, False),
        (
            {
                **DISPATCH,
                "github.actor_id": STRANGER,
                "vars.RELEASE_TRIGGER_ACTOR_ID": APP,
            },
            False,
        ),
        (
            {**DISPATCH, "github.actor_id": OWNER, "github.ref": "refs/heads/other"},
            False,
        ),
    ],
)
def test_build_admits_the_ci_push_or_a_dispatch_by_the_owner_or_the_app(
    context: dict[str, str], admitted: bool
) -> None:
    """A private merge's dispatch builds only when the owner or the release-trigger
    App sends it on main; an unset App id admits nobody but the owner."""
    pending = _workflow(WORKFLOWS / "build-images.yml")["jobs"]["pending"]
    context = {"github.ref": "refs/heads/main", **context}

    assert _admits(pending["if"], context) is admitted


@pytest.mark.parametrize(
    ("built", "ref", "runs"),
    [
        ("true", "refs/heads/main", True),
        ("true", "refs/heads/other", False),
        ("false", "refs/heads/main", False),
    ],
)
def test_build_job_restates_main_so_a_dispatch_from_another_branch_never_builds(
    built: str, ref: str, runs: bool
) -> None:
    """The build job runs only when pending says build and the run is on main, so
    its checkout never reads a branch a dispatcher chose."""
    build = _workflow(WORKFLOWS / "build-images.yml")["jobs"]["build"]
    context = {"needs.pending.outputs.build": built, "github.ref": ref}

    assert _admits(build["if"], context) is runs


MAIN, OTHER = "refs/heads/main", "refs/heads/other"
SHARED = "build-images-dispatch"


@pytest.mark.parametrize(
    ("context", "group"),
    [
        ({"github.event_name": "workflow_dispatch", "github.actor_id": OWNER}, SHARED),
        (
            {
                "github.event_name": "workflow_dispatch",
                "github.actor_id": APP,
                "vars.RELEASE_TRIGGER_ACTOR_ID": APP,
            },
            SHARED,
        ),
        (
            {"github.event_name": "workflow_dispatch", "github.actor_id": APP},
            "build-images-12",
        ),
        (
            {
                "github.event_name": "workflow_dispatch",
                "github.actor_id": STRANGER,
                "vars.RELEASE_TRIGGER_ACTOR_ID": APP,
            },
            "build-images-12",
        ),
        (
            {
                "github.event_name": "workflow_dispatch",
                "github.actor_id": OWNER,
                "github.ref": OTHER,
            },
            "build-images-12",
        ),
        (
            {"github.event_name": "workflow_run", "github.actor_id": OWNER},
            "build-images-12",
        ),
        (
            {
                "github.event_name": "workflow_run",
                "github.actor_id": OWNER,
                "github.run_id": "13",
            },
            "build-images-13",
        ),
    ],
)
def test_only_dispatches_pending_would_admit_share_the_build_queue(
    context: dict[str, str], group: str
) -> None:
    """A dispatch `pending` rejects keeps a group of its own and cannot evict a waiting
    Build; so does every CI-started run."""
    concurrency = _workflow(WORKFLOWS / "build-images.yml")["concurrency"]
    expression = concurrency["group"].removeprefix("${{").removesuffix("}}").strip()
    context = {"github.ref": MAIN, "github.run_id": "12", **context}

    assert _evaluate(expression, context) == group
    assert concurrency["cancel-in-progress"] is False


def test_build_images_keeps_its_ci_trigger_and_adds_a_dispatch_with_no_inputs() -> None:
    """The dispatch carries no checkout target: it builds the tip it ran at."""
    triggers = _workflow(WORKFLOWS / "build-images.yml")["on"]

    assert set(triggers) == {"workflow_run", "workflow_dispatch"}
    assert triggers["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }
    assert not (triggers["workflow_dispatch"] or {})


def test_current_build_step_writes_the_admission_output(tmp_path: Path) -> None:
    """Run the hosted admission step and read the output used by its next step."""
    tip = "a" * 40
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    gh = tools / "gh"
    gh.write_text(
        '#!/bin/bash\ncase "$2" in\n'
        '  repos/example/ge/git/ref/heads/main) echo "$HEAD_SHA";;\n'
        "  repos/example/ge/actions/workflows/build-images.yml/runs*) "
        "echo '[{\"workflow_runs\":[]}]';;\n"
        "  *) exit 2;;\nesac\n"
    )
    gh.chmod(0o755)
    (tmp_path / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    output = tmp_path / "output"
    output.touch()
    workflow = _workflow(WORKFLOWS / "build-images.yml")
    steps = workflow["jobs"]["pending"]["steps"]
    admission = next(step for step in steps if step.get("id") == "admission")

    result = subprocess.run(
        ["bash", "-c", admission["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "HEAD_SHA": tip,
            "GITHUB_REPOSITORY": "example/ge",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == "current=true\n"


@pytest.mark.parametrize("cancel_returncode", [0, 1])
def test_stale_build_requests_its_own_cancellation_and_cannot_succeed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cancel_returncode: int,
) -> None:
    """A failed or delayed self-cancel must still block Migrate."""
    mod = _load()
    older = _commit(repo, "services/api/migrations/versions/added.py")
    latest = _commit(repo, "README.md")
    summary = repo / "summary"
    requests: list[int] = []
    waits: list[float] = []

    def run(command: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        """Check both the cancel target and the summary already on disk."""
        command = _gh_command(command)
        if command[2].endswith("/git/ref/heads/main"):
            return subprocess.CompletedProcess(command, 0, latest + "\n", "")
        assert command == [
            "gh",
            "api",
            "--method",
            "POST",
            "repos/example/ge/actions/runs/42/cancel",
        ]
        assert older in summary.read_text()
        assert latest in summary.read_text()
        requests.append(42)
        stderr = "gh: Conflict (HTTP 409)" if cancel_returncode else ""
        return subprocess.CompletedProcess(command, cancel_returncode, "", stderr)

    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod, "sleep", waits.append, raising=False)
    code = mod.main(
        [
            "build-admission",
            "--head",
            older,
            "--repository",
            "example/ge",
            "--summary",
            str(summary),
            "--cancel-older",
        ]
    )
    assert code != 0
    assert "current=" not in capsys.readouterr().out
    assert requests == [42]
    assert len(waits) == 1 and waits[0] > 0


@pytest.mark.parametrize("cancel_forbidden", [False, True])
def test_only_the_newest_build_supersedes_older_runs(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_forbidden: bool,
) -> None:
    """Supersede waiting ancestors while their started peers finish on Beast."""
    mod = _load()
    older = _commit(repo, "services/a.py")
    latest = _commit(repo, "services/b.py")
    _git(repo, "switch", "-c", "side", older)
    side = _commit(repo, "services/side.py")
    _git(repo, "switch", "main")
    listed = [
        (11, older, "in_progress", "workflow_run", "main"),
        (12, older, "in_progress", "workflow_run", "main"),
        (13, older, "pending", "workflow_run", "main"),
        (14, latest, "in_progress", "workflow_run", "main"),
        (15, side, "queued", "workflow_run", "main"),
        (16, older, "queued", "workflow_dispatch", "main"),
        (17, older, "queued", "workflow_run", "other"),
        (18, older, "completed", "workflow_run", "main"),
        (19, older, "in_progress", "workflow_run", "main"),
        (20, older, "queued", "workflow_run", "main"),
    ]
    jobs = {
        11: [("pending", "completed"), ("build", "queued")],
        12: [("pending", "completed"), ("build", "in_progress")],
        13: [("pending", "queued")],
        19: [("pending", "completed"), ("build", "completed")],
        20: [],
    }
    requested: list[str] = []
    original_run = subprocess.run

    def run(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        """Record calls to the fixed Build endpoint and use real Git for ancestry."""
        command = _gh_command(command)
        if command[0] != "gh":
            return original_run(command, **kwargs)
        if command[2].endswith("/git/ref/heads/main"):
            return subprocess.CompletedProcess(command, 0, latest + "\n", "")
        if "/actions/workflows/build-images.yml/runs?" in command[2]:
            status = command[2].split("status=", 1)[1].split("&", 1)[0]
            page = [
                {
                    "id": run_id,
                    "display_title": f"Build images {sha}",
                    "status": state,
                    "event": event,
                    "head_branch": branch,
                }
                for run_id, sha, state, event, branch in listed
                if state == status
            ]
            return subprocess.CompletedProcess(
                command, 0, json.dumps([{"workflow_runs": page}]), ""
            )
        if "/jobs?filter=latest" in command[2]:
            run_id = int(command[2].split("/")[-2])
            page = [{"name": name, "status": state} for name, state in jobs[run_id]]
            return subprocess.CompletedProcess(
                command, 0, json.dumps([{"jobs": page}]), ""
            )
        assert command[1:4] == ["api", "--method", "POST"]
        assert command[4].startswith("repos/example/ge/actions/runs/")
        assert command[4].endswith("/cancel")
        run_id = command[4].split("/")[-2]
        requested.append(run_id)
        if cancel_forbidden and run_id == "20":
            return subprocess.CompletedProcess(
                command, 1, "", "gh: Resource not accessible (HTTP 403)"
            )
        if run_id == "13":
            return subprocess.CompletedProcess(
                command, 1, "", "gh: Conflict (HTTP 409)"
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", run)
    summary = tmp_path / "summary"
    assert (
        mod.build_admission(
            older, "example/ge", cwd=repo, summary=summary, cancel_older=True
        )
        is False
    )
    assert requested == []
    if cancel_forbidden:
        assert (
            mod.build_admission(
                latest, "example/ge", cwd=repo, summary=summary, cancel_older=True
            )
            is True
        )
        assert sorted(requested) == ["11", "13", "20"]
        text = summary.read_text()
        assert "left running: gh: Resource not accessible (HTTP 403)" in text
        assert "cancellation requested" in text
        return
    assert (
        mod.build_admission(
            latest, "example/ge", cwd=repo, summary=summary, cancel_older=True
        )
        is True
    )
    assert set(requested) == {"11", "13", "20"}
    assert len(requested) == 3
    assert "cancellation conflicted" in summary.read_text()
    assert f"Superseded by {latest}" in summary.read_text()
    assert all(f"/actions/runs/{run_id}" in summary.read_text() for run_id in requested)


# The first call to each endpoint fails on a network error; its retry gets the answer
# below (a 409 for the cancel, which admission already treats as "conflicted").
BLIPPING_GH = """#!/bin/sh
case "$*" in
  *git/ref/heads/main*) key=tip ;;
  */cancel*) key=cancel ;;
  */jobs?filter=latest*) key=jobs ;;
  *) key=runs ;;
esac
echo "$key" >> "$STUBS/calls"
if [ ! -e "$STUBS/seen_$key" ]; then
  : > "$STUBS/seen_$key"
  echo "error connecting to api.github.com" >&2
  exit 1
fi
case "$key" in
  tip) echo "$LATEST" ;;
  cancel) echo "gh: Conflict (HTTP 409)" >&2; exit 1 ;;
  jobs) echo '[{"jobs":[{"name":"build","status":"queued"}]}]' ;;
  *) echo '[{"workflow_runs":[{"id":11,"display_title":"Build images '"$OLDER"'",'\
'"status":"queued","event":"workflow_run","head_branch":"main"}]}]' ;;
esac
"""


@pytest.fixture(scope="module")
def blipping_gh_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The admission blip test's `gh`, written once for the module."""
    return write_stub_dir(tmp_path_factory.mktemp("blipping"), "gh", BLIPPING_GH)


def test_a_network_blip_on_each_admission_call_is_retried_not_failed(
    repo: Path,
    tmp_path_factory: pytest.TempPathFactory,
    blipping_gh_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Build admission reads main's tip, the queued runs and their jobs, then cancels
    one; a blip on any of those four calls reruns it and leaves a retry line."""
    mod = _load()
    older = _commit(repo, "services/a.py")
    latest = _commit(repo, "services/b.py")
    stubs = tmp_path_factory.mktemp("stubs")
    monkeypatch.setenv("PATH", f"{blipping_gh_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("STUBS", str(stubs))
    monkeypatch.setenv("OLDER", older)
    monkeypatch.setenv("LATEST", latest)
    monkeypatch.setattr(mod, "BUILD_ACTIVE_STATES", ("queued",))
    summary = repo / "summary"

    admitted = mod.build_admission(
        latest, "example/ge", cwd=repo, summary=summary, cancel_older=True
    )

    calls = (stubs / "calls").read_text().split()
    assert admitted is True
    assert "cancellation conflicted" in summary.read_text()
    assert len(set(calls)) == 4
    assert all(calls.count(call) == 2 for call in set(calls))
    assert capsys.readouterr().err.count("::warning title=Network retry::") == 4


@pytest.mark.parametrize("returncode", [0, 1])
def test_gh_prints_retry_notices_and_the_error_text_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    returncode: int,
) -> None:
    """Retry lines always reach stderr; the gh error text joins them on failure."""
    mod = _load()
    notice = "::warning title=Network retry::gh failed on 'i/o timeout'; try 2 of 4"
    stderr = f"{notice} in 2 s\ngh: HTTP 500\n"
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, returncode, "[]", stderr
        ),
    )

    if returncode:
        with pytest.raises(subprocess.CalledProcessError):
            mod._gh("api", "x")
    else:
        assert mod._gh("api", "x").stdout == "[]"

    expected = (
        f"{notice} in 2 s\n" if not returncode else f"{notice} in 2 s\ngh: HTTP 500\n"
    )
    assert capsys.readouterr().err == expected
