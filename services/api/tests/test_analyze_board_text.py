"""The Analyze board REST read splices its parts' stored text, parsing only the parts
this viewer's read changes, so no large board is decoded on the event loop."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import (
    BOARD_PART,
    FIRST_VIEW,
    MARK,
    assemble,
    assemble_text,
    document_parts,
    split,
    store_parts,
)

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
        Mock(board_id=uuid4(), trial_ids=[uuid4()]),
        Mock(board_id=uuid4(), trial_ids=[uuid4()]),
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
    body = await analyze_stats._served(AsyncMock(), Mock(), board, judge, Mock(), False)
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
    benchmark = Mock(benchmark_id=uuid4())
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
    monkeypatch.setattr(
        analyze_stats, "_authorized_document", AsyncMock(return_value=None)
    )
    session, viewer = AsyncMock(), Mock()
    read = await analyze_stats.read_group_stats(session, viewer, benchmark, uuid4(), "")
    dataset = await analyze_stats.read_dataset_stats(
        session, viewer, uuid4(), uuid4(), ""
    )
    named, aliased = _loads(read.decode()), _loads(dataset.decode())
    assert {c["task"] for c in named["board"]["cells"]} == {SEEN, HIDDEN}
    assert {c["task"] for c in named["judge"]["cells"]} == {SEEN, HIDDEN}
    assert [c["term"] for c in named["board"]["sectors"]["axes"][0]["cells"]] == [
        "thin",
        "wide",
    ]
    assert HIDDEN not in _strings(aliased)


def _measured(config: str, task: str, key: str, mean: float, **row: Any) -> Any:
    """A cell of one measure, its range its mean unless *row* says otherwise."""
    cell = {"config": config, "task": task, "key": key, "mean": mean, "n": 1}
    return cell | {"lo": mean, "hi": mean, "sd": None} | row


def _measured_document() -> dict[str, Any]:
    """Two run groups over three tasks: c2 has no reward on t3 and no wall time."""
    return {
        "cells": [
            _measured("c1", "a/t1", "cost_usd", 2.0),
            _measured("c1", "a/t3", "cost_usd", 4.0),
            _measured("c2", "a/t2", "cost_usd", 8.0),
            _measured("c2", "a/t3", "cost_usd", 1.0),
            _measured("c1", "a/t1", "reward", 0.5, n=2, lo=0.25, hi=0.75),
            _measured("c1", "a/t2", "reward", 0.25),
            _measured("c1", "a/t3", "reward", 0.5, lo=None, hi=None),
            _measured("c2", "a/t1", "reward", 0.125, n=3, lo=None, hi=None),
            _measured("c2", "a/t2", "reward", 0.625),
            _measured("c1", "a/t2", "wall_seconds", 30.0),
        ],
        "task_field": [{"task": "a/t1", "key": "reward", "median": 0.5}],
        "tool_names": [{"config": "c1", "name": "bash", "calls": 3}],
        "tasks": [],
        "configs": [{"config": "c1"}, {"config": "c2"}],
    }


def _named(document: dict[str, Any]) -> dict[str, Any]:
    """The document's parts by name."""
    return {part.part: part for part in split(document)}


def test_every_cells_mean_and_n_is_in_its_groups_values_part() -> None:
    """A values part holds one place per task its group ran, None where a measure has
    no cell, and neither the document nor its REST text shows any of it."""
    document = _measured_document()
    parts = _named(document)
    values = {
        json.loads(name)[1]: part.content
        for name, part in parts.items()
        if name.startswith('["task_values"')
    }
    assert values["c2"] == {
        "tasks": ["a/t1", "a/t2", "a/t3"],
        "mean": {"cost_usd": [None, 8.0, 1.0], "reward": [0.125, 0.625, None]},
        "n": {"cost_usd": [None, 1, 1], "reward": [3, 1, None]},
    }
    held = {
        (config, task, key, mean, own["n"][key][at])
        for config, own in values.items()
        for key, means in own["mean"].items()
        for at, (task, mean) in enumerate(zip(own["tasks"], means, strict=True))
        if mean is not None
    }
    assert held == {
        (c["config"], c["task"], c["key"], c["mean"], c["n"]) for c in document["cells"]
    }
    assembled = assemble([(name, part.content) for name, part in parts.items()])
    ordered = sorted(document["cells"], key=lambda c: (c["config"], c["task"]))
    assert assembled == document | {"cells": ordered}
    assert _loads(assemble_text(_texts(document), _as_is, dict)) == assembled


def test_the_board_part_holds_what_the_first_view_reads_from_cells() -> None:
    """Each measure's count and range, a missing bound read as the mean, and how many of
    a group's reward tasks have each frontier card's measure."""
    parts = _named(_measured_document())
    view = parts[BOARD_PART].content[FIRST_VIEW]
    assert view["cell_range"] == {
        "cost_usd": {"n": 4, "low": 1.0, "high": 8.0},
        "reward": {"n": 5, "low": 0.125, "high": 0.75},
        "wall_seconds": {"n": 1, "low": 30.0, "high": 30.0},
    }
    # c2 has a cost on t3 and no reward there, so that task is not counted.
    assert view["frontier_tasks"] == {
        "c1": {"reward": 3, "cost": 2, "wall": 1},
        "c2": {"reward": 2, "cost": 1, "wall": 0},
    }
    assert view["task_values"] == {
        config: parts[json.dumps(["task_values", config])].digest
        for config in ("c1", "c2")
    }


