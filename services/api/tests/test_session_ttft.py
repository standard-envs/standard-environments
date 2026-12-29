"""First-token times read from the session files each CLI saves with its run."""

import asyncio
import io
import json
import re
import sqlite3
import struct
import time
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import pytest

from ge_api.db.tables import TrialMetricProjection
from ge_api.services import trace_metrics
from ge_api.services.run_outputs import LaneOutputUnavailable, StoredTree
from ge_api.services.session_ttft import (
    SESSION_READERS,
    _checksum,
    _with_log,
    session_ttft,
)
from ge_api.services.trace_metrics import extract_metrics
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, agent_files
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest

CODEX = "sessions/2026/12/01/rollout-2026-12-01T00-00-00-a.jsonl"
CLAUDE = "sessions/projects/-workspace/a.jsonl"
GROK = "sessions/%2Fworkspace/a/events.jsonl"
ANTIGRAVITY = "antigravity-conversation.db"


def _at(ms: int) -> str:
    """An instant *ms* after the run began, as the CLIs write one."""
    return f"2026-12-01T00:00:{ms // 1000:02}.{ms % 1000:03}Z"


def _lines(*rows: dict[str, Any]) -> bytes:
    """A JSONL file of *rows*."""
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


def _codex(*delays: int, model: Any = "gpt-6-luna") -> bytes:
    """A rollout whose calls each start *delay* ms after their input."""
    start = 1_796_083_200_000  # 2026-12-01T00:00:00Z
    rows: list[dict[str, Any]] = [{"type": "turn_context", "payload": {"model": model}}]
    for i, delay in enumerate(delays):
        sent = i * 10_000
        call = {
            "type": "custom_tool_call",
            "internal_chat_message_metadata_passthrough": {
                "create_time": (start + sent + delay + 40) / 1000
            },
        }
        item = {
            "type": "item_completed",
            "item": {"type": "Reasoning"},
            "started_at_ms": start + sent + delay,
        }
        said = {"type": "AgentMessage"}
        later = {**item, "item": said, "started_at_ms": start + sent + delay + 90}
        given = {"type": "custom_tool_call_output", "output": "ok"}
        if i == 0:
            given = {"type": "message", "role": "user"}
        rows += [
            {"timestamp": _at(sent), "type": "response_item", "payload": given},
            # Every other call opens with a tool call, which only its own time dates.
            *(
                {"timestamp": _at(sent + 900), "type": "event_msg", "payload": part}
                for part in ((item, later) if i % 2 == 0 else ())
            ),
            {"timestamp": _at(sent + 950), "type": "response_item", "payload": call},
            {
                "timestamp": _at(sent + 990),
                "type": "event_msg",
                "payload": {"type": "token_count"},
            },
        ]
    return _lines(*rows)


def _claude(*delays: int | None, model: str = "claude-haiku-5-5") -> bytes:
    """A session whose calls open with thinking, or with text for None."""
    rows: list[dict[str, Any]] = []
    for i, delay in enumerate(delays):
        sent = i * 10_000
        said = {"type": "text" if delay is None else "thinking"}
        rows += [
            {"type": "user", "timestamp": _at(sent)},
            {"type": "api-request", "timestamp": _at(sent + 100)},
            {
                "type": "assistant",
                "timestamp": _at(sent + 100 + (delay or 0) + 700),
                "message": {"id": f"m{i}", "model": model, "content": [said]},
                **({} if delay is None else {"thinkingDurationMs": 700}),
            },
            {
                "type": "assistant",
                "timestamp": _at(sent + 5_000),
                "message": {"id": f"m{i}", "model": model, "content": [said]},
                "thinkingDurationMs": 1,
            },
        ]
    return _lines(*rows)


