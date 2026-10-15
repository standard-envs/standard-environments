"""Candidate binding prevents agent output from widening the reviewed edit scope."""

import pytest
from pydantic import ValidationError

from ge_core.skill_refinement import (
    Candidate,
    Packet,
    content_digest,
    validate_candidate,
)


def documents():
    """One editable instruction and one exact execution excerpt."""
    digest = content_digest(b"before\n")
    packet = Packet.model_validate(
        {
            "refinement_id": "one",
            "objective": "Improve evidence discipline",
            "base_digest": digest,
            "files": [
                {"path": "analysis/SKILL.md", "digest": digest, "content": "before\n"}
            ],
            "sources": [
                {
                    "id": "trace-1",
                    "kind": "analyst_execution",
                    "digest": digest,
                    "path": "trace.json",
                    "locator": "step 3",
                    "text": "before\n",
                }
            ],
        }
    )
    candidate = Candidate.model_validate(
        {
            "refinement_id": "one",
            "rationale": "Check the evidence before asserting a cause",
            "changes": [
                {
                    "path": "analysis/SKILL.md",
                    "base_digest": digest,
                    "content": "after\n",
                    "claims": [
                        {
                            "rationale": "The trace skipped verification",
                            "basis": "observed",
                            "source_ids": ["trace-1"],
                            "expected_effect": "Cite inspected evidence",
                        }
                    ],
                }
            ],
            "counterexamples": ["An unavailable trace needs an explicit limitation"],
            "evaluation_notes": "Use held-out cases",
        }
    )
    return packet, candidate


def test_valid_patch_binds_exact_bytes_and_evidence():
    """A supported text edit passes without replacing the surrounding skill tree."""
    packet, candidate = documents()
    validate_candidate(packet, candidate)


@pytest.mark.parametrize(
    "mutation",
    [
        "foreign-run",
        "foreign-file",
        "wrong-base",
        "duplicate",
        "invented-source",
        "unchanged",
        "corrupt-base",
    ],
)
def test_candidate_cannot_escape_frozen_packet(mutation):
    """Every bound identity is checked independently of the agent's own checker."""
    packet, candidate = documents()
    change = candidate.changes[0]
    if mutation == "foreign-run":
        candidate.refinement_id = "two"
    elif mutation == "foreign-file":
        change.path = "analysis/scripts/check.py"
    elif mutation == "wrong-base":
        change.base_digest = content_digest(b"another")
    elif mutation == "duplicate":
        candidate.changes.append(change)
    elif mutation == "invented-source":
        change.claims[0].source_ids = ["missing"]
    elif mutation == "unchanged":
        change.content = "before\n"
    elif mutation == "corrupt-base":
        packet.files[0].content = "different"
    with pytest.raises(ValueError):
        validate_candidate(packet, candidate)


@pytest.mark.parametrize(
    "path",
    ["../SKILL.md", "/SKILL.md", "a//SKILL.md", "a/./SKILL.md", "a\\SKILL.md", ""],
)
def test_path_aliases_are_rejected(path):
    """A candidate cannot disguise a path outside the editable file list."""
    _, candidate = documents()
    data = candidate.model_dump()
    data["changes"][0]["path"] = path
    with pytest.raises(ValidationError):
        Candidate.model_validate(data)
