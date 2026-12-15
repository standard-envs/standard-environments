"""The payer rule and cost-class rows say who pays and which bill lines are whose."""

from __future__ import annotations

import hashlib

import pytest

from ge_core.metering import payer as payer_module
from ge_core.metering.cost_classes import (
    COST_CLASS_VERSION,
    BillLineFacts,
    CostClass,
    CostClassRow,
    classify,
)
from ge_core.metering.payer import AttemptOutcome, Payer, payer_for
from ge_core.retry_policy import SystemErrorKind, TerminalOutcomeKind


@pytest.mark.parametrize(
    ("outcome", "reason", "expected"),
    [
        (AttemptOutcome.PREEMPTED, None, Payer.PLATFORM),
        (AttemptOutcome.FAILED, SystemErrorKind.PLATFORM_FAILURE, Payer.PLATFORM),
        (AttemptOutcome.FAILED, SystemErrorKind.SANDBOX_STARTUP_LOSS, Payer.PLATFORM),
        (AttemptOutcome.CANCELLED, None, Payer.USER),
        (AttemptOutcome.COMPLETED, None, Payer.USER),
        (AttemptOutcome.FAILED, TerminalOutcomeKind.MODEL_FAILURE, Payer.USER),
        (AttemptOutcome.NEVER_STARTED, None, Payer.PLATFORM),
        (AttemptOutcome.FAILED, "runner_image_stale", Payer.PLATFORM),
        (AttemptOutcome.FAILED, "placement_no_capacity", Payer.PLATFORM),
        (AttemptOutcome.FAILED, "gateway_transport", Payer.USER),
        (AttemptOutcome.FAILED, "batch_job_failed", Payer.USER),
        # A platform_failure kind the user still pays for: an agent can fill /app.
        (AttemptOutcome.FAILED, "artifact_collection_failed", Payer.USER),
    ],
)
def test_payer_rows(outcome, reason, expected):
    """Platform-caused endings are the platform's; everything the user ran is theirs."""
    assert payer_for(outcome, reason) is expected


def test_payer_rows_are_pinned_to_their_rule_version():
    """A row or reason-set change without a `PAYER_RULE_VERSION` bump fails here; a
    void-trial or cancelled-trial rerun is the user's own spend."""
    rows = sorted(f"{row.reason}:{row.payer.value}" for row in payer_module.PAYER_ROWS)
    rows += sorted(f"{r}:platform" for r in payer_module.PLATFORM_FAILURE_REASONS)
    rows += sorted(f"{r}:user" for r in payer_module.USER_PAID_REASONS)
    digest = hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]

    assert (payer_module.PAYER_RULE_VERSION, digest) == (
        "2026-12-02.1",
        "373584069270be76",
    )
    assert payer_for(AttemptOutcome.FAILED, SystemErrorKind.VOID_TRIAL) is Payer.USER


def test_a_reason_without_a_row_fails_the_check(monkeypatch):
    """Removing one reason's row makes the completeness check refuse."""
    monkeypatch.setattr(
        payer_module,
        "_BY_REASON",
        {
            r.reason: r.payer
            for r in payer_module.PAYER_ROWS
            if r.reason != SystemErrorKind.RATE_LIMIT
        },
    )
    with pytest.raises(RuntimeError, match="rate_limit"):
        payer_module._check_complete()


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (
            BillLineFacts(
                "Compute Engine",
                "N2 Instance Core running in Americas",
                "ge-1d3c-grader-res",
                False,
            ),
            CostClass.PLATFORM,
        ),
        (
            BillLineFacts(
                "Compute Engine",
                "E2 Instance Core running in Americas",
                "projects/453345977606/instances/ge-dev-main",
                False,
            ),
            CostClass.ALWAYS_ON,
        ),
        (
            BillLineFacts(
                "Cloud Run",
                "Services Min Instance CPU (Request-based billing)",
                "ge-litellm-poc",
                False,
            ),
            CostClass.ALWAYS_ON,
        ),
        (
            BillLineFacts("Cloud Run", "Jobs CPU in us-east1", "ge-plugin-run", False),
            CostClass.RUN_COMPUTE,
        ),
        (
            BillLineFacts(
                "Cloud Run",
                "Jobs CPU in us-east1",
                "ge-litellm-poc-catalog-sync",
                False,
            ),
            CostClass.ALWAYS_ON,
        ),
        (
            BillLineFacts(
                "Compute Engine",
                "N2 Instance Core running in Americas",
                "projects/453345977606/instances/ge-1d3cgroup0-0-t588",
                True,
            ),
            CostClass.RUN_COMPUTE,
        ),
        (
            BillLineFacts(
                "Compute Engine",
                "E2 Instance Core running in Americas",
                "projects/453345977606/instances/review-runner-1381-5b2e07c4-9dfc-4a240-group0-0-36qn",
                True,
            ),
            CostClass.PLATFORM,
        ),
        (
            BillLineFacts("Vertex AI", "Training", None, False),
            CostClass.UNATTRIBUTED,
        ),
    ],
)
def test_cost_classes(facts, expected):
    """Each probed bill line shape lands on the line the plan assigns it."""
    assert classify(facts)[0] is expected


@pytest.mark.parametrize(
    ("sku", "resource"),
    [
        ("E2 Instance Core running in Americas", "ge-dev-zero"),
        (
            "E2 Instance Core running in Americas",
            "projects/453345977606/instances/ge-dev-zero",
        ),
        ("External IP Charge on a Standard VM", "ge-dev-zero"),
        ("Balanced PD Capacity", "ge-dev-zero"),
        ("SSD backed PD Capacity", "ge-dev-zero-data"),
        ("SSD backed PD Capacity", "projects/453345977606/disks/ge-dev-zero-data"),
    ],
)
def test_zero_pilot_vm_and_data_disk_are_always_on(sku, resource):
    """The Zero VM's and its data disk's Compute Engine lines are always-on cost."""
    facts = BillLineFacts("Compute Engine", sku, resource, False)

    assert classify(facts) == (CostClass.ALWAYS_ON, "zero-pilot")


