"""Immutable skill bundles, reviewed evaluation and private adoption."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_analyses_api import _job
from test_plugin_runs_api import ADMIN
from test_plugin_runs_api import run_files as run_files  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import Analysis, SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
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


async def test_refinement_tool_reads_detail_and_cites_the_requested_excerpt(
    client, session, api_app, bundle_storage, refinement
):
    """Conversation tools retain exact citations for both successful review reads."""
    import json

    from test_plugin_inputs import _reads

    from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
    from ge_api.services.task_qa_tools import QaTools

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    refreshed = await collected(client, session, bundle_storage, base)
    assert refreshed.status_code == 200, refreshed.text
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    turn = TaskQaTurn(context=conversation.context, evidence=[])
    tools = QaTools(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        conversation,
        turn,
        _reads(api_app, None),
    )
    args = {"refinement_id": str(row.refinement_id)}
    detail = await tools.call("refinement", args)
    assert detail["refinement_id"] == str(row.refinement_id)
    assert detail["objective"] == record["objective"]
    assert detail["candidate"]["rationale"] == "Require checked evidence"
    assert detail["diffs"]
    excerpt = await tools.call("refinement", {**args, "source_id": "trace-1"})
    assert excerpt["id"] == "trace-1"
    assert excerpt["path"] == "trace.json"
    assert excerpt["text"] == "Trace"
    assert turn.evidence == [
        {
            "kind": "skill_refinement",
            "refinement_id": str(row.refinement_id),
            "digest": content_digest(json.dumps(result, sort_keys=True).encode()),
            "basis": "retrieved",
        }
        for result in (detail, excerpt)
    ]
    again = await tools.call("refinement", {**args, "source_id": "trace-1"})
    assert again == excerpt
    assert len(turn.evidence) == 2


async def test_prepare_is_private_idempotent_and_does_not_launch(
    client, session, refinement
):
    """Preparation cannot launch, activate a skill or expose another conversation."""
    base, row, body = refinement
    again = await client.post(base, headers=as_user(ADMIN), json=body)
    assert again.json()["refinement_id"] == row["refinement_id"]
    assert again.json()["analysis_id"] is None
    # The chat places each revision among its turns by this timestamp.
    stored = await session.get(SkillRefinement, UUID(row["refinement_id"]))
    assert again.json()["created_at"] == stored.created_at.isoformat()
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


@pytest.mark.parametrize("revoke_source", [False, True])
async def test_preparation_replay_reauthorizes_its_frozen_evidence(
    client, session, refinement, bundle_storage, revoke_source
):
    """Idempotent replay authorizes the original scope after conversation edits."""
    from ge_api.db.tables import JobSubmission

    base, record, body = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    await install_candidate(session, bundle_storage, record["refinement_id"])
    refreshed = await collected(client, session, bundle_storage, base)
    assert refreshed.status_code == 200, refreshed.text
    rejected = await client.post(
        base + f"/{record['refinement_id']}/decision",
        headers=as_user(ADMIN),
        json={"decision": "reject", "reason": "Private source-derived feedback"},
    )
    assert rejected.status_code == 200, rejected.text
    await session.refresh(row)
    assert row.candidate and row.feedback
    changed = await client.put(
        base.removesuffix("/refinements") + "/context",
        headers=as_user(ADMIN),
        json={"expected_revision": body["expected_context_revision"], "context": {}},
    )
    assert changed.status_code == 200, changed.text
    if revoke_source:
        job = await session.get(JobSubmission, UUID(row.context["job_ids"][0]))
        job.task_id = None
        await session.commit()
    response = await client.post(base, headers=as_user(ADMIN), json=body)
    if revoke_source:
        assert response.status_code == 404, response.text
        assert "Private source-derived" not in response.text
        history = await client.get(base, headers=as_user(ADMIN))
        assert history.status_code == 200
        assert history.json()[0]["evidence_unavailable"]
        assert history.json()[0]["candidate"] == {}
        assert history.json()[0]["feedback"] == []
    else:
        assert response.status_code == 200, response.text
        assert response.json()["refinement_id"] == record["refinement_id"]
        assert response.json()["candidate"] == row.candidate
        assert response.json()["feedback"] == row.feedback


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
    response = await collected(client, session, bundle_storage, base)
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
    restored = (await collected(client, session, bundle_storage, base)).json()[0]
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
    script = next(entry for entry in staged if entry.path.endswith("check.py"))
    assert script.mode == 0o755
    assert script.digest == blob.digest
    assert await bundle_storage.get_bytes(script.digest) == b"script"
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
    row = (await collected(client, session, bundle_storage, base)).json()[0]
    benchmark = await _create(client, user=ADMIN)
    stored = await session.get(
        SkillRefinement, UUID(record["refinement_id"]), populate_existing=True
    )
    task_ids = stored.context["task_ids"]
    await add_evaluation_members(session, benchmark["benchmark_id"], task_ids)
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
    row = (await collected(client, session, bundle_storage, base)).json()[0]
    stored = await session.get(
        SkillRefinement, UUID(row["refinement_id"]), populate_existing=True
    )
    benchmark = await _create(client, user=ADMIN)
    await add_evaluation_members(
        session, benchmark["benchmark_id"], stored.context["task_ids"]
    )
    prepared = await service.prepare_comparison(
        session,
        bundle_storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        stored,
        [UUID(value) for value in stored.context["task_ids"]],
        UUID(benchmark["benchmark_id"]),
    )
    prepared.result = {**prepared.result, "group_ids": [str(uuid4()), str(uuid4())]}
    await session.flush()
    result = evaluation_group(scored=0)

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
    await session.commit()

    async def revoked(*args):
        """A fully evaluated candidate can lose source access before adoption."""
        raise HTTPException(404, "Frozen source revoked")

    with monkeypatch.context() as patch:
        patch.setattr(service, "authorize_context", revoked)
        for action in ("activate", "reject"):
            response = await client.post(
                base + f"/{stored.refinement_id}/decision",
                headers=as_user(ADMIN),
                json={"decision": action, "reason": "Direct stale request"},
            )
            assert response.status_code == 404, response.text
    from ge_core.run_plugins import PluginManifestError

    def missing_plugin(*args):
        """A deployment can remove or invalidate the previously installed package."""
        raise PluginManifestError("plugin unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(service, "plugin", missing_plugin)
        with pytest.raises(HTTPException, match="installed plugin version") as error:
            await service.decide(session, principal, stored, decision)
        assert error.value.status_code == 409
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


@pytest.mark.parametrize("change", ["reset", "replace", "activate"])
@pytest.mark.parametrize("already_queued", [False, True])
async def test_induction_admission_checks_baseline_but_reuses_queued_execution(
    client, session, refinement, change, already_queued
):
    """Changed baselines block new paid work without replacing queued snapshots."""
    import sqlalchemy as sa
    from test_plugin_runs_api import CODEX_PICK

    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    previous = SkillRefinement(
        session_id=row.session_id,
        request_id=uuid4(),
        target={"key": row.target["key"]},
        context=row.context,
        objective="Previous candidate",
        base_overlay_id=row.base_overlay_id,
        candidate_overlay_id=row.base_overlay_id,
        status="active",
    )
    session.add(previous)
    await session.flush()
    activation = SkillActivation(
        owner_id=ADMIN,
        target_key=row.target["key"],
        refinement_id=None if change == "activate" else previous.refinement_id,
        history=[],
    )
    session.add(activation)
    row.target = {
        **row.target,
        "expected_active_id": None
        if change == "activate"
        else str(previous.refinement_id),
    }
    await session.commit()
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
    if already_queued:
        first = await client.post(route, headers=as_user(ADMIN))
        assert first.status_code == 200, first.text
    if change == "reset":
        reset = await client.post(
            "/task-qa/skill-activations/reset",
            headers=as_user(ADMIN),
            json={
                "target_key": row.target["key"],
                "expected_active_id": str(previous.refinement_id),
            },
        )
        assert reset.status_code == 200, reset.text
    else:
        replacement = SkillRefinement(
            session_id=row.session_id,
            request_id=uuid4(),
            target=previous.target,
            context=row.context,
            objective="Replacement candidate",
            base_overlay_id=row.base_overlay_id,
            candidate_overlay_id=row.base_overlay_id,
            status="active",
        )
        session.add(replacement)
        await session.flush()
        activation.refinement_id = replacement.refinement_id
        await session.commit()
    response = await client.post(route, headers=as_user(ADMIN))
    if already_queued:
        assert response.status_code == 200, response.text
        assert response.json()["analysis_id"] == first.json()["analysis_id"]
    else:
        assert response.status_code == 409, response.text
        assert "Active skill changed" in response.text
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(Analysis)) == 0
        )


@pytest.mark.parametrize("terminal", ["failed", "cancelled"])
async def test_launch_uses_shared_plugin_settings_and_reuses_execution(
    client, session, bundle_storage, refinement, terminal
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
    assert analysis.producer == "trace-to-skill@0.4.0"
    assert not analysis.public_inputs
    analysis.status = terminal
    await session.commit()
    retry = await client.post(route, headers=as_user(ADMIN))
    assert retry.status_code == 409, retry.text
    assert "Create a revision" in retry.text
    refreshed = await collected(client, session, bundle_storage, base)
    assert refreshed.json()[0]["status"] == terminal
    child = await client.post(
        base,
        headers=as_user(ADMIN),
        json={
            **refinement[2],
            "request_id": str(uuid4()),
            "parent_id": record["refinement_id"],
        },
    )
    assert child.status_code == 200, child.text
    launched = await client.post(
        base + f"/{child.json()['refinement_id']}/launch", headers=as_user(ADMIN)
    )
    assert launched.status_code == 200, launched.text
    assert launched.json()["analysis_id"] != str(analysis.analysis_id)
    await session.refresh(stored)
    assert stored.analysis_id == analysis.analysis_id
    from ge_api.services.analyses import analysis_facts

    owner = await analysis_facts(
        session, [analysis], Principal(user_id=ADMIN, role=Role.ADMIN)
    )
    stranger = await analysis_facts(
        session, [analysis], Principal(user_id="dev-reviewer", role=Role.ADMIN)
    )
    assert analysis.analysis_id in owner.readable
    assert analysis.analysis_id not in stranger.readable


@pytest.mark.parametrize("override", [False, True])
async def test_staged_inputs_include_complete_baseline(
    client, session, api_app, bundle_storage, refinement, override
):
    """Worker staging retains the published baseline through both input publishers."""
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_plugin_inputs import _reads

    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.plugin_inputs import StagingTarget, stage_plugin_run
    from ge_api.services.analyses import AnalysisTargetSpec
    from ge_core.bundle import skill_reference_parts
    from ge_core.run_plugins import plugin, plugins_root, publish_skill

    async def no_lane(job, phase):
        """No external artifacts are needed for this staging assertion."""
        return None

    _, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    baseline = await session.get(SkillOverlay, row.base_overlay_id)
    original = await read_manifest(bundle_storage, baseline.manifest_digest)
    assert any(e.directory for e in original)
    assert any(e.path.startswith("analyze-runs/scripts/") for e in original)
    found = plugin("trace-to-skill", plugins_root())
    overlay_id = None
    if override:
        reference = await publish_skill(found, bundle_storage)
        entries = await read_manifest(
            bundle_storage, skill_reference_parts(reference)[0]
        )
        overlay = await service.overlay_from_entries(
            session, bundle_storage, ADMIN, entries, "Induction override"
        )
        overlay_id = overlay.overlay_id
        await session.commit()
    target = StagingTarget(
        AnalysisTargetSpec(
            kind=AnalysisTarget.REFINEMENT, refinement_id=row.refinement_id
        ),
        Principal(user_id=ADMIN, role=Role.ADMIN),
        skill_overlay_id=overlay_id,
        admitted_producer=f"{found.name}@{found.version}",
    )
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    reference, _ = await stage_plugin_run(
        target, found, sessionmaker=sessions, reads=_reads(api_app, no_lane)
    )
    repeated, _ = await stage_plugin_run(
        target, found, sessionmaker=sessions, reads=_reads(api_app, no_lane)
    )
    assert repeated == reference
    staged = await read_manifest(bundle_storage, skill_reference_parts(reference)[0])
    by_path = {entry.path: entry for entry in staged}
    assert len(by_path) == len(staged)
    for entry in original:
        retained = by_path[f"trace-to-skill/inputs/baseline/{entry.path}"]
        assert (retained.digest, retained.size, retained.mode, retained.directory) == (
            entry.digest,
            entry.size,
            entry.mode,
            entry.directory,
        )
        if entry.digest:
            assert await bundle_storage.get_bytes(
                retained.digest
            ) == await bundle_storage.get_bytes(entry.digest)


async def test_active_revision_survives_evidence_revocation(
    session, bundle_storage, refinement, monkeypatch
):
    """Using and clearing an owned revision does not read its former evidence."""
    from fastapi import HTTPException

    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.refinement_schemas import RefinementDecision

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    row.status = "active"
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=row.target["key"],
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.flush()

    async def revoked(*args, **kwargs):
        """Represent a source whose authorization has since been revoked."""
        raise HTTPException(404, "Source revoked")

    monkeypatch.setattr(service, "authorize_context", revoked)
    assert (
        await service.active_plugin_overlay(
            session, principal, "run-analysis", row.target["plugin_version"]
        )
        == row.candidate_overlay_id
    )
    with pytest.raises(HTTPException, match="Source revoked"):
        await service.authorized_refinement(session, principal, row.refinement_id)
    await service.decide(
        session,
        principal,
        row,
        RefinementDecision(
            decision="rollback",
            reason="Clear override",
            expected_active_id=row.refinement_id,
        ),
    )
    assert row.status == "rolled_back"


@pytest.mark.parametrize("large", [False, True])
async def test_summary_only_result_is_a_reviewable_no_candidate(
    client, session, bundle_storage, refinement, large
):
    """Insufficient evidence retains the explanation without producing an overlay."""
    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    analysis = await session.get(Analysis, row.analysis_id)
    text = b"Evidence does not support a reusable change."
    if large:
        text *= 45000
    blob = await bundle_storage.put_bytes(text)
    analysis.manifest_digest = (
        await bundle_storage.put_bytes(
            encode_layer_manifest([LayerEntry("SUMMARY.md", blob.digest, len(text))])
        )
    ).digest
    await session.commit()
    from ge_api.services.analyses import read_analysis_file

    assert (
        await read_analysis_file(session, bundle_storage, analysis, "SUMMARY.md")
    ).content == text.decode()
    response = await collected(client, session, bundle_storage, base)
    assert response.status_code == 200, response.text
    assert response.json()[0]["status"] == "no_candidate", response.text
    assert response.json()[0]["feedback"][-1]["outcome"] == text.decode()[:4096]
    assert await bundle_storage.get_bytes(blob.digest) == text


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


async def test_comparison_route_records_adoption_arms_and_rollback_chain(
    client, session, bundle_storage, refinement, monkeypatch
):
    """Join the comparison writer to adoption and restore the predecessor revision."""
    from fastapi import HTTPException
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables.task_qa import TaskQaProposal
    from ge_api.refinement_schemas import RefinementDecision
    from ge_api.routers import run_groups as router
    from ge_api.schemas import RunGroupComparisonRead
    from ge_api.services import run_groups

    base, record, body = refinement
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    benchmark = await _create(client, user=ADMIN)
    initial = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    await add_evaluation_members(
        session, benchmark["benchmark_id"], initial.context["task_ids"]
    )
    groups = [evaluation_group(), evaluation_group()]
    for group in groups:
        group.custom_benchmark_id = UUID(benchmark["benchmark_id"])

    async def submit(*args, **kwargs):
        """Replace admission; the real route persists comparison lineage."""
        return RunGroupComparisonRead(comparison_id=uuid4(), groups=groups)

    async def read(db, group_id, principal):
        """Return validated retained projections for the two recorded arms."""
        return next(group for group in groups if group.group_id == group_id)

    monkeypatch.setattr(router, "submit_comparison", submit)
    monkeypatch.setattr(run_groups, "read_run_group", read)
    previous = None
    for index in range(2):
        if index:
            response = await client.post(
                base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
            )
            assert response.status_code == 200, response.text
            record = response.json()
        await install_candidate(session, bundle_storage, record["refinement_id"])
        response = await collected(client, session, bundle_storage, base)
        assert response.status_code == 200, response.text
        stored = await session.get(
            SkillRefinement, UUID(record["refinement_id"]), populate_existing=True
        )
        proposal = await service.prepare_comparison(
            session,
            bundle_storage,
            principal,
            stored,
            list(map(UUID, stored.context["task_ids"])),
            UUID(benchmark["benchmark_id"]),
        )
        await session.commit()
        request = {
            "custom_benchmark_id": benchmark["benchmark_id"],
            "idempotency_key": str(uuid4()),
            "qa_proposal_id": str(proposal.proposal_id),
            "selection": {"mode": "subset", "task_ids": stored.context["task_ids"]},
            "runs": [
                {
                    "agents": ["nop"],
                    "sandbox": {"provider": "docker"},
                    "skill_overlay_id": proposal.experiment[key],
                }
                for key in ["committed_overlay_id", "edited_overlay_id"]
            ],
        }
        response = await client.post(
            "/run-groups/comparisons", headers=as_user(ADMIN), json=request
        )
        assert response.status_code == 202, response.text
        proposal = await session.get(
            TaskQaProposal, proposal.proposal_id, populate_existing=True
        )
        assert proposal.result["group_ids"] == [str(group.group_id) for group in groups]
        decision = RefinementDecision(
            decision="activate",
            reason="Reviewed results",
            expected_active_id=previous.refinement_id if previous else None,
        )
        recorded_result = proposal.result
        proposal.result = {
            **recorded_result,
            "group_ids": recorded_result["group_ids"][:1],
        }
        with pytest.raises(HTTPException, match="Launch the reviewed"):
            await service.decide(session, principal, stored, decision)
        proposal.result = recorded_result
        if previous:
            original_target = stored.target
            stored.target = {**original_target, "expected_active_id": None}
            await session.flush()
            with pytest.raises(HTTPException, match="baseline is no longer"):
                await service.decide(session, principal, stored, decision)
            stored.target = original_target
            await session.flush()
        for field in [
            "running_count",
            "queued_count",
            "failed_count",
            "cancelled_count",
        ]:
            setattr(groups[0].progress, field, 1)
            with pytest.raises(HTTPException, match="both evaluation arms"):
                await service.decide(session, principal, stored, decision)
            setattr(groups[0].progress, field, 0)
        groups[0].planned_trial_count = 0
        with pytest.raises(HTTPException, match="both evaluation arms"):
            await service.decide(session, principal, stored, decision)
        groups[0].planned_trial_count = 1
        await service.decide(session, principal, stored, decision)
        await session.commit()
        if previous:
            assert previous.status == "superseded"
            await service.decide(
                session,
                principal,
                stored,
                RefinementDecision(
                    decision="rollback",
                    reason="Restore prior skill",
                    expected_active_id=stored.refinement_id,
                ),
            )
            assert previous.status == "active"
            assert (
                await service.active_plugin_overlay(
                    session, principal, "run-analysis", stored.target["plugin_version"]
                )
                == previous.candidate_overlay_id
            )
        previous = stored


@pytest.mark.parametrize("downgraded", [False, True])
@pytest.mark.parametrize("broken_package", [None, "target", "unrelated"])
async def test_reset_and_stale_version_remain_recoverable(
    client,
    session,
    bundle_storage,
    refinement,
    downgraded,
    broken_package,
    tmp_path,
    monkeypatch,
):
    """Settings can clear a stale revision without exposing any source content."""
    from ge_api.db.tables.skill_refinements import SkillActivation

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=row.target["key"],
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.commit()
    assert (
        await service.active_plugin_overlay(
            session, principal, "run-analysis", "new-version"
        )
        is None
    )
    user = ADMIN
    if downgraded:
        from ge_api.db.tables.task_qa import TaskQaSession

        user = "dev-contributor"
        conversation = await session.get(TaskQaSession, row.session_id)
        conversation.owner_id = user
        activation = await session.get(SkillActivation, (ADMIN, row.target["key"]))
        activation.owner_id = user
        await session.commit()
    denied = await client.post(
        "/task-qa/skill-activations/reset",
        headers=as_user("dev-lab"),
        json={
            "target_key": row.target["key"],
            "expected_active_id": str(row.refinement_id),
        },
    )
    assert denied.status_code in {403, 404}
    if broken_package:
        import shutil

        root = tmp_path / "broken-registry"
        shutil.copytree(service.plugins_root() / "run-analysis", root / "run-analysis")
        if broken_package == "target":
            service.plugin("run-analysis", root).skill_entry.unlink()
        else:
            broken = root / "invalid-plugin"
            broken.mkdir()
            (broken / "plugin.toml").write_text("[invalid TOML")
        monkeypatch.setenv("GE_PLUGINS_ROOT", str(root))
    response = await client.get("/task-qa/skill-activations", headers=as_user(user))
    assert response.status_code == 200, response.text
    assert response.json()[0]["refinement_id"] == str(row.refinement_id)
    assert response.json()[0]["compatible"] is (not broken_package)
    assert (
        await client.get("/task-qa/skill-activations", headers=as_user("dev-lab"))
    ).json() == []
    response = await client.post(
        "/task-qa/skill-activations/reset",
        headers=as_user(user),
        json={
            "target_key": row.target["key"],
            "expected_active_id": str(row.refinement_id),
        },
    )
    assert response.status_code == 200, response.text
    await session.refresh(row)
    assert row.status == "rolled_back"
    assert row.feedback[-1]["decision"] == "reset"
    assert (
        await client.get("/task-qa/skill-activations", headers=as_user(user))
    ).json() == []


async def test_benchmark_default_is_explicit_and_preserves_frozen_arms(
    session, bundle_storage, refinement
):
    """Null keeps image skills; only a requested default resolves the active overlay."""
    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.schemas import RunGroupSubmitRequest

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    benchmark_id = uuid4()
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=f"benchmark:{benchmark_id}",
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.flush()
    request = RunGroupSubmitRequest.model_validate(
        {
            "custom_benchmark_id": str(benchmark_id),
            "idempotency_key": "default",
            "selection": {"mode": "all"},
            "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
        }
    )
    assert (
        await service.benchmark_skill_default(session, principal, request)
    ).run.skill_overlay_id is None
    request.run.use_active_skill = True
    assert (
        await service.benchmark_skill_default(session, principal, request)
    ).run.skill_overlay_id == row.candidate_overlay_id
    request.run.skill_overlay_id = row.base_overlay_id
    assert (
        await service.benchmark_skill_default(session, principal, request)
    ).run.skill_overlay_id == row.base_overlay_id


@pytest.mark.parametrize("opt_in", [False, True])
async def test_benchmark_active_skill_is_frozen_through_submit_route(
    client, session, bundle_storage, refinement, opt_in, api_app
):
    """HTTP launches freeze the active overlay only when the caller opts in."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import JobSubmission, RunGroup
    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    await service.collect_candidate(
        session, bundle_storage, Principal(user_id=ADMIN, role=Role.ADMIN), row
    )
    benchmark = await _create(client, user=ADMIN)
    await add_evaluation_members(
        session, benchmark["benchmark_id"], row.context["task_ids"]
    )
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=f"benchmark:{benchmark['benchmark_id']}",
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.commit()
    run = {"agents": ["nop"], "sandbox": {"provider": "docker"}}
    if opt_in:
        run["use_active_skill"] = True
    response = await client.post(
        "/run-groups",
        headers=as_user(ADMIN),
        json={
            "custom_benchmark_id": benchmark["benchmark_id"],
            "idempotency_key": str(uuid4()),
            "selection": {"mode": "all"},
            "run": run,
        },
    )
    assert response.status_code == 202, response.text
    group = response.json()
    stored = await session.get(RunGroup, UUID(group["group_id"]))
    expected = str(row.candidate_overlay_id) if opt_in else None
    assert stored.launch_request["run"]["skill_overlay_id"] == expected
    assert stored.owner_only is opt_in
    for child in group["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        overlay = job.harbor_job_config.get(SKILL_OVERLAY_CONFIG_KEY)
        assert (overlay["overlay_id"] if overlay else None) == expected
        assert bool(overlay and overlay.get("owner_only")) is opt_in
    from ge_api.deps import get_current_user

    async def foreign_admin():
        """Use an admin other than the private revision owner."""
        return Principal(user_id="dev-reviewer", role=Role.ADMIN)

    api_app.dependency_overrides[get_current_user] = foreign_admin
    try:
        for path in [f"/run-groups/{stored.group_id}", f"/jobs/{job.job_id}"]:
            foreign = await client.get(path, headers=as_user(ADMIN))
            assert foreign.status_code == (404 if opt_in else 200), foreign.text
    finally:
        api_app.dependency_overrides.pop(get_current_user, None)


async def test_benchmark_deletion_preserves_active_skill_history(
    client, session, bundle_storage, refinement
):
    """Deletion cannot silently remove the active revision or its rollback source."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.services.benchmark_deletion import _refuse_pinned_skills
    from ge_api.services.custom_benchmarks import CustomBenchmarkConflict

    _, record, _ = refinement
    benchmark = await _create(client, user=ADMIN)
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    conversation.benchmark_id = UUID(benchmark["benchmark_id"])
    activation = SkillActivation(
        owner_id=ADMIN,
        target_key=row.target["key"],
        refinement_id=row.refinement_id,
        history=[],
    )
    session.add(activation)
    await session.flush()
    with pytest.raises(CustomBenchmarkConflict, match="Reset the active skill"):
        await _refuse_pinned_skills(session, conversation.benchmark_id)
    activation.refinement_id = None
    await session.flush()
    await _refuse_pinned_skills(session, conversation.benchmark_id)


async def test_native_traces_stream_into_cas(session, api_app, monkeypatch):
    """Large named traces are copied in bounded chunks without a whole-object read."""
    import io
    from types import SimpleNamespace

    from ge_core.gcp_batch import objects

    content = b"trace step\n" * 100000

    class Reader(io.BytesIO):
        """Refuse accidental unbounded reads in the production copy path."""

        def read(self, size=-1):
            """Require callers to retain a bounded transfer buffer."""
            assert 0 <= size <= 8 * 1024 * 1024
            return super().read(size)

    class Store:
        """Provide a named remote trace without any external cloud calls."""

        def __init__(self, *args, **kwargs):
            """Keep the production constructor shape."""

        async def names(self, prefix):
            """Yield one retained analyst execution artifact."""
            yield prefix + "native.jsonl"

        def open_read(self, name):
            """Return a seekable remote reader."""
            return Reader(content)

        async def close(self):
            """No cloud client exists in this test."""

    monkeypatch.setattr(objects, "GcsNamedObjectStore", Store)
    reads = SimpleNamespace(
        services=SimpleNamespace(
            storage=api_app.state.services.storage,
            settings=SimpleNamespace(
                storage=SimpleNamespace(bucket="cas", project="test")
            ),
        )
    )
    entries = await service.analysis_trace_entries(reads, Analysis(analysis_id=uuid4()))
    assert entries[0].digest == content_digest(content)
    assert entries[0].size == len(content)


async def test_override_reports_are_private_even_for_public_targets(
    session, bundle_storage, refinement
):
    """A private-derived skill must not expose its report through a public target."""
    from ge_api.services.analyses import analysis_facts

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    owner = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, owner, row)
    report = Analysis(
        analysis_id=uuid4(),
        target_kind="round",
        producer="run-analysis@0.1.0",
        file_count=1,
        unpacked_bytes=0,
        public_inputs=True,
        status="ready",
        submitted_by=ADMIN,
        model="fixture",
        skill_overlay_id=row.candidate_overlay_id,
    )
    await session.flush()
    assert (
        report.analysis_id in (await analysis_facts(session, [report], owner)).readable
    )
    other = Principal(user_id="dev-reviewer", role=Role.ADMIN)
    assert (
        report.analysis_id
        not in (await analysis_facts(session, [report], other)).readable
    )


async def test_revision_inputs_retain_prior_candidate_without_sql_file_text(
    client, session, api_app, bundle_storage, refinement
):
    """Rejected feedback and prior proposal text reach the next induction packet."""
    from test_plugin_inputs import _reads

    async def no_lane(job, phase):
        """No external lane artifacts are needed for this test."""
        return None

    base, record, body = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    response = await collected(client, session, bundle_storage, base)
    assert response.status_code == 200
    stored = await session.get(
        SkillRefinement, UUID(record["refinement_id"]), populate_existing=True
    )
    assert "content" not in stored.candidate["changes"][0]
    stored.feedback = [
        {"decision": "reject", "reason": "Check evidence", "actor": ADMIN},
        {"decision": "no_candidate", "reason": "Legacy agent summary"},
        {"decision": "validation_failed", "reason": "Legacy validator error"},
        {
            "decision": "rollback",
            "reason": "Human rollback",
            "actor": ADMIN,
            "outcome": "System fallback",
        },
    ]
    await session.commit()
    response = await client.post(
        base,
        headers=as_user(ADMIN),
        json={**body, "request_id": str(uuid4()), "parent_id": record["refinement_id"]},
    )
    assert response.status_code == 200, response.text
    entries = await service.refinement_inputs(
        session,
        _reads(api_app, no_lane),
        Principal(user_id=ADMIN, role=Role.ADMIN),
        UUID(response.json()["refinement_id"]),
    )
    packet_entry = next(entry for entry in entries if entry.path == "packet.json")
    packet = Packet.model_validate_json(
        await bundle_storage.get_bytes(packet_entry.digest)
    )
    assert packet.feedback == ["Check evidence", "Human rollback"]
    previous = next(
        entry for entry in entries if entry.path == "previous-candidate.json"
    )
    assert b"Inspect the cited evidence" in await bundle_storage.get_bytes(
        previous.digest
    )


@pytest.mark.parametrize("deployed_version", [None, "next-version"])
async def test_adopted_plugin_is_frozen_at_admission_and_staged(
    client, session, api_app, bundle_storage, refinement, deployed_version
):
    """The shared launcher and worker staging use the exact adopted bundle."""
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_plugin_inputs import _reads
    from test_plugin_runs_api import CODEX_PICK, _launch

    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.plugin_inputs import stage_plugin_run, staging_target
    from ge_core.bundle import skill_reference_parts
    from ge_core.run_plugins import plugin, plugins_root

    async def no_lane(job, phase):
        """The fixture job has no external lane files."""
        return None

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    conversation = await session.get(TaskQaSession, row.session_id)
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=row.target["key"],
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.commit()
    response = await client.put(
        "/settings/plugins/run-analysis",
        headers=as_user(ADMIN),
        json={
            "launch": "admins",
            **CODEX_PICK,
            "credential_id": str(conversation.credential_id),
        },
    )
    assert response.status_code == 200, response.text
    response = await _launch(client, user=ADMIN, job_ids=row.context["job_ids"])
    assert response.status_code == 201, response.text
    analysis = await session.get(Analysis, UUID(response.json()["analysis_id"]))
    assert analysis.skill_overlay_id == row.candidate_overlay_id
    assert analysis.owner_only
    assert not analysis.public_inputs
    activation = await session.get(SkillActivation, (ADMIN, row.target["key"]))
    activation.refinement_id = None
    await session.commit()
    reset = await _launch(client, user=ADMIN, job_ids=row.context["job_ids"])
    assert reset.status_code == 201, reset.text
    assert reset.json()["analysis_id"] != str(analysis.analysis_id)
    default_run = await session.get(Analysis, UUID(reset.json()["analysis_id"]))
    assert default_run.skill_overlay_id is None
    activation.refinement_id = row.refinement_id
    await session.commit()
    duplicate = await _launch(client, user=ADMIN, job_ids=row.context["job_ids"])
    assert duplicate.json()["analysis_id"] == str(analysis.analysis_id)
    await session.refresh(analysis)
    assert analysis.skill_overlay_id == row.candidate_overlay_id
    target = await staging_target(session, analysis)
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    found = plugin("run-analysis", plugins_root())
    if deployed_version:
        from dataclasses import replace

        found = replace(
            found,
            manifest=found.manifest.model_copy(update={"version": deployed_version}),
        )
        with pytest.raises(ValueError, match="version changed"):
            await stage_plugin_run(
                target, found, sessionmaker=sessions, reads=_reads(api_app, no_lane)
            )
        return
    reference, _ = await stage_plugin_run(
        target,
        found,
        sessionmaker=sessions,
        reads=_reads(api_app, no_lane),
    )
    parts = skill_reference_parts(reference)
    entries = await read_manifest(bundle_storage, parts[0])
    skill = next(entry for entry in entries if entry.path == "analyze-runs/SKILL.md")
    assert b"Inspect the cited evidence" in await bundle_storage.get_bytes(skill.digest)
    assert any(entry.path.startswith("analyze-runs/inputs/") for entry in entries)


async def test_locked_refinement_refreshes_a_concurrent_snapshot(session, refinement):
    """A staging loser observes the winner's manifest after taking the row lock."""
    import sqlalchemy as sa

    _, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    assert row.inputs_digest is None
    winner = content_digest(b"winner manifest")
    await session.execute(
        sa.update(SkillRefinement)
        .where(SkillRefinement.refinement_id == row.refinement_id)
        .values(inputs_digest=winner)
        .execution_options(synchronize_session=False)
    )
    refreshed = await service.owned_refinement(
        session, Principal(user_id=ADMIN, role=Role.ADMIN), row.refinement_id, lock=True
    )
    assert refreshed.inputs_digest == winner


@pytest.mark.parametrize("corruption", ["packet", "baseline"])
async def test_refresh_isolates_missing_packet_and_get_is_read_only(
    client, session, bundle_storage, refinement, corruption
):
    """A corrupt completed job cannot hide siblings or mutate state through GET."""
    base, record, body = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    broken = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    if corruption == "packet":
        broken.packet_digest = None
    else:
        baseline = await session.get(SkillOverlay, broken.base_overlay_id)
        entries = await read_manifest(bundle_storage, baseline.manifest_digest)
        baseline.manifest_digest = (
            await bundle_storage.put_bytes(
                encode_layer_manifest(
                    [
                        entry
                        for entry in entries
                        if entry.path != "analyze-runs/SKILL.md"
                    ]
                )
            )
        ).digest
    await session.commit()
    sibling = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    sibling_id = sibling.json()["refinement_id"]
    await install_candidate(session, bundle_storage, sibling_id)
    before = await client.get(base, headers=as_user(ADMIN))
    assert before.status_code == 200
    assert all(item["status"] == "queued" for item in before.json())
    refreshed = await collected(client, session, bundle_storage, base)
    assert refreshed.status_code == 200, refreshed.text
    rows = {item["refinement_id"]: item for item in refreshed.json()}
    assert rows[record["refinement_id"]]["status"] == "invalid"
    assert rows[sibling_id]["status"] == "proposed"
    again = await collected(client, session, bundle_storage, base)
    assert again.json() == refreshed.json()


@pytest.mark.parametrize("body", [b"", b"retained", b"x" * 20000])
async def test_evidence_inventory_retains_empty_files_and_full_artifacts(
    session, api_app, bundle_storage, refinement, monkeypatch, body
):
    """Empty and large sources retain their exact artifact references."""
    from unittest.mock import AsyncMock

    from test_plugin_inputs import _reads

    from ge_api import plugin_inputs

    _, record, _ = refinement
    blob = await bundle_storage.put_bytes(body)
    evidence = LayerEntry("retained-trace.jsonl", blob.digest, len(body))
    monkeypatch.setattr(
        plugin_inputs, "record_inputs", AsyncMock(return_value=[evidence])
    )
    entries = await service.refinement_inputs(
        session,
        _reads(api_app, AsyncMock(return_value=None)),
        Principal(user_id=ADMIN, role=Role.ADMIN),
        UUID(record["refinement_id"]),
    )
    assert evidence in entries
    packet_entry = next(entry for entry in entries if entry.path == "packet.json")
    packet = Packet.model_validate_json(
        await bundle_storage.get_bytes(packet_entry.digest)
    )
    source = next(source for source in packet.sources if source.path == evidence.path)
    assert source.text == ""
    assert source.omitted_bytes == len(body)
    assert await bundle_storage.get_bytes(evidence.digest) == body


async def test_oversized_evidence_rejected_before_prefix_reads(
    session, api_app, bundle_storage, refinement, monkeypatch
):
    """Inventory byte limits reject oversized packets without evidence reads."""
    from unittest.mock import AsyncMock

    from test_plugin_inputs import _reads

    from ge_api import plugin_inputs

    _, record, _ = refinement
    blob = await bundle_storage.put_bytes(b"trace")
    entries = [LayerEntry(f"trace-{i}.json", blob.digest, 5) for i in range(500)]
    monkeypatch.setattr(plugin_inputs, "record_inputs", AsyncMock(return_value=entries))
    prefix = AsyncMock(wraps=bundle_storage.get_prefix)
    monkeypatch.setattr(bundle_storage, "get_prefix", prefix)
    monkeypatch.setattr(service, "MAX_PACKET_BYTES", 1024)
    with pytest.raises(ValueError, match="16 MiB"):
        await service.refinement_inputs(
            session,
            _reads(api_app, AsyncMock(return_value=None)),
            Principal(user_id=ADMIN, role=Role.ADMIN),
            UUID(record["refinement_id"]),
        )
    assert not any(call.args[0] == blob.digest for call in prefix.call_args_list)


async def test_cross_version_rollback_explains_shipped_fallback(
    client, session, refinement
):
    """Incompatible predecessors stay superseded with visible recovery guidance."""
    from ge_api.db.tables.skill_refinements import SkillActivation

    base, record, body = refinement
    prior = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    prior.target = {**prior.target, "plugin_version": "old-version"}
    prior.status = "superseded"
    await session.commit()
    response = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    current_id = UUID(response.json()["refinement_id"])
    current = await session.get(SkillRefinement, current_id)
    current.status = "active"
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=current.target["key"],
            refinement_id=current_id,
            history=[
                {
                    "decision": "activate",
                    "refinement_id": str(current_id),
                    "previous_id": str(prior.refinement_id),
                }
            ],
        )
    )
    await session.commit()
    response = await client.post(
        base + f"/{current_id}/decision",
        headers=as_user(ADMIN),
        json={
            "decision": "rollback",
            "reason": "Regression",
            "expected_active_id": str(current_id),
        },
    )
    assert response.status_code == 200, response.text
    rows = (await client.get(base, headers=as_user(ADMIN))).json()
    current_record = next(
        item for item in rows if item["refinement_id"] == str(current_id)
    )
    assert current_record["feedback"][-1]["reason"] == "Regression"
    assert "shipped skill" in current_record["feedback"][-1]["outcome"]
    assert "shipped skill" in response.json()["outcome"]
    assert (
        await session.get(SkillRefinement, prior.refinement_id, populate_existing=True)
    ).status == "superseded"


