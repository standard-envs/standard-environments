"""Run MCP Atlas's pinned TypeScript agent against its native sandbox API."""

import json
from typing import Any
from urllib.parse import urlsplit

from .process import NativeProcessAgent, messages_to_atif

UPSTREAM_REVISION = "f24ba3fb0bfa484c86acb28431fad6d7282455f9"
RUNTIME_ROOT = "/opt/ge-agents/mcp-atlas"


class MCPAtlasAgent(NativeProcessAgent):
    SUPPORTS_ATIF = True
    RUNTIME_ROOT = RUNTIME_ROOT
    RUNTIME_SOURCE = f"{RUNTIME_ROOT}/source/services/agent-harness"
    RUNTIME_PYTHON = f"{RUNTIME_ROOT}/.venv/bin/python"
    REVISION = UPSTREAM_REVISION
    RUNNER = "atlas_runner.py"
    ARTIFACTS = (*NativeProcessAgent.ARTIFACTS, "native-server.log")

    def __init__(
        self,
        *args: Any,
        image=None,
        sandbox_url=None,
        enabled_tools=None,
        system_prompt=None,
        agent_options=None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.image = image
        self.sandbox_url = sandbox_url
        self.enabled_tools = list(enabled_tools or [])
        self.system_prompt = system_prompt
        self.agent_options = dict(agent_options or {})
        allowed = {
            "max_turns",
            "max_tool_calls",
            "context_window_management",
            "tool_output_cap",
            "extra_llm_params",
        }
        if self.agent_options.keys() - allowed:
            raise ValueError(
                "Atlas agent_options must contain native loop/generation settings only"
            )
        generation = self.agent_options.get("extra_llm_params", {})
        if not isinstance(generation, dict) or generation.keys() - {
            "temperature",
            "top_p",
            "max_tokens",
            "max_completion_tokens",
            "reasoning_effort",
            "reasoning",
            "thinking",
            "seed",
            "frequency_penalty",
            "presence_penalty",
        }:
            raise ValueError(
                "Atlas extra_llm_params must contain generation settings, "
                "not route/input overrides"
            )
        for key in ("max_turns", "max_tool_calls", "tool_output_cap"):
            value = self.agent_options.get(key)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{key} must be a positive integer")
        if self.agent_options.get("context_window_management", "compact") != "compact":
            raise ValueError("Atlas supports only native compact context management")
        if any(not isinstance(tool, str) or not tool for tool in self.enabled_tools):
            raise ValueError("enabled_tools must contain nonempty tool names")

    @staticmethod
    def name():
        return "mcp-atlas-reference"

    def build_input(self, instruction):
        image = self.image or self.extra_env.get("GE_ATLAS_IMAGE")
        if not isinstance(image, str) or not image:
            raise ValueError(
                "Atlas requires the environment's native sandbox image identifier"
            )
        messages = []
        if self.system_prompt is not None:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": instruction})
        return {
            "request": {
                "image": image,
                "model": self.model_name,
                "messages": messages,
                "enabledTools": self.enabled_tools,
                **self.agent_options,
            }
        }

    def runtime_env(self):
        env = self.extra_env
        base = (
            env.get("LLM_BASE_URL")
            or env.get("OPENAI_API_BASE")
            or env.get("OPENAI_BASE_URL", "")
        )
        key = env.get("LLM_API_KEY") or env.get("OPENAI_API_KEY", "")
        sandbox = self.sandbox_url or env.get("MCP_SANDBOX_URL")
        for name, value in (("LLM_BASE_URL", base), ("MCP_SANDBOX_URL", sandbox)):
            url = urlsplit(value or "")
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError(
                    f"Atlas requires an explicit HTTP(S) {name} "
                    "without embedded credentials"
                )
        if not key:
            raise ValueError("Atlas requires an explicitly scoped model API key")
        # Native LiteLLM strategy appends /v1/chat/completions itself.
        base = base.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        return {
            "LLM_BASE_URL": base,
            "LLM_API_KEY": key,
            "MCP_SANDBOX_URL": sandbox,
            "GE_ATLAS_SOURCE": self.RUNTIME_SOURCE,
            "LOG_LEVEL": "info",
            "TOOL_CALL_TIMEOUT_MS": "60000",
            "LIST_TOOLS_TIMEOUT_MS": "180000",
            "LLM_TIMEOUT_MS": "600000",
        }

    def process_result(self, native, context):
        super().process_result(native, context)
        trajectory = messages_to_atif(
            native.get("messages", []),
            name=self.name(),
            model=self.model_name,
            revision=self.REVISION,
            session=str(self.context_id or self._run_id),
            extra={
                "native_artifact": "native.json",
                "native_status": native.get("status"),
                "usage_available": False,
            },
        )
        (self.logs_dir / "trajectory.json").write_text(json.dumps(trajectory, indent=2))
