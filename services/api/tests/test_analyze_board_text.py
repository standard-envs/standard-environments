"""The Analyze board REST read splices its parts' stored text, parsing only the parts
this viewer's read changes, so no large board is decoded on the event loop."""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import MARK, assemble, assemble_text, split

HIDDEN = 'acmé/say "hi"'
CASE = 'cas é "x"'
SEEN = "acme/open-task"


def _jsonb(value: Any) -> str:
    """`value` as Postgres renders a JSONB column as text: keys by length, then bytes,
    `", "` and `": "` separators, non-ASCII left as is."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
        inner = ", ".join(
            f"{json.dumps(k, ensure_ascii=False)}: {_jsonb(value[k])}" for k in keys
        )
        return "{" + inner + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_jsonb(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def _cell(config: str, task: str) -> dict[str, Any]:
    """One per-configuration-and-task cell row, as the board stores it."""
    return {
        "config": config,
        "task": task,
        "key": "reward",
        "mean": 0.5,
        "n": 3,
        "lo": 0.0,
        "hi": 1.0,
        "sd": 0.5,
    }


def _document() -> dict[str, Any]:
    """A board covering a visible task and a hidden one, with every section kind."""
    tasks = [SEEN, HIDDEN]
    return {
        "cells": [_cell(c, t) for c in ("c1", "c2") for t in tasks],
        "task_field": [
            {"task": t, "key": "reward", "q1": 0.25, "median": 0.5} for t in tasks
        ],
        "tool_names": [],
        "tasks": [
            {"task": SEEN, "org": "acme", "name": "open-task", "case": None},
            {"task": HIDDEN, "org": "acmé", "name": 'say "hi"', "case": CASE},
        ],
        "configs": [{"config": "c1"}, {"config": "c2"}],
        "sectors": {
            "axes": [
                {
                    "terms": [
                        {"key": "thin", "tasks": 2, "task_keys": tasks},
                        {"key": "wide", "tasks": 5, "task_keys": [SEEN]},
                    ],
                    "cells": [
                        {"term": "thin", "mean": 0.1},
                        {"term": "wide", "mean": 0.2},
                    ],
                    "marks": [{"term": "thin"}],
                }
            ]
        },
        "stats": {"configs": {"c1": {"reward": 0.5}}},
    }


def _texts(document: dict[str, Any]) -> list[tuple[str, str]]:
    """The document's parts as `read_texts` returns them."""
    return [(p.part, _jsonb(p.content)) for p in split(document)]


def _status(board: Any, judge: Any) -> dict[str, Any]:
    """The status `_status` returns for a checked board."""
    return {
        "board_id": str(board.board_id),
        "judge_board_id": str(judge.board_id),
        "computed_at": "2026-12-09T14:00:00+00:00",
        "scores_updating": False,
        "scores_stale": False,
        "run_in_progress": False,
        "building": False,
        "regrades": {"c1": 2},
        "judging": {"judge": 1},
        "invented_claims": {"total": {"assessed": 3}},
    }


def _loads(body: str) -> Any:
    """`body` parsed, failing on a key an object repeats, as a strict parser does."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        """One object's members, each key once."""
        keys = [k for k, _ in pairs]
        assert len(keys) == len(set(keys)), f"repeated key in {keys}"
        return dict(pairs)

    return json.loads(body, object_pairs_hook=unique)


