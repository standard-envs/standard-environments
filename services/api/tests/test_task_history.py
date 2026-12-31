"""Check the evidence boundary using the two shapes written by RewardKit."""

import pytest

from ge_api.services.history_score import history_score
from ge_cli_core.job_history import job_trials
from ge_core.storage_stream import CorruptObject


def test_history_is_limited_to_direct_job_children():
    """A copied result in an artifact must never create another round."""
    paths = [
        "jobs/j/a/result.json",
        "jobs/j/b/verifier/reward.json",
        "jobs/j/a/artifacts/nested/result.json",
        "jobs/j/result.json",
        "jobs/j/a/agent/lead/trajectory.json",
        "jobs/other/t/lock.json",
        "jobs/partial/t/agent/member/trajectory.json",
        "jobs/other/t/verifier/reward-details.json",
        "tests/x/result.json",
    ]
    assert job_trials(paths) == {"j": ("a", "b"), "other": ("t",), "partial": ("t",)}


def test_round_sum():
    """Sum rubric dimensions once, even with several criteria per dimension."""
    values = dict(closeout=1, communication=1, initialization=0, quality=1, shutdown=1)
    details = {
        name: {"score": value, "criteria": [{"value": 1}, {"value": 0}]}
        for name, value in values.items()
    }
    assert history_score(values, details, None) == (4, 5)
    assert history_score({"reward": 0.3333, "findings": 12}, {}, None) == (0.3333, 1)
    assert history_score({"found": 2, "missed": 3}, {}, None) is None
    assert history_score({"x": 0}, {"x": {"score": 0}}, None) == (0, 1)


def test_weighted_points():
    """Both snapshot and grouped RewardKit evidence carry original point weights."""
    rows = [
        {"group": "quality", "weight": 75, "value": 0.5},
        {"group": "review", "weight": 25, "value": 1},
    ]
    values = {"quality": 0.5, "review": 1, "reward": 0.625}
    details = {
        str(r["group"]): {"components": [{"detail": {"criteria": [r]}}]} for r in rows
    }
    assert history_score(values, {}, rows) == (62.5, 100)
    assert history_score(values, details, None) == (62.5, 100)
    assert history_score({**values, "reward": 0.8}, details, None) is None
    assert history_score({}, details, None) is None
    assert history_score({"quality": 0.5, "review": 1}, details, None) is None


async def test_job_projection_keeps_grade_lineage_and_drops_copied_cost():
    """Two trials in one job must not expose each other's artifacts."""
    import json
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.task_history import read_attempt
    from ge_core.layer_manifest import LayerEntry, decode_layer_manifest, digest_bytes

    source = str(uuid4())
    documents = {
        "result.json": {
            "id": str(uuid4()),
            "finished_at": "2026-12-21T01:00:00Z",
            "agent_result": {"cost_usd": 11.4},
            "step_results": [
                {
                    "name": "solve",
                    "agent_result": {"cost_usd": 11.4, "n_output_tokens": 400},
                    "verifier_result": {"rewards": {"x": 1}},
                }
            ],
            "verifier_result": {"rewards": {"x": 1}},
        },
        "verifier/reward-details.json": {"x": {"score": 1}},
        "lock.json": {"source_trial": {"action": "regrade", "trial_id": source}},
    }
    storage = AsyncMock()
    blobs = {
        digest_bytes(json.dumps(v).encode()): json.dumps(v).encode()
        for v in documents.values()
    }
    storage.get_prefix.side_effect = lambda key, _size: blobs[key]
    entries = [
        LayerEntry("jobs/j/first/" + path, digest_bytes(data), len(data), mode=0o644)
        for path, value in documents.items()
        if (data := json.dumps(value).encode())
    ]
    entries.append(
        LayerEntry("jobs/j/second/result.json", digest_bytes(b"{}"), 2, mode=0o644)
    )
    attempt = await read_attempt(storage, entries, "j", "first", ("first", "second"))
    assert attempt.evidence.authority == "legacy_unverified"
    assert attempt.evidence.reward_details == {"x": {"score": 1}}
    assert attempt.provenance["parent"] == source
    from ge_api.services.retained_job_metrics import _token_cost_totals

    assert attempt.payload["agent_result"] is None
    assert _token_cost_totals(attempt.payload) == (None, None, None, None)
    assert attempt.payload["step_results"][0]["verifier_result"]["rewards"] == {"x": 1}
    assert attempt.payload["verifier_result"]["rewards"] == {"x": 1, "reward": 1}
    assert all(
        e.path.startswith("first") for e in decode_layer_manifest(attempt.manifest)
    )


async def test_disputed_regrade_retains_files_without_replacing_the_grade():
    """A primary score must agree with its sidecar and rubric before ingest."""
    import json
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.task_history import read_attempt
    from ge_core.layer_manifest import LayerEntry, decode_layer_manifest, digest_bytes

    for extra in (
        {"verifier/reward.json": {"reward": 0}},
        {"verifier/criteria.json": [{"weight": 10, "group": "x", "value": 0}]},
        {},
    ):
        docs = {
            "lock.json": {
                "source_trial": {"action": "regrade", "trial_id": str(uuid4())}
            },
            "result.json": {
                "id": str(uuid4()),
                "finished_at": "2026-12-21T01:00:00Z" if extra else None,
                "verifier_result": {"rewards": {"reward": 1}},
            },
            **extra,
        }
        entries = []
        blobs = {}
        for path, doc in docs.items():
            raw = json.dumps(doc).encode()
            digest = digest_bytes(raw)
            blobs[digest] = raw
            entries.append(LayerEntry("jobs/j/t/" + path, digest, len(raw), mode=0o644))
        store = AsyncMock()
        store.get_prefix.side_effect = lambda key, _size, data=blobs: data[key]
        attempt = await read_attempt(store, entries, "j", "t", ("t",))
        assert attempt.payload["verifier_result"] is None
        assert {
            e.path for e in decode_layer_manifest(attempt.manifest) if e.digest
        } == {"t/" + name for name in docs}


