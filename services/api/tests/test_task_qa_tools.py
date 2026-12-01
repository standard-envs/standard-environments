"""Retained evidence pagination, nested provenance and malformed-input behavior."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services import task_qa_tools
from ge_api.services.task_qa_tools import PAGE_SIZE, QaTools
from ge_api.services.trial_records import save_trial_records

#: Trajectories Harbor wrote for real runs, one per way a harness records tool failures.
CAPTURED = Path(__file__).resolve().parents[3] / "packages" / "ge-core" / "tests"
CLAUDE_CODE_TRACE = CAPTURED / "fixtures" / "claude-code-2.1.190-trajectory.json"
CODEX_TRACE = CAPTURED / "data" / "codex_live" / "trajectory.json"


@pytest.fixture
def evidence(monkeypatch):
    """Use the production tool projection with a controlled retained artifact."""
    turn = SimpleNamespace(evidence=[])
    tools = QaTools(None, None, None, turn, None)

    async def resolve(args):
        """Isolate pagination; retained_tools exercises real artifact authorization."""
        return object()

    async def not_recorded(args):
        """Read the controlled artifact; row reads have their own tests below."""
        return None

    monkeypatch.setattr(tools, "_trial", resolve)
    monkeypatch.setattr(tools, "_recorded", not_recorded)
    return tools


@pytest.mark.parametrize("method", ["trial_file", "trial_outline"])
@pytest.mark.parametrize(
    "raw", [b"{bad", b"[]", b'{"steps":[null]}', b"\xff", b"[" * 200_000]
)
async def test_malformed_trajectory_is_unavailable_not_a_score(
    evidence, monkeypatch, raw, method
):
    """Bad retained data stays explicit and cannot become a successful empty trace."""
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    result = await getattr(evidence, method)(
        {"trial_id": str(uuid4()), "path": "steps/review/agent/trajectory.json"}
    )
    assert "unavailable" in result
    assert "steps" not in result
    assert result["source"]["basis"] == "retrieved"
    assert result["source"]["bytes"] == len(raw)


async def test_nested_trace_pages_preserve_session_step_and_content(
    evidence, monkeypatch
):
    """An oversized child step remains readable without losing its locator."""
    raw = json.dumps(
        {
            "session_id": "child-session",
            "steps": [
                {"step_id": 8, "source": "agent", "message": "x" * 50000},
                {"step_id": 9, "source": "agent", "message": "finished"},
            ],
        }
    ).encode()
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    args = {
        "trial_id": str(uuid4()),
        "path": "steps/review/agent/child/trajectory.json",
    }
    first = await evidence.trial_file(args)
    assert first["source"]["session_id"] == "child-session"
    assert first["source"]["step_ids"] == [8]
    assert first["steps"][0]["truncated"] is True
    assert first["next_offset"] == 1
    second = await evidence.trial_file({**args, "offset": first["next_offset"]})
    assert second["steps"][0]["step_id"] == 9
    assert second["next_offset"] is None
    full = await evidence.trial_file({**args, "step_index": 0, "text_offset": 48000})
    assert full["content"].endswith('"}')
    assert full["next_offset"] is None
    assert full["source"]["digest"] == first["source"]["digest"]
    assert full["source"]["path"] == args["path"]


async def _outline(tools, monkeypatch, raw: bytes, **args):
    """Outline *raw* as a retained trajectory, passing any paging arguments through."""
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *_: raw)
    return await tools.trial_outline(
        {"trial_id": str(uuid4()), "path": "agent/trajectory.json", **args}
    )


async def test_outline_gives_one_row_per_step_with_no_step_text(evidence, monkeypatch):
    """A chat plans its reads from numbers alone, by the index trial_file reads."""
    raw = CLAUDE_CODE_TRACE.read_bytes()
    steps = json.loads(raw)["steps"]

    result = await _outline(evidence, monkeypatch, raw)

    rows = result["steps"]
    assert [row["index"] for row in rows] == list(range(len(steps)))
    assert [row["step_id"] for row in rows] == [step["step_id"] for step in steps]
    assert [row["source"] for row in rows] == [step["source"] for step in steps]
    assert result["steps_total"] == len(steps)
    assert result["next_offset"] is None
    called = next(i for i, step in enumerate(steps) if step.get("tool_calls"))
    assert rows[called]["tool_names"] == [
        call["function_name"] for call in steps[called]["tool_calls"]
    ]
    for count in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        assert rows[called][count] == steps[called]["metrics"][count]
    assert rows[called]["size_chars"] == len(json.dumps(steps[called]))
    written = [
        text
        for step in steps
        for text in (step.get("message"), step.get("reasoning_content"))
        if isinstance(text, str) and len(text) > 40
    ]
    assert written
    assert not any(text in json.dumps(rows) for text in written)


async def test_outline_is_cited_like_the_file_it_read(evidence, monkeypatch):
    """The citation names the exact bytes, session and steps the outline covered."""
    raw = CLAUDE_CODE_TRACE.read_bytes()
    trace = json.loads(raw)

    result = await _outline(evidence, monkeypatch, raw)

    source = result["source"]
    assert source["digest"].startswith("sha256:")
    assert source["session_id"] == trace["session_id"]
    assert source["step_ids"] == [step["step_id"] for step in trace["steps"]]
    assert evidence.turn.evidence == [source]
    assert result["agent"] == trace["agent"]
    assert result["final_metrics"] == trace["final_metrics"]


async def test_outline_counts_failed_tool_calls_by_the_harness_flag(
    evidence, monkeypatch
):
    """Claude Code marks each result, so the outline points at the failing steps."""
    result = await _outline(evidence, monkeypatch, CLAUDE_CODE_TRACE.read_bytes())

    assert [row["index"] for row in result["steps"] if row["tool_errors"]] == [1, 12]
    assert result["steps"][2]["tool_errors"] == 0


async def test_outline_keeps_unrecorded_failures_unknown(evidence, monkeypatch):
    """Codex records no failure flag, so its rows must not read as zero failures."""
    result = await _outline(evidence, monkeypatch, CODEX_TRACE.read_bytes())

    assert {row["tool_errors"] for row in result["steps"]} == {None}


@pytest.mark.parametrize(
    ("extra", "expected"),
    [({"status": "ERROR"}, 1), ({"status": "SUCCESS"}, 0), ({}, None)],
)
async def test_outline_needs_a_recorded_result_to_count_zero(
    evidence, monkeypatch, extra, expected
):
    """Antigravity flags only some results, and an unflagged one is not a success."""
    observation = {"results": [{"source_call_id": "call", "extra": extra}]}
    raw = json.dumps(
        {
            "agent": {"name": "antigravity-cli"},
            "steps": [{"step_id": 1, "source": "agent", "observation": observation}],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert result["steps"][0]["tool_errors"] == expected


async def test_outline_gives_a_step_with_no_results_no_count(evidence, monkeypatch):
    """A user message ran no tools, so it has no failure count to report."""
    raw = json.dumps(
        {
            "agent": {"name": "claude-code"},
            "steps": [{"step_id": 1, "source": "user", "message": "start"}],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert result["steps"][0]["tool_errors"] is None


async def test_outline_reads_a_json_string_observation(evidence, monkeypatch):
    """Some traces store the observation as a string, which still marks the failure."""
    observation = json.dumps({"results": [{"extra": {"tool_result_is_error": True}}]})
    raw = json.dumps(
        {
            "agent": {"name": "claude-code"},
            "steps": [{"step_id": 1, "source": "agent", "observation": observation}],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert result["steps"][0]["tool_errors"] == 1


async def test_outline_survives_an_observation_past_the_structure_budget(
    evidence, monkeypatch
):
    """One hostile step loses only its failure count, and the outline still returns."""
    passed = {"results": [{"extra": {"tool_result_is_error": False}}]}
    raw = json.dumps(
        {
            "agent": {"name": "claude-code"},
            "steps": [
                {"step_id": 1, "source": "agent", "observation": "[" * 100_000},
                {"step_id": 2, "source": "agent", "observation": passed},
            ],
        }
    ).encode()

    result = await _outline(evidence, monkeypatch, raw)

    assert [row["tool_errors"] for row in result["steps"]] == [None, 0]


@pytest.mark.parametrize("name", ["_trajectory", "step_outline"])
async def test_outline_does_its_cpu_work_off_the_event_loop(
    evidence, monkeypatch, name
):
    """Parsing a 32 MiB trace on the loop would stall every other API request."""
    module = "ge_api.services.task_qa_tools"
    real = getattr(task_qa_tools, name)
    threads = []

    def recording(*args):
        """Note the thread this work ran on, then do it."""
        threads.append(threading.current_thread())
        return real(*args)

    monkeypatch.setattr(f"{module}.{name}", recording)
    await _outline(evidence, monkeypatch, CLAUDE_CODE_TRACE.read_bytes())

    assert threads
    assert threading.current_thread() not in threads


async def test_trial_file_parses_off_the_event_loop(evidence, monkeypatch):
    """Both trace readers share one parse, so neither stalls the API."""
    real = task_qa_tools._trajectory
    threads = []

    def recording(raw):
        """Note the thread the parse ran on, then parse."""
        threads.append(threading.current_thread())
        return real(raw)

    monkeypatch.setattr("ge_api.services.task_qa_tools._trajectory", recording)
    monkeypatch.setattr(
        "ge_api.services.task_qa_tools._download",
        lambda *_: CLAUDE_CODE_TRACE.read_bytes(),
    )
    await evidence.trial_file(
        {"trial_id": str(uuid4()), "path": "agent/trajectory.json"}
    )

    assert threads
    assert threading.current_thread() not in threads


async def test_outline_pages_past_a_full_page(evidence, monkeypatch):
    """A long trace pages by index, so each row still addresses its step."""
    raw = json.dumps(
        {
            "steps": [
                {"step_id": number, "source": "agent", "message": "step"}
                for number in range(1, PAGE_SIZE + 2)
            ]
        }
    ).encode()

    first = await _outline(evidence, monkeypatch, raw)
    second = await _outline(evidence, monkeypatch, raw, offset=first["next_offset"])

    assert len(first["steps"]) == PAGE_SIZE
    assert first["next_offset"] == PAGE_SIZE
    assert [row["index"] for row in second["steps"]] == [PAGE_SIZE]
    assert second["next_offset"] is None
    assert second["steps_total"] == PAGE_SIZE + 1


@pytest.fixture
async def retained_tools(client, session, users, tmp_path, api_app):
    """Use a shipped Harbor tree and real trial rows, with no local source files."""
    from test_plugin_inputs import _batch_trial, _reads
    from test_trial_artifacts_api import RUNNER

    from ge_core.ports.identity import Principal, Role

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    turn = SimpleNamespace(context={"job_ids": [str(job.job_id)]}, evidence=[])
    tools = QaTools(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        None,
        turn,
        _reads(api_app, lane_outputs),
    )
    return tools, trial


async def test_trial_evidence_projection_does_not_invoke_http_router(
    retained_tools, client, monkeypatch
):
    """The tool shares the authorized detail projection without invoking a route."""
    from test_trial_artifacts_api import RUNNER

    from ge_api.testing import as_user

    tools, trial = retained_tools
    response = await client.get(f"/trials/{trial.trial_id}", headers=as_user(RUNNER))
    assert response.status_code == 200, response.text

    async def forbidden_router(*args, **kwargs):
        """Service code cannot depend on HTTP endpoint invocation."""
        raise AssertionError("evidence service invoked the HTTP router")

    monkeypatch.setattr("ge_api.routers.trials.get_trial", forbidden_router)
    result = await tools.trials({})
    assert [item.model_dump(mode="json") for item in result["items"]] == [
        response.json()
    ]
    assert result["next_offset"] is None


async def test_a_trials_page_reads_human_preference_in_one_batch(
    retained_tools, session, monkeypatch
):
    """A page of details resolves what its trials grade in one lookup, not one per
    trial, as the trials list route does."""
    from ge_api.db.tables import Trial
    from ge_api.services import human_review_results

    tools, trial = retained_tools
    columns = {column.key: getattr(trial, column.key) for column in Trial.__table__.c}
    session.add(
        Trial(**columns | {"trial_id": uuid4(), "trial_name": f"{trial.trial_name}-2"})
    )
    await session.commit()
    calls = []
    lookup = human_review_results.graded_runs

    async def counted(*args, **kwargs):
        """Record each lineage lookup before running it."""
        calls.append(args)
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(human_review_results, "graded_runs", counted)
    result = await tools.trials({})

    assert len(result["items"]) == 2
    assert len(calls) == 1


async def test_selected_trial_reads_shipped_retained_file(retained_tools):
    """Real resolution serves the selected trial's scrubbed bytes and provenance."""
    from test_trial_artifacts_api import AGENT, LEAKED

    tools, trial = retained_tools
    path = f"{trial.trial_name}/agent/{AGENT}.txt"
    result = await tools.trial_file({"trial_id": str(trial.trial_id), "path": path})
    assert "thinking about the task" in result["content"]
    assert "done" in result["content"]
    assert LEAKED not in result["content"]
    assert result["source"]["trial_id"] == str(trial.trial_id)
    assert result["source"]["path"] == path
    assert result["source"]["digest"].startswith("sha256:")
    assert tools.turn.evidence == [result["source"]]


