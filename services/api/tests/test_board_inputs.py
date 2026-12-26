"""The Analyze board's per-trial inputs the projector stores beside the registry's
metrics: a failed trial's failure class, its agent-failure measure, and a run's
retried spend, each equal to what the board derived from raw rows before."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _trial
from session_reads_support import Rows
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.db.tables import (
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services import analyze_stats, board_inputs, score_projection
from ge_api.services.board_inputs import (
    _backfill_call_counts,
    agent_failure_value,
    class_of_failure,
    retry_spend,
)
from ge_api.services.trace_metrics import compact_trajectory
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.metering.payer import AttemptOutcome, Payer, payer_for


async def _failed(session, group, task, reason):
    """One failed attempt as ingest records it, its job carrying *reason*."""
    job, trial = await _trial(session, group, task, reward=None)
    trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    job.failure_reason = reason
    await session.flush()
    return job, trial


async def _outcomes(session):
    """Stored outcomes by trial id."""
    return {o.trial_id: o for o in await session.scalars(sa.select(TrialOutcome))}


async def _values(session, key):
    """Stored metric rows of *key*, by trial id."""
    return {
        r.trial_id: r.value
        for r in await session.scalars(
            sa.select(TrialMetricValue).where(TrialMetricValue.metric_key == key)
        )
    }


def test_agent_failure_value_truth_table():
    """The measure the board counted: 0 scored, 1 agent failure, none otherwise."""
    assert agent_failure_value("scored", None) == 0.0
    assert agent_failure_value("failed", "agent") == 1.0
    assert agent_failure_value("failed", "system") is None
    assert agent_failure_value("failed", "grader") is None
    assert agent_failure_value("void", None) is None
    assert agent_failure_value("unscored", None) is None


STARTED = {"started_at": "2026-12-22T00:00:00Z", "finished_at": None}


def _payload(
    phase: str,
    code: str,
    ran: Any = STARTED,
    steps: list[Any] | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """A failed trial's payload as ingest stores it: the failure record, and the agent
    window Harbor writes on the trial or, for a multi-step one, on each step."""
    record = {"phase": phase, "code": code, "message": message, "retryable": True}
    return {
        ATTEMPT_FAILURE_KEY: record,
        "agent_execution": ran,
        "step_results": steps and [{"agent_execution": step} for step in steps],
    }


@pytest.mark.parametrize(
    ("phase", "code", "regrade", "expected"),
    [
        ("verifier", "verifier_not_scored", False, "grader"),
        ("verifier", "judge_credential_unusable", False, "grader"),
        # The tests image is the grader's; the task's own image is the platform's.
        ("verifier", "task_image_build_failed", False, "grader"),
        ("agent", "task_image_build_failed", False, "system"),
        ("agent", "environment_image_unavailable", False, "system"),
        ("agent", "agent_environment_error", False, "agent"),
        # A regrade runs no agent, whatever phase it recorded.
        ("agent", "agent_environment_error", True, "grader"),
        ("agent", "task_image_build_failed", True, "grader"),
        # A platform reason stays the platform's at either stage.
        ("verifier", "capacity_unavailable", False, "system"),
        ("agent", "runner_image_stale", True, "system"),
    ],
)
def test_a_failure_is_classed_by_what_the_attempt_recorded(
    phase: str, code: str, regrade: bool, expected: str
):
    """The recorded phase, code and regrade link decide whose failure it was."""
    recorded = _payload(phase, code)
    assert class_of_failure("failed", code, recorded, 9, regrade=regrade) == expected
    assert class_of_failure("scored", code, recorded, 9, regrade=regrade) is None


@pytest.mark.parametrize("payload", [None, "text", {}, {ATTEMPT_FAILURE_KEY: "text"}])
def test_a_failure_with_no_usable_record_stays_the_agents(payload: Any):
    """An old or malformed payload names no phase and no start, so the job's reason
    alone decides."""
    assert class_of_failure("failed", None, payload, None) == "agent"
    assert class_of_failure("failed", "runner_image_stale", payload, None) == "system"


@pytest.mark.parametrize(
    ("ran", "steps", "output", "expected"),
    [
        # The agent never started: set-up failed before it, on every step.
        (None, None, None, "system"),
        (None, [None, None], None, "system"),
        # It started and its recorded output is a counted 0.
        (STARTED, None, 0, "system"),
        (None, [STARTED, STARTED], 0, "system"),
        # It started and no count was recorded: unknown stays the agent's.
        (STARTED, None, None, "agent"),
        (None, [STARTED, None], None, "agent"),
        # It wrote something before it failed.
        (STARTED, None, 1, "agent"),
        (None, [STARTED, None], 1, "agent"),
    ],
)
def test_an_agent_that_wrote_nothing_did_not_fail(
    ran: Any, steps: list[Any] | None, output: int | None, expected: str
):
    """The agent's own failure needs an agent that started and did not report 0 tokens;
    a grader's failure and a regrade stay the grader's whatever the agent did."""
    payload = _payload("agent", "agent_environment_error", ran, steps)
    assert class_of_failure("failed", None, payload, output) == expected
    assert class_of_failure("failed", None, payload, output, regrade=True) == "grader"
    grading = _payload("verifier", "verifier_not_scored", ran, steps)
    assert class_of_failure("failed", None, grading, output) == "grader"


@pytest.mark.parametrize(
    "code",
    [
        "task_image_build_failed",
        "task_image_build_setup_failed",
        "environment_image_unavailable",
    ],
)
def test_an_image_failure_with_no_job_reason_is_classed_by_its_phase(code: str):
    """A job may record no reason (2 live rows), so the recorded code alone must say
    that no agent ran; in the verifier phase the image was the grader's."""
    agent, verifier = (_payload(phase, code) for phase in ("agent", "verifier"))
    assert class_of_failure("failed", None, agent, 9) == "system"
    assert class_of_failure("failed", None, verifier, 9) == "grader"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # A limit, a cut network, a sign-in and a refused launch, as Harbor names them.
        ("ApiUsageLimitError: Command failed (exit 1): claude", "system"),
        ("ApiRateLimitError: Command failed (exit 3): agy", "system"),
        ("ApiOverloadedError: Command failed (exit 3): agy", "system"),
        ("ApiConnectionClosedError: Command failed (exit 1): claude", "system"),
        ("ApiResponseStalledError: Command failed (exit 3): agy", "system"),
        ("NetworkConnectionError: Command failed (exit 1): codex", "system"),
        ("AgentAuthenticationError: Command failed (exit 1): codex", "system"),
        ("OSError: [Errno 7] Argument list too long: 'docker'", "system"),
        # The shell found no agent command: 127 whatever Harbor called the exit.
        ("NonZeroAgentExitCodeError: Command failed (exit 127): agy", "system"),
        # A step's failure, and a message cut to its kind for other readers.
        ("step build: ApiRateLimitError: Command failed (exit 1): x", "system"),
        ("ApiRateLimitError", "system"),
        # Out of time, out of context and a refusal are the agent's own.
        ("AgentTimeoutError: Agent execution timed out after 3600.0 seconds", "agent"),
        ("ContextWindowExceededError: Command failed (exit 1): claude", "agent"),
        ("AgentSafetyRefusalError: Command failed (exit 1): claude", "agent"),
        # Names that do not say whose fault it was.
        ("NonZeroAgentExitCodeError: Command failed (exit 1): claude", "agent"),
        ("UnknownApiError: Command failed (exit 137): grok", "agent"),
        ("BadRequestError: rejected", "agent"),
        ("MemoryLimitExceededError: killed", "agent"),
        ("SomeNewError: Command failed (exit 1): x", "agent"),
        # A command that prints another exit or kind is not the one that failed.
        ("NonZeroAgentExitCodeError: Command failed (exit 1): exit 127", "agent"),
        ("NonZeroAgentExitCodeError: Command failed (exit 1): ApiError: x", "agent"),
        (None, "agent"),
    ],
)
def test_a_named_cause_decides_whose_failure_it_was_after_output(
    message: str | None, expected: str
):
    """After output began, the kind Harbor recorded says whether the platform ended the
    run; grading and a regrade stay the grader's, and a free-text code names no kind."""
    code = "agent_environment_error"
    failed = _payload("agent", code, message=message)
    assert class_of_failure("failed", code, failed, 900) == expected
    assert class_of_failure("failed", code, failed, 900, regrade=True) == "grader"
    grading = _payload("verifier", "verifier_not_scored", message=message)
    assert class_of_failure("failed", None, grading, 900) == "grader"
    printed = _payload("agent", "agent_no_model_calls", message=message)
    assert class_of_failure("failed", None, printed, 900) == "agent"


