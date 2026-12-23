"""The "Set up a workflow" guide's examples are requests the API takes (STA-1383).

A reader pastes them, so each one is read here the way its route reads it."""

import re
import subprocess
from pathlib import Path
from typing import Any, get_args

import pytest
from harbor.models.trajectories.step import Step

from ge_api.services.docs_content import walk_blocks
from ge_api.services.docs_seed import load_seed_guides
from ge_api.services.run_end_calls import (
    RefusalCode,
    RunEndedEvent,
    is_event,
    read_event,
    read_object,
)
from ge_api.services.trace_ingest import SessionBatch

_SLUG = "workflow-setup"
_WORKFLOW = "<your API base>/workflows/<workflow id>"


def _blocks(slug: str) -> dict[str, dict[str, Any]]:
    """The checked-in guide's blocks by id."""
    guides = {guide["slug"]: guide for guide in load_seed_guides()}
    assert slug in guides, f"no checked-in guide {slug!r}"
    return {block["id"]: block for block in walk_blocks(guides[slug]["blocks"])}


def _text(content: list[dict[str, Any]]) -> str:
    """The plain text of a block's inline content."""
    return "".join(run.get("text", "") for run in content)


def _code(block_id: str, slug: str = _SLUG) -> str:
    """The code a guide block shows."""
    return _text(_blocks(slug)[block_id]["content"])


def _requests(code: str, route: str) -> list[tuple[str, bytes]]:
    """The content type and body of each `curl` in *code* that posts to *route*."""
    found = []
    for command in re.split(r"(?m)^(?=curl )", code):
        if not command.startswith("curl ") or f"{_WORKFLOW}/{route}" not in command:
            continue
        assert '-H "Authorization: Bearer <workflow key>"' in command, command
        content_type = re.search(r'-H "content-type: ([^"]+)"', command)
        body = re.search(r"-d '([^']*)'", command)
        assert content_type and body, command
        found.append((content_type.group(1), body.group(1).encode()))
    return found


def _event(code: str) -> RunEndedEvent:
    """The one event *code* sends, as the end route reads it."""
    [(content_type, body)] = _requests(code, "end")
    sent = read_object(content_type, body)
    assert is_event(sent), "without type and version this only ends the run"
    return read_event(sent)


def test_the_team_example_ends_the_run_the_cli_guide_starts() -> None:
    """The team's steps go in as the CLI guide starts the agents, so the event names
    that run."""
    started = set(
        re.findall(
            r"SE_WORKFLOW_RUN=(\S+)", _code("cli-workflow-team-commands", slug="cli")
        )
    )
    event = _event(_code("workflow-setup-team-event"))
    assert started == {event.run}
    assert event.lane == "default"


def test_the_one_agent_example_ends_the_run_it_names() -> None:
    """The script starts its agent in a run and ends that run."""
    code = _code("workflow-setup-agent-script")
    started = re.findall(r"SE_WORKFLOW_RUN=(\S+)", code)
    event = _event(code)
    assert started == [event.run]
    assert event.lane == "default"


def test_the_own_code_example_sends_steps_and_ends_their_run() -> None:
    """The batch is one the batch route takes, its steps fit the saved run, and the
    event after it names the same lane and run."""
    code = _code("workflow-setup-own-script")
    [(content_type, body)] = _requests(code, "batches")
    assert content_type == "application/json"
    batch = SessionBatch.model_validate_json(body)
    assert batch.batch == 1
    for step in batch.steps:
        Step.model_validate(step)
    event = _event(code)
    assert (event.lane, event.run) == (batch.lane, batch.run)


#: Stands for `curl`: it logs the route, and like `curl` fails a refused request only
#: under `--fail-with-body`.
_CURL = """#!/bin/sh
fails=0 route=
for arg; do
  case "$arg" in
    --fail-with-body) fails=1 ;;
    */batches) route=batches ;;
    */end) route=end ;;
  esac
done
echo "$route" >> "$CALLS"
if [ "$route" = "$REFUSED" ] && [ "$fails" = 1 ]; then exit 22; fi
"""


@pytest.mark.parametrize(
    ("refused", "sent"), [("batches", ["batches"]), ("", ["batches", "end"])]
)
def test_the_own_code_script_sends_no_event_after_a_refused_batch(
    tmp_path: Path, refused: str, sent: list[str]
) -> None:
    """An event sent anyway would be for steps the app does not hold."""
    calls = tmp_path / "calls"
    stub = tmp_path / "curl"
    stub.write_text(_CURL)
    stub.chmod(0o755)
    script = _code("workflow-setup-own-script")
    for placeholder in ("<your API base>", "<workflow id>", "<workflow key>"):
        script = script.replace(placeholder, "x")
    subprocess.run(
        ["/bin/sh", "-c", script],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "CALLS": str(calls),
            "REFUSED": refused,
        },
        check=False,
    )
    assert calls.read_text().split() == sent


def test_the_refusal_table_names_every_code_the_api_sends() -> None:
    """A code the table lacks leaves its reader with nothing to fix."""
    rows = _blocks(_SLUG)["workflow-setup-codes"]["content"]["rows"][1:]
    listed = [_text(row["cells"][0]["content"]) for row in rows]
    assert sorted(listed) == sorted(get_args(RefusalCode))