@pytest.mark.parametrize("current_scope", [False, True])
async def test_refinement_recovery_survives_revoked_conversation_history(
    client, session, refinement, current_scope
):
    """Revoked history hides content without hiding owned recovery rows."""
    from ge_api.db.tables import JobSubmission
    from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn

    base, record, body = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    session.add(
        TaskQaTurn(
            session_id=row.session_id,
            request_id=uuid4(),
            message="Inspect this job",
            context=row.context,
            context_revision=2,
            status="completed",
        )
    )
    healthy_job = await _job(session, ADMIN)
    healthy_job.task_id = UUID(row.context["task_ids"][0])
    await session.flush()
    conversation.context = await service.authorize_context(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        None,
        {
            **{
                key: value
                for key, value in row.context.items()
                if key != "task_sources"
            },
            "job_ids": [str(healthy_job.job_id)],
        },
    )
    await session.commit()
    sibling = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    assert sibling.status_code == 200, sibling.text
    if current_scope:
        conversation.context = row.context
    job = await session.get(JobSubmission, UUID(row.context["job_ids"][0]))
    job.task_id = None
    await session.commit()
    assert (
        await client.get(base.removesuffix("/refinements"), headers=as_user(ADMIN))
    ).status_code == 404
    response = await client.get(base, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    records = {item["refinement_id"]: item for item in response.json()}
    assert records[record["refinement_id"]]["evidence_unavailable"]
    assert records[record["refinement_id"]]["target"] == {}
    assert records[sibling.json()["refinement_id"]]["objective"] == body["objective"]
    assert (await client.get(base, headers=as_user("dev-reviewer"))).status_code == 404


async def test_revoked_revision_lists_only_recovery_metadata(
    client, session, bundle_storage, refinement, monkeypatch
):
    """Revocation hides all retained content while preserving owner recovery actions."""
    from fastapi import HTTPException

    from ge_api.db.tables.skill_refinements import SkillActivation

    base, record, body = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    await service.collect_candidate(
        session, bundle_storage, Principal(user_id=ADMIN, role=Role.ADMIN), row
    )
    row.status = "active"
    row.context = {**row.context, "revoked_test": True}
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=row.target["key"],
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.commit()
    sibling = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    assert sibling.status_code == 200
    original = service.authorize_context

    async def authorize(db, principal, benchmark_id, context):
        """Refuse only the deliberately revoked frozen context."""
        if context.get("revoked_test"):
            raise HTTPException(404, "Source revoked")
        return await original(db, principal, benchmark_id, context)

    monkeypatch.setattr(service, "authorize_context", authorize)
    response = await client.get(base, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    records = response.json()
    assert len(records) == 2
    revoked = next(
        item for item in records if item["refinement_id"] == record["refinement_id"]
    )
    assert revoked["evidence_unavailable"]
    assert revoked["active_refinement_id"] == record["refinement_id"]
    assert revoked["candidate"] == {} and revoked["feedback"] == []
    assert row.objective not in str(revoked)
    assert "analyze-runs" not in str(revoked)
    assert (await client.get(base, headers=as_user("dev-lab"))).status_code == 404
    from types import SimpleNamespace

    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.services.task_qa_tools import QaTools

    conversation = await session.get(TaskQaSession, row.session_id)
    tools = QaTools(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        conversation,
        SimpleNamespace(context=conversation.context, evidence=[]),
        None,
    )
    listed = await tools.call("refinements", {})
    unavailable = next(
        item for item in listed if item["refinement_id"] == str(row.refinement_id)
    )
    assert unavailable == {
        "refinement_id": str(row.refinement_id),
        "status": "active",
        "evidence_unavailable": True,
    }
    healthy = next(
        item
        for item in listed
        if item["refinement_id"] == sibling.json()["refinement_id"]
    )
    assert healthy["objective"] == body["objective"]
    with pytest.raises(HTTPException, match="Source revoked"):
        await tools.call("refinement", {"refinement_id": str(row.refinement_id)})

    async def unavailable_authorizer(*args):
        """Infrastructure failures must not become evidence-denial metadata."""
        raise HTTPException(503, "Authorization service unavailable")

    monkeypatch.setattr(service, "authorize_context", unavailable_authorizer)
    with pytest.raises(HTTPException, match="Authorization service unavailable"):
        await tools.call("refinements", {})


async def test_evaluation_nonmember_does_not_pin_proposal(
    client, session, bundle_storage, refinement
):
    """An invalid membership selection can be corrected without losing the candidate."""
    from test_custom_benchmarks_api import _create

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    await collected(client, session, bundle_storage, base)
    benchmark = await _create(client, user=ADMIN)
    row = await session.get(
        SkillRefinement, UUID(record["refinement_id"]), populate_existing=True
    )
    response = await client.post(
        base + f"/{row.refinement_id}/experiment",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark["benchmark_id"],
            "task_ids": row.context["task_ids"],
        },
    )
    assert response.status_code == 422, response.text
    await session.refresh(row)
    assert row.proposal_id is None
    await add_evaluation_members(
        session, benchmark["benchmark_id"], row.context["task_ids"]
    )
    corrected = await client.post(
        base + f"/{row.refinement_id}/experiment",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark["benchmark_id"],
            "task_ids": row.context["task_ids"],
        },
    )
    assert corrected.status_code == 200, corrected.text


