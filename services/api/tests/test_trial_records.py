"""A finished trial's files as rows: what is kept, what stays a file, who reads it."""

import hashlib
import itertools
import json
import logging
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePath
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_trial_artifacts_api import RUNNER

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialRecord,
    TrialRecordFile,
    TrialRecordText,
    TrialStep,
)
from ge_api.services import trial_records
from ge_api.services.trace_metrics import source_revision
from ge_api.services.trial_artifacts import (
    ArtifactDownload,
    ResolvedTrialArtifacts,
    TrialFileListing,
    TrialFileRead,
)
from ge_api.services.trial_records import (
    BATCH_CHARS,
    RECORD_VERSION,
    SEARCH_LEAD_CHARS,
    TEXT_CHUNK_CHARS,
    TEXT_WINDOW_CHARS,
    _copy_file,
    _drop,
    _first_match,
    _Row,
    _seal,
    _step_columns,
    file_rows,
    next_batch,
    record_kind,
    record_paths,
    recorded,
    recorded_file,
    recorded_outline,
    recorded_paths,
    recorded_steps,
    recorded_window,
    refresh_stale_records,
    save_trial_records,
    saved_group_tasks,
    storable,
    trials_missing_records,
    walks,
    write_batch,
)
from ge_cli_core import file_scrub
from ge_cli_core.native_projection_registry import HARNESS_LIVE_PROFILES
from ge_core.ports.identity import Principal, Role
from ge_core.ports.secrets import SecretStore

#: Trajectories Harbor wrote for real runs: one Claude run and one Codex run.
CAPTURED = Path(__file__).resolve().parents[3] / "packages" / "ge-core" / "tests"
CLAUDE_CODE_TRACE = CAPTURED / "fixtures" / "claude-code-2.1.190-trajectory.json"
CODEX_TRACE = CAPTURED / "data" / "codex_live" / "trajectory.json"
#: The trial folder the shared test helpers write.
TRIAL = "widget__abc1234"


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (f"{TRIAL}/steps/security/agent/trajectory.json", "trajectory"),
        (f"{TRIAL}/agent/trajectory.json", "trajectory"),
        ("harbor.log", "log"),
        ("job.log", "log"),
        (f"{TRIAL}/trial.log", "log"),
        (f"{TRIAL}/exception.txt", "log"),
        (f"{TRIAL}/image-build-environment.jsonl", "log"),
        ("result.json", "grading"),
        (f"{TRIAL}/result.json", "grading"),
        (f"{TRIAL}/verifier/ctrf.json", "grading"),
        (f"{TRIAL}/verifier/artifacts/report.txt", "grading"),
        (f"{TRIAL}/steps/validator/verifier/reward-details.json", "grading"),
        (f"{TRIAL}/steps/tests/verifier/test-stdout.txt", "grading"),
        # Raw agent output, retained outputs and run settings stay files.
        (f"{TRIAL}/steps/security/agent/codex.txt", None),
        (f"{TRIAL}/agent/claude-code.txt", None),
        (f"{TRIAL}/agent/grok-build-cli.log", None),
        (f"{TRIAL}/agent/mini-swe-agent.trajectory.json", None),
        (f"{TRIAL}/steps/x/agent/sessions/2026/10/22/rollout-1.jsonl", None),
        (f"{TRIAL}/steps/x/state/files/workspace/review/findings.json", None),
        (f"{TRIAL}/steps/x/artifacts/manifest.json", None),
        (f"{TRIAL}/artifacts/output.tar.gz", None),
        (f"{TRIAL}/config.json", None),
        (f"{TRIAL}/lock.json", None),
        (f"{TRIAL}/result.json.pre-regrade", None),
    ],
)
def test_a_path_says_what_it_records(path, kind):
    """The shapes come from 800 sampled production trials on Nov 1."""
    assert record_kind(path, TRIAL) == kind


@pytest.mark.parametrize("agent", [*sorted(HARNESS_LIVE_PROFILES), "new-cli"])
def test_a_failed_runs_cli_log_records_under_its_registered_name(agent):
    """An agent folder with no ATIF failed; its CLI's own log records, by the name the
    harness registry gives it, while a file outside `FAILED_RUN_LOGS` there does not."""
    row = HARNESS_LIVE_PROFILES.get(agent)
    log = row.agent_log_name if row else f"{agent}.txt"
    failed = [f"{TRIAL}/agent/{log}", f"{TRIAL}/agent/state.db", f"{TRIAL}/trial.log"]
    paired = [f"{TRIAL}/steps/a/agent/{log}", f"{TRIAL}/steps/a/agent/trajectory.json"]

    kinds = recorded([*failed, *paired], TRIAL, agent)

    assert kinds == {
        f"{TRIAL}/agent/{log}": "log",
        f"{TRIAL}/trial.log": "log",
        f"{TRIAL}/steps/a/agent/trajectory.json": "trajectory",
    }


def test_listing_walks_only_where_records_live():
    """A run with thousands of retained outputs cannot push a log out of the listing."""
    for directory in (
        "",
        TRIAL,
        f"{TRIAL}/agent",
        f"{TRIAL}/steps",
        f"{TRIAL}/steps/security",
        f"{TRIAL}/steps/security/agent",
        f"{TRIAL}/steps/security/verifier/artifacts",
    ):
        assert walks(directory, TRIAL), directory
    for directory in (
        f"{TRIAL}/artifacts",
        f"{TRIAL}/agent/sessions",
        f"{TRIAL}/steps/security/state",
        f"{TRIAL}/steps/security/agent/sessions",
    ):
        assert not walks(directory, TRIAL), directory


def test_a_value_postgres_refuses_keeps_its_place():
    """No NUL, unpaired surrogate or NaN reaches a text or JSONB column."""
    value = {
        "a\x00": ["x\x00y", {"b": "\ud83d"}],
        "n": 1,
        "cost": 0.5,
        "lost": float("nan"),
        "over": float("inf"),
        "pair": "\U0001f600",
    }
    assert storable(value) == {
        "a�": ["x�y", {"b": "?"}],
        "n": 1,
        "cost": 0.5,
        "lost": None,
        "over": None,
        "pair": "\U0001f600",
    }


PRINCIPAL = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
FINISHED = datetime(2026, 11, 1, tzinfo=UTC)
#: The copy every row built below belongs to.
RECORD = uuid4()


def _resolved() -> ResolvedTrialArtifacts:
    """A resolved local run tree: a codex trial folder named `TRIAL`."""
    return ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePath("jobs/job-1") / TRIAL,
        job_dir=PurePath("jobs/job-1"),
        agent_name="codex",
    )


def _file(path: str, *, previewable: bool = True) -> TrialFileRead:
    """A run-folder file row as a listing serves it."""
    return TrialFileRead(
        path=path,
        media_type="text/plain",
        size_bytes=10,
        previewable=previewable,
        downloadable=True,
    )


def _session(**reads: AsyncMock) -> AsyncSession:
    """A session whose awaited reads are the mocks given by name."""
    # Reads run on mocks: a test pins the values a statement binds and what the code
    # does with the rows; row order and SQL text are not checkable without a database.
    return cast(AsyncSession, SimpleNamespace(**reads))


def _trial_and_job() -> tuple[Trial, JobSubmission]:
    """A finished trial and its job, shaped as ingest writes them."""
    job = JobSubmission(job_id=uuid4(), output_dir="gs://out/job-1")
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        finished_at=FINISHED,
        harbor_payload={"agent_result": {"n_output_tokens": 3}},
    )
    return trial, job


def _record_file(path: str = f"{TRIAL}/agent/codex.txt") -> TrialRecordFile:
    """A recorded log file's row, as a reader finds it."""
    return TrialRecordFile(
        record_id=RECORD,
        path=path,
        kind="log",
        media_type="text/plain",
        size_bytes=1,
        digest="sha256:0",
    )


class _Stream:
    """A server-side cursor over (position, text) rows, closed by its reader."""

    def __init__(self, rows: list[tuple[int, str]]) -> None:
        """Hold the rows the cursor yields."""
        self._rows = rows
        self.close = AsyncMock()

    async def __aiter__(self):
        """Yield each queued row."""
        for row in self._rows:
            yield row


def _chunk(length: int, *, at: int | None = None, put: str = "") -> str:
    """A *length*-character text chunk of dots, with *put* written at index *at*."""
    text = "." * length
    return text if at is None else text[:at] + put + text[at + len(put) :]


