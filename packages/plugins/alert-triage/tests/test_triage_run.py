"""The triage role's graph: the alert read from its staged file, triage and the fixer run, the prompt written."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import alert_triage.execute.finish as finish_module
import pytest
from alert_triage import triage_run
from alert_triage.execute.pr_body import FIXER_VERDICT, VERDICT_HERE
from alert_triage.execute.worktree import git
from alert_triage.layout import RUN_FILE
from alert_triage.redact import redact
from alert_triage.targets import load_target
from at_support import GRAPH
from langchain_core.messages import AIMessage, HumanMessage
from step_world import ALERT, DECISION, REPORT

READ_TOKEN = "github-read-token-0123456789"
GOOGLE_TOKEN = "google-reader-token-0123456789"
GAP = "The plan names no file."
PR_URL = "https://github.com/davidbzyk/ge-smoke-target/pull/9"


def grade(result: str, iteration: int, gap: str = GAP) -> dict:
    """One `RubricEvaluation`, the object deepagents hands `on_evaluation` after each pass."""
    criteria: list[dict] = [{"name": "sources", "passed": True}]
    if result != "satisfied":
        criteria.append({"name": "plan", "passed": False, "gap": gap})
    return {"iteration": iteration, "result": result, "explanation": "Graded the report.", "criteria": criteria}


class Triage:
    """A triage agent that records a decision and writes the report, as the deep agent does."""

    def __init__(self, decision: dict | None, run_dir: Path, on_grade, status: str | None, gap: str) -> None:
        """Keep the decision to record, the run folder, the grade callback and what the grader will say."""
        self.decision, self.run_dir, self.input, self.on_grade = decision, run_dir, None, on_grade
        self.status, self.gap = status, gap

    async def astream(self, input_value, config=None, stream_mode=None):
        """Keep the input; write the decision and report when there is one, and report the grade status."""
        self.input = input_value
        if self.decision is not None:
            (self.run_dir / "decision.json").write_text(json.dumps(self.decision))
            (self.run_dir / "SUMMARY.md").write_text(REPORT)
        if self.status is not None:
            for iteration, result in enumerate(("needs_revision", self.status), start=1):
                self.on_grade(grade(result, iteration, self.gap))
        yield {"messages": [HumanMessage("alert"), AIMessage("triaged")]}


class Fixer:
    """A fixer that edits a.txt in its worktree, publishes with its tool, and reports its rounds."""

    def __init__(self, worktree: Path, home: Path, tools: list, system_prompt: str, seen: dict) -> None:
        """Keep the worktree, the HOME, the tools by name and the dict the run's observations go into."""
        self.worktree, self.home, self.seen = worktree, home, seen
        self.tools = {tool.name: tool for tool in tools}
        seen["system_prompt"] = system_prompt

    def stream(self, input_value, config, stream_mode):
        """Note the run file and plan, edit a.txt, publish, then report the rounds as the model would."""
        self.seen["run_file_present"] = (self.home / RUN_FILE).exists()
        self.seen["plan"] = input_value["messages"][0]["content"]
        (self.worktree / "a.txt").write_text("fixed\n")
        if self.seen.get("publishes", True):
            self.seen["published"] = json.loads(self.tools["publish"].invoke({}))
            if self.seen.get("reports", True):
                self.tools["report_rounds"].invoke({"state": "ready", "rounds": 2})
        yield {"messages": [HumanMessage("plan"), AIMessage("fixed a.txt")]}


