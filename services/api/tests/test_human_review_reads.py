"""Read a reviewer's presentation, documents and export, with scripted answers."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupTask
from ge_api.db.tables.harbor import TrialReward
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.human_review_schemas import HumanReviewRead
from ge_api.services import human_review_reads as reads
from ge_api.services.human_review_access import (
    PRESENTATION_POLICY,
    HumanReviewConflict,
    HumanReviewNotFound,
    _InventoryRow,
    _Scope,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

REVIEWER = Principal(user_id="reviewer-1", role=Role.CONTRIBUTOR)
GROUP_ID, TASK_ID = uuid4(), uuid4()
COLLECTION_ID = uuid4()
PRESENTATION_ID = uuid4()
VERSION_ONE, VERSION_TWO = uuid4(), uuid4()
FAMILY = ("org", "task")
SCOPE = _Scope(
    benchmark_id=None, owner_id=REVIEWER.user_id, deployment="local", key="owner:x"
)
FIXED_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


class _Result:
    """The rows one scripted query returns, read the way the function reads them."""

    def __init__(self, rows):
        self._rows = list(rows)

    def first(self):
        """Return the first row, or None when the query matched nothing."""
        return self._rows[0] if self._rows else None


class _Session:
    """Answer each call in the order the function makes it, and keep nothing else."""

    def __init__(self, *, executes=(), scalar=(), scalars=(), get=None):
        self._executes = list(executes)
        self._scalar = list(scalar)
        self._scalars = list(scalars)
        self._get = get

    async def execute(self, _statement):
        """Answer the next scripted query."""
        return _Result(self._executes.pop(0))

    async def scalar(self, _statement):
        """Answer the next scripted single-row lookup."""
        return self._scalar.pop(0)

    async def scalars(self, _statement):
        """Answer the next scripted list lookup."""
        return self._scalars.pop(0)

    async def get(self, _model, _key):
        """Answer a primary-key lookup with the one row the test gave."""
        return self._get


def _session(**answers: Any) -> Any:
    """Build a scripted session; typed Any, as it stands in for AsyncSession."""
    return _Session(**answers)


def _returning(value):
    """Build a stub that answers every call to a helper with *value*."""

    async def stub(*_args, **_kwargs):
        return value

    return stub


def _collection(state="ready", coverage=(), round_number=1):
    """Build a real round row with the columns the read and export branches use."""
    return HumanReviewCollection(
        collection_id=COLLECTION_ID,
        state=state,
        round_number=round_number,
        intended_count=3,
        coverage=list(coverage),
        task_org="org",
        task_name="task",
        renderer_policy_version="ge-blind-html-v1",
        task_digest="task-digest",
        contract_snapshot={},
        contract_digest="contract-digest",
        membership_digest="membership-digest",
    )


def _sample(**overrides):
    """Build a real frozen sample of one run, overridable per test."""
    fields = dict(
        sample_id=uuid4(),
        collection_id=COLLECTION_ID,
        slot_id=uuid4(),
        trial_id=uuid4(),
        job_id=uuid4(),
        attempt_number=1,
        configuration={"model": "m"},
        configuration_digest="config-digest",
        evidence={},
    )
    fields.update(overrides)
    return HumanReviewSample(**fields)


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


def _decision(revision=1, outcome="favorite"):
    """Build a real saved decision on the reviewer's presentation."""
    return HumanReviewDecision(
        presentation_id=PRESENTATION_ID,
        revision=revision,
        outcome=outcome,
        selected_candidate_ids=[],
        notes="",
        shown_task_ids=[VERSION_ONE],
        idempotency_key="key-1",
        request_digest="digest",
        created_at=FIXED_NOW,
    )


def _candidate(sample, label="A"):
    """Build a real candidate that points at one sample of the round."""
    return HumanReviewCandidate(
        candidate_id=uuid4(),
        presentation_id=PRESENTATION_ID,
        collection_id=COLLECTION_ID,
        sample_id=sample.sample_id,
        ordinal=0,
        label=label,
    )


