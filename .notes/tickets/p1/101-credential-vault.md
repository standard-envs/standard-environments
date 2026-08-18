---
id: 101
title: Credential vault — a contributor stores their own provider credentials
spec: "D14, D22, §5.3c, §8.4j"
depends_on: []
estimate: L
---

## Context
Every P1 surface that runs anything needs an answer to "whose money is this?". §5.3c makes
BYO credentials the onboarding lever — a domain expert will not top up a balance to find out
whether the platform is worth their time, but they will authenticate with a subscription
they already pay for. §8.4j names the store: one place in user settings holding OAuth tokens
and API keys per provider, OpenRouter-style.

Nothing exists. `grep -r credential_source` over the repo returns zero hits outside a P0
ticket, `JobSpec` carries exactly one credential field (`litellm_key`,
`packages/ge-core/src/ge_core/ports/runner.py:68`), and `LocalHarborRunner._child_env`
(`packages/ge-core/src/ge_core/adapters/local_runner.py:87`) maps that single key onto
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `LITELLM_KEY` for every run alike. There is no
notion of a credential belonging to a user.

This ticket is the store and the injection path. Deriving what a user may *run* from what
they stored is 102; enforcing what a `byo_*` trial is *eligible for* is 103.

## Scope
In:
- `user_credentials` — category B (§7.1), fully normalized, no jsonb:
  `(credential_id, user_id, provider, kind, label, secret_ref, fingerprint, created_at,
  last_used_at, expires_at, revoked_at)`. `provider` and `kind` are enums in `ge_core`
  (`kind ∈ {oauth_subscription, api_key}`), because these two values decide both billing
  tier and licensing posture and a free-text column here is a wrong answer that looks like
  an answer.
- **`secret_ref`, not `secret`.** The column holds a reference resolved through a new
  `SecretStore` port in `ge_core.ports` — local adapter writes to a mode-0600 file tree
  under `.ge-data/`, cloud adapter is a KMS/Secret Manager reference. Application code never
  imports the adapter (README rule); `ge_core.adapters.factory` is the wiring point.
- `fingerprint` — a salted hash prefix, so the UI can say "sk-ant-…4f2a" and a duplicate
  registration is detectable without ever reading the secret back into a response model.
  The secret is write-only over the API: there is no `GET` that returns it, ever.
- **A shape-based scrubber**, applied to every captured artifact (trial logs, trajectory,
  verifier output). §8.4j is explicit about why: Harbor's own scrubber string-replaces
  sensitive values everywhere, so a short value like `"1"` corrupts every artifact
  containing that digit. Ours keys on token *shape* (known provider prefixes plus a
  length/entropy floor) and **refuses to register a credential shorter than 8 characters**
  rather than silently accepting one that will wreck output.
- Injection at run time: extend `JobSpec` so a run carries the resolved env-var map for the
  selected agent, and `_child_env` composes it. Harbor already knows the per-agent variable
  names — `claude_code.py` declares `api_key_envs=("ANTHROPIC_API_KEY",
  "ANTHROPIC_AUTH_TOKEN")` and honours `CLAUDE_FORCE_OAUTH` +
  `CLAUDE_CODE_OAUTH_TOKEN`; `codex.py` defaults to `OPENAI_API_KEY` with opt-in
  `auth.json`. Read those, do not invent a mapping.
- Revocation is a timestamp, not a delete. A revoked credential must stay joinable from
  `cost_attribution` so a past trial's provenance survives the credential.
- API: `POST/GET/DELETE /settings/credentials` on the caller's own credentials only. Admin
  does **not** get a read path to another user's secret — admin-implies-everything
  (`services/api/src/ge_api/deps.py`) is the wrong default for this one resource, and the
  exception belongs in the code with a comment saying so.

Not in:
- The agent/model roster derived from these credentials (102).
- Delivery eligibility and the `byo_*` submission check (103).
- The agent-assisted authoring container (§8.4j is P2+); this ticket ships the vault it will
  later reuse, and nothing else from D22.
- Verifying each provider's subscription terms. §5.3c owes that research and Gemini is
  unresearched — the schema records what a user asserts, and 103 is where policy attaches.