@pytest.mark.parametrize("cut", [1, 2, 3])
async def test_a_needle_split_across_two_chunks_is_found_where_it_starts(cut):
    """The tail kept from one chunk joins the next, whichever side holds most of it."""
    needle = "abcd"
    first = _chunk(TEXT_CHUNK_CHARS, at=TEXT_CHUNK_CHARS - cut, put=needle[:cut])
    second = needle[cut:] + _chunk(10)
    session = _session(
        stream=AsyncMock(return_value=_Stream([(0, first), (1, second)]))
    )

    found = await _first_match(session, _record_file(), needle, 0)

    assert found == TEXT_CHUNK_CHARS - cut


async def test_a_match_before_the_offset_is_passed_over_in_the_first_chunk_only():
    """The offset skips into the first chunk read, never into the chunks after it."""
    offset = TEXT_CHUNK_CHARS + 50
    first = _chunk(TEXT_CHUNK_CHARS, at=10, put="needle")
    second = _chunk(TEXT_CHUNK_CHARS, at=10, put="needle")
    session = _session(
        stream=AsyncMock(return_value=_Stream([(1, first), (2, second)]))
    )

    found = await _first_match(session, _record_file(), "needle", offset)

    assert found == 2 * TEXT_CHUNK_CHARS + 10


async def test_a_match_after_the_offset_in_the_first_chunk_is_found_there():
    """The first chunk is searched from the offset, and a hit counts from its start."""
    offset = TEXT_CHUNK_CHARS + 50
    first = _chunk(TEXT_CHUNK_CHARS, at=200, put="needle")
    session = _session(stream=AsyncMock(return_value=_Stream([(1, first)])))

    found = await _first_match(session, _record_file(), "needle", offset)

    assert found == TEXT_CHUNK_CHARS + 200


@pytest.mark.parametrize(
    ("query", "rows", "expected"),
    [
        ("NeedLE", [(0, _chunk(300, at=120, put="a NEEDle here"))], 122),
        ("needle", [(0, _chunk(300)), (1, _chunk(300))], None),
    ],
)
async def test_a_search_is_case_blind_and_always_closes_its_cursor(
    query, rows, expected
):
    """A hit or a miss, the stream is closed, and the query is casefolded to match."""
    stream = _Stream(rows)
    session = _session(stream=AsyncMock(return_value=stream))

    found = await _first_match(session, _record_file(), query, 0)

    assert found == expected
    stream.close.assert_awaited_once()


def _window_session(
    *, texts: list[str], stream: list[tuple[int, str]] | None = None
) -> tuple[AsyncSession, AsyncMock]:
    """A session whose chunk read answers *texts*, and whose search reads *stream*."""
    scalars = AsyncMock(return_value=texts)
    reads = {"scalars": scalars}
    if stream is not None:
        reads["stream"] = AsyncMock(return_value=_Stream(stream))
    return _session(**reads), scalars


def _bound(read: AsyncMock) -> dict[str, Any]:
    """The values the one statement awaited on *read* binds, by parameter name."""
    [(args, _)] = read.await_args_list
    return dict(args[0].compile().params)


@pytest.mark.parametrize(
    ("chars", "offset", "content_chars", "next_offset"),
    [
        (TEXT_WINDOW_CHARS, 0, TEXT_WINDOW_CHARS, None),
        (TEXT_WINDOW_CHARS + 1, 0, TEXT_WINDOW_CHARS, TEXT_WINDOW_CHARS),
        (30_000, 10_000, 20_000, None),
        (TEXT_CHUNK_CHARS, 40_000, TEXT_WINDOW_CHARS, 40_000 + TEXT_WINDOW_CHARS),
    ],
)
async def test_a_window_says_whether_more_follows_only_when_it_does(
    chars, offset, content_chars, next_offset
):
    """The window ends at its size; the next offset is None once the file ends there."""
    session, _ = _window_session(texts=[_chunk(chars)])

    window = await recorded_window(session, _record_file(), {"offset": offset})

    assert window == {
        "content": _chunk(content_chars),
        "offset": offset,
        "next_offset": next_offset,
    }


async def test_a_window_past_the_first_chunk_starts_inside_the_chunk_it_reads():
    """Only the chunks an offset overlaps are read, so it slices from its place in the
    first of them."""
    second = "".join(str(i % 10) for i in range(TEXT_CHUNK_CHARS))
    session, _ = _window_session(texts=[second])

    window = await recorded_window(
        session, _record_file(), {"offset": TEXT_CHUNK_CHARS + 4_464}
    )

    assert window["content"] == second[4_464 : 4_464 + TEXT_WINDOW_CHARS]
    assert window["offset"] == TEXT_CHUNK_CHARS + 4_464


@pytest.mark.parametrize(("given", "offset"), [(-5, 0), ("7", 7), (None, 0)])
async def test_a_window_offset_is_a_whole_number_never_below_the_start(given, offset):
    """A negative or text offset from a model's tool call becomes a safe start."""
    # A non-numeric offset raises at every `int(args.get("offset", 0))` site in Task QA;
    # that shared argument handling owns its test, not this window.
    session, _ = _window_session(texts=[_chunk(100)])
    args = {} if given is None else {"offset": given}

    window = await recorded_window(session, _record_file(), args)

    assert window["offset"] == offset


async def test_a_search_hit_opens_the_window_a_little_before_the_match():
    """The window leads the hit by `SEARCH_LEAD_CHARS`, so it shows what came before."""
    hit = 50_000
    first = _chunk(TEXT_CHUNK_CHARS, at=hit, put="needle")
    second = _chunk(10_000)
    session, scalars = _window_session(
        texts=[first, second], stream=[(0, first), (1, second)]
    )

    window = await recorded_window(session, _record_file(), {"search": "needle"})

    assert window["offset"] == hit - SEARCH_LEAD_CHARS
    assert window["next_offset"] == hit - SEARCH_LEAD_CHARS + TEXT_WINDOW_CHARS
    assert len(window["content"]) == TEXT_WINDOW_CHARS
    assert window["content"][SEARCH_LEAD_CHARS:][:6] == "needle"
    scalars.assert_awaited_once()


async def test_a_search_hit_near_the_start_opens_the_window_at_the_start():
    """A hit nearer the start than the lead never asks for a negative offset."""
    first = _chunk(2_000, at=500, put="needle")
    session, _ = _window_session(texts=[first], stream=[(0, first)])

    window = await recorded_window(session, _record_file(), {"search": "needle"})

    assert window["offset"] == 0
    assert window["content"][500:506] == "needle"


async def test_a_search_hit_on_the_first_character_is_found_at_zero():
    """A match at index 0 still counts as found and opens the window at the start."""
    first = "needle" + _chunk(2_000)
    session, _ = _window_session(texts=[first], stream=[(0, first)])

    window = await recorded_window(session, _record_file(), {"search": "needle"})

    assert window["offset"] == 0
    assert window["content"][:6] == "needle"


async def test_a_search_with_no_hit_reads_no_window():
    """No match answers an empty result without reading a window of the file."""
    session, scalars = _window_session(texts=[], stream=[(0, _chunk(100))])

    window = await recorded_window(session, _record_file(), {"search": "needle"})

    assert window == {"matches": [], "content": ""}
    scalars.assert_not_awaited()


async def test_a_search_starts_from_the_offset_the_reader_gave():
    """An earlier hit is passed over when the call asks to read from further on."""
    early = _chunk(TEXT_CHUNK_CHARS, at=10, put="needle")
    late = _chunk(TEXT_CHUNK_CHARS, at=30_000, put="needle")
    session, _ = _window_session(texts=[late], stream=[(1, early), (2, late)])

    window = await recorded_window(
        session, _record_file(), {"search": "needle", "offset": TEXT_CHUNK_CHARS + 50}
    )

    assert window["offset"] == 2 * TEXT_CHUNK_CHARS + 30_000 - SEARCH_LEAD_CHARS


async def test_a_search_hit_stays_in_view_when_case_folding_lengthens_the_text():
    """Folding lengthens `ß`, so the found position runs ahead; the lead covers it."""
    # A hit behind more than SEARCH_LEAD_CHARS lengthened characters leaves the window:
    # the limit `_first_match` records, shared by `QaTools.text_window`, not fixed here.
    text = _chunk(1_500) + "ß" * 40 + "needle" + _chunk(100)
    session, _ = _window_session(texts=[text], stream=[(0, text)])

    window = await recorded_window(session, _record_file(), {"search": "needle"})

    assert window["offset"] <= text.index("needle")
    assert "needle" in window["content"]


