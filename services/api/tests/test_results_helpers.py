"""results.py's small decisions, mocked: quarantine categories, evidence projection,
the gateway/ATIF merges, identity locks and the one-read helpers. No rows."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from ge_api.services import results
from ge_core.harbor.reward_details import (
    CriterionResult,
    InvalidRewardDetails,
    RewardStatus,
)
from ge_core.harbor.verifier_details import InvalidVerifierDetails
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayUsage

TRIAL = UUID("22222222-3333-4444-8555-666666666666")


def usage(
    requests: int = 1,
    spend: float = 0.0,
    failed: int = 0,
    prompt: int = 0,
    completion: int = 0,
) -> GatewayUsage:
    """A gateway key's log with the counters these decisions read."""
    return GatewayUsage(
        requests=requests,
        prompt_tokens=prompt,
        completion_tokens=completion,
        spend_usd=spend,
        failed_requests=failed,
    )


def session(**overrides: object) -> Any:
    """One fake session: each read the tested helper may make, never a connection."""
    base: dict[str, Any] = {
        "execute": AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: None)),
        "scalar": AsyncMock(return_value=None),
        "scalars": AsyncMock(return_value=[]),
    }
    base.update(overrides)
    return cast(Any, SimpleNamespace(**base))


def criterion(dimension: str = "correctness") -> CriterionResult:
    """One parsed criterion row as the detail parser returns it."""
    return CriterionResult(
        dimension=dimension,
        criterion_id="c1",
        criterion_name="Works",
        score=1.0,
        weight=1.0,
        passed=True,
        raw=None,
        reasoning=None,
        description=None,
        status=RewardStatus.SCORED,
        error=None,
        attempts=1,
        kind=None,
        judge_agent=None,
        judge_model=None,
    )


def test_the_summary_counts_quarantined_trials() -> None:
    """An empty summary has none; each refused trial adds one."""
    empty = results.IngestSummary(
        job_id=uuid4(), n_trials=1, n_rewards=0, n_cost_records=0
    )
    assert empty.n_quarantined == 0
    refused = results.IngestSummary(
        job_id=uuid4(),
        n_trials=2,
        n_rewards=0,
        n_cost_records=0,
        quarantined=(results.QuarantinedTrial(TRIAL, "invalid-trial-structure"),),
    )
    assert refused.n_quarantined == 1


def test_source_agent_carries_the_record_lock_and_batch_flag() -> None:
    """The regrade source check reads exactly these three facts."""
    evidence = results._TrialEvidence(
        agent_record={"id": "a"},
        agent_lock_digest="sha256:" + "a" * 64,
        batch_tree=True,
    )
    source = evidence.source_agent
    assert source.record == {"id": "a"}
    assert source.lock_digest == "sha256:" + "a" * 64
    assert source.batch_tree is True


def test_only_dict_results_are_trials() -> None:
    """A non-object result stays unreadable rather than becoming a trial."""
    evidence = results._TrialEvidence()
    batch = results._TrialReadBatch(
        candidates=[
            results._TrialCandidate({"id": "a"}, evidence),
            results._TrialCandidate(["not", "a", "trial"], evidence),
        ],
        unreadable=1,
    )
    assert batch.trials == [{"id": "a"}]


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("unsupported absent evidence reason", "invalid-evidence-authority"),
        ("unsupported attested evidence reason", "invalid-evidence-authority"),
        ("unsupported invalid evidence reason", "invalid-evidence-authority"),
        ("dimensions collide after credential redaction", "reward-dimension-collision"),
        ("duplicate reward dimension correctness", "reward-dimension-conflict"),
        ("TrialResult has no id", "invalid-trial-identity"),
        ("TrialResult must be an object", "invalid-trial-identity"),
        ("credential material in name", "credential-bearing-identity"),
        ("registered credential reference", "credential-bearing-identity"),
        ("reward dimension is not numeric", "invalid-reward-evidence"),
        ("something else broke", "invalid-trial-structure"),
    ],
)
def test_quarantine_reasons_are_value_free_categories(
    message: str, reason: str
) -> None:
    """Each expected refusal maps to its category; anything else is structural."""
    assert results._quarantine_reason(ValueError(message)) == reason


