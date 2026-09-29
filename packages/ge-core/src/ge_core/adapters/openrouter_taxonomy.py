"""OpenRouter adapters for closed benchmark taxonomy classification."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import random
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from types import TracebackType

import httpx

from ge_core.task_taxonomy import (
    OPENROUTER_FALLBACK_MODEL,
    OPENROUTER_JEV_MODEL,
    TAXONOMY_REGISTRY,
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    ClassifierUsage,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
    TaxonomyEvidence,
    TaxonomyRegistry,
)
from ge_core.taxonomy_evidence import taxonomy_classifier_record

_DEFAULT_BASE_URL = "https://openrouter.ai"
_JEV_PATH = "/api/alpha/decisions"
_CHAT_PATH = "/api/v1/chat/completions"
_HTTP_TIMEOUT_SECONDS = 15.0
_DEADLINE_SECONDS = 30.0
_MAX_REQUEST_BODY = 131_072
_MAX_RESPONSE_BODY = 1_048_576
_MAX_ERROR_BODY = 8_192
#: Attempts for a caller that opts into retries; the default single attempt keeps
#: one classify() call equal to one provider call for cost accounting.
TAXONOMY_REQUEST_ATTEMPTS = 4
_BACKOFF_BASE_SECONDS = 1.0
_MAX_RETRY_DELAY_SECONDS = 30.0
_IN_FLIGHT_BUDGET_REASON = b"in_flight_budget_exhausted"


class _SchemaFailure(Exception):
    pass


class _RequestSchemaFailure(_SchemaFailure):
    pass


class InFlightLimiter(asyncio.Semaphore):
    """A semaphore that counts the requests holding a slot."""

    def __init__(self, value: int) -> None:
        super().__init__(value)
        self.active = 0

    async def __aenter__(self) -> None:
        await super().__aenter__()
        self.active += 1

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.active -= 1
        await super().__aexit__(exc_type, exc, traceback)


class _ProviderStatus(Exception):
    def __init__(
        self,
        status_code: int,
        retry_after: float | None,
        in_flight: bool,
        alone: bool = False,
    ) -> None:
        super().__init__(status_code)
        self.status_code = status_code
        self.retry_after = retry_after
        self.in_flight = in_flight
        self.alone = alone


def _build_state(evidence: TaxonomyEvidence) -> dict[str, object]:
    return {
        "description": "A benchmark task to classify.",
        "record": taxonomy_classifier_record(evidence),
    }


def _probability(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise _SchemaFailure
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise _SchemaFailure
    return result


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _SchemaFailure
    return value


def _primary_axes(registry: TaxonomyRegistry) -> tuple[TaxonomyAxis, ...]:
    return tuple(
        axis for axis in registry.axes if registry.policy_for(axis).requires_primary
    )


def _exact_keys(value: Mapping[str, object], expected: set[str]) -> None:
    if set(value) != expected:
        raise _SchemaFailure


def _json_object(body: bytes) -> Mapping[str, object]:
    if len(body) > _MAX_RESPONSE_BODY:
        raise _SchemaFailure
    try:
        value = json.loads(body, parse_float=Decimal)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _SchemaFailure from exc
    return _mapping(value)


def _optional_identifier(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _SchemaFailure
    return value


def _token_count(usage: Mapping[str, object], name: str) -> int | None:
    value = usage.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _SchemaFailure
    return value


def _cost_usd(usage: Mapping[str, object]) -> Decimal | None:
    value = usage.get("cost")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise _SchemaFailure
    result = Decimal(value)
    if not result.is_finite() or result < 0:
        raise _SchemaFailure
    return result


def _usage_metadata(
    payload: Mapping[str, object],
    *,
    input_name: str,
    output_name: str,
) -> ClassifierUsage | None:
    raw_usage = payload.get("usage")
    model = _optional_identifier(payload.get("model"))
    request_id = _optional_identifier(payload.get("id"))
    if raw_usage is None:
        if model is None and request_id is None:
            return None
        return ClassifierUsage(model=model, request_id=request_id)
    usage = _mapping(raw_usage)
    return ClassifierUsage(
        input_tokens=_token_count(usage, input_name),
        output_tokens=_token_count(usage, output_name),
        cost_usd=_cost_usd(usage),
        model=model,
        request_id=request_id,
    )


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        delay = (deadline - datetime.now(UTC)).total_seconds()
    if not math.isfinite(delay):
        return None
    return max(0.0, delay)


async def _provider_status(response: httpx.Response) -> _ProviderStatus:
    detail = bytearray()
    async for chunk in response.aiter_bytes():
        detail += chunk[: _MAX_ERROR_BODY - len(detail)]
        if len(detail) >= _MAX_ERROR_BODY:
            break
    return _ProviderStatus(
        response.status_code,
        _retry_after_seconds(response),
        _IN_FLIGHT_BUDGET_REASON in detail,
    )


class _OpenRouterTaxonomyClassifier:
    _path: str
    _input_tokens_name: str
    _output_tokens_name: str

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_key: str,
        base_url: str = _DEFAULT_BASE_URL,
        model: str,
        registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
        limiter: asyncio.Semaphore | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        max_attempts: int = 1,
    ) -> None:
        self._http = http
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._registry = registry
        self._limiter = limiter
        self._sleep = sleep
        self._jitter = jitter
        self._max_attempts = max_attempts

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    async def _request(self, body: dict[str, object]) -> Mapping[str, object]:
        encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        if len(encoded) > _MAX_REQUEST_BODY:
            raise _RequestSchemaFailure
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        async with self._slot():
            alone = self._others() == 0
            async with (
                asyncio.timeout(_DEADLINE_SECONDS),
                self._http.stream(
                    "POST",
                    f"{self._base_url}{self._path}",
                    headers=headers,
                    content=encoded,
                    timeout=_HTTP_TIMEOUT_SECONDS,
                ) as response,
            ):
                if not response.is_success:
                    status = await _provider_status(response)
                    # Nothing of ours was in flight to settle, so an in-flight 402
                    # is OpenRouter's spelling of a balance too low for the request.
                    status.alone = alone and self._others() == 0
                    raise status
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_RESPONSE_BODY:
                        raise _SchemaFailure
                    chunks.append(chunk)
        return _json_object(b"".join(chunks))

    def _slot(self) -> contextlib.AbstractAsyncContextManager[object]:
        return self._limiter or contextlib.nullcontext()

    def _others(self) -> int | None:
        active = getattr(self._limiter, "active", None)
        return None if active is None else active - 1

    async def classify(self, request: TaxonomyEvidence) -> ClassifierResponse:
        try:
            body = self._body(request)
        except _SchemaFailure:
            return ClassifierResponse(
                error=ClassificationError.SCHEMA,
                usage=ClassifierUsage(cost_usd=Decimal(0), model=self._model),
            )
        for attempt in range(self._max_attempts):
            response = await self._classify_once(body)
            if response.error not in (
                ClassificationError.TRANSPORT,
                ClassificationError.RATE_LIMIT,
            ):
                return response
            if attempt == self._max_attempts - 1:
                return response
            delay = _BACKOFF_BASE_SECONDS * 2**attempt * (0.5 + self._jitter() / 2)
            if response.retry_after_seconds is not None:
                if response.retry_after_seconds > _MAX_RETRY_DELAY_SECONDS:
                    return response
                delay = max(delay, response.retry_after_seconds)
            await self._sleep(min(delay, _MAX_RETRY_DELAY_SECONDS))
        raise AssertionError("unreachable")

    async def _classify_once(self, body: dict[str, object]) -> ClassifierResponse:
        usage: ClassifierUsage | None = None
        try:
            payload = await self._request(body)
            usage = _usage_metadata(
                payload,
                input_name=self._input_tokens_name,
                output_name=self._output_tokens_name,
            )
            return ClassifierResponse(
                decisions=self._parse(payload),
                usage=usage,
            )
        except _RequestSchemaFailure:
            return ClassifierResponse(
                error=ClassificationError.SCHEMA,
                usage=ClassifierUsage(cost_usd=Decimal(0), model=self._model),
            )
        except _SchemaFailure:
            return ClassifierResponse(
                error=ClassificationError.SCHEMA,
                usage=usage,
            )
        except _ProviderStatus as exc:
            status_code = exc.status_code
            if status_code == 429 or (
                status_code == 402 and exc.in_flight and not exc.alone
            ):
                return ClassifierResponse(
                    error=ClassificationError.RATE_LIMIT,
                    retry_after_seconds=exc.retry_after,
                    in_flight_budget=status_code == 402,
                )
            if status_code == 402:
                return ClassifierResponse(
                    error=ClassificationError.PERMANENT,
                    usage=ClassifierUsage(cost_usd=Decimal(0), model=self._model),
                    credits_exhausted=True,
                )
            if status_code in (401, 403):
                return ClassifierResponse(
                    error=ClassificationError.PERMANENT,
                    usage=ClassifierUsage(cost_usd=Decimal(0), model=self._model),
                )
            if 400 <= status_code < 500 and status_code != 408:
                return ClassifierResponse(
                    error=ClassificationError.SCHEMA,
                    usage=ClassifierUsage(cost_usd=Decimal(0), model=self._model),
                )
            return ClassifierResponse(error=ClassificationError.TRANSPORT)
        except (TimeoutError, httpx.HTTPError):
            return ClassifierResponse(error=ClassificationError.TRANSPORT)

    def _body(self, evidence: TaxonomyEvidence) -> dict[str, object]:
        raise NotImplementedError

    def _parse(self, payload: Mapping[str, object]) -> tuple[AxisDecision, ...]:
        raise NotImplementedError


class OpenRouterJevTaxonomyClassifier(_OpenRouterTaxonomyClassifier):
    """Classify through OpenRouter's typed Jev decisions endpoint."""

    _path = _JEV_PATH
    _input_tokens_name = "input_tokens"
    _output_tokens_name = "output_tokens"

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_key: str,
        base_url: str = _DEFAULT_BASE_URL,
        model: str = OPENROUTER_JEV_MODEL,
        registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
        limiter: asyncio.Semaphore | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        max_attempts: int = 1,
    ) -> None:
        super().__init__(
            http,
            api_key=api_key,
            base_url=base_url,
            model=model,
            registry=registry,
            limiter=limiter,
            sleep=sleep,
            jitter=jitter,
            max_attempts=max_attempts,
        )

    def _body(self, evidence: TaxonomyEvidence) -> dict[str, object]:
        questions: dict[str, object] = {}
        for axis in _primary_axes(self._registry):
            questions[f"primary_{axis.value}"] = {
                "type": "choice",
                "instructions": (
                    f"Choose the single primary {axis.value} that best describes "
                    "the benchmark task."
                ),
                "criteria": {
                    term.key: term.definition for term in self._registry.terms_for(axis)
                },
            }
        for term in self._registry.terms:
            questions[f"{term.axis.value}__{term.key}"] = {
                "type": "noul",
                "instructions": (
                    f"Is {term.label} materially required to describe this task?"
                ),
                "criteria": {
                    "true": term.definition,
                    "false": (
                        "This label is not materially required to describe the task."
                    ),
                },
            }
        return {
            "model": self._model,
            "state": _build_state(evidence),
            "questions": questions,
        }

    def _parse_choice(self, answer: object, axis: TaxonomyAxis) -> PrimaryChoice:
        value = _mapping(answer)
        if value.get("type") != "choice":
            raise _SchemaFailure
        choice = value.get("choice")
        if not isinstance(choice, str) or self._registry.term(axis, choice) is None:
            raise _SchemaFailure
        probabilities = _mapping(value.get("probabilities"))
        expected = {term.key for term in self._registry.terms_for(axis)}
        _exact_keys(probabilities, expected)
        confidence = _probability(probabilities.get(choice))
        return PrimaryChoice(choice, confidence)

    def _parse_noul(self, answer: object) -> float:
        value = _mapping(answer)
        if value.get("type") != "noul":
            raise _SchemaFailure
        if "probabilities" in value:
            probabilities = _mapping(value["probabilities"])
            _exact_keys(probabilities, {"false", "true"})
            _probability(probabilities["false"])
            return _probability(probabilities["true"])
        return _probability(value.get("noul"))

    def _parse(self, payload: Mapping[str, object]) -> tuple[AxisDecision, ...]:
        answers = _mapping(payload.get("answers"))
        expected = {
            *(f"primary_{axis.value}" for axis in _primary_axes(self._registry)),
            *(f"{term.axis.value}__{term.key}" for term in self._registry.terms),
        }
        _exact_keys(answers, expected)
        primaries = {
            axis: self._parse_choice(answers[f"primary_{axis.value}"], axis)
            for axis in _primary_axes(self._registry)
        }
        decisions: list[AxisDecision] = []
        for axis in self._registry.axes:
            primary = primaries.get(axis)
            scores = tuple(
                SecondaryScore(
                    term.key,
                    self._parse_noul(answers[f"{axis.value}__{term.key}"]),
                )
                for term in self._registry.terms_for(axis)
                if primary is None or term.key != primary.key
            )
            decisions.append(AxisDecision(axis, primary=primary, secondary=scores))
        return tuple(decisions)


