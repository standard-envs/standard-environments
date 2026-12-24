---
type: adr
title: "ADR-0047: Send enrolled compute ledger charges to Stripe Billing Meter Events"
description: "A build that delivers usage to Stripe registers its consumer and its recovery step with the worker; this build sends nothing."
resource: "services/worker/src/ge_worker/metering.py"
tags: [adr, billing, organizations, ledger, stripe]
timestamp: "2026-12-24T00:00:00Z"
status: stable
sources:
  - "services/api/migrations/versions/20261214_stripe_usage_delivery.py"
  - "services/api/migrations/versions/20261215_stripe_transfer_deliveries.py"
  - "services/api/src/ge_api/services/transfer_metering.py"
  - "services/worker/src/ge_worker/metering.py"
  - "services/worker/src/ge_worker/main.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/worker/src/ge_worker/registration.py"
  - "infra/main-vm/compose.yaml"
related:
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/adrs/adr-0045-stripe-prepaid-checkout.md"
  - "okf/adrs/adr-0048-per-user-transfer-metering.md"
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-956"
  - "https://linear.app/standard-environments/issue/STA-960"
  - "https://linear.app/standard-environments/issue/STA-983"
  - "https://linear.app/standard-environments/issue/STA-741"
  - "https://docs.stripe.com/api/billing/meter-event/create"
  - "https://docs.stripe.com/api/idempotent_requests"
  - "https://docs.stripe.com/billing/subscriptions/usage-based/recording-usage-api"
---

# ADR-0047: Send enrolled compute ledger charges to Stripe Billing Meter Events

## Status

Accepted 2026-12-14 for [STA-956](https://linear.app/standard-environments/issue/STA-956). On
2026-12-24 (STA-1062) what is delivered, the delivery states and the retry rules moved out of this
repository, to the build that takes payments and owns that code. This note keeps the part that
code here follows; the worker here has no delivery of its own.

## Decision

1. **The control worker runs what is registered.** `WorkerRegistration.usage_delivery_consumers`
   starts beside its other consumers, under the same deployment lease. This keeps one sender for
   each deployment.
2. **Delivery is woken, not polled.** A new row sends `queue:stripe-usage` on commit, and the shared
   reconcile runs `WorkerRegistration.usage_delivery_recovery` to resend a wake that was missed.
   Between those, a consumer waits for the wake or its earliest stored retry.
3. **The settings are masked.** `infra/main-vm/compose.yaml` blanks the meter key in the API, score
   and finish containers, so only the control worker can hold it.

## Consequences

The first migration (`0c95837bf213`) can be downgraded while the outbox is empty and no organization
is enrolled. The transfer extension (`c4e8a91b2d70`) can be downgraded while no row names a transfer
event.
