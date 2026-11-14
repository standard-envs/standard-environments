from __future__ import annotations

import asyncio
import importlib
import json
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import httpx
import pytest

from ge_api import cli
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillAssignmentReport,
    ControlledBackfillReport,
    ControlledBackfillRetryableError,
    ControlledBackfillTaskReport,
    ControlledTaxonomyStatus,
)
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyJournal,
    ControlledTaxonomyRolloutRefused,
    OpenRouterKeyMetadata,
    taxonomy_fallback_route,
)
from ge_api.services.fork_taxonomy_backfill import ForkTaxonomyBackfillReport
from ge_api.services.harbor_dataset_publish import ImportAttemptRecord
from ge_api.settings import ApiSettings
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.openrouter_taxonomy import OpenRouterStructuredTaxonomyClassifier
from ge_core.adapters.subscription_taxonomy import SubscriptionTaxonomyClassifier
from ge_core.ports.identity import Principal, Role

MODULE_NAME = "ge_api.services.harbor_dataset_import"
DATASET_ROOT = Path(__file__).parent / "data/harbor-dataset-v1"
MANIFEST_DIGEST = (
    "sha256:5cd193eafbf36d23af685f5730e05860a2bca27ea1bb23e094ad3569d2a2bc4c"
)
TAXONOMY_REPORT = Path(__file__).parent / "data/taxonomy-classification.v1.json"
REAL_TAXONOMY_ROLLOUT_LOCK = cli._taxonomy_rollout_lock


@pytest.fixture(autouse=True)
def _controlled_taxonomy_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def available(settings):
        del settings
        yield True

    monkeypatch.setattr(cli, "_taxonomy_rollout_lock", available)


class _EmptyRows:
    def all(self) -> list[object]:
        return []


def _controlled_task_report(
    task_id,
    *,
    status: str = "accepted",
    cost_complete: bool = True,
) -> ControlledBackfillTaskReport:
    return ControlledBackfillTaskReport(
        task_id=str(task_id),
        evidence_digest="sha256:" + "a" * 64,
        status=status,
        resolved_model="typesafe/jev-1.13",
        fallback_reason=("accounting_error" if status == "unresolved" else None),
        reused=False,
        model_calls=1,
        input_tokens=10,
        output_tokens=2,
        cost_usd=Decimal("0.01"),
        cost_complete=cost_complete,
        request_ids=("request-1",),
        assignments=(
            ()
            if status == "unresolved"
            else (
                ControlledBackfillAssignmentReport(
                    "domain", "business_operations", 0.98, True
                ),
                ControlledBackfillAssignmentReport(
                    "capability", "workflow_execution", 0.97, True
                ),
            )
        ),
    )


def harbor_dataset_module() -> ModuleType:
    try:
        return importlib.import_module(MODULE_NAME)
    except ModuleNotFoundError as exc:
        if exc.name == MODULE_NAME:
            pytest.fail(
                "ticket 116 M1 is missing ge_api.services.harbor_dataset_import",
                pytrace=False,
            )
        raise


async def test_canonical_dry_run_cli_delegates_without_legacy_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = harbor_dataset_module()
    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: ApiSettings(dataset_max_task_bytes=16 * 1024**3),
    )
    reached: dict[str, Any] = {}

    class ImporterReached(RuntimeError):
        pass

    class ImporterSpy:
        def __init__(self, *args: object, **kwargs: object) -> None:
            reached["constructor_args"] = args
            reached["constructor_kwargs"] = kwargs
            self.publisher = kwargs["publisher"]

        async def import_harbor_dataset(
            self,
            manifest_location: object,
            expected_digest: str,
            *,
            dry_run: bool = False,
        ) -> object:
            reached["manifest_location"] = manifest_location
            reached["expected_digest"] = expected_digest
            reached["dry_run"] = dry_run
            reached["publisher"] = self.publisher
            raise ImporterReached

    def forbidden_legacy_dependency(*args: object, **kwargs: object) -> Any:
        raise AssertionError(
            "canonical dry run constructed a legacy platform dependency"
        )

    monkeypatch.setattr(cli, "HarborDatasetImporter", ImporterSpy, raising=False)
    monkeypatch.setattr(cli, "ManifestLocation", module.ManifestLocation, raising=False)
    monkeypatch.setattr(
        cli, "LocalManifestReader", module.LocalManifestReader, raising=False
    )
    monkeypatch.setattr(
        cli,
        "RejectingDatasetPublisher",
        module.RejectingDatasetPublisher,
        raising=False,
    )
    for attribute in (
        "build_object_storage",
        "get_settings",
        "session_scope",
        "_ensure_user",
        "ingest_dataset",
    ):
        monkeypatch.setattr(cli, attribute, forbidden_legacy_dependency)

    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            MANIFEST_DIGEST,
            "--dry-run",
            "--as-user",
            "dev-admin",
        ]
    )

    with pytest.raises(ImporterReached):
        await cli._run_dataset(args)

    constructor = reached["constructor_kwargs"]
    assert reached["constructor_args"] == ()
    assert constructor["principal"] == await DevHeaderIdentity().principal_for(
        "dev-admin"
    )
    assert constructor["principal"].role is Role.ADMIN
    assert type(constructor["reader"]).__name__ == "LocalManifestReader"
    assert type(constructor["publisher"]).__name__ == "RejectingDatasetPublisher"
    assert reached["manifest_location"] == module.ManifestLocation(root=DATASET_ROOT)
    assert reached["expected_digest"] == MANIFEST_DIGEST
    assert reached["dry_run"] is True
    # The hidden per-task byte setting reaches the importer the CLI builds.
    assert constructor["limits"].max_task_bytes == 16 * 1024**3


@pytest.mark.parametrize(
    "user_id",
    [
        "dev-contributor",
        "dev-reviewer",
        "dev-lab",
        "unknown-user",
        "admin",
    ],
)
async def test_canonical_dry_run_refuses_non_admin_identity_before_importer_or_io(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    user_id: str,
) -> None:
    module = harbor_dataset_module()

    class ImporterMustNotConstruct:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pytest.fail("unauthorized canonical CLI constructed HarborDatasetImporter")

    def root_must_not_open(*args: object, **kwargs: object) -> int:
        pytest.fail("unauthorized canonical CLI opened the dataset root")

    def legacy_must_not_construct(*args: object, **kwargs: object) -> object:
        pytest.fail("canonical authorization constructed a legacy dependency")

    monkeypatch.setattr(cli, "HarborDatasetImporter", ImporterMustNotConstruct)
    monkeypatch.setattr(module.LocalManifestReader, "open_root", root_must_not_open)
    for attribute in (
        "build_object_storage",
        "get_settings",
        "session_scope",
        "_ensure_user",
        "ingest_dataset",
    ):
        monkeypatch.setattr(cli, attribute, legacy_must_not_construct)
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            MANIFEST_DIGEST,
            "--dry-run",
            "--as-user",
            user_id,
        ]
    )

    result = await cli._run_dataset(args)

    assert result == 2
    assert "admin" in capsys.readouterr().err.lower()


def test_taxonomy_backfill_cli_parses_audit_arguments(tmp_path: Path) -> None:
    report = tmp_path / "taxonomy.json"

    args = cli.build_parser().parse_args(
        [
            "dataset-taxonomy-backfill",
            "--catalog",
            str(tmp_path),
            "--report-json",
            str(report),
            "--apply",
            "--as-user",
            "dev-admin",
        ]
    )

    assert args.catalog == tmp_path
    assert args.report_json == report
    assert args.apply is True


def test_controlled_taxonomy_backfill_cli_parses_batch_limits(tmp_path: Path) -> None:
    report = tmp_path / "controlled.json"

    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report),
            "--limit",
            "25",
            "--max-cost-usd",
            "1.50",
            "--batch-size",
            "10",
            "--concurrency",
            "3",
            "--acknowledge-accounting-block",
            "7",
            "--acknowledge-provider-reset",
            "--retry-unresolved",
            "--apply",
        ]
    )

    assert args.report_json == report
    assert args.max_tasks == 25
    assert args.max_cost_usd == Decimal("1.50")
    assert args.batch_size == 10
    assert args.concurrency == 3
    assert args.acknowledge_accounting_block == 7
    assert args.acknowledge_provider_reset is True
    assert args.retry_unresolved is True
    assert args.apply is True