def _job_row(status):
    """Build an inventory row with its group, task and job set and the rest empty."""
    fields: dict[str, Any] = dict(
        group=RunGroup(group_id=GROUP_ID, target_count=2),
        task=RunGroupTask(group_id=GROUP_ID, task_id=TASK_ID),
        slot=None,
        current_execution=None,
        execution=None,
        job=JobSubmission(status=status),
        target=None,
        version=None,
    )
    return _InventoryRow(**fields)


def _visible(world):
    """List every trial of the round as visible to the reviewer."""
    return [sample.trial_id for sample in world.samples]


@pytest.fixture
def world(monkeypatch):
    """Stub the helpers that name the group, scope and versions, with two samples."""
    samples = [_sample(), _sample()]
    versions = {
        samples[0].sample_id: (VERSION_ONE, 1),
        samples[1].sample_id: (VERSION_TWO, 2),
    }

    async def authorize(*_args, **_kwargs):
        return RunGroup(group_id=GROUP_ID, target_count=2), True

    async def samples_of(*_args, **_kwargs):
        return list(samples)

    async def sample_versions_of(*_args, **_kwargs):
        return dict(versions)

    monkeypatch.setattr(reads, "_authorize", authorize)
    monkeypatch.setattr(reads, "_scope", _returning(SCOPE))
    monkeypatch.setattr(reads, "_task_family", _returning(FAMILY))
    monkeypatch.setattr(reads, "_collection", _returning(_collection()))
    monkeypatch.setattr(reads, "_samples", samples_of)
    monkeypatch.setattr(reads, "sample_versions", sample_versions_of)
    return SimpleNamespace(samples=samples)


async def test_round_less_launch_without_a_contract_reads_as_unsupported(
    monkeypatch, world
):
    """A launch with no captured review contract reads as unsupported."""

    async def no_contract(*_args, **_kwargs):
        raise HumanReviewConflict("this launch has no captured human-review contract")

    monkeypatch.setattr(reads, "_collection", _returning(None))
    monkeypatch.setattr(reads, "_inventory", no_contract)
    result = await reads.read_human_review(_session(), REVIEWER, GROUP_ID, TASK_ID)
    assert (result.state, result.intended_count, result.can_review) == (
        "unsupported",
        0,
        True,
    )


@pytest.mark.parametrize(
    ("statuses", "state"),
    [
        ([RunStatus.SUCCEEDED, RunStatus.SUCCEEDED], "awaiting_preparation"),
        ([RunStatus.SUCCEEDED, RunStatus.RUNNING], "collecting_runs"),
    ],
)
async def test_round_less_launch_still_collecting_names_its_waiting_state(
    monkeypatch, world, statuses, state
):
    """Before any round exists, the read names the state its runs have reached."""
    rows = [_job_row(status) for status in statuses]

    async def inventory(*_args, **_kwargs):
        return None, None, rows, None

    monkeypatch.setattr(reads, "_collection", _returning(None))
    monkeypatch.setattr(reads, "_inventory", inventory)
    result = await reads.read_human_review(_session(), REVIEWER, GROUP_ID, TASK_ID)
    assert (result.state, result.intended_count) == (state, 2)


@pytest.mark.parametrize(("state", "eligible"), [("ready", 2), ("collecting", 1)])
async def test_eligible_count_is_every_sample_once_ready_and_coverage_before(
    monkeypatch, world, state, eligible
):
    """Ready counts every sample; a collecting round counts eligible coverage."""
    coverage = [
        {"state": "eligible", "reason": None},
        {"state": "unavailable", "reason": "missing_artifacts"},
    ]
    monkeypatch.setattr(
        reads, "_collection", _returning(_collection(state=state, coverage=coverage))
    )
    session = _session(scalars=[_visible(world), []], scalar=[None])
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert result.eligible_count == eligible


async def test_unavailable_count_leaves_out_only_the_waiting_reasons(
    monkeypatch, world
):
    """A failed run counts as unavailable; one awaiting artifacts does not."""
    coverage = [
        {"state": "unavailable", "reason": "runner_crashed"},
        {"state": "unavailable", "reason": "missing_artifacts"},
    ]
    monkeypatch.setattr(
        reads, "_collection", _returning(_collection(coverage=coverage))
    )
    session = _session(scalars=[_visible(world)], scalar=[None])
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert result.unavailable_count == 1
    assert {"state": "unavailable", "reason": "runner_crashed", "count": 1} in (
        result.coverage
    )