def _grok(*delays: int | None, model: str = "grok-4.7") -> bytes:
    """An event log of one loop per delay; None is a loop with no first token."""
    rows: list[dict[str, Any]] = [{"type": "turn_started", "model_id": model}]
    for i, delay in enumerate(delays):
        began = i * 10_000 + 1_000
        rows.append({"type": "loop_started", "ts": _at(began)})
        rows.append({"type": "phase_changed", "ts": _at(began + 1)})
        if delay is not None:
            rows.append({"type": "first_token", "ts": _at(began + delay)})
    return _lines(*rows)


def _field(number: int, value: bytes | int) -> bytes:
    """One protobuf field: a varint, or bytes with their length."""
    out = bytearray()
    parts = [number << 3 | (0 if isinstance(value, int) else 2)]
    parts.append(value if isinstance(value, int) else len(value))
    for part in parts:
        while part > 127:
            out.append(part & 127 | 128)
            part >>= 7
        out.append(part)
    return bytes(out) + (b"" if isinstance(value, int) else value)


def _antigravity(folder: Path, *delays: int | None, journal: str = "wal") -> bytes:
    """A conversation database with one `gen_metadata` row per call."""
    path = folder / "made.db"
    database = sqlite3.connect(path)
    database.execute(f"PRAGMA journal_mode={journal}")
    database.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer)")
    for i, delay in enumerate(delays):
        call = _field(3, b"a prompt")
        if delay is not None:
            seconds, rest = divmod(delay, 1000)
            call += _field(11, _field(1, seconds) + _field(2, rest * 1_000_000))
        row = _field(1, call) + _field(5, b"\xff text")
        database.execute("INSERT INTO gen_metadata VALUES (?, ?, 0)", (i, row))
    database.commit()
    database.close()
    return path.read_bytes()


async def _stored(trial: Path, agent: str) -> ResolvedTrialArtifacts:
    """The same trial read from a bucket's tree, as a shipped run is."""
    storage = LocalFileStorage(trial.parent / "cas")
    kept = await storage.put_dir_layered(trial)
    entries = decode_layer_manifest(await read_layer_manifest(storage, kept.digest))
    tree = StoredTree(storage, {f"trial/{entry.path}": entry for entry in entries})
    return ResolvedTrialArtifacts(
        uuid4(), PurePosixPath("trial"), PurePosixPath("."), agent, tree
    )


def _metrics(
    folder: Path, agent: str, files: dict[str, bytes], steps: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The projection's measurements for a run that saved *files* under its trial."""
    trial = folder / "trial"
    trace = json.dumps(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": agent, "model_name": "as-traced"},
            "steps": [{"source": "agent", "step_id": n} for n in (1, 2)],
        }
    ).encode()
    homes = [f"steps/{name}/agent" for name in steps] or ["agent"]
    traces = {f"{home}/trajectory.json": trace for home in homes}
    for name, body in (traces | files).items():
        path = trial / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    names = list(steps)
    local = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), trial, folder, agent), names
    )
    stored = extract_metrics(asyncio.run(_stored(trial, agent)), names)
    assert local is not None and stored == local and local["metrics"]["steps"]["value"]
    return local["metrics"]


def _ttft(metrics: dict[str, Any]) -> tuple[Any, ...]:
    """Each percentile's value, then the calls timed and the calls made."""
    p50, p90 = metrics["ttft_p50_ms"], metrics["ttft_p90_ms"]
    assert (p50["covered"], p50["eligible"]) == (p90["covered"], p90["eligible"])
    return p50["value"], p90["value"], p50["covered"], p50["eligible"]


def test_codex_times_each_call_from_its_input_to_its_first_output_item(tmp_path):
    """Reasoning dates a call by its start, a tool call by when it was made."""
    metrics = _metrics(tmp_path, "codex", {f"agent/{CODEX}": _codex(400, 560, 800)})
    assert _ttft(metrics) == (600.0, 760.0, 3, 3)


def test_codex_rows_that_save_no_start_are_not_timed_by_their_end(tmp_path):
    """Codex 0.147.0 saved only when each item ended, which is not its first token."""
    data = Path(__file__).parents[3] / "packages/ge-core/tests/data"
    session = (data / "codex_live/native.jsonl").read_bytes()
    assert "ttft_p50_ms" not in _metrics(tmp_path, "codex", {f"agent/{CODEX}": session})


