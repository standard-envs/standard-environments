"""Pins for harbor-patches#98, #99, #101 and #105, read from the installed Harbor, so
a replay that loses one of its rules fails at the pin move."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Module scope: litellm takes ~2 s to import, so it loads at collection, not in a test.
# rewardkit names stay in each test, so a bad pin fails that test, not collection.
import litellm
import pytest

_GRAMMAR_REFUSAL = (
    "The compiled grammar is too large, which would cause performance issues."
)
_SYSTEM_ONLY_REFUSAL = "Anthropic requires at least one non-system message."
# Anthropic's strict-schema limit on Haiku 5.5, as measured in harbor-patches#98
# (2026-11-13); the stub provider refuses a schema past it.
_MAX_SCHEMA_PROPERTIES = 24
# What each criterion an accepted request grades reports, so usage can be summed.
_TOKENS_IN = 100
_TOKENS_OUT = 10
_COST = 0.001
# The top of the two-point Likert scale the mixed-format parts use, normalized to 1.0.
_LIKERT_TOP = 2


def _bad_request(message: str) -> Any:
    """A LiteLLM bad-request error carrying a provider's refusal text."""
    return litellm.BadRequestError(message=message, model="m", llm_provider="openai")


def _refusing_judge(
    monkeypatch: pytest.MonkeyPatch, scored: list[str] | None = None
) -> list[dict[str, Any]]:
    """Answer name-free schemas for *scored*, named schemas with their top values;
    return the requests received by the Anthropic-like fake."""
    from rewardkit import judges

    sent: list[dict[str, Any]] = []

    async def answer(**kwargs: Any) -> SimpleNamespace:
        """Record the request, refuse a system-only one or a schema over 24 criteria."""
        roles = [message["role"] for message in kwargs["messages"]]
        schema = kwargs["response_format"]["json_schema"]["schema"]
        names = list(schema["properties"])
        text = "\n".join(_message_text(message) for message in kwargs["messages"])
        sent.append({"roles": roles, "names": names, "text": text})
        if roles == ["system"]:
            raise _bad_request(_SYSTEM_ONLY_REFUSAL)
        if len(names) > _MAX_SCHEMA_PROPERTIES:
            raise _bad_request(_GRAMMAR_REFUSAL)
        if names == ["scores"]:
            entries = [
                {"criterion": name, "score": "yes", "reasoning": "ok"}
                for name in scored or []
            ]
            reply: dict[str, Any] = {"scores": entries}
        else:
            reply = {name: _top(schema["properties"][name]) for name in names}
        return _billed(json.dumps(reply), len(names))

    monkeypatch.setattr(judges.litellm, "acompletion", answer)
    return sent


def _billed(content: str, graded: int) -> SimpleNamespace:
    """An accepted reply carrying *content*, billed for *graded* criteria."""
    usage = SimpleNamespace(
        prompt_tokens=_TOKENS_IN * graded, completion_tokens=_TOKENS_OUT * graded
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=usage,
        _hidden_params={"response_cost": _COST * graded},
    )


def _message_text(message: dict[str, Any]) -> str:
    """A request message's text, from a plain string or from its text blocks."""
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(block.get("text", "") for block in content)


def _top(entry: dict[str, Any]) -> dict[str, Any]:
    """The top score for one criterion's entry schema: yes, or the Likert maximum."""
    score = entry.get("properties", {}).get("score", {})
    top = _LIKERT_TOP if score.get("type") == "integer" else "yes"
    return {"score": top, "reasoning": "ok"}


