"""Conversion references reject malformed content identities before execution."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_core.plugins.skill2env.contracts import (
    CandidateResult,
    GenerationInput,
    GenerationResult,
    SkillSource,
)


def source_values():
    """Match intake's CAS reference and raw inventory fingerprint representation."""
    return dict(
        source_kind="upload",
        skill_path="sample",
        name="sample",
        manifest_digest="sha256:" + "a" * 64,
        bundle_digest="b" * 64,
        file_count=1,
        size_bytes=10,
    )


@pytest.mark.parametrize("field", ["manifest_digest", "bundle_digest"])
@pytest.mark.parametrize("value", ["", "sha256:short", "x" * 64, "sha512:" + "a" * 64])
def test_source_references_refuse_malformed_identities(field, value):
    """Neither source storage nor inventory identity admits malformed requests."""
    values = source_values() | {field: value}
    with pytest.raises(ValidationError, match=field):
        SkillSource(**values)


@pytest.mark.parametrize("field", ["task_digest", "archive_digest", "evidence_digest"])
@pytest.mark.parametrize("value", ["", "sha256:short", "a" * 64])
def test_candidate_references_require_cas_digest_format(field, value):
    """Retained references must identify actual CAS content, including its algorithm."""
    with pytest.raises(ValidationError, match=field):
        CandidateResult(
            variant=0, task_name="sample", status="retained", **{field: value}
        )


@pytest.mark.parametrize(
    "field", ["revalidate_task_digest", "revalidate_archive_digest"]
)
def test_revalidation_refuses_malformed_complete_reference_set(field):
    """Supplying every authority field does not admit a malformed content reference."""
    values = dict(
        revalidate_task_id=uuid4(),
        revalidate_task_digest="sha256:" + "c" * 64,
        revalidate_archive_digest="sha256:" + "d" * 64,
    ) | {field: "sha256:short"}
    with pytest.raises(ValidationError, match=field):
        GenerationInput(
            job_id=uuid4(),
            owner_id="owner",
            source=SkillSource(**source_values()),
            **values,
        )


def test_result_source_fingerprint_is_bounded():
    """Result identity cannot replace the admitted inventory fingerprint with prose."""
    with pytest.raises(ValidationError, match="source_bundle_digest"):
        GenerationResult(
            job_id=uuid4(),
            owner_id="owner",
            source_bundle_digest="different",
            candidates=[],
        )


@pytest.mark.parametrize("fingerprint", ["b" * 64, "sha256:" + "b" * 64])
def test_valid_source_and_candidate_references_preserve_bytes(fingerprint):
    """Preserve fingerprint wire form and optional candidate references."""
    source = SkillSource(**(source_values() | {"bundle_digest": fingerprint}))
    result = GenerationResult(
        job_id=uuid4(),
        owner_id="owner",
        source_bundle_digest=fingerprint,
        candidates=[],
    )
    candidate = CandidateResult(
        variant=0,
        task_name="sample",
        status="retained",
        task_digest="sha256:" + "c" * 64,
    )
    assert source.bundle_digest == result.source_bundle_digest == fingerprint
    assert source.manifest_digest == source_values()["manifest_digest"]
    assert candidate.task_digest == "sha256:" + "c" * 64
    assert candidate.archive_digest is None and candidate.evidence_digest is None