def test_strip_job_payload_drops_trials_and_one_excessive_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each root field is stripped alone, so only the excessive one is omitted."""

    def strip(fields: dict[str, object]) -> dict[str, object]:
        """Refuse the bad branch, pass everything else through."""
        if "bad" in fields:
            raise ValueError("too deep")
        return fields

    monkeypatch.setattr(results, "strip_reserved_fields", strip)
    payload = results._strip_job_payload(
        {"trial_results": [{"huge": True}], "good": 1, "bad": {"deep": []}}
    )
    assert payload == {"good": 1}


def test_task_dir_takes_a_stored_task_by_the_trials_recorded_name(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded name whose digest the job stores resolves to that stored task."""
    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    (trial_dir / "config.json").write_text(
        json.dumps({"task": {"path": "/tasks/apex-1"}})
    )
    stored = tmp_path / "stored-apex-1"
    monkeypatch.setattr(
        results,
        "task_reference_digest",
        lambda name: "d1" if name == "apex-1" else None,
    )
    assert results._task_dir(trial_dir, {"d1": stored}, None) == stored
    assert results._task_dir(trial_dir, {}, None) is None


def test_task_dir_reads_a_contained_bundle_and_refuses_names_that_escape(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contained bundle resolves; an outside symlink does not."""
    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    root = tmp_path / "bundle"
    (root / "apex-1").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside)
    monkeypatch.setattr(results, "task_reference_digest", lambda name: None)

    def with_name(name: str) -> None:
        """Record one task path in the trial's config."""
        (trial_dir / "config.json").write_text(json.dumps({"task": {"path": name}}))

    with_name("/tasks/apex-1")
    assert results._task_dir(trial_dir, {}, root) == (root / "apex-1").resolve()
    with_name("/tasks/escape")
    assert results._task_dir(trial_dir, {}, root) is None


def test_credential_free_drops_a_value_the_scrubber_would_change() -> None:
    """A clean sidecar value is kept; an altered or missing one is dropped."""

    def scrub(value: str) -> str:
        """Alter any value naming a secret, as the run scrubber would."""
        return "REDACTED" if "secret" in value else value

    assert results._credential_free("public", scrub) == "public"
    assert results._credential_free("my-secret", scrub) is None
    assert results._credential_free(None, scrub) is None


def test_reward_details_are_read_by_a_failing_verifier_and_a_failing_merge(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An invalid verifier file or invalid dimensions is authoritative absence."""
    trial_dir = tmp_path / "trial"
    (trial_dir / "verifier").mkdir(parents=True)
    monkeypatch.setattr(
        results,
        "collect_verifier_details",
        lambda verifier, task_dir, root=None: (_ for _ in ()).throw(
            InvalidVerifierDetails("bad")
        ),
    )
    assert results._collect_reward_details(trial_dir) == {}

    monkeypatch.setattr(
        results,
        "collect_verifier_details",
        lambda verifier, task_dir, root=None: {"x": 1},
    )
    monkeypatch.setattr(
        results,
        "merge_reward_detail_document",
        lambda collected, document, prefix: (_ for _ in ()).throw(
            InvalidRewardDetails("bad")
        ),
    )
    assert results._collect_reward_details(trial_dir) == {}

    monkeypatch.setattr(
        results,
        "merge_reward_detail_document",
        lambda collected, document, prefix: collected.update(document),
    )
    assert results._collect_reward_details(trial_dir) == {"x": 1}
    monkeypatch.setattr(
        results,
        "collect_verifier_details",
        lambda verifier, task_dir, root=None: None,
    )
    assert results._collect_reward_details(trial_dir) is None


@pytest.mark.parametrize(
    ("authority", "reason", "expected"),
    [
        ("host_attested", None, {"_ge_evidence_authority": "host_attested"}),
        ("batch_attested", None, {"_ge_evidence_authority": "batch_attested"}),
        (
            "absent",
            "trial_cancelled",
            {
                "_ge_evidence_authority": "absent",
                "_ge_evidence_reason": "trial_cancelled",
            },
        ),
        (
            "invalid",
            "artifact_hmac_mismatch",
            {
                "_ge_evidence_authority": "invalid",
                "_ge_evidence_reason": "artifact_hmac_mismatch",
            },
        ),
        ("legacy_unverified", None, {"_ge_evidence_authority": "legacy_unverified"}),
    ],
)
def test_evidence_projection_keeps_the_closed_set(
    authority: str, reason: str | None, expected: dict[str, str]
) -> None:
    """Only the allowed authority/reason pairs reach the row."""
    evidence = results._TrialEvidence(
        authority=cast(Any, authority), reason=cast(Any, reason)
    )
    assert results._evidence_projection(evidence) == expected


@pytest.mark.parametrize(
    ("authority", "reason"),
    [
        ("host_attested", "artifact_hmac_mismatch"),
        ("absent", "observation_failed"),
        ("invalid", "not-a-reason"),
        ("invalid", None),
    ],
)
def test_evidence_projection_refuses_a_contradiction(
    authority: str, reason: str | None
) -> None:
    """An attested reason, a non-cancel absence and an unknown invalid reason raise."""
    with pytest.raises(ValueError):
        results._evidence_projection(
            results._TrialEvidence(
                authority=cast(Any, authority), reason=cast(Any, reason)
            )
        )


def test_criterion_row_values_flatten_the_enum_and_fields() -> None:
    """The insert gets the row's fields and the status value, not the enum."""
    values = results.criterion_row_values(TRIAL, criterion())
    assert values["trial_id"] == TRIAL
    assert values["dimension"] == "correctness"
    assert values["status"] == "scored"
    assert type(values["status"]) is str
    assert not isinstance(values["status"], RewardStatus)


def test_identity_lock_key_is_pinned_and_signed() -> None:
    """One pinned regression key, its 64-bit range, and kind/identity sensitivity."""
    key = results._runtime_identity_lock_key("agent", ("codex", "1.2.3"))
    assert key == 2023002165470630219
    assert -(2**63) <= key < 2**63
    assert results._runtime_identity_lock_key("model", ("codex", "1.2.3")) != key
    assert results._runtime_identity_lock_key("agent", ("codex", "1.2.4")) != key


def test_successful_requests_clamp_at_zero() -> None:
    """A refused request reached no model, and more failures than requests is zero."""
    assert results._successful_gateway_requests(None) is None
    assert results._successful_gateway_requests(usage(requests=2, failed=5)) == 0
    assert results._successful_gateway_requests(usage(requests=5, failed=2)) == 3


def test_gateway_cost_is_attributed_only_to_a_one_trial_job_or_a_free_one() -> None:
    """A spent multi-trial job cannot attribute its key's spend to one trial."""
    assert results._gateway_metered_cost(None, 1) == (None, None)
    assert results._gateway_metered_cost(usage(requests=0), 1) == (None, None)
    assert results._gateway_metered_cost(usage(requests=1, spend=1.5), 1) == (
        1.5,
        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
    )
    assert results._gateway_metered_cost(usage(requests=1, spend=0), 3) == (
        0,
        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
    )
    assert results._gateway_metered_cost(usage(requests=1, spend=2), 3) == (None, None)


def test_gateway_counters_fill_only_what_the_harness_left_empty() -> None:
    """Present counters and cost stay; absent ones take the key's log."""
    assert results._merge_gateway_usage(5, 6, 0.1, None, None) == (5, 6, 0.1, None)
    assert results._merge_gateway_usage(
        0, None, None, None, usage(requests=1, prompt=10, completion=20, spend=0.5)
    ) == (
        10,
        20,
        0.5,
        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
    )
    assert results._merge_gateway_usage(
        5, 6, 0.1, None, usage(requests=1, prompt=10, completion=20, spend=0.5)
    ) == (
        5,
        6,
        0.1,
        None,
    )


def test_atif_metrics_fill_missing_totals_and_ignore_estimated_cost() -> None:
    """A sealed ATIF total fills gaps; an estimated cost is not adopted."""
    metrics = {
        "total_cost_usd": 2.5,
        "total_prompt_tokens": 10,
        "total_cached_tokens": 2,
        "total_completion_tokens": 3,
    }
    assert results._merge_atif_metrics(None, None, None, None, metrics) == (
        10,
        2,
        3,
        2.5,
        CostMeasurementSource.ATIF_FINAL_METRICS,
    )
    assert results._merge_atif_metrics(4, 1, 6, 0.1, metrics) == (
        4,
        1,
        6,
        0.1,
        CostMeasurementSource.HARBOR_CONTEXT,
    )
    estimated = {**metrics, "extra": {"cost_source": "litellm_estimate"}}
    assert results._merge_atif_metrics(None, None, None, None, estimated) == (
        10,
        2,
        3,
        None,
        None,
    )
    assert results._merge_atif_metrics(None, None, None, None, None) == (
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (UUID(int=1), UUID(int=1)),
        ("22222222-3333-4444-8555-666666666666", TRIAL),
        ("no", None),
        (1, None),
    ],
)
def test_uuid_reads_only_a_uuid_or_a_uuid_string(
    value: object, expected: object
) -> None:
    """A wrong type or malformed string is no identity."""
    assert results._uuid(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
        ("2026-01-01T00:00:00+00:00", datetime(2026, 1, 1, tzinfo=UTC)),
        ("yesterday", None),
        (1, None),
    ],
)
def test_timestamp_reads_only_a_datetime_or_an_iso_string(
    value: object, expected: object
) -> None:
    """A malformed string or wrong type is no timestamp."""
    assert results._timestamp(value) == expected


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("sha256:" + "a" * 64, True),
        ("sha256:" + "a" * 63, False),
        ("md5:" + "a" * 64, False),
        (1, False),
    ],
)
def test_digest_keeps_only_a_sha256_digest(value: object, kept: bool) -> None:
    """A digest that would fail the table's CHECK is dropped."""
    assert (results._digest(value) is not None) is kept


