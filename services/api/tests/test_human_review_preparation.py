"""Preparation decides which slots join a task's comparison and what it stores."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from human_reviews_support import DESCRIPTOR
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, RunGroupTarget, RunGroupTask, Trial
from ge_api.db.tables.jobs import ADDITIONAL_GRADING, REPLACE_GRADING
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
)
from ge_api.services import human_review_preparation as subject
from ge_api.services.human_review_access import _digest, _InventoryRow
from ge_api.services.human_review_artifacts import (
    PreparedReviewArtifacts,
    ReviewArtifactError,
)
from ge_api.services.human_review_bindings import review_binding
from ge_cli_core.human_review import EffectiveHumanReview
from ge_core.ports.runner import RunStatus

EXECUTED = "sha256:" + "e" * 64
LATER = "sha256:" + "f" * 64
SECRET = "sk-live-0001"
FIRST = {"name": "claude-code", "model_name": "anthropic/a", "kwargs": {}}
SECOND = {"name": "codex", "model_name": "openai/b", "kwargs": {"effort": SECRET}}
AGENTS = [FIRST, SECOND]


def _scrub(text: str) -> str:
    """Mask the one credential these tests plant."""
    return text.replace(SECRET, "[redacted]")


def _job(**changes: Any) -> JobSubmission:
    """A succeeded run of both agents that is neither purged nor a regrade."""
    values: dict[str, Any] = {
        "job_id": uuid4(),
        "status": RunStatus.SUCCEEDED,
        "purged_at": None,
        "harbor_job_config": {"agents": AGENTS},
        "grading_purpose": None,
        "retry_of_trial_id": None,
    }
    return JobSubmission(**(values | changes))


def _trial(job: JobSubmission, agent: dict[str, Any] | None, digest: str = EXECUTED):
    """A trial of *job* that ran *agent* on the task version *digest*."""
    return Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        task_digest=digest,
        harbor_payload={"config": {"agent": agent}},
        model_provider="anthropic",
        resolved_model_name="claude-x",
        evaluation_config={"note": SECRET},
        evaluation_config_digest="sha256:" + "1" * 64,
    )


def _ran(index: int | None) -> dict[str, Any] | None:
    """The agent a trial records when it ran entry *index* of the launch."""
    return None if index is None else dict(AGENTS[index])


class _Session:
    """Answers `get` by class and key, and the receipt read for the jobs it names."""

    def __init__(self, stored: tuple[Any, ...] = (), receipts=None) -> None:
        """Index the stored trials and jobs; hold each job's receipt count."""
        self.stored: dict[type, dict[object, Any]] = {Trial: {}, JobSubmission: {}}
        for row in stored:
            kind = Trial if isinstance(row, Trial) else JobSubmission
            self.stored[kind][row.trial_id if kind is Trial else row.job_id] = row
        self.receipts: dict[UUID, int] = receipts or {}
        self.sql: list[str] = []

    async def get(self, model: type, key: object) -> Any:
        """The stored row of *model* under *key*, or None."""
        return self.stored.get(model, {}).get(key)

    async def execute(self, statement: Any) -> list[tuple[UUID, int]]:
        """The receipt count of each job the statement names."""
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        self.sql.append(sql)
        # Counts answer only a read of the receipt column, for the jobs it names.
        if "n_total_trials" not in sql:
            return []
        return [(job, count) for job, count in self.receipts.items() if str(job) in sql]


class _Storage:
    """Content-addressed storage: it hashes the bytes it is given and keeps them."""

    def __init__(self) -> None:
        """Start empty."""
        self.puts: list[tuple[bytes, str | None]] = []

    async def put_bytes(self, data: bytes, *, content_type: str | None = None):
        """Keep *data* and name it by its SHA-256 and length."""
        self.puts.append((data, content_type))
        return SimpleNamespace(
            digest="sha256:" + hashlib.sha256(data).hexdigest(), size_bytes=len(data)
        )


def _prepared(
    baseline: str = "b" * 64,
    original: str = "<p>old</p>",
    revised: str = "<p>new</p>",
    **changes: Any,
) -> PreparedReviewArtifacts:
    """The artifacts one trial renders: three documents and their evidence."""
    documents = {"original": original, "revised": revised, "redline": "<p>diff</p>"}
    values: dict[str, Any] = {
        "policy_version": "v1",
        "boundary": "sandbox",
        "boundary_evidence": {"iframe": "srcdoc"},
        "baseline_sha256": baseline,
        "documents": documents,
        "document_sha256": {
            kind: hashlib.sha256(text.encode()).hexdigest()
            for kind, text in documents.items()
        },
        "changes": {"edits": 2},
        "provenance": {"by": "agent"},
        "completion": {"state": "finished"},
        "files": {},
        "notices": (),
    }
    return PreparedReviewArtifacts(**(values | changes))


