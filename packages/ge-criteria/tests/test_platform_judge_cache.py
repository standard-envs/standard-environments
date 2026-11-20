"""What harbor-patches#105 changes for a judge graded through the platform verifier
(`ge-rewardkit`), which runs each reward alone."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ge_criteria import verifier

_PARTS = {"part1": ("r001", "r002"), "part2": ("r003", "r004")}


def _two_parts(tmp_path: Path, mode: str) -> tuple[Path, Path]:
    """Two rubric parts, each its own reward of two criteria, on one Claude judge over
    one workspace file; returns the tests and workspace folders."""
    workspace = tmp_path / "app"
    workspace.mkdir()
    (workspace / "answer.md").write_text("ANSWER-5d1c")
    judge = (
        f'[judge]\njudge = "anthropic/claude-haiku-4-5"\nmode = "{mode}"\n'
        'files = ["answer.md"]\n\n'
    )
    tests = tmp_path / "tests"
    for part, names in _PARTS.items():
        criteria = "".join(
            f'[[criterion]]\nname = "{n}"\ndescription = "{n}"\n\n' for n in names
        )
        (tests / part).mkdir(parents=True)
        (tests / part / "rubric.toml").write_text(judge + criteria)
    return tests, workspace


def _blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every content block of a request in order, a plain string read as one block."""
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m["content"]
        parts = [{"text": content}] if isinstance(content, str) else content
        out.extend({"role": m["role"], **b} for b in parts)
    return out


def _named(blocks: list[dict[str, Any]]) -> list[str]:
    """The criteria a request scores: the one name its closing block gives, or else
    every name in its rubric."""
    closing = re.findall(r"Score only criterion '([^']+)'", blocks[-1]["text"])
    return closing or re.findall(r"^- '([^']+)':", blocks[0]["text"], re.MULTILINE)


def _reply(kwargs: dict[str, Any], names: list[str]) -> SimpleNamespace:
    """Yes for r001, r002 and r003, no for r004, in the request's schema shape."""
    props = kwargs["response_format"]["json_schema"]["schema"]["properties"]
    verdict = {n: "yes" if n in (*_PARTS["part1"], "r003") else "no" for n in names}
    if "scores" in props:
        reply: Any = {
            "scores": [
                {"criterion": n, "score": v, "reasoning": n} for n, v in verdict.items()
            ]
        }
    elif "score" in props:
        ((name, score),) = verdict.items()
        reply = {"score": score, "reasoning": name}
    else:
        reply = {n: {"score": verdict[n], "reasoning": n} for n in props}
    message = SimpleNamespace(content=json.dumps(reply))
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _grade(
    tests: Path, workspace: Path, tmp_path: Path
) -> tuple[dict[str, float], list[list[dict[str, Any]]], list[tuple[str, str]]]:
    """Grade through `ge_criteria.verifier.run` against a fake judge model, returning
    the scores, each request's blocks, and each request's start and end by criterion."""
    requests: list[list[dict[str, Any]]] = []
    events: list[tuple[str, str]] = []

    async def acompletion(**kwargs: Any) -> SimpleNamespace:
        """Record the request, yield so concurrent requests can start, answer it."""
        blocks = _blocks(kwargs["messages"])
        names = _named(blocks)
        requests.append(blocks)
        events.append(("start", names[0]))
        await asyncio.sleep(0)
        events.append(("end", names[0]))
        return _reply(kwargs, names)

    with patch(
        "rewardkit.judges.litellm.acompletion", AsyncMock(side_effect=acompletion)
    ):
        scores = verifier.run(tests, workspace=workspace, output=tmp_path / "r.json")
    return scores, requests, events


def test_the_platform_verifier_sends_each_batched_part_its_own_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ge-rewardkit` runs each reward alone, so two parts on one judge stay two
    requests. Only RewardKit's own runner groups them (harbor-patches#105)."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    scores, requests, _ = _grade(*_two_parts(tmp_path, "batched"), tmp_path)

    assert sorted(_named(r) for r in requests) == [["r001", "r002"], ["r003", "r004"]]
    assert scores == {"part1": 1.0, "part2": 0.5}


def test_the_platform_verifier_sends_a_parts_individual_criteria_one_cached_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each part's individual requests send the same bytes, evidence included, up to the
    last cache marker, and the part's first request ends before the rest start."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    scores, requests, events = _grade(*_two_parts(tmp_path, "individual"), tmp_path)

    assert len(requests) == 4
    for lead, *rest in _PARTS.values():
        mine = [r for r in requests if _named(r)[0] in (lead, *rest)]
        prefixes = set()
        for r in mine:
            marks = [b["cache_control"] for b in r if "cache_control" in b]
            assert marks == [{"type": "ephemeral"}] * 2
            last = max((i for i, b in enumerate(r) if "cache_control" in b), default=-1)
            prefix = r[: last + 1]
            rubric = re.findall(r"^- '([^']+)':", prefix[0]["text"], re.MULTILINE)
            assert sorted(rubric) == [lead, *rest]
            prefixes.add(json.dumps(prefix, sort_keys=True))
        assert len(prefixes) == 1
        assert "ANSWER-5d1c" in prefixes.pop()
        lead_end = events.index(("end", lead))
        assert all(lead_end < events.index(("start", n)) for n in rest)
    assert scores == {"part1": 1.0, "part2": 0.5}
