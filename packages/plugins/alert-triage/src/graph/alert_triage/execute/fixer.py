"""The fixer: a deep agent with a shell scoped to the job's worktree, for L1 and L2 alerts."""

import os
from pathlib import Path
from typing import Any

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import BaseCheckpointSaver

from ..evidence import emit_messages
from ..layout import PASSED_TO_CHILD
from ..masking import MaskToolResults, masked_subagents

SYSTEM_PROMPT = """Carry out the plan in the user message in this repository, which is your \
working directory. Follow its CLAUDE.md and {runbook}. Run the tests your change touches. Leave \
your changes uncommitted: code commits and pushes them. If the plan cannot be carried out, say so \
and stop."""


def build_fixer_agent(
    *,
    model: BaseChatModel,
    worktree: Path,
    artifacts_dir: Path,
    agent_dir: Path,
    runbook: str,
    max_turns: int = 80,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> Any:
    """Build the fixer: the worktree is writable and its shell gets no credential.
    What it saves on its own, such as an oversized tool result, goes to `artifacts_dir`."""
    shell_env = {name: os.environ[name] for name in PASSED_TO_CHILD if name in os.environ}
    backend = CompositeBackend(
        default=LocalShellBackend(root_dir=worktree, virtual_mode=True, timeout=1200, env=shell_env, inherit_env=False),
        routes={
            "/policy/": FilesystemBackend(root_dir=agent_dir / "policy", virtual_mode=True),
            "/skills/": FilesystemBackend(root_dir=agent_dir / "skills", virtual_mode=True),
            "/artifacts/": FilesystemBackend(root_dir=artifacts_dir, virtual_mode=True),
        },
        # Outside the worktree, so no offloaded file can be committed.
        artifacts_root="/artifacts/",
    )
    deny_writes = FilesystemPermission(operations=["write"], paths=["/policy/**", "/skills/**"], mode="deny")
    middleware: list[Any] = [
        ModelCallLimitMiddleware(run_limit=max_turns, exit_behavior="end"),
        MaskToolResults(),
    ]
    return create_deep_agent(
        model=model,
        system_prompt=SYSTEM_PROMPT.format(runbook=runbook),
        memory=["/policy/AGENTS.md"],
        backend=backend,
        permissions=[deny_writes],
        middleware=middleware,
        subagents=masked_subagents(),
        checkpointer=checkpointer,
    )


def run_fixer(fixer: Any, plan: str) -> tuple[str, list[Any]]:
    """Run the fixer once on the plan, printing each new message as it arrives; return its last reply
    and every message, so the run counts what it spent."""
    messages: list[Any] = [{"role": "user", "content": plan}]
    printed = len(messages)
    for state in fixer.stream({"messages": messages}, config={"recursion_limit": 400}, stream_mode="values"):
        emit_messages("fixer", state["messages"][printed:])
        printed = len(state["messages"])
        messages = state["messages"]
    replies = [message for message in messages if isinstance(message, AIMessage)]
    return (replies[-1].text if replies else ""), messages
