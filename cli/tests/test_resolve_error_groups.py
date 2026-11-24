"""The deploy resolver: markers, GET/PUT and no link changes."""

from __future__ import annotations

import io
import json
import os
import subprocess

import httpx
import pytest

from scripts.resolve_error_groups import (
    checkpoint,
    encode_checkpoint,
    main,
    mark_retry,
    marker_groups,
    release_commits,
    resolve,
    trusted_markers,
)

GROUP = "projects/p/groups/abc123"
BODY = {
    "name": GROUP,
    "groupId": "abc123",
    "resolutionStatus": "OPEN",
    "trackingIssues": [{"url": "https://issue.test/1"}],
}


def test_only_full_group_markers_are_read_once_in_order():
    """Only `Error-Group:` lines count; a repeat is one."""
    texts = [
        f"body\n\nError-Group: {GROUP}\nError-Group: projects/p/groups/def456\n",
        f"Error-Group: {GROUP}\nnot Error-Group: projects/p/groups/nope\n",
    ]
    assert marker_groups(texts) == [GROUP, "projects/p/groups/def456"]


def test_release_commits_covers_every_merge_after_the_last_successful_deployment(
    tmp_path,
):
    """A marker on the first of two merged commits in one release must be read too."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@x",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@x",
    }
    subprocess.run(
        ["git", "init", "-q"], cwd=repo, env={**os.environ, **env}, check=True
    )
    hashes = []
    for name in ("a", "b", "c"):
        (repo / name).write_text(name)
        subprocess.run(
            ["git", "add", name], cwd=repo, env={**os.environ, **env}, check=True
        )
        subprocess.run(
            ["git", "commit", "-qm", name],
            cwd=repo,
            env={**os.environ, **env},
            check=True,
        )
        hashes.append(
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo,
                env={**os.environ, **env},
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )
    assert release_commits(hashes[0], hashes[2], repo) == [hashes[1], hashes[2]]
    assert release_commits("", hashes[2], repo) == [hashes[2]]


def test_markers_mode_prints_one_group_per_line(capsys, monkeypatch):
    """PR bodies on stdin become one group per line, with no token."""
    monkeypatch.setattr("sys.stdin", io.StringIO(f"body\nError-Group: {GROUP}\n"))
    assert main(["--markers"]) == 0
    assert capsys.readouterr().out.strip() == GROUP


def test_a_status_update_sends_the_get_object_with_one_field_changed():
    """Links and tracking issues go back unchanged; only status changes."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the GET, then the PUT, then the resolved GET."""
        calls.append(request)
        if request.method == "GET":
            status = (
                "RESOLVED" if sum(call.method == "PUT" for call in calls) else "OPEN"
            )
            return httpx.Response(200, json={**BODY, "resolutionStatus": status})
        return httpx.Response(200, json={**BODY, "resolutionStatus": "RESOLVED"})

    with httpx.Client(
        base_url="https://er.test", transport=httpx.MockTransport(handler)
    ) as client:
        assert resolve(client, GROUP) == "resolved"
        assert resolve(client, GROUP) == "already resolved"
    put = next(call for call in calls if call.method == "PUT")
    sent = json.loads(put.content)
    assert sent == {**BODY, "resolutionStatus": "RESOLVED"}
    assert [call.method for call in calls] == ["GET", "PUT", "GET"]


def test_a_finding_changed_link_or_other_field_is_still_sent_as_read():
    """A group is never rebuilt: every link the GET returned is put back."""
    body = {
        **BODY,
        "trackingIssues": [
            {"url": "https://issue.test/1"},
            {"url": "https://issue.test/2"},
        ],
    }
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the PUT body."""
        if request.method == "PUT":
            sent.append(json.loads(request.content))
        return httpx.Response(200, json=body)

    with httpx.Client(
        base_url="https://er.test", transport=httpx.MockTransport(handler)
    ) as client:
        resolve(client, GROUP)
    assert sent == [{**body, "resolutionStatus": "RESOLVED"}]


@pytest.mark.parametrize(
    "group", ["abc123", "projects/p/alerts/abc", "projects/p/groups/a/b"]
)
def test_a_value_that_is_not_a_group_name_is_refused_before_a_request(group):
    """An alert, another path or a nested name is refused."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail the test if any request is made."""
        nonlocal called
        called = True
        return httpx.Response(200, json=BODY)

    with (
        httpx.Client(
            base_url="https://er.test", transport=httpx.MockTransport(handler)
        ) as client,
        pytest.raises(ValueError, match="not an Error Reporting group"),
    ):
        resolve(client, group)
    assert called is False


def test_a_refused_read_or_write_names_the_api_message():
    """The API's refusal text is what a warning carries."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the read."""
        return httpx.Response(
            403, json={"error": {"message": "The caller does not have permission"}}
        )

    with (
        httpx.Client(
            base_url="https://er.test", transport=httpx.MockTransport(handler)
        ) as client,
        pytest.raises(RuntimeError, match="does not have permission"),
    ):
        resolve(client, GROUP)