async def test_a_window_read_is_scoped_to_its_file_and_the_chunks_it_spans():
    """The chunk read binds the file's record and path and the two chunk bounds."""
    session, scalars = _window_session(texts=[_chunk(100)])

    await recorded_window(session, _record_file(), {"offset": 60_000})

    assert _bound(scalars) == {
        "record_id_1": RECORD,
        "path_1": _record_file().path,
        "position_1": 60_000 // TEXT_CHUNK_CHARS,
        "position_2": (60_000 + TEXT_WINDOW_CHARS) // TEXT_CHUNK_CHARS,
    }


async def test_a_search_cursor_is_scoped_to_its_file_from_the_offsets_chunk():
    """The search stream binds the file's record and path and the first chunk."""
    stream = AsyncMock(return_value=_Stream([]))

    await _first_match(
        _session(stream=stream), _record_file(), "needle", TEXT_CHUNK_CHARS + 50
    )

    assert _bound(stream) == {
        "record_id_1": RECORD,
        "path_1": _record_file().path,
        "position_1": 1,
    }


def _trajectory(*members: tuple[str, Any]) -> str:
    """A trajectory file's text with its members in the order given."""
    body = ", ".join(
        f"{json.dumps(key)}: {json.dumps(value)}" for key, value in members
    )
    return "{" + body + "}"


def _pieces(text: str, size: int) -> list[str]:
    """*text* in pieces of *size* characters, as a download hands it over."""
    return [text[start : start + size] for start in range(0, len(text), size)]


def _serve(monkeypatch, row: TrialFileRead, chunks) -> ResolvedTrialArtifacts:
    """Serve *chunks* as the scrubbed download of *row*'s file in a new resolve."""
    resolved = _resolved()

    def opened(given: ResolvedTrialArtifacts, path: str) -> ArtifactDownload:
        """The download for the one file the test names; any other ask fails."""
        assert (given, path) == (resolved, row.path)
        return ArtifactDownload(
            name=path,
            kind="run-file",
            media_type=row.media_type,
            filename="served",
            chunks=iter(chunks),
        )

    monkeypatch.setattr(trial_records, "open_run_file_download", opened)
    return resolved


@pytest.mark.parametrize(
    ("step", "step_id", "source", "tools", "body"),
    [
        (
            {
                "step_id": 3,
                "source": "agent",
                "tool_calls": [{"function_name": "Bash"}],
            },
            3,
            "agent",
            ["Bash"],
            {
                "step_id": 3,
                "source": "agent",
                "tool_calls": [{"function_name": "Bash"}],
            },
        ),
        (
            {"step_id": True, "source": 7},
            None,
            None,
            [],
            {"step_id": True, "source": 7},
        ),
        (
            {"step_id": "3", "message": "a\x00b"},
            None,
            None,
            [],
            {"step_id": "3", "message": "a�b"},
        ),
    ],
)
def test_a_step_row_keeps_an_integer_id_and_a_text_source_only(
    step, step_id, source, tools, body
):
    """Postgres columns are integer and text: anything else is stored as None."""
    columns = _step_columns(4, step, {})

    assert "index" not in columns
    assert (
        columns["position"],
        columns["step_id"],
        columns["source"],
        columns["tool_names"],
        columns["body"],
    ) == (4, step_id, source, tools, body)


def test_a_file_the_platform_will_not_serve_has_no_rows(monkeypatch):
    """No download leaves the file to its readers: not even a file row is written."""
    monkeypatch.setattr(trial_records, "open_run_file_download", lambda *_: None)

    rows = list(file_rows(_resolved(), _file(f"{TRIAL}/trial.log"), "log", RECORD))

    assert rows == []


def test_a_real_trajectory_is_recorded_a_step_at_a_time_then_as_a_file(monkeypatch):
    """Harbor's captured codex trajectory: one row per step, then the file's own."""
    text = CODEX_TRACE.read_text()
    document = json.loads(text)
    path = f"{TRIAL}/steps/security/agent/trajectory.json"
    row = _file(path)
    resolved = _serve(monkeypatch, row, _pieces(text, 3_000))

    *steps, (table, file) = list(file_rows(resolved, row, "trajectory", RECORD))

    count = len(document["steps"])
    assert [kind for kind, _ in steps] == [TrialStep] * count
    assert [step["position"] for _, step in steps] == list(range(count))
    assert [step["body"] for _, step in steps] == document["steps"]
    assert {(step["record_id"], step["path"]) for _, step in steps} == {(RECORD, path)}
    assert table is TrialRecordFile
    assert file == {
        "record_id": RECORD,
        "path": path,
        "kind": "trajectory",
        "phase": "security",
        "media_type": "text/plain",
        "size_bytes": len(text.encode()),
        "digest": f"sha256:{hashlib.sha256(text.encode()).hexdigest()}",
        "step_count": count,
        "details": {
            name: document[name] for name in ("agent", "session_id", "final_metrics")
        },
    }


@pytest.mark.parametrize(("harness", "errors"), [("claude-code", 1), ("codex", None)])
def test_a_steps_tool_errors_follow_the_harness_the_trajectory_names(
    monkeypatch, harness, errors
):
    """Only harnesses that record failures give a count; the agent member says which."""
    failing = {
        "step_id": 1,
        "source": "agent",
        "observation": {"results": [{"extra": {"tool_result_is_error": True}}]},
    }
    text = _trajectory(("agent", {"name": harness}), ("steps", [failing]))
    row = _file(f"{TRIAL}/agent/trajectory.json")
    resolved = _serve(monkeypatch, row, [text])

    (_, step), *_ = list(file_rows(resolved, row, "trajectory", RECORD))

    assert step["tool_errors"] == errors


def test_an_agent_after_the_steps_leaves_the_trajectory_a_file(monkeypatch):
    """An outline needs the agent first, which Harbor writes: a later one is refused."""
    text = _trajectory(
        ("steps", [{"step_id": 1, "source": "user"}]), ("agent", {"name": "codex"})
    )
    row = _file(f"{TRIAL}/agent/trajectory.json")
    resolved = _serve(monkeypatch, row, [text])

    with pytest.raises(ValueError, match="agent follows the steps"):
        list(file_rows(resolved, row, "trajectory", RECORD))


@pytest.mark.parametrize(
    ("chars", "sizes"),
    [
        (0, []),
        (1, [1]),
        (TEXT_CHUNK_CHARS, [TEXT_CHUNK_CHARS]),
        (TEXT_CHUNK_CHARS + 1, [TEXT_CHUNK_CHARS, 1]),
        (2 * TEXT_CHUNK_CHARS + 5, [TEXT_CHUNK_CHARS, TEXT_CHUNK_CHARS, 5]),
    ],
)
def test_a_log_is_cut_into_text_rows_of_one_chunk_each(monkeypatch, chars, sizes):
    """Rows never exceed a chunk, the last holds the rest, and none is empty."""
    text = "é" * chars
    row = _file(f"{TRIAL}/trial.log")
    resolved = _serve(monkeypatch, row, _pieces(text, 40_000))

    *texts, (table, file) = list(file_rows(resolved, row, "log", RECORD))

    assert [len(text_row["text"]) for _, text_row in texts] == sizes
    assert [text_row["position"] for _, text_row in texts] == list(range(len(sizes)))
    assert "".join(text_row["text"] for _, text_row in texts) == text
    assert table is TrialRecordFile
    assert (file["kind"], file["phase"], file["step_count"], file["details"]) == (
        "log",
        None,
        None,
        None,
    )
    assert file["size_bytes"] == 2 * chars
    assert file["digest"] == f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"


def test_a_text_row_stores_what_postgres_accepts_but_the_digest_is_of_what_was_served(
    monkeypatch,
):
    """A NUL becomes a replacement character in the row; the digest keeps the bytes."""
    served = "\x00" * (TEXT_CHUNK_CHARS + 1)
    row = _file(f"{TRIAL}/trial.log")
    resolved = _serve(monkeypatch, row, [served])

    *texts, (_, file) = list(file_rows(resolved, row, "log", RECORD))

    assert [text_row["text"] for _, text_row in texts] == [
        "�" * TEXT_CHUNK_CHARS,
        "�",
    ]
    assert file["size_bytes"] == TEXT_CHUNK_CHARS + 1
    assert file["digest"] == f"sha256:{hashlib.sha256(served.encode()).hexdigest()}"


def test_a_file_that_is_not_text_is_not_recorded(monkeypatch):
    """A binary chunk raises, and the copy keeps no rows so its readers use the file."""
    row = _file(f"{TRIAL}/trial.log")
    resolved = _serve(monkeypatch, row, [b"\x89PNG"])

    with pytest.raises(ValueError, match="not a text file"):
        list(file_rows(resolved, row, "log", RECORD))


