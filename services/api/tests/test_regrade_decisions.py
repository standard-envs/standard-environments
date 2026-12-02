"""Regrade eligibility decisions: source provenance records, retained agent evidence,
trial counts that prove one-trial gateway usage, and stored task.toml refusals."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunnerHandle, Task, Trial
from ge_api.services import regrade
from ge_api.services.regrade import (
    NO_STORED_BUNDLE,
    RegradeEligibilityUnavailable,
    RegradeRoot,
    agent_phase_failure,
    has_provenance_decision,
    latest_regrade_choice,
    latest_runnable_versions,
    proven_source_identity,
    provenance_failure,
    recorded_source_failures,
    regrade_refusals,
    regrade_task_choices,
    retained_agent_provenance,
    source_agent_provenance,
    source_agent_trial_failure,
    source_agent_trial_payloads,
    source_agent_trial_refusal,
    source_job_trial_counts,
    stored_task_toml,
    task_toml_regrade_reasons,
)
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.harbor.attempt_outcome import AttemptFailure
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.task_tree import NotFetched, StoredTreeCorrupt

UNKNOWN = "source_agent_outcome_unknown"
AGENT_ERROR = "agent_environment_error"
FAILED_REFUSAL = "source agent failed; rerun the agent"
_TRIAL = str(uuid4())
_FINISHED = "2026-11-21T00:00:00Z"


def _ran(**extra: Any) -> dict[str, Any]:
    """A trial payload whose agent finished, reached a model and recorded its result."""
    return {
        "agent_result": {
            "n_input_tokens": 120,
            "n_cache_tokens": 0,
            "n_output_tokens": 40,
        },
        "agent_execution": {"finished_at": _FINISHED},
        "exception_info": None,
        **extra,
    }


def _failed() -> dict[str, Any]:
    """A finished agent's payload carrying the platform's stored agent failure."""
    return _ran(
        _ge_attempt_failure={
            "phase": "agent",
            "code": AGENT_ERROR,
            "message": "sandbox exited",
            "retryable": False,
        }
    )


def _code(failure: AttemptFailure | None) -> str | None:
    """The failure's code, or None for no failure."""
    return failure.code if failure is not None else None


class _Storage:
    """An object store whose connection errors are transient, as GCS's are."""

    def is_transient(self, exc: BaseException) -> bool:
        """Only a dropped connection is an outage a retry can clear."""
        return isinstance(exc, ConnectionError)


_STORE = cast(ObjectStorage, _Storage())


def _session(**reads: Any) -> AsyncSession:
    """A session whose named reads (`execute`, `scalars`, `get`) are *reads*."""
    return cast(AsyncSession, SimpleNamespace(**reads))


def _unread_session() -> AsyncSession:
    """A session whose every read fails the test, for decisions made without one."""
    fail = AsyncMock(side_effect=AssertionError("read the database"))
    return _session(execute=fail, scalars=fail, scalar=fail, get=fail)


@pytest.mark.parametrize(
    ("provenance", "expected"),
    [
        (None, UNKNOWN),
        ({"outcome": "succeeded"}, UNKNOWN),
        ({"outcome": "succeeded", "trial_id": "not-a-uuid"}, UNKNOWN),
        ({"outcome": "succeeded", "trial_id": _TRIAL, "extra": 1}, UNKNOWN),
        ({"outcome": "unknown", "trial_id": _TRIAL}, UNKNOWN),
        ({"outcome": "failed", "trial_id": _TRIAL}, AGENT_ERROR),
        ({"outcome": "succeeded", "trial_id": _TRIAL}, None),
    ],
)
def test_only_a_well_formed_success_record_clears_the_source(
    provenance: dict[str, Any] | None, expected: str | None
) -> None:
    """A record clears its source only with exactly an outcome of succeeded and a
    trial UUID; a failed one is an agent error and anything else is unknown."""
    assert _code(provenance_failure(provenance)) == expected


