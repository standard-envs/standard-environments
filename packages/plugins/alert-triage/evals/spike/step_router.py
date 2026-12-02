"""STA-192 spike: one Harbor agent that hands each step of a multi-step trial to its own child agent."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.agents.factory import AgentFactory
from harbor.models.trial.config import AgentConfig

#: Each step's `setup.sh` writes its own name here; Harbor passes `run()` no step name.
MARKER = "/tmp/ge-step"


class StepRouterAgent(BaseAgent):
    """Runs the child agent the step's marker names, built from the same config Harbor builds one agent from."""

    def __init__(
        self, logs_dir: Path, model_name: str | None = None, *, children: dict[str, dict[str, Any]], **kwargs: Any
    ):
        """Build one child per step; a child's `instruction_file` is read in place of the step's own text."""
        super().__init__(logs_dir, model_name, **kwargs)
        shared = {
            key: value for key, value in (("mcp_servers", self.mcp_servers), ("skills_dir", self.skills_dir)) if value
        }
        specs = {step: dict(spec) for step, spec in children.items()}
        self.instruction_files = {step: spec.pop("instruction_file", None) for step, spec in specs.items()}
        self.children = {
            step: AgentFactory.create_agent_from_config(
                AgentConfig(**spec), logs_dir=logs_dir, logger=self.logger, **shared
            )
            for step, spec in specs.items()
        }
        self.skipped = 0
        self._last: BaseAgent | None = None

    @staticmethod
    def name() -> str:
        """The name Harbor records for this agent."""
        return "step-router"

    def version(self) -> str | None:
        """The router has no version of its own."""
        return None

    def _log(self, **fields: Any) -> None:
        """Append one line to `router.jsonl` in the agent's logs, which Harbor files under the step."""
        with (self.logs_dir / "router.jsonl").open("a") as out:
            out.write(json.dumps(fields) + "\n")

    async def _read(self, environment: Any, path: str) -> str | None:
        """The text of a file in the container, or None when it is not there."""
        result = await environment.exec(command=f"cat {shlex.quote(path)}")
        return result.stdout if result.return_code == 0 else None

    async def setup(self, environment: Any) -> None:
        """Install every child once, under its own env, because Harbor runs `setup` once per trial."""
        for child in self.children.values():
            with environment.scoped_exec_env(child.extra_env):
                await child.setup(environment)

    def step_skipped(self) -> None:
        """Count a step whose `setup.sh` exited 78; no child runs, and Harbor says no more than that."""
        self.skipped += 1
        self._log(event="skipped", skipped=self.skipped)

    async def run(self, instruction: str, environment: Any, context: Any) -> None:
        """Forward the step to the child its marker names, with that child's instruction file when it has one."""
        marker = await self._read(environment, MARKER)
        step = (marker or "").strip()
        if step not in self.children:
            raise ValueError(f"{MARKER} holds {marker!r}, not one of {sorted(self.children)}")
        if (path := self.instruction_files[step]) is not None:
            if (text := await self._read(environment, path)) is None:
                raise ValueError(f"the {step} step found no {path}")
            instruction = text
        self._log(event="run", step=step, child=self.children[step].name())
        self._last = self.children[step]
        with environment.scoped_exec_env(self._last.extra_env):
            await self._last.run(instruction, environment, context)

    def populate_context_post_run(self, context: Any) -> None:
        """Let the child that ran fill the context from its own logs."""
        if self._last is not None:
            self._last.populate_context_post_run(context)