# ---------------------------------------------------------------- _regraded_agent


async def test_a_regrade_takes_the_agent_its_regraded_run_names() -> None:
    """The regraded trial's own run says which entry of its launch it ran."""
    source = _job()
    regraded = _trial(source, _ran(1))
    job = _job(retry_of_trial_id=regraded.trial_id)
    session = _Session((source, regraded, job))

    found = await subject._regraded_agent(session, job)

    assert found == (1, AGENTS)


@pytest.mark.parametrize(
    "entries, ran, expected",
    [
        ([FIRST, FIRST], 0, -1),
        ([FIRST], 1, 0),
    ],
    ids=["two entries match", "one entry"],
)
async def test_a_regrade_resolves_one_entry_or_none(
    entries: list[dict[str, Any]], ran: int, expected: int
) -> None:
    """Two entries the trial could have run name none; a lone entry is the one."""
    source = _job(harbor_job_config={"agents": entries})
    regraded = _trial(source, _ran(ran))
    job = _job(retry_of_trial_id=regraded.trial_id)

    found = await subject._regraded_agent(_Session((source, regraded)), job)

    assert found == (expected, entries)


@pytest.mark.parametrize("missing", ["trial", "source"])
async def test_a_regrade_whose_run_is_gone_names_no_agent(missing: str) -> None:
    """With the regraded trial or its source run unreadable there is no entry."""
    source = _job()
    regraded = _trial(source, _ran(1))
    job = _job(retry_of_trial_id=regraded.trial_id)
    stored = (regraded,) if missing == "source" else ()

    assert await subject._regraded_agent(_Session(stored), job) == (-1, [])


# ------------------------------------------------------------------ _match_slot


class _World:
    """One slot with its run's trials, and the fakes `_match_slot` reaches out to."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        ordinal: int = 1,
        attempt: int = 0,
        ran: tuple[int | None, ...] = (1,),
        visible: bool = True,
        **job_changes: Any,
    ) -> None:
        """Make a run whose trials ran the *ran* entries, and the fakes it asks."""
        self.job = _job(**job_changes)
        self.trials = [_trial(self.job, _ran(index)) for index in ran]
        self.slot = RunGroupAttemptSlot(slot_id=uuid4(), target_ordinal=ordinal)
        self.current = RunGroupAttemptCurrentExecution(
            slot_id=self.slot.slot_id, attempt_number=attempt, job_id=self.job.job_id
        )
        self.target = RunGroupTarget(
            harness="claude-code", harness_version="1.2.3", model_name="anthropic/a"
        )
        self.session = _Session()
        self.principal, self.secrets = SimpleNamespace(), SimpleNamespace()
        self.receipts = len(ran)
        self.asked: list[tuple[Any, Any, list[UUID]]] = []
        self.built: list[tuple[Any, Any, UUID]] = []

        async def visible_ids(session: Any, principal: Any, trial_ids: Any) -> set:
            """The asked ids this viewer may see: all of the run's, or none."""
            self.asked.append((session, principal, list(trial_ids)))
            seen = {trial.trial_id for trial in self.trials} if visible else set()
            return set(trial_ids) & seen

        async def scrubber_for(session: Any, secrets: Any, job_id: UUID) -> Any:
            """The scrubber of the run asked about."""
            self.built.append((session, secrets, job_id))
            return _scrub

        monkeypatch.setattr(subject, "_visible_trial_ids", visible_ids)
        monkeypatch.setattr(subject, "review_scrubber", scrubber_for)

    async def match(self, executed: str = EXECUTED) -> Any:
        """Resolve the slot as `_prepare_cohort` does for one inventory row."""
        return await subject._match_slot(
            self.session,
            self.principal,
            self.slot,
            self.current,
            self.job,
            self.target,
            self.trials,
            self.receipts,
            executed,
            self.secrets,
        )