def test_controlled_taxonomy_worklist_retries_before_filling_the_canary() -> None:
    unresolved, fresh, completed = uuid4(), uuid4(), uuid4()
    planned = (unresolved, completed, fresh)

    selected, fresh_cursor, retry_cursor = cli._next_taxonomy_worklist_batch(
        planned,
        {completed},
        {unresolved, completed},
        fresh_cursor=0,
        retry_cursor=0,
        batch_size=1,
        retry_unresolved=True,
    )

    assert selected == (unresolved,)
    assert fresh_cursor == 0
    assert retry_cursor == 1

    selected, fresh_cursor, retry_cursor = cli._next_taxonomy_worklist_batch(
        planned,
        {completed, unresolved},
        {unresolved, completed},
        fresh_cursor=fresh_cursor,
        retry_cursor=retry_cursor,
        batch_size=1,
        retry_unresolved=True,
    )

    assert selected == (fresh,)
    assert fresh_cursor == len(planned)
    assert retry_cursor == len(planned)


def test_controlled_taxonomy_worklist_requires_explicit_unresolved_retry() -> None:
    unresolved = uuid4()

    selected, fresh_cursor, retry_cursor = cli._next_taxonomy_worklist_batch(
        (unresolved,),
        set(),
        {unresolved},
        fresh_cursor=0,
        retry_cursor=0,
        batch_size=1,
        retry_unresolved=False,
    )

    assert selected == ()
    assert fresh_cursor == 1
    assert retry_cursor == 0


@pytest.mark.parametrize(
    ("transport", "route", "identity"),
    [
        ("none", type(None), "none"),
        ("openrouter", OpenRouterStructuredTaxonomyClassifier, None),
        (
            "subscription",
            SubscriptionTaxonomyClassifier,
            "agy/gemini-3.8-flash:low,codex/gpt-6-sol:low",
        ),
    ],
)
async def test_controlled_taxonomy_fallback_follows_the_transport_setting(
    transport: str, route: type, identity: str | None
) -> None:
    settings = ApiSettings(
        taxonomy_fallback_transport=transport,  # type: ignore[arg-type]
        taxonomy_subscription_fallback_routes=(
            "agy/gemini-3.8-flash:low,codex/gpt-6-sol:low"
        ),
    )

    async with httpx.AsyncClient() as client:
        fallback = cli._taxonomy_fallback(settings, client, "test-key")

    assert type(fallback) is route
    if identity is not None:
        assert taxonomy_fallback_route(settings) == identity


async def test_controlled_taxonomy_batch_requires_provider_cap_within_budget(
    tmp_path: Path,
) -> None:
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )
    journal = ControlledTaxonomyJournal(
        args.report_json,
        {"mode": "apply", "starting_usage": Decimal(0)},
    )

    with pytest.raises(
        ControlledTaxonomyRolloutRefused,
        match="remaining hard cap exceeds the remaining application budget",
    ):
        await cli._taxonomy_batch(
            args,
            settings=ApiSettings(),
            core=object(),
            client=object(),
            secret="test-key",
            metadata=OpenRouterKeyMetadata(
                label="taxonomy-test",
                limit=Decimal("2"),
                limit_remaining=Decimal("2"),
                usage=Decimal(0),
                limit_reset=None,
            ),
            journal=journal,
            storage=object(),
            limit=1,
            max_cost_usd=Decimal("1"),
        )


async def test_controlled_taxonomy_batch_refuses_unsettled_provider_allowance(
    tmp_path: Path,
) -> None:
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )
    journal = ControlledTaxonomyJournal(
        args.report_json,
        {"mode": "apply", "starting_usage": Decimal("0")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal(0),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_completed",
            "batch": 1,
            "selected": 1,
            "committed": 0,
            "cost_usd": Decimal("0.10"),
            "reported_cost_usd": Decimal("0.10"),
            "provider_cost_usd": Decimal("0.02"),
            "provider_usage": Decimal("0.02"),
            "cost_complete": True,
        }
    )

    with pytest.raises(
        ControlledTaxonomyRolloutRefused,
        match="remaining hard cap exceeds the remaining application budget",
    ):
        await cli._taxonomy_batch(
            args,
            settings=ApiSettings(),
            core=object(),
            client=object(),
            secret="test-key",
            metadata=OpenRouterKeyMetadata(
                label="taxonomy-test",
                limit=Decimal("1"),
                limit_remaining=Decimal("0.98"),
                usage=Decimal("0.02"),
                limit_reset=None,
            ),
            journal=journal,
            storage=object(),
            limit=1,
            max_cost_usd=Decimal("0.90"),
        )


@pytest.mark.parametrize(
    ("failure", "expected_exit", "expected_message"),
    [
        (
            cli.ControlledTaxonomyAccountingBlocked(
                "taxonomy advisory lock connection was lost"
            ),
            7,
            "taxonomy accounting blocked",
        ),
        (
            cli.ControlledBackfillInvalidSelection(
                "correction tasks must be reachable benchmark references"
            ),
            2,
            "controlled taxonomy operation refused",
        ),
    ],
)
async def test_controlled_taxonomy_command_maps_operator_errors_to_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
    expected_exit: int,
    expected_message: str,
) -> None:
    async def fail(args) -> int:
        del args
        raise failure

    monkeypatch.setattr(cli, "_run_controlled_taxonomy_backfill_operation", fail)

    assert await cli._run_controlled_taxonomy_backfill(object()) == expected_exit
    assert expected_message in capsys.readouterr().err


def test_taxonomy_commit_sha_must_be_reachable_from_origin_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        (
            type(
                "Completed",
                (),
                {"returncode": 0, "stdout": "a" * 40 + "\n", "stderr": ""},
            )(),
            type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
            type("Completed", (), {"returncode": 1, "stdout": "", "stderr": ""})(),
        )
    )
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: next(responses))

    with pytest.raises(
        ControlledTaxonomyRolloutRefused,
        match="not reachable from origin/main",
    ):
        cli._taxonomy_commit_sha("a" * 40)


def test_taxonomy_commit_sha_uses_clean_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], Path]] = []

    def run(command, **kwargs):
        calls.append((command, kwargs["cwd"]))
        stdout = "a" * 40 + "\n" if command[1:3] == ["rev-parse", "HEAD"] else ""
        return type(
            "Completed",
            (),
            {"returncode": 0, "stdout": stdout, "stderr": ""},
        )()

    monkeypatch.setattr(cli.subprocess, "run", run)

    assert cli._taxonomy_commit_sha("a" * 40) == "a" * 40
    repository = Path(cli.__file__).resolve().parents[4]
    assert [cwd for _, cwd in calls] == [repository, repository, repository]


def test_taxonomy_commit_sha_refuses_dirty_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        (
            type(
                "Completed",
                (),
                {"returncode": 0, "stdout": "a" * 40 + "\n", "stderr": ""},
            )(),
            type(
                "Completed",
                (),
                {
                    "returncode": 0,
                    "stdout": " M services/api/src/ge_api/cli.py\n",
                    "stderr": "",
                },
            )(),
        )
    )
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: next(responses))

    with pytest.raises(
        ControlledTaxonomyRolloutRefused,
        match="requires a clean source checkout",
    ):
        cli._taxonomy_commit_sha("a" * 40)


def test_taxonomy_commit_sha_must_match_running_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: type(
            "Completed",
            (),
            {"returncode": 0, "stdout": "b" * 40 + "\n", "stderr": ""},
        )(),
    )

    with pytest.raises(
        ControlledTaxonomyRolloutRefused,
        match="does not match the running HEAD",
    ):
        cli._taxonomy_commit_sha("a" * 40)


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "invalid"])
def test_controlled_taxonomy_backfill_cli_refuses_invalid_cost_limit(
    tmp_path: Path,
    value: str,
) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(
            [
                "controlled-taxonomy-backfill",
                "--report-json",
                str(tmp_path / "controlled.json"),
                "--limit",
                "1",
                "--max-cost-usd",
                value,
            ]
        )


