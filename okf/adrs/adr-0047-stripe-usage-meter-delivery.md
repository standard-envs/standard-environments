---
type: adr
title: "ADR-0047: Send enrolled compute ledger charges to Stripe Billing Meter Events"
description: "A compute close queues its ledger charge for Stripe when both organization enrollments cover the launch. The control worker delivers it from a private Postgres outbox."
resource: "services/worker/src/ge_worker/metering.py"
tags: [adr, billing, organizations, ledger, stripe]
timestamp: "2026-12-14"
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

## Decision

An organization starts Stripe usage at `stripe_usage_from`, NULL by default.
Insert and update compare a new boundary to the write's own clock. An internal
organization cannot enroll. The launch must meet both that boundary and
`charges_from`. Every lane, recovery close, and backfill closes through
`record_close`, which hands a new close to the registered `ComputeAccounting`
policy for this check. The close, compute charge and outbox entry commit together.
The Stripe event holds the charge's exact cents and the close time, adjusted
to the current clock if the lane reports a future end.

`stripe_usage_deliveries` owns delivery status. Its entry, source (`attempt_id`
or `transfer_event_id`, each a unique nullable UUID with no foreign key and
enforced by `ck_stripe_usage_deliveries_exactly_one_source` since STA-983) and
event identifier each identify one delivery. In the
registered `TransferAccounting` writer, when a whole-cent
`transfer_charge` debit posts and `stripe_usage_from` covers `occurred_at`, the
same transaction inserts a delivery row with `attempt_id = NULL`,
`transfer_event_id = event_id`, `identifier = ge:transfer:{event_id}`, and
`event_occurred_at = min(occurred_at, now)` and sends `queue:stripe-usage` on
`ge_worker_queues`. Any sub-cent remainder already accumulated in
`transfer_ledger_watermarks` before `stripe_usage_from` rides into the first
post-`stripe_usage_from` whole-cent debit. The configured control worker sends
sequentially under its existing deployment lease. Configure one delivery worker
for the ledger and Stripe account. Stripe allows one concurrent submission per
customer and meter. All Stripe calls run between database transactions. An
organization funded by a grant can acquire a customer through the same
idempotent customer create that Checkout uses.

An outbox insert sends `queue:stripe-usage` on commit. The worker subscribes
before it reads on startup and reads again on notifications and reconnect.
The worker sends pending retries whose deadlines have arrived, earliest
deadline first, before pending deliveries with no deadline. It uses creation
time to order rows with equal deadlines and rows with no deadline. When no
delivery is due, it waits for a wake or the earliest future retry, without a
timer if no retry is scheduled. The deployment's existing reconcile resends
the wake when pending work is due. A build that delivers
usage registers the control-queue consumer (`usage_delivery_consumers`) and the
reconcile wake (`usage_delivery_recovery`) through `WorkerRegistration`, under the
same lease, outbox and wake contract (STA-1053). This repository has neither since
STA-1061 slice 1.5, and since slice 1.6 a public-only build posts no charge and
writes no delivery row; rows written before then stay pending there. Since slice 1.16
`stripe_usage_deliveries` and `transfer_ledger_watermarks` have no class here either.

The request uses `ge:attempt:{attempt_id}` (compute) or `ge:transfer:{event_id}`
(transfer) as its identifier and
`stripe-meter:{identifier}` as its idempotency key. A 2xx marks the row sent
and Stripe processes the accepted event asynchronously. Transport failures,
429, 5xx and an in-progress customer create back off exponentially, honoring
a longer Retry-After through the end of the delivery window. Other 4xx meter
responses and events past 34 days and 23 hours become permanent failures and
log an error. Stripe accepts timestamps up to 35 days old. The worker's
restricted key has Customers and Billing Meter Events write permissions.

## Consequences

Stripe stores these events as usage. The prepaid flow collects payment
through Checkout. Automatic invoices require a separate metered subscription.
Sent rows stay in the outbox and are excluded from future sends. Stripe v1 can
replay a cached 500 for an idempotency key. The idempotency key and meter identifier
provide deduplication for at least 24 hours. When Stripe accepts a request and
the worker loses the result before saving it, a retry beyond that guarantee
can report the event again while its timestamp is accepted. Keep the same
identifier and idempotency key on every retry.

The initial migration (`0c95837bf213`) can be downgraded while the outbox is empty
and no organization is enrolled; the transfer extension (`c4e8a91b2d70`) can be
downgraded while no `transfer_event_id` (or `attempt_id IS NULL`) delivery rows
exist, leaving existing compute deliveries intact.
