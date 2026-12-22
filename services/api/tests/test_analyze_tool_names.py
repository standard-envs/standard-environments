"""The board's Tools called rows: calls averaged by task, and one row per MCP server
however a harness spells it."""

from types import SimpleNamespace
from typing import Any

from ge_api.services.analyze_stats import tool_names


def _row(config: str, harness: str, name: str, calls: int, **more: Any) -> Any:
    """One `TOOL_NAMES` row, an MCP server's on the run group's one task of ten read
    traces unless *more* says otherwise."""
    fields = {"kind": "server", "trials": 1, "read": 10, "tasks": 1, "traced": 10}
    fields |= {"task": "org/a"} | more
    return SimpleNamespace(
        config=config, harness=harness, name=name, calls=calls, **fields
    )


def _servers(*rows: Any) -> dict[tuple[str, str], tuple[float, int, float]]:
    """Each configuration's shown servers with calls, trials and calls per trace."""
    return {
        (r["config"], r["name"]): (r["calls"], r["trials"], r["per_trial"])
        for r in tool_names(rows)
        if r["kind"] == "server"
    }


def test_one_server_is_one_name_whichever_harness_called_it():
    """Codex writes `vita-runtime` as `vita_runtime`: both configurations show the
    task's own spelling, and one mixing harnesses sums its two spellings."""
    assert _servers(
        _row("c0", "claude-code", "vita-runtime", 6),
        _row("c1", "codex", "vita_runtime", 4),
        _row("c2", "codex", "vita_runtime", 3, trials=2),
        _row("c2", "goose", "vita-runtime", 5, trials=4),
    ) == {
        ("c0", "vita-runtime"): (6.0, 1, 0.6),
        ("c1", "vita-runtime"): (4.0, 1, 0.4),
        ("c2", "vita-runtime"): (8.0, 6, 0.8),
    }


def test_servers_that_really_differ_stay_apart():
    """Another letter or case is another server, and a `_` name two others could have
    given joins neither, as nothing says which one was called."""
    names = ("mail", "Mail", "mail2", "a-b", "a.b", "a_b", "pdf_server")
    rows = [_row("c0", "codex", name, 1) for name in names]
    assert {name for _, name in _servers(*rows)} == set(names)


def test_tool_names_that_differ_by_punctuation_keep_their_own_rows():
    """The rule is for servers: a harness's own tools `web-run` and `web_run` differ."""
    rows = [
        _row("c0", "codex", "web_run", 1, kind="tool"),
        _row("c1", "goose", "web-run", 1, kind="tool"),
    ]
    assert [r["name"] for r in tool_names(rows)] == ["web_run", "web-run"]


def _tool(name: str, *rows: dict[str, Any]) -> dict[str, Any]:
    """The one row shown for tool *name* of one configuration, each of *rows* one
    harness's calls on one task."""
    [shown] = tool_names(_row("c0", name=name, kind="tool", **row) for row in rows)
    return shown


def test_a_task_run_more_often_weighs_the_same_in_tools_called():
    """Five attempts at 10 calls and one at 40 average 25, the mean of task means the
    Tool calls bar draws; all six attempts together would give 15."""
    group = {"harness": "codex", "tasks": 2, "traced": 6}
    script = _tool(
        "exec",
        group | {"task": "org/a", "calls": 50, "trials": 5, "read": 5},
        group | {"task": "org/b", "calls": 40, "trials": 1, "read": 1},
    )
    assert script["per_trial"] == 25
    # The hover states these counts: every call, and the traces that made one.
    assert (script["calls"], script["trials"], script["traced"]) == (90, 6, 6)


def test_a_task_whose_read_traces_never_called_a_tool_counts_as_0():
    """The query has no row for such a task: only `tasks` says its traces were read."""
    one_of_four = {"harness": "codex", "calls": 12, "read": 3, "tasks": 4}
    assert _tool("exec", one_of_four)["per_trial"] == 1


def test_a_tools_class_is_its_busiest_harnesss_over_every_task():
    """Grok Build's 12 `read_file` calls on two tasks outweigh Goose's 9 on one, so the
    tool is a read, as Goose has no class for that name."""
    group = {"tasks": 2, "traced": 8, "read": 2}
    shown = _tool(
        "read_file",
        group | {"harness": "goose", "task": "org/a", "calls": 9},
        group | {"harness": "grok-build", "task": "org/a", "calls": 6},
        group | {"harness": "grok-build", "task": "org/b", "calls": 6},
    )
    assert (shown["class"], shown["calls"]) == ("read", 21)