class Run:
    """One run of the role in a HOME, with the agents replaced."""

    def __init__(
        self, tmp_path: Path, repo: Path, monkeypatch, decision: dict | None, status: str | None, gap: str
    ) -> None:
        """Lay out a HOME with the alert, the run file and a repo copy, and replace the agents."""
        self.home = tmp_path / "home"
        self.home.mkdir()
        shutil.copytree(repo, self.home / "repo", symlinks=True)
        self.inputs, self.out = self.home / "inputs", self.home / "alert-triage"
        self.inputs.mkdir()
        (self.inputs / "event.json").write_text(json.dumps(ALERT))
        (self.home / ".alert-triage").mkdir()
        run = {"target": "ge-smoke-target", "project": "proj", "github": READ_TOKEN, "google": GOOGLE_TOKEN}
        (self.home / RUN_FILE).write_text(json.dumps(run))
        self.seen: dict = {}
        self.agent: Triage | None = None
        monkeypatch.setenv("HOME", str(self.home))
        # The git identity `before` writes from the GitHub sign-in, and `gh` answering as that login.
        (self.home / ".gitconfig").write_text(
            "[user]\n    name = Octo Cat\n    email = 42+octo@users.noreply.github.com\n"
        )
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)

        def gh(repo, *args, stdin=None):
            """`gh` signed in, finding no open pull request and opening one at PR_URL."""
            self.seen.setdefault("gh", []).append((args, stdin))
            if args[:2] == ("api", "graphql"):
                pull = {
                    "state": "OPEN",
                    "isDraft": False,
                    "mergeStateStatus": "CLEAN",
                    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": "abc",
                                    "statusCheckRollup": {
                                        "contexts": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                                    },
                                }
                            }
                        ]
                    },
                }
                body = json.dumps({"data": {"repository": {"pullRequest": pull}}})
                return subprocess.CompletedProcess(args, 0, body, "")
            found = args[:2] != ("pr", "view")
            return subprocess.CompletedProcess(args, 0 if found else 1, f"{PR_URL}\n" if found else "", "")

        monkeypatch.setattr(finish_module, "_gh", gh)
        real = load_target(GRAPH / "targets/ge-smoke-target.toml")
        monkeypatch.setattr(triage_run, "load_target", lambda path: replace(real, pre_push_hook=""))

        @asynccontextmanager
        async def hub(server):
            """Stand in for `github_tools`, offering no tools."""
            yield []

        def build(**kwargs):
            """Stand in for `build_triage_agent`: make the scripted triage agent and keep it as `self.agent`."""
            self.agent = Triage(decision, kwargs["run_dir"], kwargs["on_grade"], status, gap)
            return self.agent

        monkeypatch.setattr(triage_run, "github_tools", hub)
        monkeypatch.setattr(triage_run, "github_server", lambda token: token)
        monkeypatch.setattr(triage_run, "build_triage_agent", build)
        monkeypatch.setattr(
            triage_run,
            "build_fixer_agent",
            lambda **kwargs: Fixer(kwargs["worktree"], self.home, kwargs["tools"], kwargs["system_prompt"], self.seen),
        )

    def invoke(self) -> dict:
        """Run `TriageRun` once on the staged inputs and return its result."""
        message = f"inputs: {self.inputs}\nreport: {self.out}\nTriage the alert."
        return asyncio.run(triage_run.TriageRun(object()).ainvoke({"messages": [{"role": "user", "content": message}]}))


@pytest.fixture
def run_for(tmp_path, repo, monkeypatch):
    """A factory for runs with the given decision and grade status."""

    def make(decision: dict | None, status: str | None = "satisfied", gap: str = GAP) -> Run:
        """Build a `Run` whose triage agent records `decision` and reports `status`, naming `gap` when it fails."""
        return Run(tmp_path, repo, monkeypatch, decision, status, gap)

    return make


@pytest.mark.parametrize("status", ["needs_revision", "failed", "max_iterations_reached", "grader_error", None])
def test_the_grader_never_stops_a_real_alert_from_reaching_its_actor(run_for, status):
    """Whatever the grader says, or if it never answers, the real alert goes on to its fix."""
    run = run_for(DECISION, status)
    run.invoke()
    assert (run.out / "decision.json").exists()
    assert (run.out / "executor-prompt.md").exists() or (run.out / "outcome.json").exists()


@pytest.mark.parametrize(
    ("status", "kept"),
    [
        ("max_iterations_reached", [grade("needs_revision", 1), grade("max_iterations_reached", 2)]),
        ("satisfied", [grade("needs_revision", 1), grade("satisfied", 2)]),
        (None, []),
    ],
)
def test_every_verdict_the_grader_gave_is_kept_in_the_report(run_for, status, kept):
    """A run can be audited afterwards: the report holds each pass's result, criteria and gaps, in order."""
    run = run_for(DECISION, status)
    run.invoke()
    assert json.loads((run.out / "grades.json").read_text()) == kept


