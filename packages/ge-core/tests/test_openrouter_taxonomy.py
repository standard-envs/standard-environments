from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest

from ge_core.adapters.openrouter_taxonomy import (
    TAXONOMY_REQUEST_ATTEMPTS,
    InFlightLimiter,
    OpenRouterJevTaxonomyClassifier,
    OpenRouterStructuredTaxonomyClassifier,
)
from ge_core.task_taxonomy import (
    TAXONOMY_REGISTRY,
    ClassificationError,
    ClassifierUsage,
    TaxonomyAxis,
    TaxonomyEvidence,
)
from ge_core.taxonomy_evidence import (
    taxonomy_classifier_record,
    taxonomy_evidence_digest,
)

API_KEY = "sk-secret-taxonomy-key"


def _evidence(**overrides: object) -> TaxonomyEvidence:
    values: dict[str, object] = {
        "task_id": "task-1",
        "benchmark_id": "chemistry",
        "title": "Plan an organic synthesis",
        "summary": "Find an efficient synthesis route.",
        "instructions": "Use the available reagents and explain the route.",
        "readme": "This benchmark evaluates organic chemistry planning.",
        "source_labels": (("domain", "organic synthesis"),),
        "declared_tools": ("search", "calculator"),
        "runtime_shape": (("interface", "text"),),
    }
    values.update(overrides)
    return TaxonomyEvidence(**values)  # type: ignore[arg-type]


async def _no_sleep(_delay: float) -> None:
    return None


def _client(
    respond: Callable[[httpx.Request], httpx.Response],
) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


def _json_response(
    payload: dict[str, object],
) -> Callable[[httpx.Request], httpx.Response]:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    return respond


def _jev_answers(request_body: dict[str, object]) -> dict[str, object]:
    questions = request_body["questions"]
    assert isinstance(questions, dict)
    answers: dict[str, object] = {
        "primary_domain": {
            "type": "choice",
            "choice": "natural_sciences",
            "probabilities": {
                term.key: 0.99 if term.key == "natural_sciences" else 0.001
                for term in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)
            },
            "confidence": 0.01,
        },
        "primary_capability": {
            "type": "choice",
            "choice": "planning_optimization",
            "probabilities": {
                term.key: 0.97 if term.key == "planning_optimization" else 0.002
                for term in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)
            },
            "confidence": 0.02,
        },
    }
    for question_id in questions:
        if question_id.startswith("primary_"):
            continue
        score = 0.94 if question_id == "domain__engineering" else 0.08
        answers[question_id] = {"type": "noul", "noul": score}
    answers["capability__analysis_reasoning"] = {
        "type": "noul",
        "noul": False,
        "probabilities": {"false": 0.04, "true": 0.96},
        "confidence": 0.96,
    }
    return answers


def _jev_payload(request_body: dict[str, object]) -> dict[str, object]:
    """A complete Jev answer that names the model that served it."""
    return {"answers": _jev_answers(request_body), "model": "typesafe/jev-1.13"}


@pytest.mark.asyncio
async def test_jev_request_shape_and_probability_parsing() -> None:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        return httpx.Response(200, json=_jev_payload(body))

    async with _client(respond) as http:
        classifier = OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY)
        result = await classifier.classify(_evidence())

    assert result.error is None
    assert len(seen) == 1
    request = seen[0]
    body = json.loads(request.content)
    assert request.url == "https://openrouter.ai/api/alpha/decisions"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert body["model"] == "typesafe/jev-1.13"
    assert body["state"]["description"] == "A benchmark task to classify."
    assert body["state"]["record"] == taxonomy_classifier_record(_evidence())
    assert "task_id" not in body["state"]["record"]
    assert set(body["questions"]) == {
        "primary_domain",
        "primary_capability",
        *(f"{term.axis.value}__{term.key}" for term in TAXONOMY_REGISTRY.terms),
    }
    natural_sciences = TAXONOMY_REGISTRY.term(TaxonomyAxis.DOMAIN, "natural_sciences")
    assert natural_sciences is not None
    assert body["questions"]["domain__natural_sciences"]["criteria"] == {
        "true": natural_sciences.definition,
        "false": "This label is not materially required to describe the task.",
    }

    decisions = {decision.axis: decision for decision in result.decisions}
    domain = decisions[TaxonomyAxis.DOMAIN]
    assert domain.primary is not None
    assert (domain.primary.key, domain.primary.confidence) == (
        "natural_sciences",
        0.99,
    )
    assert {score.key: score.score for score in domain.secondary}["engineering"] == 0.94
    capability = decisions[TaxonomyAxis.CAPABILITY]
    assert capability.primary is not None
    assert capability.primary.confidence == 0.97
    assert {score.key: score.score for score in capability.secondary}[
        "analysis_reasoning"
    ] == 0.96
    environment = decisions[TaxonomyAxis.ENVIRONMENT]
    assert environment.primary is None
    assert result.usage == ClassifierUsage(model="typesafe/jev-1.13")


