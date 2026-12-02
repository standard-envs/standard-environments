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

from ge_api.db.tables import Analysis, SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
from ge_api.services.plugin_runs import load as load_plugin
from ge_api.services.task_tree import read_manifest
from ge_api.testing import as_user
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.skill_refinement import Packet, Source, content_digest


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










async def install_candidate(session, storage, row_id):
    """Provide a retained plugin result for the API validator to assemble."""
    row = await session.get(SkillRefinement, UUID(row_id), populate_existing=True)
    overlay = await session.get(SkillOverlay, row.base_overlay_id)
    entries = await read_manifest(storage, overlay.manifest_digest)
    original = next(entry for entry in entries if entry.path == "analyze-runs/SKILL.md")
    text = (await storage.get_bytes(original.digest)).decode()
    packet = Packet.model_validate(
        {
            "refinement_id": row_id,
            "objective": row.objective,
            "base_digest": overlay.manifest_digest,
            "files": [
                {"path": original.path, "digest": original.digest, "content": text}
            ],
            "sources": [
                {
                    "id": "trace-1",
                    "kind": "analyst_execution",
                    "digest": content_digest(b"trace"),
                    "path": "trace.json",
                    "text": "Trace",
                    "locator": "step 1",
                }
            ],
        }
    )
    row.packet_digest = (
        await storage.put_bytes(packet.model_dump_json().encode())
    ).digest
    import json

    candidate = {
        "refinement_id": row_id,
        "rationale": "Require checked evidence",
        "changes": [
            {
                "path": original.path,
                "base_digest": original.digest,
                "content": text
                + "\nInspect the cited evidence before drawing a causal conclusion.\n",
                "claims": [
                    {
                        "rationale": "The trace asserted an unchecked cause",
                        "basis": "inferred",
                        "source_ids": ["trace-1"],
                        "expected_effect": "Fewer unsupported claims",
                    }
                ],
            }
        ],
        "counterexamples": ["Missing evidence remains inconclusive"],
        "evaluation_notes": "Use fixed held-out analysis cases",
    }
    payload = json.dumps(candidate).encode()
    blob = await storage.put_bytes(payload)
    manifest = await storage.put_bytes(
        encode_layer_manifest([LayerEntry("candidate.json", blob.digest, len(payload))])
    )
    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind="refinement",
        producer="skill-refinement@0.1.0",
        file_count=1,
        unpacked_bytes=len(payload),
        public_inputs=False,
        status="ready",
        submitted_by=ADMIN,
        manifest_digest=manifest.digest,
        model="fixture",
    )
    session.add(analysis)
    await session.flush()
    row.analysis_id = analysis.analysis_id
    row.status = "queued"
    await session.commit()
    return entries






















def evaluation_group(*, scored=1):
    """Use the actual validated projection consumed by the adoption gate."""
    from datetime import UTC, datetime

    from ge_api.schemas import RunGroupRead

    return RunGroupRead.model_validate(
        {
            "group_id": str(uuid4()),
            "dataset_id": None,
            "dataset_manifest_digest": "sha256:" + "1" * 64,
            "task_set_digest": "sha256:" + "2" * 64,
            "comparison_fingerprint": None,
            "selected_task_count": 1,
            "total_task_count": 1,
            "target_count": 1,
            "n_attempts": 1,
            "automatic_retry": {"max_retries": 0, "spend_ceiling_usd": "100"},
            "planned_trial_count": 1,
            "submitted_by": ADMIN,
            "created_at": datetime.now(UTC),
            "environment": "docker",
            "trial_data_visible": True,
            "targets": [],
            "children": [],
            "elapsed_seconds": None,
            "cost_usd": None,
            "harbor_aggregates": [],
            "progress": {
                "queued_count": 0,
                "running_count": 0,
                "terminal_count": 1,
                "succeeded_count": 1,
                "failed_count": 0,
                "cancelled_count": 0,
            },
            "attempts": {
                "complete_count": 1,
                "scored_count": scored,
                "void_count": 0,
                "unscored_count": 1 - scored,
                "total_count": 1,
            },
        }
    )




































async def add_evaluation_members(session, benchmark_id, task_ids):
    """Pin evaluation fixtures to the same exact membership shape as production."""
    from ge_api.db.tables import CustomBenchmarkTask, Task

    for ordinal, task_id in enumerate(task_ids):
        task = await session.get(Task, UUID(task_id))
        session.add(
            CustomBenchmarkTask(
                benchmark_id=UUID(benchmark_id),
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()














































async def _qa_comparison_whose_key_was_revoked(
    client, session, bundle_storage, refinement, field: str
):
    """Launch a Task QA comparison whose arms name one key in `field`, cancel its jobs
    and revoke the key; return the proposal, request, response and a spare key."""
    import sqlalchemy as sa
    from custom_benchmarks_api_support import _create

    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    async def store_key(label: str) -> str:
        """Store an Anthropic API key for the admin, as Settings does; return its id."""
        created = await client.post(
            "/settings/credentials",
            json={
                "provider": "anthropic",
                "kind": "api_key",
                "label": label,
                "secret": "sk-ant-api03-" + label.ljust(8, "x") * 6,
            },
            headers=as_user(ADMIN),
        )
        assert created.status_code == 201, created.text
        return created.json()["credential_id"]

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    benchmark = await _create(client, user=ADMIN)
    await add_evaluation_members(
        session, benchmark["benchmark_id"], row.context["task_ids"]
    )
    proposal = await service.prepare_comparison(
        session,
        bundle_storage,
        principal,
        row,
        list(map(UUID, row.context["task_ids"])),
        UUID(benchmark["benchmark_id"]),
    )
    await session.commit()
    named = await store_key("qa_named")
    request = {
        "custom_benchmark_id": benchmark["benchmark_id"],
        "idempotency_key": str(uuid4()),
        "qa_proposal_id": str(proposal.proposal_id),
        "selection": {"mode": "subset", "task_ids": row.context["task_ids"]},
        "runs": [
            {
                "agents": ["nop"],
                "sandbox": {"provider": "docker"},
                field: named,
                "skill_overlay_id": proposal.experiment[key],
            }
            for key in ["committed_overlay_id", "edited_overlay_id"]
        ],
    }
    first = await client.post(
        "/run-groups/comparisons", headers=as_user(ADMIN), json=request
    )
    assert first.status_code == 202, first.text
    groups = first.json()["groups"]
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [
                    UUID(child["job_id"])
                    for group in groups
                    for child in group["children"]
                ]
            )
        )
        .values(status=RunStatus.CANCELLED)
    )
    await session.commit()
    revoked = await client.delete(
        f"/settings/credentials/{named}", headers=as_user(ADMIN)
    )
    assert revoked.status_code == 200, revoked.text
    spare = await store_key("qa_spare")
    return proposal, request, first.json(), spare




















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
