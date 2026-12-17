"""Open and save a reviewer's personal decision, with the session's answers scripted."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from human_review_session_support import (
    COLLECTION_ID,
    FAMILY,
    FIXED_NOW,
    GROUP_ID,
    PRESENTATION_ID,
    REVIEWER,
    SCOPE,
    TASK_ID,
    VERSION_ONE,
    VERSION_TWO,
    _collection,
    _presentation,
    _returning,
    _sample,
    _session,
    _visible,
    unread_answers,
)

from ge_api.db.tables import RunGroup
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewDecision,
    HumanReviewPresentation,
)
from ge_api.human_review_schemas import HumanReviewSave
from ge_api.services import human_review_decisions as decisions
from ge_api.services.human_review_access import (
    PRESENTATION_POLICY,
    HumanReviewConflict,
    HumanReviewNotFound,
    _authorize,
)

OLDER_COLLECTION_ID = uuid4()
CANDIDATE_A, CANDIDATE_B = uuid4(), uuid4()
EARLIER = datetime(2026, 11, 1, tzinfo=UTC)


class _ReverseShuffle:
    """A deterministic stand-in for the system RNG, whose shuffle reverses the order."""

    def shuffle(self, items):
        """Reverse *items* in place, the one order the test can predict."""
        items.reverse()


class _FrozenDatetime:
    """Stand in for the datetime class with one instant, so revealed_at is known."""

    @staticmethod
    def now(tz=None):
        """Return the fixed instant whatever zone is asked for."""
        return FIXED_NOW


def _body(**overrides):
    """Build a real save request for a favorite of candidate A, with overrides."""
    fields: dict[str, Any] = dict(
        presentation_id=PRESENTATION_ID,
        expected_revision=0,
        idempotency_key="key-1",
        outcome="favorite",
        selected_candidate_ids=[CANDIDATE_A],
    )
    fields.update(overrides)
    return HumanReviewSave(**fields)


def _candidate_rows(samples):
    """Pair two candidates with the first two samples, as the query returns."""
    return [(CANDIDATE_A, samples[0]), (CANDIDATE_B, samples[1])]


@pytest.fixture(autouse=True)
def every_scripted_answer_is_read():
    """Fail a test that scripts an answer its code never asks for."""
    yield
    unread = unread_answers()
    assert not unread, f"{len(unread)} scripted answer(s) never read"


@pytest.fixture
def world(monkeypatch):
    """Stub the helpers that name the group, scope and versions, with 3 samples."""
    samples = [_sample() for _ in range(3)]
    versions = {
        samples[0].sample_id: (VERSION_ONE, 1),
        samples[1].sample_id: (VERSION_TWO, 2),
        samples[2].sample_id: (VERSION_ONE, 1),
    }
    calls = []

    async def authorize(*_args, **_kwargs):
        """Admit the caller with no group to name."""
        return None, True

    async def samples_of(*_args, **_kwargs):
        """Return the round's samples, as the reviewer can see them."""
        return list(samples)

    async def sample_versions_of(*_args, **_kwargs):
        """Return each sample's task and version."""
        return dict(versions)

    async def lock(_session, scope, family, principal):
        """Record one scope lock, taken before the round is read, whose Edit recheck
        is for the caller."""
        assert (scope, family, principal) == (SCOPE, FAMILY, REVIEWER)
        calls.append("lock")

    async def touch(*_args, **_kwargs):
        """Record one review-event touch, made after a write."""
        calls.append("touch")

    monkeypatch.setattr(decisions, "_authorize", authorize)
    monkeypatch.setattr(decisions, "_scope", _returning(SCOPE))
    monkeypatch.setattr(decisions, "_task_family", _returning(FAMILY))
    monkeypatch.setattr(decisions, "_lock_scope", lock)
    monkeypatch.setattr(decisions, "_touch_review_events", touch)
    monkeypatch.setattr(decisions, "_collection", _returning(_collection()))
    monkeypatch.setattr(decisions, "_samples", samples_of)
    monkeypatch.setattr(decisions, "sample_versions", sample_versions_of)
    read = object()
    monkeypatch.setattr(decisions, "read_human_review", _returning(read))
    monkeypatch.setattr(decisions, "datetime", _FrozenDatetime)
    return SimpleNamespace(samples=samples, calls=calls, read=read)


@pytest.mark.parametrize(
    "state",
    ["collecting_runs", "waiting_for_artifacts", "insufficient_eligible_outputs"],
)
async def test_open_refuses_while_the_round_is_still_preparing(
    monkeypatch, world, state
):
    """A round that is not ready refuses the reviewer and writes no presentation."""
    monkeypatch.setattr(decisions, "_collection", _returning(_collection(state=state)))
    session = _session()
    with pytest.raises(HumanReviewConflict, match="still being prepared"):
        await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []
    assert world.calls == ["lock"]