def test_claude_times_only_calls_that_open_with_thinking(tmp_path):
    """Other calls record no first token, so they count as made but not as timed."""
    session = {f"agent/{CLAUDE}": _claude(500, None, 700)}
    assert _ttft(_metrics(tmp_path, "claude-code", session)) == (600.0, 680.0, 2, 3)


def test_claude_without_request_rows_is_timed_from_the_last_input(tmp_path):
    """A version that logs no request leaves the input row as the call's start."""
    rows = _claude(500, 700).splitlines(keepends=True)
    kept = b"".join(row for row in rows if b"api-request" not in row)
    metrics = _metrics(tmp_path, "claude-code", {f"agent/{CLAUDE}": kept})
    assert _ttft(metrics) == (700.0, 780.0, 2, 2)


def test_grok_times_each_loop_to_its_first_token(tmp_path):
    """A loop that ends with no token is a call without a time."""
    session = {f"agent/{GROK}": _grok(300, None, 500)}
    assert _ttft(_metrics(tmp_path, "grok-build", session)) == (400.0, 480.0, 2, 3)


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_antigravity_reads_each_calls_recorded_time(tmp_path, journal):
    """The CLI stores the time itself, in a database either journal mode wrote."""
    database = _antigravity(tmp_path, 2_500, None, 3_500, journal=journal)
    metrics = _metrics(tmp_path, "antigravity-cli", {f"agent/{ANTIGRAVITY}": database})
    assert _ttft(metrics) == (3_000.0, 3_400.0, 2, 3)


def _logged(folder: Path, *closed: int) -> tuple[bytes, bytes]:
    """A database holding the *closed* calls, and a log that adds 3.5 s then 9 s."""
    _antigravity(folder, *closed)
    path = folder / "made.db"
    database = sqlite3.connect(path)
    for i, seconds in ((1, 3), (2, 9)):
        call = _field(11, _field(1, seconds) + _field(2, 500_000_000 * (i % 2)))
        row = (i, _field(1, call))
        database.execute("INSERT INTO gen_metadata VALUES (?, ?, 0)", row)
        database.commit()
    parts = path.read_bytes(), Path(f"{path}-wal").read_bytes()
    database.close()
    return parts


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        (lambda log: log, (3_500.0, 7_900.0, 3, 3)),
        # The last write was cut short, or its bytes do not match its checksum.
        (lambda log: log[:-1], (3_000.0, 3_400.0, 2, 2)),
        (lambda log: log[:-1] + b"\xff", (3_000.0, 3_400.0, 2, 2)),
        # Pages after the last good one, whose checksums do not follow on.
        (lambda log: log + log[32:], (3_500.0, 7_900.0, 3, 3)),
        (lambda log: b"", (2_500.0, 2_500.0, 1, 1)),
        (lambda log: log[:20], (2_500.0, 2_500.0, 1, 1)),
    ],
    ids=["whole", "cut", "corrupt", "leftover pages", "none", "header cut"],
)
def test_antigravity_calls_still_in_the_write_ahead_log_are_read(
    tmp_path, damage, expected
):
    """A CLI stopped mid-turn leaves its last calls in the `-wal` file beside it."""
    data, log = _logged(tmp_path, 2_500)
    files = {
        f"agent/{ANTIGRAVITY}": data,
        f"agent/{ANTIGRAVITY}-wal": damage(log),
    }
    assert _ttft(_metrics(tmp_path, "antigravity-cli", files)) == expected


def test_an_antigravity_run_whose_every_call_is_in_the_log_is_timed(tmp_path):
    """A run stopped before SQLite copied its log back has no call in the database."""
    data, log = _logged(tmp_path)
    alone = {f"agent/{ANTIGRAVITY}": data}
    metrics = _metrics(tmp_path / "alone", "antigravity-cli", alone)
    assert "ttft_p50_ms" not in metrics
    both = alone | {f"agent/{ANTIGRAVITY}-wal": log}
    metrics = _metrics(tmp_path / "both", "antigravity-cli", both)
    assert _ttft(metrics) == (6_250.0, 8_450.0, 2, 2)


