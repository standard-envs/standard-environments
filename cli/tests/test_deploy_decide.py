"""Build admission's jobs read: a failure is printed and never cancels blind, and it
cannot fail admission (REL-ADMIT). Mocked, no GitHub or database."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "deploy_decide", ROOT / "scripts/deploy_decide.py"
)
assert SPEC and SPEC.loader
deploy_decide = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy_decide)


def test_a_failed_gh_call_prints_the_command_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The swallowed stderr was the missing evidence; a failure now prints it."""
    done = subprocess.CompletedProcess([], 1, "", "HTTP 502: Server Error\n")
    monkeypatch.setattr(deploy_decide.subprocess, "run", lambda *args, **kwargs: done)
    with pytest.raises(subprocess.CalledProcessError):
        deploy_decide._gh("api", "repos/o/r/actions/runs/1/jobs")
    assert "HTTP 502: Server Error" in capsys.readouterr().err


def test_a_successful_gh_call_prints_only_retry_notices(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A success keeps its quiet log: only the helper's notices reach stderr."""
    done = subprocess.CompletedProcess(
        [], 0, "{}", f"{deploy_decide.RETRY_NOTICE}retried\nnoise\n"
    )
    monkeypatch.setattr(deploy_decide.subprocess, "run", lambda *args, **kwargs: done)
    deploy_decide._gh("api", "repos/o/r/actions/runs/1/jobs")
    err = capsys.readouterr().err
    assert "retried" in err
    assert "noise" not in err


def test_an_unreadable_jobs_list_is_unknown_not_waiting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed read leaves the answer unknown, so the caller skips the cancel."""

    def fail(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(1, args, stderr="boom")

    monkeypatch.setattr(deploy_decide, "_gh", fail)
    assert deploy_decide._build_job_waiting("repos/o/r/actions/runs/1") is None
    assert "leaving it running" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("jobs", "waiting"),
    [
        ([{"name": "build", "status": "queued"}], True),
        ([{"name": "build", "status": "in_progress"}], False),
        ([{"name": "build", "status": "completed"}], False),
        (
            [
                {"name": "build", "status": "in_progress"},
                {"name": "other", "status": "completed"},
            ],
            False,
        ),
        ([{"name": "other", "status": "completed"}], True),
    ],
)
def test_a_run_is_waiting_when_its_build_job_is_queued_or_absent(
    jobs: list[dict[str, str]], waiting: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a queued or missing build job is safe to cancel; a started one is not."""
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            [], 0, json.dumps([{"jobs": jobs}]), ""
        ),
    )
    assert deploy_decide._build_job_waiting("repos/o/r/actions/runs/1") is waiting


def test_cancel_older_skips_a_run_whose_jobs_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One unreadable ancestor does not fail admission, and its cancel is not sent."""
    pages = json.dumps(
        [
            {
                "workflow_runs": [
                    {
                        "id": 1,
                        "display_title": f"Build images {'a' * 40}",
                        "head_branch": "main",
                        "event": "workflow_run",
                        "status": "in_progress",
                    },
                    {
                        "id": 2,
                        "display_title": f"Build images {'b' * 40}",
                        "head_branch": "main",
                        "event": "workflow_run",
                        "status": "in_progress",
                    },
                ]
            }
        ]
    )

    def gh(
        api: str, endpoint: str, *args: str, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """List the runs only under the first active status, as GitHub would."""
        listed = (
            pages
            if "status=queued" in endpoint
            else json.dumps([{"workflow_runs": []}])
        )
        return subprocess.CompletedProcess([], 0, listed, "")

    monkeypatch.setattr(deploy_decide, "_gh", gh)
    monkeypatch.setattr(deploy_decide, "superseded", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        deploy_decide,
        "_build_job_waiting",
        lambda endpoint: None if endpoint.endswith("/1") else True,
    )
    cancelled: list[str] = []
    monkeypatch.setattr(
        deploy_decide,
        "_request_build_cancel",
        lambda endpoint: (
            cancelled.append(endpoint) or subprocess.CompletedProcess([], 0, "", "")
        ),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    assert cancelled == ["repos/o/r/actions/runs/2"]
    text = summary.read_text()
    assert "left running" in text
    assert "cancellation requested" in text
    assert "https://github.com/o/r/actions/runs/1" in text
    assert "https://github.com/o/r/actions/runs/2" in text