@pytest.mark.parametrize(
    ("harness", "command", "return_code", "stdout", "stderr", "tokens", "code"),
    [
        (
            "codex",
            "codex exec --json",
            1,
            '{"type":"thread.started","thread_id":"t1"}\n'
            '{"type":"turn.failed","error":{"message":"stream disconnected before '
            "completion: Transport error: network error: "
            'error decoding response body"}}\n',
            "",
            2454,
            "provider_unavailable",
        ),
        (
            "agy",
            "agy --prompt hi",
            3,
            "",
            'AGY_ERROR: {"short_error":"agent executor error: generating and '
            "executing: "
            r"stream reading error: read tcp 192.0.2.1:12345-\u003e192.0.2.2:443: "
            'read: connection reset by peer","status":"UNKNOWN","error_code":2,'
            '"code_kind":"grpc","retryable":true,"error_id":"err-1"}\n',
            265962,
            "provider_unavailable",
        ),
        (
            "claude",
            "claude --verbose --output-format=stream-json --print",
            1,
            '{"type":"result","subtype":"success","is_error":true,'
            '"result":"You\'ve hit your weekly limit · resets Dec 2, 12am (UTC)"}\n',
            "",
            653888,
            "agent_environment_error",
        ),
        (
            "claude",
            "claude --verbose --output-format=stream-json --print",
            1,
            '{"type":"result","subtype":"success","is_error":true,'
            '"result":"You\'ve hit your 5-hour limit · resets 12:50am (UTC)"}\n',
            "",
            13956,
            "agent_environment_error",
        ),
    ],
    ids=["codex-cut", "agy-cut", "claude-weekly", "claude-5h"],
)
def test_pinned_stream_cuts_and_claude_limits_class_as_system_on_analyze(
    tmp_path: Any,
    harness: str,
    command: str,
    return_code: int,
    stdout: str,
    stderr: str,
    tokens: int,
    code: str,
) -> None:
    """Installed Harbor classifications for Codex/Antigravity cuts and Claude limits
    classify as Analyze `system` failures even after nonzero output tokens."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.agents.installed.claude_code import ClaudeCode
    from harbor.agents.installed.codex import Codex

    from ge_core.harbor.attempt_outcome import classify_agent_record

    agents = {
        "codex": Codex(logs_dir=tmp_path, model_name="openai/gpt-6-astra"),
        "agy": AntigravityCli(
            logs_dir=tmp_path, model_name="antigravity/gemini-4-argon"
        ),
        "claude": ClaudeCode(
            logs_dir=tmp_path, model_name="anthropic/claude-fable-5-2"
        ),
    }
    error = agents[harness]._classify_exec_error(
        command, SimpleNamespace(return_code=return_code, stdout=stdout, stderr=stderr)
    )
    failure = classify_agent_record(
        {
            "exception_info": {
                "exception_type": type(error).__name__,
                "exception_message": str(error),
            }
        }
    )
    assert failure is not None and failure.code == code
    payload = _payload("agent", failure.code, message=failure.message)
    assert class_of_failure("failed", failure.code, payload, tokens) == "system"
    assert agent_failure_value("failed", "system") is None


def test_a_scored_gemini_refusal_has_no_failure_class_and_zero_agent_failure() -> None:
    """A scored zero refusal has no failure class and 0.0 agent failure value."""
    payload = {
        "agent_execution": STARTED,
        "exception_info": {"exception_type": "AgentSafetyRefusalError"},
        "verifier_result": {"rewards": {"reward": 0}},
    }
    assert class_of_failure("scored", None, payload, 0) is None
    assert agent_failure_value("scored", None) == 0.0


def test_a_grading_failure_is_still_the_users_to_pay():
    """The statistics rule moves no charge: the payer rule reads the same reasons."""
    for code in ("verifier_not_scored", "task_image_build_failed"):
        assert payer_for(AttemptOutcome.FAILED, code) is Payer.USER


async def test_the_start_pass_queues_each_misclassed_family_once():
    """Families holding a failure stored under another class than its evidence gives are
    queued once each; one stored right, as after the pass, is left alone."""

    def row(
        name: str,
        stored: str | None,
        phase: str,
        retry_of: UUID | None = None,
        output: int | None = 9,
        windowed: bool = True,
        started: bool = True,
        message: str | None = None,
    ):
        """One failed outcome of family *name* beside the facts the pass selects."""
        return SimpleNamespace(
            task_org="org",
            task_name=name,
            failure_class=stored,
            failure_reason="agent_environment_error",
            retry_of_trial_id=retry_of,
            phase=phase,
            code="agent_environment_error",
            message=message,
            windowed=windowed,
            started=started,
            n_output_tokens=output,
        )

    rows = Rows(
        [
            row("grading", "agent", "verifier"),
            row("grading", "agent", "verifier"),
            row("regrade", "agent", "agent", UUID(int=1)),
            row("unclassed", None, "agent"),
            row("fixed", "grader", "verifier"),
            row("own", "agent", "agent"),
            row("silent", "agent", "agent", output=0),
            row("unstarted", "agent", "agent", output=None, started=False),
            row("uncounted", "agent", "agent", output=None),
            row("unknown", "agent", "agent", None, None, False, False),
            row("limited", "agent", "agent", message="ApiRateLimitError: x"),
            row("timed", "agent", "agent", message="AgentTimeoutError: x"),
            row("moved", "system", "agent", message="ApiRateLimitError: x"),
        ]
    )
    queued: list[tuple[str, str]] = []

    class Session:
        """A session answering the one read and noting each queued family."""

        execute = AsyncMock(return_value=rows)

        def add(self, item: Any) -> None:
            """Note the queue row."""
            queued.append((item.task_org, item.task_name))

        @asynccontextmanager
        async def begin(self):
            """One transaction."""
            yield

    @asynccontextmanager
    async def sessions():
        """One stub session."""
        yield Session()

    assert await score_projection.queue_failure_classes(sessions) == 6  # type: ignore[arg-type]
    families = ("grading", "limited", "regrade", "silent", "unclassed", "unstarted")
    assert queued == [("org", name) for name in families]
    # A payload can be large and every failure is read, so none is loaded whole.
    [read] = [call.args[0] for call in Session.execute.await_args_list]
    assert not [c for c in read.selected_columns if isinstance(c.type, JSONB)]


def _scripted(*scripts: str) -> dict[str, Any]:
    """The stored trace of a Codex run whose steps each ran one of *scripts*."""
    return _called(*(("exec", {"input": script}) for script in scripts))


def _called(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    """The stored trace of a Codex run whose steps each made one of *calls*."""
    return compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex"},
            "steps": [
                {
                    "step_id": i,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "tool_call_id": f"c{i}",
                            "function_name": name,
                            "arguments": arguments,
                        }
                    ],
                }
                for i, (name, arguments) in enumerate(calls, 1)
            ],
        }
    )


def _row(n: int, trace: dict[str, Any], averaged: bool = True) -> tuple[Any, ...]:
    """Trial *n* of job *n* as the correction reads it, *averaged* when an outcome of
    its run is scored."""
    return UUID(int=n), "codex", trace, UUID(int=n), averaged


class _CountSession:
    """A session answering the correction's reads, in the order things happened."""

    def __init__(self, stored: dict[tuple[str, str], list[Any]]) -> None:
        """Hold each family's stored traces."""
        self.stored = stored
        self.log: list[tuple[str, Any]] = []

    @asynccontextmanager
    async def begin(self):
        """One transaction, whose commit is logged."""
        yield
        self.log.append(("commit", None))

    async def execute(self, statement: Any) -> Rows:
        """Answer the read of families."""
        self.log.append(("families", None))
        return Rows([*self.stored])

    async def stream(self, statement: Any) -> Any:
        """Answer with the traces of the families *statement* binds, all if none."""
        self.log.append(("traces", None))
        bound = [
            value
            for name, value in statement.compile().params.items()
            if isinstance(value, list) and not name.startswith("agent_name")
        ]
        asked = {*zip(*bound, strict=True)} if bound else self.stored.keys()

        async def rows():
            """Each trace row in turn."""
            for family, traces in self.stored.items():
                for row in traces if family in asked else ():
                    yield row

        return rows()


