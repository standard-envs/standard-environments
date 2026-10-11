"""File a plugin run's report: when its job ends, the analysis it writes takes the
report files from the trial's stored tree by digest, or the run's failure."""

from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, Trial, TrialReward
from ge_api.services.analyses import (
    ENTRY_FILE,
    MAX_ANALYSIS_ENTRIES,
    MAX_ANALYSIS_UNPACKED_BYTES,
)
from ge_api.services.authoring import MAX_FILE_BYTES, MAX_MANIFEST_BYTES
from ge_api.services.reward_policy import pick_reward
from ge_api.services.run_outputs import LaneOutputStorage, StoredTree
from ge_api.services.task_tree import TaskFileUnsupported, read_manifest_file
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, resolve_job_trial
from ge_api.services.upload_secrets import UploadRefused, check_written_files
from ge_core.config import get_settings
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    LayerEntry,
    encode_layer_manifest,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import PLUGIN_RUN_CONFIG_KEY, Plugin, PluginManifestError
from ge_core.run_plugins import plugin as load_plugin
from ge_core.secret_scan import LeakScan, platform_key


class ReportRefused(ValueError):
    """The run's output holds no report the analysis can keep, and why."""


async def file_plugin_run(
    session: AsyncSession,
    storage: ObjectStorage,
    job: JobSubmission,
    *,
    run_status: RunStatus,
    run_error: str | None,
    plugins_root: Path | None,
    lane_output_storage: LaneOutputStorage | None,
) -> Analysis | None:
    """Record how *job*'s run ended on its analysis, once: ready with the report,
    failed with the reason, or cancelled; None when it writes no analysis."""
    analysis = await session.scalar(
        sa.select(Analysis).where(Analysis.job_id == job.job_id).with_for_update()
    )
    if analysis is None or analysis.status != AnalysisStatus.QUEUED:
        return analysis
    if run_status is not RunStatus.SUCCEEDED:
        _end(analysis, run_status, run_error)
    else:
        try:
            entries = await _report_entries(
                session, storage, job, plugins_root, lane_output_storage
            )
            # The checks an uploaded report passes (store_analysis), and its paths.
            if _looks_like_a_credential("\n".join(entry.path for entry in entries)):
                raise ReportRefused(
                    "a report file's path looks like it holds a credential"
                )
            await check_written_files(storage, entries)
            await _record(storage, analysis, entries)
        except (ReportRefused, UploadRefused) as exc:
            analysis.status = AnalysisStatus.FAILED
            analysis.error = _public_error(str(exc))
    await session.flush()
    return analysis


async def _report_entries(
    session: AsyncSession,
    storage: ObjectStorage,
    job: JobSubmission,
    plugins_root: Path | None,
    lane_output_storage: LaneOutputStorage | None,
) -> list[LayerEntry]:
    """The report files of *job*'s one trial, under the paths the report names,
    each held in *storage*."""
    named = (job.harbor_job_config or {}).get(PLUGIN_RUN_CONFIG_KEY) or {}
    if plugins_root is None:
        raise ReportRefused("this deployment ships no plugins")
    # Review (PR 827), shown edge-case: a deploy mid-run files under the new manifest;
    # a report folder or file list has not changed across versions, and one that does
    # is a new plugin version to ship with its own filing contract, not a filing branch.
    try:
        found = load_plugin(str(named.get("plugin")), plugins_root)
    except PluginManifestError as exc:
        raise ReportRefused(f"the run's plugin is not shipped: {exc}") from exc
    trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == job.job_id).limit(1)
    )
    if trial is None:
        raise ReportRefused("the run recorded no trial")
    rewards = await session.execute(
        sa.select(TrialReward.dimension, TrialReward.value).where(
            TrialReward.trial_id == trial.trial_id
        )
    )
    _, reward = pick_reward((dimension, value) for dimension, value in rewards)
    if not reward:
        # The verifier scores 0 when the plugin's final check rejected its report.
        raise ReportRefused("the plugin's final check did not pass the report")
    resolved = await resolve_job_trial(
        session,
        job,
        trial_id=trial.trial_id,
        trial_name=trial.trial_name,
        agent_name=trial.agent_name,
        storage=storage,
        lane_output_storage=lane_output_storage,
    )
    if resolved is None or resolved.tree is None:
        raise ReportRefused("the run's output is not in a stored tree")
    try:
        return await _copied(storage, resolved.tree, _report_paths(found, resolved))
    finally:
        await resolved.aclose()


def _report_paths(
    found: Plugin, resolved: ResolvedTrialArtifacts
) -> dict[str, LayerEntry]:
    """The report's files in the trial's tree, by their path inside the report."""
    source = PurePosixPath(*PurePosixPath(found.report.folder).parts[1:])
    base = f"{(resolved.trial_dir / 'artifacts' / source).as_posix()}/"
    tree = resolved.tree
    assert tree is not None
    report: dict[str, LayerEntry] = {}
    for path in tree.entries:
        if not path.startswith(base):
            continue
        inside = path.removeprefix(base)
        top = inside.split("/", 1)[0]
        kept = (
            inside in found.report.files or ("/" in inside and top in found.report.dirs)
        ) and not PurePosixPath(inside).name.startswith(found.report.omit_prefixes)
        entry = tree.file(path)
        if kept and entry is not None:
            report[inside] = entry
    if not report:
        raise ReportRefused("report folder missing")
    return report


async def _copied(
    storage: ObjectStorage, tree: StoredTree, report: dict[str, LayerEntry]
) -> list[LayerEntry]:
    """Each report file as an entry *storage* holds: a shared-CAS tree's digests as
    they are, another bucket's copied over streamed."""
    if len(report) > MAX_ANALYSIS_ENTRIES:
        raise ReportRefused(f"the report holds more than {MAX_ANALYSIS_ENTRIES} files")
    # Checked on the stored sizes, before any byte is copied or scanned.
    if sum(entry.size or 0 for entry in report.values()) > MAX_ANALYSIS_UNPACKED_BYTES:
        raise ReportRefused("the report is past the 64 MiB an analysis holds")
    entries: list[LayerEntry] = []
    for inside, entry in sorted(report.items()):
        assert entry.digest is not None
        size = entry.size or 0
        if size > MAX_FILE_BYTES:
            # Report paths are agent-written, so no refusal repeats one.
            raise ReportRefused("a report file is past the 2 MiB a reader can open")
        if tree.storage is not storage and not await storage.exists(entry.digest):
            reader = await asyncio.to_thread(
                tree.storage.open_reader, entry.digest, expected_size=size
            )
            with reader:
                await storage.put_stream(reader, size=size)
        entries.append(LayerEntry(inside, entry.digest, size, mode=entry.mode))
    return entries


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


def _end(analysis: Analysis, status: RunStatus, error: str | None) -> None:
    """Mark *analysis* cancelled, or failed with the run's error (`_public_error`)."""
    if status is RunStatus.CANCELLED:
        analysis.status = AnalysisStatus.CANCELLED
    else:
        analysis.status = AnalysisStatus.FAILED
        analysis.error = _public_error(error or "the plugin run failed")


async def end_unfiled(session: AsyncSession, job: JobSubmission) -> None:
    """Every other way the worker ends *job* (refused launch, retries spent): an
    analysis it never filed ends cancelled or failed with the job's error."""
    analysis = await session.scalar(
        sa.select(Analysis).where(Analysis.job_id == job.job_id).with_for_update()
    )
    if analysis is not None and analysis.status == AnalysisStatus.QUEUED:
        _end(analysis, RunStatus(job.status), job.last_error)
