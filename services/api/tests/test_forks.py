"""Forking an indexed task (SPEC 8.4g, ticket 008; first used by 015).

008 added `tasks.forked_from_digest` and the trigger that privatises anything
carrying one. These are the tests that the *write* path honours what the column
promised: a fork is its own identity, it points at the version it came from, it
is private whatever the parent was, and it does not quietly become more
commercially eligible than its parent.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.services.bundles import TaskIdentityInAuthoring, ingest_bundle
from ge_api.services.forks import ForkRefused, fork_task, rewrite_task_name
from ge_api.testing import write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def test_rewrite_renames_the_task_and_nothing_else(tmp_path: Path) -> None:
    """`name` is not unique in a task.toml -- every MCP server has one."""
    root = write_bundle(tmp_path / "bundle")
    rewrite_task_name(root / "task.toml", "acme/widget-fork")

    text = (root / "task.toml").read_text()
    assert 'name = "acme/widget-fork"' in text
    assert 'name = "sheets"' in text, "renamed an MCP server instead of the task"


def test_rewrite_preserves_comments(tmp_path: Path) -> None:
    """The corpus's comments carry gotchas; a TOML round-trip would drop them.

    Also the reason the fork's digest differs from its parent's in exactly one
    file rather than everywhere.
    """
    root = write_bundle(tmp_path / "bundle")
    before = (root / "task.toml").read_text().splitlines()
    rewrite_task_name(root / "task.toml", "acme/widget-fork")
    after = (root / "task.toml").read_text().splitlines()

    assert len(before) == len(after)
    assert sum(a != b for a, b in zip(before, after, strict=True)) == 1


def test_rewrite_refuses_a_task_toml_with_no_name(tmp_path: Path) -> None:
    task_toml = tmp_path / "task.toml"
    task_toml.write_text("[task]\ndescription = 'nameless'\n")
    with pytest.raises(ForkRefused):
        rewrite_task_name(task_toml, "acme/widget-fork")




















# --- what the xhigh review found, each with the case that catches it ---------


def test_rewrite_recognises_a_header_with_a_trailing_comment(tmp_path: Path) -> None:
    """This corpus comments nearly every table; a header the tracker misses is
    worse than no tracker, because the stale section renames the next table's
    `name` instead."""
    root = write_bundle(tmp_path / "bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(
        task_toml.read_text()
        .replace("[task]", "[task]  # the task table")
        .replace(
            "[[environment.mcp_servers]]",
            "[[environment.mcp_servers]]  # the sheets one",
        )
    )

    rewrite_task_name(task_toml, "acme/widget-fork")

    text = task_toml.read_text()
    assert 'name = "acme/widget-fork"' in text
    assert 'name = "sheets"' in text


def test_rewrite_renames_the_task_even_when_another_name_comes_first(
    tmp_path: Path,
) -> None:
    """The fixture happens to put `[task]` first, so the `not replaced` latch
    alone gives the right answer and section-awareness goes untested. This
    orders an MCP server ahead of `[task]`, which is the case that fails
    without it."""
    root = write_bundle(tmp_path / "bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(
        '[[environment.mcp_servers]]\nname = "sheets"\ntransport = "stdio"\n'
        'command = "sheets-mcp"\n\n[task]\nname = "acme/widget"\n'
    )

    rewrite_task_name(task_toml, "acme/widget-fork")

    parsed = tomllib.loads(task_toml.read_text())
    assert parsed["task"]["name"] == "acme/widget-fork"
    assert parsed["environment"]["mcp_servers"][0]["name"] == "sheets"


def test_rewrite_refuses_when_the_name_it_edited_was_not_the_task_name(
    tmp_path: Path,
) -> None:
    """A line scanner cannot see TOML string state: a `name = "..."` line inside
    a multi-line string absorbs the rewrite and leaves the real `[task] name`
    alone. Parsing the result back is what turns that from a silent
    parent-identity collision into a refusal."""
    task_toml = tmp_path / "task.toml"
    task_toml.write_text(
        '[task]\nnotes = """\nname = "example/placeholder"\n"""\nname = "acme/widget"\n'
    )
    before = task_toml.read_bytes()

    with pytest.raises(ForkRefused):
        rewrite_task_name(task_toml, "acme/widget-fork")

    assert task_toml.read_bytes() == before, "a refused rewrite must not edit the file"


def test_rewrite_preserves_crlf_bytes(tmp_path: Path) -> None:
    """`read_text`/`write_text` translate line endings, so a CRLF bundle would
    come back LF -- every line changed, which is exactly what the regex instead
    of a TOML round-trip exists to avoid. Bytes in, bytes out."""
    task_toml = tmp_path / "task.toml"
    task_toml.write_bytes(
        b'# a comment\r\n[task]\r\nname = "acme/widget"\r\ndescription = "x"\r\n'
    )

    rewrite_task_name(task_toml, "acme/widget-fork")

    after = task_toml.read_bytes()
    assert after.count(b"\r\n") == 4
    assert after.replace(b"\r\n", b"").count(b"\n") == 0, "a lone LF was introduced"
    assert b'name = "acme/widget-fork"\r\n' in after