@pytest.mark.parametrize("method", ["trial_files", "trial_file", "trial_outline"])
async def test_unselected_trial_is_refused_before_artifact_read(retained_tools, method):
    """A real readable trial remains unavailable outside this turn's selection."""
    from fastapi import HTTPException

    tools, trial = retained_tools
    tools.turn.context = {"job_ids": [str(uuid4())]}
    with pytest.raises(HTTPException) as raised:
        await getattr(tools, method)(
            {
                "trial_id": str(trial.trial_id),
                "path": f"{trial.trial_name}/agent/trajectory.json",
            }
        )
    assert raised.value.status_code == 404
    assert "outside this turn's selection" in raised.value.detail
    assert tools.turn.evidence == []


@pytest.mark.parametrize("method", ["trial_file", "trial_outline"])
async def test_selected_private_trial_still_requires_principal_access(
    retained_tools, method
):
    """Selection does not override retained-artifact authorization for another user."""
    from fastapi import HTTPException
    from test_trial_artifacts_api import STRANGER

    from ge_core.ports.identity import Principal, Role

    tools, trial = retained_tools
    tools.principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    with pytest.raises(HTTPException) as raised:
        await getattr(tools, method)(
            {
                "trial_id": str(trial.trial_id),
                "path": f"{trial.trial_name}/agent/trajectory.json",
            }
        )
    assert raised.value.status_code == 404
    assert "retained artifacts are unavailable" in raised.value.detail
    assert tools.turn.evidence == []


