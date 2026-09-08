"""A single native OSWorld prediction/action boundary, not a Harbor agent.
The task owns the prepared desktop and reset agent; see osworld_README.md.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

UPSTREAM_REVISION = "bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d"


@dataclass(frozen=True)
class PredictionResult:
    response: Any
    observation: dict[str, Any]
    done: bool
    actions_executed: int
    needs_user_response: bool


def predict_and_step(
    agent: Any,
    desktop: Any,
    instruction: str,
    observation: dict[str, Any],
    *,
    sleep_after_execution: float,
    record_action: Callable[..., None],
) -> PredictionResult:
    """Execute a native prediction's action batch, recording every outcome.

    The caller supplies upstream's configured post-action delay. WAIT, DONE,
    FAIL and structured actions pass through unchanged to DesktopEnv.step,
    which owns their semantics and timing. No actions means the native user
    simulation branch is required; it does not mean successful termination.
    """
    response, actions = agent.predict(instruction, observation)
    done = False
    executed = 0
    for action in actions or ():
        observation, reward, done, info = desktop.step(action, sleep_after_execution)
        executed += 1
        record_action(
            action=action,
            response=response,
            observation=observation,
            reward=reward,
            done=done,
            info=info,
        )
        if done:
            break
    return PredictionResult(response, observation, done, executed, not actions)