@pytest.mark.parametrize(
    "attempt, ran, agent",
    [(0, 1, SECOND), (2, 0, FIRST)],
    ids=["first attempt runs the slot's target", "a retry runs the first entry"],
)
async def test_a_first_attempt_runs_its_targets_entry_and_a_retry_the_first(
    monkeypatch: pytest.MonkeyPatch, attempt: int, ran: int, agent: dict[str, Any]
) -> None:
    """Only a first attempt keeps the slot's target ordinal; a retry ran entry zero."""
    world = _World(monkeypatch, ordinal=1, attempt=attempt, ran=(ran,))

    found = await world.match()

    assert isinstance(found, subject._SlotCandidate)
    assert found.configuration["launch_agent"]["name"] == agent["name"]
    assert found.trial_id == world.trials[0].trial_id


async def test_a_one_agent_first_job_runs_entry_zero_for_any_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A team slot's first job holds one agent, whatever target the slot is of."""
    world = _World(monkeypatch, ordinal=1, ran=(0,))
    world.job.harbor_job_config = {
        **world.job.harbor_job_config,
        "agents": world.job.harbor_job_config["agents"][:1],
    }
    assert isinstance(await world.match(), subject._SlotCandidate)


async def test_a_trial_of_another_job_is_not_this_slots_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trials of other runs are passed in; only the slot's own job counts."""
    world = _World(monkeypatch, ran=())
    world.receipts = 1
    world.trials = [_trial(_job(), _ran(1))]

    assert await world.match() == subject._UnavailableSlot("missing_output")


@pytest.mark.parametrize(
    "ran, receipts, status, reason",
    [
        ((0, 0), 2, RunStatus.SUCCEEDED, "invalid_execution_mapping"),
        ((0, 0), 2, RunStatus.RUNNING, "invalid_execution_mapping"),
        ((0, 0), 3, RunStatus.SUCCEEDED, "missing_output"),
        ((), 0, RunStatus.SUCCEEDED, "missing_output"),
        ((), 0, RunStatus.RUNNING, "execution_failed"),
        ((0, 0), 3, RunStatus.PENDING, "execution_failed"),
    ],
    ids=[
        "every receipt present, none matches",
        "mapping is named before the status",
        "a receipt trial is missing",
        "no receipts and no trials",
        "a run still going",
        "a pending run with a trial missing",
    ],
)
async def test_a_slot_with_no_matching_trial_names_why_nothing_matched(
    monkeypatch: pytest.MonkeyPatch,
    ran: tuple[int, ...],
    receipts: int,
    status: RunStatus,
    reason: str,
) -> None:
    """A mapping fault, a missing output and a failed run each carry their reason."""
    world = _World(monkeypatch, ran=ran, status=status)
    world.receipts = receipts

    assert await world.match() == subject._UnavailableSlot(reason)


@pytest.mark.parametrize("status", [RunStatus.SUCCEEDED, RunStatus.FAILED])
async def test_a_purged_run_is_purged_whatever_its_status(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus
) -> None:
    """A purge is named before the status, so no output is read for it."""
    world = _World(
        monkeypatch, status=status, purged_at=datetime(2026, 12, 8, tzinfo=UTC)
    )

    assert await world.match() == subject._UnavailableSlot("purged")
    assert world.asked == []


@pytest.mark.parametrize(
    "status, reason",
    [
        (RunStatus.CANCELLED, "cancelled"),
        (RunStatus.FAILED, "execution_failed"),
    ],
)
async def test_a_run_that_never_finished_is_never_reviewed(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, reason: str
) -> None:
    """A cancelled run says so; a failed one reads as an execution that failed."""
    world = _World(monkeypatch, status=status)

    assert await world.match() == subject._UnavailableSlot(reason)
    assert world.asked == []


async def test_two_trials_for_one_target_are_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slot with two trials of its agent has no one output to compare."""
    world = _World(monkeypatch, ran=(1, 1))

    assert await world.match() == subject._UnavailableSlot("ambiguous_execution")
    assert world.asked == []


async def test_a_grader_only_regrade_takes_the_agent_its_source_run_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A regrade with no stored agents grades one trial; its source names the agent."""
    source = _job()
    regraded = _trial(source, _ran(1))
    world = _World(
        monkeypatch,
        ordinal=0,
        ran=(None,),
        grading_purpose=REPLACE_GRADING,
        retry_of_trial_id=regraded.trial_id,
        harbor_job_config={},
    )
    world.session = _Session((source, regraded))

    found = await world.match()

    assert isinstance(found, subject._SlotCandidate)
    assert found.trial_id == world.trials[0].trial_id
    assert found.configuration["launch_agent"]["name"] == SECOND["name"]


