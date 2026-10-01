from __future__ import annotations

import json
import stat
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

import ge_api.services.controlled_taxonomy_rollout as rollout_module
from ge_api import cli
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillInvalidSelection,
)
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyAccountingBlocked,
    ControlledTaxonomyJournal,
    ControlledTaxonomyRolloutRefused,
    OpenRouterKeyMetadata,
    fetch_openrouter_key_metadata,
)


@pytest.mark.parametrize(
    "failure,expected",
    [
        (ControlledTaxonomyAccountingBlocked("unknown charge"), 7),
        (ControlledBackfillInvalidSelection("invalid stage arguments"), 2),
    ],
)
async def test_cli_maps_application_rollout_failures(monkeypatch, failure, expected):
    """Application accounting subclasses and invalid arguments keep distinct exits."""

    async def operation(args):
        """Raise the application runner's refusal through the real CLI wrapper."""
        raise failure

    monkeypatch.setattr(cli, "_run_controlled_taxonomy_backfill_operation", operation)
    assert await cli._run_controlled_taxonomy_backfill(SimpleNamespace()) == expected


async def test_current_key_metadata_preserves_exact_budget_values() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/key"
        assert request.headers["Authorization"] == "Bearer taxonomy-secret"
        return httpx.Response(
            200,
            content=(
                b'{"data":{"label":"taxonomy-live","limit":5.25,'
                b'"limit_remaining":4.125,"usage":1.125,"limit_reset":null}}'
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        metadata = await fetch_openrouter_key_metadata(
            client,
            api_key="taxonomy-secret",
            base_url="https://openrouter.test",
        )

    assert metadata == OpenRouterKeyMetadata(
        label="taxonomy-live",
        limit=Decimal("5.25"),
        limit_remaining=Decimal("4.125"),
        usage=Decimal("1.125"),
        limit_reset=None,
    )


async def test_current_key_metadata_refuses_uncapped_key() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "data": {
                    "label": "shared-key",
                    "limit": None,
                    "limit_remaining": 100,
                    "usage": 1,
                    "limit_reset": None,
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ControlledTaxonomyRolloutRefused, match="uncapped"):
            await fetch_openrouter_key_metadata(
                client,
                api_key="shared-secret",
                base_url="https://openrouter.test",
            )


def test_journal_restores_budget_and_rejects_changed_identity(tmp_path: Path) -> None:
    path = tmp_path / "taxonomy.jsonl"
    identity = {
        "mode": "apply",
        "max_tasks": 50,
        "starting_usage": Decimal("1.00"),
    }
    journal = ControlledTaxonomyJournal(path, identity)
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 1,
            "committed": 1,
            "cost_usd": Decimal("0.25"),
            "provider_usage": Decimal("1.25"),
            "cost_complete": True,
        }
    )

    resumed = ControlledTaxonomyJournal(
        path,
        {**identity, "starting_usage": Decimal("9.00")},
    )
    assert resumed.cumulative_cost_usd == Decimal("0.25")
    assert resumed.processed_tasks == 1
    assert resumed.next_batch == 2
    assert resumed.open_batch is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="identity"):
        ControlledTaxonomyJournal(
            path,
            {**identity, "max_tasks": 51},
        )


def test_journal_refuses_existing_empty_report(tmp_path: Path) -> None:
    path = tmp_path / "taxonomy.jsonl"
    path.touch()

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="valid JSONL"):
        ControlledTaxonomyJournal(
            path,
            {"mode": "apply", "starting_usage": Decimal("1.00")},
        )


def test_unresolved_batch_does_not_consume_resume_task_budget(tmp_path: Path) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 1,
            "committed": 0,
            "cost_usd": Decimal("0.01"),
            "provider_usage": Decimal("1.01"),
            "cost_complete": True,
        }
    )

    assert journal.processed_tasks == 0
    assert journal.attempted_tasks == 1
    assert journal.next_batch == 2