async def test_uploaded_baseline_cannot_bypass_benchmark_prompts_scope(
    client, session, bundle_storage, refinement
):
    """Legacy uploaded bundles remain retained but cannot become a new scoped target."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.refinement_schemas import RefinementCreate

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    benchmark = await _create(client, user=ADMIN)
    conversation = await session.get(TaskQaSession, row.session_id)
    conversation.benchmark_id = UUID(benchmark["benchmark_id"])
    row.target = {
        "key": f"benchmark:{conversation.benchmark_id}",
        "benchmark_id": str(conversation.benchmark_id),
    }
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=row.target["key"],
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.flush()
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="enabled Prompts skills") as error:
        await service.create_refinement(
            session,
            bundle_storage,
            principal,
            conversation,
            RefinementCreate(
                request_id=uuid4(),
                objective="Selected original bundle",
                overlay_id=row.base_overlay_id,
                editable_paths=["analyze-runs/SKILL.md"],
                expected_context_revision=conversation.context_revision,
            ),
        )
    assert error.value.status_code == 422
    activation = await session.get(SkillActivation, (ADMIN, row.target["key"]))
    assert activation.refinement_id == row.refinement_id
    assert row.base_overlay_id != row.candidate_overlay_id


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


@pytest.mark.parametrize("deletion_first", [True, False, "reset"])
async def test_deletion_and_adoption_serialize_on_source_benchmark(
    isolated_engine, monkeypatch, deletion_first
):
    """Deletion and adoption serialize across two committed database sessions."""
    import asyncio

    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import CustomBenchmark, User
    from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
    from ge_api.refinement_schemas import RefinementDecision
    from ge_api.services import run_groups
    from ge_api.services.benchmark_deletion import _deletable
    from ge_api.services.custom_benchmarks import CustomBenchmarkConflict

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = Principal(user_id="race-owner", role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id=principal.user_id,
            name="race",
            domain_keys=[],
            capability_keys=[],
            taxonomy_version="1",
        )
        overlay = SkillOverlay(
            owner_id=principal.user_id,
            manifest_digest="sha256:" + "a" * 64,
            folders=["skill"],
            file_count=1,
            unpacked_bytes=1,
        )
        seed.add_all([benchmark, overlay])
        await seed.flush()
        conversation = TaskQaSession(
            owner_id=principal.user_id,
            benchmark_id=benchmark.benchmark_id,
            plugin_version="1",
            model="fixture",
        )
        seed.add(conversation)
        await seed.flush()
        proposal = TaskQaProposal(
            session_id=conversation.session_id,
            request_id=uuid4(),
            rationale="fixture",
            changes=[],
            result={"group_ids": [str(uuid4()), str(uuid4())]},
        )
        seed.add(proposal)
        await seed.flush()
        row = SkillRefinement(
            session_id=conversation.session_id,
            request_id=uuid4(),
            target={
                "key": "benchmark:" + str(benchmark.benchmark_id),
                "expected_active_id": None,
            },
            context={},
            objective="fixture",
            base_overlay_id=overlay.overlay_id,
            candidate_overlay_id=overlay.overlay_id,
            proposal_id=proposal.proposal_id,
            status="proposed",
        )
        seed.add(row)
        await seed.flush()
        if deletion_first == "reset":
            from ge_api.db.tables.skill_refinements import SkillActivation

            previous = SkillRefinement(
                session_id=conversation.session_id,
                request_id=uuid4(),
                target=dict(row.target),
                context={},
                objective="previous",
                base_overlay_id=overlay.overlay_id,
                candidate_overlay_id=overlay.overlay_id,
                status="active",
            )
            seed.add(previous)
            await seed.flush()
            row.target = {
                **row.target,
                "expected_active_id": str(previous.refinement_id),
            }
            seed.add(
                SkillActivation(
                    owner_id=principal.user_id,
                    target_key=row.target["key"],
                    refinement_id=previous.refinement_id,
                    history=[],
                )
            )
            previous_id = previous.refinement_id
        await seed.commit()
        row_id, benchmark_id = row.refinement_id, benchmark.benchmark_id

    async def scored(*args):
        """Use retained scored-result projections; exercise real adoption locking."""
        return evaluation_group()

    monkeypatch.setattr(run_groups, "read_run_group", scored)
    async with factory() as adopting, factory() as deleting:
        if deletion_first == "reset":
            import sqlalchemy as sa

            from ge_api.refinement_schemas import SkillReset
            from ge_api.routers.task_qa import reset_skill_activation

            await adopting.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": f"skill-activation:{principal.user_id}:{row.target['key']}"},
            )
            pending = asyncio.create_task(
                reset_skill_activation(
                    SkillReset(
                        target_key=row.target["key"], expected_active_id=previous_id
                    ),
                    principal,
                    deleting,
                )
            )
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), 0.2)
                current = await service.owned_refinement(adopting, principal, row_id)
                await asyncio.wait_for(
                    service.decide(
                        adopting,
                        principal,
                        current,
                        RefinementDecision(
                            decision="activate",
                            reason="Reviewed",
                            expected_active_id=previous_id,
                        ),
                    ),
                    3,
                )
                await asyncio.wait_for(adopting.commit(), 3)
                with pytest.raises(HTTPException, match="Active skill changed"):
                    await asyncio.wait_for(pending, 3)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await adopting.rollback()
                await deleting.rollback()
        elif deletion_first:
            benchmark, _ = await _deletable(deleting, principal, benchmark_id)
            pending = asyncio.create_task(
                service.owned_refinement(adopting, principal, row_id, lock=True)
            )
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), 0.2)
                await deleting.delete(benchmark)
                await deleting.commit()
                with pytest.raises(HTTPException, match="Skill refinement not found"):
                    await asyncio.wait_for(pending, 3)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        else:
            row = await service.owned_refinement(adopting, principal, row_id, lock=True)
            pending = asyncio.create_task(_deletable(deleting, principal, benchmark_id))
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), 0.2)
                await service.decide(
                    adopting,
                    principal,
                    row,
                    RefinementDecision(decision="activate", reason="Reviewed"),
                )
                await adopting.commit()
                with pytest.raises(
                    CustomBenchmarkConflict, match="Reset the active skill"
                ):
                    await asyncio.wait_for(pending, 3)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("artifact", ["packet", "report", "baseline", "candidate_blob"])
@pytest.mark.parametrize("failure", ["missing", "corrupt"])
async def test_artifact_reads_are_isolated_and_retryable(
    client, session, bundle_storage, refinement, monkeypatch, artifact, failure
):
    """Unavailable CAS reads keep siblings usable and recover when storage recovers."""
    base, record, body = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    analysis = await session.get(Analysis, row.analysis_id)
    baseline = await session.get(SkillOverlay, row.base_overlay_id)
    if artifact == "candidate_blob":
        await collected(client, session, bundle_storage, base)
        await session.refresh(row)
        overlay = await session.get(SkillOverlay, row.candidate_overlay_id)
        entries = await read_manifest(bundle_storage, overlay.manifest_digest)
        digest = next(e.digest for e in entries if e.path == "analyze-runs/SKILL.md")
    else:
        digest = {
            "packet": row.packet_digest,
            "report": analysis.manifest_digest,
            "baseline": baseline.manifest_digest,
        }[artifact]
    original = bundle_storage.get_prefix

    async def unavailable(key, limit):
        """Fail one exact CAS object without masking other revisions."""
        if key == digest:
            if failure == "missing":
                raise FileNotFoundError(key)
            return b"invalid retained bytes"
        return await original(key, limit)

    monkeypatch.setattr(bundle_storage, "get_prefix", unavailable)
    response = await collected(client, session, bundle_storage, base)
    assert response.status_code == 200, response.text
    shown = response.json()[0]
    assert shown["status"] in {"queued", "proposed"}
    assert shown.get("artifact_unavailable", False) == (artifact == "candidate_blob")
    monkeypatch.setattr(bundle_storage, "get_prefix", original)
    recovered = await collected(client, session, bundle_storage, base)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()[0]["status"] == "proposed"
    assert not recovered.json()[0].get("artifact_unavailable")


async def test_analysis_listing_batches_repeated_refinement_authorization(
    session, bundle_storage, refinement
):
    """More reports on one frozen revision do not repeat its source queries."""
    from sqlalchemy import event

    from ge_api.db.tables import AnalysisJob
    from ge_api.services.analyses import analysis_facts

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    reports = [
        Analysis(
            target_kind="jobs",
            submitted_by=ADMIN,
            producer="run-analysis@0.4.2",
            model="test",
            status="queued",
            public_inputs=False,
            skill_overlay_id=row.candidate_overlay_id,
        )
        for _ in range(24)
    ]
    session.add_all(reports)
    await session.flush()
    for report in reports:
        session.add(
            AnalysisJob(
                analysis_id=report.analysis_id, job_id=UUID(row.context["job_ids"][0])
            )
        )
    await session.commit()
    connection = await session.connection()
    queries = []

    def count(conn, cursor, statement, parameters, context, many):
        """Count actual SQL round trips rather than helper invocations."""
        queries.append(statement)

    event.listen(connection.sync_connection, "before_cursor_execute", count)
    try:
        first = await analysis_facts(session, reports[:1], principal)
        single = len(queries)
        queries.clear()
        facts = await analysis_facts(session, reports, principal)
        assert len(facts.readable) == len(reports)
        assert facts.current_revisions == {}
        assert first.readable == {reports[0].analysis_id}
        assert len(queries) <= single + 2
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", count)


@pytest.mark.parametrize(
    "failure", ["missing", "corrupt", "valid_changed", "invalid_schema"]
)
async def test_cited_packet_integrity_and_authorization(
    client, session, bundle_storage, refinement, monkeypatch, failure
):
    """Citations reject unreadable or altered packets after checking ownership."""
    from fastapi import HTTPException

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    original_digest = row.packet_digest
    packet = Packet.model_validate_json(
        await bundle_storage.get_bytes(row.packet_digest)
    )
    if failure == "invalid_schema":
        row.packet_digest = (await bundle_storage.put_bytes(b"{}")).digest
        await session.commit()
    original = bundle_storage.get_prefix
    reads = []

    async def altered(digest, limit):
        """Return unavailable or changed bytes under a retained content address."""
        if digest == row.packet_digest:
            reads.append(digest)
            if failure == "missing":
                raise FileNotFoundError(digest)
            if failure == "corrupt":
                return b"invalid JSON"
            if failure == "valid_changed":
                changed = packet.model_dump(mode="json")
                changed["sources"][0]["text"] = "altered evidence"
                return Packet.model_validate(changed).model_dump_json().encode()
        return await original(digest, limit)

    monkeypatch.setattr(bundle_storage, "get_prefix", altered)
    path = base + f"/{row.refinement_id}/evidence?source_id=trace-1"
    denied = await client.get(path, headers=as_user("dev-lab"))
    assert denied.status_code == 404
    assert not reads
    response = await client.get(path, headers=as_user(ADMIN))
    assert response.status_code == 409, response.text
    assert "altered evidence" not in response.text
    with pytest.raises(HTTPException) as error:
        await service.source_excerpt(bundle_storage, row, "trace-1")
    assert error.value.status_code == 409
    monkeypatch.setattr(bundle_storage, "get_prefix", original)
    row.packet_digest = original_digest
    await session.commit()
    recovered = await client.get(path, headers=as_user(ADMIN))
    assert recovered.status_code == 200
    assert recovered.json()["text"] == packet.sources[0].text


@pytest.mark.parametrize("benchmark_scope", [False, True, "public"])
@pytest.mark.parametrize("damaged", [None, "missing", "corrupt"])
async def test_refinement_targets_offer_registered_paths_and_only_owned_overlays(
    client,
    session,
    bundle_storage,
    refinement,
    tmp_path,
    monkeypatch,
    benchmark_scope,
    damaged,
):
    """My Tasks offers plugins; benchmarks without Prompts offer no targets."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, _ = refinement
    revision = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, revision.session_id)
    if benchmark_scope:
        benchmark = await _create(client, user=ADMIN)
        conversation.benchmark_id = UUID(benchmark["benchmark_id"])
        if benchmark_scope == "public":
            from ge_api.db.tables import CustomBenchmark

            selected = await session.get(CustomBenchmark, conversation.benchmark_id)
            selected.visibility = "public"
    if damaged:
        broken_overlay = await session.get(SkillOverlay, revision.base_overlay_id)
        broken_overlay.manifest_digest = (
            "sha256:" + "f" * 64
            if damaged == "missing"
            else (await bundle_storage.put_bytes(b"not a manifest")).digest
        )
    blob = await bundle_storage.put_bytes(b"skill instructions")
    await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            LayerEntry("private", directory=True),
            LayerEntry("private/SKILL.md", blob.digest, 18),
            LayerEntry("private/check.py", blob.digest, 18),
        ],
        "My private skill",
    )
    foreign = await service.overlay_from_entries(
        session,
        bundle_storage,
        "dev-lab",
        [
            LayerEntry("confidential", directory=True),
            LayerEntry("confidential/SKILL.md", blob.digest, 18),
        ],
        "Other owner secret",
    )
    await session.commit()
    path = base.removesuffix("/refinements") + "/refinement-targets"
    response = await client.get(path, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    options = {item["key"]: item for item in response.json()}
    if benchmark_scope:
        assert not options
    else:
        registered = options["plugin:run-analysis"]
        assert registered["label"] == "Run analysis"
        assert "analyze-runs/SKILL.md" in registered["paths"]
        assert (
            "analyze-runs/scripts/templates/TASK-BRIEF.md.tmpl" in registered["paths"]
        )
    assert not any(key.startswith("overlay:") for key in options)
    assert f"overlay:{foreign.overlay_id}" not in options
    assert "Other owner secret" not in response.text
    assert "confidential" not in response.text
    assert (await client.get(path, headers=as_user("dev-lab"))).status_code == 404
    broken = tmp_path / "invalid-registry" / "invalid-plugin"
    broken.mkdir(parents=True)
    (broken / "plugin.toml").write_text("[invalid TOML")
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(broken.parent))
    response = await client.get(path, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert {item["key"]: item for item in response.json()} == {
        key: option for key, option in options.items() if key.startswith("overlay:")
    }


async def test_analysis_inputs_retain_executed_bundle_separately_from_baseline(
    session, api_app, bundle_storage, refinement, monkeypatch
):
    """Retain executed instructions separately from a subsequently selected baseline."""
    import json
    from unittest.mock import AsyncMock

    from test_plugin_inputs import _reads

    from ge_api.services.skill_overlays import SkillOverlayNotFound

    _, record, _ = refinement
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    baseline = await session.get(SkillOverlay, row.base_overlay_id)
    original = b"# Instructions that actually produced this report\n"
    blob = await bundle_storage.put_bytes(original)
    executed = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            LayerEntry("analyze-runs", directory=True),
            LayerEntry("analyze-runs/SKILL.md", blob.digest, len(original)),
        ],
        "historical A",
    )
    report_blob = await bundle_storage.put_bytes(b"report")
    manifest = await bundle_storage.put_bytes(
        encode_layer_manifest(
            [
                LayerEntry("report.md", report_blob.digest, 6),
                # Review (#1141): an executable report file stages with its mode.
                LayerEntry(
                    "execution-identity.json", report_blob.digest, 6, mode=0o755
                ),
            ]
        )
    )
    analysis = Analysis(
        target_kind="jobs",
        producer="run-analysis@0.1.0",
        file_count=1,
        unpacked_bytes=6,
        public_inputs=False,
        status="ready",
        submitted_by=ADMIN,
        model="fixture",
        skill_overlay_id=executed.overlay_id,
        manifest_digest=manifest.digest,
    )
    session.add(analysis)
    await session.flush()
    row.context = {**row.context, "analysis_ids": [str(analysis.analysis_id)]}
    await session.commit()
    monkeypatch.setattr(service, "authorize_context", AsyncMock())
    monkeypatch.setattr(service, "analysis_trace_entries", AsyncMock(return_value=[]))
    reads = _reads(api_app, AsyncMock(return_value=None))
    entries = await service.refinement_inputs(
        session, reads, principal, row.refinement_id
    )
    receipt_entry = next(
        e
        for e in entries
        if e.path == f"execution-receipts/{analysis.analysis_id}.json"
    )
    uploaded = next(
        e
        for e in entries
        if e.path == f"reports/{analysis.analysis_id}/execution-identity.json"
    )
    assert await bundle_storage.get_bytes(uploaded.digest) == b"report"
    assert uploaded.mode == 0o755
    assert len({e.path for e in entries}) == len(entries)
    instructions = (
        service.plugins_root()
        / "trace-to-skill/src/plugin/skills/trace-to-skill/SKILL.md"
    ).read_text()
    assert ("inputs/" + receipt_entry.path).replace(
        str(analysis.analysis_id), "<analysis_id>"
    ) in instructions
    receipt = json.loads(await bundle_storage.get_bytes(receipt_entry.digest))
    assert receipt["executed_skill_manifest_digest"] == executed.manifest_digest
    assert receipt["editable_baseline_overlay_id"] == str(baseline.overlay_id)
    assert receipt["editable_baseline_manifest_digest"] == baseline.manifest_digest
    assert receipt["executed_matches_editable_baseline"] is False
    staged = next(
        e
        for e in entries
        if e.path == f"executed-skills/{analysis.analysis_id}/analyze-runs/SKILL.md"
    )
    assert staged.digest == blob.digest
    assert await bundle_storage.get_bytes(staged.digest) == original
    packet_entry = next(e for e in entries if e.path == "packet.json")
    packet = Packet.model_validate_json(
        await bundle_storage.get_bytes(packet_entry.digest)
    )
    assert packet.base_digest == baseline.manifest_digest
    assert any(
        s.kind == "executed_skill" and s.digest == blob.digest for s in packet.sources
    )
    # The first pass leaves these rows detached, so a change must load them afresh.
    row = await session.get(SkillRefinement, row.refinement_id)
    row.inputs_digest = None
    row.packet_digest = None
    (await session.get(SkillOverlay, executed.overlay_id)).owner_id = "dev-lab"
    await session.commit()
    with pytest.raises(SkillOverlayNotFound):
        await service.refinement_inputs(session, reads, principal, row.refinement_id)


