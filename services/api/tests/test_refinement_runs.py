"""Which traced run a refinement job may read, and what the app tells it (STA-1420)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from google.auth.exceptions import RefreshError
from google_identity_support import JOB, SERVICE
from refinement_store_support import NOW, OWNER, Store
from test_internal_refinement import (
    FIRST,
    KEY,
    OTHER_KEY,
    SECOND,
    SECOND_WORKFLOW,
    STRANGER,
    THEIRS,
    WORKFLOW,
    _asked,
    _code,
    _sha256,
)
from test_internal_refinement import bucket as bucket  # noqa: F401 -- fixture
from test_internal_refinement import call as call  # noqa: F401 -- fixture
from test_internal_refinement import github as github  # noqa: F401 -- fixture
from test_internal_refinement import inactive as inactive  # noqa: F401 -- fixture
from test_internal_refinement import store as store  # noqa: F401 -- fixture

from ge_api.db.tables import (
    RefinementJob,
    RefinementRound,
    TraceFolder,
    TraceRun,
    TraceSession,
)

LANE, FOLDER = "tests", "2026-12-22-101500-5f2c9a1e"
ENDED = {"run": {"lane": LANE, "folder": FOLDER}}
OF_JOB = f"/jobs/{FIRST}/run"
LEAD, HELPER = UUID(int=61), UUID(int=62)
STEPS = f"users/{OWNER}/workflows/{WORKFLOW}/{LANE}/{FOLDER}/live/"


def _sent(moment: datetime) -> str:
    """A time as the answer writes it."""
    return moment.isoformat().replace("+00:00", "Z")


def _run(number: int, workflow_id: UUID = WORKFLOW, **changed: Any) -> TraceRun:
    """One ended run of a workflow, *changed*."""
    named = {
        "lane": LANE,
        "folder": f"{FOLDER}{number}",
        "ended_at": NOW - timedelta(hours=1),
    }
    return TraceRun(
        run_id=UUID(int=40 + number),
        workflow_id=workflow_id,
        name=f"run {number}",
        started_at=NOW - timedelta(hours=2),
        last_event_at=NOW - timedelta(hours=1),
        **(named | changed),
    )


def _session(session_id: UUID, run: TraceRun, **changed: Any) -> TraceSession:
    """One session of *run*, *changed*."""
    stored = {
        "cli": "claude",
        "cli_session_id": f"cli-{session_id.int}",
        "parent_cli_session_id": None,
        "seat": None,
        "model_name": None,
        "last_batch": 1,
        "step_count": 1,
        "started_at": run.started_at,
        "last_event_at": run.last_event_at,
        "ended_at": None,
        "se_key_prefix": "ge-sk-prefix",
    }
    return TraceSession(session_id=session_id, run_id=run.run_id, **(stored | changed))


@pytest.fixture
def ended(store: Store) -> TraceRun:
    """The workflow's ended run with two sessions, beside one whose name goes on."""
    run, longer = _run(1, folder=FOLDER), _run(2)
    store.rows += [
        run,
        longer,
        _session(
            LEAD, run, seat="lead", model_name="m-1", last_batch=12, step_count=340
        ),
        _session(
            HELPER,
            run,
            parent_cli_session_id=f"cli-{LEAD.int}",
            started_at=run.started_at + timedelta(minutes=1),
            ended_at=run.ended_at,
        ),
        _session(UUID(int=63), longer),
    ]
    return run


def _delete_workflow(store: Store) -> None:
    """Delete the workflow as the database does: its runs go, and what named either
    names nothing."""
    store.rows = [
        row
        for row in store.rows
        if not isinstance(row, (TraceFolder, TraceRun, TraceSession))
        or getattr(row, "workflow_id", getattr(row, "folder_id", None)) != WORKFLOW
    ]
    for round_ in store.of(RefinementRound):
        round_.workflow_id = None
    for job in store.of(RefinementJob):
        job.trace_run_id = None


async def test_a_job_gets_the_run_it_was_admitted_for_and_no_other(ended, bucket, call):
    """The folder and the sessions come from the admission, whatever the job sends."""
    assert (await call("/jobs", _asked(**ENDED))).status_code == 200
    other = {"lane": LANE, "folder": f"{FOLDER}2", "run_id": str(UUID(int=42))}
    for body in (None, other, {"run": other}):
        answer = await call(OF_JOB, body, account=JOB, key=KEY)
        assert answer.status_code == 200
        assert answer.headers["cache-control"] == "no-store"
        told = answer.json()
        assert told.pop("storage") == {
            "bucket": "runs-bucket",
            "folder": STEPS,
            "token": f"ya29.lent-{len(bucket.lent)}",
            "expires_at": _sent(NOW + timedelta(hours=1)),
        }
        assert told == {
            "lane": LANE,
            "folder": FOLDER,
            "started_at": _sent(NOW - timedelta(hours=2)),
            "ended_at": _sent(NOW - timedelta(hours=1)),
            "sessions": [
                {
                    "session_id": str(LEAD),
                    "cli": "claude",
                    "cli_session_id": "cli-61",
                    "parent_cli_session_id": None,
                    "seat": "lead",
                    "model_name": "m-1",
                    "step_count": 340,
                    "last_batch": 12,
                    "ended_at": None,
                },
                {
                    "session_id": str(HELPER),
                    "cli": "claude",
                    "cli_session_id": "cli-62",
                    "parent_cli_session_id": "cli-61",
                    "seat": None,
                    "model_name": None,
                    "step_count": 1,
                    "last_batch": 1,
                    "ended_at": _sent(NOW - timedelta(hours=1)),
                },
            ],
        }
    assert bucket.lent == [STEPS] * 3