def test_controlled_taxonomy_correction_identity_pins_target_tasks(
    tmp_path: Path,
) -> None:
    first, second = uuid4(), uuid4()
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.json"),
            "--limit",
            "2",
            "--max-cost-usd",
            "1",
            "--apply",
            "--task-id",
            str(second),
            "--task-id",
            str(first),
        ]
    )
    metadata = OpenRouterKeyMetadata(
        label="taxonomy-test",
        limit=Decimal("5"),
        limit_remaining=Decimal("4"),
        usage=Decimal("1"),
        limit_reset=None,
    )

    identity = cli._taxonomy_identity(
        args,
        metadata=metadata,
        commit_sha="a" * 40,
    )

    assert identity["task_ids"] == sorted([str(first), str(second)])
    assert "fallback_transport" not in identity
    for transport in ("openrouter", "subscription"):
        assert identity == cli._taxonomy_identity(
            args, metadata=metadata, commit_sha="a" * 40, fallback_transport=transport
        )
    assert cli._taxonomy_identity(
        args, metadata=metadata, commit_sha="a" * 40, fallback_transport="none"
    ) == {**identity, "fallback_transport": "none"}


@pytest.mark.parametrize("duplicate", [False, True])
async def test_controlled_taxonomy_correction_validates_task_cardinality_before_io(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    duplicate: bool,
) -> None:
    first = uuid4()
    task_ids = (first, first if duplicate else uuid4())

    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    def forbidden(*args: object, **kwargs: object) -> object:
        del args, kwargs
        pytest.fail("invalid correction opened an external dependency")

    monkeypatch.setattr(cli, "get_settings", forbidden)
    monkeypatch.setattr(cli, "session_scope", forbidden)
    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: type(
            "Settings",
            (),
            {
                "taxonomy_openrouter_api_key": Secret(),
                "taxonomy_fallback_transport": "openrouter",
            },
        )(),
    )
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "2",
            "--batch-size",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
            "--task-id",
            str(task_ids[0]),
            "--task-id",
            str(task_ids[1]),
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 2
    assert not args.report_json.exists()


async def test_controlled_taxonomy_correction_resume_only_retries_pending_task(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    accepted_id, unresolved_id = uuid4(), uuid4()
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "2",
            "--batch-size",
            "2",
            "--max-cost-usd",
            "1",
            "--apply",
            "--task-id",
            str(accepted_id),
            "--task-id",
            str(unresolved_id),
        ]
    )
    journal = ControlledTaxonomyJournal(
        args.report_json,
        {"mode": "correction", "starting_usage": Decimal("1")},
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(accepted_id), str(unresolved_id)],
            "provider_usage": Decimal("1"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_classified",
            "batch": 1,
            "selected": 2,
            "committed": 1,
            "cost_usd": Decimal("0.01"),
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
            "cost_usd": Decimal("0.01"),
            "provider_usage": Decimal("1.01"),
            "cost_complete": True,
        }
    )

    class Session:
        async def execute(self, statement):
            del statement
            return _EmptyRows()

        async def scalars(self, statement):
            del statement
            return []

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    captured: dict[str, object] = {}

    async def backfill(session, **kwargs):
        del session
        captured.update(kwargs)
        await kwargs["before_model_calls"]((str(unresolved_id),))
        return ControlledBackfillReport(
            apply=True,
            selected=1,
            classified=1,
            fallback=0,
            reused=0,
            unresolved=0,
            remaining=0,
            cost_usd=Decimal("0.01"),
            tasks=(_controlled_task_report(unresolved_id),),
        )

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.98"),
            usage=Decimal("1.02"),
            limit_reset=None,
        )

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)

    report, exit_status, _ = await cli._taxonomy_batch(
        args,
        settings=ApiSettings(),
        core=type("Core", (), {"bundle_root": tmp_path / "bundles"})(),
        client=object(),
        secret="test-key",
        metadata=OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        ),
        journal=journal,
        storage=object(),
        limit=1,
        max_cost_usd=Decimal("5"),
    )

    assert report is not None
    assert exit_status is None
    assert captured["task_ids"] == (unresolved_id,)
    assert not Path(captured["bundle_root"]).exists()


async def test_controlled_taxonomy_backfill_requires_key_before_opening_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        pytest.fail("missing classifier key opened a dependency")

    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: type("Settings", (), {"taxonomy_openrouter_api_key": None})(),
    )
    monkeypatch.setattr(cli, "session_scope", forbidden)
    monkeypatch.setattr(cli.httpx, "AsyncClient", forbidden)
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.json"),
            "--limit",
            "25",
            "--max-cost-usd",
            "1",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 2


@pytest.mark.parametrize(
    "metadata_error",
    [
        cli.httpx.ConnectError("OpenRouter unavailable"),
        ControlledTaxonomyRolloutRefused("OpenRouter taxonomy key is uncapped"),
    ],
)
async def test_controlled_taxonomy_metadata_failure_is_accounting_block(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    metadata_error: Exception,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

    class Session:
        pass

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def metadata(client, *, api_key):
        del client, api_key
        raise metadata_error

    @asynccontextmanager
    async def rollout_lock(settings):
        del settings
        yield True

    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: type(
            "Settings",
            (),
            {
                "taxonomy_openrouter_api_key": Secret(),
                "taxonomy_fallback_transport": "openrouter",
            },
        )(),
    )
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: type("Core", (), {"bundle_root": tmp_path / "bundles"})(),
    )
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "_taxonomy_rollout_lock", rollout_lock)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "f" * 40)
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 7


async def test_controlled_taxonomy_journal_failure_uses_accounting_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

    class Session:
        async def execute(self, statement):
            del statement
            return _EmptyRows()

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("4"),
            usage=Decimal("1"),
            limit_reset=None,
        )

    async def failed_batch(*args, **kwargs):
        del args, kwargs
        raise ControlledTaxonomyRolloutRefused("taxonomy report could not be written")

    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: type(
            "Settings",
            (),
            {
                "taxonomy_openrouter_api_key": Secret(),
                "taxonomy_fallback_transport": "openrouter",
            },
        )(),
    )
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: type("Core", (), {"bundle_root": tmp_path / "bundles"})(),
    )
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "_taxonomy_batch", failed_batch)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "f" * 40)
    task_id = uuid4()
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
            "--task-id",
            str(task_id),
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 7


async def test_controlled_taxonomy_backfill_reports_unresolved_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class Session:
        async def scalar(self, statement):
            del statement
            return True

        async def execute(self, statement):
            del statement
            return _EmptyRows()

        async def scalars(self, statement):
            del statement
            return []

        async def rollback(self):
            return None

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("4"),
            usage=Decimal("1"),
            limit_reset=None,
        )

    limits = []
    planned = (uuid4(), uuid4())

    async def candidates(session, **kwargs):
        del session, kwargs
        return planned

    async def batch(*args, **kwargs):
        del args
        limits.append(kwargs["limit"])
        return (
            ControlledBackfillReport(
                apply=True,
                selected=2,
                classified=1,
                fallback=0,
                reused=0,
                unresolved=1,
                remaining=2,
                cost_usd=Decimal("0.01"),
            ),
            None,
            kwargs["metadata"],
        )

    async def status(session):
        del session
        return ControlledTaxonomyStatus(
            current_total=2,
            current_assigned=1,
            current_pending=1,
            reachable_total=2,
            reachable_assigned=1,
            reachable_pending=1,
            accepted_runs=1,
            unresolved_runs=1,
            latest_unresolved=1,
            reused_runs=0,
            fallback_runs=1,
            recorded_cost_usd=Decimal("0.01"),
        )

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    storage = object()
    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", lambda configured: storage)
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(cli, "_taxonomy_batch", batch)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "a" * 40)
    report_path = tmp_path / "controlled.json"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report_path),
            "--limit",
            "2",
            "--batch-size",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 4
    records = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert records[0]["type"] == "header"
    assert records[-1]["status"]["latest_unresolved"] == 1
    assert limits == [1]


