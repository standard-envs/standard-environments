"""Turn a missing artifact into a score of zero rather than a grading error.

This is load-bearing for the validity gate, not a convenience.

Rewardkit wraps any exception a criterion raises into a ``RuntimeError`` that
fails the entire reward (``rewardkit/reward.py``). So a criterion that raises
when its file is absent does not score 0.0 -- it makes grading *error out*. The
``nop`` agent produces nothing by definition, which means SPEC 3.4's first gate
check ("nop scores 0.0") could never pass for any task using such a criterion.

The distinction this module draws is therefore:

- **Missing artifact** -> score 0.0. The agent did not do the work. That is a
  task failure and a legitimate, expected grading outcome. An artifact the
  agent may not use (a link, a path out of the workspace, a directory) scores
  the same.
- **Everything else** -> raise. An unknown operator, a bad cell reference, a
  malformed schema, a missing sheet: these are bugs in the rubric, and
  reporting them as a failing task would hide them behind a plausible-looking
  zero.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from ._sheets import MissingArtifact


def missing_artifact_fails(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a criterion so a missing input file scores 0.0 instead of raising.

    Applied *under* ``@criterion``. ``functools.wraps`` sets ``__wrapped__``,
    which ``inspect.signature`` follows, so the decorator is invisible to
    rewardkit's factory-argument binding.
    """

    @functools.wraps(fn)
    def wrapper(*args: object, **kwargs: object) -> Any:
        try:
            return fn(*args, **kwargs)
        except MissingArtifact:
            # False rather than 0.0: rewardkit coerces bool to 0.0 anyway, and
            # `raw: false` reads correctly in reward-details.json for both the
            # pass/fail and the partial-credit criteria.
            return False

    return wrapper
