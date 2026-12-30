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


def test_a_failed_unchecked_call_keeps_its_stderr_out_of_the_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A handled 409 is reported by the caller, not printed as a raw gh error."""
    done = subprocess.CompletedProcess([], 1, "", "gh: conflict (HTTP 409)\n")
    monkeypatch.setattr(deploy_decide.subprocess, "run", lambda *args, **kwargs: done)
    deploy_decide._gh(
        "api", "--method", "POST", "repos/o/r/actions/runs/1/cancel", check=False
    )
    assert "HTTP 409" not in capsys.readouterr().err


def test_an_unreadable_jobs_list_is_unknown_not_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read leaves the answer unknown, so the caller skips the cancel."""

    def fail(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Fail as a gh call whose stderr the helper already printed."""
        raise subprocess.CalledProcessError(1, args, stderr="boom")

    monkeypatch.setattr(deploy_decide, "_gh", fail)
    assert deploy_decide._build_job_waiting("repos/o/r/actions/runs/1") is None


def test_a_malformed_jobs_response_is_unknown_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 200 with no readable jobs is unknown, not a crashed admission."""
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "", ""),
    )
    assert deploy_decide._build_job_waiting("repos/o/r/actions/runs/1") is None
    assert "leaving it running" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    ["[{}]", '[{"jobs": [null]}]', '[{"jobs": [{"name": "build"}]}]'],
    ids=["missing jobs", "null job", "job without status"],
)
def test_valid_json_of_the_wrong_shape_is_unknown(
    body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid JSON missing keys or holding null items is unknown, not a crash."""
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, body, ""),
    )
    assert deploy_decide._build_job_waiting("repos/o/r/actions/runs/1") is None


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

    def cancel(endpoint: str) -> subprocess.CompletedProcess[str]:
        """Record each cancellation and return a successful response."""
        cancelled.append(endpoint)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(deploy_decide, "_request_build_cancel", cancel)
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    assert cancelled == ["repos/o/r/actions/runs/2"]
    text = summary.read_text()
    assert "left running" in text
    assert "cancellation requested" in text
    assert "https://github.com/o/r/actions/runs/1" in text
    assert "https://github.com/o/r/actions/runs/2" in text


def test_cancel_older_does_not_fail_when_the_run_list_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """An unreadable list leaves older runs running instead of failing admission."""

    def fail(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Fail as a gh call whose stderr the helper already printed."""
        raise subprocess.CalledProcessError(1, args, stderr="boom")

    monkeypatch.setattr(deploy_decide, "_gh", fail)
    cancelled: list[str] = []
    monkeypatch.setattr(
        deploy_decide,
        "_request_build_cancel",
        lambda endpoint: cancelled.append(endpoint),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    assert cancelled == []
    assert "Could not list active Build runs" in capsys.readouterr().err


def test_cancel_older_notes_a_cancel_post_that_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed cancel leaves the run with one notice, not a failed admission."""
    pages = json.dumps(
        [
            {
                "workflow_runs": [
                    {
                        "id": 3,
                        "display_title": f"Build images {'c' * 40}",
                        "head_branch": "main",
                        "event": "workflow_run",
                        "status": "in_progress",
                    }
                ]
            }
        ]
    )
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda api, endpoint, *args, **kwargs: subprocess.CompletedProcess(
            [], 0, pages, ""
        ),
    )
    monkeypatch.setattr(deploy_decide, "superseded", lambda *args, **kwargs: True)
    monkeypatch.setattr(deploy_decide, "_build_job_waiting", lambda endpoint: True)
    monkeypatch.setattr(
        deploy_decide,
        "_request_build_cancel",
        lambda endpoint: subprocess.CompletedProcess([], 1, "", "HTTP 502\n"),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    text = summary.read_text()
    assert "left running: HTTP 502" in text
    assert "https://github.com/o/r/actions/runs/3" in text


def test_a_malformed_run_list_is_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Valid JSON of the wrong shape is skipped like an unreadable list."""
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "null", ""),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    assert "Could not list active Build runs" in capsys.readouterr().err


def test_a_null_run_entry_is_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One null record in the run list does not fail admission."""
    pages = json.dumps([{"workflow_runs": [None]}])
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, pages, ""),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)


def test_a_run_missing_its_id_or_title_is_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A dict without id, or with a non-string title, is skipped instead of crashing."""
    pages = json.dumps(
        [
            {
                "workflow_runs": [
                    {
                        "display_title": f"Build images {'a' * 40}",
                        "head_branch": "main",
                        "event": "workflow_run",
                        "status": "in_progress",
                    },
                    {
                        "id": 4,
                        "display_title": None,
                        "head_branch": "main",
                        "event": "workflow_run",
                        "status": "in_progress",
                    },
                ]
            }
        ]
    )
    monkeypatch.setattr(
        deploy_decide,
        "_gh",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, pages, ""),
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)