def test_abandoning_a_files_rows_closes_its_download(monkeypatch):
    """A copy that stops reading releases the file at once, not when it is collected."""
    closed: list[str] = []

    def chunks() -> Iterator[str]:
        """A full chunk then a tail, noting when it is closed."""
        try:
            yield "x" * TEXT_CHUNK_CHARS
            yield "tail"
        finally:
            closed.append("closed")

    source = chunks()
    row = _file(f"{TRIAL}/trial.log")
    resolved = _serve(monkeypatch, row, source)
    rows = file_rows(resolved, row, "log", RECORD)

    assert next(rows)[0] is TrialRecordText
    assert closed == []
    rows.close()

    assert closed == ["closed"]


def test_a_batch_ends_the_row_that_fills_it_and_the_next_starts_the_next():
    """Step sizes and text lengths both fill a batch, which ends on its limit."""
    queued: list[_Row] = [
        (TrialStep, {"size_chars": BATCH_CHARS - 100}),
        (TrialRecordText, {"text": "x" * 100}),
        (TrialRecordFile, {"kind": "log"}),
    ]
    rows = iter(queued)

    first = next_batch(rows)
    second = next_batch(rows)

    assert [table for table, _ in first] == [TrialStep, TrialRecordText]
    assert [table for table, _ in second] == [TrialRecordFile]
    assert next_batch(rows) == []


def test_a_batch_keeps_the_row_that_takes_it_over_the_limit():
    """The row that crosses the limit is written in this batch, not dropped."""
    queued: list[_Row] = [
        (TrialStep, {"size_chars": BATCH_CHARS - 1}),
        (TrialStep, {"size_chars": 2}),
        (TrialStep, {"size_chars": 5}),
    ]
    rows = iter(queued)

    assert [row["size_chars"] for _, row in next_batch(rows)] == [BATCH_CHARS - 1, 2]
    assert [row["size_chars"] for _, row in next_batch(rows)] == [5]


def _listing_of(
    files: Sequence[str] = (),
    directories: Sequence[str] = (),
    binary: Sequence[str] = (),
) -> TrialFileListing:
    """A directory's listing whose *binary* files are not previewable."""
    return TrialFileListing(
        files=[
            *(_file(path) for path in files),
            *(_file(path, previewable=False) for path in binary),
        ],
        truncated=False,
        directories=list(directories),
    )


def _pages(
    monkeypatch, resolved: ResolvedTrialArtifacts, tree: dict[str, TrialFileListing]
) -> list[str]:
    """Serve *tree* by directory for *resolved*; the directories asked, in order."""
    asked: list[str] = []

    def listing_of(directory: str | None) -> TrialFileListing:
        """One directory's listing, noting that it was asked for."""
        asked.append(str(directory))
        return tree[str(directory)]

    def pages(given: ResolvedTrialArtifacts):
        """The lister for the one resolve the test built."""
        assert given is resolved
        return listing_of

    monkeypatch.setattr(trial_records, "run_file_pages", pages)
    return asked


def test_a_run_folder_is_walked_only_where_records_live(monkeypatch):
    """Retained outputs and session folders are never listed, so none hides a log."""
    agent, step = f"{TRIAL}/agent", f"{TRIAL}/steps/a"
    tree = {
        "": _listing_of(["harbor.log", "job.log"], [TRIAL]),
        TRIAL: _listing_of(
            [f"{TRIAL}/trial.log", f"{TRIAL}/result.json", f"{TRIAL}/config.json"],
            [agent, f"{TRIAL}/artifacts", f"{TRIAL}/steps", f"{TRIAL}/verifier"],
            binary=[f"{TRIAL}/exception.txt"],
        ),
        agent: _listing_of(
            [f"{agent}/trajectory.json", f"{agent}/codex.txt"], [f"{agent}/sessions"]
        ),
        f"{TRIAL}/steps": _listing_of(directories=[step]),
        step: _listing_of(
            directories=[f"{step}/agent", f"{step}/verifier", f"{step}/state"]
        ),
        f"{step}/agent": _listing_of(
            [f"{step}/agent/trajectory.json"], [f"{step}/agent/sessions"]
        ),
        f"{step}/verifier": _listing_of([f"{step}/verifier/reward-details.json"]),
        f"{TRIAL}/verifier": _listing_of([f"{TRIAL}/verifier/ctrf.json"]),
    }
    resolved = _resolved()
    asked = _pages(monkeypatch, resolved, tree)

    found = recorded_paths(resolved)

    assert sorted(asked) == sorted(tree)
    assert {row.path: kind for row, kind in found} == {
        "harbor.log": "log",
        "job.log": "log",
        f"{TRIAL}/trial.log": "log",
        f"{TRIAL}/result.json": "grading",
        f"{agent}/trajectory.json": "trajectory",
        f"{step}/agent/trajectory.json": "trajectory",
        f"{step}/verifier/reward-details.json": "grading",
        f"{TRIAL}/verifier/ctrf.json": "grading",
    }


@pytest.mark.parametrize("unreadable", [False, True])
def test_an_agent_folder_with_no_readable_trajectory_is_walked_whole(
    monkeypatch, unreadable
):
    """A failed run's nested CLI logs record: its ATIF is absent or will not read."""
    agent = f"{TRIAL}/agent"
    atif = f"{agent}/trajectory.json"
    tree = {
        "": _listing_of(directories=[TRIAL]),
        TRIAL: _listing_of([f"{TRIAL}/trial.log"], [agent, f"{TRIAL}/artifacts"]),
        agent: _listing_of(
            [*([atif] if unreadable else []), f"{agent}/codex.txt"],
            [f"{agent}/sessions"],
        ),
        f"{agent}/sessions": _listing_of(
            [f"{agent}/sessions/rollout-1.jsonl", f"{agent}/sessions/notes.md"]
        ),
    }
    resolved = _resolved()
    asked = _pages(monkeypatch, resolved, tree)

    found = recorded_paths(resolved, [atif] if unreadable else ())

    assert f"{TRIAL}/artifacts" not in asked
    assert {row.path: kind for row, kind in found} == {
        f"{TRIAL}/trial.log": "log",
        f"{agent}/codex.txt": "log",
        f"{agent}/sessions/rollout-1.jsonl": "log",
        **({atif: "trajectory"} if unreadable else {}),
    }


async def _read_paths(session: AsyncSession, trial_id: UUID) -> Any:
    """The run paths a record holds, as a viewer who can read the trial asks."""
    return await record_paths(session, PRINCIPAL, trial_id)


async def _read_file(session: AsyncSession, trial_id: UUID) -> Any:
    """One recorded file's row, as a viewer who can read the trial asks."""
    return await recorded_file(session, PRINCIPAL, trial_id, f"{TRIAL}/trial.log")


@pytest.mark.parametrize("read", [_read_paths, _read_file])
async def test_a_viewer_who_cannot_read_the_trial_reads_no_record(monkeypatch, read):
    """No authorization answers None before any record is looked for."""
    authorized = AsyncMock(return_value=None)
    scalar = AsyncMock()
    session = _session(scalar=scalar)
    monkeypatch.setattr(trial_records, "authorized_trial", authorized)
    trial_id = uuid4()

    assert await read(session, trial_id) is None

    authorized.assert_awaited_once_with(session, PRINCIPAL, trial_id)
    scalar.assert_not_awaited()


@pytest.mark.parametrize("read", [_read_paths, _read_file])
async def test_a_trial_with_no_current_record_sends_the_reader_to_its_files(
    monkeypatch, read
):
    """No complete record at this revision answers None, and no rows are read."""
    scalars, get = AsyncMock(), AsyncMock()
    session = _session(scalar=AsyncMock(return_value=None), scalars=scalars, get=get)
    monkeypatch.setattr(
        trial_records, "authorized_trial", AsyncMock(return_value=_trial_and_job())
    )

    assert await read(session, uuid4()) is None

    scalars.assert_not_awaited()
    get.assert_not_awaited()


async def test_a_current_record_lists_the_paths_it_holds_as_rows(monkeypatch):
    """The paths come back as a set a caller can test membership in."""
    session = _session(
        scalar=AsyncMock(return_value=RECORD),
        scalars=AsyncMock(return_value=iter(["a.log", "b.log"])),
    )
    monkeypatch.setattr(
        trial_records, "authorized_trial", AsyncMock(return_value=_trial_and_job())
    )

    assert await _read_paths(session, uuid4()) == {"a.log", "b.log"}


