"""File a plugin run's report: when its execution ends, the analysis it writes takes the
report layer the run stored, or the run's failure, and the CLI's token counts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, AnalysisEvent
from ge_api.services.analyses import (
    ENTRY_FILE,
    check_report_readable,
    record_analysis_files,
)
from ge_api.services.analysis_usage import TOKEN_COLUMNS, retain_final_usage
from ge_api.services.deleted_analysis_trees import remember_deleted_analysis_trees
from ge_api.services.live_changes import (
    notify_benchmark_analyses,
    notify_leaderboard_pages,
)
from ge_api.services.task_tree import TaskFileUnsupported
from ge_api.services.upload_secrets import UploadRefused, check_written_files
from ge_cli_core.secret_scan import LeakScan, platform_key
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.bundle import MAX_BUNDLE_ENTRIES
from ge_core.config import get_settings
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    encode_layer_manifest,
    read_layer_manifest,
)
from ge_core.plugin_exec import (
    MAX_REPORT_MANIFEST_BYTES,
    PluginResult,
    report_file_limit,
    report_folders,
)
from ge_core.ports.storage import ObjectStorage


class ReportRefused(ValueError):
    """The run's output holds no report the analysis can keep, and why."""


async def file_plugin_result(
    session: AsyncSession,
    storage: ObjectStorage,
    analysis_id: UUID,
    *,
    state: ExecutionState,
    message: str | None,
    result: PluginResult | None,
) -> Analysis | None:
    """Record how a run ended on its queued analysis, once: ready with the report,
    failed with the reason, or cancelled; a cancelled or filed analysis stays as is."""
    # The report is read, checked and its manifest stored before the row is locked.
    outcome = await _outcome(storage, state, message, result)
    analysis = await session.scalar(
        sa.select(Analysis).where(Analysis.analysis_id == analysis_id).with_for_update()
    )
    if analysis is None or analysis.status != AnalysisStatus.QUEUED:
        discarded = {outcome.manifest_digest} if outcome.manifest_digest else set()
        if result is not None and result.report:
            discarded.add(result.report)
        await remember_deleted_analysis_trees(session, discarded)
        if result is not None:
            await retain_final_usage(session, analysis_id, result.usage)
        return analysis
    analysis.ended_at = datetime.now(UTC)
    usage = (result.usage if result else None) or {}
    for column in TOKEN_COLUMNS:
        setattr(analysis, column, usage.get(column))
    analysis.status = outcome.status
    analysis.error = outcome.error
    analysis.manifest_digest = outcome.manifest_digest
    analysis.file_count = outcome.file_count
    analysis.unpacked_bytes = outcome.unpacked_bytes
    if result is not None and result.outcome:
        await session.execute(
            sa.update(AnalysisEvent)
            .where(AnalysisEvent.analysis_id == analysis_id)
            .values(outcome=result.outcome)
        )
    await session.flush()
    await record_analysis_files(session, analysis.analysis_id, outcome.files)
    await notify_benchmark_analyses(session, analysis_ids=[analysis.analysis_id])
    if outcome.status == AnalysisStatus.READY and analysis.round_id is not None:
        await notify_leaderboard_pages(session, rounds=[analysis.round_id])
    return analysis


@dataclass(frozen=True)
class _Outcome:
    """How a run ended, worked out from storage alone: the analysis columns it sets."""

    status: AnalysisStatus
    error: str | None = None
    manifest_digest: str | None = None
    file_count: int | None = None
    unpacked_bytes: int | None = None
    #: The report's files, recorded as the analysis's rows when it is filed ready.
    files: tuple[LayerEntry, ...] = ()