def test_a_log_that_claims_pages_it_lacks_is_not_expanded(tmp_path):
    """The run can write this file: a few bytes must not make 2 TB of empty pages."""
    data, log = _logged(tmp_path)
    size, order = int.from_bytes(log[8:12]), ">" if log[3] & 1 else "<"
    frame = struct.pack(">2I", 1, 2**29) + log[40:48]
    seed = _checksum(log[:24], order, (0, 0))
    total = _checksum(frame[:8] + data[:size], order, seed)
    claimed = log[:32] + frame + struct.pack(">2I", *total) + data[:size]
    with pytest.raises(ValueError, match="names pages"):
        _with_log(data, claimed)


def test_a_log_of_many_commits_builds_the_database_once():
    """The run writes this file: 1,000 commits on a 40 MB database took 37 s."""
    size, pages, page = 512, 65_536, b"\1" * 512
    head = struct.pack(">8I", 0x377F0682, 3_007_000, size, 0, 7, 7, 0, 0)[:24]
    total = _checksum(head, "<", (0, 0))
    log = [head + struct.pack(">2I", *total)]
    for number in range(1, 201):
        frame = struct.pack(">2I", number, pages)
        total = _checksum(frame + page, "<", total)
        log.append(frame + struct.pack(">4I", 7, 7, *total) + page)
    started = time.perf_counter()
    whole = _with_log(bytes(size * pages), b"".join(log))
    assert time.perf_counter() - started < 1
    assert (whole.count(1), len(whole)) == (200 * size, size * pages)


def test_every_step_and_subagent_session_is_pooled(tmp_path):
    """A trial's percentiles cover all its sessions, not the first or an average."""
    beside = CODEX.replace("-a.", "-b.")
    files = {
        f"steps/one/agent/{CODEX}": _codex(100, 200),
        f"steps/one/agent/{beside}": _codex(300),
        f"steps/two/agent/{CODEX}": _codex(1_140),
    }
    metrics = _metrics(tmp_path, "codex", files, steps=("one", "two"))
    assert _ttft(metrics) == (270.0, 888.0, 4, 4)


def test_claude_subagent_sessions_count_with_the_lead(tmp_path):
    """In one committed session a subagent made 42 calls and the lead 10."""
    helper = CLAUDE.replace("a.jsonl", "a/subagents/agent-b.jsonl")
    files = {f"agent/{CLAUDE}": _claude(500), f"agent/{helper}": _claude(700, 900)}
    assert _ttft(_metrics(tmp_path, "claude-code", files)) == (700.0, 860.0, 3, 3)


def test_claude_workflow_agents_count_with_the_lead(tmp_path):
    """Claude Code keeps a workflow's agents one folder below its other subagents."""
    helper = CLAUDE.replace("a.jsonl", "a/subagents/workflows/wf_1/agent-b.jsonl")
    files = {f"agent/{CLAUDE}": _claude(500), f"agent/{helper}": _claude(700, 900)}
    assert _ttft(_metrics(tmp_path, "claude-code", files)) == (700.0, 860.0, 3, 3)


def test_the_call_a_claude_fork_copies_counts_once(tmp_path):
    """A fork's log opens with its parent's call, before the fork's own task."""
    said = {"id": "spawn", "model": "claude-haiku-5-5", "content": []}
    call = _lines({"type": "assistant", "timestamp": _at(9_000), "message": said})
    fork = CLAUDE.replace("a.jsonl", "a/subagents/agent-b.jsonl")
    files = {
        f"agent/{CLAUDE}": _claude(500) + call,
        f"agent/{fork}": _lines({"type": "fork-context-ref"})
        + call
        + _claude(700, 900),
    }
    assert _ttft(_metrics(tmp_path, "claude-code", files)) == (700.0, 860.0, 3, 4)


