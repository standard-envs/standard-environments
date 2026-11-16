"""`se push --repo`: says after the upload whether its repository is connected."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from test_push import KEY, login, make_task, mock_platform  # noqa: F401
from typer.testing import CliRunner

from ge_cli import _gate, _push
from ge_cli._gate import RungResult
from ge_cli.main import app
from ge_core.models.task import GateRung

runner = CliRunner()
pytestmark = pytest.mark.usefixtures("login")


def _uploaded_or_sources(sources: list[dict] | httpx.Response):
    """A handler finalizing every upload and answering `GET /repo-sources` from
    *sources* (newest first) as the API does, or with the response given."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer this test's platform requests."""
        if request.url.path.endswith("/repo-sources"):
            if isinstance(sources, httpx.Response):
                return sources
            # The API filters by `full_name`, ignoring case, then keeps `limit` (50).
            wanted = request.url.params.get("full_name")
            rows = [
                row
                for row in sources
                if wanted is None or row["full_name"].casefold() == wanted.casefold()
            ]
            limit = int(request.url.params.get("limit", 50))
            return httpx.Response(200, json=rows[:limit])
        task = {
            "task_id": "id-a",
            "org": "acme",
            "name": "a",
            "version": 1,
            "state": "draft",
            "visibility": "private",
            "contributor_id": "dev-contributor",
        }
        return httpx.Response(201, json={"task": task, "created": True})

    return handler


def _source(full_name: str) -> dict:
    """A `GET /repo-sources` row as the API writes it."""
    return {
        "source_id": "7d1f0c2e-0000-4000-8000-000000000001",
        "installation_id": 11,
        "github_repo_id": 22,
        "full_name": full_name,
        "default_branch": "main",
        "manifest_path": "se.toml",
        "created_at": "2026-11-13T00:00:00Z",
        "benchmarks": [],
        "benchmark_id": None,
        "current_import_id": None,
    }


@pytest.mark.parametrize(
    "repo",
    [
        "https://github.com/acme/evals",
        "https://github.com/acme/evals.git",
        "https://github.com/acme/evals/",
        "git@github.com:acme/evals.git",
        "git@github.com:acme/evals",
    ],
)
def test_push_repo_says_a_connected_repository_can_refresh_its_tasks(
    tmp_path, monkeypatch, repo
):
    """After the upload, `--repo` reads the caller's repositories and finds this one,
    whatever case GitHub stores its name in."""
    make_task(tmp_path / "a", "acme/a")
    seen = mock_platform(monkeypatch, _uploaded_or_sources([_source("Acme/Evals")]))
    result = runner.invoke(app, ["push", "--repo", repo, str(tmp_path / "a")])
    assert result.exit_code == 0, result.output
    assert [r.url.path for r in seen] == [
        "/api/ge/uploads/s1/finalize",
        "/api/ge/repo-sources",
    ]
    assert dict(seen[1].url.params) == {"full_name": "acme/evals"}
    assert seen[1].headers["Authorization"] == f"Bearer {KEY}"
    assert (
        "Acme/Evals is connected: Import evals can refresh these tasks" in result.output
    )


def test_push_repo_finds_a_connected_repository_behind_newer_ones(
    tmp_path, monkeypatch
):
    """The list is asked for this repository by name, so 250 newer sources, more than
    one page holds, do not hide it."""
    make_task(tmp_path / "a", "acme/a")
    newer = [_source(f"acme/newer-{n}") for n in range(250)]
    mock_platform(monkeypatch, _uploaded_or_sources([*newer, _source("acme/evals")]))
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "a")],
    )
    assert result.exit_code == 0, result.output
    assert "acme/evals is connected" in result.output


def test_push_repo_links_settings_when_the_repository_is_not_connected(
    tmp_path, monkeypatch
):
    """A repository the caller has not connected is named with where to connect it."""
    make_task(tmp_path / "a", "acme/a")
    mock_platform(monkeypatch, _uploaded_or_sources([_source("acme/other")]))
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "a")],
    )
    assert result.exit_code == 0, result.output
    assert (
        "acme/evals is not connected: connect it in Settings > Repositories, "
        "https://ge.test/settings?section=repositories"
    ) in result.output


