"""Seat routes and member sessions keep their own time to first token."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from session_reads_support import Rows
from test_gateway_ttft import JOB, T1, _at, _phase, _trial
from test_session_ttft import CLAUDE, CODEX, GROK, _claude, _codex, _grok, _stored

from ge_api.services import gateway_ttft, session_ttft
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.run_plugins import role_route_id, seat_role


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


@pytest.mark.parametrize(
    ("harness", "path", "body", "expected"),
    [
        ("codex", CODEX, _codex(100, 300), (220, 316)),
        ("claude-code", CLAUDE, _claude(100, 300), (200, 280)),
        ("grok-build", GROK, _grok(100, 300), (200, 280)),
    ],
)
async def test_member_session_ttft_scans_agent_member_directory(
    tmp_path: Path, harness: str, path: str, body: bytes, expected: tuple[int, int]
) -> None:
    """The literal seat and requested step select the same files locally and in CAS."""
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
    read = session_ttft.member_session_ttft
    for resolved in (local, await _stored(root, "team-harness")):
        assert read(resolved, "dev.1", harness) == (expected, 2, 2)
        assert read(resolved, "dev.1", "pi") is None
        assert read(resolved, "../dev.1", harness) is None
    for step, delay in [("one", 300), ("two", 500)]:
        file = root / "steps" / step / "agent/dev.1" / GROK
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(_grok(delay))
    for resolved in (local, await _stored(root, "team-harness")):
        assert read(resolved, "dev.1", "grok-build", step="two") == ((500, 500), 1, 1)
        assert read(resolved, "dev.1", "grok-build", step="..") is None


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
    assert session_ttft.member_session_ttft(local, "lead", cli) == ((130, 130), 1, 1)