async def test_reset_then_new_activation_does_not_repin_old_sources(
    client, session, refinement, monkeypatch
):
    """Reset severs rollback reachability while preserving decision history."""
    from unittest.mock import AsyncMock

    from test_custom_benchmarks_api import _create

    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
    from ge_api.refinement_schemas import RefinementDecision, SkillReset
    from ge_api.routers.task_qa import reset_skill_activation
    from ge_api.services import run_groups
    from ge_api.services.benchmark_deletion import _refuse_pinned_skills
    from ge_api.services.custom_benchmarks import CustomBenchmarkConflict

    _, record, _ = refinement
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    first = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    benchmark = await _create(client, user=ADMIN)
    conversation = await session.get(TaskQaSession, first.session_id)
    conversation.benchmark_id = UUID(benchmark["benchmark_id"])
    second = SkillRefinement(
        session_id=first.session_id,
        request_id=uuid4(),
        target=dict(first.target),
        context={},
        objective="second",
        base_overlay_id=first.base_overlay_id,
        status="active",
    )
    session.add(second)
    await session.flush()
    history = [
        {
            "decision": "activate",
            "refinement_id": str(first.refinement_id),
            "previous_id": None,
        },
        {
            "decision": "activate",
            "refinement_id": str(second.refinement_id),
            "previous_id": str(first.refinement_id),
        },
    ]
    activation = SkillActivation(
        owner_id=ADMIN,
        target_key=first.target["key"],
        refinement_id=second.refinement_id,
        history=history,
    )
    session.add(activation)
    await session.flush()
    with pytest.raises(CustomBenchmarkConflict):
        await _refuse_pinned_skills(session, conversation.benchmark_id)
    await reset_skill_activation(
        SkillReset(
            target_key=first.target["key"], expected_active_id=second.refinement_id
        ),
        principal,
        session,
    )
    await session.flush()
    await _refuse_pinned_skills(session, conversation.benchmark_id)
    fresh = TaskQaSession(owner_id=ADMIN, plugin_version="1", model="fixture")
    session.add(fresh)
    await session.flush()
    proposal = TaskQaProposal(
        session_id=fresh.session_id,
        request_id=uuid4(),
        rationale="new chain",
        changes=[],
        result={"group_ids": [str(uuid4()), str(uuid4())]},
    )
    session.add(proposal)
    await session.flush()
    third = SkillRefinement(
        session_id=fresh.session_id,
        request_id=uuid4(),
        target={**first.target, "expected_active_id": None},
        context={},
        objective="third",
        base_overlay_id=first.base_overlay_id,
        candidate_overlay_id=first.base_overlay_id,
        proposal_id=proposal.proposal_id,
        status="proposed",
    )
    session.add(third)
    await session.flush()
    monkeypatch.setattr(
        run_groups, "read_run_group", AsyncMock(return_value=evaluation_group())
    )
    await service.decide(
        session,
        principal,
        third,
        RefinementDecision(decision="activate", reason="reviewed"),
    )
    await session.flush()
    await _refuse_pinned_skills(session, conversation.benchmark_id)
    await service.decide(
        session,
        principal,
        third,
        RefinementDecision(
            decision="rollback",
            reason="restore",
            expected_active_id=third.refinement_id,
        ),
    )
    await session.flush()
    assert activation.refinement_id is None
    assert activation.history[:2] == history


