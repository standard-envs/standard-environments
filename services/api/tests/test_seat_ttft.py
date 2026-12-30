"""Seat routes and member sessions keep their own time to first token."""

import re
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from session_reads_support import Rows
from test_gateway_ttft import JOB, T1, _at, _phase, _trial
from test_session_ttft import CLAUDE, CODEX, GROK, _claude, _codex, _grok, _stored

from ge_api.services import (
    agent_files,
    gateway_ttft,
    session_ttft,
    trial_artifacts,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, StoredTree
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.run_plugins import role_route_id, seat_role
from ge_core.storage_stream import ReadBudget, TooLarge


async def test_seat_ttft_separates_same_model_role_routes() -> None:
    """Each role's gateway ID, including its alias calls, gets both agent windows."""
    model = "google/gemini-helium"
    routes = [
        SimpleNamespace(
            run_id=JOB,
            role=seat_role(seat),
            route_id=role_route_id(JOB, seat_role(seat)),
            model=model,
            deployment_alias=f"entry-{seat}",
        )
        for seat in ("worker", "lead")
    ]
    ids = [str(route.route_id) for route in routes]
    trial = _trial()
    trial.step_results = [
        {"agent_execution": _phase(0, 5)},
        {"agent_execution": _phase(5, 8), "agent_skipped": True},
        {"agent_execution": _phase(8, 9)},
    ]
    session: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Rows(routes),
                Rows([trial]),
                Rows(
                    [
                        SimpleNamespace(
                            job_id=ids[1], trial_id=T1, percentiles=[200, 290]
                        ),
                        SimpleNamespace(
                            job_id=ids[0], trial_id=T1, percentiles=[100, 140]
                        ),
                    ]
                ),
            ]
        )
    )
    assert await gateway_ttft.seat_ttft(session, [JOB]) == {
        (T1, "worker"): (100, 140),
        (T1, "lead"): (200, 290),
    }
    params = session.execute.await_args.args[1]
    assert set(zip(params["job_ids"], params["models"], strict=True)) == {
        (ids[0], model),
        (ids[0], "entry-worker"),
        (ids[1], model),
        (ids[1], "entry-lead"),
    }
    assert set(
        zip(params["span_jobs"], params["starts"], params["ends"], strict=True)
    ) == {
        (route, _at(start), _at(end))
        for route in ids
        for start, end in [(0, 5), (8, 9)]
    }
    direct: Any = SimpleNamespace(execute=AsyncMock(return_value=Rows([])))
    assert await gateway_ttft.seat_ttft(direct, [JOB]) == {}


def _read(
    resolved: ResolvedTrialArtifacts, seat: str, harness: str, step: str = ""
) -> tuple[tuple[float, ...], int, int] | None:
    """The first tokens of one seat's sessions, found as a pass over its trial does."""
    pattern = re.compile(f"{re.escape(seat)}/(?:{session_ttft.SESSION_FILE})")
    budget = ReadBudget(1 << 26)
    listed = agent_files.list_agent_files(resolved, pattern, budget)
    calls = session_ttft.seat_session_calls(
        resolved,
        step,
        seat,
        listed.get(step, []),
        harness,
        None,
        budget,
    )
    return session_ttft.pooled_ttft([calls])


@pytest.mark.parametrize(
    ("harness", "path", "body", "expected"),
    [
        ("codex", CODEX, _codex(100, 300), (220, 316)),
        ("claude-code", CLAUDE, _claude(100, 300), (200, 280)),
        ("grok-build", GROK, _grok(100, 300), (200, 280)),
    ],
)
async def test_seat_session_calls_reads_the_seats_own_folder(
    tmp_path: Path, harness: str, path: str, body: bytes, expected: tuple[int, int]
) -> None:
    """The literal seat and step select the same files locally and in CAS."""
    root = tmp_path / "trial"
    for prefix, data in [
        ("agent/dev.1", body),
        ("agent/devA1", _codex(900)),
        ("agent", _codex(800)),
    ]:
        file = root / prefix / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
    local = ResolvedTrialArtifacts(uuid4(), root, tmp_path, "team-harness")
    for resolved in (local, await _stored(root, "team-harness")):
        assert _read(resolved, "dev.1", harness) == (expected, 2, 2)
        assert _read(resolved, "dev.1", "pi") is None
        assert _read(resolved, "../dev.1", harness) is None
    for step, delay in [("one", 300), ("two", 500)]:
        file = root / "steps" / step / "agent/dev.1" / GROK
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(_grok(delay))
    for resolved in (local, await _stored(root, "team-harness")):
        assert _read(resolved, "dev.1", "grok-build", "two") == ((500, 500), 1, 1)
        assert _read(resolved, "dev.1", "grok-build", "..") is None


