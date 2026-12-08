"""Read a reviewer's presentation, documents and export, with scripted answers."""

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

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
    _candidate,
    _collection,
    _digest_of,
    _presentation,
    _returning,
    _sample,
    _session,
    _visible,
    unread_answers,
)

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.harbor import TrialReward
from ge_api.db.tables.human_reviews import HumanReviewDecision
from ge_api.human_review_schemas import HumanReviewRead
from ge_api.services import human_review_reads as reads
from ge_api.services.human_review_access import (
    HumanReviewConflict,
    HumanReviewNotFound,
    _InventoryRow,
)
from ge_api.services.human_review_access import (
    _authorize as real_authorize,
)
from ge_core.ports.runner import RunStatus


def _decision(revision=1, outcome="favorite"):
    """Build a real saved decision on the reviewer's presentation."""
    return HumanReviewDecision(
        presentation_id=PRESENTATION_ID,
        revision=revision,
        outcome=outcome,
        selected_candidate_ids=[uuid4()] if outcome == "favorite" else [],
        notes="",
        shown_task_ids=[VERSION_ONE],
        idempotency_key="key-1",
        request_digest=_digest_of("request"),
        created_at=FIXED_NOW,
    )


def _group(submitted_by=REVIEWER.user_id, *, group_id=GROUP_ID, retries=0):
    """Build a run group of two models, the reviewer's own unless told otherwise."""
    return RunGroup(
        group_id=group_id,
        submitted_by=submitted_by,
        target_count=2,
        retry_max_retries=retries,
    )


def _slots(*held):
    """Answer which run group holds each coverage entry's slot."""
    return [(UUID(entry["slot_id"]), group) for entry, group in held]


def _entry(state, reason=None):
    """Build the coverage a round stores for one slot."""
    return {"slot_id": str(uuid4()), "state": state, "reason": reason}


def _job_row(status, *, retries=0, group=None):
    """Build an inventory row joined as production joins it: every slot present."""
    slot_id, job_id = uuid4(), uuid4()
    group = group or _group(retries=retries)
    fields: dict[str, Any] = dict(
        group=group,
        task=RunGroupTask(group_id=group.group_id, task_id=TASK_ID),
        slot=RunGroupAttemptSlot(
            slot_id=slot_id,
            group_id=group.group_id,
            task_id=TASK_ID,
            target_ordinal=0,
            sample_ordinal=0,
        ),
        current_execution=RunGroupAttemptCurrentExecution(
            slot_id=slot_id, attempt_number=1, job_id=job_id
        ),
        execution=RunGroupAttemptExecution(
            slot_id=slot_id,
            attempt_number=1,
            group_id=group.group_id,
            task_id=TASK_ID,
            job_id=job_id,
            automatic_retry_decision=None,
        ),
        job=JobSubmission(job_id=job_id, task_id=TASK_ID, status=status),
        target=RunGroupTarget(group_id=group.group_id, ordinal=0, harness="harbor"),
        version=Task(
            task_id=TASK_ID,
            org="org",
            name="task",
            version=1,
            digest=_digest_of("task"),
        ),
    )
    return _InventoryRow(**fields)


@pytest.fixture(autouse=True)
def every_scripted_answer_is_read():
    """Fail a test that scripts an answer its code never asks for."""
    yield
    unread = unread_answers()
    assert not unread, f"{len(unread)} scripted answer(s) never read"


@pytest.fixture
def world(monkeypatch):
    """Stub the helpers that name the group, scope and versions, with two samples."""
    samples = [_sample(), _sample()]
    versions = {
        samples[0].sample_id: (VERSION_ONE, 1),
        samples[1].sample_id: (VERSION_TWO, 2),
    }

    async def authorize(*_args, **_kwargs):
        """Admit the caller to the group, which is writable for them."""
        return RunGroup(group_id=GROUP_ID, target_count=2), True

    async def samples_of(*_args, **_kwargs):
        """Return the round's samples, as the reviewer can see them."""
        return list(samples)

    async def sample_versions_of(*_args, **_kwargs):
        """Return each sample's task and version."""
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
        """Raise the conflict a launch with no captured contract produces."""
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
        ([RunStatus.FAILED, RunStatus.FAILED], "awaiting_preparation"),
        ([RunStatus.CANCELLED, RunStatus.CANCELLED], "awaiting_preparation"),
    ],
)
async def test_round_less_launch_still_collecting_names_its_waiting_state(
    monkeypatch, world, statuses, state
):
    """Before any round exists, the read names the state its runs have reached."""
    rows = [_job_row(status) for status in statuses]

    async def inventory(*_args, **_kwargs):
        """Return the launch's inventory rows and no round or contract."""
        return None, None, rows, None

    monkeypatch.setattr(reads, "_collection", _returning(None))
    monkeypatch.setattr(reads, "_inventory", inventory)
    result = await reads.read_human_review(_session(), REVIEWER, GROUP_ID, TASK_ID)
    assert (result.state, result.intended_count) == (state, 2)


