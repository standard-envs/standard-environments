"""One Harbor agent that hands each step of a multi-step trial to its own child
agent, as the step's marker file says."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.factory import AgentFactory
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trial.config import AgentConfig

#: Each step's `setup.sh` writes its own name here; Harbor passes `run()` no step name.
MARKER = "/workspace/.ge-step"


class StepRouterAgent(BaseAgent):
    """Runs the child agent the step's marker names, built from the same config
    Harbor builds one agent from."""

    # Skills and MCP servers reach every child; resume and trajectory loading stay
    # off, as only one child may have them.
    capabilities = AgentCapabilities(skills=True, mcp_servers=True)

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *,
        children: dict[str, dict[str, Any]],
        **kwargs: Any,
    ):
        """Build one child per step; a child's `instruction_file` is read in place of
        the step's own text."""
        super().__init__(logs_dir, model_name, **kwargs)
        shared = {
            key: value
            for key, value in (
                ("mcp_servers", self.mcp_servers),
                ("skills_dir", self.skills_dir),
            )
            if value
        }
        # `--model` reaches only the router, so a child that names no model of its
        # own takes that one.
        specs = {
            step: {"model_name": model_name, **spec} for step, spec in children.items()
        }
        self.instruction_files = {
            step: spec.pop("instruction_file", None) for step, spec in specs.items()
        }
        # Children share `logs_dir` on purpose: Harbor reads `trajectory.json` from
        # it, one child runs per step, and Harbor moves it into `steps/<step>/agent`
        # after each step (unless the next step resumes), so no step overwrites another.
        self.children = {
            step: AgentFactory.create_agent_from_config(
                AgentConfig(**spec), logs_dir=logs_dir, logger=self.logger, **shared
            )
            for step, spec in specs.items()
        }
        self._last: BaseAgent | None = None

    @staticmethod
    def name() -> str:
        """The name Harbor records for this agent."""
        return "step-router"

    def version(self) -> str | None:
        """The router has no version of its own."""
        return None

    def _log(self, **fields: Any) -> None:
        """Append one line to `router.jsonl` in the agent's logs, which Harbor files
        under the step."""
        with (self.logs_dir / "router.jsonl").open("a") as out:
            out.write(json.dumps(fields) + "\n")

    async def _read(self, environment: BaseEnvironment, path: str) -> str | None:
        """The text of a file in the container, or None when it is not there."""
        result = await environment.exec(command=f"cat {shlex.quote(path)}")
        return result.stdout if result.return_code == 0 else None

    async def setup(self, environment: BaseEnvironment) -> None:
        """Install every child once, under its own env, because Harbor runs `setup`
        once per trial."""
        for child in self.children.values():
            with environment.scoped_exec_env(child.extra_env):
                await child.setup(environment)

    def step_skipped(self) -> None:
        """Log a step whose `setup.sh` exited 78; no child runs, and Harbor names no
        step."""
        self._log(event="skipped")

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        """Forward the step to the child its marker names, with that child's
        instruction file when it has one."""
        self._last = None
        marker = await self._read(environment, MARKER)
        # Consumed, so a step that writes no marker fails instead of rerunning one.
        await environment.exec(command=f"rm -f {shlex.quote(MARKER)}")
        step = (marker or "").strip()
        if step not in self.children:
            raise ValueError(
                f"{MARKER} holds {marker!r}, not one of {sorted(self.children)}"
            )
        if (path := self.instruction_files[step]) is not None:
            text = await self._read(environment, path)
            if not (text and text.strip()):
                raise ValueError(f"the {step} step found no {path}")
            instruction = text
        self._log(event="run", step=step, child=self.children[step].name())
        self._last = self.children[step]
        with environment.scoped_exec_env(self._last.extra_env):
            await self._last.run(instruction, environment, context)

    async def set_web_tools_disabled(
        self, disabled: bool, environment: BaseEnvironment
    ) -> None:
        """Pass the rollout's network policy to every child, since either may run."""
        for child in self.children.values():
            with environment.scoped_exec_env(child.extra_env):
                await child.set_web_tools_disabled(disabled, environment)

    def refused_in_logs(self) -> bool:
        """Whether the child that ran last found a model refusal in its logs."""
        return self._last is not None and self._last.refused_in_logs()

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Let the child that ran fill the context from its own logs."""
        if self._last is not None:
            self._last.populate_context_post_run(context)