async def test_the_service_may_not_read_a_run(ended, bucket, call):
    """It speaks for every job elsewhere; here even a job's key does not let it in."""
    await call("/jobs", _asked(**ENDED))
    for key in (None, KEY):
        refused = await call(OF_JOB, account=SERVICE, key=key)
        assert (refused.status_code, refused.json()["detail"]) == (
            403,
            "only a job may ask this",
        )
    assert bucket.lent == []


@pytest.mark.parametrize("key", [OTHER_KEY, "", None, _sha256(KEY)])
async def test_a_job_cannot_read_another_jobs_run(ended, bucket, call, key):
    """All jobs share one Google account, so only the key tells them apart."""
    await call("/jobs", _asked(**ENDED))
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", second)).status_code == 200
    refused = await call(OF_JOB, account=JOB, key=key)
    assert (refused.status_code, refused.json()["detail"]) == (404, "no such job")
    # The second job's own key opens its own row, which names no run.
    own = await call(f"/jobs/{SECOND}/run", account=JOB, key=OTHER_KEY)
    assert _code(own) == (409, "no_run")
    assert bucket.lent == []


def _finish(store: Store, inactive: set[str]) -> None:
    """The job ended."""
    store.of(RefinementJob)[0].ended_at = NOW


def _delete(store: Store, inactive: set[str]) -> None:
    """The owner deleted the workflow."""
    _delete_workflow(store)


def _close(store: Store, inactive: set[str]) -> None:
    """The same between the two reads of one look, so the job still names its run."""
    folder = next(row for row in store.of(TraceFolder) if row.folder_id == WORKFLOW)
    folder.owner_id, folder.former_owner_id = None, OWNER


def _deactivate(store: Store, inactive: set[str]) -> None:
    """The owner's account was closed."""
    inactive.add(OWNER)


Change = Callable[[Store, set[str]], None]
CHANGES = pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (_finish, (409, "job_ended")),
        (_delete, (409, "workflow_deleted")),
        (_close, (409, "workflow_deleted")),
        (_deactivate, (403, "user_inactive")),
    ],
)


@CHANGES
async def test_a_job_reads_only_while_all_of_it_holds(
    store, ended, bucket, inactive, call, change: Change, refusal
):
    """An ended job, a deleted workflow or a closed account opens nothing."""
    await call("/jobs", _asked(**ENDED))
    change(store, inactive)
    assert _code(await call(OF_JOB, account=JOB, key=KEY)) == refusal
    assert bucket.lent == []


@CHANGES
async def test_no_token_leaves_when_that_changed_while_google_answered(
    store, ended, bucket, inactive, call, change: Change, refusal
):
    """Nobody can end a storage token, so the app looks once more before it goes out."""
    await call("/jobs", _asked(**ENDED))
    bucket.meanwhile = lambda: change(store, inactive)
    refused = await call(OF_JOB, account=JOB, key=KEY)
    assert _code(refused) == refusal
    assert (bucket.lent, "ya29" in refused.text) == ([STEPS], False)


async def test_no_connection_is_held_while_google_answers(store, ended, bucket, call):
    """A slow answer from Google would otherwise take the pool from every request."""
    await call("/jobs", _asked(**ENDED))
    held: list[bool] = []
    bucket.meanwhile = lambda: held.append(store.connected)
    assert (await call(OF_JOB, account=JOB, key=KEY)).status_code == 200
    assert held == [False]