@pytest.mark.parametrize(
    "private_kind",
    ["refinement", "overlay", "comparison_refinement", "comparison_overlay"],
)
@pytest.mark.parametrize("reader", ["owner", "other_admin", "revoked_owner"])
@pytest.mark.parametrize(
    "surface", ["inventory", "files", "files/traces/private.jsonl", "archive"]
)
async def test_refinement_diagnostics_enforce_private_source_access(
    client,
    session,
    api_app,
    bundle_storage,
    refinement,
    run_files,
    reader,
    surface,
    private_kind,
):
    """Generic diagnostics cannot bypass conversation ownership or source revocation."""
    from ge_api.deps import get_current_user

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    analysis = await session.get(Analysis, row.analysis_id)
    analysis.agent = "codex"
    plugin_name = "trace-to-skill"
    if private_kind.endswith("overlay"):
        await service.collect_candidate(
            session, bundle_storage, Principal(user_id=ADMIN, role=Role.ADMIN), row
        )
        analysis.target_kind = "jobs"
        analysis.skill_overlay_id = row.candidate_overlay_id
        analysis.producer = "run-analysis@0.4.2"
        plugin_name = "run-analysis"
    if private_kind.startswith("comparison"):
        from ge_api.db.tables import AnalysisSource

        source = analysis
        analysis = Analysis(
            analysis_id=uuid4(),
            target_kind="comparison",
            producer="report-compare@0.1.0",
            submitted_by=ADMIN,
            status="failed",
            agent="codex",
            model="fixture",
        )
        session.add(analysis)
        await session.flush()
        session.add(
            AnalysisSource(
                analysis_id=analysis.analysis_id, source_analysis_id=source.analysis_id
            )
        )
        plugin_name = "report-compare"
    if reader == "revoked_owner":
        row.context = {**row.context, "job_ids": [str(uuid4())]}
    await session.commit()
    await run_files.write(
        f"plugin-runs/{analysis.analysis_id}/traces/private.jsonl",
        b"private objective and source evidence",
    )

    async def other_admin():
        """Use a real admin principal distinct from the conversation owner."""
        return Principal(user_id="dev-reviewer", role=Role.ADMIN)

    if reader == "other_admin":
        api_app.dependency_overrides[get_current_user] = other_admin
    try:
        if surface == "inventory":
            inventory = await client.get(
                f"/settings/plugins/{plugin_name}/runs", headers=as_user(ADMIN)
            )
            assert inventory.status_code == 200
            assert [item["analysis_id"] for item in inventory.json()] == (
                [str(analysis.analysis_id)] if reader == "owner" else []
            )
        else:
            response = await client.get(
                f"/settings/plugins/runs/{analysis.analysis_id}/{surface}",
                headers=as_user(ADMIN),
            )
            assert response.status_code == (200 if reader == "owner" else 404), (
                response.text
            )
            if reader == "owner" and surface == "files/traces/private.jsonl":
                assert response.content == b"private objective and source evidence"
    finally:
        api_app.dependency_overrides.pop(get_current_user, None)


async def test_diagnostics_limit_counts_authorized_rows(client, session, users):
    """Unreadable recent history cannot consume the requested diagnostics limit."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    readable = Analysis(
        analysis_id=uuid4(),
        target_kind="jobs",
        producer="trace-to-skill@0.1.0",
        submitted_by=ADMIN,
        status="failed",
        agent="codex",
        model="fixture",
        created_at=now - timedelta(days=1),
    )
    session.add(readable)
    session.add_all(
        [
            Analysis(
                analysis_id=uuid4(),
                target_kind="refinement",
                producer="trace-to-skill@0.1.0",
                submitted_by=ADMIN,
                status="failed",
                agent="codex",
                model="fixture",
                created_at=now,
            )
            for _ in range(51)
        ]
    )
    await session.commit()
    response = await client.get(
        "/settings/plugins/trace-to-skill/runs?limit=1", headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text
    assert [item["analysis_id"] for item in response.json()] == [
        str(readable.analysis_id)
    ]


@pytest.mark.parametrize(
    "surface", ["overlay", "launch", "qa", "run", "trial", "analysis"]
)
async def test_private_refinement_evidence_survives_revision_deletion(
    session, refinement, bundle_storage, surface, client, tmp_path
):
    """Deleting revision history preserves candidate and execution privacy."""
    import sqlalchemy as sa
    from fastapi import HTTPException

    from ge_api.db.tables import Job, JobSubmission, Trial
    from ge_api.services.analyses import analysis_facts
    from ge_api.services.runs import viewer_owns
    from ge_api.services.skill_overlays import (
        SkillOverlayNotFound,
        launch_overlay_record,
        load_skill_overlay,
        overlay_record,
    )
    from ge_api.services.task_qa import authorize_context
    from ge_api.services.visibility import trial_visible_to

    _, record, context = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    revision = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    owner = Principal(user_id=ADMIN, role=Role.ADMIN)
    foreign = Principal(user_id="dev-reviewer", role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, owner, revision)
    overlay = await session.get(SkillOverlay, revision.candidate_overlay_id)
    job = await session.get(JobSubmission, UUID(revision.context["job_ids"][0]))
    job.harbor_job_config = {"skill_overlay": overlay_record(overlay)}
    context = {"task_ids": list(revision.context["task_ids"])}
    await session.delete(revision)
    await session.commit()
    if surface == "overlay":
        with pytest.raises(SkillOverlayNotFound):
            await load_skill_overlay(session, foreign, overlay.overlay_id)
        assert (
            await load_skill_overlay(session, owner, overlay.overlay_id)
        ).overlay_id == overlay.overlay_id
    elif surface == "launch":
        with pytest.raises(SkillOverlayNotFound):
            await launch_overlay_record(session, foreign, overlay.overlay_id)
    elif surface == "qa":
        with pytest.raises(HTTPException, match="unavailable"):
            await authorize_context(
                session, foreign, None, {**context, "job_ids": [str(job.job_id)]}
            )
    elif surface == "run":
        assert not viewer_owns(job, foreign)
        assert viewer_owns(job, owner)
    elif surface == "trial":
        from test_attempt_outcome_ingest import _trial_result

        from ge_api.services.results import ingest_trial_result
        from ge_api.services.trial_projection import visible_trial

        trial_id = uuid4()
        session.add(Job(job_id=job.job_id))
        await session.flush()
        await ingest_trial_result(
            session,
            _trial_result(trial_id, usage=1, rewards={"reward": 1}),
            job_id=job.job_id,
            submitted_by=ADMIN,
        )
        trial = await session.get(Trial, trial_id)
        assert trial.owner_only
        assert (
            await session.scalar(
                sa.select(Trial.trial_id).where(
                    Trial.trial_id == trial_id, trial_visible_to(foreign)
                )
            )
            is None
        )
        assert (await visible_trial(session, owner, trial_id)).trial_id == trial_id
        await session.delete(job)
        await session.flush()
        await session.refresh(trial)
        assert trial.job_id is None
        with pytest.raises(HTTPException):
            await visible_trial(session, foreign, trial_id)
    else:
        from test_analyses_api import _report

        published = await client.post(
            f"/analyses?job_id={job.job_id}&producer=run-analysis",
            content=_report(tmp_path / "report"),
            headers={**as_user(ADMIN), "content-type": "application/gzip"},
        )
        assert published.status_code == 201, published.text
        analysis = await session.get(Analysis, UUID(published.json()["analysis_id"]))
        assert analysis.owner_only
        assert (
            analysis.analysis_id
            not in (await analysis_facts(session, [analysis], foreign)).readable
        )
        await session.delete(job)
        await session.flush()
        assert (
            analysis.analysis_id
            not in (await analysis_facts(session, [analysis], foreign)).readable
        )


async def test_target_discovery_never_reads_generated_overlay_history(
    session, bundle_storage, refinement, monkeypatch
):
    """Generated bundles never enter the picker or trigger manifest discovery reads."""
    _, record, _ = refinement
    revision = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    baseline = await session.get(SkillOverlay, revision.base_overlay_id)
    for number in range(105):
        session.add(
            SkillOverlay(
                owner_id=ADMIN,
                manifest_digest=baseline.manifest_digest,
                folders=baseline.folders,
                file_count=baseline.file_count,
                unpacked_bytes=baseline.unpacked_bytes,
                label=f"History {number}",
            )
        )
    await session.flush()
    original = service.read_manifest
    reads = 0

    async def counted(*args, **kwargs):
        """Count object reads at the shared manifest boundary."""
        nonlocal reads
        reads += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, "read_manifest", counted)
    choices = await service.target_options(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
    )
    assert reads == 0
    assert not any("overlay_id" in choice for choice in choices)
    assert any(choice.get("plugin") == "run-analysis" for choice in choices)


async def test_overlay_refinement_rejects_public_benchmark(client, session, refinement):
    """Reject an impossible private comparison before allocating a revision."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import CustomBenchmark
    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, body = refinement
    benchmark = await _create(client, user=ADMIN)
    benchmark_row = await session.get(CustomBenchmark, UUID(benchmark["benchmark_id"]))
    benchmark_row.visibility = "public"
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    conversation.benchmark_id = benchmark_row.benchmark_id
    await session.commit()
    body = {**body, "request_id": str(uuid4()), "overlay_id": record["base_overlay_id"]}
    body.pop("plugin")
    response = await client.post(base, headers=as_user(ADMIN), json=body)
    assert response.status_code == 422, response.text
    assert "private benchmark" in response.text