async def test_a_grader_only_regrade_with_no_one_agent_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When its source run's entries cannot name one agent, the slot is ambiguous."""
    source = _job(harbor_job_config={"agents": [FIRST, FIRST]})
    regraded = _trial(source, _ran(0))
    world = _World(
        monkeypatch,
        ran=(None,),
        grading_purpose=REPLACE_GRADING,
        retry_of_trial_id=regraded.trial_id,
        harbor_job_config={},
    )
    world.session = _Session((source, regraded))

    assert await world.match() == subject._UnavailableSlot("ambiguous_execution")


async def test_a_replacing_job_that_names_no_trial_is_not_a_regrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a named trial, a replacing job gets no agent from a regraded run."""
    world = _World(
        monkeypatch, ran=(None,), grading_purpose=REPLACE_GRADING, harbor_job_config={}
    )

    assert await world.match() == subject._UnavailableSlot("invalid_execution_mapping")


async def test_a_regrade_that_stored_its_agents_is_matched_by_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a regrade with no stored agents takes its agent from the regraded run."""
    source = _job()
    regraded = _trial(source, _ran(1))
    world = _World(
        monkeypatch,
        ran=(0,),
        grading_purpose=REPLACE_GRADING,
        retry_of_trial_id=regraded.trial_id,
    )
    world.session = _Session((source, regraded))

    assert await world.match() == subject._UnavailableSlot("invalid_execution_mapping")


@pytest.mark.parametrize(
    "replaces, retry, expected",
    [
        (True, "same", "candidate"),
        (True, "other", "ambiguous_execution"),
        (True, "gone", "ambiguous_execution"),
        (False, "same", "ambiguous_execution"),
    ],
    ids=[
        "regraded trial ran this version",
        "regraded trial ran another version",
        "regraded trial is gone",
        "a retry that does not replace the grade",
    ],
)
async def test_a_regrade_compares_the_version_its_regraded_trial_ran(
    monkeypatch: pytest.MonkeyPatch, replaces: bool, retry: str | None, expected: str
) -> None:
    """A regrade copies its agent's output, so that trial's version is the one run."""
    source = _job()
    regraded = _trial(source, _ran(1), EXECUTED if retry == "same" else LATER)
    retry_id = None if retry is None else regraded.trial_id
    purpose = REPLACE_GRADING if replaces else ADDITIONAL_GRADING
    world = _World(monkeypatch, grading_purpose=purpose, retry_of_trial_id=retry_id)
    world.trials = [_trial(world.job, _ran(1), LATER)]
    world.session = _Session(() if retry == "gone" else (source, regraded))

    found = await world.match()

    if expected == "candidate":
        assert isinstance(found, subject._SlotCandidate)
    else:
        assert found == subject._UnavailableSlot(expected)


async def test_a_regrade_whose_own_trial_ran_this_version_is_not_looked_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a trial on another version looks to the regraded trial's version."""
    source = _job()
    regraded = _trial(source, _ran(1), LATER)
    world = _World(
        monkeypatch,
        grading_purpose=REPLACE_GRADING,
        retry_of_trial_id=regraded.trial_id,
    )
    world.session = _Session((source, regraded))

    assert isinstance(await world.match(), subject._SlotCandidate)


async def test_a_trial_of_another_version_is_ambiguous_unless_a_regrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial on a different task version than the launch ran does not qualify."""
    world = _World(monkeypatch)

    assert await world.match(executed=LATER) == subject._UnavailableSlot(
        "ambiguous_execution"
    )


async def test_a_run_the_viewer_cannot_see_is_not_visible_and_builds_no_scrubber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visibility of exactly the matched trial is asked before any scrubber is built."""
    world = _World(monkeypatch, visible=False)

    assert await world.match() == subject._UnavailableSlot("not_visible")
    assert world.asked == [(world.session, world.principal, [world.trials[0].trial_id])]
    assert world.built == []


