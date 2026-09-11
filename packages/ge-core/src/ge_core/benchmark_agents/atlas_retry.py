"""Atlas nested model-request retry policy, without request ownership.
See ``PORTS.md`` for source attribution and input-hardening differences.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from litellm.exceptions import Timeout as LiteLLMTimeout

_INNER_ATTEMPTS = 6
_OUTER_ATTEMPTS = 3
_RESET_PATTERN = re.compile(r"resets at:\s*(.+)")


def _status_code(error: Exception) -> int | None:
    direct = getattr(error, "status_code", None)
    if type(direct) is int:
        return direct
    response = getattr(error, "response", None)
    nested = getattr(response, "status_code", None)
    return nested if type(nested) is int else None


def _is_timeout(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, LiteLLMTimeout)):
        return True
    if getattr(error, "code", None) == "ECONNABORTED":
        return True
    return "timeout" in str(error).lower()


def _header(error: Exception, name: str) -> tuple[bool, Any]:
    response = getattr(error, "response", None)
    sources = (getattr(response, "headers", None), getattr(error, "headers", None))
    for headers in sources:
        if not isinstance(headers, Mapping):
            continue
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return True, value
    return False, None


def _nonnegative_finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _response_message(error: Exception) -> str:
    response = getattr(error, "response", None)
    data = getattr(response, "data", None)
    response_json = getattr(response, "json", None)
    if data is None and callable(response_json):
        try:
            data = response_json()
        except Exception:
            data = None
    if isinstance(data, dict):
        detail = data.get("error")
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            return detail["message"]
    return str(error)


def _reset_delay(error: Exception) -> float | None:
    match = _RESET_PATTERN.search(_response_message(error))
    if match is None:
        return None
    raw_date = match.group(1).strip()
    try:
        parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        reset_timestamp = parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    if not math.isfinite(reset_timestamp):
        return None
    return max(reset_timestamp - time.time(), 1.0)


def _fallback_delay(inner_attempt: int) -> float:
    return min(2**inner_attempt, 60) + random.uniform(0, 2)


def _inner_delay(error: Exception, inner_attempt: int) -> float:
    if _status_code(error) == 401:
        return 30
    has_retry_after, raw_retry_after = _header(error, "retry-after")
    if has_retry_after:
        retry_after = _nonnegative_finite_number(raw_retry_after)
        if retry_after is not None:
            return retry_after
        if isinstance(raw_retry_after, str):
            try:
                retry_at = parsedate_to_datetime(raw_retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                return max(retry_at.timestamp() - time.time(), 0.0)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return _fallback_delay(inner_attempt)
    reset_delay = _reset_delay(error)
    return reset_delay if reset_delay is not None else _fallback_delay(inner_attempt)


async def _inner_attempts[ResultT](call: Callable[[], Awaitable[ResultT]]) -> ResultT:
    for inner_attempt in range(_INNER_ATTEMPTS):
        try:
            return await call()
        except Exception as error:
            status = _status_code(error)
            if inner_attempt == _INNER_ATTEMPTS - 1 or status not in {401, 429}:
                raise
            await asyncio.sleep(_inner_delay(error, inner_attempt))
    raise AssertionError("unreachable")


def _outer_delay(error: Exception, outer_attempt: int) -> float:
    if _is_timeout(error):
        return 15
    if _status_code(error) == 429:
        return min(2**outer_attempt * 5, 30)
    return 10


def _outer_retryable(error: Exception) -> bool:
    return _is_timeout(error) or _status_code(error) in {500, 502, 503, 429}


async def atlas_completion[ResultT](
    call: Callable[[], Awaitable[ResultT]],
) -> ResultT:
    for outer_attempt in range(_OUTER_ATTEMPTS):
        try:
            return await _inner_attempts(call)
        except Exception as error:
            if outer_attempt == _OUTER_ATTEMPTS - 1 or not _outer_retryable(error):
                raise
            await asyncio.sleep(_outer_delay(error, outer_attempt))
    raise AssertionError("unreachable")