def test_nothing_before_a_forks_own_task_times_its_call(tmp_path):
    """The parent's request and input were taken for the fork's when it logged none."""

    def fork(task: dict[str, Any]) -> bytes:
        """A log cut into by a fork, whose own call logs no request."""
        parent = _claude(100).splitlines(keepends=True)
        said = {"id": "own", "model": "claude-haiku-5-5"}
        own = {"type": "assistant", "timestamp": _at(9_300), "message": said}
        return b"".join(
            [
                *parent[:2],
                _lines({"type": "fork-context-ref"}),
                parent[1],
                _lines({"type": "attachment", "timestamp": _at(200)}),
                *parent[2:],
                _lines({"type": "user", **task}, {**own, "thinkingDurationMs": 700}),
            ]
        )

    files = {
        f"agent/{CLAUDE}": fork({"timestamp": _at(8_000)}),
        f"agent/{CLAUDE.replace('/a.', '/b.')}": fork({}),
    }
    assert _ttft(_metrics(tmp_path, "claude-code", files)) == (600.0, 600.0, 1, 2)


def _failed(ms: int) -> bytes:
    """The row Claude Code writes for a request the API refused."""
    said = {"id": "s", "model": "<synthetic>", "content": [{"type": "text"}]}
    return _lines({"type": "assistant", "timestamp": _at(ms), "message": said})


def test_an_alias_counts_when_the_sessions_name_no_other_model(tmp_path):
    """A CLI can write another name than the trace; an API error's row names none."""
    files = {f"agent/{CLAUDE}": _claude(500, 500, model="sonnet") + _failed(9_000)}
    assert _ttft(_metrics(tmp_path, "claude-code", files)) == (500.0, 500.0, 2, 2)


def test_two_models_that_are_not_the_traced_one_give_no_value(tmp_path):
    """The busier of the two may be a helper, so neither is taken for the trial's."""
    beside = CLAUDE.replace("/a.", "/b.")
    files = {
        f"agent/{CLAUDE}": _claude(500, model="sonnet"),
        f"agent/{beside}": _claude(9, 9, 9, model="claude-haiku-4-5"),
    }
    assert "ttft_p50_ms" not in _metrics(tmp_path, "claude-code", files)


@pytest.mark.parametrize(
    ("agent", "files"),
    [
        ("codex", {}),
        ("claude-code", {f"agent/{CLAUDE}": _claude(None)}),
        ("grok-build", {f"agent/{GROK}": _grok(-5)}),
        ("goose", {f"agent/{CODEX}": _codex(400)}),
        ("antigravity-cli", {f"agent/{ANTIGRAVITY}": b"not a database"}),
        ("codex", {f"agent/{CODEX}": b'["response_item"]\n'}),
        ("codex", {f"agent/{CODEX}": _codex(400, model=["a"])}),
    ],
)
def test_a_trial_with_no_usable_time_has_no_value(tmp_path, agent, files):
    """No session, no timed call, an unlisted CLI or a malformed file leaves the
    measure out, never zero, and the trace's other measures stand."""
    metrics = _metrics(tmp_path, agent, files)
    assert not {"ttft_p50_ms", "ttft_p90_ms"} & set(metrics)


def test_a_line_cut_short_ends_its_file_and_keeps_the_calls_before_it(tmp_path):
    """A CLI stopped at its time limit leaves half a line behind."""
    cut = _codex(400) + b'{"type": "response_item", "payload": {"text": "' + b"[" * 9
    files = {f"agent/{CODEX}": cut, f"agent/{CODEX.replace('-a.', '-b.')}": _codex(600)}
    assert _ttft(_metrics(tmp_path, "codex", files)) == (500.0, 580.0, 2, 2)


def test_the_traced_model_wins_over_a_busier_helper(tmp_path):
    """The model the trace names is the trial's own, whatever its provider prefix."""
    beside = CODEX.replace("-a.", "-b.")
    files = {
        f"agent/{CODEX}": _codex(400, model="openai/as-traced"),
        f"agent/{beside}": _codex(1, 2, 3),
    }
    assert _ttft(_metrics(tmp_path, "codex", files)) == (400.0, 400.0, 1, 1)


