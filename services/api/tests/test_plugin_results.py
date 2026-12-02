"""Filing a plugin run: the report layer the run's container stored becomes the
analysis, or the analysis records why there is none, with the CLI's token counts."""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from unittest import mock
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    AnalysisEvent,
    AnalysisUsageFinalization,
    DeletedAnalysisTree,
)
from ge_api.services.plugin_results import file_plugin_result
from ge_core import plugin_exec
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.plugin_exec import PluginResult, store_report
from ge_core.run_plugins import plugin

REPO = Path(__file__).resolve().parents[3]
PLUGINS = REPO / "packages" / "plugins"
REPORT = {
    "SUMMARY.md": b"# Run analysis\n",
    "results.csv": b"task,outcome\nwidget,failed\n",
    "sections/coding/tasks/widget.md": b"# widget\n",
}
USAGE = {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 90}
LEAKED_KEY = "sk-ant-api03-" + "A9x_Kd3Qw8Ex2mZ" * 6


async def _paths(session, analysis: Analysis) -> set[str]:  # noqa: ANN001
    """The paths recorded as the analysis's file rows."""
    from ge_api.db.tables import AnalysisFile

    found = await session.scalars(
        sa.select(AnalysisFile.path).where(
            AnalysisFile.analysis_id == analysis.analysis_id
        )
    )
    return set(found)


async def _queued(session) -> Analysis:  # noqa: ANN001
    """A queued run-analysis launch on chosen jobs."""
    from test_trial_artifacts_api import RUNNER

    analysis = Analysis(
        target_kind=AnalysisTarget.JOBS,
        producer="run-analysis@0.3.0",
        submitted_by=RUNNER,
        status=AnalysisStatus.QUEUED,
        agent="codex",
    )
    session.add(analysis)
    await session.flush()
    return analysis


async def _stored(api_app, tmp_path: Path, report: dict[str, bytes]) -> str | None:  # noqa: ANN001
    """*report* written to a report folder beside the plugin's downloads, stored as the
    run's container stores it (`plugin_exec.store_report`)."""
    out = tmp_path / "analysis"
    for path, data in {**report, "raw/job/widget/a/agent/trace.json": b"{}"}.items():
        (out / path).parent.mkdir(parents=True, exist_ok=True)
        (out / path).write_bytes(data)
    found = plugin("run-analysis", PLUGINS)
    return await store_report(found, out, api_app.state.services.storage)


async def _file(
    session,  # noqa: ANN001
    api_app,  # noqa: ANN001
    analysis_id: UUID,
    *,
    state: ExecutionState = ExecutionState.SUCCEEDED,
    message: str | None = None,
    result: PluginResult | None,
) -> Analysis | None:
    """File the run the way the worker does when its execution ends."""
    return await file_plugin_result(
        session,
        api_app.state.services.storage,
        analysis_id,
        state=state,
        message=message,
        result=result,
    )


def _uncapped() -> AbstractContextManager:
    """The container's per-file cap lifted, to store a layer only filing refuses."""
    return mock.patch.object(plugin_exec, "report_file_limit", return_value=1 << 40)


async def _filed(session, api_app, tmp_path: Path, report: dict[str, bytes]):  # noqa: ANN001, ANN202
    """A queued analysis filed from a finished run that stored *report*."""
    analysis = await _queued(session)
    digest = await _stored(api_app, tmp_path, report)
    await _file(
        session,
        api_app,
        analysis.analysis_id,
        result=PluginResult(exit_code=0, report=digest, usage=USAGE),
    )
    return analysis


















async def test_filing_takes_a_report_past_64_mib(tmp_path: Path) -> None:
    """Owner, 2026-10-21 (PR 1139): filing sets no byte total on a report; only the
    per-file caps a reader opens under apply."""
    from ge_api.services import plugin_results
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, encode_layer_manifest

    storage = LocalFileStorage(tmp_path / "cas")
    blob = await storage.put_bytes(b"x")
    size = 2 * 1024 * 1024
    files = [
        LayerEntry(f"a-{n}.md", blob.digest, size, mode=REGULAR_MODE) for n in range(40)
    ]
    digest = (await storage.put_bytes(encode_layer_manifest(files))).digest

    entries = await plugin_results._report_entries(storage, digest)

    assert sum(entry.size or 0 for entry in entries) == 40 * size
















@pytest.mark.parametrize(
    "body,valid",
    [
        (b'{"exit_code":0}' + b" " * (65536 - len(b'{"exit_code":0}')), True),
        (b'{"exit_code":0}' + b" " * 65536, False),
        (b"{broken", False),
    ],
)
async def test_shared_result_reader_enforces_cap_and_validation(tmp_path, body, valid):
    """API deletion and worker finish share bounded result decoding."""
    from uuid import uuid4

    from ge_api.plugin_result_files import read_plugin_result
    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.plugin_exec import result_name

    store = LocalNamedObjectStore(tmp_path / "results")
    analysis_id = uuid4()
    assert await read_plugin_result(store, analysis_id) is None
    await store.write(result_name(analysis_id), body)
    assert (await read_plugin_result(store, analysis_id) is not None) is valid


