"""Pin for harbor-patches#105 through RewardKit's own runner, which GE's platform
verifier never calls; ge-criteria's `test_platform_judge_cache.py` pins the verifier."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest


def _two_parts(tmp_path: Path, mode: str) -> Path:
    """Two rubric parts of two criteria each, each its own reward, on one Claude judge
    over one file."""
    answer = tmp_path / "answer.md"
    answer.write_text("ANSWER-5d1c")
    judge = (
        f'[judge]\njudge = "anthropic/claude-haiku-4-5"\nmode = "{mode}"\n'
        f'files = ["{answer}"]\n\n'
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    for part, names in {"part1": ("r001", "r002"), "part2": ("r003", "r004")}.items():
        criteria = "".join(
            f'[[criterion]]\nname = "{n}"\ndescription = "{n}"\n\n' for n in names
        )
        (tests / part).mkdir()
        (tests / part / "rubric.toml").write_text(judge + criteria)
    return tests


def _blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every content block of a request in order, a plain string read as one block."""
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m["content"]
        parts = [{"text": content}] if isinstance(content, str) else content
        out.extend({"role": m["role"], **b} for b in parts)
    return out


def _yes(name: str) -> str:
    """The fake judge's verdict: yes for part1's criteria, no for part2's."""
    return "yes" if name in {"r001", "r002"} else "no"


def _reply(kwargs: dict[str, Any]) -> SimpleNamespace:
    """A verdict for every criterion the request asks about, in its schema's shape."""
    props = kwargs["response_format"]["json_schema"]["schema"]["properties"]
    blocks = _blocks(kwargs["messages"])
    rubric = re.findall(r"^- '([^']+)':", blocks[0]["text"], re.MULTILINE)
    if "scores" in props:
        reply: dict[str, Any] = {
            "scores": [
                {"criterion": n, "score": _yes(n), "reasoning": n} for n in rubric
            ]
        }
    elif "score" in props:
        closing = re.findall(r"Score only criterion '([^']+)'", blocks[-1]["text"])
        (name,) = closing or rubric
        reply = {"score": _yes(name), "reasoning": name}
    else:
        reply = {n: {"score": _yes(n), "reasoning": n} for n in props}
    message = SimpleNamespace(content=json.dumps(reply))
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _run(tests: Path, tmp_path: Path) -> tuple[dict[str, float], list[list[dict]]]:
    """Grade *tests* with RewardKit's own runner against a fake judge model, returning
    the scores and each request's content blocks."""
    from rewardkit.runner import run

    requests: list[list[dict[str, Any]]] = []

    async def acompletion(**kwargs: Any) -> SimpleNamespace:
        """Record the request and answer it."""
        requests.append(_blocks(kwargs["messages"]))
        return _reply(kwargs)

    with patch(
        "rewardkit.judges.litellm.acompletion", AsyncMock(side_effect=acompletion)
    ):
        scores = run(tests, workspace=tmp_path, output=tmp_path / "reward.json")
    return scores, requests


def test_the_pin_grades_parts_that_share_a_judge_in_one_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rubric parts that send one judge the same files go out as one request, and each
    part keeps its own score (harbor-patches#105)."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    scores, requests = _run(_two_parts(tmp_path, "batched"), tmp_path)

    assert len(requests) == 1
    assert scores == {"part1": 1.0, "part2": 0.0}


def test_the_pin_sends_individual_criteria_one_cached_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Individual criteria on one Claude judge send the same bytes up to the last cache
    marker, and only the closing block names the criterion to score."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    scores, requests = _run(_two_parts(tmp_path, "individual"), tmp_path)

    prefixes = set()
    for r in requests:
        last = max(i for i, b in enumerate(r) if "cache_control" in b)
        prefixes.add(json.dumps(r[: last + 1], sort_keys=True))
    assert len(requests) == 4
    assert len(prefixes) == 1
    assert "ANSWER-5d1c" in prefixes.pop()
    closings = [r[-1]["text"] for r in requests]
    named = [re.findall(r"Score only criterion '([^']+)'", c) for c in closings]
    assert sorted(n for (n,) in named) == ["r001", "r002", "r003", "r004"]
    assert scores == {"part1": 1.0, "part2": 0.0}
