"""Immutable skill bundles, reviewed evaluation and private adoption."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_analyses_api import _job
from test_plugin_runs_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import Analysis, SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
from ge_api.services.task_tree import read_manifest
from ge_api.testing import as_user
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.skill_refinement import Packet, content_digest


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


async def test_prepare_is_private_idempotent_and_does_not_launch(
    client, session, refinement
):
    """Preparation cannot launch, activate a skill or expose another conversation."""
    base, row, body = refinement
    again = await client.post(base, headers=as_user(ADMIN), json=body)
    assert again.json()["refinement_id"] == row["refinement_id"]
    assert again.json()["analysis_id"] is None
    conflict = await client.post(
        base, headers=as_user(ADMIN), json={**body, "objective": "different"}
    )
    assert conflict.status_code == 409
    assert (await client.get(base, headers=as_user("dev-lab"))).status_code == 404
    early = await client.post(
        base + f"/{row['refinement_id']}/decision",
        headers=as_user(ADMIN),
        json={"decision": "activate", "reason": "Looks good"},
    )
    assert early.status_code == 409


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
        producer="trace-to-skill@0.1.0",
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


async def test_candidate_preserves_complete_bundle_and_cannot_activate_without_eval(
    client, session, bundle_storage, refinement
):
    """Only named prose changes; all other files keep their exact hashes."""
    base, record, _ = refinement
    entries = await install_candidate(session, bundle_storage, record["refinement_id"])
    response = await client.get(base, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    row = response.json()[0]
    assert row["status"] == "proposed"
    assert row["diffs"] and "+Inspect the cited evidence" in row["diffs"][0]["diff"]
    overlay = await session.get(SkillOverlay, UUID(row["candidate_overlay_id"]))
    candidate = await read_manifest(bundle_storage, overlay.manifest_digest)
    assert {entry.path for entry in candidate} == {entry.path for entry in entries}
    assert {
        entry.path: entry.digest
        for entry in candidate
        if entry.path != "analyze-runs/SKILL.md"
    } == {
        entry.path: entry.digest
        for entry in entries
        if entry.path != "analyze-runs/SKILL.md"
    }
    refused = await client.post(
        base + f"/{row['refinement_id']}/decision",
        headers=as_user(ADMIN),
        json={"decision": "activate", "reason": "Looks fine"},
    )
    assert refused.status_code == 409
    rejected = await client.post(
        base + f"/{row['refinement_id']}/decision",
        headers=as_user(ADMIN),
        json={
            "decision": "reject",
            "reason": "Need a counterexample from the second trace",
        },
    )
    assert rejected.status_code == 200, rejected.text
    restored = (await client.get(base, headers=as_user(ADMIN))).json()[0]
    assert (
        restored["feedback"][-1]["reason"]
        == "Need a counterexample from the second trace"
    )
    assert restored["status"] == "rejected"


async def test_override_preserves_nested_assets_and_adds_inputs(
    session, users, bundle_storage
):
    """Exact overlay bytes and executable mode survive staging with a new input tree."""
    from ge_core.run_plugins import plugin, plugins_root

    blob = await bundle_storage.put_bytes(b"script")
    entries = [
        LayerEntry("analyze-runs", directory=True),
        LayerEntry("analyze-runs/scripts", directory=True),
        LayerEntry("analyze-runs/scripts/check.py", blob.digest, 6, mode=0o755),
    ]
    overlay = await service.overlay_from_entries(
        session, bundle_storage, ADMIN, entries, "baseline"
    )
    reference = await service.publish_override(
        session,
        bundle_storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        plugin("run-analysis", plugins_root()),
        overlay.overlay_id,
        [LayerEntry("deep/a/b.txt", blob.digest, 6)],
    )
    from ge_core.bundle import skill_reference_parts

    staged = await read_manifest(bundle_storage, skill_reference_parts(reference)[0])
    assert (
        next(entry for entry in staged if entry.path.endswith("check.py")).mode == 0o755
    )
    assert {"analyze-runs/inputs/deep", "analyze-runs/inputs/deep/a"}.issubset(
        {entry.path for entry in staged if entry.directory}
    )


async def test_inputs_are_frozen_and_candidate_uses_the_retained_packet(
    client, session, api_app, refinement
):
    """Retrying staging reuses the exact retained packet bytes."""
    from test_plugin_inputs import _reads

    async def no_lane(job, phase):
        """No trial artifacts exist for this completed fixture job."""
        return None

    base, record, _ = refinement
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    entries = await service.refinement_inputs(
        session, _reads(api_app, no_lane), principal, UUID(record["refinement_id"])
    )
    packet_entry = next(entry for entry in entries if entry.path == "packet.json")
    packet = Packet.model_validate_json(
        await api_app.state.services.storage.get_bytes(packet_entry.digest)
    )
    assert packet.files[0].path == "analyze-runs/SKILL.md"
    assert any(source.kind == "benchmark_execution" for source in packet.sources)
    again = await service.refinement_inputs(
        session, _reads(api_app, no_lane), principal, UUID(record["refinement_id"])
    )
    assert (
        next(entry.digest for entry in again if entry.path == "packet.json")
        == packet_entry.digest
    )
    source = await client.get(
        base + f"/{record['refinement_id']}/evidence?source_id=human-objective",
        headers=as_user(ADMIN),
    )
    assert source.json()["text"] == record["objective"]
    assert (
        await client.get(
            base + f"/{record['refinement_id']}/evidence?source_id=outside",
            headers=as_user(ADMIN),
        )
    ).status_code == 404


async def test_skill_comparison_has_independent_eval_scope_and_fixed_arms(
    client, session, bundle_storage, refinement
):
    """Analyst evaluation can use another benchmark with a fixed judge."""
    from copy import deepcopy

    from fastapi import HTTPException
    from test_custom_benchmarks_api import _create

    from ge_api.schemas import RunGroupComparisonSubmitRequest
    from ge_api.services.task_qa_proposals import validate_experiment

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = (await client.get(base, headers=as_user(ADMIN))).json()[0]
    benchmark = await _create(client, user=ADMIN)
    stored = await session.get(
        SkillRefinement, UUID(record["refinement_id"]), populate_existing=True
    )
    task_ids = stored.context["task_ids"]
    response = await client.post(
        base + f"/{row['refinement_id']}/experiment",
        headers=as_user(ADMIN),
        json={"benchmark_id": benchmark["benchmark_id"], "task_ids": task_ids},
    )
    assert response.status_code == 200, response.text
    proposal = response.json()
    spec = proposal["spec"]
    assert spec["task_drafts"] == {}
    arm = {"agents": ["nop"], "sandbox": {"provider": "docker"}}
    body = {
        "custom_benchmark_id": benchmark["benchmark_id"],
        "idempotency_key": "refinement-eval",
        "selection": {"mode": "subset", "task_ids": task_ids},
        "runs": [
            {**arm, "skill_overlay_id": spec["committed_overlay_id"]},
            {**arm, "skill_overlay_id": spec["edited_overlay_id"]},
        ],
    }
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    changed = deepcopy(body)
    changed["runs"][1]["judge_credential_id"] = str(uuid4())
    with pytest.raises(HTTPException, match="Keep model, judge"):
        await validate_experiment(
            session,
            principal,
            UUID(proposal["proposal_id"]),
            RunGroupComparisonSubmitRequest.model_validate(changed),
        )
    valid = await validate_experiment(
        session,
        principal,
        UUID(proposal["proposal_id"]),
        RunGroupComparisonSubmitRequest.model_validate(body),
    )
    assert valid.status == "evaluation_ready"
    assert (
        valid.experiment["approved_request"]["custom_benchmark_id"]
        == benchmark["benchmark_id"]
    )
    assert stored.status == "proposed"


async def test_adoption_requires_scored_comparison_and_supports_cas_rollback(
    client, session, bundle_storage, refinement, monkeypatch
):
    """Adoption refuses stale decisions and can restore the shipped skill."""
    from fastapi import HTTPException
    from test_custom_benchmarks_api import _create

    from ge_api.refinement_schemas import RefinementDecision
    from ge_api.services import run_groups

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = (await client.get(base, headers=as_user(ADMIN))).json()[0]
    stored = await session.get(
        SkillRefinement, UUID(row["refinement_id"]), populate_existing=True
    )
    benchmark = await _create(client, user=ADMIN)
    prepared = await service.prepare_comparison(
        session,
        bundle_storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        stored,
        [UUID(value) for value in stored.context["task_ids"]],
        UUID(benchmark["benchmark_id"]),
    )
    prepared.result = {**prepared.result, "group_ids": [str(uuid4()), str(uuid4())]}
    result = SimpleNamespace(
        progress=SimpleNamespace(
            running_count=0, queued_count=0, failed_count=0, cancelled_count=0
        ),
        planned_trial_count=1,
        attempts=SimpleNamespace(scored_count=0),
        model_dump=lambda **kwargs: {"planned_trial_count": 1},
    )

    async def comparison_result(*args):
        """Return controlled completion projections; no paid execution is fabricated."""
        return result

    monkeypatch.setattr(run_groups, "read_run_group", comparison_result)
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    decision = RefinementDecision(
        decision="activate", reason="Reviewed controlled results"
    )
    with pytest.raises(HTTPException, match="both evaluation arms"):
        await service.decide(session, principal, stored, decision)
    result.attempts.scored_count = 1
    await service.decide(session, principal, stored, decision)
    await session.flush()
    assert (
        await service.active_plugin_overlay(
            session, principal, "run-analysis", stored.target["plugin_version"]
        )
        == stored.candidate_overlay_id
    )
    with pytest.raises(HTTPException, match="Active skill changed"):
        await service.decide(
            session,
            principal,
            stored,
            RefinementDecision(decision="rollback", reason="Stale tab"),
        )
    await service.decide(
        session,
        principal,
        stored,
        RefinementDecision(
            decision="rollback",
            reason="Restore shipped baseline",
            expected_active_id=stored.refinement_id,
        ),
    )
    await session.flush()
    assert stored.status == "rolled_back"
    assert (
        await service.active_plugin_overlay(
            session, principal, "run-analysis", stored.target["plugin_version"]
        )
        is None
    )


async def test_launch_uses_shared_plugin_settings_and_reuses_execution(
    client, session, refinement
):
    """Explicit launch queues exactly one ordinary plugin execution for the snapshot."""
    from test_plugin_runs_api import CODEX_PICK

    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.plugin_inputs import staging_target

    base, record, _ = refinement
    stored = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, stored.session_id)
    saved = await client.put(
        "/settings/plugins/trace-to-skill",
        headers=as_user(ADMIN),
        json={
            "launch": "admins",
            **CODEX_PICK,
            "credential_id": str(conversation.credential_id),
        },
    )
    assert saved.status_code == 200, saved.text
    route = base + f"/{record['refinement_id']}/launch"
    first = await client.post(route, headers=as_user(ADMIN))
    assert first.status_code == 200, first.text
    again = await client.post(route, headers=as_user(ADMIN))
    assert again.status_code == 200, again.text
    assert again.json()["analysis_id"] == first.json()["analysis_id"]
    analysis = await session.get(Analysis, UUID(first.json()["analysis_id"]))
    target = await staging_target(session, analysis)
    assert str(target.spec.refinement_id) == record["refinement_id"]
    assert analysis.producer == "trace-to-skill@0.1.0"
    assert not analysis.public_inputs