async def _recorded_trial(tools, trial, session):
    """Copy the retained trial into rows, as the worker does at its last step."""
    from datetime import UTC, datetime

    trial.finished_at = datetime(2026, 11, 1, tzinfo=UTC)
    await session.commit()
    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=tools.reads.services.secrets,
        storage=tools.reads.artifact_storage,
        original_storage=tools.reads.original_storage,
        lane_output_storage=tools.reads.lane_outputs,
    )
    assert saved is not None and saved["state"] == "available"


async def test_a_recorded_trial_reads_the_same_with_no_storage(
    client, session, users, tmp_path, api_app, monkeypatch
):
    """Rows answer as the file does, with the same citation, and touch no storage."""
    from test_plugin_inputs import _reads
    from test_trial_artifacts_api import RUNNER, _run, _task

    from ge_api.db.tables import JobSubmission
    from ge_core.models.task import TaskVisibility
    from ge_core.ports.identity import Principal, Role

    task = await _task(session, name="records", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task, submitted_by=RUNNER)
    job = await session.get(JobSubmission, trial.job_id)
    root = Path(job.output_dir) / trial.trial_name
    agent = root / "steps" / "review" / "agent"
    agent.mkdir(parents=True)
    (agent / "trajectory.json").write_bytes(CODEX_TRACE.read_bytes())
    (root / "trial.log").write_text("started\nfinished\n")
    tools = QaTools(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        None,
        SimpleNamespace(context={"job_ids": [str(job.job_id)]}, evidence=[]),
        _reads(api_app, None),
    )
    trial_id = str(trial.trial_id)
    trace = {
        "trial_id": trial_id,
        "path": f"{trial.trial_name}/steps/review/agent/trajectory.json",
    }
    log = {"trial_id": trial_id, "path": f"{trial.trial_name}/trial.log"}
    reads = [
        (tools.trial_outline, trace),
        (tools.trial_file, trace),
        (tools.trial_file, log),
        (tools.trial_file, {**log, "search": "FINISHED"}),
        (tools.trial_file, {**log, "search": "never there"}),
    ]
    from_files = [await read(dict(args)) for read, args in reads]
    one_step = await tools.trial_file({**trace, "step_index": 1})
    await _recorded_trial(tools, trial, session)

    async def no_storage(*args, **kwargs):
        """A recorded read has no reason to resolve the run folder."""
        raise AssertionError("a recorded read reached storage")

    monkeypatch.setattr(task_qa_tools, "resolve_trial_artifacts", no_storage)
    tools.turn.evidence = []

    assert [await read(dict(args)) for read, args in reads] == from_files
    stored_step = await tools.trial_file({**trace, "step_index": 1})
    assert stored_step["source"] == one_step["source"]
    # JSONB keeps its own key order: a stored step is the same value, not the same text.
    assert json.loads(stored_step["content"]) == json.loads(one_step["content"])