async def test_controlled_taxonomy_backfill_reports_retryable_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class Session:
        async def scalar(self, statement):
            del statement
            return True

        async def execute(self, statement):
            del statement
            return _EmptyRows()

        async def scalars(self, statement):
            del statement
            return []

        async def rollback(self):
            return None

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    attempts = 0
    planned_task_id = uuid4()

    async def candidates(session, **kwargs):
        del session, kwargs
        return (planned_task_id,)

    async def backfill(session, **kwargs):
        nonlocal attempts
        del session
        attempts += 1
        task_id = kwargs["candidate_task_ids"][0]
        await kwargs["before_model_calls"]((str(task_id),))
        if attempts == 1:
            raise ControlledBackfillRetryableError(
                "taxonomy classifier rate limited",
                retry_after_seconds=9,
            )
        return ControlledBackfillReport(
            apply=False,
            selected=1,
            classified=1,
            fallback=0,
            reused=0,
            unresolved=0,
            remaining=0,
            cost_usd=Decimal("0.01"),
            tasks=(_controlled_task_report(task_id),),
        )

    metadata_calls = 0

    async def metadata(client, *, api_key):
        nonlocal metadata_calls
        del client, api_key
        metadata_calls += 1
        usage = {
            1: Decimal("1"),
            2: Decimal("1.01"),
            3: Decimal("1.01"),
            4: Decimal("1.02"),
        }[metadata_calls]
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("1.5"),
            limit_remaining=Decimal("0.5"),
            usage=usage,
            limit_reset=None,
        )

    async def status(session):
        del session
        return ControlledTaxonomyStatus(
            current_total=1,
            current_assigned=1,
            current_pending=0,
            reachable_total=1,
            reachable_assigned=1,
            reachable_pending=0,
            accepted_runs=1,
            unresolved_runs=0,
            latest_unresolved=0,
            reused_runs=0,
            fallback_runs=0,
            recorded_cost_usd=Decimal("0.01"),
        )

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", lambda configured: object())
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "b" * 40)
    report_path = tmp_path / "controlled.json"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report_path),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 75
    stderr = capsys.readouterr().err
    assert "retry required" in stderr
    assert "retry_after_seconds=9" in stderr
    records = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert records[-1]["type"] == "batch_retryable"
    assert records[-1]["cost_usd"] == "0.01"

    assert await cli._run_controlled_taxonomy_backfill(args) == 0
    resumed = ControlledTaxonomyJournal(
        report_path,
        records[0]["identity"],
    )
    assert attempts == 2
    assert resumed.processed_tasks == 1
    assert resumed.attempted_tasks == 2


async def test_controlled_taxonomy_resume_uses_durable_checkpoint_with_exhausted_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

    class Session:
        async def execute(self, statement):
            del statement
            return _EmptyRows()

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    current = OpenRouterKeyMetadata(
        label="taxonomy-test",
        limit=Decimal("1.1"),
        limit_remaining=Decimal("0"),
        usage=Decimal("1.1"),
        limit_reset=None,
    )

    async def metadata(client, *, api_key):
        del client, api_key
        return current

    async def status(session):
        del session
        return ControlledTaxonomyStatus(
            current_total=1,
            current_assigned=0,
            current_pending=1,
            reachable_total=1,
            reachable_assigned=0,
            reachable_pending=1,
            accepted_runs=0,
            unresolved_runs=0,
            latest_unresolved=0,
            reused_runs=0,
            fallback_runs=0,
            recorded_cost_usd=Decimal(0),
        )

    async def forbidden(*args: object, **kwargs: object):
        del args, kwargs
        pytest.fail("durable dry-run checkpoint repeated model work")

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    report_path = tmp_path / "controlled.jsonl"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report_path),
            "--limit",
            "1",
            "--batch-size",
            "1",
            "--max-cost-usd",
            "1",
        ]
    )
    starting = replace(current, limit_remaining=Decimal("0.1"), usage=Decimal("1"))
    journal = ControlledTaxonomyJournal(
        report_path,
        cli._taxonomy_identity(args, metadata=starting, commit_sha="9" * 40),
    )
    task_id = uuid4()
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(task_id)],
            "provider_usage": Decimal("1"),
            "provider_limit_reset": None,
        }
    )
    journal.append(
        {
            "type": "batch_classified",
            "batch": 1,
            "selected": 1,
            "committed": 1,
            "cost_usd": Decimal("0.1"),
            "report": {
                "cost_complete": True,
                "tasks": [{"task_id": str(task_id), "status": "accepted"}],
            },
        }
    )

    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", lambda configured: object())
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "_taxonomy_batch", forbidden)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "9" * 40)

    assert await cli._run_controlled_taxonomy_backfill(args) == 5
    records = [json.loads(line) for line in report_path.read_text().splitlines()]
    reconciled = next(
        record for record in records if record["type"] == "batch_reconciled"
    )
    assert reconciled["committed"] == 1
    assert reconciled["cost_usd"] == "0.1"


async def test_incomplete_batch_accounting_keeps_reconcilable_intent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Session:
        async def execute(self, statement):
            del statement
            return _EmptyRows()

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def backfill(session, **kwargs):
        del session
        task_id = uuid4()
        await kwargs["before_model_calls"]((str(task_id),))
        return ControlledBackfillReport(
            apply=True,
            selected=1,
            classified=0,
            fallback=0,
            reused=0,
            unresolved=1,
            remaining=1,
            cost_complete=False,
            tasks=(
                _controlled_task_report(
                    task_id,
                    status="unresolved",
                    cost_complete=False,
                ),
            ),
        )

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "backfill_controlled_taxonomy", backfill)
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "controlled.jsonl"),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )
    journal = ControlledTaxonomyJournal(
        args.report_json,
        {"mode": "apply", "starting_usage": Decimal("1")},
    )

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("3.99"),
            usage=Decimal("1.01"),
            limit_reset=None,
        )

    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    report, exit_status, latest = await cli._taxonomy_batch(
        args,
        settings=ApiSettings(),
        core=type("Core", (), {"bundle_root": tmp_path / "bundles"})(),
        client=object(),
        secret="test-key",
        metadata=OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("4"),
            usage=Decimal("1"),
            limit_reset=None,
        ),
        journal=journal,
        storage=object(),
        limit=1,
        max_cost_usd=Decimal("5"),
    )

    assert report is not None
    assert exit_status == 7
    assert latest.usage == Decimal("1.01")
    assert journal.open_batch is None
    assert journal.records[-2]["type"] == "batch_classified"
    assert journal.records[-1]["type"] == "batch_completed"
    assert journal.records[-1]["cost_usd"] == "0.01"


