"""The "Set up a workflow" guide's examples work as a reader pastes them (STA-1383).

Each code block runs in a shell with stand-ins for `curl`, `date` and the agent CLIs,
and what they were sent is read the way the routes read it."""

import json
import subprocess
import sys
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
_URL = "https://api.test/workflows/wf-1"
_FILLED = {
    "<your API base>": "https://api.test",
    "<workflow id>": "wf-1",
    "<workflow key>": "key-1",
}
_AGENTS = ("claude", "codex", "agy", "pi", "grok")

#: Stands in for `curl`, `date` and each agent CLI, and logs what it was given. As
#: `curl` it fails a refused request only under `--fail-with-body`, like `curl`.
_STAND_IN = """
import json, os, sys, time

name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
if name == "date":
    print(time.strftime(args[-1][1:], time.gmtime(int(os.environ["NOW"]))))
    sys.exit()
call = {"program": name, "run": os.environ.get("SE_WORKFLOW_RUN")}
if name == "curl":
    pairs = list(zip(args, args[1:]))
    body = dict(pairs).get("-d")
    if dict(pairs).get("--data-binary") == "@-":
        body = sys.stdin.read()
    call.update(
        url=next(arg for arg in args if arg.startswith("https://")),
        headers=[value for flag, value in pairs if flag == "-H"],
        body=body,
    )
with open(os.environ["CALLS"], "a") as log:
    log.write(json.dumps(call) + "\\n")
if name == "curl" and call["url"].endswith("/" + os.environ["REFUSED"]):
    sys.exit(22 if "--fail-with-body" in args else 0)
"""


def _blocks() -> dict[str, dict[str, Any]]:
    """The checked-in guide's blocks by id, in page order."""
    guides = {guide["slug"]: guide for guide in load_seed_guides()}
    assert _SLUG in guides, f"no checked-in guide {_SLUG!r}"
    return {block["id"]: block for block in walk_blocks(guides[_SLUG]["blocks"])}


def _text(content: list[dict[str, Any]]) -> str:
    """The plain text of a block's inline content."""
    return "".join(run.get("text", "") for run in content)


def _pasted(example: str) -> str:
    """One example's code blocks in page order: what its reader runs in one
    terminal."""
    found = [
        _text(block["content"])
        for block_id, block in _blocks().items()
        if block["type"] == "codeBlock" and block_id.startswith(f"{_SLUG}-{example}-")
    ]
    assert found, example
    return "\n".join(found)


@pytest.fixture(scope="module")
def programs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The stand-ins, written once: macOS checks each new program file when it first
    runs, which took about a second a file."""
    folder = tmp_path_factory.mktemp("programs")
    stand_in = folder / "curl"
    stand_in.write_text(f"#!{sys.executable}\n{_STAND_IN}")
    stand_in.chmod(0o755)
    for program in ("date", *_AGENTS):
        (folder / program).symlink_to(stand_in)
    return folder


def _run(
    programs: Path,
    folder: Path,
    script: str,
    *,
    now: int = 0,
    refused: str = "nothing",
) -> list[dict[str, Any]]:
    """Run *script* with only the stand-ins and the system's tools on PATH, and
    return the stand-ins' calls."""
    for placeholder, value in _FILLED.items():
        script = script.replace(placeholder, value)
    calls = folder / "calls"
    calls.write_text("")
    env = {
        "PATH": f"{programs}:/usr/bin:/bin",
        "CALLS": str(calls),
        "NOW": str(now),
        "REFUSED": refused,
    }
    subprocess.run(["/bin/sh", "-c", script], env=env, check=False)
    return [json.loads(line) for line in calls.read_text().splitlines()]


def _sent(call: dict[str, Any]) -> tuple[str, str, bytes]:
    """The route, content type and body of one `curl` that carries the key."""
    workflow, route = call["url"].rsplit("/", 1)
    headers = dict(header.split(": ", 1) for header in call["headers"])
    assert (workflow, headers["Authorization"]) == (_URL, "Bearer key-1")
    return route, headers["content-type"], call["body"].encode()


def _event(call: dict[str, Any]) -> RunEndedEvent:
    """The event one `curl` sends, as the end route reads it."""
    route, content_type, body = _sent(call)
    assert route == "end"
    sent = read_object(content_type, body)
    assert is_event(sent), "without type and version this only ends the run"
    return read_event(sent)


def test_the_team_example_ends_the_run_its_reader_names(
    programs: Path, tmp_path: Path
) -> None:
    """The team names its run when it starts, so a name of the page's own would be
    another run's, or an old one."""
    [end] = _run(programs, tmp_path, _pasted("team").replace("<run name>", "tuesday"))
    event = _event(end)
    assert (event.lane, event.run) == ("default", "tuesday")


def test_the_one_agent_example_ends_a_new_run_each_time(
    programs: Path, tmp_path: Path
) -> None:
    """A name used before joins the old run, which takes no second event."""
    names = []
    for now in (1_800_000_000, 1_800_000_001):
        agent, end = _run(programs, tmp_path, _pasted("agent"), now=now)
        assert agent["program"] == "claude"
        event = _event(end)
        assert (event.lane, event.run) == ("default", agent["run"])
        names.append(event.run)
    assert names[0] != names[1]


def test_the_own_code_example_sends_steps_then_ends_a_new_run_each_time(
    programs: Path,
    tmp_path: Path,
) -> None:
    """The batch is one the batch route takes, its steps fit the saved run and the
    event names its run. Two runs started in the same second stay apart."""
    names = []
    for _ in range(2):
        first, end = _run(programs, tmp_path, _pasted("own"))
        route, content_type, body = _sent(first)
        assert (route, content_type) == ("batches", "application/json")
        batch = SessionBatch.model_validate_json(body)
        assert batch.batch == 1
        for step in batch.steps:
            Step.model_validate(step)
        event = _event(end)
        assert (event.lane, event.run) == (batch.lane, batch.run)
        names.append(batch.run)
    assert names[0] != names[1]


def test_the_own_code_script_sends_no_event_after_a_refused_batch(
    programs: Path,
    tmp_path: Path,
) -> None:
    """An event sent anyway would be for steps the app does not hold."""
    calls = _run(programs, tmp_path, _pasted("own"), refused="batches")
    assert [_sent(call)[0] for call in calls] == ["batches"]


def test_no_block_both_starts_an_agent_and_sends_the_event(
    programs: Path, tmp_path: Path
) -> None:
    """`se` sends in the background, so an event sent as soon as an agent exits can
    arrive before its last steps: the reader checks the run between the two."""
    agents_started = 0
    for block_id, block in _blocks().items():
        if block["type"] != "codeBlock":
            continue
        calls = _run(programs, tmp_path, _text(block["content"]))
        started = [call for call in calls if call["program"] in _AGENTS]
        ended = [call for call in calls if call.get("url", "").endswith("/end")]
        assert not (started and ended), block_id
        agents_started += len(started)
    assert agents_started, "no block started an agent, so nothing was checked"


def test_the_refusal_table_names_every_code_the_api_sends() -> None:
    """A code the table lacks leaves its reader with nothing to fix."""
    rows = _blocks()[f"{_SLUG}-codes"]["content"]["rows"][1:]
    listed = [_text(row["cells"][0]["content"]) for row in rows]
    assert sorted(listed) == sorted(get_args(RefusalCode))