async def test_an_outline_of_a_recorded_log_says_it_is_no_trajectory(
    retained_tools, session
):
    """A log's rows hold no steps, so an outline of one answers as the file does."""
    tools, trial = retained_tools
    await _recorded_trial(tools, trial, session)
    result = await tools.trial_outline(
        {"trial_id": str(trial.trial_id), "path": "harbor.log"}
    )
    assert "unavailable" in result
    assert "steps" not in result


async def test_a_recorded_private_trial_still_requires_principal_access(
    retained_tools, session
):
    """Rows answer to the viewer, not only to the turn's selection."""
    from fastapi import HTTPException
    from test_trial_artifacts_api import STRANGER

    from ge_core.ports.identity import Principal, Role

    tools, trial = retained_tools
    await _recorded_trial(tools, trial, session)
    tools.principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    with pytest.raises(HTTPException) as raised:
        await tools.trial_outline(
            {
                "trial_id": str(trial.trial_id),
                "path": f"{trial.trial_name}/agent/trajectory.json",
            }
        )
    assert raised.value.status_code == 404
    assert tools.turn.evidence == []


async def test_trial_outcomes_retain_citable_projection_evidence(retained_tools):
    """Outcome-only answers keep exact projection identity without reading a file."""
    from ge_api.services.task_qa import digest

    tools, trial = retained_tools
    result = await tools.trials({})
    source = result["sources"][0]
    assert source["trial_id"] == str(trial.trial_id)
    assert source["job_id"] == str(trial.job_id)
    assert source["url"] == f"/trials/{trial.trial_id}"
    projected = result["items"][0].model_dump(mode="json")
    assert source["digest"] == digest(json.dumps(projected, sort_keys=True).encode())
    assert tools.turn.evidence == [source]