## Acceptance
```
uv run pytest services/api/tests/test_credentials.py packages/ge-core/tests/test_secret_store.py -q
```
passes, including:
- `test_secret_is_never_returned` — `POST` then `GET /settings/credentials` returns
  fingerprint and metadata, and the response body contains no substring of the secret.
- `test_short_credential_is_refused` — registering a value under 8 characters returns 422
  naming the scrubber as the reason.
- `test_scrubber_keys_on_shape_not_substring` — an artifact containing the digit `1` and a
  registered token `sk-ant-…` comes back with the token masked and the digit intact. This is
  the regression for the exact failure §8.4j documents.
- `test_revoked_credential_still_joins` — revoke, then a `cost_attribution` row referencing
  it still resolves its provider and kind.
- `test_admin_cannot_read_another_users_secret` — 403, not 200-with-fingerprint.

```
psql -U ge -d ge -c "\d user_credentials"
```
shows `secret_ref` and `fingerprint` and **no** column that could hold a plaintext secret.

```
uv run pytest services/worker/tests/test_durability.py -q -k env
```
includes `test_agent_env_is_composed_from_the_users_credential`: a `JobSpec` for
`claude-code` with an `oauth_subscription` credential produces `CLAUDE_CODE_OAUTH_TOKEN` and
`CLAUDE_FORCE_OAUTH` in the child env and **no** `ANTHROPIC_API_KEY`.

## Notes
- Ports live in `packages/ge-core/src/ge_core/ports/`; `meter.py` is the model to copy for
  docstring register and for the local/cloud adapter pairing (`NoopCostMeter` /
  `LiteLlmCostMeter`, meter.py:113).
- `JobSpec` is `packages/ge-core/src/ge_core/ports/runner.py:56`; `extra_env` already exists
  at `:69` and is the obvious carrier — but note `_child_env`
  (`local_runner.py:87-95`) currently *overwrites* provider keys from `litellm_key`, so the
  precedence rule between a platform key and a BYO credential has to be explicit rather than
  dictionary-order.
- Harbor's per-agent credential handling: `src/harbor/agents/installed/claude_code.py` and
  `codex.py` in `/Users/djb/Projects/datasets/harbor`. The roster is large and each agent
  has its own path — §5.3c calls this "a UX and policy problem for us, not an engineering
  one", which is true only if we read their declarations instead of guessing.
- Identity/authorization helpers: `services/api/src/ge_api/deps.py` (`require_capability`,
  `CurrentUser`) and `packages/ge-core/src/ge_core/ports/identity.py:54` (`Principal`).

## Spec gap
1. **No data model.** §7.1 enumerates category B tables and `user_credentials` is not among
   them. The columns above are read off §8.4j's prose, not off the spec's schema.
2. **"The platform never handles the credential in plaintext outside the container"
   (§8.4j) is not achievable as written.** Our own API receives the secret on registration
   and our own worker composes the child env, so plaintext passes through platform memory at
   least twice. The honest property is *never persisted in plaintext and never logged*,
   which is what this ticket implements. The spec sentence should be amended rather than
   quietly reinterpreted.
3. **No expiry or refresh story for OAuth tokens.** Subscription tokens expire; the spec
   never says whether we refresh, prompt, or fail the run. This ticket stores `expires_at`
   and fails the run with a named error; refresh is unspecified and deliberately not built.

## Review

Two independent reviews ran at maximum rigour on the real diff (36 files, 6,746
lines). The first found 8 defects, the second found 12 more against the
corrected diff, including two the first missed entirely. **All 20 are fixed and
covered by tests.** What follows is what the work actually is, after them.

### The two the second review caught that mattered most

1. **The vault was not the only credential source — the inherited environment
   was.** `_child_env` started from `dict(os.environ)` and removed only what the
   *selected* credential named. So every run with no BYO credential — the
   default for every user who has stored nothing — inherited whatever the worker
   process had. On a machine with `CODEX_FORCE_AUTH_JSON=1`, which is how you
   configure Harbor to use a local `auth.json`, every job on that host spent the
   operator's subscription while recording `platform` or `unknown`. The reviewer
   demonstrated it live. Layer 1 now subtracts `PROVIDER_ENV_SURFACE` wholesale
   before anything is layered back on, which is what that constant was written
   for and what makes "the vault is the only path a run reads a credential
   through" true rather than aspirational
   (`test_a_platform_run_inherits_no_provider_credential`).