@pytest.mark.parametrize("bound", ["bytes", "entries"])
async def test_generated_candidate_respects_overlay_limits(
    session, bundle_storage, refinement, monkeypatch, bound
):
    """An accepted proposal cannot persist an oversized executable skill tree."""
    from ge_api.services import skill_overlays

    _, record, _ = refinement
    entries = await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    if bound == "bytes":
        monkeypatch.setattr(
            skill_overlays,
            "MAX_OVERLAY_UNPACKED_BYTES",
            sum(e.size or 0 for e in entries),
        )
    else:
        monkeypatch.setattr(skill_overlays, "MAX_OVERLAY_ENTRIES", len(entries) - 1)
    with pytest.raises(ValueError, match="overlay"):
        await service.collect_candidate(
            session, bundle_storage, Principal(user_id=ADMIN, role=Role.ADMIN), row
        )
    assert row.candidate_overlay_id is None
    assert row.status == "queued"


async def test_native_trace_enumeration_stops_before_excess_copy(api_app, monkeypatch):
    """Stop opening remote objects at the admission bound; pairing lists them all."""
    import io
    from types import SimpleNamespace

    from ge_core.gcp_batch import objects

    seen = {"listed": 0, "opened": 0, "closed": False}

    class Store:
        """Count remote activity without using cloud storage."""

        def __init__(self, *args, **kwargs):
            """Accept the production constructor."""

        async def names(self, prefix):
            """Expose more objects than a packet permits."""
            for i in range(1000):
                seen["listed"] += 1
                yield prefix + str(i)

        def open_read(self, name):
            """Count actual downloads."""
            seen["opened"] += 1
            return io.BytesIO(b"trace")

        async def close(self):
            """Record cleanup on refusal."""
            seen["closed"] = True

    monkeypatch.setattr(objects, "GcsNamedObjectStore", Store)
    reads = SimpleNamespace(
        services=SimpleNamespace(
            storage=api_app.state.services.storage,
            settings=SimpleNamespace(
                storage=SimpleNamespace(bucket="cas", project="test")
            ),
        )
    )
    analysis = Analysis(analysis_id=uuid4())
    entry = LayerEntry(
        f"analyst-traces/{analysis.analysis_id}/0", "sha256:" + "0" * 64, 5
    )
    with pytest.raises(ValueError, match="16 MiB"):
        await service.analysis_trace_entries(
            reads, analysis, max_source_bytes=3 * service._source_bytes(entry)
        )
    assert seen == {"listed": 1000, "opened": 3, "closed": True}


@pytest.mark.parametrize("near_full_baseline", [False, True])
async def test_native_trace_budget_is_shared_across_selected_analyses(
    session, api_app, bundle_storage, refinement, monkeypatch, near_full_baseline
):
    """Reports and receipts consume the same budget as all selected native traces."""
    import io
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api import plugin_inputs
    from ge_core.gcp_batch import objects

    _, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    blob = await bundle_storage.put_bytes(b"report")
    manifest = await bundle_storage.put_bytes(
        encode_layer_manifest([LayerEntry("report.md", blob.digest, 6)])
    )
    analyses = [
        Analysis(
            analysis_id=uuid4(),
            target_kind="jobs",
            producer="run-analysis@0.1.0",
            file_count=1,
            unpacked_bytes=6,
            public_inputs=False,
            status="ready",
            submitted_by=ADMIN,
            model="fixture",
            manifest_digest=manifest.digest,
        )
        for _ in range(2)
    ]
    session.add_all(analyses)
    await session.flush()
    row.context = {"analysis_ids": [str(analysis.analysis_id) for analysis in analyses]}
    opened = []
    closed = []

    class Store:
        """Provide a separately bounded remote collection for each analysis."""

        def __init__(self, *args, **kwargs):
            """Accept storage configuration."""

        async def names(self, prefix):
            """Each analysis is individually below the packet limit."""
            for index in range(300):
                yield prefix + str(index)

        def open_read(self, name):
            """Track downloads across both stores."""
            opened.append(name)
            return io.BytesIO(b"trace")

        async def close(self):
            """Track cleanup for success and refusal."""
            closed.append(True)

    monkeypatch.setattr(objects, "GcsNamedObjectStore", Store)
    monkeypatch.setattr(plugin_inputs, "record_inputs", AsyncMock(return_value=[]))
    reads = SimpleNamespace(
        services=SimpleNamespace(
            storage=bundle_storage,
            settings=SimpleNamespace(
                storage=SimpleNamespace(bucket="cas", project="test")
            ),
        )
    )
    monkeypatch.setattr(service, "MAX_PACKET_BYTES", 200000)
    if near_full_baseline:
        from ge_core.skill_refinement import SkillFile, content_digest

        content = "x" * 198500
        baseline = await session.get(SkillOverlay, row.base_overlay_id)
        files = [
            SkillFile(
                path="SKILL.md",
                digest=content_digest(content.encode()),
                content=content,
            )
        ]
        assert len(service._packet_bytes(row, baseline, files, [])) < 200000
        monkeypatch.setattr(service, "_editable_files", AsyncMock(return_value=files))
    with pytest.raises(ValueError, match="16 MiB"):
        await service._collect_refinement_evidence(
            session,
            reads,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            row,
            service.plugins_root(),
        )
    if near_full_baseline:
        assert opened == []
        return
    assert sum(str(analyses[0].analysis_id) in name for name in opened) == 300
    assert 0 < sum(str(analyses[1].analysis_id) in name for name in opened) < 300
    assert closed == [True, True]


async def test_refinement_history_pages_bound_reads_and_retain_active_access(
    client, session, bundle_storage, refinement, monkeypatch
):
    """Older and active revisions remain reachable without rebuilding all history."""
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from ge_api.db.tables.skill_refinements import SkillActivation

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    original = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    rows = [
        SkillRefinement(
            session_id=original.session_id,
            request_id=uuid4(),
            target=original.target,
            context=original.context,
            objective=f"Revision {index}",
            base_overlay_id=original.base_overlay_id,
            status="proposed",
            created_at=datetime.now(UTC) + timedelta(seconds=index),
        )
        for index in range(25)
    ]
    session.add_all(rows)
    await session.flush()
    await session.commit()
    detail = AsyncMock(
        side_effect=lambda db, storage, principal, row: {
            "refinement_id": str(row.refinement_id)
        }
    )
    monkeypatch.setattr(service, "detailed_record", detail)
    newest = await client.get(base + "?limit=10", headers=as_user(ADMIN))
    assert newest.status_code == 200, newest.text
    assert [item["refinement_id"] for item in newest.json()] == [
        str(row.refinement_id) for row in rows[-10:][::-1]
    ]
    assert detail.await_count == 10
    older = await client.get(base + "?offset=20&limit=10", headers=as_user(ADMIN))
    assert len(older.json()) == 6
    assert older.json()[-1]["refinement_id"] == str(original.refinement_id)
    await session.refresh(original)
    assert original.candidate_overlay_id is None
    assert original.status == "queued"
    refreshed = await collected(
        client, session, bundle_storage, base, "?offset=20&limit=10"
    )
    assert refreshed.status_code == 200, refreshed.text
    await session.refresh(original)
    assert original.status == "proposed"
    assert original.candidate_overlay_id is not None
    original.status = "active"
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=original.target["key"],
            refinement_id=original.refinement_id,
            history=[],
        )
    )
    await session.commit()
    active = await collected(
        client, session, bundle_storage, base, "?active_only=true&limit=10"
    )
    assert active.json() == [{"refinement_id": str(original.refinement_id)}]
    assert (
        await client.get(base + "?limit=51", headers=as_user(ADMIN))
    ).status_code == 422


@pytest.mark.parametrize("rejection_first", [True, False])
@pytest.mark.parametrize(
    "decision,admission_kind",
    [("reject", "evaluation"), ("reset", "evaluation"), ("reset", "induction")],
)
async def test_evaluation_admission_serializes_with_rejection(
    isolated_engine, rejection_first, decision, admission_kind, monkeypatch
):
    """Comparison admission and rejection retain one ordered transaction winner."""
    import asyncio

    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import CustomBenchmark, User
    from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
    from ge_api.refinement_schemas import RefinementDecision
    from ge_api.schemas import RunGroupComparisonSubmitRequest
    from ge_api.services.task_qa_proposals import validate_experiment

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = Principal(user_id="eval-race-owner", role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id=principal.user_id,
            name="race",
            domain_keys=[],
            capability_keys=[],
            taxonomy_version="1",
        )
        overlay = SkillOverlay(
            owner_id=principal.user_id,
            manifest_digest="sha256:" + "a" * 64,
            folders=["skill"],
            file_count=1,
            unpacked_bytes=1,
        )
        seed.add_all([benchmark, overlay])
        await seed.flush()
        conversation = TaskQaSession(
            owner_id=principal.user_id,
            benchmark_id=benchmark.benchmark_id,
            plugin_version="1",
            model="fixture",
        )
        seed.add(conversation)
        await seed.flush()
        task_id = str(uuid4())
        proposal = TaskQaProposal(
            session_id=conversation.session_id,
            request_id=uuid4(),
            status="evaluation_ready",
            rationale="Compare",
            changes=[],
            experiment={
                "benchmark_id": str(benchmark.benchmark_id),
                "task_ids": [task_id],
                "affected_task_ids": [task_id],
                "task_drafts": {},
                "committed_overlay_id": str(overlay.overlay_id),
                "edited_overlay_id": str(overlay.overlay_id),
            },
        )
        seed.add(proposal)
        await seed.flush()
        row = SkillRefinement(
            session_id=conversation.session_id,
            request_id=uuid4(),
            target={"key": "plugin:run-analysis"},
            context={},
            objective="race",
            base_overlay_id=overlay.overlay_id,
            candidate_overlay_id=overlay.overlay_id,
            proposal_id=proposal.proposal_id,
            status="proposed" if admission_kind == "evaluation" else "prepared",
        )
        seed.add(row)
        await seed.flush()
        if decision == "reset":
            from ge_api.db.tables.skill_refinements import SkillActivation

            previous = SkillRefinement(
                session_id=conversation.session_id,
                request_id=uuid4(),
                target={"key": "plugin:run-analysis"},
                context={},
                objective="previous",
                base_overlay_id=overlay.overlay_id,
                candidate_overlay_id=overlay.overlay_id,
                status="active",
            )
            seed.add(previous)
            await seed.flush()
            previous_id = previous.refinement_id
            row.target = {**row.target, "expected_active_id": str(previous_id)}
            seed.add(
                SkillActivation(
                    owner_id=principal.user_id,
                    target_key=row.target["key"],
                    refinement_id=previous_id,
                    history=[],
                )
            )
        proposal.result = {"refinement_id": str(row.refinement_id)}
        await seed.commit()
        row_id, proposal_id = row.refinement_id, proposal.proposal_id
        body = RunGroupComparisonSubmitRequest.model_validate(
            {
                "custom_benchmark_id": str(benchmark.benchmark_id),
                "idempotency_key": str(uuid4()),
                "qa_proposal_id": str(proposal_id),
                "selection": {"mode": "subset", "task_ids": [task_id]},
                "runs": [
                    {
                        "agents": ["nop"],
                        "sandbox": {"provider": "docker"},
                        "skill_overlay_id": str(overlay.overlay_id),
                    }
                ]
                * 2,
            }
        )

    async def queue_analysis(db, *args, **kwargs):
        """Replace only provider queueing after the real admission route's guards."""
        analysis = Analysis(
            target_kind="refinement",
            producer="trace-to-skill@0.1.0",
            status="queued",
            public_inputs=False,
            owner_only=True,
            submitted_by=principal.user_id,
        )
        db.add(analysis)
        await db.flush()
        return analysis

    monkeypatch.setattr("ge_api.services.plugin_runs.launch_plugin_run", queue_analysis)
    async with factory() as admission, factory() as rejecting:

        async def admit():
            """Exercise either real paid-work admission boundary."""
            if admission_kind == "evaluation":
                return await validate_experiment(
                    admission, principal, proposal_id, body
                )
            from ge_api.routers.task_qa import launch_refinement

            return await launch_refinement(
                conversation.session_id, row_id, principal, admission, None, None, None
            )

        async def reject():
            """Use the real decision lock and state transition."""
            if decision == "reset":
                from ge_api.refinement_schemas import SkillReset
                from ge_api.routers.task_qa import reset_skill_activation

                await reset_skill_activation(
                    SkillReset(
                        target_key="plugin:run-analysis", expected_active_id=previous_id
                    ),
                    principal,
                    rejecting,
                )
                return
            candidate = await service.owned_refinement(rejecting, principal, row_id)
            await service.decide(
                rejecting,
                principal,
                candidate,
                RefinementDecision(decision="reject", reason="Do not evaluate"),
            )

        if rejection_first:
            await reject()
            pending = asyncio.create_task(admit())
        else:
            await admit()
            pending = asyncio.create_task(reject())
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), 0.2)
            if rejection_first:
                await rejecting.commit()
                with pytest.raises(
                    HTTPException,
                    match="Active skill changed"
                    if decision == "reset"
                    else (
                        "no longer available"
                        if admission_kind == "evaluation"
                        else "Create a revision"
                    ),
                ):
                    await asyncio.wait_for(pending, 3)
            else:
                await admission.commit()
                await asyncio.wait_for(pending, 3)
                await rejecting.commit()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await admission.rollback()
            await rejecting.rollback()