async def test_incomplete_accounting_blocks_resume_before_model_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

    class Session:
        pass

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    metadata = OpenRouterKeyMetadata(
        label="taxonomy-test",
        limit=Decimal("5"),
        limit_remaining=Decimal("3.99"),
        usage=Decimal("1.01"),
        limit_reset=None,
    )

    async def fetch_metadata(client, *, api_key):
        del client, api_key
        return metadata

    async def unresolved_reconciliation(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    def forbidden(*args: object, **kwargs: object) -> object:
        del args, kwargs
        pytest.fail("accounting-blocked resume opened model dependencies")

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    report_path = tmp_path / "blocked.jsonl"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report_path),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )
    commit_sha = "d" * 40
    journal = ControlledTaxonomyJournal(
        report_path,
        cli._taxonomy_identity(args, metadata=metadata, commit_sha=commit_sha),
    )
    journal.append(
        {
            "type": "batch_started",
            "batch": 1,
            "task_ids": [str(uuid4())],
            "provider_usage": Decimal("1"),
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

    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", fetch_metadata)
    monkeypatch.setattr(cli, "_reconcile_taxonomy_batch", unresolved_reconciliation)
    monkeypatch.setattr(cli, "build_object_storage", forbidden)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: commit_sha)

    assert await cli._run_controlled_taxonomy_backfill(args) == 7


async def test_controlled_taxonomy_apply_commits_three_distinct_batches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    planned_task_ids = tuple(uuid4() for _ in range(75))
    assignment_checks = 0

    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class Session:
        async def scalar(self, statement):
            del statement
            return True

        async def execute(self, statement):
            del statement
            return _EmptyRows()

        async def scalars(self, statement):
            nonlocal assignment_checks
            del statement
            assignment_checks += 1
            if assignment_checks == 1:
                return [planned_task_ids[0]]
            return []

        async def rollback(self):
            return None

    scopes = 0
    lock_held = False

    @asynccontextmanager
    async def rollout_lock(settings):
        nonlocal lock_held
        del settings
        lock_held = True
        try:
            yield True
        finally:
            lock_held = False

    @asynccontextmanager
    async def scope(settings):
        nonlocal scopes
        del settings
        scopes += 1
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("1.5"),
            limit_remaining=Decimal("0.5"),
            usage=Decimal("1"),
            limit_reset=None,
        )

    batches = 0
    candidate_limits: list[int | None] = []
    batch_sizes: list[int] = []

    async def candidates(session, **kwargs):
        del session
        candidate_limits.append(kwargs["limit"])
        return planned_task_ids

    async def backfill(session, **kwargs):
        nonlocal batches
        del session
        batches += 1
        task_ids = kwargs["candidate_task_ids"]
        batch_sizes.append(len(task_ids))
        await kwargs["before_model_calls"](tuple(str(value) for value in task_ids))
        return ControlledBackfillReport(
            apply=True,
            selected=kwargs["limit"],
            classified=kwargs["limit"],
            fallback=0,
            reused=0,
            unresolved=0,
            remaining=max(0, 75 - batches * kwargs["limit"]),
            cost_usd=Decimal("0.01"),
            tasks=tuple(_controlled_task_report(task_id) for task_id in task_ids),
        )

    async def status(session):
        del session
        assert lock_held is True
        return ControlledTaxonomyStatus(
            current_total=75,
            current_assigned=75,
            current_pending=0,
            reachable_total=75,
            reachable_assigned=75,
            reachable_pending=0,
            accepted_runs=75,
            unresolved_runs=0,
            latest_unresolved=0,
            reused_runs=0,
            fallback_runs=0,
            recorded_cost_usd=Decimal("0.03"),
        )

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", lambda configured: object())
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(cli, "backfill_controlled_taxonomy", backfill)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "c" * 40)
    monkeypatch.setattr(cli, "_taxonomy_rollout_lock", rollout_lock)
    report_path = tmp_path / "controlled.jsonl"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report_path),
            "--limit",
            "75",
            "--batch-size",
            "25",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 0
    records = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert [
        record["batch"] for record in records if record["type"] == "batch_completed"
    ] == [1, 2, 3]
    assert batches == 3
    assert batch_sizes == [24, 25, 25]
    assert scopes == 10
    assert candidate_limits == [None]
    assert (
        sum(
            record.get("committed", 0)
            for record in records
            if record["type"] == "batch_completed"
        )
        + sum(
            len(record["task_ids"])
            for record in records
            if record["type"] == "worklist_skipped"
        )
        == 75
    )


async def test_controlled_taxonomy_lock_uses_pinned_connection_without_open_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class Connection:
        async def __aenter__(self):
            events.append("connect")
            return self

        async def __aexit__(self, *args):
            del args
            events.append("close")

        async def scalar(self, statement):
            text = str(statement)
            events.append("unlock" if "pg_advisory_unlock" in text else "lock")
            return True

        async def commit(self):
            events.append("commit")

        async def rollback(self):
            events.append("rollback")

    class Engine:
        def connect(self):
            return Connection()

    monkeypatch.setattr(cli, "get_engine", lambda settings: Engine())

    async with REAL_TAXONOMY_ROLLOUT_LOCK(object()) as locked:
        assert bool(locked) is True
        events.append("work")

    assert events == [
        "connect",
        "lock",
        "commit",
        "work",
        "rollback",
        "unlock",
        "commit",
        "close",
    ]


async def test_controlled_taxonomy_lock_loss_cancels_inflight_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Connection:
        async def scalar(self, statement):
            del statement
            raise TimeoutError("database connection lost")

    monkeypatch.setattr(cli, "_TAXONOMY_LOCK_HEARTBEAT_SECONDS", 0)
    lease = cli._TaxonomyRolloutLease(Connection())
    cancelled = False

    async def work() -> None:
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        finally:
            cancelled = True

    with pytest.raises(
        cli.ControlledTaxonomyAccountingBlocked,
        match="advisory lock connection was lost",
    ):
        await lease.run(work())

    assert cancelled is True
    assert await lease.close() is False


@pytest.mark.parametrize("apply", [False, True])
async def test_controlled_taxonomy_locked_operation_performs_no_model_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    apply: bool,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class Session:
        pass

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("4"),
            usage=Decimal("1"),
            limit_reset=None,
        )

    async def forbidden(*args, **kwargs):
        del args, kwargs
        pytest.fail("locked rollout reached model-backed batch work")

    @asynccontextmanager
    async def unavailable(settings):
        del settings
        yield False

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", lambda configured: object())
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "_taxonomy_rollout_lock", unavailable)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "_taxonomy_batch", forbidden)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "d" * 40)
    arguments = [
        "controlled-taxonomy-backfill",
        "--report-json",
        str(tmp_path / "controlled.jsonl"),
        "--limit",
        "1",
        "--max-cost-usd",
        "1",
    ]
    if apply:
        arguments.append("--apply")
    args = cli.build_parser().parse_args(arguments)

    assert await cli._run_controlled_taxonomy_backfill(args) == 6


async def test_controlled_taxonomy_non_admin_opens_no_storage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield object()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": False})()

    def forbidden(*args, **kwargs):
        del args, kwargs
        pytest.fail("non-admin rollout opened an external dependency")

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", forbidden)
    monkeypatch.setattr(cli.httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "e" * 40)
    report_path = tmp_path / "controlled.jsonl"
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(report_path),
            "--limit",
            "1",
            "--max-cost-usd",
            "1",
            "--apply",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 2
    assert not report_path.exists()


@pytest.mark.parametrize(
    ("complete", "latest_unresolved", "expected"),
    [(True, 0, 0), (False, 0, 3), (False, 1, 4)],
)
async def test_controlled_taxonomy_status_require_complete_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    complete: bool,
    latest_unresolved: int,
    expected: int,
) -> None:
    @asynccontextmanager
    async def scope(settings):
        del settings
        yield object()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def status(session):
        del session
        pending = 0 if complete else 1
        return ControlledTaxonomyStatus(
            current_total=1,
            current_assigned=1 - pending,
            current_pending=pending,
            reachable_total=1,
            reachable_assigned=1 - pending,
            reachable_pending=pending,
            accepted_runs=1 - latest_unresolved,
            unresolved_runs=latest_unresolved,
            latest_unresolved=latest_unresolved,
            reused_runs=0,
            fallback_runs=0,
            recorded_cost_usd=Decimal("0.01"),
        )

    monkeypatch.setattr(cli, "get_api_settings", lambda: object())
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    args = cli.build_parser().parse_args(
        ["controlled-taxonomy-status", "--require-complete"]
    )

    assert await cli._run_controlled_taxonomy_status(args) == expected
    document = json.loads(capsys.readouterr().out)
    assert document["complete"] is complete
    assert document["latest_unresolved"] == latest_unresolved


