"""Validate and stage the sparse path of a registered Harbor dataset import."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path

# The importer loads this module at sparse dispatch, after initializing these helpers.
from ge_api.services.harbor_dataset_import import (
    DatasetRecord,
    DatasetReusePlan,
    HarborDatasetManifestV1,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ObjectRecord,
    TaskRecord,
    TaskResources,
    ValidatedDatasetImport,
    ValidatedObjectSnapshot,
    ValidatedSparseTask,
    _JobCounters,
    _Refusal,
    _relative_parts,
    _Snapshot,
    _validate_task_snapshot,
    taxonomy_evidence_expectation,
)
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    LayerEntry,
    decode_layer_manifest,
    read_layer_manifest,
    tree_resources,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.publish_progress import end_pass, file_done, start_pass
from ge_core.storage_stream import CorruptObject, TooLarge, run_blocking_to_completion
from ge_core.task_tree import LazyFiles, ManifestPath, ManifestTree, StoredTreeCorrupt
from ge_core.taxonomy_evidence import TaxonomyEvidenceError


async def publish_sparse(
    root_fd: int,
    root: Path,
    manifest: HarborDatasetManifestV1,
    raw: bytes,
    digest: str,
    reuse: DatasetReusePlan,
    *,
    reader: LocalManifestReader,
    limits: ImportLimits,
) -> ImportReport:
    """Validate authenticated task layers and stage each new digest once."""
    if manifest.apps:
        raise _Refusal("sparse_apps_unsupported", kind="app")
    objects = {obj.digest: obj for obj in manifest.objects}
    prior = reuse.predecessor.objects if reuse.predecessor is not None else ()
    base = {obj.digest: (obj.size_bytes, obj.kind) for obj in prior}
    matching = {
        obj.digest
        for obj in manifest.objects
        if obj.digest in reuse.confirmed
        or base.get(obj.digest) == (obj.size_bytes, obj.kind)
    }
    staging_limits = replace(
        limits,
        max_task_bytes=limits.max_file_bytes,
        max_job_bytes=limits.max_file_bytes,
    )
    staged: dict[str, ValidatedObjectSnapshot] = {}
    # Exact-manifest recovery also covers loose blobs and archives.
    # Evidence and diagnostics are bound directly by the authenticated header.
    carried = set(reuse.confirmed) | (
        matching
        & {
            *(task.validation.evidence_digest for task in manifest.tasks),
            *(failure.diagnostic_digest for failure in manifest.conversion_failures),
        }
    )

    async def stage(record: ObjectRecord) -> Path:
        """Open and authenticate one new-to-base object from the envelope."""
        item = staged.get(record.digest)
        if item is None:
            snapshot = await run_blocking_to_completion(
                partial(
                    reader.snapshot_object,
                    root_fd,
                    record,
                    root,
                    staging_limits,
                    _JobCounters(),
                )
            )
            item = staged[record.digest] = ValidatedObjectSnapshot(record, snapshot)
        return item.snapshot

    covered: set[str] = set()
    tasks: list[ValidatedSparseTask] = []
    entries_in_job = 0
    name = f"{manifest.dataset.name}@{manifest.dataset.version}"
    start_pass("import_snapshot", name, files=len(manifest.objects))
    try:
        for task in manifest.tasks:
            layer = objects[task.bundle_manifest_digest]
            if layer.size_bytes > min(MAX_LAYER_MANIFEST_BYTES, limits.max_file_bytes):
                raise _Refusal("resource_limit")
            if layer.digest in matching:
                layer_raw = await read_layer_manifest(
                    reuse.storage, layer.digest, max_bytes=layer.size_bytes
                )
                if len(layer_raw) != layer.size_bytes:
                    raise CorruptObject("carried layer size differs from its inventory")
                carried.add(layer.digest)
            else:
                layer_path = await stage(layer)
                layer_raw = await run_blocking_to_completion(layer_path.read_bytes)
            entries, resources = await run_blocking_to_completion(
                partial(_decode_sparse_layer, task, layer_raw, limits)
            )
            entries_in_job += len(entries)
            if entries_in_job > limits.max_entries_per_job:
                raise _Refusal("resource_limit")
            sources: dict[str, tuple[ObjectStorage | Path, LayerEntry]] = {}
            covered.add(layer.digest)
            for entry in entries:
                if entry.directory:
                    continue
                record = objects.get(entry.digest or "")
                if (
                    record is None
                    or record.kind != "blob"
                    or record.size_bytes != entry.size
                ):
                    raise _Refusal("task_digest_mismatch", kind="task")
                covered.add(record.digest)
                if record.digest in matching:
                    sources[entry.path] = (reuse.storage, entry)
                    carried.add(record.digest)
                else:
                    sources[entry.path] = (await stage(record), entry)
            tree = ManifestTree(
                entries,
                LazyFiles(
                    sources,
                    max_read=limits.max_file_bytes,
                    budget=0,
                    verify_on_close=True,
                ),
            )
            tasks.append(
                await run_blocking_to_completion(
                    partial(
                        _validate_sparse_view,
                        task,
                        _Snapshot(tree.root, entries, resources),
                        objects,
                        manifest.dataset,
                        reuse.taxonomy_required,
                    )
                )
            )
        _check_sparse_loose_objects(manifest, covered, limits)
        for record in manifest.objects:
            if record.digest in carried:
                file_done()
            else:
                await stage(record)
    except (CorruptObject, FileNotFoundError, StoredTreeCorrupt, TooLarge) as exc:
        raise _Refusal("publication_conflict", kind="storage") from exc
    end_pass()
    return await reuse.publisher.publish(
        ValidatedDatasetImport(
            manifest,
            raw,
            digest,
            tuple(tasks),
            (),
            tuple(staged.values()),
            sparse=True,
            carried_digests=frozenset(carried),
        )
    )


def _validate_sparse_view(
    task: TaskRecord,
    snapshot: _Snapshot[ManifestPath],
    objects: Mapping[str, ObjectRecord],
    dataset: DatasetRecord,
    taxonomy_required: bool,
) -> ValidatedSparseTask:
    """Consume one view and retain only the semantic results for publication."""
    metadata = _validate_task_snapshot(task, snapshot, objects, dataset)
    taxonomy = None
    if taxonomy_required:
        try:
            taxonomy = taxonomy_evidence_expectation(task, snapshot.path, dataset)
        except TaxonomyEvidenceError as exc:
            raise _Refusal("taxonomy_report_invalid", kind="task") from exc
    return ValidatedSparseTask(task, metadata, taxonomy)


def _decode_sparse_layer(
    task: TaskRecord, raw: bytes, limits: ImportLimits
) -> tuple[tuple[LayerEntry, ...], TaskResources]:
    """Apply the full scanner's shape and resource checks to a verified layer."""
    entries = decode_layer_manifest(raw)
    directories = {entry.path for entry in entries if entry.directory}
    if len(entries) > limits.max_entries_per_task:
        raise _Refusal("resource_limit")
    for entry in entries:
        _relative_parts(entry.path, limits)
        parent = entry.path.rpartition("/")[0]
        if entry.link is not None or (parent and parent not in directories):
            raise _Refusal("path_forbidden", kind="task")
    resources = TaskResources(**tree_resources(entries))
    if resources != task.resources:
        raise _Refusal("resource_summary_mismatch", kind="task")
    return entries, resources


def _check_sparse_loose_objects(
    manifest: HarborDatasetManifestV1, covered: set[str], limits: ImportLimits
) -> None:
    """Charge loose objects to the same limits as the full importer."""
    loose = [record for record in manifest.objects if record.digest not in covered]
    if (
        any(
            record.size_bytes > min(limits.max_task_bytes, limits.max_file_bytes)
            for record in loose
        )
        or sum(task.resources.logical_bytes for task in manifest.tasks)
        + sum(record.size_bytes for record in loose)
        > limits.max_job_bytes
        or sum(task.resources.file_count for task in manifest.tasks) + len(loose)
        > limits.max_files_per_job
    ):
        raise _Refusal("resource_limit")
