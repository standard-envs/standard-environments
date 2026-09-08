"""Opt-in, bounded model regeneration; never repair or execute invalid calls."""

import json

POLICY = "regenerate-invalid-tool-calls-v1"


class InvalidToolCallError(RuntimeError):
    pass


def validate_recovery(enabled, variant, model, config):
    if type(enabled) is not bool:
        raise ValueError("tool_call_recovery must be boolean")
    if not enabled:
        return
    if (
        variant not in ("loop_agent", "loop_truncated_tools_agent")
        or "responses/" in model
    ):
        raise ValueError(
            "Tool-call recovery requires Loop/Truncated Tools Chat Completions"
        )
    if (
        config.get("token_budget") not in (None, 0)
        or config.get("cost_budget_usd") not in (None, 0)
        or config.get("accounting_mode") not in (None, "default")
    ):
        raise ValueError(
            "Recovery requires gateway/time limits, not native token/cost budgets"
        )


def _reject_constant(value):
    raise ValueError(f"Non-JSON constant: {value}")


def _invalid_arguments(message):
    for call in message.get("tool_calls") or []:
        raw = (call.get("function") or {}).get("arguments")
        try:
            if not isinstance(raw, str) or not isinstance(
                json.loads(raw, parse_constant=_reject_constant), dict
            ):
                return True
        except (ValueError, TypeError):
            return True
    return False


class ToolCallRecovery:
    def __init__(self, generate):
        self.generate = generate
        self.discarded = []

    async def __call__(self, model, messages, tools, timeout, extra_args, **kwargs):
        history = list(messages)
        for attempt in range(3):
            response = await self.generate(
                model, history, tools, timeout, extra_args, **kwargs
            )
            data = (
                response.model_dump(mode="json")
                if hasattr(response, "model_dump")
                else response
            )
            choices = data.get("choices") or []
            message = (choices[0].get("message") or {}) if choices else {}
            if not _invalid_arguments(message):
                return response
            self.discarded.append(
                {"message": message, "usage": data.get("usage"), "attempt": attempt + 1}
            )
            if attempt == 2:
                raise InvalidToolCallError(
                    "Invalid tool-call arguments after two regeneration attempts"
                )
            history.extend(
                [
                    {
                        "role": "assistant",
                        "content": json.dumps({"rejected_response": message}),
                    },
                    {
                        "role": "user",
                        "content": (
                            "The preceding response was rejected: tool-call "
                            "arguments must be valid JSON objects. No calls from "
                            "that response were executed. Regenerate valid tool "
                            "calls or give your final answer. Do not assume the "
                            "rejected calls had any effects."
                        ),
                    },
                ]
            )
        raise AssertionError("unreachable")

    def audit(self):
        totals = {}
        for field in ("prompt_tokens", "completion_tokens", "cached_tokens"):
            values = []
            for event in self.discarded:
                usage = event.get("usage") or {}
                value = (
                    (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
                    if field == "cached_tokens"
                    else usage.get(field)
                )
                values.append(value)
            totals[field] = (
                sum(v for v in values if isinstance(v, int))
                if all(type(v) is int and v >= 0 for v in values)
                else None
            )
        return {
            "policy": POLICY,
            "discarded_responses": self.discarded,
            "discarded_usage": totals,
        }


def recovery_summary(native):
    audit = native.get("recovery")
    if not audit:
        return None
    return {
        "policy": audit["policy"],
        "discarded_response_count": len(audit["discarded_responses"]),
        "discarded_usage": audit["discarded_usage"],
        "artifact": "native.json#recovery",
    }