@pytest.mark.parametrize(
    ("count", "request_sizes"),
    [
        (25, [25, 12, 13]),
        (49, [49, 24, 25, 12, 13]),
        (58, [58, 29, 14, 15, 29, 14, 15]),
    ],
)
async def test_the_pinned_rewardkit_grades_a_part_too_large_for_one_grammar_in_halves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    request_sizes: list[int],
) -> None:
    """A refused part of mixed score formats is halved until accepted; every criterion
    is graded once, in order, and usage sums the accepted requests."""
    from rewardkit import judges
    from rewardkit.models import Binary, Criterion, Likert, LLMJudge

    sent = _refusing_judge(monkeypatch)
    answer = tmp_path / "answer.md"
    answer.write_text("the agent's final report")
    # Mixed formats keep a schema naming every criterion, the one that can be refused.
    formats = [Binary(), Likert(points=_LIKERT_TOP)]
    criteria = [
        Criterion(description=f"r{i}", name=f"r{i:02d}", output_format=formats[i % 2])
        for i in range(count)
    ]
    weights = [float(i + 1) for i in range(count)]
    model = "openai/byok/acme/claude-haiku"

    result = await judges.arun_llm(
        LLMJudge(model=model, files=(str(answer),)), criteria, weights
    )

    assert [len(request["names"]) for request in sent] == request_sizes
    names = [criterion.name for criterion in criteria]
    graded = [
        name
        for request in sent
        if len(request["names"]) <= _MAX_SCHEMA_PROPERTIES
        for name in request["names"]
    ]
    assert graded == names
    assert [score.name for score in result.scores] == names
    assert [score.weight for score in result.scores] == weights
    assert all(score.value == 1.0 for score in result.scores)
    # Refused requests report no usage, so the total is one pass over every criterion.
    assert result.usage["input_tokens"] == _TOKENS_IN * count
    assert result.usage["output_tokens"] == _TOKENS_OUT * count
    assert result.usage["cost_usd"] == pytest.approx(_COST * count)
    assert result.usage["models"][model]["input_tokens"] == _TOKENS_IN * count


async def test_the_pinned_rewardkit_halves_keep_the_usage_billed_before_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply that fails to parse is still billed, so when its retry is refused as too
    large and halved, the halved result's usage counts that reply too."""
    from rewardkit import judges
    from rewardkit.models import Binary, Criterion, Likert, LLMJudge

    sizes: list[int] = []

    async def answer(**kwargs: Any) -> SimpleNamespace:
        """Reply with no JSON, refuse the retry as too large, then grade each half."""
        schema = kwargs["response_format"]["json_schema"]["schema"]
        names = list(schema["properties"])
        sizes.append(len(names))
        if len(sizes) == 2:
            raise _bad_request(_GRAMMAR_REFUSAL)
        reply = {name: _top(schema["properties"][name]) for name in names}
        return _billed(
            "no JSON here" if len(sizes) == 1 else json.dumps(reply), len(names)
        )

    monkeypatch.setattr(judges.litellm, "acompletion", answer)
    answer_file = tmp_path / "answer.md"
    answer_file.write_text("the agent's final report")
    formats = [Binary(), Likert(points=_LIKERT_TOP)]
    criteria = [
        Criterion(description=f"r{i}", name=f"r{i:02d}", output_format=formats[i % 2])
        for i in range(25)
    ]

    result = await judges.arun_llm(
        LLMJudge(model="openai/byok/acme/claude-haiku", files=(str(answer_file),)),
        criteria,
    )

    assert sizes == [25, 25, 12, 13]
    assert all(score.value == 1.0 for score in result.scores)
    # The unparsed reply billed all 25 criteria, and the halves billed them once more.
    assert result.usage["input_tokens"] == _TOKENS_IN * 25 * 2
    assert result.usage["cost_usd"] == pytest.approx(_COST * 25 * 2)


