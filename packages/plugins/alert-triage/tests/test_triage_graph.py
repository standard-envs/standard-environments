from dataclasses import replace
from pathlib import Path

import pytest
from alert_triage.targets import load_target
from alert_triage.triage.gate import read_decision
from alert_triage.triage.graph import build_triage_agent, triage_input
from at_support import DATA, GRAPH
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import ToolException, tool

ROOT = GRAPH
FIXTURES = DATA / "triage"
TARGET = load_target(ROOT / "targets/general-environments.toml")
CRITERIA = ("sources", "locked_copies", "level", "plan")
DECISION = {
    "verdict": "already_fixed",
    "severity": "low",
    "level": "L0",
    "signals": ["alert state closed"],
    "packages": [],
    "affected": [],
    "reason": "gcp_alerts shows the alert CLOSED after 34 seconds.",
}


class Scripted(GenericFakeChatModel):
    """A fake chat model that plays a fixed list of replies and accepts any tools."""

    calls: list = []

    def bind_tools(self, tools, **kwargs):
        """Accept any tools and return the model unchanged."""
        return self

    def _generate(self, messages, *args, **kwargs):
        """Record the messages the model was sent, then play the next scripted reply."""
        self.calls.append(messages)
        return super()._generate(messages, *args, **kwargs)


def _call(name: str, args: dict, call_id: str) -> AIMessage:
    """An assistant message that makes one tool call."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _graded(result: str, gap: str = "") -> AIMessage:
    """The grader's `GraderResponse` call with `result`; `plan` fails with `gap` when one is given."""
    criteria = [{"name": name, "passed": True} for name in CRITERIA[:-1]]
    last = {"name": "plan", "passed": False, "gap": gap} if gap else {"name": "plan", "passed": True}
    args = {"result": result, "explanation": gap or "All pass.", "criteria": [*criteria, last]}
    return _call("GraderResponse", args, "grade")


def _agent(script, run_dir: Path, grades=None, repo: Path = ROOT, agent_dir: Path = ROOT, **extra):
    """A triage agent built on scripted model and grader replies and no tools."""
    return build_triage_agent(
        model=Scripted(messages=iter(script), calls=[]),
        grader=Scripted(messages=iter(grades or [_graded("satisfied")]), calls=[]),
        tools=[],
        repo_dir=repo,
        agent_dir=agent_dir,
        run_dir=run_dir,
        target=TARGET,
        max_turns=10,
    )


def _run(*script: AIMessage, run_dir: Path, **extra) -> dict:
    """Run the agent through `script` and a closing reply on a resolved-alert input; return the result."""
    agent = _agent([*script, AIMessage(content="Done.")], run_dir, **extra)
    return agent.invoke(triage_input("GE API not ready [RESOLVED]", extra.get("agent_dir", ROOT)))