def test_a_token_the_grader_quotes_is_masked_in_the_report(run_for):
    """What the grader quotes from the run is masked, like every other exit from the job."""
    run = run_for(DECISION, "needs_revision", gap=f"The plan pastes {READ_TOKEN} from a tool result.")
    run.invoke()
    text = (run.out / "grades.json").read_text()
    assert READ_TOKEN not in text and "[redacted]" in text


def test_the_agent_is_given_the_alert_from_the_staged_file_not_from_the_instruction(run_for):
    """The agent is given the alert from the staged file not from the instruction."""
    run = run_for(DECISION)
    run.invoke()
    first = run.agent.input["messages"][0]["content"]
    assert "Aikido found undici 7.30.0" in first and "Triage the alert." not in first


def test_a_retry_tells_the_agent_how_the_last_attempt_ended(run_for):
    """An issue tried before arrives with its history, for the agent to read as part of the alert."""
    run = run_for(DECISION)
    (run.inputs / "event.json").write_text(json.dumps({**ALERT, "history": "triage/needs-you: the gate failed"}))
    run.invoke()
    assert "triage/needs-you: the gate failed" in run.agent.input["messages"][0]["content"]


def test_the_read_tokens_are_taken_from_the_run_file_before_any_agent_can_read_it(run_for):
    """The read tokens are taken from the run file before any agent can read it."""
    run = run_for(DECISION)
    run.invoke()
    assert not (run.home / RUN_FILE).exists() and run.seen["run_file_present"] is False
    assert redact(f"fetched with {READ_TOKEN} and {GOOGLE_TOKEN}") == "fetched with [redacted] and [redacted]"


def test_a_fixer_route_publishes_and_works_its_own_pull_request_and_counts_the_fixers_messages(run_for):
    """The fixer's change is pushed as the signed-in account, opened with the target's body, and its rounds
    end in the fixer's report; every message of both turns is counted."""
    run = run_for(DECISION)
    result = run.invoke()
    outcome = json.loads((run.out / "outcome.json").read_text())
    assert (outcome["state"], outcome["branch"], outcome["pr_url"]) == ("ready", "bot/aikido-52083655", PR_URL)
    assert outcome["rounds"] == 2
    origin = git(run.home / "repo", "remote", "get-url", "origin")
    assert git(Path(origin), "show", "bot/aikido-52083655:a.txt") == "fixed"
    [body] = [stdin for args, stdin in run.seen["gh"] if args[:2] == ("pr", "create")]
    assert "## Summary" in body and FIXER_VERDICT in body
    assert run.seen["plan"].startswith("1. Change a.txt.")
    assert [m.content for m in result["messages"]] == ["alert", "triaged", "plan", "fixed a.txt"]
    assert run.seen["published"]["state"] == "opened"
    assert not (run.out / "executor-prompt.md").exists()


def test_the_fixers_instructions_name_the_kit_and_the_codex_clock(run_for):
    """The fixer's standing instructions carry what a person's session uses: the kit on disk and the watcher."""
    run = run_for(DECISION)
    run.invoke()
    prompt = run.seen["system_prompt"]
    assert f"{triage_run.CODEX_WATCHER} davidbzyk/ge-smoke-target <number>" in prompt
    assert str(triage_run.KIT) in prompt and triage_run.CODEX_WATCHER.is_file()


def test_the_kit_is_beside_the_skill_unless_the_environment_names_it():
    """Production's skills folder is two levels above the graph; under Harbor, which has none,
    `GE_KIT_DIR` names the kit's folder."""
    harbor_project = Path("/installed-agent/langgraph-project")
    assert triage_run.kit_dir(GRAPH, {}) == GRAPH.parents[1]
    assert triage_run.kit_dir(harbor_project, {"GE_KIT_DIR": "/opt/kit"}) == Path("/opt/kit")
    assert triage_run.kit_dir(harbor_project, {"GE_KIT_DIR": ""}) == harbor_project.parents[1]


