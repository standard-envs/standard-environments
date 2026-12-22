"""The GitHub Actions record authorizing hosted image reuse."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest
from hosted_image_test_support import _load as _load_builder

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "hosted_build_record.py"


def _load():
    """Load the workflow's reader without invoking its command line."""
    spec = importlib.util.spec_from_file_location("hosted_build_record", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record():
    """Return the producer, artifact and uploaded envelope for attempt two."""
    run = {
        "id": 14,
        "head_sha": "c" * 40,
        "run_attempt": 2,
        "path": ".github/workflows/build-images.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_repository": {"full_name": "owner/ge"},
        "conclusion": "success",
    }
    rows = [
        {
            "image": "web",
            "tag": "us-east1-docker.pkg.dev/p/ge/web:content-" + "a" * 64,
            "ref": "us-east1-docker.pkg.dev/p/ge/web@sha256:" + "b" * 64,
            "commit": "c" * 40,
            "build_source": "b" * 40,
        }
    ]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(
            "hosted-image-build.json", json.dumps({"run_attempt": 2, "images": rows})
        )
    blob = archive.getvalue()
    artifact = {
        "id": 38,
        "created_at": "2026-11-21T19:00:00Z",
        "name": "hosted-image-build",
        "workflow_run": {"id": 14},
        "expired": False,
        "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
    }
    return run, artifact, blob, rows


def test_an_intervening_noop_build_keeps_the_preceding_image_record(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A later successful hosted-only Build has no artifact and cannot hide a hit."""
    module = _load()
    run, artifact, blob, rows = _record()
    noop = {**run, "id": 15, "run_attempt": 1}
    called = []
    responses = {
        "workflows/build-images.yml/runs?"
        "branch=main&event=workflow_run&status=success&per_page=1": {
            "workflow_runs": [noop]
        },
        "runs/15/artifacts?name=hosted-image-build-1": {"artifacts": []},
        "artifacts?name=hosted-image-build": [{"artifacts": [artifact]}],
        "runs/14": run,
    }

    def api(repository: str, path: str, **kwargs) -> bytes:
        """Provide the no-op run only if the reader still selects workflows first."""
        assert repository == "owner/ge"
        called.append((path, kwargs))
        return (
            blob if path == "artifacts/38/zip" else json.dumps(responses[path]).encode()
        )

    monkeypatch.setattr(module, "_api", api)
    selected = module.previous_build("owner/ge")
    assert selected == rows
    record = tmp_path / "verified-build.json"
    record.write_text(json.dumps(selected))
    builder = _load_builder()
    assert builder.recorded_build(
        record,
        "us-east1-docker.pkg.dev/p/ge/web",
        "us-east1-docker.pkg.dev/p/ge/web:content-" + "a" * 64,
        "c" * 40,
        None,
    ) == ("us-east1-docker.pkg.dev/p/ge/web@sha256:" + "b" * 64, "b" * 40)
    assert called == [
        ("artifacts?name=hosted-image-build", {"paginate": True}),
        ("runs/14", {}),
        ("artifacts/38/zip", {}),
    ]


@pytest.mark.parametrize(
    ("case", "reads"),
    [
        ("valid", 3),
        ("dispatch", 3),
        ("missing", 1),
        ("old_name", 1),
        ("expired", 1),
        ("damaged", 3),
        ("foreign", 2),
        ("wrong_workflow", 2),
        ("failed", 2),
        ("wrong_branch", 2),
        ("wrong_event", 2),
        ("wrong_run", 2),
        ("wrong_attempt", 3),
    ],
)
def test_only_a_verified_main_build_record_is_used(case, reads, monkeypatch) -> None:
    """An absent or inadmissible record returns no cache entries and retries nothing."""
    module = _load()
    run, artifact, blob, rows = _record()
    if case == "foreign":
        run["head_repository"] = {"full_name": "fork/ge"}
    elif case == "wrong_workflow":
        run["path"] = ".github/workflows/ci.yml"
    elif case == "failed":
        run["conclusion"] = "failure"
    elif case == "wrong_branch":
        run["head_branch"] = "feature"
    elif case == "dispatch":
        run["event"] = "workflow_dispatch"
    elif case == "wrong_event":
        run["event"] = "push"
    elif case == "wrong_run":
        run["id"] = 15
    elif case == "wrong_attempt":
        run["run_attempt"] = 3
    artifact["expired"] = case == "expired"
    if case == "old_name":
        artifact["name"] = "hosted-image-build-2"
    responses = {
        "artifacts?name=hosted-image-build": json.dumps(
            [{"artifacts": [] if case == "missing" else [artifact]}]
        ).encode(),
        "runs/14": json.dumps(run).encode(),
        "artifacts/38/zip": b"different bytes" if case == "damaged" else blob,
    }
    called = []

    def api(repository: str, path: str, **kwargs) -> bytes:
        """Return only the expected API responses in order."""
        assert repository == "owner/ge"
        called.append(path)
        return responses[path]

    monkeypatch.setattr(module, "_api", api)
    expected = rows if case in ("valid", "dispatch") else []
    assert module.previous_build("owner/ge") == expected
    assert called == list(responses)[:reads]


def test_the_newest_eligible_artifact_can_follow_other_producers_and_pages(monkeypatch):
    """One listing traverses retained records without a workflow-history cutoff."""
    module = _load()
    run, artifact, blob, rows = _record()
    newer = {
        **artifact,
        "id": 40,
        "created_at": "2026-11-21T20:00:00Z",
        "workflow_run": {"id": 16},
    }
    older = {
        **artifact,
        "id": 41,
        "created_at": "2026-11-21T18:00:00Z",
        "workflow_run": {"id": 10},
    }
    called = []
    responses = {
        "artifacts?name=hosted-image-build": [
            {"artifacts": [newer]},
            {"artifacts": [older, artifact]},
        ],
        "runs/16": {**run, "id": 16, "conclusion": "cancelled"},
        "runs/14": run,
    }

    def api(repository: str, path: str, **kwargs) -> bytes:
        """Reject an extra producer read or any repeated read."""
        assert repository == "owner/ge" and path not in called
        called.append(path)
        return (
            blob if path == "artifacts/38/zip" else json.dumps(responses[path]).encode()
        )

    monkeypatch.setattr(module, "_api", api)
    assert module.previous_build("owner/ge") == rows
    assert called == [*responses, "artifacts/38/zip"]


def test_the_artifact_listing_follows_pages_without_repeating_a_snapshot(monkeypatch):
    """gh consumes each linked page once and groups the responses for selection."""
    import subprocess

    module = _load()
    called = []

    def command(argv, **kwargs):
        """Capture the actual listing command instead of replacing the API helper."""
        called.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'[{"artifacts": []}]')

    monkeypatch.setattr(module.subprocess, "run", command)
    assert module.previous_build("owner/ge") == []
    assert called == [
        [
            "gh",
            "api",
            "repos/owner/ge/actions/artifacts?name=hosted-image-build",
            "--paginate",
            "--slurp",
        ]
    ]


def test_the_workflow_records_its_attempt_under_the_stable_artifact_name(tmp_path):
    """The uploaded JSON matches the reader's envelope, including a rerun attempt."""
    import os
    import subprocess

    import yaml

    workflow = SCRIPT.parent.parent / ".github/workflows/build-images.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["build"]["steps"]
    upload = next(
        step
        for step in steps
        if step.get("name") == "Retain the hosted image build record"
    )
    assert upload["with"]["name"] == "hosted-image-build"
    assert upload["with"]["overwrite"] is True
    build = next(
        step
        for step in steps
        if step.get("name") == "Build and push the release images for this commit"
    )
    assemble = build["run"][build["run"].index("jq -s ") :]
    rows = tmp_path / "rows"
    rows.mkdir()
    row = _record()[3][0]
    (rows / "web.json").write_text(json.dumps(row))
    subprocess.run(
        ["bash", "-euc", 'rows="$RUNNER_TEMP/rows"\n' + assemble],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "GITHUB_RUN_ATTEMPT": "3"},
        check=True,
    )
    assert json.loads((tmp_path / "hosted-image-build.json").read_text()) == {
        "run_attempt": 3,
        "images": [row],
    }