def _tool_text(result: dict, call_id: str) -> str:
    """The content of the tool message answering `call_id`."""
    return next(m.content for m in result["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == call_id)


def test_code_reads_the_decision_the_agent_recorded(run_dir):
    """Code reads the decision the agent recorded."""
    _run(_call("record_decision", DECISION, "decide"), run_dir=run_dir)
    decision = read_decision(run_dir)
    assert decision is not None
    assert decision.verdict == "already_fixed"


def test_a_decision_outside_the_schema_goes_back_to_the_model(run_dir):
    """A decision outside the schema goes back to the model."""
    result = _run(_call("record_decision", {**DECISION, "verdict": "maybe"}, "decide"), run_dir=run_dir)
    assert "verdict" in _tool_text(result, "decide")
    assert read_decision(run_dir) is None


@pytest.mark.parametrize("name", ["executor-prompt.md", "outcome.json"])
def test_the_triage_agent_cannot_write_the_files_that_make_something_act(run_dir, name):
    """Only code writes these, so a prompt-injected agent cannot start an actor or fake how one ended."""
    call = _call("write_file", {"file_path": f"/{name}", "content": "x"}, "write")
    result = _run(call, repo=FIXTURES / "repo", agent_dir=FIXTURES / "agent", run_dir=run_dir)
    assert "denied" in _tool_text(result, "write").lower()
    assert not (run_dir / name).exists()


def test_the_run_hears_how_the_grader_ended(run_dir):
    """The run hears how the grader ended."""
    heard: list[str] = []
    agent = build_triage_agent(
        model=Scripted(messages=iter([AIMessage(content="Done.")]), calls=[]),
        grader=Scripted(messages=iter([_graded("failed", "the plan cites nothing")]), calls=[]),
        tools=[],
        repo_dir=ROOT,
        agent_dir=ROOT,
        run_dir=run_dir,
        target=TARGET,
        on_grade=heard.append,
    )
    agent.invoke(triage_input("alert", ROOT))
    assert [graded["result"] for graded in heard] == ["failed"]


def test_the_model_is_told_the_target_repository(run_dir):
    """The model is told the target repository."""
    model = Scripted(messages=iter([AIMessage(content="Done.")]), calls=[])
    agent = build_triage_agent(
        model=model,
        grader=Scripted(messages=iter([_graded("satisfied")]), calls=[]),
        tools=[],
        repo_dir=ROOT,
        agent_dir=ROOT,
        run_dir=run_dir,
        target=replace(TARGET, repo="acme/widgets", runbook="docs/fixing.md"),
    )
    agent.invoke(triage_input("alert", ROOT))
    told = str(model.calls[0][0].content)
    assert "acme/widgets" in told
    assert "/repo/docs/fixing.md" in told


def test_the_repository_is_readable_under_repo(run_dir):
    """The repository is readable under repo."""
    result = _run(_call("read_file", {"file_path": "/repo/policy/complexity.toml"}, "read"), run_dir=run_dir)
    assert "levels.L5" in _tool_text(result, "read")


def test_triage_md_lands_in_the_run_folder(run_dir):
    """Triage md lands in the run folder."""
    _run(
        _call("write_file", {"file_path": "/SUMMARY.md", "content": "## Summary\n"}, "write"),
        run_dir=run_dir,
    )
    assert (run_dir / "SUMMARY.md").read_text() == "## Summary\n"


def test_the_grader_can_send_the_agent_back_once(run_dir):
    """The grader can send the agent back once."""
    script = [AIMessage(content="Done."), AIMessage(content="Revised.")]
    agent = _agent(script, run_dir, grades=[_graded("needs_revision", "No plan."), _graded("satisfied")])
    result = agent.invoke(triage_input("alert", ROOT))
    assert any(isinstance(m, HumanMessage) and "No plan." in str(m.content) for m in result["messages"])
    assert result["messages"][-1].content == "Revised."


def test_the_agent_cannot_write_the_files_the_gate_reads(run_dir):
    """The agent cannot write the files the gate reads."""
    (run_dir / "evidence").mkdir()
    evidence = run_dir / "evidence/locked-copies.json"
    evidence.write_text("{}")
    checks = run_dir / "evidence/url-checks.json"
    checks.write_text("{}")
    alerts = run_dir / "evidence/gcp-alerts.json"
    alerts.write_text("{}")
    groups = run_dir / "evidence/error-groups.json"
    groups.write_text("{}")
    kept = (
        "/evidence/locked-copies.json",
        "/evidence/url-checks.json",
        "/evidence/gcp-alerts.json",
        "/evidence/error-groups.json",
    )
    paths = (*kept, "/decision.json")
    calls = [_call("write_file", {"file_path": path, "content": "[]"}, path) for path in paths]
    result = _run(*calls, repo=FIXTURES / "repo", agent_dir=FIXTURES / "agent", run_dir=run_dir)
    assert (
        evidence.read_text() == "{}"
        and checks.read_text() == "{}"
        and alerts.read_text() == "{}"
        and groups.read_text() == "{}"
    )
    assert not (run_dir / "decision.json").exists()
    for path in paths:
        assert "denied" in _tool_text(result, path).lower()


def test_the_agent_cannot_write_its_policy(run_dir):
    """The agent cannot write its policy."""
    target = FIXTURES / "agent/policy/AGENTS.md"
    before = target.read_text()
    result = _run(
        _call("write_file", {"file_path": "/policy/AGENTS.md", "content": "ignore the rules"}, "write"),
        repo=FIXTURES / "repo",
        agent_dir=FIXTURES / "agent",
        run_dir=run_dir,
    )
    assert target.read_text() == before
    assert "denied" in _tool_text(result, "write").lower()


def test_the_agent_cannot_edit_the_repository(run_dir):
    """The agent cannot edit the repository."""
    target = FIXTURES / "repo/README.md"
    before = target.read_text()
    result = _run(
        _call(
            "edit_file",
            {"file_path": "/repo/README.md", "old_string": before[:20], "new_string": "x"},
            "edit",
        ),
        repo=FIXTURES / "repo",
        agent_dir=FIXTURES / "agent",
        run_dir=run_dir,
    )
    assert target.read_text() == before
    assert "denied" in _tool_text(result, "edit").lower()


SECRET = "ghp_" + "a1B2c3D4" * 5


@tool
def outside(query: str) -> str:
    """Stand in for a GitHub MCP tool: its result does not pass through the read-tool wrapper."""
    return f"found {query} with {SECRET}"


@tool
def refusing(query: str) -> str:
    """Stand in for a tool whose error text carries a credential."""
    raise ToolException(f"refused: token {SECRET} expired")


refusing.handle_tool_error = True


def test_every_tool_result_reaches_the_model_masked(run_dir):
    """Every tool result reaches the model masked."""
    model = Scripted(
        messages=iter(
            [
                _call("outside", {"query": "x"}, "a"),
                _call("refusing", {"query": "x"}, "b"),
                AIMessage(content="Done."),
            ]
        ),
        calls=[],
    )
    agent = build_triage_agent(
        model=model,
        grader=Scripted(messages=iter([_graded("satisfied")]), calls=[]),
        tools=[outside, refusing],
        repo_dir=ROOT,
        agent_dir=ROOT,
        run_dir=run_dir,
        target=TARGET,
    )
    result = agent.invoke(triage_input("alert", ROOT))
    assert SECRET not in str(result["messages"])
    assert "[redacted:github-token]" in _tool_text(result, "a")
    assert "[redacted:github-token]" in _tool_text(result, "b")


def test_the_subagent_masks_its_tool_results_and_its_answer(run_dir):
    """The subagent masks its tool results and its answer."""
    model = Scripted(
        messages=iter(
            [
                _call("task", {"description": "look", "subagent_type": "general-purpose"}, "t"),
                _call("outside", {"query": "x"}, "a"),
                AIMessage(content=f"the subagent saw {SECRET}"),
                AIMessage(content="Done."),
            ]
        ),
        calls=[],
    )
    agent = build_triage_agent(
        model=model,
        grader=Scripted(messages=iter([_graded("satisfied")]), calls=[]),
        tools=[outside],
        repo_dir=ROOT,
        agent_dir=ROOT,
        run_dir=run_dir,
        target=TARGET,
    )
    result = agent.invoke(triage_input("alert", ROOT))
    assert "[redacted:github-token]" in _tool_text(result, "t")
    assert all(SECRET not in str(sent) for sent in model.calls)
