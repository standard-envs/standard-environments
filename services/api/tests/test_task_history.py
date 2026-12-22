"""Check the evidence boundary using the two shapes written by RewardKit."""

from ge_api.services.history_score import history_score
from ge_cli_core.job_history import job_trials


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


async def test_historical_rounds_without_platform_credentials():
    """Only matching complete historical configurations contribute to pass@k."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.services.task_history import history_rows
    from ge_core.ports.identity import Principal, Role
    from ge_core.ports.runner import RunStatus

    task = Task(task_id=uuid4(), org="team", name="task", contributor_id="one")
    session = AsyncMock()
    session.get.return_value = task
    meta = dict(
        executed="a",
        grader="a",
        roster={},
        control=False,
        partial=False,
        earned=1,
        available=1,
        usage={},
        revision=None,
        version=1,
        comparable=True,
    )
    session.execute.return_value = [
        SimpleNamespace(
            trial_id=uuid4(),
            job_id=uuid4(),
            agent_name="agent",
            model_name="model",
            started_at=None,
            cost_usd=None,
            status=RunStatus.SUCCEEDED,
            imported_history={**meta, "configuration": config, "earned": int(solved)},
            retry_of_trial_id=None,
            eligible=False,
            authoritative=True,
            outcome_class="scored",
            score_reward=int(solved),
            solved=solved,
            evaluation_config_digest=None,
        )
        for config, solved in (
            ("one", True),
            ("one", False),
            ("two", False),
            (None, True),
        )
    ]
    rows = await history_rows(
        session, Principal(user_id="one", role=Role.CONTRIBUTOR), task.task_id
    )
    assert rows[0].pass_at_k == {"1": 0.5, "2": 1}
    assert rows[1].comparison == rows[0].comparison != rows[2].comparison
    assert rows[2].pass_at_k == {"1": 0}
    assert rows[3].comparison is None and not rows[3].pass_at_k
    sql = str(session.execute.call_args.args[0])
    assert "job_submissions.purged_at IS NULL" in sql
    assert "job_submissions.imported_history IS NOT NULL" in sql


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


async def test_imported_attempts_are_owner_only():
    """A missing task or a non-owner read cannot reach the family query."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.routers.runs import imported_attempts
    from ge_core.ports.identity import Principal, Role

    session = AsyncMock()
    session.get.side_effect = [None, Task(contributor_id="another")]
    for _ in range(2):
        assert (
            await imported_attempts(
                uuid4(), session, Principal(user_id="one", role=Role.CONTRIBUTOR)
            )
            == []
        )
    session.execute.assert_not_awaited()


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
    assert (
        await history._project(
            session,
            AsyncMock(),
            Principal(user_id="one", role=Role.CONTRIBUTOR),
            Task(org="team", name="task", contributor_id="one"),
            attempt,
            None,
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

    async def project(session, storage, principal, task, attempt, revision):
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


def test_visible_graded_lists_use_the_same_trial_rules_for_imported_jobs():
    """Live and stored grade lists count visible imports."""
    from uuid import uuid4

    from sqlalchemy.dialects.postgresql import dialect

    from ge_api.services import run_list_rows, run_visibility, runs
    from ge_api.services.visibility import trial_visible_to
    from ge_core.ports.identity import Principal, Role

    owner = Principal(user_id="one", role=Role.CONTRIBUTOR)
    counts = run_visibility._graded_counts_select(
        [("owner", "task")],
        run_visibility.job_visible_to(owner),
        trial_visible_to(owner),
    )
    for statement in (
        counts,
        runs.graded_run_conditions(owner),
        runs.run_conditions(owner, runs.RunFilters(graded_only=True)),
        run_list_rows._facts([uuid4()]).selected_columns.graded,
    ):
        sql = str(statement.compile(dialect=dialect()))
        assert "job_submissions.imported_history IS NULL" not in sql
        assert "jobs.n_total_trials" in sql
        assert "trial_rewards" in sql
    visitor = str(run_visibility.job_visible_to(None).compile(dialect=dialect()))
    assert "job_submissions.imported_history IS NULL" in visitor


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