async def test_a_failed_run_with_an_automatic_retry_pending_stays_collecting(
    monkeypatch, world
):
    """A failed run whose automatic retry is still pending is not done yet."""
    rows = [_job_row(RunStatus.FAILED, retries=2) for _ in range(2)]
    monkeypatch.setattr(reads, "_collection", _returning(None))
    monkeypatch.setattr(reads, "_inventory", _returning((None, None, rows, None)))
    result = await reads.read_human_review(_session(), REVIEWER, GROUP_ID, TASK_ID)
    assert (result.state, result.intended_count) == ("collecting_runs", 2)


async def test_before_a_round_only_the_groups_the_reader_can_open_are_counted(
    monkeypatch, world
):
    """A run group closed to the reader adds neither a count nor a finished run."""
    shared, closed = (_group("teammate", group_id=uuid4()) for _ in range(2))
    rows = [
        _job_row(RunStatus.SUCCEEDED),
        _job_row(RunStatus.RUNNING, group=shared),
        _job_row(RunStatus.SUCCEEDED, group=closed),
    ]
    monkeypatch.setattr(reads, "_collection", _returning(None))
    monkeypatch.setattr(reads, "_inventory", _returning((None, None, rows, None)))
    session = _session(scalars=[[shared.group_id]])
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert (result.state, result.intended_count) == ("collecting_runs", 4)


async def test_a_round_counts_only_the_groups_the_reader_can_open(monkeypatch, world):
    """A round's counts leave out the slots of a run group closed to the reader."""
    closed = _group("teammate", group_id=uuid4())
    coverage = [
        _entry("eligible"),
        _entry("eligible"),
        _entry("unavailable", "runner_crashed"),
    ]
    mine, *theirs = coverage
    monkeypatch.setattr(
        reads,
        "_collection",
        _returning(_collection(state="collecting_runs", coverage=coverage)),
    )
    session = _session(
        executes=[_slots((mine, _group()), *((entry, closed) for entry in theirs))],
        scalars=[_visible(world), []],
        scalar=[None],
    )
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert (
        result.intended_count,
        result.eligible_count,
        result.unavailable_count,
    ) == (1, 1, 0)
    assert result.coverage == [{"state": "eligible", "reason": None, "count": 1}]


@pytest.mark.parametrize(
    ("state", "eligible"),
    [
        ("ready", 2),
        ("collecting_runs", 1),
        ("waiting_for_artifacts", 1),
        ("insufficient_eligible_outputs", 1),
    ],
)
async def test_eligible_count_is_every_sample_once_ready_and_coverage_before(
    monkeypatch, world, state, eligible
):
    """Ready counts every sample; an unfinished round counts eligible coverage."""
    coverage = [_entry("eligible"), _entry("unavailable", "missing_artifacts")]
    monkeypatch.setattr(
        reads, "_collection", _returning(_collection(state=state, coverage=coverage))
    )
    session = _session(
        executes=[_slots(*((entry, _group()) for entry in coverage))],
        scalars=[_visible(world)],
        scalar=[None],
    )
    result = await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)
    assert result.eligible_count == eligible


async def test_unavailable_count_leaves_out_only_the_waiting_reasons(
    monkeypatch, world
):
    """A failed run counts as unavailable; one awaiting artifacts does not."""
    coverage = [
        _entry("unavailable", "runner_crashed"),
        _entry("unavailable", "missing_artifacts"),
    ]
    monkeypatch.setattr(
        reads, "_collection", _returning(_collection(coverage=coverage))
    )
    session = _session(
        executes=[_slots(*((entry, _group()) for entry in coverage))],
        scalars=[_visible(world)],
        scalar=[None],
    )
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
    """After a decision a candidate carries its run identity, minus boundary
    evidence and raw hashes."""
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
    """No saved revision means no decision; a saved one shows its outcome."""
    session = _session(
        scalars=[_visible(world), []],
        scalar=[_presentation(revision=revision)],
        **({"get": _decision()} if revision else {}),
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
    session = _session(scalars=[[]])
    with pytest.raises(HumanReviewNotFound, match="review evidence is unavailable"):
        await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)


async def test_read_refuses_a_caller_the_benchmark_does_not_admit(monkeypatch):
    """The real access check refuses a caller the benchmark does not admit."""
    monkeypatch.setattr(reads, "_authorize", real_authorize)
    group = RunGroup(
        group_id=GROUP_ID,
        target_count=2,
        custom_benchmark_id=uuid4(),
        submitted_by="someone-else",
    )
    session = _session(get=group, executes=[[]])
    with pytest.raises(HumanReviewNotFound, match="no human review benchmark"):
        await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)