def test_a_changed_cell_moves_its_values_part_its_digest_and_the_board() -> None:
    """One group's new mean rewrites its values part and the board part, and leaves the
    other group's values as stored."""
    before = _measured_document()
    after = copy.deepcopy(before)
    after["cells"][5]["mean"] = 0.375
    old, new = _named(before), _named(after)
    moved = {name for name in new if new[name].digest != old[name].digest}
    assert moved == {
        json.dumps(["cells", "c1", "a/t2"]),
        json.dumps(["task_values", "c1"]),
        BOARD_PART,
    }
    was, now = (p[BOARD_PART].content[FIRST_VIEW] for p in (old, new))
    assert was["task_values"]["c1"] != now["task_values"]["c1"]
    assert was["task_values"]["c2"] == now["task_values"]["c2"]


def test_a_later_loaded_row_moves_the_board_part() -> None:
    """A task field or tool row the page loads after its first view changes the board
    part, so a page holding only that part sees that something moved."""
    before = _measured_document()
    old = _named(before)[BOARD_PART].digest
    for section, field in (("task_field", "median"), ("tool_names", "calls")):
        after = copy.deepcopy(before)
        after[section][0][field] = 9
        assert _named(after)[BOARD_PART].digest != old, section


def test_a_document_without_cells_is_split_as_before() -> None:
    """A judge pairing has no cells, so it gains no values part and no board key; a
    board whose cells are empty still gets the key its rebuild mark looks for."""
    assert [(p.part, p.content) for p in split({"pairs": [1]})] == [
        (BOARD_PART, {"pairs": [1]})
    ]
    (empty,) = split({"cells": []})
    assert empty.content[FIRST_VIEW]["cell_range"] == {}


async def test_a_rebuild_deletes_the_values_of_a_group_it_no_longer_has() -> None:
    """The stored values parts are among those a rebuild compares, so one the new
    document lacks is deleted, whichever release wrote it."""
    gone = json.dumps(["task_values", "c9"])
    document = _measured_document()
    stored = {p.part: p.digest for p in split(document)} | {gone: "old"}
    statements: list[Any] = []

    class _Session:
        """Answers the stored digests and records each write."""

        async def execute(self, statement: Any) -> Any:
            """The digests the statement's filters let through, or a recorded write."""
            if statement.is_select:
                sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
                assert "task_values" not in sql
                rows = list(stored.items())
                return SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: rows))
            statements.append(statement)
            return None

    assert await store_parts(_Session(), uuid4(), document) == 1  # type: ignore[arg-type]
    (deleted,) = statements
    assert deleted.is_delete and [gone] in deleted.compile().params.values()


def test_a_document_read_asks_for_no_values_part() -> None:
    """The one query behind the REST, pairing and listing reads leaves values out."""
    query = document_parts([uuid4()], (), analyze_stats.AnalyzeBoardPart.content)
    sql = str(query.compile(compile_kwargs={"literal_binds": True}))
    assert "NOT LIKE '[\"task/_values\"' || '%' ESCAPE '/'" in sql


def test_the_web_fixture_is_the_parts_split_writes() -> None:
    """The page's tests check their own digest against this file, so it must be ours:
    its run group names hold a quote, a backslash, an accent, an emoji and DEL."""
    web = Path(__file__).parents[3] / "web/src/components/analyze-board/fixtures"
    stored = json.loads((web / "first-view-parts.json").read_text())
    document = assemble((part["part"], part["content"]) for part in stored)
    made = {p.part: {"digest": p.digest, "content": p.content} for p in split(document)}
    assert made == {
        p["part"]: {"digest": p["digest"], "content": p["content"]} for p in stored
    }
    names = "".join(c["key"] for c in document["configurations"])
    assert set('"\\é\x7f\U0001f642') <= set(names)


