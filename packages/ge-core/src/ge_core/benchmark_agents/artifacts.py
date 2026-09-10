"""Validated ATIF and transcript artifacts for direct Harbor agent ports."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from harbor.agents.model_connection import PROVIDERS
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.scrubber import (
    Scrubber,
    has_credential_shape,
    is_sensitive_key,
    scrub_structure,
)

_PROVIDER_CREDENTIAL_ENVS = frozenset(
    env_name for provider in PROVIDERS.values() for env_name in provider.api_key_envs
)
_USAGE_FACTS = ("model_calls", "reported_calls", "complete")
_USAGE_METRICS = {
    "prompt_tokens": "total_prompt_tokens",
    "completion_tokens": "total_completion_tokens",
    "cached_tokens": "total_cached_tokens",
    "cost_usd": "total_cost_usd",
}
_DATA_IMAGE = re.compile(
    r"^data:(image/(?:png|jpeg|gif|webp))(?:;[^,]*)?,", re.IGNORECASE
)


def _json_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _content_part(value: Any) -> dict[str, Any]:
    if (
        isinstance(value, dict)
        and value.get("type") == "text"
        and isinstance(value.get("text"), str)
    ):
        return {"type": "text", "text": value["text"]}
    if isinstance(value, dict) and value.get("type") == "image_url":
        image = value.get("image_url")
        uri = image.get("url") if isinstance(image, dict) else None
        match = _DATA_IMAGE.match(uri) if isinstance(uri, str) else None
        if match is not None:
            return {
                "type": "image",
                "source": {"media_type": match.group(1).lower(), "path": uri},
            }
    return {"type": "text", "text": json.dumps(value, ensure_ascii=False)}


def _content(value: Any) -> str | list[dict[str, Any]]:
    if isinstance(value, list):
        return [_content_part(part) for part in value]
    return _json_text(value)


def _native_fields(
    message: dict[str, Any], consumed: set[str]
) -> dict[str, Any] | None:
    fields = {
        key: copy.deepcopy(value)
        for key, value in message.items()
        if key not in consumed
    }
    return fields or None


def _tool_call(call: dict[str, Any]) -> dict[str, Any]:
    function = call.get("function")
    function = function if isinstance(function, dict) else {}
    raw_arguments = function.get("arguments", {})
    arguments = raw_arguments
    if isinstance(raw_arguments, str):
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError:
            arguments = None
    converted: dict[str, Any] = {
        "tool_call_id": call["id"],
        "function_name": (
            function["name"] if isinstance(function.get("name"), str) else "unknown"
        ),
        "arguments": copy.deepcopy(arguments) if isinstance(arguments, dict) else {},
    }
    if not isinstance(arguments, dict):
        converted["extra"] = {"native_arguments": copy.deepcopy(raw_arguments)}
    return converted


def _usage_metrics(usage: dict[str, Any], total_steps: int) -> dict[str, Any]:
    metrics: dict[str, Any] = {"total_steps": total_steps}
    for source, destination in _USAGE_METRICS.items():
        value = usage.get(source)
        if source == "cost_usd":
            try:
                known = (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    and value >= 0
                )
            except OverflowError:
                known = False
        else:
            known = type(value) is int and value >= 0
        if known:
            metrics[destination] = value
    return metrics


def messages_to_atif(
    messages: list[dict[str, Any]],
    *,
    name: str,
    model: str,
    revision: str,
    session: str,
    status: str,
    usage: dict[str, Any],
    tool_definitions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert recorded ChatCompletions messages to validated ATIF-v1.7."""
    steps: list[dict[str, Any]] = []
    owners: dict[str, dict[str, Any]] = {}
    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            owner = owners.get(call_id) if isinstance(call_id, str) else None
            result_extra: dict[str, Any] = {}
            native = _native_fields(message, {"role", "content", "tool_call_id"})
            if native is not None:
                result_extra["native_fields"] = native
            if owner is None:
                result_extra["native_tool_call_id"] = copy.deepcopy(call_id)
            result: dict[str, Any] = {
                "source_call_id": call_id if owner is not None else None,
                "content": _content(message.get("content")),
            }
            if result_extra:
                result["extra"] = result_extra
            if owner is None:
                owner = {
                    "step_id": len(steps) + 1,
                    "source": "system",
                    "message": "Unlinked recorded tool observation.",
                }
                steps.append(owner)
            owner.setdefault("observation", {"results": []})["results"].append(result)
            continue

        source = (
            "agent" if role == "assistant" else "user" if role == "user" else "system"
        )
        consumed = {"role", "content"}
        step: dict[str, Any] = {
            "step_id": len(steps) + 1,
            "source": source,
            "message": _content(message.get("content")),
        }
        extra: dict[str, Any] = {}
        if role == "assistant":
            consumed.update({"reasoning_content", "tool_calls"})
            reasoning = message.get("reasoning_content")
            if reasoning is not None:
                step["reasoning_content"] = _json_text(reasoning)
            raw_calls = message.get("tool_calls")
            if isinstance(raw_calls, list):
                for call in raw_calls:
                    call_id = call.get("id") if isinstance(call, dict) else None
                    if not isinstance(call_id, str) or not call_id:
                        extra.setdefault("unlinked_native_calls", []).append(
                            copy.deepcopy(call)
                        )
                        continue
                    converted = _tool_call(call)
                    step.setdefault("tool_calls", []).append(converted)
                    owners[call_id] = step
            elif raw_calls is not None:
                extra.setdefault("native_fields", {})["tool_calls"] = copy.deepcopy(
                    raw_calls
                )
        native = _native_fields(message, consumed)
        if role not in {"system", "user", "assistant"}:
            native = {"role": copy.deepcopy(role), **(native or {})}
        if native is not None:
            extra.setdefault("native_fields", {}).update(native)
        if extra:
            step["extra"] = extra
        steps.append(step)

    if not steps:
        steps.append(
            {
                "step_id": 1,
                "source": "system",
                "message": "No agent messages were recorded.",
            }
        )

    agent: dict[str, Any] = {
        "name": name,
        "version": revision,
        "model_name": model,
    }
    if tool_definitions is not None:
        agent["tool_definitions"] = copy.deepcopy(tool_definitions)
    payload = {
        "schema_version": "ATIF-v1.7",
        "session_id": session,
        "agent": agent,
        "steps": steps,
        "final_metrics": _usage_metrics(usage, len(steps)),
        "extra": {
            "status": status,
            "upstream_revision": revision,
            "usage": {
                key: copy.deepcopy(usage[key]) for key in _USAGE_FACTS if key in usage
            },
        },
    }
    return Trajectory.model_validate(payload).to_json_dict()


