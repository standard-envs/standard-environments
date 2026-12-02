"""One run of the triage role: the deep agent over the alert, then the fixer when the route names it."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.memory import InMemorySaver

from .advisories import OSVClient
from .alert import alert_for, error_group_ref
from .evidence import emit, emit_messages
from .execute.finish import Outcome, publish, review
from .execute.fixer import (
    build_fixer_agent,
    fixer_prompt,
    publish_tool,
    review_tool,
    reviewer_model,
    rounds_tool,
    run_fixer,
)
from .execute.pr_body import FIXER_VERDICT, VERDICT_HERE, pr_body
from .execute.prompt import executor_prompt
from .execute.worktree import create_worktree
from .github import github_server, github_tools
from .layout import EVENT, EXECUTOR_PROMPT, GRADES, OUTCOME, REPO, RUN_FILE, TRIAGE
from .monitoring import ErrorReportingClient, MonitoringClient
from .monitoring.iam import IamClient
from .monitoring.logs import LoggingClient
from .redact import redact_json, remember
from .targets import Target, branch_name, load_target
from .triage.decision import fix_title
from .triage.gate import read_decision, read_plan
from .triage.graph import build_triage_agent, triage_input
from .triage.policy import load_policy, route
from .triage.proof import settle
from .triage.tools import incident_window, read_tools
from .web import WebClient

#: The folder the runner loads this graph from: policy, skills and target rows sit beside the library.
AGENT_DIR = Path(__file__).resolve().parents[1]


def kit_dir(agent_dir: Path, env: Mapping[str, str]) -> Path:
    """The pinned kit's folder: `GE_KIT_DIR` when set, else the role's skills folder two levels above the graph."""
    return Path(env["GE_KIT_DIR"]) if env.get("GE_KIT_DIR") else agent_dir.parents[1]


#: The role's skills folder: this plugin's skill and the pinned kit `install_session_kit` copied beside it.
KIT = kit_dir(AGENT_DIR, os.environ)
#: The round clock the executor and the fixer both run.
CODEX_WATCHER = AGENT_DIR / "scripts" / "codex_review_watch.sh"
#: Where the fixer's worktree and its push log live in HOME, outside the report folder.
WORK = ".alert-triage"


def run_paths(message: str) -> tuple[Path, Path]:
    """The inputs and report folders the plugin's instruction names, one `name: path` line each."""
    found = dict(re.findall(r"^(inputs|report): (.+)$", message, re.M))
    return Path(found["inputs"]), Path(found["report"])


def take_run_file(home: Path) -> dict[str, str]:
    """Read `before`'s run file, which holds read tokens, and remove it so a shell cannot read it."""
    path = home / RUN_FILE
    values: dict[str, str] = json.loads(path.read_text())
    path.unlink()
    for name in ("github", "google"):
        remember(values[name])
    return values