def test_a_call_the_run_was_stopped_in_counts(tmp_path):
    """The usage row that closes a Codex call never came."""
    whole = _codex(400, 600).splitlines(keepends=True)
    assert b"token_count" in whole[-1]
    files = {f"agent/{CODEX}": b"".join(whole[:-1])}
    assert _ttft(_metrics(tmp_path, "codex", files)) == (520.0, 616.0, 2, 2)


def test_a_forked_codex_session_counts_only_its_own_calls(tmp_path):
    """A forked child's log starts with a copy of its parent's."""
    parent = [json.loads(line) for line in _codex(100, 100).splitlines()]
    child = [json.loads(line) for line in _codex(900).splitlines()]
    meta = {"subagent_history_start_ordinal": 1 + len(parent)}
    rows = [{"type": "session_meta", "payload": meta}, *parent, *child]
    log = _lines(*({**row, "ordinal": i} for i, row in enumerate(rows)))
    files = {
        f"agent/{CODEX}": _codex(100, 100),
        f"agent/{CODEX.replace('-a.', '-b.')}": log,
    }
    assert _ttft(_metrics(tmp_path, "codex", files)) == (140.0, 748.0, 3, 3)


def _traced(folder: Path, **files: bytes) -> ResolvedTrialArtifacts:
    """A Grok Build trial that saved each of *files* as one session's log."""
    for name, data in files.items():
        path = folder / f"agent/sessions/w/{name}/events.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
    return ResolvedTrialArtifacts(uuid4(), folder, folder, "grok-build")


@pytest.mark.parametrize("names", ["one", "a new one in every row"])
def test_many_sessions_need_memory_for_one_file_and_the_delays(tmp_path, names):
    """256 MB in 5 files took 259 MiB while every parsed call was kept."""
    import tracemalloc

    def log(at: int) -> bytes:
        """One session of 2,000 calls."""
        rows = _grok(250, model="grok-4.7")
        if names == "one":
            return rows * 2_000
        return b"".join(_grok(250, model=f"m{at}-{i}") for i in range(2_000))

    logs = {f"s{at}": log(at) for at in range(8)}
    trial = _traced(tmp_path, **logs)
    largest = max(map(len, logs.values()))
    session_ttft(trial, None, "grok-4.7", 1 << 26)
    tracemalloc.start()
    try:
        found = session_ttft(trial, None, "grok-4.7", 1 << 26)
        assert tracemalloc.get_traced_memory()[1] < 5 * largest
    finally:
        tracemalloc.stop()
    assert (found and found[1:]) == ((16_000, 16_000) if names == "one" else None)


def test_a_file_is_let_go_before_the_next_is_read(monkeypatch):
    """Six files of 10 MB took 31 MB while the file before was still held."""
    held: list[int] = []

    class Log(bytes):
        """One file's bytes, counted while they are alive."""

        def __del__(self) -> None:
            """Count them out."""
            held.pop()

    def files(*_: Any) -> Any:
        """Three files, each read only once the one before is gone."""
        for at in range(3):
            assert held == []
            held.append(at)
            yield [Log(_grok(250, model="grok-4.7"))]

    monkeypatch.setattr("ge_api.services.session_ttft.agent_files", files)
    trial = ResolvedTrialArtifacts(uuid4(), Path(), Path(), "grok-build")
    assert session_ttft(trial, None, "grok-4.7", 1) == ((250.0, 250.0), 3, 3)


def test_a_stored_trials_own_files_are_read_beside_a_steps(tmp_path):
    """The two folders lie at different depths, and a local tree gives both."""
    trial = tmp_path / "trial"
    for home in ("agent", "steps/one/agent"):
        (trial / home / CODEX).parent.mkdir(parents=True)
        (trial / home / CODEX).write_bytes(_codex(400))
    stored = asyncio.run(_stored(trial, "codex"))
    local = ResolvedTrialArtifacts(uuid4(), trial, trial, "codex")
    for artifacts in (local, stored):
        found = session_ttft(artifacts, ["", "one"], "gpt-6-luna", 1 << 20)
        assert found is not None
        assert found[1:] == (2, 2)


