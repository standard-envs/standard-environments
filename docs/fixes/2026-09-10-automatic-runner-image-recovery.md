# Automatic GCP and AWS runner image recovery

GCP readiness swallowed its manifest-schema refusal and reported ready, bypassing
the launch rebuild hook. The launcher also disabled repairable lanes, and the
executor only built the GCP target. AWS retained its old pinned image afterward.

The worker now detects incompatible images every 30 seconds. Provider-scoped
builds share the existing durable queue and Beast SSH executor. Clean committed
snapshots protect builds from local testing output and in-progress source edits.
Published digests must match the expected schema, contract, and provider
entrypoint before success. API and workers adopt the retained image automatically;
waiting jobs require success for their own provider and contract.

Detection allows three attempts per provider/contract, with five-minute cooldowns.
Readiness exposes repairability and the launcher permits queued submissions while
showing preparation only for the selected lane. It polls readiness every five
seconds and preserves the rebuild notice. Other refusals retain their behavior.

Apply migration 98bf4c72d1a0 before restarting API and workers. Historical rows are
GCP builds. Downgrade refuses to erase retained AWS provider identity. AWS enabled
regions must share one runner repository. Cloud Build remains a documented TODO.

## Review

The original stale-schema regression failed before the readiness change and passes
after it. Launcher tests cover submission during preparation and unrelated-lane
messages. Database tests cover deduplication, provider separation, cooldowns,
restart adoption and the claim gate. Executor tests verify target selection,
published-image checks and a real clean Git snapshot excluding local edits.
Direct inspection on Beast confirmed the reported GCP image has the old schema
and no runner-contract label. Live automatic recovery is still being verified.
