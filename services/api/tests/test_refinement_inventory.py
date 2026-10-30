"""File inventories retain citation identity without eagerly reading evidence."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
from ge_core.layer_manifest import LayerEntry
from ge_core.skill_refinement import Candidate, Packet, validate_candidate


async def test_large_inventory_preserves_last_source_without_eager_reads(
    bundle_storage, monkeypatch
):
    """A real-run-sized file set remains selectable and citable in full."""
    baseline_blob = await bundle_storage.put_bytes(b"Read the evidence.\n")
    evidence_blob = await bundle_storage.put_bytes(b"retained execution\n")
    baseline_entries = (
        LayerEntry(
            "SKILL.md", baseline_blob.digest, len(b"Read the evidence.\n"), mode=0o644
        ),
    )
    baseline = SkillOverlay(manifest_digest=baseline_blob.digest)
    row = SkillRefinement(
        refinement_id=uuid4(),
        objective="Improve evidence discipline",
        target={"paths": ["SKILL.md"]},
        feedback=[],
        context={},
    )
    entries = [
        LayerEntry(f"files/trial-{index}/trajectory.json", evidence_blob.digest, 19)
        for index in range(6906)
    ]
    original = bundle_storage.get_prefix
    reads = AsyncMock(wraps=original)
    monkeypatch.setattr(bundle_storage, "get_prefix", reads)
    digest, _ = await service._store_refinement_packet(
        bundle_storage, row, baseline, baseline_entries, entries
    )
    packet = Packet.model_validate_json(await bundle_storage.get_bytes(digest))
    evidence = [s for s in packet.sources if s.kind == "benchmark_execution"]
    assert len(evidence) == 6906
    assert evidence[-1].path == "files/trial-6905/trajectory.json"
    assert evidence[-1].digest == evidence_blob.digest
    assert all(source.text == "" and source.omitted_bytes == 19 for source in evidence)
    assert not any(
        call.args[0] == evidence_blob.digest for call in reads.call_args_list
    )
    row.packet_digest = digest
    excerpt = await service.source_excerpt(bundle_storage, row, evidence[-1].id)
    assert excerpt["text"] == "retained execution\n"
    assert excerpt["omitted_bytes"] == 0
    assert (
        sum(call.args[0] == evidence_blob.digest for call in reads.call_args_list) == 1
    )
    candidate = Candidate(
        refinement_id=str(row.refinement_id),
        rationale="Read before concluding",
        changes=[
            dict(
                path="SKILL.md",
                base_digest=baseline_blob.digest,
                content="Read and cite the evidence.\n",
                claims=[
                    dict(
                        rationale="Execution supports the instruction",
                        basis="observed",
                        source_ids=[evidence[-1].id],
                        expected_effect="Ground conclusions",
                    )
                ],
            )
        ],
        counterexamples=[],
        evaluation_notes="Compare on held-out executions",
    )
    validate_candidate(packet, candidate)
    candidate.changes[0].claims[0].source_ids = ["invented-source"]
    with pytest.raises(ValueError, match="outside this packet"):
        validate_candidate(packet, candidate)


async def _inventory_packet(bundle_storage, evidence: bytes, *, missing: bool = False):
    """Store a real packet with an inventory-only source and optional missing object."""
    from ge_core.skill_refinement import content_digest

    baseline_blob = await bundle_storage.put_bytes(b"Read evidence.\n")
    digest = content_digest(evidence)
    if not missing:
        await bundle_storage.put_bytes(evidence)
    row = SkillRefinement(
        refinement_id=uuid4(),
        objective="Read evidence",
        target={"paths": ["SKILL.md"]},
        feedback=[],
        context={},
    )
    packet_digest, _ = await service._store_refinement_packet(
        bundle_storage,
        row,
        SkillOverlay(manifest_digest=baseline_blob.digest),
        (LayerEntry("SKILL.md", baseline_blob.digest, 15, mode=0o644),),
        [LayerEntry("files/trial/trajectory.json", digest, len(evidence))],
    )
    row.packet_digest = packet_digest
    packet = await service.read_packet(bundle_storage, packet_digest)
    return row, next(s for s in packet.sources if s.kind == "benchmark_execution")


@pytest.mark.parametrize("missing", [False, True])
async def test_lazy_citation_bounds_and_missing_object(bundle_storage, missing):
    """Lazy citations count omitted bytes and report missing CAS objects."""
    from fastapi import HTTPException

    evidence = b"a" * 15999 + "é".encode() + b"z" * 100
    row, source = await _inventory_packet(bundle_storage, evidence, missing=missing)
    if missing:
        with pytest.raises(HTTPException) as error:
            await service.source_excerpt(bundle_storage, row, source.id)
        assert error.value.status_code == 409
        assert error.value.detail == "Retained refinement evidence is unavailable"
    else:
        excerpt = await service.source_excerpt(bundle_storage, row, source.id)
        assert excerpt["text"] == evidence[:16000].decode("utf-8", errors="replace")
        assert excerpt["omitted_bytes"] == len(evidence) - 16000
        assert excerpt["digest"] == source.digest
        assert await bundle_storage.get_bytes(source.digest) == evidence


async def test_packet_reader_and_writer_share_size_boundary(
    bundle_storage, monkeypatch
):
    """Changing the packet cap applies equally to construction and retained reads."""
    from ge_api.services.task_tree import TaskTreeUnavailable

    row, _ = await _inventory_packet(bundle_storage, b"evidence")
    packet = await service.read_packet(bundle_storage, row.packet_digest)
    data = await bundle_storage.get_bytes(row.packet_digest)
    baseline = SkillOverlay(manifest_digest=packet.base_digest)
    sources = [s for s in packet.sources if s.kind != "human_requirement"]
    monkeypatch.setattr(service, "MAX_PACKET_BYTES", len(data))
    assert service._packet_bytes(row, baseline, packet.files, sources.copy()) == data
    assert await service.read_packet(bundle_storage, row.packet_digest) == packet
    monkeypatch.setattr(service, "MAX_PACKET_BYTES", len(data) - 1)
    with pytest.raises(ValueError, match=service.EVIDENCE_LIMIT_ERROR):
        service._packet_bytes(row, baseline, packet.files, sources.copy())
    with pytest.raises(TaskTreeUnavailable):
        await service.read_packet(bundle_storage, row.packet_digest)


async def test_lazy_citation_corrupt_prefix_is_unavailable(bundle_storage, monkeypatch):
    """Provider prefix-integrity errors retain the unavailable-evidence contract."""
    from fastapi import HTTPException

    row, source = await _inventory_packet(bundle_storage, b"evidence")
    original = bundle_storage.get_prefix

    async def corrupt_prefix(digest, limit):
        """Model the GCS prefix metadata check while keeping packet reads valid."""
        if digest == source.digest:
            raise ValueError("prefix response does not match provider metadata")
        return await original(digest, limit)

    monkeypatch.setattr(bundle_storage, "get_prefix", corrupt_prefix)
    with pytest.raises(HTTPException) as error:
        await service.source_excerpt(bundle_storage, row, source.id)
    assert error.value.status_code == 409
    assert error.value.detail == "Retained refinement evidence is unavailable"


async def test_trace_measured_metadata_refuses_before_cas_upload(
    bundle_storage, monkeypatch
):
    """Measured size digits cannot overrun the inventory budget before CAS upload."""
    import io
    from types import SimpleNamespace

    from ge_api.db.tables import Analysis
    from ge_core.gcp_batch import objects

    analysis = Analysis(analysis_id=uuid4())
    path = f"analyst-traces/{analysis.analysis_id}/trace.json"
    budget = service._source_bytes(LayerEntry(path, "sha256:" + "0" * 64, 0))
    stream = io.BytesIO(b"x" * 1000)
    closed = []

    class Store:
        """Offer one retained trace and record named-object store cleanup."""

        def __init__(self, *args, **kwargs):
            """Accept configured storage identity."""

        async def names(self, prefix):
            """Expose the trace whose measured size expands its inventory metadata."""
            yield prefix + "trace.json"

        def open_read(self, name):
            """Return the opened evidence stream."""
            return stream

        async def close(self):
            """Record cleanup after admission refuses the trace."""
            closed.append(True)

    uploads = AsyncMock(wraps=bundle_storage.put_stream)
    monkeypatch.setattr(bundle_storage, "put_stream", uploads)
    monkeypatch.setattr(objects, "GcsNamedObjectStore", Store)
    reads = SimpleNamespace(
        services=SimpleNamespace(
            storage=bundle_storage,
            settings=SimpleNamespace(
                storage=SimpleNamespace(bucket="cas", project="test")
            ),
        )
    )
    with pytest.raises(ValueError, match="16 MiB"):
        await service.analysis_trace_entries(reads, analysis, max_source_bytes=budget)
    uploads.assert_not_awaited()
    assert stream.closed
    assert closed == [True]


def _trace_reads(bundle_storage, monkeypatch, retained, *, bucket="cas"):
    """Reads over a fake named store holding *retained*, relative to `traces/`."""
    import io
    from types import SimpleNamespace

    from ge_core.gcp_batch import objects

    class Store:
        """Serve each retained name's own bytes, as the run's trace folder would."""

        def __init__(self, *args, **kwargs):
            """Accept the production constructor."""

        async def names(self, prefix):
            """List the run's retained traces."""
            for name in retained:
                yield prefix + name

        def open_read(self, name):
            """Return a seekable reader over the object."""
            return io.BytesIO(name.encode())

        async def close(self):
            """No cloud client exists in this test."""

    monkeypatch.setattr(objects, "GcsNamedObjectStore", Store)
    return SimpleNamespace(
        services=SimpleNamespace(
            storage=bundle_storage,
            settings=SimpleNamespace(
                storage=SimpleNamespace(
                    bucket=bucket, project="test" if bucket else None
                )
            ),
        )
    )