@pytest.mark.parametrize(
    ("changed", "refusal"),
    [
        ({"run": {"lane": LANE, "folder": f"{FOLDER}9"}}, (409, "run_missing")),
        ({"run": {"lane": "other", "folder": FOLDER}}, (409, "run_missing")),
        ({"run": {"lane": LANE, "folder": f"{FOLDER}3"}}, (409, "run_missing")),
        ({"run": {"lane": LANE, "folder": f"{FOLDER}4"}}, (409, "run_missing")),
        ({"run": {"lane": LANE, "folder": f"{FOLDER}5"}}, (409, "run_not_ended")),
        ({"run": {"lane": LANE, "folder": f"{FOLDER}6"}}, (409, "run_missing")),
    ],
    ids=[
        "no-such-folder",
        "other-lane",
        "my-other-workflow",
        "a-strangers",
        "going",
        "collected-of-a-strangers-job",
    ],
)
async def test_a_job_is_not_admitted_for_a_run_it_may_not_read(
    store, ended, github, call, changed, refusal
):
    """It is refused before GitHub is asked or a machine starts, and nothing is kept."""
    store.rows += [
        _run(3, SECOND_WORKFLOW),
        _run(4, THEIRS),
        _run(5, ended_at=None),
        _run(6, source_workflow_id=THEIRS),
    ]
    assert _code(await call("/jobs", _asked(**changed))) == refusal
    assert store.of(RefinementRound) + store.of(RefinementJob) == []
    assert github.asked == []


async def test_a_run_that_goes_on_after_the_admission_is_still_read(store, ended, call):
    """The end is checked once: the job is told that the run goes on, and the service's
    repeated ask gets its first answer."""
    first = await call("/jobs", _asked(**ENDED))
    ended.ended_at = None
    answer = await call(OF_JOB, account=JOB, key=KEY)
    assert (answer.status_code, answer.json()["ended_at"]) == (200, None)
    again = await call("/jobs", _asked(**ENDED))
    assert (again.status_code, again.json()) == (200, first.json())
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY), **ENDED)
    assert _code(await call("/jobs", second)) == (409, "run_not_ended")


async def test_a_run_that_goes_on_while_github_answers_admits_no_job(
    store, ended, github, call
):
    """The look after GitHub's answer decides."""

    def goes_on() -> None:
        """Its agents came back."""
        ended.ended_at = None

    github.meanwhile = goes_on
    assert _code(await call("/jobs", _asked(**ENDED))) == (409, "run_not_ended")
    assert store.of(RefinementRound) + store.of(RefinementJob) == []


async def test_the_same_job_with_another_run_is_refused(store, ended, call):
    """The run is part of what a job was admitted for, also when either names none."""
    first = await call("/jobs", _asked(**ENDED))
    assert (await call("/jobs", _asked(**ENDED))).json() == first.json()
    without = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", without)).status_code == 200
    longer = {"run": {"lane": LANE, "folder": f"{FOLDER}2"}}
    missing = {"run": {"lane": LANE, "folder": f"{FOLDER}9"}}
    for asked in (
        _asked(),
        _asked(**longer),
        _asked(**missing),
        without | ENDED,
        without | missing,
    ):
        assert _code(await call("/jobs", asked)) == (409, "job_taken"), asked
    assert (await call("/jobs", without)).status_code == 200
    _delete_workflow(store)
    again = await call("/jobs", _asked(**ENDED))
    assert (again.status_code, again.json()) == (200, first.json())


async def test_a_run_deleted_as_its_job_is_stored_is_named(store, ended, call):
    """The owner may delete the workflow between the last look and the write."""
    without = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", without)).status_code == 200
    store.broken = "fk_refinement_jobs_trace_run_id"
    assert _code(await call("/jobs", _asked(**ENDED))) == (409, "run_missing")
    assert [job.job_id for job in store.of(RefinementJob)] == [SECOND]


async def test_an_app_that_keeps_its_own_files_says_so(ended, bucket, call):
    """No token opens this machine's disk."""
    await call("/jobs", _asked(**ENDED))
    bucket.on_disk = True
    refused = await call(OF_JOB, account=JOB, key=KEY)
    assert _code(refused) == (503, "no_bucket")


async def test_google_failing_is_told_apart_from_a_refusal(ended, bucket, call, caplog):
    """The job may ask again, and the log says which job and why."""
    await call("/jobs", _asked(**ENDED))

    def fails() -> None:
        """Google's token service refuses."""
        raise RefreshError("the metadata server is away")

    bucket.meanwhile = fails
    answer = await call(OF_JOB, account=JOB, key=KEY)
    assert (answer.status_code, answer.json()["detail"]) == (
        502,
        "Google did not answer",
    )
    (line,) = [r.getMessage() for r in caplog.records if "storage token" in r.msg]
    assert str(FIRST) in line and "the metadata server is away" in line


@pytest.mark.parametrize("named", [{"lane": LANE}, {"folder": FOLDER}, {}, "x"])
async def test_a_run_is_named_whole(store, ended, call, named):
    """Half a name is a mistake, not a job without a run."""
    assert (await call("/jobs", _asked(run=named))).status_code == 422
    assert store.of(RefinementJob) == []


async def test_a_strangers_ask_names_no_run_of_the_owner(store, ended, call):
    """The workflow must be the person's own before the run is looked for."""
    refused = await call("/jobs", _asked(user_id=STRANGER, **ENDED))
    assert _code(refused) == (404, "workflow_missing")
