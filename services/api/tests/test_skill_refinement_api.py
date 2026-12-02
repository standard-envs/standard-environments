"""Immutable skill bundles, reviewed evaluation and private adoption."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import _job
from plugin_runs_api_support import ADMIN
from plugin_runs_api_support import run_files as run_files  # noqa: F401
from task_qa_api_support import qa as qa  # noqa: F401

from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
from ge_api.testing import as_user
from ge_core.skill_refinement import Source


async def collected(client, session, storage, base, query=""):
    """Collect what ended the way the worker does, then read the list a page reads."""
    ids = await session.scalars(
        sa.select(SkillRefinement.refinement_id).where(
            SkillRefinement.session_id == UUID(base.split("/")[3])
        )
    )
    for refinement_id in list(ids):
        await service.collect_finished(session, storage, refinement_id)
    return await client.get(base + query, headers=as_user(ADMIN))


# Lifecycle cases share the real conversation and candidate setup in this module.
# CLAUDE.md limits PR size, not module length; named tests run independently.
@pytest.fixture
async def refinement(client, session, qa, bundle_storage):
    """A conversation with a selected job and a published plugin baseline."""
    row, context = qa
    job = await _job(session, ADMIN)
    job.task_id = UUID(context["task_ids"][0])
    await session.commit()
    response = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={
            "expected_revision": row["context_revision"],
            "context": {**context, "job_ids": [str(job.job_id)]},
        },
    )
    assert response.status_code == 200, response.text
    body = {
        "request_id": str(uuid4()),
        "objective": "Inspect evidence before asserting answer leakage",
        "plugin": "run-analysis",
        "editable_paths": ["analyze-runs/SKILL.md"],
        "expected_context_revision": 2,
    }
    base = f"/task-qa/sessions/{row['session_id']}/refinements"
    response = await client.post(base, headers=as_user(ADMIN), json=body)
    assert response.status_code == 200, response.text
    return base, response.json(), body


#: A key as a run's own files hold one, and a key block long enough to matter.
LEAKED = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    + "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n" * 40
    + "-----END RSA PRIVATE KEY-----\n"
)


async def _cited(storage, body: bytes, monkeypatch) -> dict:  # noqa: ANN001
    """The excerpt a citation of raw stored *body* shows."""
    stored = await storage.put_bytes(body)
    source = Source(
        id="s1",
        kind="benchmark_execution",
        digest=stored.digest,
        path="files/t1/trial/agent/log.txt",
        locator="full file staged at this path; read before citing",
        text="",
        omitted_bytes=len(body),
    )
    packet = SimpleNamespace(sources=[source])
    monkeypatch.setattr(service, "read_packet", AsyncMock(return_value=packet))
    row = SimpleNamespace(packet_digest="sha256:" + "0" * 64)
    return await service.source_excerpt(storage, row, "s1")


async def test_a_citation_masks_a_secret_in_a_raw_stored_file(
    bundle_storage, monkeypatch
) -> None:
    """Sources name a tree's raw object now, so the route scrubs what it shows."""
    shown = await _cited(bundle_storage, f"key {LEAKED}\n".encode(), monkeypatch)

    assert LEAKED not in shown["text"]
    assert shown["text"].startswith("key ")
    assert shown["omitted_bytes"] == 0


async def test_a_citation_masks_a_key_block_across_the_excerpt_cut(
    bundle_storage, monkeypatch
) -> None:
    """The scrub sees past the cut, or a block it splits would keep its first half."""
    body = ("x" * 15_000 + "\n" + PEM + "after\n").encode()

    shown = await _cited(bundle_storage, body, monkeypatch)

    assert "MIIEowIBAAKCAQEA" not in shown["text"]
    assert len(shown["text"]) <= 16_000
    assert shown["omitted_bytes"] == 0