def test_a_stored_file_at_the_top_of_its_folder_is_read_once(tmp_path):
    """A path with fewer folders than a step's splits the same way at both depths."""
    trial = tmp_path / "trial"
    for home in ("agent", "steps/one/agent"):
        (trial / home).mkdir(parents=True)
        (trial / home / "usage.json").write_text(home)
    stored = asyncio.run(_stored(trial, "codex"))
    files = agent_files(stored, ["", "one"], re.compile("usage.json"), ("",), 99)
    assert sorted(files) == [[b"agent"], [b"steps/one/agent"]]


def test_the_stored_files_are_listed_once_for_all_steps():
    """4,000 steps of three files took 1.4 s when each step went through all."""

    class Listed(dict[str, Any]):
        """Stored entries that count how often they are gone through."""

        passes = 0

        def __iter__(self) -> Any:
            """Count one pass."""
            self.passes += 1
            return super().__iter__()

    steps = [f"s{i}" for i in range(50)]
    entries = Listed({f"trial/steps/{name}/agent/{CODEX}": None for name in steps})
    trial = PurePosixPath("trial")
    tree = StoredTree(LocalFileStorage(Path("unused")), entries)
    resolved = ResolvedTrialArtifacts(uuid4(), trial, trial, "codex", tree)
    pattern = SESSION_READERS["codex"].pattern
    assert len([*agent_files(resolved, steps, pattern, ("",), 1)]) == 50
    assert entries.passes == 1


def _altered(folder: Path, script: str) -> bytes:
    """A database with one call timed at 2.5 s, after *script* ran in it."""
    _antigravity(folder, 2_500, journal="delete")
    with sqlite3.connect(folder / "made.db") as database:
        database.executescript(script)
    database.close()
    return (folder / "made.db").read_bytes()


@pytest.mark.parametrize(
    "script",
    [
        "ALTER TABLE gen_metadata RENAME TO kept;"
        "CREATE VIEW gen_metadata AS SELECT * FROM kept",
        "ALTER TABLE gen_metadata ADD COLUMN more AS (idx + 1)",
        "CREATE TABLE other (a, b AS (a + 1) NOT NULL)",
    ],
    ids=["view", "generated column", "generated column elsewhere"],
)
def test_a_database_that_runs_its_own_sql_is_not_read(tmp_path, script):
    """The run can write this file, so a query or expression in it never runs."""
    files = {f"agent/{ANTIGRAVITY}": _altered(tmp_path, script)}
    assert "ttft_p50_ms" not in _metrics(tmp_path, "antigravity-cli", files)


def test_a_databases_own_check_rules_are_not_run(tmp_path):
    """An 8 KB file whose rule built a large text held `quick_check` for 27 s."""
    script = (
        "ALTER TABLE gen_metadata RENAME TO kept;"
        "CREATE TABLE gen_metadata (idx, data, size, CHECK (idx < 0));"
        "PRAGMA ignore_check_constraints=ON;"
        "INSERT INTO gen_metadata SELECT * FROM kept"
    )
    files = {f"agent/{ANTIGRAVITY}": _altered(tmp_path, script)}
    metrics = _metrics(tmp_path, "antigravity-cli", files)
    assert _ttft(metrics) == (2_500.0, 2_500.0, 1, 1)


def test_a_call_antigravity_saved_no_data_for_keeps_the_others_time(tmp_path):
    """The CLI's schema allows an empty row, which counts as an untimed call."""
    script = "INSERT INTO gen_metadata (idx, data, size) VALUES (1, NULL, 0)"
    files = {f"agent/{ANTIGRAVITY}": _altered(tmp_path, script)}
    metrics = _metrics(tmp_path, "antigravity-cli", files)
    assert _ttft(metrics) == (2_500.0, 2_500.0, 1, 2)