async def test_the_pinned_rewardkit_grades_a_large_part_of_one_format_in_one_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criteria sharing a score format get a schema naming none of them, so a part past
    the grammar limit goes out once (harbor-patches#105) instead of in halves."""
    from rewardkit import judges
    from rewardkit.models import Criterion, LLMJudge

    names = [f"r{i:02d}" for i in range(30)]
    sent = _refusing_judge(monkeypatch, scored=names)
    answer = tmp_path / "answer.md"
    answer.write_text("the agent's final report")

    result = await judges.arun_llm(
        LLMJudge(model="openai/byok/acme/claude-haiku", files=(str(answer),)),
        [Criterion(description=name, name=name) for name in names],
    )

    assert [request["names"] for request in sent] == [["scores"]]
    # The fake scores every name it was given, so the rubric itself must list all 30.
    assert [name for name in names if f"- '{name}':" not in sent[0]["text"]] == []
    assert [score.name for score in result.scores] == names
    assert all(score.value == 1.0 for score in result.scores)


async def test_the_pinned_rewardkit_does_not_split_any_other_bad_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the grammar refusal splits a part; a replay that splits on any bad request
    would hide a real error behind a retry."""
    from rewardkit import judges
    from rewardkit.models import Criterion, LLMJudge

    refusal = AsyncMock(side_effect=_bad_request("prompt is too long"))
    monkeypatch.setattr(judges.litellm, "acompletion", refusal)

    with pytest.raises(litellm.BadRequestError, match="prompt is too long"):
        await judges.arun_llm(
            LLMJudge(model="openai/byok/acme/claude-haiku"),
            [Criterion(description=f"r{i}", name=f"r{i}") for i in range(30)],
        )

    assert refusal.await_count == 1


async def test_the_pinned_rewardkit_retries_a_system_only_refusal_with_a_user_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batched criterion with no files sends only the system prompt, which LiteLLM
    refuses for Anthropic; the user turn is added after that refusal, never before."""
    from rewardkit import judges
    from rewardkit.models import Criterion, LLMJudge

    sent = _refusing_judge(monkeypatch)

    result = await judges.arun_llm(
        LLMJudge(model="openai/byok/acme/claude-haiku"),
        [Criterion(description="rate it", name="score")],
    )

    assert [request["roles"] for request in sent] == [["system"], ["system", "user"]]
    assert result.scores[0].value == 1.0


async def test_the_pinned_codex_uses_tmp_when_the_agent_cannot_enter_installed_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task that makes /installed-agent private to root left Codex no home; the
    agent now gets /tmp/codex-home, made afresh by root."""
    from harbor.agents.installed.codex import Codex
    from harbor.environments.base import ExecResult

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for name in ("CODEX_AUTH_JSON_PATH", "CODEX_FORCE_AUTH_JSON", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)

    async def exec_(command: str, **_: Any) -> ExecResult:
        """Answer the identity probe, and the home probe as an agent locked out."""
        stdout = ""
        if "CODEX_RUNTIME_ID" in command:
            stdout = "CODEX_RUNTIME_ID 500 500\n"
        elif "test -x /installed-agent/codex-home" in command:
            stdout = "\nCODEX_HOME_UNREACHABLE\n"
        return ExecResult(return_code=0, stdout=stdout, stderr="")

    environment = AsyncMock()
    environment.default_user = "agent"
    environment.exec.side_effect = exec_

    agent = Codex(logs_dir=tmp_path, model_name="openai/o3")
    await agent.run("do something", environment, AsyncMock())

    calls = environment.exec.call_args_list
    root = [
        call.kwargs["command"] for call in calls if call.kwargs.get("user") == "root"
    ]
    fresh = [
        command for command in root if "rm -rf /installed-agent/codex-home" in command
    ]
    assert len(fresh) == 1
    assert fresh[0].endswith(
        "rm -rf /installed-agent/codex-home /tmp/codex-home"
        " && mkdir -m 700 /tmp/codex-home && chown -h 500:500 /tmp/codex-home"
    )
    agent_envs = [call.kwargs["env"] for call in calls if call.kwargs.get("env")]
    assert agent_envs
    assert all(env["CODEX_HOME"] == "/tmp/codex-home" for env in agent_envs)
    assert agent.remote_session_logs_dir.as_posix() == "/tmp/codex-home/sessions"


_FROZEN = {
    "LD_PRELOAD": "/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1",
    "FAKETIME": "@2026-02-12 10:00:00",
}


async def _claude_launch(logs_dir: Path, task_env: dict[str, str]) -> Any:
    """Run the installed Claude Code on a task with this env; return its launch."""
    from harbor.agents.installed.claude_code import ClaudeCode

    environment = AsyncMock()
    environment.task_env_config.env = task_env
    environment.exec.return_value = AsyncMock(return_code=0, stdout="", stderr="")

    await ClaudeCode(logs_dir=logs_dir).run("do something", environment, AsyncMock())

    return next(
        call
        for call in environment.exec.call_args_list
        if "claude --verbose" in call.kwargs["command"]
    )


async def test_the_pinned_claude_code_runs_clear_of_a_task_preload_and_its_tools_get_it(
    tmp_path: Path,
) -> None:
    """Claude's Bun binary exits at start under a task's libfaketime; it now runs with
    LD_PRELOAD cleared and the task's values go to its tools through settings.json."""
    launch = await _claude_launch(tmp_path, _FROZEN)

    assert launch.kwargs["env"]["LD_PRELOAD"] == ""
    command = launch.kwargs["command"]
    target = '> "$CLAUDE_CONFIG_DIR/settings.json";'
    assert target in command
    # Run the write in a real shell and read back what Claude's tools would get.
    subprocess.run(
        ["bash", "-c", command[: command.index(target) + len(target)]],
        env={"CLAUDE_CONFIG_DIR": str(tmp_path), "PATH": os.environ["PATH"]},
        check=True,
        timeout=5,
    )
    assert json.loads((tmp_path / "settings.json").read_text()) == {"env": _FROZEN}


@pytest.mark.parametrize("task_env", [{}, {"LD_PRELOAD": ""}])
async def test_the_pinned_claude_code_runs_a_task_without_a_preload_as_before(
    tmp_path: Path, task_env: dict[str, str]
) -> None:
    """A task with no preload gets the same command and env as before: nothing cleared,
    no settings file written."""
    launch = await _claude_launch(tmp_path, task_env)

    assert "LD_PRELOAD" not in launch.kwargs["env"]
    assert "settings.json" not in launch.kwargs["command"]


# Claude Code's stream-json event when the requested model refuses and the CLI goes on
# with another one, as harbor-patches#99's own tests write it.
_FALLBACK_EVENT = {
    "type": "system",
    "subtype": "model_refusal_fallback",
    "trigger": "refusal",
    "direction": "retry",
    "api_refusal_category": "bio",
    "content": "Sonnet 5.5's safeguards flagged this message.",
}
# The two other stops harbor-patches#100 records, as trials a6fa87d8 and 0fa109b8 logged
# them: no model could go on, or the same model went on with the stop noted.
_NO_FALLBACK_EVENT = {
    "type": "system",
    "subtype": "model_refusal_no_fallback",
    "original_model": "claude-haiku-5-5",
    "api_refusal_category": "bio",
}
_STOPPED_EVENT = {
    "type": "system",
    "subtype": "informational",
    "content": "Fable 5.2's safeguards stopped the response above · continuing once"
    " with that noted",
    "level": "notice",
}
_SAFETY_STOPS = [_FALLBACK_EVENT, _NO_FALLBACK_EVENT, _STOPPED_EVENT]


def _single_step_trial(tmp_path: Path, error: Exception, agent: Any = None) -> Any:
    """A single-step trial whose agent phase raises *error*, with a real agent (Claude
    Code unless given) reading `tmp_path` and a stub verifier that would award 1."""
    from harbor.agents.installed.claude_code import ClaudeCode
    from harbor.models.verifier.result import VerifierResult
    from harbor.trial.single_step import SingleStepTrial

    # Review finding shown invalid (no real Trial): Harbor's own trial tests build one
    # this way too, since a real one needs a task dir, an environment and a config;
    # these are the attributes `_run_agent` and `_run_verifier` read on 41ce858c4c.
    trial = object.__new__(SingleStepTrial)
    trial.agent_environment = SimpleNamespace(egress_policy_failed=False)
    trial.config = SimpleNamespace(
        verifier=SimpleNamespace(disable=False), override_error_policy={}
    )
    trial.task = SimpleNamespace(
        instruction="solve the task",
        config=SimpleNamespace(
            agent=SimpleNamespace(user=None), verifier=SimpleNamespace(user=None)
        ),
    )
    trial._result = SimpleNamespace(
        verifier=None, verifier_result=None, exception_info=None
    )
    trial.paths = SimpleNamespace(
        artifacts_dir=tmp_path, exception_message_path=tmp_path / "exception.txt"
    )
    trial.logger = MagicMock()
    trial._agent_timeout_sec = 60.0
    trial._verifier_timeout_sec = 45.0
    trial._load_trajectory = None
    trial._now = MagicMock(return_value=datetime.now(UTC))
    trial._emit = AsyncMock()
    trial._sync_agent_output = AsyncMock()
    trial._run_agent_phase = AsyncMock(side_effect=error)
    trial._run_separate_verifier = AsyncMock(
        return_value=VerifierResult(rewards={"reward": 1})
    )
    trial._run_shared_verifier = AsyncMock()
    trial.agent = agent or ClaudeCode(logs_dir=tmp_path)
    return trial


@pytest.mark.parametrize(
    ("raised", "events", "recorded", "reward"),
    [
        ("AgentSafetyRefusalError", [], "AgentSafetyRefusalError", 0),
        *(
            ("AgentTimeoutError", [stop], "AgentSafetyRefusalError", 0)
            for stop in _SAFETY_STOPS
        ),
        ("AgentTimeoutError", [{"type": "assistant"}], "AgentTimeoutError", 1),
    ],
)
async def test_the_pinned_harbor_scores_a_refusal_0_without_its_verifier(
    tmp_path: Path,
    raised: str,
    events: list[dict[str, Any]],
    recorded: str,
    reward: int,
) -> None:
    """A refusal, or a timeout whose synced Claude Code stream shows one, is recorded
    as a refusal and scores 0 unverified; a plain timeout still goes to the verifier."""
    from harbor.agents.installed.base import AgentSafetyRefusalError
    from harbor.models.task.verifier_mode import VerifierEnvironmentMode
    from harbor.trial.errors import AgentTimeoutError

    errors = {
        "AgentSafetyRefusalError": AgentSafetyRefusalError,
        "AgentTimeoutError": AgentTimeoutError,
    }
    stream = "".join(json.dumps(event) + "\n" for event in events)

    async def sync(_target: Any) -> None:
        """The stream reaches the host only when the logs sync, as on a remote VM."""
        (tmp_path / "claude-code.txt").write_text(stream)

    trial = _single_step_trial(tmp_path, errors[raised](raised))
    trial._sync_agent_output = AsyncMock(side_effect=sync)

    with patch(
        "harbor.trial.single_step.resolve_task_verifier_mode",
        return_value=VerifierEnvironmentMode.SEPARATE,
    ):
        await trial._run_agent()
        await trial._run_verifier()

    assert trial.result.exception_info.exception_type == recorded
    assert trial.result.verifier_result.rewards == {"reward": reward}
    assert trial._run_separate_verifier.await_count == (1 if reward else 0)


@pytest.mark.parametrize(
    "raised", ["ContextLengthExceededError", "OutputLengthExceededError"]
)
async def test_the_pinned_harbor_grades_a_trial_whose_agent_spent_its_budget(
    tmp_path: Path, raised: str
) -> None:
    """A one-machine agent out of context or output tokens is recorded and graded, as
    the multi-step and two-VM flows are, instead of voiding its trial (#125)."""
    from harbor.llms import base
    from harbor.models.task.verifier_mode import VerifierEnvironmentMode
    from harbor.trial.verification import reached_verification

    trial = _single_step_trial(tmp_path, getattr(base, raised)(raised))

    with patch(
        "harbor.trial.single_step.resolve_task_verifier_mode",
        return_value=VerifierEnvironmentMode.SEPARATE,
    ):
        await trial._run_agent()
        await trial._run_verifier()

    assert trial.result.exception_info.exception_type == raised
    assert trial.result.verifier_result.rewards == {"reward": 1}
    assert trial._run_separate_verifier.await_count == 1
    assert reached_verification(trial.result)


@pytest.mark.parametrize("stop", [*_SAFETY_STOPS, None])
async def test_the_pinned_claude_code_raises_the_refusal_when_its_run_ends_after_one(
    tmp_path: Path, stop: dict[str, Any] | None
) -> None:
    """A Claude Code run that exits 0 after any safety-stop event raises the refusal the
    trial scores 0; the same run without one ends normally."""
    from harbor.agents.installed.base import AgentSafetyRefusalError
    from harbor.agents.installed.claude_code import ClaudeCode

    events: list[dict[str, Any]] = [stop] if stop is not None else []
    events.append({"type": "result", "is_error": False, "total_cost_usd": 0.42})
    stream = "".join(json.dumps(event) + "\n" for event in events)

    async def run(command: str, **_: Any) -> SimpleNamespace:
        """Every command exits 0, and the CLI prints the stream."""
        stdout = stream if "claude --verbose" in command else ""
        return SimpleNamespace(return_code=0, stdout=stdout, stderr="")

    environment = AsyncMock()
    environment.default_user = "agent"
    environment.task_env_config.env = {}
    environment.exec.side_effect = run
    ending = (
        pytest.raises(AgentSafetyRefusalError, match=stop["subtype"])
        if stop is not None
        else contextlib.nullcontext()
    )

    with ending:
        await ClaudeCode(logs_dir=tmp_path).run(
            "solve the task", environment, AsyncMock()
        )


# OpenAI's stop as trial 43f664db's agent record carried it (gpt-6.1-sol, 2026-11-17).
_BIOLOGY_STOP = (
    "This content was flagged for possible biological risk. If this seems wrong, try "
    "rephrasing your request. We are continuously refining our work in detecting "
    "biological risk, and you can read more about our approach in our blog post: "
    "https://openai.com/index/preparing-for-future-ai-capabilities-in-biology"
)
#: Both harness events `codex exec --json` writes a provider stop in.
_CODEX_STOP_EVENTS = pytest.mark.parametrize(
    "stop",
    [
        {"type": "turn.failed", "error": {"message": _BIOLOGY_STOP}},
        {"type": "error", "message": _BIOLOGY_STOP},
    ],
    ids=["turn.failed", "error"],
)


def _codex_stopped(stop: dict[str, Any]) -> str:
    """A `codex exec --json` stream that starts a thread, then carries *stop*."""
    events = ({"type": "thread.started", "thread_id": "t1"}, stop)
    return "".join(json.dumps(event) + "\n" for event in events)


@_CODEX_STOP_EVENTS
async def test_the_pinned_codex_raises_the_refusal_for_a_biology_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: dict[str, Any]
) -> None:
    """Red on 5f779de2: OpenAI's biology stop matched no needle, so the run raised
    `NonZeroAgentExitCodeError` and was graded; every category is now a refusal."""
    from harbor.agents.installed.base import AgentSafetyRefusalError
    from harbor.agents.installed.codex import Codex
    from harbor.environments.base import ExecResult

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for name in ("CODEX_AUTH_JSON_PATH", "CODEX_FORCE_AUTH_JSON", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)

    async def exec_(command: str, **_: Any) -> ExecResult:
        """Answer the identity probe; `codex exec` fails with the provider's stop."""
        if "CODEX_RUNTIME_ID" in command:
            return ExecResult(return_code=0, stdout="CODEX_RUNTIME_ID 500 500\n")
        if "codex exec" in command:
            return ExecResult(return_code=1, stdout=_codex_stopped(stop), stderr="")
        return ExecResult(return_code=0, stdout="", stderr="")

    environment = AsyncMock()
    environment.default_user = "agent"
    environment.exec.side_effect = exec_

    with pytest.raises(AgentSafetyRefusalError, match="biological risk"):
        await Codex(logs_dir=tmp_path, model_name="openai/gpt-6.1-sol").run(
            "solve the task", environment, AsyncMock()
        )