async def test_implicit_trial_listing_omits_private_siblings(retained_tools, session):
    """Legacy scopes list visible siblings without attempting forbidden reads."""
    from fastapi import HTTPException

    from ge_api.db.tables import Trial
    from ge_core.models.market import CredentialSource
    from ge_core.ports.identity import Principal, Role

    tools, visible = retained_tools
    owner = tools.principal
    hidden = Trial(
        trial_id=uuid4(),
        job_id=visible.job_id,
        trial_name="private-sibling",
        task_id=visible.task_id,
        task_name=visible.task_name,
        task_digest=visible.task_digest,
        agent_name="codex",
        model_name="hidden-model",
        submitted_by=owner.user_id,
        owner_only=True,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(hidden)
    await session.commit()
    tools.principal = Principal(user_id="dev-admin", role=Role.ADMIN)
    listed = await tools.trials({})
    assert {row.trial_id for row in listed["items"]} == {visible.trial_id}
    tools.turn.context["trial_ids"] = [str(hidden.trial_id)]
    with pytest.raises(HTTPException) as error:
        await tools.trial_file(
            {"trial_id": str(hidden.trial_id), "path": "agent/trajectory.json"}
        )
    assert error.value.status_code == 404
    tools.turn.context.pop("trial_ids")
    tools.principal = owner
    owned = await tools.trials({})
    assert {row.trial_id for row in owned["items"]} == {
        visible.trial_id,
        hidden.trial_id,
    }


async def test_a_retained_file_is_masked_by_the_runs_exact_credentials(
    retained_tools, session, api_app
):
    """TM-03: a chat reads a shipped run file through the run's exact scrubber, so a
    saved key with no vendor shape (here the transcript's first words) is masked."""
    from test_trial_artifacts_api import AGENT

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    tools, trial = retained_tools
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, ["thinking about"]
    )
    await session.commit()
    path = f"{trial.trial_name}/agent/{AGENT}.txt"
    result = await tools.trial_file({"trial_id": str(trial.trial_id), "path": path})
    assert "thinking about" not in result["content"]
    assert "the task" in result["content"] and "done" in result["content"]


