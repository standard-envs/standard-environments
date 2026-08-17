---
id: 408
title: LiteLLM virtual keys — metering stops being stubbed
spec: "D10, §5.5, §8.7 item 4, §7.1 category B"
depends_on: [402, 013]
estimate: L
---

## Context
The meter port is the best-reasoned file in the repo and the least connected to anything.
`ports/meter.py:1-16` names the asymmetry precisely — Harbor reports spend after a job, and
refusing before it starts is ours — and puts the refusal arithmetic on `SpendCeiling.check`
so the local and proxy meters cannot disagree about what "over budget" means. `JobService`
calls `check_ceiling` before touching the runner (`service.py:93-98`) and lets `SpendRefused`
propagate rather than shrinking the job.

Then three things make the enforcement decorative:

1. **Spend lives in a dict.** `NoopCostMeter._records` is in-process (`noop_meter.py:41`) and
   `check_ceiling` sums it through `total_spend` (`:57-62,69-77`). Restart the worker and every
   user's spend is zero. The docstring admits it (`:15-16`); nothing reads the
   `cost_attribution` table that exists and is being written by the ingest path
   (`db/tables/ledger.py:96-117`). So the numbers we bill from and the numbers we enforce
   against are two different sets of numbers.
2. **Ceilings live in a dict too.** `set_ceiling` (`:53-55`) is the only way to give a user a
   limit, and its own docstring says "the durable meter reads these from a table" — a table
   that does not exist. There is no per-user balance anywhere in the schema.
3. **The virtual key is plumbed to the wrong place.** `LocalHarborRunner._child_env` sets
   `OPENAI_API_KEY` and `LITELLM_KEY` from `spec.litellm_key` (`local_runner.py:90-95`) and
   sets **no base URL**. A LiteLLM virtual key sent to `api.openai.com` is a dead credential;
   traffic only routes through the proxy if `OPENAI_BASE_URL` (and the Anthropic equivalent)
   point at it. And only OpenAI's variable is set at all — a Claude Code agent run, which is
   the common case per §5.3c, would pick up whatever `ANTHROPIC_API_KEY` is in the worker's
   environment and bill it to us, unmetered.

Nothing mints a key either: `litellm_key` is carried through `JobSpec`, `job_submissions`, and
`cost_attribution` (`store.py:61`, `service.py:131`, `jobs.py:114`) and set by nobody.

## Scope
In:
- `LiteLlmCostMeter` in `ge_core/adapters/`, wired to `MeterBackend.LITELLM` in the factory,
  using `litellm_base_url` / `litellm_master_key` which already exist unused
  (`config.py:126-127`).
- **Mint a virtual key per run**, tagged with `trial_id`/`job_id`/`user_id`, with the key's own
  `max_budget` set to the job's ceiling — because the key is the only thing that can stop
  spend *mid-run*, which is exactly what `ports/meter.py:116-120` says. Revoke on job
  completion; sweep orphans.
- **Route the traffic.** `_child_env` sets the base URL for every provider the selected agent
  might use, and *removes* inherited provider keys so a leaked `ANTHROPIC_API_KEY` cannot
  bypass the proxy. See 411 — the wholesale `dict(os.environ)` copy at `local_runner.py:88` is
  the same defect from a different angle, and the two tickets must agree on the fix.
- **Ceilings and balances become tables** (category B, normalized): per-user balance,
  per-job ceiling, rate limits. `check_ceiling` reads them and reads settled spend from
  `cost_attribution`, not from memory.
- Reconciliation: pull LiteLLM's per-key spend after each job and join it to `trial_id`,
  correcting the estimate. Idempotent per trial — `CostMeter.record` already requires that
  (`ports/meter.py:130-131`).
- Pre-flight estimation good enough to refuse on: trials × attempts × models × expected tokens.
  State the estimator's error bars in the PR. An estimate nobody has measured is a ceiling
  nobody can trust.
- Keep the money-type split intact: `cost_usd` float for inherited spend, integer cents in the
  ledger (`ports/meter.py:14-16`). Do not let a float reach a settlement.

Not in:
- BYO credentials and `credential_source` — 409.
- Payments, Stripe, payouts. §8.8 keeps the ledger processor-free.
- Free-tier definition (§5.5) beyond `balance_usd = None` continuing to mean unmetered.

## Acceptance
```
uv run pytest packages/ge-core/tests/test_litellm_meter.py -q
```
against a local LiteLLM proxy: minting a key returns a usable credential; a request over the
key's `max_budget` is rejected by the proxy; `record` is idempotent for a repeated `trial_id`;
`total_spend` after a worker restart equals the pre-restart value.

```
uv run pytest services/worker/tests/test_durability.py -q
```
gains `test_ceiling_survives_restart`: submit a job that spends against a balance, restart the
service, and assert the next `check_ceiling` refuses. Today it allows — write it failing first.

```
GE_METER__BACKEND=litellm uv run python -m ge_api.cli job submit --task <apex task> --agent claude-code
env | grep -E 'ANTHROPIC|OPENAI'
```
and then, inside the trial container, `env | grep -E 'ANTHROPIC|OPENAI'` shows the proxy base
URL and the virtual key, and **no inherited platform key**. Paste both.

```
psql -U ge -d ge -c "select trial_id, litellm_key, cost_usd from cost_attribution order by recorded_at desc limit 5"
```
shows non-null keys and reconciled costs.

## Notes
- `packages/ge-core/src/ge_core/ports/meter.py:51-109` (`SpendCeiling`, `check`,
  `CeilingDecision`) — the arithmetic is correct and stays; only its data source changes.
- `packages/ge-core/src/ge_core/adapters/noop_meter.py:41,53,69-77`.
- `packages/ge-core/src/ge_core/adapters/local_runner.py:87-96` — the env plumbing, including
  the missing base URL.
- `services/worker/src/ge_worker/service.py:93-98` — the pre-flight gate, already in the right
  place.
- `services/api/src/ge_api/db/tables/ledger.py:96-117` — `cost_attribution`, written by ingest
  and read by nothing.
- **Verdict for the readiness table: the meter is not a config change.** The port is right, the
  refusal logic is right, and everything behind it — durable spend, durable ceilings, key
  minting, proxy routing — is unbuilt.