def test_push_repo_reports_an_unreadable_repository_list_and_keeps_the_upload(
    tmp_path, monkeypatch
):
    """The tasks are already uploaded, so a refused list is said, not a failed push."""
    make_task(tmp_path / "a", "acme/a")
    refused = httpx.Response(503, json={"detail": "GitHub App not configured"})
    mock_platform(monkeypatch, _uploaded_or_sources(refused))
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "a")],
    )
    assert result.exit_code == 0, result.output
    assert "acme/a v1: uploaded" in result.output
    assert (
        "could not check whether acme/evals is connected: "
        "repositories refused: GitHub App not configured"
    ) in result.output


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>sign in</html>"),
        httpx.Response(200, json={"detail": "not a list"}),
        httpx.Response(200, json=[{"source_id": "no name"}]),
        httpx.Response(200, json={}),
        httpx.Response(200, json=""),
    ],
    ids=[
        "not json",
        "not a list",
        "a row without a name",
        "an empty object",
        "an empty string",
    ],
)
def test_push_repo_reports_a_repository_list_it_cannot_read_and_keeps_the_upload(
    tmp_path, monkeypatch, answer
):
    """A 200 that is not a list of repositories, such as a proxy's page, is reported;
    it does not raise after the tasks uploaded."""
    make_task(tmp_path / "a", "acme/a")
    mock_platform(monkeypatch, _uploaded_or_sources(answer))
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "a")],
    )
    assert result.exit_code == 0, result.output
    assert "acme/a v1: uploaded" in result.output
    assert "could not check whether acme/evals is connected" in result.output


def test_push_repo_says_nothing_of_the_repository_when_no_task_uploaded(
    tmp_path, monkeypatch
):
    """A push whose every task was refused sent nothing, so a line saying Import evals
    can refresh these tasks would mislead."""
    task = make_task(tmp_path / "a", "acme/a")
    (task / "environment" / "k.env").write_text("x\n")
    seen = mock_platform(monkeypatch, _uploaded_or_sources([_source("acme/evals")]))
    result = runner.invoke(
        app, ["push", "--repo", "https://github.com/acme/evals", str(task)]
    )
    assert result.exit_code == 1 and list(seen) == []
    assert "connected" not in result.output


def test_push_repo_still_says_so_when_only_some_tasks_were_refused(
    tmp_path, monkeypatch
):
    """One task uploaded is enough for Import evals to have something to refresh."""
    make_task(tmp_path / "set" / "a", "acme/a")
    bad = make_task(tmp_path / "set" / "b", "acme/b")
    (bad / "environment" / "k.env").write_text("x\n")
    mock_platform(monkeypatch, _uploaded_or_sources([_source("acme/evals")]))
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "set")],
    )
    assert result.exit_code == 1
    assert "1 of 2 refused" in result.output
    assert "acme/evals is connected" in result.output


@pytest.mark.parametrize(
    "repo",
    [
        "https://gitlab.com/acme/evals",
        "https://github.com/acme",
        "http://github.com/acme/evals",
        "acme/evals",
        "https://github.com/acme/evals/tree/main",
        "https://github.com/acme/.",
        "https://github.com/acme/..",
        "git@github.com:acme/...git",
        "https://github.com/-acme/evals",
        "https://github.com/acme-/evals",
        "https://github.com/ac--me/evals",
        "git@github.com:-acme/evals.git",
    ],
)
def test_push_repo_refuses_what_is_not_a_github_repository_before_uploading(
    tmp_path, monkeypatch, repo
):
    """A value naming no GitHub repository stops the push before anything is sent."""
    make_task(tmp_path / "a", "acme/a")
    seen = mock_platform(monkeypatch, _uploaded_or_sources([]), user=None)
    result = runner.invoke(app, ["push", "--repo", repo, str(tmp_path / "a")])
    assert result.exit_code == 2
    assert "not a GitHub repository URL" in result.output
    assert list(seen) == [] and seen.opens == []


def _clean_gate(monkeypatch) -> None:
    """Make the local gate pass, so `--trust` reaches the upload without Docker."""
    monkeypatch.setattr(
        _gate,
        "run_ladder",
        lambda *a, **k: (
            RungResult(rung=GateRung.NOP, reward=0.0, exceptions=0),
            RungResult(rung=GateRung.ORACLE, reward=1.0, exceptions=0),
            datetime.now(UTC),
        ),
    )


