"""The HTTP shape every round-completion route shares: deadline, the chosen judge,
and how a refusal or outage is answered."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import HTTPException, status
from pydantic import ValidationError

from ge_api.performance import record_completion_outcome
from ge_api.schemas import (
    JobEnvSelectors,
    RoundAgentCredentialRead,
    RoundCompletionRead,
    RoundCompletionRefusalRead,
    RoundRegradeRead,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.regrade import RegradeEligibilityUnavailable
from ge_api.services.round_completion import (
    CampaignHoldsRound,
    JudgeOverride,
    JudgeRouteRefused,
    RoundCompletion,
    RoundCompletionRefused,
)

logger = logging.getLogger(__name__)

#: Round completion replays a round on the caller's credentials, so it keeps the 30 s
#: deadline it had before the leaderboard deadline was removed.
ROUND_COMPLETION_DEADLINE_SECONDS = 30.0


#: What `round_read` answers besides success, for each completion route's docs.
ROUND_COMPLETION_ERRORS: dict[int | str, dict[str, str]] = {
    409: {
        "description": "The round is complete, moved or refused (object for a judge"
        " refusal, or a campaign holding the round: {reason, campaign_id})"
    },
    503: {"description": "Planning hit its deadline or a bundle was unreadable; retry"},
}


class RoundReadRefusal(HTTPException):
    """A refusal mapped by round_read, distinct from other HTTP errors."""


def _deadline_exceeded() -> HTTPException:
    """The 503 that asks the caller to retry a read that ran out of time."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="round completion query exceeded its deadline",
        headers={"Retry-After": "1"},
    )


async def round_read[ResultT](
    read: Callable[[], Awaitable[ResultT]],
) -> ResultT:
    """Run `read` under the completion deadline, answering a refusal with 409 and a
    timeout or unreadable bundle with 503."""
    deadline = asyncio.timeout(ROUND_COMPLETION_DEADLINE_SECONDS)
    try:
        async with deadline:
            return await read()
    except CampaignHoldsRound as exc:
        # The panel links to the campaign that already fills this round.
        raise RoundReadRefusal(
            status_code=status.HTTP_409_CONFLICT,
            detail={"reason": str(exc), "campaign_id": str(exc.campaign_id)},
        ) from exc
    except JudgeRouteRefused as exc:
        # The page offers another judge for this one; any other refusal stays a string.
        raise RoundReadRefusal(
            status_code=status.HTTP_409_CONFLICT,
            detail={"reason": str(exc), "judge_replaceable": True},
        ) from exc
    except (RoundCompletionRefused, BenchmarkRevisionNotFound) as exc:
        raise RoundReadRefusal(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except TimeoutError as exc:
        raise _deadline_exceeded() from exc
    except RegradeEligibilityUnavailable as exc:
        # An unreadable task bundle is an outage to retry, never a rerun of the task.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers={"Retry-After": "5"},
        ) from exc
    except Exception as exc:
        # The deadline cancels a statement whose rollback can then fail, as in the
        # pool's ping, and that error arrives here in place of the timeout.
        # Review (a read's own error in the same instant answers 503) does not hold: a
        # deadline that fired cancels the read, and an earlier error leaves it unfired.
        if not deadline.expired():
            raise
        logger.warning(
            "round completion deadline hidden by an error type=%s", type(exc).__name__
        )
        raise _deadline_exceeded() from TimeoutError()


_OUTCOME_TYPES: tuple[tuple[type[BaseException], str], ...] = (
    (BenchmarkRevisionNotFound, "refused_revision"),
    (RegradeEligibilityUnavailable, "refused_unavailable"),
    (TimeoutError, "refused_deadline"),
)


def _typed_outcome(exc: BaseException | None) -> str | None:
    """The fixed outcome for a typed refusal or failure cause, if one matches."""
    for kind, label in _OUTCOME_TYPES:
        if exc is not None and isinstance(exc, kind):
            return label
    return None


def _refusal_outcome(exc: BaseException) -> str:
    """The fixed class label a completion preview logs for a refusal or error."""
    if isinstance(exc, RoundReadRefusal):
        if exc.__cause__ is None:
            return f"refused_http_{exc.status_code}"
        exc = exc.__cause__
    if isinstance(exc, RoundCompletionRefused):
        return f"refused_{exc.reason}"
    if isinstance(exc, HTTPException):
        return _typed_outcome(exc.__cause__) or f"refused_http_{exc.status_code}"
    return _typed_outcome(exc) or "error"


async def completion_preview(
    read: Callable[[], Awaitable[RoundCompletion]], *, include_refusal: bool
) -> RoundCompletionRead | RoundCompletionRefusalRead:
    """Return the normal plan or, when requested, a mapped refusal as a result."""
    outcome = "cancelled"
    try:
        result = completion_read(await round_read(read))
        outcome = "ready"
        return result
    except RoundReadRefusal as exc:
        outcome = _refusal_outcome(exc)
        if not include_refusal:
            raise
        return RoundCompletionRefusalRead(kind="refused", detail=exc.detail)
    except Exception as exc:
        outcome = _refusal_outcome(exc)
        raise
    finally:
        record_completion_outcome(outcome)


def completion_read(completion: RoundCompletion) -> RoundCompletionRead:
    """The route's answer for a planned completion."""
    return RoundCompletionRead(
        progress=completion.progress,
        requests=completion.requests,
        regrades=[
            RoundRegradeRead(task_id=item.task_id, trial_id=item.trial_id)
            for item in completion.regrades
        ],
        harness_versions=completion.harness_versions,
        harness_version=completion.harness_version,
        campaign_id=completion.campaign_id,
        agent_credentials=[
            RoundAgentCredentialRead(
                credential_id=choice.credential_id,
                label=choice.label,
                provider=choice.provider,
                kind=choice.kind,
            )
            for choice in completion.agent_credentials
        ],
    )


def judge_override(
    selectors: list[str] | None, credential_id: UUID | None
) -> JudgeOverride | None:
    """The completion's chosen judge, validated like a launch's `env`; None keeps
    the round's own judge."""
    if not selectors:
        if credential_id is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="judge_credential_id needs judge selectors",
            )
        return None
    env: dict[str, str] = {}
    for selector in selectors:
        name, separator, value = selector.partition("=")
        if not separator or not name or not value or name in env:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"judge selector {selector!r} is not one NAME=value",
            )
        env[name] = value
    try:
        validated = JobEnvSelectors.from_mapping(env).as_mapping()
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"not a reviewed judge: {exc.errors()[0]['msg']}",
        ) from exc
    return JudgeOverride(env=validated, credential_id=credential_id)
