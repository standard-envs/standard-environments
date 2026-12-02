"""Why a run-group Regrade withholds a task version: its source's provenance and
execution, its lineage, outputs and stored version, and Harbor's recorded refusal."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from regrade_decisions_support import (
    FAILED_REFUSAL,
    NOW,
    OWNER,
    failed,
    failed_batch_run,
    raised,
    ran,
)

from ge_api.db.tables import (
    JobProviderPhase,
    Task,
    Trial,
)
from ge_api.services import regrade
from ge_api.services.jobs import (
    GRADING_LINEAGE_CYCLIC,
    GRADING_OUTPUTS_UNAVAILABLE,
    LOCAL_SHIP_PHASE,
    RETAINED_AGENT_RESULT_MISSING,
)
from ge_api.services.regrade import RegradeRoot
from ge_api.services.run_group_retries import (
    _REGRADE_ALREADY_ACTIVE,
    _UNREPLACEABLE_EXECUTION,
    _agent_failed,
    _RegradeCandidate,
    _RegradeEvidence,
    _replaceable_execution,
    _source_only_refusal,
    _SourceEvidence,
    _SourceProvenanceState,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.harbor.attempt_outcome import AttemptFailure
from ge_core.harbor.regrade_policy import (
    HARBOR_COMMIT_KEY,
    SOURCE_AGENT_OUTCOME_UNAVAILABLE,
)
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    REGRADE_ERROR,
)

UNAVAILABLE = "retained source agent outcome is unavailable"
_SUCCEEDED = {"outcome": "succeeded", "trial_id": str(UUID(int=7))}
_AGENT_FAILURE = AttemptFailure("agent", "agent_environment_error", None, False)
_FAILED = failed()
_TIMED_OUT = ran(exception_info=raised("AgentTimeoutError", "agent timed out"))


@pytest.mark.parametrize(
    ("provenance", "failed"),
    [
        (None, False),
        ({"outcome": "unknown", "trial_id": None}, False),
        (_SUCCEEDED, False),
        ({**_SUCCEEDED, "outcome": "failed"}, True),
    ],
)
def test_only_a_failed_provenance_counts_as_an_agent_failure(
    provenance: dict[str, Any] | None, failed: bool
) -> None:
    """A provenance counts as the agent failure a regrade refuses only when it records
    a failed outcome; an unknown or missing one does not."""
    assert _agent_failed(provenance) is failed


_NO_TRIALS = _SourceEvidence([], None)


@pytest.mark.parametrize(
    ("provenance", "recorded", "own", "retained", "refusal"),
    [
        ({**_SUCCEEDED, "outcome": "failed"}, None, [], [], FAILED_REFUSAL),
        (_SUCCEEDED, _AGENT_FAILURE, [], [], FAILED_REFUSAL),
        (_SUCCEEDED, None, [ran(), ran()], [], SOURCE_AGENT_OUTCOME_UNAVAILABLE),
        (_SUCCEEDED, None, [ran()], [_FAILED], None),
        (None, None, [_FAILED], [ran()], FAILED_REFUSAL),
        (None, None, [ran()], [_FAILED], FAILED_REFUSAL),
        (None, None, [], [ran()], None),
    ],
)
def test_a_source_only_regrade_trusts_its_provenance_then_its_trials(
    provenance: dict[str, Any] | None,
    recorded: AttemptFailure | None,
    own: list[Mapping[str, Any]],
    retained: list[Mapping[str, Any]],
    refusal: str | None,
) -> None:
    """A decided provenance (or a failure recorded for it) is final and the regrade's
    own trials must agree; without one, its own trials then its source's decide."""
    answer = _source_only_refusal(
        provenance,
        recorded,
        _SourceEvidence.read(own, None),
        _SourceEvidence.read(retained, None),
    )

    assert answer == refusal