async def test_a_matched_slot_carries_its_scrubbed_configuration_and_scrubber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The candidate is the trial, its scrubbed launch settings and that scrubber."""
    world = _World(monkeypatch)

    found = await world.match()

    expected = {
        "harness": "claude-code",
        "harness_version": "1.2.3",
        "model_name": "anthropic/a",
        "model_provider": "anthropic",
        "resolved_model_name": "claude-x",
        "evaluation_config": {"note": "[redacted]"},
        "evaluation_config_digest": "sha256:" + "1" * 64,
        "launch_agent": {
            "name": "codex",
            "model_name": "openai/b",
            "kwargs": {"effort": "[redacted]"},
        },
    }
    # Review finding shown invalid: `expected` is written out and already scrubbed, so
    # a digest of the unscrubbed or any other object differs from `_digest(expected)`
    # and fails here; `_digest`'s own rule is held in the access tests, not this one.
    assert found == subject._SlotCandidate(
        world.trials[0].trial_id, expected, _digest(expected), _scrub
    )
    assert world.built == [(world.session, world.secrets, world.job.job_id)]


# ------------------------------------------------------- _check_cohort_original


def test_the_first_original_of_a_version_is_kept() -> None:
    """With no earlier run of the version, its Original is the pair to keep."""
    prepared = _prepared(baseline="a" * 64, original="<p>x</p>")

    assert subject._check_cohort_original(prepared, None) == (
        "a" * 64,
        prepared.document_sha256["original"],
    )


def test_a_later_run_with_the_same_original_keeps_it() -> None:
    """An identical raw and rendered Original is accepted and returned as is."""
    prepared = _prepared()
    first = (prepared.baseline_sha256, prepared.document_sha256["original"])

    assert subject._check_cohort_original(prepared, first) == first


@pytest.mark.parametrize("differs", ["baseline", "rendered"])
def test_a_later_run_with_another_original_refuses_the_cohort(differs: str) -> None:
    """Either a different raw baseline or a different rendered Original refuses."""
    prepared = _prepared()
    first = (prepared.baseline_sha256, prepared.document_sha256["original"])
    first = ("c" * 64, first[1]) if differs == "baseline" else (first[0], "c" * 64)

    with pytest.raises(subject._CohortRefused) as refused:
        subject._check_cohort_original(prepared, first)

    assert refused.value.reason == "original_mismatch"


# ----------------------------------------------------------- _comparison_digest


def _task(**descriptor: Any) -> RunGroupTask:
    """A launch's task holding the snapshot production captures for *descriptor*."""
    metadata = {"metadata": {"human_review": DESCRIPTOR | descriptor}}
    snapshot = review_binding(metadata, EXECUTED).snapshot
    return RunGroupTask(task_id=uuid4(), task_digest=EXECUTED, review_snapshot=snapshot)


def test_the_comparison_digest_ignores_how_candidates_are_grouped() -> None:
    """Two launches that differ only in `group_by` compare under one digest."""
    by_version, by_task = _task(group_by="task_version"), _task(group_by="task")

    assert by_version.review_snapshot["digest"] != by_task.review_snapshot["digest"]
    assert subject._comparison_digest(by_version) == subject._comparison_digest(by_task)
    assert subject._comparison_digest(_task(original="other.html")) != (
        subject._comparison_digest(by_version)
    )


@pytest.mark.parametrize("damage", ["none", "empty", "malformed", "digest"])
def test_a_launch_without_a_valid_captured_contract_has_no_digest(damage: str) -> None:
    """A missing, malformed or altered snapshot gives None, never a digest."""
    task = _task()
    snapshot = task.review_snapshot
    if damage == "none":
        task.review_snapshot = None
    elif damage == "empty":
        task.review_snapshot = {}
    elif damage == "malformed":
        task.review_snapshot = snapshot | {"contract": {"renderer": "html_revision"}}
    else:
        task.review_snapshot = snapshot | {"digest": "sha256:" + "0" * 64}

    assert subject._comparison_digest(task) is None


def test_a_valid_captured_contract_gives_a_digest_other_than_its_snapshots() -> None:
    """The digest is a comparison digest, not the snapshot's own."""
    task = _task()

    assert isinstance(subject._comparison_digest(task), str)
    assert subject._comparison_digest(task) != task.review_snapshot["digest"]


# -------------------------------------------------------------- _store_prepared


async def test_each_document_is_stored_under_its_own_columns() -> None:
    """A document's digest and size name its UTF-8 bytes, stored as text."""
    storage = _Storage()
    prepared = _prepared(original="<p>é</p>")

    columns = await subject._store_prepared(storage, prepared)

    for kind, text in prepared.documents.items():
        data = text.encode()
        assert columns[f"{kind}_digest"] == "sha256:" + hashlib.sha256(data).hexdigest()
        assert columns[f"{kind}_size"] == len(data)
        assert (data, "text/plain; charset=utf-8") in storage.puts
    assert columns["original_size"] == len("<p>é</p>".encode())


