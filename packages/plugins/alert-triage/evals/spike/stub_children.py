"""STA-192 spike: child agents that call no model; they record what the router asks and write it into the container."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent

OUT = "/workspace/out"
HANDOFF = "/workspace/handoff"


class StubChild(BaseAgent):
    """Records every call; its run writes the instruction it got to `/workspace/out/<label>.instruction`."""

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *,
        label: str = "stub",
        hands_off: str | None = None,
        refused: bool = False,
        **kwargs: Any,
    ):
        """`hands_off` is the text left at `/workspace/handoff/executor-prompt.md`; `refused` is its log verdict."""
        super().__init__(logs_dir, model_name, **kwargs)
        self.label, self.hands_off, self.refused = label, hands_off, refused
        self.calls: list[tuple[str, Any]] = []

    @staticmethod
    def name() -> str:
        """The name Harbor records for this agent."""
        return "stub-child"

    def version(self) -> str | None:
        """A stub has no version."""
        return None

    async def setup(self, environment: Any) -> None:
        """Record the one install."""
        self.calls.append(("setup", None))

    async def run(self, instruction: str, environment: Any, context: Any) -> None:
        """Record the call and leave the instruction, and any hand-off, in the container."""
        self.calls.append(("run", instruction))
        script = f"mkdir -p {OUT} {HANDOFF} && printf %s {shlex.quote(instruction)} > {OUT}/{self.label}.instruction"
        script += f" && {{ printenv WHO > {OUT}/{self.label}.who || true; }}"  # the env this child ran under
        if self.hands_off is not None:
            script += f" && printf %s {shlex.quote(self.hands_off)} > {HANDOFF}/executor-prompt.md"
        result = await environment.exec(command=script)
        if result.return_code:
            raise RuntimeError(f"stub child could not write: {result.stderr}")

    def populate_context_post_run(self, context: Any) -> None:
        """Record that the router asked this child to fill the context."""
        self.calls.append(("populate", None))

    async def set_web_tools_disabled(self, disabled: bool, environment: Any) -> None:
        """Record the rollout's network policy."""
        self.calls.append(("web_tools", disabled))

    def refused_in_logs(self) -> bool:
        """Say what the test told this stub its logs hold."""
        return self.refused