@pytest.mark.parametrize(
    ("batch_cost", "expected"),
    [(Decimal("0"), 3), (Decimal("1"), 5)],
)
async def test_controlled_taxonomy_backfill_incomplete_and_budget_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    batch_cost: Decimal,
    expected: int,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class Session:
        async def scalar(self, statement):
            del statement
            return True

        async def scalars(self, statement):
            del statement
            return []

        async def rollback(self):
            return None

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def metadata(client, *, api_key):
        del client, api_key
        return OpenRouterKeyMetadata(
            label="taxonomy-test",
            limit=Decimal("5"),
            limit_remaining=Decimal("4"),
            usage=Decimal("1"),
            limit_reset=None,
        )

    planned_task_ids = (uuid4(), uuid4())

    async def candidates(session, **kwargs):
        del session, kwargs
        return planned_task_ids

    async def batch(*args, **kwargs):
        del args
        journal = kwargs["journal"]
        task_id = str(kwargs["candidate_task_ids"][0])
        journal.append(
            {
                "type": "batch_started",
                "batch": journal.next_batch,
                "task_ids": [task_id],
                "provider_usage": Decimal("1"),
                "provider_limit_reset": None,
            }
        )
        journal.append(
            {
                "type": "batch_classified",
                "batch": journal.open_batch["batch"],
                "selected": 1,
                "committed": 1,
                "cost_usd": batch_cost,
                "report": {"tasks": [{"task_id": task_id, "status": "accepted"}]},
            }
        )
        journal.append(
            {
                "type": "batch_completed",
                "batch": journal.open_batch["batch"],
                "selected": 1,
                "committed": 1,
                "cost_usd": batch_cost,
                "provider_usage": Decimal("1") + batch_cost,
                "cost_complete": True,
            }
        )
        return (
            ControlledBackfillReport(
                apply=False,
                selected=1,
                classified=1,
                fallback=0,
                reused=0,
                unresolved=0,
                remaining=1,
                cost_usd=batch_cost,
            ),
            None,
            kwargs["metadata"],
        )

    async def status(session):
        del session
        return ControlledTaxonomyStatus(
            current_total=2,
            current_assigned=1,
            current_pending=1,
            reachable_total=2,
            reachable_assigned=1,
            reachable_pending=1,
            accepted_runs=1,
            unresolved_runs=0,
            latest_unresolved=0,
            reused_runs=0,
            fallback_runs=0,
            recorded_cost_usd=batch_cost,
        )

    settings = type(
        "Settings",
        (),
        {
            "taxonomy_openrouter_api_key": Secret(),
            "taxonomy_fallback_transport": "openrouter",
        },
    )()
    core = type("Core", (), {"bundle_root": tmp_path / "bundles"})()
    monkeypatch.setattr(cli, "get_api_settings", lambda: settings)
    monkeypatch.setattr(cli, "get_settings", lambda: core)
    monkeypatch.setattr(cli, "build_object_storage", lambda configured: object())
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "controlled_taxonomy_candidate_task_ids", candidates)
    monkeypatch.setattr(cli, "_taxonomy_batch", batch)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "f" * 40)
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / f"exit-{expected}.jsonl"),
            "--limit",
            "2",
            "--max-cost-usd",
            "1",
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == expected


async def test_correction_budget_exit_requires_every_requested_task(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Secret:
        def get_secret_value(self) -> str:
            return "test-key"

    class Client:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

    class Session:
        async def execute(self, statement):
            del statement
            return _EmptyRows()

    @asynccontextmanager
    async def scope(settings):
        del settings
        yield Session()

    async def ensure_user(session, user_id):
        del session, user_id
        return type("User", (), {"is_admin": True})()

    metadata_value = OpenRouterKeyMetadata(
        label="taxonomy-test",
        limit=Decimal("5"),
        limit_remaining=Decimal("4"),
        usage=Decimal("1"),
        limit_reset=None,
    )

    async def metadata(client, *, api_key):
        del client, api_key
        return metadata_value

    async def batch(*args, **kwargs):
        operation_args = args[0]
        journal = kwargs["journal"]
        task_id = operation_args.task_id[0]
        batch_number = journal.next_batch
        journal.append(
            {
                "type": "batch_started",
                "batch": batch_number,
                "task_ids": [str(task_id)],
                "provider_usage": Decimal("1"),
                "provider_limit_reset": None,
            }
        )
        journal.append(
            {
                "type": "batch_classified",
                "batch": batch_number,
                "selected": 1,
                "committed": 1,
                "cost_usd": Decimal("1"),
                "report": {"tasks": [{"task_id": str(task_id), "status": "accepted"}]},
            }
        )
        journal.append(
            {
                "type": "batch_completed",
                "batch": batch_number,
                "selected": 1,
                "committed": 1,
                "cost_usd": Decimal("1"),
                "provider_usage": Decimal("2"),
                "cost_complete": True,
            }
        )
        return (
            ControlledBackfillReport(
                apply=True,
                selected=1,
                classified=1,
                fallback=0,
                reused=0,
                unresolved=0,
                remaining=0,
                cost_usd=Decimal("1"),
            ),
            None,
            metadata_value,
        )

    async def status(session):
        del session
        return ControlledTaxonomyStatus(
            current_total=2,
            current_assigned=2,
            current_pending=0,
            reachable_total=2,
            reachable_assigned=2,
            reachable_pending=0,
            accepted_runs=2,
            unresolved_runs=0,
            latest_unresolved=0,
            reused_runs=0,
            fallback_runs=0,
            recorded_cost_usd=Decimal("1"),
        )

    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: type(
            "Settings",
            (),
            {
                "taxonomy_openrouter_api_key": Secret(),
                "taxonomy_fallback_transport": "openrouter",
            },
        )(),
    )
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: type("Core", (), {"bundle_root": tmp_path / "bundles"})(),
    )
    monkeypatch.setattr(cli.httpx, "AsyncClient", Client)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "fetch_openrouter_key_metadata", metadata)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "_taxonomy_batch", batch)
    monkeypatch.setattr(cli, "controlled_taxonomy_status", status)
    monkeypatch.setattr(cli, "_taxonomy_commit_sha", lambda value: "d" * 40)
    task_ids = (uuid4(), uuid4())
    args = cli.build_parser().parse_args(
        [
            "controlled-taxonomy-backfill",
            "--report-json",
            str(tmp_path / "correction.jsonl"),
            "--limit",
            "2",
            "--max-cost-usd",
            "1",
            "--apply",
            "--task-id",
            str(task_ids[0]),
            "--task-id",
            str(task_ids[1]),
        ]
    )

    assert await cli._run_controlled_taxonomy_backfill(args) == 5


async def test_taxonomy_backfill_cli_refuses_non_admin_before_opening_catalog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        pytest.fail("unauthorized taxonomy audit opened state")

    monkeypatch.setattr(cli, "session_scope", forbidden)
    monkeypatch.setattr(cli, "backfill_task_taxonomy", forbidden)
    args = cli.build_parser().parse_args(
        [
            "dataset-taxonomy-backfill",
            "--catalog",
            str(tmp_path),
            "--report-json",
            str(tmp_path / "report.json"),
            "--as-user",
            "dev-contributor",
        ]
    )

    assert await cli._run_dataset_taxonomy_backfill(args) == 2


async def test_fork_taxonomy_backfill_cli_refuses_non_admin_before_opening_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-admin operator exits 2 with no session opened."""

    def forbidden(*args: object, **kwargs: object) -> object:
        """Fail the test if the command reaches the database."""
        pytest.fail("unauthorized fork backfill opened state")

    monkeypatch.setattr(cli, "session_scope", forbidden)
    args = cli.build_parser().parse_args(
        ["fork-taxonomy-backfill", "--as-user", "dev-contributor"]
    )

    assert await cli._run_fork_taxonomy_backfill(args) == 2


async def test_fork_taxonomy_backfill_cli_refuses_a_stored_non_admin_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator check passes here, so only the stored row can refuse the run."""

    @asynccontextmanager
    async def scope():
        """Stand in for the session scope."""
        yield object()

    async def ensure_user(session, user_id):
        """Report a stored row that is not an admin."""
        del session, user_id
        return type("User", (), {"is_admin": False})()

    async def backfill(session, *, apply):
        """Fail the test if the command gets past the admin check."""
        pytest.fail("a non-admin row reached the backfill")

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "backfill_fork_taxonomy", backfill)
    args = cli.build_parser().parse_args(["fork-taxonomy-backfill"])

    assert await cli._run_fork_taxonomy_backfill(args) == 2