async def test_a_current_record_serves_its_row_for_the_one_path_asked(monkeypatch):
    """The row is looked up by the current copy and the path, nothing broader."""
    file = _record_file(f"{TRIAL}/trial.log")
    get = AsyncMock(return_value=file)
    session = _session(scalar=AsyncMock(return_value=RECORD), get=get)
    monkeypatch.setattr(
        trial_records, "authorized_trial", AsyncMock(return_value=_trial_and_job())
    )

    assert await _read_file(session, uuid4()) is file
    [(args, _)] = get.await_args_list
    assert args == (TrialRecordFile, (RECORD, f"{TRIAL}/trial.log"))


async def test_a_page_of_steps_is_a_list_whatever_the_session_hands_back():
    """The session's one-shot result becomes a list a caller can index and re-read."""
    steps = [TrialStep(record_id=RECORD, path="p", position=i) for i in range(2)]
    session = _session(scalars=AsyncMock(return_value=iter(steps)))

    page = await recorded_steps(session, _record_file(), 0, 2)

    assert isinstance(page, list)
    assert page == steps


async def test_an_outline_page_is_plain_dicts():
    """Each row mapping, read-only as the driver gives it, becomes a plain dict."""
    columns = {"index": 0, "step_id": 1, "source": "agent", "tool_names": ["Bash"]}
    mapped = MappingProxyType(columns)
    session = _session(
        execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda: [mapped]))
    )

    page = await recorded_outline(session, _record_file(), 0, 10)

    assert [type(row) for row in page] == [dict]
    assert page == [columns]


@pytest.mark.parametrize(
    ("read", "answer", "page"),
    [
        ("scalars", [], recorded_steps),
        ("execute", SimpleNamespace(mappings=lambda: []), recorded_outline),
    ],
)
async def test_a_page_read_is_scoped_to_its_file_at_the_offset_and_limit(
    read, answer, page
):
    """Each page read binds the file's record and path, then the offset and limit."""
    mock = AsyncMock(return_value=answer)

    await page(_session(**{read: mock}), _record_file(), 3, 7)

    # The statement numbers its anonymous binds as it renders them: limit, then offset.
    assert _bound(mock) == {
        "record_id_1": RECORD,
        "path_1": _record_file().path,
        "param_1": 7,
        "param_2": 3,
    }


async def test_saved_groups_name_the_tasks_their_definitions_hold_in_order():
    """Task ids come back as UUIDs across groups; a definition without any adds none."""
    first, second, third = uuid4(), uuid4(), uuid4()
    definitions = [
        {"task_ids": [str(first), str(second)]},
        {},
        {"task_ids": [str(third)]},
    ]
    session = _session(scalars=AsyncMock(return_value=definitions))

    assert await saved_group_tasks(session, [uuid4()]) == [first, second, third]


async def test_a_backfill_asks_for_trials_not_current_on_this_version(monkeypatch):
    """The record's extractor and scrub versions decide stale, among complete copies."""
    stale = AsyncMock(return_value=[uuid4()])
    monkeypatch.setattr(trial_records, "stale_trial_ids", stale)
    session, task = _session(), uuid4()

    found = await trials_missing_records(
        session, task_ids=[task], limit=7, stored_only=True
    )

    [(args, kwargs)] = stale.await_args_list
    assert found == stale.return_value
    assert args == (
        session,
        TrialRecord,
        {"scrub_version": file_scrub.SCRUB_VERSION},
    )
    predicate = str(kwargs["current"].compile(compile_kwargs={"literal_binds": True}))
    assert ".complete AND " in predicate
    assert ".extractor_version = CASE WHEN (" in predicate
    assert ".agent_name = 'team-harness'" in predicate
    assert "trial_team_members.trial_id = trials.trial_id" in predicate
    assert "THEN 4 ELSE 3 END" in predicate
    assert (kwargs["task_ids"], kwargs["limit"], kwargs["stored_only"]) == (
        [task],
        7,
        True,
    )


# No rule caps a test file's length, and other test files here run past 1,000 lines;
# this one keeps the tests of `trial_records.py` together, so a change is found here.
async def test_the_startup_pass_finishes_started_records_with_the_secret_store(
    monkeypatch,
):
    """It re-saves only trials a copy has started, each masked by the run's secrets."""
    refresh = AsyncMock(return_value=Counter({"available": 1}))
    stale = AsyncMock(return_value=[uuid4()])
    monkeypatch.setattr(trial_records, "refresh_stale", refresh)
    monkeypatch.setattr(trial_records, "stale_trial_ids", stale)
    sessions = cast(async_sessionmaker[AsyncSession], object())
    secrets = cast(SecretStore, object())

    outcomes = await refresh_stale_records(
        sessions, secrets=secrets, storage=None, lane_output_storage=None
    )
    [(args, kwargs)] = refresh.await_args_list
    await kwargs["find"](_session())

    assert outcomes == Counter({"available": 1})
    assert args == (sessions,)
    saver = kwargs["saver"]
    assert saver.func is trial_records.save_trial_records
    assert saver.keywords == {"secrets": secrets}
    [(_, find_kwargs)] = stale.await_args_list
    assert find_kwargs["stored_only"] is True


# The write-path tests stay in this module: they share the helpers above, and one test
# module covers one service module. CLAUDE.md sets no size limit on a test file.
_TWO_STEPS = _trajectory(
    ("agent", {"name": "codex"}),
    (
        "steps",
        [
            {"step_id": 1, "source": "user", "message": "fix it"},
            {"step_id": 2, "source": "agent", "message": "done"},
        ],
    ),
)
#: Parses as JSON (json reads nesting to about 10,000 levels) but overflows `storable`.
_TOO_DEEP = (
    '{"steps": [{"step_id": 1, "source": "agent", "x": '
    + '{"a":' * 1_500
    + "0"
    + "}" * 1_500
    + "}]}"
)


def _writes(**reads: Any) -> Any:
    """A session of mocks for the write path; *reads* replace a mock's answer."""
    # SQL text is never asserted here, so a swapped where, order_by or with_for_update
    # on these mocks is a review catch, not a test one. A test would need a database
    # (CLAUDE.md Tests 5) or an assert on SQL text (STA-264 brief); both are barred.
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=uuid4()),
        execute=AsyncMock(),
        commit=AsyncMock(),
        rollback=AsyncMock(),
        close=AsyncMock(),
        add=MagicMock(),
    )

    async def locked(*_: Any) -> Any:
        """The copies a seal finds held: the one this session added."""
        return SimpleNamespace(all=lambda: [session.add.call_args.args[0].record_id])

    session.scalars = AsyncMock(side_effect=locked)
    vars(session).update(reads)
    return session


def _saves(current: UUID | None = None, *, has_team_members: bool = False) -> Any:
    """A session for a save: its first read finds *current*, later reads a held copy."""
    answers = itertools.chain([current], itertools.repeat(uuid4()))

    async def route_scalar(query: Any) -> Any:
        """Answer standalone `trial_team_members` EXISTS checks first."""
        sql = str(query)
        if "FROM trial_team_members" in sql and "FROM trial_records" not in sql:
            return has_team_members
        return next(answers)

    return _writes(scalar=AsyncMock(side_effect=route_scalar))


def _finished(monkeypatch, *found: Any) -> AsyncMock:
    """Make each call of `finished_trial` answer the next of *found*."""
    finished = AsyncMock(side_effect=list(found))
    monkeypatch.setattr(trial_records, "finished_trial", finished)
    return finished


def _rows_of(monkeypatch, path: str, kind: str, text: str) -> list[_Row]:
    """The rows `file_rows` writes for a file holding *text*."""
    row = _file(path)
    return list(file_rows(_serve(monkeypatch, row, [text]), row, kind, RECORD))


def _mask(text: str) -> str:
    """An identity stand-in for a run's scrubber; tests tell it from the shape-only
    default by `is`."""
    return text


def _located(monkeypatch, *, scrubber, resolved) -> tuple[AsyncMock, AsyncMock]:
    """Answer the run's scrubber and artifact lookup; both mocks, for their calls."""
    build = AsyncMock(return_value=scrubber)
    locate = AsyncMock(return_value=resolved)
    monkeypatch.setattr(trial_records, "build_run_scrubber", build)
    monkeypatch.setattr(trial_records, "locate_trial_artifacts", locate)
    return build, locate