@pytest.mark.parametrize("target", ["plugin", "overlay"])
@pytest.mark.parametrize("lifecycle", ["deletion", "archived"])
async def test_preparation_refuses_committed_benchmark_deletion(
    client, session, refinement, target, lifecycle
):
    """Archived or deleting sources block preparation for either target type."""
    from datetime import UTC, datetime

    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import CustomBenchmark
    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, body = refinement
    benchmark = await _create(client, user=ADMIN)
    source = await session.get(CustomBenchmark, UUID(benchmark["benchmark_id"]))
    source.archived_at = datetime.now(UTC)
    source.deletion_started_at = datetime.now(UTC) if lifecycle == "deletion" else None
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    conversation.benchmark_id = source.benchmark_id
    await session.commit()
    request_id = str(uuid4())
    request = {**body, "request_id": request_id}
    if target == "overlay":
        request.pop("plugin")
        request["overlay_id"] = record["base_overlay_id"]
    response = await client.post(base, headers=as_user(ADMIN), json=request)
    assert response.status_code == 409, response.text
    assert lifecycle in response.text
    import sqlalchemy as sa

    assert (
        await session.scalar(
            sa.select(SkillRefinement).where(
                SkillRefinement.request_id == UUID(request_id)
            )
        )
        is None
    )
    targets = await client.get(
        base.removesuffix("/refinements") + "/refinement-targets",
        headers=as_user(ADMIN),
    )
    assert targets.status_code == 409


async def test_preparation_waits_for_deletion_before_locking_conversation(
    isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """Deletion wins without a benchmark/conversation lock-order inversion."""
    import asyncio
    from datetime import UTC, datetime
    from pathlib import Path
    from types import SimpleNamespace

    import sqlalchemy as sa
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_task_tree_api import _published_task

    from ge_api.db.tables import CustomBenchmark, User
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.refinement_schemas import RefinementCreate
    from ge_api.routers.task_qa import prepare_refinement
    from ge_core.config import Settings
    from ge_core.models.task import TaskVisibility

    monkeypatch.setenv(
        "GE_PLUGINS_ROOT", str(Path(__file__).parents[3] / "packages/plugins")
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = Principal(user_id="prepare-race-owner", role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await seed.flush()
        task = await _published_task(
            seed,
            bundle_storage,
            tmp_path,
            contributor_id=principal.user_id,
            visibility=TaskVisibility.PRIVATE,
        )
        job = await _job(seed, principal.user_id)
        job.task_id = task.task_id
        benchmark = CustomBenchmark(
            owner_id=principal.user_id,
            name="race",
            domain_keys=[],
            capability_keys=[],
            taxonomy_version="1",
        )
        seed.add(benchmark)
        await seed.flush()
        conversation = TaskQaSession(
            owner_id=principal.user_id,
            benchmark_id=benchmark.benchmark_id,
            plugin_version="1",
            model="fixture",
            context_revision=1,
            context={"task_ids": [str(task.task_id)], "job_ids": [str(job.job_id)]},
        )
        seed.add(conversation)
        await seed.commit()
        benchmark_id, session_id = benchmark.benchmark_id, conversation.session_id
    body = RefinementCreate(
        request_id=uuid4(),
        objective="Check evidence",
        plugin="run-analysis",
        editable_paths=["analyze-runs/SKILL.md"],
        expected_context_revision=1,
    )
    async with factory() as deleting, factory() as preparing:
        benchmark = await deleting.get(
            CustomBenchmark, benchmark_id, with_for_update=True
        )
        pending = asyncio.create_task(
            prepare_refinement(
                session_id,
                body,
                principal,
                preparing,
                bundle_storage,
                github=None,
                services=SimpleNamespace(settings=Settings()),
                _slot=None,
            )
        )
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), 0.2)
            await asyncio.wait_for(
                deleting.get(TaskQaSession, session_id, with_for_update=True), 2
            )
            benchmark.deletion_started_at = datetime.now(UTC)
            await deleting.commit()
            with pytest.raises(HTTPException, match="deletion"):
                await asyncio.wait_for(pending, 3)
            await preparing.rollback()
            assert (
                await preparing.scalar(
                    sa.select(sa.func.count()).select_from(SkillRefinement)
                )
                == 0
            )
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await preparing.rollback()
            await deleting.rollback()


async def test_preparation_accepts_uploaded_reports_without_analyst_execution(
    client, session, bundle_storage, refinement
):
    """An uploaded report has no analyst execution, and that alone never refuses it."""
    from test_analyses_api import _custom_run_group

    from ge_api.db.tables import RunGroupJob, RunGroupTask, Task
    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, body = refinement
    existing = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, existing.session_id)
    report = await bundle_storage.put_bytes(b"report")
    manifest = await bundle_storage.put_bytes(
        encode_layer_manifest([LayerEntry("report.md", report.digest, 6)])
    )
    group = await _custom_run_group(session, ADMIN)
    task = await session.get(Task, UUID(existing.context["task_ids"][0]))
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=group.group_id,
            task_id=task.task_id,
            job_id=UUID(existing.context["job_ids"][0]),
        )
    )
    analysis = Analysis(
        target_kind="run_group",
        group_id=group.group_id,
        producer="uploaded",
        status="ready",
        submitted_by=ADMIN,
        manifest_digest=manifest.digest,
        file_count=1,
        unpacked_bytes=6,
        public_inputs=False,
    )
    session.add(analysis)
    await session.flush()
    conversation.context = {
        **{
            key: value
            for key, value in conversation.context.items()
            if key != "task_sources"
        },
        "analysis_ids": [str(analysis.analysis_id)],
        "group_ids": [str(group.group_id)],
    }
    await session.commit()
    response = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "prepared"


async def test_a_refinement_evaluation_and_its_rerun_name_the_issue(
    client, session, bundle_storage, refinement
):
    """The issue comes from the refinement, so the launch never has to say it."""
    import sqlalchemy as sa
    from prompt_workspace_helpers import issue_on
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import ComparisonOrigin, JobSubmission
    from ge_core.ports.runner import RunStatus

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    benchmark = await _create(client, user=ADMIN)
    await add_evaluation_members(
        session, benchmark["benchmark_id"], row.context["task_ids"]
    )
    issue = await issue_on(session, UUID(benchmark["benchmark_id"]), ADMIN)
    row.issue_id = issue.issue_id
    proposal = await service.prepare_comparison(
        session,
        bundle_storage,
        principal,
        row,
        list(map(UUID, row.context["task_ids"])),
        UUID(benchmark["benchmark_id"]),
    )
    await session.commit()
    first = await client.post(
        "/run-groups/comparisons",
        headers=as_user(ADMIN),
        json={
            "custom_benchmark_id": benchmark["benchmark_id"],
            "idempotency_key": str(uuid4()),
            "qa_proposal_id": str(proposal.proposal_id),
            "selection": {"mode": "subset", "task_ids": row.context["task_ids"]},
            "runs": [
                {
                    "agents": ["nop"],
                    "sandbox": {"provider": "docker"},
                    "skill_overlay_id": proposal.experiment[key],
                }
                for key in ["committed_overlay_id", "edited_overlay_id"]
            ],
        },
    )
    assert first.status_code == 202, first.text
    launched = first.json()
    origin = await session.get(ComparisonOrigin, UUID(launched["comparison_id"]))
    assert origin.issue_id == issue.issue_id
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [
                    UUID(child["job_id"])
                    for group in launched["groups"]
                    for child in group["children"]
                ]
            )
        )
        .values(status=RunStatus.CANCELLED)
    )
    await session.commit()

    rerun = await client.post(
        f"/run-groups/{launched['groups'][0]['group_id']}/rerun",
        headers=as_user(ADMIN),
        json={"idempotency_key": "again"},
    )

    assert rerun.status_code == 202, rerun.text
    again = await session.get(ComparisonOrigin, UUID(rerun.json()["comparison_id"]))
    assert again.issue_id == issue.issue_id


async def test_a_proposal_launch_takes_its_origin_only_from_the_proposal(
    client, session, bundle_storage, refinement
):
    """The approved request ignores `origin`, so a sent one must not move an issue."""
    from prompt_workspace_helpers import issue_on
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import ComparisonOrigin

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    await service.collect_candidate(session, bundle_storage, principal, row)
    benchmark = await _create(client, user=ADMIN)
    await add_evaluation_members(
        session, benchmark["benchmark_id"], row.context["task_ids"]
    )
    unrelated = await issue_on(session, UUID(benchmark["benchmark_id"]), ADMIN)
    proposal = await service.prepare_comparison(
        session,
        bundle_storage,
        principal,
        row,
        list(map(UUID, row.context["task_ids"])),
        UUID(benchmark["benchmark_id"]),
    )
    await session.commit()

    launched = await client.post(
        "/run-groups/comparisons",
        headers=as_user(ADMIN),
        json={
            "custom_benchmark_id": benchmark["benchmark_id"],
            "idempotency_key": str(uuid4()),
            "qa_proposal_id": str(proposal.proposal_id),
            "origin": {"issue_id": str(unrelated.issue_id)},
            "selection": {"mode": "subset", "task_ids": row.context["task_ids"]},
            "runs": [
                {
                    "agents": ["nop"],
                    "sandbox": {"provider": "docker"},
                    "skill_overlay_id": proposal.experiment[key],
                }
                for key in ["committed_overlay_id", "edited_overlay_id"]
            ],
        },
    )

    assert launched.status_code == 202, launched.text
    comparison_id = UUID(launched.json()["comparison_id"])
    assert await session.get(ComparisonOrigin, comparison_id) is None