@pytest.mark.parametrize(
    ("provenance", "decides"),
    [
        (None, False),
        ({"outcome": "unknown", "trial_id": None}, False),
        ({"outcome": "unknown", "trial_id": _TRIAL}, False),
        ({"outcome": "unknown", "trial_id": "not-a-uuid"}, True),
        ({"outcome": "succeeded", "trial_id": _TRIAL}, True),
        ({"outcome": "failed", "trial_id": _TRIAL}, True),
    ],
)
def test_a_well_formed_unknown_record_defers_to_the_source_evidence(
    provenance: dict[str, Any] | None, decides: bool
) -> None:
    """An absent record or a well-formed unknown one leaves the decision to the stored
    source evidence (#2472); any other record decides by itself."""
    assert has_provenance_decision(provenance) is decides


def test_only_a_successful_record_names_its_source_trial() -> None:
    """The proven identity is the job and the record's trial, and only a success, on a
    known job, proves one."""
    job = uuid4()
    succeeded = {"outcome": "succeeded", "trial_id": _TRIAL}

    assert proven_source_identity(job, succeeded) == (job, UUID(_TRIAL))
    assert proven_source_identity(job, {**succeeded, "outcome": "failed"}) is None
    assert proven_source_identity(None, succeeded) is None


@pytest.mark.parametrize(
    "read",
    [
        lambda session: recorded_source_failures(session, set()),
        lambda session: source_agent_trial_payloads(session, []),
        lambda session: source_job_trial_counts(session, []),
        lambda session: regrade_refusals(session, []),
        lambda session: latest_runnable_versions(session, [], _principal()),
        lambda session: latest_regrade_choice(session, [], _principal()),
    ],
)
async def test_an_empty_batch_answers_empty_without_a_query(read: Any) -> None:
    """Every batched reader returns nothing for an empty batch and runs no query."""
    assert not await read(_unread_session())


async def test_a_grader_trials_failure_is_charged_to_the_source_trial_it_regraded() -> (
    None
):
    """A Batch grader trial names the source trial it graded, so its recorded agent
    failure counts against that source; a clean trial records nothing."""
    job, source_trial, grader_trial, clean_trial = uuid4(), uuid4(), uuid4(), uuid4()
    grader = {**_failed(), "config": {"source_trial": {"trial_id": str(source_trial)}}}
    session = _session(
        execute=AsyncMock(
            return_value=[
                (job, grader_trial, grader),
                (job, clean_trial, _ran()),
                (None, uuid4(), _failed()),
            ]
        )
    )

    failures = await recorded_source_failures(
        session, {(job, source_trial), (job, clean_trial)}
    )

    assert {key: failure.code for key, failure in failures.items()} == {
        (job, source_trial): AGENT_ERROR
    }


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_ran(), None),
        (_failed(), AGENT_ERROR),
        (
            _ran(exception_info={"exception_type": "VerifierTimeoutError"}),
            AGENT_ERROR,
        ),
        (
            _ran(
                finished_at=_FINISHED,
                exception_info={
                    "exception_type": "AgentTimeoutError",
                    "exception_message": "ran out of time",
                },
                verifier_result={"rewards": {"reward": 1.0}},
            ),
            UNKNOWN,
        ),
    ],
)
def test_an_agent_phase_with_a_reward_counting_exception_waits_for_its_grade(
    payload: dict[str, Any], expected: str | None
) -> None:
    """A clean agent phase passes and a recorded failure fails; an exception whose
    reward Harbor counts stays unknown, even scored, until the grader runs."""
    assert _code(agent_phase_failure(payload)) == expected


def test_a_steps_reward_counting_exception_also_waits_for_its_grade() -> None:
    """An exception whose reward Harbor counts defers the verdict in any step too,
    and a step that is not a record does not break the check."""
    overflowed = {
        "exception_info": {
            "exception_type": "ContextLengthExceededError",
            "exception_message": "context window full",
        }
    }
    payload = _ran(finished_at=_FINISHED, step_results=[overflowed, "not-a-step"])

    assert _code(agent_phase_failure(payload)) == UNKNOWN