def _files(monkeypatch, tree, contents) -> tuple[list[str], list[tuple[str, Any]]]:
    """Serve *tree* and each file's chunks; the directories listed and, per open, the
    path with the scrubber its resolve carried."""
    asked: list[str] = []
    opened: list[tuple[str, Any]] = []

    def pages(_: ResolvedTrialArtifacts):
        """The lister of a resolve, noting each directory it is asked for."""

        def listing_of(directory: str | None) -> TrialFileListing:
            """One directory's listing."""
            asked.append(str(directory))
            return tree[str(directory)]

        return listing_of

    def open_download(given: ResolvedTrialArtifacts, path: str) -> ArtifactDownload:
        """The chunks of one file, noting the scrubber its resolve carried."""
        opened.append((path, given.scrubber))
        return ArtifactDownload(
            name=path,
            kind="run-file",
            media_type="text/plain",
            filename="served",
            chunks=iter(contents[path]),
        )

    monkeypatch.setattr(trial_records, "run_file_pages", pages)
    monkeypatch.setattr(trial_records, "open_run_file_download", open_download)
    return asked, opened


@pytest.mark.parametrize(
    ("path", "kind", "text"),
    [
        (f"{TRIAL}/agent/trajectory.json", "trajectory", _TWO_STEPS),
        (f"{TRIAL}/trial.log", "log", "one line\n"),
        (f"{TRIAL}/trial.log", "log", ""),
    ],
)
async def test_a_batch_is_written_a_table_at_a_time_and_committed(
    monkeypatch, path, kind, text
):
    """Steps or text go in one insert and the file's row in another; none when empty."""
    # Built twice on purpose: the sent rows are checked against an untouched copy, so a
    # write_batch that edits its rows in place fails; one shared build would pass it.
    *leading, (_, file) = _rows_of(monkeypatch, path, kind, text)
    batch = _rows_of(monkeypatch, path, kind, text)
    trial_id, session = uuid4(), _writes()
    finished = _finished(monkeypatch, _trial_and_job())

    written = await write_batch(session, trial_id, RECORD, batch)

    assert written is True
    assert finished.await_args_list == [call(session, trial_id, lock=True)]
    calls = session.execute.await_args_list
    sent = [(args.args[0].table, args.args[1]) for args in calls]
    table = {"trajectory": TrialStep, "log": TrialRecordText}[kind]
    first = [(table.__table__, [row for _, row in leading])] if leading else []
    assert sent == first + [(TrialRecordFile.__table__, [file])]
    session.commit.assert_awaited_once()
    session.close.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.parametrize(("trial_there", "copy_there"), [(False, True), (True, False)])
async def test_a_batch_is_refused_once_the_trial_or_its_copy_is_gone(
    monkeypatch, trial_there, copy_there
):
    """Neither a purge nor a newer copy gets rows: the batch is rolled back."""
    batch = _rows_of(monkeypatch, f"{TRIAL}/trial.log", "log", "x")
    session = _writes(scalar=AsyncMock(return_value=uuid4() if copy_there else None))
    _finished(monkeypatch, _trial_and_job() if trial_there else None)

    written = await write_batch(session, uuid4(), RECORD, batch)

    assert written is False
    session.rollback.assert_awaited_once()
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.close.assert_not_awaited()


async def test_a_file_is_copied_a_batch_at_a_time_and_counts_once_its_row_lands(
    monkeypatch,
):
    """Each batch commits as it goes; the file counts once its own row lands."""
    monkeypatch.setattr(trial_records, "TEXT_CHUNK_CHARS", 4)
    monkeypatch.setattr(trial_records, "BATCH_CHARS", 8)
    row = _file(f"{TRIAL}/trial.log")
    resolved = _serve(monkeypatch, row, ["abcd", "efgh", "ij"])
    session = _writes()
    _finished(monkeypatch, *[_trial_and_job()] * 2)

    copied = await _copy_file(session, uuid4(), RECORD, resolved, row, "log")

    inserted = [args.args[1] for args in session.execute.await_args_list]
    assert copied == 1
    assert [len(values) for values in inserted] == [2, 1, 1]
    assert "".join(r["text"] for values in inserted for r in values if "text" in r) == (
        "abcdefghij"
    )
    assert session.commit.await_count == 2


@pytest.mark.parametrize(
    ("kind", "path", "chunks", "written", "reason"),
    [
        (
            "log",
            f"{TRIAL}/trial.log",
            ["abcd", "efgh", b"\x89PNG"],
            2,
            "not a text file",
        ),
        (
            "trajectory",
            f"{TRIAL}/agent/trajectory.json",
            _pieces(_TOO_DEEP, 4_000),
            0,
            "recursion depth",
        ),
    ],
)
async def test_a_file_that_will_not_parse_keeps_no_rows_and_is_logged(
    monkeypatch, caplog, kind, path, chunks, written, reason
):
    """Rows written so far go, the copy goes on without the file, a warning names it."""
    monkeypatch.setattr(trial_records, "TEXT_CHUNK_CHARS", 4)
    monkeypatch.setattr(trial_records, "BATCH_CHARS", 4)
    row, trial_id = _file(path), uuid4()
    resolved = _serve(monkeypatch, row, chunks)
    session = _writes()
    _finished(monkeypatch, *[_trial_and_job()] * written)

    with caplog.at_level(logging.WARNING, logger=trial_records.__name__):
        copied = await _copy_file(session, trial_id, RECORD, resolved, row, kind)

    assert copied == 0
    inserts = [args for args in session.execute.await_args_list if len(args.args) == 2]
    assert len(inserts) == written
    assert session.execute.await_count == written + 2
    assert session.commit.await_count == written + 1
    assert session.close.await_count == written + 1
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert message.startswith(f"trial {trial_id} {row.path} not recorded: ")
    assert reason in message


async def test_a_file_the_platform_will_not_serve_is_passed_over_without_a_write(
    monkeypatch,
):
    """No download means no rows: the file counts as not recorded, not as gone."""
    monkeypatch.setattr(trial_records, "open_run_file_download", lambda *_: None)
    session = _writes()

    copied = await _copy_file(
        session, uuid4(), RECORD, _resolved(), _file(f"{TRIAL}/trial.log"), "log"
    )

    assert copied == 0
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_a_file_stops_where_its_copy_is_gone(monkeypatch):
    """A refused batch ends the file with None, which tells the copy to give up."""
    row = _file(f"{TRIAL}/trial.log")
    resolved = _serve(monkeypatch, row, ["x"])
    session = _writes()
    _finished(monkeypatch, None)

    copied = await _copy_file(session, uuid4(), RECORD, resolved, row, "log")

    assert copied is None
    session.rollback.assert_awaited_once()
    session.execute.assert_not_awaited()


async def test_a_dropped_copy_is_deleted_and_the_deletion_committed():
    """A copy that will not become current leaves nothing behind."""
    session = _writes()

    await _drop(session, RECORD)

    session.execute.assert_awaited_once()
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("purged", [True, False])
async def test_a_copy_whose_run_went_or_moved_is_dropped_not_sealed(
    monkeypatch, purged
):
    """A purged run ends the copy; one whose finish time moved mid-copy keeps it
    for the next try."""
    trial, job = _trial_and_job()
    revision = source_revision(trial, job)
    trial.finished_at = FINISHED + timedelta(days=1)
    finished = _finished(monkeypatch, None if purged else (trial, job))
    held = AsyncMock(return_value=SimpleNamespace(all=lambda: [RECORD]))
    session = _writes(scalars=held)

    sealed = await _seal(session, trial.trial_id, RECORD, revision, 3)

    assert sealed == (None if purged else {"state": "pending"})
    assert finished.await_args_list == [call(session, trial.trial_id, lock=True)]
    session.execute.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.scalars.assert_not_awaited()
    session.rollback.assert_not_awaited()


async def test_a_copy_a_newer_sealer_already_removed_is_left_unsealed(monkeypatch):
    """Sealers lock in one order, so the second finds its copy gone and writes none."""
    trial, job = _trial_and_job()
    _finished(monkeypatch, (trial, job))
    held = AsyncMock(return_value=SimpleNamespace(all=lambda: [uuid4()]))
    session = _writes(scalars=held)

    sealed = await _seal(
        session, trial.trial_id, RECORD, source_revision(trial, job), 3
    )

    assert sealed == {"state": "pending"}
    session.rollback.assert_awaited_once()
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_a_held_copy_becomes_the_current_one_and_reports_its_files(monkeypatch):
    """Older copies go, this one is marked complete, and its files are counted."""
    trial, job = _trial_and_job()
    _finished(monkeypatch, (trial, job))
    held = AsyncMock(return_value=SimpleNamespace(all=lambda: [uuid4(), RECORD]))
    session = _writes(scalars=held)

    sealed = await _seal(
        session, trial.trial_id, RECORD, source_revision(trial, job), 3
    )

    assert sealed == {"state": "available", "files": 3}
    assert session.execute.await_count == 2
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


