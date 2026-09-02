"""Judge certification for one self-hosted model (ticket 144).

Pinned RewardKit's ``LLMJudge`` sends a strict JSON-schema ``response_format``
and ``reasoning_effort`` on every call. A model is certified only when the
exact same call, through the platform gateway alias, returns content that
parses against the schema. A plain chat completion proves transport only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

__all__ = ["CertificationResult", "JudgeTransport", "certify_judge_model"]

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "reason"],
    "additionalProperties": False,
}

_PROMPT = (
    "You are grading a submission. The submission is the exact text "
    "'READY'. It passes if it says READY. Answer with the JSON object only."
)


@dataclass(frozen=True)
class CertificationResult:
    passed: bool
    reason: str


class JudgeTransport(Protocol):
    async def post(
        self, url: str, *, headers: Mapping[str, str], json_body: Mapping[str, Any]
    ) -> tuple[int, bytes]: ...


class HttpxJudgeTransport:
    async def post(
        self, url: str, *, headers: Mapping[str, str], json_body: Mapping[str, Any]
    ) -> tuple[int, bytes]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=5.0)) as http:
            response = await http.post(url, headers=dict(headers), json=json_body)
            return response.status_code, response.content


def rewardkit_shaped_request(alias: str) -> dict[str, Any]:
    """The request pinned RewardKit ``LLMJudge`` makes, with our alias."""
    return {
        "model": alias,
        "messages": [
            {"role": "system", "content": _PROMPT},
            {"role": "user", "content": "READY"},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "verdict", "strict": True, "schema": _SCHEMA},
        },
        # Pinned RewardKit sends no max_tokens and defaults reasoning_effort to
        # "medium" (rewardkit/runner.py); a cap here would fail thinking models
        # RewardKit itself would grade with.
        "reasoning_effort": "medium",
    }


def _upstream_detail(body: bytes) -> str:
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return ""
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str) or not message.strip():
        return ""
    return ": " + " ".join(message.split())[:200]


async def certify_judge_model(
    *,
    gateway_base_url: str,
    gateway_key: str,
    alias: str,
    transport: JudgeTransport | None = None,
) -> CertificationResult:
    transport = transport or HttpxJudgeTransport()
    try:
        status, body = await transport.post(
            f"{gateway_base_url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {gateway_key}"},
            json_body=rewardkit_shaped_request(alias),
        )
    except httpx.TimeoutException:
        return CertificationResult(False, "the gateway call timed out")
    except httpx.HTTPError:
        return CertificationResult(False, "the gateway was unreachable")
    if status != 200:
        return CertificationResult(
            False, f"the gateway answered HTTP {status}{_upstream_detail(body)}"
        )
    try:
        payload = json.loads(body)
        content = payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return CertificationResult(False, "the completion carried no message content")
    if not isinstance(content, str) or not content.strip():
        return CertificationResult(False, "the structured output content was empty")
    try:
        verdict = json.loads(content)
    except ValueError:
        return CertificationResult(False, "the content was not JSON")
    if (
        not isinstance(verdict, dict)
        or set(verdict) != {"verdict", "reason"}
        or verdict.get("verdict") not in {"pass", "fail"}
        or not isinstance(verdict.get("reason"), str)
    ):
        return CertificationResult(False, "the JSON did not match the judge schema")
    if verdict["verdict"] != "pass":
        return CertificationResult(False, "the model failed the fixed grading probe")
    return CertificationResult(True, "exact RewardKit-shaped structured output parsed")
