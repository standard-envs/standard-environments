"""Historical cost recovery only uses explicit retained ATIF measurements."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from ge_api.cli import build_parser
from ge_api.db.tables import CostAttribution, Trial
from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

COSTED_ID = UUID("11111111-2222-4333-8444-555555555555")
NO_COST_ID = UUID("66666666-7777-4888-8999-000000000000")
PRESERVED_TOKENS_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


async def test_cache_write_backfill_command_forwards_its_options(
    monkeypatch, capsys
) -> None:
    """The CLI passes its flags through and prints the report fields."""
    from contextlib import asynccontextmanager

    from ge_api.cli import _main
    from ge_api.services.cost_metrics_backfill import CacheWriteBackfillReport

    seen: dict[str, object] = {}

    @asynccontextmanager
    async def scope():
        """Yield a stand-in session so the command does not open a database."""
        yield object()

    async def fake_backfill(session, *, batch_size, sleep_seconds, dry_run):
        """Record the options the command forwarded."""
        seen["session"] = session
        seen["batch_size"] = batch_size
        seen["sleep_seconds"] = sleep_seconds
        seen["dry_run"] = dry_run
        return CacheWriteBackfillReport(
            scanned=3, would_update=2, updated=0, left_unknown=1
        )

    monkeypatch.setattr("ge_api.cli.session_scope", scope)
    monkeypatch.setattr("ge_api.cli.backfill_cache_write_tokens", fake_backfill)

    code = await _main(
        [
            "backfill-cache-write-tokens",
            "--batch-size",
            "10",
            "--sleep-seconds",
            "0",
            "--dry-run",
        ]
    )
    printed = capsys.readouterr().out

    assert code == 0
    assert seen["batch_size"] == 10
    assert seen["sleep_seconds"] == 0.0
    assert seen["dry_run"] is True
    assert "scanned" in printed and "3" in printed
    assert "would update" in printed and "left unknown" in printed


async def test_cache_write_backfill_command_rejects_bad_pacing(
    monkeypatch,
) -> None:
    """A non-positive batch or a negative sleep returns 2 and does not run."""

    async def fail_backfill(*args, **kwargs):
        """Fail the test if a rejected command reaches the service."""
        raise AssertionError("backfill must not run")

    monkeypatch.setattr("ge_api.cli.backfill_cache_write_tokens", fail_backfill)
    from ge_api.cli import _main

    assert await _main(["backfill-cache-write-tokens", "--batch-size", "0"]) == 2
    assert await _main(["backfill-cache-write-tokens", "--sleep-seconds", "-1"]) == 2


def test_operator_must_name_the_agent_and_can_preview() -> None:
    args = build_parser().parse_args(
        ["cost-backfill", "--agent", "antigravity-cli", "--dry-run", "--limit", "2"]
    )
    assert args.agent == "antigravity-cli"
    assert args.dry_run is True
    assert args.limit == 2


def _trajectory(trial_dir: Path, metrics: dict[str, object]) -> None:
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir(parents=True)
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps({"schema_version": "ATIF-v1.7", "final_metrics": metrics}),
        encoding="utf-8",
    )


def _trial(trial_id: UUID, trial_dir: Path) -> Trial:
    return Trial(
        trial_id=trial_id,
        trial_name=trial_dir.name,
        trial_uri=trial_dir.as_uri(),
        task_name="acme/widget",
        agent_name="antigravity-cli",
        cost_usd=0.0,
        cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )


async def test_backfill_is_selective_dry_runnable_and_idempotent(
    session, users, tmp_path
) -> None:
    costed_dir = tmp_path / "costed"
    no_cost_dir = tmp_path / "no-cost"
    _trajectory(
        costed_dir,
        {
            "total_cost_usd": 0.73,
            "total_prompt_tokens": 120,
            "total_cached_tokens": 40,
            "total_completion_tokens": 30,
        },
    )
    _trajectory(no_cost_dir, {"total_prompt_tokens": 999})
    session.add_all([_trial(COSTED_ID, costed_dir), _trial(NO_COST_ID, no_cost_dir)])
    await session.commit()

    preview = await backfill_cost_metrics(
        session, agent_name="antigravity-cli", dry_run=True
    )
    assert preview.would_update == 1
    assert preview.skipped_no_cost == 1
    assert (await session.get(Trial, COSTED_ID)).cost_usd == 0.0

    applied = await backfill_cost_metrics(session, agent_name="antigravity-cli")
    await session.commit()
    assert applied.updated == 1
    assert applied.skipped_no_cost == 1

    costed = await session.get(Trial, COSTED_ID)
    assert costed.cost_usd == 0.73
    assert costed.cost_measurement_source is CostMeasurementSource.ATIF_FINAL_METRICS
    assert (costed.n_input_tokens, costed.n_cache_tokens, costed.n_output_tokens) == (
        120,
        40,
        30,
    )
    attribution = await session.get(CostAttribution, COSTED_ID)
    assert attribution.cost_usd == 0.73
    assert (
        attribution.cost_measurement_source is CostMeasurementSource.ATIF_FINAL_METRICS
    )

    no_cost = await session.get(Trial, NO_COST_ID)
    assert no_cost.cost_usd == 0.0
    assert no_cost.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
    assert no_cost.n_input_tokens is None
    assert await session.get(CostAttribution, NO_COST_ID) is None

    repeated = await backfill_cost_metrics(session, agent_name="antigravity-cli")
    assert repeated.updated == 0
    assert repeated.already_current == 1
    assert repeated.skipped_no_cost == 1


async def test_backfill_preserves_harbor_tokens_missing_from_atif(
    session, users, tmp_path
) -> None:
    trial_dir = tmp_path / "preserved-tokens"
    _trajectory(
        trial_dir,
        {
            "total_cost_usd": 0.42,
            "total_completion_tokens": 9,
        },
    )
    trial = _trial(PRESERVED_TOKENS_ID, trial_dir)
    trial.n_input_tokens = 321
    trial.n_cache_tokens = 44
    session.add(trial)
    await session.commit()

    report = await backfill_cost_metrics(session, agent_name="antigravity-cli")
    await session.commit()

    assert report.updated == 1
    updated = await session.get(Trial, PRESERVED_TOKENS_ID)
    assert (
        updated.n_input_tokens,
        updated.n_cache_tokens,
        updated.n_output_tokens,
    ) == (321, 44, 9)
    attribution = await session.get(CostAttribution, PRESERVED_TOKENS_ID)
    assert (
        attribution.n_input_tokens,
        attribution.n_cache_tokens,
        attribution.n_output_tokens,
    ) == (321, 44, 9)


def _write_summary(key: str, written: int) -> dict[str, object]:
    """One retained trajectory carrying the sealed write total *key* names."""
    return {
        "total_trajectories": 1,
        "trajectories": [
            {"name": "agent", "metrics": {"extra": {key: written}}},
        ],
    }


def _silent_summary() -> dict[str, object]:
    """A retained trajectory that reports tokens but no cache-write total."""
    return {
        "total_trajectories": 1,
        "trajectories": [{"name": "agent", "metrics": {"total_prompt_tokens": 10}}],
    }


def _cost_trial(
    trial_id: UUID,
    tmp_path: Path,
    *,
    summary: dict[str, object] | None,
    n_input: int = 5000,
    n_cache: int = 1000,
) -> Trial:
    """A trial whose retained summary is what ingestion stores, when it has one."""
    trial = _trial(trial_id, tmp_path / trial_id.hex)
    trial.n_input_tokens = n_input
    trial.n_cache_tokens = n_cache
    trial.n_output_tokens = 20
    if summary is not None:
        trial.harbor_payload = {RETAINED_METRICS_KEY: summary}
    return trial


def _attribution(trial: Trial, *, writes: int | None = None) -> CostAttribution:
    """A cost row for *trial*; *writes* is None when the column is still unknown."""
    return CostAttribution(
        trial_id=trial.trial_id,
        n_input_tokens=trial.n_input_tokens,
        n_cache_tokens=trial.n_cache_tokens,
        n_output_tokens=trial.n_output_tokens,
        n_cache_write_tokens=writes,
        credential_source=CredentialSource.UNKNOWN,
    )


SYNC_ID = UUID("12121212-3434-4545-8678-909090909090")
NULL_CODEX_ID = UUID("00000000-0000-4000-8000-000000000001")
NULL_CLAUDE_ID = UUID("00000000-0000-4000-8000-000000000002")
PRESERVED_WRITES_ID = UUID("00000000-0000-4000-8000-000000000003")
SILENT_ID = UUID("00000000-0000-4000-8000-000000000004")
NO_SUMMARY_ID = UUID("00000000-0000-4000-8000-000000000005")
OVER_ID = UUID("00000000-0000-4000-8000-000000000006")


async def test_sync_cost_attribution_copies_cache_write_tokens(
    session, users, tmp_path
) -> None:
    """Sync copies a Codex write total and leaves an unknown total untouched."""
    from ge_api.services.cost_metrics_backfill import sync_cost_attribution

    copied = _cost_trial(
        SYNC_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 400),
    )
    unknown = _cost_trial(
        UUID("13131313-3434-4545-8678-909090909091"),
        tmp_path,
        summary=_silent_summary(),
    )
    session.add_all([copied, unknown, _attribution(unknown, writes=42)])
    await session.commit()

    await sync_cost_attribution(session, copied)
    await session.commit()
    attribution = await session.get(CostAttribution, SYNC_ID)
    assert attribution is not None
    assert attribution.n_cache_write_tokens == 400

    await sync_cost_attribution(session, unknown)
    await session.commit()
    kept = await session.get(CostAttribution, unknown.trial_id)
    assert kept is not None
    assert kept.n_cache_write_tokens == 42


async def test_backfill_cache_write_tokens_fills_only_null_rows(
    session, users, tmp_path
) -> None:
    """Only a null row whose total fits is filled; a stored or bad total stays."""
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    codex = _cost_trial(
        NULL_CODEX_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 800),
        n_input=2000,
        n_cache=500,
    )
    claude = _cost_trial(
        NULL_CLAUDE_ID,
        tmp_path,
        summary=_write_summary("total_cache_creation_input_tokens", 1500),
        n_input=5000,
        n_cache=3000,
    )
    preserved = _cost_trial(
        PRESERVED_WRITES_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 900),
    )
    silent = _cost_trial(SILENT_ID, tmp_path, summary=_silent_summary())
    bare = _cost_trial(NO_SUMMARY_ID, tmp_path, summary=None)
    over = _cost_trial(
        OVER_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 4500),
        n_input=5000,
        n_cache=1000,
    )
    session.add_all(
        [
            codex,
            claude,
            preserved,
            silent,
            bare,
            over,
            _attribution(codex),
            _attribution(claude),
            _attribution(preserved, writes=17),
            _attribution(silent),
            _attribution(bare),
            _attribution(over),
        ]
    )
    await session.commit()

    report = await backfill_cache_write_tokens(session)
    await session.commit()

    assert report.updated == 2
    assert (
        await session.get(CostAttribution, NULL_CODEX_ID)
    ).n_cache_write_tokens == 800
    assert (
        await session.get(CostAttribution, NULL_CLAUDE_ID)
    ).n_cache_write_tokens == 1500
    assert (
        await session.get(CostAttribution, PRESERVED_WRITES_ID)
    ).n_cache_write_tokens == 17
    assert (await session.get(CostAttribution, SILENT_ID)).n_cache_write_tokens is None
    assert (
        await session.get(CostAttribution, NO_SUMMARY_ID)
    ).n_cache_write_tokens is None
    assert (await session.get(CostAttribution, OVER_ID)).n_cache_write_tokens is None


async def test_backfill_cache_write_tokens_accepts_a_count_past_32_bits(
    session, users, tmp_path
) -> None:
    """A retained total above a 32-bit integer still fills the bigint column."""
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    written = 2_147_483_648
    trial_id = UUID("00000000-0000-4000-8000-000000000008")
    trial = _cost_trial(
        trial_id,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", written),
        n_input=written,
        n_cache=0,
    )
    session.add_all([trial, _attribution(trial)])
    await session.commit()

    report = await backfill_cache_write_tokens(session, sleep_seconds=0)
    await session.commit()
    row = await session.get(CostAttribution, trial_id)

    assert report.updated == 1
    assert row is not None
    assert row.n_cache_write_tokens == written


async def test_backfill_fills_an_unrouted_gateway_snapshot(
    session, users, tmp_path
) -> None:
    """A LiteLLM or self-hosted snapshot with no model route gets its write count."""
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    trial = _cost_trial(
        NULL_CODEX_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 800),
        n_input=2000,
        n_cache=500,
    )
    priced = _attribution(trial)
    priced.cost_usd = 1.25
    priced.cost_measurement_source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    session.add_all([trial, priced])
    await session.commit()

    report = await backfill_cache_write_tokens(session, sleep_seconds=0)
    await session.refresh(priced)

    assert report.updated == 1
    assert priced.n_cache_write_tokens == 800
    assert priced.cost_usd == 1.25


async def test_replay_backfill_copies_a_write_total_onto_a_null_ingest_row(
    session, users, tmp_path
) -> None:
    """A later identical replay that first supplies metrics fills a null ingest row."""
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal
    from uuid import uuid4

    from ge_api.db.tables import Job, JobModelRoute, JobSubmission, UserCredential
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens
    from ge_api.services.results import (
        _backfill_replayed_usage,
        _TrialCandidate,
        _TrialEvidence,
    )
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import GatewayKind

    job_id = UUID("00000000-0000-4000-8000-000000000009")
    submission = JobSubmission(
        job_id=job_id, harbor_job_config={}, submitted_by="dev-admin"
    )
    session.add(submission)
    await session.flush()
    observed = datetime.now(UTC)
    credential = UserCredential(
        user_id="dev-admin",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="route",
        secret_ref="file:" + "ab" * 16,
        fingerprint="fp-cache-write-route",
        hint="sk-or",
    )
    session.add(credential)
    await session.flush()
    session.add(
        JobModelRoute(
            route_id=uuid4(),
            job_id=job_id,
            gateway_kind=GatewayKind.DIRECT_OPENROUTER,
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id,
            credential_source=CredentialSource.BYO_API_KEY,
            endpoint="https://openrouter.example/api/v1",
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            catalog_observed_at=observed,
            fresh_until=observed + timedelta(minutes=5),
            total_estimated_usd=Decimal("0.3"),
        )
    )
    job = Job(job_id=job_id, n_total_trials=1, harbor_payload={})
    summary = _write_summary("total_cache_write_input_tokens", 800)
    summary["cost_usd_covered_trajectories"] = 1
    ingest = _cost_trial(
        NULL_CODEX_ID,
        tmp_path,
        summary=None,
        n_input=2000,
        n_cache=500,
    )
    ingest.job_id = job_id
    gateway = _cost_trial(
        NULL_CLAUDE_ID,
        tmp_path,
        summary=None,
        n_input=2000,
        n_cache=500,
    )
    gateway.job_id = job_id
    gateway_cost = _attribution(gateway)
    gateway_cost.cost_usd = 1.25
    gateway_cost.cost_measurement_source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    session.add_all([job, ingest, gateway, _attribution(ingest), gateway_cost])
    await session.commit()
    candidate = _TrialCandidate(
        result={"id": str(NULL_CODEX_ID)},
        evidence=_TrialEvidence(retained_metrics=summary),
    )
    gateway_candidate = _TrialCandidate(
        result={"id": str(NULL_CLAUDE_ID)},
        evidence=_TrialEvidence(retained_metrics=summary),
    )

    await _backfill_replayed_usage(
        session, job, [candidate, gateway_candidate], None, None
    )
    await session.commit()

    filled = await session.get(CostAttribution, NULL_CODEX_ID)
    kept = await session.get(CostAttribution, NULL_CLAUDE_ID)
    assert filled is not None and kept is not None
    assert filled.n_cache_write_tokens == 800
    assert kept.n_cache_write_tokens is None
    assert kept.cost_usd == 1.25
    report = await backfill_cache_write_tokens(session, sleep_seconds=0)
    await session.refresh(kept)
    assert report.updated == 0
    assert kept.n_cache_write_tokens is None
    assert kept.cost_usd == 1.25


async def test_backfill_cache_write_tokens_keeps_a_count_written_after_the_read(
    session, users, tmp_path
) -> None:
    """A count saved after the batch was read is left in place."""
    import sqlalchemy as sa

    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    trial = _cost_trial(
        NULL_CODEX_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 800),
        n_input=2000,
        n_cache=500,
    )
    session.add_all([trial, _attribution(trial)])
    await session.commit()
    original = session.execute
    stolen = False

    async def execute(statement, *args, **kwargs):
        """After the null-row read, save a newer count before the backfill writes."""
        nonlocal stolen
        result = await original(statement, *args, **kwargs)
        text = str(statement)
        if (
            stolen
            or not text.startswith("SELECT")
            or "n_cache_write_tokens" not in text
        ):
            return result
        stolen = True
        await original(
            sa.update(CostAttribution)
            .where(CostAttribution.trial_id == NULL_CODEX_ID)
            .values(n_cache_write_tokens=999)
        )
        return result

    session.execute = execute
    report = await backfill_cache_write_tokens(session, sleep_seconds=0)
    session.expire_all()

    assert stolen
    assert report.updated == 0
    kept = await session.get(CostAttribution, NULL_CODEX_ID)
    assert kept is not None
    assert kept.n_cache_write_tokens == 999


async def test_backfill_cache_write_tokens_dry_run_writes_nothing(
    session, users, tmp_path
) -> None:
    """Dry-run counts the row it would fill and leaves the column null."""
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    defaults = build_parser().parse_args(["backfill-cache-write-tokens"])
    assert defaults.batch_size == 200
    assert defaults.sleep_seconds == 0.5
    assert defaults.dry_run is False
    preview = build_parser().parse_args(
        [
            "backfill-cache-write-tokens",
            "--dry-run",
            "--batch-size",
            "2",
            "--sleep-seconds",
            "0",
        ]
    )
    assert preview.dry_run is True
    assert preview.batch_size == 2
    assert preview.sleep_seconds == 0.0

    trial = _cost_trial(
        NULL_CODEX_ID,
        tmp_path,
        summary=_write_summary("total_cache_write_input_tokens", 800),
        n_input=2000,
        n_cache=500,
    )
    session.add_all([trial, _attribution(trial)])
    await session.commit()

    report = await backfill_cache_write_tokens(session, dry_run=True)
    await session.commit()

    assert report.would_update == 1
    assert report.updated == 0
    assert (
        await session.get(CostAttribution, NULL_CODEX_ID)
    ).n_cache_write_tokens is None


async def test_backfill_cache_write_tokens_second_run_touches_nothing(
    session, users, tmp_path
) -> None:
    """A second run finds no null row left to fill."""
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    trial = _cost_trial(
        NULL_CLAUDE_ID,
        tmp_path,
        summary=_write_summary("total_cache_creation_input_tokens", 1500),
    )
    session.add_all([trial, _attribution(trial)])
    await session.commit()

    first = await backfill_cache_write_tokens(session, batch_size=1, sleep_seconds=0)
    assert first.updated == 1

    second = await backfill_cache_write_tokens(session, batch_size=1, sleep_seconds=0)
    assert second.scanned == 0
    assert second.updated == 0
    assert second.would_update == 0
    assert (
        await session.get(CostAttribution, NULL_CLAUDE_ID)
    ).n_cache_write_tokens == 1500


async def test_backfill_cache_write_tokens_sleeps_between_batches(
    session, users, tmp_path, monkeypatch
) -> None:
    """A full batch is committed, then the command sleeps, before the next page."""
    from ge_api.services.cost_metrics_backfill import backfill_cache_write_tokens

    write_id = UUID("00000000-0000-4000-8000-000000000001")
    slept: list[float] = []
    commits = 0
    original_commit = session.commit

    async def counting_commit() -> None:
        """Count commits so a sleep before the batch commit fails the test."""
        nonlocal commits
        await original_commit()
        commits += 1

    async def fake_sleep(seconds: float) -> None:
        """Record the pace and require the first page's write to be committed."""
        slept.append(seconds)
        if len(slept) > 2:
            raise AssertionError("sleep ran more than twice")
        assert commits >= 1
        session.expire_all()
        stored = await session.get(CostAttribution, write_id)
        assert stored is not None
        assert stored.n_cache_write_tokens == 100

    monkeypatch.setattr(
        "ge_api.services.cost_metrics_backfill.asyncio.sleep", fake_sleep
    )
    first = _cost_trial(
        write_id,
        tmp_path,
        summary=_write_summary("total_cache_creation_input_tokens", 100),
        n_input=5000,
        n_cache=0,
    )
    second = _cost_trial(SILENT_ID, tmp_path, summary=_silent_summary())
    third = _cost_trial(
        UUID("00000000-0000-4000-8000-000000000007"),
        tmp_path,
        summary=_silent_summary(),
    )
    session.add_all(
        [
            first,
            second,
            third,
            _attribution(first),
            _attribution(second),
            _attribution(third),
        ]
    )
    await session.commit()
    commits = 0
    session.commit = counting_commit

    report = await backfill_cache_write_tokens(
        session, batch_size=2, sleep_seconds=0.25
    )

    assert slept == [0.25]
    assert report.updated == 1
    assert report.left_unknown == 2
    assert (await session.get(CostAttribution, write_id)).n_cache_write_tokens == 100
    assert (
        await session.get(CostAttribution, third.trial_id)
    ).n_cache_write_tokens is None