def _scores_schema(registry: TaxonomyRegistry, axis: TaxonomyAxis) -> dict[str, object]:
    keys = [term.key for term in registry.terms_for(axis)]
    return {
        "type": "object",
        "properties": {
            key: {"type": "number", "minimum": 0, "maximum": 1} for key in keys
        },
        "required": keys,
        "additionalProperties": False,
    }


def _fallback_schema(registry: TaxonomyRegistry) -> dict[str, object]:
    properties: dict[str, object] = {}
    for axis in registry.axes:
        axis_properties: dict[str, object] = {"scores": _scores_schema(registry, axis)}
        required = ["scores"]
        if registry.policy_for(axis).requires_primary:
            axis_properties.update(
                primary_key={
                    "type": "string",
                    "enum": [term.key for term in registry.terms_for(axis)],
                },
                primary_confidence={"type": "number", "minimum": 0, "maximum": 1},
            )
            required.extend(("primary_key", "primary_confidence"))
        properties[axis.value] = {
            "type": "object",
            "properties": axis_properties,
            "required": required,
            "additionalProperties": False,
        }
    return {
        "type": "object",
        "properties": properties,
        "required": [axis.value for axis in registry.axes],
        "additionalProperties": False,
    }


class OpenRouterStructuredTaxonomyClassifier(_OpenRouterTaxonomyClassifier):
    """Classify with a chat model constrained to the closed registry schema."""

    _path = _CHAT_PATH
    _input_tokens_name = "prompt_tokens"
    _output_tokens_name = "completion_tokens"

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_key: str,
        base_url: str = _DEFAULT_BASE_URL,
        model: str = OPENROUTER_FALLBACK_MODEL,
        registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
        limiter: asyncio.Semaphore | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        max_attempts: int = 1,
    ) -> None:
        super().__init__(
            http,
            api_key=api_key,
            base_url=base_url,
            model=model,
            registry=registry,
            limiter=limiter,
            sleep=sleep,
            jitter=jitter,
            max_attempts=max_attempts,
        )

    def _body(self, evidence: TaxonomyEvidence) -> dict[str, object]:
        definitions = {
            axis.value: {
                term.key: term.definition for term in self._registry.terms_for(axis)
            }
            for axis in self._registry.axes
        }
        user_content = json.dumps(
            {"evidence": _build_state(evidence)["record"], "definitions": definitions},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        primary_axes = ", ".join(axis.value for axis in _primary_axes(self._registry))
        return {
            "model": self._model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Classify the benchmark task using only the supplied closed "
                        "taxonomy. Return every label's probability, plus one primary "
                        f"for each required axis: {primary_axes}."
                    ),
                },
                {"role": "user", "content": user_content},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "benchmark_taxonomy",
                    "strict": True,
                    "schema": _fallback_schema(self._registry),
                },
            },
            "temperature": 0,
            "max_tokens": 4_096,
            "usage": {"include": True},
        }

    def _parse_axis(
        self, output: Mapping[str, object], axis: TaxonomyAxis
    ) -> AxisDecision:
        value = _mapping(output.get(axis.value))
        required = {"scores"}
        policy = self._registry.policy_for(axis)
        if policy.requires_primary:
            required.update(("primary_key", "primary_confidence"))
        _exact_keys(value, required)
        scores = _mapping(value["scores"])
        expected = {term.key for term in self._registry.terms_for(axis)}
        _exact_keys(scores, expected)
        parsed_scores = {key: _probability(score) for key, score in scores.items()}
        primary: PrimaryChoice | None = None
        if policy.requires_primary:
            primary_key = value["primary_key"]
            if not isinstance(primary_key, str) or primary_key not in expected:
                raise _SchemaFailure
            primary = PrimaryChoice(
                primary_key, _probability(value["primary_confidence"])
            )
        secondary = tuple(
            SecondaryScore(term.key, parsed_scores[term.key])
            for term in self._registry.terms_for(axis)
            if primary is None or term.key != primary.key
        )
        return AxisDecision(axis, primary=primary, secondary=secondary)

    def _parse(self, payload: Mapping[str, object]) -> tuple[AxisDecision, ...]:
        choices = payload.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise _SchemaFailure
        message = _mapping(_mapping(choices[0]).get("message"))
        content = message.get("content")
        if not isinstance(content, str) or len(content.encode()) > _MAX_RESPONSE_BODY:
            raise _SchemaFailure
        try:
            output = _mapping(json.loads(content))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise _SchemaFailure from exc
        _exact_keys(output, {axis.value for axis in self._registry.axes})
        return tuple(self._parse_axis(output, axis) for axis in self._registry.axes)


__all__ = [
    "OpenRouterJevTaxonomyClassifier",
    "OpenRouterStructuredTaxonomyClassifier",
]