async def test_intern_agent_defaults_the_version_and_returns_the_id() -> None:
    """An unnamed version becomes `unknown`; the upsert's scalar is the answer."""
    agent_id = uuid4()
    fake = session(scalar=AsyncMock(return_value=agent_id))
    assert await results._intern_agent(fake, {"name": "codex"}) == agent_id
    params = fake.scalar.await_args.args[0].compile().params
    assert params["name"] == "codex"
    assert params["version"] == "unknown"
    assert (
        await results._intern_agent(fake, {"name": "codex", "version": "v1.2.3"})
        == agent_id
    )
    assert fake.scalar.await_args.args[0].compile().params["version"] == "1.2.3"
    assert await results._intern_agent(fake, {}) is None
    with pytest.raises(ValueError):
        await results._intern_agent(fake, {"name": 1})
    with pytest.raises(ValueError):
        await results._intern_agent(fake, {"name": "codex", "version": 1})


async def test_intern_model_uses_harbors_unknown_provider_and_returns_the_id() -> None:
    """No provider takes Harbor's sentinel; a non-string name or provider raises."""
    model_id = uuid4()
    fake = session(scalar=AsyncMock(return_value=model_id))
    assert await results._intern_model(fake, {"name": "gpt-5.4"}) == model_id
    params = fake.scalar.await_args.args[0].compile().params
    assert params["provider"] == results.UNKNOWN_PROVIDER
    assert await results._intern_model(fake, {}) is None
    with pytest.raises(ValueError):
        await results._intern_model(fake, {"name": 1})
    with pytest.raises(ValueError):
        await results._intern_model(fake, {"name": "gpt-5.4", "provider": 1})