async def _corrected(
    monkeypatch: pytest.MonkeyPatch, stored: dict[tuple[str, str], list[Any]]
) -> tuple[int, list[tuple[str, Any]]]:
    """What the correction returns and, in order, what it read, locked and wrote."""
    session = _CountSession(stored)

    def noted(step: str):
        """A stand-in noting the families *step* was given."""

        async def call(_session: Any, given: Any, jobs: Any = None) -> None:
            """Note them, and the jobs whose boards alone are to be marked."""
            noted = sorted(given)
            session.log.append((step, noted if jobs is None else (noted, {*jobs})))

        return call

    async def write(_session: Any, model: Any, rows: dict[Any, Any]) -> None:
        """Note the stored values the projector's writer is given."""
        assert model is TrialMetricValue
        session.log.append(("write", list(rows.values())))

    monkeypatch.setattr(score_projection, "_write_projection", write)
    monkeypatch.setattr(board_inputs, "lock_families", noted("lock"))
    monkeypatch.setattr(analyze_stats, "mark_family_boards", noted("mark"))

    @asynccontextmanager
    async def sessions():
        """The one session."""
        yield session

    return await _backfill_call_counts(sessions), session.log  # type: ignore[arg-type]


async def test_the_start_pass_counts_stored_script_calls_and_marks_their_boards(
    monkeypatch: pytest.MonkeyPatch,
):
    """The calls each stored script writes are counted again, one naming no tool as its
    own call, and the boards averaging them are marked in the commit storing them."""
    mail = "await tools.mcp__mail__send({to:1});"
    both = _scripted(mail + mail, 'await tools.exec_command({cmd:"ls"});')
    stored = {
        ("org", "a"): [_row(1, both)],
        ("org", "b"): [_row(2, _scripted("text(1 + 1);"))],
    }
    written, log = await _corrected(monkeypatch, stored)
    [rows] = [value for step, value in log if step == "write"]
    assert {(r["trial_id"].int, r["metric_key"]): r["value"] for r in rows} == {
        (1, "tool_calls"): 3.0,
        (1, "mcp_calls"): 2.0,
        (1, "mcp_servers_used"): 1.0,
        (2, "tool_calls"): 1.0,
        (2, "mcp_calls"): 0.0,
        (2, "mcp_servers_used"): 0.0,
    }
    assert all(r["complete"] for r in rows)
    assert written == 6
    # Read under the lock a projection takes, and marked before the commit.
    assert [step for step, _ in log] == [
        "families",
        "lock",
        "traces",
        "write",
        "mark",
        "commit",
    ]
    assert dict(log)["lock"] == [*stored]
    assert dict(log)["mark"] == ([*stored], {UUID(int=1), UUID(int=2)})