def test_member_keeps_antigravity_log_with_its_own_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI reader receives the matched seat's file and journal together."""
    from test_session_ttft import ANTIGRAVITY

    def timing(data: bytes, log: bytes) -> Any:
        """Distinguish the two file pairs without opening a database."""
        yield None, 130 if (data, log) == (b"lead", b"lead-wal") else 550

    readers = session_ttft.SESSION_READERS
    cli = "antigravity-cli"
    monkeypatch.setitem(readers, cli, readers[cli]._replace(calls=timing))
    for seat in ("lead", "member"):
        home = tmp_path / "agent" / seat
        home.mkdir(parents=True)
        for suffix in ("", "-wal"):
            (home / (ANTIGRAVITY + suffix)).write_bytes((seat + suffix).encode())
    local = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path.parent, "team-harness")
    assert _read(local, "lead", cli) == ((130, 130), 1, 1)


def _session(folder: Path, body: bytes = b"") -> None:
    """Save a Codex session under *folder*."""
    (folder / CODEX).parent.mkdir(parents=True, exist_ok=True)
    (folder / CODEX).write_bytes(body or _codex(100))


@pytest.mark.parametrize("linked", ["agent", "steps", "steps/one", "steps/one/agent"])
def test_a_local_listing_follows_no_linked_folder(tmp_path: Path, linked: str) -> None:
    """A link to the host's files made every projection walk them, and each read then
    refused what the walk had found."""
    host, trial = tmp_path / "host", tmp_path / "trial"
    for home in ("agent", "steps/one/agent"):
        _session(trial / home)
    (trial / linked).rename(host)
    (trial / linked).symlink_to(host, target_is_directory=True)
    resolved = ResolvedTrialArtifacts(uuid4(), trial, tmp_path, "codex")
    pattern = session_ttft.SESSION_READERS["codex"].pattern
    listed = agent_files.list_agent_files(resolved, pattern, ReadBudget(1 << 26))
    assert listed == {"one" if linked == "agent" else "": [CODEX]}


def test_a_lone_agents_sessions_are_not_looked_for_through_a_link(
    tmp_path: Path,
) -> None:
    """Its reader shares the walk that lists the seats' files."""
    host, trial = tmp_path / "host", tmp_path / "trial"
    pattern = session_ttft.SESSION_READERS["codex"].pattern
    _session(host)
    _session(trial / "steps/one/agent")
    (trial / "agent").symlink_to(host, target_is_directory=True)
    resolved = ResolvedTrialArtifacts(uuid4(), trial, tmp_path, "codex")
    for steps, found in ((None, 1), (["one"], 1), (["two"], 0)):
        read = trial_artifacts.agent_files(resolved, steps, pattern, ("",), 1 << 20)
        assert len([*read]) == found
    (trial / "steps").rename(tmp_path / "moved")
    assert not [*trial_artifacts.agent_files(resolved, None, pattern, ("",), 1 << 20)]


def test_files_are_listed_in_one_order_wherever_they_are_kept() -> None:
    """The budget is spent in this order, so a disk's own would pick other files."""
    names = [f"sessions/rollout-{n}.jsonl" for n in range(5)]
    paths = [f"trial/steps/{step}/agent/{name}" for step in "ab" for name in names]
    trial = PurePosixPath("trial")
    entries: dict[str, Any] = dict.fromkeys(paths[::-1])
    tree = StoredTree(LocalFileStorage(Path("unused")), entries)
    resolved = ResolvedTrialArtifacts(uuid4(), trial, trial, "codex", tree)
    pattern = session_ttft.SESSION_READERS["codex"].pattern
    listed = agent_files.list_agent_files(resolved, pattern, ReadBudget(1 << 26))
    assert [*listed.items()] == [("a", names), ("b", names)]


def test_a_local_listing_is_charged_for_each_folder_and_goes_no_deeper_than_a_run(
    tmp_path: Path,
) -> None:
    """50,000 empty folders took 1.4 s to list, charged to nothing (2026-12-30)."""
    pattern = session_ttft.SESSION_READERS["codex"].pattern
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex")
    # A run folder shows a file in 16 folders under its trial, and none in 17.
    kept, lost = ("sessions/" + "d/" * depth + "rollout-a.jsonl" for depth in (14, 15))
    for file in (kept, lost):
        (tmp_path / "agent" / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "agent" / file).touch()
    budget = ReadBudget(1 << 20)
    assert agent_files.list_agent_files(resolved, pattern, budget) == {"": [kept]}
    spent = (1 << 20) - budget.left
    for n in range(64):
        (tmp_path / "agent" / f"empty{n}").mkdir()
    with pytest.raises(TooLarge):
        agent_files.list_agent_files(resolved, pattern, ReadBudget(spent + 64 * 512))