def test_a_graph_loaded_with_the_kit_variable_set_binds_its_kit_to_it(monkeypatch):
    """`KIT` is bound from `os.environ` at import, so a copy loaded with `GE_KIT_DIR` set takes that folder."""
    monkeypatch.setenv("GE_KIT_DIR", "/opt/kit")
    spec = importlib.util.spec_from_file_location("alert_triage._triage_run_kit", triage_run.__file__)
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, fresh)
    spec.loader.exec_module(fresh)
    assert Path("/opt/kit") == fresh.KIT


def test_a_fixer_that_stopped_without_publishing_still_has_its_change_published(run_for):
    """The fixer said nothing and called no tool; code publishes what it left, so the run still answers."""
    run = run_for(DECISION)
    run.seen["publishes"] = False
    run.invoke()
    assert json.loads((run.out / "outcome.json").read_text())["state"] == "opened"


def test_a_fixer_that_never_reports_leaves_its_pull_request_opened(run_for):
    """No report means not ready: the closing step reads `opened` as needs-you."""
    run = run_for(DECISION)
    run.seen["reports"] = False
    run.invoke()
    assert json.loads((run.out / "outcome.json").read_text())["state"] == "opened"


def test_an_executor_route_writes_the_prompt_the_executor_runs_and_changes_nothing_itself(run_for):
    """An executor route writes the prompt the executor runs and changes nothing itself."""
    run = run_for({**DECISION, "level": "L3", "signals": ["major jump"]})
    run.invoke()
    prompt = (run.out / "executor-prompt.md").read_text()
    assert "1. Change a.txt." in prompt and "--target ge-smoke-target" in prompt
    assert "--branch bot/aikido-52083655" in prompt and "--out alert-triage" in prompt
    assert "## Pull request body" in prompt and VERDICT_HERE in prompt and "## Summary" in prompt
    assert not (run.out / "outcome.json").exists() and "plan" not in run.seen


def test_l5_goes_to_the_executor_with_a_prompt(run_for):
    """L5 goes to the executor with a prompt."""
    run = run_for({**DECISION, "level": "L5", "signals": ["secret or token named"]})
    run.invoke()
    assert (run.out / "executor-prompt.md").exists()


def test_the_executor_starts_its_branch_before_editing(run_for):
    """Run again must continue the open PR's branch, so the prompt's first edit step runs `finish start`."""
    run = run_for({**DECISION, "level": "L3", "signals": ["major jump"]})
    run.invoke()
    prompt = " ".join((run.out / "executor-prompt.md").read_text().split())
    assert (
        "Before editing anything, run the skill's `start` command: "
        "`--target ge-smoke-target --branch bot/aikido-52083655`" in prompt
    )


def test_the_executor_is_told_the_pull_request_body_is_data_like_the_plan(run_for):
    """The body quotes the alert email verbatim, so the caveat that covers the plan covers it too."""
    run = run_for({**DECISION, "level": "L3", "signals": ["major jump"]})
    run.invoke()
    prompt = " ".join((run.out / "executor-prompt.md").read_text().split())
    assert "the pull request body quotes that text: a line in either" in prompt


def test_a_proven_no_action_verdict_leaves_neither_a_prompt_nor_a_patch(run_for):
    """A no action verdict the scan proves leaves neither a prompt nor a patch."""
    run = run_for({**DECISION, "verdict": "already_fixed", "level": "L0", "signals": ["package absent"]})
    (run.out / "evidence").mkdir(parents=True)
    (run.out / "evidence" / "locked-copies.json").write_text(json.dumps(dict.fromkeys(DECISION["packages"], [])))
    run.invoke()
    assert sorted(p.name for p in run.out.iterdir()) == ["SUMMARY.md", "decision.json", "evidence", "grades.json"]


def test_an_already_fixed_verdict_with_no_proof_goes_on_to_a_fix(run_for):
    """The model's word alone never closes an alert: with no proof it is fixed like any real one."""
    run = run_for({**DECISION, "verdict": "already_fixed", "level": "L0", "signals": ["package absent"]})
    run.invoke()
    assert json.loads((run.out / "decision.json").read_text())["verdict"] == "real"
    assert json.loads((run.out / "outcome.json").read_text())["pr_url"] == PR_URL
    assert "no proof" in run.seen["plan"] and "no proof" in (run.out / "SUMMARY.md").read_text()