2. **FastAPI echoed the secret back in a 422 body.** Pydantic attaches `input`
   to every validation error, and for a `missing` error `input` is the whole
   parsed body — so `POST /settings/credentials` without a `label` returned the
   token verbatim. Every route we wrote honoured the write-only property; the
   one response the framework wrote for us did not, and
   `test_secret_is_never_returned` only exercised well-formed bodies. A global
   handler now strips `input`/`ctx` from every 422
   (`test_a_validation_error_does_not_echo_the_secret`).

Both are the same shape as the first review's headline finding, and worth
naming as a pattern: **the property held everywhere we looked and failed on the
path we did not write.** Neither was reachable by reading our own code alone.

### What the vault is, after the fixes

**Storage.** `user_credentials` has no column that could hold a plaintext
secret; `secret_ref` resolves through a `SecretStore` port (mode-0600 files
locally, a KMS resource name in cloud). The write-only property is asserted
against `information_schema`, against raw response bytes, and against the
seam's own function list, not against a parsed field.

**Consumption.** One path: `job_submissions.credential_id` → `resolve_for_run`
one step before the subprocess → `CredentialMaterial` → `_child_env`. Reading
`~/.codex/auth.json` or the keychain directly is a one-time import, and the
env-strip above is what makes that statement enforceable rather than a
convention. `CredentialMaterial.__repr__` prints variable names only, because
it is the one object carrying plaintext across module boundaries and it sits in
a launch frame guarded by `logger.exception`.

**Provenance.** `cost_attribution.credential_id` and `credential_source` both
come from what we injected. A BYO trajectory cannot read back as
platform-metered, which is the inversion 013's migration exists to prevent.

**Scrubbing.** Wired into ingest, always — including platform-metered runs,
which is precisely the case with no other defence. It walks string leaves
rather than the serialised document: scrubbing `json.dumps(payload)` showed the
scrubber JSON-*escaped* text while the store held the raw secret, so a Codex
`auth.json` matched nothing and leaked its refresh token and account id while
the two JWTs were masked incidentally by shape. Exact values run before shape
patterns, longest first, labelled by shape.

### A trial needs two credentials, and one column could not say so

Found by 015 running its ladder against the vault from a shell with no
credential environment at all — so anything that authenticated did so through
the vault, which is the only way this was ever going to surface.

The agent's material arrived intact (`seeded codex login cache from
CODEX_AUTH_JSON`), then rewardkit fell through to the rubric's default
`openai/gpt-5-mini` and died on `Missing credentials … OPENAI_API_KEY`. **Every
apex task is judged**: the agent authenticates to drive the harness, and the
verifier's judge authenticates separately, usually to a different provider.
R24 is the same fact stated as policy — users hold both an Anthropic credential
and a Codex one *because* the judge runs on the second. A singular
`job_submissions.credential_id` therefore could not express a run.

So the column became `job_credentials(job_id, role, credential_id)` with
`(job_id, role)` as the primary key — moved, not duplicated, because a singular
column beside a join table is two sources of truth for one fact and the one the
next author writes is a coin flip. Two roles because two is what a trial has;
a third is an enum member and a row, not a redesign.

The other half of the same failure was that `REWARDKIT_JUDGE=codex` is a
*selector*, not a secret, and there was no per-job channel for it at all — the
runner's `extra_env` existed and nothing populated it from the queue. That is
now `job_env`, and **the no-jsonb rule caught the first draft**: I wrote it as
an `extra_env` jsonb column and `test_category_b_tables_have_no_jsonb` refused
it, correctly — `world_settings` was a jsonb god-object that arrived one
convenient column at a time, and a per-job env blob is precisely that first
column. As real rows it also carries a CHECK refusing every name in
`PROVIDER_ENV_SURFACE`, so a raw INSERT bypassing the application still cannot
put a token there. The jsonb version could only have promised that.

**A judge credential is never auto-selected, only named.** The rubric picks the
judge model and we do not parse rubrics; guessing "their other credential"
would bill a subscription the submitter never pointed at this run.

### The mapping that broke the judge it was built to feed

Found by 015 and worth recording as the sharpest instance of the pattern that
produced most of this ticket's defects: **OAuth wiring that is subtly wrong in
a way that still returns something.**

`_codex_access_token` set `CODEX_ACCESS_TOKEN` from the blob's
`tokens.access_token`, reasoning in its own docstring that "supplying it when
we can read it costs nothing". It cost the entire judge. rewardkit branches on
its presence (`rewardkit/agents.py:218-225`, read directly rather than taken on
report):

```python
if access_token and (not api_key or force_oauth()):
    flag = "--with-access-token"
