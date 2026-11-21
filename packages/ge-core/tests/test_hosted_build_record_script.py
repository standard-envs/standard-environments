"""The GitHub Actions record authorizing hosted image reuse."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "hosted_build_record.py"


@pytest.mark.parametrize(
    ("case", "reads"),
    [
        ("valid", 3),
        ("missing", 2),
        ("expired", 2),
        ("damaged", 3),
        ("foreign", 1),
        ("wrong_workflow", 1),
        ("failed", 1),
    ],
)
def test_only_a_verified_main_build_record_is_used(case, reads, monkeypatch) -> None:
    """An absent or inadmissible record returns no cache entries and retries nothing."""
    spec = importlib.util.spec_from_file_location("hosted_build_record", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = "owner/ge"
    run = {
        "id": 14,
        "run_attempt": 2,
        "path": ".github/workflows/build-images.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_repository": {"full_name": repo},
        "conclusion": "success",
    }
    if case == "foreign":
        run["head_repository"] = {"full_name": "fork/ge"}
    elif case == "wrong_workflow":
        run["path"] = ".github/workflows/ci.yml"
    elif case == "failed":
        run["conclusion"] = "failure"
    rows = [{"image": "web", "tag": "r/ge/web:content-a", "ref": "r/ge/web@sha256:b"}]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("hosted-image-build.json", json.dumps(rows))
    blob = archive.getvalue()
    artifact = {
        "id": 38,
        "name": "hosted-image-build-2",
        "workflow_run": {"id": 14},
        "expired": case == "expired",
        "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
    }
    responses = {
        "workflows/build-images.yml/runs?"
        "branch=main&event=workflow_run&status=success&per_page=1": json.dumps(
            {"workflow_runs": [run]}
        ).encode(),
        "runs/14/artifacts?name=hosted-image-build-2": json.dumps(
            {"artifacts": [] if case == "missing" else [artifact]}
        ).encode(),
        "artifacts/38/zip": b"different bytes" if case == "damaged" else blob,
    }
    called = []

    def api(repository: str, path: str) -> bytes:
        """Return only the expected API responses in order."""
        assert repository == repo
        called.append(path)
        return responses[path]

    monkeypatch.setattr(module, "_api", api)
    assert module.previous_build(repo) == (rows if case == "valid" else [])
    assert called == list(responses)[:reads]