async def test_a_caller_the_benchmark_does_not_admit_is_refused():
    """The real access check refuses a caller the benchmark does not admit."""
    group = RunGroup(
        group_id=GROUP_ID,
        target_count=2,
        custom_benchmark_id=uuid4(),
        submitted_by="someone-else",
    )
    session = _session(get=group, executes=[[]])
    with pytest.raises(HumanReviewNotFound, match="no human review benchmark"):
        await _authorize(session, REVIEWER, GROUP_ID, TASK_ID, write=True)


async def test_open_refuses_when_no_round_exists_yet(monkeypatch, world):
    """With no round in scope, the reviewer is told the comparison is being prepared."""
    monkeypatch.setattr(decisions, "_collection", _returning(None))
    session = _session()
    with pytest.raises(HumanReviewConflict, match="still being prepared"):
        await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []
    assert world.calls == ["lock"]


async def test_open_refuses_a_reviewer_who_lost_access_to_any_evidence(world):
    """One sample whose trial the caller cannot see stops the open before any write."""
    session = _session(scalars=[[]])
    with pytest.raises(HumanReviewNotFound, match="review evidence is unavailable"):
        await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []


async def test_first_open_labels_one_candidate_per_sample_in_shuffled_order(
    monkeypatch, world
):
    """The first open shuffles the round once, then labels candidates A, B and C."""
    monkeypatch.setattr(
        decisions, "secrets", SimpleNamespace(SystemRandom=_ReverseShuffle)
    )
    session = _session(scalars=[_visible(world)], scalar=[None])
    result = await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    candidates = {
        row.label: row for row in session.added if isinstance(row, HumanReviewCandidate)
    }
    first, second, third = world.samples
    assert {
        label: (row.ordinal, row.sample_id) for label, row in candidates.items()
    } == {
        "A": (0, third.sample_id),
        "B": (1, second.sample_id),
        "C": (2, first.sample_id),
    }
    [presentation] = [
        row for row in session.added if isinstance(row, HumanReviewPresentation)
    ]
    assert (presentation.revision, presentation.policy_version) == (
        0,
        PRESENTATION_POLICY,
    )
    assert result is world.read
    assert world.calls == ["lock", "touch"]


async def test_reopening_keeps_the_presentation_and_its_candidates(world):
    """A reviewer who opens again gets the existing presentation and writes no rows."""
    session = _session(scalars=[_visible(world)], scalar=[_presentation(revision=2)])
    await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []
    assert world.calls == ["lock"]


async def test_favorite_records_revision_one_and_stamps_the_first_reveal(world):
    """A first favorite writes revision 1, its notes and idempotency key, and
    stamps revealed_at."""
    presentation = _presentation()
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[presentation],
    )
    result = await decisions.save_human_review(
        session, REVIEWER, GROUP_ID, TASK_ID, _body(notes="Clearer steps.")
    )
    [decision] = [row for row in session.added if isinstance(row, HumanReviewDecision)]
    assert (decision.revision, decision.outcome, decision.selected_candidate_ids) == (
        1,
        "favorite",
        [CANDIDATE_A],
    )
    assert (decision.notes, decision.idempotency_key) == ("Clearer steps.", "key-1")
    assert decision.shown_task_ids == sorted({VERSION_ONE, VERSION_TWO})
    assert (presentation.revision, presentation.revealed_at) == (1, FIXED_NOW)
    assert result is world.read
    assert world.calls == ["lock", "touch"]


async def test_an_explicit_shown_subset_is_recorded_as_shown(world):
    """A reviewer shown one version records that version, not the whole round."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[_presentation()],
    )
    await decisions.save_human_review(
        session,
        REVIEWER,
        GROUP_ID,
        TASK_ID,
        _body(shown_task_ids=[VERSION_ONE]),
    )
    [decision] = [row for row in session.added if isinstance(row, HumanReviewDecision)]
    assert decision.shown_task_ids == [VERSION_ONE]


async def test_a_decision_with_no_selection_is_recorded_as_given(world):
    """A 'none' decision with no selection is stored as the reviewer gave it."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[_presentation()],
    )
    await decisions.save_human_review(
        session,
        REVIEWER,
        GROUP_ID,
        TASK_ID,
        _body(outcome="none", selected_candidate_ids=[]),
    )
    [decision] = [row for row in session.added if isinstance(row, HumanReviewDecision)]
    assert (decision.outcome, decision.selected_candidate_ids) == ("none", [])


async def test_a_later_decision_keeps_the_first_reveal_time(world):
    """A second decision advances the revision and keeps the first reveal time."""
    presentation = _presentation(revision=1, revealed_at=EARLIER)
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[presentation],
    )
    await decisions.save_human_review(
        session,
        REVIEWER,
        GROUP_ID,
        TASK_ID,
        _body(expected_revision=1, idempotency_key="key-2"),
    )
    [decision] = [row for row in session.added if isinstance(row, HumanReviewDecision)]
    assert decision.revision == 2
    assert (presentation.revision, presentation.revealed_at) == (2, EARLIER)