async def test_a_read_trace_showing_no_mcp_call_is_stored_as_zero(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trace of no call, or of the harness's own tools, gets both MCP measures as 0;
    one calling a tool no row names stays unknown and is not written or marked."""
    stored = {
        ("org", "a"): [
            _row(1, _called()),
            _row(2, _called(("exec_command", {"cmd": "ls"}))),
            _row(3, _called(("clock__curr_time", {}))),
        ]
    }
    written, log = await _corrected(monkeypatch, stored)
    [rows] = [value for step, value in log if step == "write"]
    assert {(r["trial_id"].int, r["metric_key"]): r["value"] for r in rows} == {
        (1, "tool_calls"): 0.0,
        (1, "mcp_calls"): 0.0,
        (1, "mcp_servers_used"): 0.0,
        (2, "tool_calls"): 1.0,
        (2, "mcp_calls"): 0.0,
        (2, "mcp_servers_used"): 0.0,
    }
    assert written == 6
    assert dict(log)["mark"] == ([*stored], {UUID(int=1), UUID(int=2)})


async def test_only_boards_averaging_a_corrected_trial_are_marked(
    monkeypatch: pytest.MonkeyPatch,
):
    """A run with no scored outcome has its counts stored and marks no board, as the
    cards average scored attempts alone; beside a scored one, only that job marks."""
    idle = _called()
    stored = {("org", "a"): [_row(1, idle, averaged=False)]}
    written, log = await _corrected(monkeypatch, stored)
    assert written == 3
    assert [step for step, _ in log] == [
        "families",
        "lock",
        "traces",
        "write",
        "commit",
    ]
    stored[("org", "b")] = [_row(2, idle)]
    _, log = await _corrected(monkeypatch, stored)
    assert dict(log)["mark"] == ([*stored], {UUID(int=2)})


async def test_a_start_finding_only_unknown_traces_writes_and_marks_nothing(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trace that stays unknown is found at each start, which must rebuild nothing."""
    unknown = _called(("clock__curr_time", {}))
    written, log = await _corrected(monkeypatch, {("org", "a"): [_row(1, unknown)]})
    assert written == 0
    assert not {"write", "mark"} & {step for step, _ in log}


async def test_a_start_with_every_call_counted_locks_and_marks_nothing(
    monkeypatch: pytest.MonkeyPatch,
):
    """The second start finds no family, so it takes no lock and marks no board."""
    written, log = await _corrected(monkeypatch, {})
    assert written == 0
    assert [step for step, _ in log] == ["families"]


async def test_the_correction_frees_each_batch_of_families_before_the_next(
    monkeypatch: pytest.MonkeyPatch,
):
    """Each batch commits its counts and marks its own boards before the next is locked,
    so a family another projection holds keeps no other batch's families waiting."""
    monkeypatch.setattr(board_inputs, "FAMILIES_PER_COMMIT", 2)
    families = [("org", "a"), ("org", "b"), ("org", "c")]
    script = _scripted('await tools.exec_command({cmd:"ls"});')
    written, log = await _corrected(
        monkeypatch,
        {f: [_row(i, script)] for i, f in enumerate(families, 1)},
    )
    assert written == 9
    assert [
        {row["trial_id"].int for row in rows} for step, rows in log if step == "write"
    ] == [{1, 2}, {3}]
    assert [entry for entry in log if entry[0] in ("lock", "mark", "commit")] == [
        ("lock", families[:2]),
        ("mark", (families[:2], {UUID(int=1), UUID(int=2)})),
        ("commit", None),
        ("lock", families[2:]),
        ("mark", (families[2:], {UUID(int=3)})),
        ("commit", None),
    ]


async def test_a_trace_another_writer_replaced_writes_and_marks_nothing(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trace no longer fully read has no count to store; its refresh projects it."""
    gone = _row(1, {"trace_status": "unavailable"})
    written, log = await _corrected(monkeypatch, {("org", "a"): [gone]})
    assert written == 0
    assert [step for step, _ in log] == ["families", "lock", "traces", "commit"]


def test_retry_spend_sums_each_earlier_receipt_once_and_skips_unreadable_ones():
    """Receipts shaped as `usage_by_root` stores them: the counted one is not spend,
    two earlier ones sum, a receipt with no trial id is skipped, a bare one counts."""
    root, a, b = "r", "a", "b"
    receipts: list[dict[str, str | None]] = [
        {"receipt_trial_id": root},
        {"receipt_trial_id": a},
        {"receipt_trial_id": b},
        {"receipt_trial_id": None},
    ]
    measured = {(a, "cost_usd"): 1.0, (b, "cost_usd"): 0.5, (root, "cost_usd"): 9.0}
    assert retry_spend(receipts, root, measured) == {
        "retried_attempts": 2.0,
        "retried:cost_usd": 1.5,
    }
    assert retry_spend([{"receipt_trial_id": root}], root, measured) == {}