def test_a_one_trial_sources_gateway_calls_prove_a_zero_token_agent_ran() -> None:
    """A source agent's zero-token record is cleared only by the answered calls of a
    job that ran one trial; an unproven count or two payloads prove nothing."""
    quiet = ran(
        agent_result={"n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0},
        _ge_gateway_usage={"requests": 3, "failed_requests": 1, "scope": "job"},
    )

    def refusal(retained: _SourceEvidence) -> str | None:
        """The refusal for a source-only regrade with no trials of its own."""
        return _source_only_refusal(None, None, _NO_TRIALS, retained)

    assert refusal(_SourceEvidence.read([quiet], 1)) is None
    assert refusal(_SourceEvidence.read([quiet], None)) == UNAVAILABLE
    assert refusal(_SourceEvidence.read([quiet, quiet], 1)) == UNAVAILABLE


def test_a_runner_rewrite_of_the_handle_compares_equal_unless_the_tree_moved() -> None:
    """The locked recheck compares only what the tree read checked, so a handle that
    moved region still matches while a new agent output digest does not."""
    handle = GcpBatchHandle(
        job_id=UUID(int=3),
        project="project",
        region="us-east1",
        bucket="project-batch",
        agent=PhaseRecord(output_digest="digest-a"),
    )

    def state(changed: GcpBatchHandle) -> _SourceProvenanceState:
        """The stored source identity read with *changed* as its handle."""
        return _SourceProvenanceState(
            "cas:digest-a:job",
            None,
            "gcpbatch",
            None,
            None,
            None,
            ("gcpbatch", changed.model_dump_json()),
        )

    moved = handle.model_copy(update={"region": "us-west1"})
    rerun = handle.model_copy(
        update={"agent": handle.agent.model_copy(update={"output_digest": "digest-b"})}
    )

    assert state(handle).compared() == state(moved).compared()
    assert state(handle).compared() != state(rerun).compared()


@pytest.mark.parametrize(
    ("purged_at", "status", "terminal", "rerun", "replaceable"),
    [
        (None, RunStatus.FAILED, None, False, True),
        (None, RunStatus.SUCCEEDED, RunStatus.FAILED, False, True),
        (None, RunStatus.SUCCEEDED, RunStatus.SUCCEEDED, False, False),
        (None, RunStatus.CANCELLED, None, True, True),
        (NOW, RunStatus.FAILED, None, True, False),
    ],
)
def test_only_an_unpurged_failed_execution_or_a_rerun_is_replaceable(
    purged_at: datetime | None,
    status: RunStatus,
    terminal: RunStatus | None,
    rerun: bool,
    replaceable: bool,
) -> None:
    """A failure in either the status or the terminal status qualifies, a void or
    cancelled one qualifies only for a rerun, and a purged execution never does."""
    assert (
        _replaceable_execution(purged_at, status, terminal, rerun=rerun) is replaceable
    )


class _Run:
    """A failed Batch run's retained trial, its source job and the version it ran, as
    `_RegradeEvidence.read` finds them; each case changes one part."""

    def __init__(self) -> None:
        """A run a press would regrade: nothing withholds it."""
        self.task = Task(task_id=uuid4(), archive_digest="sha256:" + "f" * 64)
        self.source = failed_batch_run(retained_output_ref="cas:out:job")
        self.trial = Trial(
            trial_id=uuid4(),
            job_id=self.source.job_id,
            task_id=self.task.task_id,
            harbor_payload=ran(),
        )
        self.candidate: dict[str, Any] = {}
        self.evidence: dict[str, Any] = {
            "sources": {self.source.job_id: self.source},
            "chosen": {(OWNER, self.task.task_id): self.task},
        }

    def lineage(self, **root: Any) -> None:
        """Make the trial its own resolved lineage root, with *root*'s fields."""
        self.candidate["root_id"] = self.trial.trial_id
        self.evidence["root_trials"] = {self.trial.trial_id: self.trial}
        self.evidence["resolved"] = {
            self.trial.trial_id: RegradeRoot(self.trial, None, **root)
        }

    def built(self) -> tuple[_RegradeEvidence, _RegradeCandidate]:
        """The evidence and the candidate a press reads for this run."""
        evidence: dict[str, Any] = {
            "resolved": {},
            "root_trials": {},
            "trial_payloads": {},
            "trial_counts": {},
            "proven_failures": {},
            "refusals": {},
            "active": frozenset(),
            **self.evidence,
        }
        candidate: dict[str, Any] = {
            "trial": self.trial,
            "task": None,
            "graded_in_place": False,
            "root_id": None,
            "source_id": None,
            "provenance": None,
            "purged_at": None,
            "status": RunStatus.FAILED,
            "terminal_status": None,
            "owner": OWNER,
            "slot_id": uuid4(),
            **self.candidate,
        }
        return _RegradeEvidence(**evidence), _RegradeCandidate(**candidate)

    def withheld(self) -> str | None:
        """The refusal a press would skip this run for, or None when it grades it."""
        evidence, candidate = self.built()
        return evidence.withheld(candidate)

    def reads_toml(self) -> bool:
        """Whether the press's task.toml rule can refuse this run."""
        evidence, candidate = self.built()
        return evidence.reads_toml(candidate)


@pytest.mark.parametrize(
    ("change", "withheld"),
    [
        (lambda run: None, None),
        (lambda run: run.candidate.update(purged_at=NOW), _UNREPLACEABLE_EXECUTION),
        (
            lambda run: run.candidate.update(status=RunStatus.SUCCEEDED),
            _UNREPLACEABLE_EXECUTION,
        ),
        (lambda run: run.lineage(cyclic=True), GRADING_LINEAGE_CYCLIC),
        (lambda run: run.lineage(source_failure=_AGENT_FAILURE), FAILED_REFUSAL),
        (
            lambda run: run.evidence.update(active=frozenset({run.trial.trial_id})),
            _REGRADE_ALREADY_ACTIVE,
        ),
    ],
)
def test_a_lineage_that_cannot_be_graded_is_withheld_before_its_evidence(
    change: Any, withheld: str | None
) -> None:
    """An unreplaceable execution, a cyclic lineage, a failed source agent or a
    regrade already running withholds the run before its outputs are read."""
    run = _Run()
    change(run)

    assert run.withheld() == withheld


@pytest.mark.parametrize(
    "lose",
    [
        lambda run: run.evidence.update(sources={}),
        lambda run: setattr(run.source, "purged_at", NOW),
    ],
)
def test_a_regrade_whose_source_job_is_gone_or_purged_has_no_outputs(lose: Any) -> None:
    """The retained output lives with the source job, so a missing or purged source
    leaves nothing to grade."""
    run = _Run()
    lose(run)

    assert run.withheld() == GRADING_OUTPUTS_UNAVAILABLE


@pytest.mark.parametrize(
    ("payload", "provenance", "withheld"),
    [
        (ran(agent_result=None), None, RETAINED_AGENT_RESULT_MISSING),
        (_TIMED_OUT, None, UNAVAILABLE),
        (_TIMED_OUT, _SUCCEEDED, None),
    ],
)
def test_a_regrade_needs_a_recorded_agent_result_and_a_proven_agent(
    payload: dict[str, Any], provenance: dict[str, Any] | None, withheld: str | None
) -> None:
    """A trial with no agent result has nothing to grade; an agent whose outcome is
    unclear is refused unless the source's provenance already proved it ran."""
    run = _Run()
    run.trial.harbor_payload = payload
    run.candidate["provenance"] = provenance

    assert run.withheld() == withheld


def test_a_regrade_needs_a_stored_version_its_owner_may_run() -> None:
    """With no version the owner may run (a taskless trial has none), the press refuses
    as `no task`; a version with no stored bundle is refused without reading it."""
    unrunnable, taskless, bundleless = _Run(), _Run(), _Run()
    unrunnable.evidence["chosen"] = {}
    taskless.trial.task_id = None
    bundleless.task.archive_digest = None

    assert unrunnable.withheld() == f"no task {unrunnable.task.task_id}"
    assert taskless.withheld() == "no task None"
    assert bundleless.withheld() == "task cannot be regraded: task has no stored bundle"


@pytest.mark.parametrize(
    ("change", "reads"),
    [
        (lambda run: None, False),
        (lambda run: run.candidate.update(graded_in_place=True), True),
        (lambda run: setattr(run.source, "sandbox_graded_in_place", True), True),
        (
            lambda run: run.evidence.update(
                chosen={(OWNER, run.task.task_id): Task(task_id=uuid4())}
            ),
            True,
        ),
        (
            lambda run: run.candidate.update(
                trial=None, source_id=run.source.job_id, task=run.task
            ),
            False,
        ),
    ],
)
def test_task_toml_can_refuse_only_a_record_graded_in_place_or_another_version(
    change: Any, reads: bool
) -> None:
    """The press's task.toml rule applies when the record's run graded in place or the
    press grades another version; a regrade named only by its source never reads it."""
    run = _Run()
    change(run)

    assert run.reads_toml() is reads


@pytest.mark.parametrize(
    ("output_dir", "shipped", "withheld"),
    [
        (None, True, GRADING_OUTPUTS_UNAVAILABLE),
        ("/runs/job", False, GRADING_OUTPUTS_UNAVAILABLE),
        ("/runs/job", True, None),
    ],
)
def test_a_worker_local_run_regrades_only_from_the_tree_it_shipped(
    output_dir: str | None, shipped: bool, withheld: str | None
) -> None:
    """A Docker run's folder is on one host's disk, so only the grader tree it shipped
    to the bucket can be regraded."""
    run = _Run()
    run.source.environment = "docker"
    run.source.output_dir = output_dir
    run.source.provider_phases = [
        JobProviderPhase(
            phase=LOCAL_SHIP_PHASE,
            provider="docker",
            output_digest="sha256:" + "e" * 64,
        )
        for _ in range(shipped)
    ]
    run.trial.trial_name = "task-1__abc"

    assert run.withheld() == withheld


@pytest.mark.parametrize(
    ("recorded_by", "in_place", "refused"),
    [("commit-a", False, True), ("commit-a", True, False), ("commit-b", False, False)],
)
def test_harbors_recorded_refusal_withholds_the_version_its_record_ran(
    monkeypatch: pytest.MonkeyPatch, recorded_by: str, in_place: bool, refused: bool
) -> None:
    """A regrade the running Harbor already refused withholds that version unread; a
    run graded in place answers by its task.toml, and another Harbor decides anew."""
    monkeypatch.setattr(regrade, "running_harbor_commit", lambda: "commit-a")
    run = _Run()
    run.source.sandbox_graded_in_place = in_place
    earlier = Trial(
        trial_id=uuid4(),
        task_id=run.task.task_id,
        harbor_payload={
            "exception_info": raised(REGRADE_ERROR, "verifier input missing"),
            HARBOR_COMMIT_KEY: recorded_by,
        },
    )
    run.evidence["refusals"] = {run.trial.trial_id: [earlier]}

    answer = run.withheld()

    if refused:
        assert answer is not None and "verifier input missing" in answer
    else:
        assert answer is None


def test_a_source_only_regrade_is_withheld_by_its_source_agents_failure() -> None:
    """A regrade of retained output named only by its source is refused by that
    source's failed provenance, and graded from its retained trial alone."""
    run, source = _Run(), uuid4()
    run.candidate.update(
        source_id=run.source.job_id,
        provenance={"outcome": "failed", "trial_id": str(uuid4())},
    )
    tree_only = _Run()
    tree_only.candidate.update(trial=None, source_id=source)
    tree_only.evidence["trial_payloads"] = {source: [ran()]}

    assert run.withheld() == FAILED_REFUSAL
    assert tree_only.withheld() is None
