from __future__ import annotations

import json
import stat
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from ge_api import cli
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyJournal,
    ControlledTaxonomyRolloutRefused,
    OpenRouterKeyMetadata,
    fetch_openrouter_key_metadata,
)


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
        }
    )

    assert journal.processed_tasks == 0
    assert journal.attempted_tasks == 1
    assert journal.next_batch == 2


def test_provider_usage_may_advance_between_closed_batches(tmp_path: Path) -> None:
    journal = ControlledTaxonomyJournal(
        tmp_path / "taxonomy.jsonl",
        {"mode": "apply", "starting_usage": Decimal("1.00")},
    )

    cli._validate_taxonomy_spend(
        journal,
        OpenRouterKeyMetadata(
            label="taxonomy-live",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
    )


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


async def test_open_batch_reconciliation_records_provider_delta(
    tmp_path: Path,
) -> None:
    task_ids = (uuid4(), uuid4())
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
        }
    )

    class Session:
        async def execute(self, statement):
            del statement
            return type(
                "Rows",
                (),
                {"all": lambda self: [(task_ids[0], uuid4())]},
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
        }
    )

    class Session:
        async def execute(self, statement):
            del statement
            return type(
                "Rows",
                (),
                {"all": lambda self: [(task_id, classification_id)]},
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