async def test_candidates_show_no_identity_before_the_first_decision(world):
    """Before a decision a candidate shows its label, version and notices only."""
    world.samples[0].evidence = {"notices": ["scrubbed"]}
    session = _session(
        scalars=[_visible(world), [_candidate(world.samples[0])]],
        scalar=[_presentation(revision=0)],
    )
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    [shown] = result.candidates
    assert (shown.label, shown.task_id, shown.version, shown.notices) == (
        "A",
        VERSION_ONE,
        1,
        ["scrubbed"],
    )
    assert (result.revealed, shown.identity) == (False, None)


async def test_revealed_candidates_carry_identity_with_raw_hashes_withheld(world):
    """After a decision a candidate carries its run, minus boundary and raw hashes."""
    sample = world.samples[0]
    sample.evidence = {
        "notices": [],
        "runner": "docker",
        "boundary_evidence": {"secret": "value"},
        "files": {
            "notes.md": {
                "scrubbed_sha256": "scrubbed",
                "display_sha256": "display",
                "raw_sha256": "raw",
            }
        },
    }
    session = _session(
        scalars=[_visible(world), [_candidate(sample)]],
        scalar=[_presentation(revision=1, revealed_at=FIXED_NOW)],
        get=_decision(),
    )
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    [shown] = result.candidates
    assert result.revealed is True
    assert shown.identity is not None
    assert shown.identity["trial_id"] == str(sample.trial_id)
    assert shown.identity["evidence"] == {
        "notices": [],
        "runner": "docker",
        "files": {
            "notes.md": {"scrubbed_sha256": "scrubbed", "display_sha256": "display"}
        },
    }


@pytest.mark.parametrize(("revision", "outcome"), [(0, None), (1, "favorite")])
async def test_decision_is_read_only_once_a_revision_is_saved(world, revision, outcome):
    """No saved revision shows no decision; a saved one shows its outcome."""
    session = _session(
        scalars=[_visible(world), []],
        scalar=[_presentation(revision=revision)],
        get=_decision(),
    )
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert (result.decision.outcome if result.decision else None) == outcome


async def test_reader_with_no_presentation_gets_the_round_without_candidates(world):
    """A reviewer who has not opened the round sees its counts and no presentation."""
    session = _session(scalars=[_visible(world)], scalar=[None])
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert (result.presentation_id, result.revision, result.candidates) == (
        None,
        0,
        [],
    )


async def test_reader_who_lost_evidence_access_is_refused(world):
    """A reader who lost access to the round's evidence is refused as not found."""
    session = _session(scalars=[[]], scalar=[None])
    with pytest.raises(HumanReviewNotFound, match="review evidence is unavailable"):
        await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)


async def test_evidence_before_a_decision_is_refused(world):
    """Explanations stay hidden until the reviewer has recorded a decision."""
    sample = world.samples[0]
    sample.prepared_digest, sample.prepared_size = "sha-prepared", 10
    session = _session(
        scalars=[_visible(world)],
        executes=[[(sample, _collection(), _presentation(revealed_at=None))]],
    )
    with pytest.raises(HumanReviewConflict, match="record a decision before"):
        await reads.review_object(
            session, REVIEWER, GROUP_ID, TASK_ID, uuid4(), "evidence"
        )


async def test_evidence_after_a_decision_returns_the_prepared_copy(world):
    """Once revealed, the evidence document is the prepared copy and its size."""
    sample = world.samples[0]
    sample.prepared_digest, sample.prepared_size = "sha-prepared", 10
    session = _session(
        scalars=[_visible(world)],
        executes=[[(sample, _collection(), _presentation(revealed_at=FIXED_NOW))]],
    )
    digest, size = await reads.review_object(
        session, REVIEWER, GROUP_ID, TASK_ID, uuid4(), "evidence"
    )
    assert (digest, size) == ("sha-prepared", 10)