async def test_the_details_are_stored_as_json_and_the_rest_is_evidence() -> None:
    """Changes, provenance and completion are one JSON object; documents stay out."""
    storage = _Storage()
    prepared = _prepared(notices=("watch out",))

    columns = await subject._store_prepared(storage, prepared)

    details = (
        b'{"changes":{"edits":2},"completion":{"state":"finished"},'
        b'"provenance":{"by":"agent"}}'
    )
    assert storage.puts[-1] == (details, "application/json")
    assert columns["prepared_digest"] == "sha256:" + hashlib.sha256(details).hexdigest()
    assert columns["prepared_size"] == len(details)
    assert set(columns["evidence"]) == {
        "policy_version",
        "boundary",
        "boundary_evidence",
        "baseline_sha256",
        "document_sha256",
        "files",
        "notices",
    }
    assert columns["evidence"]["baseline_sha256"] == prepared.baseline_sha256
    assert columns["evidence"]["notices"] == ["watch out"]


# -------------------------------------------------------------- _prepare_cohort


class _Cohort:
    """A cohort's inventory rows, and the fakes `_prepare_cohort` reaches out to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, receipts=None) -> None:
        """Start with one contract task and no rows; the fakes answer by slot."""
        self.session = _Session(receipts=receipts)
        self.principal, self.secrets = SimpleNamespace(), SimpleNamespace()
        self.storage, self.originals = _Storage(), _Storage()
        self.lane = SimpleNamespace()
        self.trials: list[Trial] = []
        self.contract_task = _task()
        self.rows: list[_InventoryRow] = []
        self.revisions: dict[UUID, str] = {}
        self.matches: dict[UUID, Any] = {}
        self.prepared: dict[UUID, Any] = {}
        self.matched: list[tuple[Any, ...]] = []
        self.read: list[tuple[Any, ...]] = []

        async def match_slot(*args: Any) -> Any:
            """Keep the call, and answer for the slot it names."""
            self.matched.append(args)
            return self.matches[args[2].slot_id]

        async def read_artifacts(
            session: Any, principal: Any, trial_id: UUID, descriptor: Any, **kwargs: Any
        ) -> Any:
            """Keep the call, and answer for the trial it names."""
            self.read.append((session, principal, trial_id, descriptor, kwargs))
            outcome = self.prepared[trial_id]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(subject, "_match_slot", match_slot)
        monkeypatch.setattr(
            subject.human_review_artifacts,
            "prepare_trial_review_artifacts",
            read_artifacts,
        )

    def add(
        self,
        outcome: Any,
        *,
        task: RunGroupTask | None = None,
        attempt: int = 0,
        job: JobSubmission | None = None,
    ) -> _InventoryRow:
        """Add a slot whose match is *outcome*; an eligible one reads its artifacts."""
        task = task or _task()
        job = job or _job()
        slot = RunGroupAttemptSlot(slot_id=uuid4(), target_ordinal=0)
        current = RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=attempt, job_id=job.job_id
        )
        row = _InventoryRow(
            group=None,
            task=task,
            slot=slot,
            current_execution=current,
            execution=None,
            job=job,
            target=RunGroupTarget(),
            version=None,
        )
        self.rows.append(row)
        self.revisions.setdefault(task.task_id, task.task_digest)
        self.matches[slot.slot_id] = outcome
        return row

    def candidate(self, outcome: Any = None) -> subject._SlotCandidate:
        """A matched trial with its own configuration, whose artifacts are *outcome*."""
        trial_id = uuid4()
        config = {"model_name": f"model-{trial_id}"}
        self.prepared[trial_id] = outcome if outcome is not None else _prepared()
        return subject._SlotCandidate(trial_id, config, _digest(config), _scrub)

    async def run(self) -> Any:
        """Prepare the cohort as `_prepare_human_review` does."""
        return await subject._prepare_cohort(
            self.session,
            self.principal,
            self.contract_task,
            self.rows,
            self.trials,
            self.storage,
            revisions=self.revisions,
            original_storage=self.originals,
            lane_output_storage=self.lane,
            secrets=self.secrets,
        )


async def test_a_contract_whose_digest_does_not_match_refuses_the_cohort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A snapshot altered after capture refuses before any slot is read."""
    cohort = _Cohort(monkeypatch)
    snapshot = cohort.contract_task.review_snapshot
    cohort.contract_task.review_snapshot = snapshot | {"digest": "sha256:" + "0" * 64}
    cohort.add(subject._UnavailableSlot("purged"))

    with pytest.raises(subject._CohortRefused) as refused:
        await cohort.run()

    assert refused.value.reason == "invalid_contract"
    assert cohort.session.sql == [] and cohort.matched == []


