"""Filing a plugin run: the report layer the run's container stored becomes the
analysis, or the analysis records why there is none, with the CLI's token counts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
)
from ge_api.services import plugin_results
from ge_api.services.plugin_results import file_plugin_result
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.layer_manifest import LayerEntry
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


def _a_token() -> str:
    """A string shaped like one of this deployment's platform keys."""
    from ge_core.config import get_settings

    return f"{get_settings().identity.api_key_prefix}a1b2c3d4e5f6.{'x' * 24}"


def test_an_error_that_looks_like_a_credential_is_recognized() -> None:
    """A plain failure is not a credential; a failure carrying a platform-key shape is,
    so the same scan that guards uploads guards what a reader sees."""
    from ge_api.services import plugin_results

    assert plugin_results._looks_like_a_credential("the CLI exited 1") is False
    assert plugin_results._looks_like_a_credential(f"boom {_a_token()}") is True


def test_a_credential_in_an_error_is_replaced_before_it_is_shown() -> None:
    """The upload check's refusal is reused here: an error naming a key is replaced by
    a generic line, and every other error is shown as it came."""
    from ge_api.services import plugin_results

    assert plugin_results._public_error("the CLI exited 1") == "the CLI exited 1"
    assert plugin_results._public_error(f"boom {_a_token()}") == (
        "the plugin run failed; its error looked like a credential"
    )


def test_a_failed_outcome_shows_only_the_public_error() -> None:
    """A failed run keeps its status and the redacted error, so filing shows no key."""
    from ge_api.services import plugin_results

    failed = plugin_results._failed(f"boom {_a_token()}")
    assert failed.status is plugin_results.AnalysisStatus.FAILED
    assert failed.error == "the plugin run failed; its error looked like a credential"
    assert plugin_results._failed("the CLI exited 1").error == "the CLI exited 1"


def _a_report_token() -> str:
    """A path that carries one of this deployment's platform-key shapes."""
    from ge_core.config import get_settings

    return f"reports/{get_settings().identity.api_key_prefix}a1b2c3d4e5f6.{'x' * 24}.md"


async def test_an_outcome_reads_cancelled_failed_and_ready(monkeypatch) -> None:
    """Cancelled is cancelled; no result, a failed CLI, a missing report and a
    credential-shaped path each fail with their reason; a good report records ready."""
    from ge_api.services.analyses import ENTRY_FILE

    assert await plugin_results._outcome(
        None, ExecutionState.CANCELLED, None, None
    ) == plugin_results._Outcome(plugin_results.AnalysisStatus.CANCELLED)
    assert (
        await plugin_results._outcome(None, ExecutionState.FAILED, "boom", None)
    ).error == "boom"
    failed = await plugin_results._outcome(
        None, ExecutionState.SUCCEEDED, None, PluginResult(exit_code=2, error="bad")
    )
    assert (failed.status, failed.error) == (
        plugin_results.AnalysisStatus.FAILED,
        "bad",
    )
    missing = await plugin_results._outcome(
        None, ExecutionState.SUCCEEDED, None, PluginResult(exit_code=0)
    )
    assert missing.error == "report folder missing"

    async def entries(_storage, _digest):
        """A report whose only file's path carries a key."""
        return [LayerEntry(_a_report_token())]

    monkeypatch.setattr(plugin_results, "_report_entries", entries)
    credential_path = await plugin_results._outcome(
        object(), ExecutionState.SUCCEEDED, None, PluginResult(exit_code=0, report="r")
    )
    assert credential_path.status is plugin_results.AnalysisStatus.FAILED
    assert credential_path.error == (
        "a report file's path looks like it holds a credential"
    )

    ready = plugin_results._Outcome(
        plugin_results.AnalysisStatus.READY, manifest_digest="sha256:d"
    )

    report = [LayerEntry(ENTRY_FILE)]
    delegated: list[tuple[str, list[LayerEntry]]] = []

    async def files(_storage, _digest):
        """A report that holds the entry file."""
        return report

    async def readable(_storage, entries):
        """The report's files can be read."""
        delegated.append(("readable", entries))

    async def record(_storage, entries):
        """The report's manifest, stored."""
        delegated.append(("record", entries))
        return ready

    monkeypatch.setattr(plugin_results, "_report_entries", files)
    monkeypatch.setattr(plugin_results, "check_written_files", readable)
    monkeypatch.setattr(plugin_results, "_record", record)
    outcome = await plugin_results._outcome(
        object(),
        ExecutionState.SUCCEEDED,
        None,
        PluginResult(exit_code=0, report="r"),
    )
    assert delegated == [("readable", report), ("record", report)]
    assert outcome.status is plugin_results.AnalysisStatus.READY