async def test_lock_runtime_identity_awaits_the_advisory_lock_with_the_key() -> None:
    """The one read is pg_advisory_xact_lock carrying the pinned key."""
    fake = session()
    await results._lock_runtime_identity(fake, 2023002165470630219)
    statement = fake.execute.await_args.args[0]
    function = statement.selected_columns[0]
    assert function.name == "pg_advisory_xact_lock"
    assert [clause.value for clause in function.clauses] == [2023002165470630219]


@pytest.mark.parametrize(
    ("lineage", "reads_lock"),
    [
        (None, False),
        (
            SimpleNamespace(
                retry_of_trial_id=TRIAL,
                source_agent_job_id=uuid4(),
                source_agent_provenance=None,
            ),
            False,
        ),
        (
            SimpleNamespace(
                retry_of_trial_id=None,
                source_agent_job_id=None,
                source_agent_provenance=None,
            ),
            False,
        ),
        (
            SimpleNamespace(
                retry_of_trial_id=None,
                source_agent_job_id=uuid4(),
                source_agent_provenance={"outcome": "verified"},
            ),
            False,
        ),
        (
            SimpleNamespace(
                retry_of_trial_id=None,
                source_agent_job_id=uuid4(),
                source_agent_provenance=None,
            ),
            True,
        ),
    ],
)
async def test_agent_lock_is_read_only_for_a_source_only_regrade(
    lineage: object, reads_lock: bool
) -> None:
    """Only a source-only regrade with no provenance decision reads the agent lock."""
    fake = session(
        execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: lineage))
    )
    assert await results._checks_agent_lock(fake, uuid4()) is reads_lock