@pytest.mark.parametrize(
    ("held", "under_verifier"),
    [(True, False), (False, False), (True, True)],
    ids=["with-reward", "without", "marked-under-verifier"],
)
async def test_history_hands_ingest_the_reward_harbor_marked_invalid(
    held, under_verifier
):
    """STA-1572: ingest withholds only a reward it can see, so history keeps it, with
    a mark the record put under its verifier."""
    import json
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services.results import _reward_withheld
    from ge_api.services.task_history import read_attempt
    from ge_core.layer_manifest import LayerEntry, digest_bytes

    rewards = {"reward": 1} if held else {}
    mark = {"reward_valid": False}
    verifier = {"rewards": rewards, **(mark if under_verifier else {})}
    raw = json.dumps(
        {
            "id": str(uuid4()),
            "finished_at": "2026-12-24T01:00:00Z",
            "exception_info": {"exception_type": "NonZeroAgentExitCodeError"},
            "verifier_result": verifier,
            **({} if under_verifier else mark),
        }
    ).encode()
    store = AsyncMock()
    store.get_prefix.side_effect = lambda _key, _size: raw
    entry = LayerEntry("jobs/j/t/result.json", digest_bytes(raw), len(raw), mode=0o644)

    attempt = await read_attempt(store, [entry], "j", "t", ("t",))

    assert attempt.payload["verifier_result"] == (verifier if held else None)
    assert _reward_withheld(attempt.payload) is held
    assert attempt.provenance["earned"] is None


async def test_history_is_scoped_to_owner_and_version_family():
    """A guessed source UUID from another owner must never target their trial."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import pytest

    from ge_api.db.tables import Task
    from ge_api.services.task_history import _identity, import_history
    from ge_core.ports.identity import Principal, Role

    task = Task(org="team", name="task", contributor_id="one")
    source = str(uuid4())
    assert _identity("one", task, source) != _identity("two", task, source)
    for other in (Task(org="team", name="other"), Task(org="other", name="task")):
        assert _identity("one", task, source) != _identity("one", other, source)
    with pytest.raises(ValueError, match="belong"):
        await import_history(
            AsyncMock(),
            AsyncMock(),
            Principal(user_id="two", role=Role.CONTRIBUTOR),
            task,
            [],
        )


async def test_regrade_parent_is_visible_during_ingest(monkeypatch):
    """Source failure classification reads the flushed submission before grading."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.services import task_history as history
    from ge_core.ports.identity import Principal, Role

    task = Task(task_id=uuid4(), org="team", name="task", contributor_id="one")
    parent = str(uuid4())
    meta = dict(
        parent=parent,
        source=str(uuid4()),
        executed=None,
        partial=False,
        earned=1,
        control=False,
    )
    session = AsyncMock()
    session.add = Mock()
    session.get.side_effect = [
        None,
        SimpleNamespace(submitted_by="one", imported_history={"executed": None}),
    ]
    store = AsyncMock()
    store.put_bytes.return_value.digest = "sha256:" + "a" * 64

    async def ingest(*args, **kwargs):
        """Capture the relationship as seen by the existing ingestion service."""
        session.flush.assert_awaited()
        assert session.add.call_args.args[0].retry_of_trial_id == history._identity(
            "one", task, parent
        )
        return SimpleNamespace(n_trials=1, n_quarantined=0)

    monkeypatch.setattr(history, "ingest_job_result", ingest)
    monkeypatch.setattr(history, "_set_one_trial_stats", AsyncMock())
    await history._project(
        session,
        store,
        Principal(user_id="one", role=Role.CONTRIBUTOR),
        task,
        history.Attempt(
            {}, history._TrialEvidence(), meta | {"fingerprint": "digest"}, b"manifest"
        ),
        None,
        history._Versions(session, store, task),
    )


def test_imports_cannot_enter_platform_graded_counts():
    """A private self-reported grade stays private even on a public task."""
    from sqlalchemy.dialects.postgresql import dialect

    from ge_api.services.trial_policy import completed_graded_run

    sql = str(completed_graded_run().compile(dialect=dialect()))
    assert "job_submissions.imported_history IS NULL" in sql


async def test_oversized_history_metadata_is_not_fetched():
    """The result reader shares the verifier reader's existing memory bound."""
    from unittest.mock import AsyncMock

    import pytest

    from ge_api.services.task_history import read_attempt
    from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES
    from ge_core.layer_manifest import LayerEntry, digest_bytes

    storage = AsyncMock()
    storage.get_prefix.return_value = b"{}"
    entry = LayerEntry(
        "jobs/job/t/result.json", digest_bytes(b"{}"), MAX_DETAILS_BYTES + 1, mode=0o644
    )
    with pytest.raises(ValueError):
        await read_attempt(storage, [entry], "job", "t", ("t",))
    storage.get_prefix.assert_not_awaited()


def test_invalid_history_weights():
    """An unrepresentable weight or denominator cannot substantiate a score."""
    for weights in ([10**400], [1e308, 1e308]):
        assert (
            history_score(
                {"reward": 1}, {}, [{"weight": w, "value": 1} for w in weights]
            )
            is None
        )


def test_trace_upload_explains_incompatible_history_target():
    """A caller can identify which task-only input to remove."""
    from uuid import uuid4

    import pytest

    from ge_api.schemas import UploadSessionCreate

    with pytest.raises(ValueError, match="history_task_id"):
        UploadSessionCreate.model_validate(
            dict(
                kind="trace_group",
                folder="f",
                history_task_id=uuid4(),
                files=[dict(path="t.json", digest="sha256:" + "a" * 64, size=2)],
            )
        )