@pytest.mark.parametrize(
    ("classifier_type", "path"),
    [
        (OpenRouterJevTaxonomyClassifier, "/v1/systemone"),
        (OpenRouterStructuredTaxonomyClassifier, "/v1/chat/completions"),
    ],
)
@pytest.mark.parametrize("tail", ["", "/", "/v1", "/v1/"])
@pytest.mark.parametrize("name", ["main_open_router", "v1"])
async def test_a_gateway_address_takes_the_same_body_on_the_gateways_route(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
    path: str,
    name: str,
    tail: str,
) -> None:
    """The gateway changes a call's address and key, never its body.

    Settings shows the address ending in `/v1`, which a saved key may also be named."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Keep the outgoing call; its answer does not matter here."""
        seen.append(request)
        return httpx.Response(400)

    named = f"https://gateway.example/k/{name}"
    async with _client(respond) as http:
        await classifier_type(http, api_key=API_KEY).classify(_evidence())
        await classifier_type(
            http, api_key="ge-sk-id.secret", gateway_url=named + tail
        ).classify(_evidence())

    direct, gateway = seen
    assert direct.url.host == "openrouter.ai"
    assert str(gateway.url) == named + path
    assert gateway.headers["authorization"] == "Bearer ge-sk-id.secret"
    assert gateway.content == direct.content


async def test_jev_separates_subject_from_task_behavior_and_delivery() -> None:
    """Every primary and secondary question receives the axis's interpretation."""
    seen: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Retain the actual outgoing decision instructions."""
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json=_jev_payload(body))

    async with _client(respond) as http:
        await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            _evidence(instructions="Calculate investment returns using Python.")
        )
    for axis in TaxonomyAxis:
        definition = TAXONOMY_REGISTRY.policy_for(axis).definition
        assert definition
        for key, question in seen[0]["questions"].items():
            if key == f"primary_{axis.value}" or key.startswith(f"{axis.value}__"):
                assert definition in question["instructions"]


@pytest.mark.asyncio
async def test_jev_response_preserves_exact_usage_metadata() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        request_body = json.loads(request.content)
        payload = json.dumps(
            {
                "answers": _jev_answers(request_body),
                "id": "req-jev-1",
                "model": "typesafe/jev-1.13",
            }
        )
        content = payload[:-1] + (
            ', "usage": {"input_tokens": 321, "output_tokens": 12, "cost": 0.0000042}}'
        )
        return httpx.Response(200, content=content)

    async with _client(respond) as http:
        result = await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            _evidence()
        )

    assert result.error is None
    assert result.usage is not None
    assert result.usage.input_tokens == 321
    assert result.usage.output_tokens == 12
    assert result.usage.cost_usd == Decimal("0.0000042")
    assert result.usage.model == "typesafe/jev-1.13"
    assert result.usage.request_id == "req-jev-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "accepted"),
    [
        ("typesafe/jev-1.13-20260917", True),
        ("openai/gpt-5.4-mini", False),
        ("typesafe/jev-1.14", False),
        (None, False),
    ],
)
async def test_jev_refuses_an_answer_another_model_served(
    served: str | None, accepted: bool
) -> None:
    """Only a named Jev alias or dated revision may answer; the cost is kept."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer every question, naming the served model."""
        return httpx.Response(
            200,
            json={
                "answers": _jev_answers(json.loads(request.content)),
                "id": "req-jev-2",
                **({} if served is None else {"model": served}),
                "usage": {"input_tokens": 9, "output_tokens": 3, "cost": 0.5},
            },
        )

    async with _client(respond) as http:
        result = await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            _evidence()
        )

    assert (result.error is None) is accepted
    assert bool(result.decisions) is accepted
    assert accepted or result.error is ClassificationError.SCHEMA
    assert result.usage is not None
    assert (result.usage.model, result.usage.cost_usd) == (served, Decimal("0.5"))