def _window(event: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """The reads' window from when Gmail received the alert; with no receipt time there is none, and they refuse."""
    received = event.get("received_at")
    return incident_window(datetime.fromisoformat(received)) if received else None


async def _run_triage(agent: Any, payload: Mapping[str, Any], *, config: Mapping[str, Any]) -> list[Any]:
    """Run the triage agent, printing each new message as it arrives; return every final message."""
    messages: list[Any] = list(payload["messages"])
    initial_count = len(messages)
    printed = initial_count
    seen_ids: set[str] = set()
    first_step = True
    async for state in agent.astream(payload, config=config, stream_mode="values"):
        step_messages = state["messages"]
        if first_step:
            for msg in step_messages[:initial_count]:
                if msg_id := getattr(msg, "id", None):
                    seen_ids.add(str(msg_id))
            first_step = False
        if len(step_messages) < printed:
            printed = 0
        new_messages: list[Any] = []
        for idx, msg in enumerate(step_messages):
            msg_id = getattr(msg, "id", None)
            if msg_id:
                key = str(msg_id)
                if key not in seen_ids:
                    seen_ids.add(key)
                    new_messages.append(msg)
            elif idx >= printed:
                new_messages.append(msg)
        emit_messages("triage", new_messages)
        printed = len(step_messages)
        messages = list(step_messages)
    return messages


class TriageRun:
    """The graph the runner invokes: triage, then the fixer for L1 and L2, then the executor's prompt."""

    def __init__(self, model: BaseChatModel) -> None:
        """Use `model` for the triage agent, its grader and the fixer."""
        self.model = model

    async def ainvoke(self, input_value: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Triage the alert in the staged inputs, write the report, and return every message spent."""
        inputs, out = run_paths(input_value["messages"][0]["content"])
        home = Path(os.environ["HOME"])
        run = take_run_file(home)
        target = load_target(AGENT_DIR / "targets" / f"{run['target']}.toml")
        event = json.loads((inputs / EVENT).read_text())
        alert = alert_for(event)
        repo = home / REPO
        out.mkdir(parents=True, exist_ok=True)
        branch = branch_name(target, event["source"], alert.ref)
        error_reports = ErrorReportingClient(run["project"], token=lambda: run["google"])
        tools = read_tools(
            monitoring=MonitoringClient(run["project"], token=lambda: run["google"]),
            logs=LoggingClient(run["project"], token=lambda: run["google"]),
            error_reports=error_reports,
            alert_group=error_group_ref(alert.text),
            iam=IamClient(run["project"], token=lambda: run["google"]),
            osv=OSVClient(),
            repo_dir=repo,
            run_dir=out,
            record_start=re.compile(target.log_record_start),
            window=_window(event),
            web=WebClient(sites=event.get("sites", [])),
        )
        grades: list[Any] = []
        try:
            async with github_tools(github_server(token=run["github"])) as hub:
                agent = build_triage_agent(
                    model=self.model,
                    grader=self.model,
                    tools=[*tools, *hub],
                    repo_dir=repo,
                    agent_dir=AGENT_DIR,
                    run_dir=out,
                    target=target,
                    checkpointer=InMemorySaver(),
                    on_grade=grades.append,
                )
                limits = {**(config or {}), "recursion_limit": 200}
                messages = await _run_triage(agent, triage_input(alert.text, AGENT_DIR), config=limits)
                decision = await settle(read_decision(out), out, hub, target.repo, alert.ref, alert.text)
        finally:
            error_reports.close()
        chosen = route(decision, load_policy(AGENT_DIR / "policy" / "complexity.toml")) if decision else None
        report = out / TRIAGE
        emit("triage", report.read_text() if report.exists() else "")
        # The grader advises and is recorded; it never stops a run (principal, 2026-11-09).
        # Review note: dropping the veto is the owner's call. A bad plan still meets the pinned, DMARC-checked
        # sender, a fixer holding no token, refused workflow paths and the person who merges the pull request.
        (out / GRADES).write_text(json.dumps(redact_json(grades), default=str, indent=1))
        if decision is None or chosen is None or chosen.needs_you or chosen.actor == "label":
            return {"messages": messages}
        plan, title = read_plan(out), fix_title(decision)
        evidence = report.read_text() if report.exists() else ""
        if chosen.actor == "executor":
            body = pr_body(target, report=evidence, alert=alert.text, validation=VERDICT_HERE)
            prompt = executor_prompt(
                target, name=run["target"], plan=plan, branch=branch, title=title, report=out.name, body=body
            )
            (out / EXECUTOR_PROMPT).write_text(prompt)
        else:
            body = pr_body(target, report=evidence, alert=alert.text, validation=FIXER_VERDICT)
            messages += await asyncio.to_thread(self._fix, home, out, target, plan, branch, title, body)
        return {"messages": messages}

    def _fix(self, home: Path, out: Path, target: Target, plan: str, branch: str, title: str, body: str) -> list[Any]:
        """Carry out the plan in a worktree of the clone; the fixer publishes its pull request and works its review
        rounds through its tools, and the outcome lands in `out`."""
        work = home / WORK
        worktree = create_worktree(home / REPO, work, branch, target)
        log = work / "push.log"

        def publish_now(note: str) -> Outcome:
            """`finish.publish` bound to this run's worktree, branch, title and body."""
            return publish(worktree, out, target=target, branch=branch, title=title, body=body, note=note, log=log)

        reviewing = reviewer_model()

        def record_now(findings: list[Any]) -> Path:
            """`finish.review` bound to this worktree, with the reviewer's own model name."""
            assert reviewing is not None
            return review(worktree, target, model=reviewing[0], findings=findings)

        fixer = build_fixer_agent(
            model=self.model,
            worktree=worktree,
            artifacts_dir=work / "fixer-artifacts",
            agent_dir=AGENT_DIR,
            kit=KIT,
            system_prompt=fixer_prompt(
                runbook=target.runbook, repo=target.repo, kit=KIT, watcher=CODEX_WATCHER, default=target.default_branch
            ),
            tools=[publish_tool(publish_now), rounds_tool(out), *([review_tool(record_now)] if reviewing else [])],
            reviewer=reviewing[1] if reviewing else None,
        )
        reply, messages = run_fixer(fixer, plan)
        # A fixer that stopped without publishing still answers: what it left is published, or it changed nothing.
        if not (out / OUTCOME).exists():
            publish_now(reply)
        return messages


def make_graph(config: Mapping[str, Any]) -> TriageRun:
    """The runner's factory: the model it picked for this run, from `configurable`."""
    configurable = config["configurable"]
    return TriageRun(init_chat_model(configurable["model"], **configurable.get("model_kwargs", {})))