async def test_imported_attempts_route_is_retired():
    """The retired history endpoint returns 404 for an authenticated caller."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from ge_api.deps import get_current_user, get_session
    from ge_api.routers.runs import router as runs_router
    from ge_core.ports.identity import Principal, Role

    session = AsyncMock()
    session.get.return_value = None
    app = FastAPI()
    app.include_router(runs_router)
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="one", role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[get_session] = lambda: session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/runs/imported/{uuid4()}")
    assert response.status_code == 404


async def test_foreign_regrade_source_is_not_linked():
    """A source row with another submitter cannot be the parent of a private grade."""
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.db.tables import JobSubmission, Task
    from ge_api.services import task_history as history
    from ge_core.ports.identity import Principal, Role

    session = AsyncMock()
    session.add = Mock()
    session.get.side_effect = [
        None,
        JobSubmission(submitted_by="other", imported_history={"executed": None}),
    ]
    attempt = history.Attempt(
        {},
        history._TrialEvidence(),
        dict(parent=str(uuid4()), source=str(uuid4()), executed=None),
        b"",
    )
    task = Task(org="team", name="task", contributor_id="one")
    assert (
        await history._project(
            session,
            AsyncMock(),
            Principal(user_id="one", role=Role.CONTRIBUTOR),
            task,
            attempt,
            None,
            history._Versions(session, AsyncMock(), task),
        )
        == "incomplete"
    )
    session.add.assert_not_called()


async def test_history_reuse_reads_only_submitted_job_folders():
    """Pushing a new job needs no manifests from unrelated older jobs."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects.postgresql import dialect

    from ge_api.db.tables import Task
    from ge_api.services.upload_sessions import _history_files
    from ge_core.ports.identity import Principal, Role

    session = AsyncMock()
    session.scalars.return_value = []
    await _history_files(
        session,
        AsyncMock(),
        Principal(user_id="one", role=Role.CONTRIBUTOR),
        Task(org="team", name="task"),
        {"experiment"},
    )
    query = session.scalars.call_args.args[0].compile(
        dialect=dialect(), compile_kwargs={"literal_binds": True}
    )
    assert "->> 'job'" in str(query)
    assert "'experiment'" in str(query)
    assert "purged_at IS NULL" in str(query)


def test_step_only_jobs_use_the_playback_layout():
    """A partial step or root transcript counts without a result or a task lock."""
    assert job_trials(
        [
            "jobs/j/review/steps/analyze/agent/trajectory.json",
            "jobs/j/summary/agent/root-trajectory.json",
            "jobs/j/copied/artifacts/steps/analyze/agent/trajectory.json",
            "jobs/j/bad/steps/../agent/trajectory.json",
        ]
    ) == {"j": ("review", "summary")}


def test_history_scores_tolerate_float_roundoff():
    """A last-bit difference cannot invalidate a dimension."""
    assert history_score({"x": 0.3}, {"x": {"score": 0.1 + 0.2}}, None) == (0.3, 1)
    assert history_score({"x": 0.31}, {"x": {"score": 0.3}}, None) is None


def test_legacy_lists_preserve_evidence_without_guessing_a_total():
    """Legacy lists describe separate checks, without one dimension score."""
    legacy = {"x": [{"criteria": [{"name": "correct", "value": 1}]}]}
    assert history_score({"x": 1}, legacy, None) is None
    assert history_score({"reward": 0.5}, legacy, None) == (0.5, 1)


async def test_regrade_results_are_read_one_at_a_time_after_originals(monkeypatch):
    """Only the locks need to be read before the original has been saved."""
    import json
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.services import task_history as history
    from ge_core.layer_manifest import LayerEntry, digest_bytes
    from ge_core.ports.identity import Principal, Role

    events = []
    entries = []
    blobs = {}
    source = str(uuid4())
    for name in ("a", "b", "original"):
        lock = {"source_trial": {"action": "regrade", "trial_id": source}}
        documents: dict[str, object] = {
            "result.json": {"id": source if name == "original" else str(uuid4())}
        }
        if name != "original":
            documents["lock.json"] = lock
        for filename, doc in documents.items():
            raw = json.dumps(doc).encode()
            digest = digest_bytes(raw)
            blobs[digest] = raw
            entries.append(
                LayerEntry(f"jobs/j/{name}/{filename}", digest, len(raw), mode=0o644)
            )

    def fetch(key, size):
        """Track when the importer loads a full result."""
        if b'"id"' in blobs[key]:
            events.append("read")
        return blobs[key]

    async def project(session, storage, principal, task, attempt, revision, versions):
        """Record writes at the database boundary."""
        events.append("grade" if attempt.provenance["parent"] else "original")
        return "imported"

    store = AsyncMock()
    store.get_prefix.side_effect = fetch
    session = AsyncMock()
    session.begin_nested = Mock(return_value=AsyncMock())
    monkeypatch.setattr(history, "_project", project)
    counts = await history.import_history(
        session,
        store,
        Principal(user_id="one", role=Role.CONTRIBUTOR),
        Task(org="team", name="task", contributor_id="one"),
        entries,
    )
    assert counts["imported"] == 3
    assert events == ["read", "original", "read", "grade", "read", "grade"]


async def test_run_list_rebuild_refreshes_imported_member_counts_once():
    """A finished rebuild queues the owner counts that the replica reads."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects.postgresql import dialect

    from ge_api.services import run_list_rows

    session = AsyncMock()
    session.scalar.side_effect = ["previous", True, run_list_rows.SHAPE]
    await run_list_rows.record_built_shape(session)
    await run_list_rows.record_built_shape(session)
    assert session.execute.await_count == 1
    queue = session.execute.await_args.args[0]
    sql = str(queue.compile(dialect=dialect()))
    assert "INSERT INTO score_refresh_queue" in sql
    assert "job_submissions.imported_history IS NOT NULL" in sql
    assert "task_run_returns" in sql


def _stored(documents: dict[str, object]):
    """One uploaded trial's manifest entries over a store that serves them by digest."""
    import io
    import json
    from unittest.mock import AsyncMock, Mock

    from ge_core.layer_manifest import LayerEntry, digest_bytes

    entries, blobs = [], {}
    for path, document in documents.items():
        raw = json.dumps(document).encode()
        digest = digest_bytes(raw)
        blobs[digest] = raw
        entries.append(LayerEntry(f"jobs/j/t/{path}", digest, len(raw), mode=0o644))
    storage = AsyncMock()
    # A fresh copy per read, as a real store returns.
    storage.get_prefix.side_effect = lambda key, _size: bytes(bytearray(blobs[key]))
    storage.open_reader = Mock(
        side_effect=lambda key, **_: io.BytesIO(bytes(bytearray(blobs[key])))
    )
    return storage, entries


def _trace(steps: int) -> dict:
    """A seat's ATIF trace as team-harness writes it."""
    return {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "claude-code", "version": "2.1.348", "model_name": "m"},
        "steps": [],
        "final_metrics": {"total_steps": steps},
    }