@pytest.mark.parametrize(
    ("document", "digest", "size"),
    [
        ("original", "sha-original", 11),
        ("revised", "sha-revised", 22),
        ("redline", "sha-redline", 33),
    ],
)
async def test_other_documents_open_before_any_decision(world, document, digest, size):
    """Original, revised and redline documents open at once, with their own digest."""
    sample = world.samples[0]
    sample.original_digest, sample.original_size = "sha-original", 11
    sample.revised_digest, sample.revised_size = "sha-revised", 22
    sample.redline_digest, sample.redline_size = "sha-redline", 33
    session = _session(
        scalars=[_visible(world)],
        executes=[[(sample, _collection(), _presentation(revealed_at=None))]],
    )
    assert await reads.review_object(
        session, REVIEWER, GROUP_ID, TASK_ID, uuid4(), document
    ) == (digest, size)


async def test_missing_review_document_is_not_found(world):
    """A candidate the caller cannot open has no document to return."""
    session = _session(executes=[[]])
    with pytest.raises(HumanReviewNotFound, match="no review document"):
        await reads.review_object(
            session, REVIEWER, GROUP_ID, TASK_ID, uuid4(), "original"
        )


async def test_export_before_a_decision_is_refused(monkeypatch, world):
    """A round's identities stay hidden until the reviewer records a decision."""

    async def unrevealed(*_args, **_kwargs):
        return HumanReviewRead(
            group_id=GROUP_ID,
            task_id=TASK_ID,
            state="ready",
            intended_count=2,
            eligible_count=2,
            unavailable_count=0,
            collection_id=COLLECTION_ID,
            presentation_id=PRESENTATION_ID,
            revealed=False,
        )

    monkeypatch.setattr(reads, "read_human_review", unrevealed)
    with pytest.raises(HumanReviewConflict, match="record a decision before"):
        await reads.export_human_review(_session(), REVIEWER, GROUP_ID, TASK_ID)


async def test_export_keeps_each_trial_to_its_own_rewards(monkeypatch, world):
    """Each measure lists only its own trial's rewards and selected dimension."""
    first, second = world.samples
    summaries = {first.trial_id: ("accuracy", 0.5)}

    async def revealed(*_args, **_kwargs):
        return HumanReviewRead(
            group_id=GROUP_ID,
            task_id=TASK_ID,
            state="ready",
            intended_count=2,
            eligible_count=2,
            unavailable_count=0,
            collection_id=COLLECTION_ID,
            presentation_id=PRESENTATION_ID,
            revealed=True,
        )

    async def trial_summaries(_session, _trial_ids):
        return summaries

    rewards = [
        TrialReward(
            trial_id=first.trial_id,
            dimension="accuracy",
            value=0.5,
            status="ok",
            error=None,
            attempts=None,
            kind=None,
        ),
        TrialReward(
            trial_id=second.trial_id,
            dimension="cost",
            value=3.0,
            status="ok",
            error=None,
            attempts=None,
            kind=None,
        ),
    ]
    monkeypatch.setattr(reads, "read_human_review", revealed)
    monkeypatch.setattr("ge_api.services.runs.trial_reward_summaries", trial_summaries)
    session = _session(
        get=_collection(),
        scalars=[rewards, [_decision(revision=1, outcome="none")]],
    )
    export = await reads.export_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    first_measure, second_measure = export["machine_measures"]
    assert (first_measure["task_id"], first_measure["version"]) == (
        str(VERSION_ONE),
        1,
    )
    assert [item["dimension"] for item in first_measure["dimensions"]] == ["accuracy"]
    assert (first_measure["selected_dimension"], first_measure["reward"]) == (
        "accuracy",
        0.5,
    )
    assert [item["dimension"] for item in second_measure["dimensions"]] == ["cost"]
    assert (second_measure["selected_dimension"], second_measure["reward"]) == (
        None,
        None,
    )
    assert [item["outcome"] for item in export["revisions"]] == ["none"]


async def test_run_outside_any_group_is_not_found(monkeypatch, world):
    """A run that belongs to no run group has no review to read."""
    monkeypatch.setattr(reads, "graded_runs", _returning({}))
    with pytest.raises(HumanReviewNotFound, match="belongs to no run group"):
        await reads.read_run_human_review(_session(executes=[[]]), REVIEWER, uuid4())