async def test_stale_expected_revision_is_refused(world):
    """A save built on an older revision is refused and writes nothing."""
    session = _session(
        executes=[[]],
        scalars=[_visible(world)],
        scalar=[_presentation(revision=2)],
    )
    with pytest.raises(HumanReviewConflict, match="review revision changed"):
        await decisions.save_human_review(
            session, REVIEWER, GROUP_ID, TASK_ID, _body(expected_revision=1)
        )
    assert session.added == []
    assert world.calls == ["lock"]


async def test_a_save_for_another_presentation_is_refused(world):
    """A save that names a different presentation is refused and writes nothing."""
    session = _session(
        executes=[[]],
        scalars=[_visible(world)],
        scalar=[_presentation()],
    )
    with pytest.raises(HumanReviewConflict, match="display presentation changed"):
        await decisions.save_human_review(
            session,
            REVIEWER,
            GROUP_ID,
            TASK_ID,
            _body(presentation_id=uuid4()),
        )
    assert session.added == []


async def test_saving_without_an_open_presentation_is_refused(world):
    """A save before the reviewer has opened the comparison is refused."""
    session = _session(
        executes=[[]],
        scalars=[_visible(world)],
        scalar=[None],
    )
    with pytest.raises(HumanReviewConflict, match="open your comparison"):
        await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    assert session.added == []
    assert world.calls == ["lock"]


async def test_saving_before_any_round_exists_is_refused(monkeypatch, world):
    """A save with no round for the task in scope is refused as having no comparison."""
    monkeypatch.setattr(decisions, "_collection", _returning(None))
    session = _session(executes=[[]])
    with pytest.raises(HumanReviewConflict, match="no prepared comparison"):
        await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    assert session.added == []


async def test_selecting_a_candidate_outside_the_presentation_is_refused(world):
    """A selected candidate that is not on this presentation is refused."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[_presentation()],
    )
    with pytest.raises(HumanReviewConflict, match="outside this presentation"):
        await decisions.save_human_review(
            session,
            REVIEWER,
            GROUP_ID,
            TASK_ID,
            _body(selected_candidate_ids=[uuid4()]),
        )
    assert session.added == []


async def test_shown_version_outside_the_comparison_is_refused(world):
    """A shown version that is not part of the round is refused as outside it."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[_presentation()],
    )
    with pytest.raises(HumanReviewConflict, match="outside this comparison"):
        await decisions.save_human_review(
            session,
            REVIEWER,
            GROUP_ID,
            TASK_ID,
            _body(shown_task_ids=[uuid4()]),
        )
    assert session.added == []


async def test_selected_candidate_must_belong_to_a_shown_version(world):
    """A selected candidate whose version the reviewer was not shown is refused."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[_presentation()],
    )
    with pytest.raises(HumanReviewConflict, match="version was not shown"):
        await decisions.save_human_review(
            session,
            REVIEWER,
            GROUP_ID,
            TASK_ID,
            _body(shown_task_ids=[VERSION_TWO]),
        )
    assert session.added == []


async def test_replaying_the_same_request_reads_the_round_it_saved_on(
    monkeypatch, world
):
    """A retry of the same request writes nothing and reads the round it saved on."""
    read_rounds = []

    read_model = object()

    async def read(_session, _principal, _group, _task, collection_id=None):
        """Record the round the replay read, and return the read model."""
        read_rounds.append(collection_id)
        return read_model

    monkeypatch.setattr(decisions, "read_human_review", read)
    # The first save stored this digest; its omitted shown_task_ids must stay out.
    stored = decisions._digest(_body().model_dump(mode="json", exclude_none=True))
    replayed = SimpleNamespace(request_digest=stored, collection_id=OLDER_COLLECTION_ID)
    session = _session(executes=[[replayed]])
    result = await decisions.save_human_review(
        session, REVIEWER, GROUP_ID, TASK_ID, _body()
    )
    assert session.added == []
    assert read_rounds == [OLDER_COLLECTION_ID]
    assert result is read_model


async def test_replaying_a_key_with_a_changed_body_is_refused(world):
    """A reused key with a different body is refused as already used."""
    first = _body(selected_candidate_ids=[CANDIDATE_B])
    # Seeds the stored digest with the production helper, as a saved row holds one.
    # Dropping selected_candidate_ids from that helper matches the digests, so no
    # conflict is raised and the raises assertion fails (checked by mutation).
    stored = decisions._digest(first.model_dump(mode="json", exclude_none=True))
    replayed = SimpleNamespace(request_digest=stored, collection_id=COLLECTION_ID)
    session = _session(executes=[[replayed]])
    with pytest.raises(HumanReviewConflict, match="already used for a different"):
        await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    assert session.added == []
