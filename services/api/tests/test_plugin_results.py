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


async def test_a_finished_run_files_its_report_and_its_token_counts(
    session, users, tmp_path: Path, api_app
) -> None:
    """The report's files land on the analysis by path; the downloads do not; the
    CLI's token counts and the end time are recorded."""
    analysis = await _filed(session, api_app, tmp_path, REPORT)

    files = await _paths(session, analysis)
    assert analysis.status == AnalysisStatus.READY
    assert files == set(REPORT)
    assert analysis.file_count == len(REPORT)
    assert (
        analysis.input_tokens,
        analysis.cached_input_tokens,
        analysis.output_tokens,
    ) == (1200, 800, 90)
    assert analysis.ended_at is not None


async def test_a_run_without_its_report_fails_naming_it(
    session, users, tmp_path: Path, api_app
) -> None:
    """A run that exited 0 without writing the report folder is a failed analysis."""
    analysis = await _filed(session, api_app, tmp_path, {})

    assert (analysis.status, analysis.error) == (
        AnalysisStatus.FAILED,
        "report folder missing",
    )


async def test_a_report_without_its_summary_or_past_a_files_limit_fails(
    session, users, tmp_path: Path, api_app
) -> None:
    """The upload's limits hold for a filed report: SUMMARY.md, and 2 MiB a file,
    even for a layer the container's own caps did not stop."""
    with _uncapped():
        big = await _filed(
            session,
            api_app,
            tmp_path / "big",
            {**REPORT, "results.csv": b"x" * (2 * 1024 * 1024 + 1)},
        )
    bare = await _filed(session, api_app, tmp_path / "bare", {"results.csv": b"a\n"})

    assert (big.status, big.error) == (
        AnalysisStatus.FAILED,
        "a report file is past the 2 MiB a reader can open",
    )
    assert (bare.status, bare.error) == (
        AnalysisStatus.FAILED,
        "the report has no SUMMARY.md",
    )


async def test_failed_exited_and_cancelled_runs_are_recorded_as_such(
    session, users, tmp_path: Path, api_app
) -> None:
    """An execution that failed keeps Cloud Run's reason, a CLI that exited non-zero
    keeps its own words, and a cancelled one is cancelled; none holds a report."""
    died = await _queued(session)
    exited = await _queued(session)
    cancelled = await _queued(session)

    await _file(
        session,
        api_app,
        died.analysis_id,
        state=ExecutionState.FAILED,
        message="Task failed with exit code: 137",
        result=None,
    )
    await _file(
        session,
        api_app,
        exited.analysis_id,
        result=PluginResult(exit_code=2, error="model not found", usage=USAGE),
    )
    await _file(
        session,
        api_app,
        cancelled.analysis_id,
        state=ExecutionState.CANCELLED,
        result=None,
    )

    assert (died.status, died.error) == (
        AnalysisStatus.FAILED,
        "Task failed with exit code: 137",
    )
    assert (exited.status, exited.error, exited.output_tokens) == (
        AnalysisStatus.FAILED,
        "model not found",
        90,
    )
    assert cancelled.status == AnalysisStatus.CANCELLED
    assert {
        died.manifest_digest,
        exited.manifest_digest,
        cancelled.manifest_digest,
    } == {None}


async def test_a_filed_or_cancelled_analysis_is_left_as_it_is(
    session, users, tmp_path: Path, api_app
) -> None:
    """Filing runs once: a second end, or an end after the launcher cancelled, changes
    nothing recorded."""
    analysis = await _filed(session, api_app, tmp_path, REPORT)
    digest = analysis.manifest_digest
    cancelled = await _queued(session)
    cancelled.status = AnalysisStatus.CANCELLED

    await _file(
        session,
        api_app,
        analysis.analysis_id,
        state=ExecutionState.FAILED,
        result=None,
    )
    await _file(
        session,
        api_app,
        cancelled.analysis_id,
        result=PluginResult(exit_code=0, report=digest, usage=USAGE),
    )

    assert (analysis.status, analysis.manifest_digest) == (AnalysisStatus.READY, digest)
    assert (cancelled.status, cancelled.manifest_digest) == (
        AnalysisStatus.CANCELLED,
        None,
    )

    final = await session.get(AnalysisUsageFinalization, cancelled.analysis_id)
    assert final is not None
    assert (final.input_tokens, final.cached_input_tokens, final.output_tokens) == (
        1200,
        800,
        90,
    )


