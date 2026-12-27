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
    "archived_at": None,
    "can_edit": True,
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


def push(
    tmp_path,
    monkeypatch,
    tasks,
    *options,
    existing=(BENCH,),
    status=200,
    lookup_error=None,
):
    """Upload to a platform returning one owned benchmark per page."""
    uploads = iter(tasks)

    def handler(request):
        """Finalize each upload and serve the owner's benchmark requests."""
        if request.url.path.endswith("/uploads/s1/finalize"):
            return httpx.Response(200, json={"created": False, "task": next(uploads)})
        if request.method == "GET" and request.url.path == ROOT:
            assert not seen.opens, "opened an upload before resolving the benchmark"
            if lookup_error is not None:
                return lookup_error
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
        assert request.method == "POST" and request.url.path == APPEND
        return httpx.Response(
            status, json=BENCH if status < 400 else {"detail": "benchmark archived"}
        )

    seen = mock_platform(monkeypatch, handler)
    for i in range(len(tasks)):
        make_task(tmp_path / f"task-{i}")
    result = runner.invoke(
        app, ["push", str(tmp_path), "--benchmark", "Field Notes", *options]
    )
    if lookup_error is not None or BENCH not in existing:
        assert not seen.opens and not seen.sent
    return result, [r for r in seen if r.url.path.startswith(ROOT)]


@pytest.mark.parametrize(
    ("existing", "message"),
    [
        ([], "Field Notes"),
        ([{**BENCH, "name": "Field notes"}], "Field Notes"),
        ([{**BENCH, "visibility": "public"}], "public"),
        ([{**BENCH, "benchmark_id": None}], "Field Notes"),
        ([{**BENCH, "owner_id": "other"}], "Field Notes"),
        ([{**BENCH, "can_edit": False}], "Field Notes"),
        ([{**BENCH, "archived_at": "2026-12-01T00:00:00Z"}], "Field Notes"),
    ],
)
def test_refuse_before_upload(tmp_path, monkeypatch, existing, message):
    """A missing or unusable destination stops even a push with creation flags."""
    result, requests = push(
        tmp_path,
        monkeypatch,
        [task(1)],
        "--benchmark-domain",
        DOMAIN,
        "--benchmark-capability",
        CAPABILITY,
        existing=existing,
    )
    assert result.exit_code == 1, result.output
    assert message in result.output and "My Tasks" not in result.output
    assert [(r.method, r.url.path) for r in requests] == [("GET", ROOT)]


@pytest.mark.parametrize(
    "error",
    [httpx.Response(503, json={"detail": "busy"}), httpx.Response(200, text="invalid")],
)
def test_lookup_failure(tmp_path, monkeypatch, error):
    """Do not upload when My Benchmarks cannot be read."""
    result, requests = push(tmp_path, monkeypatch, [task(1)], lookup_error=error)
    assert result.exit_code == 1, result.output
    assert "Field Notes" in result.output and "My Tasks" not in result.output
    assert [(r.method, r.url.path) for r in requests] == [("GET", ROOT)]


def test_append_unique_versions_with_legacy_flags(tmp_path, monkeypatch):
    """Repeated uploads count once and legacy arguments cannot change labels."""
    first = task(1, "engineering")
    result, requests = push(
        tmp_path,
        monkeypatch,
        [first, first, task(2), task(3)],
        "--benchmark-domain",
        DOMAIN,
        "--benchmark-capability",
        CAPABILITY,
    )
    assert result.exit_code == 0, result.output
    assert [(r.method, r.url.path) for r in requests] == [
        ("GET", ROOT),
        ("POST", APPEND),
    ]
    assert json.loads(requests[-1].content) == {
        "tasks": [reference(i) for i in (1, 2, 3)]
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


def test_failed_upload_skips_membership(tmp_path, monkeypatch):
    """Never add half a collection when a task is refused."""
    result, requests = push(
        tmp_path, monkeypatch, [task(1), {**task(2), "contributor_id": "other"}]
    )
    assert result.exit_code == 1, result.output
    assert "1 of 2 refused" in result.output and "Skipped benchmark" in result.output
    assert [(r.method, r.url.path) for r in requests] == [("GET", ROOT)]


def test_benchmark_failure_preserves_uploads(tmp_path, monkeypatch):
    """Distinguish a failed append from a failed upload."""
    result, _ = push(tmp_path, monkeypatch, [task(1)], status=409)
    assert result.exit_code == 1, result.output
    assert "benchmark archived" in result.output and "My Tasks" in result.output


def test_batches_append_to_resolved_id():
    """A collection can span more than one API request."""
    writes = []

    def handler(request):
        """Return a different ID to catch accidental redirection of later batches."""
        writes.append((request.url.path, json.loads(request.content)["tasks"]))
        return httpx.Response(200, json={**BENCH, "benchmark_id": str(UUID(int=10))})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        link = _push.to_benchmark(
            _push.load_login(),
            http,
            UUID(BENCH["benchmark_id"]),
            [task(i) for i in range(1, 1002)],
        )
    assert link == f"https://ge.test/benchmarks/custom/{BENCH['benchmark_id']}"
    assert writes == [
        (APPEND, [reference(i) for i in range(1, 1001)]),
        (APPEND, [reference(1001)]),
    ]