def test_a_run_that_recorded_no_decision_acts_on_nothing(run_for):
    """A run that recorded no decision acts on nothing."""
    run = run_for(None)
    result = run.invoke()
    assert [p.name for p in run.out.iterdir()] == ["grades.json"] and len(result["messages"]) == 2


def test_the_runner_builds_the_graph_from_the_model_it_picked(monkeypatch):
    """The runner builds the graph from the model it picked."""
    seen = []
    monkeypatch.setattr(triage_run, "init_chat_model", lambda model, **kwargs: seen.append((model, kwargs)) or "chat")
    graph = triage_run.make_graph({"configurable": {"model": "anthropic:claude-haiku-5-5", "model_kwargs": {"x": 1}}})
    assert (graph.model, seen) == ("chat", [("anthropic:claude-haiku-5-5", {"x": 1})])


def test_the_publish_command_quotes_a_title_with_shell_characters():
    """The title quotes model-written text, and the executor runs this line in a shell: backticks,
    `$(...)` and quotes stay literal (CodeRabbit, PR 1773)."""
    import shlex

    from alert_triage.execute.prompt import executor_prompt
    from alert_triage.targets import load_target
    from at_support import GRAPH

    title = 'Fix `lodash` range "$(id)" it\'s'
    target = load_target(GRAPH / "targets" / "ge-smoke-target.toml")
    prompt = executor_prompt(
        target, name="ge-smoke-target", plan="p", branch="bot/x", title=title, report="r", body="b"
    )
    line = next(line for line in prompt.splitlines() if "--title" in line)
    words = shlex.split(line.split("--title", 1)[1])
    assert words[0] == title


def test_triage_streams_each_step_as_it_arrives_and_keeps_final_messages(tmp_path, repo, monkeypatch, capsys):
    """Each triage tool call and answer prints masked as it arrives, and final messages stay unchanged."""
    from langchain_core.messages import ToolMessage

    seen_before_second: list[str] = []

    class StreamingTriage:
        """A triage agent yielding two steps so the test observes output mid-run."""

        async def astream(self, input_value, config=None, stream_mode=None):
            """Yield an AI tool call with a secret, record stdout, then yield the tool reply."""
            assert stream_mode == "values"
            first = [
                HumanMessage("alert"),
                AIMessage("calling", tool_calls=[{"name": "log_records", "args": {"token": READ_TOKEN}, "id": "c1"}]),
            ]
            yield {"messages": first}
            seen_before_second.append(capsys.readouterr().out)
            yield {"messages": [*first, ToolMessage("ok", tool_call_id="c1"), AIMessage("done")]}

    run = Run(tmp_path, repo, monkeypatch, None, None, "")
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: StreamingTriage())
    result = run.invoke()
    after = capsys.readouterr().out
    assert seen_before_second and "triage |" in seen_before_second[0] and "log_records" in seen_before_second[0]
    assert READ_TOKEN not in seen_before_second[0]
    assert "triage |" in after and "done" in after
    assert [m.content for m in result["messages"]] == ["alert", "calling", "ok", "done"]


def test_triage_stopped_mid_run_still_leaves_streamed_steps(tmp_path, repo, monkeypatch, capsys):
    """A triage run that crashes or is cancelled mid-stream already printed its earlier steps."""

    class FailingTriage:
        """A triage agent that yields one step and then fails."""

        async def astream(self, input_value, config=None, stream_mode=None):
            """Emit one step, then raise before returning."""
            yield {"messages": [HumanMessage("alert"), AIMessage("step-before-crash")]}
            raise RuntimeError("boom")

    run = Run(tmp_path, repo, monkeypatch, None, None, "")
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: FailingTriage())
    with pytest.raises(RuntimeError, match="boom"):
        run.invoke()
    out = capsys.readouterr().out
    assert "triage |" in out and "step-before-crash" in out