def test_push_repo_still_says_so_when_only_the_trust_receipt_was_refused(
    tmp_path, monkeypatch
):
    """The task is on the platform once it uploads, so a refused trust receipt fails
    the push without hiding whether the repository is connected."""
    make_task(tmp_path / "a", "acme/a")
    _clean_gate(monkeypatch)
    platform = _uploaded_or_sources([_source("acme/evals")])

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the trust receipt; answer the rest as the platform does."""
        if request.url.path.endswith("/trust"):
            return httpx.Response(422, json={"detail": "evidence refused"})
        return platform(request)

    mock_platform(monkeypatch, handler)
    result = runner.invoke(
        app,
        [
            "push",
            "--trust",
            "--repo",
            "https://github.com/acme/evals",
            str(tmp_path / "a"),
        ],
    )
    assert result.exit_code == 1
    assert "refused: trust refused: evidence refused" in result.output
    assert "1 of 1 refused" in result.output
    assert "acme/evals is connected" in result.output


def test_push_repo_does_not_take_an_unrelated_source_for_the_repository(
    tmp_path, monkeypatch
):
    """A platform that ignores `full_name` lists its newest sources; none of them is
    the requested repository, so it reads as not connected."""
    make_task(tmp_path / "a", "acme/a")
    unrelated = httpx.Response(200, json=[_source("acme/other")])
    mock_platform(monkeypatch, _uploaded_or_sources(unrelated))
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "a")],
    )
    assert result.exit_code == 0, result.output
    assert "acme/evals is not connected" in result.output
    assert "acme/other is connected" not in result.output


@pytest.mark.parametrize(
    "error", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError]
)
def test_push_repo_reports_a_repository_request_that_fails_and_keeps_the_upload(
    tmp_path, monkeypatch, error
):
    """A request that raises after the upload is reported as a failed check."""
    make_task(tmp_path / "a", "acme/a")
    platform = _uploaded_or_sources([])

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail the repository list; answer the rest as the platform does."""
        if request.url.path.endswith("/repo-sources"):
            raise error("connection lost")
        return platform(request)

    mock_platform(monkeypatch, handler)
    result = runner.invoke(
        app,
        ["push", "--repo", "https://github.com/acme/evals", str(tmp_path / "a")],
    )
    assert result.exit_code == 0, result.output
    assert "acme/a v1: uploaded" in result.output
    assert (
        "could not check whether acme/evals is connected: connection lost"
    ) in result.output


@pytest.mark.parametrize("owner", ["acme", "a", "a-b", "A-b-C1", "9-lives"])
def test_a_github_owner_may_hold_single_hyphens(owner):
    """The owner rule is GitHub's login rule, so inner hyphens stay accepted."""
    assert _push.github_repo(f"https://github.com/{owner}/evals") == f"{owner}/evals"


def test_push_repo_still_says_so_when_the_stored_archive_differs_from_the_upload(
    tmp_path, monkeypatch
):
    """A task stored with other bytes than the gate ran is on the platform but
    untrusted, so the push fails without hiding whether the repository is connected."""
    make_task(tmp_path / "a", "acme/a")
    _clean_gate(monkeypatch)
    platform = _uploaded_or_sources([_source("acme/evals")])

    def handler(request: httpx.Request) -> httpx.Response:
        """Finalize with a stored archive that is not the one uploaded."""
        answer = platform(request)
        if not request.url.path.endswith("/finalize"):
            return answer
        body = answer.json()
        body["task"]["archive_digest"] = "sha256:stored"
        body["archive_digest"] = "sha256:uploaded"
        return httpx.Response(201, json=body)

    mock_platform(monkeypatch, handler)
    result = runner.invoke(
        app,
        [
            "push",
            "--trust",
            "--repo",
            "https://github.com/acme/evals",
            str(tmp_path / "a"),
        ],
    )
    assert result.exit_code == 1
    assert "the stored archive differs from this upload" in result.output
    assert "acme/evals is connected" in result.output


def test_push_repo_still_says_so_when_the_trust_answer_is_not_json(
    tmp_path, monkeypatch
):
    """A 200 trust answer that is not JSON, such as a proxy's page, fails the push
    after the task uploaded, so the repository line is still printed."""
    make_task(tmp_path / "a", "acme/a")
    _clean_gate(monkeypatch)
    platform = _uploaded_or_sources([_source("acme/evals")])

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the trust receipt with a page; the rest as the platform does."""
        if request.url.path.endswith("/trust"):
            return httpx.Response(200, text="<html>sign in</html>")
        return platform(request)

    mock_platform(monkeypatch, handler)
    result = runner.invoke(
        app,
        [
            "push",
            "--trust",
            "--repo",
            "https://github.com/acme/evals",
            str(tmp_path / "a"),
        ],
    )
    assert result.exit_code == 1
    assert "1 of 1 refused" in result.output
    assert "acme/evals is connected" in result.output
