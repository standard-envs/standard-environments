"""Harbor adapters for the three unmodified EnterpriseOps orchestrators.
Environments own databases, policy and grading; see the maintained family docs.
"""

import copy
import json
import re
from typing import Any
from urllib.parse import urlsplit

from .process import NativeProcessAgent, messages_to_atif

UPSTREAM_REVISION = "271f2c357f763376997dfd16807fcde2474ae41b"
RUNTIME_ROOT = "/opt/ge-agents/enterpriseops"


class _EnterpriseOpsAgent(NativeProcessAgent):
    SUPPORTS_ATIF = True
    RUNTIME_ROOT = RUNTIME_ROOT
    RUNTIME_SOURCE = f"{RUNTIME_ROOT}/source"
    RUNTIME_PYTHON = f"{RUNTIME_ROOT}/.venv/bin/python"
    REVISION = UPSTREAM_REVISION
    RUNNER = "enterpriseops_runner.py"
    VARIANT: str

    def __init__(
        self,
        *args: Any,
        gym_servers_config=None,
        system_prompt=None,
        provider="vllm",
        llm_options=None,
        orchestrator_options=None,
        restricted_tools=None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.gym_servers_config = copy.deepcopy(gym_servers_config)
        self.system_prompt = system_prompt
        self.provider = provider
        self.llm_options = dict(llm_options or {})
        self.orchestrator_options = dict(orchestrator_options or {})
        self.restricted_tools = restricted_tools
        if provider not in {"vllm", "openrouter", "openai", "anthropic"}:
            raise ValueError(
                "EnterpriseOps runtime supports vllm, openrouter, openai, or anthropic"
            )
        if self.llm_options.keys() - {
            "temperature",
            "max_tokens",
            "top_p",
            "effort",
            "reasoning",
            "llm_api_version",
        }:
            raise ValueError(
                "llm_options must contain native generation parameters only"
            )
        allowed = {"max_iterations"}
        if self.VARIANT == "planner_react":
            allowed.add("prompt_template")
        if self.VARIANT == "decomposing_planner":
            allowed.update(
                {"abort_on_subtask_failure", "decomposition_prompt_template"}
            )
        if self.orchestrator_options.keys() - allowed:
            raise ValueError(f"Unsupported native options for {self.VARIANT}")
        iterations = self.orchestrator_options.get("max_iterations")
        if iterations is not None and (type(iterations) is not int or iterations < 1):
            raise ValueError("max_iterations must be a positive integer")

    def _gyms(self):
        gyms = copy.deepcopy(self.gym_servers_config)
        if gyms is None:
            raw = self.extra_env.get("GE_ENTERPRISEOPS_GYM_SERVERS_JSON")
            gyms = json.loads(raw) if raw else None
        if not isinstance(gyms, list) or not gyms:
            raise ValueError(
                "EnterpriseOps requires gym_servers_config "
                "with existing database_id values"
            )
        names = set()
        for gym in gyms:
            for field in ("mcp_server_name", "mcp_server_url", "database_id"):
                if not isinstance(gym.get(field), str) or not gym[field]:
                    raise ValueError(f"EnterpriseOps gym requires {field}")
            if gym["mcp_server_name"] in names:
                raise ValueError("EnterpriseOps gym names must be unique")
            names.add(gym["mcp_server_name"])
            url = urlsplit(gym["mcp_server_url"])
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError(
                    "Gym URL must be HTTP(S), with credentials "
                    "supplied through auth_token_env"
                )
            if gym.keys() - {
                "mcp_server_name",
                "mcp_server_url",
                "database_id",
                "mcp_endpoint",
                "context",
                "auth_token_env",
                "auth_type",
                "auth_header_name",
            }:
                raise ValueError(
                    "Unsupported gym fields; supply credentials through auth_token_env"
                )
            token_env = gym.get("auth_token_env")
            if token_env and not re.fullmatch(
                r"GE_ENTERPRISEOPS_GYM_TOKEN_[A-Z0-9_]+", token_env
            ):
                raise ValueError(
                    "auth_token_env must name GE_ENTERPRISEOPS_GYM_TOKEN_<NAME>"
                )
            if gym.get("auth_type", "bearer") not in {"bearer", "api_key"}:
                raise ValueError("auth_type must be bearer or api_key")
        return gyms

    def build_input(self, instruction):
        policy = self.system_prompt
        if policy is None:
            policy = self.extra_env.get("GE_ENTERPRISEOPS_SYSTEM_PROMPT")
        if not isinstance(policy, str):
            raise ValueError("EnterpriseOps requires the benchmark system_prompt")
        return {
            "variant": self.VARIANT,
            "model": self.model_name,
            "provider": self.provider,
            "system_prompt": policy,
            "instruction": instruction,
            "gym_servers_config": self._gyms(),
            "llm_options": self.llm_options,
            "orchestrator_options": self.orchestrator_options,
            "restricted_tools": self.restricted_tools,
        }

    def runtime_env(self):
        env = self.extra_env
        key = env.get("GE_ENTERPRISEOPS_LLM_API_KEY") or env.get(
            "ANTHROPIC_API_KEY"
            if self.provider == "anthropic"
            else "OPENROUTER_API_KEY"
            if self.provider == "openrouter"
            else "OPENAI_API_KEY",
            "",
        )
        base = (
            env.get("GE_ENTERPRISEOPS_LLM_BASE_URL")
            or env.get("OPENAI_API_BASE")
            or env.get("OPENAI_BASE_URL", "")
        )
        if self.provider in {"openai", "anthropic"} and base:
            raise ValueError(
                "Native provider ignores custom endpoints; "
                "use vllm or openrouter for a proxy route"
            )
        if self.provider in {"vllm", "openrouter"} and not base:
            raise ValueError(
                "EnterpriseOps proxy provider requires an explicit model base URL"
            )
        if not key:
            raise ValueError(
                "EnterpriseOps requires an explicitly scoped model API key"
            )
        result = {
            "GE_ENTERPRISEOPS_LLM_API_KEY": key,
            "GE_ENTERPRISEOPS_LLM_BASE_URL": base,
            "PYTHONPATH": self.RUNTIME_SOURCE,
        }
        token_keys = []
        for gym in self._gyms():
            name = gym.get("auth_token_env")
            if name:
                if not env.get(name):
                    raise ValueError(f"Missing gym credential: {name}")
                result[name] = env[name]
                token_keys.append(name)
        result["GE_ENTERPRISEOPS_TOKEN_ENV_NAMES"] = json.dumps(token_keys)
        return result

    def process_result(self, native, context):
        super().process_result(native, context)
        messages = native.get("messages", [])
        if not messages:
            # Decomposition has independent child conversations. Preserve its
            # native ordered events; don't pretend they form one tool call chain.
            messages = [
                {"role": "system", "content": json.dumps(event, ensure_ascii=False)}
                for event in native.get("conversation_flow", [])
            ]
            if native.get("final_answer") is not None:
                messages.append(
                    {"role": "assistant", "content": native["final_answer"]}
                )
        trajectory = messages_to_atif(
            messages,
            name=self.name(),
            model=self.model_name,
            revision=self.REVISION,
            session=str(self.context_id or self._run_id),
            extra={
                "native_artifact": "native.json",
                "native_status": native.get("status"),
                "native_usage": native.get("metadata", {}).get("usage"),
                "conversation_scope": (
                    "native orchestrator output; "
                    "see native.json for planner and subtask records"
                ),
            },
        )
        (self.logs_dir / "trajectory.json").write_text(json.dumps(trajectory, indent=2))


class EnterpriseOpsReactAgent(_EnterpriseOpsAgent):
    VARIANT = "react"

    @staticmethod
    def name():
        return "enterpriseops-react"


class EnterpriseOpsPlannerReactAgent(_EnterpriseOpsAgent):
    VARIANT = "planner_react"

    @staticmethod
    def name():
        return "enterpriseops-planner-react"


class EnterpriseOpsDecomposingPlannerAgent(_EnterpriseOpsAgent):
    VARIANT = "decomposing_planner"

    @staticmethod
    def name():
        return "enterpriseops-decomposing-planner"