@pytest.mark.parametrize(
    "outcome",
    ["success", "failed", "stale", "submit_failed", "changed_tasks", "legacy"],
)
async def test_controlled_comparison_rerun_retains_history_and_drives_adoption(
    client, session, bundle_storage, refinement, monkeypatch, outcome
):
    """Only a newly authorized, fully scored rerun replaces the effective evaluation."""
    import sqlalchemy as sa
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import JobSubmission, RunGroup
    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.services import run_groups
    from ge_core.ports.runner import RunStatus

    base, record, _ = refinement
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
    request = {
        "custom_benchmark_id": benchmark["benchmark_id"],
        "idempotency_key": str(uuid4()),
        "qa_proposal_id": str(proposal.proposal_id),
        "selection": {"mode": "subset", "task_ids": row.context["task_ids"]},
        "runs": [
            {
                "agents": ["nop"],
                "sandbox": {"provider": "docker"},
                "skill_overlay_id": proposal.experiment[key],
            }
            for key in ["committed_overlay_id", "edited_overlay_id"]
        ],
    }
    first = await client.post(
        "/run-groups/comparisons", headers=as_user(ADMIN), json=request
    )
    assert first.status_code == 202, first.text
    original = first.json()
    original_ids = [group["group_id"] for group in original["groups"]]
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [
                    UUID(child["job_id"])
                    for group in original["groups"]
                    for child in group["children"]
                ]
            )
        )
        .values(status=RunStatus.CANCELLED)
    )
    if outcome == "legacy":
        for group in original["groups"]:
            stored = await session.get(RunGroup, UUID(group["group_id"]))
            stored.launch_request = {
                key: value
                for key, value in stored.launch_request.items()
                if key != "qa_proposal_id"
            }
    if outcome == "changed_tasks":
        proposal.experiment = {**proposal.experiment, "task_ids": []}
    if outcome == "submit_failed":
        from fastapi import HTTPException

        async def fail_submit(*args, **kwargs):
            """A refused submission preserves the previous effective result."""
            raise HTTPException(409, "submission refused")

        monkeypatch.setattr(
            "ge_api.routers.run_group_reruns.submit_comparison", fail_submit
        )
    if outcome == "stale":
        session.add(
            SkillActivation(
                owner_id=ADMIN,
                target_key=row.target["key"],
                refinement_id=row.refinement_id,
                history=[],
            )
        )
    await session.commit()
    url = f"/run-groups/{original_ids[0]}/rerun"
    rerun = await client.post(
        url, headers=as_user(ADMIN), json={"idempotency_key": "controlled-retry"}
    )
    if outcome in {"stale", "submit_failed", "changed_tasks"}:
        assert rerun.status_code == (422 if outcome == "changed_tasks" else 409), (
            rerun.text
        )
        await session.refresh(proposal)
        assert proposal.result["group_ids"] == original_ids
        return
    assert rerun.status_code == 202, rerun.text
    replacement_id = rerun.json()["group_id"]
    await session.refresh(proposal)
    assert replacement_id in proposal.result["group_ids"]
    assert proposal.result["evaluation_history"] == [
        {
            "comparison_id": original["comparison_id"],
            "group_ids": original_ids,
            "benchmark_id": benchmark["benchmark_id"],
        }
    ]
    effective = dict(proposal.result)
    replay = await client.post(
        url, headers=as_user(ADMIN), json={"idempotency_key": "controlled-retry"}
    )
    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == replacement_id
    await session.refresh(proposal)
    assert proposal.result == effective
    if outcome == "success":
        from ge_api.db.tables import RunGroupJob

        previous = dict(effective)
        await session.execute(
            sa.update(JobSubmission)
            .where(
                JobSubmission.job_id.in_(
                    sa.select(RunGroupJob.job_id).where(
                        RunGroupJob.group_id.in_(
                            [UUID(value) for value in previous["group_ids"]]
                        )
                    )
                )
            )
            .values(status=RunStatus.CANCELLED)
        )
        await session.commit()
        second = await client.post(
            f"/run-groups/{replacement_id}/rerun",
            headers=as_user(ADMIN),
            json={"idempotency_key": "controlled-second-retry"},
        )
        assert second.status_code == 202, second.text
        await session.refresh(proposal)
        effective = dict(proposal.result)
        assert second.json()["group_id"] in effective["group_ids"]
        assert effective["evaluation_history"][-1] == {
            key: previous[key] for key in ("comparison_id", "benchmark_id", "group_ids")
        }
        replay = await client.post(
            url, headers=as_user(ADMIN), json={"idempotency_key": "controlled-retry"}
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["group_id"] == replacement_id
        await session.refresh(proposal)
        assert proposal.result == effective
    if outcome == "success":
        original_replay = await client.post(
            "/run-groups/comparisons", headers=as_user(ADMIN), json=request
        )
        assert original_replay.status_code == 202, original_replay.text
        assert original_replay.json()["comparison_id"] == original["comparison_id"]
        await session.refresh(proposal)
        assert proposal.result == effective
    for evaluated in [*effective["evaluation_history"], effective]:
        for group_id in evaluated["group_ids"]:
            assert await session.get(RunGroup, UUID(group_id)) is not None

    async def read_projection(db, group_id, user):
        """Supply retained scored projections after actual paired run admission."""
        projection = evaluation_group()
        projection.group_id = group_id
        if outcome == "failed" or str(group_id) in original_ids:
            projection.progress.failed_count = 1
        return projection

    monkeypatch.setattr(run_groups, "read_run_group", read_projection)
    decision = await client.post(
        base + f"/{row.refinement_id}/decision",
        headers=as_user(ADMIN),
        json={"decision": "activate", "reason": "Reviewed replacement evaluation"},
    )
    assert decision.status_code == (409 if outcome == "failed" else 200), decision.text
    if outcome != "failed":
        await session.refresh(row)
        assert {value["group_id"] for value in row.feedback[-1]["evaluation"]} == set(
            effective["group_ids"]
        )


@pytest.mark.parametrize("action", ["reset", "rollback-clear", "rollback-restore"])
async def test_legacy_archived_source_preserves_activation_recovery(
    client, session, refinement, action
):
    """Legacy archive blocks new work without stranding existing activation recovery."""
    from datetime import UTC, datetime

    from test_custom_benchmarks_api import _create

    from ge_api.db.tables import CustomBenchmark
    from ge_api.db.tables.skill_refinements import SkillActivation
    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, _ = refinement
    benchmark = await _create(client, user=ADMIN)
    source = await session.get(CustomBenchmark, UUID(benchmark["benchmark_id"]))
    source.archived_at = datetime.now(UTC)
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, row.session_id)
    conversation.benchmark_id = source.benchmark_id
    previous = None
    if action == "rollback-restore":
        previous = SkillRefinement(
            session_id=row.session_id,
            request_id=uuid4(),
            target=dict(row.target),
            context=row.context,
            objective="Previous revision",
            base_overlay_id=row.base_overlay_id,
            candidate_overlay_id=row.base_overlay_id,
            status="superseded",
        )
        session.add(previous)
        await session.flush()
    row.status = "active"
    row.candidate_overlay_id = row.base_overlay_id
    activation = SkillActivation(
        owner_id=ADMIN,
        target_key=row.target["key"],
        refinement_id=row.refinement_id,
        history=[
            {
                "decision": "activate",
                "refinement_id": str(row.refinement_id),
                "previous_id": str(previous.refinement_id) if previous else None,
            }
        ],
    )
    session.add(activation)
    await session.commit()
    if action == "reset":
        response = await client.post(
            "/task-qa/skill-activations/reset",
            headers=as_user(ADMIN),
            json={
                "target_key": row.target["key"],
                "expected_active_id": str(row.refinement_id),
            },
        )
    else:
        response = await client.post(
            base + f"/{row.refinement_id}/decision",
            headers=as_user(ADMIN),
            json={
                "decision": "rollback",
                "reason": "Recover archived source",
                "expected_active_id": str(row.refinement_id),
            },
        )
    assert response.status_code == 200, response.text
    await session.refresh(activation)
    await session.refresh(row)
    assert activation.refinement_id == (previous.refinement_id if previous else None)
    assert row.status == "rolled_back"


@pytest.mark.parametrize("status", ["queued", "ready", "failed", "cancelled"])
async def test_benchmark_deletion_refuses_inflight_refinement(
    client, session, bundle_storage, refinement, status
):
    """Source deletion refuses live induction, while terminal history may go."""
    from test_custom_benchmarks_api import _create

    from ge_api.db.tables.task_qa import TaskQaSession

    base, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    analysis = await session.get(Analysis, row.analysis_id)
    analysis.status = status
    if status != "ready":
        analysis.manifest_digest = None
        analysis.file_count = None
        analysis.unpacked_bytes = None
    benchmark = await _create(client, user=ADMIN)
    conversation = await session.get(TaskQaSession, row.session_id)
    conversation.benchmark_id = UUID(benchmark["benchmark_id"])
    await session.commit()
    response = await client.post(
        f"/custom-benchmarks/{conversation.benchmark_id}/delete/preview",
        headers=as_user(ADMIN),
    )
    assert response.status_code == (409 if status == "queued" else 200), response.text
    if status == "queued":
        assert "refinement" in response.text.lower()


@pytest.mark.parametrize("status", ["ready", "failed", "cancelled"])
async def test_refinement_execution_delete_preview_is_actionable(
    client, session, bundle_storage, refinement, status
):
    """Retained revision executions refuse generic deletion before issuing a token."""
    from ge_api.services.analyses import analysis_facts

    _, record, _ = refinement
    await install_candidate(session, bundle_storage, record["refinement_id"])
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    analysis = await session.get(Analysis, row.analysis_id)
    analysis.status = status
    if status != "ready":
        analysis.manifest_digest = None
        analysis.file_count = None
        analysis.unpacked_bytes = None
    await session.commit()
    response = await client.post(
        f"/analyses/{analysis.analysis_id}/delete/preview", headers=as_user(ADMIN)
    )
    assert response.status_code == 409, response.text
    assert "refinement" in response.text.lower()
    facts = await analysis_facts(
        session, [analysis], Principal(user_id=ADMIN, role=Role.ADMIN)
    )
    assert analysis.analysis_id not in facts.deletable


async def test_refinement_stages_only_selected_trials_from_a_shared_job(
    client, session, api_app, refinement, tmp_path
):
    """Refinement inputs retain trial scope in recorded responses and stored files."""
    from test_plugin_inputs import _batch_trial, _reads, _responses

    from ge_api.db.tables import Trial
    from ge_api.services.task_qa import authorize_context
    from ge_core.models.market import CredentialSource

    _, record, _ = refinement
    trial, job, lane_outputs = await _batch_trial(session, tmp_path, submitted_by=ADMIN)
    job.estimated_usd = 123.0
    sibling = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="unselected_model",
        task_id=trial.task_id,
        task_name=trial.task_name,
        task_digest=trial.task_digest,
        agent_name=trial.agent_name,
        model_name="unselected-model",
        submitted_by=ADMIN,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(sibling)
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    context = {
        **row.context,
        "job_ids": [str(job.job_id)],
        "task_ids": [*row.context["task_ids"], str(job.task_id)],
        "trial_ids": [str(trial.trial_id)],
    }
    context.pop("task_sources", None)
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    row.context = await authorize_context(session, principal, None, context)
    await session.commit()
    entries = await service.refinement_inputs(
        session,
        _reads(api_app, lane_outputs),
        Principal(user_id=ADMIN, role=Role.ADMIN),
        row.refinement_id,
    )
    recorded = await _responses(api_app.state.services.storage, entries)
    scoped_job = recorded[f"/jobs/{job.job_id}"]
    assert scoped_job["trial_ids"] == [str(trial.trial_id)]
    assert scoped_job["job_id"] == str(job.job_id)
    assert scoped_job["task_id"] == str(job.task_id)
    assert "estimated_usd" not in scoped_job
    assert "model_sampling" not in scoped_job
    assert "live_trial_ids" not in scoped_job
    assert f"/trials/{trial.trial_id}" in recorded
    assert f"/trials/{sibling.trial_id}" not in recorded
    paths = [entry.path for entry in entries]
    assert any(path.startswith(f"files/{trial.trial_id}/") for path in paths)
    assert not any(str(sibling.trial_id) in path for path in paths)


@pytest.mark.parametrize("scope", ["jobs", "implicit_trials"])
async def test_refinement_execution_budget_preserves_reads_but_blocks_new_work(
    client,
    session,
    api_app,
    refinement,
    monkeypatch,
    scope,
):
    """Keep legacy reads available while bounding preparation and staging."""
    from fastapi import HTTPException
    from test_plugin_inputs import _reads

    from ge_api import plugin_inputs
    from ge_api.services import task_qa

    base, record, body = refinement
    if scope == "implicit_trials":
        from ge_api.db.tables import Job, Task, Trial
        from ge_core.models.market import CredentialSource

        stored = await session.get(SkillRefinement, UUID(record["refinement_id"]))
        task = await session.get(Task, UUID(stored.context["task_ids"][0]))
        session.add(
            Job(
                job_id=UUID(stored.context["job_ids"][0]),
                n_total_trials=2,
                n_completed_trials=2,
                harbor_payload={},
            )
        )
        await session.flush()
        session.add_all(
            Trial(
                trial_id=uuid4(),
                job_id=UUID(stored.context["job_ids"][0]),
                trial_name=f"trial-{index}",
                task_id=task.task_id,
                task_name=task.name,
                task_digest=task.digest,
                agent_name="codex",
                model_name="model",
                submitted_by=ADMIN,
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload={},
            )
            for index in range(2)
        )
        await session.commit()
    monkeypatch.setattr(
        task_qa,
        "MAX_SELECTED_EXECUTION_IDENTITIES",
        2 if scope == "implicit_trials" else 0,
    )
    assert (await client.get(base, headers=as_user(ADMIN))).status_code == 200
    replay = await client.post(base, headers=as_user(ADMIN), json=body)
    assert replay.status_code == 200, replay.text
    response = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    assert response.status_code == 413, response.text
    called = False

    async def recording(*args, **kwargs):
        """Oversized scope must be refused before any evidence reader starts."""
        nonlocal called
        called = True
        raise AssertionError("Evidence recording must not begin")

    monkeypatch.setattr(plugin_inputs, "record_inputs", recording)
    with pytest.raises(HTTPException) as error:
        await service.refinement_inputs(
            session,
            _reads(api_app, None),
            Principal(user_id=ADMIN, role=Role.ADMIN),
            UUID(record["refinement_id"]),
        )
    assert error.value.status_code == 413
    assert not called


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_refinement_retains_trialless_job_failure_diagnostics(
    session,
    api_app,
    refinement,
    status,
):
    """Failed jobs without trials retain diagnostics without whole-job aggregates."""
    from test_plugin_inputs import _reads, _responses

    from ge_api.db.tables import JobSubmission

    _, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    job = await session.get(JobSubmission, UUID(row.context["job_ids"][0]))
    job.status = status
    job.last_error = "Worker boot failed"
    job.failure_stage = "agent"
    job.failure_reason = "runner_transport"
    job.failure_retryable = True
    job.estimated_usd = 123.0
    row.context = {**row.context, "trial_ids": []}
    await session.commit()
    entries = await service.refinement_inputs(
        session,
        _reads(api_app, None),
        Principal(user_id=ADMIN, role=Role.ADMIN),
        row.refinement_id,
    )
    recorded = await _responses(api_app.state.services.storage, entries)
    scoped = recorded[f"/jobs/{job.job_id}"]
    assert scoped["trial_ids"] == []
    assert scoped["status"] == status
    assert scoped["last_error"] == "Worker boot failed"
    assert scoped["failure_stage"] == "agent"
    assert scoped["failure_reason"] == "runner_transport"
    assert scoped["failure_retryable"] is True
    assert "estimated_usd" not in scoped
    assert "model_sampling" not in scoped
    assert "live_trial_ids" not in scoped


async def test_refinement_evidence_carries_each_selected_tasks_grader(
    session, api_app, bundle_storage, refinement, monkeypatch
):
    """Grader files join the inventory beside trial evidence, under their own kind."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api import plugin_inputs

    _, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    monkeypatch.setattr(plugin_inputs, "record_inputs", AsyncMock(return_value=[]))
    reads = SimpleNamespace(services=SimpleNamespace(storage=bundle_storage))

    entries, _, _ = await service._collect_refinement_evidence(
        session,
        reads,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        row,
        service.plugins_root(),
    )

    index = next(entry for entry in entries if entry.path == "task-graders/index.json")
    assert service._evidence_source(index).kind == "task_grader"


async def test_grader_files_count_toward_the_packet_cap(
    session, api_app, bundle_storage, refinement, monkeypatch
):
    """Their source rows are measured with the rest, so the refusal covers them."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api import plugin_inputs

    _, record, _ = refinement
    row = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    blob = await bundle_storage.put_bytes(b"grader")
    graders = [
        LayerEntry(f"task-graders/manifest/tests/{index}.py", blob.digest, 6)
        for index in range(1000)
    ]
    monkeypatch.setattr(plugin_inputs, "record_inputs", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        service, "_task_grader_entries", AsyncMock(return_value=graders)
    )
    monkeypatch.setattr(service, "MAX_PACKET_BYTES", 200000)
    reads = SimpleNamespace(services=SimpleNamespace(storage=bundle_storage))

    with pytest.raises(ValueError, match="16 MiB"):
        await service._collect_refinement_evidence(
            session,
            reads,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            row,
            service.plugins_root(),
        )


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
