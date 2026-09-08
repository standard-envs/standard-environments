"""Run the pinned EnterpriseOps orchestrator, without its benchmark lifecycle."""

import importlib
import json
import os
import sys

main = importlib.import_module(
    f"{__package__}.process_runtime" if __package__ else "process_runtime"
).main

VARIANTS = {
    "react": "ReactOrchestrator",
    "planner_react": "PlannerReactOrchestrator",
    "decomposing_planner": "DecomposingPlannerOrchestrator",
}


def serialize_messages(messages):
    result = []
    for message in messages:
        role = {"human": "user", "ai": "assistant"}.get(message.type, message.type)
        value = {"role": role, "content": message.content}
        if role == "tool":
            value["tool_call_id"] = message.tool_call_id
        if getattr(message, "tool_calls", None):
            value["tool_calls"] = [
                {
                    "id": call.get("id"),
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call["args"]),
                    },
                }
                for call in message.tool_calls
            ]
        # Keep original provider reasoning and usage in the native artifact.
        value["native_message"] = message.model_dump(mode="json")
        result.append(value)
    return result


async def execute(payload, runtime):
    from benchmark.executor import BenchmarkExecutor
    from benchmark.models import BenchmarkConfig, LLMConfig

    variant = payload["variant"]
    implementation = getattr(
        importlib.import_module(f"orchestrators.{variant}"), VARIANTS[variant]
    )
    gyms = payload["gym_servers_config"]
    for gym in gyms:
        token_env = gym.pop("auth_token_env", None)
        auth_type = gym.pop("auth_type", "bearer")
        header = gym.pop("auth_header_name", "Authorization")
        if not gym.get("database_id"):
            raise ValueError(
                "Task-owned database_id is required; runner cannot create databases"
            )
        if token_env:
            gym["auth_config"] = {
                "type": auth_type,
                "token": os.environ[token_env],
                "header_name": header,
            }
    config = BenchmarkConfig(
        system_prompt=payload["system_prompt"],
        user_prompt=payload["instruction"],
        verifiers=[],
        number_of_runs=1,
        gym_servers_config=gyms,
        restricted_tools=payload.get("restricted_tools"),
        reset_database_between_runs=False,
    )
    llm = LLMConfig(
        llm_provider=payload["provider"],
        llm_model=payload["model"],
        llm_api_key=os.environ["GE_ENTERPRISEOPS_LLM_API_KEY"],
        llm_api_endpoint=os.environ.get("GE_ENTERPRISEOPS_LLM_BASE_URL", ""),
        **payload["llm_options"],
    )
    executor = BenchmarkExecutor(config, llm, orchestrator_class=implementation)
    # Upstream's parser deliberately replaces database IDs with empty strings.
    # Bypass only that preparation step with existing environment-owned IDs.
    executor.gym_configs = gyms
    await executor.initialize()
    orchestrator = implementation(
        llm_client=executor.llm_client,
        mcp_clients=executor.mcp_clients,
        tool_to_server_mapping=executor.tool_to_server_mapping,
        available_tools=executor.available_tools,
        config=config,
        **payload["orchestrator_options"],
    )
    result = await orchestrator.execute()
    messages = result.get("messages", [])
    native = {
        **result,
        "messages": serialize_messages(messages),
        "metadata": orchestrator.get_result_metadata(),
        "status": "completed",
    }
    # ReAct returns the last tool observation as final_response at its limit.
    # Keep that native value, but do not report it as an assistant final answer.
    if messages and (
        messages[-1].type != "ai" or getattr(messages[-1], "tool_calls", None)
    ):
        native["status"] = "incomplete"
        native["final_answer"] = None
    else:
        native["final_answer"] = result.get("final_response")
    if (
        native["metadata"].get("orchestration_metadata", {}).get("overall_success")
        is False
    ):
        native["status"] = "incomplete"
    return native


if __name__ == "__main__":
    token_names = json.loads(os.environ.get("GE_ENTERPRISEOPS_TOKEN_ENV_NAMES", "[]"))
    sys.exit(
        main(
            execute,
            [
                "GE_ENTERPRISEOPS_LLM_API_KEY",
                "GE_ENTERPRISEOPS_LLM_BASE_URL",
                *token_names,
            ],
        )
    )