async def _serve(
    monkeypatch: Any,
    names: dict[str, str],
    cases: dict[str, str],
    texts: list[tuple[str, str]] | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """`_served`'s body for a board (by default `_document`'s) and its judge pairing,
    with this viewer's hidden tasks, and the board's stored texts it served."""
    board, judge = (
        SimpleNamespace(board_id=uuid4(), trial_ids=[uuid4()]),
        SimpleNamespace(board_id=uuid4(), trial_ids=[uuid4()]),
    )
    texts = texts or _texts(_document())
    paired = _texts({"cells": [_cell("j1", HIDDEN), _cell("j1", SEEN)]})

    async def status(*_: Any) -> dict[str, Any]:
        """The checked board's status."""
        return _status(board, judge)

    async def read_texts(_: Any, ids: list[Any]) -> dict[Any, list[tuple[str, str]]]:
        """Both boards' stored parts, read once."""
        assert ids == [board.board_id, judge.board_id]
        return {board.board_id: texts, judge.board_id: paired}

    async def hidden(*_: Any) -> tuple[dict[str, str], dict[str, str]]:
        """This viewer's hidden task and case aliases."""
        return names, cases

    monkeypatch.setattr(analyze_stats, "_status", status)
    monkeypatch.setattr(analyze_stats, "read_texts", read_texts)
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", hidden)
    body = await analyze_stats._served(None, None, board, judge, None, False)
    return body.decode(), texts


def _strings(value: Any) -> set[str]:
    """Every string and key anywhere in a parsed document."""
    if isinstance(value, dict):
        return set(value) | {s for v in value.values() for s in _strings(v)}
    if isinstance(value, list):
        return {s for v in value for s in _strings(v)}
    return {value} if isinstance(value, str) else set()


def _as_is(_: Any, text: str) -> str:
    """The `assemble_text` edit that keeps a part's text."""
    return text


def test_spliced_text_is_the_assembled_document() -> None:
    """The splice reads as `assemble`'s document with no key repeated, with or without
    a board-wide part, and leaves a stale mark out as `assemble` does."""
    texts = [*_texts(_document()), (MARK, '{"why": "data"}')]
    parsed = [(name, json.loads(text)) for name, text in texts]
    assert _loads(assemble_text(texts, _as_is, dict)) == assemble(parsed)
    no_rest = [p for p in texts if p[0].startswith('["cells"')]
    assert _loads(assemble_text(no_rest, _as_is, dict)) == assemble(
        [(n, json.loads(t)) for n, t in no_rest]
    )


async def test_a_viewer_with_no_hidden_task_gets_the_stored_text(
    monkeypatch: Any,
) -> None:
    """With nothing hidden, a cells part goes out as stored, unparsed, and the document
    carries this viewer's regrade counts and invented-claim rate in its statistics."""
    body, texts = await _serve(monkeypatch, {}, {})
    cell = next(text for name, text in texts if name.startswith('["cells"'))
    assert cell[1:-1] in body
    served = _loads(body)
    expected = assemble([(name, json.loads(text)) for name, text in texts])
    expected["stats"].update(
        {
            "regrades": {"c1": 2},
            "judging": {"judge": 1},
            "invented_claims": {"total": {"assessed": 3}},
        }
    )
    assert served["board"] == expected
    assert {c["task"] for c in served["judge"]["cells"]} == {SEEN, HIDDEN}
    assert served["computed_at"] == "2026-12-09T14:00:00+00:00"
    assert not {"building", "regrades", "invented_claims"} & set(served)


async def test_a_hidden_key_with_non_ascii_and_a_quote_is_aliased_everywhere(
    monkeypatch: Any,
) -> None:
    """A hidden task's key and case, non-ASCII and quoted, are found in their stored
    text and aliased in every part of both documents; visible parts stay as stored."""
    names, cases = {HIDDEN: "hidden task 1"}, {CASE: "hidden case 1"}
    body, texts = await _serve(monkeypatch, names, cases)
    served = _loads(body)
    assert not {HIDDEN, CASE} & _strings(served)
    board = served["board"]
    assert {c["task"] for c in board["cells"]} == {SEEN, "hidden task 1"}
    assert {r["task"] for r in board["task_field"]} == {SEEN, "hidden task 1"}
    assert board["tasks"][1] == {
        "task": "hidden task 1",
        "org": None,
        "name": "hidden task 1",
        "case": "hidden case 1",
    }
    assert board["tasks"][0]["name"] == "open-task"
    axis = board["sectors"]["axes"][0]
    assert [c["term"] for c in axis["cells"]] == ["wide"] and axis["marks"] == []
    assert {c["task"] for c in served["judge"]["cells"]} == {SEEN, "hidden task 1"}
    seen = next(
        text for name, text in texts if name == json.dumps(["cells", "c1", SEEN])
    )
    assert seen[1:-1] in body


async def test_a_hidden_key_is_found_however_its_stored_text_writes_it(
    monkeypatch: Any,
) -> None:
    """A hidden key holding a tab and DEL is aliased like a plain one: in its own part,
    in other parts, and where its text uses escapes Python and Postgres never write."""
    plain, control = "acme/plain-hidden", "acme/tab\there\x7f"
    document = {
        "cells": [
            _cell("c1", plain),
            _cell("c1", control),
            {**_cell("c1", SEEN), "key": plain},
        ],
        "task_field": [],
        "tool_names": [{"config": "c1", "tool": plain}],
        "tasks": [],
    }
    texts = []
    for name, text in _texts(document):
        if name.startswith('["tool_names"'):
            text = text.replace("acme/plain", "acme\\u002fpl\\u0061in")
        texts.append((name, text.replace("\\t", "\\u0009")))
    assert '"acme\\u002fpl\\u0061in-hidden"' in "".join(t for _, t in texts)
    names = {plain: "hidden task 1", control: "hidden task 2"}
    board = _loads((await _serve(monkeypatch, names, {}, texts))[0])["board"]
    assert not {plain, control} & _strings(board)
    assert [c["task"] for c in board["cells"]] == [
        SEEN,
        "hidden task 1",
        "hidden task 2",
    ]
    assert board["cells"][0]["key"] == "hidden task 1"
    assert board["tool_names"] == [{"config": "c1", "tool": "hidden task 1"}]


async def test_a_longer_string_holding_a_hidden_key_is_left_as_is(
    monkeypatch: Any,
) -> None:
    """Only a string equal to a hidden key is aliased: one holding the key inside longer
    text keeps it, in the key's own part and in another task's."""
    plain, label = "acme/plain-hidden", "prefix acme/plain-hidden suffix"
    document = {
        "cells": [
            {**_cell("c1", plain), "key": label},
            {**_cell("c1", SEEN), "key": label},
        ],
        "task_field": [],
        "tool_names": [],
        "tasks": [],
    }
    names = {plain: "hidden task 1"}
    body = (await _serve(monkeypatch, names, {}, _texts(document)))[0]
    board = _loads(body)["board"]
    assert [(c["task"], c["key"]) for c in board["cells"]] == [
        (SEEN, label),
        ("hidden task 1", label),
    ]


async def test_a_benchmark_read_names_its_public_history_and_a_dataset_read_does_not(
    monkeypatch: Any,
) -> None:
    """A benchmark board read gives `_hidden_tasks` its benchmark, so an earlier version
    of a held task keeps its name and thin sector; a dataset board read gives none."""
    board, judge = (
        SimpleNamespace(board_id=uuid4(), trial_ids=[uuid4()]),
        SimpleNamespace(board_id=uuid4(), trial_ids=[uuid4()]),
    )
    benchmark = SimpleNamespace(benchmark_id=uuid4())
    texts = _texts(_document())

    async def checked(*_: Any) -> tuple[Any, ...]:
        """The board the read names, past its read rule."""
        return board, judge, None, False

    async def status(*_: Any) -> dict[str, Any]:
        """The checked board's status."""
        return _status(board, judge)

    async def read_texts(*_: Any) -> dict[Any, list[tuple[str, str]]]:
        """Both boards' stored parts."""
        return {board.board_id: texts, judge.board_id: texts}

    async def hidden(_s: Any, _p: Any, _ids: Any, held: Any = None) -> Any:
        """The earlier version is history only on its own benchmark's board."""
        named = held == benchmark.benchmark_id
        return ({}, {}) if named else ({HIDDEN: "hidden task 1"}, {})

    for name in ("_checked_benchmark_board", "_checked_dataset_board"):
        monkeypatch.setattr(analyze_stats, name, checked)
    monkeypatch.setattr(analyze_stats, "_status", status)
    monkeypatch.setattr(analyze_stats, "read_texts", read_texts)
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", hidden)
    monkeypatch.setattr(analyze_stats, "_public_document", AsyncMock(return_value=None))
    read = await analyze_stats.read_group_stats(None, None, benchmark, uuid4(), "")
    dataset = await analyze_stats.read_dataset_stats(None, None, uuid4(), uuid4(), "")
    named, aliased = _loads(read.decode()), _loads(dataset.decode())
    assert {c["task"] for c in named["board"]["cells"]} == {SEEN, HIDDEN}
    assert {c["task"] for c in named["judge"]["cells"]} == {SEEN, HIDDEN}
    assert [c["term"] for c in named["board"]["sectors"]["axes"][0]["cells"]] == [
        "thin",
        "wide",
    ]
    assert HIDDEN not in _strings(aliased)