@pytest.mark.asyncio
async def test_schema_failure_preserves_provider_usage_metadata() -> None:
    payload = {
        "answers": {"primary_domain": {"choice": "unknown"}},
        "id": "req-invalid-1",
        "model": "typesafe/jev-1.13",
        "usage": {
            "input_tokens": 10,
            "output_tokens": 2,
            "cost": 0.000003,
        },
    }

    async with _client(_json_response(payload)) as http:
        result = await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            _evidence()
        )

    assert result.error is ClassificationError.SCHEMA
    assert result.usage is not None
    assert result.usage.cost_usd == Decimal("0.000003")
    assert result.usage.request_id == "req-invalid-1"


def _structured_output() -> dict[str, object]:
    output: dict[str, object] = {}
    primaries = {
        TaxonomyAxis.DOMAIN: "natural_sciences",
        TaxonomyAxis.CAPABILITY: "planning_optimization",
    }
    for axis in TaxonomyAxis:
        scores = {
            term.key: 0.95 if term.key in {"engineering", "text_only"} else 0.05
            for term in TAXONOMY_REGISTRY.terms_for(axis)
        }
        value: dict[str, object] = {"scores": scores}
        if axis in primaries:
            value.update(
                primary_key=primaries[axis],
                primary_confidence=0.98,
            )
        output[axis.value] = value
    return output


@pytest.mark.asyncio
async def test_structured_fallback_uses_strict_registry_schema() -> None:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(_structured_output())}}],
                "model": "openai/gpt-5.4-mini",
            },
        )

    async with _client(respond) as http:
        classifier = OpenRouterStructuredTaxonomyClassifier(http, api_key=API_KEY)
        result = await classifier.classify(_evidence())

    assert result.error is None
    body = json.loads(seen[0].content)
    assert seen[0].url == "https://openrouter.ai/api/v1/chat/completions"
    assert body["model"] == "openai/gpt-5.4-mini"
    assert body["temperature"] == 0
    response_format = body["response_format"]["json_schema"]
    assert response_format["strict"] is True
    schema = response_format["schema"]
    domain_schema = schema["properties"]["domain"]["properties"]
    assert domain_schema["primary_key"]["enum"] == [
        term.key for term in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)
    ]
    assert domain_schema["scores"]["additionalProperties"] is False
    assert set(domain_schema["scores"]["required"]) == set(
        domain_schema["scores"]["properties"]
    )

    decisions = {decision.axis: decision for decision in result.decisions}
    primary = decisions[TaxonomyAxis.DOMAIN].primary
    assert primary is not None
    assert primary.key == "natural_sciences"
    assert {score.key for score in decisions[TaxonomyAxis.DOMAIN].secondary} == {
        term.key
        for term in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)
        if term.key != "natural_sciences"
    }
    assert decisions[TaxonomyAxis.ENVIRONMENT].primary is None