async def _outcome(
    storage: ObjectStorage,
    state: ExecutionState,
    message: str | None,
    result: PluginResult | None,
) -> _Outcome:
    """The run's outcome; for a report, its files checked and its manifest stored."""
    if state is ExecutionState.CANCELLED:
        return _Outcome(AnalysisStatus.CANCELLED)
    if result is None:
        return _failed(message or "the plugin run ended without a result")
    if result.exit_code != 0:
        return _failed(result.error or f"the plugin's CLI exited {result.exit_code}")
    if result.report is None:
        return _failed(result.error or "report folder missing")
    try:
        entries = await _report_entries(storage, result.report)
        # The checks an uploaded report passes (store_analysis), and its paths.
        if _looks_like_a_credential("\n".join(entry.path for entry in entries)):
            raise ReportRefused("a report file's path looks like it holds a credential")
        await check_written_files(storage, entries)
        return await _record(storage, entries)
    except (ReportRefused, UploadRefused) as exc:
        return _failed(str(exc))


async def _report_entries(storage: ObjectStorage, digest: str) -> list[LayerEntry]:
    """The report layer's files, within what an analysis holds and a reader opens."""
    try:
        entries = decode_layer_manifest(await read_layer_manifest(storage, digest))
    except (LayerManifestError, ValueError, FileNotFoundError) as exc:
        raise ReportRefused(f"the run's report layer is unreadable: {exc}") from exc
    files = [entry for entry in entries if not entry.directory]
    # The reader counts folders as entries, so filing does too.
    # Review (PR 1139), shown invalid: a report has no byte total by the principal's
    # choice (2026-10-21); filing keeps paths, sizes and the manifest, never the files,
    # and reads each file once, bounded by its reader cap, so no read grows with it.
    if len(entries) > MAX_BUNDLE_ENTRIES:
        raise ReportRefused(f"the report holds more than {MAX_BUNDLE_ENTRIES} entries")
    for entry in files:
        if (entry.size or 0) > report_file_limit(entry.path):
            raise ReportRefused(
                "a report file is past the "
                f"{report_file_limit(entry.path) // (1024 * 1024)} MiB "
                "a reader can open"
            )
    return files


async def _record(storage: ObjectStorage, files: list[LayerEntry]) -> _Outcome:
    """Store the report's manifest; the ready outcome that names it."""
    if ENTRY_FILE not in {entry.path for entry in files}:
        raise ReportRefused(f"the report has no {ENTRY_FILE}")
    try:
        await check_report_readable(storage, files)
    except TaskFileUnsupported as exc:
        raise ReportRefused(str(exc)) from exc
    unpacked = sum(entry.size or 0 for entry in files)
    folders = report_folders(entry.path for entry in files)
    body = encode_layer_manifest(
        sorted(
            [*files, *(LayerEntry(path, directory=True) for path in folders)],
            key=lambda entry: entry.path,
        )
    )
    if len(body) > MAX_REPORT_MANIFEST_BYTES:
        raise ReportRefused("the report's manifest is past the 16 MiB a reader opens")
    manifest = await storage.put_bytes(body, content_type=CONTENT_TYPE)
    return _Outcome(
        AnalysisStatus.READY,
        manifest_digest=manifest.digest,
        file_count=len(files),
        unpacked_bytes=unpacked,
        files=tuple(files),
    )


def _looks_like_a_credential(text: str) -> bool:
    """Whether *text* holds a key shape the upload check refuses."""
    scan = LeakScan("report", platform_key(get_settings().identity.api_key_prefix))
    scan.feed(text.encode())
    return scan.close()


def _public_error(error: str) -> str:
    """*error*, or a generic one when it looks like it holds a credential: a refusal
    may name a file, and every signed-in user reads a round analysis."""
    if _looks_like_a_credential(error):
        return "the plugin run failed; its error looked like a credential"
    return error


def _failed(error: str) -> _Outcome:
    """A failed outcome with *error*, as `_public_error` lets it be shown."""
    # Review note: a CLI's error tail is agent-written, but so is the report it would
    # have filed, read by the same readers; both pass the same credential check, so
    # showing the error widens nothing.
    return _Outcome(AnalysisStatus.FAILED, error=_public_error(error))