@_CODEX_STOP_EVENTS
async def test_the_pinned_harbor_scores_a_codex_timeout_after_a_stop_0(
    tmp_path: Path, stop: dict[str, Any]
) -> None:
    """Red on 5f779de2: only Claude Code read its synced logs for a refusal, so a Codex
    timeout after a stop went to the verifier; it now scores 0 unverified."""
    from harbor.agents.installed.codex import Codex
    from harbor.models.task.verifier_mode import VerifierEnvironmentMode
    from harbor.trial.errors import AgentTimeoutError

    async def sync(_target: Any) -> None:
        """The output reaches the host only when the logs sync, as on a remote VM."""
        (tmp_path / "codex.txt").write_text(_codex_stopped(stop))

    trial = _single_step_trial(
        tmp_path,
        AgentTimeoutError("AgentTimeoutError"),
        Codex(logs_dir=tmp_path, model_name="openai/gpt-6.1-sol"),
    )
    trial._sync_agent_output = AsyncMock(side_effect=sync)

    with patch(
        "harbor.trial.single_step.resolve_task_verifier_mode",
        return_value=VerifierEnvironmentMode.SEPARATE,
    ):
        await trial._run_agent()
        await trial._run_verifier()

    assert trial.result.exception_info.exception_type == "AgentSafetyRefusalError"
    assert trial.result.verifier_result.rewards == {"reward": 0}
    assert trial._run_separate_verifier.await_count == 0