@pytest.mark.parametrize(
    "resource",
    [
        None,
        "ge-dev-zero-scratch",
        "ge-dev-zero2",
        "ge-dev-zero-data-old",
        "xge-dev-zero",
        "projects/453345977606/instances/ge-dev-zero-extra",
    ],
)
def test_zero_pilot_row_leaves_near_misses_unattributed(resource):
    """A name that only starts like the pilot's, or no name at all, is not claimed."""
    facts = BillLineFacts(
        "Compute Engine", "E2 Instance Core running in Americas", resource, False
    )

    assert classify(facts) == (CostClass.UNATTRIBUTED, None)


def test_zero_pilot_row_claims_only_compute_engine_lines():
    """The pilot's name under another service keeps that service's row, or none."""
    other = BillLineFacts("Vertex AI", "Training", "ge-dev-zero", False)
    storage = BillLineFacts("Cloud Storage", "Standard Storage", "ge-dev-zero", False)

    assert classify(other) == (CostClass.UNATTRIBUTED, None)
    assert classify(storage) == (CostClass.ALWAYS_ON, "cloud-storage")


def test_zero_pilot_row_comes_after_the_job_review_and_reservation_rows():
    """A job label, a review-runner job id or a reservation name wins over the name."""
    sku = "E2 Instance Core running in Americas"
    job = BillLineFacts("Compute Engine", sku, "ge-dev-zero", True)
    review = BillLineFacts(
        "Compute Engine", sku, "ge-dev-zero", True, batch_job_id="review-runner-1381"
    )
    reservation = BillLineFacts("Compute Engine", sku, "ge-dev-zero-res", False)
    main = BillLineFacts("Compute Engine", sku, "ge-dev-main", False)

    assert classify(job) == (CostClass.RUN_COMPUTE, "batch-vm")
    assert classify(review) == (CostClass.PLATFORM, "review-runners")
    assert classify(reservation) == (CostClass.PLATFORM, "reservation-hold")
    assert classify(main) == (CostClass.ALWAYS_ON, "control-plane-vms")


def test_review_runner_external_ip_matches_by_batch_job_id():
    """Review-runner lines without a resource name classify as platform via job id."""
    ext_ip_review = BillLineFacts(
        "Compute Engine",
        "External IP Charge on a Standard VM",
        None,
        True,
        batch_job_id="review-runner-1381",
    )
    ext_ip_user = BillLineFacts(
        "Compute Engine",
        "External IP Charge on a Standard VM",
        None,
        True,
        batch_job_id="ge-1d3c-agent",
    )
    ext_ip_user_substring = BillLineFacts(
        "Compute Engine",
        "External IP Charge on a Standard VM",
        None,
        True,
        batch_job_id="ge-review-runner-1",
    )
    vm_resource_only = BillLineFacts(
        "Compute Engine",
        "E2 Instance Core running in Americas",
        "projects/453345977606/instances/review-runner-1381-group0-0-36qn",
        True,
    )

    assert COST_CLASS_VERSION == "2026-12-15.1"
    assert classify(ext_ip_review) == (CostClass.PLATFORM, "review-runners")
    assert classify(ext_ip_user) == (CostClass.RUN_COMPUTE, "batch-vm")
    assert classify(ext_ip_user_substring) == (CostClass.RUN_COMPUTE, "batch-vm")
    assert classify(vm_resource_only) == (CostClass.PLATFORM, "review-runners")


def test_cost_class_row_requires_both_resource_and_batch_job_when_set():
    """Setting both `resource` and `batch_job` on one row requires both to match."""
    row = CostClassRow(
        "both",
        "Compute Engine",
        CostClass.PLATFORM,
        resource=r"^res-",
        batch_job=r"^job-",
    )

    assert row.matches(
        BillLineFacts("Compute Engine", "sku", "res-1", True, batch_job_id="job-1")
    )
    assert not row.matches(
        BillLineFacts("Compute Engine", "sku", "res-1", True, batch_job_id="other-1")
    )
    assert not row.matches(
        BillLineFacts("Compute Engine", "sku", "other-1", True, batch_job_id="job-1")
    )


def test_a_timestamp_falls_in_its_bill_days_month() -> None:
    """PR 1048 review: 01:00 UTC on 1 October is still 30 September on the bill."""
    from datetime import UTC, date, datetime

    from ge_core.metering.usage import month_of

    assert month_of(datetime(2026, 10, 1, 1, tzinfo=UTC)) == "2026-09"
    assert month_of(date(2026, 10, 1)) == "2026-10"


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("rate_limit", "system"),  # a registry reason: its kind is a system error
        ("startup_timeout", "system"),
        ("runner_image_stale", "system"),  # a platform-only reason outside the registry
        ("authentication_failure", "system"),  # setup is not the model's failure
        ("task_contract_failure", "system"),
        ("model_failure", "agent"),
        ("verifier_rejection", "agent"),
        ("runner_image_preparation_failed", "system"),
        ("run_result_missing", "system"),
        ("artifact_collection_failed", "system"),
        ("agent_environment_error", "agent"),
        ("something_unrecorded", "agent"),  # no evidence it was the system's
        (None, "agent"),
    ],
)
def test_failure_class_separates_system_failures_from_the_agents(reason, expected):
    """Evaluation statistics leave out failures a system kind explains."""
    assert payer_module.failure_class(reason) == expected
