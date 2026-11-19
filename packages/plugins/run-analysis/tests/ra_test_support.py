"""A local HTTP server that answers from recorded platform responses
(`fixtures/world.json`, whose format the plugin README's Tests section gives)."""

from __future__ import annotations

import copy
import json
import shutil
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPTS = PLUGIN / "src" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import ra_check  # noqa: E402 (the scripts folder is put on the path above)
import ra_common  # noqa: E402 (the scripts folder is put on the path above)
import ra_fetch  # noqa: E402

WORLD = json.loads((Path(__file__).parent / "fixtures" / "world.json").read_text(encoding="utf-8"))
#: Analysis 599006a8's run.json, and execution 10ee1099's eight-step code review as ra_fetch downloaded
#: it (each step's transcript cut to its first steps); probed 2026-10-27.
ANALYSIS_599006A8 = Path(__file__).parent / "fixtures" / "analyses" / "599006a8" / "run.json"
MULTI_STEP_TRIAL = Path(__file__).parent / "fixtures" / "multi_step_trial"
DATASET = "62267f0d-be84-4332-8063-01783d0dc99b"
#: Oldest first. EARLY and RERUN hold executions that ran; LATE adds one more and a cancelled job.
EARLY = "bca33fc1-4893-4fb8-93ed-6792871032a6"
RERUN = "d9157dab-d991-4703-82f4-edf44ada782b"
LATE = "ab6a6cd8-85cd-4c00-b827-b786b8d30e3c"
#: Image pull failed with no trial in EARLY, scored 0.78 in RERUN.
TASK_FAILED_THEN_PASSED = "8c604f57-392e-432a-a3d1-aaeecba8c254"
#: Failed with a trial in EARLY, failed with no trial in RERUN, cancelled in LATE.
TASK_NEVER_PASSED = "5ba80546-4e6e-4247-90f9-5080b89ffa5a"
#: Timed out in all three run groups.
TASK_THREE_FAILURES = "415c2a73-375c-42cb-beea-aeadfb0a53f7"
#: Scored 1.0 in EARLY and never rerun.
TASK_PASSED_ONCE = "681cbeea-edb0-49bd-998a-230ae711a6c8"
TRIAL_PASSED_ONCE = "a4af93f9-2c41-4558-b7ae-13764f3b526b"


def request_key(path: str, query: dict[str, str] | list[tuple[str, str]]) -> str:
    """The fixture key for one request; a repeated parameter keeps every value."""
    pairs = sorted(query.items() if isinstance(query, dict) else query)
    return path + ("?" + urllib.parse.urlencode(pairs) if pairs else "")


class _Handler(BaseHTTPRequestHandler):
    """Answers each request from the server's recorded world."""

    def log_message(self, *args) -> None:
        """Keep test output quiet."""

    def _answer(self) -> None:
        """Reply with the recorded value for this request, or 404."""
        split = urllib.parse.urlsplit(self.path)
        key = request_key(split.path, urllib.parse.parse_qsl(split.query, keep_blank_values=True))
        self.server.requests.append((self.command, key, self.headers.get("Authorization")))
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.server.bodies.append(self.rfile.read(length))
        value = self.server.world.get(key, {"__status__": 404})
        if isinstance(value, dict) and "__drop__" in value:
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"cut")
            return
        status = value.get("__status__", 200) if isinstance(value, dict) else 200
        if isinstance(value, dict) and "__text__" in value:
            body, kind = value["__text__"].encode("utf-8"), "text/plain"
        else:
            body, kind = (
                json.dumps({"detail": "not found"} if status != 200 else value).encode("utf-8"),
                "application/json",
            )
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = _answer


class StubApi:
    """The running stub: its mutable `world` and every request it received."""

    def __init__(self, server: ThreadingHTTPServer) -> None:
        """Expose *server*'s world and recorded requests."""
        self.world: dict = server.world
        self.requests: list[tuple[str, str, str | None]] = server.requests
        self.bodies: list[bytes] = server.bodies

    def downloads(self) -> list[str]:
        """Keys of the file downloads requested so far."""
        return [key for _, key, _ in self.requests if "/files/download" in key]