async def test_storable_criteria_need_a_terminal_dimension_and_valid_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid details, no rows and an unbound dimension store nothing."""
    bound = criterion("correctness")
    unbound = criterion("style")
    fake = session(scalars=AsyncMock(return_value=["correctness"]))
    monkeypatch.setattr(
        results,
        "parse_reward_details",
        lambda details, scrub: (_ for _ in ()).throw(InvalidRewardDetails("bad")),
    )
    assert await results.storable_criterion_rows(fake, TRIAL, {"x": 1}, scrub=str) == []
    monkeypatch.setattr(results, "parse_reward_details", lambda details, scrub: [])
    assert await results.storable_criterion_rows(fake, TRIAL, {"x": 1}, scrub=str) == []
    monkeypatch.setattr(
        results, "parse_reward_details", lambda details, scrub: [unbound]
    )
    assert await results.storable_criterion_rows(fake, TRIAL, {"x": 1}, scrub=str) == []
    monkeypatch.setattr(results, "parse_reward_details", lambda details, scrub: [bound])
    assert await results.storable_criterion_rows(fake, TRIAL, {"x": 1}, scrub=str) == [
        bound
    ]


async def test_agent_route_reads_the_source_job_only_when_it_matters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No job or no source skips the read; a source gives its model and routed."""
    facts = AsyncMock(return_value={TRIAL: ("model-x", True)})
    monkeypatch.setattr(results, "self_hosted_route_facts", facts)
    fake = session()
    assert await results._agent_route_of(fake, None, TRIAL, routed=False) == (
        None,
        False,
    )
    assert await results._agent_route_of(fake, TRIAL, None, routed=False) == (
        None,
        False,
    )
    facts.assert_not_awaited()
    assert await results._agent_route_of(fake, TRIAL, None, routed=True) == (
        "model-x",
        True,
    )
    facts.assert_awaited_once_with(fake, [TRIAL])
    assert await results._agent_route_of(fake, uuid4(), TRIAL, routed=False) == (
        "model-x",
        True,
    )


async def test_job_spend_without_a_result_writes_only_known_costs() -> None:
    """No known cost writes nothing; each known cost reaches the one upsert."""
    fake = session()
    assert (
        await results.record_job_spend_without_result(fake, uuid4(), None, None)
        is False
    )
    fake.execute.assert_not_awaited()

    job_id = uuid4()
    assert (
        await results.record_job_spend_without_result(
            fake, job_id, usage(requests=1, spend=1.5), usage(requests=1, spend=0.25)
        )
        is True
    )
    statement = fake.execute.await_args.args[0]
    params = statement.compile().params
    assert params["job_id"] == job_id
    assert params["cost_usd"] == 1.5
    assert params["judge_cost_usd"] == 0.25
    assert (
        params["cost_measurement_source"]
        == CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    )

    judge_only = session()
    assert (
        await results.record_job_spend_without_result(
            judge_only, job_id, None, usage(requests=1, spend=0.25)
        )
        is True
    )
    judge_params = judge_only.execute.await_args.args[0].compile().params
    assert judge_params["judge_cost_usd"] == 0.25
    assert "cost_usd" not in judge_params
    assert "cost_measurement_source" not in judge_params

    gateway_only = session()
    assert (
        await results.record_job_spend_without_result(
            gateway_only, job_id, usage(requests=1, spend=1.5), None
        )
        is True
    )
    gateway_params = gateway_only.execute.await_args.args[0].compile().params
    assert gateway_params["cost_usd"] == 1.5
    assert "judge_cost_usd" not in gateway_params