async def test_a_trial_that_is_gone_saves_nothing(monkeypatch):
    """No finished trial means no marker, no copy and no commit."""
    session = _saves()
    _finished(monkeypatch, None)

    saved = await save_trial_records(session, uuid4(), secrets=cast(SecretStore, None))

    assert saved is None
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


async def test_a_trial_current_on_this_version_is_left_alone(monkeypatch):
    """A complete copy for this revision, extractor and scrub version needs no work."""
    session = _saves(current=uuid4())
    # Spare answers: a regression that rebuilds the copy fails the assert, not a mock.
    _finished(monkeypatch, *[_trial_and_job()] * 2)
    _located(monkeypatch, scrubber=None, resolved=None)

    saved = await save_trial_records(session, uuid4(), secrets=cast(SecretStore, None))

    assert saved == {"state": "current"}
    session.add.assert_not_called()
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_a_new_copy_is_marked_with_the_run_and_versions_it_is_built_from(
    monkeypatch,
):
    """The marker commits first, for a retry; no scrubber means unavailable."""
    trial, job = _trial_and_job()
    _finished(monkeypatch, (trial, job), (trial, job))
    build, locate = _located(monkeypatch, scrubber=None, resolved=None)
    session, secrets = _saves(), cast(SecretStore, object())

    saved = await save_trial_records(session, trial.trial_id, secrets=secrets)

    [[marker], _] = session.add.call_args
    assert (marker.source_revision, marker.extractor_version, marker.scrub_version) == (
        source_revision(trial, job),
        RECORD_VERSION,
        file_scrub.SCRUB_VERSION,
    )
    assert saved == {"state": "unavailable"}
    assert build.await_args_list == [call(session, secrets, trial.job_id)]
    locate.assert_not_awaited()
    assert session.execute.await_count == 1
    session.commit.assert_awaited_once()


async def test_a_run_purged_after_the_marker_drops_the_marker(monkeypatch):
    """The second look at the run finds it gone: the marker is deleted and committed."""
    _finished(monkeypatch, _trial_and_job(), None)
    build, _ = _located(monkeypatch, scrubber=_mask, resolved=None)
    session = _saves()

    saved = await save_trial_records(session, uuid4(), secrets=cast(SecretStore, None))

    assert saved is None
    assert session.execute.await_count == 2
    assert session.commit.await_count == 2
    build.assert_not_awaited()


async def test_a_run_whose_files_cannot_be_found_is_unavailable(monkeypatch):
    """Each store the caller holds reaches the lookup; the session is released first."""
    trial, job = _trial_and_job()
    _finished(monkeypatch, (trial, job), (trial, job))
    _, locate = _located(monkeypatch, scrubber=_mask, resolved=None)
    stores = [object(), object(), object()]
    session = _saves()

    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=cast(SecretStore, None),
        storage=cast(Any, stores[0]),
        original_storage=cast(Any, stores[1]),
        lane_output_storage=cast(Any, stores[2]),
    )

    assert saved == {"state": "unavailable"}
    assert locate.await_args_list == [
        call(
            session,
            trial,
            storage=stores[0],
            original_storage=stores[1],
            lane_output_storage=stores[2],
        )
    ]
    session.close.assert_awaited_once()


async def test_a_trial_is_copied_file_by_file_with_its_runs_scrubber_then_sealed(
    monkeypatch,
):
    """Files read through the run's scrubber, one walk finds them, the bucket closes."""
    trial, job = pair = _trial_and_job()
    agent, atif = f"{TRIAL}/agent", f"{TRIAL}/agent/trajectory.json"
    log, grading = f"{TRIAL}/trial.log", f"{TRIAL}/result.json"
    tree = {
        "": _listing_of(directories=[TRIAL]),
        TRIAL: _listing_of([log, grading], [agent]),
        agent: _listing_of([atif]),
    }
    contents = {log: ["one line\n"], grading: ['{"reward": 1}'], atif: [_TWO_STEPS]}
    asked, opened = _files(monkeypatch, tree, contents)
    reference = SimpleNamespace(close=AsyncMock())
    resolved = replace(_resolved(), reference=cast(Any, reference))
    finished = _finished(monkeypatch, *[pair] * 6)
    _located(monkeypatch, scrubber=_mask, resolved=resolved)
    session = _saves()

    saved = await save_trial_records(
        session, trial.trial_id, secrets=cast(SecretStore, None)
    )

    inserted = [a.args[1] for a in session.execute.await_args_list if len(a.args) == 2]
    locked = [a for a in finished.await_args_list if a.kwargs == {"lock": True}]
    assert saved == {"state": "available", "files": 3}
    assert [path for path, _ in opened] == [log, grading, atif]
    assert all(scrubber is _mask for _, scrubber in opened)
    assert asked == ["", TRIAL, agent]
    assert [
        (row["path"], row["kind"])
        for values in inserted
        for row in values
        if ("digest" in row)
    ] == [(log, "log"), (grading, "grading"), (atif, "trajectory")]
    assert len(locked) == 4 and len(finished.await_args_list) == 6
    reference.close.assert_awaited_once()


async def test_a_trajectory_no_copy_can_read_leaves_its_cli_log_the_transcript(
    monkeypatch,
):
    """The folder is walked again for the CLI's log; files already copied stay put."""
    trial, job = pair = _trial_and_job()
    agent, atif = f"{TRIAL}/agent", f"{TRIAL}/agent/trajectory.json"
    log, cli = f"{TRIAL}/trial.log", f"{TRIAL}/agent/codex.txt"
    tree = {
        "": _listing_of(directories=[TRIAL]),
        TRIAL: _listing_of([log], [agent]),
        agent: _listing_of([atif, cli]),
    }
    contents = {log: ["one line\n"], atif: ['{"steps": [{"step_id": 1'], cli: ["out\n"]}
    asked, opened = _files(monkeypatch, tree, contents)
    finished = _finished(monkeypatch, *[pair] * 9)
    _located(monkeypatch, scrubber=_mask, resolved=_resolved())
    session = _saves()

    saved = await save_trial_records(
        session, trial.trial_id, secrets=cast(SecretStore, None)
    )

    locked = [a for a in finished.await_args_list if a.kwargs == {"lock": True}]
    assert saved == {"state": "available", "files": 2}
    assert [path for path, _ in opened] == [log, atif, cli]
    assert asked == ["", TRIAL, agent] * 2
    assert len(locked) == 3 and len(finished.await_args_list) == 5


async def test_a_binary_log_is_skipped_and_no_second_walk_follows(monkeypatch):
    """Only a trajectory sends the copy back for a CLI log; a binary log is skipped."""
    trial, _ = pair = _trial_and_job()
    log = f"{TRIAL}/trial.log"
    tree = {"": _listing_of(directories=[TRIAL]), TRIAL: _listing_of([log])}
    asked, opened = _files(monkeypatch, tree, {log: [b"\x89PNG"]})
    _finished(monkeypatch, *[pair] * 3)
    _located(monkeypatch, scrubber=_mask, resolved=_resolved())
    session = _saves()

    saved = await save_trial_records(
        session, trial.trial_id, secrets=cast(SecretStore, None)
    )

    assert saved == {"state": "available", "files": 0}
    assert asked == ["", TRIAL]
    assert [path for path, _ in opened] == [log]


async def test_a_copy_lost_after_an_unreadable_trajectory_is_dropped_unwalked_again(
    monkeypatch,
):
    """A gone copy ends the save before the CLI log walk, and nothing is sealed."""
    trial, _ = pair = _trial_and_job()
    agent, atif = f"{TRIAL}/agent", f"{TRIAL}/agent/trajectory.json"
    verifier, ctrf = f"{TRIAL}/verifier", f"{TRIAL}/verifier/ctrf.json"
    tree = {
        "": _listing_of(directories=[TRIAL]),
        TRIAL: _listing_of(directories=[verifier, agent]),
        agent: _listing_of([atif]),
        verifier: _listing_of([ctrf]),
    }
    contents = {atif: ['{"steps": [{"step_id": 1'], ctrf: ['{"ok": 1}']}
    asked, opened = _files(monkeypatch, tree, contents)
    # The last None answers a read only a regression that walks on would make.
    _finished(monkeypatch, pair, pair, None, None)
    _located(monkeypatch, scrubber=_mask, resolved=_resolved())
    session = _saves()

    saved = await save_trial_records(
        session, trial.trial_id, secrets=cast(SecretStore, None)
    )

    assert saved is None
    assert asked == ["", TRIAL, agent, verifier]
    assert [path for path, _ in opened] == [atif, ctrf]
    session.rollback.assert_awaited_once()


