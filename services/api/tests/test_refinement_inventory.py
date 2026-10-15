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