async def test_the_fork_taxonomy_backfill_command_reaches_its_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_main` routes the documented command, flags included, to the handler."""
    seen = []

    async def handler(args):
        """Record the parsed arguments."""
        seen.append(args)
        return 7

    monkeypatch.setattr(cli, "_run_fork_taxonomy_backfill", handler)

    assert await cli._main(["fork-taxonomy-backfill", "--apply"]) == 7
    assert [args.apply for args in seen] == [True]


@pytest.mark.parametrize(("flags", "applied"), [([], False), (["--apply"], True)])
async def test_fork_taxonomy_backfill_cli_writes_only_with_apply(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    applied: bool,
) -> None:
    """`--apply` alone turns writing on, and every skipped fork is printed by id."""
    skipped = uuid4()

    @asynccontextmanager
    async def scope():
        """Stand in for the session scope; the backfill itself is faked below."""
        yield object()

    async def ensure_user(session, user_id):
        """Report an admin operator."""
        del session, user_id
        return type("User", (), {"is_admin": True})()

    async def backfill(session, *, apply):
        """Echo the `apply` the command passed, with one fork skipped."""
        del session
        return ForkTaxonomyBackfillReport(apply, 2, (skipped,))

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "backfill_fork_taxonomy", backfill)
    args = cli.build_parser().parse_args(["fork-taxonomy-backfill", *flags])

    assert await cli._run_fork_taxonomy_backfill(args) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"applied={applied}",
        "selected=2",
        "skipped=1",
        f"skipped_task_id={skipped}",
    ]


def admin_report(status: str = "accepted") -> Any:
    module = harbor_dataset_module()
    return module.ImportReport(
        status=status,
        manifest_digest=MANIFEST_DIGEST,
        format_version="harbor-dataset-manifest.v1",
        dataset_identity=("apex-agents", "0.2.0", "git_commit", "0" * 40),
        task_total=1,
        app_total=0,
        diagnostics=(
            module.ImportDiagnostic(
                code="legacy_dataset_conflict",
                record_kind="dataset",
                record_identity="apex-agents",
                detail="a legacy row already holds this identity",
            ),
        ),
    )


def recording_session_scope(reached: dict[str, Any]) -> Callable[[], Any]:
    """`session_scope`'s shape, handing out a marker the caller can identify.

    Module level and parameterised on `reached` rather than nested inside the
    write-path stub, because the read path needs the same thing: a scope that
    yields something without opening a connection. A second stub would be a
    second answer to "what does the CLI get from `session_scope`", and the two
    could drift apart without either test noticing.
    """

    @asynccontextmanager
    async def scope() -> AsyncIterator[object]:
        session = object()
        reached["session"] = session
        yield session

    return scope


def _attempt_record(status: str, **update: Any) -> ImportAttemptRecord:
    """One projection shaped exactly like the row the publisher writes.

    The real record type rather than a stand-in, so a field the printer reads
    by name is one the reader genuinely produces -- a duck-typed stub would
    keep printing after a rename that broke the CLI.
    """
    fields: dict[str, Any] = {
        "attempt_id": uuid4(),
        "manifest_digest": MANIFEST_DIGEST,
        "status": status,
        "format_version": "ge.harbor-dataset-manifest/v1",
        "dataset_identity": ("apex-agents", "0.2.0", "git_commit", "0" * 40),
        "dataset_id": uuid4(),
        "task_total": 1,
        "app_total": 2,
        "private_app_total": 0,
        "diagnostics": (),
        "created_by": "dev-admin",
        "created_at": datetime(2026, 8, 25, 9, 41, 37, tzinfo=UTC),
    }
    fields.update(update)
    return ImportAttemptRecord(**fields)


def _returning(
    attempts: Sequence[ImportAttemptRecord],
) -> Callable[[object, str], Coroutine[Any, Any, tuple[ImportAttemptRecord, ...]]]:
    """A `read_import_attempts` stand-in with one fixed answer."""

    async def read(
        session: object, manifest_digest: str
    ) -> tuple[ImportAttemptRecord, ...]:
        return tuple(attempts)

    return read


def stub_canonical_write(
    monkeypatch: pytest.MonkeyPatch,
    reached: dict[str, Any],
    *,
    status: str = "accepted",
    reaches_publisher: bool = True,
) -> None:
    """Replace only what a canonical write reaches past the storage factory.

    `build_object_storage` and `get_settings` are deliberately left alone, so a
    caller can either stub them (to assert the CLI passes what the factory
    returned) or leave them real (to assert the CLI and the API startup path go
    through the same factory).
    """

    async def recording_ensure_user(session: object, user_id: str) -> Principal:
        reached["ensure_user_session"] = session
        reached["ensure_user_id"] = user_id
        return Principal(user_id=user_id, role=Role.ADMIN, display_name=user_id)

    class RecordingPublisher:
        """`PostgresDatasetPublisher`'s two CLI-facing members, and no more.

        `publish_reached` and `record_terminal` are the seam the write path
        uses to make an importer-stage refusal durable, so a stub without them
        would let the CLI pass against a publisher that cannot record one.
        """

        def __init__(
            self,
            *,
            principal: Principal,
            storage: object,
            session_scope: object,
            taxonomy_report: object,
            taxonomy_report_digest: str,
        ) -> None:
            reached["principal"] = principal
            reached["storage"] = storage
            reached["publisher_session_scope"] = session_scope
            reached["taxonomy_report"] = taxonomy_report
            reached["taxonomy_report_digest"] = taxonomy_report_digest
            self.publish_reached = False

        async def record_terminal(self, report: Any, dataset_id: object = None) -> Any:
            reached.setdefault("recorded", []).append(report)
            return report

    class SuccessfulImporter:
        def __init__(self, *args: object, **kwargs: object) -> None:
            reached["importer_args"] = args
            reached["importer_kwargs"] = kwargs
            self.publisher = kwargs["publisher"]

        async def import_harbor_dataset(
            self,
            manifest_location: object,
            expected_digest: str,
            *,
            dry_run: bool = False,
        ) -> Any:
            reached["manifest_location"] = manifest_location
            reached["expected_digest"] = expected_digest
            reached["dry_run"] = dry_run
            if reaches_publisher:
                # What every status here except a pre-publication refusal
                # means: the report came back *through* the publisher, which
                # has already written its own row for it.
                self.publisher.publish_reached = True
            return admin_report(status)

    monkeypatch.setattr(cli, "session_scope", recording_session_scope(reached))
    monkeypatch.setattr(cli, "_ensure_user", recording_ensure_user)
    monkeypatch.setattr(cli, "PostgresDatasetPublisher", RecordingPublisher)
    monkeypatch.setattr(cli, "HarborDatasetImporter", SuccessfulImporter)
    monkeypatch.setattr(cli, "ingest_dataset", forbidden_legacy_call)


def forbidden_legacy_call(*args: object, **kwargs: object) -> Any:
    raise AssertionError("canonical write reached the legacy ingest path")


def must_not_read(*args: object, **kwargs: object) -> Any:
    raise AssertionError("unauthorized attempt read reached the database")


def canonical_write_args(user_id: str = "dev-admin") -> Any:
    return cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            MANIFEST_DIGEST,
            "--taxonomy-report",
            str(TAXONOMY_REPORT),
            "--as-user",
            user_id,
        ]
    )


async def test_canonical_write_cli_uses_configured_storage_session_and_admin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Write mode builds storage from settings and publishes through Postgres.

    The publisher is handed the module's own `session_scope` rather than the
    session the admin lookup used, because it owns its transaction boundaries:
    its advisory locks are `pg_advisory_xact_lock`, which only mean anything if
    the publisher decides where the transaction ends.
    """
    reached: dict[str, Any] = {}
    storage = object()
    settings = object()

    monkeypatch.setattr(cli, "build_object_storage", lambda value: storage)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    stub_canonical_write(monkeypatch, reached)

    result = await cli._run_dataset(canonical_write_args())

    assert result == 0
    assert reached["storage"] is storage
    assert reached["principal"].role is Role.ADMIN
    assert reached["principal"].user_id == "dev-admin"
    assert reached["ensure_user_session"] is reached["session"]
    assert reached["publisher_session_scope"] is cli.session_scope
    assert reached["importer_kwargs"]["publisher"] is not None
    assert type(reached["importer_kwargs"]["publisher"]).__name__ == (
        "RecordingPublisher"
    )
    assert type(reached["importer_kwargs"]["reader"]).__name__ == "LocalManifestReader"
    assert reached["dry_run"] is False
    assert reached["expected_digest"] == MANIFEST_DIGEST
    out = capsys.readouterr().out.splitlines()
    assert out == [
        f"accepted {MANIFEST_DIGEST} apps=0 private=0",
        "legacy_dataset_conflict apex-agents",
    ]


async def test_canonical_write_rejects_malformed_taxonomy_before_storage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = json.loads(TAXONOMY_REPORT.read_text())
    report["unexpected"] = True
    report_path = tmp_path / "taxonomy.json"
    report_path.write_text(
        json.dumps(report, separators=(",", ":"), sort_keys=True) + "\n"
    )
    args = canonical_write_args()
    args.taxonomy_report = report_path

    def forbidden_storage(_settings: object) -> object:
        raise AssertionError("malformed taxonomy reached storage construction")

    monkeypatch.setattr(cli, "build_object_storage", forbidden_storage)

    assert await cli._run_dataset(args) == 2
    assert "taxonomy report is invalid or noncanonical" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("accepted", 0),
        ("duplicate", 0),
        ("dry_run_valid", 0),
        ("refused", 2),
        ("unsupported", 2),
    ],
)
async def test_canonical_write_exit_code_follows_report_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    expected: int,
) -> None:
    """Every terminal status maps to one exit code, and none suggests an override.

    `--allow-digest-drift` is a legacy-path control. A canonical refusal that
    recommended it would be telling an operator to route a manifest that failed
    verification through the path with no manifest at all.
    """
    reached: dict[str, Any] = {}
    monkeypatch.setattr(cli, "build_object_storage", lambda value: object())
    monkeypatch.setattr(cli, "get_settings", lambda: object())
    stub_canonical_write(monkeypatch, reached, status=status)

    result = await cli._run_dataset(canonical_write_args())

    assert result == expected
    assert "digest-drift" not in capsys.readouterr().out


async def test_canonical_write_records_a_refusal_the_publisher_never_saw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal report that never reached `publish` still gets a receipt.

    M1 decides `manifest_digest_mismatch`, `unsupported_manifest_version`, and
    `manifest_schema_invalid` before a publisher exists, and holds no session
    to record them with -- it is the same code the dry run runs. The write
    path owns the session scope, so it records them, and this is the only
    place that distinction is visible: the report looks identical either way.
    """
    reached: dict[str, Any] = {}
    monkeypatch.setattr(cli, "build_object_storage", lambda value: object())
    monkeypatch.setattr(cli, "get_settings", lambda: object())
    stub_canonical_write(
        monkeypatch, reached, status="refused", reaches_publisher=False
    )

    result = await cli._run_dataset(canonical_write_args())

    assert result == 2
    assert [item.status for item in reached["recorded"]] == ["refused"]
    assert reached["recorded"][0].manifest_digest == MANIFEST_DIGEST


async def test_canonical_write_leaves_a_published_report_to_the_publisher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One report, one row. The CLI does not file a second copy.

    Every report `publish` returns is already durable before it returns, so a
    write path that recorded unconditionally would double every accepted
    import and every publication refusal -- and "how did this import end"
    would stop having one answer.
    """
    reached: dict[str, Any] = {}
    monkeypatch.setattr(cli, "build_object_storage", lambda value: object())
    monkeypatch.setattr(cli, "get_settings", lambda: object())
    stub_canonical_write(monkeypatch, reached, status="refused")

    result = await cli._run_dataset(canonical_write_args())

    assert result == 2
    assert "recorded" not in reached


async def test_canonical_dry_run_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verification leaves no trace, including of its own refusals.

    `--dry-run` never constructs a Postgres publisher at all, so there is
    nothing to record through -- which is the property, not an accident of
    ordering: a dry run that filed a receipt would be writing to the database
    it promises not to touch.
    """
    module = harbor_dataset_module()
    monkeypatch.setattr(
        cli,
        "RejectingDatasetPublisher",
        module.RejectingDatasetPublisher,
        raising=False,
    )
    for attribute in ("build_object_storage", "get_settings", "session_scope"):
        monkeypatch.setattr(cli, attribute, forbidden_legacy_call)
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            f"sha256:{'0' * 64}",
            "--dry-run",
            "--as-user",
            "dev-admin",
        ]
    )

    assert await cli._run_dataset(args) == 2


async def test_canonical_write_refuses_non_admin_before_storage_or_session(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Authorization is answered before a connection or a bucket is opened."""

    def must_not_construct(*args: object, **kwargs: object) -> Any:
        pytest.fail("unauthorized canonical write constructed a platform dependency")

    for attribute in (
        "build_object_storage",
        "get_settings",
        "session_scope",
        "_ensure_user",
        "HarborDatasetImporter",
        "ingest_dataset",
    ):
        monkeypatch.setattr(cli, attribute, must_not_construct)

    result = await cli._run_dataset(canonical_write_args("dev-contributor"))

    assert result == 2
    assert "admin" in capsys.readouterr().err.lower()


async def test_dataset_attempts_prints_every_recorded_outcome(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = [
        _attempt_record("accepted", private_app_total=1),
        _attempt_record("duplicate", private_app_total=1),
    ]
    monkeypatch.setattr(cli, "session_scope", recording_session_scope({}))
    monkeypatch.setattr(cli, "read_import_attempts", _returning(recorded))
    args = cli.build_parser().parse_args(["dataset-attempts", MANIFEST_DIGEST])

    result = await cli._run_dataset_attempts(args)

    printed = capsys.readouterr().out.splitlines()
    assert result == 0
    assert len(printed) == 2
    assert printed[0].split()[1:5] == ["accepted", "1", "2", "1"]
    assert printed[1].split()[1] == "duplicate"


async def test_dataset_attempts_reports_an_unknown_digest(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "session_scope", recording_session_scope({}))
    monkeypatch.setattr(cli, "read_import_attempts", _returning([]))
    args = cli.build_parser().parse_args(["dataset-attempts", MANIFEST_DIGEST])

    result = await cli._run_dataset_attempts(args)

    assert result == 1
    assert capsys.readouterr().err.strip() == (
        f"no import attempts recorded for {MANIFEST_DIGEST}"
    )


async def test_dataset_attempts_refuses_a_non_admin_before_the_session(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read path is gated like the write path, and gated as early.

    `dataset` refuses a non-admin before it constructs a pool or a bucket;
    this refuses one before it opens a session, so an unauthorized read
    reaches no row rather than reading rows and discarding them. Both stubs
    fail loudly rather than returning empty, because "returned 2" is also what
    a version that queried first and then refused would print.
    """
    for attribute in ("session_scope", "read_import_attempts"):
        monkeypatch.setattr(cli, attribute, must_not_read)
    args = cli.build_parser().parse_args(
        ["dataset-attempts", MANIFEST_DIGEST, "--as-user", "dev-contributor"]
    )

    result = await cli._run_dataset_attempts(args)

    assert result == 2
    assert "admin" in capsys.readouterr().err.lower()


async def test_dataset_attempts_takes_no_path_and_no_ingest_flags() -> None:
    """The read path shares no argument surface with the write path.

    `dataset` inherits the common ingest parser -- `--limit`,
    `--commit-every`, `--dry-run` -- and none of them mean anything to a
    query. Accepting them would advertise options that silently do nothing.
    """
    parser = cli.build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["dataset-attempts", MANIFEST_DIGEST, "--dry-run"])


async def test_an_import_account_has_no_name_built_from_its_account_id(session) -> None:
    """A new or unnamed import account reads as unnamed; a saved name is kept."""
    import sqlalchemy as sa

    from ge_api.db.tables.identity import User

    created = await cli._ensure_user(session, "harbor-importer")
    stored = await session.scalar(
        sa.select(User.display_name).where(User.user_id == "harbor-importer")
    )
    assert stored is None
    assert created.display_name is None

    session.add(User(user_id="named-importer", role=Role.ADMIN, display_name="Ada"))
    await session.flush()
    existing = await cli._ensure_user(session, "named-importer")
    assert existing.display_name == "Ada"

    session.add(User(user_id="unnamed-importer", role=Role.ADMIN))
    await session.flush()
    unnamed = await cli._ensure_user(session, "unnamed-importer")
    assert unnamed.display_name is None