elif api_key:
    flag = "--with-api-key"
else:
    return  # uses the auth.json login cache
```

`codex login --with-access-token` is Business/Enterprise only; a ChatGPT
Plus/Pro subscription rejects it. Unset, rewardkit returns early and uses the
cache the task harness seeds from `CODEX_AUTH_JSON` — the documented
subscription path.

**And the two halves of the mapping combined to make the failure certain rather
than merely possible.** The same branch that set the access token also unset
`OPENAI_API_KEY`, so `access_token and (not api_key or ...)` could only ever
take the first arm. Neither half is wrong alone; together they guaranteed a
`codex login` that this account tier cannot perform.

Three lines of evidence sharing no code: a run with the variable absent scored
oracle 1.0 across 8 criteria, a run with it present died on `codex login` exit
1, and rewardkit's branch explains why. Independently checked: **all 480 apex
tasks declare `CODEX_AUTH_JSON` alongside `CODEX_ACCESS_TOKEN`**, so nothing in
the corpus needs the token alone.

The variable is now never set and stays on the unset list — the hazard is it
being *set*, including by inheritance. The test that asserted it was emitted
has been replaced by one asserting the opposite, quoting the branch.

**What makes this the sharpest instance:** it failed into a void rather than a
zero. 009's taxonomy recorded `reward_file_missing` with `oracle_exceptions =
1`, never a 0.0, so the gate stayed honest about a credential defect it knew
nothing about. On a more forgiving harness the same defect returns a zero that
reads like the model failed — a credential bug wearing a capability bug's
clothing.

### Breaking change to every existing runbook

`PROVIDER_ENV_SURFACE` is now stripped from the inherited environment
unconditionally, which is right and which **silently invalidated 015's
documented run recipe**. Exporting `CODEX_AUTH_JSON_B64` in the worker shell no
longer reaches the child, and anyone following that writeup would have got a
void oracle rung with no obvious reason. It fails in the quiet direction, so it
is worth stating plainly: **shell exports are no longer how a run
authenticates.** The vault is, or an explicit `extra_env` entry for anything
that is not a credential. 015's ticket has been corrected to mark its exports
as a historical record of the first run rather than instructions.

### The composition bug, shipped twice, and what it teaches

The final review enumerated all 25 (agent kind x judge kind) combinations and
found four broken. Worth recording because **the second version was worse than
the first**, and only enumeration caught it.

* **v1** unioned both roles' `unset` and let the runner apply the union after
  the merged env. Result: an R27 user with an OpenAI API key (agent) and a
  Codex subscription (judge) got a child process with **no credential at all**.
  Loud failure.
* **v2** — the obvious repair — applied each role's `unset` in-loop. Result:
  the agent silently erased the judge's variables, and rewardkit's branch
  (`agents.py:216-225`) then took `--with-api-key` and ran **the judge on the
  agent's credential**. A working run, billed to a credential the submitter
  never named for that role, recorded as `byo_api_key`. Silent failure, and
  exactly what `CredentialSelectionAmbiguous` exists to refuse.
* **v3** composes by plain merge, agent last, and never applies one role's
  `unset` to another role's env. The four genuinely unsatisfiable pairs — same
  provider, opposite kind, where one role needs a variable absent that the
  other needs present — are refused by name via `conflicting_variables`, which
  lists the contested variables.

A test asserted v2 was fine. It checked the agent's variable and the
*mechanism* (`env` disjoint from `unset`) and never asserted the judge's
variable — so the mechanism held while the goal failed. The replacement asserts
both halves and a separate test walks the whole 25-cell matrix, because
enumerating it is what found this both times.

### Deferred, with reasons

1. **Automatic token refresh is not built.** SPEC §5.3c does not say whether we
   refresh, prompt, or fail, and inventing a per-provider OAuth refresh flow —
   two different ones, each with its own write-back and failure modes — is a
   ticket, not a corner of this one. What is built instead is the thing that
   makes its absence safe: **expiry is detectable rather than silent.** Claude
   Code's bundle states `expiresAt`; `~/.codex/auth.json` states nothing, so
   `jwt_expiry` reads the `exp` claim out of its access token, which is the
   same fact in a less convenient place. `CredentialHealth` is then derived on
   every read — `valid | expiring_soon | expired | revoked | unsupported |
   unknown` — never stored, because two of those change with nothing writing to
   the row. A run on a dead token fails by name at submission time, while the
   caller is still there, rather than twenty minutes in where it looks like a
   task defect. The live vault shows this working: the Claude credential reads
   `expiring_soon` and the Codex one `valid`, and before this both read as fine.

2. **The commit-window orphan is swept, not prevented.** `store.put` runs
   before the row commits, so a failure between flush and the request-scoped
   commit leaves material nothing references. The try/except closes the flush
   window (the one a duplicate race uses); `ge-ingest credentials gc` sweeps the
   rest. A rollback hook would fire inside session teardown, where the store
   call is a second failure mode on an error path, and would still miss the
   killed-process case — which is the one that actually accumulates.

3. **`AGENT_PROVIDER` maps two of Harbor's ~40 agents, deliberately.** Deriving
   the roster from Harbor's declarations is 102's job and a second drifting copy
   here would be the thing 102 exists to delete. The fallback is now gated on
   `SPENDLESS_AGENTS` (`nop`, `oracle`) rather than firing for anything
   unmapped: "the user has only one credential, so use it" is a guess about
   which provider an unknown agent authenticates against, and being wrong writes
   `byo_oauth` for a run that authenticated off something else.

4. **Judge spend has no attribution of its own.** `cost_attribution` records
   one `credential_id`, and `resolve_job_credentials` reports the *agent's*
   source because that is whose credential paid for the model spend 013's
   column is about. A judged trial also spends on the judge's credential, and
   attributing that is 103's — recorded here as a known gap rather than papered
   over with a blended value that would be wrong in both directions.

5. **`services/api/openapi.json` still needs one regeneration at integration.**
   It was stale before this ticket and the tree carries other agents' unlanded
   routes, so regenerating here would sweep their contract into this commit.

### Spec amendments owed

**§8.4j's "the platform never handles the credential in plaintext outside the
container" is not achievable and should be rewritten.** Our API receives the
secret on registration and our worker composes the child environment, so
plaintext passes through platform memory at least twice. The honest property,
which is what shipped, is *never persisted in plaintext by us, never returned
over the API, and never logged*. There is one deliberate exception: Harbor's
codex agent takes its OAuth credential as a **file**
(`CODEX_AUTH_JSON_PATH`, codex.py:1301), so the blob lands as a mode-0600 file
in the job directory and is destroyed when the job reaches a terminal state —
including the give-up path, where an expired lease past `max_attempts` used to
leave a live token pair on disk permanently.

### Evidence

```
$ make check                                # GE_API_TEST_DATABASE_URL=…/ge_test_101
exit 0 · 863 passed, 8 deselected · Test Files 18 passed · Tests 411 passed

$ cd web && set -o pipefail && pnpm build
build exit: 0

$ cd services/api && uv run alembic heads
101a1b2c3d4e (head)

$ uv run ge-ingest credentials list
  [expiring_soon] anthropic/oauth_subscription 'claude-code (max) subscription'
                  sk-ant-…<4 chars>  added 2026-08-18  expires 2026-08-18 08:56
  [valid]         openai/oauth_subscription 'codex auth.json (chatgpt)'
                  auth.json          added 2026-08-18  expires 2026-08-23 17:01

$ uv run ge-ingest credentials import       # idempotent, second run
discovered 2 · imported 0 · [already-present] ×2 · "expiry backfilled"

$ uv run ge-ingest credentials gc --dry-run
secret store      .ge-data/secrets
would delete      0

$ psql -U ge -d ge -c "\d user_credentials"
secret_ref | text | not null      # and no column that could hold a plaintext secret
Referenced by: cost_attribution, job_submissions  (both ON DELETE SET NULL)
```

The settings page was driven in a real Chromium against `next dev`: three rows
render with their hints, the unsupported row renders disabled carrying its
reason, and a one-character secret shows the scrubber's refusal naming the
8-character floor. Zero console errors, both themes.