_GEMINI_FILTER_NOTICE = (
    "This request was blocked by Gemini's filters. They can occasionally trigger "
    "by mistake on safe coding, security, or biology-related queries. Please try "
    "rephrasing your prompt. You can [send feedback]"
    "(https://aistudio.google.com/docs/troubleshooting#file-bug) or read more about "
    "[our policies here](https://policies.google.com/terms/generative-ai/use-policy).\n"
)
_GEMINI_ZERO_USAGE = {
    "input_tokens": 0,
    "output_tokens": 0,
    "thinking_tokens": 0,
    "cache_read_tokens": 0,
    "total_tokens": 0,
}


def _agy_filter_stream(**changes: Any) -> str:
    """One-turn zero-token Antigravity SUCCESS result carrying the Gemini notice."""
    payload = {
        "conversation_id": "c1",
        "status": "SUCCESS",
        "num_turns": 1,
        "usage": _GEMINI_ZERO_USAGE,
        "response": _GEMINI_FILTER_NOTICE,
        **changes,
    }
    return (
        '{"event":"init"}\n' + json.dumps({"event": "result", "result": payload}) + "\n"
    )


def _agy_environment(tmp_path: Path, stream: str, notice: str) -> AsyncMock:
    """Mock sandbox that emits *stream* and writes the model's trajectory record."""
    from harbor.environments.base import ExecResult

    async def execute(command: str, **_: Any) -> ExecResult:
        """Supply the stream at launch and a model-named transcript on collection."""
        stdout = ""
        if "--output-format stream-json" in command:
            stdout = stream
            (tmp_path / "antigravity-stream.jsonl").write_text(stream)
        elif "transcript_full.jsonl" in command:
            record = {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "step_index": 1,
                "status": "DONE",
                "content": notice,
            }
            (tmp_path / "antigravity-cli.trajectory.jsonl").write_text(
                json.dumps(record)
            )
        return ExecResult(return_code=0, stdout=stdout, stderr="")

    environment = AsyncMock()
    environment.default_user = "agent"
    environment.task_env_config.env = {}
    environment.exec.side_effect = execute
    return environment


