"""STA-1574: who reads what a start printed, and that the gate answer carries it."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import DraftRevisionGateResult, ValidityGateResult
from ge_api.routers.authoring import _draft_gate_response
from ge_api.schemas import GateStartRead
from ge_api.services import authoring, trial_projection
from ge_api.services.gate_read import read_gate_start, read_task_validity_gate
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

#: The same report with a line printed under each part.
PRINTED = {
    **REPORT,
    "containers": [{**REPORT["containers"][0], "log": ["container line"]}],
    "startup": {"passed": False, "error": "step said", "log": ["step line"]},
    "collectors": [
        {
            "service": "world",
            "command": "sh /collect.sh",
            "exit_code": None,
            "error": "collector said",
            "log": ["collector line"],
        }
    ],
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
        all=lambda: [], one_or_none=lambda: None, first=lambda: (uuid4(), "author")
    )
    session.scalar.return_value = REPORT
    asker = Principal(user_id="author", role=Role.CONTRIBUTOR) if with_start else None

    read = await read_task_validity_gate(
        session, task_id, principal=asker, contributor_id="author"
    )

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
    ("viewer", "role", "submitter", "shown"),
    [
        ("author", Role.CONTRIBUTOR, "author", "whole"),
        ("runner", Role.CONTRIBUTOR, "runner", "nothing"),
        ("operator", Role.ADMIN, "operator", "whole"),
        ("operator", Role.ADMIN, "author", "whole"),
        ("operator", Role.ADMIN, "runner", "facts"),
    ],
)
async def test_the_trial_page_shows_printed_lines_only_of_a_trusted_run(
    viewer: str, role: Role, submitter: str, shown: str
) -> None:
    """An admin reads another person's run there, so the gate answers' rule holds."""
    session = AsyncMock()
    session.scalar.return_value = "author"
    trial = SimpleNamespace(
        task_id=uuid4(),
        submitted_by=submitter,
        harbor_payload={"id": "t", "_ge_start": PRINTED},
    )

    payload = await trial_projection._readable_payload(
        session, Principal(user_id=viewer, role=role), trial
    )

    if shown == "nothing":
        assert payload == {"id": "t"}
        return
    start = payload["_ge_start"]
    row = start["containers"][0]
    said = (row["log"], start["startup"]["error"], start["missing_files"])
    whole = (["container line"], "step said", ["/app/report.md"])
    assert said == (([], None, []) if shown == "facts" else whole)
    assert (payload["id"], row["exit_code"]) == ("t", 3)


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
    session = AsyncMock()
    session.scalar.side_effect = [SimpleNamespace(revision_id=uuid4()), REPORT]
    session.execute.return_value = SimpleNamespace(first=lambda: (uuid4(), "author"))
    session.get.return_value = None

    gate = await authoring.read_draft_revision_gate(
        session, Principal(user_id=viewer, role=Role.CONTRIBUTOR), uuid4(), uuid4()
    )

    assert (gate.start is not None) is reads


@pytest.mark.parametrize(
    ("viewer", "role", "submitter", "printed"),
    [
        ("author", Role.CONTRIBUTOR, "author", True),
        ("author", Role.CONTRIBUTOR, "operator", False),
        ("operator", Role.ADMIN, "operator", True),
        ("operator", Role.ADMIN, "author", True),
        ("second-operator", Role.ADMIN, "operator", False),
    ],
)
async def test_another_persons_run_shows_no_printed_lines(
    viewer: str, role: Role, submitter: str, printed: bool
) -> None:
    """A task can print the key that paid its run, so only trusted runs keep lines."""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(first=lambda: (uuid4(), submitter))
    session.scalar.return_value = PRINTED

    start = await read_gate_start(
        session, sa.true(), Principal(user_id=viewer, role=role), "author"
    )

    assert start is not None
    rows = [*start.containers, start.startup, *start.collectors]
    lines = [["container line"], ["step line"], ["collector line"]]
    assert [row.log for row in rows] == (lines if printed else [[], [], []])
    said = (start.startup.error, start.collectors[0].error, start.missing_files)
    all_said = ("step said", "collector said", ["/app/report.md"])
    assert said == (all_said if printed else (None, None, []))
    facts = (start.containers[0].exit_code, start.startup.passed)
    assert (*facts, start.collectors[0].command) == (3, False, "sh /collect.sh")


async def test_a_reader_of_no_start_costs_no_query() -> None:
    """Every task page asks, and most viewers are neither the author nor an admin."""
    session = AsyncMock()
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)

    assert await read_gate_start(session, sa.true(), viewer, "author") is None

    session.execute.assert_not_awaited()
    session.scalar.assert_not_awaited()


async def test_only_the_nop_trials_record_is_a_gates_start() -> None:
    """A checks job whose nop recorded nothing shows no start, never the oracle's."""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(first=lambda: (uuid4(), "author"))
    session.scalar.return_value = None
    author = Principal(user_id="author", role=Role.CONTRIBUTOR)

    assert await read_gate_start(session, sa.true(), author, "author") is None

    lookup = session.scalar.await_args.args[0]
    where = lookup.whereclause.compile(dialect=postgresql.dialect())
    assert "trials.agent_name = " in str(where)
    assert "nop" in where.params.values()


def test_the_draft_gate_answer_carries_the_start_when_serialized() -> None:
    """The draft page reads the start from the response body, not from the model."""
    gate = DraftRevisionGateResult(
        revision_id=uuid4(),
        digest="sha256:" + "a" * 64,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=False,
        passed=False,
    )
    revision = SimpleNamespace(
        revision_id=gate.revision_id,
        sequence=1,
        manifest_digest="sha256:" + "b" * 64,
        harbor_digest="sha256:" + "c" * 64,
    )
    state = authoring.DraftRevisionGate(
        draft_id=uuid4(),
        revision=revision,
        gate=gate,
        start=GateStartRead.model_validate(REPORT),
    )

    body = json.loads(_draft_gate_response(state, estimated_usd=0.0).model_dump_json())

    start = body["validity_gate"].get("start") or {}
    assert start.get("missing_files") == ["/app/report.md"]


def test_no_trial_file_listing_serves_the_report_file() -> None:
    """The file holds unscrubbed log lines, so its name is one no listing includes."""
    assert not _listable(report_path(Path("trial"), "trial-a__env").name)