def test_incomplete_accounting_requires_explicit_acknowledgement(
    tmp_path: Path,
) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 1,
            "committed": 0,
            "cost_usd": Decimal("0.01"),
            "provider_usage": Decimal("1.01"),
            "cost_complete": False,
        }
    )

    assert journal.accounting_blocked_batch == 1
    journal.append(
        {
            "type": "accounting_acknowledged",
            "batch": 1,
            "provider_usage": Decimal("1.01"),
        }
    )
    assert journal.accounting_blocked_batch is None


def test_provider_usage_may_advance_between_closed_batches(tmp_path: Path) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )

    cli._reconcile_taxonomy_spend(
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
    )

    assert journal.records[-1]["type"] == "provider_checkpoint_advanced"
    assert journal.cumulative_cost_usd == Decimal(0)
    assert journal.last_provider_usage == Decimal("1.01")


def test_late_provider_settlement_is_charged_before_acknowledgement(
    tmp_path: Path,
) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 1,
            "committed": 0,
            "cost_usd": Decimal(0),
            "provider_usage": Decimal("1.00"),
            "cost_complete": False,
        }
    )

    cli._reconcile_taxonomy_spend(
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.80"),
            usage=Decimal("1.20"),
            limit_reset=None,
        ),
    )

    assert journal.records[-1]["type"] == "provider_usage_reconciled"
    assert journal.records[-1]["batch"] == 1
    assert journal.cumulative_cost_usd == Decimal("0.20")
    assert journal.accounting_blocked_batch == 1
    journal.append(
        {
            "type": "accounting_acknowledged",
            "batch": 1,
            "provider_usage": Decimal("1.20"),
        }
    )
    assert journal.accounting_blocked_batch is None
    assert journal.cumulative_cost_usd == Decimal("0.20")


def test_late_provider_usage_replaces_reported_cost_floor(tmp_path: Path) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 1,
            "committed": 1,
            "cost_usd": Decimal("0.10"),
            "reported_cost_usd": Decimal("0.10"),
            "provider_cost_usd": Decimal(0),
            "provider_usage": Decimal("1.00"),
            "cost_complete": True,
        }
    )
    assert journal.cumulative_cost_usd == Decimal("0.10")

    cli._reconcile_taxonomy_spend(
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.90"),
            usage=Decimal("1.10"),
            limit_reset=None,
        ),
    )

    assert journal.cumulative_cost_usd == Decimal("0.10")
    reset = ControlledTaxonomyJournal(
        journal.path,
        {
            "mode": "apply",
            "starting_usage": Decimal(0),
            "provider_limit_reset": "monthly",
        },
        acknowledge_accounting_change=True,
    )
    assert reset.cumulative_cost_usd == Decimal("0.10")


def test_journal_records_changed_limits_and_requires_reset_acknowledgement(
    tmp_path: Path,
) -> None:
    path = tmp_path / "taxonomy.jsonl"
    identity = {
        "mode": "apply",
        "max_cost_usd": Decimal("1"),
        "provider_limit": Decimal("5"),
        "provider_limit_reset": None,
        "starting_usage": Decimal("1"),
    }
    ControlledTaxonomyJournal(path, identity)

    raised = ControlledTaxonomyJournal(
        path,
        {
            **identity,
            "max_cost_usd": Decimal("2"),
            "provider_limit": Decimal("6"),
            "starting_usage": Decimal("1.1"),
        },
    )
    assert raised.identity["max_cost_usd"] == "2"
    assert raised.identity["provider_limit"] == "6"
    assert raised.records[-1]["type"] == "identity_changed"
    assert raised.last_provider_usage == Decimal("1")

    reset_identity = {
        **identity,
        "max_cost_usd": Decimal("2"),
        "provider_limit": Decimal("6"),
        "provider_limit_reset": "monthly",
        "starting_usage": Decimal("0.1"),
    }
    with pytest.raises(
        ControlledTaxonomyAccountingBlocked,
        match="reset changed",
    ):
        ControlledTaxonomyJournal(path, reset_identity)

    acknowledged = ControlledTaxonomyJournal(
        path,
        reset_identity,
        acknowledge_accounting_change=True,
    )
    assert acknowledged.identity["provider_limit_reset"] == "monthly"
    assert acknowledged.last_provider_usage == Decimal("0.1")


