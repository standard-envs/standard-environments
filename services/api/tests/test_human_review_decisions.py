"""Open and save a reviewer's personal decision, with the session's answers scripted."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.human_review_schemas import HumanReviewSave
from ge_api.services import human_review_decisions as decisions
from ge_api.services.human_review_access import (
    PRESENTATION_POLICY,
    HumanReviewConflict,
    HumanReviewNotFound,
    _Scope,
)
from ge_core.ports.identity import Principal, Role

REVIEWER = Principal(user_id="reviewer-1", role=Role.CONTRIBUTOR)
GROUP_ID, TASK_ID = uuid4(), uuid4()
COLLECTION_ID, OLDER_COLLECTION_ID = uuid4(), uuid4()
PRESENTATION_ID = uuid4()
CANDIDATE_A, CANDIDATE_B = uuid4(), uuid4()
VERSION_ONE, VERSION_TWO = uuid4(), uuid4()
FAMILY = ("org", "task")
SCOPE = _Scope(
    benchmark_id=None, owner_id=REVIEWER.user_id, deployment="local", key="owner:x"
)
FIXED_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
EARLIER = datetime(2026, 11, 1, tzinfo=UTC)


class _Result:
    """The rows one scripted query returns, read the way the function reads them."""

    def __init__(self, rows):
        self._rows = list(rows)

    def first(self):
        """Return the first row, or None when the query matched nothing."""
        return self._rows[0] if self._rows else None

    def tuples(self):
        """Read rows as tuples; the scripted rows already are tuples."""
        return self

    def all(self):
        """Return every scripted row."""
        return list(self._rows)


class _Session:
    """Answer each call in the order the function makes it, and keep what it writes."""

    def __init__(self, *, executes=(), scalar=(), scalars=()):
        self._executes = list(executes)
        self._scalar = list(scalar)
        self._scalars = list(scalars)
        self.added = []

    async def execute(self, _statement):
        """Answer the next scripted query."""
        return _Result(self._executes.pop(0))

    async def scalar(self, _statement):
        """Answer the next scripted single-row lookup."""
        return self._scalar.pop(0)

    async def scalars(self, _statement):
        """Answer the next scripted list lookup."""
        return self._scalars.pop(0)

    def add(self, row):
        """Keep one row the function writes."""
        self.added.append(row)

    def add_all(self, rows):
        """Keep every row the function writes in one call."""
        self.added.extend(rows)

    async def flush(self):
        """Accept a flush; the rows are already kept."""


class _ReverseShuffle:
    """A deterministic stand-in for the system RNG: its shuffle reverses the order."""

    def shuffle(self, items):
        """Reverse *items* in place, the one order the test can predict."""
        items.reverse()


class _FrozenDatetime:
    """Stand in for the datetime class with one instant, so revealed_at is known."""

    @staticmethod
    def now(tz=None):
        """Return the fixed instant whatever zone is asked for."""
        return FIXED_NOW


def _session(**answers: Any) -> Any:
    """Build a scripted session; typed Any, as it stands in for AsyncSession."""
    return _Session(**answers)


def _returning(value):
    """Build a stub that answers every call to a helper with *value*."""

    async def stub(*_args, **_kwargs):
        return value

    return stub


def _collection(state="ready"):
    """Build a real round row in *state*, with the columns these branches read."""
    return HumanReviewCollection(
        collection_id=COLLECTION_ID, state=state, round_number=1
    )


def _sample():
    """Build a real frozen sample of one run."""
    return HumanReviewSample(
        sample_id=uuid4(),
        collection_id=COLLECTION_ID,
        slot_id=uuid4(),
        trial_id=uuid4(),
        job_id=uuid4(),
        attempt_number=1,
        evidence={},
    )


def _presentation(revision=0, revealed_at=None):
    """Build the reviewer's real presentation row on the shared round."""
    return HumanReviewPresentation(
        presentation_id=PRESENTATION_ID,
        collection_id=COLLECTION_ID,
        reviewer_id=REVIEWER.user_id,
        policy_version=PRESENTATION_POLICY,
        revision=revision,
        revealed_at=revealed_at,
    )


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


def _visible(world):
    """List every trial of the round as visible to the reviewer."""
    return [sample.trial_id for sample in world.samples]


