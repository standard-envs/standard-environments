"""The board's Tools called rows: one row per MCP server however a harness spells it."""

from types import SimpleNamespace
from typing import Any

from ge_api.services.analyze_stats import tool_names


def _row(config: str, harness: str, name: str, calls: int, **more: Any) -> Any:
    """One `TOOL_NAMES` row, an MCP server's unless *more* says otherwise."""
    fields = {"kind": "server", "trials": 1, "traced": 10} | more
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