def _team_result() -> dict:
    """A team `result.json` whose seat metadata holds no steps, tokens or cost."""
    seat = {"cli": "claude", "model": "m", "exit": 0}
    return {
        "id": "8c4d4f0e-0000-4000-8000-000000000001",
        "finished_at": "2026-12-23T01:00:00Z",
        "agent_info": {"name": "team-harness", "version": "0.1.0"},
        "agent_result": {
            "metadata": {"team": {"seats": {"orchestrator": seat, "agent1": seat}}}
        },
    }


_HUB_USAGE = {
    "requests": 3,
    "unpriced": 0,
    "usd": 0.09,
    "tokens": {
        "input": 6,
        "output": 541,
        "cache_read": 52772,
        "cache_write": 0,
        "cache_write_1h": 9554,
    },
}


_TEAM_FILES = {
    "agent/hub/messages.json": [
        {"n": 1, "from": "orchestrator", "to": ["agent1"], "text": "hi"},
        {"n": 2, "from": "agent1", "to": ["orchestrator"], "text": "ack"},
    ],
    "agent/hub/usage.json": {
        "total": _HUB_USAGE,
        "agents": {"agent1": _HUB_USAGE},
    },
    "agent/orchestrator/trajectory.json": _trace(11),
    "agent/agent1/trajectory.json": _trace(4),
}


async def test_imported_team_seats_come_from_the_uploaded_files():
    """Seat figures a `result.json` does not carry are in the hub files and traces."""
    from ge_api.services.task_history import read_attempt

    storage, entries = _stored({"result.json": _team_result(), **_TEAM_FILES})
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    seats = {m.seat_name: m for m in attempt.evidence.team_members}
    assert attempt.evidence.team_evidence_authoritative
    one = seats["agent1"]
    assert (one.assignment_count, one.assigned, one.n_steps) == (1, True, 4)
    assert (one.n_input_tokens, one.n_cache_tokens) == (62332, 52772)
    assert (one.n_output_tokens, one.cost_usd) == (541, 0.09)
    assert seats["orchestrator"].n_steps == 11
    usage = attempt.evidence.team_usage
    assert usage is not None
    assert (usage.cost_usd, usage.requests, usage.unpriced_requests) == (0.09, 3, 0)


async def test_team_export_without_a_result_reads_its_traces():
    """A folder of seat traces alone still lists its seats."""
    from ge_api.services.task_history import read_attempt

    storage, entries = _stored(
        {k: v for k, v in _TEAM_FILES.items() if k.endswith("trajectory.json")}
    )
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    assert attempt.evidence.team_evidence_authoritative
    assert [(m.seat_name, m.n_steps) for m in attempt.evidence.team_members] == [
        ("agent1", 4),
        ("orchestrator", 11),
    ]


def _stepped_team_result() -> dict:
    """A team `result.json` of two steps, where Harbor records seats by step."""
    result = _team_result()
    seats = result.pop("agent_result")["metadata"]["team"]["seats"]
    return result | {
        "agent_result": None,
        "step_results": [
            {
                "step_name": step,
                "agent_result": {"metadata": {"team": {"seats": {seat: seats[seat]}}}},
            }
            for step, seat in (("one", "orchestrator"), ("two", "agent1"))
        ],
    }


async def test_an_imported_team_of_steps_keeps_every_seat():
    """The roster and the seats' figures come from each step's record and files."""
    from ge_api.services.task_history import read_attempt

    storage, entries = _stored(
        {
            "result.json": _stepped_team_result(),
            "steps/one/agent/orchestrator/trajectory.json": _trace(11),
            "steps/two/agent/orchestrator/trajectory.json": _trace(2),
            "steps/two/agent/agent1/trajectory.json": _trace(4),
        }
    )
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    assert set(attempt.provenance["roster"]) == {"orchestrator", "agent1"}
    assert attempt.provenance["roster"]["agent1"]["cli"] == "claude"
    assert attempt.evidence.team_evidence_authoritative
    assert {m.seat_name: m.n_steps for m in attempt.evidence.team_members} == {
        "orchestrator": 13,
        "agent1": 4,
    }


@pytest.mark.parametrize(
    ("steps", "usage"),
    [
        (("one", "two"), {"usd": 0.18, "requests": 6, "unpriced": 0}),
        (("two",), {}),
        ((), {}),
    ],
)
async def test_an_imported_team_of_steps_adds_up_the_usage_every_step_has(steps, usage):
    """A step with no usage file leaves the import's usage unknown, not 0 or partial."""
    from ge_api.services.task_history import read_attempt

    hub = {
        f"steps/{step}/agent/hub/usage.json": _TEAM_FILES["agent/hub/usage.json"]
        for step in steps
    }
    storage, entries = _stored({"result.json": _stepped_team_result(), **hub})
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    assert attempt.provenance["usage"] == usage


async def test_a_team_export_of_steps_without_a_result_reads_its_traces():
    """A folder of step traces alone is still a team's."""
    from ge_api.services.task_history import read_attempt

    storage, entries = _stored({"steps/one/agent/lead/trajectory.json": _trace(3)})
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    assert attempt.payload["agent_info"]["name"] == "team-harness"
    assert [(m.seat_name, m.n_steps) for m in attempt.evidence.team_members] == [
        ("lead", 3)
    ]


async def test_team_import_without_team_files_keeps_the_result_fallback():
    """With no hub file or trace, ingest still reads the seats from `result.json`."""
    from ge_api.services.task_history import read_attempt

    storage, entries = _stored({"result.json": _team_result()})
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    assert not attempt.evidence.team_evidence_authoritative


@pytest.mark.parametrize(
    "documents",
    [
        {
            "result.json": _team_result(),
            "lock.json": {
                "source_trial": {
                    "action": "regrade",
                    "trial_id": "8c4d4f0e-0000-4000-8000-000000000002",
                }
            },
        },
        {"result.json": {"agent_info": {"name": "codex", "version": "1"}}},
    ],
    ids=["regrade", "single-agent"],
)
async def test_regrade_and_single_agent_imports_open_no_seat_file(documents):
    """A regrade keeps no seat rows, and only a team run has seats to read."""
    from ge_api.services.task_history import read_attempt

    traces = {k: v for k, v in _TEAM_FILES.items() if k != "agent/hub/usage.json"}
    storage, entries = _stored({**documents, **traces})
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    unread = {e.digest for e in entries if e.path.removeprefix("jobs/j/t/") in traces}
    assert not unread & {c.args[0] for c in storage.get_prefix.call_args_list}
    storage.open_reader.assert_not_called()
    assert attempt.evidence.team_members == ()
    assert attempt.evidence.team_usage is None