@pytest.mark.asyncio
async def test_structured_response_normalizes_usage_and_requests_it() -> None:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        payload = json.dumps(
            {
                "choices": [{"message": {"content": json.dumps(_structured_output())}}],
                "id": "req-chat-1",
                "model": "openai/gpt-5.4-mini",
            }
        )
        content = payload[:-1] + (
            ', "usage": {"prompt_tokens": 456, "completion_tokens": 78, '
            '"cost": 0.001234500}}'
        )
        return httpx.Response(200, content=content)

    async with _client(respond) as http:
        result = await OpenRouterStructuredTaxonomyClassifier(
            http, api_key=API_KEY
        ).classify(_evidence())

    assert result.error is None
    assert result.usage is not None
    assert result.usage.input_tokens == 456
    assert result.usage.output_tokens == 78
    assert result.usage.cost_usd == Decimal("0.001234500")
    assert result.usage.model == "openai/gpt-5.4-mini"
    assert result.usage.request_id == "req-chat-1"
    assert json.loads(seen[0].content)["usage"] == {"include": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", ["-0.1", "true", '"0.1"', "NaN"])
async def test_invalid_provider_cost_is_a_schema_failure(cost: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        request_body = json.loads(request.content)
        payload = json.dumps(_jev_payload(request_body))
        content = payload[:-1] + (
            f', "usage": {{"input_tokens": 1, "output_tokens": 2, "cost": {cost}}}}}'
        )
        return httpx.Response(200, content=content)

    async with _client(respond) as http:
        result = await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            _evidence()
        )

    assert result.error is ClassificationError.SCHEMA
    assert result.usage is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "classifier_type",
    [OpenRouterJevTaxonomyClassifier, OpenRouterStructuredTaxonomyClassifier],
)
@pytest.mark.parametrize("failure", ["status", "invalid_json", "oversized"])
async def test_provider_and_schema_failures_are_normalized(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
    failure: str,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if failure == "status":
            return httpx.Response(503, text=f"provider failed {API_KEY}")
        if failure == "invalid_json":
            return httpx.Response(200, content=b"not json")
        return httpx.Response(200, content=b"x" * 1_048_577)

    async with _client(respond) as http:
        classifier = classifier_type(http, api_key=API_KEY, sleep=_no_sleep)
        result = await classifier.classify(_evidence())

    expected = (
        ClassificationError.TRANSPORT
        if failure == "status"
        else ClassificationError.SCHEMA
    )
    assert result.error is expected
    assert API_KEY not in repr(classifier)
    assert API_KEY not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "classifier_type",
    [OpenRouterJevTaxonomyClassifier, OpenRouterStructuredTaxonomyClassifier],
)
async def test_transport_failure_is_normalized_without_secret(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not send {request.headers['authorization']}")

    async with _client(respond) as http:
        classifier = classifier_type(http, api_key=API_KEY, sleep=_no_sleep)
        result = await classifier.classify(_evidence())

    assert result.error is ClassificationError.TRANSPORT
    assert API_KEY not in repr(classifier)
    assert API_KEY not in repr(result)


@pytest.mark.asyncio
async def test_rate_limit_preserves_retry_after_without_reading_as_transport() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "37"})

    async with _client(respond) as http:
        result = await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            _evidence()
        )

    assert result.error is ClassificationError.RATE_LIMIT
    assert result.retry_after_seconds == 37


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
@pytest.mark.parametrize(
    "classifier_type",
    [OpenRouterJevTaxonomyClassifier, OpenRouterStructuredTaxonomyClassifier],
)
async def test_permanent_provider_rejections_are_not_transport_failures(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
    status_code: int,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text=f"rejected {API_KEY}")

    async with _client(respond) as http:
        result = await classifier_type(http, api_key=API_KEY).classify(_evidence())

    assert result.error is ClassificationError.PERMANENT
    assert result.usage is not None
    assert result.usage.cost_usd == Decimal(0)
    assert API_KEY not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 404, 413, 422])
@pytest.mark.parametrize(
    "classifier_type",
    [OpenRouterJevTaxonomyClassifier, OpenRouterStructuredTaxonomyClassifier],
)
async def test_route_rejections_allow_structured_fallback(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
    status_code: int,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code)

    async with _client(respond) as http:
        result = await classifier_type(http, api_key=API_KEY).classify(_evidence())

    assert result.error is ClassificationError.SCHEMA
    assert result.usage is not None
    assert result.usage.cost_usd == Decimal(0)


@pytest.mark.asyncio
async def test_request_timeout_status_remains_retryable_transport() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(408)

    async with _client(respond) as http:
        result = await OpenRouterJevTaxonomyClassifier(
            http, api_key=API_KEY, sleep=_no_sleep
        ).classify(_evidence())

    assert result.error is ClassificationError.TRANSPORT


