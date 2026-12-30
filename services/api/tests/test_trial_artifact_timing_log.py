"""`GET /trials/{id}/artifacts` logs reader and output timings on `api_request`."""

from __future__ import annotations

import itertools
import json
import logging
import tarfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest

from ge_api import performance
from ge_api.deps import (
    get_artifact_storage,
    get_current_user,
    get_lane_output_storage,
    get_object_storage,
    get_original_artifact_storage,
    get_services,
    get_session,
)
from ge_api.performance import TimedFastAPI
from ge_api.routers import trials
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, _archive_members
from ge_cli_core.file_scrub import MAX_OUTPUT_MEMBER_BYTES
from ge_core.ports.identity import Principal, Role

USER = Principal(user_id="user-contrib", role=Role.CONTRIBUTOR)
ARTIFACT_TIMING_FIELDS = (
    "artifacts_outputs",
    "artifacts_task_log",
    "artifacts_paged",
    "reader_ms",
    "outputs_manifest_ms",
    "outputs_dir_ms",
    "outputs_sniff_ms",
    "archive_scan_ms",
    "output_files_count",
    "output_archives_count",
    "output_archives_bytes",
    "output_refused_count",
)
TIMING_MS_FIELDS = (
    "reader_ms",
    "outputs_manifest_ms",
    "outputs_dir_ms",
    "outputs_sniff_ms",
    "archive_scan_ms",
)


def _app() -> TimedFastAPI:
    """Mount the trials router under `TimedFastAPI` with mocked dependencies."""
    app = TimedFastAPI()
    app.include_router(trials.router)

    @app.get("/plain")
    async def plain() -> dict[str, bool]:
        """Answer an unrelated route with no artifact listing work."""
        return {"ok": True}

    async def _user() -> Principal:
        """Return the test principal."""
        return USER

    async def _db():
        """Yield a session stand-in; the resolver is patched out."""
        yield SimpleNamespace(close=AsyncMock())

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_session] = _db
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(secrets=None)
    app.dependency_overrides[get_object_storage] = lambda: None
    app.dependency_overrides[get_artifact_storage] = lambda: None
    app.dependency_overrides[get_original_artifact_storage] = lambda: None
    app.dependency_overrides[get_lane_output_storage] = lambda: None
    return app


def _make_trial(tmp_path: Path) -> tuple[UUID, Path, int]:
    """Create a synthetic local trial with a file, directory, archive, and huge file."""
    trial_id = uuid4()
    trial_dir = tmp_path / "job" / "trial"
    (trial_dir / "agent").mkdir(parents=True)
    trajectory = trial_dir / "agent" / "trajectory.json"
    trajectory.write_bytes(b"{}")
    trajectory.chmod(0o600)

    artifacts = trial_dir / "artifacts"
    artifacts.mkdir(parents=True)
    report = artifacts / "report.txt"
    report.write_text("summary\n")
    report.chmod(0o600)

    out_dir = artifacts / "out_dir"
    out_dir.mkdir()
    nested = out_dir / "nested.txt"
    nested.write_text("nested\n")
    nested.chmod(0o600)

    archive_path = artifacts / "bundle.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        payload = b"inside archive\n"
        info = tarfile.TarInfo("inside.txt")
        info.size = len(payload)
        archive.addfile(info, BytesIO(payload))
    archive_path.chmod(0o600)

    huge = artifacts / "huge.bin"
    with huge.open("wb") as handle:
        handle.seek(MAX_OUTPUT_MEMBER_BYTES)
        handle.write(b"\x00\x01\x02\x03")
    huge.chmod(0o600)

    manifest = artifacts / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {"destination": "artifacts/report.txt", "type": "file", "status": "ok"},
                {
                    "destination": "artifacts/out_dir",
                    "type": "directory",
                    "status": "ok",
                },
                {
                    "destination": "artifacts/bundle.tar.gz",
                    "type": "file",
                    "status": "ok",
                },
                {"destination": "artifacts/huge.bin", "type": "file", "status": "ok"},
            ]
        )
    )
    manifest.chmod(0o600)
    return trial_id, trial_dir, archive_path.stat().st_size


def _api_request_line(caplog: pytest.LogCaptureFixture) -> dict[str, object]:
    """The one `api_request` JSON record emitted during this request."""
    (record,) = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
        and record.message.startswith("api_request ")
    ]
    return json.loads(record.message.removeprefix("api_request "))


def _server_timing_names(response: httpx.Response) -> list[str]:
    """Stage names present in the `server-timing` header."""
    return [
        part.split(";")[0].strip()
        for part in response.headers["server-timing"].split(",")
    ]


def _tick_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin `performance.perf_counter` to a clock advancing 10 ms per read."""
    ticks = itertools.count(0, 10)

    def clock() -> float:
        """Return the next pinned tick in seconds."""
        return next(ticks) / 1000.0

    monkeypatch.setattr(performance, "perf_counter", clock)


@pytest.mark.asyncio
async def test_artifacts_outputs_false_logs_reader_without_output_stages(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """`outputs=false&task_log=true` logs shape and `reader_ms` with zero outputs."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    _tick_clock(monkeypatch)
    trial_id, trial_dir, _ = _make_trial(tmp_path)
    resolved = ResolvedTrialArtifacts(trial_id, trial_dir, trial_dir.parent, "codex")
    monkeypatch.setattr(
        trials, "_resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/trials/{trial_id}/artifacts",
            params={"outputs": "false", "task_log": "true"},
        )
    assert response.status_code == 200
    assert _server_timing_names(response) == ["api", "db", "db_connect", "auth"]
    line = _api_request_line(caplog)
    assert line["artifacts_outputs"] is False
    assert line["artifacts_task_log"] is True
    assert line["artifacts_paged"] is False
    assert isinstance(line["reader_ms"], (int, float))
    assert line["reader_ms"] >= 10
    for field in (
        "outputs_manifest_ms",
        "outputs_dir_ms",
        "outputs_sniff_ms",
        "archive_scan_ms",
        "output_files_count",
        "output_archives_count",
        "output_archives_bytes",
        "output_refused_count",
    ):
        assert line[field] == 0
    serialized = json.dumps(line)
    for sensitive in (
        str(trial_id),
        str(trial_dir),
        "report.txt",
        "bundle.tar.gz",
        "huge.bin",
    ):
        assert sensitive not in serialized