@pytest.fixture
def world(monkeypatch):
    """Stub the helpers that name the group, scope and versions, with 3 samples."""
    samples = [_sample() for _ in range(3)]
    versions = {
        samples[0].sample_id: (VERSION_ONE, 1),
        samples[1].sample_id: (VERSION_TWO, 2),
        samples[2].sample_id: (VERSION_ONE, 1),
    }

    async def authorize(*_args, **_kwargs):
        return None, True

    async def samples_of(*_args, **_kwargs):
        return list(samples)

    async def sample_versions_of(*_args, **_kwargs):
        return dict(versions)

    monkeypatch.setattr(decisions, "_authorize", authorize)
    monkeypatch.setattr(decisions, "_scope", _returning(SCOPE))
    monkeypatch.setattr(decisions, "_task_family", _returning(FAMILY))
    monkeypatch.setattr(decisions, "_lock_scope", _returning(None))
    monkeypatch.setattr(decisions, "_touch_review_events", _returning(None))
    monkeypatch.setattr(decisions, "_collection", _returning(_collection()))
    monkeypatch.setattr(decisions, "_samples", samples_of)
    monkeypatch.setattr(decisions, "sample_versions", sample_versions_of)
    monkeypatch.setattr(decisions, "read_human_review", _returning(None))
    monkeypatch.setattr(decisions, "datetime", _FrozenDatetime)
    return SimpleNamespace(samples=samples)


async def test_open_refuses_while_the_round_is_still_preparing(monkeypatch, world):
    """A round that is not ready refuses the reviewer and writes no presentation."""
    monkeypatch.setattr(
        decisions, "_collection", _returning(_collection(state="preparing"))
    )
    session = _session(scalars=[_visible(world)], scalar=[None])
    with pytest.raises(HumanReviewConflict, match="still being prepared"):
        await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []


async def test_open_refuses_when_no_round_exists_yet(monkeypatch, world):
    """With no round in scope, the reviewer is told the comparison is being prepared."""
    monkeypatch.setattr(decisions, "_collection", _returning(None))
    session = _session(scalars=[_visible(world)], scalar=[None])
    with pytest.raises(HumanReviewConflict, match="still being prepared"):
        await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []


async def test_open_refuses_a_reviewer_who_lost_access_to_any_evidence(world):
    """One sample whose trial the caller cannot see stops the open before any write."""
    session = _session(scalars=[[]], scalar=[None])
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
    await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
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


async def test_reopening_keeps_the_presentation_and_its_candidates(world):
    """A reviewer who opens again gets the existing presentation and writes no rows."""
    session = _session(scalars=[_visible(world)], scalar=[_presentation(revision=2)])
    await decisions.open_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert session.added == []


async def test_favorite_records_revision_one_and_stamps_the_first_reveal(world):
    """A first favorite writes revision 1 and stamps revealed_at."""
    presentation = _presentation()
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[presentation],
    )
    await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    [decision] = [row for row in session.added if isinstance(row, HumanReviewDecision)]
    assert (decision.revision, decision.outcome, decision.selected_candidate_ids) == (
        1,
        "favorite",
        [CANDIDATE_A],
    )
    assert decision.shown_task_ids == sorted({VERSION_ONE, VERSION_TWO})
    assert (presentation.revision, presentation.revealed_at) == (1, FIXED_NOW)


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
    assert (presentation.revision, presentation.revealed_at) == (2, EARLIER)


async def test_stale_expected_revision_is_refused(world):
    """A save built on an older revision is refused and writes nothing."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[_presentation(revision=2)],
    )
    with pytest.raises(HumanReviewConflict, match="review revision changed"):
        await decisions.save_human_review(
            session, REVIEWER, GROUP_ID, TASK_ID, _body(expected_revision=1)
        )
    assert session.added == []


async def test_a_save_for_another_presentation_is_refused(world):
    """A save that names a different presentation is refused and writes nothing."""
    session = _session(
        executes=[[], _candidate_rows(world.samples)],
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
        executes=[[], _candidate_rows(world.samples)],
        scalars=[_visible(world)],
        scalar=[None],
    )
    with pytest.raises(HumanReviewConflict, match="open your comparison"):
        await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    assert session.added == []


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

    async def read(_session, _principal, _group, _task, collection_id=None):
        read_rounds.append(collection_id)

    monkeypatch.setattr(decisions, "read_human_review", read)
    # The first save stored this digest; its omitted shown_task_ids must stay out.
    stored = decisions._digest(_body().model_dump(mode="json", exclude_none=True))
    replayed = SimpleNamespace(request_digest=stored, collection_id=OLDER_COLLECTION_ID)
    session = _session(executes=[[replayed]])
    await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    assert session.added == []
    assert read_rounds == [OLDER_COLLECTION_ID]


async def test_replaying_a_key_with_a_changed_body_is_refused(world):
    """A reused key with a different body is refused as already used."""
    first = _body(selected_candidate_ids=[CANDIDATE_B])
    stored = decisions._digest(first.model_dump(mode="json", exclude_none=True))
    replayed = SimpleNamespace(request_digest=stored, collection_id=COLLECTION_ID)
    session = _session(executes=[[replayed]])
    with pytest.raises(HumanReviewConflict, match="already used for a different"):
        await decisions.save_human_review(session, REVIEWER, GROUP_ID, TASK_ID, _body())
    assert session.added == []