@pytest.fixture
def api(tmp_path, monkeypatch):
    """Serve a private copy of the recorded world and point the plugin's two variables at it."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.world, server.requests, server.bodies = copy.deepcopy(WORLD), [], []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    key_file = tmp_path / "api.key"
    key_file.write_text("ge-sk-test-user\n", encoding="utf-8")
    monkeypatch.setenv("RUN_ANALYSIS_API_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("RUN_ANALYSIS_API_KEY_FILE", str(key_file))
    yield StubApi(server)
    server.shutdown()
    server.server_close()


def fetch(out, *groups):
    """Index and download run groups, returning the index."""
    assert ra_fetch.main([arg for g in groups for arg in ("--group", g)] + ["--out", str(out), "--json"]) == 0
    return ra_common.load_index(out)


def block_for(index, task_id):
    """The typed fields a correct analysis of a task carries."""
    return {
        "task_id": task_id,
        "executions": [
            {
                "execution_id": e["execution_id"],
                "error_type": None if e["passed"] else "infra_error",
                "error_reason": "",
                "failure_mode": "" if e["passed"] else "image pull failed before the agent started",
                "strengths": ["cited each source"] if e["passed"] else [],
                "weaknesses": [] if e["passed"] else ["never started"],
            }
            for e in index["executions"]
            if e["task_id"] == task_id
        ],
        "what_changed": "The rerun pulled the image and the agent finished.",
        "improvement": "Retry image pulls before failing the job.",
        "misses": [],
    }


def task_units(index, task_id):
    """The task x configuration units one task ran as, by configuration."""
    return sorted((u for u in ra_common.units(index).values() if u["task_id"] == task_id), key=lambda u: u["slug"])


def problems_by_task(out):
    """ra_check's problems by task id across its configurations, each without its file's path."""
    index = ra_common.load_index(out)
    units = ra_common.units(index)
    found: dict[str, list[str]] = {}
    for unit_id, (_, problems) in ra_check.check_all(out, index).items():
        found.setdefault(units[unit_id]["task_id"], []).extend(p.split(": ", 1)[-1] for p in problems)
    return found


def summary_of(index, task_id):
    """The summary path of a task's first configuration."""
    return ra_common.summary_path(index, task_units(index, task_id)[0])


SUMMARY_PROSE = '# Analysis\n\nThe agent read the brief.\n\n```json\n{"an": "earlier example block"}\n```\n\n'

# An attempt file as run-analysis@0.20.0 writes it, before its JSON block.
ATTEMPT_PROSE = """# org/task · claude-code · sonnet · attempt 1

## What the agent did
The agent read the brief, ran the tests and wrote its answer.

## Failure analysis
### What the agent got wrong
It filtered the rows after summing them, so the total counts cancelled orders the task excludes.
### Why the failure matters
A reviewer would send the report back: the headline figure is wrong.
### Output score
35%: one core figure is wrong and the rest depends on it.

## Grader analysis
### Suggested score
35%, for the wrong total above.
### Score comparison
The grader scored 0.4 and its output says "total mismatch", the same miss; it scored slightly high.
### Grader rating
Good: within ten points, and it found the miss that decides the task.

## Setup and infrastructure
None found: the image started, the tests ran and the files the task names were present.

## Error and failure mode
`agent_wrong_output`: the answer ran and was wrong.

"""

# The same attempt as run-analysis@0.19.0 wrote it (analysis 554b6f34's attempt files).
ATTEMPT_PROSE_0_19 = """# org/task · claude-code · sonnet · attempt 1

## What the agent did
The agent read the brief, ran the tests and wrote its answer.

## Strengths
- Ran the tests before answering.

## Weaknesses
- Filtered the rows after summing them.
- Re-read three files at the end.

## Error and failure mode
`agent_wrong_output`: the answer ran and was wrong.

"""


def write_file(path, body, prose=SUMMARY_PROSE):
    """One analysis file: *prose*, then *body*, whose JSON block is the last fenced block."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prose + body)
    return path


def fenced(block):
    """A JSON block as the analysis files carry it."""
    return "```json\n" + json.dumps(block, indent=1) + "\n```\n"


def write_analysis(out, index, task_id, block=None, text=None):
    """Write a task's analysis from one combined block: each execution entry becomes that attempt's
    file and the rest each configuration's summary (*text*, when given, replaces every summary).
    Returns the first configuration's summary path."""
    block = block or block_for(index, task_id)
    entries = block.get("executions")
    by_id = {e.get("execution_id"): e for e in entries if isinstance(e, dict)} if isinstance(entries, list) else {}
    rest = {k: v for k, v in block.items() if k != "executions"}
    paths = []
    for unit in task_units(index, task_id):
        for e in unit["executions"]:
            if e["execution_id"] in by_id:
                write_file(
                    out / ra_common.attempt_path(index, unit, e), fenced(by_id[e["execution_id"]]), ATTEMPT_PROSE
                )
        held = [e["execution_id"] for e in unit["executions"]]
        summary = {"configuration": unit["configuration"], "attempts": held, **rest}
        body = text if text is not None else fenced(summary)
        paths.append(write_file(out / ra_common.summary_path(index, unit), body))
    return paths[0]


@pytest.fixture
def analyzed(api, out):
    """Two run groups fetched and every task given a correct analysis."""
    index = fetch(out, EARLY, RERUN)
    for task_id in index["tasks"]:
        write_analysis(out, index, task_id)
    return index


@pytest.fixture
def out(tmp_path):
    """An empty output folder."""
    return tmp_path / "out"


def multi_step_run(out: Path) -> dict:
    """An output folder holding analysis 599006a8's run.json and execution 10ee1099's multi-step trial
    under its files folder, where ra_fetch put it; returns that execution's entry."""
    out.mkdir(parents=True)
    shutil.copyfile(ANALYSIS_599006A8, out / ra_common.INDEX_NAME)
    entry = next(e for e in ra_common.load_index(out)["executions"] if e["execution_id"].startswith("10ee1099"))
    shutil.copytree(MULTI_STEP_TRIAL, out / entry["files"]["dir"])
    return entry