def test_a_failed_status_listing_does_not_stop_later_statuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A queued listing failure leaves the later statuses' runs still inspectable."""
    run = {
        "id": 7,
        "display_title": f"Build images {'d' * 40}",
        "head_branch": "main",
        "event": "workflow_run",
        "status": "pending",
    }
    pages = json.dumps([{"workflow_runs": [run]}])

    def gh(
        api: str, endpoint: str, *args: str, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Fail the queued listing; answer the pending one."""
        if "status=queued" in endpoint:
            raise subprocess.CalledProcessError(1, args, stderr="boom")
        listed = (
            pages
            if "status=pending" in endpoint
            else json.dumps([{"workflow_runs": []}])
        )
        return subprocess.CompletedProcess([], 0, listed, "")

    monkeypatch.setattr(deploy_decide, "_gh", gh)
    monkeypatch.setattr(deploy_decide, "superseded", lambda *args, **kwargs: True)
    monkeypatch.setattr(deploy_decide, "_build_job_waiting", lambda endpoint: True)
    cancelled: list[str] = []

    def cancel(endpoint: str) -> subprocess.CompletedProcess[str]:
        """Record each cancellation and return a successful response."""
        cancelled.append(endpoint)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(deploy_decide, "_request_build_cancel", cancel)
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    assert cancelled == ["repos/o/r/actions/runs/7"]


def test_a_failed_cancel_does_not_stop_the_next_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One 502 leaves its run running; the next superseded run is still cancelled."""
    runs = [
        {
            "id": 8,
            "display_title": f"Build images {'e' * 40}",
            "head_branch": "main",
            "event": "workflow_run",
            "status": "in_progress",
        },
        {
            "id": 9,
            "display_title": f"Build images {'f' * 40}",
            "head_branch": "main",
            "event": "workflow_run",
            "status": "in_progress",
        },
    ]
    pages = json.dumps([{"workflow_runs": runs}])

    def gh(
        api: str, endpoint: str, *args: str, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """List both runs only under their own status."""
        listed = (
            pages
            if "status=in_progress" in endpoint
            else json.dumps([{"workflow_runs": []}])
        )
        return subprocess.CompletedProcess([], 0, listed, "")

    monkeypatch.setattr(deploy_decide, "_gh", gh)
    monkeypatch.setattr(deploy_decide, "superseded", lambda *args, **kwargs: True)
    monkeypatch.setattr(deploy_decide, "_build_job_waiting", lambda endpoint: True)
    cancelled: list[str] = []

    def cancel(endpoint: str) -> subprocess.CompletedProcess[str]:
        """Record the request; fail the first run with a 502."""
        cancelled.append(endpoint)
        if endpoint.endswith("/8"):
            return subprocess.CompletedProcess([], 1, "", "HTTP 502\n")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(deploy_decide, "_request_build_cancel", cancel)
    summary = tmp_path / "summary.md"
    summary.write_text("")
    deploy_decide._cancel_older_builds("a" * 40, "o/r", summary, cwd=tmp_path)
    assert cancelled == ["repos/o/r/actions/runs/8", "repos/o/r/actions/runs/9"]
    text = summary.read_text()
    assert "left running: HTTP 502" in text
    assert "cancellation requested" in text


@pytest.mark.parametrize(
    ("private", "digest", "retry", "ship"),
    [
        ("a", "1", False, False),
        ("b", "1", False, False),
        ("b", "2", False, True),
        ("a", "1", True, True),
    ],
)
def test_private_only_release_compares_outputs_and_retries(
    monkeypatch: pytest.MonkeyPatch, private: str, digest: str, retry: bool, ship: bool
) -> None:
    """A private change can affect an image while the public diff stays empty."""
    monkeypatch.setattr(deploy_decide, "changed_since", lambda *a, **kw: [])
    published = {
        "commit": "c" * 40,
        "pair": {"private": {"sha": "a" * 40}},
        "web": "registry/web@sha256:" + "1" * 64,
        "control_plane": "registry/control-plane@sha256:" + "3" * 64,
        "runtime": "registry/runtime@sha256:" + "4" * 64,
        "plugin_run": "registry/plugin-run@sha256:" + "5" * 64,
        "sidecar": "registry/harbor-egress-sidecar@sha256:" + "6" * 64,
        "zero": "",
        "alembic_head": "a1,b2",
    }
    candidate = {
        **published,
        "pair": {"private": {"sha": private * 40}},
        "web": "registry/web@sha256:" + digest * 64,
    }
    assert (
        deploy_decide.pending_decision(
            "c" * 40, "c" * 40, retry=retry, candidate=candidate, released=published
        )[0]
        is ship
    )


@pytest.mark.parametrize(
    ("release", "number", "skip"),
    [
        ("99-11", 9, True),
        ("100-1", 10, True),
        ("100-2", 10, False),
        ("101-1", 11, False),
    ],
)
def test_same_public_sha_orders_attempts_numerically(
    release: str, number: int, skip: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """A late run cannot undo the newest attempt even if its apply failed."""
    sha = "c" * 40
    candidate = {"commit": sha, "run_number": number, "pair": {"release_id": release}}
    newest = {"commit": sha, "run_number": 10, "pair": {"release_id": "100-2"}}
    assert (
        deploy_decide.main(
            [
                "superseded",
                "--commit",
                sha,
                "--last",
                sha,
                "--candidate",
                json.dumps(candidate),
                "--previous",
                "{}",
                "--previous",
                json.dumps(newest),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == (
        "SUPERSEDED=true" if skip else "SUPERSEDED=false"
    )


def test_older_build_orders_host_target_shapes_consistently() -> None:
    """Host-target ordering reuses older_build across run_number and attempt."""
    sha = "d" * 40
    older_run = {"commit": sha, "run_number": 4, "pair": {"release_id": "200-3"}}
    newer_run = {"commit": sha, "run_number": 5, "pair": {"release_id": "201-1"}}
    newer_attempt = {"commit": sha, "run_number": 5, "pair": {"release_id": "201-2"}}
    unpaired = {"commit": sha}

    assert deploy_decide.older_build(older_run, newer_run) is True
    assert deploy_decide.older_build(newer_run, older_run) is False
    assert deploy_decide.older_build(newer_run, newer_attempt) is True
    assert deploy_decide.older_build(newer_attempt, newer_attempt) is False
    assert deploy_decide.older_build(unpaired, newer_run) is True