async def test_team_parts_splice_and_alias_hidden_tasks_in_team_seat_tasks(
    monkeypatch: Any,
) -> None:
    """REST `_served` splices team lazy parts and aliases hidden task keys inside
    `["team_seat_tasks"]` without exposing raw hidden names."""
    document = _document() | {
        "workflow_modes": ["team", "multi_step"],
        "team_roles": {
            "appearances": [{"role": "orchestrator", "seat_trials": 2}],
            "matched_substitutions": [],
        },
        "workflow_steps": [
            {
                "config": "c1",
                "step": "plan",
                "trials": 2,
                "dimensions": {HIDDEN: {"mean": 0.5, "n": 2}},
            },
            {"config": "c2", "step": "run", "trials": 1},
        ],
        "team_seats": [
            {
                "config": "c1",
                "seat_name": "lead",
                "role": "orchestrator",
                "seat_trials": 2,
            }
        ],
        "team_seat_tasks": [
            {
                "config": "c1",
                "tasks": [SEEN, HIDDEN],
                "seats": {
                    "lead": {
                        "task_indices": [0, 1],
                        "mean": {"cost_usd": [0.4, 0.8]},
                        "n": [2, 2],
                    }
                },
            }
        ],
    }
    names, cases = {HIDDEN: "hidden task 1"}, {CASE: "hidden case 1"}
    texts = _texts(document)
    assert '["team_roles"]' in dict(texts)
    assert [name for name, _ in texts if name.startswith('["workflow_steps"')] == [
        '["workflow_steps"]'
    ]
    body, _ = await _serve(monkeypatch, names, cases, texts)
    served = _loads(body)
    assert not {HIDDEN, CASE} & _strings(served)
    board = served["board"]
    assert board["workflow_modes"] == ["team"]
    assert board["team_roles"] == document["team_roles"]
    assert board["workflow_steps"][0]["dimensions"] == {
        "hidden task 1": {"mean": 0.5, "n": 2}
    }
    assert board["workflow_steps"][1] == {"config": "c2", "step": "run", "trials": 1}
    assert board["team_seats"] == document["team_seats"]
    assert board["team_seat_tasks"] == [
        {
            "config": "c1",
            "tasks": [SEEN, "hidden task 1"],
            "seats": {
                "lead": {
                    "task_indices": [0, 1],
                    "mean": {"cost_usd": [0.4, 0.8]},
                    "n": [2, 2],
                }
            },
        }
    ]
    single_step_doc = _document() | {"workflow_modes": ["single", "multi_step"]}
    single_body, _ = await _serve(monkeypatch, names, cases, _texts(single_step_doc))
    assert "workflow_modes" not in _loads(single_body)["board"]

    hidden_step_doc = _document() | {"workflow_modes": ["team", "multi_step"]}
    hidden_step_doc["tasks"] = [
        {**t, "has_steps": True} if t["task"] == HIDDEN else t
        for t in hidden_step_doc["tasks"]
    ]
    hidden_body, _ = await _serve(monkeypatch, names, cases, _texts(hidden_step_doc))
    hidden_board = _loads(hidden_body)["board"]
    assert hidden_board["workflow_modes"] == ["team"]
    assert all("has_steps" not in t for t in hidden_board["tasks"])

    visible_step_doc = _document() | {"workflow_modes": ["team", "multi_step"]}
    visible_step_doc["tasks"] = [{**t, "has_steps": True} for t in _document()["tasks"]]
    vis_body, _ = await _serve(monkeypatch, names, cases, _texts(visible_step_doc))
    vis_board = _loads(vis_body)["board"]
    assert vis_board["workflow_modes"] == ["team", "multi_step"]
    by_task = {t["task"]: t for t in vis_board["tasks"]}
    assert by_task[SEEN]["has_steps"] is True
    assert "has_steps" not in by_task["hidden task 1"]


@pytest.mark.parametrize("visible_steps", [False, True])
async def test_hidden_step_task_withholds_pooled_rollups(
    monkeypatch: Any, visible_steps: bool
) -> None:
    """Aliasing a task with steps removes its pooled step data in either part order."""
    seat = {"config": "c1", "seat_name": "lead", "seat_trials": 2}
    step = {"step": "review", "trials": 1}
    doc = _document() | {
        "configurations": [{"key": "c1", "oversized_reward_records": 1}, {"key": "c2"}],
        "workflow_modes": ["team", "multi_step"],
        "step_rollups": True,
        "workflow_steps": [
            step | {"config": "c1", "dimensions": {"quality": {"mean": 0.5, "n": 1}}}
        ],
        "team_seats": [seat | {"steps": [step | {"cost_usd_total": 1.0}]}],
    }
    for task in doc["tasks"]:
        if task["task"] == HIDDEN or visible_steps:
            task["has_steps"] = True
    names = {HIDDEN: "hidden task 1"}
    parts = _texts(doc)
    for ordered in (parts, parts[::-1]):
        body, _ = await _serve(monkeypatch, names, {CASE: "hidden case 1"}, ordered)
        board = _loads(body)["board"]
        assert "workflow_steps" not in board
        assert "step_rollups" not in board
        assert board["team_seats"] == [seat]
        assert board["configurations"] == [{"key": "c1"}, {"key": "c2"}]
        assert board["workflow_modes"] == (
            doc["workflow_modes"] if visible_steps else ["team"]
        )
        assert len(board["cells"]) == 4

    body, _ = await _serve(monkeypatch, {}, {}, parts)
    board = _loads(body)["board"]
    for key in ("workflow_steps", "step_rollups", "team_seats", "configurations"):
        assert board[key] == doc[key]

    if visible_steps:
        for task in doc["tasks"]:
            if task["task"] == HIDDEN:
                task.pop("has_steps")
        body, _ = await _serve(monkeypatch, names, {CASE: "hidden case 1"}, _texts(doc))
        board = _loads(body)["board"]
        for key in ("workflow_steps", "step_rollups", "team_seats", "configurations"):
            assert board[key] == doc[key]
