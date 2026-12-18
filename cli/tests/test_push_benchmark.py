"""Choose a private benchmark when uploading task versions."""

from __future__ import annotations

import json
from uuid import UUID

import httpx
import pytest
from test_push import login, make_task, mock_platform  # noqa: F401
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli.main import app

runner = CliRunner()
pytestmark = pytest.mark.usefixtures("login")
ROOT = "/api/ge/custom-benchmarks"
BENCH = {
    "benchmark_id": str(UUID(int=42)),
    "name": "Field Notes",
    "owner_id": "dev-contributor",
    "visibility": "private",
    "task_count": 3,
}
APPEND = f"{ROOT}/{BENCH['benchmark_id']}/tasks/append"
DOMAIN = "software_computing"
CAPABILITY = "coding_software_maintenance"


def reference(i):
    """The platform's version identity, distinct from its archive digest."""
    return {"task_id": str(UUID(int=i)), "digest": f"sha256:{i:064x}"}


def task(i, domain=DOMAIN):
    """A finalized task with optional primary labels."""

    def label(key):
        """One primary taxonomy assignment."""
        return [{"key": key, "primary": True, "label": key, "confidence": 1.0}]

    return {
        **reference(i),
        "archive_digest": "sha256:" + "f" * 64,
        "org": "acme",
        "name": "widget",
        "version": i,
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
        "domains": label(domain) if domain else [],
        "capabilities": label(CAPABILITY) if domain else [],
    }


def push(tmp_path, monkeypatch, tasks, *options, existing=(), status=201):
    """Upload to a platform returning one owned benchmark per page."""
    uploads = iter(tasks)

    def handler(request):
        """Finalize each upload and serve the owner's benchmark requests."""
        if request.url.path.endswith("/uploads/s1/finalize"):
            return httpx.Response(200, json={"created": False, "task": next(uploads)})
        if request.method == "GET" and request.url.path == ROOT:
            offset = int(request.url.params.get("offset", 0))
            return httpx.Response(
                200,
                json={
                    "items": existing[offset : offset + 1],
                    "total": len(existing),
                    "limit": 1,
                    "offset": offset,
                },
            )
        if request.url.path == ROOT + "/taxonomy":
            return httpx.Response(
                200,
                json={
                    "axes": [
                        {
                            "axis": "domain",
                            "terms": [{"key": DOMAIN, "label": "Software & Computing"}],
                        }
                    ]
                },
            )
        assert request.method == "POST" and request.url.path in (ROOT, APPEND)
        return httpx.Response(
            status, json=BENCH if status < 400 else {"detail": "name already taken"}
        )

    seen = mock_platform(monkeypatch, handler)
    for i in range(len(tasks)):
        make_task(tmp_path / f"task-{i}")
    result = runner.invoke(
        app, ["push", str(tmp_path), "--benchmark", "Field Notes", *options]
    )
    return result, [r for r in seen if r.url.path.startswith(ROOT)]


def test_create_with_unique_versions_and_most_frequent_labels(tmp_path, monkeypatch):
    """Repeated uploads count once and the first batch belongs in the create."""
    first = task(1, "engineering")
    result, requests = push(tmp_path, monkeypatch, [first, first, task(2), task(3)])
    assert result.exit_code == 0, result.output
    assert [(r.method, r.url.path) for r in requests] == [("GET", ROOT), ("POST", ROOT)]
    assert json.loads(requests[-1].content) == {
        "name": "Field Notes",
        "visibility": "private",
        "domain_keys": [DOMAIN],
        "capability_keys": [CAPABILITY],
        "tasks": [reference(i) for i in (1, 2, 3)],
    }
    assert f"https://ge.test/benchmarks/custom/{BENCH['benchmark_id']}" in result.output


def test_append_exact_name_on_later_page(tmp_path, monkeypatch):
    """Reuse an existing collection without changing labels or other members."""
    result, requests = push(
        tmp_path,
        monkeypatch,
        [task(1, None)],
        existing=[
            {**BENCH, "name": "Field notes", "benchmark_id": str(UUID(int=17))},
            BENCH,
        ],
        status=200,
    )
    assert result.exit_code == 0, result.output
    assert [r.url.path for r in requests] == [ROOT, ROOT, APPEND]
    assert json.loads(requests[-1].content) == {"tasks": [reference(1)]}


def test_missing_labels_explain_retry(tmp_path, monkeypatch):
    """Name the missing flags and their available keys after a private upload."""
    result, requests = push(tmp_path, monkeypatch, [task(1, None)])
    assert result.exit_code == 1, result.output
    assert (
        "--benchmark-domain" in result.output
        and "--benchmark-capability" in result.output
    )
    assert DOMAIN in result.output
    assert all(r.method == "GET" for r in requests)


def test_explicit_creation_labels(tmp_path, monkeypatch):
    """Tasks without taxonomy can seed any named benchmark."""
    result, requests = push(
        tmp_path,
        monkeypatch,
        [task(1, None)],
        "--benchmark-domain",
        DOMAIN,
        "--benchmark-capability",
        CAPABILITY,
    )
    assert result.exit_code == 0, result.output
    body = json.loads(requests[-1].content)
    assert body["domain_keys"] == [DOMAIN] and body["capability_keys"] == [CAPABILITY]


def test_failed_upload_skips_membership(tmp_path, monkeypatch):
    """Never add half a collection when a task is refused."""
    result, requests = push(
        tmp_path, monkeypatch, [task(1), {**task(2), "contributor_id": "other"}]
    )
    assert result.exit_code == 1, result.output
    assert "1 of 2 refused" in result.output and "Skipped benchmark" in result.output
    assert requests == []


def test_benchmark_failure_preserves_uploads(tmp_path, monkeypatch):
    """Distinguish a failed create from a failed upload."""
    result, _ = push(tmp_path, monkeypatch, [task(1)], status=409)
    assert result.exit_code == 1, result.output
    assert "name already taken" in result.output and "My Tasks" in result.output


def test_public_name_is_not_a_private_destination(tmp_path, monkeypatch):
    """Avoid sending private tasks to an already published benchmark."""
    result, requests = push(
        tmp_path, monkeypatch, [task(1)], existing=[{**BENCH, "visibility": "public"}]
    )
    assert result.exit_code == 1, result.output
    assert "public" in result.output and all(r.method == "GET" for r in requests)


def test_batches_create_then_append():
    """A collection can span more than one API request."""
    writes = []

    def handler(request):
        """Record the create and append bodies."""
        if request.method == "GET":
            return httpx.Response(
                200, json={"items": [], "total": 0, "limit": 50, "offset": 0}
            )
        writes.append((request.url.path, json.loads(request.content)["tasks"]))
        return httpx.Response(200, json=BENCH)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        _push.to_benchmark(
            _push.load_login(),
            http,
            "Field Notes",
            [task(i) for i in range(1, 1002)],
            None,
            None,
        )
    assert writes == [
        (ROOT, [reference(i) for i in range(1, 1001)]),
        (APPEND, [reference(1001)]),
    ]
