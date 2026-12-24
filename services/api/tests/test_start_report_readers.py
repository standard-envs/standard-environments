"""STA-1574: who reads what a start printed, and that the gate answer carries it."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import ValidityGateResult
from ge_api.services import authoring, trial_projection
from ge_api.services.gate_read import read_task_validity_gate
from ge_api.services.trial_artifacts import _listable
from ge_core.harbor.start_report import compose_containers, report_path
from ge_core.ports.identity import Principal, Role

#: One environment's report as `read_start_report` returns it.
REPORT = {
    "containers": [
        {**row, "grader": False}
        for row in compose_containers(
            '{"Service": "world", "State": "exited", "Health": "", "ExitCode": 3}'
        )
    ],
    "startup": None,
    "collectors": [],
    "missing_files": ["/app/report.md"],
}


@pytest.mark.parametrize("with_start", [False, True])
async def test_the_task_gate_reads_the_start_only_when_asked(with_start: bool) -> None:
    """The newest gate run's recorded containers and missing files reach the answer."""
    task_id = uuid4()
    gate = ValidityGateResult(
        task_id=task_id,
        digest="sha256:" + "a" * 64,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=False,
        passed=False,
    )
    session = AsyncMock()
    session.get.return_value = gate
    session.execute.return_value = SimpleNamespace(
        all=lambda: [], one_or_none=lambda: None
    )
    session.scalar.side_effect = [uuid4(), REPORT]

    read = await read_task_validity_gate(session, task_id, with_start=with_start)

    assert read is not None
    if not with_start:
        assert read.start is None
        session.scalar.assert_not_awaited()
        return
    assert read.start is not None
    [container] = read.start.containers
    assert (container.service, container.exit_code, container.up) == ("world", 3, False)
    assert read.start.missing_files == ["/app/report.md"]


@pytest.mark.parametrize(
    ("viewer", "role", "reads"),
    [
        ("author", Role.CONTRIBUTOR, True),
        ("runner", Role.CONTRIBUTOR, False),
        ("operator", Role.ADMIN, True),
    ],
)
async def test_the_trial_payload_keeps_the_start_for_the_task_author(
    viewer: str, role: Role, reads: bool
) -> None:
    """A run of someone else's task never shows what that task's containers printed."""
    session = AsyncMock()
    session.scalar.return_value = "author"
    trial = SimpleNamespace(
        task_id=uuid4(), harbor_payload={"id": "t", "_ge_start": REPORT}
    )

    payload = await trial_projection._readable_payload(
        session, Principal(user_id=viewer, role=role), trial
    )

    assert payload == ({"id": "t", "_ge_start": REPORT} if reads else {"id": "t"})


@pytest.mark.parametrize(("viewer", "reads"), [("author", True), ("editor", False)])
async def test_the_draft_gate_gives_the_start_to_its_author(
    monkeypatch: pytest.MonkeyPatch, viewer: str, reads: bool
) -> None:
    """Someone who may only edit the base task gets the draft gate without the start."""
    draft = SimpleNamespace(draft_id=uuid4(), contributor_id="author")
    monkeypatch.setattr(authoring, "_draft_row", AsyncMock(return_value=draft))
    monkeypatch.setattr(authoring, "_quality_state", AsyncMock(return_value=(None, ())))
    monkeypatch.setattr(
        authoring, "_active_draft_gate_job", AsyncMock(return_value=None)
    )
    start = object()
    monkeypatch.setattr(authoring, "read_gate_start", AsyncMock(return_value=start))
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(revision_id=uuid4())
    session.get.return_value = None

    gate = await authoring.read_draft_revision_gate(
        session, Principal(user_id=viewer, role=Role.CONTRIBUTOR), uuid4(), uuid4()
    )

    assert gate.start is (start if reads else None)


def test_no_trial_file_listing_serves_the_report_file() -> None:
    """The file holds unscrubbed log lines, so its name is one no listing includes."""
    assert not _listable(report_path(Path("trial"), "steps/a/environment").name)