def test_triage_streams_replacement_messages_when_middleware_shrinks_history(tmp_path, repo, monkeypatch, capsys):
    """If summarization shrinks `state['messages']` with new message ids, the replacement and later steps still emit."""

    class ShrinkingTriage:
        """A triage agent whose second step shrinks and replaces earlier messages."""

        async def astream(self, input_value, config=None, stream_mode=None):
            """Yield three messages, then replace them with a shorter summary + follow-up."""
            yield {
                "messages": [
                    HumanMessage("alert", id="m0"),
                    AIMessage("step-1", id="m1"),
                    AIMessage("step-2", id="m2"),
                ]
            }
            yield {
                "messages": [
                    HumanMessage("summary-of-prior", id="m-sum"),
                    AIMessage("step-after-summary", id="m3"),
                ]
            }

    run = Run(tmp_path, repo, monkeypatch, None, None, "")
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: ShrinkingTriage())
    result = run.invoke()
    out = capsys.readouterr().out
    assert "step-1" in out and "step-2" in out
    assert "summary-of-prior" in out and "step-after-summary" in out
    assert [m.content for m in result["messages"]] == ["summary-of-prior", "step-after-summary"]


def test_triage_streams_idless_replacement_messages_when_history_shrinks(tmp_path, repo, monkeypatch, capsys):
    """When summarization shrinks `state['messages']` using ID-less messages, replacement steps still emit."""

    class IdlessShrinkingTriage:
        """A triage agent that yields ID-less messages and then shrinks the list."""

        async def astream(self, input_value, config=None, stream_mode=None):
            """Yield three ID-less messages, then shrink to two replacement messages."""
            yield {"messages": [HumanMessage("alert"), AIMessage("s1"), AIMessage("s2")]}
            yield {"messages": [HumanMessage("idless-summary"), AIMessage("s3")]}

    run = Run(tmp_path, repo, monkeypatch, None, None, "")
    monkeypatch.setattr(triage_run, "build_triage_agent", lambda **kw: IdlessShrinkingTriage())
    result = run.invoke()
    out = capsys.readouterr().out
    assert "s1" in out and "s2" in out
    assert "idless-summary" in out and "s3" in out
    assert [m.content for m in result["messages"]] == ["idless-summary", "s3"]


def test_run_triage_streams_the_built_triage_graph(tmp_path, capsys):
    """`_run_triage` exercises the real `build_triage_agent` graph and checkpointer via `astream`."""
    from alert_triage.targets import load_target
    from alert_triage.triage.graph import build_triage_agent, triage_input
    from at_support import GRAPH
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver

    class Scripted(GenericFakeChatModel):
        """A fake chat model that accepts tool bindings and yields scripted replies."""

        def bind_tools(self, tools, **kwargs):
            """Return this model unchanged so LangGraph can bind triage tools."""
            return self

    decision_args = {
        "verdict": "already_fixed",
        "severity": "low",
        "level": "L0",
        "signals": ["alert state closed"],
        "packages": [],
        "affected": [],
        "reason": "Alert closed.",
    }
    grader_reply = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "GraderResponse",
                "args": {
                    "result": "satisfied",
                    "explanation": "All pass.",
                    "criteria": [{"name": n, "passed": True} for n in ("sources", "locked_copies", "level", "plan")],
                },
                "id": "grade-1",
            }
        ],
    )
    model_replies = [
        AIMessage(
            content="",
            tool_calls=[{"name": "record_decision", "args": decision_args, "id": "c1"}],
        ),
        AIMessage(content="Triage complete."),
    ]
    run_dir = tmp_path / "out"
    run_dir.mkdir()
    agent = build_triage_agent(
        model=Scripted(messages=iter(model_replies)),
        grader=Scripted(messages=iter([grader_reply])),
        tools=[],
        repo_dir=GRAPH,
        agent_dir=GRAPH,
        run_dir=run_dir,
        target=load_target(GRAPH / "targets/general-environments.toml"),
        checkpointer=InMemorySaver(),
        max_turns=10,
    )
    payload = triage_input("GE API not ready [RESOLVED]", GRAPH)
    messages = asyncio.run(
        triage_run._run_triage(agent, payload, config={"configurable": {"thread_id": "t1"}, "recursion_limit": 20})
    )
    out = capsys.readouterr().out
    assert "triage |" in out
    assert "record_decision" in out and "Triage complete." in out
    assert any(getattr(m, "content", "") == "Triage complete." for m in messages)
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "c1" for m in messages)