def test_trusted_markers_accept_the_plugin_author_and_its_own_edits():
    """A PR the plugin opened and edited is where its trailing marker is trusted."""
    pulls = [
        {
            "author": "plugin",
            "editors": ["plugin"],
            "body": "body\n\nError-Group: projects/p/groups/a\n",
        },
        {
            "author": "plugin",
            "editors": [],
            "body": "body\n\nError-Group: projects/p/groups/b\n",
        },
    ]
    assert trusted_markers(pulls, "plugin") == [
        "projects/p/groups/a",
        "projects/p/groups/b",
    ]


def test_trusted_markers_skip_another_author_or_another_editor():
    """A forged body or a collaborator edit is not authority to resolve a group."""
    pulls = [
        {
            "author": "someone",
            "editors": [],
            "body": "body\n\nError-Group: projects/p/groups/a\n",
        },
        {
            "author": "plugin",
            "editors": ["someone"],
            "body": "body\n\nError-Group: projects/p/groups/b\n",
        },
        {
            "author": "plugin",
            "editors": ["plugin", "someone"],
            "body": "body\n\nError-Group: projects/p/groups/c\n",
        },
        {
            "author": "plugin",
            "editors": ["plugin"],
            "body": "body\n\nError-Group: projects/p/groups/d\n",
        },
    ]
    assert trusted_markers(pulls, "plugin") == ["projects/p/groups/d"]


def test_trusted_markers_ignore_a_marker_in_quoted_alert_text():
    """Only the last marker `finish publish` appends is authority."""
    pulls = [
        {
            "author": "plugin",
            "editors": ["plugin"],
            "body": (
                "the mail said\n\nError-Group: projects/p/groups/a\n\n"
                "then more report text"
            ),
        }
    ]
    assert trusted_markers(pulls, "plugin") == []


def test_checkpoint_marks_plain_groups_as_retries():
    """Old checkpoint lines are retries; a current line carries its fixing epoch."""
    rows = checkpoint(
        "projects/p/groups/a\nprojects/p/groups/b\t100\t0\nprojects/p/groups/c\t90\t1\n"
    )
    assert rows == [
        ("projects/p/groups/a", 0, True),
        ("projects/p/groups/b", 100, False),
        ("projects/p/groups/c", 90, True),
    ]


def test_a_retry_skips_a_group_seen_after_the_fixing_deploy():
    """A recurrence keeps the group open; the retry must not mark it resolved."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the stats read and record every request."""
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/groupStats"):
            return httpx.Response(
                200,
                json={"errorGroupStats": [{"lastSeenTime": "2026-11-22T00:00:00Z"}]},
            )
        return httpx.Response(200, json={"name": GROUP, "resolutionStatus": "OPEN"})

    client = httpx.Client(
        base_url="https://e.test", transport=httpx.MockTransport(handler)
    )
    assert (
        resolve(client, GROUP, fixing=1, retry=True)
        == "skipped: the group was seen after the fixing deploy"
    )
    assert all(method == "GET" for method, _ in calls)


def test_checkpoint_encoding_and_retry_marking_live_in_one_place():
    """The deploy passes groups; this module owns the row format and the retry bit."""
    assert encode_checkpoint(["projects/p/groups/a", ""], 123, True) == (
        "projects/p/groups/a\t123\t1\n"
    )
    assert mark_retry("projects/p/groups/a\t120\t0\nprojects/p/groups/b\t90\t1\n") == (
        "projects/p/groups/a\t120\t1\nprojects/p/groups/b\t90\t1\n"
    )


def test_a_refused_put_lands_in_the_failed_file(tmp_path, monkeypatch):
    """main() records a refused group with retry=1, so the next deploy retries it."""
    checkpoint_file = tmp_path / "checkpoint"
    checkpoint_file.write_text(encode_checkpoint([GROUP], 0, False))
    failed = tmp_path / "failed"
    monkeypatch.setenv("GE_ERROR_REPORTING_TOKEN", "token")

    def handler(request: httpx.Request) -> httpx.Response:
        """Read the group, then refuse its update."""
        if request.method == "GET":
            return httpx.Response(200, json={"name": GROUP, "resolutionStatus": "OPEN"})
        return httpx.Response(403, json={"error": {"message": "denied"}})

    real = httpx.Client

    def client(**options):
        """The client main() builds, over the recording transport."""
        return real(
            base_url=options["base_url"],
            headers=options["headers"],
            timeout=options["timeout"],
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr("scripts.resolve_error_groups.httpx.Client", client)
    assert (
        main(
            [
                "--checkpoint",
                str(checkpoint_file),
                "--failed-file",
                str(failed),
                "--base",
                "https://e.test",
            ]
        )
        == 0
    )
    assert failed.read_text() == f"{GROUP}\t0\t1"


def test_a_refused_put_is_a_retryable_failure():
    """A PUT refusal raises, so the checkpoint keeps the group for the next deploy."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Read the group, then refuse its update."""
        if request.method == "GET":
            return httpx.Response(200, json={"name": GROUP, "resolutionStatus": "OPEN"})
        return httpx.Response(403, json={"error": {"message": "denied"}})

    client = httpx.Client(
        base_url="https://e.test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(RuntimeError, match="denied"):
        resolve(client, GROUP)