async def test_a_run_with_no_report_fails_with_what_the_agent_said(
    session, users, api_app
) -> None:
    """A clean exit that wrote nothing is filed with the agent's last words, so the
    analysis page says why rather than only that the report is missing."""
    analysis = await _queued(session)

    await _file(
        session,
        api_app,
        analysis.analysis_id,
        result=PluginResult(exit_code=0, error="No inputs under the skill."),
    )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error == "No inputs under the skill."


async def test_a_report_holding_a_credential_fails_unpublished(
    session, users, tmp_path: Path, api_app
) -> None:
    """A filed report passes the byte check an uploaded one does, so a key the agent
    echoed into it never reaches the analysis's readers."""
    leaked = f"ANTHROPIC_API_KEY={LEAKED_KEY}\n".encode()
    analysis = await _filed(
        session, api_app, tmp_path, {**REPORT, "SUMMARY.md": b"# Summary\n\n" + leaked}
    )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.manifest_digest is None
    assert analysis.error is not None and "SUMMARY.md" in analysis.error


async def test_a_scan_that_runs_out_of_time_fails_the_analysis(
    session, users, tmp_path: Path, api_app, monkeypatch
) -> None:
    """Any refusal from the byte check ends the analysis failed; none escapes filing
    and leaves it queued."""
    from ge_api.services import plugin_results
    from ge_api.services.upload_secrets import UploadRefused

    async def spent(storage, entries):  # noqa: ANN001, ANN202
        """The scan's time budget runs out."""
        raise UploadRefused("the credential check ran out of time")

    monkeypatch.setattr(plugin_results, "check_written_files", spent)
    analysis = await _filed(session, api_app, tmp_path, REPORT)

    assert (analysis.status, analysis.error) == (
        AnalysisStatus.FAILED,
        "the credential check ran out of time",
    )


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


async def test_a_summary_that_cannot_be_read_fails_the_analysis(
    session, users, tmp_path: Path, api_app
) -> None:
    """The entry file passes the read an uploaded one does, so a ready analysis never
    links to a summary its page cannot open."""
    analysis = await _filed(
        session, api_app, tmp_path, {**REPORT, "SUMMARY.md": b"\xff\xfe\x00 binary"}
    )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.manifest_digest is None


async def test_a_credential_in_a_report_path_fails_the_analysis(
    session, users, tmp_path: Path, api_app
) -> None:
    """Path names are checked as well as bytes, and the refusal never repeats them."""
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        {**REPORT, f"sections/{LEAKED_KEY}/proof.md": b"# proof\n"},
    )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and LEAKED_KEY not in analysis.error


async def test_a_failed_run_error_holding_a_credential_is_withheld(
    session, users, tmp_path: Path, api_app
) -> None:
    """A round analysis's error is readable by every signed-in user, so a CLI's error
    that looks like it holds a credential is replaced."""
    analysis = await _queued(session)

    await _file(
        session,
        api_app,
        analysis.analysis_id,
        result=PluginResult(exit_code=1, error=f"ANTHROPIC_API_KEY={LEAKED_KEY}"),
    )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and LEAKED_KEY not in analysis.error


async def test_a_refusal_naming_a_key_shaped_path_is_withheld(
    session, users, tmp_path: Path, api_app
) -> None:
    """A path check names its file, so the message itself passes the key check before
    it lands on an analysis every signed-in user may read."""
    with _uncapped():
        analysis = await _filed(
            session,
            api_app,
            tmp_path,
            {**REPORT, f"sections/{LEAKED_KEY}.md": b"x" * (2 * 1024 * 1024 + 1)},
        )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and LEAKED_KEY not in analysis.error