class _ArtifactScrubber:
    def __init__(self, secrets: list[str]) -> None:
        shaped = [secret for secret in secrets if has_credential_shape(secret)]
        self._scrubber = Scrubber(shaped)
        self._short = sorted(set(secrets) - set(shaped), key=len, reverse=True)

    def __call__(self, text: str) -> str:
        masked = self._scrubber(text)
        for secret in self._short:
            if masked == secret:
                return "[redacted:scoped-credential]"
        return masked

    def scrub_composite(self, value: Any) -> str | None:
        return self._scrubber.scrub_composite(value)


def _atomic_json(path: Path, value: Any) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(value, output, indent=2, ensure_ascii=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_port_artifacts(
    logs_dir: Path,
    *,
    messages: list[dict[str, Any]],
    name: str,
    model: str,
    revision: str,
    session: str,
    status: str,
    usage: dict[str, Any],
    extra_env: dict[str, str],
    tool_definitions: list[dict[str, Any]] | None = None,
) -> None:
    """Publish sanitized artifacts without pairing a new transcript with stale ATIF."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    secrets = [
        value
        for env_name, value in extra_env.items()
        if value
        and isinstance(value, str)
        and (
            is_sensitive_key(env_name)
            or env_name.upper() in _PROVIDER_CREDENTIAL_ENVS
            or env_name.upper() == "AUTH_JSON"
            or env_name.upper().endswith("_AUTH_JSON")
        )
    ]
    scrubber = _ArtifactScrubber(secrets)
    transcript = scrub_structure(
        copy.deepcopy({"messages": messages, "status": status, "usage": usage}),
        scrubber,
    )
    trajectory = messages_to_atif(
        messages,
        name=name,
        model=model,
        revision=revision,
        session=session,
        status=status,
        usage=usage,
        tool_definitions=tool_definitions,
    )
    safe_trajectory = scrub_structure(trajectory, scrubber)
    validated_trajectory = Trajectory.model_validate(safe_trajectory).to_json_dict()
    # Invalidate the old pairing before publishing either replacement.
    (logs_dir / "trajectory.json").unlink(missing_ok=True)
    _atomic_json(logs_dir / "transcript.json", transcript)
    _atomic_json(logs_dir / "trajectory.json", validated_trajectory)