@pytest.mark.asyncio
async def test_artifacts_outputs_true_propagates_thread_stage_timings_and_counts(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """`outputs=true` propagates worker-thread timings and counts to `api_request`."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    _tick_clock(monkeypatch)
    trial_id, trial_dir, archive_bytes = _make_trial(tmp_path)
    resolved = ResolvedTrialArtifacts(trial_id, trial_dir, trial_dir.parent, "codex")
    monkeypatch.setattr(
        trials, "_resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(f"/trials/{trial_id}/artifacts")
    assert response.status_code == 200
    assert _server_timing_names(response) == ["api", "db", "db_connect", "auth"]
    line = _api_request_line(caplog)
    assert line["artifacts_outputs"] is True
    assert line["artifacts_task_log"] is False
    assert line["artifacts_paged"] is False
    for field in TIMING_MS_FIELDS:
        value = line[field]
        assert isinstance(value, (int, float))
        assert value >= 10, f"expected {field} >= 10, got {value!r}"
    assert line["output_files_count"] == 2
    assert line["output_archives_count"] == 1
    assert line["output_archives_bytes"] == archive_bytes
    assert line["output_refused_count"] == 1
    serialized = json.dumps(line)
    for sensitive in (
        str(trial_id),
        str(trial_dir),
        "report.txt",
        "bundle.tar.gz",
        "huge.bin",
    ):
        assert sensitive not in serialized


@pytest.mark.asyncio
async def test_artifacts_paged_and_404_record_shape_without_output_scans(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """Paged requests skip outputs; 404 logs request shape and zero reader time."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    trial_id, trial_dir, _ = _make_trial(tmp_path)
    resolved = ResolvedTrialArtifacts(trial_id, trial_dir, trial_dir.parent, "codex")
    monkeypatch.setattr(
        trials, "_resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        paged = await client.get(
            f"/trials/{trial_id}/artifacts",
            params={"cursor": "0" * 64},
        )
    assert paged.status_code == 200
    paged_line = _api_request_line(caplog)
    assert paged_line["artifacts_outputs"] is True
    assert paged_line["artifacts_paged"] is True
    assert paged_line["outputs_manifest_ms"] == 0
    assert paged_line["archive_scan_ms"] == 0
    assert paged_line["output_files_count"] == 0
    assert paged_line["output_archives_count"] == 0

    caplog.clear()
    monkeypatch.setattr(
        trials, "_resolve_trial_artifacts", AsyncMock(return_value=None)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        missing = await client.get(f"/trials/{trial_id}/artifacts")
    assert missing.status_code == 404
    missing_line = _api_request_line(caplog)
    assert missing_line["artifacts_outputs"] is True
    assert missing_line["artifacts_task_log"] is False
    assert missing_line["artifacts_paged"] is False
    assert missing_line["reader_ms"] == 0


@pytest.mark.asyncio
async def test_non_artifact_routes_omit_artifact_timing_fields(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """Plain routes and preview/download helpers omit the 12 artifact timing keys."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    trial_id, trial_dir, _ = _make_trial(tmp_path)
    resolved = ResolvedTrialArtifacts(trial_id, trial_dir, trial_dir.parent, "codex")
    app = _app()

    @app.get("/scan-only")
    async def scan_only() -> dict[str, int]:
        """Simulate a preview/download route calling archive helpers."""
        from ge_api.services.trial_artifacts import _output_catalog

        entries = _output_catalog(resolved)
        archives = [entry for entry in entries if entry.kind == "output-archive"]
        for entry in archives:
            _archive_members(entry)
        return {"archives": len(archives)}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        plain = await client.get("/plain")
        assert plain.status_code == 200
        assert not set(ARTIFACT_TIMING_FIELDS) & set(_api_request_line(caplog))
        caplog.clear()
        scanned = await client.get("/scan-only")
        assert scanned.status_code == 200
        assert scanned.json() == {"archives": 1}
        assert not set(ARTIFACT_TIMING_FIELDS) & set(_api_request_line(caplog))


@pytest.mark.asyncio
async def test_artifacts_error_after_refused_retains_output_refused_count(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """An exception in `_archive_members` still logs `output_refused_count`."""
    from ge_api.services import trial_artifacts

    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    _tick_clock(monkeypatch)
    trial_id, trial_dir, archive_bytes = _make_trial(tmp_path)
    resolved = ResolvedTrialArtifacts(trial_id, trial_dir, trial_dir.parent, "codex")
    monkeypatch.setattr(
        trials, "_resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )

    def _boom(_entry: object) -> list[object]:
        """Raise after `_output_catalog` has populated `refused`."""
        raise RuntimeError("archive read boom")

    monkeypatch.setattr(trial_artifacts, "_archive_members", _boom)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(), raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get(f"/trials/{trial_id}/artifacts")
    assert response.status_code == 500
    line = _api_request_line(caplog)
    assert line["output_archives_count"] == 1
    assert line["output_archives_bytes"] == archive_bytes
    assert line["output_refused_count"] == 1
