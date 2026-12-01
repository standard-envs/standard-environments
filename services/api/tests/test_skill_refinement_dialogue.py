"""Refinement packets retain the discussion that led to a proposal and correction."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from test_plugin_inputs import _reads
from test_plugin_runs_api import ADMIN
from test_skill_refinement_api import refinement as refinement  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services import skill_refinement as service
from ge_api.testing import SuiteSession, as_user
from ge_core.ports.identity import Principal, Role
from ge_core.skill_refinement import Packet


async def discuss(
    client, session, base, body, message, answer, *, complete=True, intent="refine"
):
    """Submit a QA message and retain its completed answer."""
    response = await client.post(
        base.removesuffix("/refinements") + "/messages",
        headers=as_user(ADMIN),
        json={
            "request_id": str(uuid4()),
            "message": message,
            "intent": intent,
            "context_revision": body["expected_context_revision"],
        },
    )
    assert response.status_code == 200, response.text
    turn = await session.get(
        TaskQaTurn, UUID(response.json()["turn_id"]), populate_existing=True
    )
    if complete:
        turn.status, turn.answer = "completed", answer
        await session.commit()
    return turn, response.json()


async def prepare(client, base, body, **changes):
    """Prepare a fresh immutable proposal attempt without launching its model."""
    response = await client.post(
        base,
        headers=as_user(ADMIN),
        json={
            **body,
            "request_id": str(uuid4()),
            **changes,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["analysis_id"] is None
    return response.json()


async def packet_for(session, api_app, storage, record):
    """Stage generator inputs without starting a lane or model."""

    async def no_lane(job, phase):
        """The fixture job has no external trial artifacts."""
        return None

    entries = await service.refinement_inputs(
        # The task tree route closes its session; the suite's keeps the test's rows.
        SuiteSession(session),
        _reads(api_app, no_lane),
        Principal(user_id=ADMIN, role=Role.ADMIN),
        UUID(record["refinement_id"]),
    )
    packet = next(entry for entry in entries if entry.path == "packet.json")
    return Packet.model_validate_json(await storage.get_bytes(packet.digest))


async def test_discussion_and_later_correction_reach_frozen_revision_packets(
    client, session, api_app, bundle_storage, refinement
):
    """The generator sees role-separated dialogue, then the next human correction."""
    base, _, body = refinement
    first, accepted = await discuss(
        client,
        session,
        base,
        body,
        "Discuss a focused skill improvement",
        "Keep the existing examples and add a verification step.",
    )
    first.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    await session.commit()
    assert accepted["context"]["intent"] == "refine"
    other = await client.post(
        "/task-qa/sessions", headers=as_user(ADMIN), json={"context": {}}
    )
    assert other.status_code == 201, other.text
    await discuss(
        client,
        session,
        f"/task-qa/sessions/{other.json()['session_id']}/refinements",
        {"expected_context_revision": 1},
        "Unrelated conversation",
        "Do not include this answer",
    )
    initial = await prepare(client, base, body)
    first.answer = "A later edit must not rewrite the prepared discussion"
    await session.commit()
    packet = await packet_for(session, api_app, bundle_storage, initial)
    human = next(
        source
        for source in packet.sources
        if source.id == f"discussion:{first.turn_id}:user"
    )
    assistant = next(
        source
        for source in packet.sources
        if source.id == f"discussion:{first.turn_id}:assistant"
    )
    assert human.kind == "human_requirement"
    assert human.text == "Discuss a focused skill improvement"
    assert human.digest == "sha256:" + sha256(human.text.encode()).hexdigest()
    assert assistant.kind == "assistant_discussion"
    assert assistant.text == "Keep the existing examples and add a verification step."
    assert assistant.digest == "sha256:" + sha256(assistant.text.encode()).hexdigest()
    assert not any(
        "Unrelated conversation" in source.text or "Do not include" in source.text
        for source in packet.sources
    )
    assert initial["discussion"] == {
        "turn_ids": [str(first.turn_id)],
        "omitted_turns": 0,
        "omitted_bytes": 0,
    }
    stored = await session.get(
        SkillRefinement, UUID(initial["refinement_id"]), populate_existing=True
    )
    stored.feedback = [
        {"decision": "reject", "reason": "Preserve examples", "actor": ADMIN}
    ]
    await session.commit()
    second, _ = await discuss(
        client,
        session,
        base,
        body,
        "Correction: retain all examples and change only the verification paragraph.",
        "I will keep the examples and revise only that paragraph.",
    )
    second.created_at = first.created_at + timedelta(seconds=1)
    await session.commit()
    revised = await prepare(client, base, body, parent_id=initial["refinement_id"])
    newer = await packet_for(session, api_app, bundle_storage, revised)
    assert newer.feedback == ["Preserve examples"]
    assert revised["discussion"] == {
        "turn_ids": [str(first.turn_id), str(second.turn_id)],
        "omitted_turns": 0,
        "omitted_bytes": 0,
    }
    dialogue = [
        source for source in newer.sources if source.id.startswith("discussion:")
    ]
    assert [source.id for source in dialogue] == [
        f"discussion:{first.turn_id}:user",
        f"discussion:{first.turn_id}:assistant",
        f"discussion:{second.turn_id}:user",
        f"discussion:{second.turn_id}:assistant",
    ]
    assert [source.kind for source in dialogue] == [
        "human_requirement",
        "assistant_discussion",
        "human_requirement",
        "assistant_discussion",
    ]
    assert [source.text for source in dialogue] == [
        "Discuss a focused skill improvement",
        "A later edit must not rewrite the prepared discussion",
        "Correction: retain all examples and change only the verification paragraph.",
        "I will keep the examples and revise only that paragraph.",
    ]
    assert not any(
        source.id == f"discussion:{second.turn_id}:user" for source in packet.sources
    )
    repeated = await packet_for(session, api_app, bundle_storage, initial)
    assert repeated == packet


@pytest.mark.parametrize("status", ["queued", "running"])
async def test_preparation_waits_for_active_discussion_and_message_replay_checks_intent(
    client, session, refinement, status
):
    """A pending correction cannot disappear from a prepared packet."""
    base, _, body = refinement
    turn, accepted = await discuss(
        client, session, base, body, "Keep the examples", "", complete=False
    )
    turn.status = status
    await session.commit()
    response = await client.post(
        base, headers=as_user(ADMIN), json={**body, "request_id": str(uuid4())}
    )
    assert response.status_code == 409, response.text
    assert "discussion" in response.json()["detail"]
    replay = await client.post(
        base.removesuffix("/refinements") + "/messages",
        headers=as_user(ADMIN),
        json={
            "request_id": accepted["request_id"],
            "message": "Keep the examples",
            "intent": "question",
            "context_revision": body["expected_context_revision"],
        },
    )
    assert replay.status_code == 409, replay.text


async def test_discussion_limits_are_explicit_and_keep_the_latest_correction(
    client, session, api_app, bundle_storage, refinement
):
    """Excerpts report omitted turns and bytes and retain the latest correction."""
    base, record, body = refinement
    stored = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, stored.session_id)
    started = datetime.now(UTC)
    for index in range(26):
        session.add(
            TaskQaTurn(
                session_id=conversation.session_id,
                request_id=uuid4(),
                message=f"Human correction {index}",
                answer="Large assistant discussion " + "é" * 20000,
                context=conversation.context,
                context_revision=conversation.context_revision,
                status="completed",
                created_at=started + timedelta(seconds=index),
            )
        )
    await session.commit()
    prepared = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, prepared)
    assert len(prepared["discussion"]["turn_ids"]) == 24
    assert prepared["discussion"]["omitted_turns"] == 2
    assert prepared["discussion"]["omitted_bytes"] > 0
    discussion = [
        source for source in packet.sources if source.id.startswith("discussion:")
    ]
    assert sum(len(source.text.encode()) for source in discussion) <= 128 * 1024
    assert any(source.text == "Human correction 25" for source in discussion)
    assert any(source.omitted_bytes > 0 for source in discussion)
    coverage = next(
        source for source in packet.sources if source.id == "discussion-coverage"
    )
    assert json.loads(coverage.text) == prepared["discussion"]


async def test_long_assistant_answers_preserve_older_human_corrections(
    client, session, api_app, bundle_storage, refinement
):
    """Assistant excerpts consume only the budget left after selected human input."""
    base, record, body = refinement
    stored = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, stored.session_id)
    started = datetime.now(UTC)
    turns = []
    for index in range(12):
        turn = TaskQaTurn(
            session_id=conversation.session_id,
            request_id=uuid4(),
            message=f"Correction {index}: preserve the original examples.",
            answer=f"Assistant suggestion {index}: " + "é" * 20000,
            context={**conversation.context, "intent": "refine"},
            context_revision=conversation.context_revision,
            status="completed",
            created_at=started + timedelta(seconds=index),
        )
        session.add(turn)
        turns.append(turn)
    await session.commit()

    prepared = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, prepared)
    dialogue = [
        source for source in packet.sources if source.id.startswith("discussion:")
    ]
    assert [
        source.text for source in dialogue if source.kind == "human_requirement"
    ] == [turn.message for turn in turns]
    assert prepared["discussion"]["turn_ids"] == [str(turn.turn_id) for turn in turns]
    assert prepared["discussion"]["omitted_turns"] == 0
    positions = {
        f"discussion:{turn.turn_id}:{role}": (index, role == "assistant")
        for index, turn in enumerate(turns)
        for role in ("user", "assistant")
    }
    assert [positions[source.id] for source in dialogue] == sorted(
        positions[source.id] for source in dialogue
    )
    assert all(
        len(source.text.encode()) <= 16 * 1024
        for source in dialogue
        if source.kind == "assistant_discussion"
    )
    assert any(
        not any(
            source.id == f"discussion:{turn.turn_id}:assistant" for source in dialogue
        )
        for turn in turns
    )
    retained_bytes = sum(len(source.text.encode()) for source in dialogue)
    assert retained_bytes <= 128 * 1024
    original_bytes = sum(
        len(turn.message.encode()) + len(turn.answer.encode()) for turn in turns
    )
    originals = {
        f"discussion:{turn.turn_id}:{role}": text
        for turn in turns
        for role, text in (("user", turn.message), ("assistant", turn.answer))
    }
    assert all(
        source.digest == "sha256:" + sha256(originals[source.id].encode()).hexdigest()
        for source in dialogue
    )
    assert any(
        source.omitted_bytes > 0
        and source.digest != "sha256:" + sha256(source.text.encode()).hexdigest()
        for source in dialogue
    )
    assert all(
        source.omitted_bytes
        == len(originals[source.id].encode()) - len(source.text.encode())
        for source in dialogue
    )
    assert prepared["discussion"]["omitted_bytes"] == original_bytes - retained_bytes
    coverage = next(
        source for source in packet.sources if source.id == "discussion-coverage"
    )
    assert json.loads(coverage.text) == prepared["discussion"]


async def test_oversized_utf8_human_discussion_preserves_its_tail(
    client, session, api_app, bundle_storage, refinement
):
    """A maximum-length human message keeps its final correction within the byte cap."""
    base, _, body = refinement
    correction = "Final correction: keep the original behavior."
    answer = "Acknowledged."
    message = "🧭" * (64000 - len(correction)) + correction
    assert len(message) == 64000
    turn, _ = await discuss(
        client,
        session,
        base,
        body,
        message,
        answer,
    )

    prepared = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, prepared)
    human = next(
        source
        for source in packet.sources
        if source.id == f"discussion:{turn.turn_id}:user"
    )
    assistant = next(
        source
        for source in packet.sources
        if source.id == f"discussion:{turn.turn_id}:assistant"
    )
    dialogue = [
        source for source in packet.sources if source.id.startswith("discussion:")
    ]
    message_bytes = len(message.encode("utf-8"))
    excerpt_bytes = len(human.text.encode("utf-8"))
    answer_bytes = len(answer.encode("utf-8"))

    assert human.digest == "sha256:" + sha256(message.encode()).hexdigest()
    assert human.digest != "sha256:" + sha256(human.text.encode()).hexdigest()
    assert assistant.digest == "sha256:" + sha256(answer.encode()).hexdigest()
    assert human.text.endswith(correction)
    assert all(
        source.text.encode("utf-8").decode("utf-8") == source.text
        for source in dialogue
    )
    assert excerpt_bytes <= 128 * 1024
    assert sum(len(source.text.encode("utf-8")) for source in dialogue) <= 128 * 1024
    assert human.omitted_bytes == message_bytes - excerpt_bytes
    assert assistant.omitted_bytes == (
        answer_bytes - len(assistant.text.encode("utf-8"))
    )
    assert prepared["discussion"]["omitted_bytes"] == (
        human.omitted_bytes + assistant.omitted_bytes
    )


@pytest.mark.parametrize(
    "correction",
    [
        "Final correction: keep the original examples.",
        "Final correction: please keep the original examples.",
    ],
)
async def test_human_byte_limit_counts_wholly_omitted_turns(
    client, session, api_app, bundle_storage, refinement, correction
):
    """Coverage counts every selected byte when a human message displaces turns."""
    base, _, body = refinement
    turns = []
    for index in range(3):
        turn, _ = await discuss(
            client,
            session,
            base,
            body,
            f"Earlier correction {index}: keep current validation. 🧭",
            "🧭 Preserve the existing validation checks.",
        )
        turns.append(turn)
    message = "🧭" * (64000 - len(correction)) + correction
    newest, _ = await discuss(client, session, base, body, message, "Acknowledged.")
    turns.append(newest)
    started = datetime.now(UTC)
    for index, turn in enumerate(turns):
        turn.created_at = started + timedelta(seconds=index)
    await session.commit()

    prepared = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, prepared)
    dialogue = [
        source for source in packet.sources if source.id.startswith("discussion:")
    ]
    assert {source.id.split(":")[1] for source in dialogue} == {str(newest.turn_id)}
    human = next(source for source in dialogue if source.kind == "human_requirement")
    assert human.text.endswith(correction)
    retained_bytes = sum(len(source.text.encode()) for source in dialogue)
    assert retained_bytes == 128 * 1024
    original_bytes = sum(
        len(turn.message.encode()) + len(turn.answer.encode()) for turn in turns
    )
    assert prepared["discussion"] == {
        "turn_ids": [str(newest.turn_id)],
        "omitted_turns": 3,
        "omitted_bytes": original_bytes - retained_bytes,
    }
    coverage = next(
        source for source in packet.sources if source.id == "discussion-coverage"
    )
    assert json.loads(coverage.text) == prepared["discussion"]


@pytest.mark.parametrize("status", ["failed", "interrupted"])
async def test_terminal_discussion_retains_user_requirement_without_partial_answer(
    client, session, api_app, bundle_storage, refinement, status
):
    """Stopped or failed answers cannot discard the authenticated user correction."""
    base, _, body = refinement
    turn, _ = await discuss(
        client,
        session,
        base,
        body,
        "Correction: preserve the existing examples.",
        "",
        complete=False,
    )
    turn.status, turn.answer = status, "Partial assistant answer must stay incomplete."
    await session.commit()
    prepared = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, prepared)
    user = next(
        source
        for source in packet.sources
        if source.id == f"discussion:{turn.turn_id}:user"
    )
    assert user.text == turn.message
    assert user.kind == "human_requirement"
    assert not any(
        source.id == f"discussion:{turn.turn_id}:assistant" for source in packet.sources
    )
    assert prepared["discussion"] == {
        "turn_ids": [str(turn.turn_id)],
        "omitted_turns": 0,
        "omitted_bytes": 0,
    }


@pytest.mark.parametrize("oldest_status", ["completed", "failed", "interrupted"])
async def test_discussion_coverage_counts_bytes_beyond_the_turn_cap(
    client, session, api_app, bundle_storage, refinement, oldest_status
):
    """Coverage includes UTF-8 bytes of eligible messages outside the 24-turn window."""
    base, record, body = refinement
    stored = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, stored.session_id)
    started = datetime.now(UTC)
    for index in range(25):
        session.add(
            TaskQaTurn(
                session_id=conversation.session_id,
                request_id=uuid4(),
                message=f"Human correction {index}: 🧭",
                answer=f"Assistant answer {index}: é",
                context=conversation.context,
                context_revision=conversation.context_revision,
                status=oldest_status if index == 0 else "completed",
                created_at=started + timedelta(seconds=index),
            )
        )
    await session.commit()
    prepared = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, prepared)
    expected_bytes = len("Human correction 0: 🧭".encode())
    if oldest_status == "completed":
        expected_bytes += len("Assistant answer 0: é".encode())
    assert prepared["discussion"]["omitted_turns"] == 1
    assert prepared["discussion"]["omitted_bytes"] == expected_bytes
    coverage = next(
        source for source in packet.sources if source.id == "discussion-coverage"
    )
    assert json.loads(coverage.text) == prepared["discussion"]


async def scoped_discussion_candidate(client, session, refinement):
    """Prepare a packet with an older answer after switching to a healthy job scope."""
    from analyses_api_support import _job

    from ge_api.db.tables import JobSubmission
    from ge_api.task_qa_schemas import QaContext

    base, record, body = refinement
    original = await session.get(SkillRefinement, UUID(record["refinement_id"]))
    conversation = await session.get(TaskQaSession, original.session_id)
    old_job = await session.get(JobSubmission, UUID(original.context["job_ids"][0]))
    turn, _ = await discuss(
        client,
        session,
        base,
        body,
        "Keep the earlier source evidence.",
        "Restricted answer derived from the earlier source.",
    )
    healthy = await _job(session, ADMIN)
    healthy.task_id = UUID(original.context["task_ids"][0])
    await session.commit()
    context = {
        key: value
        for key, value in conversation.context.items()
        if key in QaContext.model_fields
    }
    changed = await client.put(
        base.removesuffix("/refinements") + "/context",
        headers=as_user(ADMIN),
        json={
            "expected_revision": conversation.context_revision,
            "context": {**context, "job_ids": [str(healthy.job_id)]},
        },
    )
    assert changed.status_code == 200, changed.text
    body = {**body, "expected_context_revision": changed.json()["context_revision"]}
    prepared = await prepare(client, base, body)
    row = await session.get(
        SkillRefinement, UUID(prepared["refinement_id"]), populate_existing=True
    )
    return base, row, turn, old_job


@pytest.mark.parametrize("legacy", [False, True])
async def test_frozen_discussion_answer_reauthorizes_its_original_source_context(
    client, session, api_app, bundle_storage, refinement, legacy
):
    """Refuse reading or restaging derived answers after their source is revoked."""
    from fastapi import HTTPException

    base, row, turn, old_job = await scoped_discussion_candidate(
        client, session, refinement
    )
    packet = await packet_for(
        session, api_app, bundle_storage, {"refinement_id": str(row.refinement_id)}
    )
    assert any(
        source.id == f"discussion:{turn.turn_id}:assistant" for source in packet.sources
    )
    if legacy:
        discussion = dict(row.context["refinement_discussion"])
        discussion.pop("answer_contexts", None)
        row.context = {**row.context, "refinement_discussion": discussion}
    else:
        # A retained packet must not follow later mutation of its source turn's scope.
        conversation = await session.get(TaskQaSession, row.session_id)
        turn.context = conversation.context
    old_job.task_id = None
    await session.commit()
    history = await client.get(base, headers=as_user(ADMIN))
    assert history.status_code == 200, history.text
    hidden = next(
        item
        for item in history.json()
        if item["refinement_id"] == str(row.refinement_id)
    )
    assert hidden.get("evidence_unavailable") is True
    assert hidden["candidate"] == {} and hidden["target"] == {}
    excerpt = await client.get(
        base + f"/{row.refinement_id}/evidence",
        headers=as_user(ADMIN),
        params={"source_id": f"discussion:{turn.turn_id}:assistant"},
    )
    assert excerpt.status_code == 404, excerpt.text
    with pytest.raises(HTTPException) as error:
        await packet_for(
            session, api_app, bundle_storage, {"refinement_id": str(row.refinement_id)}
        )
    assert error.value.status_code == 404


@pytest.mark.parametrize("source_turn", ["missing", "foreign"])
async def test_legacy_discussion_answer_refuses_missing_or_foreign_turn_context(
    client, session, refinement, source_turn
):
    """Refuse legacy answer scopes from absent or foreign conversation turns."""
    base, row, _, _ = await scoped_discussion_candidate(client, session, refinement)
    turn_id = uuid4()
    if source_turn == "foreign":
        response = await client.post(
            "/task-qa/sessions", headers=as_user(ADMIN), json={"context": {}}
        )
        assert response.status_code == 201, response.text
        other = await session.get(TaskQaSession, UUID(response.json()["session_id"]))
        session.add(
            TaskQaTurn(
                turn_id=turn_id,
                session_id=other.session_id,
                request_id=uuid4(),
                message="Other conversation",
                answer="Foreign answer",
                context={},
                context_revision=1,
                status="completed",
            )
        )
    discussion = dict(row.context["refinement_discussion"])
    discussion.pop("answer_contexts", None)
    discussion["sources"] = [
        {**source, "id": f"discussion:{turn_id}:assistant"}
        if source["kind"] == "assistant_discussion"
        else source
        for source in discussion["sources"]
    ]
    row.context = {**row.context, "refinement_discussion": discussion}
    await session.commit()
    response = await client.get(base, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    hidden = next(
        item
        for item in response.json()
        if item["refinement_id"] == str(row.refinement_id)
    )
    assert hidden.get("evidence_unavailable") is True
    assert hidden["candidate"] == {} and hidden["target"] == {}


async def test_discussion_intent_labels_requirements_without_dropping_questions(
    client, session, api_app, bundle_storage, refinement
):
    """Saved intent labels requirements while preserving discussion bytes."""
    base, _, body = refinement
    turns = []
    for intent, message, answer in [
        ("question", "Could simpler rules help? 🧭", "That is one possible approach."),
        (
            "refine",
            "Keep the examples and clarify validation. é",
            "I will preserve them.",
        ),
        (
            "question",
            "What does the current check prove?",
            "It checks the recorded output.",
        ),
    ]:
        turn, _ = await discuss(
            client, session, base, body, message, answer, intent=intent
        )
        turn.created_at = datetime(2026, 1, 2, tzinfo=UTC) + timedelta(
            seconds=len(turns)
        )
        turns.append(turn)
    await session.commit()
    record = await prepare(client, base, body)
    packet = await packet_for(session, api_app, bundle_storage, record)
    sources = [
        source for source in packet.sources if source.id.startswith("discussion:")
    ]
    originals = [text for turn in turns for text in (turn.message, turn.answer)]
    assert [source.id for source in sources] == [
        f"discussion:{turn.turn_id}:{role}"
        for turn in turns
        for role in ("user", "assistant")
    ]
    assert [source.kind for source in sources] == [
        "user_discussion",
        "assistant_discussion",
        "human_requirement",
        "assistant_discussion",
        "user_discussion",
        "assistant_discussion",
    ]
    assert [source.text for source in sources] == originals
    assert [source.digest for source in sources] == [
        "sha256:" + sha256(text.encode()).hexdigest() for text in originals
    ]
    assert sum(len(source.text.encode()) for source in sources) == sum(
        len(text.encode()) for text in originals
    )
    assert record["discussion"] == {
        "turn_ids": [str(turn.turn_id) for turn in turns],
        "omitted_turns": 0,
        "omitted_bytes": 0,
    }
