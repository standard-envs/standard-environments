"""The fixer: a deep agent with a shell scoped to the job's worktree, for L1 and L2 alerts. Code publishes its
change; the fixer then works the pull request's review rounds with the pinned kit, as the executor does."""

import os
from pathlib import Path
from typing import Any, Literal

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.base import BaseCheckpointSaver

from ..evidence import emit_messages
from ..layout import PASSED_TO_CHILD
from ..masking import MaskToolResults, masked_subagents
from .finish import Outcome, report

SYSTEM_PROMPT = """Carry out the plan in the user message in this repository, which is your \
working directory. Follow its CLAUDE.md and {runbook}. Run the tests your change touches. Leave \
your changes uncommitted: code commits and publishes them. If the plan cannot be carried out, say so \
and stop. Call report_rounds only when a later message asks you to."""

ROUNDS_PROMPT = """Your change is published as pull request {url} on branch {branch}. Work its review \
rounds as a person's session does, with the ce-babysit-pr and ce-resolve-pr-feedback skills under \
/kit/; run their scripts from {kit} on disk. End each round when `{watcher} {repo} {number}` exits, \
which is when both Codex reviews finished on the head or Codex posted its usage-limit notice. Fix \
the valid findings, commit, `git push` (the target's gate runs on every push), and reply to and \
resolve each thread with `gh`. Never merge and never force-push the default branch. Finish by \
calling report_rounds: `ready` with the number of rounds once both Codex reviews finished on the \
head and no thread is open, or `needs_you` with what you could not do."""


def rounds_prompt(outcome: Outcome, *, repo: str, kit: Path, watcher: Path) -> str:
    """The message that hands the fixer its published pull request's review rounds."""
    url = outcome.pr_url or ""
    number = url.rsplit("/", 1)[-1]
    return ROUNDS_PROMPT.format(url=url, branch=outcome.branch, kit=kit, watcher=watcher, repo=repo, number=number)


def rounds_tool(out: Path) -> BaseTool:
    """The tool the fixer ends its rounds with; it records the state as `finish report` does."""

    @tool
    def report_rounds(state: Literal["ready", "needs_you"], rounds: int, note: str = "") -> str:
        """Record how the review rounds ended: `ready` after `rounds` rounds, or `needs_you` with what is left."""
        try:
            return report(out, state=state, rounds=rounds, note=note).model_dump_json()
        except ValueError as error:
            return f"refused: {error}"

    return report_rounds


def build_fixer_agent(
    *,
    model: BaseChatModel,
    worktree: Path,
    artifacts_dir: Path,
    agent_dir: Path,
    runbook: str,
    kit: Path,
    out: Path,
    max_turns: int = 80,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> Any:
    """Build the fixer: the worktree is writable, its shell holds HOME's `gh` login, and `kit` (the pinned skills)
    is read-only at /kit/. What it saves on its own goes to `artifacts_dir`; its rounds' outcome goes to `out`."""
    shell_env = {name: os.environ[name] for name in PASSED_TO_CHILD if name in os.environ}
    backend = CompositeBackend(
        default=LocalShellBackend(root_dir=worktree, virtual_mode=True, timeout=1200, env=shell_env, inherit_env=False),
        routes={
            "/policy/": FilesystemBackend(root_dir=agent_dir / "policy", virtual_mode=True),
            "/skills/": FilesystemBackend(root_dir=agent_dir / "skills", virtual_mode=True),
            "/artifacts/": FilesystemBackend(root_dir=artifacts_dir, virtual_mode=True),
            "/kit/": FilesystemBackend(root_dir=kit, virtual_mode=True),
        },
        # Outside the worktree, so no offloaded file can be committed.
        artifacts_root="/artifacts/",
    )
    deny_writes = FilesystemPermission(operations=["write"], paths=["/policy/**", "/skills/**", "/kit/**"], mode="deny")
    middleware: list[Any] = [
        ModelCallLimitMiddleware(run_limit=max_turns, exit_behavior="end"),
        MaskToolResults(),
    ]
    return create_deep_agent(
        model=model,
        tools=[rounds_tool(out)],
        system_prompt=SYSTEM_PROMPT.format(runbook=runbook),
        memory=["/policy/AGENTS.md"],
        skills=["/kit/"],
        backend=backend,
        permissions=[deny_writes],
        middleware=middleware,
        subagents=masked_subagents(),
        checkpointer=checkpointer,
    )


def run_fixer(fixer: Any, prompt: str, history: list[Any] | None = None) -> tuple[str, list[Any]]:
    """Run the fixer once on `prompt` after `history`, printing each new message as it arrives; return its last
    reply and every message, so the run counts what it spent."""
    messages: list[Any] = [*(history or []), {"role": "user", "content": prompt}]
    printed = len(messages)
    for state in fixer.stream({"messages": messages}, config={"recursion_limit": 400}, stream_mode="values"):
        emit_messages("fixer", state["messages"][printed:])
        printed = len(state["messages"])
        messages = state["messages"]
    replies = [message for message in messages if isinstance(message, AIMessage)]
    return (replies[-1].text if replies else ""), messages