async def test_a_retained_file_is_withheld_only_on_scrubber_outage(
    retained_tools, session, api_app, monkeypatch
):
    """Uncertified capture still serves retained files; only a real scrubber
    outage answers 503 with no file content or evidence."""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from test_trial_artifacts_api import AGENT

    from ge_api.services import trial_artifacts
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    tools, trial = retained_tools
    await record_job_log_redaction_context(
        session,
        api_app.state.services.secrets,
        trial.job_id,
        [],
        diagnostics_unavailable=True,
    )
    await session.commit()
    path = f"{trial.trial_name}/agent/{AGENT}.txt"
    served = await tools.trial_file({"trial_id": str(trial.trial_id), "path": path})
    assert "the task" in served["content"]

    tools.turn.evidence.clear()
    monkeypatch.setattr(trial_artifacts, "run_scrubber", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as error:
        await tools.trial_file({"trial_id": str(trial.trial_id), "path": path})
    assert error.value.status_code == 503
    assert not tools.turn.evidence
    assert "the task" not in str(error.value.detail)


async def test_the_tool_dispatch_reauthorizes_an_attach_before_serving_it(
    session, users, tmp_path
):
    """The dispatcher re-asks access on every call: a report deleted after the attach
    never reaches its handler, so a turn cannot be served from it."""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from test_plugin_inputs import _batch_trial
    from test_trial_artifacts_api import RUNNER

    from ge_api.db.tables import Analysis, AnalysisJob
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_core.ports.identity import Principal, Role

    _, job, _ = await _batch_trial(session, tmp_path, submitted_by=RUNNER)
    report = Analysis(
        target_kind="jobs",
        producer="run-analysis@0.1.0",
        submitted_by=RUNNER,
        status="ready",
        manifest_digest="sha256:" + "a" * 64,
        file_count=1,
        unpacked_bytes=1,
        public_inputs=True,
    )
    session.add(report)
    await session.flush()
    session.add(AnalysisJob(analysis_id=report.analysis_id, job_id=job.job_id))
    conversation = TaskQaSession(
        owner_id=RUNNER, benchmark_id=None, plugin_version="1", model="fixture"
    )
    session.add(conversation)
    await session.commit()
    turn = SimpleNamespace(
        context={
            "job_ids": [str(job.job_id)],
            "task_ids": [str(job.task_id)],
            "analysis_ids": [str(report.analysis_id)],
            "analysis_manifests": {str(report.analysis_id): report.manifest_digest},
        },
        context_revision=1,
        evidence=[],
    )
    tools = QaTools(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        conversation,
        turn,
        SimpleNamespace(services=SimpleNamespace(storage=None)),
    )
    served = AsyncMock(return_value={"items": []})
    tools.analysis_files = served
    args = {"analysis_id": str(report.analysis_id)}
    assert await tools.call("analysis_files", args) == {"items": []}
    served.assert_awaited_once()
    # The report is deleted after the attach: the dispatcher refuses before dispatch.
    await session.delete(report)
    await session.commit()
    with pytest.raises(HTTPException) as refused:
        await tools.call("analysis_files", args)
    assert refused.value.status_code == 404
    served.assert_awaited_once()