async def test_an_analysis_without_retained_traces_stages_nothing(
    bundle_storage, monkeypatch
):
    """A report-only analysis still informs a refinement; no trace is not a refusal."""
    from ge_api.db.tables import Analysis

    reads = _trace_reads(bundle_storage, monkeypatch, [])
    assert (
        await service.analysis_trace_entries(reads, Analysis(analysis_id=uuid4())) == []
    )


async def test_unconfigured_trace_storage_stages_nothing(bundle_storage, monkeypatch):
    """Without named-object storage the report files alone carry the analysis."""
    from ge_api.db.tables import Analysis

    reads = _trace_reads(bundle_storage, monkeypatch, ["home/a.jsonl"], bucket=None)
    assert (
        await service.analysis_trace_entries(reads, Analysis(analysis_id=uuid4())) == []
    )


async def test_an_atif_copy_replaces_its_native_session_and_nothing_else(
    bundle_storage, monkeypatch
):
    """Pairing is by file name: only a native with a retained trajectory is left out."""
    from ge_api.db.tables import Analysis

    retained = [
        "cli/out.txt",
        "home/sessions/paired.jsonl",
        "home/sessions/paired.jsonl.trajectory.json",
        "home/sessions/failed.jsonl",
        "home/sessions/failed.jsonl.atif-status.json",
        "home/sessions/unpaired.jsonl",
    ]
    analysis = Analysis(analysis_id=uuid4())
    entries = await service.analysis_trace_entries(
        _trace_reads(bundle_storage, monkeypatch, retained), analysis
    )
    assert [entry.path.split("/", 2)[2] for entry in entries] == [
        "cli/out.txt",
        "home/sessions/paired.jsonl.trajectory.json",
        "home/sessions/failed.jsonl",
        "home/sessions/failed.jsonl.atif-status.json",
        "home/sessions/unpaired.jsonl",
    ]