async def test_a_replacement_keeps_its_stored_provenance_without_reclassifying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement copies the record it was made with, so its clean attested trial
    cannot overturn a stored failure."""
    monkeypatch.setattr(regrade, "source_job_trial_counts", AsyncMock(return_value={}))
    source = JobSubmission(
        job_id=uuid4(),
        source_agent_job_id=uuid4(),
        source_agent_provenance={"outcome": "failed", "trial_id": _TRIAL},
    )
    trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        harbor_payload=_ran(_ge_evidence_authority="host_attested"),
    )
    session = _session(scalars=AsyncMock(return_value=[trial]))

    provenance = await source_agent_provenance(session, source, None)

    assert provenance is not None and provenance["outcome"] == "failed"


@pytest.mark.parametrize(
    ("payload", "outcome"),
    [
        (_ran(_ge_evidence_authority="host_attested"), "succeeded"),
        ({**_failed(), "_ge_evidence_authority": "batch_attested"}, "failed"),
        (
            {**_ran(agent_result=None), "_ge_evidence_authority": "host_attested"},
            "unknown",
        ),
        (_ran(), "unknown"),
    ],
)
async def test_an_original_sources_one_trial_is_classified_only_when_attested(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], outcome: str
) -> None:
    """A host- or Batch-attested trial classifies as succeeded, failed or unknown;
    an unattested one (platform Docker, #2472) is always unknown."""
    source = JobSubmission(job_id=uuid4(), environment="docker")
    trial = Trial(trial_id=uuid4(), job_id=source.job_id, harbor_payload=payload)
    session = _session(scalars=AsyncMock(return_value=[trial]))
    monkeypatch.setattr(
        regrade, "source_job_trial_counts", AsyncMock(return_value={source.job_id: 1})
    )

    provenance = await source_agent_provenance(session, source, None)

    assert provenance == {"outcome": outcome, "trial_id": str(trial.trial_id)}


class _BatchSource:
    """A Batch source job's stored handle, retained ref and task digest, whose agent
    tree attests *raw* (None: no trial; an exception: the read fails)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, raw: Any) -> None:
        """Patch the tree readers to serve *raw* as this job's attested agent trial."""
        self.job_id = uuid4()
        self.trial_id = uuid4()
        handle = GcpBatchHandle(
            job_id=self.job_id,
            project="project",
            region="us-east1",
            bucket="project-batch",
            agent=PhaseRecord(output_digest="agent-digest"),
        )
        self.handle_row: tuple[str, str] | None = ("gcpbatch", handle.model_dump_json())
        self.ref: str | None = f"cas:agent-digest:{self.job_id}"
        self.task_digest: str | None = "sha256:" + "b" * 64
        monkeypatch.setattr(
            regrade,
            "load_phase_tree",
            AsyncMock(return_value=SimpleNamespace(root=Path("/trees"))),
        )

        def attested_trial(*_: Any) -> Any:
            """The attested trial and its record, or the read's failure."""
            if isinstance(raw, BaseException):
                raise raw
            return None if raw is None else (self.trial_id, raw)

        monkeypatch.setattr(regrade, "attested_agent_trial", attested_trial)

    async def provenance(self) -> dict[str, Any]:
        """Classify this source from storage alone."""
        return await retained_agent_provenance(
            self.job_id, self.ref, self.handle_row, self.task_digest, _STORE
        )


@pytest.mark.parametrize(
    ("environment", "storage", "handle", "classified"),
    [
        ("gcpbatch", _STORE, True, True),
        ("gcpbatch", _STORE, False, False),
        ("gcpbatch", None, True, False),
        ("docker", _STORE, True, False),
    ],
)
async def test_a_trialless_source_is_classified_only_from_a_batch_tree(
    monkeypatch: pytest.MonkeyPatch,
    environment: str,
    storage: ObjectStorage | None,
    handle: bool,
    classified: bool,
) -> None:
    """With no trial row, only a Batch source with storage and a runner handle is read
    from its retained tree; any other has no evidence and no trial to name."""
    batch = _BatchSource(monkeypatch, _ran())
    source = JobSubmission(
        job_id=batch.job_id,
        environment=environment,
        task_id=uuid4(),
        retained_output_ref=batch.ref,
    )
    assert batch.handle_row is not None
    row = RunnerHandle(
        job_id=source.job_id, provider="gcpbatch", handle=batch.handle_row[1]
    )
    task = Task(task_id=source.task_id, digest=batch.task_digest)
    session = _session(
        scalars=AsyncMock(return_value=[]),
        get=AsyncMock(side_effect=[row if handle else None, task]),
    )

    provenance = await source_agent_provenance(session, source, storage)

    expected: dict[str, str | None] = {"outcome": "unknown", "trial_id": None}
    if classified:
        expected = {"outcome": "succeeded", "trial_id": str(batch.trial_id)}
    assert provenance == expected


@pytest.mark.parametrize(
    "spoil",
    [
        lambda source: setattr(source, "handle_row", None),
        lambda source: setattr(source, "handle_row", ("docker", source.handle_row[1])),
        lambda source: setattr(source, "task_digest", None),
        lambda source: setattr(source, "ref", None),
        lambda source: setattr(source, "ref", f"gs://bucket/{source.job_id}"),
        lambda source: setattr(source, "ref", f"cas:agent-digest:{uuid4()}"),
        lambda source: setattr(source, "ref", f"cas:other-digest:{source.job_id}"),
    ],
)
async def test_retained_evidence_that_does_not_match_the_handle_is_unknown(
    monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    """The tree is read only for a Batch handle whose agent digest and owner match
    the retained CAS ref; any mismatch is unknown even if the tree looks clean."""
    source = _BatchSource(monkeypatch, _ran())
    spoil(source)

    assert await source.provenance() == {"outcome": "unknown", "trial_id": None}


@pytest.mark.parametrize(
    ("raw", "outcome", "names_trial"),
    [
        (_ran(), "succeeded", True),
        (
            _ran(
                exception_info={
                    "exception_type": "NonZeroAgentExitCodeError",
                    "exception_message": "exit 1",
                }
            ),
            "failed",
            True,
        ),
        (_failed(), "succeeded", True),
        (_ran(agent_result=None), "unknown", True),
        (["not", "a", "record"], "unknown", True),
        (None, "unknown", False),
    ],
)
async def test_an_attested_batch_trial_classifies_the_source(
    monkeypatch: pytest.MonkeyPatch, raw: Any, outcome: str, names_trial: bool
) -> None:
    """The tree's attested trial decides the outcome, read without the platform's own
    keys (a tree cannot forge a failure); a non-object record proves nothing."""
    source = _BatchSource(monkeypatch, raw)

    provenance = await source.provenance()

    assert provenance == {
        "outcome": outcome,
        "trial_id": str(source.trial_id) if names_trial else None,
    }


@pytest.mark.parametrize(
    "error",
    [StoredTreeCorrupt("digest mismatch"), NotFetched("result.json"), OSError()],
)
async def test_an_unreadable_retained_tree_is_unknown(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """A corrupt, unfetched or unreadable tree proves nothing about the agent."""
    source = _BatchSource(monkeypatch, error)

    assert await source.provenance() == {"outcome": "unknown", "trial_id": None}


async def test_a_storage_outage_reading_the_tree_is_raised_not_called_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An outage is retried by the caller; reading it as unknown would withhold a
    grade the source may well have earned."""
    source = _BatchSource(monkeypatch, _ran())
    monkeypatch.setattr(
        regrade, "load_phase_tree", AsyncMock(side_effect=ConnectionError("reset"))
    )

    with pytest.raises(TaskStorageUnreachable):
        await source.provenance()


async def test_trial_payloads_are_grouped_by_their_source_job() -> None:
    """Each job gets every payload it holds, so a two-trial job reads as ambiguous;
    a trial with no job belongs to none."""
    one, two = uuid4(), uuid4()
    first, second, third = _ran(), _failed(), _ran(agent_result=None)
    session = _session(
        execute=AsyncMock(
            return_value=[(one, first), (one, second), (two, third), (None, _ran())]
        )
    )

    payloads = await source_agent_trial_payloads(session, [one, two])

    assert payloads == {one: [first, second], two: [third]}


async def test_only_a_one_trial_job_with_its_own_judge_route_counts() -> None:
    """A count proves gateway usage only for a job planned for one trial whose judge
    does not share the agent's gateway (its calls would be the judge's too)."""
    own, packed, shared, unplanned = uuid4(), uuid4(), uuid4(), uuid4()
    counts = [(own, 1), (packed, 2), (shared, 1), (unplanned, 1), (None, 4)]
    planned = [(own, 1), (packed, 3), (shared, 1)]
    routes = [(own, None), (shared, "sh-a08ef901-judge-model"), (unplanned, 7)]
    session = _session(execute=AsyncMock(side_effect=[counts, planned, routes]))

    assert await source_job_trial_counts(session, [own, packed, shared, unplanned]) == {
        own: 1,
        unplanned: 1,
    }


@pytest.mark.parametrize(
    ("payload", "refusal"), [(_ran(), None), (_failed(), FAILED_REFUSAL)]
)
def test_a_single_sources_recorded_failure_refuses_its_regrade(
    payload: dict[str, Any], refusal: str | None
) -> None:
    """A clean single source regrades; its stored agent failure refuses with the
    rerun-the-agent text."""
    assert source_agent_trial_refusal([payload]) == refusal


@pytest.mark.parametrize(
    ("agent_record", "expected"),
    [(_ran(), None), (_ran(agent_result=None), UNKNOWN), (None, UNKNOWN)],
)
def test_a_multi_trial_source_needs_ingests_agent_record(
    agent_record: dict[str, Any] | None, expected: str | None
) -> None:
    """Two source trials are ambiguous, so only ingest's retained agent record with
    recorded outputs can clear them."""
    payloads = [_ran(), _ran()]

    failure = source_agent_trial_failure(payloads, agent_record=agent_record)

    assert _code(failure) == expected


def test_a_lineage_stores_its_source_agents_failure_before_the_roots_own() -> None:
    """`whole` is the source agent's failure when there is one, else the root
    trial's recorded failure, else none."""
    failed_root = Trial(trial_id=uuid4(), harbor_payload=_failed())
    source_failure = AttemptFailure("agent", UNKNOWN, None, False)

    assert RegradeRoot(failed_root, uuid4(), source_failure).whole is source_failure
    own = RegradeRoot(failed_root, None).whole
    assert own is not None and own.code == AGENT_ERROR
    assert RegradeRoot(Trial(trial_id=uuid4(), harbor_payload=None), None).whole is None


@pytest.mark.parametrize(
    ("source_agent_job", "source_failure", "own_failure", "is_own"),
    [
        (False, True, False, True),
        (True, True, True, True),
        (True, False, False, True),
        (True, True, False, False),
    ],
)
def test_a_lineage_failure_is_the_roots_own_unless_its_source_agent_failed(
    source_agent_job: bool, source_failure: bool, own_failure: bool, is_own: bool
) -> None:
    """The root's own run made `whole` when it ran the agent, when its failure was
    read from its own trial, or when its source agent passed."""
    root = RegradeRoot(
        Trial(trial_id=uuid4(), harbor_payload=_ran()),
        uuid4() if source_agent_job else None,
        AttemptFailure("agent", AGENT_ERROR, None, False) if source_failure else None,
        own_failure=own_failure,
    )

    assert root.whole_is_own is is_own


async def test_a_task_without_a_stored_bundle_has_no_toml_to_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task whose bundle was never stored answers no task.toml, whatever the store
    holds, while a stored bundle answers its own."""
    files = {"task.toml": b"[verifier]\n"}
    monkeypatch.setattr(regrade, "read_bundle_files", AsyncMock(return_value=files))

    assert await stored_task_toml(Task(archive_digest=None), storage=_STORE) is None
    stored = Task(archive_digest="sha256:" + "e" * 64)
    assert await stored_task_toml(stored, storage=_STORE) == "[verifier]\n"


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (ValueError("bundle is not a tar"), RegradeEligibilityUnavailable),
        (ConnectionError("reset"), TaskStorageUnreachable),
    ],
)
async def test_an_unreadable_bundle_is_unavailable_and_an_outage_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, error: Exception, raised: type[Exception]
) -> None:
    """A broken bundle makes eligibility unknowable (never "eligible"); a storage
    outage stays an outage, which a submit answers with 503 to retry."""
    monkeypatch.setattr(regrade, "read_bundle_files", AsyncMock(side_effect=error))

    with pytest.raises(raised):
        await stored_task_toml(
            Task(archive_digest="sha256:" + "c" * 64), storage=_STORE
        )


async def test_refused_regrades_are_listed_under_the_trial_they_regraded() -> None:
    """Every refused regrade of a trial is kept, grouped by the trial it graded."""
    graded, other = uuid4(), uuid4()
    first, second, third = (Trial(trial_id=uuid4()) for _ in range(3))
    rows = [(graded, first), (graded, second), (other, third)]
    session = _session(
        execute=AsyncMock(return_value=SimpleNamespace(tuples=lambda: rows))
    )

    refusals = await regrade_refusals(session, [graded, other])

    assert refusals == {graded: [first, second], other: [third]}


@pytest.mark.parametrize(
    ("archive_digest", "task_toml", "reasons"),
    [
        (None, "[verifier]\n", [NO_STORED_BUNDLE]),
        ("sha256:" + "d" * 64, None, ["task bundle has no task.toml"]),
    ],
)
async def test_a_version_without_a_bundle_or_toml_names_what_is_missing(
    archive_digest: str | None, task_toml: str | None, reasons: list[str]
) -> None:
    """Harbor's rule needs a stored bundle holding a task.toml; the reason names
    which of the two is missing."""
    task = Task(task_id=uuid4(), archive_digest=archive_digest)

    assert await task_toml_regrade_reasons(task, task_toml) == reasons


def _principal() -> Principal:
    """A signed-in contributor."""
    return Principal(user_id="user-1", role=Role.CONTRIBUTOR)


async def test_a_taskless_or_deleted_trial_task_offers_no_versions() -> None:
    """A trial with no task, or whose task row is gone, has no version to regrade."""
    session = _session(get=AsyncMock(return_value=None))
    taskless = Trial(trial_id=uuid4(), task_id=None)
    deleted = Trial(trial_id=uuid4(), task_id=uuid4())

    for trial in (taskless, deleted):
        choices = await regrade_task_choices(
            session, trial, principal=_principal(), storage=_STORE
        )
        assert choices == []


async def test_the_session_hook_runs_before_any_bundle_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*before_io* releases the request's session, so the session's last read comes
    before it and every slow bundle read after it."""
    own = Task(task_id=uuid4(), org="acme", name="sort", version=2)
    older = Task(task_id=uuid4(), org="acme", name="sort", version=1)
    trial = Trial(trial_id=uuid4(), task_id=own.task_id)
    session = _session(
        get=AsyncMock(return_value=own), scalars=AsyncMock(return_value=[own, older])
    )
    events: list[str] = []

    async def refusals(*_: Any) -> dict[UUID, list[Trial]]:
        """Record the session's refused-regrade read; there are none."""
        events.append("read refusals")
        return {}

    monkeypatch.setattr(regrade, "regrade_refusals", refusals)

    async def read(task: Task, **_: Any) -> list[str]:
        """Record a bundle read and find nothing wrong."""
        events.append(f"read v{task.version}")
        return []

    async def release() -> None:
        """Record the session's release."""
        events.append("release")

    monkeypatch.setattr(regrade, "stored_task_regrade_reasons", read)

    await regrade_task_choices(
        session, trial, principal=_principal(), storage=_STORE, before_io=release
    )

    assert events[:2] == ["read refusals", "release"]
    assert sorted(events[2:]) == ["read v1", "read v2"]