def test_provider_usage_cannot_move_backwards_from_last_checkpoint(
    tmp_path: Path,
) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="moved backwards"):
        cli._validate_taxonomy_spend(
            journal,
            OpenRouterKeyMetadata(
                label="taxonomy-live",
                limit=Decimal("5"),
                limit_remaining=Decimal("4.01"),
                usage=Decimal("0.99"),
                limit_reset=None,
            ),
        )


def test_journal_repairs_torn_terminal_append(tmp_path: Path) -> None:
    path = tmp_path / "taxonomy.jsonl"
    identity = {"mode": "apply", "starting_usage": Decimal("1.00")}
    journal = ControlledTaxonomyJournal(path, identity)
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    with path.open("ab") as handle:
        handle.write(b'{"type":"batch_completed"')

    resumed = ControlledTaxonomyJournal(path, identity)

    assert resumed.open_batch is not None
    assert path.read_bytes().endswith(b"\n")
    assert b"batch_completed" not in path.read_bytes()


def test_journal_refuses_negative_budget_records(tmp_path: Path) -> None:
    path = tmp_path / "taxonomy.jsonl"
    identity = {"mode": "apply", "starting_usage": Decimal("1.00")}
    journal = ControlledTaxonomyJournal(path, identity)
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "batch_completed",
                    "batch": 1,
                    "selected": -1,
                    "committed": -1,
                    "cost_usd": "-1",
                }
            )
            + "\n"
        )

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="journal"):
        ControlledTaxonomyJournal(path, identity)


def test_journal_append_refuses_path_replaced_by_symlink(tmp_path: Path) -> None:
    path = tmp_path / "taxonomy.jsonl"
    victim = tmp_path / "victim.txt"
    victim.write_text("unchanged")
    journal = ControlledTaxonomyJournal(
        path,
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    path.unlink()
    path.symlink_to(victim)

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="unsafe"):
        journal.append({"type": "summary", "cost_usd": Decimal(0)})

    assert victim.read_text() == "unchanged"


def test_journal_append_validates_terminal_before_writing(tmp_path: Path) -> None:
    path = tmp_path / "taxonomy.jsonl"
    task_id = uuid4()
    journal = ControlledTaxonomyJournal(
        path,
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    before = path.read_bytes()

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="committed"):
        journal.append(
            {
                "type": "batch_reconciled",
                "batch": 1,
                "selected": 1,
                "assigned": 0,
                "committed": 2,
                "cost_usd": Decimal("0.01"),
                "provider_usage": Decimal("1.01"),
                "cost_complete": True,
            }
        )

    assert path.read_bytes() == before
    assert journal.open_batch is not None


def test_journal_append_translates_filesystem_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "taxonomy.jsonl"
    journal = ControlledTaxonomyJournal(
        path,
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    before = path.read_bytes()

    def fail_write(descriptor: int, data: bytes) -> int:
        del descriptor, data
        raise OSError("disk full")

    monkeypatch.setattr(rollout_module.os, "write", fail_write)

    with pytest.raises(ControlledTaxonomyRolloutRefused, match="could not be written"):
        journal.append({"type": "summary", "cost_usd": Decimal(0)})

    assert path.read_bytes() == before
    assert len(journal.records) == 1


def test_journal_tracks_all_dry_run_attempts_without_marking_failures_complete(
    tmp_path: Path,
) -> None:
    path = tmp_path / "taxonomy.jsonl"
    accepted_id = uuid4()
    unresolved_id = uuid4()
    journal = ControlledTaxonomyJournal(
        path,
        {"mode": "dry-run", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(accepted_id), str(unresolved_id)],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_classified",
            "batch": 1,
            "selected": 2,
            "committed": 1,
            "cost_usd": Decimal("0.02"),
            "report": {
                "tasks": [
                    {"task_id": str(accepted_id), "status": "accepted"},
                    {"task_id": str(unresolved_id), "status": "unresolved"},
                ]
            },
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 2,
            "committed": 1,
            "cost_usd": Decimal("0.02"),
            "provider_usage": Decimal("1.02"),
            "cost_complete": True,
        }
    )

    assert set(journal.attempted_task_ids) == {accepted_id, unresolved_id}
    assert journal.completed_task_ids == (accepted_id,)


