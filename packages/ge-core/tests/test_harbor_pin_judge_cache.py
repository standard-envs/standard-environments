"""Pin for harbor-patches#105 through RewardKit's own runner, which GE's platform
verifier never calls; ge-criteria's `test_platform_judge_cache.py` pins the verifier."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

# Module scope: litellm takes ~2 s to import, so it loads at collection, not in a test.
# rewardkit names stay in each test, so a bad pin fails that test, not collection.
import litellm  # noqa: F401
import pytest


def _two_parts(
    tmp_path: Path, mode: str, guard: str = "off", own_files: bool = False
) -> Path:
    """Two rubric parts of two criteria each, each its own reward, on one Claude judge
    over one file, or with *own_files* each part's criteria over a file of its own."""
    answer = tmp_path / "answer.md"
    answer.write_text("ANSWER-5d1c")
    judge = (
        f'[judge]\njudge = "anthropic/claude-haiku-4-5"\nmode = "{mode}"\n'
        f'guard = "{guard}"\nfiles = ["{answer}"]\n\n'
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    for part, names in {"part1": ("r001", "r002"), "part2": ("r003", "r004")}.items():
        own = tmp_path / f"{part}.md"
        own.write_text(f"ANSWER-{part}")
        files = f'files = ["{own}"]\n' if own_files else ""
        criteria = "".join(
            f'[[criterion]]\nname = "{n}"\ndescription = "{n}"\n{files}\n'
            for n in names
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
    """The fake judge's verdict: yes for r001, r002 and r003, no for r004."""
    return "yes" if name in {"r001", "r002", "r003"} else "no"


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
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(prompt_tokens=123, completion_tokens=45),
        _hidden_params={"response_cost": 0.125},
    )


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
    rubric = re.findall(r"^- '([^']+)':", requests[0][0]["text"], re.MULTILINE)
    assert sorted(rubric) == ["r001", "r002", "r003", "r004"]
    assert scores == {"part1": 1.0, "part2": 0.5}
    details = json.loads((tmp_path / "reward-details.json").read_text())
    usage = {
        "input_tokens": 123,
        "output_tokens": 45,
        "total_tokens": 168,
        "cost_usd": 0.125,
    }
    assert details["part1"]["usage"] == {
        **usage,
        "models": {"anthropic/claude-haiku-4-5": usage},
    }
    assert "usage" not in details["part2"]


@pytest.mark.parametrize(
    ("own_files", "rubrics"),
    [
        (False, {("r001", "r002", "r003", "r004")}),
        (True, {("r001", "r002"), ("r003", "r004")}),
    ],
    ids=["same-guard-files", "own-guard-files"],
)
def test_the_pin_groups_guarded_parts_only_when_their_guards_read_the_same_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own_files: bool,
    rubrics: set[tuple[str, ...]],
) -> None:
    """A guarded judge shows parts one shared rubric only when each part's guard reads
    the same files, so a file aimed at the judge in one part cannot zero another."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    tests = _two_parts(tmp_path, "individual", guard="flag", own_files=own_files)
    scores, requests = _run(tests, tmp_path)

    seen = {
        tuple(sorted(re.findall(r"^- '(r\d{3})':", r[0]["text"], re.MULTILINE)))
        for r in requests
    }
    assert seen == rubrics
    assert scores == {"part1": 1.0, "part2": 0.5}


def test_the_pin_sends_individual_criteria_one_cached_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Individual criteria on one Claude judge send the same bytes up to the last cache
    marker, and only the closing block names the criterion to score."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    scores, requests = _run(_two_parts(tmp_path, "individual"), tmp_path)

    prefixes = set()
    for r in requests:
        marks = [b["cache_control"] for b in r if "cache_control" in b]
        assert marks == [{"type": "ephemeral"}] * 2
        last = max(i for i, b in enumerate(r) if "cache_control" in b)
        prefix = r[: last + 1]
        rubric = re.findall(r"^- '([^']+)':", prefix[0]["text"], re.MULTILINE)
        assert sorted(rubric) == ["r001", "r002", "r003", "r004"]
        prefixes.add(json.dumps(prefix, sort_keys=True))
    assert len(requests) == 4
    assert len(prefixes) == 1
    assert "ANSWER-5d1c" in prefixes.pop()
    closings = [r[-1]["text"] for r in requests]
    named = [re.findall(r"Score only criterion '([^']+)'", c) for c in closings]
    assert sorted(n for (n,) in named) == ["r001", "r002", "r003", "r004"]
    assert scores == {"part1": 1.0, "part2": 0.5}