@pytest.mark.parametrize("shared", ["child page", "blob"])
def test_a_database_that_uses_a_page_twice_is_not_read(tmp_path, shared):
    """28 KB of pages sharing one child kept the reader busy for over 15 s."""
    script = "UPDATE gen_metadata SET data = CAST(data || zeroblob(5000) AS BLOB);"
    if shared == "blob":
        script += "INSERT INTO gen_metadata SELECT * FROM gen_metadata"
    data = bytearray(_altered(tmp_path, script))
    table = data[4096:8192]
    if shared == "blob":
        # Each row ends with the number of the page its blob goes on in.
        second = struct.unpack(">H", table[8:10])[0]
        data[4096 + second - 4 : 4096 + second] = table[-4:]
    else:
        pages = len(data) // 4096 + 1
        cells = struct.pack(">IBIB", pages, 1, pages, 2)
        head = struct.pack(">BHHHBI2H", 5, 0, 2, 4086, 0, pages, 4086, 4091)
        data[4096:8192] = head.ljust(4086, b"\0") + cells
        data[28:32] = struct.pack(">I", pages)
        data += table
    files = {f"agent/{ANTIGRAVITY}": bytes(data)}
    assert "ttft_p50_ms" not in _metrics(tmp_path, "antigravity-cli", files)


def test_a_linked_session_file_is_not_followed(tmp_path):
    """A run can plant a link, and the reader opens only the trial's own files."""
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(_codex(400))
    link = tmp_path / "trial/agent" / CODEX
    link.parent.mkdir(parents=True)
    _metrics(tmp_path, "codex", {})
    link.symlink_to(outside)
    trial = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    result = extract_metrics(trial, [])
    assert result is not None and "ttft_p50_ms" not in result["metrics"]


def test_a_session_past_the_fold_limit_has_no_value(tmp_path, monkeypatch):
    """The transcript fold's own size limit holds for a session file too."""
    session = {f"agent/{CODEX}": _codex(400)}
    monkeypatch.setattr(trace_metrics, "MAX_METRIC_FOLD_BYTES", 50)
    assert "ttft_p50_ms" not in _metrics(tmp_path, "codex", session)


def test_a_projection_from_before_the_sessions_were_read_is_stale(tmp_path):
    """The start pass re-reads version 10, and a current one serves the times."""
    _metrics(tmp_path, "codex", {f"agent/{CODEX}": _codex(400)})
    trial = ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex")
    row = {"source_revision": "r", "document": extract_metrics(trial, [])}
    old = TrialMetricProjection(extractor_version=10, **row)
    assert trace_metrics.current_projection(old, "r") is None
    new = TrialMetricProjection(extractor_version=11, **row)
    served = trace_metrics.current_projection(new, "r")
    assert served is not None and served["metrics"]["ttft_p50_ms"]["value"] == 400.0


def test_a_bucket_outage_fails_the_read_instead_of_storing_a_blank(tmp_path):
    """A stored projection is final, so an outage never looks like no time."""
    _metrics(tmp_path, "codex", {f"agent/{CODEX}": _codex(400)})
    resolved = asyncio.run(_stored(tmp_path / "trial", "codex"))
    assert resolved.tree is not None
    digest = resolved.tree.entries[f"trial/agent/{CODEX}"].digest
    storage = resolved.tree.storage
    whole = storage.open_reader

    class Down(io.RawIOBase):
        """A stream whose bucket does not answer."""

        def readinto(self, _target: Any) -> int:
            """Fail as a transport does."""
            raise ConnectionError("bucket")

    def reader(wanted: str, **kwargs: Any) -> Any:
        """Only the session's object is out of reach."""
        return Down() if wanted == digest else whole(wanted, **kwargs)

    storage.open_reader = reader  # type: ignore[method-assign]
    with pytest.raises(LaneOutputUnavailable):
        extract_metrics(resolved, [])