def test_journal_appends_validate_incrementally(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "max_tasks": 2, "starting_usage": Decimal("1.00")},
    )

    def forbidden() -> None:
        pytest.fail("append replayed the full journal validation")

    monkeypatch.setattr(journal, "_validate_records", forbidden)
    journal.append(
        {"type": "worklist_planned", "task_ids": [str(uuid4()), str(uuid4())]}
    )
    journal.append({"type": "summary", "cost_usd": Decimal(0)})


def test_journal_worklist_tracks_tasks_assigned_by_another_writer(
    tmp_path: Path,
) -> None:
    task_ids = (uuid4(), uuid4())
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "max_tasks": 2, "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {"type": "worklist_planned", "task_ids": [str(value) for value in task_ids]}
    )
    journal.append({"type": "worklist_skipped", "task_ids": [str(task_ids[0])]})

    assert journal.planned_task_ids == task_ids
    assert journal.completed_task_ids == (task_ids[0],)
    assert journal.processed_tasks == 1


async def test_open_batch_reconciliation_records_provider_delta(
    tmp_path: Path,
) -> None:
    task_ids = (uuid4(), uuid4())
    classification_id = uuid4()
    rollout_operation_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id) for task_id in task_ids],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": "monthly",
            "rollout_operation_id": str(rollout_operation_id),
        }
    )

    class Session:
        calls = 0

        async def execute(self, statement):
            del statement
            self.calls += 1
            values = (
                [(task_ids[0], classification_id)]
                if self.calls == 1
                else [
                    (
                        task_ids[0],
                        classification_id,
                        "accepted",
                        Decimal("0.25"),
                    )
                ]
            )
            return type(
                "Rows",
                (),
                {"all": lambda _: values},
            )()

    await cli._reconcile_taxonomy_batch(
        Session(),
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.75"),
            usage=Decimal("1.25"),
            limit_reset="monthly",
        ),
    )

    assert journal.open_batch is None
    assert journal.cumulative_cost_usd == Decimal("0.25")
    assert journal.processed_tasks == 1
    assert journal.attempted_tasks == 2
    record = json.loads(journal.path.read_text().splitlines()[-1])
    assert record["type"] == "batch_reconciled"
    assert record["assigned"] == 1
    assert record["accepted_classifications"] == [
        {
            "task_id": str(task_ids[0]),
            "classification_id": str(classification_id),
        }
    ]


async def test_classified_checkpoint_reconciles_without_database_assignments(
    tmp_path: Path,
) -> None:
    task_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "dry-run", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_classified",
            "batch": 1,
            "selected": 1,
            "committed": 1,
            "cost_usd": Decimal("0.03"),
            "report": {"tasks": [{"task_id": str(task_id), "status": "accepted"}]},
        }
    )

    class Session:
        async def execute(self, statement):
            del statement
            return type("Rows", (), {"all": lambda self: []})()

    resumed = ControlledTaxonomyJournal(journal.path, journal.identity)
    assert resumed.classified_batch is not None
    await cli._reconcile_taxonomy_batch(
        Session(),
        resumed,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.97"),
            usage=Decimal("1.03"),
            limit_reset=None,
        ),
    )

    assert resumed.open_batch is None
    assert resumed.processed_tasks == 1
    assert resumed.completed_task_ids == (task_id,)
    assert resumed.records[-1]["type"] == "batch_reconciled"
    assert resumed.records[-1]["committed"] == 1