@pytest.mark.parametrize(
    "notice",
    [
        _GEMINI_FILTER_NOTICE,
        _GEMINI_FILTER_NOTICE.replace(
            "aistudio.google.com", "ai.google.dev/gemini-api"
        ),
    ],
    ids=["aistudio", "ai-dev"],
)
async def test_the_pinned_antigravity_raises_the_refusal_for_a_gemini_filter_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notice: str
) -> None:
    """A one-turn zero-token Gemini filter SUCCESS raises `AgentSafetyRefusalError`
    while keeping the model-named ATIF step for GE's call-evidence check (#153)."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.agents.installed.base import AgentSafetyRefusalError
    from harbor.models.agent.context import AgentContext

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    for name in ("ANTIGRAVITY_AUTH_JSON_PATH", "GEMINI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    agent = AntigravityCli(logs_dir=tmp_path, model_name="gemini/gemini-4-neon")
    stream = _agy_filter_stream(response=notice)
    environment = _agy_environment(tmp_path, stream, notice)
    context = AgentContext()

    with pytest.raises(AgentSafetyRefusalError, match="blocked by Gemini's filters"):
        await agent.run("solve the task", environment, context)

    agent.populate_context_post_run(context)
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert len(trajectory["steps"]) == 1
    assert trajectory["steps"][0]["source"] == "agent"
    assert trajectory["steps"][0]["model_name"] == "gemini/gemini-4-neon"
    assert context.n_input_tokens == context.n_output_tokens == 0


@pytest.mark.parametrize(
    "stream",
    [
        _agy_filter_stream(response="Done."),
        _agy_filter_stream(usage={**_GEMINI_ZERO_USAGE, "output_tokens": 1}),
        _agy_filter_stream(
            usage={k: 0 for k in _GEMINI_ZERO_USAGE if k != "thinking_tokens"}
        ),
        _agy_filter_stream(num_turns=2),
        _agy_filter_stream(status="ERROR"),
    ],
    ids=["ordinary", "nonzero-output", "missing-usage-key", "two-turns", "error"],
)
async def test_the_pinned_antigravity_leaves_non_filter_success_unraised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    """Only an exact one-turn zero-token Gemini filter notice raises (#153)."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.models.agent.context import AgentContext

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    for name in ("ANTIGRAVITY_AUTH_JSON_PATH", "GEMINI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    agent = AntigravityCli(logs_dir=tmp_path, model_name="gemini/gemini-4-neon")
    environment = _agy_environment(tmp_path, stream, "Done.")

    await agent.run("solve the task", environment, AgentContext())


async def test_the_pinned_harbor_scores_an_antigravity_gemini_filter_block_0(
    tmp_path: Path,
) -> None:
    """A Gemini filter refusal scores 0 without calling the verifier and is not
    retryable (#153)."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.agents.installed.base import AgentSafetyRefusalError
    from harbor.models.task.verifier_mode import VerifierEnvironmentMode

    from ge_core.harbor.error_policy import retry_can_help

    trial = _single_step_trial(
        tmp_path,
        AgentSafetyRefusalError(_GEMINI_FILTER_NOTICE.strip()),
        AntigravityCli(logs_dir=tmp_path, model_name="gemini/gemini-4-neon"),
    )

    with patch(
        "harbor.trial.single_step.resolve_task_verifier_mode",
        return_value=VerifierEnvironmentMode.SEPARATE,
    ):
        await trial._run_agent()
        await trial._run_verifier()

    assert trial.result.exception_info.exception_type == "AgentSafetyRefusalError"
    assert trial.result.verifier_result.rewards == {"reward": 0}
    assert trial._run_separate_verifier.await_count == 0
    assert not retry_can_help("AgentSafetyRefusalError")
