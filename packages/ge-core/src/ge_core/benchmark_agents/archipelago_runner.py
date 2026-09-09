"""Standalone pinned-upstream runner with no ge-core or worker Harbor imports.
Load Responses directly: upstream ships it but omits it from AGENT_REGISTRY.
"""

import argparse
import asyncio
import importlib
import json
import os
import signal
import sys
from pathlib import Path

cancel = importlib.import_module(
    f"{__package__}.process_runtime" if __package__ else "process_runtime"
).cancel
recovery_module = importlib.import_module(
    f"{__package__}.archipelago_recovery" if __package__ else "archipelago_recovery"
)
delivery_module = importlib.import_module(
    f"{__package__}.archipelago_delivery" if __package__ else "archipelago_delivery"
)

VARIANTS = (
    "loop_agent",
    "loop_truncated_tools_agent",
    "react_toolbelt_agent",
    "singleshot_agent",
    "responses_agent",
)


async def execute(args: argparse.Namespace) -> int:
    directory = Path(args.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if os.getpgrp() != os.getpid():
        os.setsid()
    (directory / "runtime.pid").write_text(str(os.getpid()))
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    loop.add_signal_handler(signal.SIGINT, task.cancel)
    input_path = Path(args.input)
    payload = json.loads(input_path.read_text())
    # Credentials exist only in environment/in-memory input, never input.json.
    payload["mcp_gateway_auth_token"] = os.getenv("GE_ARCHIPELAGO_MCP_AUTH_TOKEN")
    payload["mcp_gateway_actor_id"] = os.getenv("GE_ARCHIPELAGO_MCP_ACTOR_ID")
    native = None
    recovery = None
    implementation = None
    original_generate = None
    final_answer = None
    secrets = [
        value
        for key, value in os.environ.items()
        if value and (key.endswith("KEY") or key.endswith("TOKEN"))
    ]

    def redact(text: str) -> str:
        for value in secrets:
            text = text.replace(value, "[REDACTED]")
        return text

    try:
        from loguru import logger
        from runner.agents.models import AgentRunInput

        def capture(message):
            nonlocal final_answer
            if message.record["extra"].get("message_type") == "final_answer":
                final_answer = message.record["message"]
            with (directory / "native.log").open("a") as log:
                log.write(redact(str(message)))

        logger.remove()
        logger.add(capture, serialize=True)
        # Direct import preserves each implementation and native configuration
        # defaults. Do not invoke Archipelago's sandbox/orchestration runner.
        implementation = importlib.import_module(f"runner.agents.{args.variant}.main")
        answer_path = payload.pop("final_answer_path", None)
        delivery_module.validate_final_answer_path(answer_path)
        enabled = payload.pop("tool_call_recovery", False)
        recovery_module.validate_recovery(
            enabled,
            args.variant,
            payload["orchestrator_model"],
            payload.get("agent_config_values") or {},
        )
        if enabled:
            original_generate = vars(implementation)["generate_response"]
            recovery = recovery_module.ToolCallRecovery(original_generate)
            vars(implementation)["generate_response"] = recovery
        async with asyncio.timeout(args.timeout) as deadline:
            output = await implementation.run(AgentRunInput.model_validate(payload))
        native = json.loads(output.model_dump_json())
        if deadline.expired():
            # Some native loops catch CancelledError and return partial output.
            # Keep that output and identify the outer deadline distinctly.
            native["runtime_status"] = "timeout"
        elif (
            args.variant in ("loop_agent", "loop_truncated_tools_agent")
            and native.get("status") == "completed"
        ):
            messages = native.get("messages")
            terminal = messages[-1] if isinstance(messages, list) and messages else {}
            content = terminal.get("content") if isinstance(terminal, dict) else None
            if not (
                isinstance(terminal, dict)
                and terminal.get("role") == "assistant"
                and not terminal.get("tool_calls")
                and isinstance(content, str)
                and content.strip()
            ):
                # Preserve upstream status; classify the empty terminal turn
                # separately instead of accepting its "No content" placeholder.
                native["runtime_status"] = "incomplete"
        if native.get("final_answer") is None:
            native["final_answer"] = final_answer
        if (
            answer_path is not None
            and native.get("status") == "completed"
            and not native.get("runtime_status")
        ):
            try:
                answer = native.get("final_answer")
                terminal = (native.get("messages") or [{}])[-1]
                if terminal.get("role") == "assistant" and not terminal.get(
                    "tool_calls"
                ):
                    # Logging placeholders are not model-authored prose.
                    answer = terminal.get("content")
                native["answer_delivery"] = delivery_module.deliver_answer(
                    answer_path, redact(answer) if isinstance(answer, str) else answer
                )
            except (OSError, ValueError) as error:
                native["runtime_status"] = "delivery_error"
                native["answer_delivery"] = {
                    "policy": delivery_module.POLICY,
                    "path": answer_path,
                    "error_type": type(error).__name__,
                    "error": redact(str(error)),
                }
        return (
            0
            if native.get("status") == "completed" and not native.get("runtime_status")
            else 1
        )
    except BaseException as error:
        status = "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
        details = {
            "type": type(error).__name__,
            "message": redact(str(error)),
            "status": status,
        }
        (directory / "runtime-error.json").write_text(json.dumps(details, indent=2))
        native = {
            "messages": payload["initial_messages"],
            "status": status,
            "final_answer": final_answer,
            "usage": None,
            "error": details,
            "runtime_status": "timeout" if isinstance(error, TimeoutError) else status,
        }
        return 130 if status == "cancelled" else 1
    finally:
        if original_generate is not None and implementation is not None:
            vars(implementation)["generate_response"] = original_generate
        if native is not None:
            if recovery is not None:
                native["recovery"] = recovery.audit()
            temporary = directory / "native.json.tmp"
            temporary.write_text(redact(json.dumps(native, ensure_ascii=False)))
            temporary.replace(directory / "native.json")
        (directory / "runtime.pid").unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cancel")
    parser.add_argument("--variant", choices=VARIANTS)
    parser.add_argument("--input")
    parser.add_argument("--output-dir")
    parser.add_argument("--timeout", type=int, default=10800)
    args = parser.parse_args()
    if args.cancel:
        cancel(Path(args.cancel))
        return 0
    if not all((args.variant, args.input, args.output_dir)):
        parser.error("--variant, --input and --output-dir are required")
    return asyncio.run(execute(args))


if __name__ == "__main__":
    sys.exit(main())