async def test_a_team_import_holds_one_seat_file_at_a_time():
    """The importing process shares its VM, so memory must not grow with the seats."""
    import tracemalloc

    from ge_api.services.task_history import read_attempt

    large = {"final_metrics": {"total_steps": 1}, "pad": "x" * 1_000_000}
    storage, entries = _stored(
        {f"agent/seat{n}/trajectory.json": large for n in range(12)}
    )
    tracemalloc.start()
    try:
        attempt = await read_attempt(storage, entries, "j", "t", ("t",))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert [m.n_steps for m in attempt.evidence.team_members] == [1] * 12
    assert peak < 8_000_000


@pytest.mark.parametrize(
    "error, raised",
    [
        (FileNotFoundError("gone"), FileNotFoundError),
        (CorruptObject("bad"), ValueError),
    ],
    ids=["missing-object", "corrupt-object"],
)
async def test_a_seat_file_that_cannot_be_read_is_not_taken_as_absent(error, raised):
    """The parser skips a missing file, so a failed read has to fail the trial."""
    from unittest.mock import MagicMock

    from ge_api.services.task_history import read_attempt

    storage, entries = _stored({"result.json": _team_result(), **_TEAM_FILES})
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader.read.side_effect = error
    storage.open_reader.side_effect = lambda *_, **__: reader
    with pytest.raises(raised):
        await read_attempt(storage, entries, "j", "t", ("t",))


def _reimport(purged_at):
    """A second import of one stored run: its session, attempt and stored seat."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services import task_history as history
    from ge_core.harbor.team_evidence import TeamMemberEvidence

    stored = TrialTeamMember(
        seat_name="agent1",
        labels={"rung": "HIGH"},
        lifecycle_status="completed",
        n_steps=4,
        cost_usd=0.1,
    )
    session = AsyncMock()
    session.add = Mock()
    session.get.return_value = SimpleNamespace(
        submitted_by="one", imported_history={"fingerprint": "f"}, purged_at=purged_at
    )
    session.scalars.return_value = [stored]
    evidence = history.replace(
        history._TrialEvidence(),
        team_members=(
            TeamMemberEvidence(
                "agent1",
                observed_cli="claude",
                observed_version="unknown",
                assignment_count=1,
            ),
            TeamMemberEvidence("agent2", lifecycle_status="unknown", n_steps=7),
        ),
    )
    meta = dict(source="s", parent=None, fingerprint="f", executed=None)
    return session, history.Attempt({}, evidence, meta, b""), stored


async def _import_again(session, attempt):
    """Run one attempt through `_project` as its owner."""
    from unittest.mock import AsyncMock

    from ge_api.db.tables import Task
    from ge_api.services import task_history as history
    from ge_core.ports.identity import Principal, Role

    task = Task(org="team", name="task", contributor_id="one")
    return await history._project(
        session,
        AsyncMock(),
        Principal(user_id="one", role=Role.CONTRIBUTOR),
        task,
        attempt,
        None,
        history._Versions(session, AsyncMock(), task),
    )


async def test_a_repeated_import_asks_for_metrics_only_when_the_seats_change():
    """No trigger watches the seat rows, so the import writes the one trial column whose
    trigger queues a preparation; an import that adds nothing does not."""
    session, attempt, stored = _reimport(None)
    assert await _import_again(session, attempt) == "reused"
    [asked] = [str(call.args[0]) for call in session.execute.await_args_list]
    assert asked.startswith("UPDATE trials SET finished_at=trials.finished_at ")
    [added] = [c.args[0] for c in session.add.call_args_list]
    session.scalars.return_value = [stored, added]
    session.execute.reset_mock()
    assert await _import_again(session, attempt) == "reused"
    session.execute.assert_not_awaited()


async def test_a_repeated_import_fills_seats_and_keeps_stored_values():
    """Importing again adds what the files hold and empties nothing already stored."""
    session, attempt, stored = _reimport(None)
    assert await _import_again(session, attempt) == "reused"
    assert (stored.observed_cli, stored.assignment_count) == ("claude", 1)
    # An empty column takes what a first import would store, "unknown" included.
    assert stored.observed_version == "unknown"
    assert (stored.lifecycle_status, stored.n_steps, stored.cost_usd) == (
        "completed",
        4,
        0.1,
    )
    assert stored.labels == {"rung": "HIGH"}
    [added] = [c.args[0] for c in session.add.call_args_list]
    assert (added.seat_name, added.lifecycle_status, added.n_steps, added.labels) == (
        "agent2",
        "unknown",
        7,
        {},
    )
    [asked] = [str(call.args[0]) for call in session.execute.await_args_list]
    assert asked.startswith("UPDATE trials SET finished_at=trials.finished_at ")


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        ({}, (900, 700, 30, 0.1, 7)),
        (
            {"n_input_tokens": 50, "n_output_tokens": 3, "cost_usd": 0.4},
            (50, None, 3, 0.4, None),
        ),
        ({"n_input_tokens": 50, "unpriced_requests": 2}, (50, None, None, None, 2)),
    ],
    ids=["no-figures", "its-own-cost", "no-cost"],
)
async def test_a_repeated_import_replaces_a_seats_figures_together(read, expected):
    """No partial cost or cached count of an older read stays beside the new figures,
    and the rest of the row is still never emptied."""
    from ge_api.services import task_history as history
    from ge_core.harbor.team_evidence import TeamMemberEvidence

    session, attempt, stored = _reimport(None)
    stored.n_input_tokens, stored.n_cache_tokens = 900, 700
    stored.n_output_tokens, stored.unpriced_requests = 30, 7
    attempt.evidence = history.replace(
        attempt.evidence, team_members=(TeamMemberEvidence("agent1", **read),)
    )
    assert await _import_again(session, attempt) == "reused"
    assert (
        stored.n_input_tokens,
        stored.n_cache_tokens,
        stored.n_output_tokens,
        stored.cost_usd,
        stored.unpriced_requests,
    ) == expected
    assert stored.n_steps == 4


@pytest.mark.parametrize(
    ("stored", "read", "expected"),
    [
        (("used", "requests"), ("unknown", "no_usage"), ("used", "requests")),
        (("unknown", "no_usage"), ("used", "turns"), ("used", "turns")),
        (("used", "turns"), ("not_used", "unassigned"), ("not_used", "unassigned")),
        ((None, None), ("unknown", "no_record"), ("unknown", "no_record")),
    ],
    ids=["unknown-adds-nothing", "learned", "changed", "first-state"],
)
async def test_a_repeated_import_keeps_a_seats_use_with_its_reasons(
    stored, read, expected
):
    """The reasons beside a state are always the ones that gave it."""
    from ge_api.services import task_history as history
    from ge_core.harbor.team_evidence import TeamMemberEvidence

    session, attempt, seat = _reimport(None)
    seat.activity_state, seat.activity_provenance = stored
    attempt.evidence = history.replace(
        attempt.evidence,
        team_members=(
            TeamMemberEvidence(
                "agent1", activity_state=read[0], activity_provenance=read[1]
            ),
        ),
    )
    assert await _import_again(session, attempt) == "reused"
    assert (seat.activity_state, seat.activity_provenance) == expected


async def test_a_repeated_import_stays_reused_when_seat_names_cannot_be_stored():
    """Two names that redact to one leave the stored rows as they are."""
    from ge_api.services import task_history as history
    from ge_core.harbor.team_evidence import TeamMemberEvidence

    session, attempt, stored = _reimport(None)
    # Both names are credential-shaped, so redaction makes them one.
    attempt.evidence = history.replace(
        attempt.evidence,
        team_members=tuple(TeamMemberEvidence("ghp_" + c * 36) for c in "ab"),
    )
    assert await _import_again(session, attempt) == "reused"
    session.add.assert_not_called()
    assert stored.observed_cli is None


@pytest.mark.parametrize(
    "purged, seats", [(True, True), (False, False)], ids=["deleted-run", "no-seats"]
)
async def test_a_repeated_import_writes_nothing(purged, seats):
    """A deleted run is left alone, as is an attempt that read no seat."""
    from datetime import UTC, datetime

    from ge_api.services import task_history as history

    session, attempt, _ = _reimport(datetime.now(UTC) if purged else None)
    if not seats:
        attempt.evidence = history.replace(attempt.evidence, team_members=())
    assert await _import_again(session, attempt) == "reused"
    session.scalars.assert_not_awaited()
    session.add.assert_not_called()


async def _first_import(monkeypatch, attempt, roster=None):
    """Ingest one read attempt as a new trial: the mock session and the trial's id."""
    from unittest.mock import AsyncMock
    from uuid import UUID, uuid4

    from test_team_ingest_and_rubrics import _direct_ingest_kwargs, _MockIngestSession

    from ge_api.services import results

    for name in ("_intern_agent", "_intern_model"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "notify_leaderboard_pages", AsyncMock())
    attempt.payload.update(id=str(uuid4()), task_name="team/task")
    session = _MockIngestSession()
    await results.ingest_trial_result(
        session,
        attempt.payload,
        job_id=uuid4(),
        _evidence=attempt.evidence,
        _job_roster=roster,
        **_direct_ingest_kwargs(),
    )
    return session, UUID(attempt.payload["id"])