async def test_read_refuses_a_task_the_group_does_not_hold(monkeypatch):
    """The real access check refuses a task the entry group does not hold."""
    monkeypatch.setattr(reads, "_authorize", real_authorize)
    group = RunGroup(group_id=GROUP_ID, target_count=2)
    session = _session(get=group, scalars=[[]])
    with pytest.raises(HumanReviewNotFound, match="no human review group"):
        await reads.read_human_review(session, REVIEWER, GROUP_ID, TASK_ID)


async def test_run_read_opens_the_group_and_task_that_launched_it(monkeypatch, world):
    """A run reads the review of the run group and task its job belongs to."""
    entry_group, entry_task = uuid4(), uuid4()
    monkeypatch.setattr(reads, "graded_runs", _returning({}))
    session = _session(
        executes=[[SimpleNamespace(group_id=entry_group, task_id=entry_task)]],
        scalars=[_visible(world)],
        scalar=[None],
    )
    result = await reads.read_run_human_review(session, REVIEWER, uuid4())
    assert (result.group_id, result.task_id, result.state) == (
        entry_group,
        entry_task,
        "ready",
    )


async def test_a_regrade_looks_up_the_run_job_it_grades(monkeypatch, world):
    """A regrade looks up the run job it grades, not its own job."""
    regrade_job, run_job = uuid4(), uuid4()
    monkeypatch.setattr(
        reads, "graded_runs", _returning({regrade_job: (uuid4(), run_job)})
    )
    looked_up = []
    real_membership = reads.group_job_membership

    def membership(*, job_ids):
        """Record the jobs the lookup names, then build the real membership query."""
        looked_up.extend(job_ids)
        return real_membership(job_ids=job_ids)

    monkeypatch.setattr(reads, "group_job_membership", membership)
    entry_group, entry_task = uuid4(), uuid4()
    session = _session(
        executes=[[SimpleNamespace(group_id=entry_group, task_id=entry_task)]],
        scalars=[_visible(world)],
        scalar=[None],
    )
    await reads.read_run_human_review(session, REVIEWER, regrade_job)
    assert looked_up == [run_job]


async def test_evidence_before_a_decision_is_refused(world):
    """Explanations stay hidden until the reviewer has recorded a decision."""
    sample = world.samples[0]
    sample.prepared_digest, sample.prepared_size = _digest_of("prepared"), 10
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
    sample.prepared_digest, sample.prepared_size = _digest_of("prepared"), 10
    session = _session(
        scalars=[_visible(world)],
        executes=[[(sample, _collection(), _presentation(revealed_at=FIXED_NOW))]],
    )
    digest, size = await reads.review_object(
        session, REVIEWER, GROUP_ID, TASK_ID, uuid4(), "evidence"
    )
    assert (digest, size) == (_digest_of("prepared"), 10)


@pytest.mark.parametrize(
    ("document", "digest", "size"),
    [
        ("original", _digest_of("original"), 11),
        ("revised", _digest_of("revised"), 22),
        ("redline", _digest_of("redline"), 33),
    ],
)
async def test_other_documents_open_before_any_decision(world, document, digest, size):
    """Original, revised and redline documents open at once, with their own digest."""
    sample = world.samples[0]
    sample.original_digest, sample.original_size = _digest_of("original"), 11
    sample.revised_digest, sample.revised_size = _digest_of("revised"), 22
    sample.redline_digest, sample.redline_size = _digest_of("redline"), 33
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
        """Return the round as the reviewer sees it before any decision."""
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
        """Return the round as the reviewer sees it after a decision."""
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
        """Return each trial's selected dimension and reward."""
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
    mine = {**_entry("eligible"), "slot_id": str(first.slot_id)}
    theirs = _entry("unavailable", "not_visible")
    session = _session(
        get=_collection(coverage=[mine, theirs]),
        executes=[_slots((theirs, _group("teammate", group_id=uuid4())))],
        scalars=[rewards, [_decision(revision=1, outcome="none")], []],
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
    # The run group closed to this reader is left out; a sample's own slot stays.
    assert export["coverage"] == [mine]


async def test_run_outside_any_group_is_not_found(monkeypatch, world):
    """A run that belongs to no run group has no review to read."""
    monkeypatch.setattr(reads, "graded_runs", _returning({}))
    with pytest.raises(HumanReviewNotFound, match="belongs to no run group"):
        await reads.read_run_human_review(_session(executes=[[]]), REVIEWER, uuid4())