async def test_a_draft_left_in_the_report_folder_is_not_published(
    session, users, tmp_path: Path, api_app
) -> None:
    """The manifest's `omit_prefixes` keep unfinished drafts out of the stored layer,
    so the app never shows a page the final check did not read."""
    analysis = await _filed(
        session,
        api_app,
        tmp_path,
        {**REPORT, "sections/coding/tasks/draft-widget.md": b"# half\n"},
    )

    files = await _paths(session, analysis)
    assert analysis.status == AnalysisStatus.READY
    assert files == set(REPORT)


async def test_a_report_file_a_reader_cannot_open_fails_the_filing(
    session, users, tmp_path: Path, api_app
) -> None:
    """Codex (PR 827): every recorded file must open as the files route opens it, so
    a non-UTF-8 results.csv fails the filing instead of a ready analysis with a 422."""
    analysis = await _filed(
        session, api_app, tmp_path, {**REPORT, "results.csv": b"\xff\xfe not utf-8"}
    )

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error == "analysis file results.csv is not UTF-8 text"


@pytest.mark.parametrize("deleted", [False, True])
async def test_unpublished_report_is_retained_for_manual_cleanup(
    session, users, tmp_path: Path, api_app, deleted: bool
) -> None:
    """Cancelled or deleted runs keep their prepared report tree discoverable."""
    from ge_api.services import plugin_results

    analysis = await _queued(session)
    analysis_id = analysis.analysis_id
    digest = await _stored(api_app, tmp_path, REPORT)
    from ge_core.layer_manifest import (
        LayerEntry,
        decode_layer_manifest,
        encode_layer_manifest,
        read_layer_manifest,
    )

    storage = api_app.state.services.storage
    entries = decode_layer_manifest(await read_layer_manifest(storage, digest))
    digest = (
        await storage.put_bytes(
            encode_layer_manifest(
                [
                    *entries,
                    LayerEntry("empty", directory=True),
                ]
            )
        )
    ).digest
    original = plugin_results._outcome
    outcome_digest = None

    async def prepare_then_remove(*args, **kwargs):
        """Race cancellation/deletion between report preparation and the locked read."""
        nonlocal outcome_digest
        outcome = await original(*args, **kwargs)
        outcome_digest = outcome.manifest_digest
        if deleted:
            await session.delete(analysis)
        else:
            analysis.status = AnalysisStatus.CANCELLED
        await session.flush()
        return outcome

    with mock.patch.object(plugin_results, "_outcome", side_effect=prepare_then_remove):
        await _file(
            session,
            api_app,
            analysis_id,
            result=PluginResult(exit_code=0, report=digest),
        )
    assert outcome_digest is not None
    tombstone = await session.get(DeletedAnalysisTree, outcome_digest)
    assert tombstone is not None
    first_deleted_at = tombstone.deleted_at
    await _file(
        session,
        api_app,
        analysis_id,
        result=PluginResult(exit_code=0, report=digest),
    )
    await session.refresh(tombstone)
    assert tombstone.deleted_at > first_deleted_at
    assert outcome_digest != digest
    assert set(
        await session.scalars(sa.select(DeletedAnalysisTree.manifest_digest))
    ) == {
        outcome_digest,
        digest,
    }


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


async def test_what_a_run_reports_at_its_end_is_kept_on_its_event(
    session, api_app, users
) -> None:  # noqa: ANN001
    """The closing step's outcome lands on the event row, for the next alert to read."""
    analysis = await _queued(session)
    event = AnalysisEvent(
        analysis_id=analysis.analysis_id,
        plugin="alert-triage",
        event_key="m1",
        verdict={},
    )
    session.add(event)
    await session.flush()
    reported = {"label": "triage/pr", "pr_url": "https://github.com/o/r/pull/20"}

    await _file(
        session,
        api_app,
        analysis.analysis_id,
        result=PluginResult(exit_code=0, outcome=reported),
    )

    await session.refresh(event)
    assert event.outcome == reported