@pytest.mark.asyncio
async def test_evidence_fields_are_sorted_and_bounded() -> None:
    seen: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json=_jev_payload(body))

    evidence = _evidence(
        title="t" * 10_000,
        readme="r" * 30_000,
        source_labels=tuple(
            (f"label-{index:03}", "v" * 1_000) for index in reversed(range(80))
        ),
        declared_tools=tuple(f"tool-{index:03}" for index in reversed(range(80))),
        runtime_shape=tuple(
            (f"runtime-{index:03}", "v" * 1_000) for index in reversed(range(80))
        ),
    )
    async with _client(respond) as http:
        result = await OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY).classify(
            evidence
        )

    assert result.error is None
    encoded = json.dumps(seen[0], sort_keys=True)
    state = cast(dict[str, Any], seen[0]["state"])
    record = cast(dict[str, Any], state["record"])
    assert len(encoded.encode()) <= 131_072
    assert len(record["title"]) == 512
    assert len(record["readme"]) == 8_192
    assert len(record["source_labels"]) == 32
    assert record["source_labels"] == sorted(
        record["source_labels"], key=lambda value: (value["name"], value["value"])
    )
    assert record["declared_tools"] == sorted(record["declared_tools"])
    assert record["runtime_shape"] == sorted(
        record["runtime_shape"], key=lambda value: (value["name"], value["value"])
    )
    assert taxonomy_evidence_digest(evidence) == taxonomy_evidence_digest(
        _evidence(
            task_id="another-id",
            benchmark_id="another-benchmark",
            title="t" * 10_000,
            readme="r" * 30_000,
            source_labels=tuple(
                (f"label-{index:03}", "v" * 1_000) for index in reversed(range(80))
            ),
            declared_tools=tuple(f"tool-{index:03}" for index in reversed(range(80))),
            runtime_shape=tuple(
                (f"runtime-{index:03}", "v" * 1_000) for index in reversed(range(80))
            ),
        )
    )


@pytest.mark.asyncio
async def test_incomplete_or_out_of_registry_outputs_fail_schema() -> None:
    responses: list[dict[str, object]] = [
        {"answers": {"primary_domain": {"choice": "unknown"}}},
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                **_structured_output(),
                                "domain": {
                                    "primary_key": "unknown",
                                    "primary_confidence": 0.99,
                                    "scores": {},
                                },
                            }
                        )
                    }
                }
            ]
        },
    ]
    classifiers = (
        OpenRouterJevTaxonomyClassifier,
        OpenRouterStructuredTaxonomyClassifier,
    )
    for classifier_type, payload in zip(classifiers, responses, strict=True):
        async with _client(_json_response(payload)) as http:
            result = await classifier_type(http, api_key=API_KEY).classify(_evidence())
        assert result.error is ClassificationError.SCHEMA


IN_FLIGHT = {
    "error": {"code": 402, "metadata": {"reason": "in_flight_budget_exhausted"}}
}


class _Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _jev(http: httpx.AsyncClient, sleeps: _Sleeps, **kwargs: Any):
    return OpenRouterJevTaxonomyClassifier(
        http,
        api_key=API_KEY,
        sleep=sleeps,
        jitter=lambda: 1.0,
        max_attempts=TAXONOMY_REQUEST_ATTEMPTS,
        **kwargs,
    )


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=_jev_payload(json.loads(request.content)))


@pytest.mark.asyncio
async def test_default_classifier_makes_one_attempt_so_callers_count_every_call() -> (
    None
):
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return _ok(request)

    sleeps = _Sleeps()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await OpenRouterJevTaxonomyClassifier(
            http, api_key=API_KEY, sleep=sleeps
        ).classify(_evidence())

    assert result.error is ClassificationError.TRANSPORT
    assert calls == 1
    assert sleeps.delays == []


@pytest.mark.asyncio
async def test_in_flight_budget_402_is_retried_with_backoff_until_success() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json=IN_FLIGHT) if calls <= 2 else _ok(request)

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await _jev(http, sleeps).classify(_evidence())

    assert result.error is None
    assert calls == 3
    assert sleeps.delays == [1.0, 2.0]


@pytest.mark.asyncio
async def test_in_flight_budget_402_that_never_clears_is_a_rate_limit() -> None:
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json=IN_FLIGHT)

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await _jev(http, sleeps).classify(_evidence())

    assert result.error is ClassificationError.RATE_LIMIT
    assert calls == 4
    assert len(sleeps.delays) == 3