async def test_correction_reconciliation_ignores_baseline_assignment(
    tmp_path: Path,
) -> None:
    task_id = uuid4()
    classification_id = uuid4()
    rollout_operation_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "correction", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "baseline_assignments": {
                str(task_id): [str(classification_id)],
            },
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
            "rollout_operation_id": str(rollout_operation_id),
        }
    )

    class Session:
        calls = 0

        async def execute(self, statement):
            del statement
            self.calls += 1
            values = [(task_id, classification_id)] if self.calls == 1 else []
            return type(
                "Rows",
                (),
                {"all": lambda _: values},
            )()

    await cli._reconcile_taxonomy_batch(
        Session(),
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.75"),
            usage=Decimal("1.25"),
            limit_reset=None,
        ),
    )

    assert journal.processed_tasks == 0
    assert journal.attempted_tasks == 1
    assert journal.records[-1]["assigned"] == 0


async def test_reconciliation_detects_committed_unresolved_run(
    tmp_path: Path,
) -> None:
    task_id = uuid4()
    classification_id = uuid4()
    rollout_operation_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "baseline_assignments": {},
            "baseline_classifications": {},
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
            "rollout_operation_id": str(rollout_operation_id),
        }
    )

    class Session:
        calls = 0

        async def execute(self, statement):
            del statement
            self.calls += 1
            values = (
                []
                if self.calls == 1
                else [(task_id, classification_id, "unresolved", None)]
            )
            return type("Rows", (), {"all": lambda _: values})()

    unresolved = await cli._reconcile_taxonomy_batch(
        Session(),
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
    )

    assert unresolved is True
    assert journal.open_batch is None
    assert journal.processed_tasks == 0
    assert journal.records[-1]["unresolved_task_ids"] == [str(task_id)]


async def test_reconciliation_preserves_incomplete_accounting_block(
    tmp_path: Path,
) -> None:
    task_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "baseline_assignments": {},
            "baseline_classifications": {},
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_classified",
            "batch": 1,
            "selected": 1,
            "committed": 0,
            "cost_usd": Decimal("0.01"),
            "report": {
                "cost_complete": False,
                "tasks": [{"task_id": str(task_id), "status": "unresolved"}],
            },
        }
    )

    class Session:
        calls = 0

        async def execute(self, statement):
            del statement
            self.calls += 1
            values = [] if self.calls == 1 else [(task_id, uuid4(), "unresolved", None)]
            return type("Rows", (), {"all": lambda _: values})()

    await cli._reconcile_taxonomy_batch(
        Session(),
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
    )

    assert journal.records[-1]["type"] == "batch_reconciled"
    assert journal.records[-1]["cost_complete"] is False
    assert journal.accounting_blocked_batch == 1


async def test_reconciliation_allows_acknowledged_reset_change(tmp_path: Path) -> None:
    task_id = uuid4()
    rollout_operation_id = uuid4()
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "baseline_assignments": {},
            "baseline_classifications": {},
            "provider_usage": Decimal("1.00"),
            "provider_limit_reset": None,
            "rollout_operation_id": str(rollout_operation_id),
        }
    )

    class Session:
        async def execute(self, statement):
            del statement
            return type("Rows", (), {"all": lambda _: []})()

    await cli._reconcile_taxonomy_batch(
        Session(),
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("4.9"),
            usage=Decimal("0.1"),
            limit_reset="monthly",
        ),
        acknowledge_accounting_change=True,
    )

    assert journal.records[-1]["type"] == "batch_reconciled"
    assert journal.records[-1]["provider_cost_usd"] == "0"
    assert journal.records[-1]["cost_complete"] is False
    assert journal.accounting_blocked_batch == 1