async def test_a_recorded_report_needs_its_entry_file_and_counts_its_folders(
    monkeypatch,
) -> None:
    """A report without its entry file is refused; an unreadable one is refused; a
    good one stores a manifest that lists its files and their folders."""
    from ge_api.services.analyses import ENTRY_FILE
    from ge_api.services.task_tree import TaskFileUnsupported
    from ge_core.layer_manifest import decode_layer_manifest

    with pytest.raises(plugin_results.ReportRefused, match=f"has no {ENTRY_FILE}"):
        await plugin_results._record(object(), [LayerEntry("results.csv")])

    async def unreadable(_storage, _files):
        """A file a reader cannot open."""
        raise TaskFileUnsupported("a file is too large to read")

    monkeypatch.setattr(plugin_results, "check_report_readable", unreadable)
    with pytest.raises(plugin_results.ReportRefused, match="too large"):
        await plugin_results._record(
            object(), [LayerEntry(ENTRY_FILE, "sha256:x", 4, mode=0o644)]
        )

    stored: dict[str, object] = {}

    class Storage:
        """The content store, keeping the manifest body."""

        async def put_bytes(self, body: bytes, content_type: str | None = None):
            """Keep the encoded manifest."""
            stored["body"], stored["type"] = body, content_type
            return SimpleNamespace(digest="sha256:" + "d" * 64)

    async def readable(_storage, _files):
        """Every file can be read."""

    monkeypatch.setattr(plugin_results, "check_report_readable", readable)
    files = [
        LayerEntry(ENTRY_FILE, "sha256:" + "1" * 64, 4, mode=0o644),
        LayerEntry("sub/report.md", "sha256:" + "2" * 64, 6, mode=0o644),
    ]

    outcome = await plugin_results._record(Storage(), files)

    assert outcome.status is plugin_results.AnalysisStatus.READY
    assert (outcome.file_count, outcome.unpacked_bytes) == (2, 10)
    assert outcome.manifest_digest == "sha256:" + "d" * 64
    entries = decode_layer_manifest(stored["body"])
    assert {entry.path for entry in entries if entry.directory} == {"sub"}
    assert {entry.path for entry in entries if not entry.directory} == {
        ENTRY_FILE,
        "sub/report.md",
    }


async def test_filing_a_result_sets_the_columns_or_leaves_a_filed_run_alone(
    monkeypatch,
) -> None:
    """A queued run takes the outcome's status, error, manifest and token counts; an
    already-filed run keeps its row and has its trees and usage retained."""
    report_files = (LayerEntry("SUMMARY.md", "sha256:" + "3" * 64, 4, mode=0o644),)
    ready = plugin_results._Outcome(
        plugin_results.AnalysisStatus.READY,
        manifest_digest="sha256:d",
        file_count=2,
        files=report_files,
    )

    async def outcome(*_args, **_kwargs):
        """The run's worked-out outcome."""
        return ready

    recorded, notified = [], []

    async def records(_session, analysis_id, files):
        """Record the report's files."""
        recorded.append((analysis_id, files))

    async def notifies(_session, *, analysis_ids):
        """Wake the pages that show the run."""
        notified.extend(analysis_ids)

    monkeypatch.setattr(plugin_results, "_outcome", outcome)
    monkeypatch.setattr(plugin_results, "record_analysis_files", records)
    monkeypatch.setattr(plugin_results, "notify_benchmark_analyses", notifies)
    session = AsyncMock()
    analysis = SimpleNamespace(
        analysis_id="a",
        status=plugin_results.AnalysisStatus.QUEUED,
        round_id=None,
        ended_at=None,
    )
    session.scalar.return_value = analysis
    result = PluginResult(
        exit_code=0,
        report="sha256:r",
        usage={"input_tokens": 3, "cached_input_tokens": 1},
        outcome={"label": "fixed"},
    )

    filed = await plugin_results.file_plugin_result(
        session,
        object(),
        "a",
        state=ExecutionState.SUCCEEDED,
        message=None,
        result=result,
    )

    assert filed is analysis
    assert (analysis.status, analysis.error) == (
        plugin_results.AnalysisStatus.READY,
        None,
    )
    assert analysis.manifest_digest == "sha256:d"
    assert (analysis.input_tokens, analysis.cached_input_tokens) == (3, 1)
    assert analysis.output_tokens is None
    assert recorded == [("a", report_files)]
    assert notified == ["a"]
    assert session.flush.await_count == 1
    assert session.execute.await_count == 1
    statement = session.execute.await_args.args[0]
    where = statement.whereclause
    assert where.operator is operators.eq
    assert (where.left.name, where.right.value) == ("analysis_id", "a")
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert "analysis_events.analysis_id = " in compiled
    bound = {
        column.name: parameter.value for column, parameter in statement._values.items()
    }
    assert bound == {"outcome": {"label": "fixed"}}

    retained, discarded = [], []

    async def remembered(_session, trees):
        """Remember the trees a discarded filing owned."""
        discarded.append(trees)

    async def retained_usage(_session, analysis_id, usage):
        """Retain the usage a finished run reported."""
        retained.append((analysis_id, usage))

    monkeypatch.setattr(plugin_results, "remember_deleted_analysis_trees", remembered)
    monkeypatch.setattr(plugin_results, "retain_final_usage", retained_usage)
    ended = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
    session.reset_mock()
    analysis.status = plugin_results.AnalysisStatus.READY
    analysis.ended_at = ended
    late = PluginResult(exit_code=1, error="late", report="sha256:late")

    again = await plugin_results.file_plugin_result(
        session,
        object(),
        "a",
        state=ExecutionState.FAILED,
        message="late",
        result=late,
    )

    assert again is analysis
    assert (analysis.status, analysis.ended_at, analysis.error) == (
        plugin_results.AnalysisStatus.READY,
        ended,
        None,
    )
    assert retained == [("a", late.usage)]
    assert discarded == [{"sha256:d", "sha256:late"}]
    assert session.flush.await_count == 0