async def test_a_launch_under_other_settings_or_a_replaced_revision_stays_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such a slot is left out as contract_changed and its run is never matched."""
    cohort = _Cohort(monkeypatch)
    other_settings = cohort.add(
        subject._UnavailableSlot("x"), task=_task(original="other.html")
    )
    replaced = cohort.add(subject._UnavailableSlot("x"))
    cohort.revisions[replaced.task.task_id] = LATER

    eligible, coverage, waiting = await cohort.run()

    assert eligible == [] and waiting is False
    assert coverage == [
        {
            "slot_id": str(row.slot.slot_id),
            "state": "unavailable",
            "reason": "contract_changed",
        }
        for row in (other_settings, replaced)
    ]
    assert cohort.matched == []


async def test_each_launch_is_checked_against_its_own_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runs of two versions each match the revision of their own launch's task."""
    cohort = _Cohort(monkeypatch)
    for digest in (EXECUTED, LATER):
        task = _task()
        task.task_digest = digest
        task.review_snapshot = task.review_snapshot | {"executed_task_digest": digest}
        cohort.add(cohort.candidate(), task=task)

    eligible, coverage, _ = await cohort.run()

    assert len(eligible) == 2
    assert [entry["state"] for entry in coverage] == ["eligible", "eligible"]
    assert [call[8] for call in cohort.matched] == [EXECUTED, LATER]


async def test_each_slot_is_handed_its_jobs_receipt_count_and_its_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipt read names every job once; each slot gets its own job's count."""
    first, second, none = _job(), _job(), _job()
    cohort = _Cohort(monkeypatch, receipts={first.job_id: 3, second.job_id: 5})
    rows = [
        cohort.add(subject._UnavailableSlot("purged"), job=job)
        for job in (first, second, none)
    ]
    cohort.trials = [object()]

    await cohort.run()

    [sql] = cohort.session.sql
    assert all(str(job.job_id) in sql for job in (first, second, none))
    assert [
        (call[2], call[4], call[5], call[7], call[8], call[9])
        for call in cohort.matched
    ] == [
        (row.slot, row.job, row.target, count, EXECUTED, cohort.secrets)
        for row, count in zip(rows, (3, 5, 0), strict=True)
    ]
    assert all(call[0] is cohort.session for call in cohort.matched)
    assert all(call[1] is cohort.principal for call in cohort.matched)
    assert all(
        call[3] is row.current_execution
        for call, row in zip(cohort.matched, rows, strict=True)
    )
    assert all(call[6] is cohort.trials for call in cohort.matched)


@pytest.mark.parametrize(
    "reasons, waiting",
    [
        (["purged"], False),
        (["incomplete_execution"], True),
        (["missing_artifacts", "purged"], True),
        (["purged", "unavailable"], True),
    ],
    ids=["final reason", "waiting reason", "waiting then final", "final then waiting"],
)
async def test_an_unavailable_slot_records_its_reason_and_waits_only_for_publication(
    monkeypatch: pytest.MonkeyPatch, reasons: list[str], waiting: bool
) -> None:
    """Only a publication-delay reason makes the cohort wait, wherever it falls."""
    cohort = _Cohort(monkeypatch)
    rows = [cohort.add(subject._UnavailableSlot(reason)) for reason in reasons]

    eligible, coverage, found = await cohort.run()

    assert eligible == [] and found is waiting
    assert coverage == [
        {"slot_id": str(row.slot.slot_id), "state": "unavailable", "reason": reason}
        for row, reason in zip(rows, reasons, strict=True)
    ]
    assert cohort.read == []