@pytest.mark.parametrize("planned", [False, True], ids=["no-plan", "plan"])
@pytest.mark.parametrize("files", [{}, _TEAM_FILES], ids=["result-only", "hub-files"])
async def test_a_repeated_import_gains_the_seats_a_first_one_stores(
    monkeypatch, files, planned
):
    """A first import stores these seats and the plan of the version that ran, so one
    made before it did gains the same."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_history as history
    from ge_core.harbor.team_evidence import PlannedSeatSpec

    roster = {
        "orchestrator": PlannedSeatSpec("lead", "claude", "m", "high"),
        "agent1": PlannedSeatSpec(None, "codex", "gpt-6", "max"),
        "idle": PlannedSeatSpec(None, "codex", "gpt-6"),
    }
    documents = {"result.json": _team_result(), **files}
    run = await _stored_run(monkeypatch, documents, roster if planned else None)
    run.submission.imported_history |= {
        "version": 1 if planned else None,
        "exact": planned,
    }
    run.submission.task_id = "ran"
    run.versions["ran"] = SimpleNamespace(archive_digest="sha256:ran")
    read = AsyncMock(side_effect=lambda _, digest: {"sha256:ran": roster}[digest])
    monkeypatch.setattr(history, "stored_roster", read)
    assert await run.push_again() == "reused"
    added = [c.args[0] for c in run.session.add.call_args_list]
    stored = run.first.team_members[run.trial.trial_id]
    columns = [c for c in stored[0] if c != "trial_id"]
    seats = (
        ["agent1", "idle", "orchestrator"] if planned else ["agent1", "orchestrator"]
    )
    assert [s.seat_name for s in added] == seats
    assert added[0].planned_reasoning == ("max" if planned else None)
    assert [{c: getattr(s, c) for c in columns} for s in added] == [
        {c: row[c] for c in columns} for row in stored
    ]


@pytest.mark.parametrize(
    "unpriced, total",
    [(0, 0.5), (7, None)],
    ids=["every-call-priced", "seven-unpriced"],
)
async def test_an_imported_team_cost_is_whole_only_when_every_call_is_priced(
    monkeypatch, unpriced, total
):
    """Harbor's sum misses seats, so the hub's amount counts, whole or as known."""
    from ge_api.services.task_history import read_attempt
    from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY

    result = _team_result()
    result["agent_result"]["cost_usd"] = 0.33
    seats = {
        "orchestrator": {"requests": 14, "usd": 0.5, "unpriced": 0},
        "agent1": {"requests": 7, "usd": 0.0, "unpriced": unpriced},
    }
    usage = {"requests": 21, "usd": 0.5, "unpriced": unpriced}
    storage, entries = _stored(
        {
            **_TEAM_FILES,
            "result.json": result,
            "agent/hub/usage.json": {"total": usage, "agents": seats},
        }
    )
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    session, trial_id = await _first_import(monkeypatch, attempt)
    row = session.trials[trial_id]
    assert row["cost_usd"] == total
    if total is None:
        assert row["harbor_payload"][RETAINED_METRICS_KEY]["known_cost_usd"] == 0.5


#: Input, cached and output tokens in each seat's own transcript.
_OWN = {"orchestrator": (500, 300, 60), "agent1": (200, 100, 20)}
_ADDED = (700, 400, 80)
_TOKENS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
_KNOWN = ("known_prompt_tokens", "known_cached_tokens", "known_completion_tokens")


def _counted_files(*, uncounted=(), untraced=(), unpriced=0) -> dict:
    """A team trial's files. The hub logged more input than each transcript holds, and
    no tokens of the *uncounted* seats, whose transcripts have none either."""
    result = _team_result()
    result["agent_result"] |= dict(zip(_TOKENS, _OWN["orchestrator"], strict=True))
    documents = {"result.json": result}
    agents = {}
    for seat, (given, cached, output) in _OWN.items():
        tokens = {"input": given - cached + 50, "cache_read": cached, "output": output}
        trace = _trace(3)
        if seat in uncounted:
            tokens = {}
        else:
            trace["final_metrics"] |= {
                "total_prompt_tokens": given,
                "total_cached_tokens": cached,
                "total_completion_tokens": output,
            }
        agents[seat] = dict(requests=3, usd=0.09, unpriced=unpriced, tokens=tokens)
        if seat not in untraced:
            documents[f"agent/{seat}/trajectory.json"] = trace
    total = dict(requests=6, usd=0.18, unpriced=2 * unpriced, tokens={})
    documents["agent/hub/usage.json"] = {"total": total, "agents": agents}
    return documents


class _StoredRun:
    """A team run's rows as its first import leaves them, and its files read again."""

    def __init__(self, attempt, first, trial_id) -> None:
        """Take the trial and ledger rows which the *first* import's session holds."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        from ge_api.db.tables import CostAttribution, Job, JobSubmission, Task, Trial
        from ge_core.ports.runner import RunStatus

        def filled(model, values):
            """One stored row holding the columns *values* names."""
            columns = model.__table__.columns
            return model(**{k: v for k, v in values.items() if k in columns})

        row, ledger = first.trials[trial_id], first.costs.get(trial_id)
        self.attempt, self.first = attempt, first
        self.trial = filled(Trial, row)
        self.job = Job(job_id=row["job_id"], harbor_payload={})
        self.ledger = filled(CostAttribution, ledger) if ledger else None
        self.submission = SimpleNamespace(
            job_id=row["job_id"],
            submitted_by="one",
            status=RunStatus.SUCCEEDED,
            task_id=None,
            imported_history={
                "fingerprint": attempt.provenance["fingerprint"],
                "version": 1,
                "exact": True,
            },
            purged_at=None,
        )
        self.session = AsyncMock()
        self.session.add = Mock(side_effect=self._add)
        self.session.scalars.return_value = []
        self.session.scalar.side_effect = self._patch
        rows = {JobSubmission: "submission", Trial: "trial", Job: "job"}
        rows[CostAttribution] = "ledger"
        self.versions: dict[str, SimpleNamespace] = {}

        def stored(model, key):
            """The row of a table this run has one in, or a task version by its id."""
            if model is Task:
                return self.versions.get(key)
            return getattr(self, rows[model]) if model in rows else None

        self.session.get.side_effect = stored
        self.session.get_one.side_effect = self.session.get.side_effect

    def _add(self, row) -> None:
        """Keep a new ledger record; the seats have tests of their own."""
        from ge_api.db.tables import CostAttribution

        if isinstance(row, CostAttribution):
            assert self.ledger is None
            self.ledger = row

    def _patch(self, statement):
        """Merge the keys of one `patch_payload` UPDATE and return the new payload."""
        from sqlalchemy.dialects import postgresql

        row = {"trials": self.trial, "jobs": self.job}[statement.table.name]
        bound = statement.compile(dialect=postgresql.dialect()).params.values()
        [keys] = [value for value in bound if isinstance(value, dict)]
        return {**row.harbor_payload, **keys}

    async def settle(self) -> None:
        """Copy the trial to its run, the last step of a first import."""
        from ge_api.services.cli_run_import import _set_one_trial_stats

        await _set_one_trial_stats(
            self.session, self.job.job_id, self.submission.status, self.trial.trial_id
        )
        self.session.scalar.reset_mock()

    def keep_seats(self) -> None:
        """Have the seat query find the rows that a first import of these files adds."""
        from ge_api.db.tables import TrialTeamMember
        from ge_api.services.results import _scrub_team_member_rows

        members = self.attempt.evidence.team_members
        rows = _scrub_team_member_rows(self.trial.trial_id, members, scrub=str)
        self.session.scalars.side_effect = lambda query: (
            [TrialTeamMember(**row) for row in rows]
            if query.column_descriptions[0]["entity"] is TrialTeamMember
            else []
        )

    async def store(self, tokens, known, *, cost=None, known_cost=None) -> None:
        """Replace the stored figures with those of an older import."""
        from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY

        summary = dict(self.trial.retained_metrics or {})
        summary |= dict(zip(_KNOWN, known, strict=True))
        summary["known_cost_usd"] = known_cost if cost is None else cost
        self.trial.harbor_payload = {
            **self.trial.harbor_payload,
            RETAINED_METRICS_KEY: summary,
        }
        for row in filter(None, (self.trial, self.ledger)):
            for column, value in zip(_TOKENS, tokens, strict=True):
                setattr(row, column, value)
            row.cost_usd = cost
        await self.settle()

    def rows(self) -> list:
        """Every column of the trial, the run and the ledger record."""
        return [
            {c.key: getattr(row, c.key) for c in row.__table__.columns}
            for row in filter(None, (self.trial, self.job, self.ledger))
        ]

    def tokens(self) -> set:
        """The token totals the three rows hold, one entry when they agree."""
        return {
            tuple(getattr(row, column) for column in _TOKENS)
            for row in filter(None, (self.trial, self.job, self.ledger))
        }

    async def push_again(self) -> str:
        """Import the same files once more."""
        return await _import_again(self.session, self.attempt)


async def _stored_run(monkeypatch, documents, roster=None) -> _StoredRun:
    """Import *documents* as a new run, planned by *roster*."""
    from ge_api.services.task_history import read_attempt

    storage, entries = _stored(documents)
    attempt = await read_attempt(storage, entries, "j", "t", ("t",))
    first = await _first_import(monkeypatch, attempt, roster)
    run = _StoredRun(attempt, *first)
    await run.settle()
    return run


@pytest.mark.parametrize(
    ("files", "cost"),
    [
        ({}, {"cost": 0.7}),
        ({"unpriced": 1}, {"known_cost": 0.7}),
        ({"untraced": ("agent1",)}, {"cost": 0.7}),
    ],
    ids=["whole-cost", "partly-known-cost", "seat-without-a-transcript"],
)
async def test_a_repeated_import_corrects_the_runs_token_totals(
    monkeypatch, files, cost
):
    """The trial, run and ledger take the totals a first import stores today, and keep
    their stored cost, grade, status, submitter and dates."""
    run = await _stored_run(monkeypatch, _counted_files(**files))
    run.keep_seats()
    [right] = run.tokens()
    assert right[2] == _ADDED[2]
    await run.store(right, [run.trial.retained_metrics[k] for k in _KNOWN], **cost)
    expected = run.rows()
    await run.store((900, 500, 95), (900, 500, 95), **cost)
    assert await run.push_again() == "reused"
    assert run.tokens() == {right}
    assert run.rows() == expected
    run.session.execute.assert_not_awaited()


async def test_a_repeated_import_keeps_a_known_part_when_a_seat_has_no_counts(
    monkeypatch,
):
    """Some seats' sum is no total, and only a read of all lowers what is known."""
    run = await _stored_run(monkeypatch, _counted_files(uncounted=("agent1",)))
    await run.store((900, 500, 95), (900, 200, 95), cost=0.7)
    assert await run.push_again() == "reused"
    assert run.tokens() == {(None, None, None)}
    for row in (run.trial, run.job):
        summary = row.harbor_payload["_ge_retained_metrics"]
        assert [summary[key] for key in _KNOWN] == [900, 300, 95]


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"unpriced": 1},
        {"uncounted": ("agent1",)},
        {"uncounted": ("agent1",), "untraced": ("agent1",), "unpriced": 1},
    ],
    ids=["whole", "partly-priced", "partly-counted", "seat-without-a-transcript"],
)
async def test_a_repeated_import_of_a_run_stored_right_writes_nothing(
    monkeypatch, files
):
    """It agrees with the first import, and a write would have its trace read again."""
    run = await _stored_run(monkeypatch, _counted_files(**files))
    run.keep_seats()
    before = run.rows()
    assert await run.push_again() == "reused"
    assert run.rows() == before
    run.session.scalar.assert_not_awaited()
    run.session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("uncounted", "tokens", "known", "ledger"),
    [
        ((), _ADDED, _ADDED, True),
        (("agent1",), (None, None, None), _OWN["orchestrator"], False),
    ],
    ids=["total", "known-part-only"],
)
async def test_a_repeated_import_fills_a_run_stored_without_tokens(
    monkeypatch, uncounted, tokens, known, ledger
):
    """As in a first import, only a trial with tokens or a cost has a cost record. The
    unknown cost stays unknown, though the files hold a part of it."""
    files = _counted_files(uncounted=uncounted, unpriced=1)
    run = await _stored_run(monkeypatch, files)
    run.trial.harbor_payload, run.job.harbor_payload, run.ledger = {}, {}, None
    for column in _TOKENS:
        setattr(run.trial, column, None)
    assert await run.push_again() == "reused"
    assert run.tokens() == {tokens}
    assert (run.ledger is not None) is ledger
    summary = run.job.harbor_payload["_ge_retained_metrics"]
    assert tuple(summary[key] for key in _KNOWN) == known
    assert (run.job.cost_usd, summary.get("known_cost_usd")) == (None, None)