async def test_filing_takes_a_report_past_five_thousand_files(tmp_path: Path) -> None:
    """Owner, 2026-10-21 (PR 1139): one analysis file per attempt can pass 5,000
    files; a report is bounded by its bytes, so filing no longer counts files."""
    from ge_api.services import plugin_results
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, encode_layer_manifest

    storage = LocalFileStorage(tmp_path / "cas")
    blob = await storage.put_bytes(b"x")
    files = [
        LayerEntry(f"sections/a-{n}.md", blob.digest, 1, mode=REGULAR_MODE)
        for n in range(5_001)
    ]
    digest = (await storage.put_bytes(encode_layer_manifest(files))).digest

    assert len(await plugin_results._report_entries(storage, digest)) == 5_001


async def test_filing_refuses_a_report_past_the_bundle_entry_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review (PR 1139): filing keeps every bundle upload's entry limit."""
    from ge_api.services import plugin_results
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, encode_layer_manifest

    monkeypatch.setattr(plugin_results, "MAX_BUNDLE_ENTRIES", 2)
    storage = LocalFileStorage(tmp_path / "cas")
    blob = await storage.put_bytes(b"x")
    files = [
        LayerEntry(f"a-{n}.md", blob.digest, 1, mode=REGULAR_MODE) for n in range(3)
    ]
    digest = (await storage.put_bytes(encode_layer_manifest(files))).digest

    with pytest.raises(plugin_results.ReportRefused, match="more than 2 entries"):
        await plugin_results._report_entries(storage, digest)


async def test_the_readable_check_looks_each_report_file_up_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security review (PR 1139): each file was found by scanning every entry, quadratic
    once a report holds many files; each read now gets its own entry."""
    from ge_api.services import analyses
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry

    seen: list[int] = []

    async def reading(storage, entries, path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Record how many entries each read searches."""
        seen.append(len(entries))

    monkeypatch.setattr(analyses, "read_manifest_file", reading)
    files = [
        LayerEntry(f"a-{n}.md", "sha256:" + "0" * 64, 1, mode=REGULAR_MODE)
        for n in range(3)
    ]

    await analyses.check_report_readable(None, files)  # type: ignore[arg-type]

    assert seen == [1, 1, 1]


async def test_filing_counts_a_reports_folders_toward_the_entry_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 1139): the reader counts folders as entries, so filing does too."""
    from ge_api.services import plugin_results
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, encode_layer_manifest

    monkeypatch.setattr(plugin_results, "MAX_BUNDLE_ENTRIES", 2)
    storage = LocalFileStorage(tmp_path / "cas")
    blob = await storage.put_bytes(b"x")
    entries = [
        LayerEntry("deep", directory=True),
        LayerEntry("deep/a.md", blob.digest, 1, mode=REGULAR_MODE),
        LayerEntry("deep/b.md", blob.digest, 1, mode=REGULAR_MODE),
    ]
    digest = (await storage.put_bytes(encode_layer_manifest(entries))).digest

    with pytest.raises(plugin_results.ReportRefused, match="more than 2 entries"):
        await plugin_results._report_entries(storage, digest)


async def test_the_readable_check_stops_reading_after_the_first_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex (PR 1139): every file was scheduled up front and kept reading after a
    refusal; a few workers now take files in turn and stop at the first refusal."""
    from ge_api.services import analyses
    from ge_api.services.task_tree import TaskFileUnsupported
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry

    reads: list[str] = []

    async def refusing(storage, entries, path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Refuse the first file; note every read that starts."""
        reads.append(path)
        if path == "a-0.md":
            raise TaskFileUnsupported("a-0.md is not text")

    monkeypatch.setattr(analyses, "read_manifest_file", refusing)
    digest = "sha256:" + "0" * 64
    files = [LayerEntry(f"a-{n}.md", digest, 1, mode=REGULAR_MODE) for n in range(200)]

    with pytest.raises(TaskFileUnsupported):
        await analyses.check_report_readable(None, files)  # type: ignore[arg-type]

    assert len(reads) <= 32


async def test_the_readable_check_cancels_reads_in_flight_when_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (PR 1139): a refusal returned while peer readers were still reading;
    they are cancelled before the check returns, so no read outlives the refusal."""
    import asyncio

    from ge_api.services import analyses
    from ge_api.services.task_tree import TaskFileUnsupported
    from ge_core.layer_manifest import REGULAR_MODE, LayerEntry

    started: list[str] = []
    cancelled: list[str] = []

    async def slow(storage, entries, path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Refuse the first file once its peers are reading; the rest read slowly."""
        if path == "a-0.md":
            await asyncio.sleep(0)
            raise TaskFileUnsupported("a-0.md is not text")
        started.append(path)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(path)
            raise

    monkeypatch.setattr(analyses, "read_manifest_file", slow)
    digest = "sha256:" + "0" * 64
    files = [LayerEntry(f"a-{n}.md", digest, 1, mode=REGULAR_MODE) for n in range(6)]

    with pytest.raises(TaskFileUnsupported):
        await asyncio.wait_for(analyses.check_report_readable(None, files), 5)  # type: ignore[arg-type]

    assert started
    assert sorted(cancelled) == sorted(started)


