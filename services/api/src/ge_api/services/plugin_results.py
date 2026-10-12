"""File a plugin run's report: when its execution ends, the analysis it writes takes the
report layer the run stored, or the run's failure, and the CLI's token counts."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis
from ge_api.services.analyses import (
    ENTRY_FILE,
    MAX_ANALYSIS_ENTRIES,
    MAX_ANALYSIS_UNPACKED_BYTES,
)
from ge_api.services.authoring import MAX_MANIFEST_BYTES
from ge_api.services.task_tree import TaskFileUnsupported, read_manifest_file
from ge_api.services.upload_secrets import UploadRefused, check_written_files
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.config import get_settings
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    encode_layer_manifest,
    read_layer_manifest,
)
from ge_core.plugin_exec import MAX_REPORT_FILE_BYTES, PluginResult
from ge_core.ports.storage import ObjectStorage
from ge_core.secret_scan import LeakScan, platform_key

#: The token counts an analysis keeps, by the name the CLI reports them under.
TOKEN_COLUMNS = ("input_tokens", "cached_input_tokens", "output_tokens")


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
    analysis = await session.scalar(
        sa.select(Analysis).where(Analysis.analysis_id == analysis_id).with_for_update()
    )
    if analysis is None or analysis.status != AnalysisStatus.QUEUED:
        return analysis
    analysis.ended_at = datetime.now(UTC)
    usage = (result.usage if result else None) or {}
    for column in TOKEN_COLUMNS:
        setattr(analysis, column, usage.get(column))
    if state is ExecutionState.CANCELLED:
        analysis.status = AnalysisStatus.CANCELLED
    elif result is None:
        _fail(analysis, message or "the plugin run ended without a result")
    elif result.exit_code != 0:
        _fail(analysis, result.error or f"the plugin's CLI exited {result.exit_code}")
    elif result.report is None:
        _fail(analysis, result.error or "report folder missing")
    else:
        try:
            entries = await _report_entries(storage, result.report)
            # The checks an uploaded report passes (store_analysis), and its paths.
            if _looks_like_a_credential("\n".join(entry.path for entry in entries)):
                raise ReportRefused(
                    "a report file's path looks like it holds a credential"
                )
            await check_written_files(storage, entries)
            await _record(storage, analysis, entries)
        except (ReportRefused, UploadRefused) as exc:
            _fail(analysis, str(exc))
    await session.flush()
    return analysis


async def _report_entries(storage: ObjectStorage, digest: str) -> list[LayerEntry]:
    """The report layer's files, within what an analysis holds and a reader opens."""
    try:
        entries = decode_layer_manifest(await read_layer_manifest(storage, digest))
    except (LayerManifestError, ValueError, FileNotFoundError) as exc:
        raise ReportRefused(f"the run's report layer is unreadable: {exc}") from exc
    files = [entry for entry in entries if not entry.directory]
    if len(files) > MAX_ANALYSIS_ENTRIES:
        raise ReportRefused(f"the report holds more than {MAX_ANALYSIS_ENTRIES} files")
    if sum(entry.size or 0 for entry in files) > MAX_ANALYSIS_UNPACKED_BYTES:
        raise ReportRefused("the report is past the 64 MiB an analysis holds")
    if any((entry.size or 0) > MAX_REPORT_FILE_BYTES for entry in files):
        raise ReportRefused("a report file is past the 2 MiB a reader can open")
    return files


async def _record(
    storage: ObjectStorage, analysis: Analysis, files: list[LayerEntry]
) -> None:
    """Store the report's manifest and mark *analysis* ready on it."""
    if ENTRY_FILE not in {entry.path for entry in files}:
        raise ReportRefused(f"the report has no {ENTRY_FILE}")
    try:
        await read_manifest_file(storage, tuple(files), ENTRY_FILE, subject="analysis")
    except TaskFileUnsupported as exc:
        raise ReportRefused(str(exc)) from exc
    unpacked = sum(entry.size or 0 for entry in files)
    folders = {
        str(parent)
        for entry in files
        for parent in PurePosixPath(entry.path).parents
        if str(parent) != "."
    }
    body = encode_layer_manifest(
        sorted(
            [*files, *(LayerEntry(path, directory=True) for path in folders)],
            key=lambda entry: entry.path,
        )
    )
    if len(body) > MAX_MANIFEST_BYTES:
        raise ReportRefused("the report's manifest is past the 16 MiB a reader opens")
    manifest = await storage.put_bytes(body, content_type=CONTENT_TYPE)
    analysis.manifest_digest = manifest.digest
    analysis.file_count = len(files)
    analysis.unpacked_bytes = unpacked
    analysis.status = AnalysisStatus.READY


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


def _fail(analysis: Analysis, error: str) -> None:
    """Mark *analysis* failed with *error*, as `_public_error` lets it be shown."""
    # Review note: a CLI's error tail is agent-written, but so is the report it would
    # have filed, read by the same readers; both pass the same credential check, so
    # showing the error widens nothing.
    analysis.status = AnalysisStatus.FAILED
    analysis.error = _public_error(error)
