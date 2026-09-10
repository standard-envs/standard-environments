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
and no runner-contract label. Live verification below completed after the initial source review.


## Live automatic recovery evidence

On 2026-09-10, the actual worker build poller detected incompatibility against the
configured registry images and built both targets on Beast from commit dd8b42d7.
Build records live in the isolated ge_test_gcp_schema_auto database; the main
application database and historical benchmark jobs were untouched.

- AWS: build 21453933-5e6d-4e89-8be9-24e65bfeb02d, 17:52:47–17:53:49 UTC,
  digest bbbeb224f75dbd4506cbf0983055327444c9ec01733989914acebbed8706fa49.
- GCP: build bebff392-1ec6-4e56-a77d-c714af542a52, 17:54:15–17:55:20 UTC,
  digest ef5e523d8234d601e6385410930557168ac43bf8f469cf68c2aae7b26f827a19.

Both images are under us-east1-docker.pkg.dev/general-envs-poc-20260824/ge,
repositories aws-batch-runner and batch-runner respectively, and passed the
executor's schema, contract e709b49fb08d02a0, and entrypoint checks. A fresh process
using the unchanged configured references and retained build records reported all
lanes ready, demonstrating restart adoption without an environment-file edit.
The first isolated probe needed its secret-store path corrected to the main
checkout's existing store; that setup error did not trigger an image rebuild.

The Python pre-push suites passed 6,014 tests (3 skipped). The first complete web
run caught one expected-object fixture missing the new rebuildRequired field; the
fixture now checks its false default. Main-stack rollout and new benchmark runs
remain separate from this isolated live image-recovery proof.
