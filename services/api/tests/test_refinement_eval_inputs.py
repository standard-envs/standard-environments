"""Job-scoped eval-inputs run metadata endpoint (STA-1877)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest
from google_identity_support import JOB, SERVICE
from refinement_store_support import NOW, OWNER, Store
from test_internal_refinement import (
    FIRST,
    KEY,
    OTHER_KEY,
    ROUND,
    SECOND,
    SECOND_WORKFLOW,
    SOURCE,
    THEIRS,
    WORKFLOW,
    _code,
    _sha256,
)
from test_internal_refinement import bucket as bucket  # noqa: F401 -- fixture
from test_internal_refinement import call as call  # noqa: F401 -- fixture
from test_internal_refinement import github as github  # noqa: F401 -- fixture
from test_internal_refinement import inactive as inactive  # noqa: F401 -- fixture
from test_internal_refinement import store as store  # noqa: F401 -- fixture

from ge_api.db.tables import (
    DataRemoval,
    RefinementJob,
    RefinementJobRole,
    RefinementRound,
    TraceFolder,
    TraceRun,
)

LANE = "web"
OTHER_LANE = "api"
RUN_A, RUN_B, RUN_OTHER_LANE, RUN_ACTIVE = (UUID(int=n) for n in range(101, 105))
RUN_OTHER_WF, RUN_STRANGER, RUN_COLLECTED = (UUID(int=n) for n in range(105, 108))
FOLDER_A = "2026-12-20-120000-12345678"
FOLDER_B = "2026-12-20-140000-87654321"
PATH = f"/jobs/{FIRST}/eval-inputs"
OFFSET_PLUS_2 = timezone(timedelta(hours=2))


def _iso_utc(moment: datetime) -> str:
    """Format *moment* as canonical UTC ISO 8601 matching FastAPI output."""
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _seed_job(
    store: Store,
    *,
    job_id: UUID = FIRST,
    round_id: UUID = ROUND,
    lane: str = LANE,
    may_write: bool = False,
    roles: tuple[str, ...] = ("builder",),
    key: str = KEY,
    workflow_id: UUID | None = WORKFLOW,
    ended_at: datetime | None = None,
    admitted_at: datetime = NOW,
) -> RefinementJob:
    """Insert an admitted round, job, and role rows directly into *store*."""
    round_row = RefinementRound(
        round_id=round_id,
        workflow_id=workflow_id,
        user_id=OWNER,
        lane=lane,
        source_id=SOURCE,
        github_repo_id=1,
        full_name="owner/project",
        folder="",
        commit_sha="a" * 40,
        created_at=NOW,
    )
    job = RefinementJob(
        job_id=job_id,
        round_id=round_id,
        organization_id=None,
        machine_type="n2-standard-4",
        batch_job=f"eval-{job_id}",
        region="us-east1",
        disk_gib=100,
        external_ip=False,
        may_write=may_write,
        key_sha256=_sha256(key),
        trace_run_id=None,
        admitted_at=admitted_at,
        ended_at=ended_at,
    )
    store.rows += [round_row, job]
    for role in roles:
        store.rows.append(
            RefinementJobRole(
                job_id=job_id,
                role=role,
                cli="codex",
                model="gpt-6-luna",
                cli_model="gpt-6-luna",
                credential_id=UUID(int=900),
                created_at=NOW,
            )
        )
    return job


def _seed_run(
    run_id: UUID,
    *,
    workflow_id: UUID = WORKFLOW,
    lane: str = LANE,
    folder: str = FOLDER_A,
    started_at: datetime | None = None,
    ended_at: datetime | None = NOW - timedelta(hours=1),
    source_workflow_id: UUID | None = None,
    source_url: str | None = "https://github.com/owner/project/commit/" + "b" * 40,
) -> TraceRun:
    """Build one TraceRun row with optional non-UTC timestamps or source URL."""
    start = started_at or (NOW - timedelta(hours=2))
    return TraceRun(
        run_id=run_id,
        workflow_id=workflow_id,
        lane=lane,
        name=f"run-{run_id.int}",
        folder=folder,
        source_url=source_url,
        source_workflow_id=source_workflow_id,
        started_at=start,
        last_event_at=ended_at or start,
        ended_at=ended_at,
    )


def _selector(
    run_id: UUID = RUN_A, lane: str = LANE, folder: str = FOLDER_A
) -> dict[str, str]:
    """Build one selector dict for the eval-inputs request body."""
    return {"run_id": str(run_id), "lane": lane, "folder": folder}


async def test_eval_job_reads_verified_run_metadata_with_six_null_historical_fields(
    store: Store, call: Any
) -> None:
    """Return owner, workflow, UTC run instants, and explicit null historical fields."""
    _seed_job(store, lane=LANE, roles=("builder",))
    start_a = datetime(2026, 12, 20, 14, 0, 0, tzinfo=OFFSET_PLUS_2)
    end_a = datetime(2026, 12, 20, 15, 0, 0, tzinfo=OFFSET_PLUS_2)
    start_b = datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)
    end_b = datetime(2026, 12, 20, 15, 30, 0, tzinfo=UTC)
    store.rows += [
        _seed_run(RUN_A, folder=FOLDER_A, started_at=start_a, ended_at=end_a),
        _seed_run(RUN_B, folder=FOLDER_B, started_at=start_b, ended_at=end_b),
    ]
    body = {
        "runs": [_selector(RUN_A, LANE, FOLDER_A), _selector(RUN_B, LANE, FOLDER_B)]
    }
    answer = await call(PATH, body, account=JOB, key=KEY)
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    assert answer.json() == {
        "owner_id": OWNER,
        "workflow_id": str(WORKFLOW),
        "runs": [
            {
                "run_id": str(RUN_A),
                "lane": LANE,
                "folder": FOLDER_A,
                "started_at": _iso_utc(start_a),
                "ended_at": _iso_utc(end_a),
                "work_repository_id": None,
                "work_repo": None,
                "initial_checkout": None,
                "captured_at": None,
                "board_snapshot_ref": None,
                "sanitized_state_pack_id": None,
                "sanitized_state_pack_revision": None,
            },
            {
                "run_id": str(RUN_B),
                "lane": LANE,
                "folder": FOLDER_B,
                "started_at": _iso_utc(start_b),
                "ended_at": _iso_utc(end_b),
                "work_repository_id": None,
                "work_repo": None,
                "initial_checkout": None,
                "captured_at": None,
                "board_snapshot_ref": None,
                "sanitized_state_pack_id": None,
                "sanitized_state_pack_revision": None,
            },
        ],
    }


async def test_eval_job_returns_explicitly_recorded_run_eval_inputs(
    store: Store, call: Any
) -> None:
    """Return recorded repo, commit, capture time and state pack from the run."""
    _seed_job(store, lane=LANE, roles=("builder",))
    captured = datetime(2026, 12, 20, 13, 30, 0, tzinfo=OFFSET_PLUS_2)
    board_ref = UUID(int=777)
    run = _seed_run(RUN_A, folder=FOLDER_A)
    run.eval_inputs = {
        "work_repository_id": 42,
        "work_repo": "acme/shop",
        "initial_checkout": "c" * 40,
        "captured_at": captured.isoformat(),
        "board_snapshot_ref": str(board_ref),
        "sanitized_state_pack_id": "shop-opening",
        "sanitized_state_pack_revision": "d" * 64,
    }
    store.rows.append(run)
    answer = await call(
        PATH, {"runs": [_selector(RUN_A, LANE, FOLDER_A)]}, account=JOB, key=KEY
    )
    assert answer.status_code == 200
    (returned,) = answer.json()["runs"]
    assert returned["work_repository_id"] == 42
    assert returned["work_repo"] == "acme/shop"
    assert returned["initial_checkout"] == "c" * 40
    assert returned["captured_at"] == _iso_utc(captured)
    assert returned["board_snapshot_ref"] == str(board_ref)
    assert returned["sanitized_state_pack_id"] == "shop-opening"
    assert returned["sanitized_state_pack_revision"] == "d" * 64


async def test_full_eval_and_master_eval_jobs_read_common_lane_runs(
    store: Store, call: Any
) -> None:
    """Allow full multi-role eval jobs and lane-less master eval jobs on one lane."""
    _seed_job(
        store,
        job_id=FIRST,
        round_id=ROUND,
        lane="",
        roles=("builder", "solver", "judge", "review"),
    )
    store.rows += [
        _seed_run(RUN_A, lane=OTHER_LANE, folder=FOLDER_A),
        _seed_run(RUN_B, lane=OTHER_LANE, folder=FOLDER_B),
    ]
    body = {
        "runs": [
            _selector(RUN_A, OTHER_LANE, FOLDER_A),
            _selector(RUN_B, OTHER_LANE, FOLDER_B),
        ]
    }
    answer = await call(PATH, body, account=JOB, key=KEY)
    assert answer.status_code == 200
    assert [row["run_id"] for row in answer.json()["runs"]] == [str(RUN_A), str(RUN_B)]


async def test_auth_caller_and_job_key_boundaries(store: Store, call: Any) -> None:
    """Refuse the service account, wrong keys, empty keys, and unknown jobs."""
    _seed_job(store)
    store.rows.append(_seed_run(RUN_A))
    body = {"runs": [_selector()]}
    service = await call(PATH, body, account=SERVICE, key=KEY)
    assert (service.status_code, service.json()["detail"]) == (
        403,
        "only a job may ask this",
    )
    for bad_key in (OTHER_KEY, "", None):
        refused = await call(PATH, body, account=JOB, key=bad_key)
        assert (refused.status_code, refused.json()["detail"]) == (404, "no such job")
        assert refused.headers["cache-control"] == "no-store"
    unknown = await call(f"/jobs/{SECOND}/eval-inputs", body, account=JOB, key=KEY)
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "no such job")


@pytest.mark.parametrize(
    ("roles", "may_write"),
    [
        (("planner",), False),
        (("builder",), True),
        ((), False),
        (("planner", "builder"), False),
        (("solver", "judge"), False),
    ],
    ids=[
        "planner",
        "writable-builder",
        "no-roles",
        "planner-and-builder",
        "no-builder",
    ],
)
async def test_non_eval_jobs_are_refused(
    store: Store, call: Any, roles: tuple[str, ...], may_write: bool
) -> None:
    """Only read-only eval jobs carrying a builder role may call eval-inputs."""
    _seed_job(store, roles=roles, may_write=may_write)
    store.rows.append(_seed_run(RUN_A))
    refused = await call(PATH, {"runs": [_selector()]}, account=JOB, key=KEY)
    assert _code(refused) == (403, "no-access")
    assert refused.headers["cache-control"] == "no-store"


async def test_job_owner_and_workflow_state_refusals(
    store: Store, inactive: set[str], call: Any
) -> None:
    """Refuse ended, expired, inactive-owner, deleted-workflow, and unowned jobs."""
    job = _seed_job(store)
    store.rows.append(_seed_run(RUN_A))
    body = {"runs": [_selector()]}

    job.ended_at = NOW
    assert _code(await call(PATH, body, account=JOB, key=KEY)) == (409, "job_ended")
    job.ended_at = None

    job.admitted_at = NOW.replace(year=2000)
    assert _code(await call(PATH, body, account=JOB, key=KEY)) == (409, "job_ended")
    job.admitted_at = NOW

    inactive.add(OWNER)
    assert _code(await call(PATH, body, account=JOB, key=KEY)) == (403, "user_inactive")
    inactive.clear()

    round_row = store.of(RefinementRound)[0]
    round_row.workflow_id = None
    assert _code(await call(PATH, body, account=JOB, key=KEY)) == (
        409,
        "workflow_deleted",
    )
    round_row.workflow_id = WORKFLOW

    folder = next(row for row in store.of(TraceFolder) if row.folder_id == WORKFLOW)
    folder.owner_id = "someone-else"
    assert _code(await call(PATH, body, account=JOB, key=KEY)) == (
        404,
        "workflow_missing",
    )


async def test_lane_scope_and_pending_lane_removals(store: Store, call: Any) -> None:
    """Enforce admitted lane, single-lane master selection, and lane-deleting blocks."""
    _seed_job(store, lane=LANE)
    store.rows += [
        _seed_run(RUN_A, lane=LANE, folder=FOLDER_A),
        _seed_run(RUN_OTHER_LANE, lane=OTHER_LANE, folder=FOLDER_B),
    ]
    # Wrong lane for lane-scoped eval job.
    wrong = await call(
        PATH,
        {"runs": [_selector(RUN_OTHER_LANE, OTHER_LANE, FOLDER_B)]},
        account=JOB,
        key=KEY,
    )
    assert _code(wrong) == (403, "no-access")

    # Deleting an unrelated lane does not block a lane-scoped eval job.
    removal = DataRemoval(
        removal_id=UUID(int=801),
        scope="lane",
        owner_id=OWNER,
        workflow_id=WORKFLOW,
        lane=OTHER_LANE,
        remove_at=NOW,
        created_at=NOW,
    )
    store.rows.append(removal)
    assert (
        await call(PATH, {"runs": [_selector()]}, account=JOB, key=KEY)
    ).status_code == 200

    # Deleting the admitted lane blocks it with 409 lane_deleting.
    removal.lane = LANE
    assert _code(await call(PATH, {"runs": [_selector()]}, account=JOB, key=KEY)) == (
        409,
        "lane_deleting",
    )

    # Master job (empty lane): mixed lanes refused 403; any open lane removal -> 409.
    store.of(RefinementRound)[0].lane = ""
    mixed = await call(
        PATH,
        {
            "runs": [
                _selector(RUN_A, LANE, FOLDER_A),
                _selector(RUN_OTHER_LANE, OTHER_LANE, FOLDER_B),
            ]
        },
        account=JOB,
        key=KEY,
    )
    assert _code(mixed) == (403, "no-access")

    removal.lane = OTHER_LANE
    master_blocked = await call(PATH, {"runs": [_selector()]}, account=JOB, key=KEY)
    assert _code(master_blocked) == (409, "lane_deleting")


@pytest.mark.parametrize(
    ("selectors", "expected"),
    [
        ([_selector(UUID(int=999), LANE, FOLDER_A)], (409, "run_missing")),
        ([_selector(RUN_A, LANE, "wrong-folder")], (409, "run_missing")),
        ([_selector(RUN_OTHER_LANE, LANE, FOLDER_B)], (409, "run_missing")),
        ([_selector(RUN_OTHER_WF, LANE, FOLDER_A)], (409, "run_missing")),
        ([_selector(RUN_STRANGER, LANE, FOLDER_A)], (409, "run_missing")),
        ([_selector(RUN_COLLECTED, LANE, FOLDER_A)], (409, "run_missing")),
        ([_selector(RUN_ACTIVE, LANE, FOLDER_B)], (409, "run_not_ended")),
        (
            [_selector(RUN_A, LANE, FOLDER_A), _selector(RUN_ACTIVE, LANE, FOLDER_B)],
            (409, "run_not_ended"),
        ),
        (
            [
                _selector(RUN_ACTIVE, LANE, FOLDER_B),
                _selector(RUN_OTHER_WF, LANE, FOLDER_A),
            ],
            (409, "run_missing"),
        ),
    ],
    ids=[
        "unknown-id",
        "wrong-folder",
        "wrong-lane-on-row",
        "other-owned-workflow",
        "strangers-workflow",
        "collected-job-run",
        "active-run",
        "mixed-ended-and-active-no-partials",
        "missing-outranks-active",
    ],
)
async def test_run_matching_and_ended_refusals_return_no_partial_results(
    store: Store, call: Any, selectors: list[dict[str, str]], expected: tuple[int, str]
) -> None:
    """Refuse missing, foreign, collected, mismatched, or active runs; no partials."""
    _seed_job(store, lane=LANE)
    store.rows += [
        _seed_run(RUN_A, lane=LANE, folder=FOLDER_A),
        _seed_run(RUN_OTHER_LANE, lane=OTHER_LANE, folder=FOLDER_B),
        _seed_run(RUN_ACTIVE, lane=LANE, folder=FOLDER_B, ended_at=None),
        _seed_run(
            RUN_OTHER_WF, workflow_id=SECOND_WORKFLOW, lane=LANE, folder=FOLDER_A
        ),
        _seed_run(RUN_STRANGER, workflow_id=THEIRS, lane=LANE, folder=FOLDER_A),
        _seed_run(
            RUN_COLLECTED,
            lane=LANE,
            folder=FOLDER_A,
            source_workflow_id=SECOND_WORKFLOW,
        ),
    ]
    refused = await call(PATH, {"runs": selectors}, account=JOB, key=KEY)
    assert _code(refused) == expected
    assert "runs" not in refused.json()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"runs": []},
        {"runs": [_selector(RUN_A, LANE, FOLDER_A), _selector(RUN_A, LANE, FOLDER_B)]},
        {"runs": [_selector(RUN_A, LANE, FOLDER_A), _selector(RUN_B, LANE, FOLDER_A)]},
        {"runs": [_selector()], "owner_id": OWNER},
        {"runs": [_selector()], "workflow_id": str(WORKFLOW)},
        {"runs": [{**_selector(), "initial_checkout": "a" * 40}]},
        {"runs": [{"run_id": "not-a-uuid", "lane": LANE, "folder": FOLDER_A}]},
        {"runs": [{"run_id": str(RUN_A), "lane": "", "folder": FOLDER_A}]},
    ],
    ids=[
        "missing-runs",
        "empty-runs",
        "duplicate-run-id",
        "duplicate-lane-folder",
        "extra-owner-id",
        "extra-workflow-id",
        "extra-selector-field",
        "bad-uuid",
        "empty-lane",
    ],
)
async def test_request_schema_is_strict(
    store: Store, call: Any, payload: dict[str, Any]
) -> None:
    """Reject empty, duplicate, malformed, or extra-field payloads with 422."""
    _seed_job(store)
    store.rows.append(_seed_run(RUN_A))
    answer = await call(PATH, payload, account=JOB, key=KEY)
    assert answer.status_code == 422