@pytest.mark.parametrize(
    "codes, waiting",
    [
        (["invalid_artifact"], False),
        (["unavailable_artifacts"], True),
        (["incomplete_execution", "invalid_artifact"], True),
        (["invalid_artifact", "missing_artifacts"], True),
    ],
    ids=["final code", "waiting code", "waiting then final", "final then waiting"],
)
async def test_an_artifact_error_records_its_code_and_waits_only_for_publication(
    monkeypatch: pytest.MonkeyPatch, codes: list[str], waiting: bool
) -> None:
    """A refused read leaves the slot out under the error's code."""
    cohort = _Cohort(monkeypatch)
    rows = [
        cohort.add(cohort.candidate(ReviewArtifactError(code, "refused")))
        for code in codes
    ]

    eligible, coverage, found = await cohort.run()

    assert eligible == [] and found is waiting
    assert coverage == [
        {"slot_id": str(row.slot.slot_id), "state": "unavailable", "reason": code}
        for row, code in zip(rows, codes, strict=True)
    ]


async def test_a_slot_whose_artifacts_are_not_published_yet_makes_the_cohort_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that finds nothing yet leaves the slot out and the cohort waiting."""
    cohort = _Cohort(monkeypatch)
    candidate = cohort.candidate()
    cohort.prepared[candidate.trial_id] = None
    row = cohort.add(candidate)

    eligible, coverage, waiting = await cohort.run()

    assert eligible == [] and waiting is True
    assert coverage == [
        {
            "slot_id": str(row.slot.slot_id),
            "state": "unavailable",
            "reason": "waiting_for_artifacts",
        }
    ]
    assert cohort.storage.puts == []


async def test_an_eligible_slot_keeps_its_own_sample_read_under_the_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each prepared run stores its documents and keeps its trial and configuration."""
    cohort = _Cohort(monkeypatch)
    first = cohort.candidate(_prepared(original="<p>one</p>"))
    second = cohort.candidate(_prepared(original="<p>one</p>", revised="<p>two</p>"))
    rows = [cohort.add(first, attempt=0), cohort.add(second, attempt=2)]

    eligible, coverage, waiting = await cohort.run()

    assert waiting is False
    assert coverage == [
        {"slot_id": str(row.slot.slot_id), "state": "eligible"} for row in rows
    ]
    descriptor = EffectiveHumanReview.model_validate(
        cohort.contract_task.review_snapshot["contract"]
    ).descriptor
    assert [(call[0], call[1], call[2], call[3], call[4]) for call in cohort.read] == [
        (
            cohort.session,
            cohort.principal,
            candidate.trial_id,
            descriptor,
            {
                "scrubber": _scrub,
                "storage": cohort.storage,
                "original_storage": cohort.originals,
                "lane_output_storage": cohort.lane,
            },
        )
        for candidate in (first, second)
    ]
    assert len({sample["sample_id"] for sample in eligible}) == 2
    assert len(cohort.storage.puts) == 8 and cohort.originals.puts == []
    for sample, row, candidate, attempt, revised in zip(
        eligible,
        rows,
        (first, second),
        (0, 2),
        ("<p>new</p>", "<p>two</p>"),
        strict=True,
    ):
        assert isinstance(sample["sample_id"], UUID)
        assert sample["sample_id"] not in (row.slot.slot_id, candidate.trial_id)
        assert sample["slot_id"] == row.slot.slot_id
        assert sample["trial_id"] == candidate.trial_id
        assert sample["job_id"] == row.job.job_id
        assert sample["attempt_number"] == attempt
        assert sample["configuration"] == candidate.configuration
        assert sample["configuration_digest"] == candidate.configuration_digest
        assert sample["revised_digest"] == (
            "sha256:" + hashlib.sha256(revised.encode()).hexdigest()
        )


async def test_two_runs_of_one_version_with_different_originals_refuse_the_cohort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Original of one version must be the same across all of its runs."""
    cohort = _Cohort(monkeypatch)
    cohort.add(cohort.candidate(_prepared(baseline="a" * 64)))
    cohort.add(cohort.candidate(_prepared(baseline="b" * 64)))

    with pytest.raises(subject._CohortRefused) as refused:
        await cohort.run()

    assert refused.value.reason == "original_mismatch"


async def test_runs_of_different_versions_may_have_different_originals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each version is checked against its own runs, so changed inputs still compare."""
    cohort = _Cohort(monkeypatch)
    for digest, baseline in ((EXECUTED, "a" * 64), (LATER, "b" * 64)):
        task = _task()
        task.task_digest = digest
        task.review_snapshot = task.review_snapshot | {"executed_task_digest": digest}
        cohort.add(cohort.candidate(_prepared(baseline=baseline)), task=task)

    eligible, _, _ = await cohort.run()

    assert len(eligible) == 2