# Bodies captured from OpenRouter on 2026-09-29 with the account's credit nearly spent.
REAL_LOW_BALANCE = {
    "error": {
        "message": (
            "This request would exceed your available credits given your current "
            "in-flight requests. Retry after in-flight requests settle, or add credits."
        ),
        "code": 402,
        "metadata": {
            "reason": "in_flight_budget_exhausted",
            "limit_source": "openrouter_in_flight_budget",
            "headers": {"Retry-After": "120"},
            "provider_name": None,
        },
    }
}
REAL_INSUFFICIENT = {
    "error": {
        "message": (
            "This request requires more credits, or fewer max_tokens. You requested "
            "up to 128000 tokens, but can only afford 67523."
        ),
        "code": 402,
        "metadata": {"limit_source": "openrouter_credits", "provider_name": None},
    }
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "classifier_type",
    [OpenRouterJevTaxonomyClassifier, OpenRouterStructuredTaxonomyClassifier],
)
@pytest.mark.parametrize("body", [REAL_LOW_BALANCE, REAL_INSUFFICIENT])
async def test_a_402_with_none_of_our_requests_in_flight_is_exhausted_credit(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
    body: dict[str, object],
) -> None:
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json=body, headers={"Retry-After": "120"})

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await classifier_type(
            http,
            api_key=API_KEY,
            limiter=InFlightLimiter(4),
            sleep=sleeps,
            max_attempts=TAXONOMY_REQUEST_ATTEMPTS,
        ).classify(_evidence())

    assert result.error is ClassificationError.PERMANENT
    assert result.credits_exhausted
    assert calls == 1
    assert sleeps.delays == []


@pytest.mark.asyncio
async def test_a_402_while_our_other_request_is_in_flight_is_still_a_rate_limit() -> (
    None
):
    settled = asyncio.Event()
    started = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if not started.is_set():
            started.set()
            await settled.wait()
            return _ok(request)
        settled.set()
        return httpx.Response(
            402, json=REAL_LOW_BALANCE, headers={"Retry-After": "120"}
        )

    limiter = InFlightLimiter(4)
    async with _client(respond) as http:
        holder = asyncio.create_task(
            _jev(http, _Sleeps(), limiter=limiter).classify(_evidence())
        )
        await started.wait()
        rejected = await _jev(http, _Sleeps(), limiter=limiter).classify(_evidence())
        await holder

    assert rejected.error is ClassificationError.RATE_LIMIT
    assert rejected.retry_after_seconds == 120
    assert rejected.in_flight_budget
    assert not rejected.credits_exhausted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "classifier_type",
    [OpenRouterJevTaxonomyClassifier, OpenRouterStructuredTaxonomyClassifier],
)
@pytest.mark.parametrize("body", [{"error": {"message": "Insufficient credits"}}, None])
async def test_other_402_is_permanent_credits_exhausted_without_retry(
    classifier_type: type[
        OpenRouterJevTaxonomyClassifier | OpenRouterStructuredTaxonomyClassifier
    ],
    body: dict[str, object] | None,
) -> None:
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json=body) if body else httpx.Response(402)

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await classifier_type(http, api_key=API_KEY, sleep=sleeps).classify(
            _evidence()
        )

    assert result.error is ClassificationError.PERMANENT
    assert result.credits_exhausted
    assert calls == 1
    assert sleeps.delays == []


@pytest.mark.asyncio
async def test_429_retry_after_is_honoured_between_attempts() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return _ok(request)

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await _jev(http, sleeps).classify(_evidence())

    assert result.error is None
    assert sleeps.delays == [7.0]


@pytest.mark.asyncio
async def test_timeout_then_success_is_retried() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return _ok(request)

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await _jev(http, sleeps).classify(_evidence())

    assert result.error is None
    assert calls == 2
    assert len(sleeps.delays) == 1


@pytest.mark.asyncio
async def test_server_errors_exhaust_attempts_as_transport() -> None:
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    sleeps = _Sleeps()
    async with _client(respond) as http:
        result = await _jev(http, sleeps).classify(_evidence())

    assert result.error is ClassificationError.TRANSPORT
    assert calls == 4


@pytest.mark.asyncio
async def test_shared_limiter_bounds_in_flight_requests() -> None:
    active = 0
    peak = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return _ok(request)

    limiter = asyncio.Semaphore(2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        jev = OpenRouterJevTaxonomyClassifier(http, api_key=API_KEY, limiter=limiter)
        results = await asyncio.gather(*(jev.classify(_evidence()) for _ in range(10)))

    assert all(result.error is None for result in results)
    assert peak == 2


@pytest.mark.asyncio
async def test_huge_integer_probability_is_normalized_to_schema_failure() -> None:
    output = _structured_output()
    domain = output["domain"]
    assert isinstance(domain, dict)
    domain["primary_confidence"] = 10**400
    payload = {"choices": [{"message": {"content": json.dumps(output)}}]}

    async with _client(_json_response(payload)) as http:
        result = await OpenRouterStructuredTaxonomyClassifier(
            http, api_key=API_KEY
        ).classify(_evidence())

    assert result.error is ClassificationError.SCHEMA