@pytest.mark.parametrize("trial_there", [False, True])
async def test_a_run_lost_mid_copy_drops_the_copy_and_still_releases_the_bucket(
    monkeypatch, trial_there
):
    """A batch refused for a gone run or replaced copy ends the save, bucket closed."""
    trial, job = pair = _trial_and_job()
    log, grading = f"{TRIAL}/trial.log", f"{TRIAL}/result.json"
    tree = {"": _listing_of(directories=[TRIAL]), TRIAL: _listing_of([log, grading])}
    _, opened = _files(monkeypatch, tree, {log: ["one line\n"], grading: ["{}"]})
    reference = SimpleNamespace(close=AsyncMock())
    resolved = replace(_resolved(), reference=cast(Any, reference))
    found = pair if trial_there else None
    _finished(monkeypatch, pair, pair, found, found, found)
    _located(monkeypatch, scrubber=_mask, resolved=resolved)
    session = _writes(scalar=AsyncMock(return_value=None))

    saved = await save_trial_records(
        session, trial.trial_id, secrets=cast(SecretStore, None)
    )

    assert saved is None
    assert [path for path, _ in opened] == [log]
    assert session.execute.await_count == 2
    assert session.commit.await_count == 2
    session.rollback.assert_awaited_once()
    reference.close.assert_awaited_once()


def test_team_members_keep_distinct_trajectories_and_failed_logs():
    """A working seat's trace replaces only its own fallback logs."""
    first = f"{TRIAL}/agent/lead"
    second = f"{TRIAL}/agent/peer"
    paths = [
        f"{first}/trajectory.json",
        f"{first}/session.jsonl",
        f"{second}/session.jsonl",
    ]
    assert recorded(paths, TRIAL, "team-harness") == {
        paths[0]: "trajectory",
        paths[2]: "log",
    }
    assert (
        recorded(paths, TRIAL, "team-harness", unreadable={paths[0]})[paths[1]] == "log"
    )
    assert (
        record_kind(f"{TRIAL}/agent/hub/lifecycle.json", TRIAL, "team-harness") == "log"
    )
    assert paths[0] not in recorded(paths, TRIAL, "codex")


async def test_team_copy_replaces_version_three_without_recopying_other_agents(
    monkeypatch,
):
    """Only v3 team records lack member trajectories."""
    for agent, expected in (("team-harness", 4), ("codex", 3)):
        trial, job = _trial_and_job()
        trial.agent_name = agent
        _finished(monkeypatch, (trial, job), (trial, job))
        _located(monkeypatch, scrubber=None, resolved=None)
        session = _saves()
        await save_trial_records(
            session, trial.trial_id, secrets=cast(SecretStore, None)
        )
        marker = session.add.call_args.args[0]
        assert marker.extractor_version == expected
        query = str(
            session.scalar.await_args_list[0]
            .args[0]
            .compile(compile_kwargs={"literal_binds": True})
        )
        if agent == "team-harness":
            assert "trial_records.extractor_version = 4" in query
        else:
            assert "trial_records.extractor_version = CASE WHEN (EXISTS (" in query
            assert "FROM trial_team_members" in query
            assert "THEN 4 ELSE 3 END" in query


async def test_record_version_sql_and_reader_agree_on_persisted_members(
    monkeypatch,
):
    """SQL backfill, `_record_at`, and `save_trial_records` share one rule."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_api.services.trial_artifacts import trial_has_team_members_sql

    captured_sql: list[str] = []

    class _CaptureStream:
        """Capture the enclosing stale-trial SQL and yield zero rows."""

        async def __aiter__(self):
            """Yield no rows after stream capture."""
            if False:
                yield None

    async def capture_stream(query):
        """Compile and record *query* under the PostgreSQL dialect."""
        captured_sql.append(
            str(
                query.compile(
                    dialect=postgresql.dialect(),
                    compile_kwargs={"literal_binds": True},
                )
            )
        )
        return _CaptureStream()

    await trials_missing_records(
        _session(stream=capture_stream),
        task_ids=[uuid4()],
        limit=5,
        stored_only=True,
    )
    assert len(captured_sql) == 1
    enclosing = captured_sql[0]
    assert "EXISTS (SELECT" in enclosing
    assert "FROM trial_team_members" in enclosing
    assert "trial_team_members.trial_id = trials.trial_id" in enclosing
    # Explicit correlation: the inner EXISTS FROM clause must not re-list `trials`.
    exists_clause = enclosing[enclosing.index("EXISTS (SELECT") :]
    inner = exists_clause[: exists_clause.index(")") + 1]
    assert "FROM trial_team_members, trials" not in inner
    assert "FROM trials, trial_team_members" not in inner

    # Explicit correlation applies to `Trial.trial_id` (InstrumentedAttribute) too.
    correlated_expr = trial_has_team_members_sql(Trial.trial_id)
    assert Trial.__table__ in correlated_expr.element._correlate
    nested = sa.select(Trial.trial_id).where(
        sa.exists(
            sa.select(TrialRecord.record_id).where(
                TrialRecord.trial_id == Trial.trial_id,
                TrialRecord.extractor_version
                == trial_records._extractor_version_sql(
                    Trial.trial_id, Trial.agent_name
                ),
            )
        )
    )
    nested_sql = str(
        nested.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    nested_exists = nested_sql[nested_sql.index("FROM trial_team_members") :]
    assert "FROM trial_team_members, trials" not in nested_exists
    assert "FROM trials, trial_team_members" not in nested_exists

    # Stale stored v3 record: `stored_only=True` selects it when members exist.
    stale_trial, stale_job = _trial_and_job()
    stale_trial.agent_name = "custom-swarm"
    stale_row = SimpleNamespace(
        trial_id=stale_trial.trial_id,
        artifacts_digest=stale_trial.artifacts_digest,
        output_dir=stale_job.output_dir,
        finished_at=stale_trial.finished_at,
        harbor_payload=stale_trial.harbor_payload,
        # Outer join yields NULL when stored v3 fails `extractor_version == 4`.
        source_revision=None,
        scrub_version=None,
    )
    stale_ids = await trials_missing_records(
        _session(stream=AsyncMock(return_value=_Stream([stale_row]))),
        stored_only=True,
    )
    assert stale_ids == [stale_trial.trial_id]
    # Direct reader returns None for the stale v3 record; rebuild writes v4.
    assert (
        await trial_records._record_at(
            _session(scalar=AsyncMock(return_value=None)),
            stale_trial,
            source_revision(stale_trial, stale_job),
        )
        is None
    )

    # Pure mirror & save_trial_records / _record_at agreement across all 7 matrix cases.
    cases = [
        ("team-harness", False, 4),
        ("team-harness", True, 4),
        ("custom-swarm", True, 4),
        ("custom-swarm", False, 3),
        ("codex", False, 3),
        (None, True, 4),
        (None, False, 3),
    ]
    for agent_name, has_members, expected_version in cases:
        assert (
            trial_records._extractor_version(agent_name, has_team_members=has_members)
            == expected_version
        )
        trial, job = _trial_and_job()
        trial.agent_name = agent_name or "unknown"
        trial.harbor_payload = (
            {
                "agent_result": {
                    "metadata": {"team": {"seats": {"alpha": {"cli": "codex"}}}}
                }
            }
            if not has_members
            else {}
        )
        _finished(monkeypatch, (trial, job), (trial, job))
        _located(monkeypatch, scrubber=None, resolved=None)
        session = _saves(has_team_members=has_members)
        await save_trial_records(
            session, trial.trial_id, secrets=cast(SecretStore, None)
        )
        marker = session.add.call_args.args[0]
        assert marker.extractor_version == expected_version

    # Multi-step same-agent trace recording for custom launcher teams.
    multi_paths = [
        f"{TRIAL}/steps/plan/agent/alpha/trajectory.json",
        f"{TRIAL}/steps/build/agent/alpha/trajectory.json",
        f"{TRIAL}/steps/build/agent/beta/session.jsonl",
    ]
    assert recorded(multi_paths, TRIAL, "custom-swarm", team=True) == {
        multi_paths[0]: "trajectory",
        multi_paths[1]: "trajectory",
        multi_paths[2]: "log",
    }
    assert multi_paths[0] not in recorded(
        multi_paths, TRIAL, "custom-swarm", team=False
    )
    assert not hasattr(trial_records, "RECORD_VERSIONS")