@pytest.mark.parametrize(
    ("change", "outcome"),
    [("purged", "reused"), ("regrade", "reused"), ("other-files", "conflicting")],
)
async def test_a_repeated_import_leaves_these_totals_alone(
    monkeypatch, change, outcome
):
    """A deleted run, a run whose files give no team usage, and changed files."""
    from datetime import UTC, datetime

    from ge_api.services import task_history as history

    run = await _stored_run(monkeypatch, _counted_files())
    await run.store((900, 500, 95), (900, 500, 95), cost=0.7)
    before = run.rows()
    if change == "purged":
        run.submission.purged_at = datetime.now(UTC)
    elif change == "regrade":
        run.attempt.evidence = history._TrialEvidence()
    else:
        run.submission.imported_history["fingerprint"] = "another"
    assert await run.push_again() == outcome
    assert run.rows() == before
    run.session.scalar.assert_not_awaited()


async def test_a_custom_import_gains_its_versions_plan_on_reimport(monkeypatch):
    """An explicit team gains a planned lineup even under another outer agent."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_history as history
    from ge_core.harbor.team_evidence import PlannedSeatSpec

    payload = _team_result()
    payload["agent_info"]["name"] = "codex"
    run = await _stored_run(monkeypatch, {"result.json": payload})
    old = run.trial.harbor_payload.get("lineup_digest")
    run.submission.task_id = "ran"
    run.versions["ran"] = SimpleNamespace(archive_digest="sha256:ran")
    plan = {"agent1": PlannedSeatSpec("worker", "codex", "gpt-6-luna")}
    monkeypatch.setattr(history, "stored_roster", AsyncMock(return_value=plan))
    assert await run.push_again() == "reused"
    seats = {c.args[0].seat_name: c.args[0] for c in run.session.add.call_args_list}
    assert seats["agent1"].planned_model == "gpt-6-luna"
    assert seats["orchestrator"].observed_cli == "claude"
    assert old and run.trial.harbor_payload["lineup_digest"] != old
